import asyncio
import hmac
import json
import os
import time
from contextlib import asynccontextmanager
from typing import Literal, Optional

import anyio
from fastapi import Body, FastAPI, Depends, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from . import controls, retrieval
from .boundary import WorkspaceBoundary
from .events import TERMINAL_EVENT_TYPES, emit_event, fetch_events_since, format_sse_frame
from .export import export_filename, render_json_report, render_markdown_report, render_pdf_report
from pydantic import BaseModel, Field, field_validator

from .runtime import validate_storage
from .extraction import extract, metadata
from .ingestion import fetch_article
from .memory import LexicalMemory, index_investigation, provider as memory_provider, related, validate_provider
from .ranking import probe_features
from .review import effective_stance, review
from .snapshots import SnapshotPathError, read_snapshot_text
from .stance import classifier as stance_classifier, validate_classifier
from .store import connect, migrate, now, uid, rows, audit
from .video_transcribe import extract_transcript_assertions, inspect_uploaded_image, transcribe_uploaded_media

SSE_POLL_INTERVAL_SECONDS = 0.35
SSE_HEARTBEAT_SECONDS = 12.0
SSE_MAX_DURATION_SECONDS = 300.0


@asynccontextmanager
async def lifespan(app):
    validate_storage()
    controls.validate_boundary()
    validate_provider()
    validate_classifier()
    migrate()
    controls.initialize()
    yield


app = FastAPI(title='DeepVerify Investigation API', lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=[os.getenv('FRONTEND_URL', 'http://localhost:3000')],
                   allow_methods=['GET', 'POST', 'PUT'],
                   allow_headers=['Content-Type', 'Authorization', 'Last-Event-ID', 'Cache-Control'],
                   expose_headers=['Content-Disposition'])
app.add_middleware(WorkspaceBoundary)


@app.exception_handler(controls.LimitExceeded)
async def limit_error(request, exc):
    return JSONResponse({'detail': str(exc)}, status_code=exc.status, headers={'Retry-After': '60'})


def admin(authorization: str = Header(default='')):
    expected = os.getenv('INVESTIGATION_ADMIN_TOKEN', '')
    if len(expected) < 24 or not controls.token_equal(authorization, 'Bearer ' + expected):
        raise HTTPException(403, 'Administrator token required (configured token must be at least 24 characters).')
    return 'token-administrator'


ProviderChoice = Literal['duckduckgo', 'serpapi', 'offline']
LiveProviderChoice = Literal['duckduckgo', 'serpapi']


class RunOptions(BaseModel):
    provider: Optional[LiveProviderChoice] = None


class Submission(BaseModel):
    text: str = Field(min_length=5, max_length=12000)
    input_type: Literal['text', 'url'] = 'text'
    provider: Optional[ProviderChoice] = None

    @field_validator('text')
    @classmethod
    def meaningful(cls, value):
        if len(value.strip()) < 5:
            raise ValueError('Enter a claim or public article URL.')
        return value.strip()


class Edits(BaseModel):
    assertions: list[str] = Field(min_length=1, max_length=20)

    @field_validator('assertions')
    @classmethod
    def valid(cls, values):
        values = list(dict.fromkeys(x.strip() for x in values))
        if any(len(x) < 5 or len(x) > 1500 for x in values):
            raise ValueError('Each assertion must contain 5–1,500 characters.')
        return values


class Feedback(BaseModel):
    reviewer: str = Field(min_length=8, max_length=100, pattern=r'^[A-Za-z0-9._:-]+$')
    dimension: Literal['relevance', 'stance']
    label: str


class Review(BaseModel):
    decision: Literal['approved', 'rejected']
    reason: str = Field(min_length=5, max_length=1000)


def require(db, claim_id):
    item = db.execute('SELECT * FROM investigations WHERE claim_id=?', (claim_id,)).fetchone()
    if not item:
        raise HTTPException(404, 'Investigation not found')
    return item


def add_assertions(db, claim_id, texts):
    for text in texts:
        assertion_id, m = uid(), metadata(text)
        db.execute('INSERT INTO assertions VALUES (?,?,?,?,?,?)', (assertion_id, claim_id, text, json.dumps(m['entities']), 1.0, now()))
        db.execute('INSERT INTO assertion_details(assertion_id, dates, locations) VALUES (?,?,?)', (assertion_id, json.dumps(m['dates']), json.dumps(m['locations'])))


