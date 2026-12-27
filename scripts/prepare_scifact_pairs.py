#!/usr/bin/env python3
"""Prepare positive (assertion, passage) training pairs from public allenai/scifact (train split only)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_PATH = REPO_ROOT / 'backend' / 'investigation-data' / 'train_pairs.jsonl'


def _clean_text(value: str) -> str:
    return ' '.join(str(value).split()).strip()


def _load_scifact_config(config_name: str):
    from datasets import load_dataset

    # Strictly load ONLY split='train' — never validation or test.
    try:
        return load_dataset('allenai/scifact', config_name, split='train', trust_remote_code=True)
    except (TypeError, ValueError, RuntimeError):
        return load_dataset('allenai/scifact', config_name, split='train', revision='refs/convert/parquet')


def extract_positive_pairs(claims_train, corpus_train) -> list[dict[str, str]]:
    corpus_by_id: dict[str, list[str]] = {}
    for doc in corpus_train:
        doc_id = str(doc.get('doc_id', '')).strip()
        abstract = doc.get('abstract') or []
        if doc_id and isinstance(abstract, list):
            corpus_by_id[doc_id] = [_clean_text(sentence) for sentence in abstract]

    seen: set[tuple[str, str]] = set()
    pairs: list[dict[str, str]] = []

    def add_pair(claim_text: str, doc_id: str, sentence_indices) -> None:
        assertion = _clean_text(claim_text)
        if not assertion or not doc_id or not sentence_indices:
            return
        abstract = corpus_by_id.get(str(doc_id).strip())
        if not abstract:
            return
        selected: list[str] = []
        for idx in sentence_indices:
            pos = int(idx)
            if 0 <= pos < len(abstract) and abstract[pos]:
                selected.append(abstract[pos])
        passage = _clean_text(' '.join(selected))
        if not passage:
            return
        key = (assertion, passage)
        if key not in seen:
            seen.add(key)
            pairs.append({'assertion': assertion, 'passage': passage})

    for row in claims_train:
        claim_text = row.get('claim', '')
        if 'evidence_doc_id' in row or 'evidence_sentences' in row:
            doc_id = str(row.get('evidence_doc_id') or '').strip()
            sentence_indices = row.get('evidence_sentences') or []
            if doc_id and sentence_indices:
                add_pair(claim_text, doc_id, sentence_indices)
        elif isinstance(row.get('evidence'), dict):
            for doc_id, rationales in row['evidence'].items():
                if not isinstance(rationales, list):
                    continue
                for rationale in rationales:
                    sentences = rationale.get('sentences') if isinstance(rationale, dict) else None
                    if sentences:
                        add_pair(claim_text, str(doc_id), sentences)

    return pairs


def prepare_scifact_pairs(output_path: Path | str = DEFAULT_OUTPUT_PATH) -> int:
    corpus_train = _load_scifact_config('corpus')
    claims_train = _load_scifact_config('claims')
    pairs = extract_positive_pairs(claims_train, corpus_train)
    if not pairs:
        raise RuntimeError('No positive (assertion, passage) pairs were extracted from allenai/scifact train split.')

    target = Path(output_path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + '.tmp')
    with tmp.open('w', encoding='utf-8') as handle:
        for pair in pairs:
            handle.write(json.dumps(pair, ensure_ascii=False, sort_keys=True) + '\n')
    tmp.replace(target)
    return len(pairs)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--output',
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help='Output JSONL path (default: backend/investigation-data/train_pairs.jsonl).',
    )
    args = parser.parse_args()
    count = prepare_scifact_pairs(args.output)
    print(f'Exported {count} deduplicated positive SciFact train pairs to {args.output}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
