import os
import logging
import re
from typing import Any, Optional, Protocol
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup
import httpx

DEFAULT_PROVIDER = 'duckduckgo'
PROVIDERS = ('duckduckgo', 'serpapi', 'offline')
WIKIPEDIA_API_URL = 'https://en.wikipedia.org/w/api.php'
WIKIPEDIA_USER_AGENT = 'DeepVerify/1.0 (https://github.com/roshan-pandit1/DeepVerify; keyless-verification)'

_KEYWORD_STOPWORDS = frozenset({
    'a', 'about', 'above', 'according', 'across', 'actually', 'after', 'again', 'against', 'all',
    'almost', 'also', 'although', 'always', 'am', 'among', 'an', 'and', 'another', 'any', 'anyone',
    'anything', 'are', 'around', 'as', 'at', 'be', 'became', 'because', 'become', 'becomes', 'been',
    'before', 'being', 'below', 'between', 'both', 'but', 'by', 'can', 'cannot', 'could', 'did',
    'do', 'does', 'doing', 'done', 'down', 'during', 'each', 'either', 'else', 'even', 'ever',
    'every', 'fact', 'for', 'from', 'further', 'get', 'gets', 'getting', 'give', 'given', 'go',
    'goes', 'going', 'got', 'had', 'hand', 'has', 'have', 'having', 'he', 'her', 'here', 'hers',
    'herself', 'him', 'himself', 'his', 'how', 'however', 'i', 'if', 'important', 'in', 'indeed',
    'into', 'is', 'it', 'its', 'itself', 'just', 'keep', 'kind', 'know', 'let', 'like', 'lot',
    'made', 'make', 'makes', 'many', 'may', 'maybe', 'me', 'might', 'more', 'most', 'much', 'must',
    'my', 'myself', 'near', 'need', 'neither', 'never', 'next', 'no', 'nor', 'not', 'now', 'of',
    'off', 'often', 'on', 'once', 'one', 'only', 'onto', 'or', 'other', 'others', 'ought', 'our',
    'ours', 'ourselves', 'out', 'over', 'own', 'perhaps', 'put', 'quite', 'rather', 'really',
    'said', 'same', 'say', 'says', 'see', 'seem', 'seemed', 'seems', 'several', 'she', 'should',
    'since', 'so', 'some', 'someone', 'something', 'sometimes', 'still', 'such', 'take', 'taken',
    'than', 'that', 'the', 'their', 'theirs', 'them', 'themselves', 'then', 'there', 'therefore',
    'these', 'they', 'thing', 'things', 'think', 'this', 'those', 'though', 'through', 'thus',
    'to', 'together', 'too', 'toward', 'towards', 'under', 'until', 'up', 'upon', 'us', 'use',
    'used', 'using', 'very', 'want', 'was', 'way', 'we', 'well', 'were', 'what', 'whatever',
    'when', 'where', 'whether', 'which', 'while', 'who', 'whom', 'whose', 'why', 'will', 'with',
    'within', 'without', 'would', 'yet', 'you', 'your', 'yours', 'yourself', 'yourselves',
})

_DDG_CHALLENGE_HOSTS = frozenset({
    'duckduckgo.com',
    'www.duckduckgo.com',
    'html.duckduckgo.com',
    'lite.duckduckgo.com',
    'links.duckduckgo.com',
})

_GAMING_PORTAL_DOMAINS = (
    'poki.com',
    'crazygames.com',
    'y8.com',
    'lagged.com',
    'friv.com',
    'miniclip.com',
    'coolmathgames.com',
    'kongregate.com',
    'addictinggames.com',
    'bgames.com',
    'gamedistribution.com',
)

_EXPLICIT_GAMING_QUERY_TERMS = (
    'video game',
    'browser game',
    'online game',
    'arcade game',
    'mobile game',
    'steam',
    'playstation',
    'xbox',
    'nintendo',
    'poki',
    'crazygames',
    'yandex games',
)

