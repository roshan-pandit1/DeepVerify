"""Bounded local video/audio upload, ffmpeg WAV extraction, and CPU faster-whisper transcription."""
from __future__ import annotations

import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
from typing import Any
import unicodedata
import wave

import anyio
from fastapi import HTTPException
import numpy as np

from .extraction import extract
from .media_forensics import ALLOWED_IMAGE_EXTENSIONS, analyze_image_forensics, analyze_media_forensics, max_image_bytes

CHUNK_BYTES = 64 * 1024
ALLOWED_EXTENSIONS = frozenset({'.mp4', '.mov', '.webm', '.mkv', '.mp3', '.wav', '.m4a'})
DEFAULT_MAX_VIDEO_MB = 50.0
DEFAULT_WHISPER_MODEL_SIZE = 'base'
DEFAULT_WHISPER_TASK = 'transcribe'
ALLOWED_WHISPER_TASKS = frozenset({'transcribe', 'translate'})
FFMPEG_TIMEOUT_SECONDS = 60
VAD_MIN_SILENCE_DURATION_MS = 500
LOW_CONFIDENCE_LOGPROB_THRESHOLD = -1.0
HIGH_NO_SPEECH_PROB_THRESHOLD = 0.60
LOW_LANG_PROB_THRESHOLD = 0.65
HIGH_REPETITION_RATIO_THRESHOLD = 0.30

# Devanagari dependent vowel signs (matras) & virama patterns that cannot legally stack adjacent to each other
_CORRUPT_DEVANAGARI_RE = re.compile(
    r'[\u093a-\u094c\u094e-\u094f\u0962-\u0963]{2,}'
    r'|\u094d[\u093a-\u094d\u094e-\u094f\u0962-\u0963]'
    r'|[\u0900-\u0903]{2,}'
)

_WHISPER_CACHE: dict[str, Any] = {}
_WHISPER_LOCK = threading.Lock()


def max_video_mb() -> float:
    raw = os.getenv('INVESTIGATION_MAX_VIDEO_MB', str(int(DEFAULT_MAX_VIDEO_MB))).strip()
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid INVESTIGATION_MAX_VIDEO_MB '{raw}'; expected a positive number.") from exc
    if not math.isfinite(value) or not (0.0 < value <= 1024.0):
        raise ValueError('INVESTIGATION_MAX_VIDEO_MB must be between 0 and 1024.')
    return value


def max_video_bytes() -> int:
    return max(1, int(round(max_video_mb() * 1024 * 1024)))


def whisper_model_size() -> str:
    raw = os.getenv('WHISPER_MODEL')
    if raw is None or not raw.strip():
        raw = os.getenv('WHISPER_MODEL_SIZE', DEFAULT_WHISPER_MODEL_SIZE)
    size = raw.strip()
    if not size:
        raise ValueError('WHISPER_MODEL cannot be empty.')
    return size


def whisper_language(language: str | None = None) -> str | None:
    raw = language if language is not None else os.getenv('WHISPER_LANGUAGE', '')
    cleaned = (raw or '').strip().lower()
    if not cleaned or cleaned == 'auto':
        return None
    if not re.fullmatch(r'[a-z]{2,3}', cleaned):
        raise HTTPException(422, f"Invalid language code '{cleaned}'. Use a 2-letter ISO code (e.g. 'en') or omit for auto-detection.")
    return cleaned


def whisper_task(task: str | None = None) -> str:
    raw = task if task is not None else os.getenv('WHISPER_TASK', DEFAULT_WHISPER_TASK)
    cleaned = (raw or '').strip().lower()
    if not cleaned:
        return DEFAULT_WHISPER_TASK
    if cleaned not in ALLOWED_WHISPER_TASKS:
        raise HTTPException(
            422,
            f"Invalid Whisper task '{cleaned}'. Choose 'transcribe' or 'translate'.",
        )
    return cleaned


def validate_media_filename(filename: str | None) -> tuple[str, str]:
    raw_name = (filename or '').strip()
    safe_name = Path(raw_name.replace('\\', '/')).name
    suffix = Path(safe_name).suffix.lower()
    if not safe_name or suffix not in ALLOWED_EXTENSIONS:
        allowed = ', '.join(sorted(ALLOWED_EXTENSIONS))
        raise HTTPException(
            422,
            f'Unsupported media file type. Upload a local file with one of these extensions: {allowed}.',
        )
    return safe_name[:200], suffix


