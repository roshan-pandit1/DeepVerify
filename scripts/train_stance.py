#!/usr/bin/env python3
"""Offline fine-tuning of cross-encoder/nli-deberta-v3-small and ONNX export for local-nli-v1."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import math
import os
os.environ.setdefault('TOKENIZERS_PARALLELISM', 'false')
import random
import shutil
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / 'backend'
DEFAULT_BASE_MODEL = 'cross-encoder/nli-deberta-v3-small'
DEFAULT_PAIRS_PATH = BACKEND_DIR / 'investigation-data' / 'stance_train.jsonl'
STANCE_VERSION = 'local-nli-v1'
ALLOWED_LABELS = {'supporting', 'contradicting', 'unrelated'}
FORBIDDEN_SPLITS = {'validation', 'holdout', 'test', 'dev', 'development'}


def _default_output_dir() -> Path:
    raw = os.getenv('INVESTIGATION_ARTIFACTS', 'investigation-data')
    artifacts = Path(raw).expanduser()
    if not artifacts.is_absolute():
        artifacts = BACKEND_DIR / artifacts
    return artifacts / 'models' / 'stance-nli-v1' / 'onnx'


def load_stance_rows(jsonl_path: Path | str) -> list[dict[str, str]]:
    path = Path(jsonl_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f'Stance training JSONL file not found: {path}')
    rows: list[dict[str, str]] = []
    with path.open('r', encoding='utf-8') as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                item = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f'Invalid JSON on line {line_number} of {path}: {exc}') from exc
            if not isinstance(item, dict):
                raise ValueError(f'Expected JSON object on line {line_number} of {path}.')
            split = str(item.get('split') or item.get('partition') or '').strip().lower()
            if split in FORBIDDEN_SPLITS:
                raise ValueError(f"Forbidden non-train split '{split}' on line {line_number}.")
            if item.get('fixture') is True or item.get('synthetic') is True:
                raise ValueError(f'Fixture/synthetic record rejected on line {line_number}.')
            assertion = item.get('assertion')
            passage = item.get('passage')
            label = item.get('label')
            if not isinstance(assertion, str) or not assertion.strip():
                raise ValueError(f"Missing non-empty 'assertion' on line {line_number}.")
            if not isinstance(passage, str) or not passage.strip():
                raise ValueError(f"Missing non-empty 'passage' on line {line_number}.")
            if not isinstance(label, str) or label.strip() not in ALLOWED_LABELS:
                raise ValueError(
                    f"Invalid 'label' ({label!r}) on line {line_number}; expected {sorted(ALLOWED_LABELS)}."
                )
            rows.append({
                'assertion': assertion.strip(),
                'passage': passage.strip(),
                'label': label.strip(),
            })
    if not rows:
        raise ValueError(f'No valid stance training examples found in {path}.')
    present = {r['label'] for r in rows}
    if present != ALLOWED_LABELS:
        raise ValueError(f'All 3 stance classes are required for training; got {sorted(present)}.')
    return rows


def _align_pretrained_labels(id2label_raw: dict) -> dict[int, str]:
    aligned: dict[int, str] = {}
    for raw_idx, raw_name in (id2label_raw or {}).items():
        idx = int(raw_idx)
        lowered = str(raw_name).strip().lower()
        if 'contradict' in lowered:
            aligned[idx] = 'contradicting'
        elif 'entail' in lowered or 'support' in lowered:
            aligned[idx] = 'supporting'
        elif 'neutral' in lowered or 'unrelat' in lowered:
            aligned[idx] = 'unrelated'
    if set(aligned.keys()) == {0, 1, 2} and set(aligned.values()) == ALLOWED_LABELS:
        return aligned
    return {0: 'contradicting', 1: 'supporting', 2: 'unrelated'}


def _require_training_deps():
    try:
        import numpy as np
        import onnxruntime as ort
        import torch
        from optimum.onnxruntime import ORTModelForSequenceClassification
        from tokenizers import Tokenizer
        from torch.utils.data import DataLoader, Dataset
        from transformers import (
            AutoConfig,
            AutoModelForSequenceClassification,
            AutoTokenizer,
            get_linear_schedule_with_warmup,
        )
    except ImportError as exc:
        raise RuntimeError(
            'Missing offline NLI training dependencies. Install them in .venv-train with: '
            '.venv-train/bin/pip install -r scripts/requirements-embedder-train.txt'
        ) from exc
    return (
        np,
        ort,
        torch,
        ORTModelForSequenceClassification,
        Tokenizer,
        DataLoader,
        Dataset,
        AutoConfig,
        AutoModelForSequenceClassification,
        AutoTokenizer,
        get_linear_schedule_with_warmup,
    )


def _select_device(torch, model, tokenizer):
    if torch.cuda.is_available():
        return torch.device('cuda')
    if hasattr(torch.backends, 'mps') and torch.backends.mps.is_available():
        try:
            mps_device = torch.device('mps')
            model.to(mps_device)
            probe = tokenizer(['Premise probe.'], ['Hypothesis probe.'], return_tensors='pt', padding=True)
            probe = {k: v.to(mps_device) for k, v in probe.items()}
            out = model(**probe, labels=torch.tensor([0], dtype=torch.long, device=mps_device))
            out.loss.backward()
            model.zero_grad(set_to_none=True)
            return mps_device
        except Exception:
            model.to('cpu')
            model.zero_grad(set_to_none=True)
    return torch.device('cpu')


def train_and_export_stance(
    pairs_path: Path | str = DEFAULT_PAIRS_PATH,
    *,
    output_dir: Path | str | None = None,
    base_model: str = DEFAULT_BASE_MODEL,
    epochs: int = 3,
    batch_size: int = 16,
    learning_rate: float = 2e-5,
    warmup_ratio: float = 0.1,
    train_max_length: int = 256,
    export_max_length: int = 512,
    seed: int = 17,
) -> dict:
    rows = load_stance_rows(pairs_path)
    (
        np,
        ort,
        torch,
        ORTModelForSequenceClassification,
        Tokenizer,
        DataLoader,
        Dataset,
        AutoConfig,
        AutoModelForSequenceClassification,
        AutoTokenizer,
        get_linear_schedule_with_warmup,
    ) = _require_training_deps()

    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)

    target_dir = Path(output_dir).expanduser().resolve() if output_dir else _default_output_dir().resolve()
    target_dir.parent.mkdir(parents=True, exist_ok=True)

    config = AutoConfig.from_pretrained(base_model)
    id2label = _align_pretrained_labels(getattr(config, 'id2label', {}))
    label2id = {label: idx for idx, label in id2label.items()}
    config.num_labels = 3
    config.id2label = id2label
    config.label2id = label2id

    tokenizer = AutoTokenizer.from_pretrained(base_model, use_fast=True)
    model = AutoModelForSequenceClassification.from_pretrained(base_model, config=config)

    # Pre-build deterministic per-epoch shuffled batches with pad_to_multiple_of=32
    # before initializing MPS to avoid Rayon/Metal contention and dynamic shape recompilation.
    eff_batch_size = min(batch_size, len(rows))
    epoch_batches = []
    batch_rng = random.Random(seed)
    indices = list(range(len(rows)))
    for _ in range(epochs):
        shuffled = list(indices)
        batch_rng.shuffle(shuffled)
        batches_for_epoch = []
        for start in range(0, len(shuffled), eff_batch_size):
            chunk = [rows[i] for i in shuffled[start:start + eff_batch_size]]
            # Premise = passage, hypothesis = assertion (matches LocalOnnxStanceClassifier).
            passages = [b['passage'] for b in chunk]
            assertions = [b['assertion'] for b in chunk]
            targets = torch.tensor([label2id[b['label']] for b in chunk], dtype=torch.long)
            encoded = tokenizer(
                passages,
                assertions,
                padding=True,
                truncation=True,
                max_length=train_max_length,
                pad_to_multiple_of=32,
                return_tensors='pt',
            )
            batches_for_epoch.append((encoded, targets))
        epoch_batches.append(batches_for_epoch)

    device = _select_device(torch, model, tokenizer)
    model.to(device)
    print(f'Starting fine-tuning on {len(rows)} examples ({len(epoch_batches[0])} steps/epoch, device={device})...', flush=True)

    class_counts = Counter(r['label'] for r in rows)
    total_rows = len(rows)
    weights = torch.tensor(
        [total_rows / (3.0 * max(1, class_counts[id2label[i]])) for i in range(3)],
        dtype=torch.float32,
        device=device,
    )
    criterion = torch.nn.CrossEntropyLoss(weight=weights)

    optimizer = torch.optim.AdamW(model.parameters(), lr=learning_rate, weight_decay=0.01)
    total_steps = max(1, sum(len(b) for b in epoch_batches))
    warmup_steps = int(math.ceil(total_steps * warmup_ratio))
    scheduler = get_linear_schedule_with_warmup(
        optimizer,
        num_warmup_steps=warmup_steps,
        num_training_steps=total_steps,
    )

    train_start = time.monotonic()
    epoch_metrics: list[dict[str, float]] = []
    model.train()
    for epoch, batches in enumerate(epoch_batches, start=1):
        running_loss = 0.0
        correct = 0
        seen = 0
        for encoded, targets in batches:
            optimizer.zero_grad(set_to_none=True)
            encoded = {k: v.to(device) for k, v in encoded.items()}
            targets = targets.to(device)
            outputs = model(**encoded)
            loss = criterion(outputs.logits, targets)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), max_norm=1.0)
            optimizer.step()
            scheduler.step()

            batch_n = int(targets.size(0))
            running_loss += float(loss.item()) * batch_n
            preds = torch.argmax(outputs.logits.detach(), dim=-1)
            correct += int((preds == targets).sum().item())
            seen += batch_n

        if device.type == 'mps' and hasattr(torch, 'mps'):
            torch.mps.synchronize()
        avg_loss = running_loss / max(1, seen)
        acc = correct / max(1, seen)
        epoch_metrics.append({'epoch': epoch, 'loss': round(avg_loss, 4), 'accuracy': round(acc, 4)})
        print(f'Epoch {epoch}/{epochs} - loss: {avg_loss:.4f} - train_acc: {acc:.4f} (device={device})', flush=True)

    train_seconds = round(time.monotonic() - train_start, 2)
    print(f'Fine-tuning finished in {train_seconds:.2f}s; exporting ONNX model...', flush=True)
    model.eval()
    model.to('cpu')

    with tempfile.TemporaryDirectory(prefix='stance-ft-', dir=str(target_dir.parent)) as temp_dir:
        checkpoint_dir = Path(temp_dir) / 'checkpoint'
        model.save_pretrained(str(checkpoint_dir))
        tokenizer.save_pretrained(str(checkpoint_dir))

        if target_dir.exists():
            shutil.rmtree(target_dir)
        target_dir.mkdir(parents=True, exist_ok=True)

        ort_model = ORTModelForSequenceClassification.from_pretrained(str(checkpoint_dir), export=True)
        ort_model.save_pretrained(str(target_dir))
        fast_tok = AutoTokenizer.from_pretrained(str(checkpoint_dir), use_fast=True)
        fast_tok.save_pretrained(str(target_dir))

    label_config = {
        'version': STANCE_VERSION,
        'base_model': base_model,
        'input_order': ['passage', 'assertion'],
        'abstain_label': 'needing review',
        'default_confidence_threshold': 0.65,
        'id2label': {str(k): v for k, v in sorted(id2label.items())},
        'label2id': {k: int(v) for k, v in sorted(label2id.items())},
        'max_length': export_max_length,
        'seed': seed,
        'epochs': epochs,
        'learning_rate': learning_rate,
        'train_examples': total_rows,
        'class_counts': dict(class_counts),
        'train_seconds': train_seconds,
        'epoch_metrics': epoch_metrics,
    }
    label_config_path = target_dir / 'label_config.json'
    label_config_path.write_text(json.dumps(label_config, indent=2, sort_keys=True) + '\n', encoding='utf-8')

    model_file = target_dir / 'model.onnx'
    tokenizer_file = target_dir / 'tokenizer.json'
    if not model_file.is_file() or not tokenizer_file.is_file() or not label_config_path.is_file():
        raise RuntimeError(
            f'Incomplete ONNX stance export in {target_dir}; required model.onnx, tokenizer.json, label_config.json.'
        )

    # Smoke-verify exported CPU ONNX session + fast tokenizer.json before returning.
    raw_tok = Tokenizer.from_file(str(tokenizer_file))
    raw_tok.enable_truncation(max_length=export_max_length)
    sess = ort.InferenceSession(str(model_file), providers=['CPUExecutionProvider'])
    enc = raw_tok.encode('The observatory opened in Oslo in 2024.', 'The observatory opened in Oslo in 2024.')
    input_names = {inp.name for inp in sess.get_inputs()}
    feeds = {
        'input_ids': np.asarray([enc.ids], dtype=np.int64),
        'attention_mask': np.asarray([enc.attention_mask], dtype=np.int64),
    }
    if 'token_type_ids' in input_names:
        type_ids = enc.type_ids if enc.type_ids else [0] * len(enc.ids)
        feeds['token_type_ids'] = np.asarray([type_ids], dtype=np.int64)
    probe_out = sess.run(None, feeds)
    if not probe_out or np.asarray(probe_out[0]).shape != (1, 3):
        raise RuntimeError(f'Unexpected ONNX stance output shape from {model_file}: {np.asarray(probe_out[0]).shape}')

    return {
        **label_config,
        'output_dir': str(target_dir),
        'model_onnx_bytes': model_file.stat().st_size,
        'tokenizer_json_bytes': tokenizer_file.stat().st_size,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--pairs',
        type=Path,
        default=DEFAULT_PAIRS_PATH,
        help='Input stance training JSONL (default: backend/investigation-data/stance_train.jsonl).',
    )
    parser.add_argument(
        '--output-dir',
        type=Path,
        default=None,
        help='Destination ONNX directory (default: backend/investigation-data/models/stance-nli-v1/onnx).',
    )
    parser.add_argument('--base-model', default=DEFAULT_BASE_MODEL)
    parser.add_argument('--epochs', type=int, default=3)
    parser.add_argument('--batch-size', type=int, default=16)
    parser.add_argument('--lr', type=float, default=2e-5)
    parser.add_argument('--warmup-ratio', type=float, default=0.1)
    parser.add_argument('--max-length', type=int, default=256)
    parser.add_argument('--seed', type=int, default=17)
    args = parser.parse_args(argv)

    summary = train_and_export_stance(
        args.pairs,
        output_dir=args.output_dir,
        base_model=args.base_model,
        epochs=args.epochs,
        batch_size=args.batch_size,
        learning_rate=args.lr,
        warmup_ratio=args.warmup_ratio,
        train_max_length=args.max_length,
        seed=args.seed,
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
