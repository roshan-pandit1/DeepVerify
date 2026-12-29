"""Unit tests for local-onnx-v1 embedder, Migration 6 vector storage, v2 reranker features, and train-only pair export."""
from __future__ import annotations

import json
from pathlib import Path
import sys

import numpy as np
import pytest
from tokenizers import Tokenizer
from tokenizers.models import WordLevel
from tokenizers.normalizers import Lowercase
from tokenizers.pre_tokenizers import Whitespace

from investigation import datasets, evaluation, memory, onnx_embedder, ranking, retrieval, training, worker
from investigation.api import app
from investigation.onnx_embedder import (
    EMBEDDING_VERSION,
    EmbeddingError,
    LocalOnnxEmbedder,
    blob_to_vector,
    clear_embedder_cache,
    cosine_similarity,
    mean_pool_and_normalize,
    vector_to_blob,
)
from investigation.ranking import (
    FEATURES,
    FEATURES_V2,
    FEATURE_VERSION,
    FEATURE_VERSION_V2,
    extract_features,
    features,
    features_v2,
    score,
)
from investigation.store import connect, migrate, now, uid
from test_foundation import AUTH, TestClient, client, create

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import train_embedder  # noqa: E402


class _MockInput:
    def __init__(self, name: str) -> None:
        self.name = name


class MockOnnxSession:
    """Lightweight deterministic CPU ONNX session mock mapping token IDs to 4D embeddings."""

    def __init__(self, token_table: dict[int, list[float]] | None = None) -> None:
        self.providers = ['CPUExecutionProvider']
        self.calls: list[dict[str, np.ndarray]] = []
        self.token_table = token_table or {
            0: [999.0, -999.0, 500.0, 250.0],  # [PAD] deliberately large to verify mask exclusion
            1: [0.0, 0.0, 0.0, 0.0],           # [UNK] neutral for unknown punctuation/tokens
            2: [4.0, 0.0, 0.0, 0.0],           # aurora
            3: [4.0, 0.0, 0.0, 0.0],           # observatory
            4: [4.0, 0.0, 0.0, 0.0],           # solar
            5: [4.0, 0.0, 0.0, 0.0],           # telescope
            6: [0.0, 6.0, 0.0, 0.0],           # ocean
            7: [0.0, 6.0, 0.0, 0.0],           # submarine
            8: [0.0, 6.0, 0.0, 0.0],           # trench
            9: [0.0, 0.0, 8.0, 0.0],           # corroborated (relevant semantic signal)
            10: [0.0, 0.0, 8.0, 0.0],          # verified (relevant semantic signal)
            11: [0.0, 0.0, 0.0, 5.0],          # unrelated (irrelevant semantic signal)
            12: [0.0, 0.0, 0.0, 5.0],          # noise (irrelevant semantic signal)
        }

    def get_providers(self) -> list[str]:
        return list(self.providers)

    def get_inputs(self) -> list[_MockInput]:
        return [_MockInput('input_ids'), _MockInput('attention_mask'), _MockInput('token_type_ids')]

    def run(self, _output_names, feeds: dict[str, np.ndarray]) -> list[np.ndarray]:
        self.calls.append({k: v.copy() for k, v in feeds.items()})
        ids = feeds['input_ids']
        batch, seq_len = ids.shape
        out = np.zeros((batch, seq_len, 4), dtype=np.float32)
        for b in range(batch):
            for s in range(seq_len):
                token_id = int(ids[b, s])
                vec = self.token_table.get(token_id, [float((token_id % 3) + 1), 0.5, 0.25, 0.125])
                out[b, s] = np.asarray(vec, dtype=np.float32)
        return [out]


def write_wordlevel_tokenizer(directory: Path) -> Path:
    vocab = {
        '[PAD]': 0,
        '[UNK]': 1,
        'aurora': 2,
        'observatory': 3,
        'solar': 4,
        'telescope': 5,
        'ocean': 6,
        'submarine': 7,
        'trench': 8,
        'corroborated': 9,
        'verified': 10,
        'unrelated': 11,
        'noise': 12,
    }
    tok = Tokenizer(WordLevel(vocab=vocab, unk_token='[UNK]'))
    tok.normalizer = Lowercase()
    tok.pre_tokenizer = Whitespace()
    tok.enable_padding(pad_id=0, pad_token='[PAD]')
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / 'tokenizer.json'
    tok.save(str(path))
    return path