_GENERIC_SECTION_SLUGS = frozenset({
    'science', 'news', 'world', 'politics', 'tech', 'technology', 'sports', 'sport',
    'entertainment', 'culture', 'business', 'health', 'lifestyle', 'opinion', 'videos',
    'video', 'watch', 'topics', 'topic', 'tag', 'tags', 'category', 'categories', 'hub',
})

_SECTION_BOILERPLATE_PHRASES = (
    'latest news',
    'breaking news',
    'browse all',
    'all episodes',
    'more stories',
    'follow the latest',
    'subscribe to',
    'play free online games',
    'no downloads required',
)


class Unavailable(Exception):
    pass


class Provider(Protocol):
    def search(self, query: str) -> list[dict]: ...


def canonical(url):
    p = urlsplit(url)
    if p.scheme not in ('https', 'http') or not p.hostname or p.username or p.password:
        raise ValueError('Provider returned an invalid source URL')
    p.port  # Reject malformed ports before any fetch.
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip('/'),
                      urlencode(sorted((k, v) for k, v in parse_qsl(p.query) if not k.startswith('utm_'))), ''))


def _clean_text(raw: Optional[str]) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ''
    text = BeautifulSoup(raw, 'html.parser').get_text(' ', strip=True)
    return ' '.join(text.split())


def _source_domain(url: str) -> str:
    return (urlsplit(url).hostname or '').lower()


def derive_keyword_query(query: str, max_terms: int = 8) -> str:
    """Derive a deterministic concise keyword query from an assertion without inventing terms."""
    if not isinstance(query, str) or not query.strip():
        return ''
    # Normalize curly apostrophes and strip trailing contractions/possessives ('s, 't, 're, 've, 'll, 'd, 'm)
    cleaned = query.replace('\u2019', "'").replace('\u2018', "'")
    cleaned = re.sub(r"'(?:s|t|re|ve|ll|d|m)\b", '', cleaned, flags=re.IGNORECASE)
    raw_tokens = re.findall(r'[A-Za-z0-9\u00C0-\u024F]{2,}', cleaned)
    if not raw_tokens:
        return ''

    priority_terms: list[str] = []
    content_terms: list[str] = []
    seen: set[str] = set()

    for idx, tok in enumerate(raw_tokens):
        lower = tok.lower()
        is_number = any(ch.isdigit() for ch in tok)
        if not is_number and (lower in _KEYWORD_STOPWORDS or len(lower) < 3):
            continue
        if lower in seen:
            continue
        seen.add(lower)
        # Non-initial capitalized tokens and numbers carry strong entity/temporal signal
        is_proper = idx > 0 and tok[0].isupper()
        if is_number or is_proper:
            priority_terms.append(tok)
        else:
            content_terms.append(tok)

    ordered = (priority_terms + content_terms)[:max(1, max_terms)]
    return ' '.join(ordered)


def _normalize_candidate(
    title: Optional[str],
    url: Optional[str],
    snippet: Optional[str],
    method: str,
    publication_date: Optional[str] = None,
) -> Optional[dict]:
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        clean_url = canonical(url.strip())
    except ValueError:
        return None
    domain = _source_domain(clean_url)
    if method == 'duckduckgo-web' and domain in _DDG_CHALLENGE_HOSTS:
        return None
    clean_title = (_clean_text(title) or 'Untitled source')[:1000]
    clean_passage = _clean_text(snippet)[:20000]
    if not clean_passage:
        return None
    lower_combined = f'{clean_title} {clean_passage}'.lower()
    if method == 'duckduckgo-web' and (
        'verify you are human' in lower_combined
        or 'anomaly-modal' in lower_combined
        or 'bots use duckduckgo too' in lower_combined
    ):
        return None
    clean_date: Optional[str] = None
    if isinstance(publication_date, str) and publication_date.strip():
        clean_date = publication_date.strip()[:200]
    return {
        'title': clean_title,
        'url': clean_url,
        'passage': clean_passage,
        'snippet': clean_passage,
        'source_domain': domain,
        'publication_date': clean_date,
        'method': method,
        'kind': 'search snippet',
        'fixture': False,
    }


