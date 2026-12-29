#!/usr/bin/env python3
"""Offline fine-tuning of BAAI/bge-small-en-v1.5 and CPU ONNX export for local-onnx-v1.

Training dependencies live in scripts/requirements-embedder-train.txt so the
production backend image remains free of PyTorch/Transformers.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import shutil
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / 'backend'
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

DEFAULT_BASE_MODEL = 'BAAI/bge-small-en-v1.5'
DEFAULT_OUTPUT_DIR = BACKEND_DIR / 'investigation-data' / 'models' / 'embedder-v1' / 'onnx'
EMBEDDING_VERSION = 'local-onnx-v1'
FORBIDDEN_SPLITS = {'validation', 'holdout', 'test', 'dev', 'development'}


def _default_output_dir() -> Path:
    raw = os.getenv('INVESTIGATION_ARTIFACTS', 'investigation-data')
    artifacts = Path(raw).expanduser()
    if not artifacts.is_absolute():
        artifacts = BACKEND_DIR / artifacts
    return artifacts / 'models' / 'embedder-v1' / 'onnx'


def export_train_pairs(dataset_id: str, output_path: Path | str) -> dict:
    """Export approved live relevance pairs strictly from the train partition of a frozen dataset."""
    from investigation import datasets, splitting
    from investigation.store import connect, migrate, rows

    migrate()
    data = datasets.load(dataset_id, frozen=True)
    if data['dataset']['synthetic']:
        raise ValueError('Synthetic evaluation datasets cannot be exported for embedder training.')

    with connect() as db:
        if db.execute('SELECT 1 FROM evaluation_holdout_locks WHERE dataset_id=?', (dataset_id,)).fetchone():
            raise ValueError('Final holdout audit already started; dataset is closed for model training.')
        offline_claims = {
            r['claim_id']
            for r in rows(db, "SELECT claim_id FROM investigations WHERE provider='offline'")
        }
        external_reserved = rows(
            db,
            '''SELECT c.* FROM evaluation_cases c
               JOIN evaluation_datasets d ON d.id = c.dataset_id
               WHERE d.state = 'frozen' AND d.synthetic = 0
                 AND c.split IN ('validation', 'holdout')''',
        )
    for item in external_reserved:
        item['snapshot'] = json.loads(item['snapshot_json'])

    dataset_reserved = [c for c in data['cases'] if c['split'] in {'validation', 'holdout'}]
    reserved_components = {
        c['component'] for c in dataset_reserved if c.get('component')
    }
    all_reserved = dataset_reserved + external_reserved

    excluded_validation = sum(1 for c in data['cases'] if c['split'] == 'validation')
    excluded_holdout = sum(1 for c in data['cases'] if c['split'] == 'holdout')
    excluded_fixtures = 0
    excluded_connected = 0
    seen: set[tuple[str, str]] = set()
    pairs: list[dict[str, str]] = []

    for case in data['cases']:
        if case['split'] != 'train':
            continue
        if case.get('component') in reserved_components or any(splitting.connected(case, res) for res in all_reserved):
            excluded_connected += 1
            continue
        snapshot = case['snapshot']
        if snapshot.get('claim_id') in offline_claims:
            excluded_fixtures += len(snapshot.get('evidence', []))
            continue
        assertion_text = str(snapshot.get('assertion_text', '')).strip()
        if not assertion_text:
            continue
        for evidence in snapshot.get('evidence', []):
            if evidence.get('fixture'):
                excluded_fixtures += 1
                continue
            if datasets.approved(case, evidence['id'], 'relevance') != 'relevant':
                continue
            passage = str(evidence.get('content_snippet', '')).strip()
            if not passage:
                continue
            key = (assertion_text, passage)
            if key not in seen:
                seen.add(key)
                pairs.append({'assertion': assertion_text, 'passage': passage})

    target = Path(output_path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + '.tmp')
    with tmp.open('w', encoding='utf-8') as handle:
        for pair in pairs:
            handle.write(json.dumps(pair, ensure_ascii=False, sort_keys=True) + '\n')
    tmp.replace(target)

    return {
        'dataset_id': dataset_id,
        'dataset_hash': data['dataset']['frozen_hash'],
        'partition': 'train',
        'pairs': len(pairs),
        'path': str(target),
        'excluded_validation_cases': excluded_validation,
        'excluded_holdout_cases': excluded_holdout,
        'excluded_reserved_connected_cases': excluded_connected,
        'excluded_fixture_evidence': excluded_fixtures,
    }


def load_training_pairs(jsonl_path: Path | str) -> list[dict[str, str]]:
    """Load and validate {"assertion": "...", "passage": "..."} training pairs from JSONL."""
    path = Path(jsonl_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f'Training pairs JSONL file not found: {path}')

    pairs: list[dict[str, str]] = []
    with path.open('r', encoding='utf-8') as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f'Invalid JSON on line {line_number} of {path}: {exc}') from exc
            if not isinstance(record, dict):
                raise ValueError(f'Expected JSON object on line {line_number} of {path}.')
            split = str(record.get('split') or record.get('partition') or '').strip().lower()
            if split in FORBIDDEN_SPLITS:
                raise ValueError(
                    f"Forbidden non-train split '{split}' on line {line_number}; "
                    'only train-partition pairs may train the embedder.'
                )
            if record.get('fixture') is True or record.get('synthetic') is True:
                raise ValueError(
                    f'Offline fixture or synthetic pair rejected on line {line_number}; '
                    'train only on approved live relevance pairs.'
                )
            assertion = record.get('assertion')
            passage = record.get('passage')
            if not isinstance(assertion, str) or not assertion.strip():
                raise ValueError(f"Missing non-empty 'assertion' on line {line_number} of {path}.")
            if not isinstance(passage, str) or not passage.strip():
                raise ValueError(f"Missing non-empty 'passage' on line {line_number} of {path}.")
            pairs.append({'assertion': assertion.strip(), 'passage': passage.strip()})

    if not pairs:
        raise ValueError(f'No valid training pairs found in {path}.')
    return pairs


def _require_training_dependencies():
    try:
        import numpy as np
        import torch
        from optimum.onnxruntime import ORTModelForFeatureExtraction
        from sentence_transformers import InputExample, SentenceTransformer, losses
        from torch.utils.data import DataLoader
        from transformers import AutoTokenizer
    except ImportError as exc:
        raise RuntimeError(
            'Missing offline embedder training dependencies. Install them in an isolated '
            'training environment with: pip install -r scripts/requirements-embedder-train.txt'
        ) from exc
    return np, torch, DataLoader, InputExample, SentenceTransformer, losses, ORTModelForFeatureExtraction, AutoTokenizer


def export_checkpoint_to_onnx(
    checkpoint_dir: Path,
    output_dir: Path,
    *,
    base_model: str,
    train_pairs: int,
    max_length: int = 512,
) -> dict:
    _, _, _, _, _, _, ORTModelForFeatureExtraction, AutoTokenizer = _require_training_dependencies()

    output_dir = output_dir.expanduser().resolve()
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    ort_model = ORTModelForFeatureExtraction.from_pretrained(str(checkpoint_dir), export=True)
    ort_model.save_pretrained(str(output_dir))

    tokenizer = AutoTokenizer.from_pretrained(str(checkpoint_dir), use_fast=True)
    tokenizer.save_pretrained(str(output_dir))

    model_file = output_dir / 'model.onnx'
    tokenizer_file = output_dir / 'tokenizer.json'
    if not model_file.is_file() or not tokenizer_file.is_file():
        raise RuntimeError(f'ONNX export incomplete in {output_dir}; expected model.onnx and tokenizer.json.')

    # Smoke-verify exported artifact with CPU onnxruntime + tokenizers before returning.
    import numpy as np
    import onnxruntime as ort
    from tokenizers import Tokenizer

    tok = Tokenizer.from_file(str(tokenizer_file))
    tok.enable_truncation(max_length=max_length)
    sess = ort.InferenceSession(str(model_file), providers=['CPUExecutionProvider'])
    enc = tok.encode('ONNX export verification probe.')
    input_names = {inp.name for inp in sess.get_inputs()}
    feeds = {
        'input_ids': np.asarray([enc.ids], dtype=np.int64),
        'attention_mask': np.asarray([enc.attention_mask], dtype=np.int64),
    }
    if 'token_type_ids' in input_names:
        type_ids = enc.type_ids if enc.type_ids else [0] * len(enc.ids)
        feeds['token_type_ids'] = np.asarray([type_ids], dtype=np.int64)
    outputs = sess.run(None, feeds)
    if not outputs or np.asarray(outputs[0]).ndim != 3:
        raise RuntimeError(f'Unexpected ONNX output tensor shape from {model_file}.')
    hidden_dim = int(np.asarray(outputs[0]).shape[2])
    manifest = {
        'embedding_version': EMBEDDING_VERSION,
        'base_model': base_model,
        'dimensions': hidden_dim,
        'pooling': 'attention_masked_mean',
        'normalization': 'l2_float32',
        'max_length': max_length,
        'train_pairs': train_pairs,
    }
    (output_dir / 'embedder_manifest.json').write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + '\n',
        encoding='utf-8',
    )
    return {**manifest, 'output_dir': str(output_dir)}


def fine_tune_and_export(
    pairs_path: Path | str,
    *,
    output_dir: Path | str | None = None,
    base_model: str = DEFAULT_BASE_MODEL,
    epochs: int = 3,
    batch_size: int = 16,
    learning_rate: float = 2e-5,
    warmup_ratio: float = 0.1,
    max_length: int = 512,
    seed: int = 17,
) -> dict:
    if epochs < 1 or batch_size < 1 or max_length < 8:
        raise ValueError('epochs >= 1, batch_size >= 1, and max_length >= 8 are required.')
    pairs = load_training_pairs(pairs_path)
    np, torch, DataLoader, InputExample, SentenceTransformer, losses, _, _ = _require_training_dependencies()

    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)

    target_dir = Path(output_dir).expanduser().resolve() if output_dir else _default_output_dir().resolve()
    target_dir.parent.mkdir(parents=True, exist_ok=True)

    model = SentenceTransformer(base_model)
    model.max_seq_length = max_length

    examples = [InputExample(texts=[item['assertion'], item['passage']]) for item in pairs]
    effective_batch = min(batch_size, len(examples))
    generator = torch.Generator()
    generator.manual_seed(seed)
    dataloader = DataLoader(
        examples,
        shuffle=True,
        batch_size=effective_batch,
        drop_last=len(examples) > effective_batch,
        generator=generator,
    )
    train_loss = losses.MultipleNegativesRankingLoss(model)
    total_steps = max(1, len(dataloader) * epochs)
    warmup_steps = int(math.ceil(total_steps * warmup_ratio))

    with tempfile.TemporaryDirectory(prefix='embedder-ft-', dir=str(target_dir.parent)) as temp_dir:
        checkpoint_dir = Path(temp_dir) / 'checkpoint'
        model.fit(
            train_objectives=[(dataloader, train_loss)],
            epochs=epochs,
            warmup_steps=warmup_steps,
            optimizer_params={'lr': learning_rate},
            output_path=str(checkpoint_dir),
            show_progress_bar=True,
        )
        if not checkpoint_dir.is_dir():
            model.save(str(checkpoint_dir))
        return export_checkpoint_to_onnx(
            checkpoint_dir,
            target_dir,
            base_model=base_model,
            train_pairs=len(pairs),
            max_length=max_length,
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--pairs',
        type=Path,
        default=None,
        help='JSONL path of {"assertion": "...", "passage": "..."} train-only pairs.',
    )
    parser.add_argument(
        '--export-dataset',
        default=None,
        metavar='DATASET_ID',
        help='Export approved live relevance pairs strictly from the train partition of a frozen evaluation dataset.',
    )
    parser.add_argument(
        '--export-only',
        action='store_true',
        help='Stop after exporting train-partition JSONL pairs from --export-dataset.',
    )
    parser.add_argument('--base-model', default=DEFAULT_BASE_MODEL, help='Base SentenceTransformer model ID.')
    parser.add_argument(
        '--output-dir',
        type=Path,
        default=None,
        help='Destination ONNX directory (default: backend/investigation-data/models/embedder-v1/onnx).',
    )
    parser.add_argument('--epochs', type=int, default=3)
    parser.add_argument('--batch-size', type=int, default=16)
    parser.add_argument('--lr', type=float, default=2e-5)
    parser.add_argument('--warmup-ratio', type=float, default=0.1)
    parser.add_argument('--max-length', type=int, default=512)
    parser.add_argument('--seed', type=int, default=17)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.export_dataset and not args.pairs:
        parser.error('Provide --pairs <train.jsonl> and/or --export-dataset <frozen_dataset_id>.')
    if args.export_only and not args.export_dataset:
        parser.error('--export-only requires --export-dataset <frozen_dataset_id>.')

    output_dir = args.output_dir or _default_output_dir()
    pairs_path = args.pairs
    result: dict = {}

    if args.export_dataset:
        if pairs_path is None:
            pairs_path = output_dir.parent / f'train-pairs-{args.export_dataset}.jsonl'
        exported = export_train_pairs(args.export_dataset, pairs_path)
        result['exported'] = exported
        if args.export_only:
            print(json.dumps(exported, indent=2, sort_keys=True))
            return 0

    assert pairs_path is not None
    trained = fine_tune_and_export(
        pairs_path,
        output_dir=output_dir,
        base_model=args.base_model,
        epochs=args.epochs,
        batch_size=args.batch_size,
        learning_rate=args.lr,
        warmup_ratio=args.warmup_ratio,
        max_length=args.max_length,
        seed=args.seed,
    )
    result['trained'] = trained
    print(json.dumps(result if 'exported' in result else trained, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