@pytest.fixture
def mock_onnx_dir(tmp_path, monkeypatch):
    clear_embedder_cache()
    model_dir = tmp_path / 'onnx-model'
    write_wordlevel_tokenizer(model_dir)
    (model_dir / 'model.onnx').write_bytes(b'mock-onnx-placeholder')
    session = MockOnnxSession()

    def fake_session(path: str, providers=None):
        assert providers == ['CPUExecutionProvider']
        assert Path(path) == model_dir / 'model.onnx'
        return session

    monkeypatch.setattr(onnx_embedder.ort, 'InferenceSession', fake_session)
    yield model_dir, session
    clear_embedder_cache()


def test_production_requirements_stay_lean():
    req_dir = Path(__file__).resolve().parents[1]
    prod_reqs = (req_dir / 'requirements-investigation.txt').read_text().lower()
    for required in ('onnxruntime', 'tokenizers', 'numpy'):
        assert required in prod_reqs
    for forbidden in ('torch', 'transformers', 'sentence-transformers', 'optimum'):
        assert forbidden not in prod_reqs
    train_reqs = (SCRIPTS_DIR / 'requirements-embedder-train.txt').read_text().lower()
    for expected in ('sentence-transformers', 'torch', 'datasets', 'optimum[onnxruntime]'):
        assert expected in train_reqs


def test_provider_factory_selection_and_strict_failure(tmp_path, monkeypatch):
    clear_embedder_cache()
    monkeypatch.delenv('EMBEDDING_PROVIDER', raising=False)
    default_provider = memory.provider()
    assert default_provider.version == 'lexical-jaccard-v1'

    monkeypatch.setenv('EMBEDDING_PROVIDER', 'lexical-jaccard-v1')
    assert memory.provider().version == 'lexical-jaccard-v1'

    monkeypatch.setenv('EMBEDDING_PROVIDER', 'invalid-provider-v9')
    with pytest.raises(EmbeddingError, match='Unknown EMBEDDING_PROVIDER'):
        memory.provider()

    # Missing directory must fail explicitly — never silently fall back to lexical-jaccard-v1.
    monkeypatch.setenv('EMBEDDING_PROVIDER', 'local-onnx-v1')
    monkeypatch.setenv('EMBEDDING_MODEL_DIR', str(tmp_path / 'does-not-exist'))
    with pytest.raises(EmbeddingError, match='missing'):
        memory.provider()

    # Empty EMBEDDING_MODEL_DIR must fail explicitly.
    monkeypatch.setenv('EMBEDDING_MODEL_DIR', '   ')
    with pytest.raises(EmbeddingError, match='cannot be empty'):
        memory.provider()

    # Directory missing model.onnx or tokenizer.json must fail explicitly.
    incomplete_dir = tmp_path / 'incomplete'
    incomplete_dir.mkdir()
    monkeypatch.setenv('EMBEDDING_MODEL_DIR', str(incomplete_dir))
    with pytest.raises(EmbeddingError, match='model.onnx'):
        memory.provider()
    (incomplete_dir / 'model.onnx').write_bytes(b'not-a-valid-onnx-protobuf')
    with pytest.raises(EmbeddingError, match='tokenizer.json'):
        memory.provider()

    # Corrupt tokenizer.json must fail explicitly.
    (incomplete_dir / 'tokenizer.json').write_text('{corrupt json')
    with pytest.raises(EmbeddingError, match='Failed to load tokenizer'):
        memory.provider()

    # Valid tokenizer.json + corrupt model.onnx must fail explicitly via real onnxruntime.
    write_wordlevel_tokenizer(incomplete_dir)
    with pytest.raises(EmbeddingError, match='Failed to load ONNX model'):
        memory.provider()

    # API startup lifespan and worker.run_once must also fail explicitly (no silent fallback).
    monkeypatch.setenv('INVESTIGATION_DB', str(tmp_path / 'startup.db'))
    monkeypatch.setenv('INVESTIGATION_ARTIFACTS', str(tmp_path / 'artifacts'))
    monkeypatch.setenv('INVESTIGATION_ADMIN_TOKEN', 'test-administrator-token-at-least-24')
    with pytest.raises(EmbeddingError):
        with TestClient(app):
            pass
    with pytest.raises(EmbeddingError):
        worker.run_once()


