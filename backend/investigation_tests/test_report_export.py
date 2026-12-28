"""Tests for Markdown, JSON, and PDF exportable investigation reports."""
from __future__ import annotations

import io
import json
from pathlib import Path
import types
from types import SimpleNamespace

import pytest

from investigation import onnx_embedder, onnx_stance, video_transcribe, worker
from investigation.api import app
from investigation.export import EXPORT_VERSION, render_pdf_report, sanitize_pdf_text
from investigation.onnx_embedder import clear_embedder_cache
from investigation.onnx_stance import clear_stance_cache
from test_foundation import TestClient, client
from test_onnx_embeddings import MockOnnxSession, write_wordlevel_tokenizer
from test_onnx_stance import MockStanceOnnxSession, write_pair_tokenizer_and_config


def _setup_mock_onnx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clear_embedder_cache()
    clear_stance_cache()

    emb_dir = tmp_path / 'embedder-onnx'
    emb_dir.mkdir(parents=True, exist_ok=True)
    tok_path = write_wordlevel_tokenizer(emb_dir)
    from tokenizers import Tokenizer
    tok = Tokenizer.from_file(str(tok_path))
    tok.enable_padding(pad_id=0, pad_token='[PAD]')
    tok.save(str(emb_dir / 'tokenizer.json'))
    (emb_dir / 'model.onnx').write_bytes(b'mock-embedder-onnx')

    stance_dir = tmp_path / 'stance-onnx'
    write_pair_tokenizer_and_config(stance_dir)
    (stance_dir / 'model.onnx').write_bytes(b'mock-stance-onnx')

    emb_session = MockOnnxSession()
    stance_session = MockStanceOnnxSession()

    def dispatch_session(path: str, providers=None):
        assert providers == ['CPUExecutionProvider']
        if Path(path).resolve().parent == emb_dir.resolve():
            return emb_session
        return stance_session

    monkeypatch.setattr(onnx_embedder.ort, 'InferenceSession', dispatch_session)
    monkeypatch.setenv('EMBEDDING_PROVIDER', 'local-onnx-v1')
    monkeypatch.setenv('EMBEDDING_MODEL_DIR', str(emb_dir))
    monkeypatch.setenv('RERANKER_FEATURE_VERSION', 'lexical-entities-temporal-semantic-v2')
    monkeypatch.setenv('STANCE_CLASSIFIER', 'local-nli-v1')
    monkeypatch.setenv('STANCE_MODEL_DIR', str(stance_dir))


