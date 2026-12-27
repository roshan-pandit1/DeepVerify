import json
import math
import os
import re

import numpy as np

from .extraction import metadata
from .runtime import storage_path

FEATURE_VERSION = 'lexical-entities-temporal-v1'
FEATURES = ['lexical_overlap', 'entity_overlap', 'temporal_match', 'date_missing', 'semantic_missing']

FEATURE_VERSION_V2 = 'lexical-entities-temporal-semantic-v2'
FEATURES_V2 = [
    'lexical_overlap',
    'entity_overlap',
    'temporal_match',
    'date_missing',
    'semantic_similarity',
    'missing_semantic_similarity',
]

FEATURE_SPECS = {
    FEATURE_VERSION: FEATURES,
    FEATURE_VERSION_V2: FEATURES_V2,
}


def tokens(text):
    return set(re.findall(r'\b\w{3,}\b', text.lower())) - {'the', 'and', 'was', 'that', 'for', 'with', 'has', 'are'}


def features(assertion, passage, date):
    a, b = tokens(assertion), tokens(passage)
    ma, mb = metadata(assertion), metadata(passage)
    ea, eb = set(ma['entities']), set(mb['entities'])
    years = set(ma['dates'])
    return [len(a & b) / max(1, len(a)), len(ea & eb) / max(1, len(ea)),
            float(bool(years) and any(y in (date or '') or y in passage for y in years)),
            float(not date), 1.0]


def semantic_features(assertion, passage, *, embedder=None, assertion_vector=None):
    from .memory import provider
    from .onnx_embedder import EMBEDDING_VERSION, LocalOnnxEmbedder, cosine_similarity

    enc = embedder if embedder is not None else provider()
    if enc.version == EMBEDDING_VERSION:
        if assertion_vector is not None:
            passage_vec = enc.encode(passage)
            sim = cosine_similarity(assertion_vector, passage_vec)
        elif isinstance(enc, LocalOnnxEmbedder):
            sim = enc.similarity(assertion, passage)
        else:
            sim = cosine_similarity(enc.encode(assertion), enc.encode(passage))
        return [float(sim), 0.0]
    return [0.0, 1.0]


def features_v2(assertion, passage, date, *, embedder=None, assertion_vector=None):
    base = features(assertion, passage, date)[:4]
    return base + semantic_features(assertion, passage, embedder=embedder, assertion_vector=assertion_vector)


def extract_features(assertion, passage, date, feature_version=None, *, embedder=None, assertion_vector=None):
    ver = feature_version or active_feature_version()
    if ver == FEATURE_VERSION:
        return features(assertion, passage, date)
    if ver == FEATURE_VERSION_V2:
        return features_v2(assertion, passage, date, embedder=embedder, assertion_vector=assertion_vector)
    raise ValueError(f"Unsupported feature version '{ver}'")


def prepare_row_features(examples, feature_version=FEATURE_VERSION):
    if feature_version not in FEATURE_SPECS:
        raise ValueError(f"Unsupported feature version '{feature_version}'")
    prepared = [dict(row) for row in examples]
    if feature_version == FEATURE_VERSION:
        for row in prepared:
            stored = row.get('features')
            if isinstance(stored, list) and len(stored) == 5:
                row['features'] = [float(v) for v in stored]
            elif isinstance(stored, list) and len(stored) == 6:
                row['features'] = [float(v) for v in stored[:4]] + [1.0]
            else:
                row['features'] = features(row['assertion_text'], row['content_snippet'], row.get('publication_date'))
        return prepared

    from .memory import provider
    from .onnx_embedder import EMBEDDING_VERSION, LocalOnnxEmbedder, cosine_similarity

    enc = provider()
    vectors_by_text = {}
    if enc.version == EMBEDDING_VERSION and prepared:
        unique_texts = list(dict.fromkeys(
            text for row in prepared for text in (row['assertion_text'], row['content_snippet'])
        ))
        if isinstance(enc, LocalOnnxEmbedder):
            encoded = enc.encode_batch(unique_texts)
            vectors_by_text = {t: encoded[idx] for idx, t in enumerate(unique_texts)}
        else:
            vectors_by_text = {t: np.asarray(enc.encode(t), dtype=np.float32) for t in unique_texts}

    for row in prepared:
        stored = row.get('features')
        if isinstance(stored, list) and len(stored) in (5, 6):
            base = [float(v) for v in stored[:4]]
        else:
            base = features(row['assertion_text'], row['content_snippet'], row.get('publication_date'))[:4]
        if enc.version == EMBEDDING_VERSION:
            sim = cosine_similarity(
                vectors_by_text[row['assertion_text']],
                vectors_by_text[row['content_snippet']],
            )
            row['features'] = base + [float(sim), 0.0]
        else:
            row['features'] = base + [0.0, 1.0]
    return prepared


def baseline(x):
    return 0.7 * x[0] + 0.2 * x[1] + 0.1 * x[2]


def artifact_dir():
    return storage_path('INVESTIGATION_ARTIFACTS', 'investigation-data')


def model_feature_version(model_id=None):
    if not model_id or model_id == 'baseline-v1':
        return None
    try:
        data = json.loads((artifact_dir() / f'{model_id}.json').read_text())
        version = data.get('feature_version')
        return version if version in FEATURE_SPECS else None
    except (OSError, ValueError, TypeError):
        return None


def active_feature_version(model_id=None):
    from .memory import provider
    from .onnx_embedder import EMBEDDING_VERSION

    from_model = model_feature_version(model_id)
    if from_model:
        if from_model == FEATURE_VERSION_V2:
            provider()
        return from_model
    configured = os.getenv('RERANKER_FEATURE_VERSION', '').strip()
    if configured:
        if configured not in FEATURE_SPECS:
            raise ValueError(
                f"Unknown RERANKER_FEATURE_VERSION '{configured}'. "
                f"Choose '{FEATURE_VERSION}' or '{FEATURE_VERSION_V2}'."
            )
        if configured == FEATURE_VERSION_V2:
            provider()
        return configured
    enc = provider()
    if enc.version == EMBEDDING_VERSION:
        return FEATURE_VERSION_V2
    return FEATURE_VERSION


def probe_features(model_id=None):
    ver = model_feature_version(model_id) or FEATURE_VERSION
    if ver == FEATURE_VERSION_V2:
        return [0.0, 0.0, 0.0, 1.0, 0.0, 1.0]
    return [0.0, 0.0, 0.0, 1.0, 1.0]


def score(x, model_id='baseline-v1'):
    if model_id == 'baseline-v1':
        return baseline(x), model_id
    try:
        data = json.loads((artifact_dir() / f'{model_id}.json').read_text())
        expected = FEATURE_SPECS.get(data['feature_version'])
        if not expected:
            raise ValueError('feature version mismatch')
        if len(x) != len(expected) or len(x) != len(data['coefficients']):
            raise ValueError('feature count mismatch')
        z = sum(a * b for a, b in zip(x, data['coefficients'])) + data['intercept']
        if not math.isfinite(z):
            raise ValueError('invalid model coefficients')
        return 1 / (1 + math.exp(-max(-700, min(700, z)))), model_id
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return baseline(x), 'baseline-v1 (artifact unavailable)'
