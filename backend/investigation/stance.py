"""Replaceable, conservative passage interpretation; ranking is never truth confidence."""
from __future__ import annotations

import os
import re
from typing import Optional, Protocol

from .extraction import metadata
from .ranking import tokens

VERSION = 'guarded-passage-rules-v2'
MIN_SEMANTIC_SIMILARITY_FLOOR = 0.38
MIN_ZERO_LEXICAL_SEMANTIC_FLOOR = 0.45
MIN_LEXICAL_OVERLAP_FLOOR = 0.20

_GENERIC_TOPICAL_STOPWORDS = frozenset({
    'about', 'actually', 'after', 'again', 'against', 'all', 'almost', 'already', 'also',
    'although', 'always', 'among', 'and', 'another', 'any', 'anyone', 'anything', 'are',
    'around', 'because', 'been', 'before', 'being', 'between', 'both', 'but', 'can', 'cannot',
    'come', 'coming', 'could', 'did', 'does', 'doing', 'done', 'down', 'during', 'each',
    'either', 'else', 'even', 'ever', 'every', 'everyone', 'everything', 'fact', 'for', 'from',
    'further', 'get', 'gets', 'getting', 'give', 'given', 'giving', 'goes', 'going', 'got',
    'had', 'hand', 'has', 'have', 'having', 'help', 'helps', 'her', 'here', 'hers', 'herself',
    'him', 'himself', 'his', 'how', 'however', 'important', 'into', 'its', 'itself', 'just',
    'keep', 'keeps', 'kind', 'know', 'let', 'lets', 'like', 'look', 'lot', 'lots', 'made',
    'make', 'makes', 'making', 'many', 'may', 'maybe', 'might', 'more', 'most', 'much', 'must',
    'myself', 'near', 'need', 'neither', 'never', 'next', 'none', 'nor', 'not', 'nothing',
    'now', 'off', 'often', 'once', 'one', 'only', 'onto', 'other', 'others', 'ought', 'our',
    'ours', 'ourselves', 'out', 'over', 'own', 'people', 'perhaps', 'person', 'put', 'putting',
    'quite', 'rather', 'realized', 'really', 'said', 'same', 'say', 'says', 'see', 'seem',
    'seemed', 'seems', 'several', 'shall', 'she', 'should', 'since', 'some', 'someone',
    'something', 'sometimes', 'still', 'stuff', 'such', 'take', 'taken', 'taking', 'tell',
    'than', 'that', 'the', 'their', 'theirs', 'them', 'themselves', 'then', 'there',
    'therefore', 'these', 'they', 'thing', 'things', 'think', 'this', 'those', 'though',
    'through', 'thus', 'time', 'times', 'today', 'together', 'too', 'took', 'toward',
    'towards', 'try', 'under', 'unless', 'until', 'upon', 'use', 'used', 'using', 'usually',
    'very', 'want', 'was', 'way', 'ways', 'well', 'were', 'what', 'whatever', 'when', 'where',
    'whether', 'which', 'while', 'who', 'whom', 'whose', 'why', 'will', 'with', 'within',
    'without', 'work', 'working', 'would', 'yeah', 'yet', 'you', 'your', 'yours', 'yourself',
})


def _topical_tokens(text: str) -> set[str]:
    return {
        tok for tok in re.findall(r'\b\w{3,}\b', (text or '').lower())
        if tok not in _GENERIC_TOPICAL_STOPWORDS
    }


