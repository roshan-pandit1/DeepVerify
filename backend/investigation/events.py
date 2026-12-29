"""Structured worker progress events and SSE frame formatting."""
from __future__ import annotations

import json
from typing import Any, Optional

from .store import connect, now

TERMINAL_EVENT_TYPES = frozenset({'complete', 'partial', 'failed'})
MAX_EVENTS_PER_CLAIM = 400
MAX_TOTAL_EVENTS = 8000


def emit_event(
    db: Any,
    claim_id: str,
    event_type: str,
    stage: str,
    payload: Optional[dict[str, Any]] = None,
) -> int:
    """Insert an ordered progress event inside an active SQLite transaction and prune old history."""
    serialized = json.dumps(payload or {}, sort_keys=True)
    cur = db.execute(
        'INSERT INTO investigation_events(claim_id, event_type, stage, payload_json, created_at) VALUES (?,?,?,?,?)',
        (claim_id, event_type, stage, serialized, now()),
    )
    event_id = int(cur.lastrowid)

    # Bound per-claim event rows if a claim is retried many times
    if event_id % 50 == 0 or event_type in TERMINAL_EVENT_TYPES:
        db.execute(
            '''DELETE FROM investigation_events
               WHERE claim_id = ?
                 AND id NOT IN (
                   SELECT id FROM investigation_events
                   WHERE claim_id = ?
                   ORDER BY id DESC
                   LIMIT ?
                 )''',
            (claim_id, claim_id, MAX_EVENTS_PER_CLAIM),
        )

    # Bound total historical event rows on heavily reused local databases
    if event_type in TERMINAL_EVENT_TYPES and event_id > MAX_TOTAL_EVENTS:
        cutoff_id = event_id - MAX_TOTAL_EVENTS
        db.execute(
            'DELETE FROM investigation_events WHERE id <= ? AND claim_id != ?',
            (cutoff_id, claim_id),
        )

    return event_id


def record_event(
    claim_id: str,
    event_type: str,
    stage: str,
    payload: Optional[dict[str, Any]] = None,
    *,
    owner: Optional[str] = None,
) -> Optional[int]:
    """Emit a single event in its own short transaction without holding locks across I/O."""
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if owner is not None:
            still_owned = db.execute(
                "SELECT 1 FROM investigation_jobs WHERE claim_id=? AND owner=? AND state='running'",
                (claim_id, owner),
            ).fetchone()
            if not still_owned:
                return None
        return emit_event(db, claim_id, event_type, stage, payload)


def fetch_events_since(
    claim_id: str,
    after_id: int = 0,
    limit: int = 100,
) -> tuple[Optional[str], list[dict[str, Any]], int]:
    """Read current investigation stage, events strictly after after_id, and max event id."""
    with connect() as db:
        inv = db.execute(
            'SELECT stage FROM investigations WHERE claim_id=?',
            (claim_id,),
        ).fetchone()
        if not inv:
            return None, [], 0
        raw_rows = db.execute(
            '''SELECT id, claim_id, event_type, stage, payload_json, created_at
               FROM investigation_events
               WHERE claim_id = ? AND id > ?
               ORDER BY id ASC
               LIMIT ?''',
            (claim_id, max(0, int(after_id)), max(1, int(limit))),
        ).fetchall()
        max_row = db.execute(
            'SELECT COALESCE(MAX(id), 0) FROM investigation_events WHERE claim_id=?',
            (claim_id,),
        ).fetchone()
        max_id = int(max_row[0]) if max_row else 0

    events: list[dict[str, Any]] = []
    for row in raw_rows:
        try:
            parsed_payload = json.loads(row['payload_json']) if row['payload_json'] else {}
            if not isinstance(parsed_payload, dict):
                parsed_payload = {'value': parsed_payload}
        except ValueError:
            parsed_payload = {}
        events.append({
            'id': int(row['id']),
            'claim_id': row['claim_id'],
            'event_type': row['event_type'],
            'stage': row['stage'],
            'created_at': row['created_at'],
            'payload': parsed_payload,
        })
    return str(inv['stage']), events, max_id


def format_sse_frame(event_id: int, event_type: str, data: dict[str, Any]) -> str:
    safe_type = ''.join(ch for ch in str(event_type) if ch not in ('\r', '\n')) or 'message'
    encoded = json.dumps(data, separators=(',', ':'), sort_keys=True)
    return f'id: {int(event_id)}\nevent: {safe_type}\ndata: {encoded}\n\n'