@app.post('/api/investigations', status_code=201)
def create(body: Submission):
    limits = controls.admit_submission()
    if len(body.text) > limits['claim_chars']:
        raise HTTPException(422, 'Input exceeds the configured claim character limit.')
    if body.input_type == 'url':
        controls.reserve_external('source')
    try:
        text = fetch_article(body.text) if body.input_type == 'url' else body.text
        assertions = extract(text)
        if len(text) > limits['claim_chars'] or len(assertions) > limits['assertions'] or any(len(x) > limits['assertion_chars'] for x in assertions):
            raise ValueError('Extracted assertions exceed the configured workspace input limits.')
    except (ValueError, OSError) as exc:
        raise HTTPException(422, str(exc)) from exc
    selected_provider = body.provider or retrieval.default_provider()
    embedder = memory_provider()
    claim_id = uid()
    with connect() as db:
        db.execute('INSERT INTO claims VALUES (?,?,?,?,?,?,?)', (claim_id, body.text, body.input_type.upper(), text, 'EXTRACTED', now(), now()))
        db.execute('INSERT INTO investigations VALUES (?,?,?,?,?,?,?)', (claim_id, 'draft', selected_provider, None, embedder.version, text, now()))
        add_assertions(db, claim_id, assertions)
        index_investigation(db, claim_id, embedder)
        audit(db, claim_id, 'extraction', 'Rule-based assertion candidates. Entities/dates/locations are heuristic; edit and split compound claims before retrieval.')
    return detail(claim_id)


def _build_transcript_meta(source: dict) -> dict:
    return {
        'task': source.get('task') or 'transcribe',
        'language': source.get('language'),
        'language_probability': source.get('language_probability'),
        'avg_logprob': source.get('avg_logprob'),
        'no_speech_prob': source.get('no_speech_prob'),
        'low_confidence': bool(source.get('low_confidence', False)),
        'quality_note': source.get('quality_note'),
    }


@app.post('/api/investigations/video', status_code=201)
async def create_from_video(
    file: UploadFile = File(...),
    provider: Optional[ProviderChoice] = Form(default=None),
    language: Optional[str] = Form(default=None),
    task: Optional[str] = Form(default=None),
):
    selected_provider = provider or retrieval.default_provider()
    limits = await anyio.to_thread.run_sync(controls.admit_submission)
    embedder = await anyio.to_thread.run_sync(memory_provider)
    transcription = await transcribe_uploaded_media(
        file,
        max_claim_chars=limits['claim_chars'],
        language=language,
        task=task,
    )
    text = transcription['text']
    try:
        assertions = extract_transcript_assertions(
            text,
            segments=transcription.get('segments'),
            max_assertions=limits['assertions'],
            max_assertion_chars=limits['assertion_chars'],
        )
        if len(text) > limits['claim_chars'] or len(assertions) > limits['assertions'] or any(
            len(x) > limits['assertion_chars'] for x in assertions
        ):
            raise ValueError('Extracted assertions exceed the configured workspace input limits.')
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    def _persist_video_investigation():
        claim_id = uid()
        forensics = transcription.get('forensics')
        with connect() as db:
            db.execute(
                'INSERT INTO claims VALUES (?,?,?,?,?,?,?)',
                (claim_id, transcription['filename'], 'VIDEO', text, 'EXTRACTED', now(), now()),
            )
            db.execute(
                'INSERT INTO investigations VALUES (?,?,?,?,?,?,?)',
                (claim_id, 'draft', selected_provider, None, embedder.version, text, now()),
            )
            if isinstance(forensics, dict):
                db.execute(
                    'INSERT OR REPLACE INTO media_forensics VALUES (?,?,?,?)',
                    (claim_id, forensics.get('overall_risk', 'inconclusive'), json.dumps(forensics, sort_keys=True), now()),
                )
            transcript_meta = _build_transcript_meta(transcription)
            db.execute(
                'INSERT OR REPLACE INTO media_transcripts(claim_id, duration_seconds, segments_json, created_at, metadata_json) VALUES (?,?,?,?,?)',
                (
                    claim_id,
                    float(transcription.get('duration_seconds') or 0.0),
                    json.dumps(transcription.get('segments') or []),
                    now(),
                    json.dumps(transcript_meta, sort_keys=True),
                ),
            )
            add_assertions(db, claim_id, assertions)
            index_investigation(db, claim_id, embedder)
            audit(
                db,
                claim_id,
                'video transcription',
                f"Local audio transcription ({transcription['filename']}, "
                f"task={transcript_meta['task']}, lang={transcript_meta['language'] or 'auto'}, "
                f"{transcription['duration_seconds']:.1f}s, {len(transcription['segments'])} segment(s)).",
            )
            if isinstance(forensics, dict):
                audit(
                    db,
                    claim_id,
                    'media forensics',
                    f"Local media forensics completed (risk={forensics.get('overall_risk', 'inconclusive')}, "
                    f"sampled_frames={forensics.get('metadata', {}).get('sampled_frames', 0)}).",
                )
            audit(
                db,
                claim_id,
                'extraction',
                'Rule-based assertion candidates from local media transcript. Edit and split compound claims before retrieval.',
            )
        return detail(claim_id)

    return await anyio.to_thread.run_sync(_persist_video_investigation)