def validate_image_filename(filename: str | None) -> tuple[str, str]:
    raw_name = (filename or '').strip()
    safe_name = Path(raw_name.replace('\\', '/')).name
    suffix = Path(safe_name).suffix.lower()
    if not safe_name or suffix not in ALLOWED_IMAGE_EXTENSIONS:
        allowed = ', '.join(sorted(ALLOWED_IMAGE_EXTENSIONS))
        raise HTTPException(
            422,
            f'Unsupported image file type. Upload a local image with one of these extensions: {allowed}.',
        )
    return safe_name[:200], suffix


async def stream_upload_to_path(
    upload: Any,
    destination: Path,
    max_bytes: int,
    *,
    media_label: str = 'media',
) -> int:
    if max_bytes <= 0:
        raise ValueError('max_bytes must be positive.')
    total = 0
    try:
        with destination.open('xb') as handle:
            while True:
                # Read at most <= 64 KiB and at most 1 byte past max_bytes to detect oversize streams immediately.
                to_read = min(CHUNK_BYTES, max_bytes - total + 1)
                chunk = await upload.read(max(1, to_read))
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    mb_display = max_bytes / (1024 * 1024)
                    raise HTTPException(
                        413,
                        f'Uploaded {media_label} exceeds the {mb_display:g} MB file size limit.',
                    )
                handle.write(chunk)
    finally:
        close_fn = getattr(upload, 'close', None)
        if callable(close_fn):
            result = close_fn()
            if hasattr(result, '__await__'):
                await result
    if total == 0:
        raise HTTPException(422, f'Uploaded {media_label} file is empty.')
    return total


