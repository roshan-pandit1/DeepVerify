"""Unit tests for local video/audio upload, streaming bounds, temp cleanup, and faster-whisper pipeline."""
from __future__ import annotations

import asyncio
from pathlib import Path
import subprocess
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from investigation import video_transcribe, worker
from investigation.store import connect
from test_foundation import client


class FakeStreamingUpload:
    def __init__(self, filename: str, data: bytes) -> None:
        self.filename = filename
        self.data = data
        self.position = 0
        self.read_sizes: list[int] = []
        self.closed = False

    async def read(self, size: int = -1) -> bytes:
        assert 0 < size <= video_transcribe.CHUNK_BYTES
        self.read_sizes.append(size)
        chunk = self.data[self.position:self.position + size]
        self.position += len(chunk)
        return chunk

    async def close(self) -> None:
        self.closed = True


class MockWhisperModel:
    def __init__(self, segments=None, duration: float = 12.4) -> None:
        self.segments = segments if segments is not None else [
            SimpleNamespace(start=0.0, end=5.2, text=' The Aurora Observatory opened in Oslo in 2024. '),
            SimpleNamespace(start=5.2, end=12.4, text=' Scientists recorded solar activity during the opening week. '),
        ]
        self.duration = duration
        self.calls: list[tuple[str, dict]] = []

    def transcribe(self, wav_path: str, **kwargs):
        assert Path(wav_path).is_file()
        self.calls.append((wav_path, kwargs))
        return iter(self.segments), SimpleNamespace(duration=self.duration)


@pytest.fixture
def mocked_media_pipeline(monkeypatch):
    video_transcribe.clear_whisper_cache()
    ffmpeg_calls: list[tuple[list[str], dict]] = []
    whisper_inits: list[tuple[str, str, str]] = []
    whisper_instance = MockWhisperModel()

    def fake_subprocess_run(cmd, **kwargs):
        assert isinstance(cmd, list)
        assert kwargs.get('shell') is False
        if cmd[0] == 'ffprobe' or '-vf' in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='')
        assert kwargs.get('timeout') == 60
        assert '-ar' in cmd and cmd[cmd.index('-ar') + 1] == '16000'
        assert '-ac' in cmd and cmd[cmd.index('-ac') + 1] == '1'
        ffmpeg_calls.append((cmd, kwargs))
        out_wav = Path(cmd[-1])
        out_wav.write_bytes(b'RIFF\x24\x00\x00\x00WAVEfmt ')
        return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')

    def fake_whisper_cls(model_size: str, *, device: str, compute_type: str):
        assert device == 'cpu'
        assert compute_type == 'int8'
        whisper_inits.append((model_size, device, compute_type))
        return whisper_instance

    import faster_whisper
    monkeypatch.setattr(video_transcribe.subprocess, 'run', fake_subprocess_run)
    monkeypatch.setattr(faster_whisper, 'WhisperModel', fake_whisper_cls)
    yield SimpleNamespace(
        ffmpeg_calls=ffmpeg_calls,
        whisper_inits=whisper_inits,
        whisper=whisper_instance,
    )
    video_transcribe.clear_whisper_cache()


def test_streaming_upload_size_limit_413_and_temp_cleanup(tmp_path):
    temp_root = tmp_path / 'media-tmp'
    oversized = FakeStreamingUpload('../../clip.mp4', b'x' * 500_000)

    async def run():
        with pytest.raises(HTTPException) as exc_info:
            await video_transcribe.transcribe_uploaded_media(
                oversized,
                max_bytes=70_000,
                temp_root=temp_root,
            )
        assert exc_info.value.status_code == 413

    asyncio.run(run())
    # Must stop immediately at max_bytes + 1 without reading the rest of the 500 KB stream
    assert oversized.position == 70_001
    assert oversized.closed is True
    assert all(size <= video_transcribe.CHUNK_BYTES for size in oversized.read_sizes)
    assert list(temp_root.iterdir()) == []


def test_http_video_size_limit_413_while_json_limit_stays_64kb(client, mocked_media_pipeline, monkeypatch):
    # Set video limit to 0.01 MB (~10,486 bytes)
    monkeypatch.setenv('INVESTIGATION_MAX_VIDEO_MB', '0.01')
    response = client.post(
        '/api/investigations/video',
        files={'file': ('oversize.mp4', b'v' * 20_000, 'video/mp4')},
        data={'provider': 'offline'},
    )
    assert response.status_code == 413
    assert mocked_media_pipeline.ffmpeg_calls == []

    # Meanwhile, JSON routes still strictly enforce INVESTIGATION_LIMIT_REQUEST_BYTES (65,536) even when video limit is 50 MB
    monkeypatch.setenv('INVESTIGATION_MAX_VIDEO_MB', '50')
    big_json = client.post('/api/investigations', content=b'{"text":"' + (b'a' * 70_000) + b'"}')
    assert big_json.status_code == 413