def test_onnx_embedder_masked_pooling_l2_normalization_and_blob_roundtrip(mock_onnx_dir, monkeypatch):
    model_dir, session = mock_onnx_dir
    monkeypatch.setenv('EMBEDDING_PROVIDER', 'local-onnx-v1')
    monkeypatch.setenv('EMBEDDING_MODEL_DIR', str(model_dir))

    embedder = memory.provider()
    assert isinstance(embedder, LocalOnnxEmbedder)
    assert embedder.version == EMBEDDING_VERSION == 'local-onnx-v1'

    # Batch with unequal lengths forces padding; [PAD] has [999, -999, 500, 250] in MockOnnxSession.
    # Short sentence 'aurora' (1 active token -> [4, 0, 0, 0]) padded to length 3 must ignore PAD completely!
    vectors = embedder.encode_batch(['aurora', 'ocean submarine trench'])
    assert vectors.shape == (2, 4)
    assert vectors.dtype == np.float32
    assert session.calls[-1]['attention_mask'].tolist() == [[1, 0, 0], [1, 1, 1]]

    np.testing.assert_allclose(vectors[0], np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32), atol=1e-6)
    np.testing.assert_allclose(vectors[1], np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32), atol=1e-6)
    assert float(np.linalg.norm(vectors[0])) == pytest.approx(1.0, abs=1e-6)
    assert float(np.linalg.norm(vectors[1])) == pytest.approx(1.0, abs=1e-6)
    assert cosine_similarity(vectors[0], vectors[1]) == pytest.approx(0.0, abs=1e-6)
    assert cosine_similarity(vectors[0], embedder.encode('solar telescope')) == pytest.approx(1.0, abs=1e-6)

    # Direct mean_pool_and_normalize verification with mixed weights & zero-norm safety.
    raw = np.array(
        [
            [[2.0, 6.0], [4.0, 2.0], [500.0, -500.0]],
            [[0.0, 0.0], [0.0, 0.0], [123.0, 456.0]],
        ],
        dtype=np.float32,
    )
    mask = np.array([[1, 1, 0], [1, 0, 0]], dtype=np.int64)
    pooled_norm = mean_pool_and_normalize(raw, mask)
    # Row 0 mean is [3.0, 4.0], norm 5.0 -> [0.6, 0.8]
    np.testing.assert_allclose(pooled_norm[0], np.array([0.6, 0.8], dtype=np.float32), atol=1e-6)
    # Row 1 active token is [0.0, 0.0] -> safe zero vector without NaNs
    np.testing.assert_allclose(pooled_norm[1], np.array([0.0, 0.0], dtype=np.float32), atol=1e-6)

    # BLOB serialization round-trip
    original = pooled_norm[0]
    blob = vector_to_blob(original)
    assert isinstance(blob, bytes) and len(blob) == 8
    restored = blob_to_vector(blob)
    assert restored.dtype == np.float32
    assert np.array_equal(restored, original)
    assert float(np.dot(restored, restored)) == pytest.approx(1.0, abs=1e-6)

    with pytest.raises(ValueError):
        blob_to_vector(b'\x00\x01\x02')
    with pytest.raises(ValueError):
        vector_to_blob(np.array([np.nan, 1.0], dtype=np.float32))


