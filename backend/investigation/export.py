"""Deterministic investigation report builder and Markdown, JSON, and PDF exporters."""
from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Optional
from urllib.parse import urlsplit

from fpdf import FPDF
from fpdf.enums import Align, WrapMode, XPos, YPos

from .store import now

EXPORT_VERSION = 'deepverify-report-v1'

_UNICODE_PUNCTUATION_MAP = str.maketrans({
    '\u2018': "'",
    '\u2019': "'",
    '\u201a': "'",
    '\u201b': "'",
    '\u201c': '"',
    '\u201d': '"',
    '\u201e': '"',
    '\u201f': '"',
    '\u2013': '-',
    '\u2014': '--',
    '\u2015': '--',
    '\u2212': '-',
    '\u2026': '...',
    '\u2022': '*',
    '\u00b7': '*',
    '\u2192': '->',
    '\u2197': '',
    '\u00a0': ' ',
    '\u200b': '',
    '\ufeff': '',
    '\t': '  ',
})


def _safe_json_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x) for x in parsed if str(x).strip()]
        except ValueError:
            pass
    return []


def _format_mmss(seconds: Any) -> str:
    try:
        whole = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        whole = 0
    mins, secs = divmod(whole, 60)
    return f'{mins:02d}:{secs:02d}'


def format_segment_range(start: Any, end: Any) -> str:
    return f'[{_format_mmss(start)} - {_format_mmss(end)}]'


def _extract_domain(url: Optional[str]) -> str:
    if not isinstance(url, str) or not url.strip():
        return ''
    return (urlsplit(url.strip()).hostname or '').lower()


def _bucket_stance(stance: Optional[str]) -> str:
    normalized = (stance or '').strip().lower()
    if normalized in ('supporting', 'supported'):
        return 'supports'
    if normalized in ('contradicting', 'contradicted'):
        return 'contradicts'
    return 'neutral_or_unverified'


def _derive_overall_assessment(
    stage: str,
    assertions: list[dict[str, Any]],
    *,
    input_type: str = 'TEXT',
    forensics: Optional[dict[str, Any]] = None,
) -> str:
    if not assertions:
        if input_type == 'IMAGE' and isinstance(forensics, dict):
            risk = str(forensics.get('overall_risk') or 'inconclusive').lower()
            return f'forensics inspected ({risk} risk)'
        return 'pending retrieval' if stage in ('draft', 'queued', 'retrieving') else 'insufficient evidence'
    assessments = [(a.get('assessment') or 'insufficient evidence').strip().lower() for a in assertions]
    has_supported = any(a == 'supported' for a in assessments)
    has_contradicted = any(a == 'contradicted' for a in assessments)
    has_mixed = any(a == 'mixed' for a in assessments)
    if all(a == 'supported' for a in assessments):
        return 'supported'
    if all(a == 'contradicted' for a in assessments):
        return 'contradicted'
    if has_mixed or (has_supported and has_contradicted):
        return 'mixed'
    if has_supported:
        return 'partially supported'
    if has_contradicted:
        return 'partially contradicted'
    if stage in ('draft', 'queued', 'retrieving'):
        return 'pending retrieval'
    return 'insufficient evidence'


