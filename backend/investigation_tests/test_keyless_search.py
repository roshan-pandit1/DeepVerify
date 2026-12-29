"""Tests for keyless DuckDuckGo + Wikipedia fallback live search, zero-cost policy, and SSRF preservation."""
from __future__ import annotations

import json
from pathlib import Path
import types

import httpx
import pytest

from investigation import controls, onnx_embedder, onnx_stance, pilot, retrieval, sources, worker
from investigation.api import app
from investigation.onnx_embedder import clear_embedder_cache
from investigation.onnx_stance import clear_stance_cache
from investigation.store import connect
from test_controls import set_limits
from test_foundation import TestClient, client, create
from test_onnx_embeddings import MockOnnxSession, write_wordlevel_tokenizer
from test_onnx_stance import MockStanceOnnxSession, write_pair_tokenizer_and_config


def _configure_mock_onnx_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clear_embedder_cache()
    clear_stance_cache()

    emb_dir = tmp_path / 'embedder-onnx'
    emb_dir.mkdir(parents=True, exist_ok=True)
    tok = write_wordlevel_tokenizer(emb_dir)
    # Ensure tokenizer has padding enabled and saved cleanly
    from tokenizers import Tokenizer
    loaded_tok = Tokenizer.from_file(str(tok))
    loaded_tok.enable_padding(pad_id=0, pad_token='[PAD]')
    loaded_tok.save(str(emb_dir / 'tokenizer.json'))
    (emb_dir / 'model.onnx').write_bytes(b'mock-embedder-onnx')

    stance_dir = tmp_path / 'stance-onnx'
    write_pair_tokenizer_and_config(stance_dir)
    (stance_dir / 'model.onnx').write_bytes(b'mock-stance-onnx')

    emb_session = MockOnnxSession()
    stance_session = MockStanceOnnxSession()

    def dispatch_onnx_session(path: str, providers=None):
        assert providers == ['CPUExecutionProvider']
        if Path(path).resolve().parent == emb_dir.resolve():
            return emb_session
        if Path(path).resolve().parent == stance_dir.resolve():
            return stance_session
        raise AssertionError(f'Unexpected ONNX session path: {path}')

    monkeypatch.setattr(onnx_embedder.ort, 'InferenceSession', dispatch_onnx_session)

    monkeypatch.setenv('EMBEDDING_PROVIDER', 'local-onnx-v1')
    monkeypatch.setenv('EMBEDDING_MODEL_DIR', str(emb_dir))
    monkeypatch.setenv('RERANKER_FEATURE_VERSION', 'lexical-entities-temporal-semantic-v2')
    monkeypatch.setenv('STANCE_CLASSIFIER', 'local-nli-v1')
    monkeypatch.setenv('STANCE_MODEL_DIR', str(stance_dir))


