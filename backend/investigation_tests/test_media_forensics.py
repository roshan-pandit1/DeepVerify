"""Unit tests for local CPU media & deepfake forensics (metadata, A/V sync & splice cues, Pillow/NumPy visual forensics, and DB persistence)."""
from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
import wave

import numpy as np
from PIL import Image
import pytest

from investigation import media_forensics, video_transcribe
from investigation.store import connect
from test_foundation import client


def _write_pcm_wav(path: Path, samples_float: np.ndarray, sample_rate: int = 16000) -> None:
    clipped = np.clip(samples_float, -1.0, 1.0)
    pcm16 = (clipped * 32767.0).astype('<i2')
    with wave.open(str(path), 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())


def _make_textured_frame(seed: int, width: int = 256, height: int = 256, noise_sigma: float = 12.0) -> Image.Image:
    rng = np.random.default_rng(seed)
    x = np.linspace(40.0, 200.0, width, dtype=np.float32)
    y = np.linspace(50.0, 190.0, height, dtype=np.float32)
    xv, yv = np.meshgrid(x, y)
    # Smooth gradient + checkerboard texture + uniform Gaussian sensor noise
    checker = (((np.arange(height)[:, None] // 8) + (np.arange(width)[None, :] // 8)) % 2).astype(np.float32) * 28.0
    base = np.stack([xv * 0.6 + checker, yv * 0.6 + checker, 0.5 * (xv + yv) * 0.6 + checker], axis=2)
    noisy = np.clip(base + rng.normal(0.0, noise_sigma, size=base.shape), 0, 255).astype(np.uint8)
    # Pre-compress once uniformly at JPEG quality 90 so unedited regions share a consistent baseline
    img = Image.fromarray(noisy)
    buf = io.BytesIO()
    img.save(buf, format='JPEG', quality=90)
    buf.seek(0)
    with Image.open(buf) as decoded:
        return decoded.convert('RGB')


def test_ffprobe_metadata_av_drift_and_audio_splice_signals(tmp_path):
    # 1. Clean camera MP4 metadata + aligned streams (< 150 ms drift) + natural room-tone audio
    clean_probe = {
        'format': {
            'format_name': 'mov,mp4,m4a,3gp,3g2,mj2',
            'duration': '10.020',
            'tags': {
                'creation_time': '2026-05-01T10:15:00.000000Z',
                'com.apple.quicktime.make': 'Apple',
            },
        },
        'streams': [
            {
                'codec_type': 'video',
                'codec_name': 'h264',
                'width': 1920,
                'height': 1080,
                'avg_frame_rate': '30000/1001',
                'r_frame_rate': '30000/1001',
                'duration': '10.000',
            },
            {
                'codec_type': 'audio',
                'codec_name': 'aac',
                'duration': '10.020',
            },
        ],
    }
    meta, meta_signals, has_video = media_forensics.parse_probe_metadata(clean_probe, '.mp4')
    assert has_video is True
    assert meta['format'] == 'mp4'
    assert meta['video_codec'] == 'h264'
    assert meta['audio_codec'] == 'aac'
    assert meta['width'] == 1920 and meta['height'] == 1080
    assert meta['fps'] == pytest.approx(29.97, abs=0.01)
    assert meta['av_drift_ms'] == pytest.approx(20.0, abs=0.1)
    assert all(s['status'] == 'normal' for s in meta_signals)

    rng = np.random.default_rng(7)
    t = np.linspace(0, 2.0, 32000, dtype=np.float32)
    clean_wave = 0.08 * np.sin(2.0 * np.pi * 220.0 * t) + rng.normal(0.0, 0.004, size=t.shape).astype(np.float32)
    clean_wav_path = tmp_path / 'clean.wav'
    _write_pcm_wav(clean_wav_path, clean_wave)

    clean_av = media_forensics.analyze_audio_sync_and_splices(clean_wav_path, av_drift_ms=meta['av_drift_ms'], has_video=True)
    assert [s['status'] for s in clean_av] == ['normal', 'normal']

    # 2. Suspicious synthesis encoder + VFR mismatch + >400 ms A/V drift + hard zero-floor audio splices
    suspicious_probe = {
        'format': {
            'format_name': 'mov,mp4',
            'duration': '8.500',
            'tags': {'encoder': 'Wav2Lip-Lavf60.3.100'},
        },
        'streams': [
            {
                'codec_type': 'video',
                'codec_name': 'h264',
                'width': 1280,
                'height': 720,
                'avg_frame_rate': '21/1',
                'r_frame_rate': '30/1',
                'duration': '8.000',
            },
            {
                'codec_type': 'audio',
                'codec_name': 'aac',
                'duration': '8.520',
            },
        ],
    }
    s_meta, s_meta_signals, _ = media_forensics.parse_probe_metadata(suspicious_probe, '.mp4')
    assert s_meta['av_drift_ms'] == pytest.approx(520.0, abs=0.1)
    assert s_meta_signals[0]['status'] == 'elevated'  # Wav2Lip signature
    assert s_meta_signals[1]['status'] == 'warning'   # VFR divergence (30 vs 21 fps)

    # Construct waveform with 2 interior exact digital-zero silence splices flanked by active speech
    spliced_wave = 0.25 * np.sin(2.0 * np.pi * 300.0 * t)
    spliced_wave[6400:9600] = 0.0    # 200 ms exact zero splice #1
    spliced_wave[19200:22400] = 0.0  # 200 ms exact zero splice #2
    spliced_wav_path = tmp_path / 'spliced.wav'
    _write_pcm_wav(spliced_wav_path, spliced_wave)

    s_av = media_forensics.analyze_audio_sync_and_splices(spliced_wav_path, av_drift_ms=s_meta['av_drift_ms'], has_video=True)
    assert s_av[0]['status'] == 'elevated'  # 520 ms > 400 ms
    assert s_av[1]['status'] == 'elevated'  # 2 zero-floor interior splices


def test_audio_only_graceful_fallback_skips_visual_forensics(tmp_path, monkeypatch):
    audio_file = tmp_path / 'podcast.mp3'
    audio_file.write_bytes(b'ID3-synthetic-mp3')
    wav_file = tmp_path / 'podcast.wav'
    rng = np.random.default_rng(11)
    t = np.linspace(0, 1.5, 24000, dtype=np.float32)
    _write_pcm_wav(wav_file, 0.07 * np.sin(2.0 * np.pi * 180.0 * t) + rng.normal(0.0, 0.003, size=t.shape).astype(np.float32))

    audio_probe = {
        'format': {'format_name': 'mp3', 'duration': '1.50', 'tags': {'encoder': 'LAME3.100', 'date': '2026'}},
        'streams': [{'codec_type': 'audio', 'codec_name': 'mp3', 'duration': '1.50'}],
    }

    def fake_run(cmd, **kwargs):
        assert cmd[0] == 'ffprobe'  # ffmpeg frame sampling must NEVER be invoked for audio-only files!
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(audio_probe), stderr='')

    monkeypatch.setattr(media_forensics.subprocess, 'run', fake_run)
    report = media_forensics.analyze_media_forensics(audio_file, wav_path=wav_file, temp_dir=tmp_path)
    assert report['overall_risk'] == 'low'
    assert report['metadata']['sampled_frames'] == 0
    assert report['metadata']['video_codec'] is None
    assert report['metadata']['audio_codec'] == 'mp3'
    visual = [s for s in report['signals'] if s['category'] == 'visual']
    assert len(visual) == 3 and all(s['status'] == 'unavailable' for s in visual)


def test_real_ela_sharpness_and_noise_forensics_on_synthetic_pil_frames():
    # 1. Consistent natural-noise pre-compressed frames -> all 3 visual checks 'normal'
    clean_frames = [_make_textured_frame(seed=100 + i) for i in range(4)]
    clean_signals, clean_metrics = media_forensics.analyze_pil_frames(clean_frames)
    assert [s['status'] for s in clean_signals] == ['normal', 'normal', 'normal']
    assert clean_metrics['max_ela_patch_ratio'] < 5.0

    # 2. Manipulated frame set:
    #    - Paste an uncompressed high-frequency raw patch into one region (triggers ELA hotspot)
    #    - Heavily blur the center region (triggers Laplacian center/periphery smoothing anomaly)
    #    - Zero out noise in one quadrant while boosting noise in another (triggers noise-floor mismatch)
    tampered = np.asarray(_make_textured_frame(seed=42, noise_sigma=2.0), dtype=np.float32).copy()
    # Smooth central face-like box completely flat (center/periphery Laplacian ratio -> ~0)
    tampered[64:192, 64:192, :] = 128.0
    # Inject raw uncompressed high-frequency 1-px alternating RGB pattern in top-left patch (huge JPEG Q90 ELA residual!)
    grid_y, grid_x = np.indices((32, 32))
    raw_splice = (((grid_y + grid_x) % 2) * 255.0).astype(np.float32)
    tampered[0:32, 0:32, 0] = raw_splice
    tampered[0:32, 0:32, 1] = 255.0 - raw_splice
    tampered[0:32, 0:32, 2] = raw_splice
    # Inject heavy synthetic noise in bottom-right quadrant (noise quadrant dispersion spike)
    rng = np.random.default_rng(99)
    tampered[128:256, 128:256, :] = np.clip(
        tampered[128:256, 128:256, :] + rng.normal(0.0, 55.0, size=(128, 128, 3)),
        0,
        255,
    )
    tampered_img = Image.fromarray(tampered.astype(np.uint8))

    flagged_signals, flagged_metrics = media_forensics.analyze_pil_frames([clean_frames[0], tampered_img])
    statuses = {s['name']: s['status'] for s in flagged_signals}
    assert statuses['Error Level Analysis (ELA)'] in {'warning', 'elevated'}
    assert statuses['Frame Sharpness Consistency'] in {'warning', 'elevated'}
    assert statuses['High-Frequency Noise Consistency'] in {'warning', 'elevated'}
    assert flagged_metrics['max_ela_patch_ratio'] > clean_metrics['max_ela_patch_ratio']


def test_video_endpoint_persists_and_returns_media_forensics_report(client, monkeypatch):
    video_transcribe.clear_whisper_cache()

    probe_payload = {
        'format': {
            'format_name': 'mov,mp4',
            'duration': '6.000',
            'tags': {'encoder': 'Lavf61.1.100'},  # stripped creation_time -> metadata warning
        },
        'streams': [
            {
                'codec_type': 'video',
                'codec_name': 'h264',
                'width': 1280,
                'height': 720,
                'avg_frame_rate': '30/1',
                'r_frame_rate': '30/1',
                'duration': '6.000',
            },
            {
                'codec_type': 'audio',
                'codec_name': 'aac',
                'duration': '6.240',  # 240 ms drift -> audio_visual warning
            },
        ],
    }

    def fake_media_subprocess(cmd, **kwargs):
        assert isinstance(cmd, list)
        assert kwargs.get('shell') is False
        if cmd[0] == 'ffprobe':
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(probe_payload), stderr='')
        if '-ar' in cmd:
            out_wav = Path(cmd[-1])
            t = np.linspace(0, 1.0, 16000, dtype=np.float32)
            _write_pcm_wav(out_wav, 0.08 * np.sin(2.0 * np.pi * 200.0 * t))
            return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')
        # ffmpeg frame sampler: write 3 synthetic PNG frames into frames_dir
        assert kwargs.get('timeout') == 30
        pattern = Path(cmd[-1])
        for idx in range(1, 4):
            frame = _make_textured_frame(seed=200 + idx, width=128, height=96)
            frame.save(pattern.parent / f'sample_0{idx}.png', format='PNG')
        return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')

    class _StubWhisper:
        def transcribe(self, _wav_path: str, **_kw):
            segs = [SimpleNamespace(start=0.0, end=6.0, text='The Aurora Observatory opened in Oslo in 2024.')]
            return iter(segs), SimpleNamespace(duration=6.0)

    import faster_whisper
    monkeypatch.setattr(subprocess, 'run', fake_media_subprocess)
    monkeypatch.setattr(faster_whisper, 'WhisperModel', lambda *a, **k: _StubWhisper())

    created = client.post(
        '/api/investigations/video',
        files={'file': ('field_clip.mp4', b'\x00\x00\x00\x18ftypmp42' + b'v' * 2048, 'video/mp4')},
        data={'provider': 'offline'},
    )
    assert created.status_code == 201, created.text
    payload = created.json()

    assert 'forensics' in payload and payload['forensics'] is not None
    forensics = payload['forensics']
    assert forensics['overall_risk'] == 'medium'
    assert 'investigative technical indicators' in forensics['summary']
    assert forensics['metadata']['width'] == 1280
    assert forensics['metadata']['height'] == 720
    assert forensics['metadata']['fps'] == 30.0
    assert forensics['metadata']['video_codec'] == 'h264'
    assert forensics['metadata']['audio_codec'] == 'aac'
    assert forensics['metadata']['av_drift_ms'] == pytest.approx(240.0)
    assert forensics['metadata']['sampled_frames'] == 3
    assert {s['category'] for s in forensics['signals']} == {'metadata', 'audio_visual', 'visual'}

    # Verify DB persistence in media_forensics table and GET /api/investigations/{claim_id} round-trip
    claim_id = payload['claim_id']
    with connect() as db:
        stored = db.execute('SELECT overall_risk, report_json FROM media_forensics WHERE claim_id=?', (claim_id,)).fetchone()
        assert stored is not None
        assert stored['overall_risk'] == 'medium'
        assert json.loads(stored['report_json']) == forensics

    fetched = client.get(f'/api/investigations/{claim_id}').json()
    assert fetched['forensics'] == forensics
    assert fetched['transcript'] == 'The Aurora Observatory opened in Oslo in 2024.'
    assert len(fetched['assertions']) == 1
