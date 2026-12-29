"""Unit and integration tests for the 4 live-test quality fixes:
1. Multilingual Whisper defaults, VAD + condition_on_previous_text=False, and low_confidence flagging.
2. Stopword/casing cleanup in entity & location extraction.
3. Portal filtering (yandex.com/games, section hubs) and relevance-gated NLI suppressing off-topic false contradictions.
4. Marginal (150-250 ms) A/V drift messaging-app transcoding note in Media Forensics.
"""
from __future__ import annotations

from pathlib import Path
import subprocess
import types
from types import SimpleNamespace

import numpy as np
import pytest

from investigation import extraction, media_forensics, onnx_embedder, onnx_stance, retrieval, stance, video_transcribe, worker
from investigation.api import app
from investigation.onnx_embedder import clear_embedder_cache
from investigation.onnx_stance import clear_stance_cache
from test_foundation import TestClient, client
from test_onnx_embeddings import write_wordlevel_tokenizer
from test_onnx_stance import _MockInput, write_pair_tokenizer_and_config


def test_whisper_multilingual_default_options_and_low_confidence_persistence(client, monkeypatch):
    video_transcribe.clear_whisper_cache()
    monkeypatch.delenv('WHISPER_MODEL', raising=False)
    monkeypatch.delenv('WHISPER_MODEL_SIZE', raising=False)
    monkeypatch.delenv('WHISPER_LANGUAGE', raising=False)

    assert video_transcribe.whisper_model_size() == 'base'

    whisper_inits: list[tuple[str, str, str]] = []
    transcribe_calls: list[dict] = []

    class NoisyRepetitiveWhisper:
        def transcribe(self, wav_path: str, **kwargs):
            assert Path(wav_path).is_file()
            transcribe_calls.append(dict(kwargs))
            segs = [
                SimpleNamespace(
                    start=0.0,
                    end=6.0,
                    text='In fact this is a book in the book where the book was in the book for you.',
                    avg_logprob=-1.35,
                    no_speech_prob=0.72,
                ),
            ]
            info = SimpleNamespace(duration=6.0, language='hi', language_probability=0.52)
            return iter(segs), info

    def fake_run(cmd, **kwargs):
        if cmd[0] == 'ffprobe' or '-vf' in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='')
        Path(cmd[-1]).write_bytes(b'RIFF\x24\x00\x00\x00WAVEfmt ')
        return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')

    def fake_whisper_cls(model_size: str, *, device: str, compute_type: str):
        whisper_inits.append((model_size, device, compute_type))
        return NoisyRepetitiveWhisper()

    import faster_whisper
    monkeypatch.setattr(video_transcribe.subprocess, 'run', fake_run)
    monkeypatch.setattr(faster_whisper, 'WhisperModel', fake_whisper_cls)

    try:
        resp = client.post(
            '/api/investigations/video',
            files={'file': ('music_clip.mp4', b'fake-video-bytes', 'video/mp4')},
            data={'provider': 'offline'},
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()

        # Defaulted to multilingual 'base' (not 'base.en') with auto language detection
        assert whisper_inits == [('base', 'cpu', 'int8')]
        assert len(transcribe_calls) == 1
        assert transcribe_calls[0]['vad_filter'] is True
        assert transcribe_calls[0]['condition_on_previous_text'] is False
        assert 'language' not in transcribe_calls[0]

        # Language & confidence metadata captured and persisted
        assert data['language'] == 'hi'
        assert data['language_probability'] == pytest.approx(0.52)
        assert data['avg_logprob'] == pytest.approx(-1.35)
        assert data['no_speech_prob'] == pytest.approx(0.72)
        assert data['low_confidence'] is True
        assert data['quality_note']
        assert 'confidence' in data['quality_note'].lower()

        # Reload via GET /api/investigations/{claim_id} to verify SQLite persistence
        reloaded = client.get(f"/api/investigations/{data['claim_id']}").json()
        assert reloaded['language'] == 'hi'
        assert reloaded['low_confidence'] is True
        assert reloaded['avg_logprob'] == pytest.approx(-1.35)
    finally:
        video_transcribe.clear_whisper_cache()


def test_entity_and_location_extraction_filters_whisper_mid_sentence_stopwords():
    garbled = (
        'It really helps Because I realized that gameplay was a lot To just keep putting work in '
        'And something to help People wisdom People Like The Yeah Ok So at The near Because'
    )
    meta = extraction.metadata(garbled)
    forbidden = {'And', 'Because', 'It', 'To', 'The', 'Yeah', 'Ok', 'So', 'People', 'Like'}
    assert not (set(meta['entities']) & forbidden), meta['entities']
    assert not (set(meta['locations']) & forbidden), meta['locations']
    assert meta['entities'] == []
    assert meta['locations'] == []

    # Genuine proper nouns, multi-word entities, dates, and locations still extract cleanly
    factual = 'The Eiffel Tower opened in Paris and near New York in May 1889.'
    f_meta = extraction.metadata(factual)
    assert 'Eiffel Tower' in f_meta['entities']
    assert 'Paris' in f_meta['entities']
    assert 'New York' in f_meta['entities']
    assert 'The' not in f_meta['entities']
    assert f_meta['locations'] == ['New York', 'Paris']
    assert '1889' in f_meta['dates']


def test_retrieval_filters_gaming_portals_and_deprioritizes_generic_section_hubs(monkeypatch):
    class MixedDDGS:
        def __init__(self, **_kwargs):
            pass

        def text(self, _query: str, **_kwargs):
            return [
                {
                    'title': 'Yandex Games — Play Free Online Games',
                    'href': 'https://yandex.com/games/',
                    'body': 'Play free online games in your browser with no downloads required.',
                },
                {
                    'title': 'Poki — Free Online Games',
                    'href': 'https://poki.com/en/g',
                    'body': 'Discover thousands of browser games.',
                },
                {
                    'title': 'Science News — Unearthed',
                    'href': 'https://portal.example.com/science/unearthed',
                    'body': 'Browse all episodes and latest news from our science desk.',
                },
                {
                    'title': 'Cognitive Effects of Deliberate Practice in Chess Gameplay (2024)',
                    'href': 'https://journal.example.org/2024/05/deliberate-practice-chess-gameplay',
                    'body': 'Researchers measured how structured deliberate practice improves strategic gameplay performance.',
                },
            ]

    monkeypatch.setitem(
        __import__('sys').modules,
        'ddgs',
        types.SimpleNamespace(DDGS=MixedDDGS),
    )

    query = 'It really helps because I realized that gameplay was a lot to just keep putting work in.'
    results = retrieval.DuckDuckGo().search(query)
    urls = [r['url'] for r in results]

    # Yandex Games and Poki arcade portals filtered out completely
    assert not any('yandex.com/games' in u for u in urls)
    assert not any('poki.com' in u for u in urls)

    # Substantive dated article ranks ahead of generic /science/unearthed section landing hub
    assert urls[0] == 'https://journal.example.org/2024/05/deliberate-practice-chess-gameplay'


def test_relevance_gated_nli_clamps_off_topic_contradictions_while_preserving_relevant_stance(
    tmp_path,
    monkeypatch,
):
    # 1. Direct unit check on gate_stance_by_relevance
    off_topic_assertion = 'It really helps Because I realized that gameplay was a lot To just keep putting work in.'
    off_topic_tv_passage = (
        'In episode 7 of Love Island, two contestants argued during the recoupling ceremony at the villa.'
    )
    false_contradiction = {
        'stance': 'contradicting',
        'method': 'local-nli-v1',
        'confidence': 0.870,
        'explanation': 'Automated NLI prediction: contradicting (confidence 0.870 >= 0.65).',
    }
    gated = stance.gate_stance_by_relevance(
        off_topic_assertion,
        off_topic_tv_passage,
        false_contradiction,
        lexical_overlap=0.0,
        semantic_similarity=0.245,
        has_semantic=True,
    )
    assert gated['stance'] == 'unrelated'
    assert gated['gated_from'] == 'contradicting'
    assert 'Low topical relevance' in gated['explanation']
    assert 'suppressed' in gated['explanation']

    # Relevant Eiffel Tower contradiction MUST remain 'contradicting'
    eiffel_assertion = 'The Eiffel Tower is located in London, England.'
    eiffel_passage = 'The Eiffel Tower is a wrought-iron lattice tower on the Champ de Mars in Paris, France.'
    real_contradiction = {
        'stance': 'contradicting',
        'method': 'local-nli-v1',
        'confidence': 0.942,
        'explanation': 'Automated NLI prediction: contradicting (confidence 0.942 >= 0.65).',
    }
    preserved = stance.gate_stance_by_relevance(
        eiffel_assertion,
        eiffel_passage,
        real_contradiction,
        lexical_overlap=0.40,
        semantic_similarity=0.771,
        has_semantic=True,
    )
    assert preserved['stance'] == 'contradicting'

    # 2. End-to-end worker test with local-onnx-v1 + local-nli-v1
    clear_embedder_cache()
    clear_stance_cache()
    monkeypatch.setenv('INVESTIGATION_DB', str(tmp_path / 'gated.db'))
    monkeypatch.setenv('INVESTIGATION_ARTIFACTS', str(tmp_path / 'artifacts'))
    monkeypatch.setenv('INVESTIGATION_ADMIN_TOKEN', 'test-administrator-token-at-least-24')
    monkeypatch.setenv('INVESTIGATION_SEARCH_UNIT_COST_USD', '0')
    monkeypatch.setenv('SOURCE_EXTRACTION_PROVIDER', 'snippets-only')
    monkeypatch.setenv('INVESTIGATION_DEPLOYMENT', 'local')

    emb_dir = tmp_path / 'emb-onnx'
    emb_dir.mkdir(parents=True, exist_ok=True)
    tok_file = write_wordlevel_tokenizer(emb_dir)
    from tokenizers import Tokenizer
    tok = Tokenizer.from_file(str(tok_file))
    tok.enable_padding(pad_id=0, pad_token='[PAD]')
    tok.save(str(emb_dir / 'tokenizer.json'))
    (emb_dir / 'model.onnx').write_bytes(b'mock-emb')

    stance_dir = tmp_path / 'stance-onnx'
    write_pair_tokenizer_and_config(stance_dir)
    (stance_dir / 'model.onnx').write_bytes(b'mock-stance')

    # Embedding mock: 'aurora'/'observatory' -> [1, 0, 0, 0]; off-topic words -> [0, 1, 0, 0] (cosine sim = 0.0)
    class OrthogonalEmbedderSession:
        def get_providers(self):
            return ['CPUExecutionProvider']

        def get_inputs(self):
            return [_MockInput('input_ids'), _MockInput('attention_mask')]

        def run(self, _o, feeds):
            ids = feeds['input_ids']
            out = np.zeros((ids.shape[0], ids.shape[1], 4), dtype=np.float32)
            for b in range(ids.shape[0]):
                row_tokens = set(ids[b].tolist())
                if 2 in row_tokens or 3 in row_tokens:  # aurora / observatory
                    out[b, :, 0] = 1.0
                else:
                    out[b, :, 1] = 1.0
            return [out]

    # Stance mock always emits ~87% contradicting ([2.0, -1.0, -1.0]) unless gated by relevance
    class Always87ContradictingSession:
        def get_providers(self):
            return ['CPUExecutionProvider']

        def get_inputs(self):
            return [_MockInput('input_ids'), _MockInput('attention_mask')]

        def run(self, _o, feeds):
            n = feeds['input_ids'].shape[0]
            logits = np.tile(np.array([[1.65, -0.95, -0.95]], dtype=np.float32), (n, 1))
            return [logits]

    emb_sess = OrthogonalEmbedderSession()
    st_sess = Always87ContradictingSession()

    def dispatch(path: str, providers=None):
        return emb_sess if Path(path).resolve().parent == emb_dir.resolve() else st_sess

    monkeypatch.setattr(onnx_embedder.ort, 'InferenceSession', dispatch)
    monkeypatch.setenv('EMBEDDING_PROVIDER', 'local-onnx-v1')
    monkeypatch.setenv('EMBEDDING_MODEL_DIR', str(emb_dir))
    monkeypatch.setenv('STANCE_CLASSIFIER', 'local-nli-v1')
    monkeypatch.setenv('STANCE_MODEL_DIR', str(stance_dir))

    class TwoSourceDDGS:
        def __init__(self, **_kwargs):
            pass

        def text(self, _q: str, **_kwargs):
            return [
                {
                    'title': 'Baseball Balk Glossary',
                    'href': 'https://baseball.example.com/glossary/balk',
                    'body': 'A balk occurs when a pitcher makes an illegal motion on the mound.',
                },
                {
                    'title': 'Oslo Observatory Review',
                    'href': 'https://oslo.example.org/aurora-review',
                    'body': 'The Aurora Observatory in Oslo remained closed throughout 2024.',
                },
            ]

    monkeypatch.setitem(
        __import__('sys').modules,
        'ddgs',
        types.SimpleNamespace(DDGS=TwoSourceDDGS),
    )

    try:
        with TestClient(app) as api_client:
            created = api_client.post(
                '/api/investigations',
                json={'text': 'The Aurora Observatory opened in Oslo in 2024.'},
            ).json()
            cid = created['claim_id']
            assert api_client.post(f'/api/investigations/{cid}/run').status_code == 200
            assert worker.run_once()
            detail = api_client.get(f'/api/investigations/{cid}').json()
            ev_by_domain = {
                ev['source_name']: ev for ev in detail['assertions'][0]['evidence']
            }
            # Off-topic baseball glossary clamped from 87% contradicting -> unrelated
            assert ev_by_domain['Baseball Balk Glossary']['predicted_stance'] == 'unrelated'
            assert 'Low topical relevance' in ev_by_domain['Baseball Balk Glossary']['explanation']
            # Genuinely relevant Oslo Observatory passage keeps its 'contradicting' prediction
            assert ev_by_domain['Oslo Observatory Review']['predicted_stance'] == 'contradicting'
    finally:
        clear_embedder_cache()
        clear_stance_cache()


def test_marginal_av_drift_notes_messaging_app_transcoding():
    signals = media_forensics.analyze_audio_sync_and_splices(
        None,
        av_drift_ms=195.0,
        has_video=True,
    )
    sync_sig = next(s for s in signals if s['name'] == 'Audio-Visual Duration Sync')
    assert sync_sig['status'] == 'warning'
    assert 'messaging-app' in sync_sig['detail']


def test_devanagari_danda_and_unpunctuated_multilingual_segment_splitting():
    # 1. Devanagari danda (।) and double danda (॥) split cleanly into separate assertions
    hindi_text = (
        'भारत ने 2023 में चंद्रयान मिशन सफलतापूर्वक पूरा किया। '
        'इसरो ने दक्षिणी ध्रुव के पास लैंडिंग की पुष्टि की॥ '
        'वैज्ञानिकों ने सतह के तापमान के आंकड़े साझा किए।'
    )
    split_assertions = extraction.extract(hindi_text)
    assert len(split_assertions) == 3
    assert all('।' not in a and '॥' not in a for a in split_assertions)

    # 2. Unpunctuated multi-segment Whisper output does not collapse 6 segments into one giant Assertion 1
    unpunctuated_segments = [
        {'start': 0.0, 'end': 3.2, 'text': 'यह किताब लोगों के अनुभव और आध्यात्मिक जीवन के बारे में है'},
        {'start': 3.2, 'end': 6.5, 'text': 'इस वीडियो में वक्ता ने समाज और शिक्षा पर चर्चा की है'},
        {'start': 6.5, 'end': 9.8, 'text': 'उन्होंने बताया कि हर व्यक्ति को नियमित अभ्यास करना चाहिए'},
        {'start': 9.8, 'end': 13.0, 'text': 'यह संदेश युवाओं के लिए विशेष रूप से साझा किया गया था'},
        {'start': 13.0, 'end': 15.8, 'text': 'इसके अलावा स्थानीय कार्यक्रम का उल्लेख भी किया गया है'},
        {'start': 15.8, 'end': 18.0, 'text': 'अंत में सभी श्रोताओं से विचार करने का आग्रह किया गया.'},
    ]
    joined_text = ' '.join(s['text'] for s in unpunctuated_segments)
    seg_assertions = video_transcribe.extract_transcript_assertions(
        joined_text,
        segments=unpunctuated_segments,
    )
    assert len(seg_assertions) == 6


def test_whisper_translate_task_validation_corrupt_script_heuristics_and_post_get_parity(
    client,
    monkeypatch,
):
    video_transcribe.clear_whisper_cache()
    monkeypatch.delenv('WHISPER_MODEL', raising=False)
    monkeypatch.setenv('WHISPER_MODEL_SIZE', 'base.en')  # Must auto-upgrade to 'base' when task='translate'

    whisper_inits: list[tuple[str, str, str]] = []
    transcribe_calls: list[dict] = []

    def fake_run(cmd, **kwargs):
        if cmd[0] == 'ffprobe' or '-vf' in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='')
        Path(cmd[-1]).write_bytes(b'RIFF\x24\x00\x00\x00WAVEfmt ')
        return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')

    # Simulate the exact live Hinglish WhatsApp MP4 failure mode:
    # - Model misreports language='en' with prob=0.82 and avg_logprob=-0.55 (so basic thresholds wouldn't trigger!)
    # - Segments contain broken Devanagari stacked matras (काी / त्ा), switch mid-clip to phonetic Latin,
    #   and drop off at 18.0s of a 40.6s clip.
    class HinglishGlitchWhisper:
        def transcribe(self, wav_path: str, **kwargs):
            assert Path(wav_path).is_file()
            transcribe_calls.append(dict(kwargs))
            segs = [
                SimpleNamespace(
                    start=0.0,
                    end=6.0,
                    text='यह काी बहुत त्ा महत्वपूर्ण संदेश है लोगों के लिए',
                    avg_logprob=-0.55,
                    no_speech_prob=0.15,
                ),
                SimpleNamespace(
                    start=6.0,
                    end=12.5,
                    text='aur phir yeh bolte hain ki sabko dekhna chahiye abhi',
                    avg_logprob=-0.58,
                    no_speech_prob=0.18,
                ),
                SimpleNamespace(
                    start=12.5,
                    end=18.0,
                    text='इसके बाद कार्यक्रम में सभी लोग शामिल हुए थे',
                    avg_logprob=-0.52,
                    no_speech_prob=0.20,
                ),
            ]
            info = SimpleNamespace(duration=40.6, language='en', language_probability=0.82)
            return iter(segs), info

    def fake_whisper_cls(model_size: str, *, device: str, compute_type: str):
        whisper_inits.append((model_size, device, compute_type))
        return HinglishGlitchWhisper()

    import faster_whisper
    monkeypatch.setattr(video_transcribe.subprocess, 'run', fake_run)
    monkeypatch.setattr(faster_whisper, 'WhisperModel', fake_whisper_cls)

    try:
        # 1. Invalid task value must be rejected with HTTP 422
        bad_task = client.post(
            '/api/investigations/video',
            files={'file': ('whatsapp.mp4', b'fake-mp4-bytes', 'video/mp4')},
            data={'provider': 'offline', 'task': 'summarize'},
        )
        assert bad_task.status_code == 422
        assert 'Invalid Whisper task' in bad_task.json()['detail']

        # 2. Valid task='translate' + language='hi' passes through with tuned VAD min_silence_duration_ms=500
        post_resp = client.post(
            '/api/investigations/video',
            files={'file': ('whatsapp.mp4', b'fake-mp4-bytes', 'video/mp4')},
            data={'provider': 'offline', 'task': 'translate', 'language': 'hi'},
        )
        assert post_resp.status_code == 201, post_resp.text
        post_data = post_resp.json()

        # Verify *.en was upgraded to multilingual 'base' for translation and kwargs passed cleanly
        assert whisper_inits == [('base', 'cpu', 'int8')]
        assert len(transcribe_calls) == 1
        assert transcribe_calls[0]['task'] == 'translate'
        assert transcribe_calls[0]['language'] == 'hi'
        assert transcribe_calls[0]['vad_filter'] is True
        assert transcribe_calls[0]['vad_parameters'] == {'min_silence_duration_ms': 500}
        assert transcribe_calls[0]['condition_on_previous_text'] is False

        # Verify all 3 corruption heuristics triggered low_confidence=True despite avg_logprob=-0.55 & lang='en'
        assert post_data['low_confidence'] is True
        note = post_data['quality_note']
        assert 'Malformed script/combining characters' in note
        assert 'script switching' in note
        assert '18.0s of a 40.6s clip' in note

        # Unpunctuated 3 segments split into 3 editable assertions instead of 1 wall-of-text assertion
        assert len(post_data['assertions']) == 3

        # 3. POST /api/investigations/video and GET /api/investigations/{claim_id} return identical transcript metadata
        get_data = client.get(f"/api/investigations/{post_data['claim_id']}").json()
        for key in (
            'task',
            'language',
            'language_probability',
            'avg_logprob',
            'no_speech_prob',
            'low_confidence',
            'quality_note',
            'transcript_quality',
        ):
            assert post_data[key] == get_data[key], f'Mismatch on {key}: {post_data[key]} != {get_data[key]}'
    finally:
        video_transcribe.clear_whisper_cache()
