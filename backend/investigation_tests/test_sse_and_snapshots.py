"""Tests for Migration 8, content-addressed SHA-256 evidence snapshots, SSE streaming, and exports."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from investigation import api as api_module
from investigation import retrieval, snapshots, sources, worker
from investigation.api import app
from investigation.snapshots import (
    SnapshotPathError,
    archive_text_snapshot,
    read_snapshot_text,
    resolve_snapshot_path,
)
from investigation.store import connect, migrate
from test_foundation import TestClient, client, create

SYNTHETIC_ARTICLE_HTML = b'''<html><head><title>Oslo Observatory Bulletin</title>
<meta property="article:published_time" content="2024-05-12" /></head>
<body><article><h1>Oslo Observatory Bulletin</h1>
<p>This synthetic development article verifies single-fetch immutable SHA-256 text snapshotting inside DeepVerify.</p>
<p>The Aurora Observatory officially opened in Oslo in May 2024 following a multi-year construction project.</p>
<p>All public visitors can inspect archived telemetry logs and calibration reports without external credentials.</p>
<script>window.__malicious = true;</script></article></body></html>'''


def parse_sse_events(raw_body: str) -> list[dict[str, Any]]:
    """Parse raw text/event-stream output into structured event dicts."""
    parsed: list[dict[str, Any]] = []
    for block in raw_body.split('\n\n'):
        lines = [line for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        if all(line.startswith(':') for line in lines):
            continue
        entry: dict[str, Any] = {}
        for line in lines:
            if line.startswith(':'):
                continue
            if ':' not in line:
                continue
            key, val = line.split(':', 1)
            val = val.lstrip(' ')
            if key == 'id':
                entry['id'] = int(val)
            elif key == 'event':
                entry['event'] = val
            elif key == 'data':
                entry['data'] = json.loads(val)
        if 'event' in entry or 'data' in entry:
            parsed.append(entry)
    return parsed


def test_migration_eight_idempotency_and_legacy_record_backward_compatibility(client):
    # Create and run an investigation, then remove its snapshot/event rows to simulate pre-Migration-8 data
    created = create(client, 'The Aurora Observatory opened in Oslo in 2024.', provider='offline')
    claim_id = created['claim_id']
    assert client.post(f'/api/investigations/{claim_id}/run').status_code == 200
    assert worker.run_once()

    with connect() as db:
        db.execute('DELETE FROM evidence_snapshots WHERE claim_id=?', (claim_id,))
        db.execute('DELETE FROM investigation_events WHERE claim_id=?', (claim_id,))

    # Re-apply migrate() multiple times and verify idempotency
    migrate()
    migrate()
    with connect() as db:
        versions = {r[0] for r in db.execute('SELECT version FROM investigation_migrations')}
        assert 8 in versions

    # detail(claim_id) handles legacy evidence lacking snapshot rows cleanly
    hydrated = client.get(f'/api/investigations/{claim_id}').json()
    ev = hydrated['assertions'][0]['evidence'][0]
    assert ev['snapshot_status'] == 'unavailable'
    assert ev['snapshot_sha256'] is None
    assert ev['snapshot_byte_size'] is None
    assert ev['snapshot_truncated'] is False

    # SSE stream on legacy completed investigation with 0 stored event rows emits terminal frame and closes cleanly
    stream_res = client.get(f'/api/investigations/{claim_id}/stream')
    assert stream_res.status_code == 200
    events = parse_sse_events(stream_res.text)
    assert len(events) == 1
    assert events[0]['event'] == 'complete'

    # Exports remain valid when snapshots are absent
    md_res = client.get(f'/api/investigations/{claim_id}/export?format=markdown')
    assert md_res.status_code == 200
    assert 'Archived Snapshot:' not in md_res.text
    json_res = client.get(f'/api/investigations/{claim_id}/export?format=json')
    assert json_res.status_code == 200
    assert json_res.json()['assertions'][0]['evidence'][0]['snapshot'] is None
    pdf_res = client.get(f'/api/investigations/{claim_id}/export?format=pdf')
    assert pdf_res.status_code == 200
    assert pdf_res.content.startswith(b'%PDF-')


def test_single_fetch_snapshot_archiving_api_and_exports(client, tmp_path, monkeypatch):
    monkeypatch.setenv('SOURCE_EXTRACTION_PROVIDER', 'public-article')
    monkeypatch.setenv('INVESTIGATION_SEARCH_UNIT_COST_USD', '0')

    fetch_calls: list[str] = []

    def single_fetch_document(url: str) -> dict[str, Any]:
        fetch_calls.append(url)
        return {
            'body': SYNTHETIC_ARTICLE_HTML,
            'final_url': url + '/canonical',
            'content_type': 'text/html; charset=utf-8',
            'http_status': 200,
        }

    monkeypatch.setattr(sources, 'fetch_document', single_fetch_document)
    monkeypatch.setattr(
        retrieval.DuckDuckGo,
        'search',
        lambda self, q: [
            {
                'title': 'Oslo Observatory Bulletin',
                'url': 'https://example.org/news/oslo-observatory',
                'passage': 'The Aurora Observatory officially opened in Oslo in May 2024.',
                'snippet': 'The Aurora Observatory officially opened in Oslo in May 2024.',
                'source_domain': 'example.org',
                'publication_date': '2024-05-12',
                'method': 'duckduckgo-web',
                'kind': 'search snippet',
                'fixture': False,
            }
        ],
    )

    created = create(client, 'The Aurora Observatory opened in Oslo in 2024.', provider='duckduckgo')
    claim_id = created['claim_id']
    assert client.post(f'/api/investigations/{claim_id}/run').status_code == 200
    assert worker.run_once()

    # Strictly 1 HTTP fetch for both article extraction and immutable snapshot archiving
    assert fetch_calls == ['https://example.org/news/oslo-observatory']

    report = client.get(f'/api/investigations/{claim_id}').json()
    assert report['stage'] == 'complete'
    ev = report['assertions'][0]['evidence'][0]
    evidence_id = ev['id']

    assert ev['snapshot_status'] == 'archived'
    assert isinstance(ev['snapshot_sha256'], str) and len(ev['snapshot_sha256']) == 64
    assert ev['snapshot_captured_at'] is not None
    assert ev['snapshot_byte_size'] > 100
    assert ev['snapshot_truncated'] is False

    # Verify content-addressed file exists inside isolated temporary INVESTIGATION_ARTIFACTS/snapshots/
    expected_file = tmp_path / 'artifacts' / 'snapshots' / f"{ev['snapshot_sha256']}.txt"
    assert expected_file.is_file()
    disk_bytes = expected_file.read_bytes()
    assert hashlib.sha256(disk_bytes).hexdigest() == ev['snapshot_sha256']
    assert b'__malicious' not in disk_bytes

    # Snapshot API: 200 on archived item
    snap_res = client.get(f'/api/investigations/{claim_id}/evidence/{evidence_id}/snapshot')
    assert snap_res.status_code == 200
    snap_json = snap_res.json()
    assert snap_json['evidence_id'] == evidence_id
    assert snap_json['claim_id'] == claim_id
    assert snap_json['status'] == 'archived'
    assert snap_json['sha256'] == ev['snapshot_sha256']
    assert snap_json['final_url'] == 'https://example.org/news/oslo-observatory/canonical'
    assert snap_json['http_status'] == 200
    assert snap_json['content_type'] == 'text/html'
    assert snap_json['truncated'] is False
    assert 'Aurora Observatory officially opened in Oslo in May 2024' in snap_json['text']
    assert hashlib.sha256(snap_json['text'].encode('utf-8')).hexdigest() == ev['snapshot_sha256']

    # Snapshot API: 404 on unknown claim_id, unknown evidence_id, or cross-claim mismatch
    other_claim = create(client, 'Mercury has no moons.', provider='offline')['claim_id']
    assert client.get(f'/api/investigations/unknown-claim/evidence/{evidence_id}/snapshot').status_code == 404
    assert client.get(f'/api/investigations/{claim_id}/evidence/unknown-evidence/snapshot').status_code == 404
    assert client.get(f'/api/investigations/{other_claim}/evidence/{evidence_id}/snapshot').status_code == 404

    # Exports: Markdown, JSON, and PDF include archived SHA-256 and timestamp
    json_export = client.get(f'/api/investigations/{claim_id}/export?format=json').json()
    exported_snap = json_export['assertions'][0]['evidence'][0]['snapshot']
    assert exported_snap is not None
    assert exported_snap['sha256'] == ev['snapshot_sha256']
    assert exported_snap['short_sha256'] == ev['snapshot_sha256'][:12]
    assert exported_snap['captured_at'] == ev['snapshot_captured_at']

    md_export = client.get(f'/api/investigations/{claim_id}/export?format=markdown').text
    assert 'Archived Snapshot:' in md_export
    assert ev['snapshot_sha256'] in md_export

    pdf_export = client.get(f'/api/investigations/{claim_id}/export?format=pdf')
    assert pdf_export.status_code == 200
    assert pdf_export.content.startswith(b'%PDF-')

    # Missing file on disk returns clean 404
    expected_file.unlink()
    assert client.get(f'/api/investigations/{claim_id}/evidence/{evidence_id}/snapshot').status_code == 404


def test_snapshot_truncation_io_failure_and_path_traversal_rejection(client, tmp_path, monkeypatch):
    # 1. Byte-cap truncation preserves valid UTF-8 boundaries and hashes exact stored bytes
    multibyte_text = 'Observatory data — 東京 🔬 Zürich — ' * 30
    record = archive_text_snapshot(
        evidence_id='ev-trunc-1',
        claim_id='claim-trunc-1',
        url='https://example.org/long',
        final_url='https://example.org/long',
        text=multibyte_text,
        http_status=200,
        content_type='text/plain',
        max_bytes=128,
    )
    assert record['status'] == 'archived'
    assert record['truncated'] == 1
    assert 0 < record['byte_size'] <= 128
    loaded_text = read_snapshot_text(record['storage_relpath'], expected_sha256=record['sha256'])
    assert loaded_text is not None
    assert len(loaded_text.encode('utf-8')) == record['byte_size']
    assert hashlib.sha256(loaded_text.encode('utf-8')).hexdigest() == record['sha256']

    # 2. Disk / IO failure degrades gracefully to status='unavailable' without failing investigation
    def broken_mkstemp(*_args, **_kwargs):
        raise OSError('Simulated disk full condition')

    monkeypatch.setattr(snapshots.tempfile, 'mkstemp', broken_mkstemp)
    io_failed = archive_text_snapshot(
        evidence_id='ev-io-fail',
        claim_id='claim-io-fail',
        url='https://example.org/io',
        text='Unique unarchived article text triggering new file write.',
    )
    assert io_failed['status'] == 'unavailable'
    assert io_failed['sha256'] is None
    assert io_failed['storage_relpath'] is None
    assert 'OSError' in (io_failed['error_note'] or '')

    # 3. Strict path-traversal rejection
    outside_secret = tmp_path / 'secret.txt'
    outside_secret.write_text('top-secret-do-not-read')

    bad_paths = [
        '',
        '../secret.txt',
        'snapshots/../../secret.txt',
        str(outside_secret),
        'snapshots/not-a-sha256.txt',
        f"snapshots\\{'a' * 64}.txt",
        f"snapshots/{'a' * 64}.txt\x00.bak",
        f"snapshots/subdir/{'a' * 64}.txt",
    ]
    for bad in bad_paths:
        with pytest.raises(SnapshotPathError):
            resolve_snapshot_path(bad)

    # Symlink inside snapshots/ pointing outside snapshots/ must also be rejected
    fake_digest = 'b' * 64
    snaps_dir = tmp_path / 'artifacts' / 'snapshots'
    snaps_dir.mkdir(parents=True, exist_ok=True)
    symlink_target = snaps_dir / f'{fake_digest}.txt'
    symlink_target.symlink_to(outside_secret)
    with pytest.raises(SnapshotPathError):
        read_snapshot_text(f'snapshots/{fake_digest}.txt')

    # Tampered DB storage_relpath returns 404 via API without reading outside snapshots/
    created = create(client, 'The Aurora Observatory opened in Oslo in 2024.', provider='offline')
    claim_id = created['claim_id']
    client.post(f'/api/investigations/{claim_id}/run')
    worker.run_once()
    ev_id = client.get(f'/api/investigations/{claim_id}').json()['assertions'][0]['evidence'][0]['id']
    with connect() as db:
        db.execute(
            '''UPDATE evidence_snapshots
               SET status='archived', sha256=?, storage_relpath='../secret.txt'
               WHERE evidence_id=?''',
            ('c' * 64, ev_id),
        )
    tampered_res = client.get(f'/api/investigations/{claim_id}/evidence/{ev_id}/snapshot')
    assert tampered_res.status_code == 404
    assert 'top-secret' not in tampered_res.text


def test_sse_ordered_events_headers_resume_terminal_autoclose_and_disconnect(client, monkeypatch):
    monkeypatch.setenv('SOURCE_EXTRACTION_PROVIDER', 'public-article')
    monkeypatch.setenv('INVESTIGATION_SEARCH_UNIT_COST_USD', '0')
    monkeypatch.setattr(
        sources,
        'fetch_document',
        lambda url: {
            'body': SYNTHETIC_ARTICLE_HTML,
            'final_url': url,
            'content_type': 'text/html',
            'http_status': 200,
        },
    )
    monkeypatch.setattr(
        retrieval.DuckDuckGo,
        'search',
        lambda self, q: [
            {
                'title': 'Oslo Observatory Bulletin',
                'url': 'https://example.org/oslo-sse',
                'passage': 'The Aurora Observatory officially opened in Oslo in May 2024.',
                'snippet': 'The Aurora Observatory officially opened in Oslo in May 2024.',
                'source_domain': 'example.org',
                'publication_date': '2024-05-12',
                'method': 'duckduckgo-web',
                'kind': 'search snippet',
                'fixture': False,
            }
        ],
    )

    # 1. Unknown claim_id returns 404; negative after or invalid Last-Event-ID returns 422
    assert client.get('/api/investigations/nonexistent-claim/stream').status_code == 404

    created = create(client, 'The Aurora Observatory opened in Oslo in 2024.', provider='duckduckgo')
    claim_id = created['claim_id']
    assert client.get(f'/api/investigations/{claim_id}/stream?after=-1').status_code == 422
    assert client.get(
        f'/api/investigations/{claim_id}/stream',
        headers={'Last-Event-ID': 'not-an-int'},
    ).status_code == 422

    # 2. Run pipeline and stream all emitted events through terminal auto-close
    assert client.post(f'/api/investigations/{claim_id}/run').status_code == 200
    assert worker.run_once()

    full_stream = client.get(f'/api/investigations/{claim_id}/stream')
    assert full_stream.status_code == 200
    assert full_stream.headers['content-type'].startswith('text/event-stream')
    assert full_stream.headers['cache-control'] == 'no-cache'
    assert full_stream.headers['connection'] == 'keep-alive'
    assert full_stream.headers['x-accel-buffering'] == 'no'

    events = parse_sse_events(full_stream.text)
    ids = [ev['id'] for ev in events]
    types = [ev['event'] for ev in events]

    # Strictly monotonic IDs and full checkpoint lifecycle ending in terminal complete
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    for expected_type in (
        'queued',
        'stage',
        'searching',
        'search_done',
        'extracting',
        'archiving',
        'evidence_added',
        'evidence_scored',
        'complete',
    ):
        assert expected_type in types
    assert types[-1] == 'complete'

    # 3. Resume via ?after=<mid_id> and via Last-Event-ID header with zero duplicates
    mid_idx = len(events) // 2
    mid_id = events[mid_idx]['id']
    expected_tail_ids = [ev['id'] for ev in events[mid_idx + 1:]]

    resumed_query = client.get(f'/api/investigations/{claim_id}/stream?after={mid_id}')
    assert [ev['id'] for ev in parse_sse_events(resumed_query.text)] == expected_tail_ids

    resumed_header = client.get(
        f'/api/investigations/{claim_id}/stream?after=0',
        headers={'Last-Event-ID': str(mid_id)},
    )
    assert [ev['id'] for ev in parse_sse_events(resumed_header.text)] == expected_tail_ids

    # Resuming after terminal event ID yields empty stream and closes immediately
    after_terminal = client.get(f'/api/investigations/{claim_id}/stream?after={ids[-1]}')
    assert parse_sse_events(after_terminal.text) == []

    # 4. Clean disconnect handling on active queued claim releases request lease slot
    queued_claim = create(client, 'Mercury has no moons.', provider='offline')['claim_id']
    assert client.post(f'/api/investigations/{queued_claim}/run').status_code == 200
    monkeypatch.setattr(api_module, 'SSE_POLL_INTERVAL_SECONDS', 0.02)
    monkeypatch.setattr(api_module, 'SSE_HEARTBEAT_SECONDS', 0.03)

    async def verify_heartbeat_and_disconnect():
        sent_chunks: list[bytes] = []
        disconnected = False
        body_delivered = False

        async def asgi_receive():
            nonlocal body_delivered
            if not body_delivered:
                body_delivered = True
                return {'type': 'http.request', 'body': b'', 'more_body': False}
            while not disconnected:
                await asyncio.sleep(0.01)
            return {'type': 'http.disconnect'}

        async def asgi_send(message):
            nonlocal disconnected
            if message['type'] == 'http.response.body':
                chunk = message.get('body', b'')
                if chunk:
                    sent_chunks.append(chunk)
                joined = b''.join(sent_chunks)
                # Wait until queued event + at least one keepalive comment arrive, then disconnect
                if b'event: queued' in joined and b': keepalive' in joined:
                    disconnected = True

        scope = {
            'type': 'http',
            'asgi': {'version': '3.0'},
            'http_version': '1.1',
            'method': 'GET',
            'scheme': 'http',
            'path': f'/api/investigations/{queued_claim}/stream',
            'raw_path': f'/api/investigations/{queued_claim}/stream'.encode(),
            'query_string': b'',
            'client': ('127.0.0.1', 54321),
            'headers': [(b'host', b'127.0.0.1')],
        }
        await asyncio.wait_for(app(scope, asgi_receive, asgi_send), timeout=2.0)
        return b''.join(sent_chunks).decode('utf-8')

    raw_disconnected_stream = asyncio.run(verify_heartbeat_and_disconnect())
    assert 'event: queued' in raw_disconnected_stream
    assert ': keepalive' in raw_disconnected_stream

    with connect() as db:
        active_leases = db.execute('SELECT COUNT(*) FROM workspace_request_leases').fetchone()[0]
        assert active_leases == 0
