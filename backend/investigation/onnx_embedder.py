"""Self-hosted CPU ONNX semantic embedding provider (local-onnx-v1)."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

from . import runtime

EMBEDDING_VERSION = 'local-onnx-v1'
DEFAULT_RELATIVE_MODEL_DIR = Path('models') / 'embedder-v1' / 'onnx'
_EMBEDDER_CACHE: dict[tuple[str, int, int, int, int], LocalOnnxEmbedder] = {}


class EmbeddingError(RuntimeError, ValueError):
    """Explicit failure when a configured semantic embedding provider is unavailable or invalid."""


def resolve_model_dir(model_dir: Path | str | None = None) -> Path:
    if model_dir is not None:
        raw = str(model_dir).strip()
        if not raw:
            raise EmbeddingError('EMBEDDING_MODEL_DIR cannot be empty when EMBEDDING_PROVIDER=local-onnx-v1.')
        path = Path(raw).expanduser()
        return path if path.is_absolute() else runtime.BACKEND / path
    if 'EMBEDDING_MODEL_DIR' in os.environ:
        raw = os.environ['EMBEDDING_MODEL_DIR'].strip()
        if not raw:
            raise EmbeddingError('EMBEDDING_MODEL_DIR cannot be empty when EMBEDDING_PROVIDER=local-onnx-v1.')
        path = Path(raw).expanduser()
        return path if path.is_absolute() else runtime.BACKEND / path
    return runtime.storage_path('INVESTIGATION_ARTIFACTS', 'investigation-data') / DEFAULT_RELATIVE_MODEL_DIR


def mean_pool_and_normalize(token_embeddings: np.ndarray, attention_mask: np.ndarray) -> np.ndarray:
    emb = np.asarray(token_embeddings, dtype=np.float32)
    mask = np.asarray(attention_mask, dtype=np.float32)
    if emb.ndim != 3 or mask.ndim != 2 or emb.shape[:2] != mask.shape or emb.shape[2] == 0:
        raise EmbeddingError(
            f'Invalid ONNX token embedding output shape {emb.shape} for attention mask {mask.shape}.'
        )
    if not np.all(np.isfinite(emb)):
        raise EmbeddingError('ONNX embedding model produced non-finite values.')
    expanded_mask = mask[..., np.newaxis]
    summed = np.sum(emb * expanded_mask, axis=1, dtype=np.float32)
    counts = np.maximum(np.sum(expanded_mask, axis=1, dtype=np.float32), np.float32(1e-9))
    pooled = (summed / counts).astype(np.float32)
    norms = np.linalg.norm(pooled, axis=1, keepdims=True).astype(np.float32)
    safe_norms = np.where(norms > np.float32(1e-12), norms, np.float32(1.0)).astype(np.float32)
    return np.where(norms > np.float32(1e-12), pooled / safe_norms, np.float32(0.0)).astype(np.float32)


def vector_to_blob(vector: np.ndarray) -> bytes:
    arr = np.asarray(vector, dtype=np.float32)
    if arr.ndim != 1 or arr.size == 0:
        raise ValueError('Embedding vector must be a non-empty 1D float32 array.')
    if not np.all(np.isfinite(arr)):
        raise ValueError('Embedding vector contains non-finite values.')
    return np.ascontiguousarray(arr, dtype='<f4').tobytes()


def blob_to_vector(blob: bytes | bytearray | memoryview) -> np.ndarray:
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        raise TypeError('Embedding BLOB must be bytes-like.')
    raw = memoryview(blob)
    if raw.nbytes == 0 or raw.nbytes % 4 != 0:
        raise ValueError('Embedding BLOB byte length must be a positive multiple of 4.')
    vec = np.frombuffer(raw, dtype='<f4').astype(np.float32, copy=True)
    if not np.all(np.isfinite(vec)):
        raise ValueError('Embedding BLOB contains non-finite values.')
    return vec


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    va = np.asarray(a, dtype=np.float32)
    vb = np.asarray(b, dtype=np.float32)
    if va.ndim != 1 or vb.ndim != 1 or va.shape != vb.shape or va.size == 0:
        raise ValueError(f'Incompatible embedding shapes for cosine similarity: {va.shape} vs {vb.shape}.')
    return float(np.dot(va, vb))


class LocalOnnxEmbedder:
    version = EMBEDDING_VERSION

    def __init__(
        self,
        model_dir: Path | str | None = None,
        *,
        session: Any = None,
        tokenizer: Any = None,
        max_length: int = 512,
    ) -> None:
        if max_length < 1:
            raise ValueError('max_length must be positive.')
        self.max_length = max_length
        self.model_dir: Path | None = None

        if session is None or tokenizer is None:
            directory = resolve_model_dir(model_dir)
            if not directory.is_dir():
                raise EmbeddingError(
                    f'ONNX embedding model directory is missing: {directory}. '
                    'Export the model first or configure EMBEDDING_MODEL_DIR.'
                )
            model_path = directory / 'model.onnx'
            tokenizer_path = directory / 'tokenizer.json'
            if not model_path.is_file():
                raise EmbeddingError(f'Missing ONNX model file: {model_path}')
            if not tokenizer_path.is_file():
                raise EmbeddingError(f'Missing tokenizer file: {tokenizer_path}')
            self.model_dir = directory
            if tokenizer is None:
                try:
                    tokenizer = Tokenizer.from_file(str(tokenizer_path))
                except Exception as exc:
                    raise EmbeddingError(f'Failed to load tokenizer from {tokenizer_path}: {exc}') from exc
            if session is None:
                try:
                    session = ort.InferenceSession(
                        str(model_path),
                        providers=['CPUExecutionProvider'],
                    )
                except Exception as exc:
                    raise EmbeddingError(f'Failed to load ONNX model from {model_path}: {exc}') from exc

        self.tokenizer = tokenizer
        self.session = session

        if hasattr(self.tokenizer, 'enable_truncation'):
            self.tokenizer.enable_truncation(max_length=self.max_length)
        if hasattr(self.tokenizer, 'enable_padding'):
            padding = getattr(self.tokenizer, 'padding', None) or {}
            self.tokenizer.enable_padding(
                pad_id=int(padding.get('pad_id', 0)),
                pad_token=str(padding.get('pad_token', '[PAD]')),
            )

        inputs = self.session.get_inputs() if hasattr(self.session, 'get_inputs') else []
        self.input_names = [inp.name for inp in inputs]
        if self.input_names and ('input_ids' not in self.input_names or 'attention_mask' not in self.input_names):
            raise EmbeddingError(
                f"ONNX embedding session must accept 'input_ids' and 'attention_mask'; got {self.input_names}."
            )

    def encode_batch(self, texts: list[str]) -> np.ndarray:
        if not isinstance(texts, list) or not texts:
            raise ValueError('texts must be a non-empty list of strings.')
        if any(not isinstance(t, str) for t in texts):
            raise TypeError('All items in texts must be strings.')
        try:
            encodings = self.tokenizer.encode_batch(texts)
        except Exception as exc:
            raise EmbeddingError(f'Tokenizer failed during batch encoding: {exc}') from exc

        max_seq = max((len(enc.ids) for enc in encodings), default=0)
        if max_seq == 0:
            input_ids = np.zeros((len(texts), 1), dtype=np.int64)
            attention_mask = np.zeros((len(texts), 1), dtype=np.int64)
            token_type_ids = np.zeros((len(texts), 1), dtype=np.int64)
        else:
            pad_cfg = getattr(self.tokenizer, 'padding', None) or {}
            pad_id = int(pad_cfg.get('pad_id', 0))
            input_ids = np.full((len(texts), max_seq), pad_id, dtype=np.int64)
            attention_mask = np.zeros((len(texts), max_seq), dtype=np.int64)
            token_type_ids = np.zeros((len(texts), max_seq), dtype=np.int64)
            for idx, enc in enumerate(encodings):
                length = len(enc.ids)
                if length:
                    input_ids[idx, :length] = enc.ids
                    attention_mask[idx, :length] = enc.attention_mask
                    type_ids = getattr(enc, 'type_ids', None)
                    if type_ids:
                        token_type_ids[idx, :length] = type_ids

        feeds: dict[str, np.ndarray] = {
            'input_ids': input_ids,
            'attention_mask': attention_mask,
        }
        if not self.input_names or 'token_type_ids' in self.input_names:
            if 'token_type_ids' in self.input_names:
                feeds['token_type_ids'] = token_type_ids
        for name in self.input_names:
            if name not in feeds:
                if name == 'position_ids':
                    feeds[name] = np.broadcast_to(
                        np.arange(input_ids.shape[1], dtype=np.int64),
                        input_ids.shape,
                    ).copy()
                else:
                    raise EmbeddingError(f"Unsupported required ONNX input tensor '{name}'.")

        try:
            outputs = self.session.run(None, feeds)
        except Exception as exc:
            raise EmbeddingError(f'ONNX inference failed: {exc}') from exc
        if not outputs:
            raise EmbeddingError('ONNX session returned no output tensors.')
        return mean_pool_and_normalize(outputs[0], attention_mask)

    def encode(self, text: str) -> np.ndarray:
        if not isinstance(text, str):
            raise TypeError('text must be a string.')
        return self.encode_batch([text])[0]

    def similarity(self, text_a: str, text_b: str) -> float:
        vectors = self.encode_batch([text_a, text_b])
        return cosine_similarity(vectors[0], vectors[1])


def load_onnx_embedder(model_dir: Path | str | None = None) -> LocalOnnxEmbedder:
    directory = resolve_model_dir(model_dir)
    if not directory.is_dir():
        raise EmbeddingError(
            f'ONNX embedding model directory is missing: {directory}. '
            'Export the model first or configure EMBEDDING_MODEL_DIR.'
        )
    model_path = directory / 'model.onnx'
    tokenizer_path = directory / 'tokenizer.json'
    if not model_path.is_file():
        raise EmbeddingError(f'Missing ONNX model file: {model_path}')
    if not tokenizer_path.is_file():
        raise EmbeddingError(f'Missing tokenizer file: {tokenizer_path}')
    model_stat = model_path.stat()
    tok_stat = tokenizer_path.stat()
    key = (
        str(directory.resolve()),
        model_stat.st_mtime_ns,
        model_stat.st_size,
        tok_stat.st_mtime_ns,
        tok_stat.st_size,
    )
    cached = _EMBEDDER_CACHE.get(key)
    if cached is None:
        cached = LocalOnnxEmbedder(directory)
        _EMBEDDER_CACHE.clear()
        _EMBEDDER_CACHE[key] = cached
    return cached


def clear_embedder_cache() -> None:
    _EMBEDDER_CACHE.clear()