@app.post('/api/investigations/image', status_code=201)
async def create_from_image(
    file: UploadFile = File(...),
    claim_text: Optional[str] = Form(default=None),
    provider: Optional[ProviderChoice] = Form(default=None),
):
    selected_provider = provider or retrieval.default_provider()
    limits = await anyio.to_thread.run_sync(controls.admit_submission)
    embedder = await anyio.to_thread.run_sync(memory_provider)
    cleaned_claim = (claim_text or '').strip()

    assertions: list[str] = []
    if cleaned_claim:
        if len(cleaned_claim) < 5:
            raise HTTPException(422, 'Accompanying claim must contain at least 5 characters, or leave it blank for forensics-only inspection.')
        if len(cleaned_claim) > limits['claim_chars']:
            raise HTTPException(422, 'Input exceeds the configured claim character limit.')
        try:
            assertions = extract(cleaned_claim)
            if len(assertions) > limits['assertions'] or any(len(x) > limits['assertion_chars'] for x in assertions):
                raise ValueError('Extracted assertions exceed the configured workspace input limits.')
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    inspection = await inspect_uploaded_image(file)

    def _persist_image_investigation():
        claim_id = uid()
        display_name = inspection['filename']
        forensics = inspection['forensics']
        has_claim = bool(cleaned_claim)
        stage = 'draft' if has_claim else 'complete'
        claim_status = 'EXTRACTED' if has_claim else 'COMPLETED'
        memory_text = cleaned_claim if has_claim else f'Image forensics: {display_name}'

        with connect() as db:
            db.execute(
                'INSERT INTO claims VALUES (?,?,?,?,?,?,?)',
                (claim_id, display_name, 'IMAGE', cleaned_claim, claim_status, now(), now()),
            )
            db.execute(
                'INSERT INTO investigations VALUES (?,?,?,?,?,?,?)',
                (claim_id, stage, selected_provider, None, embedder.version, memory_text, now()),
            )
            db.execute(
                'INSERT OR REPLACE INTO media_forensics VALUES (?,?,?,?)',
                (claim_id, forensics.get('overall_risk', 'inconclusive'), json.dumps(forensics, sort_keys=True), now()),
            )
            if assertions:
                add_assertions(db, claim_id, assertions)
            index_investigation(db, claim_id, embedder)
            meta = forensics.get('metadata') or {}
            audit(
                db,
                claim_id,
                'image forensics',
                f"Local image forensics completed ({display_name}, "
                f"{meta.get('width', '?')}x{meta.get('height', '?')} {str(meta.get('format') or '').upper()}, "
                f"risk={forensics.get('overall_risk', 'inconclusive')}).",
            )
            if assertions:
                audit(
                    db,
                    claim_id,
                    'extraction',
                    f'{len(assertions)} editable assertion candidate(s) extracted from accompanying image claim.',
                )
        return detail(claim_id)

    return await anyio.to_thread.run_sync(_persist_image_investigation)


@app.get('/api/investigations')
def history():
    with connect() as db:
        return rows(db, 'SELECT i.*, c.raw_input FROM investigations i JOIN claims c ON c.id=i.claim_id ORDER BY i.created_at DESC LIMIT 100')


