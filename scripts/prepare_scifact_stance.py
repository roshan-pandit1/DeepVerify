#!/usr/bin/env python3
"""Prepare 3-class NLI stance training pairs from public allenai/scifact (train split only).

Maps:
  - SUPPORT cited evidence     -> "supporting"
  - CONTRADICT cited evidence  -> "contradicting"
  - Non-cited corpus passages  -> "unrelated" (balanced, deterministic seed 17)
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import random
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_PATH = REPO_ROOT / 'backend' / 'investigation-data' / 'stance_train.jsonl'
LABEL_MAP = {
    'SUPPORT': 'supporting',
    'SUPPORTS': 'supporting',
    'CONTRADICT': 'contradicting',
    'CONTRADICTS': 'contradicting',
    'REFUTES': 'contradicting',
}


def _clean_text(value: str) -> str:
    return ' '.join(str(value).split()).strip()


def _load_scifact_config(config_name: str):
    from datasets import load_dataset

    # Strictly load ONLY split='train' — never validation or test.
    try:
        return load_dataset('allenai/scifact', config_name, split='train', trust_remote_code=True)
    except (TypeError, ValueError, RuntimeError):
        return load_dataset('allenai/scifact', config_name, split='train', revision='refs/convert/parquet')


def build_stance_examples(claims_train, corpus_train, *, seed: int = 17) -> list[dict[str, str]]:
    corpus_by_id: dict[str, list[str]] = {}
    for doc in corpus_train:
        doc_id = str(doc.get('doc_id', '')).strip()
        abstract = doc.get('abstract') or []
        if doc_id and isinstance(abstract, list):
            cleaned_sentences = [_clean_text(s) for s in abstract if _clean_text(s)]
            if cleaned_sentences:
                corpus_by_id[doc_id] = cleaned_sentences

    ordered_doc_ids = sorted(corpus_by_id.keys(), key=lambda x: int(x) if x.isdigit() else x)
    all_claims: list[str] = []
    seen_claims: set[str] = set()
    cited_by_claim: dict[str, set[str]] = {}
    seen_pairs: set[tuple[str, str]] = set()
    examples: list[dict[str, str]] = []
    sentence_lengths: list[int] = []

    def record_claim(assertion: str) -> None:
        if assertion and assertion not in seen_claims:
            seen_claims.add(assertion)
            all_claims.append(assertion)
        cited_by_claim.setdefault(assertion, set())

    def add_labeled_pair(assertion: str, doc_id: str, sentence_indices, raw_label: str) -> None:
        mapped = LABEL_MAP.get(str(raw_label).strip().upper())
        if not mapped or not assertion or not doc_id or not sentence_indices:
            return
        abstract = corpus_by_id.get(str(doc_id).strip())
        if not abstract:
            return
        selected = [
            abstract[int(idx)]
            for idx in sentence_indices
            if 0 <= int(idx) < len(abstract) and abstract[int(idx)]
        ]
        passage = _clean_text(' '.join(selected))
        if not passage:
            return
        key = (assertion, passage)
        if key not in seen_pairs:
            seen_pairs.add(key)
            sentence_lengths.append(max(1, len(selected)))
            examples.append({'assertion': assertion, 'passage': passage, 'label': mapped})

    for row in claims_train:
        assertion = _clean_text(row.get('claim', ''))
        if not assertion:
            continue
        record_claim(assertion)
        for cited_id in row.get('cited_doc_ids') or []:
            cited_by_claim[assertion].add(str(cited_id).strip())

        if 'evidence_doc_id' in row or 'evidence_sentences' in row:
            doc_id = str(row.get('evidence_doc_id') or '').strip()
            if doc_id:
                cited_by_claim[assertion].add(doc_id)
            sentence_indices = row.get('evidence_sentences') or []
            raw_label = str(row.get('evidence_label') or '').strip()
            if doc_id and sentence_indices and raw_label:
                add_labeled_pair(assertion, doc_id, sentence_indices, raw_label)
        elif isinstance(row.get('evidence'), dict):
            for doc_id, rationales in row['evidence'].items():
                cited_by_claim[assertion].add(str(doc_id).strip())
                if not isinstance(rationales, list):
                    continue
                for rationale in rationales:
                    if isinstance(rationale, dict) and rationale.get('sentences') and rationale.get('label'):
                        add_labeled_pair(assertion, str(doc_id), rationale['sentences'], rationale['label'])

    counts = Counter(item['label'] for item in examples)
    target_unrelated = max(1, round((counts['supporting'] + counts['contradicting']) / 2))
    if not sentence_lengths:
        sentence_lengths = [1, 2]

    rng = random.Random(seed)
    unrelated_added = 0
    claim_cursor = 0
    max_attempts = max(1000, target_unrelated * 25)
    attempts = 0

    while unrelated_added < target_unrelated and attempts < max_attempts and all_claims and ordered_doc_ids:
        attempts += 1
        assertion = all_claims[claim_cursor % len(all_claims)]
        claim_cursor += 1
        doc_id = rng.choice(ordered_doc_ids)
        if doc_id in cited_by_claim.get(assertion, set()):
            continue
        abstract = corpus_by_id[doc_id]
        window = min(len(abstract), rng.choice(sentence_lengths))
        start = rng.randint(0, len(abstract) - window)
        passage = _clean_text(' '.join(abstract[start:start + window]))
        if not passage:
            continue
        key = (assertion, passage)
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        examples.append({'assertion': assertion, 'passage': passage, 'label': 'unrelated'})
        unrelated_added += 1

    return examples


def prepare_scifact_stance(output_path: Path | str = DEFAULT_OUTPUT_PATH, *, seed: int = 17) -> dict[str, int]:
    corpus_train = _load_scifact_config('corpus')
    claims_train = _load_scifact_config('claims')
    examples = build_stance_examples(claims_train, corpus_train, seed=seed)
    if not examples:
        raise RuntimeError('No stance training examples extracted from allenai/scifact train split.')

    target = Path(output_path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + '.tmp')
    with tmp.open('w', encoding='utf-8') as handle:
        for row in examples:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + '\n')
    tmp.replace(target)

    counts = Counter(row['label'] for row in examples)
    return {
        'supporting': counts['supporting'],
        'contradicting': counts['contradicting'],
        'unrelated': counts['unrelated'],
        'total': len(examples),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--output',
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help='Output JSONL path (default: backend/investigation-data/stance_train.jsonl).',
    )
    parser.add_argument('--seed', type=int, default=17, help='Deterministic RNG seed (default: 17).')
    args = parser.parse_args()
    summary = prepare_scifact_stance(args.output, seed=args.seed)
    print(json.dumps({**summary, 'path': str(args.output)}, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