def _is_non_evidence_portal(url: str, title: str, passage: str, query: str) -> bool:
    """Filter non-evidence browser-game / app-storefront portals unless explicitly queried."""
    parts = urlsplit(url)
    domain = (parts.hostname or '').lower()
    path = (parts.path or '/').lower().rstrip('/')
    q_lower = (query or '').lower()

    # Yandex Games portal roots (yandex.com/games, yandex.ru/games, games.yandex.*)
    if (
        domain.startswith('games.yandex.')
        or ('yandex.' in domain and (path == '/games' or path.startswith('/games/')))
    ):
        if 'yandex' not in q_lower:
            return True

    # Dedicated casual browser-game arcade domains
    for portal in _GAMING_PORTAL_DOMAINS:
        stem = portal.split('.')[0]
        if (domain == portal or domain.endswith('.' + portal)) and stem not in q_lower:
            return True

    has_explicit_gaming = any(term in q_lower for term in _EXPLICIT_GAMING_QUERY_TERMS)
    if not has_explicit_gaming:
        # Pure app/game storefront category index roots
        if domain == 'play.google.com' and (
            path in ('/store/games', '/store/apps') or '/category/game' in path
        ):
            return True
        if domain == 'apps.apple.com' and ('/genre/ios-games' in path or path.endswith('/charts')):
            return True
        if 'microsoft.com' in domain and '/store/' in path and '/games' in path:
            return True
        combined_text = f'{title} {passage}'.lower()
        if path in ('/games', '/arcade', '/online-games') and (
            'free online games' in combined_text
            or 'browser games' in combined_text
            or 'play free games' in combined_text
        ):
            return True
    return False


def _section_landing_penalty(candidate: dict, query: str) -> int:
    """Return 0 for substantive article/reference pages and 1 for generic section/hub landing pages."""
    url = candidate.get('url') or ''
    parts = urlsplit(url)
    domain = (parts.hostname or '').lower()
    if 'wikipedia.org' in domain or 'britannica.com' in domain:
        return 0
    segments = [seg.lower() for seg in (parts.path or '').split('/') if seg]
    if not segments:
        return 1
    # Deep paths, dated paths, or multi-word hyphenated article slugs are true articles
    has_year = any(re.search(r'\b(?:19|20)\d{2}\b', seg) for seg in segments)
    max_hyphens = max((seg.count('-') for seg in segments), default=0)
    if has_year or len(segments) >= 3 or max_hyphens >= 2:
        return 0
    passage = (candidate.get('passage') or '').strip()
    lower_text = f"{candidate.get('title') or ''} {passage}".lower()
    is_generic_slug = segments[0] in _GENERIC_SECTION_SLUGS
    has_boilerplate = any(phrase in lower_text for phrase in _SECTION_BOILERPLATE_PHRASES)
    if is_generic_slug and (len(segments) == 1 or has_boilerplate or len(passage) < 95):
        return 1
    return 0
def _is_ddg_no_results_error(exc: BaseException) -> bool:
    msg = str(exc).strip().lower()
    return type(exc).__name__ == 'DDGSException' and msg in ('no results found.', 'no results found')


def wikipedia_search(query: str, max_results: int = 5, timeout: float = 10.0) -> list[dict]:
    cleaned_query = (query or '').strip()
    if not cleaned_query:
        return []
    limit = max(1, min(int(max_results), 10))
    try:
        with httpx.Client(
            timeout=timeout,
            trust_env=False,
            headers={
                'User-Agent': WIKIPEDIA_USER_AGENT,
                'Accept': 'application/json',
            },
        ) as client:
            response = client.get(
                WIKIPEDIA_API_URL,
                params={
                    'action': 'query',
                    'list': 'search',
                    'srsearch': cleaned_query,
                    'srlimit': limit,
                    'format': 'json',
                    'utf8': 1,
                },
            )
            response.raise_for_status()
            data = response.json()
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        raise Unavailable('Wikipedia fallback search failed. Check network connectivity and retry.') from exc

    items = (data.get('query') or {}).get('search') if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise Unavailable('Wikipedia fallback returned an invalid results collection.')

    normalized: list[dict] = []
    for item in items[:limit]:
        if not isinstance(item, dict):
            continue
        title = _clean_text(item.get('title'))
        if not title:
            continue
        wiki_url = f"https://en.wikipedia.org/wiki/{quote(title.replace(' ', '_'), safe=':_()-')}"
        raw_snippet = item.get('snippet')
        snippet = _clean_text(raw_snippet) or title
        candidate = _normalize_candidate(
            title=title,
            url=wiki_url,
            snippet=snippet,
            method='wikipedia-search-api',
            publication_date=item.get('timestamp'),
        )
        if candidate is not None:
            normalized.append(candidate)
    return normalized


