"""Content-addressed SHA-256 text snapshots for fetched public evidence sources."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Optional

from .ranking import artifact_dir
from .store import now

SNAPSHOT_MAX_BYTES = 512 * 1024  # 512 KiB strict per-snapshot byte cap
_RELPATH_PATTERN = re.compile(r'^snapshots/([0-9a-f]{64})\.txt$')


class SnapshotPathError(ValueError):
    """Raised when a snapshot relative path violates artifact directory containment."""


def snapshots_root() -> Path:
    return (artifact_dir() / 'snapshots').resolve()


def _normalize_content_type(raw: Optional[str]) -> Optional[str]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    cleaned = raw.split(';', 1)[0].strip().lower()
    return cleaned[:120] if cleaned else None


def resolve_snapshot_path(storage_relpath: str) -> Path:
    """Resolve a snapshot path strictly inside <INVESTIGATION_ARTIFACTS>/snapshots."""
    if not isinstance(storage_relpath, str) or not storage_relpath.strip():
        raise SnapshotPathError('Snapshot path is empty.')
    if '\\' in storage_relpath or '\x00' in storage_relpath:
        raise SnapshotPathError('Snapshot path contains forbidden characters.')
    rel = Path(storage_relpath)
    if rel.is_absolute() or '..' in rel.parts:
        raise SnapshotPathError('Snapshot path traversal is not permitted.')
    if not _RELPATH_PATTERN.fullmatch(storage_relpath):
        raise SnapshotPathError('Snapshot path must reference a SHA-256 content-addressed .txt artifact.')
    base = artifact_dir().resolve()
    expected_dir = (base / 'snapshots').resolve()
    candidate = (base / rel).resolve()
    try:
        candidate.relative_to(expected_dir)
    except ValueError as exc:
        raise SnapshotPathError('Resolved snapshot path escapes the snapshots directory.') from exc
    if candidate.parent != expected_dir:
        raise SnapshotPathError('Snapshot path must reside directly inside snapshots/.')
    return candidate


def _truncate_utf8_bytes(text: str, max_bytes: int) -> tuple[bytes, bool]:
    limit = max(1, int(max_bytes))
    encoded = text.encode('utf-8', errors='replace')
    if len(encoded) <= limit:
        return encoded, False
    # Decode with ignore at the boundary so multi-byte codepoints are never split mid-sequence
    clipped_str = encoded[:limit].decode('utf-8', errors='ignore')
    return clipped_str.encode('utf-8'), True


def archive_text_snapshot(
    *,
    evidence_id: str,
    claim_id: str,
    url: str,
    final_url: Optional[str] = None,
    text: Optional[str] = None,
    http_status: Optional[int] = None,
    content_type: Optional[str] = None,
    unavailable_reason: Optional[str] = None,
    max_bytes: int = SNAPSHOT_MAX_BYTES,
) -> dict[str, Any]:
    """Write an immutable content-addressed UTF-8 text snapshot and verify SHA-256 on disk."""
    captured = now()
    resolved_final_url = (final_url or url or '').strip()
    norm_ct = _normalize_content_type(content_type)
    status_code = int(http_status) if isinstance(http_status, int) else None

    cleaned = text.strip() if isinstance(text, str) else ''
    if not cleaned:
        note = (unavailable_reason or 'Full article body was not fetched; search snippet retained.').strip()
        return {
            'evidence_id': evidence_id,
            'claim_id': claim_id,
            'url': url,
            'final_url': resolved_final_url,
            'captured_at': captured,
            'http_status': status_code,
            'content_type': norm_ct,
            'byte_size': 0,
            'truncated': 0,
            'sha256': None,
            'storage_relpath': None,
            'status': 'unavailable',
            'error_note': note[:500],
        }

    try:
        payload_bytes, truncated = _truncate_utf8_bytes(cleaned, max_bytes)
        if not payload_bytes:
            raise ValueError('Snapshot payload empty after UTF-8 normalization.')
        digest = hashlib.sha256(payload_bytes).hexdigest()
        relpath = f'snapshots/{digest}.txt'
        root = snapshots_root()
        root.mkdir(parents=True, exist_ok=True)
        target = resolve_snapshot_path(relpath)

        need_write = True
        if target.is_file():
            existing = target.read_bytes()
            if hashlib.sha256(existing).hexdigest() == digest:
                need_write = False

        if need_write:
            fd, tmp_name = tempfile.mkstemp(prefix='.snap-', suffix='.tmp', dir=str(root))
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, 'wb') as handle:
                    handle.write(payload_bytes)
                    handle.flush()
                os.replace(tmp_path, target)
            except BaseException:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise

        # Verify SHA-256 directly from disk after write
        verified_bytes = target.read_bytes()
        if hashlib.sha256(verified_bytes).hexdigest() != digest:
            raise OSError('Post-write SHA-256 verification failed.')

        return {
            'evidence_id': evidence_id,
            'claim_id': claim_id,
            'url': url,
            'final_url': resolved_final_url,
            'captured_at': captured,
            'http_status': status_code if status_code is not None else 200,
            'content_type': norm_ct or 'text/plain',
            'byte_size': len(verified_bytes),
            'truncated': int(truncated),
            'sha256': digest,
            'storage_relpath': relpath,
            'status': 'archived',
            'error_note': None,
        }
    except (OSError, UnicodeError, ValueError, SnapshotPathError) as exc:
        return {
            'evidence_id': evidence_id,
            'claim_id': claim_id,
            'url': url,
            'final_url': resolved_final_url,
            'captured_at': captured,
            'http_status': status_code,
            'content_type': norm_ct,
            'byte_size': 0,
            'truncated': 0,
            'sha256': None,
            'storage_relpath': None,
            'status': 'unavailable',
            'error_note': f'Snapshot archive write failed ({type(exc).__name__}); evidence passage retained.'[:500],
        }


def archive_enriched_source(
    *,
    evidence_id: str,
    claim_id: str,
    canonical_url: str,
    enriched: dict[str, Any],
    max_bytes: int = SNAPSHOT_MAX_BYTES,
) -> dict[str, Any]:
    """Build and write a snapshot directly from an enriched source record without network I/O."""
    source = enriched.get('source') or {}
    final_url = source.get('final_url') or enriched.get('url') or canonical_url
    snapshot_text = enriched.get('snapshot_text')
    if not snapshot_text and source.get('status') == 'extracted':
        snapshot_text = source.get('main_text')
    return archive_text_snapshot(
        evidence_id=evidence_id,
        claim_id=claim_id,
        url=canonical_url,
        final_url=final_url,
        text=snapshot_text,
        http_status=enriched.get('http_status'),
        content_type=enriched.get('content_type'),
        unavailable_reason=source.get('error'),
        max_bytes=max_bytes,
    )


def persist_snapshot(db: Any, record: dict[str, Any]) -> None:
    db.execute(
        '''INSERT OR REPLACE INTO evidence_snapshots(
             evidence_id, claim_id, url, final_url, captured_at,
             http_status, content_type, byte_size, truncated,
             sha256, storage_relpath, status, error_note
           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (
            record['evidence_id'],
            record['claim_id'],
            record['url'],
            record['final_url'],
            record['captured_at'],
            record['http_status'],
            record['content_type'],
            int(record['byte_size']),
            int(bool(record['truncated'])),
            record['sha256'],
            record['storage_relpath'],
            record['status'],
            record['error_note'],
        ),
    )


def read_snapshot_text(
    storage_relpath: str,
    *,
    expected_sha256: Optional[str] = None,
    max_bytes: int = SNAPSHOT_MAX_BYTES,
) -> Optional[str]:
    """Read and integrity-check an archived text snapshot strictly within snapshots/."""
    target = resolve_snapshot_path(storage_relpath)
    if not target.is_file() or target.is_symlink():
        return None
    read_cap = max(1024, int(max_bytes) * 2)
    with target.open('rb') as handle:
        raw = handle.read(read_cap + 1)
    if len(raw) > read_cap:
        return None
    if expected_sha256 and hashlib.sha256(raw).hexdigest() != expected_sha256:
        return None
    return raw.decode('utf-8', errors='replace')