@app.get('/api/investigations/{claim_id}')
def detail(claim_id: str):
    with connect() as db:
        item = dict(require(db, claim_id))
        claim_row = db.execute('SELECT input_type, normalized_text, raw_input FROM claims WHERE id=?', (claim_id,)).fetchone()
        if claim_row:
            item['input_type'] = claim_row['input_type']
            item['raw_input'] = claim_row['raw_input']
            if claim_row['input_type'] == 'URL':
                item['source_url'] = claim_row['raw_input']
            elif claim_row['input_type'] == 'VIDEO':
                item['media_filename'] = claim_row['raw_input']
                item['transcript'] = claim_row['normalized_text'] or item['memory_text']
            elif claim_row['input_type'] == 'IMAGE':
                item['media_filename'] = claim_row['raw_input']
                item['claim_text'] = claim_row['normalized_text'] or None
        transcript_row = db.execute(
            'SELECT duration_seconds, segments_json, metadata_json FROM media_transcripts WHERE claim_id=?',
            (claim_id,),
        ).fetchone()
        if transcript_row:
            item['duration_seconds'] = transcript_row['duration_seconds']
            item['segments'] = json.loads(transcript_row['segments_json'])
            raw_tmeta = transcript_row['metadata_json']
            if raw_tmeta:
                try:
                    tmeta = json.loads(raw_tmeta)
                    if isinstance(tmeta, dict):
                        normalized_meta = _build_transcript_meta(tmeta)
                        item['transcript_quality'] = normalized_meta
                        for key, val in normalized_meta.items():
                            item[key] = val
                except ValueError:
                    pass
        forensics_row = db.execute('SELECT report_json FROM media_forensics WHERE claim_id=?', (claim_id,)).fetchone()
        if forensics_row:
            item['forensics'] = json.loads(forensics_row['report_json'])
        item['assertions'] = rows(db, 'SELECT a.*, d.* FROM assertions a JOIN assertion_details d ON a.id=d.assertion_id WHERE claim_id=? ORDER BY a.rowid', (claim_id,))
        for assertion in item['assertions']:
            assertion['evidence'] = rows(db, 'SELECT e.*, d.* FROM evidence_items e JOIN evidence_details d ON e.id=d.evidence_id WHERE assertion_id=? ORDER BY d.relevance DESC, e.id', (assertion['id'],))
            for evidence in assertion['evidence']:
                evidence['effective_stance'] = effective_stance(db, evidence['id'], evidence['predicted_stance'])
                evidence['feedback'] = rows(db, 'SELECT id, dimension, label, approval, created_at FROM feedback WHERE evidence_id=?', (evidence['id'],))
                source = db.execute('''SELECT p.*, s.source_url, s.final_url, s.retrieved_at AS source_retrieved_at,
                    s.method AS extraction_method, s.status AS extraction_status, s.publication_date AS source_publication_date,
                    s.date_method, s.content_hash, s.body_hash, s.error AS extraction_error
                    FROM source_passages p JOIN source_documents s ON s.id=p.source_id WHERE p.evidence_id=?''', (evidence['id'],)).fetchone()
                evidence['source'] = dict(source) if source else None
                snap = db.execute(
                    'SELECT status, sha256, captured_at, byte_size, truncated, error_note FROM evidence_snapshots WHERE evidence_id=?',
                    (evidence['id'],),
                ).fetchone()
                if snap and snap['status'] == 'archived' and snap['sha256']:
                    evidence['snapshot_status'] = 'archived'
                    evidence['snapshot_sha256'] = snap['sha256']
                    evidence['snapshot_captured_at'] = snap['captured_at']
                    evidence['snapshot_byte_size'] = int(snap['byte_size'] or 0)
                    evidence['snapshot_truncated'] = bool(snap['truncated'])
                    evidence['snapshot_error'] = None
                else:
                    evidence['snapshot_status'] = 'unavailable'
                    evidence['snapshot_sha256'] = None
                    evidence['snapshot_captured_at'] = snap['captured_at'] if snap else None
                    evidence['snapshot_byte_size'] = None
                    evidence['snapshot_truncated'] = False
                    evidence['snapshot_error'] = snap['error_note'] if snap else None
        item['searches'] = rows(db, 'SELECT * FROM searches WHERE claim_id=? ORDER BY rowid', (claim_id,))
        item['result_failures'] = rows(db, 'SELECT f.* FROM search_result_failures f JOIN searches s ON s.id=f.search_id WHERE s.claim_id=? ORDER BY f.rowid', (claim_id,))
        item['audit'] = rows(db, 'SELECT * FROM audit_log_entries WHERE claim_id=? ORDER BY rowid', (claim_id,))
        item['related'] = related(db, claim_id)
        item['job'] = dict(r) if (r := db.execute('SELECT state, lease_until, attempts FROM investigation_jobs WHERE claim_id=?', (claim_id,)).fetchone()) else None
        return item