class DuckDuckGo:
    MAX_RESULTS = 10
    TIMEOUT_SECONDS = 15

    def _ddg_text_search(self, query: str) -> list[dict]:
        from ddgs import DDGS

        raw_results: Any = DDGS(timeout=self.TIMEOUT_SECONDS).text(query, max_results=self.MAX_RESULTS)
        if isinstance(raw_results, dict):
            status = raw_results.get('status') or raw_results.get('status_code')
            if status == 202:
                raise RuntimeError('DuckDuckGo returned HTTP 202 challenge response')
            raw_results = raw_results.get('results', [])
        if not isinstance(raw_results, list):
            return []
        normalized: list[dict] = []
        for item in raw_results[:self.MAX_RESULTS]:
            if not isinstance(item, dict):
                continue
            if item.get('status') == 202 or item.get('status_code') == 202:
                continue
            candidate = _normalize_candidate(
                title=item.get('title'),
                url=item.get('href') or item.get('url') or item.get('link'),
                snippet=item.get('body') or item.get('snippet') or item.get('passage'),
                method='duckduckgo-web',
                publication_date=item.get('date') or item.get('publication_date'),
            )
            if candidate is None:
                continue
            if _is_non_evidence_portal(candidate['url'], candidate['title'], candidate['passage'], query):
                continue
            normalized.append(candidate)
        normalized.sort(key=lambda c: _section_landing_penalty(c, query))
        return normalized

    def search(self, query: str) -> list[dict]:
        cleaned_query = (query or '').strip()
        if not cleaned_query:
            return []
        keyword_query = derive_keyword_query(cleaned_query)
        has_distinct_keywords = bool(
            keyword_query and keyword_query.lower() != cleaned_query.rstrip('.!?').strip().lower()
        )

        ddg_healthy_empty = False
        ddg_error: Optional[Exception] = None

        try:
            results = self._ddg_text_search(cleaned_query)
            if results:
                return results[:self.MAX_RESULTS]
            ddg_healthy_empty = True
        except Exception as exc:
            if _is_ddg_no_results_error(exc):
                ddg_healthy_empty = True
            else:
                ddg_error = exc
                logging.getLogger(__name__).warning(
                    'DuckDuckGo search challenge/error (%s: %s); falling back to Wikipedia Search API.',
                    type(exc).__name__,
                    str(exc)[:120],
                )

        # If DuckDuckGo answered healthily with 0 hits on a verbose sentence, retry concise keywords once
        if ddg_healthy_empty and ddg_error is None and has_distinct_keywords:
            try:
                kw_ddg = self._ddg_text_search(keyword_query)
                if kw_ddg:
                    return kw_ddg[:self.MAX_RESULTS]
            except Exception as exc:
                if not _is_ddg_no_results_error(exc):
                    ddg_error = exc

        # Fallback to public Wikipedia MediaWiki Search API (full query, then concise keyword query)
        wiki_limit = min(5, self.MAX_RESULTS)
        try:
            wiki_results = wikipedia_search(cleaned_query, max_results=wiki_limit)
            if wiki_results:
                return wiki_results
            if has_distinct_keywords:
                wiki_kw_results = wikipedia_search(keyword_query, max_results=wiki_limit)
                if wiki_kw_results:
                    return wiki_kw_results
            # Healthy zero-result outcome: provider is reachable, simply no matching articles
            return []
        except Unavailable as wiki_exc:
            if ddg_healthy_empty and ddg_error is None:
                # DuckDuckGo already succeeded with zero matching results
                return []
            if ddg_error is not None:
                raise Unavailable(
                    'Keyless live search failed across DuckDuckGo and Wikipedia fallback. '
                    'Check network connectivity and retry.'
                ) from wiki_exc
            raise