def test_duckduckgo_normalization_and_end_to_end_onnx_pipeline_without_keys_or_cost(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv('INVESTIGATION_DB', str(tmp_path / 'keyless.db'))
    monkeypatch.setenv('INVESTIGATION_ARTIFACTS', str(tmp_path / 'artifacts'))
    monkeypatch.setenv('INVESTIGATION_ADMIN_TOKEN', 'test-administrator-token-at-least-24')
    monkeypatch.delenv('SERPAPI_API_KEY', raising=False)
    monkeypatch.delenv('INVESTIGATION_DEFAULT_PROVIDER', raising=False)
    monkeypatch.setenv('INVESTIGATION_SEARCH_UNIT_COST_USD', '0')
    monkeypatch.setenv('INVESTIGATION_DAILY_COST_USD', '0')
    monkeypatch.setenv('SOURCE_EXTRACTION_PROVIDER', 'snippets-only')
    monkeypatch.setenv('INVESTIGATION_DEPLOYMENT', 'local')
    _configure_mock_onnx_models(tmp_path, monkeypatch)

    captured_calls: list[tuple[str, int, int]] = []

    class FakeDDGS:
        def __init__(self, timeout: int = 15, **_kwargs):
            self.timeout = timeout

        def text(self, query: str, max_results: int = 10, **_kwargs):
            captured_calls.append((query, self.timeout, max_results))
            return [
                {
                    'title': '<b>Oslo Science Bulletin</b>',
                    'href': 'https://Science.Example.org/news/aurora?utm_source=ddg&id=42',
                    'body': 'Confirmed: the Aurora Observatory officially opened in Oslo in 2024 with corroborated records.',
                },
                {
                    'title': 'Invalid FTP link skipped safely',
                    'href': 'ftp://files.example.org/archive.txt',
                    'body': 'Should be filtered out before validation.',
                },
            ]

    monkeypatch.setitem(
        __import__('sys').modules,
        'ddgs',
        types.SimpleNamespace(DDGS=FakeDDGS),
    )

    try:
        with TestClient(app) as api_client:
            learning = api_client.get('/api/learning').json()
            assert learning['default_provider'] == 'duckduckgo'
            assert learning['memory'] == 'local-onnx-v1'
            assert learning['stance'] == 'local-nli-v1'

            # Omit provider: must default to keyless duckduckgo and succeed with cost bound = 0
            created_resp = api_client.post(
                '/api/investigations',
                json={'text': 'The Aurora Observatory opened in Oslo in 2024.'},
            )
            assert created_resp.status_code == 201, created_resp.text
            created = created_resp.json()
            assert created['provider'] == 'duckduckgo'

            run_resp = api_client.post(f"/api/investigations/{created['claim_id']}/run")
            assert run_resp.status_code == 200, run_resp.text

            assert worker.run_once()
            detail = api_client.get(f"/api/investigations/{created['claim_id']}").json()
            assert detail['stage'] == 'complete'
            assert len(captured_calls) == 1
            assert captured_calls[0][1] == 15
            assert captured_calls[0][2] == 10

            assert detail['searches'][0]['provider'] == 'duckduckgo'
            assert detail['searches'][0]['state'] == 'complete'

            evidence = detail['assertions'][0]['evidence']
            assert len(evidence) == 1
            ev = evidence[0]
            assert ev['source_name'] == 'Oslo Science Bulletin'
            assert ev['source_url'] == 'https://science.example.org/news/aurora?id=42'
            assert ev['retrieval_method'] == 'duckduckgo-web'
            assert ev['fixture'] == 0
            assert ev['classification_method'] == 'local-nli-v1'
            assert ev['predicted_stance'] == 'supporting'
            # Unreviewed classifier prediction still never auto-approves assertion sufficiency
            assert detail['assertions'][0]['assessment'] == 'insufficient evidence'

            # Semantic v2 features populated (6 features: semantic_similarity > 0.7, missing_semantic_similarity == 0.0)
            feats = json.loads(ev['features'])
            assert len(feats) == 6
            assert feats[4] > 0.7
            assert feats[5] == 0.0

            with connect() as db:
                row = db.execute(
                    "SELECT cost_microusd FROM workspace_events WHERE kind='search' ORDER BY occurred DESC LIMIT 1"
                ).fetchone()
                assert row is not None and row['cost_microusd'] == 0
    finally:
        clear_embedder_cache()
        clear_stance_cache()


def test_duckduckgo_rate_limit_or_empty_falls_back_to_wikipedia_api(client, monkeypatch):
    set_limits(search_cost_microusd=0)

    class RateLimitedDDGS:
        def __init__(self, **_kwargs):
            pass

        def text(self, _query: str, **_kwargs):
            raise RuntimeError('429 Ratelimit exceeded')

    monkeypatch.setitem(
        __import__('sys').modules,
        'ddgs',
        types.SimpleNamespace(DDGS=RateLimitedDDGS),
    )

    seen_headers: dict[str, str] = {}
    seen_params: dict[str, str] = {}
    original_client = httpx.Client

    def wiki_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith('https://en.wikipedia.org/w/api.php')
        seen_headers.update(dict(request.headers))
        seen_params.update(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                'query': {
                    'search': [
                        {
                            'title': 'Aurora Observatory',
                            'pageid': 12345,
                            'snippet': 'The <span class="searchmatch">Aurora</span> <span class="searchmatch">Observatory</span> opened in Oslo in 2024.',
                            'timestamp': '2024-05-01T12:00:00Z',
                        }
                    ]
                }
            },
        )

    transport = httpx.MockTransport(wiki_handler)
    monkeypatch.setattr(httpx, 'Client', lambda **kw: original_client(transport=transport, **kw))

    results = retrieval.DuckDuckGo().search('Aurora Observatory Oslo')
    assert len(results) == 1
    item = results[0]
    assert 'deepverify/1.0' in seen_headers.get('user-agent', '').lower()
    assert seen_params.get('action') == 'query'
    assert seen_params.get('list') == 'search'
    assert item['title'] == 'Aurora Observatory'
    assert item['url'] == 'https://en.wikipedia.org/wiki/Aurora_Observatory'
    assert item['source_domain'] == 'en.wikipedia.org'
    assert item['passage'] == 'The Aurora Observatory opened in Oslo in 2024.'
    assert item['snippet'] == 'The Aurora Observatory opened in Oslo in 2024.'
    assert '<span' not in item['passage']
    assert item['method'] == 'wikipedia-search-api'
    assert item['fixture'] is False

    # End-to-end worker run using automatic Wikipedia fallback when DDG returns empty results
    class EmptyDDGS:
        def __init__(self, **_kwargs):
            pass

        def text(self, _query: str, **_kwargs):
            return []

    monkeypatch.setitem(
        __import__('sys').modules,
        'ddgs',
        types.SimpleNamespace(DDGS=EmptyDDGS),
    )

    created = create(client, provider='duckduckgo')
    assert client.post(f"/api/investigations/{created['claim_id']}/run").status_code == 200
    assert worker.run_once()
    report = client.get(f"/api/investigations/{created['claim_id']}").json()
    assert report['stage'] == 'complete'
    assert report['assertions'][0]['evidence'][0]['retrieval_method'] == 'wikipedia-search-api'
    assert report['assertions'][0]['evidence'][0]['source_url'] == 'https://en.wikipedia.org/wiki/Aurora_Observatory'