def build_report_payload(
    investigation: dict[str, Any],
    *,
    embedding_model: Optional[str] = None,
    stance_model: Optional[str] = None,
    ranker_model: Optional[str] = None,
    exported_at: Optional[str] = None,
) -> dict[str, Any]:
    claim_id = str(investigation.get('claim_id') or '')
    input_type = str(investigation.get('input_type') or 'TEXT').upper()
    stage = str(investigation.get('stage') or 'unknown')
    provider = str(investigation.get('provider') or 'unknown')
    created_at = str(investigation.get('created_at') or '')
    raw_input = investigation.get('raw_input')
    media_filename = investigation.get('media_filename') or (
        raw_input if input_type in ('VIDEO', 'IMAGE') else None
    )
    source_url = investigation.get('source_url') or (raw_input if input_type == 'URL' else None)

    raw_assertions = investigation.get('assertions') or []
    detected_stance_methods: list[str] = []
    detected_rankers: list[str] = []

    total_supports = 0
    total_contradicts = 0
    total_neutral = 0

    hydrated_assertions: list[dict[str, Any]] = []
    for idx, assertion in enumerate(raw_assertions, start=1):
        raw_evidence = assertion.get('evidence') or []
        supports = 0
        contradicts = 0
        neutral = 0
        unrelated_count = 0
        review_count = 0
        evidence_list: list[dict[str, Any]] = []

        for ev in raw_evidence:
            stance = str(ev.get('effective_stance') or ev.get('predicted_stance') or 'needing review')
            predicted = str(ev.get('predicted_stance') or stance)
            method = str(ev.get('classification_method') or '')
            ranker = str(ev.get('ranker') or '')
            if method and method not in detected_stance_methods:
                detected_stance_methods.append(method)
            if ranker and ranker not in detected_rankers:
                detected_rankers.append(ranker)

            bucket = _bucket_stance(stance)
            if bucket == 'supports':
                supports += 1
            elif bucket == 'contradicts':
                contradicts += 1
            else:
                neutral += 1
                if stance.strip().lower() == 'unrelated':
                    unrelated_count += 1
                else:
                    review_count += 1

            ev_url = str(ev.get('source_url') or '')
            snap_sha = str(ev.get('snapshot_sha256') or '').strip()
            snap_status = str(ev.get('snapshot_status') or '').strip().lower()
            snapshot_meta: Optional[dict[str, Any]] = None
            if snap_status == 'archived' and snap_sha:
                snapshot_meta = {
                    'status': 'archived',
                    'sha256': snap_sha,
                    'short_sha256': snap_sha[:12],
                    'captured_at': ev.get('snapshot_captured_at'),
                    'byte_size': int(ev['snapshot_byte_size']) if ev.get('snapshot_byte_size') is not None else None,
                    'truncated': bool(ev.get('snapshot_truncated', False)),
                }
            evidence_list.append({
                'id': str(ev.get('id') or ''),
                'title': str(ev.get('source_name') or 'Untitled source'),
                'domain': _extract_domain(ev_url),
                'url': ev_url,
                'stance': stance,
                'stance_bucket': bucket,
                'predicted_stance': predicted,
                'classification_method': method or (stance_model or 'unknown'),
                'explanation': str(ev.get('explanation') or ''),
                'passage_kind': str(ev.get('passage_kind') or 'source excerpt'),
                'publication_date': ev.get('publication_date'),
                'retrieved_at': ev.get('retrieved_at'),
                'snippet': str(ev.get('content_snippet') or ''),
                'snapshot': snapshot_meta,
            })

        total_supports += supports
        total_contradicts += contradicts
        total_neutral += neutral

        hydrated_assertions.append({
            'index': idx,
            'id': str(assertion.get('id') or ''),
            'assertion_text': str(assertion.get('assertion_text') or ''),
            'entities': _safe_json_list(assertion.get('entity_names_json')),
            'dates': _safe_json_list(assertion.get('dates')),
            'locations': _safe_json_list(assertion.get('locations')),
            'assessment': str(assertion.get('assessment') or 'insufficient evidence'),
            'explanation': str(assertion.get('explanation') or ''),
            'stance_breakdown': {
                'supports': supports,
                'contradicts': contradicts,
                'neutral_or_unverified': neutral,
                'unrelated': unrelated_count,
                'needing_review': review_count,
                'total_evidence': len(evidence_list),
            },
            'evidence': evidence_list,
        })

    resolved_embedding = embedding_model or str(investigation.get('memory_version') or 'unknown')
    resolved_stance = stance_model or (detected_stance_methods[0] if detected_stance_methods else 'unknown')
    resolved_ranker = ranker_model or (detected_rankers[0] if detected_rankers else 'baseline-v1')

    forensics = investigation.get('forensics')
    forensics_payload = forensics if isinstance(forensics, dict) else None

    transcript_text = investigation.get('transcript')
    raw_segments = investigation.get('segments')
    duration_seconds = investigation.get('duration_seconds')
    if duration_seconds is None and forensics_payload:
        duration_seconds = (forensics_payload.get('metadata') or {}).get('duration_seconds')

    transcript_payload: Optional[dict[str, Any]] = None
    if (isinstance(transcript_text, str) and transcript_text.strip()) or input_type == 'VIDEO':
        formatted_segments: list[dict[str, Any]] = []
        if isinstance(raw_segments, list):
            for seg in raw_segments:
                if not isinstance(seg, dict):
                    continue
                seg_text = str(seg.get('text') or '').strip()
                if not seg_text:
                    continue
                start_val = float(seg.get('start') or 0.0)
                end_val = float(seg.get('end') or start_val)
                formatted_segments.append({
                    'start': round(start_val, 2),
                    'end': round(end_val, 2),
                    'timestamp': format_segment_range(start_val, end_val),
                    'text': seg_text,
                })
        transcript_payload = {
            'text': str(transcript_text or investigation.get('memory_text') or '').strip(),
            'duration_seconds': float(duration_seconds) if isinstance(duration_seconds, (int, float)) else None,
            'segments': formatted_segments,
        }

    overall = _derive_overall_assessment(
        stage,
        hydrated_assertions,
        input_type=input_type,
        forensics=forensics_payload,
    )

    source_reference = (
        media_filename
        if input_type in ('VIDEO', 'IMAGE')
        else source_url
        if input_type == 'URL'
        else (str(raw_input) if raw_input else str(investigation.get('memory_text') or ''))
    )

    return {
        'export_version': EXPORT_VERSION,
        'exported_at': exported_at or now(),
        'claim_id': claim_id,
        'input_type': input_type,
        'status': stage,
        'provider': provider,
        'created_at': created_at,
        'source_reference': source_reference,
        'source_url': source_url,
        'media_filename': media_filename,
        'overall_assessment': overall,
        'active_models': {
            'embedding': resolved_embedding,
            'stance': resolved_stance,
            'ranker': resolved_ranker,
        },
        'stance_totals': {
            'supports': total_supports,
            'contradicts': total_contradicts,
            'neutral_or_unverified': total_neutral,
            'total_evidence': total_supports + total_contradicts + total_neutral,
        },
        'forensics': forensics_payload,
        'video_transcript': transcript_payload,
        'assertions': hydrated_assertions,
    }


