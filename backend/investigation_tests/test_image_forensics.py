"""Unit and integration tests for standalone local Image File forensics, API upload bounds, and report exports."""
from __future__ import annotations

import io
import json
from pathlib import Path

import numpy as np
from PIL import ExifTags, Image, PngImagePlugin
import pytest

from investigation import media_forensics, worker
from test_foundation import client

EXIF_NAME_TO_ID = {name: tag_id for tag_id, name in ExifTags.TAGS.items()}


def _make_natural_rgb_array(width: int = 320, height: int = 240, seed: int = 19, noise_sigma: float = 10.0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    x = np.linspace(35.0, 205.0, width, dtype=np.float32)
    y = np.linspace(45.0, 195.0, height, dtype=np.float32)
    xv, yv = np.meshgrid(x, y)
    checker = (((np.arange(height)[:, None] // 8) + (np.arange(width)[None, :] // 8)) % 2).astype(np.float32) * 26.0
    base = np.stack([xv * 0.62 + checker, yv * 0.58 + checker, 0.5 * (xv + yv) * 0.60 + checker], axis=2)
    noisy = np.clip(base + rng.normal(0.0, noise_sigma, size=base.shape), 0, 255).astype(np.uint8)
    return noisy


def _build_camera_jpeg_bytes(width: int = 640, height: int = 480) -> bytes:
    arr = _make_natural_rgb_array(width=width, height=height, seed=23)
    img = Image.fromarray(arr)
    exif = Image.Exif()
    exif[EXIF_NAME_TO_ID['Make']] = 'Canon'
    exif[EXIF_NAME_TO_ID['Model']] = 'Canon EOS R5'
    exif[EXIF_NAME_TO_ID['DateTime']] = '2026:05:10 14:22:01'
    exif[EXIF_NAME_TO_ID['DateTimeOriginal']] = '2026:05:10 14:22:01'
    buf = io.BytesIO()
    img.save(buf, format='JPEG', quality=90, exif=exif.tobytes())
    return buf.getvalue()


def test_clean_camera_jpeg_exif_and_visual_forensics(tmp_path):
    jpeg_path = tmp_path / 'camera_photo.jpg'
    jpeg_path.write_bytes(_build_camera_jpeg_bytes())

    report = media_forensics.analyze_image_forensics(jpeg_path, filename='camera_photo.jpg')
    assert report['media_type'] == 'image'
    assert report['overall_risk'] == 'low'

    meta = report['metadata']
    assert meta['media_type'] == 'image'
    assert meta['format'] == 'jpeg'
    assert meta['color_mode'] == 'RGB'
    assert meta['width'] == 640 and meta['height'] == 480
    assert meta['camera_model'] == 'Canon EOS R5'
    assert meta['exif_present'] is True
    assert meta['ai_signature'] is None
    assert meta['fps'] is None and meta['av_drift_ms'] is None

    # Audio/Visual signals must never be emitted to inflate risk on still images
    categories = {s['category'] for s in report['signals']}
    assert 'audio_visual' not in categories
    assert categories == {'metadata', 'visual'}
    assert all(s['status'] == 'normal' for s in report['signals'])


def test_png_ai_generator_chunks_and_editing_software_flags(tmp_path):
    arr = _make_natural_rgb_array(width=320, height=320, seed=41)
    img = Image.fromarray(arr)

    # 1. Stable Diffusion Automatic1111 'parameters' text chunk -> elevated AI provenance + high risk
    sd_png = tmp_path / 'sd_output.png'
    sd_info = PngImagePlugin.PngInfo()
    sd_info.add_text(
        'parameters',
        'futuristic observatory in Oslo, hyperrealistic\nNegative prompt: blurry\nSteps: 28, Sampler: DPM++ 2M Karras, CFG scale: 7.0, Seed: 12345',
    )
    img.save(sd_png, format='PNG', pnginfo=sd_info)

    sd_report = media_forensics.analyze_image_forensics(sd_png)
    assert sd_report['overall_risk'] == 'high'
    assert 'Stable Diffusion' in (sd_report['metadata']['ai_signature'] or '')
    prov_sig = next(s for s in sd_report['signals'] if s['name'] == 'EXIF & AI Provenance')
    assert prov_sig['status'] == 'elevated'
    assert 'Stable Diffusion' in prov_sig['detail']

    ela_sig = next(s for s in sd_report['signals'] if s['name'] == 'Error Level Analysis (ELA)')
    assert 'lossless/non-JPEG' in ela_sig['detail']

    # 2. ComfyUI 'prompt' + 'workflow' JSON chunks -> elevated AI provenance
    comfy_png = tmp_path / 'comfy_output.png'
    comfy_info = PngImagePlugin.PngInfo()
    comfy_info.add_text('prompt', json.dumps({'3': {'class_type': 'KSampler', 'inputs': {'steps': 20}}}))
    comfy_info.add_text('workflow', json.dumps({'nodes': [{'type': 'KSampler'}]}))
    img.save(comfy_png, format='PNG', pnginfo=comfy_info)

    comfy_report = media_forensics.analyze_image_forensics(comfy_png)
    assert comfy_report['overall_risk'] == 'high'
    assert 'ComfyUI' in (comfy_report['metadata']['ai_signature'] or '')

    # 3. Adobe Photoshop EXIF tag -> warning provenance (not elevated AI)
    edited_jpg = tmp_path / 'edited.jpg'
    exif = Image.Exif()
    exif[EXIF_NAME_TO_ID['Software']] = 'Adobe Photoshop 25.4 (Macintosh)'
    img.save(edited_jpg, format='JPEG', quality=92, exif=exif.tobytes())

    edit_report = media_forensics.analyze_image_forensics(edited_jpg)
    edit_prov = next(s for s in edit_report['signals'] if s['name'] == 'EXIF & AI Provenance')
    assert edit_prov['status'] == 'warning'
    assert 'Adobe Photoshop' in edit_prov['detail']


def test_spliced_jpeg_patch_increases_ela_and_noise_dispersion_over_clean_baseline(tmp_path):
    # Clean uniform pre-compressed Q90 JPEG baseline
    base_arr = _make_natural_rgb_array(width=384, height=384, seed=77, noise_sigma=14.0)
    base_img = Image.fromarray(base_arr)
    clean_buf = io.BytesIO()
    base_img.save(clean_buf, format='JPEG', quality=90)
    clean_path = tmp_path / 'clean_baseline.jpg'
    clean_path.write_bytes(clean_buf.getvalue())

    # Spliced image: decode the Q90 JPEG, paste an uncompressed multi-frequency random RGB patch + flat inpainted block
    clean_buf.seek(0)
    with Image.open(clean_buf) as decoded:
        spliced_arr = np.asarray(decoded.convert('RGB')).copy()
    patch_rng = np.random.default_rng(909)
    spliced_arr[48:144, 48:144, :] = patch_rng.integers(0, 256, size=(96, 96, 3), dtype=np.uint8)
    spliced_arr[192:336, 192:336, :] = 128  # Synthetic flat zero-noise inpainted region

    spliced_path = tmp_path / 'spliced_photo.jpg'
    Image.fromarray(spliced_arr).save(spliced_path, format='JPEG', quality=99)

    clean_report = media_forensics.analyze_image_forensics(clean_path)
    spliced_report = media_forensics.analyze_image_forensics(spliced_path)

    clean_ela = next(s for s in clean_report['signals'] if s['name'] == 'Error Level Analysis (ELA)')
    spliced_ela = next(s for s in spliced_report['signals'] if s['name'] == 'Error Level Analysis (ELA)')
    clean_noise = next(s for s in clean_report['signals'] if s['name'] == 'High-Frequency Noise Consistency')
    spliced_noise = next(s for s in spliced_report['signals'] if s['name'] == 'High-Frequency Noise Consistency')

    assert spliced_ela['metric'] > clean_ela['metric']
    assert spliced_noise['metric'] > clean_noise['metric']
    assert any(s['status'] in ('warning', 'elevated') for s in spliced_report['signals'] if s['category'] == 'visual')


def test_corrupt_oversized_and_decompression_bomb_image_uploads_rejected_safely(client, monkeypatch, tmp_path):
    # 1. Corrupt / non-image bytes uploaded with .jpg extension -> HTTP 422
    corrupt_resp = client.post(
        '/api/investigations/image',
        files={'file': ('corrupt.jpg', b'not-a-valid-jpeg-stream-at-all', 'image/jpeg')},
        data={'provider': 'offline'},
    )
    assert corrupt_resp.status_code == 422
    assert 'decode' in corrupt_resp.json()['detail'].lower()

    # 2. Unsupported extension -> HTTP 422
    bad_ext = client.post(
        '/api/investigations/image',
        files={'file': ('clip.mp4', b'fake-video', 'video/mp4')},
        data={'provider': 'offline'},
    )
    assert bad_ext.status_code == 422
    assert 'Unsupported image file type' in bad_ext.json()['detail']

    # 3. Decompression bomb protection restores MAX_IMAGE_PIXELS and rejects safely -> 422
    orig_max = Image.MAX_IMAGE_PIXELS
    monkeypatch.setattr(media_forensics, 'MAX_SAFE_IMAGE_PIXELS', 10_000)  # 100x100 cap for test
    bomb_bytes = _build_camera_jpeg_bytes(width=200, height=200)  # 40,000 pixels > 10,000 cap
    bomb_resp = client.post(
        '/api/investigations/image',
        files={'file': ('huge_pixels.jpg', bomb_bytes, 'image/jpeg')},
        data={'provider': 'offline'},
    )
    assert bomb_resp.status_code == 422
    assert 'megapixel' in bomb_resp.json()['detail'].lower()
    assert Image.MAX_IMAGE_PIXELS == orig_max

    # 4. Oversized payload exceeding INVESTIGATION_MAX_IMAGE_MB -> HTTP 413, while JSON routes stay 64 KiB capped
    monkeypatch.setenv('INVESTIGATION_MAX_IMAGE_MB', '0.01')  # ~10.5 KiB
    oversized = client.post(
        '/api/investigations/image',
        files={'file': ('big.png', b'x' * 25_000, 'image/png')},
        data={'provider': 'offline'},
    )
    assert oversized.status_code == 413
    assert 'image' in oversized.json()['detail'].lower()

    monkeypatch.setenv('INVESTIGATION_MAX_IMAGE_MB', '20')
    big_json = client.post('/api/investigations', content=b'{"text":"' + (b'a' * 70_000) + b'"}')
    assert big_json.status_code == 413


def test_end_to_end_image_investigation_forensics_only_with_claim_and_exports(client):
    jpeg_bytes = _build_camera_jpeg_bytes(width=400, height=300)

    # 1. Forensics-only upload (no claim_text) -> immediate stage='complete', zero assertions, no error
    only_resp = client.post(
        '/api/investigations/image',
        files={'file': ('field_capture.jpg', jpeg_bytes, 'image/jpeg')},
        data={'provider': 'offline'},
    )
    assert only_resp.status_code == 201, only_resp.text
    only_data = only_resp.json()
    claim_id = only_data['claim_id']

    assert only_data['input_type'] == 'IMAGE'
    assert only_data['stage'] == 'complete'
    assert only_data['error'] is None
    assert only_data['media_filename'] == 'field_capture.jpg'
    assert only_data['assertions'] == []
    assert only_data['forensics']['media_type'] == 'image'
    assert only_data['forensics']['metadata']['camera_model'] == 'Canon EOS R5'

    # Full POST / GET parity
    get_data = client.get(f'/api/investigations/{claim_id}').json()
    assert get_data == only_data

    # Export JSON, Markdown, and PDF on forensics-only image report (no video-only FPS / A/V Drift lines!)
    json_exp = client.get(f'/api/investigations/{claim_id}/export?format=json')
    assert json_exp.status_code == 200
    parsed_json = json.loads(json_exp.content.decode('utf-8'))
    assert parsed_json['input_type'] == 'IMAGE'
    assert parsed_json['media_filename'] == 'field_capture.jpg'
    assert 'forensics inspected' in parsed_json['overall_assessment']

    md_exp = client.get(f'/api/investigations/{claim_id}/export?format=markdown')
    assert md_exp.status_code == 200
    md_text = md_exp.content.decode('utf-8')
    assert 'Canon EOS R5' in md_text
    assert '- **Format:** JPEG' in md_text
    assert 'Frame Rate (FPS)' not in md_text
    assert 'A/V Drift' not in md_text

    pdf_exp = client.get(f'/api/investigations/{claim_id}/export?format=pdf')
    assert pdf_exp.status_code == 200
    assert pdf_exp.content.startswith(b'%PDF-')
    assert b'%%EOF' in pdf_exp.content[-64:]

    # User can optionally attach an assertion later on a forensics-only image report and run search
    attach_resp = client.put(
        f'/api/investigations/{claim_id}/assertions',
        json={'assertions': ['The Aurora Observatory opened in Oslo in 2024.']},
    )
    assert attach_resp.status_code == 200
    assert attach_resp.json()['stage'] == 'draft'

    # 2. Image upload WITH accompanying claim_text -> draft assertions extracted + worker retrieval
    with_claim_resp = client.post(
        '/api/investigations/image',
        files={'file': ('observatory_press.jpg', jpeg_bytes, 'image/jpeg')},
        data={
            'claim_text': 'The Aurora Observatory opened in Oslo in 2024.',
            'provider': 'offline',
        },
    )
    assert with_claim_resp.status_code == 201, with_claim_resp.text
    with_claim = with_claim_resp.json()
    cid2 = with_claim['claim_id']
    assert with_claim['input_type'] == 'IMAGE'
    assert with_claim['stage'] == 'draft'
    assert len(with_claim['assertions']) == 1
    assert with_claim['forensics']['media_type'] == 'image'

    assert client.post(f'/api/investigations/{cid2}/run').status_code == 200
    assert worker.run_once()
    completed = client.get(f'/api/investigations/{cid2}').json()
    assert completed['stage'] == 'complete'
    assert completed['forensics']['metadata']['camera_model'] == 'Canon EOS R5'
    assert len(completed['assertions'][0]['evidence']) == 1
