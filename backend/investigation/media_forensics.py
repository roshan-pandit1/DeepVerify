"""Local CPU-only media & deepfake forensics (metadata, A/V sync & splice cues, and frame ELA/sharpness/noise)."""
from __future__ import annotations

import io
import json
import math
import os
from pathlib import Path
import subprocess
from typing import Any
import warnings
import wave

import numpy as np
from PIL import ExifTags, Image, UnidentifiedImageError

AUDIO_ONLY_EXTENSIONS = frozenset({'.mp3', '.wav', '.m4a'})
ALLOWED_IMAGE_EXTENSIONS = frozenset({'.jpg', '.jpeg', '.png', '.webp', '.bmp', '.tiff', '.tif'})
ALLOWED_PIL_IMAGE_FORMATS = frozenset({'JPEG', 'MPO', 'PNG', 'WEBP', 'BMP', 'TIFF'})
DEFAULT_MAX_IMAGE_MB = 20.0
MAX_SAFE_IMAGE_PIXELS = 50_000_000
MAX_METADATA_SCAN_BYTES = 262_144
FFPROBE_TIMEOUT_SECONDS = 15
FRAME_SAMPLE_TIMEOUT_SECONDS = 30
MAX_SAMPLED_FRAMES = 8
MAX_ANALYSIS_WIDTH = 640
ELA_JPEG_QUALITY = 90

SYNTHESIS_ENCODER_MARKERS = (
    'deepfacelab',
    'faceswap',
    'roop',
    'wav2lip',
    'sadtalker',
    'heygen',
    'elevenlabs',
    'runway',
    'sora',
    'synthesia',
)
REENCODER_MARKERS = ('lavf', 'ffmpeg', 'handbrake', 'x264', 'libx264', 'libx265', 'capcut', 'tiktok')

AI_IMAGE_GENERATOR_MARKERS: tuple[tuple[str, str], ...] = (
    ('stable diffusion', 'Stable Diffusion'),
    ('automatic1111', 'Stable Diffusion (Automatic1111)'),
    ('comfyui', 'ComfyUI'),
    ('invokeai', 'InvokeAI'),
    ('novelai', 'NovelAI'),
    ('midjourney', 'Midjourney'),
    ('dall-e', 'DALL-E'),
    ('dalle', 'DALL-E'),
    ('bing image creator', 'Bing Image Creator'),
    ('adobe firefly', 'Adobe Firefly'),
    ('firefly', 'Adobe Firefly'),
    ('trainedalgorithmicmedia', 'C2PA/IPTC Trained Algorithmic Media'),
    ('compositewithtrainedalgorithmicmedia', 'C2PA/IPTC AI Composite Media'),
    ('flux.1', 'Flux'),
    ('black forest labs', 'Flux (Black Forest Labs)'),
    ('imagen', 'Google Imagen'),
    ('ideogram', 'Ideogram'),
    ('leonardo.ai', 'Leonardo AI'),
    ('sora', 'OpenAI Sora'),
    ('runway', 'Runway'),
)

IMAGE_EDITING_SOFTWARE_MARKERS: tuple[tuple[str, str], ...] = (
    ('adobe photoshop', 'Adobe Photoshop'),
    ('photoshop', 'Adobe Photoshop'),
    ('lightroom', 'Adobe Lightroom'),
    ('gimp', 'GIMP'),
    ('affinity photo', 'Affinity Photo'),
    ('capture one', 'Capture One'),
    ('pixelmator', 'Pixelmator'),
    ('paint.net', 'Paint.NET'),
    ('snapseed', 'Snapseed'),
    ('picsart', 'Picsart'),
    ('facetune', 'Facetune'),
    ('canva', 'Canva'),
)

EXIF_TAG_BY_NAME = {name: tag_id for tag_id, name in ExifTags.TAGS.items()}
EXIF_IFD_POINTER = 0x8769

DISCLAIMER = (
    'Forensic signals are investigative technical indicators, not definitive proof of authenticity or manipulation.'
)