def test_double_failure_across_duckduckgo_and_wikipedia_marks_unavailable(monkeypatch):
    class FailingDDGS:
        def __init__(self, **_kwargs):
            pass

        def text(self, _query: str, **_kwargs):
            raise RuntimeError('DDG connection reset')

    monkeypatch.setitem(
        __import__('sys').modules,
        'ddgs',
        types.SimpleNamespace(DDGS=FailingDDGS),
    )
    original_client = httpx.Client
    transport = httpx.MockTransport(lambda _r: httpx.Response(503, text='Service Unavailable'))
    monkeypatch.setattr(httpx, 'Client', lambda **kw: original_client(transport=transport, **kw))

    with pytest.raises(retrieval.Unavailable, match='DuckDuckGo and Wikipedia fallback'):
        retrieval.DuckDuckGo().search('Aurora Observatory')


def test_serpapi_still_enforces_cost_bound_and_api_key_while_duckduckgo_respects_rate_cap(
    client,
    monkeypatch,
):
    set_limits(search_cost_microusd=0)

    # Explicit serpapi is still blocked with 503 when search_cost_microusd == 0
    serp_item = create(client, provider='serpapi')
    serp_run = client.post(f"/api/investigations/{serp_item['claim_id']}/run")
    assert serp_run.status_code == 503
    assert 'per-search upper cost bound' in serp_run.json()['detail']

    # When cost bound > 0, explicit serpapi still enforces SERPAPI_API_KEY
    set_limits(search_cost_microusd=10000)
    assert client.post(f"/api/investigations/{serp_item['claim_id']}/run").status_code == 200
    assert worker.run_once()
    serp_detail = client.get(f"/api/investigations/{serp_item['claim_id']}").json()
    assert serp_detail['stage'] == 'partial'
    assert serp_detail['searches'][0]['state'] == 'unavailable'
    assert 'SERPAPI_API_KEY' in serp_detail['searches'][0]['error']

    # Keyless duckduckgo still respects searches_per_day rate cap
    set_limits(search_cost_microusd=0, searches_per_day=1)
    # 1 search event was already recorded above by serp_item; another search today must hit 429
    ddg_item = create(client, provider='duckduckgo')
    assert client.post(f"/api/investigations/{ddg_item['claim_id']}/run").status_code == 429

    # Default provider routing & pilot readiness
    assert retrieval.default_provider() == 'duckduckgo'
    monkeypatch.setenv('INVESTIGATION_DEFAULT_PROVIDER', 'serpapi')
    assert retrieval.default_provider() == 'duckduckgo'  # falls back when SERPAPI_API_KEY unset
    monkeypatch.setenv('SERPAPI_API_KEY', 'synthetic-key-value')
    assert retrieval.default_provider() == 'serpapi'
    monkeypatch.delenv('SERPAPI_API_KEY', raising=False)
    monkeypatch.delenv('INVESTIGATION_DEFAULT_PROVIDER', raising=False)

    ready = pilot.readiness()
    assert ready['default_provider'] == 'duckduckgo'
    assert 'keyless duckduckgo active' in ready['provider_status']
    assert ready['credentials'] == {'serpapi': False, 'administrator': True}