def render_json_report(investigation: dict[str, Any], **kwargs: Any) -> bytes:
    payload = build_report_payload(investigation, **kwargs)
    return (json.dumps(payload, indent=2, ensure_ascii=False) + '\n').encode('utf-8')


def _md_escape_table(value: Any) -> str:
    text = str(value if value is not None else 'N/A').replace('\r', ' ').replace('\n', ' ').strip()
    return text.replace('|', '\\|') or 'N/A'


def render_markdown_report(investigation: dict[str, Any], **kwargs: Any) -> bytes:
    report = build_report_payload(investigation, **kwargs)
    lines: list[str] = [
        '# DeepVerify Investigation Report',
        '',
        '| Field | Value |',
        '| --- | --- |',
        f"| **Claim ID** | `{_md_escape_table(report['claim_id'])}` |",
        f"| **Input Type** | `{_md_escape_table(report['input_type'])}` |",
        f"| **Status** | `{_md_escape_table(report['status'])}` |",
        f"| **Overall Assessment** | **{_md_escape_table(report['overall_assessment'].upper())}** |",
        f"| **Created At** | {_md_escape_table(report['created_at'])} |",
        f"| **Exported At** | {_md_escape_table(report['exported_at'])} |",
        f"| **Search Provider** | `{_md_escape_table(report['provider'])}` |",
        (
            f"| **Active Models** | Embedding: `{_md_escape_table(report['active_models']['embedding'])}` · "
            f"Stance: `{_md_escape_table(report['active_models']['stance'])}` · "
            f"Ranker: `{_md_escape_table(report['active_models']['ranker'])}` |"
        ),
    ]
    if report['media_filename']:
        lines.append(f"| **Media File** | `{_md_escape_table(report['media_filename'])}` |")
    elif report['source_url']:
        lines.append(f"| **Source URL** | {_md_escape_table(report['source_url'])} |")
    elif report['source_reference']:
        lines.append(f"| **Submitted Claim** | {_md_escape_table(report['source_reference'][:300])} |")

    totals = report['stance_totals']
    lines.append(
        f"| **Evidence Stance Totals** | Supports: **{totals['supports']}** · "
        f"Contradicts: **{totals['contradicts']}** · "
        f"Neutral / Unverified: **{totals['neutral_or_unverified']}** "
        f"(Total: {totals['total_evidence']}) |"
    )
    lines.append('')

    forensics = report.get('forensics')
    if isinstance(forensics, dict):
        risk = str(forensics.get('overall_risk') or 'inconclusive').upper()
        lines.extend([
            '## Media Forensics',
            '',
            f"**Overall Risk:** `{risk} RISK`",
            '',
            str(forensics.get('summary') or '').strip(),
            '',
        ])
        meta = forensics.get('metadata') or {}
        is_image_report = (
            forensics.get('media_type') == 'image'
            or (isinstance(meta, dict) and meta.get('media_type') == 'image')
            or report['input_type'] == 'IMAGE'
        )
        if isinstance(meta, dict):
            if is_image_report:
                resolution = (
                    f"{meta['width']}x{meta['height']}"
                    if meta.get('width') and meta.get('height')
                    else 'Unlisted'
                )
                fmt_label = str(meta.get('format') or 'Unlisted').upper()
                color_mode = str(meta.get('color_mode') or 'RGB')
                exif_label = 'Present' if meta.get('exif_present') else 'Stripped / Absent'
                camera_label = str(meta.get('camera_model') or 'Unlisted')
                software_label = str(meta.get('ai_signature') or meta.get('software') or 'Unlisted')
                lines.extend([
                    '### Technical Metadata',
                    '',
                    f'- **Resolution:** {resolution}',
                    f'- **Format:** {fmt_label}',
                    f'- **Color Mode:** {color_mode}',
                    f'- **Camera:** {camera_label}',
                    f'- **EXIF Metadata:** {exif_label}',
                    f'- **Software / Provenance:** {software_label}',
                ])
                if meta.get('capture_date'):
                    lines.append(f"- **Capture Date:** {meta['capture_date']}")
                lines.append('')
            else:
                resolution = (
                    f"{meta['width']}x{meta['height']}"
                    if meta.get('width') and meta.get('height')
                    else 'Audio only'
                )
                codecs = ' / '.join(str(c) for c in (meta.get('video_codec'), meta.get('audio_codec')) if c) or 'Unlisted'
                fps_str = str(meta['fps']) if meta.get('fps') is not None else 'N/A'
                drift_str = f"{float(meta['av_drift_ms']):.1f} ms" if meta.get('av_drift_ms') is not None else 'N/A'
                encoder_str = str(meta.get('encoder') or 'Unlisted')
                sampled_str = str(meta.get('sampled_frames') if meta.get('sampled_frames') is not None else 0)
                lines.extend([
                    '### Technical Metadata',
                    '',
                    f'- **Resolution:** {resolution}',
                    f'- **Frame Rate (FPS):** {fps_str}',
                    f'- **Codecs:** {codecs}',
                    f'- **Encoder:** {encoder_str}',
                    f'- **A/V Drift:** {drift_str}',
                    f'- **Sampled Frames:** {sampled_str}',
                    '',
                ])
        signals = forensics.get('signals') or []
        if isinstance(signals, list) and signals:
            lines.extend(['### Forensic Signals', ''])
            for sig in signals:
                if not isinstance(sig, dict):
                    continue
                cat = str(sig.get('category') or 'signal').upper()
                name = str(sig.get('name') or 'Signal')
                status = str(sig.get('status') or 'unknown').upper()
                detail = str(sig.get('detail') or '').strip()
                lines.append(f'- **[{cat}] {name}** (`{status}`): {detail}')
            lines.append('')

    transcript = report.get('video_transcript')
    if isinstance(transcript, dict) and (transcript.get('text') or transcript.get('segments')):
        lines.extend(['## Video Transcript', ''])
        if transcript.get('duration_seconds') is not None:
            lines.extend([f"**Duration:** {transcript['duration_seconds']:.1f}s", ''])
        if transcript.get('text'):
            lines.extend(['### Full Transcript', ''])
            for para in str(transcript['text']).splitlines():
                if para.strip():
                    lines.append(f'> {para.strip()}')
            lines.append('')
        segments = transcript.get('segments') or []
        if segments:
            lines.extend(['### Timestamped Segments', ''])
            for seg in segments:
                lines.append(f"- `{seg['timestamp']}` {seg['text']}")
            lines.append('')

    lines.extend(['## Assertions & Evidence', ''])
    assertions = report.get('assertions') or []
    if not assertions:
        empty_note = (
            '_Forensics-only image inspection (no accompanying textual claim submitted for web verification)._'
            if report['input_type'] == 'IMAGE'
            else '_No extracted assertions recorded._'
        )
        lines.extend([empty_note, ''])
    for assertion in assertions:
        sb = assertion['stance_breakdown']
        entities = ', '.join(assertion['entities']) or 'None detected'
        dates = ', '.join(assertion['dates']) or 'None detected'
        locations = ', '.join(assertion['locations']) or 'None detected'
        lines.extend([
            f"### Assertion {assertion['index']}: {assertion['assertion_text']}",
            '',
            f"- **Assessment:** `{assertion['assessment'].upper()}`",
            (
                f"- **Stance Breakdown:** Supports: **{sb['supports']}** · "
                f"Contradicts: **{sb['contradicts']}** · "
                f"Neutral / Unverified: **{sb['neutral_or_unverified']}**"
            ),
            f'- **Entities:** {entities} · **Dates:** {dates} · **Locations:** {locations}',
        ])
        if assertion['explanation']:
            lines.append(f"- **Summary:** {assertion['explanation']}")
        lines.append('')

        evidence_items = assertion.get('evidence') or []
        if not evidence_items:
            lines.extend(['_No retrieved evidence sources for this assertion._', ''])
            continue

        lines.extend(['#### Retrieved Evidence Sources', ''])
        for ev_idx, ev in enumerate(evidence_items, start=1):
            domain_note = f" (`{ev['domain']}`)" if ev['domain'] else ''
            pub_note = f" · Published: {ev['publication_date']}" if ev.get('publication_date') else ''
            url_display = f"[{ev['title']}]({ev['url']})" if ev['url'] else ev['title']
            lines.extend([
                f"{ev_idx}. **{url_display}**{domain_note}",
                f"   - **Stance:** `{ev['stance'].upper()}` (via `{ev['classification_method']}`){pub_note}",
            ])
            if ev['url']:
                lines.append(f"   - **URL:** {ev['url']}")
            snap = ev.get('snapshot')
            if isinstance(snap, dict) and snap.get('sha256'):
                snap_parts = [f"SHA-256 `{snap['sha256']}`"]
                if snap.get('captured_at'):
                    snap_parts.append(f"Captured: {snap['captured_at']}")
                if snap.get('byte_size') is not None:
                    trunc_note = ', truncated' if snap.get('truncated') else ''
                    snap_parts.append(f"{snap['byte_size']} bytes{trunc_note}")
                lines.append(f"   - **Archived Snapshot:** {' · '.join(snap_parts)}")
            if ev['explanation']:
                lines.append(f"   - **Analysis:** {ev['explanation']}")
            if ev['snippet']:
                snippet_clean = ' '.join(ev['snippet'].split())
                lines.append(f'   - **Passage:** "{snippet_clean}"')
            lines.append('')

    return '\n'.join(lines).encode('utf-8')


