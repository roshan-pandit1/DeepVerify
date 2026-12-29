#!/usr/bin/env python3
"""Dynamically quantize local FP32 ONNX models (embedder-v1 and stance-nli-v1) to QUInt8.

Preserves original FP32 onnx/ directories untouched and writes drop-in sibling
onnx-int8/ directories containing quantized model.onnx + tokenizer.json (+ label_config.json).
"""
from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

from onnxruntime.quantization import QuantType, quantize_dynamic

REPO_ROOT = Path(__file__).resolve().parents[1]
MODELS_ROOT = REPO_ROOT / 'backend' / 'investigation-data' / 'models'

DEFAULT_TARGETS = (
    {
        'name': 'embedder-v1',
        'src_dir': MODELS_ROOT / 'embedder-v1' / 'onnx',
        'dst_dir': MODELS_ROOT / 'embedder-v1' / 'onnx-int8',
        'required_files': ('tokenizer.json',),
        'optional_files': ('config.json', 'special_tokens_map.json', 'tokenizer_config.json', 'vocab.txt', 'embedder_manifest.json'),
    },
    {
        'name': 'stance-nli-v1',
        'src_dir': MODELS_ROOT / 'stance-nli-v1' / 'onnx',
        'dst_dir': MODELS_ROOT / 'stance-nli-v1' / 'onnx-int8',
        'required_files': ('tokenizer.json', 'label_config.json'),
        'optional_files': ('config.json', 'special_tokens_map.json', 'tokenizer_config.json', 'added_tokens.json', 'spm.model'),
    },
)


def _mb(num_bytes: int) -> float:
    return num_bytes / (1024.0 * 1024.0)


def quantize_model_directory(
    name: str,
    src_dir: Path,
    dst_dir: Path,
    *,
    required_files: tuple[str, ...] = ('tokenizer.json',),
    optional_files: tuple[str, ...] = (),
) -> dict:
    src_resolved = src_dir.expanduser().resolve()
    dst_resolved = dst_dir.expanduser().resolve()
    if src_resolved == dst_resolved:
        raise ValueError(f'Refusing to overwrite FP32 source directory in place: {src_resolved}')
    if not src_resolved.is_dir():
        raise FileNotFoundError(f'FP32 source directory does not exist: {src_resolved}')

    src_model = src_resolved / 'model.onnx'
    if not src_model.is_file():
        raise FileNotFoundError(f'Missing FP32 model.onnx: {src_model}')
    for filename in required_files:
        if not (src_resolved / filename).is_file():
            raise FileNotFoundError(f'Missing required file {filename} in {src_resolved}')

    fp32_bytes = src_model.stat().st_size
    dst_resolved.mkdir(parents=True, exist_ok=True)
    dst_model = dst_resolved / 'model.onnx'
    tmp_model = dst_resolved / 'model.onnx.tmp'
    if tmp_model.exists():
        tmp_model.unlink()

    quantize_dynamic(
        model_input=str(src_model),
        model_output=str(tmp_model),
        weight_type=QuantType.QUInt8,
    )
    tmp_model.replace(dst_model)

    for filename in required_files:
        shutil.copy2(src_resolved / filename, dst_resolved / filename)
    for filename in optional_files:
        candidate = src_resolved / filename
        if candidate.is_file():
            shutil.copy2(candidate, dst_resolved / filename)

    # Verify FP32 original remains untouched
    if not src_model.is_file() or src_model.stat().st_size != fp32_bytes:
        raise RuntimeError(f'FP32 source model size changed unexpectedly: {src_model}')

    int8_bytes = dst_model.stat().st_size
    if int8_bytes <= 0:
        raise RuntimeError(f'Quantized model is empty: {dst_model}')

    ratio = fp32_bytes / int8_bytes
    reduction_pct = (1.0 - (int8_bytes / fp32_bytes)) * 100.0
    return {
        'model': name,
        'fp32_dir': str(src_resolved),
        'int8_dir': str(dst_resolved),
        'fp32_bytes': fp32_bytes,
        'fp32_mb': round(_mb(fp32_bytes), 2),
        'int8_bytes': int8_bytes,
        'int8_mb': round(_mb(int8_bytes), 2),
        'compression_ratio': round(ratio, 2),
        'size_reduction_percent': round(reduction_pct, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--models-root',
        type=Path,
        default=MODELS_ROOT,
        help='Root directory containing embedder-v1/ and stance-nli-v1/ (default: backend/investigation-data/models).',
    )
    args = parser.parse_args()
    root = args.models_root.expanduser().resolve()

    targets = (
        {
            **DEFAULT_TARGETS[0],
            'src_dir': root / 'embedder-v1' / 'onnx',
            'dst_dir': root / 'embedder-v1' / 'onnx-int8',
        },
        {
            **DEFAULT_TARGETS[1],
            'src_dir': root / 'stance-nli-v1' / 'onnx',
            'dst_dir': root / 'stance-nli-v1' / 'onnx-int8',
        },
    )

    reports = []
    for target in targets:
        report = quantize_model_directory(
            target['name'],
            target['src_dir'],
            target['dst_dir'],
            required_files=target['required_files'],
            optional_files=target['optional_files'],
        )
        reports.append(report)
        print(
            f"[{report['model']}] FP32: {report['fp32_bytes']:,} B ({report['fp32_mb']:.2f} MB) -> "
            f"INT8: {report['int8_bytes']:,} B ({report['int8_mb']:.2f} MB) | "
            f"Compression: {report['compression_ratio']:.2f}x (-{report['size_reduction_percent']:.2f}%)"
        )

    print(json.dumps({'quantized_models': reports}, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