def gate_stance_by_relevance(
    assertion: str,
    passage: str,
    classification: dict,
    *,
    lexical_overlap: float | None = None,
    semantic_similarity: float | None = None,
    has_semantic: bool = False,
) -> dict:
    """Suppress false supporting/contradicting NLI predictions when candidate passage is off-topic."""
    raw_stance = classification.get('stance')
    if raw_stance not in ('supporting', 'contradicting'):
        return classification

    ta = _topical_tokens(assertion)
    tp = _topical_tokens(passage)
    shared_topical = len(ta & tp)

    if lexical_overlap is not None:
        lex = float(lexical_overlap)
    else:
        base_a = tokens(assertion)
        base_p = tokens(passage)
        lex = len(base_a & base_p) / max(1, len(base_a))

    if has_semantic and semantic_similarity is not None:
        sem = float(semantic_similarity)
        off_topic = (
            (sem < MIN_SEMANTIC_SIMILARITY_FLOOR and lex < MIN_LEXICAL_OVERLAP_FLOOR)
            or (shared_topical == 0 and sem < MIN_ZERO_LEXICAL_SEMANTIC_FLOOR)
        )
    else:
        sem = None
        off_topic = shared_topical == 0 and lex < 0.15

    if not off_topic:
        return classification

    conf = classification.get('confidence')
    conf_detail = f' ({raw_stance}, {float(conf):.3f})' if isinstance(conf, (int, float)) else f' ({raw_stance})'
    sem_detail = f', semantic similarity {sem:.2f}' if sem is not None else ''
    return {
        **classification,
        'stance': 'unrelated',
        'gated_from': raw_stance,
        'explanation': (
            f'Low topical relevance (lexical overlap {lex:.2f}{sem_detail}); '
            f'NLI stance{conf_detail} suppressed to avoid false contradiction.'
        ),
    }


class StanceClassifier(Protocol):
    version: str
    def classify(self, assertion: str, passage: str, context: str = '') -> dict: ...


def baseline(assertion, passage):
    return 'needing review' if tokens(assertion) & tokens(passage) else 'unrelated'


class GuardedRules:
    version = VERSION

    def classify(self, assertion, passage, context=''):
        reasons = []
        a, p = metadata(assertion), metadata(passage)
        negation = lambda text: bool(re.search(r"\b(?:not|no|never|neither|without)\b|n't\b", text.lower()))
        if negation(assertion) != negation(passage):
            reasons.append('Negation differs; scope must be reviewed, not assumed contradictory.')
        if a['dates'] and (set(a['dates']) != set(p['dates'])):
            reasons.append('Date mismatch or missing assertion date in passage; temporal relevance needs review.')
        if a['locations'] and set(a['locations']) != set(p['locations']):
            reasons.append('Location mismatch or missing location; do not transfer findings between places.')
        entities = lambda values: {x for x in values if x not in {'The', 'In', 'It', 'This', 'An', 'According'}}
        if entities(a['entities']) - entities(p['entities']):
            reasons.append('Assertion entities are missing or differ; entity resolution needs review.')
        if re.search(r'["“”]|\b(?:said|claimed|alleged|reported|according to)\b', passage + ' ' + context, re.I):
            reasons.append('Quoted/attributed statement or context: reporting a claim does not establish it.')
        if re.search(r'\b(?:today|currently|now|latest)\b', assertion, re.I):
            reasons.append('Time-sensitive assertion: establish an as-of date and source freshness.')
        stance = 'needing review'
        if not reasons:
            stance = baseline(assertion, passage)
            reasons.append('No shared factual terms; lexical triage only.' if stance == 'unrelated' else
                           'Passage shares factual terms, but lexical overlap cannot establish entailment or contradiction.')
        return {'stance': stance, 'method': self.version, 'explanation': ' '.join(reasons)}


class LegacyRules:
    version = 'conservative-lexical-triage-v1'

    def classify(self, assertion, passage, context=''):
        return {'stance': baseline(assertion, passage), 'method': self.version,
                'explanation': 'Lexical triage only; no semantic support or contradiction inferred.'}


def classifier(name=None):
    # No external model required by default; local-nli-v1 fails strictly if model files are missing.
    raw = name if name is not None else os.getenv('STANCE_CLASSIFIER', 'guarded-rules')
    selected = raw.strip()
    if selected == 'guarded-rules':
        return GuardedRules()
    if selected == 'legacy':
        return LegacyRules()
    if selected == 'local-nli-v1':
        from .onnx_stance import load_onnx_stance_classifier
        return load_onnx_stance_classifier()
    from .onnx_stance import StanceModelError
    raise StanceModelError(
        f"Unknown STANCE_CLASSIFIER '{selected}'. Configure 'guarded-rules', 'legacy', or 'local-nli-v1'."
    )


def validate_classifier():
    return classifier()


def classify(assertion, passage):
    result = classifier().classify(assertion, passage)
    return result['stance'], result['explanation']
