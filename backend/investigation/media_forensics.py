"""Local CPU-only media & deepfake forensics (metadata, A/V sync & splice cues, and frame ELA/sharpness/noise)."""
from __future__ import annotations

import io
import json
import math
from pathlib import Path
import subprocess
from typing import Any
import wave

import numpy as np
from PIL import Image

AUDIO_ONLY_EXTENSIONS = frozenset({'.mp3', '.wav', '.m4a'})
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
        'summary': summary,
        'metadata': metadata,
        'signals': all_signals,
    }
