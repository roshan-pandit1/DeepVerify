"""Unit tests for local-nli-v1 ONNX stance classifier, factory/threshold rules, evaluation, and sufficiency isolation."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from tokenizers import Tokenizer
from tokenizers.models import WordLevel
from tokenizers.normalizers import Lowercase
from tokenizers.pre_tokenizers import Whitespace
from tokenizers.processors import TemplateProcessing

from investigation import datasets, evaluation, onnx_stance, retrieval, stance, worker
from investigation.api import app
from investigation.onnx_stance import (
    ABSTAIN_LABEL,
    STANCE_VERSION,
    LocalOnnxStanceClassifier,
    StanceModelError,
    clear_stance_cache,
    softmax,
)
from investigation.stance import GuardedRules, LegacyRules
from investigation.store import connect, now, uid
from test_foundation import AUTH, TestClient, client, create


class _MockInput:
    def __init__(self, name: str) -> None:
        self.name = name


class MockStanceOnnxSession:
    """Lightweight deterministic CPU ONNX sequence-classification mock (no model weights required)."""

    def __init__(self) -> None:
        self.providers = ['CPUExecutionProvider']
        self.calls: list[dict[str, np.ndarray]] = []

    def get_providers(self) -> list[str]:
        return list(self.providers)

    def get_inputs(self) -> list[_MockInput]:
        return [_MockInput('input_ids'), _MockInput('attention_mask'), _MockInput('token_type_ids')]

    def run(self, _output_names, feeds: dict[str, np.ndarray]) -> list[np.ndarray]:
        self.calls.append({k: v.copy() for k, v in feeds.items()})
        ids = feeds['input_ids']
        types = feeds['token_type_ids']
        mask = feeds['attention_mask']
        logits = np.zeros((ids.shape[0], 3), dtype=np.float32)
        for row_idx in range(ids.shape[0]):
            active_ids = [int(ids[row_idx, j]) for j in range(ids.shape[1]) if int(mask[row_idx, j]) == 1]
            premise_ids = [
                int(ids[row_idx, j])
                for j in range(ids.shape[1])
                if int(mask[row_idx, j]) == 1 and int(types[row_idx, j]) == 0
            ]
            # Label map in fixture: 0 -> contradicting, 1 -> supporting, 2 -> unrelated
            if 4 in premise_ids:        # 'confirmed' in premise (passage) -> strong supporting
                logits[row_idx] = np.array([-2.0, 4.0, -2.0], dtype=np.float32)
            elif 5 in premise_ids:      # 'refuted' in premise (passage) -> strong contradicting
                logits[row_idx] = np.array([4.0, -2.0, -2.0], dtype=np.float32)
            elif 6 in premise_ids:      # 'ambiguous' in premise (passage) -> low confidence (<0.65)
                logits[row_idx] = np.array([0.1, 0.3, 0.0], dtype=np.float32)
            elif 7 in active_ids:       # 'potassium' -> strong unrelated
                logits[row_idx] = np.array([-2.0, -2.0, 4.0], dtype=np.float32)
            else:
                logits[row_idx] = np.array([0.0, 0.0, 0.0], dtype=np.float32)
        return [logits]


def write_pair_tokenizer_and_config(directory: Path) -> None:
    vocab = {
        '[PAD]': 0,
        '[UNK]': 1,
        '[CLS]': 2,
        '[SEP]': 3,
        'confirmed': 4,
        'refuted': 5,
        'ambiguous': 6,
        'potassium': 7,
        'observatory': 8,
        'opened': 9,
    }
    tok = Tokenizer(WordLevel(vocab=vocab, unk_token='[UNK]'))
    tok.normalizer = Lowercase()
    tok.pre_tokenizer = Whitespace()
    tok.post_processor = TemplateProcessing(
        single='[CLS] $A [SEP]',
        pair='[CLS] $A [SEP] $B:1 [SEP]:1',
        special_tokens=[('[CLS]', 2), ('[SEP]', 3)],
    )
    tok.enable_padding(pad_id=0, pad_token='[PAD]')
    directory.mkdir(parents=True, exist_ok=True)
    tok.save(str(directory / 'tokenizer.json'))
    label_cfg = {
        'version': STANCE_VERSION,
        'id2label': {'0': 'contradicting', '1': 'supporting', '2': 'unrelated'},
    }
    (directory / 'label_config.json').write_text(json.dumps(label_cfg), encoding='utf-8')


@pytest.fixture
def mock_stance_dir(tmp_path, monkeypatch):
    clear_stance_cache()
    model_dir = tmp_path / 'stance-onnx'
    write_pair_tokenizer_and_config(model_dir)
    (model_dir / 'model.onnx').write_bytes(b'mock-stance-onnx')
    session = MockStanceOnnxSession()

    def fake_session(path: str, providers=None):
        assert providers == ['CPUExecutionProvider']
        assert Path(path) == model_dir / 'model.onnx'
        return session

    monkeypatch.setattr(onnx_stance.ort, 'InferenceSession', fake_session)
    yield model_dir, session
    clear_stance_cache()


def test_stance_factory_selection_and_strict_failure(tmp_path, monkeypatch):
    clear_stance_cache()
    monkeypatch.delenv('STANCE_CLASSIFIER', raising=False)
    default_cls = stance.classifier()
    assert isinstance(default_cls, GuardedRules)
    assert default_cls.version == 'guarded-passage-rules-v2'

    monkeypatch.setenv('STANCE_CLASSIFIER', 'guarded-rules')
    assert isinstance(stance.classifier(), GuardedRules)

    monkeypatch.setenv('STANCE_CLASSIFIER', 'legacy')
    legacy_cls = stance.classifier()
    assert isinstance(legacy_cls, LegacyRules)
    assert legacy_cls.version == 'conservative-lexical-triage-v1'

    monkeypatch.setenv('STANCE_CLASSIFIER', 'unknown-stance-v9')
    with pytest.raises(StanceModelError, match='Unknown STANCE_CLASSIFIER'):
        stance.classifier()

    # Missing STANCE_MODEL_DIR must fail explicitly — never silently fall back to guarded-rules or legacy.
    monkeypatch.setenv('STANCE_CLASSIFIER', 'local-nli-v1')
    monkeypatch.setenv('STANCE_MODEL_DIR', str(tmp_path / 'missing-stance-dir'))
    with pytest.raises(StanceModelError, match='missing'):
        stance.classifier()

    monkeypatch.setenv('STANCE_MODEL_DIR', '   ')
    with pytest.raises(StanceModelError, match='cannot be empty'):
        stance.classifier()

    # Incomplete directory missing model.onnx / tokenizer.json / label_config.json
    incomplete = tmp_path / 'incomplete-stance'
    incomplete.mkdir()
    monkeypatch.setenv('STANCE_MODEL_DIR', str(incomplete))
    with pytest.raises(StanceModelError, match='model.onnx'):
        stance.classifier()
    (incomplete / 'model.onnx').write_bytes(b'corrupt-onnx-bytes')
    with pytest.raises(StanceModelError, match='tokenizer.json'):
        stance.classifier()
    (incomplete / 'tokenizer.json').write_text('{bad json')
    with pytest.raises(StanceModelError, match='label_config.json'):
        stance.classifier()

    # Invalid label_config.json
    (incomplete / 'label_config.json').write_text(json.dumps({'id2label': {'0': 'supporting', '1': 'invalid', '2': 'unrelated'}}))
    with pytest.raises(StanceModelError, match='Invalid label'):
        stance.classifier()

    # Valid label_config.json + corrupt tokenizer.json
    (incomplete / 'label_config.json').write_text(
        json.dumps({'id2label': {'0': 'contradicting', '1': 'supporting', '2': 'unrelated'}})
    )
    with pytest.raises(StanceModelError, match='Failed to load tokenizer'):
        stance.classifier()

    # Valid tokenizer + label_config + corrupt model.onnx via real onnxruntime
    write_pair_tokenizer_and_config(incomplete)
    with pytest.raises(StanceModelError, match='Failed to load ONNX stance model'):
        stance.classifier()

    # Invalid threshold must fail explicitly
    monkeypatch.setenv('STANCE_NLI_CONFIDENCE_THRESHOLD', '1.5')
    with pytest.raises(StanceModelError, match='STANCE_NLI_CONFIDENCE_THRESHOLD'):
        stance.classifier()
    monkeypatch.delenv('STANCE_NLI_CONFIDENCE_THRESHOLD', raising=False)

    # API startup lifespan and worker.run_once must fail explicitly when local-nli-v1 is broken
    monkeypatch.setenv('INVESTIGATION_DB', str(tmp_path / 'broken_stance.db'))
    monkeypatch.setenv('INVESTIGATION_ARTIFACTS', str(tmp_path / 'artifacts'))
    monkeypatch.setenv('INVESTIGATION_ADMIN_TOKEN', 'test-administrator-token-at-least-24')
    monkeypatch.setenv('EMBEDDING_PROVIDER', 'lexical-jaccard-v1')
    with pytest.raises(StanceModelError):
        with TestClient(app):
            pass
    with pytest.raises(StanceModelError):
        worker.run_once()


def test_softmax_label_mapping_premise_order_and_threshold_abstention(mock_stance_dir, monkeypatch):
    model_dir, session = mock_stance_dir
    monkeypatch.setenv('STANCE_CLASSIFIER', 'local-nli-v1')
    monkeypatch.setenv('STANCE_MODEL_DIR', str(model_dir))
    monkeypatch.delenv('STANCE_NLI_CONFIDENCE_THRESHOLD', raising=False)

    # Numerical stability of softmax on extreme positive and negative logits
    extreme_probs = softmax(np.array([[1000.0, 1000.0, 990.0], [-950.0, -960.0, -950.0]], dtype=np.float32))
    assert extreme_probs.shape == (2, 3)
    assert np.all(np.isfinite(extreme_probs))
    np.testing.assert_allclose(np.sum(extreme_probs, axis=1), np.array([1.0, 1.0], dtype=np.float32), atol=1e-6)

    clf = stance.classifier()
    assert isinstance(clf, LocalOnnxStanceClassifier)
    assert clf.version == 'local-nli-v1'
    assert clf.threshold == pytest.approx(0.65)

    # Premise = passage (token_type_ids == 0), Hypothesis = assertion (token_type_ids == 1).
    # 'confirmed' is ONLY in passage; if assertion/passage were swapped, MockStanceOnnxSession would NOT fire supporting!
    sup = clf.classify('Observatory opened.', 'Confirmed observatory opened.')
    assert sup['stance'] == 'supporting'
    assert sup['method'] == 'local-nli-v1'
    assert sup['confidence'] > 0.99
    assert set(sup['probabilities']) == {'supporting', 'contradicting', 'unrelated'}
    assert sum(sup['probabilities'].values()) == pytest.approx(1.0, abs=1e-5)
    # Verify premise (type_ids == 0) contains token 4 ('confirmed')
    last_call = session.calls[-1]
    premise_tokens = last_call['input_ids'][0][last_call['token_type_ids'][0] == 0].tolist()
    assert 4 in premise_tokens

    con = clf.classify('Observatory opened.', 'Refuted observatory opened.')
    assert con['stance'] == 'contradicting'
    assert con['confidence'] > 0.99

    unrel = clf.classify('Observatory opened.', 'Potassium fruit.')
    assert unrel['stance'] == 'unrelated'
    assert unrel['confidence'] > 0.99

    # Low-confidence prediction (logits [0.1, 0.3, 0.0] -> max_prob ~ 0.399 < 0.65) abstains to 'needing review'
    abstain = clf.classify('Observatory opened.', 'Ambiguous report.')
    assert abstain['stance'] == ABSTAIN_LABEL == 'needing review'
    assert abstain['confidence'] < 0.65
    assert 'below threshold' in abstain['explanation']

    # Raising STANCE_NLI_CONFIDENCE_THRESHOLD dynamically forces abstention when max_prob < threshold
    monkeypatch.setenv('STANCE_NLI_CONFIDENCE_THRESHOLD', '0.999')
    high_thresh_clf = LocalOnnxStanceClassifier(
        session=type(
            'ModerateSession',
            (),
            {
                'get_inputs': lambda self: [_MockInput('input_ids'), _MockInput('attention_mask')],
                'run': lambda self, _o, _f: [np.array([[-0.5, 1.5, -0.5]], dtype=np.float32)],  # max_prob ~ 0.787
            },
        )(),
        tokenizer=clf.tokenizer,
        label_map={0: 'contradicting', 1: 'supporting', 2: 'unrelated'},
    )
    moderate = high_thresh_clf.classify('Observatory opened.', 'Confirmed observatory opened.')
    assert 0.65 < moderate['confidence'] < 0.999
    assert moderate['stance'] == 'needing review'


def test_raw_local_nli_predictions_never_auto_approve_sufficiency_and_evaluate_cleanly(client, mock_stance_dir, monkeypatch):
    model_dir, _ = mock_stance_dir
    monkeypatch.setenv('STANCE_CLASSIFIER', 'local-nli-v1')
    monkeypatch.setenv('STANCE_MODEL_DIR', str(model_dir))

    # Simulate live search returning a passage that LocalOnnxStanceClassifier classifies as 'supporting' (p > 0.99)
    live_source = {
        'title': 'Live observatory bulletin',
        'url': 'https://example.org/observatory-bulletin',
        'passage': 'Confirmed observatory opened.',
        'publication_date': '2024-05-01',
        'method': 'simulated-live',
        'kind': 'search snippet',
        'fixture': False,
    }
    monkeypatch.setattr(retrieval.SerpAPI, 'search', lambda *a: [live_source])
    created = create(client, 'Observatory opened.', provider='serpapi')
    claim_id = created['claim_id']
    assert client.post(f'/api/investigations/{claim_id}/run').status_code == 200
    assert worker.run_once()

    report = client.get(f'/api/investigations/{claim_id}').json()
    assertion = report['assertions'][0]
    evidence = assertion['evidence'][0]
    assert evidence['predicted_stance'] == 'supporting'
    assert evidence['classification_method'] == 'local-nli-v1'
    # Sufficiency MUST remain 'insufficient evidence' until human stance feedback is approved!
    assert assertion['assessment'] == 'insufficient evidence'

    fb = client.post(
        f"/api/evidence/{evidence['id']}/feedback",
        json={'reviewer': 'human-reviewer-1', 'dimension': 'stance', 'label': 'supporting'},
    ).json()
    # Unapproved feedback still does NOT approve sufficiency
    assert client.get(f'/api/investigations/{claim_id}').json()['assertions'][0]['assessment'] == 'insufficient evidence'

    assert client.post(
        f"/api/admin/feedback/{fb['id']}/review",
        headers=AUTH,
        json={'decision': 'approved', 'reason': 'Human verified supporting passage'},
    ).status_code == 200
    assert client.get(f'/api/investigations/{claim_id}').json()['assertions'][0]['assessment'] == 'supported'

    # Verify evaluation.py evaluates local-nli-v1 alongside guarded-rules & legacy without mutating frozen snapshots
    # or letting perfect stance accuracy authorize ranking promotion.
    ds_id = datasets.create('stance-nli-eval-check', '1', seed=17)
    for idx in range(5):
        inv = create(client, f'Observatory topic{idx} event{idx} place{idx}.', provider='serpapi')
        aid = inv['assertions'][0]['id']
        with connect() as db:
            db.execute("UPDATE investigations SET stage='complete' WHERE claim_id=?", (inv['claim_id'],))
            for j, (snippet_prefix, true_stance) in enumerate([
                ('Confirmed observatory opened', 'supporting'),
                ('Refuted observatory opened', 'contradicting'),
                ('Potassium fruit', 'unrelated'),
                ('Ambiguous report', 'needing review'),
                ('Confirmed observatory opened again', 'supporting'),
            ]):
                ev_id = f'nli-{idx:02d}-{j}'
                snippet = f'{snippet_prefix} item{idx}x{j}.'
                db.execute(
                    'INSERT INTO evidence_items VALUES (?,?,?,?,?,?,?,?)',
                    (ev_id, aid, 'SRC', f'https://example.org/nli/{idx}/{j}', snippet, 'NEUTRAL', 0.0, now()),
                )
                db.execute(
                    'INSERT INTO evidence_details VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                    (ev_id, f'https://example.org/nli/{idx}/{j}', '2024', 'sim', 'search snippet', 0.0,
                     'needing review', 'test', 'sim', 0, 'baseline-v1', json.dumps([0.0, 0.0, 0.0, 1.0, 1.0])),
                )
        cid = datasets.add(ds_id, aid, f'nli-eval-group-{idx}', 'As-of 2024', ['supported'])
        datasets.label(cid, '', 'sufficiency', 'insufficient', 'SYNTHETIC-REVIEWER', 'approved', 'Eval check')
        case_data = next(c for c in datasets.load(ds_id, frozen=False)['cases'] if c['id'] == cid)
        expected_stances = ['supporting', 'contradicting', 'unrelated', 'needing review', 'supporting']
        for ev, st_label in zip(case_data['snapshot']['evidence'], expected_stances):
            rel_label = 'irrelevant' if st_label == 'unrelated' else 'relevant'
            datasets.label(cid, ev['id'], 'relevance', rel_label, 'SYNTHETIC-REVIEWER', 'approved', 'Eval check')
            datasets.label(cid, ev['id'], 'stance', st_label, 'SYNTHETIC-REVIEWER', 'approved', 'Eval check')
            datasets.label(cid, ev['id'], 'citation', 'needs review', 'SYNTHETIC-REVIEWER', 'approved', 'Eval check')

    frozen = datasets.freeze(ds_id)
    eval_report = evaluation.evaluate(ds_id, 'baseline-v1', 'validation')
    assert eval_report['methods']['stance'] == 'local-nli-v1'
    assert eval_report['methods']['stance_guarded'] == 'guarded-passage-rules-v2'
    assert eval_report['methods']['stance_baseline'] == 'conservative-lexical-triage-v1'
    assert eval_report['stance']['candidate']['macro_f1'] == pytest.approx(1.0)
    assert 'guarded_rules' in eval_report['stance'] and 'baseline' in eval_report['stance']
    # Perfect stance macro-F1 (1.0) must NEVER authorize ranking promotion when ranking did not improve!
    assert eval_report['ranking']['promotion_gate_passed'] is False
    # Frozen dataset snapshot hash remains completely untouched
    assert datasets.load(ds_id)['dataset']['frozen_hash'] == frozen['frozen_hash']
