"""List detection and semantic proposal rules.

All list-specific rules live in this module: marker parsing, grouping, nesting,
continuation paragraphs, LI/Lbl/LBody construction and bullet ActualText spans.
The PDF writer remains a generic structure-tree/marked-content writer.
"""
from __future__ import annotations

import re
from typing import Any

from pypdf.generic import ArrayObject, ByteStringObject, NameObject, TextStringObject

from ..span_classifier import detect_inline_span_candidates
from ..structure_reader import deref as _deref
from . import multiple_choice_grid, paragraph as paragraph_rules

BULLET_MARKERS = ("•", "·", "●", "▪", "◦", "‣", "⁃", "*", "−", "–", "—", "-")
_BULLET_CLASS = re.escape("".join(BULLET_MARKERS))
_LEADING_PUNCTUATED = re.compile(
    r"^\s*(?P<label>\d+[.)]|[A-Za-z][.)])(?P<separator>\s+)(?P<body>\S.*)$"
)
_LEADING_BULLET = re.compile(
    rf"^\s*(?P<label>[{_BULLET_CLASS}])(?P<separator>\s+)(?P<body>\S.*)$"
)
_LEADING_TAB_NUMBER = re.compile(
    r"^\s*(?P<label>\d+)\s*\t\s*(?P<body>\S.*)$"
)
_HEADING_CUES = re.compile(r"^(?:try\s+it!?|review|practice|check\s+your\s+work)\s*$", re.I)
_WORKSHEET_INSTRUCTION_CUES = re.compile(
    r"^(?:read|look\s+at|work\s+with|match|circle|complete|fill(?:\s+in)?|write|listen|check|choose|unscramble|answer|underline|correct|put|make|tell|discuss|draw|number|label|describe|compare|ask|repeat|say|select)\b",
    re.I,
)
_MATCHING_ROW = re.compile(
    r"^\s*(?P<left_label>[A-Z][.)])\s+(?P<left>.+?)\s{2,}(?P<right_label>(?:\d+|[A-Z])[.)])\s+(?P<right>.+)$"
)


# Geometry tolerances are in PDF points. They are intentionally centralized so
# list grouping can be tuned without touching the page analyzer or PDF writer.
NESTED_INDENT_PT = 14.0
SAME_ROW_TOLERANCE_PT = 5.0
MAX_CONTINUATION_GAP_PT = 48.0
MAX_ADJACENT_ITEM_GAP_FACTOR = 3.4
# Worksheet questions that request written answers can be separated by large
# answer areas. Keep their sequential numbered children in one nested L even
# when blank writing rules create a much larger vertical gap than ordinary lists.
MAX_SPACED_NESTED_QUESTION_GAP_PT = 220.0
NESTED_QUESTION_INDENT_TOLERANCE_PT = 8.0



def _font_name_before_operator(page_ops: list[tuple[Any, bytes]], absolute_op_index: int) -> str | None:
    """Return the most recently selected PDF font resource name."""
    selected: str | None = None
    for operands, operator in page_ops[:absolute_op_index + 1]:
        if operator == b"Tf" and operands:
            selected = str(operands[0])
    return selected