@app.get('/api/investigations/{claim_id}/export')
def export_investigation(
    claim_id: str,
    format: Literal['markdown', 'json', 'pdf'] = Query(default='markdown'),
):
    from .ranking import score
    hydrated = detail(claim_id)
    embedder = memory_provider()
    stance_model = stance_classifier()
    with connect() as db:
        active_row = db.execute('SELECT model_id FROM active_ranker WHERE singleton=1').fetchone()
        active_id = active_row['model_id'] if active_row else 'baseline-v1'
    effective_ranker = score(probe_features(active_id), active_id)[1]
    model_kwargs = {
        'embedding_model': hydrated.get('memory_version') or embedder.version,
        'stance_model': stance_model.version,
        'ranker_model': effective_ranker,
    }
    if format == 'json':
        content = render_json_report(hydrated, **model_kwargs)
        media_type = 'application/json'
    elif format == 'pdf':
        content = render_pdf_report(hydrated, **model_kwargs)
        media_type = 'application/pdf'
    else:
        content = render_markdown_report(hydrated, **model_kwargs)
        media_type = 'text/markdown; charset=utf-8'
    filename = export_filename(claim_id, format)
    return Response(
        content=content,
        media_type=media_type,
        headers={'Content-Disposition': f'attachment; filename="{filename}"'},
    )


@app.put('/api/investigations/{claim_id}/assertions')
def edit(claim_id: str, body: Edits):
    embedder = memory_provider()
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        limits = controls.policy(db)
        if len(body.assertions) > limits['assertions'] or any(len(x) > limits['assertion_chars'] for x in body.assertions):
            raise HTTPException(422, 'Assertions exceed the configured workspace input limits.')
        inv = require(db, claim_id)
        has_searches = bool(db.execute('SELECT 1 FROM searches WHERE claim_id=?', (claim_id,)).fetchone())
        has_assertions = bool(db.execute('SELECT 1 FROM assertions WHERE claim_id=?', (claim_id,)).fetchone())
        can_attach_initial_assertions = inv['stage'] == 'complete' and not has_searches and not has_assertions
        if inv['stage'] != 'draft' and not can_attach_initial_assertions:
            raise HTTPException(409, 'Assertions are locked after retrieval starts. Create a new investigation to revise them.')
        db.execute('DELETE FROM assertion_details WHERE assertion_id IN (SELECT id FROM assertions WHERE claim_id=?)', (claim_id,))
        db.execute('DELETE FROM assertions WHERE claim_id=?', (claim_id,))
        add_assertions(db, claim_id, body.assertions)
        db.execute(
            "UPDATE investigations SET stage='draft', memory_version=?, memory_text=? WHERE claim_id=?",
            (embedder.version, ' '.join(body.assertions), claim_id),
        )
        index_investigation(db, claim_id, embedder)
        audit(db, claim_id, 'assertions edited', f'{len(body.assertions)} editable assertion candidates saved.')
    return detail(claim_id)


@app.post('/api/investigations/{claim_id}/run')
def run(claim_id: str, body: Optional[RunOptions] = Body(default=None)):
    override_provider = body.provider if body is not None else None
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        inv = require(db, claim_id)
        if inv['stage'] not in ('draft', 'partial'):
            raise HTTPException(409, 'Already queued or completed. Create a new investigation to refresh completed research.')
        if override_provider and inv['provider'] == 'offline':
            raise HTTPException(409, 'Offline fixture investigations cannot be switched to a live search provider.')
        effective_provider = override_provider or inv['provider']
        controls.queue_capacity(db)
        if effective_provider != 'offline':
            controls.check_external(db, 'search', controls.provider_search_cost(db, effective_provider, claim_id))
        if override_provider and override_provider != inv['provider']:
            db.execute('UPDATE investigations SET provider=?, error=NULL WHERE claim_id=?', (effective_provider, claim_id))
            db.execute('UPDATE memory_embeddings SET provider=? WHERE claim_id=?', (effective_provider, claim_id))
            audit(
                db,
                claim_id,
                'provider updated',
                f"Search provider switched from {inv['provider']} to {effective_provider}; historical search audit preserved.",
            )
        db.execute("INSERT INTO investigation_jobs(claim_id,state) VALUES (?,'queued') ON CONFLICT(claim_id) DO UPDATE SET state='queued', owner=NULL, lease_until=0", (claim_id,))
        db.execute("UPDATE investigations SET stage='queued', error=NULL WHERE claim_id=?", (claim_id,))
        audit(db, claim_id, 'queued', f'Waiting for the separate investigation worker ({effective_provider}).')
        emit_event(
            db,
            claim_id,
            'queued',
            'queued',
            {
                'phase': 'queued',
                'provider': effective_provider,
                'message': f'Queued for live web retrieval ({effective_provider}).',
            },
        )
    return detail(claim_id)