async def inspect_uploaded_image(
    upload: Any,
    *,
    max_bytes: int | None = None,
    temp_root: Path | None = None,
) -> dict[str, Any]:
    try:
        display_name, suffix = validate_image_filename(getattr(upload, 'filename', None))
    except BaseException:
        close_fn = getattr(upload, 'close', None)
        if callable(close_fn):
            res = close_fn()
            if hasattr(res, '__await__'):
                await res
        raise

    limit_bytes = max_bytes if max_bytes is not None else max_image_bytes()
    if temp_root is not None:
        temp_root.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix='deepverify-image-', dir=str(temp_root) if temp_root else None))
    try:
        input_path = temp_dir / f'upload{suffix}'
        await stream_upload_to_path(upload, input_path, limit_bytes, media_label='image')
        try:
            forensics_report = await anyio.to_thread.run_sync(
                analyze_image_forensics,
                input_path,
                display_name,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {'filename': display_name, 'forensics': forensics_report}
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def extract_wav_audio(
    input_path: Path,
    output_wav_path: Path,
    *,
    timeout_seconds: int = FFMPEG_TIMEOUT_SECONDS,
) -> Path:
    command = [
        'ffmpeg',
        '-nostdin',
        '-y',
        '-i',
        str(input_path),
        '-vn',
        '-ac',
        '1',
        '-ar',
        '16000',
        '-c:a',
        'pcm_s16le',
        str(output_wav_path),
    ]
    try:
        completed = subprocess.run(
            command,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except FileNotFoundError as exc:
        raise HTTPException(
            503,
            'Local video/audio transcription requires ffmpeg on PATH. '
            'Install ffmpeg (for example `brew install ffmpeg` or `apt-get install ffmpeg`) and retry.',
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(
            422,
            f'Audio extraction timed out after {timeout_seconds} seconds. Upload a shorter media file.',
        ) from exc

    if completed.returncode != 0 or not output_wav_path.is_file() or output_wav_path.stat().st_size == 0:
        raise HTTPException(
            422,
            'Unable to extract an audio track from the uploaded file. Ensure the media file contains valid audio.',
        )
    return output_wav_path


def get_whisper_model(model_size: str | None = None) -> Any:
    resolved_size = (model_size or whisper_model_size()).strip()
    with _WHISPER_LOCK:
        cached = _WHISPER_CACHE.get(resolved_size)
        if cached is None:
            from faster_whisper import WhisperModel
            cached = WhisperModel(resolved_size, device='cpu', compute_type='int8')
            _WHISPER_CACHE[resolved_size] = cached
        return cached


def clear_whisper_cache() -> None:
    with _WHISPER_LOCK:
        _WHISPER_CACHE.clear()


def _cap_transcript(text: str, max_chars: int) -> str:
    cleaned = ' '.join(text.split()).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    window = cleaned[:max_chars]
    # Prefer cutting cleanly at the last sentence boundary, otherwise the last word boundary.
    sentence_cut = max(window.rfind('. '), window.rfind('! '), window.rfind('? '))
    if sentence_cut >= max_chars // 2:
        return window[:sentence_cut + 1].strip()
    word_cut = window.rfind(' ')
    if word_cut >= max_chars // 2:
        return window[:word_cut].strip()
    return window.rstrip()


def _compute_repetition_ratio(text: str) -> float:
    words = re.findall(r"[a-z0-9\u00C0-\u024F']+", text.lower())
    if len(words) < 8:
        return 0.0
    bigrams = list(zip(words, words[1:]))
    bigram_repeat = 1.0 - (len(set(bigrams)) / len(bigrams)) if bigrams else 0.0
    content_words = [w for w in words if len(w) >= 4]
    max_word_share = 0.0
    if len(content_words) >= 6:
        counts: dict[str, int] = {}
        for w in content_words:
            counts[w] = counts.get(w, 0) + 1
        top_count = max(counts.values())
        if top_count >= 3:
            max_word_share = top_count / len(words)
    return round(max(bigram_repeat, max_word_share), 4)


def _has_corrupted_combining_marks(text: str) -> bool:
    if not text:
        return False
    if '\ufffd' in text or '\u25cc' in text:
        return True
    if _CORRUPT_DEVANAGARI_RE.search(text):
        return True
    combining_run = 0
    prev_cat = ''
    prev_ch = ''
    for ch in text:
        cat = unicodedata.category(ch)
        if cat in ('Mn', 'Mc', 'Me'):
            combining_run += 1
            # Combining mark with no preceding base letter/mark, or attached to an ASCII Latin char
            if not prev_ch or prev_cat not in ('Lo', 'Ll', 'Lu', 'Lt', 'Lm', 'Mn', 'Mc'):
                return True
            if ord(ch) >= 0x0900 and ord(prev_ch) < 0x0080:
                return True
            if combining_run >= 3:
                return True
        else:
            combining_run = 0
        prev_ch = ch
        prev_cat = cat
    return False


def _segment_dominant_script(seg_text: str) -> str | None:
    latin_letters = 0
    non_latin_letters = 0
    for ch in seg_text:
        if not ch.isalpha():
            continue
        if ord(ch) < 0x0250:
            latin_letters += 1
        else:
            non_latin_letters += 1
    total = latin_letters + non_latin_letters
    if total < 5:
        return None
    if non_latin_letters / total >= 0.55:
        return 'non_latin'
    # Require >= 3 Latin words so a single proper noun/brand inside Hindi doesn't trigger
    latin_words = re.findall(r'[A-Za-z]{2,}', seg_text)
    if latin_letters / total >= 0.80 and len(latin_words) >= 3:
        return 'latin'
    return 'mixed'


def _has_unexpected_script_switching(text: str, segments: list[dict[str, Any]] | None) -> bool:
    if segments and len(segments) >= 2:
        scripts = [
            s for seg in segments
            if isinstance(seg, dict) and (s := _segment_dominant_script(str(seg.get('text') or ''))) in ('latin', 'non_latin')
        ]
        if 'latin' in scripts and 'non_latin' in scripts:
            return True
    # Also detect within-line switching between substantive Devanagari/non-Latin runs and 4+ word Latin phonetic runs
    has_non_latin_run = bool(re.search(r'[^\x00-\x7F\u0080-\u024F\s.,!?;:\'"()\-।॥]{4,}', text))
    has_latin_phrase = bool(re.search(r'(?:\b[A-Za-z]{2,}\b\s+){3,}\b[A-Za-z]{2,}\b', text))
    return has_non_latin_run and has_latin_phrase


def _tail_audio_is_active(wav_path: Path | None, start_seconds: float) -> bool:
    """Return True if audio after start_seconds has active energy (or if WAV cannot be inspected)."""
    if wav_path is None or not wav_path.is_file():
        return True
    try:
        with wave.open(str(wav_path), 'rb') as wf:
            rate = wf.getframerate()
            width = wf.getsampwidth()
            channels = wf.getnchannels()
            total_frames = wf.getnframes()
            if width != 2 or rate <= 0 or total_frames < rate:
                return True
            start_frame = int(max(0.0, start_seconds) * rate)
            if start_frame >= total_frames:
                return False
            wf.setpos(start_frame)
            raw = wf.readframes(total_frames - start_frame)
        samples = np.frombuffer(raw, dtype='<i2').astype(np.float32) / 32768.0
        if channels > 1:
            samples = samples.reshape(-1, channels).mean(axis=1)
        if samples.size < rate // 2:
            return False
        window = max(160, rate // 10)  # 100 ms windows
        n_win = samples.size // window
        if n_win < 1:
            return float(np.sqrt(np.mean(samples * samples))) > 0.015
        framed = samples[: n_win * window].reshape(n_win, window)
        rms = np.sqrt(np.mean(framed * framed, axis=1))
        # Active speech/music if at least 15% of tail windows exceed low room-tone floor
        return float(np.mean(rms > 0.015)) >= 0.15
    except (wave.Error, EOFError, ValueError, OSError):
        return True


def assess_transcript_quality(
    text: str,
    *,
    language: str | None,
    language_probability: float | None,
    avg_logprob: float | None,
    no_speech_prob: float | None,
    task: str = DEFAULT_WHISPER_TASK,
    segments: list[dict[str, Any]] | None = None,
    duration_seconds: float | None = None,
    wav_path: Path | None = None,
) -> tuple[bool, str | None]:
    reasons: list[str] = []
    if avg_logprob is not None and avg_logprob < LOW_CONFIDENCE_LOGPROB_THRESHOLD:
        reasons.append('Low acoustic transcription confidence detected (noisy or music-heavy audio).')
    if no_speech_prob is not None and no_speech_prob > HIGH_NO_SPEECH_PROB_THRESHOLD:
        reasons.append('High background music or non-speech probability detected.')
    if language_probability is not None and language_probability < LOW_LANG_PROB_THRESHOLD:
        reasons.append('Uncertain spoken language detection.')
    if language and language.lower() != 'en' and task != 'translate':
        reasons.append(
            f"Detected non-English audio ('{language.upper()}'); enable 'Translate to English' or verify assertions before English web search."
        )
    if _has_corrupted_combining_marks(text):
        reasons.append(
            'Malformed script/combining characters detected in transcript (try Translate to English or WHISPER_MODEL=small).'
        )
    if _has_unexpected_script_switching(text, segments):
        reasons.append(
            'Unexpected mid-clip script switching detected across segments (e.g., native script mixed with Latin transliteration).'
        )
    if (
        duration_seconds is not None
        and duration_seconds > 20.0
        and segments
        and float(segments[-1].get('end') or 0.0) < 0.50 * duration_seconds
    ):
        last_end = float(segments[-1].get('end') or 0.0)
        if _tail_audio_is_active(wav_path, max(last_end + 0.5, duration_seconds * 0.50)):
            reasons.append(
                f'Transcript ends early at {last_end:.1f}s of a {duration_seconds:.1f}s clip while audio continues; '
                'softer or background-masked speech may have been skipped.'
            )
    if _compute_repetition_ratio(text) >= HIGH_REPETITION_RATIO_THRESHOLD:
        reasons.append('Repetitive transcript phrasing detected.')
    if not reasons:
        return False, None
    return True, ' '.join(reasons)


def transcribe_wav(
    wav_path: Path,
    *,
    max_chars: int = 12000,
    model_size: str | None = None,
    language: str | None = None,
    task: str | None = None,
) -> dict[str, Any]:
    resolved_model = (model_size or whisper_model_size()).strip()
    resolved_lang = whisper_language(language)
    resolved_task = whisper_task(task)
    # English-only (*.en) models cannot translate non-English speech; switch to multilingual counterpart when translating
    if resolved_model.endswith('.en') and (resolved_task == 'translate' or (resolved_lang and resolved_lang != 'en')):
        resolved_model = resolved_model[:-3] or DEFAULT_WHISPER_MODEL_SIZE
    model = get_whisper_model(resolved_model)
    transcribe_kwargs: dict[str, Any] = {
        'task': resolved_task,
        'beam_size': 1,
        'vad_filter': True,
        'vad_parameters': {'min_silence_duration_ms': VAD_MIN_SILENCE_DURATION_MS},
        'condition_on_previous_text': False,
    }
    if resolved_lang:
        transcribe_kwargs['language'] = resolved_lang

    segments_iter, info = model.transcribe(str(wav_path), **transcribe_kwargs)

    segments: list[dict[str, Any]] = []
    text_parts: list[str] = []
    seg_logprobs: list[float] = []
    seg_no_speech_probs: list[float] = []

    for seg in segments_iter:
        seg_text = ' '.join(str(getattr(seg, 'text', '')).split()).strip()
        if not seg_text:
            continue
        start = round(max(0.0, float(getattr(seg, 'start', 0.0))), 2)
        end = round(max(start, float(getattr(seg, 'end', start))), 2)
        segments.append({'start': start, 'end': end, 'text': seg_text})
        text_parts.append(seg_text)

        raw_lp = getattr(seg, 'avg_logprob', None)
        if raw_lp is not None:
            try:
                lp_val = float(raw_lp)
                if math.isfinite(lp_val):
                    seg_logprobs.append(lp_val)
            except (TypeError, ValueError):
                pass

        raw_nsp = getattr(seg, 'no_speech_prob', None)
        if raw_nsp is not None:
            try:
                nsp_val = float(raw_nsp)
                if math.isfinite(nsp_val):
                    seg_no_speech_probs.append(nsp_val)
            except (TypeError, ValueError):
                pass

    combined = _cap_transcript(' '.join(text_parts), max_chars)
    if len(combined) < 5:
        raise HTTPException(422, 'No intelligible speech was detected in the uploaded media file.')

    raw_duration = getattr(info, 'duration', None)
    if raw_duration is not None and math.isfinite(float(raw_duration)) and float(raw_duration) > 0:
        duration_seconds = round(float(raw_duration), 2)
    else:
        duration_seconds = segments[-1]['end'] if segments else 0.0

    raw_detected_lang = getattr(info, 'language', None)
    detected_language = (
        str(raw_detected_lang).strip().lower()
        if isinstance(raw_detected_lang, str) and raw_detected_lang.strip()
        else resolved_lang
    )

    raw_lang_prob = getattr(info, 'language_probability', None)
    language_probability: float | None = None
    if raw_lang_prob is not None:
        try:
            lp_num = float(raw_lang_prob)
            if math.isfinite(lp_num) and 0.0 <= lp_num <= 1.0:
                language_probability = round(lp_num, 4)
        except (TypeError, ValueError):
            pass

    avg_logprob = round(sum(seg_logprobs) / len(seg_logprobs), 4) if seg_logprobs else None
    no_speech_prob = round(sum(seg_no_speech_probs) / len(seg_no_speech_probs), 4) if seg_no_speech_probs else None
    low_confidence, quality_note = assess_transcript_quality(
        combined,
        language=detected_language,
        language_probability=language_probability,
        avg_logprob=avg_logprob,
        no_speech_prob=no_speech_prob,
        task=resolved_task,
        segments=segments,
        duration_seconds=duration_seconds,
        wav_path=wav_path,
    )

    return {
        'text': combined,
        'segments': segments,
        'duration_seconds': duration_seconds,
        'task': resolved_task,
        'language': detected_language,
        'language_probability': language_probability,
        'avg_logprob': avg_logprob,
        'no_speech_prob': no_speech_prob,
        'low_confidence': low_confidence,
        'quality_note': quality_note,
    }


def extract_transcript_assertions(
    transcript_text: str,
    *,
    segments: list[dict[str, Any]] | None = None,
    max_assertions: int = 20,
    max_assertion_chars: int = 1500,
) -> list[str]:
    """Extract editable assertion candidates from transcript text and segments within workspace limits."""
    candidate_input = transcript_text
    # If Whisper emitted multiple unpunctuated segments (common in Hindi/multilingual speech),
    # preserve segment boundaries as newline breaks so segments don't merge into one giant Assertion 1.
    if segments and len(segments) >= 2:
        seg_texts = [
            str(s.get('text') or '').strip()
            for s in segments
            if isinstance(s, dict) and str(s.get('text') or '').strip()
        ]
        if len(seg_texts) >= 2:
            unpunctuated_count = sum(
                1 for s in seg_texts if not s.endswith(('.', '!', '?', '।', '॥', '。', '！', '？', '۔', '؟'))
            )
            if unpunctuated_count >= len(seg_texts) // 2:
                grouped_lines: list[str] = []
                buffer = ''
                for seg_line in seg_texts:
                    # Merge very short < 18-char conversational fragments with the next segment
                    if buffer:
                        merged = f'{buffer} {seg_line}'.strip()
                        if len(merged) <= 220 and len(buffer) < 18:
                            buffer = merged
                        else:
                            grouped_lines.append(buffer)
                            buffer = seg_line
                    else:
                        buffer = seg_line
                if buffer:
                    if grouped_lines and len(buffer) < 15 and len(grouped_lines[-1]) + len(buffer) < 220:
                        grouped_lines[-1] = f'{grouped_lines[-1]} {buffer}'.strip()
                    else:
                        grouped_lines.append(buffer)
                candidate_input = '\n'.join(grouped_lines)

    try:
        return extract(candidate_input)
    except ValueError:
        # Handle long multi-sentence transcripts (>20 sentences) or unpunctuated long monologues (>1,500 chars)
        raw_parts = [
            s.strip().strip('।॥')
            for s in re.split(r'(?<=[.!?])\s+|[।॥。！？۔؟]+\s*|[;\n]+', candidate_input)
            if s.strip().strip('।॥')
        ]
        bounded_parts: list[str] = []
        for part in raw_parts:
            remaining = part
            while len(remaining) > max_assertion_chars:
                cut = remaining.rfind(' ', 0, max_assertion_chars - 1)
                if cut < max_assertion_chars // 2:
                    cut = max_assertion_chars - 1
                chunk = remaining[:cut].strip().rstrip('.!?।॥') + '.'
                if len(chunk) >= 5:
                    bounded_parts.append(chunk)
                remaining = remaining[cut:].strip()
            if len(remaining) >= 5 and not remaining.endswith(('?', '？', '؟')):
                bounded_parts.append(remaining)
        deduped = list(dict.fromkeys(bounded_parts))[:max_assertions]
        if not deduped:
            raise ValueError('No factual assertion candidates found in the media transcript.') from None
        extracted: list[str] = []
        for piece in deduped:
            for candidate in extract(piece):
                if candidate not in extracted:
                    extracted.append(candidate)
                if len(extracted) >= max_assertions:
                    return extracted
        if not extracted:
            raise ValueError('No factual assertion candidates found in the media transcript.') from None
        return extracted


async def transcribe_uploaded_media(
    upload: Any,
    *,
    max_claim_chars: int = 12000,
    max_bytes: int | None = None,
    temp_root: Path | None = None,
    language: str | None = None,
    task: str | None = None,
) -> dict[str, Any]:
    try:
        display_name, suffix = validate_media_filename(getattr(upload, 'filename', None))
        resolved_lang = whisper_language(language)
        resolved_task = whisper_task(task)
    except BaseException:
        close_fn = getattr(upload, 'close', None)
        if callable(close_fn):
            res = close_fn()
            if hasattr(res, '__await__'):
                await res
        raise

    limit_bytes = max_bytes if max_bytes is not None else max_video_bytes()
    if temp_root is not None:
        temp_root.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix='deepverify-video-', dir=str(temp_root) if temp_root else None))
    try:
        input_path = temp_dir / f'upload{suffix}'
        wav_path = temp_dir / 'audio_16k_mono.wav'
        await stream_upload_to_path(upload, input_path, limit_bytes)

        def _extract_and_transcribe() -> dict[str, Any]:
            extract_wav_audio(input_path, wav_path)
            transcript_data = transcribe_wav(
                wav_path,
                max_chars=max_claim_chars,
                language=resolved_lang,
                task=resolved_task,
            )
            forensics_report = analyze_media_forensics(
                input_path,
                wav_path=wav_path,
                temp_dir=temp_dir,
            )
            return {**transcript_data, 'forensics': forensics_report}

        result = await anyio.to_thread.run_sync(_extract_and_transcribe)
        return {'filename': display_name, **result}
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