def sanitize_pdf_text(value: Any) -> str:
    """Convert arbitrary Unicode text into safe Latin-1 printable text for core PDF fonts."""
    if value is None:
        return ''
    raw = str(value).translate(_UNICODE_PUNCTUATION_MAP)
    normalized = unicodedata.normalize('NFKC', raw)
    cleaned_chars: list[str] = []
    for ch in normalized:
        if ch == '\n':
            cleaned_chars.append('\n')
            continue
        if ord(ch) < 32:
            continue
        try:
            ch.encode('latin-1')
            cleaned_chars.append(ch)
        except UnicodeEncodeError:
            decomposed = unicodedata.normalize('NFKD', ch).encode('latin-1', 'ignore').decode('latin-1')
            cleaned_chars.append(decomposed if decomposed else '?')
    return ''.join(cleaned_chars)


class _InvestigationPDF(FPDF):
    def __init__(self, claim_id: str) -> None:
        super().__init__(orientation='P', unit='mm', format='A4')
        self._claim_id_short = sanitize_pdf_text(claim_id[:12] or 'report')
        self.set_margins(left=16, top=18, right=16)
        self.set_auto_page_break(auto=True, margin=18)
        self.alias_nb_pages()

    def header(self) -> None:
        if self.page_no() == 1:
            return
        self.set_font('Helvetica', 'I', 8.5)
        self.set_text_color(100, 115, 108)
        self.cell(
            w=0,
            h=6,
            text=f'DeepVerify Investigation Report  |  ID: {self._claim_id_short}',
            align=Align.L,
            new_x=XPos.LMARGIN,
            new_y=YPos.NEXT,
        )
        self.set_draw_color(215, 224, 218)
        self.line(self.l_margin, self.get_y(), self.w - self.r_margin, self.get_y())
        self.ln(3)

    def footer(self) -> None:
        self.set_y(-13)
        self.set_font('Helvetica', '', 8.5)
        self.set_text_color(105, 120, 112)
        self.cell(
            w=0,
            h=6,
            text=f'DeepVerify Evidence Verification  |  Page {self.page_no()} of {{nb}}',
            align=Align.C,
        )

    def write_wrapped(
        self,
        text: Any,
        *,
        h: float = 5.2,
        indent: float = 0.0,
        char_wrap: bool = False,
    ) -> None:
        safe = sanitize_pdf_text(text)
        if not safe:
            return
        # Use CHAR fallback if any single unbroken token is long (e.g. URLs, hashes, CJK replacements)
        needs_char_wrap = char_wrap or any(len(tok) > 55 for tok in safe.split())
        self.set_x(self.l_margin + indent)
        avail_w = max(20.0, self.w - self.l_margin - self.r_margin - indent)
        self.multi_cell(
            w=avail_w,
            h=h,
            text=safe,
            align=Align.L,
            new_x=XPos.LMARGIN,
            new_y=YPos.NEXT,
            wrapmode=WrapMode.CHAR if needs_char_wrap else WrapMode.WORD,
        )

    def section_heading(self, title: str) -> None:
        self.ln(3)
        self.set_font('Helvetica', 'B', 13)
        self.set_text_color(21, 60, 48)
        self.write_wrapped(title, h=7)
        self.set_draw_color(195, 212, 202)
        self.line(self.l_margin, self.get_y() + 0.5, self.w - self.r_margin, self.get_y() + 0.5)
        self.ln(3)