@app.get('/api/investigations/{claim_id}/evidence/{evidence_id}/snapshot')
def evidence_snapshot(claim_id: str, evidence_id: str):
    with connect() as db:
        require(db, claim_id)
        snap = db.execute(
            '''SELECT s.*
               FROM evidence_snapshots s
               JOIN evidence_items e ON e.id = s.evidence_id
               JOIN assertions a ON a.id = e.assertion_id
               WHERE a.claim_id = ? AND s.evidence_id = ?''',
            (claim_id, evidence_id),
        ).fetchone()
    if not snap or snap['status'] != 'archived' or not snap['storage_relpath'] or not snap['sha256']:
        raise HTTPException(404, 'Archived evidence snapshot not found')
    try:
        archived_text = read_snapshot_text(
            snap['storage_relpath'],
            expected_sha256=snap['sha256'],
        )
    except (SnapshotPathError, OSError):
        raise HTTPException(404, 'Archived evidence snapshot file not found') from None
    if archived_text is None:
        raise HTTPException(404, 'Archived evidence snapshot file not found')
    return {
        'evidence_id': snap['evidence_id'],
        'claim_id': snap['claim_id'],
        'status': 'archived',
        'url': snap['url'],
        'final_url': snap['final_url'],
        'captured_at': snap['captured_at'],
        'http_status': snap['http_status'],
        'content_type': snap['content_type'],
        'byte_size': int(snap['byte_size'] or 0),
        'truncated': bool(snap['truncated']),
        'sha256': snap['sha256'],
        'text': archived_text,
    }


@app.get('/api/investigations/{claim_id}/stream')
async def stream_investigation(
    claim_id: str,
    request: Request,
    after: Optional[int] = Query(default=None, ge=0),
    last_event_id: Optional[str] = Header(default=None, alias='Last-Event-ID'),
):
    header_cursor = 0
    if last_event_id is not None and last_event_id.strip() != '':
        try:
            header_cursor = int(last_event_id.strip())
            if header_cursor < 0:
                raise ValueError
        except ValueError as exc:
            raise HTTPException(422, 'Last-Event-ID must be a non-negative integer.') from exc
    initial_cursor = max(header_cursor, after if after is not None else 0)

    def _verify_exists() -> None:
        with connect() as db:
            require(db, claim_id)

    await anyio.to_thread.run_sync(_verify_exists)

    async def event_generator():
        cursor = initial_cursor
        started_at = time.monotonic()
        last_activity_at = started_at
        try:
            while True:
                if await request.is_disconnected():
                    return
                stage, batch, max_event_id = await anyio.to_thread.run_sync(
                    fetch_events_since,
                    claim_id,
                    cursor,
                )
                if stage is None:
                    return
                saw_terminal = False
                for ev in batch:
                    cursor = ev['id']
                    frame_payload = {
                        'id': ev['id'],
                        'claim_id': ev['claim_id'],
                        'event_type': ev['event_type'],
                        'stage': ev['stage'],
                        'created_at': ev['created_at'],
                        'payload': ev['payload'],
                    }
                    yield format_sse_frame(ev['id'], ev['event_type'], frame_payload)
                    last_activity_at = time.monotonic()
                    if ev['event_type'] in TERMINAL_EVENT_TYPES:
                        saw_terminal = True
                if saw_terminal:
                    return
                if not batch and stage in TERMINAL_EVENT_TYPES:
                    if max_event_id == 0 and cursor == 0:
                        synthetic = {
                            'id': 0,
                            'claim_id': claim_id,
                            'event_type': stage,
                            'stage': stage,
                            'created_at': now(),
                            'payload': {'phase': stage},
                        }
                        yield format_sse_frame(0, stage, synthetic)
                    return
                now_mono = time.monotonic()
                if now_mono - started_at >= SSE_MAX_DURATION_SECONDS:
                    yield 'retry: 1000\n: reconnect-max-lifetime\n\n'
                    return
                if now_mono - last_activity_at >= SSE_HEARTBEAT_SECONDS:
                    yield ': keepalive\n\n'
                    last_activity_at = now_mono
                await asyncio.sleep(SSE_POLL_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            return

    return StreamingResponse(
        event_generator(),
        media_type='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'Connection': 'keep-alive',
            'X-Accel-Buffering': 'no',
        },
    )