def test_migration_six_idempotency_version_filtering_and_offline_live_isolation(client, mock_onnx_dir, monkeypatch):
    model_dir, _ = mock_onnx_dir
    # Seed legacy lexical investigations first before enabling ONNX.
    legacy_offline = create(client, 'Aurora solar observatory opened in 2024.', provider='offline')
    legacy_live = create(client, 'Aurora solar observatory opened in 2024.', provider='serpapi')

    # Reapply migrate() multiple times and verify idempotency and row preservation.
    with connect() as db:
        before_claims = db.execute('SELECT * FROM claims ORDER BY rowid').fetchall()
        before_investigations = db.execute('SELECT * FROM investigations ORDER BY rowid').fetchall()
    migrate()
    migrate()
    with connect() as db:
        assert {r[0] for r in db.execute('SELECT version FROM investigation_migrations')} == {1, 2, 3, 4, 5, 6, 7, 8}
        assert db.execute('SELECT * FROM claims ORDER BY rowid').fetchall() == before_claims
        assert db.execute('SELECT * FROM investigations ORDER BY rowid').fetchall() == before_investigations

    # Enable local-onnx-v1 and create offline + live investigations.
    monkeypatch.setenv('EMBEDDING_PROVIDER', 'local-onnx-v1')
    monkeypatch.setenv('EMBEDDING_MODEL_DIR', str(model_dir))

    onnx_offline_a = create(client, 'Aurora observatory solar telescope.', provider='offline')
    onnx_offline_b = create(client, 'Solar telescope aurora observatory.', provider='offline')
    onnx_live_a = create(client, 'Aurora observatory solar telescope.', provider='serpapi')
    onnx_live_b = create(client, 'Solar telescope aurora observatory.', provider='serpapi')
    onnx_live_unrelated = create(client, 'Ocean submarine trench.', provider='serpapi')

    # Also store a vector under a different embedding_version on legacy_live to verify version filtering.
    with connect() as db:
        memory.upsert_memory_embedding(
            db,
            legacy_live['claim_id'],
            np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32),
            embedding_version='experimental-other-v0',
            text='Aurora solar observatory opened in 2024.',
        )
        mem_rows = db.execute(
            'SELECT claim_id, embedding_version, fixture, dimensions, length(vector) AS nbytes FROM memory_embeddings'
        ).fetchall()
        assert len(mem_rows) == 6
        by_claim = {(r['claim_id'], r['embedding_version']): dict(r) for r in mem_rows}
        assert by_claim[(onnx_offline_a['claim_id'], 'local-onnx-v1')]['fixture'] == 1
        assert by_claim[(onnx_live_a['claim_id'], 'local-onnx-v1')]['fixture'] == 0
        assert by_claim[(onnx_live_a['claim_id'], 'local-onnx-v1')]['dimensions'] == 4
        assert by_claim[(onnx_live_a['claim_id'], 'local-onnx-v1')]['nbytes'] == 16
        assert db.execute('SELECT COUNT(*) FROM assertion_embeddings WHERE embedding_version=?', ('local-onnx-v1',)).fetchone()[0] == 5

    # Live investigation must ONLY match live local-onnx-v1 investigations (never offline, never other embedding_version, never orthogonal).
    live_detail = client.get(f"/api/investigations/{onnx_live_a['claim_id']}").json()
    related_live_ids = [r['claim_id'] for r in live_detail['related']]
    assert related_live_ids == [onnx_live_b['claim_id']]
    assert live_detail['related'][0]['method'] == 'local-onnx-v1'
    assert live_detail['related'][0]['similarity'] == pytest.approx(1.0, abs=1e-6)
    assert onnx_offline_a['claim_id'] not in related_live_ids
    assert onnx_offline_b['claim_id'] not in related_live_ids
    assert legacy_live['claim_id'] not in related_live_ids
    assert legacy_offline['claim_id'] not in related_live_ids
    assert onnx_live_unrelated['claim_id'] not in related_live_ids

    # Offline investigation must ONLY match offline local-onnx-v1 investigations.
    offline_detail = client.get(f"/api/investigations/{onnx_offline_a['claim_id']}").json()
    assert [r['claim_id'] for r in offline_detail['related']] == [onnx_offline_b['claim_id']]

    # Assertion embeddings also strictly isolate offline vs live and cascade cleanly on draft edits.
    with connect() as db:
        q = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        live_assertions = memory.similar_assertions(db, q, embedding_version='local-onnx-v1', fixture=False)
        assert {r['claim_id'] for r in live_assertions} == {onnx_live_a['claim_id'], onnx_live_b['claim_id']}
        offline_assertions = memory.similar_assertions(db, q, embedding_version='local-onnx-v1', fixture=True)
        assert {r['claim_id'] for r in offline_assertions} == {onnx_offline_a['claim_id'], onnx_offline_b['claim_id']}

    edited = client.put(
        f"/api/investigations/{onnx_live_unrelated['claim_id']}/assertions",
        json={'assertions': ['Aurora solar telescope.', 'Solar observatory aurora.']},
    )
    assert edited.status_code == 200
    with connect() as db:
        count = db.execute(
            'SELECT COUNT(*) FROM assertion_embeddings WHERE claim_id=? AND embedding_version=?',
            (onnx_live_unrelated['claim_id'], 'local-onnx-v1'),
        ).fetchone()[0]
        assert count == 2