def test_keyless_results_preserve_ssrf_private_network_guards(client, monkeypatch):
    monkeypatch.setenv('SOURCE_EXTRACTION_PROVIDER', 'public-article')
    candidate = {
        'title': 'Internal metadata endpoint attempt',
        'url': 'http://169.254.169.254/latest/meta-data/',
        'passage': 'Search snippet text only.',
        'snippet': 'Search snippet text only.',
        'source_domain': '169.254.169.254',
        'publication_date': None,
        'method': 'duckduckgo-web',
        'kind': 'search snippet',
        'fixture': False,
    }
    enriched = sources.enrich(candidate, 'Cloud metadata test assertion.')
    assert enriched['kind'] == 'search snippet fallback'
    assert enriched['source']['status'] == 'unsafe_destination'
    assert enriched['source']['main_text'] == ''


def test_ddg_202_challenge_and_long_sentence_keyword_fallback_to_wikipedia(monkeypatch):
    long_conversational = (
        "It's a very spiritual book, and in fact according to several people speaking at the briefing, "
        "the Eiffel Tower in Paris opened during 1889."
    )
    kw = retrieval.derive_keyword_query(long_conversational)
    assert 'Eiffel' in kw and 'Tower' in kw and 'Paris' in kw and '1889' in kw
    assert "it's" not in kw.lower() and 'very' not in kw.lower()

    # Simulate DuckDuckGo returning HTTP 202 challenge items / status
    class Challenge202DDGS:
        def __init__(self, **_kwargs):
            pass

        def text(self, _query: str, **_kwargs):
            return [
                {
                    'title': 'DuckDuckGo — Verify you are human',
                    'href': 'https://html.duckduckgo.com/html/?q=test',
                    'body': 'Bots use DuckDuckGo too. Please complete anomaly-modal challenge.',
                }
            ]

    monkeypatch.setitem(
        __import__('sys').modules,
        'ddgs',
        types.SimpleNamespace(DDGS=Challenge202DDGS),
    )

    wiki_queries: list[str] = []
    original_client = httpx.Client

    def wiki_handler(request: httpx.Request) -> httpx.Response:
        srsearch = request.url.params.get('srsearch', '')
        wiki_queries.append(srsearch)
        # First call (long conversational sentence) returns 0 hits; second call (concise keywords) returns hits
        if len(wiki_queries) == 1:
            return httpx.Response(200, json={'query': {'search': []}})
        return httpx.Response(
            200,
            json={
                'query': {
                    'search': [
                        {
                            'title': 'Eiffel Tower',
                            'pageid': 9232,
                            'snippet': 'The <span class="searchmatch">Eiffel</span> <span class="searchmatch">Tower</span> is a wrought-iron lattice tower in Paris, constructed in 1889.',
                            'timestamp': '2026-12-01T00:00:00Z',
                        }
                    ]
                }
            },
        )

    transport = httpx.MockTransport(wiki_handler)
    monkeypatch.setattr(httpx, 'Client', lambda **kw: original_client(transport=transport, **kw))

    results = retrieval.DuckDuckGo().search(long_conversational)
    assert len(wiki_queries) == 2
    assert wiki_queries[0] == long_conversational
    assert wiki_queries[1] == kw
    assert len(results) == 1
    assert results[0]['url'] == 'https://en.wikipedia.org/wiki/Eiffel_Tower'
    assert results[0]['method'] == 'wikipedia-search-api'