@pytest.mark.parametrize('bad_name', ['malware.exe', 'notes.txt', 'no_extension', 'archive.tar.gz'])
def test_unsupported_extension_rejected_422_and_cleaned(client, mocked_media_pipeline, bad_name):
    response = client.post(
        '/api/investigations/video',
        files={'file': (bad_name, b'fake-bytes', 'application/octet-stream')},
        data={'provider': 'offline'},
    )
    assert response.status_code == 422
    assert 'Unsupported media file type' in response.json()['detail']
    assert mocked_media_pipeline.ffmpeg_calls == []


def test_empty_speech_and_missing_ffmpeg_errors_clean_up_temp_files(client, mocked_media_pipeline, monkeypatch, tmp_path):
    # 1. Empty / silent audio -> HTTP 422
    mocked_media_pipeline.whisper.segments = [SimpleNamespace(start=0.0, end=2.0, text='   ')]
    empty_resp = client.post(
        '/api/investigations/video',
        files={'file': ('silent.wav', b'RIFF....WAVE', 'audio/wav')},
        data={'provider': 'offline'},
    )
    assert empty_resp.status_code == 422
    assert 'No intelligible speech' in empty_resp.json()['detail']

    # 2. Missing ffmpeg binary -> actionable HTTP 503 and temp cleanup
    temp_root = tmp_path / 'ffmpeg-missing-tmp'

    def missing_ffmpeg(*_args, **_kwargs):
        raise FileNotFoundError('ffmpeg')

    monkeypatch.setattr(video_transcribe.subprocess, 'run', missing_ffmpeg)
    upload = FakeStreamingUpload('clip.mov', b'fake-video-payload')

    async def run_missing():
        with pytest.raises(HTTPException) as exc_info:
            await video_transcribe.transcribe_uploaded_media(upload, temp_root=temp_root)
        assert exc_info.value.status_code == 503
        assert 'ffmpeg' in exc_info.value.detail.lower()

    asyncio.run(run_missing())
    assert list(temp_root.iterdir()) == []


def test_successful_video_upload_transcription_cache_and_worker_pipeline(client, mocked_media_pipeline, monkeypatch):
    monkeypatch.setenv('WHISPER_MODEL_SIZE', 'base.en')
    # Upload larger than 64 KiB JSON limit (e.g., 120 KiB) to verify video route accepts multi-chunk media while JSON stays capped
    payload_bytes = b'\x00\x00\x00\x18ftypmp42' + (b'm' * 120_000)

    first = client.post(
        '/api/investigations/video',
        files={'file': ('press_briefing.mp4', payload_bytes, 'video/mp4')},
        data={'provider': 'offline'},
    )
    assert first.status_code == 201, first.text
    body = first.json()
    assert body['stage'] == 'draft'
    assert body['input_type'] == 'VIDEO'
    assert body['media_filename'] == 'press_briefing.mp4'
    assert 'Aurora Observatory opened in Oslo in 2024.' in body['transcript']
    assert len(body['segments']) == 2
    assert body['duration_seconds'] == pytest.approx(12.4)
    assert [a['assertion_text'] for a in body['assertions']] == [
        'The Aurora Observatory opened in Oslo in 2024.',
        'Scientists recorded solar activity during the opening week.',
    ]

    # Verify temp files from ffmpeg invocation were deleted immediately after transcription
    ffmpeg_cmd, _ = mocked_media_pipeline.ffmpeg_calls[0]
    extracted_wav_path = Path(ffmpeg_cmd[-1])
    assert not extracted_wav_path.exists()
    assert not extracted_wav_path.parent.exists()

    # Second upload reuses the cached in-process WhisperModel instance
    second = client.post(
        '/api/investigations/video',
        files={'file': ('interview.m4a', b'audio-data-bytes', 'audio/mp4')},
        data={'provider': 'offline'},
    )
    assert second.status_code == 201
    assert len(mocked_media_pipeline.whisper_inits) == 1

    # Verify stored claim record and end-to-end worker retrieval flow
    claim_id = body['claim_id']
    with connect() as db:
        claim_row = db.execute('SELECT raw_input, input_type, status FROM claims WHERE id=?', (claim_id,)).fetchone()
        assert claim_row['raw_input'] == 'press_briefing.mp4'
        assert claim_row['input_type'] == 'VIDEO'
        assert claim_row['status'] == 'EXTRACTED'

    assert client.post(f'/api/investigations/{claim_id}/run').status_code == 200
    assert worker.run_once()
    completed = client.get(f'/api/investigations/{claim_id}').json()
    assert completed['stage'] == 'complete'
    assert completed['transcript'] == body['transcript']
    assert len(completed['assertions'][0]['evidence']) == 1