def test_v1_intact_and_v2_semantic_reranker_benchmark_and_pair_export(client, mock_onnx_dir, monkeypatch, tmp_path):
    model_dir, _ = mock_onnx_dir
    assertion = 'Aurora opened in 2024.'
    passage_good = 'Corroborated verified report.'
    passage_bad = 'Unrelated noise snippet.'

    # 1. With default lexical-jaccard-v1 active:
    monkeypatch.setenv('EMBEDDING_PROVIDER', 'lexical-jaccard-v1')
    v1_vec = features(assertion, passage_good, '2024-01-01')
    assert FEATURE_VERSION == 'lexical-entities-temporal-v1'
    assert FEATURES == ['lexical_overlap', 'entity_overlap', 'temporal_match', 'date_missing', 'semantic_missing']
    assert len(v1_vec) == 5 and v1_vec[-1] == 1.0

    v2_without_onnx = features_v2(assertion, passage_good, '2024-01-01')
    assert FEATURE_VERSION_V2 == 'lexical-entities-temporal-semantic-v2'
    assert FEATURES_V2 == [
        'lexical_overlap',
        'entity_overlap',
        'temporal_match',
        'date_missing',
        'semantic_similarity',
        'missing_semantic_similarity',
    ]
    assert len(v2_without_onnx) == 6
    assert v2_without_onnx[:4] == v1_vec[:4]
    assert v2_without_onnx[4] == 0.0
    assert v2_without_onnx[5] == 1.0  # missing_semantic_similarity == 1 when local-onnx-v1 is inactive

    # 2. With local-onnx-v1 active:
    monkeypatch.setenv('EMBEDDING_PROVIDER', 'local-onnx-v1')
    monkeypatch.setenv('EMBEDDING_MODEL_DIR', str(model_dir))
    assert features(assertion, passage_good, '2024-01-01') == v1_vec  # v1 stays completely untouched!

    v2_good = extract_features(assertion, passage_good, '2024-01-01', FEATURE_VERSION_V2)
    v2_bad = extract_features(assertion, passage_bad, '2024-01-01', FEATURE_VERSION_V2)
    assert len(v2_good) == 6 and v2_good[5] == 0.0
    assert len(v2_bad) == 6 and v2_bad[5] == 0.0

    # Build a 15-case frozen evaluation dataset where lexical overlap is 0 (baseline-v1 ties at 0),
    # while ONNX semantic similarity aligns 'corroborated' assertions with 'verified' passages (dot=1.0)
    # and is orthogonal to 'unrelated noise' passages (dot=0.0).
    dataset_id = datasets.create('semantic-v2-benchmark-simulation', '1', seed=19)
    for idx in range(15):
        item = create(client, f'Corroborated topic{idx} event{idx} place{idx} group{idx}.', provider='serpapi')
        aid = item['assertions'][0]['id']
        with connect() as db:
            db.execute("UPDATE investigations SET stage='complete' WHERE claim_id=?", (item['claim_id'],))
            # Put 3 irrelevant items first (smaller evidence_id) and 3 relevant items after (larger evidence_id)
            # so baseline-v1 (all lexical/entity/temporal features = 0) ranks the 3 irrelevant items at positions 1..3!
            for j in range(6):
                is_relevant = j >= 3
                ev_id = f'case{idx:02d}-ev{j}'
                snippet = f'verified evidence {idx} {j}' if is_relevant else f'unrelated noise {idx} {j}'
                v1_stored = [0.0, 0.0, 0.0, 1.0, 1.0]
                db.execute(
                    'INSERT INTO evidence_items VALUES (?,?,?,?,?,?,?,?)',
                    (ev_id, aid, 'SIMULATED LIVE SOURCE', f'https://example.org/s/{idx}/{j}', snippet, 'NEUTRAL', 0.0, now()),
                )
                db.execute(
                    'INSERT INTO evidence_details VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                    (ev_id, f'https://example.org/s/{idx}/{j}', None, 'simulated-live', 'search snippet', 0.0,
                     'needing review', 'test-only', 'Simulation', 0, 'baseline-v1', json.dumps(v1_stored)),
                )
        cid = datasets.add(dataset_id, aid, f'semantic-topic-{idx}', 'As-of 2026', [sorted(datasets.CATEGORIES)[idx % 7]])
        datasets.label(cid, '', 'sufficiency', 'insufficient', 'SYNTHETIC-REVIEWER', 'approved', 'Benchmark test review')
        snap = datasets.load(dataset_id, frozen=False)
        case_obj = next(c for c in snap['cases'] if c['id'] == cid)
        for ev in case_obj['snapshot']['evidence']:
            rel = ev['id'].endswith(('ev3', 'ev4', 'ev5'))
            datasets.label(cid, ev['id'], 'relevance', 'relevant' if rel else 'irrelevant', 'SYNTHETIC-REVIEWER', 'approved', 'Benchmark test review')
            datasets.label(cid, ev['id'], 'stance', 'supporting' if rel else 'unrelated', 'SYNTHETIC-REVIEWER', 'approved', 'Benchmark test review')
            datasets.label(cid, ev['id'], 'citation', 'needs review', 'SYNTHETIC-REVIEWER', 'approved', 'Benchmark test review')

    datasets.freeze(dataset_id)

    # 3. Verify offline pair export script strictly exports train-partition approved live relevant pairs only!
    pairs_file = tmp_path / 'train_pairs.jsonl'
    export_summary = train_embedder.export_train_pairs(dataset_id, pairs_file)
    assert export_summary['partition'] == 'train'
    assert export_summary['excluded_validation_cases'] == 3
    assert export_summary['excluded_holdout_cases'] == 3
    assert export_summary['pairs'] == 9 * 3  # 9 train cases * 3 relevant passages each
    loaded_pairs = train_embedder.load_training_pairs(pairs_file)
    assert len(loaded_pairs) == 27
    frozen_data = datasets.load(dataset_id)
    non_train_assertions = {
        c['snapshot']['assertion_text'] for c in frozen_data['cases'] if c['split'] in {'validation', 'holdout'}
    }
    assert all(p['assertion'] not in non_train_assertions for p in loaded_pairs)
    assert all('verified evidence' in p['passage'] for p in loaded_pairs)

    # Reject leaked validation/holdout or fixture rows in load_training_pairs
    bad_jsonl = tmp_path / 'leaked.jsonl'
    bad_jsonl.write_text(json.dumps({'assertion': 'a', 'passage': 'b', 'split': 'holdout'}) + '\n')
    with pytest.raises(ValueError, match='Forbidden non-train split'):
        train_embedder.load_training_pairs(bad_jsonl)

    # 4. Train and evaluate lexical-entities-temporal-semantic-v2 candidate against baseline-v1!
    trained_v2 = training.train_reviewed(dataset_id)
    assert trained_v2['feature_version'] == FEATURE_VERSION_V2
    artifact_v2 = training.load_model(trained_v2['model_id'])
    assert artifact_v2['feature_version'] == FEATURE_VERSION_V2
    assert artifact_v2['features'] == FEATURES_V2
    assert len(artifact_v2['coefficients']) == 6

    eval_v2 = training.evaluate(trained_v2['model_id'])
    assert eval_v2['candidate']['precision@5'] > eval_v2['baseline']['precision@5']
    assert eval_v2['candidate']['ndcg@5'] == pytest.approx(1.0)
    assert eval_v2['eligible'] is True

    # Promotion and /api/learning compatibility with 6-feature v2 active ranker
    training.promote(trained_v2['model_id'])
    assert score(v2_good, trained_v2['model_id'])[1] == trained_v2['model_id']
    learning_view = client.get('/api/learning').json()
    assert learning_view['effective_ranker'] == trained_v2['model_id']
    assert learning_view['memory'] == 'local-onnx-v1'

    # Intact v1 training & evaluation still works explicitly on the exact same frozen dataset
    trained_v1 = training.train_reviewed(dataset_id, feature_version=FEATURE_VERSION)
    assert trained_v1['feature_version'] == FEATURE_VERSION
    assert len(training.load_model(trained_v1['model_id'])['coefficients']) == 5
    eval_v1 = evaluation.evaluate(dataset_id, trained_v1['model_id'], 'validation')
    assert eval_v1['methods']['features'] == FEATURE_VERSION


def test_worker_end_to_end_with_local_onnx_and_v2_features(client, mock_onnx_dir, monkeypatch):
    model_dir, _ = mock_onnx_dir
    monkeypatch.setenv('EMBEDDING_PROVIDER', 'local-onnx-v1')
    monkeypatch.setenv('EMBEDDING_MODEL_DIR', str(model_dir))
    item = create(client, 'Aurora observatory solar telescope.', provider='offline')
    assert client.post(f"/api/investigations/{item['claim_id']}/run").status_code == 200
    assert worker.run_once()
    report = client.get(f"/api/investigations/{item['claim_id']}").json()
    assert report['stage'] == 'complete'
    assert report['memory_version'] == 'local-onnx-v1'
    stored_features = json.loads(report['assertions'][0]['evidence'][0]['features'])
    assert len(stored_features) == 6
    assert stored_features[5] == 0.0  # missing_semantic_similarity == 0 when local-onnx-v1 is active
    assert any('local-onnx-v1;' in entry['output_summary'] for entry in report['audit'])