def _parse_rational(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text in {'0/0', 'N/A'}:
        return None
    if '/' in text:
        left, right = text.split('/', 1)
        try:
            num, den = float(left), float(right)
        except ValueError:
            return None
        if den == 0 or not math.isfinite(num) or not math.isfinite(den):
            return None
        ratio = num / den
        return ratio if math.isfinite(ratio) and ratio > 0 else None
    try:
        parsed = float(text)
        return parsed if math.isfinite(parsed) and parsed > 0 else None
    except ValueError:
        return None


def _parse_positive_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        num = float(value)
        return num if math.isfinite(num) and num >= 0 else None
    except (TypeError, ValueError):
        return None


def probe_media_container(
    media_path: Path,
    *,
    timeout_seconds: int = FFPROBE_TIMEOUT_SECONDS,
) -> dict[str, Any] | None:
    command = [
        'ffprobe',
        '-v',
        'quiet',
        '-print_format',
        'json',
        '-show_format',
        '-show_streams',
        str(media_path),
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
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if completed.returncode != 0 or not completed.stdout.strip():
        return None
    try:
        parsed = json.loads(completed.stdout)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def parse_probe_metadata(probe: dict[str, Any] | None, suffix: str) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    is_audio_ext = suffix.lower() in AUDIO_ONLY_EXTENSIONS
    base_meta: dict[str, Any] = {
        'format': suffix.lstrip('.').lower() or None,
        'video_codec': None,
        'audio_codec': None,
        'width': None,
        'height': None,
        'fps': None,
        'duration_seconds': None,
        'encoder': None,
        'av_drift_ms': None,
        'sampled_frames': 0,
    }
    if probe is None:
        signals = [
            {
                'category': 'metadata',
                'name': 'Container & Encoder Provenance',
                'status': 'unavailable',
                'detail': 'ffprobe metadata inspection was unavailable in this environment.',
                'metric': None,
            },
            {
                'category': 'metadata',
                'name': 'Frame-Rate & Stream Structure',
                'status': 'unavailable',
                'detail': 'Stream timing metadata could not be inspected without ffprobe.',
                'metric': None,
            },
        ]
        return base_meta, signals, not is_audio_ext

    fmt = probe.get('format') if isinstance(probe.get('format'), dict) else {}
    streams = probe.get('streams') if isinstance(probe.get('streams'), list) else []

    video_stream = next(
        (
            s for s in streams
            if isinstance(s, dict)
            and s.get('codec_type') == 'video'
            and not (isinstance(s.get('disposition'), dict) and s['disposition'].get('attached_pic') == 1)
        ),
        None,
    )
    audio_stream = next(
        (s for s in streams if isinstance(s, dict) and s.get('codec_type') == 'audio'),
        None,
    )

    raw_fmt = str(fmt.get('format_name') or '').strip()
    if raw_fmt:
        tokens = [t.strip() for t in raw_fmt.split(',') if t.strip()]
        ext_clean = suffix.lstrip('.').lower()
        base_meta['format'] = ext_clean if ext_clean in tokens else tokens[0]

    fmt_tags = {str(k).lower(): str(v).strip() for k, v in (fmt.get('tags') or {}).items() if str(v).strip()}
    v_tags = {str(k).lower(): str(v).strip() for k, v in ((video_stream or {}).get('tags') or {}).items() if str(v).strip()}
    a_tags = {str(k).lower(): str(v).strip() for k, v in ((audio_stream or {}).get('tags') or {}).items() if str(v).strip()}
    merged_tags = {**a_tags, **v_tags, **fmt_tags}

    encoder = (
        merged_tags.get('encoder')
        or merged_tags.get('writing_application')
        or merged_tags.get('software')
        or merged_tags.get('comment')
    )
    creation_time = merged_tags.get('creation_time') or merged_tags.get('date')
    device_make = merged_tags.get('make') or merged_tags.get('com.apple.quicktime.make') or merged_tags.get('model')

    v_dur = _parse_positive_float((video_stream or {}).get('duration'))
    a_dur = _parse_positive_float((audio_stream or {}).get('duration'))
    fmt_dur = _parse_positive_float(fmt.get('duration'))
    durations = [d for d in (fmt_dur, v_dur, a_dur) if d is not None and d > 0]

    avg_fps = _parse_rational((video_stream or {}).get('avg_frame_rate'))
    nom_fps = _parse_rational((video_stream or {}).get('r_frame_rate'))
    fps = avg_fps or nom_fps

    base_meta.update({
        'video_codec': (video_stream or {}).get('codec_name'),
        'audio_codec': (audio_stream or {}).get('codec_name'),
        'width': int(video_stream['width']) if video_stream and str(video_stream.get('width', '')).isdigit() else None,
        'height': int(video_stream['height']) if video_stream and str(video_stream.get('height', '')).isdigit() else None,
        'fps': round(fps, 2) if fps else None,
        'duration_seconds': round(durations[0], 2) if durations else None,
        'encoder': encoder[:120] if encoder else None,
    })

    if v_dur is not None and a_dur is not None and v_dur > 0 and a_dur > 0:
        base_meta['av_drift_ms'] = round(abs(v_dur - a_dur) * 1000.0, 1)

    signals: list[dict[str, Any]] = []
    enc_lower = (encoder or '').lower()
    if any(marker in enc_lower for marker in SYNTHESIS_ENCODER_MARKERS):
        signals.append({
            'category': 'metadata',
            'name': 'Container & Encoder Provenance',
            'status': 'elevated',
            'detail': f"Encoder metadata matches a synthesis/editing tool signature ('{base_meta['encoder']}').",
            'metric': None,
        })
    elif any(marker in enc_lower for marker in REENCODER_MARKERS) and not creation_time and not device_make:
        signals.append({
            'category': 'metadata',
            'name': 'Container & Encoder Provenance',
            'status': 'warning',
            'detail': (
                f"Re-encoded stream ('{base_meta['encoder']}') with stripped creation timestamp and camera/device tags."
            ),
            'metric': None,
        })
    elif not merged_tags:
        signals.append({
            'category': 'metadata',
            'name': 'Container & Encoder Provenance',
            'status': 'warning',
            'detail': 'Container metadata tags are completely stripped; original capture provenance is absent.',
            'metric': None,
        })
    else:
        provenance_bits = [b for b in (base_meta['encoder'], creation_time, device_make) if b]
        summary_str = ', '.join(provenance_bits[:2]) if provenance_bits else 'standard container tags present'
        signals.append({
            'category': 'metadata',
            'name': 'Container & Encoder Provenance',
            'status': 'normal',
            'detail': f'Container tags inspected ({summary_str}); no synthesis signature detected.',
            'metric': None,
        })

    has_video = video_stream is not None and not is_audio_ext
    if not has_video:
        signals.append({
            'category': 'metadata',
            'name': 'Frame-Rate & Stream Structure',
            'status': 'unavailable',
            'detail': 'Audio-only media; video frame-rate consistency check does not apply.',
            'metric': None,
        })
    else:
        vfr_gap = (
            abs(nom_fps - avg_fps) / max(nom_fps, 1e-6)
            if (nom_fps and avg_fps)
            else 0.0
        )
        if vfr_gap > 0.15:
            signals.append({
                'category': 'metadata',
                'name': 'Frame-Rate & Stream Structure',
                'status': 'warning',
                'detail': (
                    f'Nominal frame rate ({nom_fps:.2f} fps) diverges from average rate ({avg_fps:.2f} fps), '
                    'indicating variable frame timing or re-timed segments.'
                ),
                'metric': round(vfr_gap * 100.0, 2),
            })
        else:
            res_label = (
                f"{base_meta['width']}x{base_meta['height']}"
                if base_meta['width'] and base_meta['height']
                else 'unknown resolution'
            )
            fps_label = f"{base_meta['fps']:.2f} fps" if base_meta['fps'] else 'unlisted fps'
            signals.append({
                'category': 'metadata',
                'name': 'Frame-Rate & Stream Structure',
                'status': 'normal',
                'detail': f"Consistent stream timing ({res_label} @ {fps_label}, codec {base_meta['video_codec'] or 'unknown'}).",
                'metric': round(vfr_gap * 100.0, 2),
            })

    return base_meta, signals, has_video


def analyze_audio_sync_and_splices(
    wav_path: Path | None,
    *,
    av_drift_ms: float | None,
    has_video: bool,
) -> list[dict[str, Any]]:
    signals: list[dict[str, Any]] = []

    if not has_video:
        signals.append({
            'category': 'audio_visual',
            'name': 'Audio-Visual Duration Sync',
            'status': 'unavailable',
            'detail': 'Audio-only file; A/V stream synchronization drift does not apply.',
            'metric': None,
        })
    elif av_drift_ms is None:
        signals.append({
            'category': 'audio_visual',
            'name': 'Audio-Visual Duration Sync',
            'status': 'unavailable',
            'detail': 'Per-stream video/audio durations were not separately listed by container headers.',
            'metric': None,
        })
    elif av_drift_ms > 400.0:
        signals.append({
            'category': 'audio_visual',
            'name': 'Audio-Visual Duration Sync',
            'status': 'elevated',
            'detail': f'Large A/V duration mismatch ({av_drift_ms:.1f} ms > 150 ms threshold), consistent with track replacement or dubbing.',
            'metric': av_drift_ms,
        })
    elif av_drift_ms > 250.0:
        signals.append({
            'category': 'audio_visual',
            'name': 'Audio-Visual Duration Sync',
            'status': 'warning',
            'detail': f'Noticeable A/V duration drift ({av_drift_ms:.1f} ms > 150 ms threshold).',
            'metric': av_drift_ms,
        })
    elif av_drift_ms > 150.0:
        signals.append({
            'category': 'audio_visual',
            'name': 'Audio-Visual Duration Sync',
            'status': 'warning',
            'detail': (
                f'Marginal A/V duration drift ({av_drift_ms:.1f} ms > 150 ms threshold); '
                'messaging-app or social-platform transcoding commonly introduces minor audio padding drift.'
            ),
            'metric': av_drift_ms,
        })
    else:
        signals.append({
            'category': 'audio_visual',
            'name': 'Audio-Visual Duration Sync',
            'status': 'normal',
            'detail': f'Audio and video stream durations align within tolerance ({av_drift_ms:.1f} ms drift).',
            'metric': av_drift_ms,
        })

    if wav_path is None or not wav_path.is_file():
        signals.append({
            'category': 'audio_visual',
            'name': 'Audio Energy & Splice Continuity',
            'status': 'unavailable',
            'detail': 'Extracted WAV waveform was unavailable for splice inspection.',
            'metric': None,
        })
        return signals

    try:
        with wave.open(str(wav_path), 'rb') as wf:
            sample_rate = wf.getframerate()
            sample_width = wf.getsampwidth()
            channels = wf.getnchannels()
            n_frames = wf.getnframes()
            if sample_width != 2 or sample_rate <= 0 or n_frames < sample_rate // 4:
                raise wave.Error('Unsupported or ultra-short PCM layout')
            raw_pcm = wf.readframes(n_frames)
        samples = np.frombuffer(raw_pcm, dtype='<i2').astype(np.float32) / 32768.0
        if channels > 1:
            samples = samples.reshape(-1, channels).mean(axis=1)
    except (wave.Error, EOFError, ValueError, OSError):
        signals.append({
            'category': 'audio_visual',
            'name': 'Audio Energy & Splice Continuity',
            'status': 'unavailable',
            'detail': 'Waveform PCM frames were too short or non-standard for RMS splice analysis.',
            'metric': None,
        })
        return signals

    window = max(160, int(sample_rate * 0.05))  # 50 ms windows
    n_windows = len(samples) // window
    if n_windows < 6:
        signals.append({
            'category': 'audio_visual',
            'name': 'Audio Energy & Splice Continuity',
            'status': 'normal',
            'detail': 'Short clip inspected; no interior splice discontinuities detected.',
            'metric': 0.0,
        })
        return signals

    framed = samples[: n_windows * window].reshape(n_windows, window)
    rms = np.sqrt(np.mean(framed * framed, axis=1) + 1e-12)
    peak = np.max(np.abs(framed), axis=1)

    # Detect interior exact zero-floor silence runs flanked by active audio (typical of hard-spliced TTS segments)
    zero_floor = peak < 1e-4
    active = rms > 0.025
    zero_splices = 0
    idx = 1
    while idx < n_windows - 1:
        if zero_floor[idx]:
            end = idx
            while end < n_windows - 1 and zero_floor[end]:
                end += 1
            if (end - idx) >= 2 and np.any(active[max(0, idx - 3):idx]) and np.any(active[end:min(n_windows, end + 3)]):
                zero_splices += 1
            idx = end
        else:
            idx += 1

    db = 20.0 * np.log10(np.maximum(rms, 1e-5))
    db_jumps = np.abs(np.diff(db))
    p99_jump = float(np.percentile(db_jumps, 99)) if db_jumps.size else 0.0

    if zero_splices >= 2 or (zero_splices >= 1 and p99_jump > 42.0):
        signals.append({
            'category': 'audio_visual',
            'name': 'Audio Energy & Splice Continuity',
            'status': 'elevated',
            'detail': (
                f'Detected {zero_splices} interior digital zero-floor silence drop(s) and sharp amplitude transitions '
                f'({p99_jump:.1f} dB peak step), consistent with spliced or synthesized audio segments.'
            ),
            'metric': round(p99_jump, 2),
        })
    elif zero_splices == 1 or p99_jump > 48.0:
        signals.append({
            'category': 'audio_visual',
            'name': 'Audio Energy & Splice Continuity',
            'status': 'warning',
            'detail': (
                f'Abrupt waveform energy transition detected ({p99_jump:.1f} dB peak step, '
                f'{zero_splices} zero-floor gap).'
            ),
            'metric': round(p99_jump, 2),
        })
    else:
        signals.append({
            'category': 'audio_visual',
            'name': 'Audio Energy & Splice Continuity',
            'status': 'normal',
            'detail': f'Natural room-tone floor and smooth RMS envelope ({p99_jump:.1f} dB max transition).',
            'metric': round(p99_jump, 2),
        })

    return signals


def sample_video_frames(
    media_path: Path,
    frames_dir: Path,
    *,
    duration_seconds: float | None = None,
    max_frames: int = MAX_SAMPLED_FRAMES,
    timeout_seconds: int = FRAME_SAMPLE_TIMEOUT_SECONDS,
) -> list[Image.Image]:
    frames_dir.mkdir(parents=True, exist_ok=True)
    dur = duration_seconds if (duration_seconds and duration_seconds > 0) else 8.0
    fps_rate = max(0.2, min(4.0, max_frames / max(dur, 0.5)))
    pattern = frames_dir / 'sample_%02d.png'
    command = [
        'ffmpeg',
        '-nostdin',
        '-y',
        '-i',
        str(media_path),
        '-vf',
        f'fps={fps_rate:.4f}',
        '-frames:v',
        str(max_frames),
        str(pattern),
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
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return []
    if completed.returncode != 0:
        return []

    images: list[Image.Image] = []
    for frame_path in sorted(frames_dir.glob('sample_*.png'))[:max_frames]:
        try:
            with Image.open(frame_path) as img:
                images.append(img.convert('RGB'))
        except OSError:
            continue
    return images


def _prepare_rgb_frame(frame: Image.Image) -> tuple[Image.Image, np.ndarray, np.ndarray]:
    rgb_img = frame.convert('RGB')
    w, h = rgb_img.size
    if w > MAX_ANALYSIS_WIDTH and w > 0 and h > 0:
        new_h = max(16, int(round(h * (MAX_ANALYSIS_WIDTH / w))))
        rgb_img = rgb_img.resize((MAX_ANALYSIS_WIDTH, new_h), Image.Resampling.BILINEAR)
    arr = np.asarray(rgb_img, dtype=np.float32)
    gray = (0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]).astype(np.float32)
    return rgb_img, arr, gray


def analyze_pil_frames(frames: list[Image.Image]) -> tuple[list[dict[str, Any]], dict[str, float]]:
    if not frames:
        return (
            [
                {
                    'category': 'visual',
                    'name': 'Error Level Analysis (ELA)',
                    'status': 'unavailable',
                    'detail': 'No video frames were available for recompression residual analysis.',
                    'metric': None,
                },
                {
                    'category': 'visual',
                    'name': 'Frame Sharpness Consistency',
                    'status': 'unavailable',
                    'detail': 'No video frames were available for Laplacian sharpness analysis.',
                    'metric': None,
                },
                {
                    'category': 'visual',
                    'name': 'High-Frequency Noise Consistency',
                    'status': 'unavailable',
                    'detail': 'No video frames were available for noise-floor analysis.',
                    'metric': None,
                },
            ],
            {},
        )

    ela_patch_ratios: list[float] = []
    ela_means: list[float] = []
    sharpness_vars: list[float] = []
    center_periphery_ratios: list[float] = []
    noise_quadrant_cvs: list[float] = []
    frame_noise_sigmas: list[float] = []

    for raw_frame in frames:
        rgb_img, orig_arr, gray = _prepare_rgb_frame(raw_frame)
        h, w = gray.shape
        if h < 16 or w < 16:
            continue

        # 1. Error Level Analysis (ELA) at fixed JPEG quality 90
        buf = io.BytesIO()
        rgb_img.save(buf, format='JPEG', quality=ELA_JPEG_QUALITY)
        buf.seek(0)
        with Image.open(buf) as recompressed_img:
            jpeg_arr = np.asarray(recompressed_img.convert('RGB'), dtype=np.float32)
        ela_diff = np.mean(np.abs(orig_arr - jpeg_arr), axis=2)
        ela_means.append(float(np.mean(ela_diff)))

        grid_r, grid_c = min(8, h // 2), min(8, w // 2)
        patch_h, patch_w = h // grid_r, w // grid_c
        cropped_ela = ela_diff[: grid_r * patch_h, : grid_c * patch_w]
        patches = cropped_ela.reshape(grid_r, patch_h, grid_c, patch_w).mean(axis=(1, 3))
        median_patch = max(float(np.median(patches)), 0.35)
        ela_patch_ratios.append(float(np.max(patches)) / median_patch)

        # 2. Laplacian sharpness variance & center-vs-periphery ratio
        lap = (
            -4.0 * gray[1:-1, 1:-1]
            + gray[:-2, 1:-1]
            + gray[2:, 1:-1]
            + gray[1:-1, :-2]
            + gray[1:-1, 2:]
        )
        sharpness_vars.append(float(np.var(lap)))

        lh, lw = lap.shape
        r0, r1 = lh // 4, (3 * lh) // 4
        c0, c1 = lw // 4, (3 * lw) // 4
        center_lap = lap[r0:r1, c0:c1]
        center_var = float(np.var(center_lap)) if center_lap.size else 0.0
        mask = np.ones(lap.shape, dtype=bool)
        mask[r0:r1, c0:c1] = False
        periph_var = float(np.var(lap[mask])) if np.any(mask) else 0.0
        if periph_var > 25.0:
            center_periphery_ratios.append(center_var / periph_var)

        # 3. High-frequency residual noise consistency across quadrants
        blur3 = (
            gray[:-2, :-2] + gray[:-2, 1:-1] + gray[:-2, 2:]
            + gray[1:-1, :-2] + gray[1:-1, 1:-1] + gray[1:-1, 2:]
            + gray[2:, :-2] + gray[2:, 1:-1] + gray[2:, 2:]
        ) / 9.0
        hf = gray[1:-1, 1:-1] - blur3
        frame_noise_sigmas.append(float(np.std(hf)))
        mh, mw = hf.shape[0] // 2, hf.shape[1] // 2
        q_sigmas = [
            float(np.std(hf[:mh, :mw])),
            float(np.std(hf[:mh, mw:])),
            float(np.std(hf[mh:, :mw])),
            float(np.std(hf[mh:, mw:])),
        ]
        q_mean = max(float(np.mean(q_sigmas)), 0.15)
        noise_quadrant_cvs.append(float(np.std(q_sigmas)) / q_mean)

    if not sharpness_vars:
        return analyze_pil_frames([])

    max_ela_ratio = float(np.max(ela_patch_ratios))
    mean_ela = float(np.mean(ela_means))

    mean_sharp = float(np.mean(sharpness_vars))
    temporal_sharp_cv = (
        float(np.std(sharpness_vars)) / max(mean_sharp, 1e-6)
        if len(sharpness_vars) > 1
        else 0.0
    )
    min_center_ratio = float(np.min(center_periphery_ratios)) if center_periphery_ratios else 1.0

    max_quad_noise_cv = float(np.max(noise_quadrant_cvs))
    temporal_noise_cv = (
        float(np.std(frame_noise_sigmas)) / max(float(np.mean(frame_noise_sigmas)), 0.15)
        if len(frame_noise_sigmas) > 1
        else 0.0
    )
    combined_noise_disp = max(max_quad_noise_cv, temporal_noise_cv)

    signals: list[dict[str, Any]] = []

    # ELA signal classification
    if max_ela_ratio > 8.5:
        signals.append({
            'category': 'visual',
            'name': 'Error Level Analysis (ELA)',
            'status': 'elevated',
            'detail': (
                f'Strong localized JPEG recompression hotspot ({max_ela_ratio:.2f}x patch residual ratio; '
                f'mean residual {mean_ela:.2f}), suggesting region-level compositing or localized editing.'
            ),
            'metric': round(max_ela_ratio, 2),
        })
    elif max_ela_ratio > 5.0:
        signals.append({
            'category': 'visual',
            'name': 'Error Level Analysis (ELA)',
            'status': 'warning',
            'detail': (
                f'Moderate regional compression divergence ({max_ela_ratio:.2f}x patch residual ratio; '
                f'mean residual {mean_ela:.2f}).'
            ),
            'metric': round(max_ela_ratio, 2),
        })
    else:
        signals.append({
            'category': 'visual',
            'name': 'Error Level Analysis (ELA)',
            'status': 'normal',
            'detail': (
                f'Uniform compression error distribution across sampled frames '
                f'({max_ela_ratio:.2f}x max/median patch ratio, mean residual {mean_ela:.2f}).'
            ),
            'metric': round(max_ela_ratio, 2),
        })

    # Sharpness / Laplacian consistency classification
    if temporal_sharp_cv > 0.70 or min_center_ratio < 0.15:
        signals.append({
            'category': 'visual',
            'name': 'Frame Sharpness Consistency',
            'status': 'elevated',
            'detail': (
                f'Pronounced sharpness discontinuity across frames or central smoothing '
                f'(temporal CV {temporal_sharp_cv:.2f}, center/edge ratio {min_center_ratio:.2f}).'
            ),
            'metric': round(max(temporal_sharp_cv, 1.0 - min_center_ratio), 2),
        })
    elif temporal_sharp_cv > 0.42 or min_center_ratio < 0.28:
        signals.append({
            'category': 'visual',
            'name': 'Frame Sharpness Consistency',
            'status': 'warning',
            'detail': (
                f'Uneven focus or localized smoothing detected '
                f'(temporal CV {temporal_sharp_cv:.2f}, center/edge ratio {min_center_ratio:.2f}).'
            ),
            'metric': round(max(temporal_sharp_cv, 1.0 - min_center_ratio), 2),
        })
    else:
        signals.append({
            'category': 'visual',
            'name': 'Frame Sharpness Consistency',
            'status': 'normal',
            'detail': (
                f'Stable Laplacian sharpness across {len(frames)} sampled frame(s) '
                f'(mean variance {mean_sharp:.1f}, temporal CV {temporal_sharp_cv:.2f}).'
            ),
            'metric': round(temporal_sharp_cv, 2),
        })

    # High-frequency noise consistency classification
    if combined_noise_disp > 0.65:
        signals.append({
            'category': 'visual',
            'name': 'High-Frequency Noise Consistency',
            'status': 'elevated',
            'detail': (
                f'High sensor/compression noise-floor mismatch across regions or frames '
                f'(dispersion {combined_noise_disp:.2f}), consistent with blended synthetic textures.'
            ),
            'metric': round(combined_noise_disp, 2),
        })
    elif combined_noise_disp > 0.40:
        signals.append({
            'category': 'visual',
            'name': 'High-Frequency Noise Consistency',
            'status': 'warning',
            'detail': f'Moderate noise-floor variation across frame regions (dispersion {combined_noise_disp:.2f}).',
            'metric': round(combined_noise_disp, 2),
        })
    else:
        signals.append({
            'category': 'visual',
            'name': 'High-Frequency Noise Consistency',
            'status': 'normal',
            'detail': f'Consistent high-frequency noise floor across sampled frames (dispersion {combined_noise_disp:.2f}).',
            'metric': round(combined_noise_disp, 2),
        })

    raw_metrics = {
        'max_ela_patch_ratio': round(max_ela_ratio, 3),
        'mean_ela_residual': round(mean_ela, 3),
        'mean_laplacian_variance': round(mean_sharp, 3),
        'temporal_sharpness_cv': round(temporal_sharp_cv, 3),
        'min_center_periphery_ratio': round(min_center_ratio, 3),
        'noise_dispersion': round(combined_noise_disp, 3),
    }
    return signals, raw_metrics


def summarize_forensics(signals: list[dict[str, Any]], *, is_audio_only: bool) -> tuple[str, str]:
    measured = [s for s in signals if s['status'] != 'unavailable']
    if not measured:
        return (
            'inconclusive',
            f'Insufficient technical signals were available to assess media integrity. {DISCLAIMER}',
        )

    elevated = [s for s in measured if s['status'] == 'elevated']
    warnings = [s for s in measured if s['status'] == 'warning']

    if len(elevated) >= 2 or (len(elevated) >= 1 and len(warnings) >= 2):
        flagged = ', '.join(s['name'] for s in (elevated + warnings)[:3])
        return (
            'high',
            f'Multiple elevated manipulation or splicing anomalies were detected ({flagged}). {DISCLAIMER}',
        )
    if len(elevated) == 1 or len(warnings) >= 2:
        flagged = ', '.join(s['name'] for s in (elevated + warnings)[:3])
        return (
            'medium',
            f'Notable technical anomalies require closer inspection ({flagged}). {DISCLAIMER}',
        )
    if len(warnings) == 1:
        w = warnings[0]
        if w['category'] == 'metadata':
            return (
                'low',
                f"No A/V splice or visual anomalies detected; minor metadata note ({w['name']}). {DISCLAIMER}",
            )
        return (
            'medium',
            f"A technical warning was observed in {w['name']}. {DISCLAIMER}",
        )

    scope = 'audio and container' if is_audio_only else 'container, A/V sync, and sampled frame'
    return (
        'low',
        f'All measured {scope} checks fell within normal parameters. {DISCLAIMER}',
    )


def analyze_media_forensics(
    media_path: Path,
    *,
    wav_path: Path | None = None,
    temp_dir: Path | None = None,
) -> dict[str, Any]:
    suffix = media_path.suffix.lower()
    is_audio_ext = suffix in AUDIO_ONLY_EXTENSIONS

    probe = probe_media_container(media_path)
    metadata, meta_signals, has_video = parse_probe_metadata(probe, suffix)
    is_audio_only = is_audio_ext or not has_video

    av_signals = analyze_audio_sync_and_splices(
        wav_path,
        av_drift_ms=metadata.get('av_drift_ms'),
        has_video=not is_audio_only,
    )

    if is_audio_only:
        visual_signals = [
            {
                'category': 'visual',
                'name': 'Error Level Analysis (ELA)',
                'status': 'unavailable',
                'detail': 'Audio-only upload; frame-level JPEG recompression analysis skipped.',
                'metric': None,
            },
            {
                'category': 'visual',
                'name': 'Frame Sharpness Consistency',
                'status': 'unavailable',
                'detail': 'Audio-only upload; frame sharpness analysis skipped.',
                'metric': None,
            },
            {
                'category': 'visual',
                'name': 'High-Frequency Noise Consistency',
                'status': 'unavailable',
                'detail': 'Audio-only upload; visual noise-floor analysis skipped.',
                'metric': None,
            },
        ]
        metadata['sampled_frames'] = 0
    else:
        frames_dir = (temp_dir / 'forensic_frames') if temp_dir is not None else (media_path.parent / 'forensic_frames')
        sampled = sample_video_frames(
            media_path,
            frames_dir,
            duration_seconds=metadata.get('duration_seconds'),
            max_frames=MAX_SAMPLED_FRAMES,
        )
        metadata['sampled_frames'] = len(sampled)
        visual_signals, _ = analyze_pil_frames(sampled)
        for img in sampled:
            img.close()

    all_signals = meta_signals + av_signals + visual_signals
    overall_risk, summary = summarize_forensics(all_signals, is_audio_only=is_audio_only)

    return {
        'overall_risk': overall_risk,
        'media_type': 'audio' if is_audio_only else 'video',
        'summary': summary,
        'metadata': metadata,
        'signals': all_signals,
    }


def max_image_mb() -> float:
    raw = os.getenv('INVESTIGATION_MAX_IMAGE_MB', str(int(DEFAULT_MAX_IMAGE_MB))).strip()
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid INVESTIGATION_MAX_IMAGE_MB '{raw}'; expected a positive number.") from exc
    if not math.isfinite(value) or not (0.0 < value <= 256.0):
        raise ValueError('INVESTIGATION_MAX_IMAGE_MB must be between 0 and 256.')
    return value


def max_image_bytes() -> int:
    return max(1, int(round(max_image_mb() * 1024 * 1024)))


def _clean_meta_str(value: Any, max_len: int = 140) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        text = value.decode('utf-8', errors='replace')
    else:
        text = str(value)
    text = ' '.join(text.replace('\x00', ' ').split()).strip()
    return text[:max_len] if text else None


def _detect_ai_image_provenance(info_dict: dict[str, Any], text_blobs: list[str]) -> str | None:
    # 1. Explicit Stable Diffusion / ComfyUI / InvokeAI generation chunks in PNG/WebP info
    lowered_keys = {str(k).strip().lower(): v for k, v in info_dict.items()}
    if 'parameters' in lowered_keys:
        param_text = str(lowered_keys['parameters'] or '').lower()
        if any(tok in param_text for tok in ('steps:', 'sampler:', 'cfg scale:', 'negative prompt:', 'seed:', 'model:')):
            return 'Stable Diffusion (parameters chunk)'
        if param_text.strip():
            return 'Stable Diffusion / AI parameters chunk'
    if 'prompt' in lowered_keys and ('workflow' in lowered_keys or '"class_type"' in str(lowered_keys.get('prompt', '')).lower()):
        return 'ComfyUI (prompt/workflow graph)'
    if 'workflow' in lowered_keys and '"nodes"' in str(lowered_keys.get('workflow', '')).lower():
        return 'ComfyUI (workflow graph)'
    if 'sd-metadata' in lowered_keys or 'dream' in lowered_keys:
        return 'Stable Diffusion (embedded metadata)'

    # 2. Scan combined EXIF / XMP / C2PA / text blobs
    combined = ' \n '.join(b for b in text_blobs if b).lower()
    if not combined:
        return None
    for marker, label in AI_IMAGE_GENERATOR_MARKERS:
        if marker in combined:
            return label
    if ('steps:' in combined and 'sampler:' in combined and 'cfg scale:' in combined):
        return 'Stable Diffusion (generation parameters)'
    if '"class_type"' in combined and '"ksampler"' in combined:
        return 'ComfyUI (KSampler workflow)'
    return None


def _detect_editing_software(text_blobs: list[str]) -> str | None:
    combined = ' \n '.join(b for b in text_blobs if b).lower()
    if not combined:
        return None
    for marker, label in IMAGE_EDITING_SOFTWARE_MARKERS:
        if marker in combined:
            return label
    return None


def _inspect_image_metadata_and_quantization(
    img: Image.Image,
    image_path: Path,
    fmt: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    width, height = img.size
    color_mode = str(img.mode or 'RGB')
    fmt_norm = 'jpeg' if fmt in ('JPEG', 'MPO') else fmt.lower()

    exif_entries: dict[str, str] = {}
    exif_tag_count = 0
    try:
        exif_obj = img.getexif()
        if exif_obj:
            exif_tag_count += len(exif_obj)
            for tag_id, val in exif_obj.items():
                tag_name = ExifTags.TAGS.get(tag_id, str(tag_id))
                cleaned_val = _clean_meta_str(val, 240)
                if cleaned_val:
                    exif_entries[str(tag_name)] = cleaned_val
            try:
                sub_ifd = exif_obj.get_ifd(EXIF_IFD_POINTER)
                if sub_ifd:
                    exif_tag_count += len(sub_ifd)
                    for tag_id, val in sub_ifd.items():
                        tag_name = ExifTags.TAGS.get(tag_id, str(tag_id))
                        cleaned_val = _clean_meta_str(val, 240)
                        if cleaned_val and str(tag_name) not in exif_entries:
                            exif_entries[str(tag_name)] = cleaned_val
            except Exception:
                pass
    except Exception:
        pass

    make = exif_entries.get('Make')
    model = exif_entries.get('Model')
    if make and model:
        camera_model = model if model.lower().startswith(make.lower()) else f'{make} {model}'
    else:
        camera_model = model or make

    capture_date = (
        exif_entries.get('DateTimeOriginal')
        or exif_entries.get('DateTimeDigitized')
        or exif_entries.get('DateTime')
    )

    info_dict = dict(img.info or {})
    software = (
        exif_entries.get('Software')
        or _clean_meta_str(info_dict.get('Software'))
        or _clean_meta_str(info_dict.get('CreatorTool'))
    )

    text_blobs: list[str] = list(exif_entries.values())
    for k, v in info_dict.items():
        if k in ('icc_profile', 'exif'):
            continue
        if isinstance(v, (str, bytes)):
            cleaned_v = _clean_meta_str(v, 4000)
            if cleaned_v:
                text_blobs.append(f'{k}: {cleaned_v}')

    # Bounded raw header scan for XMP / C2PA JUMBF / JPEG COM segments
    try:
        with image_path.open('rb') as handle:
            raw_head = handle.read(MAX_METADATA_SCAN_BYTES)
        ascii_scan = raw_head.decode('latin-1', errors='ignore')
        for marker_hint in ('x:xmpmeta', 'c2pa', 'iptc', 'digitalsourcetype', 'softwareAgent', 'parameters', 'ComfyUI', 'Midjourney', 'DALL-E', 'Firefly'):
            pos = ascii_scan.lower().find(marker_hint.lower())
            if pos != -1:
                window = ascii_scan[max(0, pos - 80): min(len(ascii_scan), pos + 1200)]
                text_blobs.append(window)
    except OSError:
        pass

    ai_signature = _detect_ai_image_provenance(info_dict, text_blobs)
    editing_tool = _detect_editing_software(text_blobs)
    has_digital_capture_c2pa = any('digitalcapture' in b.lower() for b in text_blobs) and not ai_signature
    exif_present = exif_tag_count > 0 or bool(camera_model or capture_date)

    metadata: dict[str, Any] = {
        'media_type': 'image',
        'format': fmt_norm,
        'color_mode': color_mode,
        'width': int(width),
        'height': int(height),
        'camera_model': _clean_meta_str(camera_model, 120),
        'software': _clean_meta_str(software or editing_tool, 120),
        'capture_date': _clean_meta_str(capture_date, 64),
        'exif_present': bool(exif_present),
        'ai_signature': ai_signature,
        # Video/audio fields explicitly None / 1 for schema compatibility
        'video_codec': None,
        'audio_codec': None,
        'fps': None,
        'duration_seconds': None,
        'encoder': _clean_meta_str(ai_signature or software or editing_tool, 120),
        'av_drift_ms': None,
        'sampled_frames': 1,
    }

    signals: list[dict[str, Any]] = []
    if ai_signature:
        signals.append({
            'category': 'metadata',
            'name': 'EXIF & AI Provenance',
            'status': 'elevated',
            'detail': f"Embedded metadata contains an explicit AI synthesis signature ('{ai_signature}').",
            'metric': None,
        })
    elif editing_tool:
        signals.append({
            'category': 'metadata',
            'name': 'EXIF & AI Provenance',
            'status': 'warning',
            'detail': f"Image metadata indicates post-processing or editing software ('{editing_tool}'); no AI generator tag found.",
            'metric': None,
        })
    elif camera_model or (exif_present and capture_date) or has_digital_capture_c2pa:
        prov_parts = [p for p in (camera_model, capture_date, software) if p]
        prov_desc = ', '.join(prov_parts[:3]) if prov_parts else 'C2PA digital capture provenance'
        signals.append({
            'category': 'metadata',
            'name': 'EXIF & AI Provenance',
            'status': 'normal',
            'detail': f'Intact capture provenance metadata inspected ({prov_desc}); no AI generator or editing signature detected.',
            'metric': float(exif_tag_count),
        })
    elif fmt_norm in ('jpeg', 'webp', 'tiff') and (width * height >= 200_000):
        signals.append({
            'category': 'metadata',
            'name': 'EXIF & AI Provenance',
            'status': 'warning',
            'detail': (
                'EXIF camera and capture tags are completely stripped or absent '
                '(note: social media and messaging apps routinely strip EXIF metadata on upload).'
            ),
            'metric': 0.0,
        })
    else:
        signals.append({
            'category': 'metadata',
            'name': 'EXIF & AI Provenance',
            'status': 'normal',
            'detail': f'{fmt_norm.upper()} container metadata inspected ({width}x{height}, {color_mode}); no AI synthesis tags detected.',
            'metric': float(exif_tag_count),
        })

    # Compression & Quantization Table Cue (pure Pillow)
    quant = getattr(img, 'quantization', None)
    if fmt_norm == 'jpeg' and isinstance(quant, dict) and quant.get(0):
        luma_q = [int(v) for v in quant[0] if isinstance(v, (int, float))]
        if luma_q:
            mean_q = float(sum(luma_q)) / len(luma_q)
            unique_steps = len(set(luma_q))
            if mean_q > 38.0 or (unique_steps == 1 and luma_q[0] > 2):
                signals.append({
                    'category': 'metadata',
                    'name': 'JPEG Quantization & Recompression Profile',
                    'status': 'warning',
                    'detail': (
                        f'Heavy or non-standard luminance quantization matrix (mean step {mean_q:.1f}, '
                        f'{unique_steps} distinct DCT steps), consistent with aggressive re-saving or social-platform transcoding.'
                    ),
                    'metric': round(mean_q, 2),
                })
            else:
                signals.append({
                    'category': 'metadata',
                    'name': 'JPEG Quantization & Recompression Profile',
                    'status': 'normal',
                    'detail': (
                        f'Standard JPEG luminance quantization matrix inspected '
                        f'(mean DCT step {mean_q:.1f}, {unique_steps} distinct steps).'
                    ),
                    'metric': round(mean_q, 2),
                })
    else:
        container_note = (
            'JPEG quantization matrix was not exposed by container headers.'
            if fmt_norm == 'jpeg'
            else f'{fmt_norm.upper()} uses non-JPEG encoding; DCT quantization table inspection does not apply.'
        )
        signals.append({
            'category': 'metadata',
            'name': 'Compression & Container Profile',
            'status': 'normal',
            'detail': container_note,
            'metric': None,
        })

    return metadata, signals


def _analyze_single_image_visuals(rgb_img: Image.Image, fmt_norm: str) -> list[dict[str, Any]]:
    prepared_rgb, orig_arr, gray = _prepare_rgb_frame(rgb_img)
    h, w = gray.shape
    if h < 16 or w < 16:
        return [
            {
                'category': 'visual',
                'name': 'Error Level Analysis (ELA)',
                'status': 'unavailable',
                'detail': 'Image dimensions are too small (<16px) for spatial patch forensics.',
                'metric': None,
            },
            {
                'category': 'visual',
                'name': 'Spatial Sharpness Consistency',
                'status': 'unavailable',
                'detail': 'Image dimensions are too small (<16px) for spatial Laplacian focus analysis.',
                'metric': None,
            },
            {
                'category': 'visual',
                'name': 'High-Frequency Noise Consistency',
                'status': 'unavailable',
                'detail': 'Image dimensions are too small (<16px) for noise-floor dispersion analysis.',
                'metric': None,
            },
        ]

    # 1. Error Level Analysis (ELA) at fixed JPEG quality 90 across 8x8 and fine 12x12 grids
    buf = io.BytesIO()
    prepared_rgb.save(buf, format='JPEG', quality=ELA_JPEG_QUALITY)
    buf.seek(0)
    with Image.open(buf) as recompressed_img:
        jpeg_arr = np.asarray(recompressed_img.convert('RGB'), dtype=np.float32)
    ela_diff = np.mean(np.abs(orig_arr - jpeg_arr), axis=2)
    mean_ela = float(np.mean(ela_diff))

    grid_r, grid_c = min(12, max(2, h // 16)), min(12, max(2, w // 16))
    ph, pw = h // grid_r, w // grid_c
    patches = ela_diff[: grid_r * ph, : grid_c * pw].reshape(grid_r, ph, grid_c, pw).mean(axis=(1, 3))
    median_patch = max(float(np.median(patches)), 0.35)
    ela_ratio = float(np.max(patches)) / median_patch

    lossless_note = (
        ' Note: on lossless/non-JPEG containers, ELA measures single-pass re-save contrast rather than prior JPEG generation history.'
        if fmt_norm != 'jpeg'
        else ''
    )

    signals: list[dict[str, Any]] = []
    if ela_ratio > 8.5:
        signals.append({
            'category': 'visual',
            'name': 'Error Level Analysis (ELA)',
            'status': 'elevated' if fmt_norm == 'jpeg' else 'warning',
            'detail': (
                f'Strong localized JPEG Q{ELA_JPEG_QUALITY} residual hotspot ({ela_ratio:.2f}x max/median patch ratio; '
                f'mean residual {mean_ela:.2f}), suggesting localized splicing or composited regions.{lossless_note}'
            ),
            'metric': round(ela_ratio, 2),
        })
    elif ela_ratio > 4.5:
        signals.append({
            'category': 'visual',
            'name': 'Error Level Analysis (ELA)',
            'status': 'warning',
            'detail': (
                f'Moderate regional recompression residual divergence ({ela_ratio:.2f}x max/median patch ratio; '
                f'mean residual {mean_ela:.2f}).{lossless_note}'
            ),
            'metric': round(ela_ratio, 2),
        })
    else:
        signals.append({
            'category': 'visual',
            'name': 'Error Level Analysis (ELA)',
            'status': 'normal',
            'detail': (
                f'Uniform recompression error distribution across image regions '
                f'({ela_ratio:.2f}x max/median patch ratio, mean residual {mean_ela:.2f}).{lossless_note}'
            ),
            'metric': round(ela_ratio, 2),
        })

    # 2. Spatial 2D Laplacian Sharpness Consistency (center-vs-periphery + 8x8 patch dispersion)
    lap = (
        -4.0 * gray[1:-1, 1:-1]
        + gray[:-2, 1:-1]
        + gray[2:, 1:-1]
        + gray[1:-1, :-2]
        + gray[1:-1, 2:]
    )
    overall_lap_var = float(np.var(lap))
    lh, lw = lap.shape
    r0, r1 = lh // 4, (3 * lh) // 4
    c0, c1 = lw // 4, (3 * lw) // 4
    center_var = float(np.var(lap[r0:r1, c0:c1])) if lap[r0:r1, c0:c1].size else 0.0
    mask = np.ones(lap.shape, dtype=bool)
    mask[r0:r1, c0:c1] = False
    periph_var = float(np.var(lap[mask])) if np.any(mask) else 0.0
    center_edge_ratio = (center_var / periph_var) if periph_var > 25.0 else 1.0

    sr, sc = min(8, max(2, lh // 24)), min(8, max(2, lw // 24))
    sph, spw = lh // sr, lw // sc
    lap_grid = lap[: sr * sph, : sc * spw].reshape(sr, sph, sc, spw)
    patch_vars = np.var(lap_grid, axis=(1, 3))
    median_lap = max(float(np.median(patch_vars)), 5.0)
    sharp_outlier_ratio = float(np.max(patch_vars)) / median_lap

    if center_edge_ratio < 0.14 or sharp_outlier_ratio > 18.0:
        signals.append({
            'category': 'visual',
            'name': 'Spatial Sharpness Consistency',
            'status': 'elevated',
            'detail': (
                f'Pronounced spatial focus mismatch or central smoothing '
                f'(center/edge ratio {center_edge_ratio:.2f}, max/median block variance {sharp_outlier_ratio:.1f}x).'
            ),
            'metric': round(sharp_outlier_ratio, 2),
        })
    elif center_edge_ratio < 0.26 or sharp_outlier_ratio > 8.0:
        signals.append({
            'category': 'visual',
            'name': 'Spatial Sharpness Consistency',
            'status': 'warning',
            'detail': (
                f'Noticeable regional sharpness variation across image blocks '
                f'(center/edge ratio {center_edge_ratio:.2f}, max/median block variance {sharp_outlier_ratio:.1f}x).'
            ),
            'metric': round(sharp_outlier_ratio, 2),
        })
    else:
        signals.append({
            'category': 'visual',
            'name': 'Spatial Sharpness Consistency',
            'status': 'normal',
            'detail': (
                f'Consistent 2D Laplacian focus profile across spatial blocks '
                f'(mean variance {overall_lap_var:.1f}, center/edge ratio {center_edge_ratio:.2f}).'
            ),
            'metric': round(center_edge_ratio, 2),
        })

    # 3. High-Frequency Noise-Floor Dispersion across 8x8 spatial blocks
    blur3 = (
        gray[:-2, :-2] + gray[:-2, 1:-1] + gray[:-2, 2:]
        + gray[1:-1, :-2] + gray[1:-1, 1:-1] + gray[1:-1, 2:]
        + gray[2:, :-2] + gray[2:, 1:-1] + gray[2:, 2:]
    ) / 9.0
    hf = gray[1:-1, 1:-1] - blur3
    nh, nw = hf.shape
    nr, nc = min(8, max(2, nh // 24)), min(8, max(2, nw // 24))
    nph, npw = nh // nr, nw // nc
    hf_blocks = hf[: nr * nph, : nc * npw].reshape(nr, nph, nc, npw)
    block_sigmas = np.std(hf_blocks, axis=(1, 3))
    noise_mean = max(float(np.mean(block_sigmas)), 0.15)
    noise_cv = float(np.std(block_sigmas)) / noise_mean

    if noise_cv > 0.72:
        signals.append({
            'category': 'visual',
            'name': 'High-Frequency Noise Consistency',
            'status': 'elevated',
            'detail': (
                f'Strong sensor/texture noise-floor mismatch across image blocks '
                f'(dispersion CV {noise_cv:.2f}), consistent with spliced cutouts or synthetic inpainting.'
            ),
            'metric': round(noise_cv, 2),
        })
    elif noise_cv > 0.45:
        signals.append({
            'category': 'visual',
            'name': 'High-Frequency Noise Consistency',
            'status': 'warning',
            'detail': f'Moderate high-frequency noise-floor variation across spatial regions (dispersion CV {noise_cv:.2f}).',
            'metric': round(noise_cv, 2),
        })
    else:
        signals.append({
            'category': 'visual',
            'name': 'High-Frequency Noise Consistency',
            'status': 'normal',
            'detail': f'Uniform high-frequency sensor/compression noise floor across spatial blocks (dispersion CV {noise_cv:.2f}).',
            'metric': round(noise_cv, 2),
        })

    return signals


def summarize_image_forensics(signals: list[dict[str, Any]]) -> tuple[str, str]:
    measured = [s for s in signals if s['status'] != 'unavailable']
    if not measured:
        return (
            'inconclusive',
            f'Insufficient image signals were available to assess integrity. {DISCLAIMER}',
        )
    elevated = [s for s in measured if s['status'] == 'elevated']
    warnings_list = [s for s in measured if s['status'] == 'warning']

    has_ai_prov = any(s['category'] == 'metadata' and s['status'] == 'elevated' for s in elevated)
    if has_ai_prov or len(elevated) >= 2 or (len(elevated) >= 1 and len(warnings_list) >= 2):
        flagged = ', '.join(s['name'] for s in (elevated + warnings_list)[:3])
        return (
            'high',
            f'High-priority synthetic provenance or localized manipulation indicators detected ({flagged}). {DISCLAIMER}',
        )
    if len(elevated) == 1 or len(warnings_list) >= 2:
        flagged = ', '.join(s['name'] for s in (elevated + warnings_list)[:3])
        return (
            'medium',
            f'Notable image metadata or pixel-level anomalies require closer inspection ({flagged}). {DISCLAIMER}',
        )
    if len(warnings_list) == 1:
        w = warnings_list[0]
        if w['category'] == 'metadata' and 'stripped' in w['detail'].lower():
            return (
                'low',
                f'No pixel-level ELA, sharpness, or noise anomalies detected; EXIF capture tags are absent (common on social media). {DISCLAIMER}',
            )
        return (
            'medium',
            f"A technical warning was observed in {w['name']}. {DISCLAIMER}",
        )
    return (
        'low',
        f'All measured EXIF provenance, compression, ELA, sharpness, and noise-floor checks fell within normal parameters. {DISCLAIMER}',
    )


def analyze_image_forensics(
    image_path: Path,
    filename: str | None = None,
) -> dict[str, Any]:
    """100% local CPU-only Pillow + NumPy still-image forensics with decompression-bomb protection."""
    del filename  # Preserved for caller provenance context if needed.
    if not image_path.is_file() or image_path.stat().st_size == 0:
        raise ValueError('Uploaded image file is empty or missing.')

    previous_max_pixels = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_SAFE_IMAGE_PIXELS
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(image_path) as img:
                fmt = str(img.format or '').upper()
                if fmt not in ALLOWED_PIL_IMAGE_FORMATS:
                    raise ValueError(
                        'Unsupported or invalid image encoding. Upload a valid JPEG, PNG, WebP, BMP, or TIFF image.'
                    )
                width, height = img.size
                if width <= 0 or height <= 0 or (width * height) > MAX_SAFE_IMAGE_PIXELS:
                    raise ValueError('Image dimensions exceed the 50-megapixel safety limit.')
                # Force full pixel decode inside decompression-bomb guard
                img.load()
                metadata, meta_signals = _inspect_image_metadata_and_quantization(img, image_path, fmt)
                rgb_copy = img.convert('RGB')
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError('Uploaded image exceeds the 50-megapixel decompression safety limit.') from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        if isinstance(exc, ValueError) and ('50-megapixel' in str(exc) or 'Unsupported or invalid image' in str(exc)):
            raise
        raise ValueError(
            'Unable to decode uploaded image. Ensure the file is an uncorrupted JPEG, PNG, WebP, BMP, or TIFF image.'
        ) from exc
    finally:
        Image.MAX_IMAGE_PIXELS = previous_max_pixels

    try:
        visual_signals = _analyze_single_image_visuals(rgb_copy, metadata['format'])
    finally:
        rgb_copy.close()

    all_signals = meta_signals + visual_signals
    overall_risk, summary = summarize_image_forensics(all_signals)
    return {
        'overall_risk': overall_risk,
        'media_type': 'image',
        'summary': summary,
        'metadata': metadata,
        'signals': all_signals,
    }