class SerpAPI:
    def search(self, query):
        key = os.getenv('SERPAPI_API_KEY', '')
        if not key:
            raise Unavailable('SERPAPI_API_KEY is missing. Configure it or create an explicitly offline investigation.')
        try:
            # HTTPX informational request logs include URL query credentials. Never emit those.
            logging.getLogger('httpx').setLevel(logging.WARNING)
            logging.getLogger('httpcore').setLevel(logging.WARNING)
            with httpx.Client(timeout=12, trust_env=False) as client:
                response = client.get('https://serpapi.com/search.json', params={
                    'engine': 'google', 'q': query, 'num': 10, 'api_key': key})
                response.raise_for_status()
                data = response.json()
            if data.get('error'):
                raise Unavailable('SerpAPI rejected the search. Check provider quota and credentials.')
            results = data.get('organic_results', [])
            if not isinstance(results, list):
                raise Unavailable('SerpAPI returned an invalid results collection.')
            # Do not let one malformed provider item fail the whole paid search.
            return [{'title': x.get('title', 'Untitled source'), 'url': x.get('link'),
                     'passage': x.get('snippet'), 'snippet': x.get('snippet'),
                     'source_domain': _source_domain(x.get('link') or '') if isinstance(x.get('link'), str) else '',
                     'publication_date': x.get('date'),
                     'method': 'serpapi-google', 'kind': 'search snippet', 'fixture': False}
                    if isinstance(x, dict) else x for x in results[:10]]
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            # Do not persist exception URLs: provider credentials occur in query parameters.
            raise Unavailable('SerpAPI retrieval failed. Check network, quota, and credentials; retry the investigation.') from exc


class Offline:
    def search(self, query):
        return [{'title': 'OFFLINE FIXTURE — fictional observatory log',
                 'url': 'https://example.org/offline/observatory',
                 'passage': 'In 2024, the fictional Aurora Observatory opened in Oslo. This is synthetic development data.',
                 'publication_date': '2024-01-01', 'method': 'offline-fixture-v1',
                 'kind': 'synthetic fixture snippet', 'fixture': True}]


def default_provider() -> str:
    configured = os.getenv('INVESTIGATION_DEFAULT_PROVIDER', '').strip().lower()
    if not configured:
        return DEFAULT_PROVIDER
    if configured not in PROVIDERS:
        raise Unavailable(f"Unknown INVESTIGATION_DEFAULT_PROVIDER '{configured}'. Choose duckduckgo, serpapi, or offline.")
    if configured == 'serpapi' and not os.getenv('SERPAPI_API_KEY', '').strip():
        return DEFAULT_PROVIDER
    return configured


def provider(name: Optional[str] = None):
    selected = (name or default_provider()).strip().lower()
    if selected == 'offline':
        return Offline()
    if selected == 'serpapi':
        return SerpAPI()
    if selected == 'duckduckgo':
        return DuckDuckGo()
    raise Unavailable('Unknown retrieval provider. Choose duckduckgo, serpapi, or offline.')


def validate_result(item):
    if not isinstance(item, dict):
        raise ValueError('invalid_result')
    for name, maximum in [('title', 1000), ('url', 8000), ('passage', 20000), ('method', 100), ('kind', 100)]:
        value = item.get(name)
        if not isinstance(value, str) or not value.strip() or len(value) > maximum:
            raise ValueError('invalid_result')
    if not isinstance(item.get('fixture'), bool):
        raise ValueError('invalid_result')
    date = item.get('publication_date')
    if date is not None and (not isinstance(date, str) or len(date) > 200):
        raise ValueError('invalid_result')
    return canonical(item['url'])