def _font_to_unicode_map(page: Any, font_name: str | None) -> dict[bytes, str]:
    """Read compact bfchar/bfrange mappings needed to split a list marker safely."""
    if not font_name:
        return {}
    resources = _deref(page.get("/Resources"))
    fonts = _deref(resources.get("/Font")) if resources else None
    font = _deref(fonts.get(font_name)) if fonts else None
    cmap_ref = font.get("/ToUnicode") if font else None
    cmap = _deref(cmap_ref) if cmap_ref is not None else None
    if cmap is None or not hasattr(cmap, "get_data"):
        return {}
    try:
        source = cmap.get_data().decode("latin1", errors="ignore")
    except Exception:
        return {}

    mapping: dict[bytes, str] = {}
    for block in re.findall(r"beginbfchar(.*?)endbfchar", source, flags=re.S):
        for source_hex, target_hex in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block):
            try:
                code = bytes.fromhex(source_hex)
                target = bytes.fromhex(target_hex)
                if len(target) % 2 == 0:
                    value = target.decode("utf-16-be")
                else:
                    value = target.decode("latin1")
                if code and value and value != "\ufffd":
                    mapping[code] = value
            except (ValueError, UnicodeDecodeError):
                continue

    for block in re.findall(r"beginbfrange(.*?)endbfrange", source, flags=re.S):
        for line in block.splitlines():
            match = re.search(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", line)
            if not match:
                continue
            try:
                start_hex, end_hex, target_hex = match.groups()
                start_code, end_code = int(start_hex, 16), int(end_hex, 16)
                width = len(start_hex) // 2
                target_start = int(target_hex, 16)
                for offset, code_value in enumerate(range(start_code, min(end_code, start_code + 255) + 1)):
                    code = code_value.to_bytes(width, "big")
                    target_value = target_start + offset
                    target_bytes = target_value.to_bytes(max(2, len(target_hex) // 2), "big")
                    mapping[code] = target_bytes.decode("utf-16-be")
            except (ValueError, UnicodeDecodeError, OverflowError):
                continue
    return mapping


def _find_encoded_glyph(raw: bytes, mapping: dict[bytes, str], glyph: str) -> tuple[int, int] | None:
    """Find one glyph's byte range using the active font's ToUnicode CMap."""
    if not raw or not mapping:
        return None
    keys = sorted(mapping, key=len, reverse=True)
    offset = 0
    while offset < len(raw):
        matched = next((key for key in keys if raw.startswith(key, offset)), None)
        if matched is None:
            # Unknown encoded bytes are not safe to skip: doing so could split a
            # glyph incorrectly. Refuse the split and preserve the complete run.
            return None
        value = mapping[matched]
        if value == glyph:
            return offset, offset + len(matched)
        offset += len(matched)
    return None


def _split_text_show_at_prefix(
    operands: list[Any], operator: bytes, prefix_end: tuple[int, int]
) -> tuple[tuple[Any, bytes], tuple[Any, bytes]] | None:
    """Split Tj/TJ at a byte offset while retaining the original encoded bytes.

    Kerning numbers are kept in their original order. This avoids decoding and
    re-encoding custom-font bullet glyphs when separating Lbl from LBody text.
    """
    _start, end = prefix_end
    if operator == b"Tj" and len(operands) == 1 and isinstance(operands[0], (TextStringObject, ByteStringObject)):
        original = operands[0]
        raw = getattr(original, "original_bytes", None)
        if not isinstance(raw, bytes):
            raw = bytes(original) if isinstance(original, ByteStringObject) else None
        if not raw or end <= 0 or end >= len(raw):
            return None
        return (([ByteStringObject(raw[:end])], b"Tj"), ([ByteStringObject(raw[end:])], b"Tj"))

    if operator != b"TJ" or len(operands) != 1 or not isinstance(operands[0], ArrayObject):
        return None
    original_array = list(operands[0])
    prefix_items: list[Any] = []
    body_items: list[Any] = []
    found = False
    for item in original_array:
        if found:
            body_items.append(item)
            continue
        if isinstance(item, TextStringObject):
            raw = getattr(item, "original_bytes", None)
            if not isinstance(raw, bytes):
                return None
            if end > len(raw):
                return None
            prefix_items.append(ByteStringObject(raw[:end]))
            if raw[end:]:
                body_items.append(ByteStringObject(raw[end:]))
            found = True
        elif isinstance(item, ByteStringObject):
            raw = bytes(item)
            if end > len(raw):
                return None
            prefix_items.append(ByteStringObject(raw[:end]))
            if raw[end:]:
                body_items.append(ByteStringObject(raw[end:]))
            found = True
        else:
            prefix_items.append(item)
    if not found or not prefix_items or not body_items:
        return None
    return (
        ([ArrayObject(prefix_items)], b"TJ"),
        ([ArrayObject(body_items)], b"TJ"),
    )


def _find_encoded_prefix_end(raw: bytes, mapping: dict[bytes, str], expected: str) -> int | None:
    """Return the byte end for a visible prefix using the active font CMap."""
    if not raw or not mapping or not expected:
        return None
    keys = sorted(mapping, key=len, reverse=True)
    offset = 0
    decoded = ""
    wanted = expected.strip()
    while offset < len(raw):
        matched = next((key for key in keys if raw.startswith(key, offset)), None)
        if matched is None:
            return None
        decoded += mapping[matched]
        offset += len(matched)
        visible = decoded.lstrip()
        if visible == wanted:
            return offset
        if not wanted.startswith(visible):
            return None
    return None


def _first_text_bytes(run: dict[str, Any]) -> bytes | None:
    """Return the first encoded string operand from a Tj/TJ operation."""
    operands = run.get("operands") or []
    if run.get("op") == b"Tj" and len(operands) == 1:
        obj = operands[0]
        if isinstance(obj, TextStringObject):
            raw = getattr(obj, "original_bytes", None)
            return raw if isinstance(raw, bytes) else None
        if isinstance(obj, ByteStringObject):
            return bytes(obj)
    if run.get("op") == b"TJ" and len(operands) == 1 and isinstance(operands[0], ArrayObject):
        for obj in operands[0]:
            if isinstance(obj, TextStringObject):
                raw = getattr(obj, "original_bytes", None)
                if isinstance(raw, bytes):
                    return raw
            elif isinstance(obj, ByteStringObject) and bytes(obj):
                return bytes(obj)
    return None


def _encoded_text_segments(
    raw: bytes, cmap: dict[bytes, str], encoding_codec: str | None
) -> list[tuple[int, int, str]] | None:
    """Decode a PDF string into byte-ranged characters without changing its bytes."""
    if not raw:
        return []
    if cmap:
        keys = sorted(cmap, key=len, reverse=True)
        segments: list[tuple[int, int, str]] = []
        offset = 0
        while offset < len(raw):
            matched = next((key for key in keys if raw.startswith(key, offset)), None)
            if matched is None:
                return None
            value = cmap.get(matched)
            if not value:
                return None
            segments.append((offset, offset + len(matched), value))
            offset += len(matched)
        return segments
    if encoding_codec:
        try:
            decoded = raw.decode(encoding_codec)
        except (UnicodeDecodeError, LookupError):
            return None
        # These are simple one-byte PDF encodings (ASCII, WinAnsi, MacRoman).
        if len(decoded) != len(raw):
            return None
        return [(index, index + 1, char) for index, char in enumerate(decoded)]
    return None


def _split_tj_array_at_text_prefix(
    operands: list[Any],
    label_text: str,
    cmap: dict[bytes, str],
    encoding_codec: str | None,
) -> tuple[tuple[Any, bytes], tuple[Any, bytes]] | None:
    """Split a TJ array after a visible prefix even when kerning splits its bytes.

    PDF TJ arrays may encode ``b. flight`` as ``[(b) 20.3 (. f) ...]``.
    The numeric adjustment between ``b`` and ``.`` is part of the marker's
    placement; adjustments after the final marker glyph belong to the body.
    This routine preserves the original encoded bytes and every numeric value.
    """
    if (
        len(operands) != 1
        or not isinstance(operands[0], ArrayObject)
        or not label_text
    ):
        return None

    prefix_items: list[Any] = []
    body_items: list[Any] = []
    decoded_prefix = ""
    found = False
    body_has_text = False

    for item in list(operands[0]):
        if found:
            body_items.append(item)
            if isinstance(item, (TextStringObject, ByteStringObject)):
                raw = getattr(item, "original_bytes", None)
                if not isinstance(raw, bytes):
                    raw = bytes(item) if isinstance(item, ByteStringObject) else None
                body_has_text = body_has_text or bool(raw)
            continue

        if not isinstance(item, (TextStringObject, ByteStringObject)):
            # Kerning before the last marker glyph must remain with the marker.
            # Once the marker is complete, subsequent numbers are copied to the body.
            prefix_items.append(item)
            continue

        raw = getattr(item, "original_bytes", None)
        if not isinstance(raw, bytes):
            raw = bytes(item) if isinstance(item, ByteStringObject) else None
        if not isinstance(raw, bytes) or not raw:
            continue

        segments = _encoded_text_segments(raw, cmap, encoding_codec)
        if segments is None:
            return None

        split_offset: int | None = None
        for _start, end, character in segments:
            decoded_prefix += character
            visible_prefix = decoded_prefix.lstrip()
            if not label_text.startswith(visible_prefix):
                return None
            if visible_prefix == label_text:
                split_offset = end
                break

        if split_offset is None:
            prefix_items.append(ByteStringObject(raw))
            continue

        if raw[:split_offset]:
            prefix_items.append(ByteStringObject(raw[:split_offset]))
        if raw[split_offset:]:
            remainder = raw[split_offset:]
            body_items.append(ByteStringObject(remainder))
            body_has_text = True
        found = True

    if not found or not prefix_items or not body_items or not body_has_text:
        return None
    return (
        ([ArrayObject(prefix_items)], b"TJ"),
        ([ArrayObject(body_items)], b"TJ"),
    )


def find_list_label_split(
    run: dict[str, Any],
    page_proposals: list[dict[str, Any]],
    proposal_map: dict[str, dict[str, Any]],
    page: Any,
    page_ops: list[tuple[Any, bytes]],
    absolute_op_index: int,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any], tuple[Any, bytes], tuple[Any, bytes]] | None:
    """Split a single text-show run into its Lbl (or bullet Span) and LBody P.

    This keeps a visible marker out of the body even when the source PDF encoded
    marker and body in one Tj/TJ operation. It handles both ordinary ordered
    labels and custom-font bullet glyphs without re-encoding source bytes.
    """
    run_text = str(run.get("text") or "").lstrip("\r\n \t")
    if not run_text:
        return None

    labels = [
        row for row in page_proposals
        if row.get("tag_role") == "Lbl" and str(row.get("text") or "").strip()
    ]
    bullet_spans = [
        row for row in page_proposals
        if row.get("tag_role") == "Span" and row.get("activity_role") == "list_bullet_marker"
    ]
    spans_by_label = {
        str(row.get("parent_proposal_id") or ""): row for row in bullet_spans
    }

    absolute_font = _font_name_before_operator(page_ops, absolute_op_index)
    cmap = _font_to_unicode_map(page, absolute_font)
    resources = _deref(page.get("/Resources"))
    fonts = _deref(resources.get("/Font")) if resources else None
    font_obj = _deref(fonts.get(absolute_font)) if fonts and absolute_font else None
    encoding_obj = _deref(font_obj.get("/Encoding")) if font_obj else None
    if str(encoding_obj) == "/WinAnsiEncoding":
        encoding_codec = "cp1252"
    elif str(encoding_obj) == "/MacRomanEncoding":
        encoding_codec = "mac_roman"
    elif encoding_obj is None:
        encoding_codec = "ascii"
    else:
        encoding_codec = None

    for label_proposal in labels:
        label_text = str(label_proposal.get("text") or "").strip()
        if not label_text or not run_text.startswith(label_text):
            continue
        li_id = str(label_proposal.get("parent_proposal_id") or "")
        custom_split_requested = bool(label_proposal.get("writer_list_label_split"))
        body_proposal = next((
            row for row in page_proposals
            if row.get("tag_role") == "P"
            and (
                str(row.get("activity_role") or "") == "list_body_paragraph"
                or (custom_split_requested and row.get("writer_list_label_split"))
            )
            and (body_row := proposal_map.get(str(row.get("parent_proposal_id") or ""))) is not None
            and body_row.get("tag_role") == "LBody"
            and str(body_row.get("parent_proposal_id") or "") == li_id
            and _norm(str(row.get("text") or ""))
            and (
                _norm(str(row.get("text") or "")) in _norm(run_text[len(label_text):])
                or (
                    custom_split_requested
                    and bool(_norm(run_text[len(label_text):]))
                    and _norm(str(row.get("text") or "")).startswith(_norm(run_text[len(label_text):]))
                )
            )
        ), None)
        if body_proposal is None:
            continue

        # A Tj string can be split at a byte offset as before. TJ arrays need
        # a streaming split across every string fragment: PDFs commonly place
        # kerning numbers between the marker characters, so looking only at
        # the first text operand loses labels such as ``b.`` and ``d.``.
        split = None
        if run.get("op") == b"TJ":
            split = _split_tj_array_at_text_prefix(
                run.get("operands") or [], label_text, cmap, encoding_codec
            )
        else:
            raw = _first_text_bytes(run)
            if not raw:
                continue
            prefix_end: int | None = None
            if encoding_codec:
                try:
                    decoded_raw = raw.decode(encoding_codec)
                    match = re.match(r"^\s*" + re.escape(label_text), decoded_raw)
                    if match and match.end() < len(decoded_raw):
                        prefix_end = len(decoded_raw[:match.end()].encode(encoding_codec))
                except (UnicodeDecodeError, LookupError):
                    pass
            if prefix_end is None:
                prefix_end = _find_encoded_prefix_end(raw, cmap, label_text)
            if prefix_end is not None:
                split = _split_text_show_at_prefix(run.get("operands") or [], run.get("op"), (0, prefix_end))
        if split is None:
            continue

        bullet_span = spans_by_label.get(str(label_proposal.get("element_id") or ""))
        return label_proposal, bullet_span, body_proposal, split[0], split[1]
    return None


def _norm(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip().casefold()


def span_actual_text(proposal: dict[str, Any]) -> str | None:
    """Return list-owned ActualText overrides for inline list-marker Spans."""
    if str(proposal.get("activity_role") or "").casefold() == "list_bullet_marker":
        # This exact trailing space is part of the supplied accessibility workflow.
        return "Bullet "
    return None


def run_contains_list_body_text(run_text: str, proposal_text: str) -> bool:
    """Allow exact word/phrase matches when a short list body shares a run with its marker.

    This is intentionally restricted to list-body proposals and uses word
    boundaries so a proposal such as ``for`` cannot match inside ``following``.
    """
    candidate = _norm(proposal_text)
    visible = _norm(run_text)
    if not candidate or not visible:
        return False
    token_edge = r"[A-Za-z0-9_\-’']"
    return re.search(rf"(?<!{token_edge}){re.escape(candidate)}(?!{token_edge})", visible) is not None


def marker_fallback_for_body(
    body_proposal: dict[str, Any],
    page_proposals: list[dict[str, Any]],
    handled_marker_ids: set[str],
) -> dict[str, Any] | None:
    """Find an item's label (or bullet Span) when no source text run was mapped to it.

    The caller emits a zero-paint MCID with /ActualText immediately before the
    first mapped body paragraph. This is reserved for markers that are present
    in native text extraction but have no independently mappable show operator.
    """
    if body_proposal.get("tag_role") != "P" or body_proposal.get("activity_role") != "list_body_paragraph":
        return None
    body_node = next((
        row for row in page_proposals
        if row.get("tag_role") == "LBody"
        and row.get("element_id") == body_proposal.get("parent_proposal_id")
    ), None)
    if body_node is None:
        return None
    item_id = str(body_node.get("parent_proposal_id") or "")
    label = next((
        row for row in page_proposals
        if row.get("tag_role") == "Lbl" and str(row.get("parent_proposal_id") or "") == item_id
    ), None)
    if label is None or str(label.get("element_id") or "") in handled_marker_ids:
        return None
    label_id = str(label.get("element_id") or "")
    bullet_span = next((
        row for row in page_proposals
        if row.get("tag_role") == "Span"
        and row.get("activity_role") == "list_bullet_marker"
        and str(row.get("parent_proposal_id") or "") == label_id
    ), None)
    if bullet_span is not None:
        span_id = str(bullet_span.get("element_id") or "")
        if span_id in handled_marker_ids:
            return None
        return {
            "label_proposal": label,
            "marker_proposal": bullet_span,
            "marker_role": "Span",
            "actual_text": "Bullet ",
        }
    return {
        "label_proposal": label,
        "marker_proposal": label,
        "marker_role": "Lbl",
        "actual_text": str(label.get("text") or "").strip(),
    }


def _box(line: dict[str, Any]) -> list[float]:
    raw = line.get("bbox") or [0, 0, 0, 0]
    try:
        return [float(value) for value in raw[:4]]
    except (TypeError, ValueError):
        return [0.0, 0.0, 0.0, 0.0]


def _family(label: str) -> str:
    if label in BULLET_MARKERS:
        return "bullet"
    if label[:1].isdigit():
        return "ordered_numeric"
    return "ordered_alpha"


def _normalize_position_token(value: Any) -> str:
    return re.sub(r"[^\w]", "", str(value or "").casefold(), flags=re.UNICODE)


def _position_derived_body_indent(
    line: dict[str, Any], label: str, body: str,
) -> tuple[float | None, str | None]:
    """Find the first body word's real X coordinate from native occurrences.

    The previous estimate based on marker width and font size could place the
    expected body start several points to the right of the actual glyphs. A
    wrapped continuation then failed the indentation test and was emitted as
    an unrelated paragraph. Occurrence geometry is authoritative when present;
    heuristic estimation remains only as a fallback for synthetic/unit inputs.
    """
    occurrences = line.get("position_occurrences") or []
    body_match = re.search(r"[^\W_]+(?:['’][^\W_]+)?", str(body or ""), flags=re.UNICODE)
    if not occurrences or body_match is None:
        return None, None

    wanted = _normalize_position_token(body_match.group(0))
    if not wanted:
        return None, None
    box = _box(line)
    font_size = float(line.get("font_size") or 10.0)
    baseline_y = box[1]
    marker_token = _normalize_position_token(label)
    marker_occurrences = [
        row for row in occurrences
        if _normalize_position_token(row.get("text")) == marker_token
        and isinstance(row.get("bbox"), (tuple, list)) and len(row["bbox"]) >= 4
    ]
    marker_right = max((float(row["bbox"][2]) for row in marker_occurrences), default=box[0])

    candidates = []
    for row in occurrences:
        if _normalize_position_token(row.get("text")) != wanted:
            continue
        occurrence_box = row.get("bbox")
        if not isinstance(occurrence_box, (tuple, list)) or len(occurrence_box) < 4:
            continue
        x0, y0, x1, y1 = (float(value) for value in occurrence_box[:4])
        if x0 < marker_right - 1.0:
            continue
        if abs(y0 - baseline_y) > max(4.0, font_size * 0.55):
            continue
        candidates.append((x0, abs(y0 - baseline_y), str(row.get("occurrence_id") or "")))
    if not candidates:
        return None, None
    x0, _distance, occurrence_id = min(candidates)
    return x0, occurrence_id or None


def _candidate(label: str, body: str, line: dict[str, Any], *, page_number: int, block_index: int, line_index: int) -> dict[str, Any]:
    bbox = _box(line)
    font_size = float(line.get("font_size") or 10.0)
    measured_body_indent, body_indent_occurrence_id = _position_derived_body_indent(line, label, body)
    body_indent = measured_body_indent if measured_body_indent is not None else (
        bbox[0] + max(14.0, min(28.0, len(label) * font_size * 0.55 + 7.0))
    )
    return {
        "label": label,
        "body": body.strip(),
        "family": _family(label),
        "bbox": bbox,
        "indent": bbox[0],
        "body_indent": body_indent,
        "body_indent_source": "position_occurrence" if measured_body_indent is not None else "font_size_estimate",
        "body_indent_occurrence_id": body_indent_occurrence_id,
        "font_size": font_size,
        "bold": bool(line.get("bold")),
        "text": str(line.get("text") or ""),
        "page_number": page_number,
        "block_index": block_index,
        "line_index": line_index,
        "source_block_index": line.get("source_block_index", block_index),
        "source_line_index": line.get("source_line_index", line_index),
    }


def _split_inline_bullets(line: dict[str, Any], *, page_number: int, block_index: int, line_index: int) -> list[dict[str, Any]]:
    """Split a clearly repeated bullet sequence contained in one extracted line."""
    text = str(line.get("text") or "").strip()
    marker_pattern = re.compile(rf"(?<!\S)(?P<label>[{_BULLET_CLASS}])\s+(?=\S)")
    matches = list(marker_pattern.finditer(text))
    if len(matches) < 2 or matches[0].start() != 0:
        return []
    results: list[dict[str, Any]] = []
    for index, match in enumerate(matches):
        body_start = match.end()
        body_end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[body_start:body_end].strip()
        if not body:
            return []
        results.append(_candidate(
            match.group("label"), body, line, page_number=page_number,
            block_index=block_index, line_index=line_index * 100 + index,
        ))
    return results


def _exercise_prompt_match(line: dict[str, Any], text: str) -> re.Match[str] | None:
    """Recognize a numbered worksheet exercise prompt as a list boundary.

    Many PDFs encode a circled exercise number as a plain number followed by
    a tab (for example, ``1\tRead. ...``). Mixed bold/regular instruction
    text can make line-level bold metadata false, so the tab marker plus an
    instruction verb is the primary signal. Punctuated markers require bold
    styling or a standalone imperative clause such as ``Read.``.
    """
    value = str(text or "").strip()
    tab_match = _LEADING_TAB_NUMBER.match(value)
    if tab_match:
        body = str(tab_match.group("body") or "").lstrip()
        if _WORKSHEET_INSTRUCTION_CUES.match(body):
            return tab_match

    punctuated_match = _LEADING_PUNCTUATED.match(value)
    if not punctuated_match:
        return None
    body = str(punctuated_match.group("body") or "").lstrip()
    if not _WORKSHEET_INSTRUCTION_CUES.match(body):
        return None
    imperative_clause = re.match(
        r"^(?:read|look\s+at|work\s+with|match|circle|complete|fill(?:\s+in)?|write|listen|check|choose|unscramble|answer|underline|correct|put|make|tell|discuss|draw|number|label|describe|compare|ask|repeat|say|select)\s*[.!?](?:\s|$)",
        body,
        re.I,
    )
    if bool(line.get("bold")) or imperative_clause:
        return punctuated_match
    return None


def _is_bold_worksheet_instruction(line: dict[str, Any], text: str) -> bool:
    """Compatibility helper for bold exercise prompts."""
    match = _exercise_prompt_match(line, text)
    return bool(match and bool(line.get("bold")))

def parse_list_marker(line: dict[str, Any], *, page_number: int = 1, block_index: int = 0, line_index: int = 0) -> list[dict[str, Any]]:
    """Return one or more list-item candidates for a line, or an empty list.

    Number-only chart labels such as ``a.`` are not accepted because an item
    must have a non-empty body. Plain numeric labels without punctuation are
    accepted only when the source separates them with a tab or 2+ spaces.
    Numbered worksheet exercise prompts (e.g. ``1 Read. ...``) become their
    own independent root-list item. A new exercise prompt closes the previous
    list stack so consecutive exercise numbers cannot be merged into one L.
    """
    text = str(line.get("text") or "").strip()
    if not text:
        return []

    # Numbered exercise prompts start independent activities. Preserve the
    # marker as an LI in its own root L so the following question list can be
    # nested beneath this exercise without merging with the previous exercise.
    exercise_match = _exercise_prompt_match(line, text)
    if exercise_match:
        candidate = _candidate(
            exercise_match.group("label"), exercise_match.group("body"), line,
            page_number=page_number, block_index=block_index, line_index=line_index,
        )
        candidate["is_exercise_prompt"] = True
        candidate["exercise_prompt_evidence"] = [
            "numbered_worksheet_exercise_marker",
            "instruction_verb_after_exercise_marker",
            "explicit_exercise_boundary",
        ]
        return [candidate]

    if _is_bold_worksheet_instruction(line, text):
        return []
    inline = _split_inline_bullets(
        line, page_number=page_number, block_index=block_index, line_index=line_index
    )
    if inline:
        return inline

    for pattern in (_LEADING_BULLET, _LEADING_PUNCTUATED, _LEADING_TAB_NUMBER):
        match = pattern.match(text)
        if match:
            label = match.group("label")
            body = match.group("body")
            if body.strip():
                return [_candidate(
                    label, body, line, page_number=page_number,
                    block_index=block_index, line_index=line_index,
                )]
    return []


def _union_bbox(boxes: list[list[float]]) -> list[float] | None:
    if not boxes:
        return None
    return [
        min(box[0] for box in boxes), min(box[1] for box in boxes),
        max(box[2] for box in boxes), max(box[3] for box in boxes),
    ]


def _new_list(page_number: int, sequence: int, parent_body_id: str | None, item: dict[str, Any]) -> dict[str, Any]:
    list_id = f"p{page_number:04d}-list-{sequence:03d}"
    return {
        "element_id": list_id,
        "parent_proposal_id": parent_body_id,
        "tag_role": "L",
        "suggested_role": "L",
        "activity_role": "list_container",
        "text": "",
        "bbox_boxes": [item["bbox"]],
        "bbox": list(item["bbox"]),
        "indent": float(item["indent"]),
        "family": item["family"],
        "last_item": None,
        "last_top": float(item["bbox"][1]),
        "last_bottom": float(item["bbox"][3]),
        "last_font_size": float(item["font_size"]),
        "last_label": None,
        "item_count": 0,
    }


def _make_item_node(page_number: int, list_node: dict[str, Any], item: dict[str, Any], item_index: int) -> dict[str, Any]:
    list_id = str(list_node["element_id"])
    li_id = f"{list_id}-li-{item_index:03d}"
    return {
        "element_id": li_id,
        "parent_proposal_id": list_id,
        "tag_role": "LI",
        "suggested_role": "LI",
        "activity_role": "exercise_prompt_item" if item.get("is_exercise_prompt") else "list_item",
        "page_number": page_number,
        "text": "",
        "bbox": list(item["bbox"]),
        "confidence": 0.90,
        "evidence": ["visible_list_marker", "item_body_text", "reading_order_geometry"],
        "review_required": True,
        "_label": {
            "element_id": f"{li_id}-lbl",
            "parent_proposal_id": li_id,
            "tag_role": "Lbl",
            "suggested_role": "Lbl",
            "activity_role": "list_label_bullet" if item["family"] == "bullet" else "list_label_ordered",
            "text": item["label"],
            "bbox": list(item.get("label_bbox") or item["bbox"]),
            "confidence": 0.95,
            "evidence": ["visible_list_marker", "source_label_preserved"],
            "review_required": True,
        },
        "_body": {
            "element_id": f"{li_id}-body",
            "parent_proposal_id": li_id,
            "tag_role": "LBody",
            "suggested_role": "LBody",
            "activity_role": "list_body",
            "text": "",
            "bbox": list(item.get("body_bbox") or item["bbox"]),
            "confidence": 0.92,
            "evidence": ["text_after_list_marker", "list_item_context"],
            "review_required": True,
        },
        "_paragraphs": [],
        "_indent": float(item["indent"]),
        "_body_indent": float(item["body_indent"]),
        "_last_bottom": float(item["bbox"][3]),
        "_font_size": float(item["font_size"]),
        "_label_text": item["label"],
        "_family": item["family"],
        "_is_exercise_prompt": bool(item.get("is_exercise_prompt")),
        "_page_number": page_number,
    }


def _make_paragraph(
    item_node: dict[str, Any], text: str, bbox: list[float], page_number: int,
    paragraph_index: int, line_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create an item-body P using the shared paragraph boundary module."""
    body_id = item_node["_body"]["element_id"]
    line = {
        **(line_info or {}),
        "text": text,
        "bbox": list(bbox),
        "font_size": float((line_info or {}).get("font_size") or item_node.get("_font_size") or 10.0),
    }
    proposal = paragraph_rules.append_line_to_paragraphs(
        item_node["_paragraphs"], line, page_number,
        parent_proposal_id=body_id,
        id_prefix=body_id,
        activity_role="list_body_paragraph",
        evidence=("list_item_body_text", "preserved_item_context"),
        confidence=0.90,
    )
    if proposal is None:
        raise ValueError("A list item body paragraph requires non-empty text and a valid bbox.")
    # A worksheet sentence can be stored in separate BT/ET objects on either
    # side of a response underline. The writer must be allowed to map each
    # visible text fragment back to this same logical P StructElem.
    proposal["writer_allow_multiple_text_objects"] = True
    item_node["_body"]["bbox"] = _union_bbox([item_node["_body"]["bbox"], bbox]) or bbox
    item_node["bbox"] = _union_bbox([item_node["bbox"], bbox]) or bbox
    item_node["_last_bottom"] = max(item_node["_last_bottom"], float(bbox[3]))
    return proposal


def _append_inline_spans(paragraph: dict[str, Any], page_number: int) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for span_index, candidate in enumerate(detect_inline_span_candidates(str(paragraph.get("text") or "")), start=1):
        output.append({
            "element_id": f"{paragraph['element_id']}-span-{span_index:02d}",
            "parent_proposal_id": paragraph["element_id"],
            "page_number": page_number,
            "tag_role": "Span",
            "suggested_role": "Span",
            "activity_role": candidate["semantic_category"],
            "text": candidate["matched_text"],
            "bbox": paragraph.get("bbox"),
            "confidence": candidate["confidence"],
            "evidence": [candidate["reason"], "inline_text_pattern", "list_body_context"],
            "review_required": True,
            "character_range": [candidate["start"], candidate["end"]],
        })
    return output


def _can_continue_item(
    line: dict[str, Any], item_node: dict[str, Any], *, indent_tolerance: float = 7.0,
) -> bool:
    text = str(line.get("text") or "").strip()
    if not text or _HEADING_CUES.match(text):
        return False
    box = _box(line)
    font_size = float(line.get("font_size") or item_node["_font_size"])
    gap = box[1] - float(item_node["_last_bottom"])
    if gap > max(MAX_CONTINUATION_GAP_PT, 3.5 * font_size):
        return False
    if box[0] < float(item_node["_body_indent"]) - float(indent_tolerance):
        return False
    if font_size > float(item_node["_font_size"]) + 2.0:
        return False
    return True


def _append_continuation(item_node: dict[str, Any], line: dict[str, Any], page_number: int) -> None:
    text = str(line.get("text") or "").strip()
    if not text:
        return
    bbox = _box(line)
    _make_paragraph(
        item_node, text, bbox, page_number, len(item_node["_paragraphs"]) + 1,
        line_info=line,
    )


_ANSWER_QUESTION_INSTRUCTION = re.compile(
    r"\b(?:"
    r"write\s+(?:(?:the|your)\s+)?(?:answers?|responses?)\s+to\s+(?:(?:the|these|following)\s+)?questions?"
    r"|answer\s+(?:(?:all|the|these|following)\s+)?questions?"
    r"|respond\s+to\s+(?:(?:all|the|these|following)\s+)?questions?"
    r"|fill\s+in\s+(?:(?:the|these|following)\s+)?blanks?"
    r"|complete\s+(?:(?:the|these|following)\s+)?(?:sentences?|items?)"
    r")\b",
    re.I,
)


def _item_requests_written_question_answers(item_node: dict[str, Any] | None) -> bool:
    """Whether a parent exercise explicitly asks the learner to answer questions."""
    if not item_node:
        return False
    text = " ".join(
        str(paragraph.get("text") or "")
        for paragraph in item_node.get("_paragraphs", [])
    )
    return bool(_ANSWER_QUESTION_INSTRUCTION.search(text))


def _parent_item_for_body_id(
    stack: list[dict[str, Any]], body_id: str | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Find the active LI/LBody owner for a nested list's parent reference."""
    if not body_id:
        return None, None
    for frame in reversed(stack):
        for item_node in reversed(frame.get("_items", [])):
            if str(item_node.get("_body", {}).get("element_id") or "") == str(body_id):
                return frame, item_node
    return None, None


def _numeric_list_label(label: Any) -> int | None:
    match = re.fullmatch(r"\s*(\d{1,3})[.)]?\s*", str(label or ""))
    return int(match.group(1)) if match else None


def _is_spaced_nested_question_continuation(
    frame: dict[str, Any], item: dict[str, Any], stack: list[dict[str, Any]],
) -> bool:
    """Allow sequential written-answer questions to span blank response areas.

    This exception is deliberately narrow: it applies only to an existing
    nested-question list whose parent exercise explicitly asks for answers to
    questions, whose numeric markers are consecutive, and whose X alignment
    remains stable. Ordinary numbered lists keep the normal adjacency limit.
    """
    if frame.get("activity_role") != "nested_question_list":
        return False
    if frame.get("family") != "ordered_numeric" or item.get("family") != "ordered_numeric":
        return False
    parent_frame, parent_item = _parent_item_for_body_id(
        stack, str(frame.get("parent_proposal_id") or "")
    )
    if parent_item is None or parent_frame is None:
        return False
    if not _item_requests_written_question_answers(parent_item):
        return False
    previous_number = _numeric_list_label(frame.get("last_label"))
    current_number = _numeric_list_label(item.get("label"))
    if previous_number is None or current_number != previous_number + 1:
        return False
    if abs(float(item.get("indent", 0.0)) - float(frame.get("indent", 0.0))) > NESTED_QUESTION_INDENT_TOLERANCE_PT:
        return False
    parent_body_indent = float(parent_item.get("_body_indent", parent_item.get("_indent", 0.0)))
    if float(item.get("indent", 0.0)) < parent_body_indent - 5.0:
        return False
    gap = float(item["bbox"][1]) - float(frame.get("last_bottom", item["bbox"][1]))
    if gap < -SAME_ROW_TOLERANCE_PT or gap > MAX_SPACED_NESTED_QUESTION_GAP_PT:
        return False
    return True


def _frame_can_accept(frame: dict[str, Any], item: dict[str, Any], same_row: bool) -> bool:
    if frame["family"] != item["family"]:
        return False
    if same_row:
        return True
    font_size = max(float(frame["last_font_size"]), float(item["font_size"]))
    gap = float(item["bbox"][1]) - float(frame["last_bottom"])
    return gap <= MAX_ADJACENT_ITEM_GAP_FACTOR * font_size


def _append_item_to_frame(frame: dict[str, Any], item: dict[str, Any], page_number: int) -> dict[str, Any]:
    frame["item_count"] += 1
    node = _make_item_node(page_number, frame, item, frame["item_count"])
    if item["body"]:
        body_bbox = list(item.get("body_bbox") or item["bbox"])
        body_line_info = item.get("body_line_info") or item
        _make_paragraph(
            node, item["body"], body_bbox, page_number, 1,
            line_info=body_line_info,
        )
    frame["last_item"] = node
    frame["last_top"] = float(item["bbox"][1])
    frame["last_bottom"] = float(item["bbox"][3])
    frame["last_font_size"] = float(item["font_size"])
    frame["last_label"] = item["label"]
    frame["bbox_boxes"].append(item["bbox"])
    frame["bbox"] = _union_bbox(frame["bbox_boxes"]) or frame["bbox"]
    return node


def _serialize_list_tree(root_lists: list[dict[str, Any]], page_number: int) -> list[dict[str, Any]]:
    proposals: list[dict[str, Any]] = []

    def visit(list_node: dict[str, Any]) -> None:
        list_proposal = {
            "element_id": list_node["element_id"],
            "parent_proposal_id": list_node.get("parent_proposal_id"),
            "page_number": page_number,
            "tag_role": "L",
            "suggested_role": "L",
            "activity_role": list_node.get("activity_role") or "list_container",
            "text": "",
            "bbox": list_node.get("bbox"),
            "confidence": 0.91,
            "evidence": list_node.get("evidence") or ["consecutive_item_markers", "indentation_and_reading_order"],
            "review_required": True,
        }
        proposals.append(list_proposal)
        for item_node in list_node.get("_items", []):
            li = {key: value for key, value in item_node.items() if not key.startswith("_")}
            proposals.append(li)
            label = dict(item_node["_label"])
            label["page_number"] = page_number
            proposals.append(label)
            if item_node["_family"] == "bullet":
                proposals.append({
                    "element_id": f"{label['element_id']}-bullet-span",
                    "parent_proposal_id": label["element_id"],
                    "page_number": page_number,
                    "tag_role": "Span",
                    "suggested_role": "Span",
                    "activity_role": "list_bullet_marker",
                    "text": item_node["_label_text"],
                    "actual_text": "Bullet ",
                    "bbox": label.get("bbox"),
                    "confidence": 0.98,
                    "evidence": ["unordered_list_marker", "accessibility_bullet_actualtext"],
                    "review_required": True,
                })
            body = dict(item_node["_body"])
            body["page_number"] = page_number
            proposals.append(body)
            for paragraph in item_node.get("_paragraphs", []):
                # Paragraph owns line/column continuation decisions. Remove its
                # private rolling-line state from the serialized proposal.
                proposals.append({key: value for key, value in paragraph.items() if not key.startswith("_")})
                # Inline Span children follow their owning P so the tag writer
                # can construct P -> Span while keeping the entire P in LBody.
                proposals.extend(_append_inline_spans(paragraph, page_number))
            for child_list in item_node.get("_nested_lists", []):
                visit(child_list)

    for root in root_lists:
        visit(root)
    return proposals


def _merge_text_lines(lines: list[dict[str, Any]]) -> dict[str, Any]:
    if len(lines) == 1:
        return lines[0]
    boxes = [_box(line) for line in lines]
    return {
        "text": " ".join(str(line.get("text") or "").strip() for line in lines if str(line.get("text") or "").strip()),
        "bbox": _union_bbox(boxes),
        "font_size": max(float(line.get("font_size") or 0.0) for line in lines),
        "bold": any(bool(line.get("bold")) for line in lines),
    }




_MULTIPLE_CHOICE_PROMPT_CUES = re.compile(
    r"^(?:choose|select|circle|answer)\b|^(?:which|what|who|where|when|why|how|is|are|am|do|does|did|can|could|would|should|have|has)\b",
    re.I,
)
_OPTION_MARKER_ONLY = re.compile(r"^\s*(?P<label>[A-Da-d][.)])\s*$")
_OPTION_MARKER_WITH_BODY = re.compile(r"^\s*(?P<label>[A-Da-d][.)])\s+(?P<body>\S.*)$")
_OPTION_MARKER_ANY = re.compile(r"^\s*(?P<label>[A-Da-d][.)])(?:\s+(?P<body>\S.*))?$")
_NON_CHOICE_ACTIVITY_CUES = re.compile(r"\b(?:chart|table|match|matching|column|row|word bank|categories)\b", re.I)


def _is_multiple_choice_question(text: str) -> bool:
    """Return True only for an explicit question or an answer-selection prompt."""
    value = str(text or "").strip()
    if not value:
        return False
    return value.endswith("?") or bool(_MULTIPLE_CHOICE_PROMPT_CUES.match(value))


def _multiple_choice_question_candidate(
    line: dict[str, Any], *, page_number: int, block_index: int, line_index: int
) -> dict[str, Any] | None:
    """Parse a numbered question, including bold selection prompts normally excluded."""
    text = str(line.get("text") or "").strip()
    candidates = parse_list_marker(
        line, page_number=page_number, block_index=block_index, line_index=line_index
    )
    candidate = next((row for row in candidates if row["family"] == "ordered_numeric"), None)
    if candidate is None and _is_bold_worksheet_instruction(line, text):
        match = _LEADING_PUNCTUATED.match(text)
        if match and match.group("label")[:1].isdigit():
            candidate = _candidate(
                match.group("label"), match.group("body"), line,
                page_number=page_number, block_index=block_index, line_index=line_index,
            )
    if candidate is None or not _is_multiple_choice_question(candidate["body"]):
        return None
    candidate.setdefault("label_bbox", _box(line))
    candidate.setdefault("body_bbox", _box(line))
    return candidate


def _option_candidate_from_records(
    records: list[dict[str, Any]], index: int, page_number: int
) -> tuple[dict[str, Any], int] | None:
    """Parse an uppercase option label and its body, including a separate body line.

    The return index is the last source record consumed. Separate marker/body
    text blocks are accepted only when their geometry puts them on the same or
    immediately following baseline and the body is not another marker.
    """
    record = records[index]
    line = record["line"]
    text = str(line.get("text") or "").strip()
    match = _OPTION_MARKER_WITH_BODY.match(text)
    if match:
        return (
            _candidate(
                match.group("label"), match.group("body"), line,
                page_number=page_number, block_index=record["block_index"],
                line_index=record["line_index"],
            ),
            index,
        )

    marker_match = _OPTION_MARKER_ONLY.match(text)
    if not marker_match or index + 1 >= len(records):
        return None
    body_record = records[index + 1]
    body_line = body_record["line"]
    body_text = str(body_line.get("text") or "").strip()
    if not body_text or _OPTION_MARKER_WITH_BODY.match(body_text) or _OPTION_MARKER_ONLY.match(body_text):
        return None
    marker_box = _box(line)
    body_box = _box(body_line)
    font_size = float(line.get("font_size") or body_line.get("font_size") or 10.0)
    vertical_gap = body_box[1] - marker_box[1]
    if abs(vertical_gap) > max(SAME_ROW_TOLERANCE_PT, 1.5 * font_size):
        return None
    if body_box[0] < marker_box[0] - 2.0 or body_box[0] > marker_box[0] + 70.0:
        return None
    candidate = _candidate(
        marker_match.group("label"), body_text, body_line,
        page_number=page_number, block_index=body_record["block_index"],
        line_index=body_record["line_index"],
    )
    candidate["label_bbox"] = marker_box
    candidate["body_bbox"] = body_box
    candidate["bbox"] = _union_bbox([marker_box, body_box]) or body_box
    candidate["indent"] = marker_box[0]
    candidate["body_indent"] = body_box[0]
    candidate["text"] = f"{text} {body_text}"
    candidate["body_line_info"] = dict(body_line)
    candidate["source_marker_line"] = dict(line)
    return candidate, index + 1


def _recognize_multiple_choice_groups(
    blocks: list[dict[str, Any]], page_number: int
) -> tuple[dict[tuple[int, int], dict[str, Any]], dict[tuple[int, int], dict[str, Any]]]:
    """Find conservative numbered-question + A/B/C... option groups.

    Three or more consecutive uppercase choices with non-empty bodies are
    required. The question must be an explicit question or an answer-selection
    prompt. This avoids treating chart headings, matching columns, and isolated
    alphabetic labels as choice lists.
    """
    records: list[dict[str, Any]] = []
    for block_index, block in enumerate(blocks):
        for line_index, raw_line in enumerate(block.get("lines", [])):
            if not str(raw_line.get("text") or "").strip():
                continue
            line = dict(raw_line)
            line.setdefault("source_block_index", block_index)
            line.setdefault("source_line_index", line_index)
            records.append({
                "line": line,
                "block_index": block_index,
                "line_index": line_index,
            })

    groups: dict[tuple[int, int], dict[str, Any]] = {}
    review_rows: dict[tuple[int, int], dict[str, Any]] = {}
    consumed: set[int] = set()
    for question_index, question_record in enumerate(records):
        if question_index in consumed:
            continue
        question = _multiple_choice_question_candidate(
            question_record["line"], page_number=page_number,
            block_index=question_record["block_index"],
            line_index=question_record["line_index"],
        )
        if question is None:
            raw_text = str(question_record["line"].get("text") or "")
            raw_match = _LEADING_PUNCTUATED.match(raw_text.strip())
            is_bold_instruction = _is_bold_worksheet_instruction(question_record["line"], raw_text.strip())
            is_chart_or_matching_prompt = bool(
                raw_match and raw_match.group("label")[:1].isdigit()
                and _NON_CHOICE_ACTIVITY_CUES.search(raw_match.group("body") or "")
            )
            if is_bold_instruction or is_chart_or_matching_prompt:
                review_rows.update(_multiple_choice_review_rows(records, question_index + 1, page_number))
            continue

        # The first option should follow the prompt closely. Allow one short
        # continuation line for a wrapped question, but do not cross another
        # numbered marker or an unrelated paragraph.
        first_option_index = question_index + 1
        prompt_continuations: list[dict[str, Any]] = []
        while first_option_index < len(records):
            probe = records[first_option_index]["line"]
            probe_text = str(probe.get("text") or "").strip()
            option_probe = _option_candidate_from_records(records, first_option_index, page_number)
            if option_probe is not None:
                break
            if parse_list_marker(
                probe, page_number=page_number,
                block_index=records[first_option_index]["block_index"],
                line_index=records[first_option_index]["line_index"],
            ):
                break
            if len(prompt_continuations) >= 1 or not probe_text:
                break
            probe_box = _box(probe)
            q_box = _box(question_record["line"])
            if probe_box[1] - q_box[3] > max(24.0, 2.5 * float(question["font_size"])):
                break
            prompt_continuations.append(probe)
            first_option_index += 1

        if first_option_index >= len(records):
            continue
        first_parsed = _option_candidate_from_records(records, first_option_index, page_number)
        if first_parsed is None:
            review_rows.update(_multiple_choice_review_rows(records, first_option_index, page_number))
            continue
        first_option, _first_last_index = first_parsed
        if str(first_option["label"]).upper() not in {"A.", "A)"}:
            continue
        question_bottom = max(
            _box(question_record["line"])[3],
            max((_box(row)[3] for row in prompt_continuations), default=0.0),
        )
        first_top = _box(records[first_option_index]["line"])[1]
        if first_top < question_bottom - SAME_ROW_TOLERANCE_PT:
            continue
        if first_top - question_bottom > max(72.0, 5.5 * float(question["font_size"])):
            continue

        options: list[dict[str, Any]] = []
        option_record_indexes: list[int] = []
        expected_letter = "A"
        cursor = first_option_index
        previous_box: list[float] | None = None
        while cursor < len(records):
            parsed = _option_candidate_from_records(records, cursor, page_number)
            if parsed is None:
                break
            option, last_index = parsed
            if str(option["label"])[0].upper() != expected_letter:
                break
            option_box = _box(option)
            if previous_box is not None:
                gap = option_box[1] - previous_box[3]
                if gap < -SAME_ROW_TOLERANCE_PT or gap > max(
                    48.0, 3.8 * float(option["font_size"])
                ):
                    break
                if abs(option_box[0] - options[0]["indent"]) > 36.0:
                    break
            options.append(option)
            option_record_indexes.extend(range(cursor, last_index + 1))
            previous_box = option_box
            expected_letter = chr(ord(expected_letter) + 1)
            cursor = last_index + 1

        if len(options) < 3:
            review_rows.update(_multiple_choice_review_rows(records, first_option_index, page_number))
            continue

        # Keep any accepted question continuation inside the same prompt P.
        if prompt_continuations:
            question["body"] = " ".join(
                [question["body"]] + [str(row.get("text") or "").strip() for row in prompt_continuations]
            ).strip()
            question["bbox"] = _union_bbox(
                [question["bbox"]] + [_box(row) for row in prompt_continuations]
            ) or question["bbox"]
            question["body_bbox"] = question["bbox"]
            question["body_line_info"] = {
                **question_record["line"],
                "text": question["body"],
                "bbox": question["bbox"],
            }

        groups[(question_record["block_index"], question_record["line_index"])] = {
            "question": question,
            "options": options,
            "consumed_records": set(option_record_indexes + list(range(question_index + 1, first_option_index))),
            "consumed_keys": {
                (records[index]["block_index"], records[index]["line_index"])
                for index in option_record_indexes + list(range(question_index + 1, first_option_index))
            },
        }
        consumed.update(option_record_indexes)
        consumed.update(range(question_index + 1, first_option_index))

    # Coordinate-first horizontal grids are a separate detector because the
    # choices may all share one baseline while occupying different X columns.
    # This is intentionally merged into the same proposal/list pipeline: the
    # detector supplies question-to-option associations, while this module
    # remains responsible for the normal L/LI/Lbl/LBody/P hierarchy.
    grid_groups = multiple_choice_grid.detect_horizontal_multiple_choice_grids(
        blocks, page_number
    )
    for key, grid_group in grid_groups.items():
        if key in groups:
            continue
        question_line = dict(grid_group["question_line"])
        question = _candidate(
            str(grid_group["question_label"]),
            str(grid_group["question_body"]),
            question_line,
            page_number=page_number,
            block_index=int(grid_group["question_block_index"]),
            line_index=int(grid_group["question_line_index"]),
        )
        question_parts = _position_split_bboxes(question_line, question["label"])
        if question_parts:
            question["label_bbox"], question["body_bbox"] = question_parts
            question["body_line_info"] = {
                **question_line,
                "text": question["body"],
                "bbox": list(question["body_bbox"]),
            }
        else:
            question.setdefault("label_bbox", _box(question_line))
            question.setdefault("body_bbox", _box(question_line))

        options: list[dict[str, Any]] = []
        for option in grid_group["options"]:
            option_line = dict(option["line"])
            candidate = _candidate(
                str(option["label"]),
                str(option["body"]),
                option_line,
                page_number=page_number,
                block_index=int(option["block_index"]),
                line_index=int(option["line_index"]),
            )
            option_parts = _position_split_bboxes(option_line, candidate["label"])
            if option_parts:
                candidate["label_bbox"], candidate["body_bbox"] = option_parts
            else:
                candidate["label_bbox"] = _box(option_line)
                candidate["body_bbox"] = _box(option_line)
            candidate["body_line_info"] = {
                **option_line,
                "text": candidate["body"],
                "bbox": list(candidate["body_bbox"]),
            }
            candidate["text"] = str(option_line.get("text") or "")
            candidate["grid_option_column_x"] = _box(option_line)[0]
            options.append(candidate)

        if len(options) < 3:
            continue
        groups[key] = {
            "question": question,
            "options": options,
            "consumed_keys": set(grid_group.get("consumed_keys", set())),
            "grid_evidence": list(grid_group.get("evidence", [])),
        }

    return groups, review_rows


def _position_split_bboxes(
    line: dict[str, Any], label: str
) -> tuple[list[float], list[float]] | None:
    """Use word-occurrence geometry to separate a list marker from its body."""
    occurrences = line.get("position_occurrences")
    if not isinstance(occurrences, list) or not occurrences:
        return None
    wanted = str(label or "")[:1].casefold()
    marker_index = next((
        index for index, occurrence in enumerate(occurrences)
        if str(occurrence.get("text") or "").strip().casefold().startswith(wanted)
    ), None)
    if marker_index is None:
        return None
    marker_bbox = occurrences[marker_index].get("bbox")
    body_boxes = [
        row.get("bbox") for row in occurrences[marker_index + 1:]
        if isinstance(row.get("bbox"), (list, tuple)) and len(row["bbox"]) >= 4
    ]
    if not isinstance(marker_bbox, (list, tuple)) or len(marker_bbox) < 4 or not body_boxes:
        return None
    body_bbox = _union_bbox([[float(value) for value in box[:4]] for box in body_boxes])
    if body_bbox is None:
        return None
    return [float(value) for value in marker_bbox[:4]], body_bbox


def _multiple_choice_review_rows(
    records: list[dict[str, Any]], start_index: int, page_number: int
) -> dict[tuple[int, int], dict[str, Any]]:
    """Preserve incomplete A/B/C-like sequences as reviewable paragraph content."""
    rows: dict[tuple[int, int], dict[str, Any]] = {}
    labels: list[tuple[int, str]] = []
    cursor = start_index
    while cursor < len(records) and len(labels) < 5:
        record = records[cursor]
        line = record["line"]
        match = _OPTION_MARKER_ANY.match(str(line.get("text") or "").strip())
        if not match:
            break
        labels.append((cursor, match.group("label")))
        cursor += 1
        if not match.group("body") and cursor < len(records):
            next_line = records[cursor]["line"]
            next_text = str(next_line.get("text") or "").strip()
            next_box = _box(next_line)
            marker_box = _box(line)
            font_size = float(line.get("font_size") or next_line.get("font_size") or 10.0)
            if (
                next_text and not _OPTION_MARKER_ANY.match(next_text)
                and abs(next_box[1] - marker_box[1]) <= max(SAME_ROW_TOLERANCE_PT, 1.5 * font_size)
                and marker_box[0] - 2.0 <= next_box[0] <= marker_box[0] + 70.0
            ):
                cursor += 1

    letters = [label[0].upper() for _, label in labels]
    if len(labels) < 2 or not letters or letters[0] != "A":
        return rows
    if any(ord(letters[index]) != ord(letters[index - 1]) + 1 for index in range(1, len(letters))):
        return rows

    for record_index, _label in labels:
        record = records[record_index]
        line = record["line"]
        text = str(line.get("text") or "").strip()
        match = _OPTION_MARKER_ANY.match(text)
        combined = dict(line)
        if match and not match.group("body"):
            body_index = record_index + 1
            if body_index < len(records):
                body_line = records[body_index]["line"]
                body_text = str(body_line.get("text") or "").strip()
                if body_text and not _OPTION_MARKER_ANY.match(body_text):
                    combined["text"] = f"{text} {body_text}"
                    combined["bbox"] = _union_bbox([_box(line), _box(body_line)])
                    rows[(records[body_index]["block_index"], records[body_index]["line_index"])] = {"skip": True}
        combined.update({
            "page_number": page_number,
            "role_override": "P",
            "activity_role_override": "multiple_choice_review_candidate",
            "confidence_override": 0.55,
            "evidence_override": "incomplete_or_non_choice_alphabetic_sequence",
        })
        rows[(record["block_index"], record["line_index"])] = combined
    return rows


def build_list_rule_output(blocks: list[dict[str, Any]], page_number: int) -> dict[str, Any]:
    """Detect complete lists and create ``L > LI > Lbl + LBody`` proposals.

    Consecutive marker rows at the same indentation form one L. A larger
    indentation starts a nested L under the current item's LBody. Non-list text
    indented as item content is added as P to that same LBody; ordinary content
    between lists closes the current L. Visual row grouping permits multi-column
    bullet rows without treating the second column as a nested list.
    """
    roots: list[dict[str, Any]] = []
    stack: list[dict[str, Any]] = []
    non_list_items: list[dict[str, Any]] = []
    list_count = 0
    marker_count = 0
    # The active stack is only a reading-order cursor. It is not the source of
    # truth for structural ownership because a family transition can close a
    # frame while a child list still belongs under that LI's LBody.
    body_owner_by_id: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    multiple_choice_groups, multiple_choice_review_rows = _recognize_multiple_choice_groups(blocks, page_number)
    consumed_multiple_choice_keys: set[tuple[int, int]] = set()

    def new_frame(item: dict[str, Any], parent_body_id: str | None) -> dict[str, Any]:
        nonlocal list_count
        list_count += 1
        frame = _new_list(page_number, list_count, parent_body_id, item)
        frame["_items"] = []
        if parent_body_id is None:
            roots.append(frame)
        else:
            owner = body_owner_by_id.get(str(parent_body_id))
            parent_item = owner[1] if owner is not None else None
            if parent_item is not None:
                parent_item.setdefault("_nested_lists", []).append(frame)
        return frame

    def close_stack() -> None:
        stack.clear()

    def process_candidate(item: dict[str, Any]) -> None:
        nonlocal marker_count
        marker_count += 1
        if item.get("is_exercise_prompt"):
            # Each numbered exercise starts a distinct top-level L. In
            # particular, exercise 1 and exercise 2 must not become sibling LI
            # elements in one shared root list merely because they are close
            # together and use consecutive numeric markers.
            close_stack()
            exercise_frame = new_frame(item, None)
            exercise_frame["activity_role"] = "exercise_list"
            exercise_frame["evidence"] = list(item.get("exercise_prompt_evidence") or [
                "numbered_worksheet_exercise_marker",
                "instruction_verb_after_exercise_marker",
                "explicit_exercise_boundary",
            ])
            stack.append(exercise_frame)
        else:
            while stack:
                top = stack[-1]
                same_row = abs(float(item["bbox"][1]) - float(top["last_top"])) <= SAME_ROW_TOLERANCE_PT
                indent_delta = float(item["indent"]) - float(top["indent"])
                if same_row:
                    # Separate columns on the same visual row are sibling LI nodes.
                    break
                if indent_delta >= NESTED_INDENT_PT and top.get("last_item") is not None:
                    parent_item = top["last_item"]
                    # A nested L is a child of the current LI's LBody, never a
                    # flattened sibling under the parent L.
                    parent_body_id = parent_item["_body"]["element_id"]
                    if stack[-1].get("_last_nested_indent") == float(item["indent"]):
                        nested = next((x for x in reversed(stack) if x.get("parent_proposal_id") == parent_body_id and x.get("indent") == float(item["indent"])), None)
                    else:
                        nested = None
                    if nested is None:
                        nested = new_frame(item, parent_body_id)
                        parent_question_text = " ".join(
                            str(paragraph.get("text") or "")
                            for paragraph in parent_item.get("_paragraphs", [])
                        )
                        is_answer_choice = (
                            item.get("family") == "ordered_alpha"
                            and re.fullmatch(r"\s*[A-Da-d][.)]?\s*", str(item.get("label") or "")) is not None
                            and _is_multiple_choice_question(parent_question_text)
                        )
                        if is_answer_choice and parent_item.get("_family") == "ordered_numeric":
                            nested["activity_role"] = "multiple_choice_options_list"
                            nested["evidence"] = [
                                "numbered_question_context",
                                "indented_alphabetic_answer_choice_markers",
                                "question_lbody_retained_as_parent",
                            ]
                        elif (
                            item.get("family") == "ordered_numeric"
                            and _item_requests_written_question_answers(parent_item)
                        ):
                            nested["activity_role"] = "nested_question_list"
                            nested["evidence"] = [
                                "parent_exercise_requests_written_answers_to_questions",
                                "indented_sequential_numeric_question_markers",
                                "question_positions_within_parent_exercise",
                            ]
                        elif parent_item.get("_is_exercise_prompt"):
                            nested["activity_role"] = "exercise_question_list"
                            nested["evidence"] = [
                                "question_markers_nested_under_numbered_exercise",
                                "exercise_instruction_and_question_sequence",
                                "separate_exercise_boundary_preserved",
                            ]
                        stack.append(nested)
                    break
                if indent_delta <= -NESTED_INDENT_PT:
                    stack.pop()
                    continue
                # Same visual level: continue only a compatible marker family and
                # a reasonable vertical sequence; otherwise begin a distinct L.
                if _frame_can_accept(top, item, same_row) or _is_spaced_nested_question_continuation(top, item, stack):
                    break
                previous_item = top.get("last_item")
                is_answer_choice = (
                    item.get("family") == "ordered_alpha"
                    and re.fullmatch(r"\s*[A-Da-d][.)]?\s*", str(item.get("label") or "")) is not None
                )
                previous_text = " ".join(
                    str(paragraph.get("text") or "")
                    for paragraph in (previous_item or {}).get("_paragraphs", [])
                )
                if (
                    top.get("family") == "ordered_numeric"
                    and previous_item is not None
                    and is_answer_choice
                    and _is_multiple_choice_question(previous_text)
                ):
                    parent_body_id = str(previous_item["_body"]["element_id"])
                    nested_options = new_frame(item, parent_body_id)
                    nested_options["activity_role"] = "multiple_choice_options_list"
                    nested_options["evidence"] = [
                        "numbered_question_context",
                        "ordered_numeric_to_alphabetic_family_transition",
                        "question_lbody_retained_as_parent",
                    ]
                    stack.append(nested_options)
                    break
                parent_body_id = top.get("parent_proposal_id")
                stack.pop()
                while stack and abs(float(item["indent"]) - float(stack[-1]["indent"])) >= NESTED_INDENT_PT:
                    stack.pop()
                new = new_frame(item, parent_body_id)
                stack.append(new)
                break
            else:
                new = new_frame(item, None)
                stack.append(new)

        # If the stack survived by a same-row path or compatible family, the top
        # frame is the owner. An exercise boundary has already replaced the stack
        # with a fresh root frame above.
        if not stack:
            new = new_frame(item, None)
            stack.append(new)
        frame = stack[-1]
        if frame["family"] != item["family"]:
            parent_body_id = frame.get("parent_proposal_id")
            stack.pop()
            new = new_frame(item, parent_body_id)
            stack.append(new)
            frame = new
        same_row = abs(float(item["bbox"][1]) - float(frame["last_top"])) <= SAME_ROW_TOLERANCE_PT
        can_continue_spaced_questions = _is_spaced_nested_question_continuation(frame, item, stack)
        if not (_frame_can_accept(frame, item, same_row) or can_continue_spaced_questions) and frame["item_count"] > 0:
            parent_body_id = frame.get("parent_proposal_id")
            stack.pop()
            new = new_frame(item, parent_body_id)
            stack.append(new)
            frame = new
        node = _append_item_to_frame(frame, item, page_number)
        frame["_items"].append(node)
        body_owner_by_id[str(node["_body"]["element_id"])] = (frame, node)
        # A nested list occupies vertical space inside its parent LBody. Advance
        # the parent's continuity cursor so the next parent LI remains in the
        # same outer L after the nested list finishes.
        if frame.get("parent_proposal_id"):
            parent_frame, parent_item = _parent_item_for_body_id(
                stack, str(frame.get("parent_proposal_id") or "")
            )
            if parent_frame is not None and parent_item is not None:
                parent_item["bbox"] = _union_bbox([parent_item.get("bbox") or item["bbox"], item["bbox"]]) or parent_item.get("bbox")
                parent_item["_body"]["bbox"] = _union_bbox([parent_item["_body"].get("bbox") or item["bbox"], item["bbox"]]) or parent_item["_body"].get("bbox")
                parent_item["_last_bottom"] = max(float(parent_item.get("_last_bottom", item["bbox"][3])), float(item["bbox"][3]))
                parent_frame["last_bottom"] = max(float(parent_frame["last_bottom"]), float(item["bbox"][3]))
                parent_frame["bbox_boxes"].append(item["bbox"])
                parent_frame["bbox"] = _union_bbox(parent_frame["bbox_boxes"]) or parent_frame["bbox"]
        # The first member of a same-row column group can have a far-right x
        # coordinate. The container's indent remains anchored at its leftmost row.
        frame["indent"] = min(float(frame["indent"]), float(item["indent"]))

    def process_non_list(line: dict[str, Any]) -> None:
        text = str(line.get("text") or "").strip()
        if not text:
            return
        owner_frame: dict[str, Any] | None = None
        owner_item: dict[str, Any] | None = None
        for frame in reversed(stack):
            candidate_item = frame.get("last_item")
            # PDF producers sometimes store a wrapped question line as a
            # separate text block and align it slightly left of the text after
            # the numeric marker. Allow that familiar worksheet alignment only
            # inside an explicitly recognized nested question list.
            indent_tolerance = (
                15.0 if frame.get("activity_role") == "nested_question_list" else 7.0
            )
            if candidate_item and _can_continue_item(
                line, candidate_item, indent_tolerance=indent_tolerance
            ):
                owner_frame, owner_item = frame, candidate_item
                break
        if owner_item is not None:
            # Content between members closes any deeper nested list, while the
            # owning parent LI and its LBody remain in place.
            while stack and stack[-1] is not owner_frame:
                stack.pop()
            _append_continuation(owner_item, line, page_number)
            owner_frame["last_bottom"] = max(owner_frame["last_bottom"], _box(line)[3])
            owner_frame["last_top"] = _box(line)[1]
            return
        close_stack()
        non_list_items.append({**line, "page_number": page_number})

    for block_index, block in enumerate(blocks):
        lines = []
        for line_index, raw_line in enumerate(block.get("lines", [])):
            if not str(raw_line.get("text") or "").strip():
                continue
            line = dict(raw_line)
            line.setdefault("source_block_index", block_index)
            line.setdefault("source_line_index", line_index)
            lines.append(line)
        if not lines:
            continue
        # Supply the paragraph rule with source-block column evidence so rows
        # in word banks/tables are not concatenated as one list-body paragraph.
        paragraph_rules.annotate_multi_column_source_blocks(lines)
        current_block_item: dict[str, Any] | None = None
        for line_index, line in enumerate(lines):
            if _MATCHING_ROW.match(str(line.get("text") or "")):
                close_stack()
                non_list_items.append({
                    **line,
                    "page_number": page_number,
                    "role_override": "P",
                    "activity_role_override": "matching_row_candidate",
                    "confidence_override": 0.68,
                    "evidence_override": "two_column_matching_row_pattern",
                })
                current_block_item = None
                continue

            multiple_choice_key = (
                block_index, int(line.get("source_line_index", line_index))
            )
            multiple_choice_group = multiple_choice_groups.get(multiple_choice_key)
            if multiple_choice_group is not None:
                question_candidate = multiple_choice_group["question"]
                process_candidate(question_candidate)
                if not stack or stack[-1].get("last_item") is None:
                    # Defensive fallback: recognition must never fabricate a
                    # nested list if the outer question item could not be built.
                    non_list_items.append({**line, "page_number": page_number})
                    current_block_item = None
                    continue
                parent_frame = stack[-1]
                parent_item = parent_frame["last_item"]
                parent_body_id = parent_item["_body"]["element_id"]
                option_candidates = multiple_choice_group["options"]
                child_frame = new_frame(option_candidates[0], parent_body_id)
                child_frame["activity_role"] = "multiple_choice_options_list"
                child_frame["evidence"] = (
                    ["numbered_question_context", "consecutive_alphabetic_option_markers",
                     "non_empty_option_bodies", "reading_order_and_alignment"]
                    + list(multiple_choice_group.get("grid_evidence", []))
                )
                for option_candidate in option_candidates:
                    option_node = _append_item_to_frame(child_frame, option_candidate, page_number)
                    child_frame["_items"].append(option_node)
                    marker_count += 1
                parent_item["bbox"] = _union_bbox(
                    [parent_item.get("bbox") or question_candidate["bbox"], child_frame.get("bbox")]
                ) or parent_item.get("bbox")
                parent_item["_body"]["bbox"] = _union_bbox(
                    [parent_item["_body"].get("bbox") or question_candidate["bbox"], child_frame.get("bbox")]
                ) or parent_item["_body"].get("bbox")
                parent_item["_last_bottom"] = max(
                    float(parent_item["_last_bottom"]), float(child_frame["bbox"][3])
                )
                parent_frame["last_bottom"] = max(
                    float(parent_frame["last_bottom"]), float(child_frame["bbox"][3])
                )
                parent_frame["bbox_boxes"].append(child_frame["bbox"])
                parent_frame["bbox"] = _union_bbox(parent_frame["bbox_boxes"]) or parent_frame["bbox"]
                consumed_multiple_choice_keys.update(multiple_choice_group.get("consumed_keys", set()))
                current_block_item = None
                continue

            if multiple_choice_key in consumed_multiple_choice_keys:
                continue
            review_row = multiple_choice_review_rows.get(multiple_choice_key)
            if review_row is not None:
                if not review_row.get("skip"):
                    close_stack()
                    non_list_items.append(dict(review_row))
                consumed_multiple_choice_keys.add(multiple_choice_key)
                current_block_item = None
                continue
            candidates = parse_list_marker(
                line, page_number=page_number, block_index=block_index, line_index=line_index
            )
            if candidates:
                # When an item wraps within a single PyMuPDF block, the line
                # sequence is retained in that item's LBody until the next marker.
                for candidate_index, candidate in enumerate(candidates):
                    process_candidate(candidate)
                    current_block_item = stack[-1]["last_item"] if stack else None
                continue
            if current_block_item is not None and line_index > 0:
                _append_continuation(current_block_item, line, page_number)
                if stack and stack[-1].get("last_item") is current_block_item:
                    stack[-1]["last_bottom"] = max(float(stack[-1]["last_bottom"]), _box(line)[3])
                continue
            process_non_list(line)

    proposals = _serialize_list_tree(roots, page_number)
    # Each P's inline spans are appended once at serialization time. Drop the
    # temporary per-item collection to keep proposal objects plain/JSON-safe.
    return {
        "proposals": proposals,
        "non_list_items": non_list_items,
        "list_line_count": marker_count,
        "list_container_count": list_count,
        "nested_list_count": max(0, list_count - len(roots)),
    }


def attach_numbered_blank_response_lists(
    proposals: list[dict[str, Any]],
    page_number: int,
    page_occurrences: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """Convert numbered writing rows into one coordinate-owned list per run.

    Marker text is not always a standalone paragraph. In table cells and some
    worksheet text blocks, ``1.`` is the first word of a longer paragraph (or
    the first word on one of several visual lines).  Native word occurrences
    provide the marker's exact geometry; the matching writing-rule paths provide
    independent evidence that the number is an answer item.

    Lists may be children of an exercise ``LBody`` or of a populated table cell
    (``TD``/``TH``).  Text following each marker is retained as a P inside that
    item's LBody; a matched native writing rule is retained as a blank Span.
    """
    if not proposals:
        return {"lists": 0, "items": 0, "spans": 0}

    proposal_by_id = {
        str(row.get("element_id")): row
        for row in proposals if row.get("element_id")
    }
    marker_token_pattern = re.compile(r"^(?P<number>\d{1,2})[.)]$")
    leading_marker_pattern = re.compile(r"^\s*(?P<label>\d{1,2}[.)])(?=\s|$)")
    allowed_parent_roles = {"LBody", "TD", "TH"}
    allowed_activity_roles = {"list_body_paragraph", "table_cell_paragraph"}

    def normalized_token(value: Any) -> str:
        return re.sub(r"[^\w]", "", str(value or "").casefold(), flags=re.UNICODE)

    def valid_box(raw: Any) -> list[float] | None:
        if not isinstance(raw, (list, tuple)) or len(raw) < 4:
            return None
        try:
            box = [float(value) for value in raw[:4]]
        except (TypeError, ValueError):
            return None
        if box[2] <= box[0] or box[3] < box[1]:
            return None
        return box

    def union_bbox(boxes: list[list[float]]) -> list[float]:
        return [
            min(box[0] for box in boxes), min(box[1] for box in boxes),
            max(box[2] for box in boxes), max(box[3] for box in boxes),
        ]

    occurrences = [
        occurrence for occurrence in (page_occurrences or [])
        if int(occurrence.get("page_number") or page_number) == int(page_number)
        and valid_box(occurrence.get("bbox")) is not None
    ]
    occurrences.sort(key=lambda item: (
        float(item["bbox"][1]), float(item["bbox"][0]),
        int(item.get("extraction_ordinal") or 0),
    ))
    row_occurrences_by_id: dict[str, list[dict[str, Any]]] = {}

    def words_for_row(row: dict[str, Any]) -> list[dict[str, Any]]:
        """Get only word occurrences belonging to this proposal's text and box."""
        row_id = str(row.get("element_id") or f"anonymous-{id(row)}")
        if row_id in row_occurrences_by_id:
            return row_occurrences_by_id[row_id]
        row_box = valid_box(row.get("bbox"))
        text = str(row.get("text") or "")
        counts: dict[str, int] = {}
        for token in re.findall(r"[^\W_]+(?:['’][^\W_]+)?", text.casefold(), flags=re.UNICODE):
            key = normalized_token(token)
            if key:
                counts[key] = counts.get(key, 0) + 1
        selected: list[dict[str, Any]] = []
        if row_box and counts:
            for occurrence in occurrences:
                box = valid_box(occurrence.get("bbox"))
                if box is None:
                    continue
                center_x = (box[0] + box[2]) / 2.0
                center_y = (box[1] + box[3]) / 2.0
                if not (
                    row_box[0] - 2.0 <= center_x <= row_box[2] + 2.0
                    and row_box[1] - 2.0 <= center_y <= row_box[3] + 2.0
                ):
                    continue
                key = normalized_token(occurrence.get("text"))
                if key and counts.get(key, 0) > 0:
                    selected.append(occurrence)
                    counts[key] -= 1
        row_occurrences_by_id[row_id] = selected
        return selected

    def line_groups(words: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        fallback: list[list[dict[str, Any]]] = []
        for word in words:
            line_id = str(word.get("line_id") or "")
            if line_id:
                grouped.setdefault(line_id, []).append(word)
            else:
                box = valid_box(word.get("bbox")) or [0.0, 0.0, 0.0, 0.0]
                match = next((group for group in fallback if abs(
                    float((valid_box(group[0].get("bbox")) or [0, 0, 0, 0])[1]) - box[1]
                ) <= 2.5), None)
                if match is None:
                    fallback.append([word])
                else:
                    match.append(word)
        groups = list(grouped.values()) + fallback
        for group in groups:
            group.sort(key=lambda item: float((valid_box(item.get("bbox")) or [0, 0, 0, 0])[0]))
        groups.sort(key=lambda group: (
            float((valid_box(group[0].get("bbox")) or [0, 0, 0, 0])[1]),
            float((valid_box(group[0].get("bbox")) or [0, 0, 0, 0])[0]),
        ))
        return groups

    # Each record represents one visually leading numeric marker. A single
    # table-cell P may therefore contribute several markers on different lines.
    marker_rows_by_parent: dict[str, list[dict[str, Any]]] = {}
    marker_keys_by_source: dict[str, set[str]] = {}
    marker_occurrence_ids_by_source: dict[str, set[str]] = {}
    for proposal_index, row in enumerate(proposals):
        if row.get("tag_role") != "P" or row.get("activity_role") not in allowed_activity_roles:
            continue
        parent_id = str(row.get("parent_proposal_id") or "")
        parent = proposal_by_id.get(parent_id)
        if not parent or str(parent.get("tag_role") or "") not in allowed_parent_roles:
            continue

        source_id = str(row.get("element_id") or f"anonymous-{proposal_index}")
        row_words = words_for_row(row)
        found_markers: list[tuple[int, dict[str, Any], str]] = []
        for group_index, group in enumerate(line_groups(row_words)):
            if not group:
                continue
            first = group[0]
            first_text = str(first.get("text") or "").strip()
            match = marker_token_pattern.fullmatch(first_text)
            if match:
                found_markers.append((int(match.group("number")), first, first_text))
                continue
            # A few PDF generators expose the number and its punctuation as
            # adjacent words. Accept only a leading numeric token followed by
            # a separate period/parenthesis on the same visual line.
            if re.fullmatch(r"\d{1,2}", first_text) and len(group) > 1:
                punctuation = str(group[1].get("text") or "").strip()
                first_box = valid_box(first.get("bbox")) or [0, 0, 0, 0]
                punctuation_box = valid_box(group[1].get("bbox")) or [0, 0, 0, 0]
                if punctuation in {".", ")"} and 0 <= punctuation_box[0] - first_box[2] <= 5.0:
                    number = int(first_text)
                    combined_box = union_bbox([first_box, punctuation_box])
                    combined = dict(first)
                    combined["bbox"] = combined_box
                    found_markers.append((number, combined, f"{first_text}{punctuation}"))

        # Legacy/synthetic proposals may not be accompanied by a word index.
        # Continue supporting their standalone marker rows and leading-marker
        # paragraphs, but prefer the occurrence-derived exact marker box.
        if not found_markers:
            text = str(row.get("text") or "")
            match = leading_marker_pattern.match(text)
            if match:
                label = match.group("label")
                number_match = re.match(r"\d{1,2}", label)
                if number_match:
                    row_box = _box(row)
                    font_size = float(row.get("font_size") or max(8.0, row_box[3] - row_box[1]))
                    marker_width = min(
                        max(7.0, len(label) * font_size * 0.52),
                        max(7.0, row_box[2] - row_box[0]),
                    )
                    marker_box = [row_box[0], row_box[1], row_box[0] + marker_width, row_box[3]]
                    synthetic = {
                        "occurrence_id": f"{source_id}-leading-marker",
                        "text": label,
                        "bbox": marker_box,
                        "line_id": f"{source_id}-line-0",
                    }
                    found_markers.append((int(number_match.group()), synthetic, label))

        for marker_index, (number, occurrence, label) in enumerate(found_markers):
            marker_box = valid_box(occurrence.get("bbox")) or _box(row)
            occurrence_id = str(occurrence.get("occurrence_id") or f"{source_id}-marker-{marker_index}")
            marker_key = f"{source_id}::{occurrence_id}"
            record = {
                "marker_key": marker_key,
                "proposal_index": proposal_index,
                "source_id": source_id,
                "source_row": row,
                "parent_id": parent_id,
                "number": number,
                "label": label,
                "marker_occurrence": occurrence,
                "marker_occurrence_id": occurrence_id,
                "marker_bbox": marker_box,
                "x": marker_box[0],
                "row_words": row_words,
            }
            marker_rows_by_parent.setdefault(parent_id, []).append(record)
            marker_keys_by_source.setdefault(source_id, set()).add(marker_key)
            if occurrence.get("occurrence_id"):
                marker_occurrence_ids_by_source.setdefault(source_id, set()).add(occurrence_id)

    if not marker_rows_by_parent:
        return {"lists": 0, "items": 0, "spans": 0}

    # Expand native blank candidates into physical horizontal writing rules.
    blank_members: list[dict[str, Any]] = []
    native_sources = {"form_blank_region", "vector_blank_region", "mixed_blank_region"}
    for candidate_index, row in enumerate(proposals):
        if row.get("tag_role") != "Span" or row.get("activity_role") != "blank_response":
            continue
        if row.get("detection_source") not in native_sources or row.get("no_marked_content_required"):
            continue
        boxes = row.get("member_bboxes") or [row.get("bbox")]
        sources = row.get("member_sources") or [row.get("detection_source")]
        for member_index, raw_box in enumerate(boxes):
            box = valid_box(raw_box)
            if box is None:
                continue
            width = box[2] - box[0]
            height = box[3] - box[1]
            if width < 24.0 or height < 0.0 or height > 9.0:
                continue
            source = sources[member_index] if member_index < len(sources) else row.get("detection_source")
            blank_members.append({
                "candidate_index": candidate_index,
                "member_index": member_index,
                "proposal": row,
                "bbox": box,
                "source": str(source or row.get("detection_source") or ""),
            })

    if not blank_members:
        return {"lists": 0, "items": 0, "spans": 0}

    group_candidates: list[dict[str, Any]] = []
    provisional_claimed: set[tuple[int, int]] = set()

    # First group markers by their semantic parent, then by X column. This
    # permits table-cell paragraphs while keeping two independent columns apart.
    for parent_id, parent_markers in marker_rows_by_parent.items():
        parent_markers.sort(key=lambda item: (item["marker_bbox"][1], item["x"]))
        x_columns: list[list[dict[str, Any]]] = []
        for marker in parent_markers:
            column = next((candidate for candidate in x_columns if abs(
                marker["x"] - candidate[0]["x"]
            ) <= 10.0), None)
            if column is None:
                x_columns.append([marker])
            else:
                column.append(marker)

        for column in x_columns:
            column.sort(key=lambda item: item["marker_bbox"][1])
            sequences: list[list[dict[str, Any]]] = []
            active: list[dict[str, Any]] = []
            previous_number: int | None = None
            for marker in column:
                number = int(marker["number"])
                top = float(marker["marker_bbox"][1])
                previous_top = float(active[-1]["marker_bbox"][1]) if active else None
                if not active:
                    # Do not require the first detected member to be number 1.
                    active = [marker]
                elif number == 1:
                    if len(active) >= 2:
                        sequences.append(active)
                    active = [marker]
                elif (
                    previous_number is not None
                    and number == previous_number + 1
                    and previous_top is not None
                    and 0 < top - previous_top <= 160.0
                ):
                    active.append(marker)
                else:
                    if len(active) >= 2:
                        sequences.append(active)
                    active = [marker]
                previous_number = number
            if len(active) >= 2:
                sequences.append(active)

            for sequence in sequences:
                marker_boxes = [item["marker_bbox"] for item in sequence]
                tops = [box[1] for box in marker_boxes]
                gaps = [tops[index + 1] - tops[index] for index in range(len(tops) - 1)]
                positive_gaps = sorted(gap for gap in gaps if gap > 0)
                median_gap = positive_gaps[len(positive_gaps) // 2] if positive_gaps else 30.0
                per_item_members: list[list[dict[str, Any]]] = [[] for _ in sequence]

                for member in blank_members:
                    member_key = (member["candidate_index"], member["member_index"])
                    if member_key in provisional_claimed:
                        continue
                    line_box = member["bbox"]
                    line_x0 = line_box[0]
                    line_y = (line_box[1] + line_box[3]) / 2.0
                    if line_box[2] - line_box[0] < 24.0:
                        continue
                    for item_index, marker in enumerate(sequence):
                        marker_box = marker_boxes[item_index]
                        if not (marker_box[2] - 8.0 <= line_x0 <= marker_box[2] + 50.0):
                            continue
                        lower = marker_box[1] - 4.0
                        if item_index + 1 < len(sequence):
                            upper = marker_boxes[item_index + 1][1] - 2.0
                        else:
                            upper = marker_box[1] + max(30.0, median_gap * 1.20)
                        if lower <= line_y < upper:
                            per_item_members[item_index].append(member)
                            provisional_claimed.add(member_key)
                            break

                if all(per_item_members):
                    group_candidates.append({
                        "parent_id": parent_id,
                        "sequence": sequence,
                        "per_item_members": per_item_members,
                        "members": [member for item_members in per_item_members for member in item_members],
                    })
                else:
                    for item_members in per_item_members:
                        for member in item_members:
                            provisional_claimed.discard((member["candidate_index"], member["member_index"]))

    if not group_candidates:
        return {"lists": 0, "items": 0, "spans": 0}

    # If one source P contains several numeric rows, do not remove that P unless
    # every marker found inside it is represented by a successfully matched list
    # item. Otherwise preserve the original P rather than dropping unmatched text.
    valid_marker_keys = {
        marker["marker_key"]
        for group in group_candidates
        for marker in group["sequence"]
    }
    complete_source_ids = {
        source_id for source_id, marker_keys in marker_keys_by_source.items()
        if marker_keys.issubset(valid_marker_keys)
    }
    accepted_groups: list[dict[str, Any]] = []
    for group in group_candidates:
        source_ids = {marker["source_id"] for marker in group["sequence"]}
        if not source_ids.issubset(complete_source_ids):
            for member in group["members"]:
                provisional_claimed.discard((member["candidate_index"], member["member_index"]))
            continue
        accepted_groups.append(group)

    if not accepted_groups:
        return {"lists": 0, "items": 0, "spans": 0}

    # Collect all marker occurrences for a source P so they are not duplicated
    # inside the text paragraph generated for an item's LBody.
    marker_occurrence_ids_by_source = {
        source_id: set(ids) for source_id, ids in marker_occurrence_ids_by_source.items()
    }

    markers_by_source: dict[str, list[dict[str, Any]]] = {}
    for marker_rows in marker_rows_by_parent.values():
        for marker in marker_rows:
            markers_by_source.setdefault(marker["source_id"], []).append(marker)
    for source_markers in markers_by_source.values():
        source_markers.sort(key=lambda marker: marker["marker_bbox"][1])

    def body_content_for_marker(
        marker: dict[str, Any],
    ) -> tuple[str, list[float] | None]:
        row = marker["source_row"]
        row_box = valid_box(row.get("bbox")) or _box(row)
        row_words = marker["row_words"]
        marker_box = marker["marker_bbox"]
        excluded_ids = marker_occurrence_ids_by_source.get(marker["source_id"], set())
        source_markers = markers_by_source.get(marker["source_id"], [])
        marker_position = next((
            index for index, candidate in enumerate(source_markers)
            if candidate["marker_key"] == marker["marker_key"]
        ), -1)
        next_marker = source_markers[marker_position + 1] if marker_position >= 0 and marker_position + 1 < len(source_markers) else None
        next_top = (
            float(next_marker["marker_bbox"][1]) - 1.0
            if next_marker is not None
            else row_box[3] + 1.0
        )
        body_words: list[dict[str, Any]] = []
        for word in row_words:
            word_id = str(word.get("occurrence_id") or "")
            if word_id and word_id in excluded_ids:
                continue
            box = valid_box(word.get("bbox"))
            if box is None or box[1] < marker_box[1] - 1.0 or box[1] >= next_top:
                continue
            # On the marker's baseline, keep only words to the right of the
            # marker. Wrapped lines below it remain part of the same item until
            # the next detected number in this source paragraph.
            if abs(box[1] - marker_box[1]) <= 3.5 and box[0] < marker_box[2] - 0.5:
                continue
            body_words.append(word)

        if body_words:
            body_words.sort(key=lambda item: (
                float((valid_box(item.get("bbox")) or [0, 0, 0, 0])[1]),
                float((valid_box(item.get("bbox")) or [0, 0, 0, 0])[0]),
                int(item.get("extraction_ordinal") or 0),
            ))
            body_text = " ".join(str(word.get("text") or "").strip() for word in body_words).strip()
            body_box = union_bbox([valid_box(word.get("bbox")) for word in body_words if valid_box(word.get("bbox"))])
            return body_text, body_box

        # Fallback for an individual proposal beginning with ``N. body`` when
        # exact word positions are unavailable (mainly older synthetic inputs).
        source_text = str(row.get("text") or "")
        match = leading_marker_pattern.match(source_text)
        if match and len({m["source_id"] for m in marker_rows_by_parent.get(marker["parent_id"], []) if m["source_id"] == marker["source_id"]}) == 1:
            body_text = source_text[match.end():].strip()
            if body_text:
                approx_x = min(row_box[2], marker_box[2] + 2.0)
                return body_text, [approx_x, row_box[1], row_box[2], row_box[3]]
        return "", None

    insertion_map: dict[int, list[dict[str, Any]]] = {}
    removed_source_ids: set[str] = set()
    converted_groups: list[dict[str, Any]] = []
    list_sequence = 0

    for group in accepted_groups:
        sequence = group["sequence"]
        parent_id = group["parent_id"]
        list_sequence += 1
        list_id = f"p{page_number:04d}-numbered-blank-list-{list_sequence:03d}"
        group_nodes: list[dict[str, Any]] = []
        group_boxes: list[list[float]] = []
        for item_index, (marker, response_members) in enumerate(
            zip(sequence, group["per_item_members"]), start=1
        ):
            source_row = marker["source_row"]
            removed_source_ids.add(marker["source_id"])
            marker_box = marker["marker_bbox"]
            response_boxes = [member["bbox"] for member in response_members]
            response_box = union_bbox(response_boxes)
            body_text, body_box = body_content_for_marker(marker)
            body_components = [response_box]
            if body_box is not None:
                body_components.append(body_box)
            body_bbox = union_bbox(body_components)
            item_box = union_bbox([marker_box, response_box] + ([body_box] if body_box else []))
            group_boxes.append(item_box)

            li_id = f"{list_id}-li-{item_index:03d}"
            label_id = f"{li_id}-lbl"
            body_id = f"{li_id}-body"
            sources = [member["source"] for member in response_members]
            source_set = set(sources)
            detection_source = next(iter(source_set)) if len(source_set) == 1 else "mixed_blank_region"
            requires_form = any(source == "form_blank_region" for source in sources)
            requires_path = any(source != "form_blank_region" for source in sources)
            blank_id = f"{li_id}-blank-span"
            blank_bbox = union_bbox(response_boxes)
            blank_node = {
                "element_id": blank_id,
                "page_number": page_number,
                "parent_proposal_id": body_id,
                "tag_role": "Span",
                "suggested_role": "Span",
                "activity_role": "blank_response",
                "semantic_category": "blank_response",
                "visual_kind": "blank_form_area" if len(response_members) > 1 else "blank_form_line",
                "text": "Blank",
                "actual_text": "Blank",
                "answer_text": None,
                "bbox": blank_bbox,
                "member_bboxes": response_boxes,
                "member_sources": sources,
                "confidence": min(float(member["proposal"].get("confidence") or 0.84) for member in response_members),
                "evidence": [
                    "leading_or_standalone_numeric_marker",
                    "horizontal_answer_rule_geometry",
                    "marker_to_answer_rule_alignment",
                ],
                "detection_source": detection_source,
                "requires_form_mapping": requires_form,
                "requires_path_mapping": requires_path,
                "review_required": True,
            }
            li_node = {
                "element_id": li_id,
                "parent_proposal_id": list_id,
                "tag_role": "LI",
                "suggested_role": "LI",
                "activity_role": "list_item",
                "page_number": page_number,
                "text": "",
                "bbox": item_box,
                "confidence": 0.94,
                "evidence": [
                    "native_numeric_marker_occurrence",
                    "matched_answer_rule_geometry",
                    "coordinate_grouped_ordered_list",
                ],
                "review_required": True,
            }
            label_node = {
                "element_id": label_id,
                "parent_proposal_id": li_id,
                "tag_role": "Lbl",
                "suggested_role": "Lbl",
                "activity_role": "list_label_ordered",
                "page_number": page_number,
                "text": marker["label"],
                "bbox": marker_box,
                "confidence": 0.97,
                "evidence": ["visible_numeric_marker_occurrence", "source_text_preserved"],
                "review_required": True,
            }
            body_node = {
                "element_id": body_id,
                "parent_proposal_id": li_id,
                "tag_role": "LBody",
                "suggested_role": "LBody",
                "activity_role": "list_body",
                "page_number": page_number,
                "text": "",
                "bbox": body_bbox,
                "confidence": 0.93,
                "evidence": ["response_text_and_or_answer_rule", "blank_response_content"],
                "review_required": True,
            }
            group_nodes.extend([li_node, label_node, body_node])
            if body_text and body_box is not None:
                body_paragraph = {
                    "element_id": f"{body_id}-paragraph",
                    "parent_proposal_id": body_id,
                    "tag_role": "P",
                    "suggested_role": "P",
                    "activity_role": "list_body_paragraph",
                    "page_number": page_number,
                    "text": body_text,
                    "bbox": body_box,
                    "confidence": float(source_row.get("confidence") or 0.86),
                    "evidence": [
                        "text_after_numeric_marker_preserved",
                        "native_word_occurrence_geometry",
                    ],
                    "review_required": True,
                }
                group_nodes.append(body_paragraph)
            group_nodes.append(blank_node)

        list_node = {
            "element_id": list_id,
            "parent_proposal_id": parent_id,
            "tag_role": "L",
            "suggested_role": "L",
            "activity_role": "list_container",
            "page_number": page_number,
            "text": "",
            "bbox_boxes": group_boxes,
            "bbox": union_bbox(group_boxes),
            "indent": min(marker["marker_bbox"][0] for marker in sequence),
            "family": "ordered_numeric",
            "confidence": 0.94,
            "evidence": [
                "coordinate_extracted_numeric_markers",
                "sequential_ordered_markers",
                "matched_horizontal_response_rules",
            ],
            "review_required": True,
        }
        source_indexes = [marker["proposal_index"] for marker in sequence]
        insertion_index = min(source_indexes)
        insertion_map.setdefault(insertion_index, []).extend([list_node, *group_nodes])
        converted_groups.append({
            "list_id": list_id,
            "parent_id": parent_id,
            "markers": sequence,
            "members": group["members"],
            "insertion_index": insertion_index,
        })

    # Consume the physical rules now represented by per-item Spans. Unmatched
    # rules in an aggregate proposal remain available to the normal blank path.
    consumed_by_candidate: dict[int, set[int]] = {}
    for group in converted_groups:
        for member in group["members"]:
            consumed_by_candidate.setdefault(member["candidate_index"], set()).add(member["member_index"])

    removed_blank_ids: set[str] = set()
    partial_blank_replacements: dict[str, dict[str, Any]] = {}
    source_parent_by_id = {
        marker["source_id"]: marker["parent_id"]
        for marker_rows in marker_rows_by_parent.values()
        for marker in marker_rows
    }
    for candidate_index, consumed_indexes in consumed_by_candidate.items():
        candidate = proposals[candidate_index]
        candidate_id = str(candidate.get("element_id") or "")
        all_boxes = candidate.get("member_bboxes") or [candidate.get("bbox")]
        all_sources = candidate.get("member_sources") or [candidate.get("detection_source")]
        remaining_boxes = [box for index, box in enumerate(all_boxes) if index not in consumed_indexes]
        remaining_sources = [source for index, source in enumerate(all_sources) if index not in consumed_indexes]
        if not remaining_boxes:
            removed_blank_ids.add(candidate_id)
            continue
        replacement = dict(candidate)
        replacement["member_bboxes"] = [list(map(float, box[:4])) for box in remaining_boxes]
        replacement["member_sources"] = list(remaining_sources)
        replacement["bbox"] = union_bbox(replacement["member_bboxes"])
        original_parent = str(replacement.get("parent_proposal_id") or "")
        if original_parent in source_parent_by_id:
            replacement["parent_proposal_id"] = source_parent_by_id[original_parent]
        partial_blank_replacements[candidate_id] = replacement

    remove_ids = removed_source_ids | removed_blank_ids

    # If a table-cell/text paragraph also contains leading content before its
    # first numbered row, keep that content as a paragraph owned by the original
    # parent instead of silently moving or dropping it with the list conversion.
    prefix_map: dict[int, list[dict[str, Any]]] = {}
    for source_id in removed_source_ids:
        source_markers = markers_by_source.get(source_id, [])
        if not source_markers:
            continue
        first_marker = source_markers[0]
        source_row = first_marker["source_row"]
        first_box = first_marker["marker_bbox"]
        excluded_ids = marker_occurrence_ids_by_source.get(source_id, set())
        prefix_words: list[dict[str, Any]] = []
        for word in first_marker["row_words"]:
            word_id = str(word.get("occurrence_id") or "")
            if word_id and word_id in excluded_ids:
                continue
            word_box = valid_box(word.get("bbox"))
            if word_box is None:
                continue
            is_above = word_box[1] < first_box[1] - 1.0
            is_before_on_same_line = (
                abs(word_box[1] - first_box[1]) <= 3.5
                and word_box[2] <= first_box[0] + 0.5
            )
            if is_above or is_before_on_same_line:
                prefix_words.append(word)
        if not prefix_words:
            continue
        prefix_words.sort(key=lambda word: (
            float((valid_box(word.get("bbox")) or [0, 0, 0, 0])[1]),
            float((valid_box(word.get("bbox")) or [0, 0, 0, 0])[0]),
            int(word.get("extraction_ordinal") or 0),
        ))
        prefix_box = union_bbox([valid_box(word.get("bbox")) for word in prefix_words if valid_box(word.get("bbox"))])
        prefix_node = {
            "element_id": f"{source_id}-prefix-before-numbered-list",
            "page_number": page_number,
            "parent_proposal_id": first_marker["parent_id"],
            "tag_role": "P",
            "suggested_role": "P",
            "activity_role": str(source_row.get("activity_role") or "list_body_paragraph"),
            "text": " ".join(str(word.get("text") or "").strip() for word in prefix_words).strip(),
            "bbox": prefix_box,
            "confidence": float(source_row.get("confidence") or 0.84),
            "evidence": ["unrelated_prefix_content_preserved_before_numbered_list"],
            "review_required": True,
        }
        prefix_map.setdefault(first_marker["proposal_index"], []).append(prefix_node)

    rebuilt: list[dict[str, Any]] = []
    for index, row in enumerate(proposals):
        rebuilt.extend(prefix_map.get(index, []))
        rebuilt.extend(insertion_map.get(index, []))
        row_id = str(row.get("element_id") or "")
        if row_id in remove_ids:
            continue
        if row_id in partial_blank_replacements:
            rebuilt.append(partial_blank_replacements[row_id])
        else:
            rebuilt.append(row)
    proposals[:] = rebuilt

    return {
        "lists": len(converted_groups),
        "items": sum(len(group["markers"]) for group in converted_groups),
        "spans": sum(len(group["markers"]) for group in converted_groups),
    }


def merge_consecutive_numbered_list_fragments(
    proposals: list[dict[str, Any]],
    page_number: int,
    *,
    max_vertical_gap: float = 120.0,
    indent_tolerance: float = 14.0,
) -> dict[str, int]:
    """Merge adjacent numbered-list fragments and recover a leading marker P.

    The ordinary list parser and the blank-response pass can independently
    produce fragments for one visible sequence. A worksheet item may have a
    writing rule, ordinary response text, or only a short response. Therefore
    blank-line presence is not used as a condition for list membership here.

    Fragments are merged only when their list items share the same semantic
    parent, marker indentation, consecutive numbering, and plausible vertical
    spacing. A standalone ``N.`` paragraph can join such a run when it has a
    same-baseline body paragraph or an attached native blank Span.
    """
    if not proposals:
        return {"merged_lists": 0, "merged_items": 0, "recovered_markers": 0, "reassigned_paragraphs": 0}

    page_rows = [
        row for row in proposals
        if int(row.get("page_number") or page_number) == int(page_number)
    ]
    proposal_by_id = {
        str(row.get("element_id")): row
        for row in page_rows if row.get("element_id")
    }

    def box_of(row: dict[str, Any] | None) -> list[float] | None:
        if not row:
            return None
        raw = row.get("bbox")
        if not isinstance(raw, (list, tuple)) or len(raw) < 4:
            return None
        try:
            box = [float(value) for value in raw[:4]]
        except (TypeError, ValueError):
            return None
        if box[2] <= box[0] or box[3] < box[1]:
            return None
        return box

    def union_boxes(boxes: list[list[float]]) -> list[float] | None:
        boxes = [box for box in boxes if box is not None]
        if not boxes:
            return None
        return [
            min(box[0] for box in boxes), min(box[1] for box in boxes),
            max(box[2] for box in boxes), max(box[3] for box in boxes),
        ]

    numeric_label = re.compile(r"^\s*(?P<number>\d{1,2})[.)]\s*$")
    marker_paragraph = re.compile(r"^\s*(?P<label>\d{1,2}[.)])\s*$")

    # Existing L fragments contribute one entry for each direct numeric LI.
    entries_by_parent: dict[str, list[dict[str, Any]]] = {}
    list_rows_by_id = {
        str(row.get("element_id")): row
        for row in page_rows
        if row.get("tag_role") == "L" and row.get("element_id")
    }
    for list_id, list_row in list_rows_by_id.items():
        parent_id = str(list_row.get("parent_proposal_id") or "")
        direct_items = [
            row for row in page_rows
            if row.get("tag_role") == "LI"
            and str(row.get("parent_proposal_id") or "") == list_id
        ]
        if not direct_items:
            continue
        for li in direct_items:
            li_id = str(li.get("element_id") or "")
            label = next((
                row for row in page_rows
                if row.get("tag_role") == "Lbl"
                and str(row.get("parent_proposal_id") or "") == li_id
            ), None)
            match = numeric_label.fullmatch(str(label.get("text") or "")) if label else None
            label_box = box_of(label) or box_of(li)
            if not match or label_box is None:
                continue
            body = next((
                row for row in page_rows
                if row.get("tag_role") == "LBody"
                and str(row.get("parent_proposal_id") or "") == li_id
            ), None)
            entries_by_parent.setdefault(parent_id, []).append({
                "number": int(match.group("number")),
                "label_text": str(label.get("text") or "").strip(),
                "top": label_box[1],
                "x": label_box[0],
                "marker_box": label_box,
                "list_id": list_id,
                "li_id": li_id,
                "label_id": str(label.get("element_id") or ""),
                "body_id": str(body.get("element_id") or "") if body else "",
                "source_marker_id": "",
                "source_body_ids": [],
                "source_span_ids": [],
                "is_recovered": False,
            })

    # A standalone marker paragraph may be the first item before a generic
    # parser starts a list at 2. It is accepted only with same-baseline body
    # text or a native blank Span, and only beside an existing numeric run.
    for row in page_rows:
        if row.get("tag_role") != "P":
            continue
        match = marker_paragraph.fullmatch(str(row.get("text") or ""))
        if not match:
            continue
        marker_id = str(row.get("element_id") or "")
        parent_id = str(row.get("parent_proposal_id") or "")
        marker_box = box_of(row)
        if not marker_id or marker_box is None:
            continue
        parent_row = proposal_by_id.get(parent_id)
        # Do not reinterpret paragraphs already owned by an existing LI body.
        if parent_row and parent_row.get("tag_role") == "LBody":
            owner = proposal_by_id.get(str(parent_row.get("parent_proposal_id") or ""))
            if owner and owner.get("tag_role") == "LI":
                continue

        same_baseline_body: list[dict[str, Any]] = []
        for candidate in page_rows:
            if candidate.get("tag_role") != "P" or candidate is row:
                continue
            if str(candidate.get("parent_proposal_id") or "") != parent_id:
                continue
            candidate_box = box_of(candidate)
            if candidate_box is None:
                continue
            if (
                abs(candidate_box[1] - marker_box[1]) <= 3.5
                and marker_box[2] - 3.0 <= candidate_box[0] <= marker_box[2] + 28.0
            ):
                same_baseline_body.append(candidate)

        attached_spans = [
            candidate for candidate in page_rows
            if candidate.get("tag_role") == "Span"
            and candidate.get("activity_role") == "blank_response"
            and str(candidate.get("parent_proposal_id") or "") == marker_id
        ]
        if not same_baseline_body and not attached_spans:
            continue
        entries_by_parent.setdefault(parent_id, []).append({
            "number": int(re.match(r"\d{1,2}", match.group("label")).group()),
            "label_text": match.group("label"),
            "top": marker_box[1],
            "x": marker_box[0],
            "marker_box": marker_box,
            "list_id": "",
            "li_id": "",
            "label_id": "",
            "body_id": "",
            "source_marker_id": marker_id,
            "source_body_ids": [str(item.get("element_id") or "") for item in same_baseline_body],
            "source_span_ids": [str(item.get("element_id") or "") for item in attached_spans],
            "is_recovered": True,
        })

    merge_plans: list[dict[str, Any]] = []
    for parent_id, parent_entries in entries_by_parent.items():
        # Cluster by the visual marker column before looking for sequences.
        columns: list[list[dict[str, Any]]] = []
        for entry in sorted(parent_entries, key=lambda item: (item["top"], item["x"])):
            column = next((candidate for candidate in columns if abs(
                entry["x"] - candidate[0]["x"]
            ) <= indent_tolerance), None)
            if column is None:
                columns.append([entry])
            else:
                column.append(entry)

        for column in columns:
            column.sort(key=lambda item: (item["top"], item["x"]))
            active: list[dict[str, Any]] = []
            sequences: list[list[dict[str, Any]]] = []
            for entry in column:
                if not active:
                    active = [entry]
                    continue
                previous = active[-1]
                gap = float(entry["top"]) - float(previous["top"])
                if (
                    int(entry["number"]) == int(previous["number"]) + 1
                    and 0.0 < gap <= max_vertical_gap
                ):
                    active.append(entry)
                else:
                    if len(active) >= 2:
                        sequences.append(active)
                    active = [entry]
            if len(active) >= 2:
                sequences.append(active)

            for sequence in sequences:
                source_lists = {entry["list_id"] for entry in sequence if entry["list_id"]}
                recovered_markers = [entry for entry in sequence if entry["is_recovered"]]
                if len(source_lists) < 2 and not recovered_markers:
                    continue
                # Do not merge duplicate/repeated label numbers accidentally.
                numbers = [int(entry["number"]) for entry in sequence]
                if len(numbers) != len(set(numbers)):
                    continue
                merge_plans.append({"parent_id": parent_id, "entries": sequence})

    if not merge_plans:
        return {"merged_lists": 0, "merged_items": 0, "recovered_markers": 0, "reassigned_paragraphs": 0}

    removed_list_ids: set[str] = set()
    removed_marker_ids: set[str] = set()
    additions: list[dict[str, Any]] = []
    merged_item_ids_by_list: dict[str, list[str]] = {}
    merged_list_ids: set[str] = set()
    merged_item_count = recovered_count = reassigned_paragraphs = 0

    for plan_index, plan in enumerate(merge_plans, start=1):
        parent_id = str(plan["parent_id"])
        sequence = plan["entries"]
        source_list_ids = list(dict.fromkeys(
            entry["list_id"] for entry in sequence if entry["list_id"]
        ))
        if source_list_ids:
            canonical_list_id = min(
                source_list_ids,
                key=lambda list_id: min(
                    float(entry["top"]) for entry in sequence if entry["list_id"] == list_id
                ),
            )
            canonical_list = list_rows_by_id[canonical_list_id]
        else:
            canonical_list_id = f"p{page_number:04d}-merged-numbered-list-{plan_index:03d}"
            canonical_list = {
                "element_id": canonical_list_id,
                "parent_proposal_id": parent_id or None,
                "page_number": page_number,
                "tag_role": "L",
                "suggested_role": "L",
                "activity_role": "list_container",
                "text": "",
                "family": "ordered_numeric",
                "confidence": 0.94,
                "evidence": ["coordinate_grouped_consecutive_numbered_markers"],
                "review_required": True,
            }
            additions.append(canonical_list)

        for old_list_id in source_list_ids:
            if old_list_id != canonical_list_id:
                removed_list_ids.add(old_list_id)
        merged_list_ids.add(canonical_list_id)
        item_boxes: list[list[float]] = []
        merged_li_ids: list[str] = []

        for item_index, entry in enumerate(sequence, start=1):
            marker_box = list(entry["marker_box"])
            body_id = str(entry.get("body_id") or "")
            li_id = str(entry.get("li_id") or "")
            label_id = str(entry.get("label_id") or "")
            source_marker_id = str(entry.get("source_marker_id") or "")

            if entry["is_recovered"]:
                li_id = f"{canonical_list_id}-li-recovered-{item_index:03d}"
                label_id = f"{li_id}-lbl"
                body_id = f"{li_id}-body"
                recovered_count += 1
                label_node = {
                    "element_id": label_id,
                    "parent_proposal_id": li_id,
                    "page_number": page_number,
                    "tag_role": "Lbl",
                    "suggested_role": "Lbl",
                    "activity_role": "list_label_ordered",
                    "text": str(entry.get("label_text") or f'{entry["number"]}.'),
                    "bbox": marker_box,
                    "confidence": 0.97,
                    "evidence": ["standalone_numeric_marker_with_adjacent_item_content"],
                    "review_required": True,
                }
                body_node = {
                    "element_id": body_id,
                    "parent_proposal_id": li_id,
                    "page_number": page_number,
                    "tag_role": "LBody",
                    "suggested_role": "LBody",
                    "activity_role": "list_body",
                    "text": "",
                    "bbox": marker_box,
                    "confidence": 0.93,
                    "evidence": ["same_baseline_response_text_and_or_blank_span"],
                    "review_required": True,
                }
                li_node = {
                    "element_id": li_id,
                    "parent_proposal_id": canonical_list_id,
                    "page_number": page_number,
                    "tag_role": "LI",
                    "suggested_role": "LI",
                    "activity_role": "list_item",
                    "text": "",
                    "bbox": marker_box,
                    "confidence": 0.94,
                    "evidence": ["standalone_numeric_marker_and_adjacent_response_content"],
                    "review_required": True,
                }
                additions.extend([li_node, label_node, body_node])
                entry["li_id"] = li_id
                entry["body_id"] = body_id
                entry["label_id"] = label_id
                # Keep the body P in this new item and remove the marker-only P.
                removed_marker_ids.add(source_marker_id)
                for body_source_id in entry.get("source_body_ids", []):
                    source_body = proposal_by_id.get(body_source_id)
                    if source_body:
                        source_body["parent_proposal_id"] = body_id
                        source_body["activity_role"] = "list_body_paragraph"
                for span_id in entry.get("source_span_ids", []):
                    source_span = proposal_by_id.get(span_id)
                    if source_span:
                        source_span["parent_proposal_id"] = body_id
                # Include any additional direct body paragraph fragments between
                # this marker and the next item marker, so wrapped text does not
                # remain stranded beside the list.
            else:
                li = proposal_by_id.get(li_id)
                if li:
                    li["parent_proposal_id"] = canonical_list_id
                if entry["list_id"] != canonical_list_id:
                    entry["list_id"] = canonical_list_id

            if li_id:
                merged_li_ids.append(li_id)

        # Assign existing direct paragraphs from the original semantic parent
        # to the item whose vertical interval contains them. This fixes text
        # lines that the general paragraph parser left beside a blank-only LI.
        for item_index, entry in enumerate(sequence):
            body_id = str(entry.get("body_id") or "")
            if not body_id:
                continue
            lower = float(entry["top"]) - 2.0
            upper = (
                float(sequence[item_index + 1]["top"]) - 1.0
                if item_index + 1 < len(sequence)
                else float(entry["top"]) + max_vertical_gap
            )
            for candidate in page_rows:
                candidate_id = str(candidate.get("element_id") or "")
                if candidate.get("tag_role") != "P" or not candidate_id or candidate_id in removed_marker_ids:
                    continue
                if str(candidate.get("parent_proposal_id") or "") != parent_id:
                    continue
                candidate_box = box_of(candidate)
                if candidate_box is None or not (lower <= candidate_box[1] < upper):
                    continue
                # Ignore unrelated paragraphs beginning left of the marker
                # column; aligned response text may extend to the right edge.
                if candidate_box[0] < float(entry["x"]) - 8.0:
                    continue
                candidate["parent_proposal_id"] = body_id
                candidate["activity_role"] = "list_body_paragraph"
                reassigned_paragraphs += 1

        # Update body and item geometry after paragraphs and blank Spans have
        # been moved. The writer uses these boxes for semantic ordering.
        for entry in sequence:
            li_id = str(entry.get("li_id") or "")
            body_id = str(entry.get("body_id") or "")
            label_id = str(entry.get("label_id") or "")
            li = proposal_by_id.get(li_id) or next((row for row in additions if row.get("element_id") == li_id), None)
            label = proposal_by_id.get(label_id) or next((row for row in additions if row.get("element_id") == label_id), None)
            body = proposal_by_id.get(body_id) or next((row for row in additions if row.get("element_id") == body_id), None)
            if not li or not label or not body:
                continue
            body_children = [
                row for row in page_rows + additions
                if str(row.get("parent_proposal_id") or "") == body_id
            ]
            body_boxes = [box_of(row) for row in body_children]
            body_box = union_boxes([box for box in body_boxes if box is not None]) or list(entry["marker_box"])
            body["bbox"] = body_box
            li_box = union_boxes([list(entry["marker_box"]), body_box]) or list(entry["marker_box"])
            li["bbox"] = li_box
            item_boxes.append(li_box)

        canonical_list["parent_proposal_id"] = parent_id or None
        canonical_list["family"] = "ordered_numeric"
        canonical_list["bbox_boxes"] = item_boxes
        canonical_list["bbox"] = union_boxes(item_boxes) or canonical_list.get("bbox")
        canonical_list["indent"] = min(float(entry["x"]) for entry in sequence)
        canonical_list.setdefault("evidence", []).append("merged_consecutive_numbered_list_fragments")
        merged_item_ids_by_list[canonical_list_id] = merged_li_ids
        merged_item_count += len(sequence)

    # Rebuild proposal stream: retain the canonical L nodes, remove duplicate
    # L containers and marker-only P rows, then append the recovered scaffolds.
    rebuilt: list[dict[str, Any]] = []
    seen_canonical: set[str] = set()
    for row in proposals:
        row_id = str(row.get("element_id") or "")
        if row_id in removed_list_ids or row_id in removed_marker_ids:
            continue
        if row_id in merged_list_ids:
            if row_id in seen_canonical:
                continue
            seen_canonical.add(row_id)
        rebuilt.append(row)
    rebuilt.extend(additions)

    # The writer creates all LI nodes in proposal order. Sort only the merged
    # lists' LI slots by the marker Y coordinate, keeping unrelated structures
    # and all label/body ownership links intact.
    for list_id, li_ids in merged_item_ids_by_list.items():
        li_rows = [row for row in rebuilt if row.get("tag_role") == "LI" and str(row.get("element_id") or "") in set(li_ids)]
        li_rows.sort(key=lambda row: (
            float((box_of(row) or [0, 0, 0, 0])[1]),
            float((box_of(row) or [0, 0, 0, 0])[0]),
        ))
        positions = [index for index, row in enumerate(rebuilt) if row.get("tag_role") == "LI" and str(row.get("element_id") or "") in set(li_ids)]
        for index, row in zip(sorted(positions), li_rows):
            rebuilt[index] = row

    proposals[:] = rebuilt
    return {
        "merged_lists": len(merge_plans),
        "merged_items": merged_item_count,
        "recovered_markers": recovered_count,
        "reassigned_paragraphs": reassigned_paragraphs,
    }

LIST_STRUCTURE_ROLES = frozenset({"L", "LI", "Lbl", "LBody"})


def is_list_structure_role(role: str) -> bool:
    return str(role or "") in LIST_STRUCTURE_ROLES


def ensure_list_structure_element(proposal: dict[str, Any], context: dict[str, Any]) -> Any:
    """Create one list-related StructElem using generic writer callbacks.

    The semantic parent/child decisions remain here in list.py; tag_writer only
    provides the PDF object constructors and its generic ensure_element callback.
    """
    role = str(proposal.get("tag_role") or "")
    if role not in LIST_STRUCTURE_ROLES:
        raise ValueError(f"Unsupported list structure role: {role!r}")

    proposal_map = context["proposal_map"]
    created_elements = context["created_elements"]
    list_nodes = context["list_nodes"]
    ensure_element = context["ensure_element"]
    new_struct_elem = context["new_struct_elem"]
    deref_object = context["deref"]
    name_object = context["NameObject"]
    sect_ref = context["sect_ref"]
    register_direct_child = context["register_direct_child"]
    parent_ref = context.get("parent_ref")
    page_number = int(context.get("page_number") or 1)

    proposal_id = str(proposal.get("element_id") or f"p{page_number}-list-anonymous-{id(proposal)}")
    if proposal_id in created_elements:
        return created_elements[proposal_id]
    shared_struct_elements = context.get("shared_struct_elements", {})
    if proposal.get("shared_across_pages") and proposal_id in shared_struct_elements:
        shared_element = shared_struct_elements[proposal_id]
        created_elements[proposal_id] = shared_element
        if role == "L":
            list_nodes[proposal_id] = shared_element
        return shared_element

    parent_id = str(proposal.get("parent_proposal_id") or "")
    parent_proposal = proposal_map.get(parent_id) if parent_id else None

    if role == "L":
        if parent_proposal is not None and str(parent_proposal.get("tag_role")) in {"LBody", "TH", "TD"}:
            list_parent_ref = ensure_element(parent_proposal)
        else:
            list_parent_ref = parent_ref or sect_ref
        element = new_struct_elem("L", list_parent_ref)
        created_elements[proposal_id] = element
        list_nodes[proposal_id] = element
        if proposal.get("shared_across_pages"):
            shared_struct_elements[proposal_id] = element
        deref_object(list_parent_ref)[name_object("/K")].append(element)
        if list_parent_ref is sect_ref and parent_ref is None:
            register_direct_child(element, proposal)
        return element

    if role == "LI":
        list_id = parent_id or f"p{page_number}-default-list"
        list_proposal = proposal_map.get(list_id)
        if list_proposal is not None:
            list_ref = ensure_element(list_proposal)
        else:
            list_ref = list_nodes.get(list_id)
            if list_ref is None:
                list_ref = ensure_element(None, fallback_id=list_id, fallback_role="L")
                list_nodes[list_id] = list_ref
        element = new_struct_elem("LI", list_ref)
        created_elements[proposal_id] = element
        if proposal.get("shared_across_pages"):
            shared_struct_elements[proposal_id] = element
        deref_object(list_ref)[name_object("/K")].append(element)
        return element

    list_item_proposal = proposal_map.get(parent_id)
    if list_item_proposal is not None:
        parent_ref_local = ensure_element(list_item_proposal)
    else:
        parent_ref_local = ensure_element(
            None, fallback_id=parent_id or f"p{page_number}-fallback-li", fallback_role="LI"
        )
    element = new_struct_elem(role, parent_ref_local)
    created_elements[proposal_id] = element
    if proposal.get("shared_across_pages"):
        shared_struct_elements[proposal_id] = element
    deref_object(parent_ref_local)[name_object("/K")].append(element)
    return element


def ensure_list_body(li_proposal: dict[str, Any], context: dict[str, Any]) -> Any:
    """Resolve the one LBody child of an LI, creating a safe empty fallback."""
    ensure_element = context["ensure_element"]
    created_elements = context["created_elements"]
    new_struct_elem = context["new_struct_elem"]
    deref_object = context["deref"]
    name_object = context["NameObject"]
    page_proposals = context["page_proposals"]

    li_ref = ensure_element(li_proposal)
    body_proposal = next((
        row for row in page_proposals
        if row.get("tag_role") == "LBody"
        and row.get("parent_proposal_id") == li_proposal.get("element_id")
    ), None)
    if body_proposal is not None:
        return ensure_element(body_proposal)
    key = f"{li_proposal.get('element_id')}-generated-body"
    if key not in created_elements:
        body_ref = new_struct_elem("LBody", li_ref)
        created_elements[key] = body_ref
        deref_object(li_ref)[name_object("/K")].append(body_ref)
    return created_elements[key]


def clean_list_body_actual_text(value: str) -> str:
    """Remove leading extracted control glyphs used by some symbol fonts for bullets."""
    text = str(value or "").strip()
    text = re.sub(r"^[\x00-\x08\x0b\x0c\x0e-\x1f]+", "", text)
    return text.strip()


def collect_writer_fallbacks(
    page_proposals: list[dict[str, Any]],
    handled_marker_ids: set[str],
    tagged_body_paragraph_ids: set[str],
) -> dict[str, list[dict[str, Any]]]:
    """Collect list labels/body paragraphs that could not be tied to a source show op.

    The extracted text is still source evidence, so the writer may represent it
    with an ActualText-bearing zero-paint MCID instead of leaving empty Lbl/P nodes.
    """
    marker_fallbacks: list[dict[str, Any]] = []
    body_fallbacks: list[dict[str, Any]] = []
    for body_node in (row for row in page_proposals if row.get("tag_role") == "LBody"):
        item_id = str(body_node.get("parent_proposal_id") or "")
        label = next((
            row for row in page_proposals
            if row.get("tag_role") == "Lbl" and str(row.get("parent_proposal_id") or "") == item_id
        ), None)
        if label is not None:
            label_id = str(label.get("element_id") or "")
            bullet_span = next((
                row for row in page_proposals
                if row.get("tag_role") == "Span"
                and row.get("activity_role") == "list_bullet_marker"
                and str(row.get("parent_proposal_id") or "") == label_id
            ), None)
            marker_id = str(bullet_span.get("element_id") or "") if bullet_span else label_id
            if marker_id not in handled_marker_ids:
                marker_fallbacks.append({
                    "label_proposal": label,
                    "marker_proposal": bullet_span or label,
                    "marker_role": "Span" if bullet_span else "Lbl",
                    "actual_text": "Bullet " if bullet_span else str(label.get("text") or "").strip(),
                })

        paragraphs = [
            row for row in page_proposals
            if row.get("tag_role") == "P"
            and row.get("activity_role") == "list_body_paragraph"
            and not row.get("writer_suppressed")
            and str(row.get("parent_proposal_id") or "") == str(body_node.get("element_id") or "")
        ]
        for paragraph in paragraphs:
            paragraph_id = str(paragraph.get("element_id") or "")
            if paragraph_id and paragraph_id not in tagged_body_paragraph_ids:
                body_fallbacks.append(paragraph)

    return {"markers": marker_fallbacks, "body_paragraphs": body_fallbacks}


def reorder_list_body_children(
    page_proposals: list[dict[str, Any]],
    created_elements: dict[str, Any],
    dereference: Any,
) -> None:
    """Order each LBody's direct children by detector reading order.

    Nested L nodes may be pre-created before their preceding P nodes so that the
    writer can reserve the LI skeleton. Reorder K afterward to restore P -> nested
    L (and any later paragraphs) exactly as the list detector serialized them.
    """
    def ref_key(reference: Any) -> tuple[Any, ...]:
        if hasattr(reference, "idnum"):
            return ("indirect", int(reference.idnum), int(getattr(reference, "generation", 0)))
        return ("direct", id(reference))

    for body in (row for row in page_proposals if row.get("tag_role") == "LBody"):
        body_id = str(body.get("element_id") or "")
        body_ref = created_elements.get(body_id)
        if body_ref is None:
            continue
        body_object = dereference(body_ref)
        kids = body_object.get("/K") if body_object is not None else None
        if not isinstance(kids, (ArrayObject, list)):
            continue
        order_by_ref: dict[tuple[Any, ...], int] = {}
        for index, proposal in enumerate(page_proposals):
            if str(proposal.get("parent_proposal_id") or "") != body_id:
                continue
            child_ref = created_elements.get(str(proposal.get("element_id") or ""))
            if child_ref is not None:
                order_by_ref[ref_key(child_ref)] = index
        if not order_by_ref:
            continue
        current = list(kids)
        current_with_positions = list(enumerate(current))
        current_with_positions.sort(
            key=lambda entry: (order_by_ref.get(ref_key(entry[1]), len(page_proposals) + entry[0]), entry[0])
        )
        body_object[NameObject("/K")] = ArrayObject([child for _position, child in current_with_positions])


def resolve_text_target(
    proposal: dict[str, Any],
    *,
    ensure_element: Any,
    ensure_list_body: Any,
) -> tuple[Any, str] | None:
    """Resolve text-show MCIDs that belong to list structure elements.

    LI text is a fallback for a body paragraph when the source run could not be
    split. Explicit Lbl/LBody proposals retain their own semantic structure.
    Other roles are handled by the generic writer.
    """
    role = str(proposal.get("tag_role") or "")
    if role == "LI":
        return ensure_list_body(proposal), "LBody"
    if role in {"Lbl", "LBody"}:
        return ensure_element(proposal), role
    return None


# Backwards-compatible name used by tests and older custom integrations.
build_list_item_proposals = build_list_rule_output