@app.post('/api/evidence/{evidence_id}/feedback')
def feedback(evidence_id: str, body: Feedback):
    labels = {'relevance': ['relevant', 'irrelevant'], 'stance': ['supporting', 'contradicting', 'unrelated', 'needing review']}
    if body.label not in labels[body.dimension]:
        raise HTTPException(422, 'Invalid label for this feedback dimension')
    with connect() as db:
        if not db.execute('SELECT 1 FROM evidence_details WHERE evidence_id=?', (evidence_id,)).fetchone():
            raise HTTPException(404, 'Evidence not found')
        db.execute('INSERT OR IGNORE INTO feedback VALUES (?,?,?,?,?,?,?)', (uid(), evidence_id, body.reviewer, body.dimension, body.label, now(), 'pending'))
        return dict(db.execute('SELECT * FROM feedback WHERE evidence_id=? AND reviewer=? AND dimension=? AND label=?', (evidence_id, body.reviewer, body.dimension, body.label)).fetchone())


@app.get('/api/admin/feedback', dependencies=[Depends(admin)])
def pending():
    with connect() as db:
        return {'feedback': rows(db, '''SELECT f.*, a.assertion_text, e.content_snippet, e.source_url, d.predicted_stance, d.fixture,
                     d.passage_kind, d.classification_method, d.explanation AS stance_explanation,
                     p.context, s.status AS extraction_status, s.error AS extraction_error
                     FROM feedback f JOIN evidence_items e ON e.id=f.evidence_id JOIN assertions a ON a.id=e.assertion_id
                     JOIN evidence_details d ON d.evidence_id=e.id
                     LEFT JOIN source_passages p ON p.evidence_id=e.id LEFT JOIN source_documents s ON s.id=p.source_id
                     ORDER BY f.created_at DESC'''),
                'review_history': rows(db, 'SELECT * FROM feedback_reviews ORDER BY created_at DESC')}


@app.post('/api/admin/feedback/{feedback_id}/review')
def approve(feedback_id: str, body: Review, administrator=Depends(admin)):
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            review(db, feedback_id, body.decision, body.reason, administrator)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
    return {'status': body.decision}


@app.get('/api/learning')
def learning():
    from .training import eligible_data
    from .ranking import score
    embedder = memory_provider()
    stance_model = stance_classifier()
    with connect() as db:
        active = db.execute('SELECT model_id FROM active_ranker WHERE singleton=1').fetchone()['model_id']
        effective = score(probe_features(active), active)[1]
        count = len(eligible_data(db))
        return {'active_ranker': active, 'effective_ranker': effective, 'approved_live_examples': count,
                'status': 'collecting reviewed feedback' if effective.startswith('baseline-v1') else 'reviewed candidate active',
                'memory': embedder.version, 'stance': stance_model.version,
                'default_provider': retrieval.default_provider(),
                'training': 'Batch only; searches update memory, not model weights.'}


@app.get('/api/admin/evaluations', dependencies=[Depends(admin)])
def evaluations():
    with connect() as db:
        return {'datasets': rows(db, 'SELECT * FROM evaluation_datasets ORDER BY created_at DESC'),
                'reports': [json.loads(r['report_json']) for r in rows(db, 'SELECT report_json FROM evaluation_reports ORDER BY created_at DESC LIMIT 50')],
                'promotion_decisions': rows(db, 'SELECT * FROM model_decisions ORDER BY created_at DESC LIMIT 50'),
                'legacy_ranking_reports': [json.loads(r['report_json']) for r in rows(db, 'SELECT report_json FROM model_evaluations ORDER BY created_at DESC LIMIT 20')]}


@app.get('/api/sources/{source_id}')
def source_document(source_id: str):
    with connect() as db:
        source = db.execute('SELECT * FROM source_documents WHERE id=?', (source_id,)).fetchone()
        if not source:
            raise HTTPException(404, 'Source document not found')
        return dict(source)