def render_pdf_report(investigation: dict[str, Any], **kwargs: Any) -> bytes:
    report = build_report_payload(investigation, **kwargs)
    pdf = _InvestigationPDF(report['claim_id'])
    pdf.add_page()

    # Title Banner
    pdf.set_font('Helvetica', 'B', 9)
    pdf.set_text_color(68, 108, 88)
    pdf.write_wrapped('DEEPVERIFY INVESTIGATION REPORT', h=5)
    pdf.set_font('Helvetica', 'B', 18)
    pdf.set_text_color(19, 42, 34)
    pdf.write_wrapped('Claim & Evidence Verification Summary', h=8.5)
    pdf.ln(2)

    # Metadata Summary Box
    meta_rows = [
        ('Claim ID', report['claim_id']),
        ('Input Type', report['input_type']),
        ('Status', report['status']),
        ('Overall Assessment', report['overall_assessment'].upper()),
        ('Created At', report['created_at']),
        ('Exported At', report['exported_at']),
        ('Search Provider', report['provider']),
        (
            'Active Models',
            f"Embedding: {report['active_models']['embedding']} | "
            f"Stance: {report['active_models']['stance']} | "
            f"Ranker: {report['active_models']['ranker']}",
        ),
    ]
    if report['media_filename']:
        meta_rows.append(('Media File', report['media_filename']))
    elif report['source_url']:
        meta_rows.append(('Source URL', report['source_url']))
    elif report['source_reference']:
        meta_rows.append(('Submitted Input', str(report['source_reference'])[:300]))

    totals = report['stance_totals']
    meta_rows.append((
        'Stance Totals',
        f"Supports: {totals['supports']} | Contradicts: {totals['contradicts']} | "
        f"Neutral / Unverified: {totals['neutral_or_unverified']} (Total: {totals['total_evidence']})",
    ))

    for label, val in meta_rows:
        pdf.set_font('Helvetica', 'B', 9.5)
        pdf.set_text_color(35, 65, 52)
        pdf.write_wrapped(f'{label}: {val}', h=5)

    # Media Forensics Section
    forensics = report.get('forensics')
    if isinstance(forensics, dict):
        pdf.section_heading('Media Forensics')
        risk = str(forensics.get('overall_risk') or 'inconclusive').upper()
        pdf.set_font('Helvetica', 'B', 10.5)
        pdf.set_text_color(25, 55, 44)
        pdf.write_wrapped(f'Overall Risk Indicator: {risk} RISK', h=5.5)

        summary_text = str(forensics.get('summary') or '').strip()
        if summary_text:
            pdf.set_font('Helvetica', '', 9.5)
            pdf.set_text_color(45, 60, 54)
            pdf.write_wrapped(summary_text, h=5)
            pdf.ln(1)

        meta = forensics.get('metadata') or {}
        is_image_report = (
            forensics.get('media_type') == 'image'
            or (isinstance(meta, dict) and meta.get('media_type') == 'image')
            or report['input_type'] == 'IMAGE'
        )
        if isinstance(meta, dict):
            pdf.set_font('Helvetica', 'B', 9)
            pdf.set_text_color(55, 78, 68)
            if is_image_report:
                resolution = (
                    f"{meta['width']}x{meta['height']}"
                    if meta.get('width') and meta.get('height')
                    else 'Unlisted'
                )
                fmt_label = str(meta.get('format') or 'Unlisted').upper()
                color_mode = str(meta.get('color_mode') or 'RGB')
                exif_label = 'Present' if meta.get('exif_present') else 'Stripped / Absent'
                camera_label = str(meta.get('camera_model') or 'Unlisted')
                software_label = str(meta.get('ai_signature') or meta.get('software') or 'Unlisted')
                pdf.write_wrapped(
                    f'Resolution: {resolution}  |  Format: {fmt_label}  |  Color Mode: {color_mode}  |  '
                    f'Camera: {camera_label}  |  EXIF: {exif_label}  |  Software: {software_label}',
                    h=5,
                )
            else:
                resolution = (
                    f"{meta['width']}x{meta['height']}"
                    if meta.get('width') and meta.get('height')
                    else 'Audio only'
                )
                codecs = ' / '.join(str(c) for c in (meta.get('video_codec'), meta.get('audio_codec')) if c) or 'Unlisted'
                fps_str = str(meta['fps']) if meta.get('fps') is not None else 'N/A'
                drift_str = f"{float(meta['av_drift_ms']):.1f} ms" if meta.get('av_drift_ms') is not None else 'N/A'
                encoder_str = str(meta.get('encoder') or 'Unlisted')
                sampled_str = str(meta.get('sampled_frames') if meta.get('sampled_frames') is not None else 0)
                pdf.write_wrapped(
                    f'Resolution: {resolution}  |  FPS: {fps_str}  |  Codecs: {codecs}  |  '
                    f'Encoder: {encoder_str}  |  A/V Drift: {drift_str}  |  Frames: {sampled_str}',
                    h=5,
                )
            pdf.ln(1)

        signals = forensics.get('signals') or []
        if isinstance(signals, list):
            for sig in signals:
                if not isinstance(sig, dict):
                    continue
                cat = str(sig.get('category') or 'signal').upper()
                name = str(sig.get('name') or 'Signal')
                status = str(sig.get('status') or 'unknown').upper()
                detail = str(sig.get('detail') or '').strip()
                pdf.set_font('Helvetica', 'B', 9)
                pdf.set_text_color(30, 52, 44)
                pdf.write_wrapped(f'* [{cat}] {name} ({status})', h=4.8, indent=2)
                if detail:
                    pdf.set_font('Helvetica', '', 9)
                    pdf.set_text_color(65, 82, 74)
                    pdf.write_wrapped(detail, h=4.6, indent=6)

    # Video Transcript Section
    transcript = report.get('video_transcript')
    if isinstance(transcript, dict) and (transcript.get('text') or transcript.get('segments')):
        pdf.section_heading('Video Transcript')
        if transcript.get('duration_seconds') is not None:
            pdf.set_font('Helvetica', 'B', 9.5)
            pdf.set_text_color(45, 68, 58)
            pdf.write_wrapped(f"Duration: {transcript['duration_seconds']:.1f}s", h=5)
        if transcript.get('text'):
            pdf.set_font('Helvetica', '', 9.5)
            pdf.set_text_color(35, 48, 42)
            pdf.write_wrapped(transcript['text'], h=5)
            pdf.ln(1.5)
        segments = transcript.get('segments') or []
        if segments:
            pdf.set_font('Helvetica', 'B', 9.5)
            pdf.set_text_color(30, 58, 46)
            pdf.write_wrapped('Timestamped Segments:', h=5)
            pdf.set_font('Helvetica', '', 8.8)
            pdf.set_text_color(55, 70, 63)
            for seg in segments:
                pdf.write_wrapped(f"{seg['timestamp']}  {seg['text']}", h=4.6, indent=3)

    # Assertions & Evidence Section
    pdf.section_heading('Assertions & Retrieved Evidence')
    assertions = report.get('assertions') or []
    if not assertions:
        pdf.set_font('Helvetica', 'I', 9.5)
        pdf.set_text_color(85, 100, 92)
        empty_pdf_note = (
            'Forensics-only image inspection (no accompanying textual claim submitted for web verification).'
            if report['input_type'] == 'IMAGE'
            else 'No extracted assertions recorded.'
        )
        pdf.write_wrapped(empty_pdf_note)

    for assertion in assertions:
        pdf.ln(1.5)
        pdf.set_font('Helvetica', 'B', 11)
        pdf.set_text_color(20, 48, 38)
        pdf.write_wrapped(f"Assertion {assertion['index']}: {assertion['assertion_text']}", h=5.8)

        sb = assertion['stance_breakdown']
        pdf.set_font('Helvetica', 'B', 9)
        pdf.set_text_color(45, 72, 60)
        pdf.write_wrapped(
            f"Assessment: {assertion['assessment'].upper()}  |  "
            f"Supports: {sb['supports']}  |  Contradicts: {sb['contradicts']}  |  "
            f"Neutral / Unverified: {sb['neutral_or_unverified']}",
            h=4.8,
        )

        entities = ', '.join(assertion['entities']) or 'None'
        dates = ', '.join(assertion['dates']) or 'None'
        locations = ', '.join(assertion['locations']) or 'None'
        pdf.set_font('Helvetica', '', 8.8)
        pdf.set_text_color(80, 96, 88)
        pdf.write_wrapped(f'Entities: {entities}  |  Dates: {dates}  |  Locations: {locations}', h=4.6)

        if assertion['explanation']:
            pdf.set_font('Helvetica', '', 9.2)
            pdf.set_text_color(45, 60, 54)
            pdf.write_wrapped(assertion['explanation'], h=4.8)

        evidence_items = assertion.get('evidence') or []
        if not evidence_items:
            pdf.set_font('Helvetica', 'I', 9)
            pdf.set_text_color(95, 110, 102)
            pdf.write_wrapped('No retrieved evidence sources for this assertion.', h=4.8, indent=3)
            continue

        for ev_idx, ev in enumerate(evidence_items, start=1):
            pdf.ln(1)
            domain_suffix = f" ({ev['domain']})" if ev['domain'] else ''
            pdf.set_font('Helvetica', 'B', 9.5)
            pdf.set_text_color(25, 58, 45)
            pdf.write_wrapped(f"{ev_idx}. {ev['title']}{domain_suffix}", h=4.8, indent=3)

            pub_info = f" | Published: {ev['publication_date']}" if ev.get('publication_date') else ''
            pdf.set_font('Helvetica', 'B', 8.5)
            pdf.set_text_color(60, 84, 72)
            pdf.write_wrapped(
                f"Stance: {ev['stance'].upper()} (via {ev['classification_method']}){pub_info}",
                h=4.5,
                indent=6,
            )
            if ev['url']:
                pdf.set_font('Helvetica', '', 8.2)
                pdf.set_text_color(80, 100, 90)
                pdf.write_wrapped(f"URL: {ev['url']}", h=4.4, indent=6, char_wrap=True)
            snap = ev.get('snapshot')
            if isinstance(snap, dict) and snap.get('sha256'):
                snap_info = [f"SHA-256 {snap['sha256']}"]
                if snap.get('captured_at'):
                    snap_info.append(f"Captured: {snap['captured_at']}")
                if snap.get('byte_size') is not None:
                    trunc_note = ', truncated' if snap.get('truncated') else ''
                    snap_info.append(f"{snap['byte_size']} B{trunc_note}")
                pdf.set_font('Helvetica', '', 8.0)
                pdf.set_text_color(72, 92, 82)
                pdf.write_wrapped(
                    f"Archived Snapshot: {' | '.join(snap_info)}",
                    h=4.4,
                    indent=6,
                    char_wrap=True,
                )
            if ev['snippet']:
                snippet_clean = ' '.join(ev['snippet'].split())
                pdf.set_font('Helvetica', 'I', 9)
                pdf.set_text_color(40, 55, 48)
                pdf.write_wrapped(f'"{snippet_clean}"', h=4.8, indent=6)

    return bytes(pdf.output())


def export_filename(claim_id: str, fmt: str) -> str:
    short_id = re.sub(r'[^A-Za-z0-9_-]', '', claim_id or '')[:8] or 'report'
    ext = {'markdown': 'md', 'json': 'json', 'pdf': 'pdf'}[fmt]
    return f'deepverify-{short_id}.{ext}'
