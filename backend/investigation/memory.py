from __future__ import annotations

import hashlib
import os
from typing import Protocol

import numpy as np

from .onnx_embedder import (
    EMBEDDING_VERSION as ONNX_EMBEDDING_VERSION,
    EmbeddingError,
    LocalOnnxEmbedder,
    blob_to_vector,
    load_onnx_embedder,
    vector_to_blob,
)
from .ranking import tokens
from .store import now, rows

REUSE_NOTE = 'Related research reference only; evidence is freshly retrieved for every run.'


class Embedding(Protocol):
    version: str
    def encode(self, text: str): ...


class LexicalMemory:
    version = 'lexical-jaccard-v1'

    def encode(self, text):
        return tokens(text)


def provider(name: str | None = None) -> Embedding:
    raw = name if name is not None else os.getenv('EMBEDDING_PROVIDER', LexicalMemory.version)
    selected = raw.strip()
    if selected == LexicalMemory.version:
        return LexicalMemory()
    if selected == ONNX_EMBEDDING_VERSION:
        return load_onnx_embedder()
    raise EmbeddingError(
        f"Unknown EMBEDDING_PROVIDER '{selected}'. Choose '{LexicalMemory.version}' or '{ONNX_EMBEDDING_VERSION}'."
    )


def validate_provider() -> Embedding:
    return provider()


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def upsert_memory_embedding(
    db,
    claim_id: str,
    vector: np.ndarray,
    *,
    embedding_version: str,
    text: str = '',
) -> None:
    inv = db.execute('SELECT provider FROM investigations WHERE claim_id=?', (claim_id,)).fetchone()
    if not inv:
        raise ValueError(f'Investigation not found for claim_id={claim_id}')
    arr = np.asarray(vector, dtype=np.float32)
    blob = vector_to_blob(arr)
    fixture = int(inv['provider'] == 'offline')
    db.execute(
        '''INSERT INTO memory_embeddings
           (claim_id, embedding_version, provider, fixture, dimensions, vector, text_hash, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(claim_id, embedding_version) DO UPDATE SET
             provider=excluded.provider,
             fixture=excluded.fixture,
             dimensions=excluded.dimensions,
             vector=excluded.vector,
             text_hash=excluded.text_hash,
             created_at=excluded.created_at''',
        (claim_id, embedding_version, inv['provider'], fixture, int(arr.size), blob, _text_hash(text), now()),
    )


def upsert_assertion_embedding(
    db,
    assertion_id: str,
    vector: np.ndarray,
    *,
    embedding_version: str,
    text: str = '',
) -> None:
    row = db.execute(
        '''SELECT a.claim_id, i.provider
           FROM assertions a JOIN investigations i ON i.claim_id = a.claim_id
           WHERE a.id = ?''',
        (assertion_id,),
    ).fetchone()
    if not row:
        raise ValueError(f'Assertion not found for assertion_id={assertion_id}')
    arr = np.asarray(vector, dtype=np.float32)
    blob = vector_to_blob(arr)
    fixture = int(row['provider'] == 'offline')
    db.execute(
        '''INSERT INTO assertion_embeddings
           (assertion_id, claim_id, embedding_version, fixture, dimensions, vector, text_hash, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(assertion_id, embedding_version) DO UPDATE SET
             claim_id=excluded.claim_id,
             fixture=excluded.fixture,
             dimensions=excluded.dimensions,
             vector=excluded.vector,
             text_hash=excluded.text_hash,
             created_at=excluded.created_at''',
        (assertion_id, row['claim_id'], embedding_version, fixture, int(arr.size), blob, _text_hash(text), now()),
    )


def index_investigation(db, claim_id: str, encoder: Embedding | None = None) -> Embedding:
    enc = encoder if encoder is not None else provider()
    if enc.version == LexicalMemory.version:
        return enc
    inv = db.execute('SELECT claim_id, provider, memory_text FROM investigations WHERE claim_id=?', (claim_id,)).fetchone()
    if not inv:
        return enc
    assertion_rows = rows(db, 'SELECT id, assertion_text FROM assertions WHERE claim_id=? ORDER BY rowid', (claim_id,))
    texts = [inv['memory_text'], *[a['assertion_text'] for a in assertion_rows]]
    if isinstance(enc, LocalOnnxEmbedder):
        vectors = enc.encode_batch(texts)
    else:
        vectors = np.stack([np.asarray(enc.encode(t), dtype=np.float32) for t in texts], axis=0)
    upsert_memory_embedding(db, claim_id, vectors[0], embedding_version=enc.version, text=inv['memory_text'])
    for assertion, vec in zip(assertion_rows, vectors[1:]):
        upsert_assertion_embedding(
            db,
            assertion['id'],
            vec,
            embedding_version=enc.version,
            text=assertion['assertion_text'],
        )
    return enc