def test_healthy_zero_results_completes_without_unavailable_or_error_banner(client, monkeypatch):
    set_limits(search_cost_microusd=0)

    # Real ddgs==9.8.0 raises DDGSException('No results found.') when a search has 0 matches
    class DDGSException(Exception):
        pass

    class ZeroHitDDGS:
        def __init__(self, **_kwargs):
            pass

        def text(self, _query: str, **_kwargs):
            raise DDGSException('No results found.')

    monkeypatch.setitem(
        __import__('sys').modules,
        'ddgs',
        types.SimpleNamespace(DDGS=ZeroHitDDGS),
    )
    original_client = httpx.Client
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json={'query': {'search': []}}))
    monkeypatch.setattr(httpx, 'Client', lambda **kw: original_client(transport=transport, **kw))

    created = create(
        client,
        text='The nonexistent Zephyr9942 Crystal Dome opened in Atlantis in 2099.',
        provider='duckduckgo',
    )
    assert client.post(f"/api/investigations/{created['claim_id']}/run").status_code == 200
    assert worker.run_once()

    report = client.get(f"/api/investigations/{created['claim_id']}").json()
    assert report['stage'] == 'complete'
    assert report['error'] is None
    assert report['searches'][0]['state'] == 'complete'
    assert report['searches'][0]['error'] is None
    assert report['assertions'][0]['evidence'] == []
    assert report['assertions'][0]['assessment'] == 'insufficient evidence'


def test_run_override_switches_stale_serpapi_to_duckduckgo_preserving_audit_and_cost_rules(
    client,
    monkeypatch,
):
    # 1. Start with a stale serpapi investigation that failed because SERPAPI_API_KEY was missing
    set_limits(search_cost_microusd=10000)
    stale = create(client, text='The Eiffel Tower is located in Paris, France.', provider='serpapi')
    claim_id = stale['claim_id']
    assert client.post(f'/api/investigations/{claim_id}/run').status_code == 200
    assert worker.run_once()

    failed_report = client.get(f'/api/investigations/{claim_id}').json()
    assert failed_report['stage'] == 'partial'
    assert failed_report['provider'] == 'serpapi'
    assert failed_report['error'] is not None
    assert len(failed_report['searches']) == 1
    assert failed_report['searches'][0]['provider'] == 'serpapi'
    assert failed_report['searches'][0]['state'] == 'unavailable'

    # 2. Now set search_cost_microusd = 0 (unconfigured paid search cost):
    #    - Plain retry (still serpapi) must fail with 503
    #    - Invalid provider override must fail with 422
    #    - Override with {"provider": "duckduckgo"} must succeed at $0.00 unit cost!
    set_limits(search_cost_microusd=0)
    assert client.post(f'/api/investigations/{claim_id}/run').status_code == 503
    assert client.post(f'/api/investigations/{claim_id}/run', json={'provider': 'invalid'}).status_code == 422

    # Offline fixture investigations cannot be switched to live search
    offline_item = create(client, provider='offline')
    assert (
        client.post(f"/api/investigations/{offline_item['claim_id']}/run", json={'provider': 'duckduckgo'}).status_code
        == 409
    )

    class LiveDDGS:
        def __init__(self, **_kwargs):
            pass

        def text(self, _query: str, **_kwargs):
            return [
                {
                    'title': 'Eiffel Tower — Official Paris Monument Guide',
                    'href': 'https://toureiffel.paris/en/the-monument',
                    'body': 'The Eiffel Tower is located on the Champ de Mars in Paris, France.',
                }
            ]

    monkeypatch.setitem(
        __import__('sys').modules,
        'ddgs',
        types.SimpleNamespace(DDGS=LiveDDGS),
    )

    switched_resp = client.post(f'/api/investigations/{claim_id}/run', json={'provider': 'duckduckgo'})
    assert switched_resp.status_code == 200, switched_resp.text
    queued = switched_resp.json()
    assert queued['provider'] == 'duckduckgo'
    assert queued['error'] is None
    assert queued['stage'] == 'queued'

    assert worker.run_once()
    recovered = client.get(f'/api/investigations/{claim_id}').json()
    assert recovered['stage'] == 'complete'
    assert recovered['provider'] == 'duckduckgo'
    assert recovered['error'] is None
    assert len(recovered['assertions'][0]['evidence']) == 1
    assert recovered['assertions'][0]['evidence'][0]['retrieval_method'] == 'duckduckgo-web'

    # Historical failed serpapi search row is preserved alongside the new completed duckduckgo row
    assert [(s['provider'], s['state']) for s in recovered['searches']] == [
        ('serpapi', 'unavailable'),
        ('duckduckgo', 'complete'),
    ]
