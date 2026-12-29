"""Self-hosted CPU ONNX NLI stance classifier (local-nli-v1)."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

from . import runtime

STANCE_VERSION = 'local-nli-v1'
VALID_NLI_LABELS = frozenset({'supporting', 'contradicting', 'unrelated'})
ABSTAIN_LABEL = 'needing review'
DEFAULT_CONFIDENCE_THRESHOLD = 0.65
DEFAULT_RELATIVE_MODEL_DIR = Path('models') / 'stance-nli-v1' / 'onnx'
_STANCE_CACHE: dict[tuple[str, int, int, int, int, int, int, float], LocalOnnxStanceClassifier] = {}


class StanceModelError(RuntimeError, ValueError):
    """Explicit failure when local-nli-v1 is configured with missing or invalid model files."""


def resolve_stance_model_dir(model_dir: Path | str | None = None) -> Path:
    if model_dir is not None:
        raw = str(model_dir).strip()
        if not raw:
            raise StanceModelError('STANCE_MODEL_DIR cannot be empty when STANCE_CLASSIFIER=local-nli-v1.')
        path = Path(raw).expanduser()
        return path if path.is_absolute() else runtime.BACKEND / path
    if 'STANCE_MODEL_DIR' in os.environ:
        raw = os.environ['STANCE_MODEL_DIR'].strip()
        if not raw:
            raise StanceModelError('STANCE_MODEL_DIR cannot be empty when STANCE_CLASSIFIER=local-nli-v1.')
        path = Path(raw).expanduser()
        return path if path.is_absolute() else runtime.BACKEND / path
    return runtime.storage_path('INVESTIGATION_ARTIFACTS', 'investigation-data') / DEFAULT_RELATIVE_MODEL_DIR


def resolve_confidence_threshold(threshold: float | None = None) -> float:
    if threshold is not None:
        value = float(threshold)
    else:
        raw = os.getenv('STANCE_NLI_CONFIDENCE_THRESHOLD', str(DEFAULT_CONFIDENCE_THRESHOLD)).strip()
        try:
            value = float(raw)
        except ValueError as exc:
            raise StanceModelError(
                f"Invalid STANCE_NLI_CONFIDENCE_THRESHOLD '{raw}'; expected a float in (0.0, 1.0]."
            ) from exc
    if not math.isfinite(value) or not (0.0 < value <= 1.0):
        raise StanceModelError(
            f'STANCE_NLI_CONFIDENCE_THRESHOLD must be a finite float in (0.0, 1.0]; got {value}.'
        )
    return value


def softmax(logits: np.ndarray) -> np.ndarray:
    arr = np.asarray(logits, dtype=np.float64)
    squeeze = arr.ndim == 1
    if squeeze:
        arr = arr[np.newaxis, :]
    if arr.ndim != 2 or arr.shape[1] == 0 or not np.all(np.isfinite(arr)):
        raise StanceModelError(f'Invalid ONNX stance logits shape {arr.shape} or non-finite values.')
    shifted = arr - np.max(arr, axis=1, keepdims=True)
    exp_vals = np.exp(shifted)
    denom = np.sum(exp_vals, axis=1, keepdims=True)
    if np.any(denom <= 0.0) or not np.all(np.isfinite(denom)):
        raise StanceModelError('Invalid softmax normalization in ONNX stance logits.')
    probs = (exp_vals / denom).astype(np.float32)
    return probs[0] if squeeze else probs


def parse_label_config(raw_config: dict[str, Any]) -> dict[int, str]:
    if not isinstance(raw_config, dict):
        raise StanceModelError('label_config.json must contain a JSON object.')
    mapping_source = raw_config.get('id2label', raw_config)
    if not isinstance(mapping_source, dict):
        raise StanceModelError("label_config.json 'id2label' must be a JSON object.")
    parsed: dict[int, str] = {}
    for key, label in mapping_source.items():
        try:
            idx = int(key)
        except (TypeError, ValueError) as exc:
            if raw_config.get('id2label') is None:
                continue
            raise StanceModelError(f"Invalid logit index '{key}' in label_config.json.") from exc
        if not isinstance(label, str) or label.strip() not in VALID_NLI_LABELS:
            raise StanceModelError(
                f"Invalid label '{label}' in label_config.json; expected {sorted(VALID_NLI_LABELS)}."
            )
        parsed[idx] = label.strip()
    if set(parsed.keys()) != {0, 1, 2} or set(parsed.values()) != set(VALID_NLI_LABELS):
        raise StanceModelError(
            'label_config.json must map indices 0, 1, 2 bijectively onto '
            "['contradicting', 'supporting', 'unrelated']."
        )
    return parsed


def load_label_config(path: Path) -> dict[int, str]:
    try:
        content = json.loads(path.read_text(encoding='utf-8'))
    except Exception as exc:
        raise StanceModelError(f'Failed to parse label_config.json at {path}: {exc}') from exc
    return parse_label_config(content)


class LocalOnnxStanceClassifier:
    version = STANCE_VERSION

    def __init__(
        self,
        model_dir: Path | str | None = None,
        *,
        session: Any = None,
        tokenizer: Any = None,
        label_map: dict[int, str] | None = None,
        confidence_threshold: float | None = None,
        max_length: int = 512,
    ) -> None:
        if max_length < 8:
            raise ValueError('max_length must be at least 8.')
        self.max_length = max_length
        self.threshold = resolve_confidence_threshold(confidence_threshold)
        self.model_dir: Path | None = None

        if session is None or tokenizer is None or label_map is None:
            directory = resolve_stance_model_dir(model_dir)
            if not directory.is_dir():
                raise StanceModelError(
                    f'ONNX stance model directory is missing: {directory}. '
                    'Export the NLI model first or configure STANCE_MODEL_DIR.'
                )
            model_path = directory / 'model.onnx'
            tokenizer_path = directory / 'tokenizer.json'
            label_config_path = directory / 'label_config.json'
            if not model_path.is_file():
                raise StanceModelError(f'Missing ONNX stance model file: {model_path}')
            if not tokenizer_path.is_file():
                raise StanceModelError(f'Missing stance tokenizer file: {tokenizer_path}')
            if not label_config_path.is_file():
                raise StanceModelError(f'Missing stance label configuration file: {label_config_path}')
            self.model_dir = directory
            if label_map is None:
                label_map = load_label_config(label_config_path)
            if tokenizer is None:
                try:
                    tokenizer = Tokenizer.from_file(str(tokenizer_path))
                except Exception as exc:
                    raise StanceModelError(f'Failed to load tokenizer from {tokenizer_path}: {exc}') from exc
            if session is None:
                try:
                    session = ort.InferenceSession(
                        str(model_path),
                        providers=['CPUExecutionProvider'],
                    )
                except Exception as exc:
                    raise StanceModelError(f'Failed to load ONNX stance model from {model_path}: {exc}') from exc
        else:
            label_map = parse_label_config({'id2label': {str(k): v for k, v in label_map.items()}})

        self.label_map = dict(label_map)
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
            raise StanceModelError(
                f"ONNX stance session must accept 'input_ids' and 'attention_mask'; got {self.input_names}."
            )

    def classify_batch(
        self,
        assertion_passage_pairs: list[tuple[str, str]],
        *,
        threshold: float | None = None,
    ) -> list[dict[str, Any]]:
        if not isinstance(assertion_passage_pairs, list) or not assertion_passage_pairs:
            raise ValueError('assertion_passage_pairs must be a non-empty list of (assertion, passage) tuples.')
        active_threshold = (
            resolve_confidence_threshold(threshold) if threshold is not None else self.threshold
        )
        # NLI premise = passage, hypothesis = assertion.
        nli_pairs: list[tuple[str, str]] = []
        for assertion, passage in assertion_passage_pairs:
            if not isinstance(assertion, str) or not isinstance(passage, str):
                raise TypeError('assertion and passage must both be strings.')
            nli_pairs.append((passage, assertion))

        try:
            encodings = self.tokenizer.encode_batch(nli_pairs)
        except Exception as exc:
            raise StanceModelError(f'Tokenizer failed during stance pair encoding: {exc}') from exc

        max_seq = max((len(enc.ids) for enc in encodings), default=0)
        if max_seq == 0:
            input_ids = np.zeros((len(nli_pairs), 1), dtype=np.int64)
            attention_mask = np.zeros((len(nli_pairs), 1), dtype=np.int64)
            token_type_ids = np.zeros((len(nli_pairs), 1), dtype=np.int64)
        else:
            pad_cfg = getattr(self.tokenizer, 'padding', None) or {}
            pad_id = int(pad_cfg.get('pad_id', 0))
            input_ids = np.full((len(nli_pairs), max_seq), pad_id, dtype=np.int64)
            attention_mask = np.zeros((len(nli_pairs), max_seq), dtype=np.int64)
            token_type_ids = np.zeros((len(nli_pairs), max_seq), dtype=np.int64)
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
                    raise StanceModelError(f"Unsupported required ONNX input tensor '{name}'.")

        try:
            outputs = self.session.run(None, feeds)
        except Exception as exc:
            raise StanceModelError(f'ONNX stance inference failed: {exc}') from exc
        if not outputs:
            raise StanceModelError('ONNX stance session returned no output tensors.')

        logits = np.asarray(outputs[0], dtype=np.float64)
        if logits.ndim != 2 or logits.shape != (len(nli_pairs), len(self.label_map)):
            raise StanceModelError(
                f'Expected ONNX stance logits shape {(len(nli_pairs), len(self.label_map))}; got {logits.shape}.'
            )

        probs_batch = softmax(logits)
        results: list[dict[str, Any]] = []
        for probs in probs_batch:
            prob_by_label = {
                self.label_map[idx]: float(probs[idx])
                for idx in sorted(self.label_map)
            }
            top_idx = int(np.argmax(probs))
            max_prob = float(probs[top_idx])
            top_label = self.label_map[top_idx]
            if max_prob < active_threshold:
                stance = ABSTAIN_LABEL
                explanation = (
                    f'NLI confidence {max_prob:.3f} ({top_label}) below threshold '
                    f'{active_threshold:.2f}; human review required.'
                )
            else:
                stance = top_label
                explanation = (
                    f'Automated NLI prediction: {top_label} (confidence {max_prob:.3f} >= '
                    f'{active_threshold:.2f}); unreviewed classifier output never establishes sufficiency.'
                )
            results.append({
                'stance': stance,
                'method': self.version,
                'explanation': explanation,
                'confidence': max_prob,
                'threshold': active_threshold,
                'probabilities': prob_by_label,
            })
        return results

    def classify(self, assertion: str, passage: str, context: str = '') -> dict[str, Any]:
        del context  # Preserved for StanceClassifier protocol compatibility.
        return self.classify_batch([(assertion, passage)])[0]


def load_onnx_stance_classifier(model_dir: Path | str | None = None) -> LocalOnnxStanceClassifier:
    directory = resolve_stance_model_dir(model_dir)
    threshold = resolve_confidence_threshold()
    if not directory.is_dir():
        raise StanceModelError(
            f'ONNX stance model directory is missing: {directory}. '
            'Export the NLI model first or configure STANCE_MODEL_DIR.'
        )
    model_path = directory / 'model.onnx'
    tokenizer_path = directory / 'tokenizer.json'
    label_config_path = directory / 'label_config.json'
    if not model_path.is_file():
        raise StanceModelError(f'Missing ONNX stance model file: {model_path}')
    if not tokenizer_path.is_file():
        raise StanceModelError(f'Missing stance tokenizer file: {tokenizer_path}')
    if not label_config_path.is_file():
        raise StanceModelError(f'Missing stance label configuration file: {label_config_path}')

    m_stat = model_path.stat()
    t_stat = tokenizer_path.stat()
    c_stat = label_config_path.stat()
    key = (
        str(directory.resolve()),
        m_stat.st_mtime_ns,
        m_stat.st_size,
        t_stat.st_mtime_ns,
        t_stat.st_size,
        c_stat.st_mtime_ns,
        c_stat.st_size,
        threshold,
    )
    cached = _STANCE_CACHE.get(key)
    if cached is None:
        cached = LocalOnnxStanceClassifier(directory, confidence_threshold=threshold)
        _STANCE_CACHE.clear()
        _STANCE_CACHE[key] = cached
    return cached


def clear_stance_cache() -> None:
    _STANCE_CACHE.clear()