def similar_memories(
    db,
    query_vector: np.ndarray,
    *,
    embedding_version: str,
    fixture: int | bool,
    provider_name: str | None = None,
    exclude_claim_id: str | None = None,
    limit: int = 5,
    min_similarity: float = 0.1,
) -> list[dict]:
    q = np.asarray(query_vector, dtype=np.float32)
    if q.ndim != 1 or q.size == 0:
        raise ValueError('query_vector must be a non-empty 1D float32 array.')
    expected_fixture = int(bool(fixture))
    stored = rows(
        db,
        '''SELECT i.*, m.vector AS _vector_blob, m.dimensions AS _vector_dims
           FROM memory_embeddings m
           JOIN investigations i ON i.claim_id = m.claim_id
           WHERE m.embedding_version = ?
             AND m.fixture = ?
             AND (i.provider = 'offline') = ?
             AND (? IS NULL OR i.provider = ?)
             AND (? IS NULL OR i.claim_id != ?)''',
        (
            embedding_version,
            expected_fixture,
            expected_fixture,
            provider_name,
            provider_name,
            exclude_claim_id,
            exclude_claim_id,
        ),
    )
    if not stored:
        return []
    vectors = []
    valid_rows = []
    for item in stored:
        blob = item.pop('_vector_blob')
        dims = item.pop('_vector_dims')
        vec = blob_to_vector(blob)
        if vec.size != dims or vec.shape != q.shape:
            raise EmbeddingError(
                f"Stored embedding dimension mismatch for claim {item['claim_id']}: "
                f'expected {q.shape[0]}, got {vec.size}.'
            )
        vectors.append(vec)
        valid_rows.append(item)
    matrix = np.stack(vectors, axis=0).astype(np.float32, copy=False)
    similarities = (matrix @ q).astype(np.float32, copy=False)
    candidates = []
    for item, sim in zip(valid_rows, similarities):
        score = float(sim)
        if score > min_similarity:
            candidates.append({
                **item,
                'similarity': score,
                'method': embedding_version,
                'reuse': REUSE_NOTE,
            })
    return sorted(candidates, key=lambda r: (-r['similarity'], r['claim_id']))[:limit]


def similar_assertions(
    db,
    query_vector: np.ndarray,
    *,
    embedding_version: str,
    fixture: int | bool,
    exclude_claim_id: str | None = None,
    exclude_assertion_id: str | None = None,
    limit: int = 5,
    min_similarity: float = 0.1,
) -> list[dict]:
    q = np.asarray(query_vector, dtype=np.float32)
    if q.ndim != 1 or q.size == 0:
        raise ValueError('query_vector must be a non-empty 1D float32 array.')
    expected_fixture = int(bool(fixture))
    stored = rows(
        db,
        '''SELECT a.id AS assertion_id, a.claim_id, a.assertion_text, i.provider,
                  ae.vector AS _vector_blob, ae.dimensions AS _vector_dims
           FROM assertion_embeddings ae
           JOIN assertions a ON a.id = ae.assertion_id
           JOIN investigations i ON i.claim_id = ae.claim_id
           WHERE ae.embedding_version = ?
             AND ae.fixture = ?
             AND (i.provider = 'offline') = ?
             AND (? IS NULL OR ae.claim_id != ?)
             AND (? IS NULL OR ae.assertion_id != ?)''',
        (
            embedding_version,
            expected_fixture,
            expected_fixture,
            exclude_claim_id,
            exclude_claim_id,
            exclude_assertion_id,
            exclude_assertion_id,
        ),
    )
    if not stored:
        return []
    vectors = []
    valid_rows = []
    for item in stored:
        blob = item.pop('_vector_blob')
        dims = item.pop('_vector_dims')
        vec = blob_to_vector(blob)
        if vec.size != dims or vec.shape != q.shape:
            raise EmbeddingError(
                f"Stored embedding dimension mismatch for assertion {item['assertion_id']}: "
                f'expected {q.shape[0]}, got {vec.size}.'
            )
        vectors.append(vec)
        valid_rows.append(item)
    matrix = np.stack(vectors, axis=0).astype(np.float32, copy=False)
    similarities = (matrix @ q).astype(np.float32, copy=False)
    candidates = []
    for item, sim in zip(valid_rows, similarities):
        score = float(sim)
        if score > min_similarity:
            candidates.append({
                **item,
                'similarity': score,
                'method': embedding_version,
            })
    return sorted(candidates, key=lambda r: (-r['similarity'], r['assertion_id']))[:limit]


def related(db, claim_id):
    encoder = provider()
    current = db.execute('SELECT * FROM investigations WHERE claim_id=?', (claim_id,)).fetchone()
    if not current:
        return []
    if encoder.version == LexicalMemory.version:
        a = encoder.encode(current['memory_text'])
        candidates = []
        for row in rows(db, 'SELECT * FROM investigations WHERE claim_id != ? AND provider=?', (claim_id, current['provider'])):
            b = encoder.encode(row['memory_text'])
            similarity = len(a & b) / max(1, len(a | b))
            if similarity > 0.1:
                candidates.append({**row, 'similarity': similarity, 'method': encoder.version,
                                   'reuse': REUSE_NOTE})
        return sorted(candidates, key=lambda r: (-r['similarity'], r['claim_id']))[:5]

    stored = db.execute(
        'SELECT vector, text_hash FROM memory_embeddings WHERE claim_id=? AND embedding_version=?',
        (claim_id, encoder.version),
    ).fetchone()
    if stored and stored['text_hash'] == _text_hash(current['memory_text']):
        query_vec = blob_to_vector(stored['vector'])
    else:
        query_vec = np.asarray(encoder.encode(current['memory_text']), dtype=np.float32)
    return similar_memories(
        db,
        query_vec,
        embedding_version=encoder.version,
        fixture=int(current['provider'] == 'offline'),
        provider_name=current['provider'],
        exclude_claim_id=claim_id,
        limit=5,
        min_similarity=0.1,
    )