def test_export_json_markdown_and_pdf_with_video_transcript_forensics_evidence_and_unicode(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv('INVESTIGATION_DB', str(tmp_path / 'export.db'))
    monkeypatch.setenv('INVESTIGATION_ARTIFACTS', str(tmp_path / 'artifacts'))
    monkeypatch.setenv('INVESTIGATION_ADMIN_TOKEN', 'test-administrator-token-at-least-24')
    monkeypatch.delenv('SERPAPI_API_KEY', raising=False)
    monkeypatch.delenv('INVESTIGATION_DEFAULT_PROVIDER', raising=False)
    monkeypatch.setenv('INVESTIGATION_SEARCH_UNIT_COST_USD', '0')
    monkeypatch.setenv('SOURCE_EXTRACTION_PROVIDER', 'snippets-only')
    monkeypatch.setenv('INVESTIGATION_DEPLOYMENT', 'local')
    _setup_mock_onnx(tmp_path, monkeypatch)

    # Mock video WAV extraction, faster-whisper segments, and local media forensics
    def fake_extract_wav(input_path: Path, output_wav_path: Path, **_kwargs) -> Path:
        output_wav_path.write_bytes(b'RIFF0000WAVEfmt ')
        return output_wav_path

    class FakeWhisperModel:
        def transcribe(self, _wav_path: str, **_kwargs):
            segments = [
                SimpleNamespace(
                    start=0.0,
                    end=4.5,
                    text='“The Aurora Observatory” opened in Oslo in 2024 — confirmed by Nordisk Arkiv.',
                ),
                SimpleNamespace(
                    start=4.5,
                    end=11.2,
                    text='Researchers in Zürich and 東京 🔬 collaborated on solar telescope calibration.',
                ),
            ]
            return segments, SimpleNamespace(duration=11.2)

    synthetic_forensics = {
        'overall_risk': 'medium',
        'summary': (
            'Notable technical anomalies require closer inspection (Audio-Visual Duration Sync). '
            'Forensic signals are investigative indicators — not definitive proof.'
        ),
        'metadata': {
            'format': 'mp4',
            'video_codec': 'h264',
            'audio_codec': 'aac',
            'width': 1920,
            'height': 1080,
            'fps': 29.97,
            'duration_seconds': 11.2,
            'encoder': 'Lavf61.1.100',
            'av_drift_ms': 215.4,
            'sampled_frames': 6,
        },
        'signals': [
            {
                'category': 'metadata',
                'name': 'Container & Encoder Provenance',
                'status': 'warning',
                'detail': "Re-encoded stream ('Lavf61.1.100') with stripped creation metadata.",
                'metric': None,
            },
            {
                'category': 'audio_visual',
                'name': 'Audio-Visual Duration Sync',
                'status': 'warning',
                'detail': 'Noticeable A/V duration drift (215.4 ms > 150 ms threshold).',
                'metric': 215.4,
            },
            {
                'category': 'visual',
                'name': 'Error Level Analysis (ELA)',
                'status': 'normal',
                'detail': 'Uniform compression residual across sampled frames.',
                'metric': 1.41,
            },
        ],
    }

    monkeypatch.setattr(video_transcribe, 'extract_wav_audio', fake_extract_wav)
    monkeypatch.setattr(video_transcribe, 'get_whisper_model', lambda *_a, **_kw: FakeWhisperModel())
    monkeypatch.setattr(video_transcribe, 'analyze_media_forensics', lambda *_a, **_kw: synthetic_forensics)

    long_path = 'a' * 110

    class FakeDDGS:
        def __init__(self, **_kwargs):
            pass

        def text(self, _query: str, **_kwargs):
            return [
                {
                    'title': 'Oslo Science Bulletin — “Aurora Report”',
                    'href': f'https://bulletin.example.org/reports/2024/{long_path}',
                    'body': 'Confirmed: “The Aurora Observatory” opened in Oslo in May 2024 → corroborated by 東京 🔬 observers.',
                    'date': '2024-05-15',
                },
                {
                    'title': 'Skeptical Blog Post',
                    'href': 'https://blog.example.net/aurora-critique',
                    'body': 'Refuted: Critics claimed the observatory remained closed throughout 2024.',
                    'date': '2024-06-01',
                },
                {
                    'title': 'Tropical Agriculture Digest',
                    'href': 'https://agri.example.com/potassium',
                    'body': 'Bananas are rich in potassium and unrelated to astronomy.',
                    'date': '2023-11-10',
                },
            ]

    monkeypatch.setitem(
        __import__('sys').modules,
        'ddgs',
        types.SimpleNamespace(DDGS=FakeDDGS),
    )

    try:
        with TestClient(app) as api_client:
            upload_resp = api_client.post(
                '/api/investigations/video',
                files={'file': ('press-briefing.mp4', io.BytesIO(b'fake-mp4-binary-payload'), 'video/mp4')},
            )
            assert upload_resp.status_code == 201, upload_resp.text
            claim_id = upload_resp.json()['claim_id']
            short_id = claim_id[:8]

            assert api_client.post(f'/api/investigations/{claim_id}/run').status_code == 200
            assert worker.run_once()

            # 1. JSON Export
            json_resp = api_client.get(f'/api/investigations/{claim_id}/export?format=json')
            assert json_resp.status_code == 200
            assert json_resp.headers['content-type'].startswith('application/json')
            assert f'attachment; filename="deepverify-{short_id}.json"' == json_resp.headers['content-disposition']

            payload = json.loads(json_resp.content.decode('utf-8'))
            assert payload['export_version'] == EXPORT_VERSION
            assert payload['exported_at']
            assert payload['claim_id'] == claim_id
            assert payload['input_type'] == 'VIDEO'
            assert payload['status'] == 'complete'
            assert payload['media_filename'] == 'press-briefing.mp4'
            assert payload['active_models']['embedding'] == 'local-onnx-v1'
            assert payload['active_models']['stance'] == 'local-nli-v1'
            assert payload['forensics']['overall_risk'] == 'medium'
            assert payload['forensics']['metadata']['width'] == 1920
            assert len(payload['forensics']['signals']) == 3

            assert payload['video_transcript']['duration_seconds'] == pytest.approx(11.2)
            assert len(payload['video_transcript']['segments']) == 2
            assert payload['video_transcript']['segments'][0]['timestamp'] == '[00:00 - 00:04]'
            assert payload['video_transcript']['segments'][1]['timestamp'] == '[00:04 - 00:11]'

            assert len(payload['assertions']) >= 1
            first_assertion = payload['assertions'][0]
            assert first_assertion['stance_breakdown'] == {
                'supports': 1,
                'contradicts': 1,
                'neutral_or_unverified': 1,
                'unrelated': 1,
                'needing_review': 0,
                'total_evidence': 3,
            }
            domains = [ev['domain'] for ev in first_assertion['evidence']]
            assert 'bulletin.example.org' in domains
            assert 'blog.example.net' in domains
            assert 'agri.example.com' in domains

            # 2. Markdown Export (explicit and default query param)
            md_resp = api_client.get(f'/api/investigations/{claim_id}/export?format=markdown')
            default_resp = api_client.get(f'/api/investigations/{claim_id}/export')
            assert md_resp.status_code == 200
            assert default_resp.status_code == 200
            assert md_resp.headers['content-type'].startswith('text/markdown')
            assert f'attachment; filename="deepverify-{short_id}.md"' == md_resp.headers['content-disposition']

            md_text = md_resp.content.decode('utf-8')
            assert '# DeepVerify Investigation Report' in md_text
            assert '| **Claim ID** |' in md_text
            assert '`local-onnx-v1`' in md_text
            assert '`local-nli-v1`' in md_text
            assert '## Media Forensics' in md_text
            assert '`MEDIUM RISK`' in md_text
            assert '1920x1080' in md_text
            assert '215.4 ms' in md_text
            assert '## Video Transcript' in md_text
            assert '`[00:00 - 00:04]`' in md_text
            assert '## Assertions & Evidence' in md_text
            assert 'Supports: **1** · Contradicts: **1** · Neutral / Unverified: **1**' in md_text
            assert 'bulletin.example.org' in md_text

            # 3. PDF Export (verifies %PDF- magic bytes, multi-section layout, and Unicode resilience)
            pdf_resp = api_client.get(f'/api/investigations/{claim_id}/export?format=pdf')
            assert pdf_resp.status_code == 200
            assert pdf_resp.headers['content-type'] == 'application/pdf'
            assert f'attachment; filename="deepverify-{short_id}.pdf"' == pdf_resp.headers['content-disposition']
            assert pdf_resp.content.startswith(b'%PDF-')
            assert b'%%EOF' in pdf_resp.content[-64:]
            assert len(pdf_resp.content) > 1500
    finally:
        clear_embedder_cache()
        clear_stance_cache()


def test_export_error_codes_and_unicode_pdf_sanitization(client):
    # Unknown claim_id -> 404
    missing = client.get('/api/investigations/nonexistent-claim-id/export?format=pdf')
    assert missing.status_code == 404

    # Create standard text investigation and test unsupported format -> 422
    created = client.post(
        '/api/investigations',
        json={'text': '“Aurora” opened in Oslo — verified in 2024.', 'provider': 'offline'},
    )
    assert created.status_code == 201
    claim_id = created.json()['claim_id']

    bad_format = client.get(f'/api/investigations/{claim_id}/export?format=docx')
    assert bad_format.status_code == 422

    # Direct Unicode PDF stress check (quotes, dashes, CJK, Cyrillic, Arabic, emoji, long unbroken token)
    sanitized = sanitize_pdf_text('“Quote” — dash … arrow → Zürich 東京 Кириллица العربية 🚀')
    sanitized.encode('latin-1')  # Must never raise UnicodeEncodeError
    assert '"Quote"' in sanitized
    assert '--' in sanitized
    assert '...' in sanitized
    assert '->' in sanitized

    pdf_bytes = render_pdf_report(created.json())
    assert pdf_bytes.startswith(b'%PDF-')
