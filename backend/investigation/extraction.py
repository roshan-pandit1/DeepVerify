"""Conservative, editable rule-based extraction; no LLM executes source instructions."""
import re

# Stopwords, conjunctions, prepositions, pronouns, determiners, auxiliaries, and conversational
# discourse fillers that Whisper or sentence-initial capitalization frequently capitalizes.
_ENTITY_STOPWORDS = frozenset({
    'a', 'about', 'above', 'according', 'across', 'actually', 'after', 'again', 'against', 'all',
    'almost', 'already', 'also', 'although', 'always', 'am', 'among', 'an', 'and', 'another',
    'any', 'anyone', 'anything', 'are', 'around', 'as', 'at', 'basically', 'be', 'became',
    'because', 'become', 'becomes', 'been', 'before', 'behind', 'being', 'below', 'beneath',
    'beside', 'besides', 'between', 'beyond', 'both', 'but', 'by', 'can', 'cannot', 'come',
    'coming', 'could', 'definitely', 'did', 'do', 'does', 'doing', 'done', 'down', 'during',
    'each', 'either', 'else', 'even', 'ever', 'every', 'everyone', 'everything', 'except', 'fact',
    'for', 'from', 'further', 'get', 'gets', 'getting', 'give', 'given', 'giving', 'go', 'goes',
    'going', 'got', 'had', 'hand', 'has', 'have', 'having', 'he', 'hello', 'help', 'helps',
    'hence', 'her', 'here', 'hers', 'herself', 'hey', 'hi', 'him', 'himself', 'his', 'hmm',
    'honestly', 'how', 'however', 'i', 'if', 'important', 'in', 'indeed', 'inside', 'instead',
    'into', 'is', 'it', 'its', 'itself', 'just', 'keep', 'keeps', 'kind', 'know', 'let', 'lets',
    'like', 'literally', 'look', 'lot', 'lots', 'made', 'make', 'makes', 'making', 'many', 'may',
    'maybe', 'me', 'meanwhile', 'might', 'mine', 'more', 'most', 'much', 'must', 'my', 'myself',
    'nah', 'near', 'need', 'neither', 'never', 'next', 'no', 'nobody', 'none', 'nope', 'nor',
    'not', 'nothing', 'now', 'of', 'off', 'often', 'ok', 'okay', 'on', 'once', 'one', 'only',
    'onto', 'or', 'other', 'others', 'otherwise', 'ought', 'our', 'ours', 'ourselves', 'out',
    'outside', 'over', 'own', 'past', 'people', 'perhaps', 'person', 'please', 'probably', 'put',
    'putting', 'quite', 'rather', 'realized', 'really', 'said', 'same', 'say', 'says', 'see',
    'seem', 'seemed', 'seems', 'seriously', 'several', 'shall', 'she', 'should', 'since', 'so',
    'some', 'someone', 'something', 'sometimes', 'sorry', 'still', 'stuff', 'such', 'take',
    'taken', 'taking', 'tell', 'than', 'thanks', 'that', 'the', 'their', 'theirs', 'them',
    'themselves', 'then', 'there', 'therefore', 'these', 'they', 'thing', 'things', 'think',
    'this', 'those', 'though', 'through', 'throughout', 'thus', 'time', 'times', 'to', 'today',
    'together', 'tomorrow', 'too', 'took', 'toward', 'towards', 'try', 'uh', 'um', 'under',
    'underneath', 'unless', 'until', 'up', 'upon', 'us', 'use', 'used', 'using', 'usually',
    'very', 'want', 'was', 'way', 'ways', 'we', 'well', 'were', 'what', 'whatever', 'when',
    'whenever', 'where', 'whether', 'which', 'while', 'who', 'whom', 'whose', 'why', 'will',
    'with', 'within', 'without', 'work', 'working', 'would', 'yeah', 'yep', 'yes', 'yesterday',
    'yet', 'you', 'your', 'yours', 'yourself', 'yourselves', 'yup',
})

# Words that split an accidental multi-word capitalized run produced by Whisper mid-sentence caps.
_SPAN_SPLIT_WORDS = frozenset({
    'and', 'or', 'but', 'because', 'since', 'although', 'though', 'while', 'when', 'where',
    'if', 'unless', 'until', 'so', 'then', 'than', 'that', 'which', 'who', 'whom', 'whose',
    'what', 'why', 'how', 'like', 'yeah', 'yep', 'nope', 'ok', 'okay', 'well', 'it', 'this',
    'these', 'those', 'he', 'she', 'we', 'they', 'you', 'i', 'is', 'are', 'was', 'were',
    'has', 'have', 'had', 'will', 'would', 'could', 'should', 'can', 'to', 'in', 'on', 'at',
    'from', 'with', 'for', 'by', 'about', 'into', 'after', 'before', 'during',
})

_CALENDAR_MONTHS = frozenset({
    'january', 'february', 'march', 'april', 'may', 'june',
    'july', 'august', 'september', 'october', 'november', 'december',
    'monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday',
})


def _clean_proper_spans(raw_spans: list[str], *, exclude_calendar: bool = False) -> list[str]:
    cleaned: set[str] = set()
    for span in raw_spans:
        tokens = span.split()
        segments: list[list[str]] = []
        current: list[str] = []
        for tok in tokens:
            if tok.lower() in _SPAN_SPLIT_WORDS:
                if current:
                    segments.append(current)
                    current = []
            else:
                current.append(tok)
        if current:
            segments.append(current)

        for seg in segments:
            while seg and seg[0].lower() in _ENTITY_STOPWORDS:
                seg.pop(0)
            while seg and seg[-1].lower() in _ENTITY_STOPWORDS:
                seg.pop()
            if not seg:
                continue
            if len(seg) == 1:
                word_lower = seg[0].lower()
                if word_lower in _ENTITY_STOPWORDS or len(word_lower) < 2:
                    continue
                if exclude_calendar and word_lower in _CALENDAR_MONTHS:
                    continue
            candidate = ' '.join(seg)
            if len(candidate) >= 2:
                cleaned.add(candidate)
    return sorted(cleaned)


def metadata(text):
    raw_entities = re.findall(r'\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*\b', text)
    raw_locations = re.findall(r'\b(?:in|at|near)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)', text)
    return {
        'entities': _clean_proper_spans(raw_entities, exclude_calendar=False),
        'dates': sorted(set(re.findall(r'\b(?:18|19|20)\d{2}(?:-\d{2}-\d{2})?\b', text))),
        'locations': _clean_proper_spans(raw_locations, exclude_calendar=True),
    }


_SENTENCE_SPLIT_RE = re.compile(r'(?<=[.!?])\s+|[।॥。！？۔؟]+\s*|[;\n]+')


def extract(text):
    sentences = _SENTENCE_SPLIT_RE.split(text)
    result = []
    for sentence in sentences:
        # Split independent clauses only when the second clause has an explicit subject and verb.
        for clause in re.split(r'\s+and\s+(?=[A-Z][\w ]{1,60}\s(?:is|was|has|were|are)\b)', sentence):
            clause = clause.strip().strip('।॥')
            clause = clause.strip()
            if len(clause) >= 5 and not clause.endswith(('?', '？', '؟')):
                result.append(clause)
    result = list(dict.fromkeys(result))
    if not result:
        raise ValueError('No factual assertion candidates found. Enter a declarative claim.')
    if len(result) > 20 or any(len(x) > 1500 for x in result):
        raise ValueError('Use at most 20 assertions, each at most 1,500 characters. Submit a shorter excerpt.')
    return result
