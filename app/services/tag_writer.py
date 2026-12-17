from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Any

import fitz
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    ContentStream,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    TextStringObject,
)

from .pdf_analyzer import _text_parity, _visual_parity, audit_marked_content_text_coverage, sha256_file
from .position_aware_text import occurrence_bbox_for_proposal, tokenize_words
from .occurrence_matcher import select_unique_best_geometry_match
from .inline_span_ownership import reassign_inline_span_owners
from .tag_rules import DEFAULT_RULE_REGISTRY, blank as blank_rules, footer as footer_rules, list as list_rules
from .structure_reader import deref, read_structure

TEXT_SHOW_OPS = {b"Tj", b"TJ", b"'", b'"'}
ACTUAL_TEXT_SPLIT_SOURCES = {"red_text", "underline", "strikethrough", "replacement_text", "circle_enclosure", "oval_enclosure", "rounded_rectangle_enclosure"}
INLINE_PATTERNS = [
    (re.compile(r"_{2,}"), "Blank", "blank_response"),
    (re.compile(r"…{2,}|\.{3,}"), "Blank", "blank_or_ellipsis"),
    (re.compile(r"[□☐☑✓✔✗✘]"), "Check Box", "checkbox_or_tick"),
]


_MATCH_CHAR_TRANSLATION = str.maketrans({
    "\u0091": "'", "\u0092": "'", "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u0093": "\"", "\u0094": "\"", "\u201c": "\"", "\u201d": "\"", "\u201e": "\"",
    "\u0096": "-", "\u0097": "-", "\u2013": "-", "\u2014": "-",
    "\u00a0": " ", "\u00ad": "",
})


def _norm(value: str) -> str:
    normalized = (value or "").translate(_MATCH_CHAR_TRANSLATION)
    # Some producers encode inter-word spaces as ASCII information separators
    # (not Unicode whitespace). Treat those control separators as spaces for
    # matching while preserving the original source operators in the PDF.
    normalized = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", normalized)
    return re.sub(r"\s+", " ", normalized).strip().casefold()


def _fragment_match_pattern(value: str, *, case_sensitive: bool = False) -> str:
    """Build a safe substring pattern for text-show fragments.

    PDF text-show operations can start or end with punctuation because a
    sentence is split around an answer underline (for example ``. I can...``).
    Word boundaries are needed only when the fragment edge itself is a word
    character; demanding a boundary before punctuation rejects valid pieces.
    """
    if case_sensitive:
        text, _unused_offsets = _normalize_with_offsets(value, case_sensitive=True)
    else:
        text = _norm(value)
    if not text:
        return r"(?!)"
    # Hyphens and apostrophes are part of a lexical token here. A fragment
    # such as "expression" must not match the suffix of "self-expression".
    token_edge = r"[A-Za-z0-9_\-’']"
    prefix = rf"(?<!{token_edge})" if text[0].isalnum() or text[0] == "_" else ""
    suffix = rf"(?!{token_edge})" if text[-1].isalnum() or text[-1] == "_" else ""
    return prefix + re.escape(text) + suffix


def _deref(value: Any) -> Any:
    return deref(value)


def _add_object(writer: PdfWriter, obj: Any) -> Any:
    return writer._add_object(obj)


def _new_struct_elem(
    writer: PdfWriter,
    role: str,
    parent_ref: Any,
    *,
    actual_text: str | None = None,
    alt_text: str | None = None,
    table_scope: str | None = None,
) -> Any:
    data = DictionaryObject({
        NameObject("/Type"): NameObject("/StructElem"),
        NameObject("/S"): NameObject("/" + role),
        NameObject("/P"): parent_ref,
        NameObject("/K"): ArrayObject(),
    })
    if actual_text is not None:
        data[NameObject("/ActualText")] = TextStringObject(actual_text)
    if alt_text is not None:
        data[NameObject("/Alt")] = TextStringObject(alt_text)
    if role == "TH" and table_scope in {"Row", "Column"}:
        data[NameObject("/A")] = DictionaryObject({
            NameObject("/O"): NameObject("/Table"),
            NameObject("/Scope"): NameObject("/" + table_scope),
        })
    return _add_object(writer, data)


def _remove_actual_text_from_paragraph_struct_elems(writer: PdfWriter) -> int:
    """Paragraphs use their marked-content text; /ActualText is reserved for inline spans.

    Apply this at the final structure-writing boundary so no detector or fallback
    path can accidentally leave /ActualText on a /P StructElem.
    """
    removed = 0
    for obj in writer._objects:
        if not isinstance(obj, DictionaryObject):
            continue
        if str(obj.get("/Type") or "") != "/StructElem":
            continue
        if str(obj.get("/S") or "") != "/P":
            continue
        if NameObject("/ActualText") in obj:
            del obj[NameObject("/ActualText")]
            removed += 1
    return removed


def _normalize_span_actual_text_boundaries(writer: PdfWriter) -> int:
    """Pad every Span /ActualText value with exactly one ASCII space per side.

    This is applied once at the final structure-writing boundary so all Span
    creation paths (detector proposals, inline text splitting, visual controls,
    blanks, and fallbacks) follow the same spacing policy. It changes only the
    semantic replacement string; visible text operators and geometry are not
    modified. Whitespace-only replacements remain one single space.
    """
    normalized_count = 0
    actual_text_key = NameObject("/ActualText")
    for obj in writer._objects:
        if not isinstance(obj, DictionaryObject):
            continue
        if str(obj.get("/Type") or "") != "/StructElem":
            continue
        if str(obj.get("/S") or "") != "/Span":
            continue
        if actual_text_key not in obj:
            continue

        current = str(obj[actual_text_key])
        content = current.strip()
        normalized = f" {content} " if content else " "
        if current != normalized:
            obj[actual_text_key] = TextStringObject(normalized)
            normalized_count += 1
    return normalized_count


def _new_mcid(state: dict[str, Any]) -> int:
    mcid = int(state["next_mcid"])
    state["next_mcid"] = mcid + 1
    return mcid


def _add_mcr(
    writer: PdfWriter, page_ref: Any, state: dict[str, Any], owner_ref: Any, role: str,
    *, source_order: tuple[int, ...] | None = None,
) -> int:
    mcid = _new_mcid(state)
    while len(state["parent_array"]) <= mcid:
        state["parent_array"].append(NameObject("/Null"))
    state["parent_array"][mcid] = owner_ref
    mcr = _add_object(writer, DictionaryObject({
        NameObject("/Type"): NameObject("/MCR"),
        NameObject("/Pg"): page_ref,
        NameObject("/MCID"): NumberObject(mcid),
    }))
    if source_order is not None and hasattr(mcr, "idnum"):
        state.setdefault("source_order_by_mcr", {})[(int(mcr.idnum), int(mcr.generation))] = tuple(int(v) for v in source_order)
    _deref(owner_ref)[NameObject("/K")].append(mcr)
    state["tag_counts"][role] += 1
    return mcid


def _indirect_ref_key(value: Any) -> tuple[int, int] | None:
    if hasattr(value, "idnum") and hasattr(value, "generation"):
        try:
            return int(value.idnum), int(value.generation)
        except (TypeError, ValueError):
            return None
    return None


def _minimum_descendant_source_order(
    value: Any,
    source_order_by_mcr: dict[tuple[int, int], tuple[int, ...]],
    visited: set[tuple[int, int]] | None = None,
) -> tuple[int, ...] | None:
    """Find the earliest original-content position represented by a K child."""
    visited = visited or set()
    ref_key = _indirect_ref_key(value)
    if ref_key and ref_key in visited:
        return None
    if ref_key:
        visited.add(ref_key)
        direct_order = source_order_by_mcr.get(ref_key)
        if direct_order is not None:
            return direct_order
    obj = _deref(value)
    if not hasattr(obj, "get"):
        return None
    if str(_deref(obj.get("/Type") or "")) == "/MCR":
        return source_order_by_mcr.get(ref_key) if ref_key else None
    kids = _deref(obj.get("/K"))
    if isinstance(kids, (list, ArrayObject)):
        orders = [
            order for child in kids
            if (order := _minimum_descendant_source_order(child, source_order_by_mcr, set(visited))) is not None
        ]
        return min(orders) if orders else None
    if kids is not None:
        return _minimum_descendant_source_order(kids, source_order_by_mcr, set(visited))
    return None


def _reorder_semantic_children_by_source_order(
    element_ref: Any, source_order_by_mcr: dict[tuple[int, int], tuple[int, ...]],
) -> None:
    """Place nested Spans/P children in original content reading order.

    Visual blank Spans are discovered before text MCIDs are serialized. Without
    this final ordering pass, a Span could appear before all of its paragraph's
    text even when its response line occurs midway through the source sentence.
    Only P/LBody/table-cell parents are reordered; list LI/label/body scaffolding
    and the document-level visual sort retain their dedicated ordering rules.
    """
    parent = _deref(element_ref)
    if not hasattr(parent, "get"):
        return
    role = str(_deref(parent.get("/S") or "")).lstrip("/")
    if role not in {"P", "LBody", "TD", "TH"}:
        return
    raw_kids = _deref(parent.get("/K"))
    if not isinstance(raw_kids, (list, ArrayObject)) or len(raw_kids) < 2:
        return
    decorated: list[tuple[tuple[int, ...] | None, int, Any]] = []
    for index, child in enumerate(raw_kids):
        order = _minimum_descendant_source_order(child, source_order_by_mcr)
        decorated.append((order, index, child))
    # Never guess a partial order. If any child has no source position (e.g. a
    # deliberately empty table-cell Span), retain the writer's stable order.
    if any(order is None for order, _index, _child in decorated):
        return
    decorated.sort(key=lambda item: (item[0], item[1]))
    parent[NameObject("/K")] = ArrayObject([child for _order, _index, child in decorated])


def _bdc(role: str, mcid: int) -> tuple[list[Any], bytes]:
    props = DictionaryObject({NameObject("/MCID"): NumberObject(mcid)})
    return ([NameObject("/" + role), props], b"BDC")


def _emc() -> tuple[list[Any], bytes]:
    return ([], b"EMC")


def _marked_ops(role: str, mcid: int, operation: tuple[Any, bytes]) -> list[tuple[Any, bytes]]:
    return [_bdc(role, mcid), operation, _emc()]


def _extract_segment_text(
    temp_page: Any,
    temp_writer: PdfWriter,
    segment_ops: list[tuple[Any, bytes]],
    *,
    strip: bool = True,
) -> str:
    stream = ContentStream(None, temp_writer)
    stream.operations = segment_ops
    decoded = DecodedStreamObject()
    decoded.set_data(stream.get_data())
    old_contents = temp_page.get("/Contents")
    temp_page[NameObject("/Contents")] = decoded
    try:
        text = (temp_page.extract_text() or "").replace("\x00", "")
        return text.strip() if strip else text
    finally:
        if old_contents is None:
            temp_page.pop(NameObject("/Contents"), None)
        else:
            temp_page[NameObject("/Contents")] = old_contents


def _font_allows_ascii_split(page: Any, page_ops: list[tuple[Any, bytes]], absolute_op_index: int) -> bool:
    # Tf can legally appear before BT, so inspect the page stream up to this show operator.
    font_name = None
    for operands, op in page_ops[:absolute_op_index + 1]:
        if op == b"Tf" and operands:
            font_name = str(operands[0])
    if not font_name:
        return False
    resources = _deref(page.get("/Resources"))
    fonts = _deref(resources.get("/Font")) if resources else None
    font = _deref(fonts.get(font_name)) if fonts else None
    if not font:
        return False
    subtype = str(_deref(font.get("/Subtype") or ""))
    if subtype not in {"/Type1", "/TrueType"}:
        return False
    encoding = _deref(font.get("/Encoding"))
    if hasattr(encoding, "get") and _deref(encoding.get("/Differences")) is not None:
        return False
    if encoding is not None and str(encoding) not in {"/WinAnsiEncoding", "/StandardEncoding", "/MacRomanEncoding"}:
        return False
    base_font = str(_deref(font.get("/BaseFont") or ""))
    return not any(token in base_font for token in ("Symbol", "ZapfDingbats"))


def _get_ascii_string(operands: list[Any]) -> str | None:
    if len(operands) != 1 or not isinstance(operands[0], TextStringObject):
        return None
    value = operands[0]
    text = str(value)
    raw = getattr(value, "original_bytes", None)
    if not text or not text.isascii() or not isinstance(raw, bytes) or raw != text.encode("ascii"):
        return None
    return text


def _proposal_index(proposals: list[dict[str, Any]], page_number: int) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {}
    for row in proposals:
        if int(row.get("page_number", 0)) != page_number:
            continue
        key = _norm(str(row.get("text") or ""))
        if key:
            result.setdefault(key, []).append(row)
    return result


def _choose_proposal(text: str, lookup: dict[str, list[dict[str, Any]]]) -> dict[str, Any] | None:
    """Conservatively match one complete PDF text object to a proposal."""
    normalized = _norm(text)
    exact = lookup.get(normalized, [])
    priority = {"Span": 0, "Lbl": 1, "LI": 2, "H1": 3, "H2": 4, "P": 5}
    exact = [row for row in exact if str(row.get("tag_role")) in priority]
    if exact:
        selected = sorted(exact, key=lambda row: priority.get(str(row.get("tag_role")), 9))[0]
        return {**selected, "_writer_match": "exact", "_writer_match_quality": 1.0}
    allowed = {"Lbl", "LI", "H1", "H2", "P"}
    candidates: list[tuple[float, int, dict[str, Any]]] = []
    for key, rows in lookup.items():
        if len(key) < 5 or key not in normalized:
            continue
        ratio = len(key) / max(1, len(normalized))
        for row in rows:
            role = str(row.get("tag_role"))
            if role not in allowed:
                continue
            minimum = 0.68 if role == "LI" else (0.28 if role in {"H1", "H2"} else 0.40)
            if ratio >= minimum:
                candidates.append((ratio, -priority.get(role, 9), row))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[1], item[0]), reverse=True)
    ratio, _priority, selected = candidates[0]
    return {**selected, "_writer_match": "contained_line", "_writer_match_quality": round(ratio, 3)}


def _inline_segments(text: str) -> list[tuple[str, str, str | None]]:
    matches: list[tuple[int, int, str]] = []
    for pattern, actual_text, _category in INLINE_PATTERNS:
        matches.extend((m.start(), m.end(), actual_text) for m in pattern.finditer(text))
    matches.extend((m.start(), m.end(), "Exclamation Mark") for m in re.finditer(r"!", text))
    matches.sort(key=lambda item: (item[0], item[1]))
    filtered: list[tuple[int, int, str]] = []
    cursor = -1
    for item in matches:
        if item[0] >= cursor:
            filtered.append(item)
            cursor = item[1]
    if not filtered:
        return [("text", text, None)]
    result: list[tuple[str, str, str | None]] = []
    cursor = 0
    for start, end, actual_text in filtered:
        if start > cursor:
            result.append(("text", text[cursor:start], None))
        result.append(("span", text[start:end], actual_text))
        cursor = end
    if cursor < len(text):
        result.append(("text", text[cursor:], None))
    return [row for row in result if row[1]]


def _has_inline_candidate(text: str) -> bool:
    return any(pattern.search(text) for pattern, _, _ in INLINE_PATTERNS) or "!" in text


def _has_inline_child_proposal(proposal: dict[str, Any], page_proposals: list[dict[str, Any]]) -> bool:
    """Return True when this logical P owns a separately tagged inline child.

    Some worksheet sentences are split into multiple P proposal fragments but
    share one structure_element_id. If any fragment owns a blank/mark Span,
    do not put /ActualText on the parent P while coalescing its text runs: that
    parent override could hide later text fragments or the nested Span's own
    accessible name.
    """
    structure_id = str(proposal.get("structure_element_id") or proposal.get("element_id") or "")
    logical_ids = {structure_id} if structure_id else set()
    for row in page_proposals:
        if str(row.get("tag_role") or "") == "P":
            row_structure_id = str(row.get("structure_element_id") or row.get("element_id") or "")
            if structure_id and row_structure_id == structure_id and row.get("element_id"):
                logical_ids.add(str(row["element_id"]))
    return any(
        str(row.get("tag_role") or "") == "Span"
        and str(row.get("parent_proposal_id") or "") in logical_ids
        for row in page_proposals
    )


def _tag_split_tj(
    writer: PdfWriter,
    page_ref: Any,
    state: dict[str, Any],
    text: str,
    parent_role: str,
    parent_ref: Any,
    *,
    source_order: tuple[int, ...] | None = None,
) -> list[tuple[Any, bytes]]:
    """Create actual MCID runs for simple-font inline semantic spans."""
    output: list[tuple[Any, bytes]] = []
    parts = _inline_segments(text)
    if len(parts) == 1 and parts[0][0] == "text":
        return []
    for part_index, (kind, chunk, actual_text) in enumerate(parts):
        part_order = (*source_order, part_index) if source_order is not None else None
        if kind == "span":
            span_ref = _new_struct_elem(writer, "Span", parent_ref, actual_text=actual_text)
            _deref(parent_ref)[NameObject("/K")].append(span_ref)
            mcid = _add_mcr(writer, page_ref, state, span_ref, "Span", source_order=part_order)
            output.extend(_marked_ops("Span", mcid, ([TextStringObject(chunk)], b"Tj")))
        else:
            mcid = _add_mcr(writer, page_ref, state, parent_ref, parent_role, source_order=part_order)
            output.extend(_marked_ops(parent_role, mcid, ([TextStringObject(chunk)], b"Tj")))
    return output



def _tag_split_tj_array(
    writer: PdfWriter,
    page_ref: Any,
    state: dict[str, Any],
    operands: list[Any],
    parent_role: str,
    parent_ref: Any,
    *,
    source_order: tuple[int, ...] | None = None,
) -> list[tuple[Any, bytes]]:
    """Split exclamation punctuation inside TJ arrays into nested Span MCIDs.

    Original encoded bytes and numeric kerning adjustments are retained. This
    avoids decoding and re-encoding source-font text merely to tag punctuation.
    """
    if len(operands) != 1 or not isinstance(operands[0], ArrayObject):
        return []
    original = operands[0]
    chunks: list[tuple[str, list[Any], str | None]] = []
    current: list[Any] = []
    found = False

    def has_text(items: list[Any]) -> bool:
        for item in items:
            if isinstance(item, TextStringObject):
                if getattr(item, "original_bytes", b""):
                    return True
            elif isinstance(item, ByteStringObject) and bytes(item):
                return True
        return False

    for item in original:
        if isinstance(item, TextStringObject):
            raw = getattr(item, "original_bytes", None)
            if not isinstance(raw, bytes):
                current.append(item)
                continue
        elif isinstance(item, ByteStringObject):
            raw = bytes(item)
        else:
            current.append(item)
            continue

        if b"!" not in raw:
            current.append(item)
            continue

        found = True
        cursor = 0
        while True:
            position = raw.find(b"!", cursor)
            if position < 0:
                break
            before = raw[cursor:position]
            if before:
                current.append(ByteStringObject(before))
            span_items: list[Any] = []
            # A numeric-only segment before punctuation is needed to position
            # that punctuation, so carry it with the Span segment.
            if current and not has_text(current):
                span_items.extend(current)
                current = []
            elif current:
                chunks.append(("text", current, None))
                current = []
            span_items.append(ByteStringObject(b"!"))
            chunks.append(("span", span_items, "Exclamation Mark"))
            cursor = position + 1
        after = raw[cursor:]
        if after:
            current.append(ByteStringObject(after))

    if current:
        chunks.append(("text", current, None))
    if not found:
        return []

    output: list[tuple[Any, bytes]] = []
    for part_index, (kind, items, actual_text) in enumerate(chunks):
        if not items:
            continue
        part_order = (*source_order, part_index) if source_order is not None else None
        operation = ([ArrayObject(items)], b"TJ")
        if kind == "span":
            span_ref = _new_struct_elem(
                writer, "Span", parent_ref, actual_text=actual_text or "Special inline content"
            )
            _deref(parent_ref)[NameObject("/K")].append(span_ref)
            mcid = _add_mcr(writer, page_ref, state, span_ref, "Span", source_order=part_order)
            output.extend(_marked_ops("Span", mcid, operation))
        else:
            mcid = _add_mcr(writer, page_ref, state, parent_ref, parent_role, source_order=part_order)
            output.extend(_marked_ops(parent_role, mcid, operation))
    return output


def _find_text_objects(page: Any, writer: PdfWriter) -> tuple[list[dict[str, Any]], ContentStream]:
    original_contents = page.get_contents()
    if original_contents is None:
        return [], ContentStream(None, writer)
    content = ContentStream(original_contents, writer)
    ops = content.operations
    objects: list[dict[str, Any]] = []
    start = None
    for index, (_operands, op) in enumerate(ops):
        if op == b"BT":
            start = index
        elif op == b"ET" and start is not None:
            segment = ops[start:index + 1]
            if any(seg_op in TEXT_SHOW_OPS for _, seg_op in segment):
                objects.append({"start": start, "end": index, "operations": segment})
            start = None
    if start is not None:
        raise ValueError("An unterminated BT text object was found; no output PDF was created.")
    return objects, content


def _normalize_with_offsets(value: str, *, case_sensitive: bool = False) -> tuple[str, list[tuple[int, int]]]:
    """Return whitespace-normalized, case-folded text plus raw-character offsets."""
    chars: list[str] = []
    spans: list[tuple[int, int]] = []
    for index, original_char in enumerate(value or ""):
        if ord(original_char) in {*range(0x00, 0x09), 0x0B, 0x0C, *range(0x0E, 0x20)}:
            translated = " "
        else:
            translated = original_char.translate(_MATCH_CHAR_TRANSLATION)
        if not translated:
            continue
        for char in translated:
            if char.isspace():
                if not chars:
                    continue
                if chars[-1] == " ":
                    spans[-1] = (spans[-1][0], index + 1)
                else:
                    chars.append(" ")
                    spans.append((index, index + 1))
                continue
            mapped_chars = char if case_sensitive else char.casefold()
            for mapped_char in mapped_chars:
                chars.append(mapped_char)
                spans.append((index, index + 1))
    while chars and chars[-1] == " ":
        chars.pop()
        spans.pop()
    return "".join(chars), spans


def _normalize_trace_records(
    characters: list[str], boxes: list[list[float]],
) -> tuple[str, list[list[float]]]:
    """Normalize trace characters while retaining a bbox for every output char.

    Unlike normal proposal matching, this must preserve internal spaces. They
    are important when a single Tj/TJ operator paints a complete sentence.
    """
    if not characters or len(characters) != len(boxes):
        return "", []
    normalized, offsets = _normalize_with_offsets("".join(characters))
    normalized_boxes: list[list[float]] = []
    for start, end in offsets:
        selected = boxes[start:end]
        if not selected:
            normalized_boxes.append([0.0, 0.0, 0.0, 0.0])
            continue
        normalized_boxes.append([
            min(box[0] for box in selected),
            min(box[1] for box in selected),
            max(box[2] for box in selected),
            max(box[3] for box in selected),
        ])
    return normalized, normalized_boxes


def _build_text_trace_state(visual_page: Any) -> dict[str, Any] | None:
    """Build PyMuPDF trace geometry grouped by its paint-operation sequence.

    ``seqno`` is significant here: text inside a Form XObject is included in
    ``get_texttrace()``, even though the page-level writer does not split that
    Form's internal text-show operators. A page-wide string cursor can therefore
    attach a direct page run to an identical word painted inside a Form. Grouping
    by ``seqno`` allows the writer to align each direct Tj/TJ operator with its
    actual paint operation.
    """
    try:
        trace = visual_page.get_texttrace()
    except Exception:
        return None

    by_seqno_raw: dict[int, tuple[list[str], list[list[float]]]] = {}
    all_chars: list[str] = []
    all_boxes: list[list[float]] = []
    for span in trace or []:
        try:
            seqno = int(span.get("seqno"))
        except (TypeError, ValueError):
            seqno = -1
        if seqno not in by_seqno_raw:
            by_seqno_raw[seqno] = ([], [])
        span_chars, span_boxes = by_seqno_raw[seqno]
        for character in span.get("chars", []):
            if not isinstance(character, (tuple, list)) or len(character) < 4:
                continue
            codepoint = character[0]
            bbox = character[3]
            if not isinstance(codepoint, int) or codepoint <= 0 or not isinstance(bbox, (tuple, list)) or len(bbox) != 4:
                continue
            try:
                source_char = chr(codepoint)
                box = [float(value) for value in bbox]
            except (ValueError, OverflowError, TypeError):
                continue
            span_chars.append(source_char)
            span_boxes.append(box)
            all_chars.append(source_char)
            all_boxes.append(box)

    if not all_chars:
        return None

    by_seqno: dict[int, dict[str, Any]] = {}
    for seqno, (characters, boxes) in by_seqno_raw.items():
        text, normalized_boxes = _normalize_trace_records(characters, boxes)
        if text and len(text) == len(normalized_boxes):
            by_seqno[seqno] = {"text": text, "bboxes": normalized_boxes}

    trace_text, trace_bboxes = _normalize_trace_records(all_chars, all_boxes)
    return {
        "text": trace_text,
        "bboxes": trace_bboxes,
        "by_seqno": by_seqno,
    }


def _count_pdf_paint_events(
    operations: list[tuple[Any, bytes]],
    resources: Any,
    reader: PdfReader,
    *,
    visited_forms: tuple[int, ...] = (),
) -> tuple[int, dict[int, int], bool]:
    """Count visible PDF paint operations and index direct text-show operators.

    PyMuPDF trace ``seqno`` values count paint operations, not raw PDF tokens.
    Form XObjects are recursively counted at their invocation point so their
    text does not shift the alignment of later page-level Tj/TJ operators.
    The boolean is false when an XObject cannot be inspected safely.
    """
    event_count = 0
    text_seqnos: dict[int, int] = {}
    path_has_content = False
    resource_dict = _deref(resources) if resources is not None else None
    xobjects = _deref(resource_dict.get("/XObject")) if resource_dict else None

    path_construction_ops = {b"m", b"l", b"c", b"v", b"y", b"re", b"h"}
    for index, (operands, operator) in enumerate(operations):
        if operator in path_construction_ops:
            path_has_content = True
            continue
        if operator in _PATH_PAINT_OPS:
            if path_has_content:
                event_count += 1
            path_has_content = False
            continue
        if operator == b"n":
            path_has_content = False
            continue
        if operator in TEXT_SHOW_OPS:
            text_seqnos[index] = event_count
            event_count += 1
            continue
        if operator == b"sh":
            event_count += 1
            continue
        if operator in {b"BI", b"INLINE IMAGE"}:
            event_count += 1
            continue
        if operator != b"Do":
            continue
        if not operands or not xobjects:
            return event_count, text_seqnos, False
        try:
            resource_name = str(operands[0])
            xobject = _deref(xobjects.get(resource_name))
            if not hasattr(xobject, "get"):
                return event_count, text_seqnos, False
            subtype = str(_deref(xobject.get("/Subtype") or ""))
            if subtype == "/Image":
                event_count += 1
                continue
            if subtype != "/Form":
                return event_count, text_seqnos, False
            reference = getattr(xobject, "indirect_reference", None)
            identity = int(getattr(reference, "idnum", 0) or id(xobject))
            if identity in visited_forms:
                return event_count, text_seqnos, False
            form_resources = (
                _deref(xobject.get("/Resources"))
                if xobject.get("/Resources") is not None else resource_dict
            )
            form_operations = ContentStream(xobject, reader).operations
            nested_count, _nested_map, nested_supported = _count_pdf_paint_events(
                form_operations,
                form_resources,
                reader,
                visited_forms=(*visited_forms, identity),
            )
            if not nested_supported:
                return event_count, text_seqnos, False
            event_count += nested_count
        except Exception:
            return event_count, text_seqnos, False

    return event_count, text_seqnos, True


def _build_text_show_seqno_map(
    operations: list[tuple[Any, bytes]],
    page: Any,
    reader: PdfReader,
    visual_page: Any,
) -> dict[int, int]:
    """Map page-level Tj/TJ operations to verified PyMuPDF paint sequence IDs."""
    try:
        resources = _deref(page.get("/Resources"))
        event_count, text_seqnos, supported = _count_pdf_paint_events(
            operations, resources, reader
        )
        bboxlog_count = len(visual_page.get_bboxlog())
    except Exception:
        return {}
    # Never use a partially counted stream: one unrecognized painting operator
    # could shift every later sequence number and silently swap repeated words.
    if not supported or event_count != bboxlog_count:
        return {}
    return text_seqnos


def _compact_trace_text(value: str) -> tuple[str, list[int]]:
    """Remove formatting characters while retaining indexes into normalized text."""
    compact_chars: list[str] = []
    source_indexes: list[int] = []
    for index, char in enumerate(value):
        if char.isalnum():
            compact_chars.append(char)
            source_indexes.append(index)
    return "".join(compact_chars), source_indexes


def _align_text_object_runs_to_trace(
    runs: list[dict[str, Any]],
    trace_state: dict[str, Any],
) -> None:
    """Bind text-show fragments to the next matching trace sequence in stream order.

    Some PDFs place many Tj/TJ fragments inside one BT/ET object, while MuPDF
    reports their painted glyphs as one aggregated trace span. Other PDFs expose
    each word as its own trace span. This object-level sequence matcher handles
    both cases and uses one monotonic page cursor, so a later duplicate word
    cannot steal an earlier physical occurrence (or vice versa).
    """
    by_seqno = trace_state.get("by_seqno") or {}
    entries: list[dict[str, Any]] = []
    for seqno, row in sorted(by_seqno.items(), key=lambda item: int(item[0])):
        trace_text = str(row.get("text") or "")
        trace_boxes = row.get("bboxes") or []
        if not trace_text or len(trace_text) != len(trace_boxes):
            continue
        compact, source_indexes = _compact_trace_text(trace_text)
        if not compact:
            continue
        compact_boxes = [
            [float(value) for value in trace_boxes[index]]
            for index in source_indexes
            if isinstance(trace_boxes[index], (list, tuple)) and len(trace_boxes[index]) == 4
        ]
        if len(compact_boxes) != len(compact):
            continue
        entries.append({"seqno": int(seqno), "compact": compact, "boxes": compact_boxes})

    if not entries:
        return

    start_cursor = int(trace_state.get("_writer_object_trace_cursor", 0))
    start_cursor = max(0, min(start_cursor, len(entries)))
    run_specs: list[dict[str, Any]] = []
    total_chars = 0
    for run_index, run in enumerate(runs):
        normalized, offsets = _normalize_with_offsets(str(run.get("text") or ""))
        compact, source_indexes = _compact_trace_text(normalized)
        if not compact or not offsets:
            continue
        run_specs.append({
            "run": run,
            "run_index": run_index,
            "normalized": normalized,
            "offsets": offsets,
            "compact": compact,
            "source_indexes": source_indexes,
        })
        total_chars += len(compact)

    if not run_specs:
        return

    # Score short forward windows. The best window explains the largest amount
    # of this BT/ET object's source text using trace glyphs in the same order.
    max_window = min(24, len(entries))
    best: tuple[tuple[int, int, int, int], dict[str, Any]] | None = None

    for window_start in range(start_cursor, len(entries)):
        for window_size in range(1, max_window + 1):
            window_end = min(len(entries), window_start + window_size)
            selected_entries = entries[window_start:window_end]
            joined_text = "".join(row["compact"] for row in selected_entries)
            joined_boxes: list[list[float]] = []
            joined_entry_indexes: list[int] = []
            for relative_index, row in enumerate(selected_entries):
                joined_boxes.extend(row["boxes"])
                joined_entry_indexes.extend([window_start + relative_index] * len(row["boxes"]))

            cursor = 0
            matched_chars = 0
            matched_runs = 0
            last_used_entry = window_start
            run_matches: list[tuple[dict[str, Any], list[list[float]], int]] = []
            for spec in run_specs:
                needle = spec["compact"]
                found = joined_text.find(needle, cursor)
                if found < 0:
                    continue
                end = found + len(needle)
                matched_boxes = joined_boxes[found:end]
                if len(matched_boxes) != len(needle):
                    continue

                # Reconstruct one bbox per normalized source character. Punctuation
                # and spaces inherit the nearest glyph box; they do not enlarge it.
                char_boxes: list[list[float]] = []
                compact_box_by_source_index = {
                    source_index: matched_boxes[pos]
                    for pos, source_index in enumerate(spec["source_indexes"])
                }
                last_box = matched_boxes[0]
                for norm_index, char in enumerate(spec["normalized"]):
                    if norm_index in compact_box_by_source_index:
                        last_box = compact_box_by_source_index[norm_index]
                    char_boxes.append(last_box)

                last_used_entry = joined_entry_indexes[end - 1]
                run_matches.append((spec["run"], char_boxes, joined_entry_indexes[found]))
                matched_chars += len(needle)
                matched_runs += 1
                cursor = end

            if not matched_runs:
                continue
            score = (matched_chars, matched_runs, -window_size, -window_start)
            candidate = {
                "run_matches": run_matches,
                "last_used_entry": last_used_entry,
                "window_start": window_start,
                "window_end": window_end,
                "matched_chars": matched_chars,
                "matched_runs": matched_runs,
                "total_chars": total_chars,
            }
            if best is None or score > best[0]:
                best = (score, candidate)

    if best is None:
        return

    chosen = best[1]
    # A conservative minimum prevents a tiny incidental word from anchoring an
    # otherwise unrelated text object to a random trace section.
    coverage = chosen["matched_chars"] / max(1, total_chars)
    if coverage < 0.35:
        return

    for run, char_boxes, _entry_index in chosen["run_matches"]:
        run["_writer_normalized_char_bboxes"] = char_boxes
        run["_writer_trace_alignment_status"] = "ordered_text_object_trace"
    trace_state["_writer_object_trace_cursor"] = int(chosen["last_used_entry"]) + 1


def _attach_text_trace_geometry(
    runs: list[dict[str, Any]],
    trace_state: dict[str, Any] | None,
    text_seqnos: dict[int, int] | None = None,
    *,
    absolute_start_index: int = 0,
) -> None:
    """Attach character boxes using the exact page paint-operation sequence.

    If the PDF stream cannot be mapped to paint sequence IDs, a global trace
    match is accepted only when the normalized run text occurs exactly once on
    the page. Repeated or ambiguous strings are deliberately left without
    guessed geometry; downstream duplicate protection then keeps them out of
    the wrong structural owner.
    """
    if not trace_state:
        return
    trace_text = str(trace_state.get("text") or "")
    trace_bboxes = trace_state.get("bboxes") or []
    by_seqno = trace_state.get("by_seqno") or {}
    _align_text_object_runs_to_trace(runs, trace_state)

    for run in runs:
        run_text, raw_offsets = _normalize_with_offsets(str(run.get("text") or ""))
        if not run_text or not raw_offsets:
            continue
        run["_writer_normalized_raw_offsets"] = raw_offsets

        absolute_index = absolute_start_index + int(run.get("local_index", 0))
        expected_seqno = (text_seqnos or {}).get(absolute_index)
        trace_item = by_seqno.get(expected_seqno) if expected_seqno is not None else None
        if isinstance(trace_item, dict):
            expected_text = str(trace_item.get("text") or "")
            expected_boxes = trace_item.get("bboxes") or []
            match_at = expected_text.find(run_text)
            if match_at >= 0 and match_at + len(run_text) <= len(expected_boxes):
                run["_writer_normalized_char_bboxes"] = expected_boxes[match_at:match_at + len(run_text)]
                run["_writer_trace_alignment_status"] = "paint_sequence"
                run["_writer_trace_seqno"] = int(expected_seqno)
                continue

        # A unique page-wide match remains a safe fallback for PDFs whose paint
        # operators are not represented by the sequence counter (for example,
        # an unsupported custom XObject). More than one occurrence is never
        # resolved by a first-string-match cursor.
        matches: list[int] = []
        cursor = 0
        while True:
            match_at = trace_text.find(run_text, cursor)
            if match_at < 0:
                break
            matches.append(match_at)
            cursor = match_at + 1
        if len(matches) == 1:
            match_at = matches[0]
            match_end = match_at + len(run_text)
            if match_end <= len(trace_bboxes):
                run["_writer_normalized_char_bboxes"] = trace_bboxes[match_at:match_end]
                run["_writer_trace_alignment_status"] = "unique_page_match"
        elif len(matches) > 1:
            run["_writer_trace_alignment_status"] = "ambiguous_repeated_text"
        else:
            run["_writer_trace_alignment_status"] = "no_trace_match"


def _bbox_for_text_range(
    runs: list[dict[str, Any]] | None, raw_start: int, raw_end: int,
) -> list[float] | None:
    """Return the union bbox for a raw text range when trace alignment exists."""
    boxes: list[list[float]] = []
    for run in runs or []:
        offsets = run.get("_writer_normalized_raw_offsets") or []
        char_boxes = run.get("_writer_normalized_char_bboxes") or []
        if len(offsets) != len(char_boxes):
            continue
        base = int(run.get("raw_start", 0))
        for (local_start, local_end), box in zip(offsets, char_boxes):
            absolute_start = base + int(local_start)
            absolute_end = base + int(local_end)
            if absolute_end <= raw_start or absolute_start >= raw_end:
                continue
            if isinstance(box, (list, tuple)) and len(box) == 4:
                boxes.append([float(value) for value in box])
    if not boxes:
        return None
    return [
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    ]


def _recover_standalone_list_label_run(
    run: dict[str, Any],
    full_text: str,
    page_proposals: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Map a separate numeric-marker text operation to its real ``Lbl`` node.

    Some worksheet PDFs paint a circled exercise number as its own text-show
    operation, then paint the instruction in later operations in the same BT
    object.  The page-wide text trace is not always in content-stream order
    when Form XObjects are present.  A repeated digit (commonly ``1`` in the
    page footer) can therefore give the marker run an unrelated trace bbox.

    Recover only when all of the following agree: the run is exactly a numeric
    label; the matching ``Lbl`` has one unambiguous same-LI body paragraph after
    it in this very text object; and native word-occurrence boxes place the
    marker immediately to the left of that paragraph on the same baseline.
    This avoids treating arbitrary one-digit text as a list label.
    """
    raw_start = int(run.get("raw_start", -1))
    raw_end = int(run.get("raw_end", -1))
    run_text = _norm(str(run.get("text") or ""))
    if raw_start < 0 or raw_end <= raw_start or not re.fullmatch(r"\d{1,2}[.)]?", run_text):
        return None
    if _norm(full_text[raw_start:raw_end]) != run_text:
        return None

    tail = _norm(full_text[raw_end:])
    if not tail:
        return None

    matches: list[dict[str, Any]] = []
    for label in page_proposals:
        if label.get("tag_role") != "Lbl":
            continue
        if str(label.get("activity_role") or "") != "list_label_ordered":
            continue
        if _norm(str(label.get("text") or "")) != run_text:
            continue

        li_id = str(label.get("parent_proposal_id") or "")
        if not li_id:
            continue
        body = next((
            row for row in page_proposals
            if row.get("tag_role") == "LBody"
            and str(row.get("parent_proposal_id") or "") == li_id
        ), None)
        if body is None:
            continue

        body_paragraphs = [
            row for row in page_proposals
            if row.get("tag_role") == "P"
            and str(row.get("activity_role") or "") == "list_body_paragraph"
            and str(row.get("parent_proposal_id") or "") == str(body.get("element_id") or "")
        ]
        for paragraph in body_paragraphs:
            body_text = _norm(str(paragraph.get("text") or ""))
            if not body_text or not tail.startswith(body_text):
                continue

            marker_box = paragraph_box = None
            raw_marker_box = label.get("position_bbox")
            raw_body_box = paragraph.get("position_bbox")
            if (
                isinstance(raw_marker_box, (list, tuple)) and len(raw_marker_box) == 4
                and isinstance(raw_body_box, (list, tuple)) and len(raw_body_box) == 4
            ):
                try:
                    marker_box = [float(value) for value in raw_marker_box]
                    paragraph_box = [float(value) for value in raw_body_box]
                except (TypeError, ValueError):
                    continue
            if marker_box is None or paragraph_box is None:
                continue

            marker_mid_y = (marker_box[1] + marker_box[3]) / 2.0
            body_mid_y = (paragraph_box[1] + paragraph_box[3]) / 2.0
            same_baseline = abs(marker_mid_y - body_mid_y) <= 5.0
            horizontal_gap = paragraph_box[0] - marker_box[2]
            adjacent = -8.0 <= horizontal_gap <= 60.0
            if same_baseline and adjacent:
                matches.append(label)

    # Ambiguous repeated labels are deliberately left to normal mapping and
    # review rather than being assigned to an arbitrary list item.
    unique = {str(row.get("element_id") or ""): row for row in matches}
    return next(iter(unique.values())) if len(unique) == 1 else None


def _geometry_match_score(
    occurrence_bbox: list[float] | None, proposal_bbox: Any,
) -> tuple[float, float, float] | None:
    """Score an occurrence against its proposal bbox; reject distant matches."""
    if not occurrence_bbox or not isinstance(proposal_bbox, (list, tuple)) or len(proposal_bbox) != 4:
        return None
    try:
        ox0, oy0, ox1, oy1 = (float(value) for value in occurrence_bbox)
        px0, py0, px1, py1 = (float(value) for value in proposal_bbox)
    except (TypeError, ValueError):
        return None
    if ox1 <= ox0 or oy1 <= oy0 or px1 <= px0 or py1 <= py0:
        return None

    ix = max(0.0, min(ox1, px1) - max(ox0, px0))
    iy = max(0.0, min(oy1, py1) - max(oy0, py0))
    intersection = ix * iy
    occurrence_area = max(0.01, (ox1 - ox0) * (oy1 - oy0))
    proposal_area = max(0.01, (px1 - px0) * (py1 - py0))
    occurrence_coverage = intersection / occurrence_area
    proposal_coverage = intersection / proposal_area

    ocx, ocy = (ox0 + ox1) / 2.0, (oy0 + oy1) / 2.0
    pcx, pcy = (px0 + px1) / 2.0, (py0 + py1) / 2.0
    center_distance = ((ocx - pcx) ** 2 + (ocy - pcy) ** 2) ** 0.5

    # Tiny extraction differences between fitz and the PDF writer are normal.
    # Permit a small 8pt expansion, but never bind a distant repeated word to
    # a proposal merely because its string happens to match.
    margin = 8.0
    near = not (
        ox1 < px0 - margin or ox0 > px1 + margin
        or oy1 < py0 - margin or oy0 > py1 + margin
    )
    if intersection <= 0.0 and not near:
        return None
    overlap = max(occurrence_coverage, proposal_coverage)
    return (overlap, -center_distance, -proposal_area)


def _extract_text_show_runs(
    temp_page: Any,
    temp_writer: PdfWriter,
    segment_ops: list[tuple[Any, bytes]],
) -> tuple[str, list[dict[str, Any]]]:
    """Decode each text-show operator separately while retaining raw text offsets.

    This is deliberately conservative: if incremental extraction cannot be
    mapped monotonically, the caller falls back to tagging the complete text
    object as a paragraph and records a review warning.
    """
    previous = ""
    runs: list[dict[str, Any]] = []
    full_text = ""
    for local_index, (operands, op) in enumerate(segment_ops):
        if op not in TEXT_SHOW_OPS:
            continue
        prefix = segment_ops[:local_index + 1]
        if not prefix or prefix[-1][1] != b"ET":
            prefix = [*prefix, ([], b"ET")]
        current = _extract_segment_text(temp_page, temp_writer, prefix, strip=False)
        if current.startswith(previous):
            delta = current[len(previous):]
        else:
            # Do not make a best-guess run alignment if the parser changes the
            # previously extracted prefix. The caller will mark the block P.
            return full_text, []
        raw_start = len(full_text)
        full_text += delta
        previous = current
        if not delta or not delta.strip():
            continue
        runs.append({
            "local_index": local_index,
            "operands": operands,
            "op": op,
            "text": delta,
            "raw_start": raw_start,
            "raw_end": len(full_text),
        })
    return full_text, runs


def _proposal_occurrence_windows(
    proposal: dict[str, Any], candidate_text: str,
) -> list[list[float]]:
    """Return exact word-occurrence boxes matching a candidate phrase.

    ``position_bbox`` is the union of every word in a proposal. That is too
    broad when a proposal contains repeated words or a short phrase also occurs
    in a different proposal. This helper finds each contiguous occurrence of
    the candidate's token sequence and returns one bbox per local occurrence.
    """
    raw_occurrences = proposal.get("position_occurrences")
    tokens = tokenize_words(candidate_text)
    if not isinstance(raw_occurrences, list) or not raw_occurrences or not tokens:
        return []

    ordered: list[dict[str, Any]] = []
    for row in raw_occurrences:
        if not isinstance(row, dict) or not isinstance(row.get("bbox"), (list, tuple)) or len(row.get("bbox")) < 4:
            continue
        try:
            bbox = [float(value) for value in row["bbox"][:4]]
        except (TypeError, ValueError):
            continue
        normalized = str(row.get("normalized_text") or "")
        if not normalized:
            fallback_tokens = tokenize_words(row.get("text"))
            normalized = fallback_tokens[0] if fallback_tokens else ""
        if not normalized:
            continue
        ordered.append({**row, "bbox": bbox, "normalized_text": normalized})
    # Preserve the analysis index's reading order: it groups lines by visual
    # top-to-bottom position and words left-to-right within each line. Sorting
    # individual word tops here can reorder mixed-font words on one baseline.
    normalized_words = [str(row["normalized_text"]) for row in ordered]
    boxes: list[list[float]] = []
    width = len(tokens)
    for start in range(0, len(normalized_words) - width + 1):
        if normalized_words[start:start + width] != tokens:
            continue
        window = ordered[start:start + width]
        boxes.append([
            min(float(row["bbox"][0]) for row in window),
            min(float(row["bbox"][1]) for row in window),
            max(float(row["bbox"][2]) for row in window),
            max(float(row["bbox"][3]) for row in window),
        ])
    return boxes


def _candidate_phrase_is_reused_by_other_proposal(candidate_text: str, other_text: str) -> bool:
    """Whether this candidate phrase is also contained in another proposal.

    A longer proposal must still be allowed to claim its complete unique
    sentence when it merely contains a shorter list phrase. The stricter guard
    applies when the current candidate is the shorter/equal phrase that could
    otherwise be stolen from another proposal.
    """
    candidate_norm = _norm(candidate_text)
    other_norm = _norm(other_text)
    if not candidate_norm or not other_norm:
        return False
    if candidate_norm == other_norm:
        return True
    if len(candidate_norm) >= len(other_norm):
        return False
    return bool(re.search(_fragment_match_pattern(candidate_norm), other_norm))


def _candidate_regions(
    full_text: str,
    page_proposals: list[dict[str, Any]],
    consumed_proposals: set[str],
    runs: list[dict[str, Any]] | None = None,
    consumed_proposal_counts: dict[str, int] | None = None,
) -> tuple[str, list[tuple[int, int, dict[str, Any]]], list[tuple[int, int]]]:
    normalized, offsets = _normalize_with_offsets(full_text)
    regions: list[tuple[int, int, dict[str, Any]]] = []
    supported = {"H1", "H2", "P", "L", "LI", "Lbl", "LBody", "Span", "TH", "TD"}
    reserved: set[tuple[str, int]] = set()
    # Resolve inline semantic leaves before their paragraph/container parents.
    # A filled answer can have a P proposal with the same visible text and a
    # child Span proposal for that exact glyph range. If P consumes the text
    # first, the Span is left unmapped even though its coordinates are correct.
    # Process all Span leaves first, then keep top-to-bottom/left-to-right order
    # within each role group. Parent P elements are still created recursively
    # when their child Span is written.
    indexed_proposals: list[tuple[int, dict[str, Any]]] = []
    for proposal_index, source_proposal in enumerate(page_proposals):
        fragments = source_proposal.get("writer_text_fragments")
        if str(source_proposal.get("tag_role") or "") == "Span" and isinstance(fragments, list) and len(fragments) > 1:
            # Keep one semantic Span for a wrapped phrase while matching each
            # native text line against its own precise occurrence and bbox.
            for fragment in fragments:
                if not isinstance(fragment, dict) or not str(fragment.get("text") or "").strip():
                    continue
                fragment_proposal = {
                    **source_proposal,
                    "writer_match_text": str(fragment["text"]),
                    "bbox": fragment.get("bbox") or source_proposal.get("bbox"),
                    "position_occurrence_count": 0,
                }
                fragment_proposal.pop("position_review_required", None)
                fragment_proposal.pop("position_ambiguous_occurrence_ids", None)
                fragment_proposal.pop("position_occurrences", None)
                indexed_proposals.append((proposal_index, fragment_proposal))
        else:
            indexed_proposals.append((proposal_index, source_proposal))
    indexed_proposals.sort(key=lambda pair: (
        0 if str(pair[1].get("tag_role") or "") == "Span" else 1,
        float((pair[1].get("bbox") or [0.0, float("inf"), 0.0, 0.0])[1]),
        float((pair[1].get("bbox") or [0.0, 0.0, 0.0, 0.0])[0]),
        pair[0],
    ))
    for _proposal_index, proposal in indexed_proposals:
        role = str(proposal.get("tag_role") or "")
        proposal_id = str(proposal.get("element_id") or "")
        if (
            role not in supported or not proposal_id or proposal.get("writer_suppressed")
            or (
                proposal_id in consumed_proposals
                and not (
                    role in {"P", "TH", "TD", "Span"}
                    and (
                        (
                            proposal.get("writer_text_object_limit") is not None
                            and int((consumed_proposal_counts or {}).get(proposal_id, 1))
                                < int(proposal.get("writer_text_object_limit") or 1)
                        )
                        or (
                            proposal.get("writer_text_object_limit") is None
                            and proposal.get("writer_allow_multiple_text_objects")
                        )
                    )
                )
            )
        ):
            continue
        # Position analysis can establish that this proposal's bbox contains
        # more physical copies of a token/phrase than its text accounts for.
        # Do not let the writer turn that ambiguity into a first/nearest whole-
        # paragraph match. A list-body P may still claim independently unique
        # text-show fragments when each fragment can be verified against the
        # proposal's exact position geometry below.
        fragment_mapping_allowed = bool(
            role == "P"
            and proposal.get("activity_role") in {
                "list_body_paragraph", "table_cell_paragraph",
                "unscramble_match_instruction", "unscramble_match_word_paragraph",
            }
            and runs and offsets
        )
        force_fragment_mapping = bool(
            proposal.get("position_review_required")
            and proposal.get("position_ambiguous_occurrence_ids")
            and fragment_mapping_allowed
        )
        if (
            proposal.get("position_review_required")
            and proposal.get("position_ambiguous_occurrence_ids")
            and not fragment_mapping_allowed
        ):
            proposal["_writer_geometry_ambiguous"] = True
            proposal["_writer_geometry_ambiguous_candidates"] = len(
                proposal.get("position_ambiguous_occurrence_ids") or []
            )
            continue
        case_sensitive_mapping = bool(proposal.get("case_sensitive_mapping"))
        search_text, search_offsets = _normalize_with_offsets(
            full_text, case_sensitive=case_sensitive_mapping
        )
        candidate, _ = _normalize_with_offsets(
            str(proposal.get("writer_match_text") or proposal.get("text") or ""),
            case_sensitive=case_sensitive_mapping,
        )
        if not candidate:
            continue
        # Only ordinary visible-text structures need strict occurrence-level
        # disambiguation. Span proposals also carry synthetic ActualText values
        # (for example "Blank" or "Check Box") that do not correspond to a
        # literal visible string in the page content stream; treating those as
        # duplicate visible words incorrectly suppresses unrelated text.
        position_sensitive_roles = {"H1", "H2", "P", "LI", "Lbl", "LBody", "TH", "TD"}
        duplicate_text_proposals = [
            row for row in page_proposals
            if str(row.get("element_id") or "") != proposal_id
            and int(row.get("page_number") or proposal.get("page_number") or 0)
                == int(proposal.get("page_number") or row.get("page_number") or 0)
            and str(row.get("tag_role") or "") in position_sensitive_roles
            and role in position_sensitive_roles
            and _candidate_phrase_is_reused_by_other_proposal(
                str(proposal.get("text") or ""), str(row.get("text") or "")
            )
        ]
        candidate_occurrence_count = len(list(re.finditer(
            _fragment_match_pattern(candidate), search_text
        )))
        # Repeated physical text requires verified coordinates even when there
        # is only one semantic proposal. A broad proposal bbox must not cause
        # the first equal string in extraction order to be selected.
        geometry_required_for_duplicate = (
            bool(duplicate_text_proposals) or candidate_occurrence_count > 1
        )
        parent_id = str(proposal.get("parent_proposal_id") or "")
        short_table_paragraph = role == "P" and "-table-" in parent_id
        if len(candidate) < 3 and role not in {"Span", "Lbl", "TH", "TD"} and not short_table_paragraph:
            continue
        available_matches: list[tuple[tuple[float, float, float] | None, int, int, int, int]] = []
        start_at = 0
        geometry_observed = False
        while True:
            match = search_text.find(candidate, start_at)
            if match < 0:
                break
            raw_start = search_offsets[match][0]
            raw_end = search_offsets[match + len(candidate) - 1][1]
            region_indexes = [
                index for index, (offset_start, offset_end) in enumerate(offsets)
                if offset_end > raw_start and offset_start < raw_end
            ]
            if not region_indexes:
                start_at = match + 1
                continue
            region_start = min(region_indexes)
            region_end = max(region_indexes) + 1
            token = (candidate, raw_start)
            if token in reserved:
                start_at = match + 1
                continue

            shadowed_by_larger_item = False
            current_box = proposal.get("bbox")
            for other_start, other_end, other_proposal in regions:
                if other_start >= region_end or other_end <= region_start:
                    continue
                other_text = _norm(str(other_proposal.get("text") or ""))
                other_box = other_proposal.get("bbox")
                if (
                    len(other_text) > len(candidate.casefold())
                    and candidate.casefold() in other_text
                    and isinstance(current_box, (list, tuple)) and len(current_box) >= 4
                    and isinstance(other_box, (list, tuple)) and len(other_box) >= 4
                    and abs(float(current_box[1]) - float(other_box[1])) > 6.0
                ):
                    shadowed_by_larger_item = True
                    break
            if shadowed_by_larger_item:
                start_at = match + 1
                continue

            occurrence_bbox = _bbox_for_text_range(runs, raw_start, raw_end)
            # Prefer the tight union of the exact native word occurrences over
            # a broader semantic container bbox whenever the position index is
            # available. This keeps equal strings in separate regions distinct.
            # Match against the exact contiguous word window represented by
            # this candidate phrase. A proposal-wide union can span two distant
            # occurrences and make the wrong copy look like a valid match.
            occurrence_windows = _proposal_occurrence_windows(proposal, candidate)
            if occurrence_windows:
                window_matches = [
                    (_geometry_match_score(occurrence_bbox, window), window)
                    for window in occurrence_windows
                ]
                window_resolution = select_unique_best_geometry_match(window_matches)
                if window_resolution["selected"] is not None:
                    geometry_score = _geometry_match_score(
                        occurrence_bbox, window_resolution["selected"]
                    )
                elif window_resolution["ambiguous"]:
                    proposal["_writer_geometry_ambiguous"] = True
                    proposal["_writer_geometry_ambiguous_candidates"] = len(
                        window_resolution["candidates"]
                    )
                    geometry_score = None
                elif not duplicate_text_proposals and candidate_occurrence_count <= 1:
                    # Non-ambiguous multi-line/table proposals sometimes have
                    # trace segmentation that cannot be reduced to one exact
                    # token window. Keep the established broad-region fallback
                    # only when the text itself has one page occurrence.
                    position_box = occurrence_bbox_for_proposal(proposal)
                    geometry_score = _geometry_match_score(
                        occurrence_bbox, position_box if position_box is not None else current_box
                    )
                else:
                    geometry_score = None
            else:
                position_box = occurrence_bbox_for_proposal(proposal)
                geometry_score = _geometry_match_score(
                    occurrence_bbox, position_box if position_box is not None else current_box
                )
            geometry_observed = geometry_observed or occurrence_bbox is not None
            available_matches.append((geometry_score, match, raw_start, region_start, region_end))
            start_at = match + 1

        # When text trace is available, choose the occurrence whose real PDF
        # coordinates correspond to this proposal. This avoids using the first
        # string match for repeated words printed in separate visual regions.
        # Only use the old source-order fallback when no occurrence geometry was
        # recovered at all; if geometry exists but all matches are elsewhere,
        # leave this proposal unmatched rather than assigning the wrong content.
        selected_match = None
        if available_matches and not force_fragment_mapping:
            geometric_matches = [(row[0], row) for row in available_matches if row[0] is not None]
            if geometric_matches:
                resolution = select_unique_best_geometry_match(geometric_matches)
                if resolution["selected"] is not None:
                    selected_match = resolution["selected"]
                    proposal.pop("_writer_geometry_ambiguous", None)
                    proposal.pop("_writer_geometry_ambiguous_candidates", None)
                elif resolution["ambiguous"]:
                    proposal["_writer_geometry_ambiguous"] = True
                    proposal["_writer_geometry_ambiguous_candidates"] = len(
                        resolution["candidates"]
                    )
            elif not geometry_observed and not geometry_required_for_duplicate:
                selected_match = available_matches[0]
            elif not geometry_observed and geometry_required_for_duplicate:
                proposal["_writer_geometry_ambiguous"] = True
                proposal["_writer_geometry_ambiguous_candidates"] = len(available_matches)
        elif geometry_required_for_duplicate:
            proposal["_writer_geometry_ambiguous"] = True
        match = selected_match[1] if selected_match is not None else -1
        if selected_match is not None:
            proposal.pop("_writer_geometry_ambiguous", None)
            _score, match, selected_raw_start, _region_start, _region_end = selected_match
            reserved.add((candidate, selected_raw_start))
        if match < 0:
            # A logical paragraph can be assembled from text-show runs split
            # across BT/ET objects or around an inline answer. The complete P
            # string therefore may not occur in this object at all. For list
            # body/table-cell paragraphs, register an individual run fragment
            # only when it occurs exactly once in the P and its native glyph
            # coordinates match that exact phrase occurrence in the proposal's
            # position index. This permits one P to own its left and right
            # fragments without weakening duplicate-text protections.
            if role == "P" and proposal.get("activity_role") in {
                "list_body_paragraph", "table_cell_paragraph",
                "unscramble_match_instruction", "unscramble_match_word_paragraph",
            } and runs and offsets:
                candidate_run_matches: list[tuple[int, int]] = []
                for run in runs:
                    raw_run_text = str(run.get("text") or "")
                    run_text, _run_map = _normalize_with_offsets(
                        raw_run_text, case_sensitive=case_sensitive_mapping
                    )
                    if len(run_text) < 4:
                        continue
                    run_occurrences = list(re.finditer(
                        _fragment_match_pattern(run_text, case_sensitive=case_sensitive_mapping), candidate
                    ))
                    if len(run_occurrences) != 1:
                        continue
                    raw_start = int(run.get("raw_start", 0))
                    raw_end = int(run.get("raw_end", 0))
                    run_indexes = [
                        index for index, (start, end) in enumerate(offsets)
                        if end > raw_start and start < raw_end
                    ]
                    if not run_indexes:
                        continue
                    region_start = min(run_indexes)
                    region_end = max(run_indexes) + 1
                    if region_end <= region_start:
                        continue

                    # Prefer an exact occurrence window from the proposal's
                    # position-aware token index. A broad paragraph bbox alone
                    # is not enough when identical fragments appear elsewhere.
                    run_bbox = _bbox_for_text_range(runs, raw_start, raw_end)
                    occurrence_windows = _proposal_occurrence_windows(proposal, run_text)
                    if occurrence_windows:
                        geometry_matches = [
                            (_geometry_match_score(run_bbox, window), window)
                            for window in occurrence_windows
                        ]
                        resolution = select_unique_best_geometry_match(geometry_matches)
                        if resolution["selected"] is None:
                            continue
                    elif int(proposal.get("position_occurrence_count") or 0) > 0:
                        proposal_bbox = occurrence_bbox_for_proposal(proposal)
                        if _geometry_match_score(run_bbox, proposal_bbox) is None:
                            continue
                    elif geometry_observed and _geometry_match_score(run_bbox, proposal.get("bbox")) is None:
                        continue

                    candidate_run_matches.append((region_start, region_end))
                # Do not create ambiguous overlapping fragments for the same
                # proposal. A source run can be assigned only once.
                for region_start, region_end in candidate_run_matches:
                    if not any(
                        existing_start == region_start and existing_end == region_end
                        and existing_proposal is proposal
                        for existing_start, existing_end, existing_proposal in regions
                    ):
                        regions.append((region_start, region_end, proposal))
                if candidate_run_matches:
                    proposal.pop("_writer_geometry_ambiguous", None)
                    proposal.pop("_writer_geometry_ambiguous_candidates", None)
                elif force_fragment_mapping:
                    proposal["_writer_geometry_ambiguous"] = True
                    proposal["_writer_geometry_ambiguous_candidates"] = len(
                        proposal.get("position_ambiguous_occurrence_ids") or []
                    )

            # The strict whole-string fallback remains disabled when geometry
            # showed a mismatch or repeated text requires occurrence matching.
            # The fragment path above is independently safe because it uses
            # exact per-run text and coordinate evidence.
            if (
                geometry_required_for_duplicate
                or (geometry_observed and isinstance(proposal.get("bbox"), (list, tuple)))
            ):
                continue
            # Keep the original conservative fallback for ordinary paragraphs.
            if role == "P" and len(normalized) >= 12 and len(normalized.split()) >= 3:
                candidate_match = re.search(
                    r"(?<!\w)" + re.escape(normalized) + r"(?!\w)", candidate
                )
                if candidate_match is not None and offsets:
                    raw_start = offsets[0][0]
                    raw_end = offsets[-1][1]
                    regions.append((0, len(normalized), proposal))
                    proposal["_writer_region_raw"] = [raw_start, raw_end]
                    proposal["_writer_region_norm"] = [0, len(normalized)]
            continue
        raw_start = search_offsets[match][0]
        raw_end = search_offsets[match + len(candidate) - 1][1]
        region_indexes = [
            index for index, (offset_start, offset_end) in enumerate(offsets)
            if offset_end > raw_start and offset_start < raw_end
        ]
        if not region_indexes:
            continue
        region_start = min(region_indexes)
        region_end = max(region_indexes) + 1
        regions.append((region_start, region_end, proposal))
        # Store normalized offsets in the transient copy of the proposal. This
        # metadata is not exported into the user-facing proposal CSV.
        proposal["_writer_region_raw"] = [raw_start, raw_end]
        proposal["_writer_region_norm"] = [region_start, region_end]
    return normalized, regions, offsets


def _span_actual_text(proposal: dict[str, Any], visible_text: str) -> str:
    # A replacement word may already be described inside the paired crossed-
    # text ActualText. Keep its visible paint operation but replace its spoken
    # text with one space to prevent duplicate announcement by assistive tech.
    if proposal.get("suppress_text"):
        return " "
    blank_override = blank_rules.span_actual_text(proposal)
    if blank_override is not None:
        return blank_override
    list_override = list_rules.span_actual_text(proposal)
    if list_override is not None:
        return list_override
    role_hint = str(proposal.get("activity_role") or proposal.get("semantic_category") or "").casefold()
    candidate = str(proposal.get("actual_text") or proposal.get("text") or visible_text)
    # A Match-the-Following answer Span represents the complete lettered
    # option, not merely its terminal punctuation. Preserve the full answer
    # as ActualText even when the visible option ends with an exclamation mark.
    # This role-specific priority leaves standalone exclamation annotations
    # and every other Span category on the existing path below.
    if role_hint == "match_following_answer":
        return candidate.strip() or visible_text.strip() or "Matched answer"
    if "blank" in role_hint or re.search(r"_{2,}|\.{3,}|…{2,}", candidate):
        return "Blank"
    if "arrow" in role_hint:
        return candidate.strip() if candidate.strip().casefold().startswith("arrow") else "Arrow"
    if "checkbox" in role_hint:
        return candidate.strip() or "Checkbox, state unclear"
    if "exclamation" in role_hint or "!" in candidate:
        return "Exclamation Mark"
    if "checkbox" in role_hint or re.search(r"[□☐☑✓✔✗✘]", candidate):
        return "Check Box"
    return candidate.strip() or "Special inline content"


def _ascii_tj_array_text(operands: list[Any]) -> tuple[list[tuple[str, Any, int]], str] | None:
    """Decode an ASCII TJ array while preserving each original item and text offset."""
    if len(operands) != 1 or not isinstance(operands[0], ArrayObject):
        return None
    entries: list[tuple[str, Any, int]] = []
    pieces: list[str] = []
    offset = 0
    for item in operands[0]:
        if isinstance(item, (int, float)):
            entries.append(("number", item, offset))
            continue
        raw = getattr(item, "original_bytes", None)
        if not isinstance(raw, bytes) and isinstance(item, ByteStringObject):
            raw = bytes(item)
        if not isinstance(raw, bytes) and isinstance(item, TextStringObject):
            try:
                raw = str(item).encode("ascii")
            except UnicodeEncodeError:
                return None
        if not isinstance(raw, bytes):
            return None
        try:
            text = raw.decode("ascii")
        except UnicodeDecodeError:
            return None
        entries.append(("text", raw, offset))
        pieces.append(text)
        offset += len(text)
    return entries, "".join(pieces)


def _slice_ascii_tj_array(
    entries: list[tuple[str, Any, int]],
    segment_ranges: list[tuple[int, int]],
) -> list[ArrayObject]:
    """Split a TJ array by visible-character ranges, retaining every kerning number.

    Numeric TJ adjustments are kept with the preceding character segment (or
    the first segment when they precede all glyphs), so the original text
    advance is unchanged when marked-content boundaries are inserted.
    """
    result = [ArrayObject() for _ in segment_ranges]
    for kind, value, offset in entries:
        if kind == "number":
            owner = 0
            if offset > 0:
                for index, (start, end) in enumerate(segment_ranges):
                    if start < offset <= end:
                        owner = index
                        break
            else:
                for index, (start, end) in enumerate(segment_ranges):
                    if start <= 0 < end:
                        owner = index
                        break
            result[owner].append(value)
            continue
        raw: bytes = value
        item_start = offset
        item_end = offset + len(raw)
        for index, (start, end) in enumerate(segment_ranges):
            left = max(item_start, start)
            right = min(item_end, end)
            if right > left:
                result[index].append(ByteStringObject(raw[left - item_start:right - item_start]))
    return result


def _actual_text_child_split_ops(
    writer: PdfWriter,
    page_ref: Any,
    page_state: dict[str, Any],
    run: dict[str, Any],
    parent_proposal: dict[str, Any] | None,
    parent_ref: Any,
    parent_role: str,
    page_proposals: list[dict[str, Any]],
    *,
    page: Any,
    page_ops: list[tuple[Any, bytes]],
    page_number: int,
    absolute_index: int,
    ensure_element: Any,
) -> tuple[list[tuple[Any, bytes]], int, list[str]]:
    """Split a simple ASCII Tj run around geometry-matched ActualText children.

    The source operation is re-emitted as adjacent Tj fragments in the same
    text state. This is deliberately limited to verified simple-font ASCII
    runs; encoded Tj/TJ operations are left untouched and reported for review
    rather than being decoded/re-encoded speculatively.
    """
    if not parent_proposal or run.get("op") not in {b"Tj", b"TJ"}:
        return [], 0, []
    operands = run.get("operands") or []
    if run.get("op") == b"Tj":
        raw_text = _get_ascii_string(operands)
        tj_entries = None
    else:
        parsed_tj = _ascii_tj_array_text(operands)
        if parsed_tj is None:
            return [], 0, []
        tj_entries, raw_text = parsed_tj
    run_text = str(run.get("text") or "").strip("\r\n")
    if raw_text is None or raw_text != run_text or not _font_allows_ascii_split(page, page_ops, absolute_index):
        return [], 0, []
    normalized_run, _run_offsets = _normalize_with_offsets(raw_text)
    char_boxes = run.get("_writer_normalized_char_bboxes") or []
    if not normalized_run or len(char_boxes) != len(normalized_run):
        return [], 0, []

    parent_id = str(parent_proposal.get("element_id") or "")
    parent_structure_id = str(parent_proposal.get("structure_element_id") or parent_id)
    run_bbox = [
        min(float(box[0]) for box in char_boxes),
        min(float(box[1]) for box in char_boxes),
        max(float(box[2]) for box in char_boxes),
        max(float(box[3]) for box in char_boxes),
    ]

    def child_targets_this_text_run(child: dict[str, Any]) -> bool:
        child_text = _norm(str(child.get("text") or ""))
        if child_text and child_text in normalized_run:
            return True

        # A Span can be a semantic child of this P while being painted as a
        # separate, adjacent text-show operation. Such a Span must be tagged
        # independently under the same P, not searched for inside this P's
        # source run. Only keep it in the split candidates when its actual
        # glyph region overlaps the current text run.
        child_box = child.get("position_bbox") or child.get("bbox")
        if isinstance(child_box, (list, tuple)) and len(child_box) >= 4:
            try:
                cx0, cy0, cx1, cy1 = (float(value) for value in child_box[:4])
            except (TypeError, ValueError):
                return False
            if cx1 > cx0 and cy1 > cy0:
                # Tiny coordinate tolerance covers fitz/pypdf extraction drift,
                # but adjacent same-baseline text remains a separate run.
                rx0, ry0, rx1, ry1 = run_bbox
                rx0 -= 1.5
                ry0 -= 1.5
                rx1 += 1.5
                ry1 += 1.5
                ix = max(0.0, min(rx1, cx1) - max(rx0, cx0))
                iy = max(0.0, min(ry1, cy1) - max(ry0, cy0))
                intersection = ix * iy
                child_area = max(0.01, (cx1 - cx0) * (cy1 - cy0))
                if intersection / child_area >= 0.20:
                    return True
                return False

        # Character ranges only apply when authored against this complete
        # parent text-show run, and only when the range itself names the Span.
        char_range = child.get("character_range")
        parent_text = str(parent_proposal.get("text") or "")
        normalized_parent, parent_offsets = _normalize_with_offsets(parent_text)
        if isinstance(char_range, (list, tuple)) and len(char_range) >= 2 and normalized_parent == normalized_run:
            try:
                raw_start, raw_end = int(char_range[0]), int(char_range[1])
            except (TypeError, ValueError):
                return False
            if 0 <= raw_start < raw_end <= len(parent_text):
                selected_text = _norm(parent_text[raw_start:raw_end])
                return bool(child_text and selected_text == child_text)
        return False

    # A child Span belongs in this text-show split only if its physical glyphs
    # are within this run. A same-baseline Span painted immediately after the
    # paragraph is handled by its own run and remains a child of this P.
    child_candidates = [
        row for row in page_proposals
        if str(row.get("tag_role") or "") == "Span"
        and str(row.get("parent_proposal_id") or "") in {parent_id, parent_structure_id}
        and str(row.get("activity_role") or "") != "list_bullet_marker"
        and not row.get("no_marked_content_required")
        and not row.get("raster_only")
        and str(row.get("text") or "").strip()
        and child_targets_this_text_run(row)
    ]
    if not child_candidates:
        return [], 0, []

    matched: list[tuple[int, int, dict[str, Any]]] = []
    warnings: list[str] = []
    for child in child_candidates:
        candidate, _ = _normalize_with_offsets(str(child.get("text") or ""), case_sensitive=False)
        if not candidate:
            continue

        # Highest-confidence path: character_range is authored against the
        # parent's original proposal text. It is especially important when the
        # parent bbox covers a complete sentence and the same word occurs more
        # than once in that sentence. Apply it only when this Tj/TJ run is the
        # complete parent text, so offsets cannot drift across fragments.
        selected_range: tuple[int, int] | None = None
        char_range = child.get("character_range")
        parent_text = str(parent_proposal.get("text") or "")
        normalized_parent, parent_offsets = _normalize_with_offsets(parent_text)
        if (
            isinstance(char_range, (list, tuple)) and len(char_range) >= 2
            and normalized_parent == normalized_run
        ):
            try:
                raw_start, raw_end = int(char_range[0]), int(char_range[1])
            except (TypeError, ValueError):
                raw_start = raw_end = -1
            if 0 <= raw_start < raw_end <= len(parent_text):
                indexes = [
                    index for index, (offset_start, offset_end) in enumerate(parent_offsets)
                    if offset_end > raw_start and offset_start < raw_end
                ]
                if indexes:
                    start, end = min(indexes), max(indexes) + 1
                    if normalized_run[start:end] == candidate:
                        selected_range = (start, end)

        possible: list[tuple[tuple[float, float, float] | None, int, int]] = []
        search_at = 0
        while selected_range is None:
            start = normalized_run.find(candidate, search_at)
            if start < 0:
                break
            end = start + len(candidate)
            boxes = char_boxes[start:end]
            score = None
            if boxes:
                occurrence_bbox = [
                    min(float(box[0]) for box in boxes),
                    min(float(box[1]) for box in boxes),
                    max(float(box[2]) for box in boxes),
                    max(float(box[3]) for box in boxes),
                ]
                score = _geometry_match_score(occurrence_bbox, child.get("bbox"))
                if score is not None and score[0] >= 0.35:
                    possible.append((score, start, end))
            search_at = start + 1

        if selected_range is not None:
            start, end = selected_range
        else:
            possible.sort(
                key=lambda item: (
                    item[0][0] if item[0] is not None else -1.0,
                    item[0][1] if item[0] is not None else -1.0,
                ),
                reverse=True,
            )
            if not possible:
                # A unique literal occurrence is safe only when the proposal
                # has no meaningful geometry that contradicts it. Repeated
                # words require either exact character offsets or a unique
                # geometry match; never choose the first copy by text alone.
                occurrences = [
                    match.start() for match in re.finditer(_fragment_match_pattern(candidate), normalized_run)
                ]
                child_box = child.get("bbox")
                parent_box = parent_proposal.get("bbox")
                broad_same_box = (
                    isinstance(child_box, (list, tuple)) and len(child_box) >= 4
                    and isinstance(parent_box, (list, tuple)) and len(parent_box) >= 4
                    and all(abs(float(child_box[i]) - float(parent_box[i])) <= 1.5 for i in range(4))
                )
                if len(occurrences) == 1 and (not child_box or broad_same_box):
                    start = occurrences[0]
                    end = start + len(candidate)
                else:
                    warnings.append(
                        f"{child.get('element_id')}: no unique coordinate/character-range match was available; Span was not attached to a guessed occurrence."
                    )
                    continue
            else:
                best = possible[0]
                if len(possible) > 1:
                    second = possible[1]
                    if (
                        best[0] is not None and second[0] is not None
                        and best[0][0] - second[0][0] < 0.08
                        and abs(best[0][1] - second[0][1]) < 1.5
                    ):
                        warnings.append(
                            f"{child.get('element_id')}: repeated text within one text-show run was spatially ambiguous."
                        )
                        continue
                _score, start, end = best
        matched.append((start, end, child))

    if not matched:
        return [], 0, warnings
    matched.sort(key=lambda item: (item[0], item[1]))
    for left, right in zip(matched, matched[1:]):
        if right[0] < left[1]:
            return [], 0, warnings + ["Overlapping ActualText detections targeted the same glyph range; all were left for review."]

    output: list[tuple[Any, bytes]] = []
    cursor = 0
    part_index = 0
    segment_ranges: list[tuple[int, int]] = []
    segment_specs: list[tuple[str, dict[str, Any] | None]] = []
    for start, end, child in matched:
        if start > cursor:
            segment_ranges.append((cursor, start))
            segment_specs.append((parent_role, None))
        segment_ranges.append((start, end))
        segment_specs.append(("Span", child))
        cursor = end
    if cursor < len(raw_text):
        segment_ranges.append((cursor, len(raw_text)))
        segment_specs.append((parent_role, None))

    if run.get("op") == b"TJ":
        sliced_arrays = _slice_ascii_tj_array(tj_entries or [], segment_ranges)
        operations = [([array], b"TJ") for array in sliced_arrays]
    else:
        operations = [([TextStringObject(raw_text[start:end])], b"Tj") for start, end in segment_ranges]

    for (role, child), operation in zip(segment_specs, operations):
        if child is None:
            mcid = _add_mcr(
                writer, page_ref, page_state, parent_ref, parent_role,
                source_order=(page_number, absolute_index, 51, part_index),
            )
            output.extend(_marked_ops(parent_role, mcid, operation))
        else:
            span_ref = ensure_element(child)
            actual = _span_actual_text(child, str(child.get("text") or ""))
            _deref(span_ref)[NameObject("/ActualText")] = TextStringObject(actual)
            span_mcid = _add_mcr(
                writer, page_ref, page_state, span_ref, "Span",
                source_order=(page_number, absolute_index, 51, part_index),
            )
            output.extend(_marked_ops("Span", span_mcid, operation))
            child["_writer_actual_text_mapped"] = True
            child["_writer_span_mapped"] = True
        part_index += 1
    return output, len(matched), warnings


def _map_run_to_region(
    run: dict[str, Any],
    regions: list[tuple[int, int, dict[str, Any]]],
    offsets: list[tuple[int, int]],
) -> dict[str, Any] | None:
    raw_start, raw_end = int(run["raw_start"]), int(run["raw_end"])
    # Text-show operators frequently begin with a newline or spacing adjustment
    # left over from the previous visual line (for example, the final standalone
    # list marker in a worksheet text object is extracted as "\n1."). That
    # whitespace is not part of the semantic label and must not reduce its
    # coverage below the direct-match threshold. Normalize the run separately
    # and map only its meaningful character range back into the full text object.
    normalized_run_text, run_offsets = _normalize_with_offsets(str(run.get("text") or ""))
    if not normalized_run_text or not run_offsets:
        return None
    meaningful_raw_start = raw_start + run_offsets[0][0]
    meaningful_raw_end = raw_start + run_offsets[-1][1]
    run_indexes = [
        index for index, (start, end) in enumerate(offsets)
        if end > meaningful_raw_start and start < meaningful_raw_end
    ]
    if not run_indexes:
        return None
    while run_indexes and (offsets[run_indexes[0]][0] < raw_start or run_indexes[0] >= len(offsets)):
        if run_indexes and offsets[run_indexes[0]][1] <= raw_start:
            run_indexes.pop(0)
        else:
            break
    if not run_indexes:
        return None
    start_norm, end_norm = min(run_indexes), max(run_indexes) + 1
    run_length = max(1, end_norm - start_norm)
    priorities = {"Span": 0, "Lbl": 1, "LBody": 2, "LI": 3, "H1": 4, "H2": 5, "P": 6, "TH": 7, "TD": 8}
    # Match rows are (role priority, direct-vs-fallback priority, coverage, proposal).
    # A short LBody phrase can occur elsewhere in the same text-show operation;
    # its word-boundary fallback must never override a stronger direct paragraph
    # region match for the actual run being written.
    matches: list[tuple[int, int, float, dict[str, Any]]] = []
    # Some PDF generators put several visually separate lines into one logical
    # paragraph proposal. Each line is emitted as a separate text-show run, so
    # its overlap with the complete P region can be less than the normal 0.72
    # threshold. Remember exact, word-bounded run fragments inside P proposals;
    # use them only when no stronger direct region match exists.
    contained_paragraph_matches: list[tuple[int, int, dict[str, Any]]] = []
    normalized_run = _norm(str(run.get("text") or ""))
    # The text index can deliberately contain broad/fallback regions when a
    # PDF emits multiple text-show fragments. Use the current run's trace bbox
    # to prevent a short repeated fragment (for example, "Read.") from being
    # attached to a different paragraph that happens to contain the same word.
    run_bbox = _bbox_for_text_range([run], raw_start, raw_end)
    for region_start, region_end, proposal in regions:
        if run_bbox is not None and int(proposal.get("position_occurrence_count") or 0) > 0:
            proposal_position_bbox = occurrence_bbox_for_proposal(proposal)
            if _geometry_match_score(run_bbox, proposal_position_bbox) is None:
                continue
        overlap = max(0, min(end_norm, region_end) - max(start_norm, region_start))
        coverage = overlap / run_length
        role = str(proposal.get("tag_role") or "")
        threshold = 0.45 if role == "Span" else 0.72
        candidate = _norm(str(proposal.get("writer_match_text") or proposal.get("text") or ""))
        if role == "Span" and candidate != normalized_run:
            # A Span may claim a complete text-show run only when its visible
            # text is that complete run. Even a high-overlap substring must not
            # wrap neighboring words accidentally. Leave partial runs with
            # their paragraph/list/table owner; the central child-Span writer
            # splits the exact glyph range using character offsets or geometry.
            continue
        effective_priority = priorities.get(role, 99)
        if role == "P" and proposal.get("activity_role") == "table_cell_paragraph":
            effective_priority = 5
        if coverage >= threshold:
            # Span candidates like "!" may occupy a small part of a text-show
            # run containing only surrounding whitespace; this is safe to map.
            if role == "Span" and candidate and candidate in normalized_run and len(normalized_run) <= len(candidate) + 2:
                coverage = 1.0
            matches.append((-effective_priority, 1, coverage, proposal))
        elif role == "P" and normalized_run and len(normalized_run) >= 8:
            run_is_inside_paragraph = (
                start_norm >= region_start and end_norm <= region_end
                and re.search(_fragment_match_pattern(normalized_run), candidate) is not None
            )
            if run_is_inside_paragraph:
                contained_paragraph_matches.append((region_end - region_start, -effective_priority, proposal))
        elif role == "P" and proposal.get("activity_role") in {
            "list_body_paragraph", "unscramble_match_instruction", "unscramble_match_word_paragraph"
        } and list_rules.run_contains_list_body_text(
            normalized_run, candidate
        ):
            # A separate bullet glyph can share its text-show operation with a
            # very short body such as "for" or "or". Match that exact phrase
            # using word boundaries rather than losing the LBody/P mapping.
            matches.append((-effective_priority, 0, 1.0, proposal))
    if matches:
        matches.sort(key=lambda row: (row[0], row[1], row[2]), reverse=True)
        return matches[0][3]
    if contained_paragraph_matches:
        # Prefer the most specific paragraph region when repeated words occur
        # in more than one proposal. This fallback only handles a complete
        # text-show run contained within a P region; it never joins adjacent
        # proposals or creates a new paragraph.
        contained_paragraph_matches.sort(key=lambda row: (row[0], row[1]))
        return contained_paragraph_matches[0][2]
    return None



_PATH_BUILD_OPS = {b"m", b"l", b"c", b"v", b"y", b"h", b"re"}
_PATH_PAINT_OPS = {b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*"}


def _apply_affine(matrix: tuple[float, float, float, float, float, float], point: tuple[float, float]) -> tuple[float, float]:
    a, b, c, d, e, f = matrix
    x, y = point
    return (a * x + c * y + e, b * x + d * y + f)


def _compose_affine(outer: tuple[float, float, float, float, float, float], inner: tuple[float, float, float, float, float, float]) -> tuple[float, float, float, float, float, float]:
    """Return outer(inner(point)) for PDF six-value affine matrices."""
    a1, b1, c1, d1, e1, f1 = outer
    a2, b2, c2, d2, e2, f2 = inner
    return (
        a1 * a2 + c1 * b2,
        b1 * a2 + d1 * b2,
        a1 * c2 + c1 * d2,
        b1 * c2 + d1 * d2,
        a1 * e2 + c1 * f2 + e1,
        b1 * e2 + d1 * f2 + f1,
    )


def _extract_path_operation_groups(ops: list[tuple[Any, bytes]], visual_page: Any) -> list[dict[str, Any]]:
    """Map direct page-content path-painting groups to PyMuPDF page coordinates.

    Only direct page content streams are considered. Form XObject internals are
    intentionally not rewritten by this feature. The group bbox must later
    match an OpenCV candidate before it is wrapped in marked content.
    """
    base = tuple(float(v) for v in visual_page.transformation_matrix)
    identity = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    ctm = identity
    stack: list[tuple[float, float, float, float, float, float]] = []
    path_start: int | None = None
    path_points: list[tuple[float, float]] = []
    current_point: tuple[float, float] | None = None
    subpath_start: tuple[float, float] | None = None
    groups: list[dict[str, Any]] = []

    def transformed(x: float, y: float) -> tuple[float, float]:
        user = _apply_affine(ctm, (x, y))
        return _apply_affine(base, user)

    def add_xy(x: Any, y: Any) -> tuple[float, float]:
        point = transformed(float(x), float(y))
        path_points.append(point)
        return point

    for index, (operands, operator) in enumerate(ops):
        if operator == b"q":
            stack.append(ctm)
            continue
        if operator == b"Q":
            if stack:
                ctm = stack.pop()
            continue
        if operator == b"cm" and len(operands) >= 6:
            try:
                matrix = tuple(float(v) for v in operands[:6])
                ctm = _compose_affine(matrix, ctm)
            except (TypeError, ValueError):
                # An invalid transform makes the active path unsafe to map.
                path_start = None
                path_points = []
                current_point = subpath_start = None
            continue

        if operator in _PATH_BUILD_OPS:
            if path_start is None:
                path_start = index
                path_points = []
                current_point = subpath_start = None
            try:
                if operator in {b"m", b"l"} and len(operands) >= 2:
                    current_point = add_xy(operands[0], operands[1])
                    if operator == b"m":
                        subpath_start = current_point
                elif operator == b"c" and len(operands) >= 6:
                    add_xy(operands[0], operands[1])
                    add_xy(operands[2], operands[3])
                    current_point = add_xy(operands[4], operands[5])
                elif operator == b"v" and len(operands) >= 4:
                    add_xy(operands[0], operands[1])
                    current_point = add_xy(operands[2], operands[3])
                elif operator == b"y" and len(operands) >= 4:
                    add_xy(operands[0], operands[1])
                    current_point = add_xy(operands[2], operands[3])
                elif operator == b"re" and len(operands) >= 4:
                    x, y, width, height = (float(v) for v in operands[:4])
                    corners = [(x, y), (x + width, y), (x + width, y + height), (x, y + height)]
                    path_points.extend(transformed(px, py) for px, py in corners)
                    current_point = corners[0]
                    subpath_start = corners[0]
                elif operator == b"h":
                    if subpath_start is not None:
                        current_point = subpath_start
            except (TypeError, ValueError, IndexError):
                path_start = None
                path_points = []
                current_point = subpath_start = None
            continue

        if operator in _PATH_PAINT_OPS and path_start is not None and path_points:
            xs = [point[0] for point in path_points]
            ys = [point[1] for point in path_points]
            # Expand zero-width/zero-height stroked paths by a small amount so
            # they can be robustly matched to OpenCV's raster bbox.
            pad = 1.0
            bbox = [min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad]
            groups.append({
                "start": path_start,
                "end": index,
                "bbox": bbox,
                "paint_operator": operator.decode("latin-1"),
            })
            path_start = None
            path_points = []
            current_point = subpath_start = None
        elif operator == b"n":
            # Clipping-only paths are not visible semantic content.
            path_start = None
            path_points = []
            current_point = subpath_start = None

    return groups


def _image_only_form_xobject_names(pypdf_page: Any, reader: PdfReader) -> set[str]:
    """Return page Form names whose complete painting content is one image.

    This is intentionally strict. It supports one image inside a Form (including
    a chain of nested image-only Forms) with graphics-state transforms, while
    rejecting Forms that also paint text, lines, or other vector content.
    """
    try:
        page_resources = _deref(pypdf_page.get("/Resources"))
        page_xobjects = _deref(page_resources.get("/XObject")) if page_resources else None
    except Exception:
        return set()
    if not page_xobjects:
        return set()

    allowed_ops = {
        b"q", b"Q", b"cm", b"gs", b"w", b"J", b"j", b"M", b"d",
        b"ri", b"i", b"cs", b"CS", b"sc", b"SC", b"scn", b"SCN",
        b"g", b"G", b"rg", b"RG", b"k", b"K",
    }

    def inspect_form(form_obj: Any, inherited_resources: Any, visited: set[int]) -> tuple[bool, int]:
        identity = getattr(form_obj, "indirect_reference", None)
        identity_num = getattr(identity, "idnum", None)
        token = int(identity_num) if identity_num is not None else id(form_obj)
        if token in visited:
            return False, 0
        visited = set(visited)
        visited.add(token)
        try:
            own_resources = _deref(form_obj.get("/Resources")) if form_obj.get("/Resources") is not None else inherited_resources
            xobjects = _deref(own_resources.get("/XObject")) if own_resources else None
            operations = ContentStream(form_obj, reader).operations
        except Exception:
            return False, 0
        image_calls = 0
        for operands, operator in operations:
            if operator in allowed_ops:
                continue
            if operator != b"Do" or not operands or not xobjects:
                return False, 0
            resource_name = str(operands[0])
            target = _deref(xobjects.get(resource_name))
            if not hasattr(target, "get"):
                return False, 0
            subtype = str(_deref(target.get("/Subtype") or ""))
            if subtype == "/Image":
                image_calls += 1
            elif subtype == "/Form":
                nested_ok, nested_count = inspect_form(target, own_resources, visited)
                if not nested_ok:
                    return False, 0
                image_calls += nested_count
            else:
                return False, 0
            if image_calls > 1:
                return False, 0
        return image_calls == 1, image_calls

    safe_names: set[str] = set()
    for raw_name, reference in list(page_xobjects.items()):
        name = str(raw_name).lstrip("/")
        target = _deref(reference)
        if not hasattr(target, "get") or str(_deref(target.get("/Subtype") or "")) != "/Form":
            continue
        safe, image_count = inspect_form(target, page_resources, set())
        if safe and image_count == 1:
            safe_names.add(name)
    return safe_names


def _extract_form_xobject_operation_groups(
    ops: list[tuple[Any, bytes]], pypdf_page: Any, visual_page: Any,
) -> list[dict[str, Any]]:
    """Map direct page-level /Do invocations of Form XObjects to page space.

    Several supplied worksheets store response rules as tiny horizontal Form
    XObjects. PyMuPDF reports these as xref=0 image-info records, but the actual
    PDF operation is a page-level ``/FmN Do`` invocation. This helper captures
    that operation index so it can be wrapped in marked content without
    rasterizing or editing the Form itself.
    """
    base = tuple(float(v) for v in visual_page.transformation_matrix)
    identity = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    ctm = identity
    stack: list[tuple[float, float, float, float, float, float]] = []
    try:
        resources = _deref(pypdf_page.get("/Resources"))
        xobjects = _deref(resources.get("/XObject")) if resources else None
    except Exception:
        xobjects = None
    if not xobjects:
        return []

    groups: list[dict[str, Any]] = []
    for index, (operands, operator) in enumerate(ops):
        if operator == b"q":
            stack.append(ctm)
            continue
        if operator == b"Q":
            if stack:
                ctm = stack.pop()
            continue
        if operator == b"cm" and len(operands) >= 6:
            try:
                matrix = tuple(float(v) for v in operands[:6])
                ctm = _compose_affine(matrix, ctm)
            except (TypeError, ValueError):
                ctm = identity
            continue
        if operator != b"Do" or not operands:
            continue
        try:
            name = str(operands[0])
            xobject = _deref(xobjects.get(name))
            if not xobject or str(_deref(xobject.get("/Subtype"))) != "/Form":
                continue
            raw_bbox = _deref(xobject.get("/BBox"))
            if raw_bbox is None or len(raw_bbox) < 4:
                continue
            x0, y0, x1, y1 = (float(v) for v in raw_bbox[:4])
            left, right = sorted((x0, x1))
            bottom, top = sorted((y0, y1))
            form_matrix_obj = _deref(xobject.get("/Matrix"))
            if form_matrix_obj is not None and len(form_matrix_obj) >= 6:
                form_matrix = tuple(float(v) for v in form_matrix_obj[:6])
            else:
                form_matrix = identity
            combined = _compose_affine(base, _compose_affine(ctm, form_matrix))
            corners = [
                _apply_affine(combined, (left, bottom)),
                _apply_affine(combined, (left, top)),
                _apply_affine(combined, (right, bottom)),
                _apply_affine(combined, (right, top)),
            ]
            xs = [point[0] for point in corners]
            ys = [point[1] for point in corners]
            bbox = [min(xs), min(ys), max(xs), max(ys)]
            groups.append({
                "start": index,
                "end": index,
                "bbox": bbox,
                "xobject_name": name,
                "paint_operator": "Do",
            })
        except Exception:
            # A single malformed/unsupported XObject must not block PDF tagging.
            continue
    return groups


def _path_group_matches_candidate(group: dict[str, Any], candidate: dict[str, Any]) -> bool:
    gb = [float(v) for v in group.get("bbox", [])]
    cb = [float(v) for v in candidate.get("bbox", [])]
    if len(gb) != 4 or len(cb) != 4:
        return False

    # Raster thresholding can trim a few antialiased pixels from a stroke.
    # Allow a small tolerance, but require the path group to remain within the
    # candidate's tight visual envelope.
    margin = 6.0
    enclosed = (
        gb[0] >= cb[0] - margin
        and gb[1] >= cb[1] - margin
        and gb[2] <= cb[2] + margin
        and gb[3] <= cb[3] + margin
    )
    if not enclosed:
        return False

    kind = str(candidate.get("visual_kind") or "")
    candidate_width = max(0.1, cb[2] - cb[0])
    candidate_height = max(0.1, cb[3] - cb[1])
    group_width = max(0.1, gb[2] - gb[0])
    group_height = max(0.1, gb[3] - gb[1])

    if kind == "arrow":
        # A vector arrow is often painted as three independent paths: shaft and
        # two head arms. Each small path must be tagged under the same Span.
        # Requiring its center to lie in the candidate's tight bbox avoids
        # claiming unrelated nearby paths.
        center_x = (gb[0] + gb[2]) / 2.0
        center_y = (gb[1] + gb[3]) / 2.0
        return (
            cb[0] - margin <= center_x <= cb[2] + margin
            and cb[1] - margin <= center_y <= cb[3] + margin
            and max(group_width, group_height) >= 2.0
        )

    width_ratio = group_width / candidate_width
    height_ratio = group_height / candidate_height
    if kind == "blank_line":
        return 0.72 <= width_ratio <= 1.35 and 0.4 <= height_ratio <= 4.5
    if kind == "blank_box":
        return 0.72 <= width_ratio <= 1.35 and 0.72 <= height_ratio <= 1.35
    if kind == "tick_cross":
        # Tick/cross candidates may be composed of two separately painted
        # diagonal paths. Match each original member path independently, while
        # requiring its centre and extent to remain inside the detected glyph.
        center_x = (gb[0] + gb[2]) / 2.0
        center_y = (gb[1] + gb[3]) / 2.0
        return (
            cb[0] - 2.5 <= center_x <= cb[2] + 2.5
            and cb[1] - 2.5 <= center_y <= cb[3] + 2.5
            and 0.35 <= width_ratio <= 1.55
            and 0.35 <= height_ratio <= 1.55
            and max(group_width, group_height) >= 2.0
        )
    if kind == "checkbox":
        # Accept either the outer square outline (slightly expanded by stroke
        # padding) or a smaller check/tick path wholly inside that same box.
        center_x = (gb[0] + gb[2]) / 2.0
        center_y = (gb[1] + gb[3]) / 2.0
        center_inside = cb[0] - 1.5 <= center_x <= cb[2] + 1.5 and cb[1] - 1.5 <= center_y <= cb[3] + 1.5
        outer_outline = 0.65 <= width_ratio <= 1.4 and 0.65 <= height_ratio <= 1.4
        inner_mark = (
            center_inside
            and gb[0] >= cb[0] - 1.5 and gb[1] >= cb[1] - 1.5
            and gb[2] <= cb[2] + 1.5 and gb[3] <= cb[3] + 1.5
            and group_width <= candidate_width * 0.88
            and group_height <= candidate_height * 0.88
        )
        return outer_outline or inner_mark
    return 0.72 <= width_ratio <= 1.35 and 0.4 <= height_ratio <= 2.8


def _graphics_inventory(pdf_path: Path) -> dict[str, Any]:
    result = {"image_uses": 0, "drawing_objects": 0, "pages_with_graphics": []}
    with fitz.open(pdf_path) as doc:
        for page_index, page in enumerate(doc):
            image_uses = len(page.get_images(full=True))
            drawing_count = len(page.get_drawings())
            result["image_uses"] += image_uses
            result["drawing_objects"] += drawing_count
            if image_uses or drawing_count:
                result["pages_with_graphics"].append({
                    "page_number": page_index + 1,
                    "image_uses": image_uses,
                    "drawing_objects": drawing_count,
                })
    return result


def _is_filled_response_text(candidate: dict[str, Any]) -> bool:
    """True when a blank-response proposal is actually a detected text answer.

    The underline remains useful detection evidence, but must never be wrapped
    as a vector/Form path in the answer's Span. The visible answer text is
    tagged through the text-show occurrence path instead.
    """
    if str(candidate.get("activity_role") or "") != "blank_response":
        return False
    answer = str(candidate.get("answer_text") or "").strip()
    return bool(answer and answer.casefold() != "blank")


def generate_tagged_pdf(
    source_path: str | Path,
    output_path: str | Path,
    proposals: list[dict[str, Any]],
    *,
    document_language: str = "en-US",
) -> dict[str, Any]:
    """Create a new tagged PDF from an untagged, born-digital PDF.

    This increment writes a real Structure Tree, per-run marked content, MCIDs,
    ParentTree page arrays, basic list hierarchy and selected Span ActualText.
    It deliberately refuses to retag already-tagged PDFs and reports unsupported
    visual/table cases instead of claiming complete accessibility.
    """
    source_path = Path(source_path)
    output_path = Path(output_path)
    if source_path.resolve() == output_path.resolve():
        raise ValueError("Source and output paths must be different.")

    reader = PdfReader(str(source_path), strict=False)
    if reader.is_encrypted:
        raise PermissionError("Encrypted PDFs are not supported in this tagging stage.")
    if not reader.pages:
        raise ValueError("PDF contains no pages.")
    catalog_in = _deref(reader.trailer.get("/Root"))
    if catalog_in and catalog_in.get("/StructTreeRoot") is not None:
        raise ValueError("Input PDF already has a structure tree. Retagging is disabled to protect existing tags.")
    form_warnings: list[str] = []
    if catalog_in and catalog_in.get("/AcroForm"):
        try:
            existing_fields = reader.get_fields() or {}
        except Exception as exc:
            raise ValueError(
                f"Interactive PDF form fields could not be safely inspected ({type(exc).__name__}); no output was generated."
            ) from exc
        unsupported_fields: list[str] = []
        empty_signature_fields: list[str] = []
        for field_name, field_value in existing_fields.items():
            field_obj = _deref(field_value)
            field_type = str(_deref(field_obj.get("/FT") or "")) if hasattr(field_obj, "get") else ""
            signature_value = _deref(field_obj.get("/V")) if hasattr(field_obj, "get") else None
            is_empty_value = signature_value is None or str(signature_value) in {"NullObject", "null", "None"}
            if field_type == "/Sig" and is_empty_value:
                empty_signature_fields.append(str(field_name))
            else:
                unsupported_fields.append(str(field_name))
        if unsupported_fields:
            raise ValueError(
                "Interactive form field(s) require a dedicated form-tagging pass; "
                f"this writer will not modify them: {', '.join(unsupported_fields[:10])}."
            )
        if empty_signature_fields:
            form_warnings.append(
                "Empty signature field placeholder(s) were preserved unchanged: "
                + ", ".join(empty_signature_fields[:10])
                + ". The PDF's text structure was tagged, but the signature widget itself is not yet represented as an accessible form control."
            )

    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    writer.pdf_header = reader.pdf_header or "%PDF-1.7"
    page_count = len(writer.pages)

    document_rule = DEFAULT_RULE_REGISTRY.get_module("document")
    section_rule = DEFAULT_RULE_REGISTRY.get_module("section")
    root_ref, document_ref = document_rule.create_document_root(
        writer, _add_object, _new_struct_elem, _deref
    )
    sect_ref = section_rule.create_section(
        writer, document_ref, _new_struct_elem, _deref
    )

    parent_nums: list[tuple[int, Any]] = []
    page_parent_arrays: list[tuple[int, ArrayObject]] = []
    section_children: list[Any] = []
    page_results: list[dict[str, Any]] = []
    next_parent_tree_key = [page_count]
    # A single logical paragraph may span pages. Keep its StructElem shared
    # across the per-page processing loop so each page's MCID can point to the
    # same P node rather than emitting duplicate paragraph elements.
    shared_struct_elements: dict[str, Any] = {}
    source_order_by_mcr: dict[tuple[int, int], tuple[int, ...]] = {}
    total_text_objects = 0
    total_tagged_text_runs = 0
    total_inline_spans = 0
    total_actual_text_spans = 0
    total_unsplit_span_candidates = 0
    total_image_figures = 0
    total_vector_diagram_figures = 0
    total_image_links = 0
    total_visual_spans = 0
    total_visual_path_mcids = 0
    total_visual_candidates_unmapped = 0
    total_blank_spans_without_marked_content = 0
    total_checkbox_spans_generated = 0
    total_checkbox_candidates_unmapped = 0
    total_footer_text_artifacts = 0
    total_footer_form_artifact_operations = 0
    total_footer_forms_updated = 0
    total_run_mapping_fallbacks = 0
    all_warnings: list[str] = list(form_warnings)

    visual_document = fitz.open(source_path)
    try:
        for page_index, page in enumerate(writer.pages):
            page_number = page_index + 1
            page_ref = page.indirect_reference
            visual_page = visual_document[page_index]
            text_trace_state = _build_text_trace_state(visual_page)
            objects, content = _find_text_objects(page, writer)
            ops = content.operations
            text_trace_seqnos = _build_text_show_seqno_map(
                ops, page, reader, visual_page
            )
            page_state: dict[str, Any] = {
                "next_mcid": 0,
                "parent_array": ArrayObject(),
                "tag_counts": Counter(),
            }
            page_proposals = [row for row in proposals if int(row.get("page_number", 0)) == page_number]
            inline_span_owner_reassignments = reassign_inline_span_owners(page_proposals)
            used_proposals: set[str] = set()
            used_proposal_counts: dict[str, int] = {}
            handled_list_marker_ids: set[str] = set()
            tagged_list_body_paragraph_ids: set[str] = set()
            temp_writer = PdfWriter()
            temp_page = temp_writer.add_page(page)
            output_ops: list[tuple[Any, bytes]] = []
            cursor = 0
            page_direct_children: list[Any] = []
            page_direct_child_sort_keys: dict[int, tuple[float, float, int]] = {}
            list_nodes: dict[str, Any] = {}
            created_elements: dict[str, Any] = {}
            proposal_map = {str(row.get("element_id")): row for row in page_proposals if row.get("element_id")}
            # The layout analyzer uses the LI base identifier (without the trailing
            # "-li") as the parent_proposal_id for Lbl and LBody children. Keep an
            # alias so those child relationships resolve to the actual LI element.
            for row in page_proposals:
                if row.get("tag_role") == "LI" and row.get("element_id"):
                    li_id = str(row["element_id"])
                    proposal_map.setdefault(li_id.removesuffix("-li"), row)
            page_warnings: list[str] = []
            tagged_runs = 0
            inline_span_count = 0
            actual_text_span_count = 0
            unsplit_span_count = 0
            mapping_fallbacks = 0
            visual_spans_generated = 0
            visual_path_mcids = 0
            visual_candidates_unmapped = 0
            blank_spans_without_marked_content = 0
            checkbox_spans_generated = 0
            checkbox_candidates_unmapped = 0
            footer_text_artifacts_generated = 0

            def register_direct_child(element: Any, proposal: dict[str, Any] | None = None) -> None:
                """Track a top-level structure node's visual position for reading-order sorting.

                PDF content-stream order is not guaranteed to match visual reading order.
                Use detected geometry for the page-level sequence and retain creation order
                only as a deterministic tie-breaker. Multi-column/complex layouts still
                require human review.
                """
                if any(existing is element for existing in page_direct_children):
                    return
                page_direct_children.append(element)
                sequence = len(page_direct_children)
                bbox = proposal.get("bbox") if proposal else None
                if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
                    try:
                        top = float(bbox[1])
                        left = float(bbox[0])
                    except (TypeError, ValueError):
                        top, left = float("inf"), float("inf")
                else:
                    top, left = float("inf"), float("inf")
                page_direct_child_sort_keys[id(element)] = (top, left, sequence)

            def ensure_element(proposal: dict[str, Any] | None, *, fallback_id: str | None = None, fallback_role: str = "P", parent_ref: Any | None = None) -> Any:
                if proposal is None:
                    key = fallback_id or f"default-{fallback_role}-p{page_number}"
                    if key in created_elements:
                        return created_elements[key]
                    element = _new_struct_elem(writer, fallback_role, parent_ref or sect_ref)
                    created_elements[key] = element
                    if parent_ref is None:
                        register_direct_child(element, None)
                    else:
                        _deref(parent_ref)[NameObject("/K")].append(element)
                    return element

                proposal_id = str(proposal.get("element_id") or fallback_id or f"anonymous-{id(proposal)}")
                role = str(proposal.get("tag_role") or fallback_role)
                structure_id = str(proposal.get("structure_element_id") or proposal_id) if role == "P" else proposal_id
                if proposal_id in created_elements:
                    return created_elements[proposal_id]
                if structure_id in created_elements:
                    created_elements[proposal_id] = created_elements[structure_id]
                    return created_elements[structure_id]
                if proposal.get("shared_across_pages") and proposal_id in shared_struct_elements:
                    created_elements[proposal_id] = shared_struct_elements[proposal_id]
                    if role == "L":
                        list_nodes[proposal_id] = shared_struct_elements[proposal_id]
                    return shared_struct_elements[proposal_id]
                parent_id = str(proposal.get("parent_proposal_id") or "")
                parent_proposal = proposal_map.get(parent_id) if parent_id else None

                if role == "Table":
                    semantic_parent = parent_ref
                    if semantic_parent is None and parent_proposal is not None and str(parent_proposal.get("tag_role")) in {"LBody", "TH", "TD"}:
                        semantic_parent = ensure_element(parent_proposal)
                    semantic_parent = semantic_parent or sect_ref
                    element = _new_struct_elem(writer, "Table", semantic_parent)
                    created_elements[proposal_id] = element
                    if proposal.get("shared_across_pages"):
                        shared_struct_elements[proposal_id] = element
                    if semantic_parent is sect_ref and parent_ref is None:
                        register_direct_child(element, proposal)
                    else:
                        _deref(semantic_parent)[NameObject("/K")].append(element)
                    return element

                if role == "TR":
                    if parent_proposal is not None:
                        table_ref = ensure_element(parent_proposal)
                    else:
                        table_ref = ensure_element(None, fallback_id=parent_id or f"p{page_number}-fallback-table", fallback_role="Table")
                    element = _new_struct_elem(writer, "TR", table_ref)
                    created_elements[proposal_id] = element
                    if proposal.get("shared_across_pages"):
                        shared_struct_elements[proposal_id] = element
                    _deref(table_ref)[NameObject("/K")].append(element)
                    return element

                if role in {"TH", "TD"}:
                    if parent_proposal is not None:
                        row_ref = ensure_element(parent_proposal)
                    else:
                        fallback_tr = ensure_element(None, fallback_id=parent_id or f"p{page_number}-fallback-tr", fallback_role="TR")
                        row_ref = fallback_tr
                    scope = str(proposal.get("scope") or "")
                    element = _new_struct_elem(writer, role, row_ref, table_scope=scope or None)
                    created_elements[proposal_id] = element
                    if proposal.get("shared_across_pages"):
                        shared_struct_elements[proposal_id] = element
                    _deref(row_ref)[NameObject("/K")].append(element)
                    return element

                if list_rules.is_list_structure_role(role):
                    return list_rules.ensure_list_structure_element(proposal, {
                        "proposal_map": proposal_map,
                        "created_elements": created_elements,
                        "shared_struct_elements": shared_struct_elements,
                        "list_nodes": list_nodes,
                        "ensure_element": ensure_element,
                        "new_struct_elem": lambda list_role, list_parent: _new_struct_elem(writer, list_role, list_parent),
                        "deref": _deref,
                        "NameObject": NameObject,
                        "sect_ref": sect_ref,
                        "register_direct_child": register_direct_child,
                        "parent_ref": parent_ref,
                        "page_number": page_number,
                    })

                if role == "Span":
                    if parent_proposal is not None:
                        parent_ref_local = ensure_element(parent_proposal)
                    else:
                        parent_ref_local = ensure_element(None, fallback_id=f"{proposal_id}-visual-parent", fallback_role="P")
                        bbox = proposal.get("bbox")
                        if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
                            top, left = float(bbox[1]), float(bbox[0])
                            sequence = len(page_direct_children)
                            page_direct_child_sort_keys[id(parent_ref_local)] = (top, left, sequence)
                    actual = _span_actual_text(proposal, str(proposal.get("text") or ""))
                    element = _new_struct_elem(writer, "Span", parent_ref_local, actual_text=actual)
                    created_elements[proposal_id] = element
                    _deref(parent_ref_local)[NameObject("/K")].append(element)
                    return element

                # Paragraphs and headings can be nested inside a table cell when their
                # geometry is contained by that cell. Otherwise they remain under Sect.
                if parent_proposal is not None and str(parent_proposal.get("tag_role")) in {"LBody", "TH", "TD", "Table"}:
                    semantic_parent = ensure_element(parent_proposal)
                else:
                    semantic_parent = parent_ref or sect_ref
                element = _new_struct_elem(writer, role, semantic_parent)
                if role == "P" and proposal.get("activity_role") == "table_cell_paragraph":
                    # Cell content can be split across several native text-show
                    # operators/lines. The P's ActualText preserves the intended
                    # cell spacing and complete text for assistive technology.
                    cell_actual_text = re.sub(r"\s+", " ", str(proposal.get("text") or "")).strip()
                    if cell_actual_text and not _has_inline_child_proposal(proposal, page_proposals):
                        _deref(element)[NameObject("/ActualText")] = TextStringObject(cell_actual_text)
                created_elements[proposal_id] = element
                if role == "P" and structure_id != proposal_id:
                    created_elements[structure_id] = element
                if proposal.get("shared_across_pages"):
                    shared_struct_elements[proposal_id] = element
                _deref(semantic_parent)[NameObject("/K")].append(element)
                if semantic_parent is sect_ref and parent_ref is None:
                    register_direct_child(element, proposal)
                return element

            def ensure_list_body(li_proposal: dict[str, Any]) -> Any:
                return list_rules.ensure_list_body(li_proposal, {
                    "ensure_element": ensure_element,
                    "created_elements": created_elements,
                    "new_struct_elem": lambda list_role, list_parent: _new_struct_elem(writer, list_role, list_parent),
                    "deref": _deref,
                    "NameObject": NameObject,
                    "page_proposals": page_proposals,
                })

            # Create all structural list containers before text MCIDs are written.
            # This guarantees that each LI has its Lbl and LBody in the correct
            # child order even when one of them has no independently mapped text.
            for list_structure_proposal in page_proposals:
                if list_rules.is_list_structure_role(str(list_structure_proposal.get("tag_role") or "")):
                    ensure_element(list_structure_proposal)

            # Create table skeletons in proposal (visual) order before writing
            # text MCIDs. Otherwise the first text-show operation encountered
            # in the PDF content stream can cause data rows/cells to be appended
            # before visually earlier header rows. LBody child order is sorted
            # later using source positions, so its instruction P remains before
            # the nested Table even though the Table skeleton is created now.
            for table_role in ("Table", "TR", "TH", "TD"):
                for table_proposal in page_proposals:
                    if str(table_proposal.get("tag_role") or "") == table_role:
                        ensure_element(table_proposal)

            # A truly empty response cell has no source text-show operation or
            # isolated line path to wrap. Still create its semantic Span under
            # the owning TD/TH and preserve its /ActualText; do not fabricate an
            # MCID, paint a line, or create a P solely for the blank.
            no_marked_content_blank_candidates = [
                row for row in page_proposals
                if row.get("tag_role") == "Span"
                and row.get("activity_role") == "blank_response"
                and row.get("no_marked_content_required")
            ]
            for candidate in no_marked_content_blank_candidates:
                blank_ref = ensure_element(candidate)
                blank_actual = _span_actual_text(candidate, str(candidate.get("text") or ""))
                if blank_actual:
                    _deref(blank_ref)[NameObject("/ActualText")] = TextStringObject(blank_actual)
                candidate["_writer_span_intentionally_unmarked"] = True
                blank_spans_without_marked_content += 1

            # Map OpenCV marks, direct vector response rules and Form-XObject
            # response lines to their original page-content operations. Each
            # blank Span may own several MCRs (one per writing line) while
            # retaining one semantic Span StructElem. Empty-cell Spans are
            # excluded because they have no source operation to wrap.
            visual_candidates = [
                row for row in page_proposals
                if row.get("tag_role") == "Span"
                and row.get("detection_source") in {"opencv_raster_fallback", "actual_text_tick_cross_vector"}
                and not row.get("no_marked_content_required")
                # Filled answers are tagged from their native text run. Their
                # associated response underline is evidence only, never a path
                # that should receive a second Span MCID.
                and not _is_filled_response_text(row)
            ]
            native_blank_candidates = [
                row for row in page_proposals
                if row.get("tag_role") == "Span" and row.get("activity_role") == "blank_response"
                and row.get("detection_source") in {"form_blank_region", "vector_blank_region", "mixed_blank_region"}
                and not row.get("no_marked_content_required")
                # Only genuinely empty response rules are path-tagged. If text
                # was found on the rule, the semantic Span belongs to the text
                # occurrence, not to the underline path.
                and not _is_filled_response_text(row)
            ]
            native_checkbox_candidates = [
                row for row in page_proposals
                if row.get("tag_role") == "Span"
                and row.get("activity_role") == "checkbox_control"
                and row.get("detection_source") == "native_checkbox_region"
            ]
            has_path_candidates = bool(visual_candidates) or bool(native_checkbox_candidates) or any(
                source in {"vector_blank_region", "mixed_blank_region"}
                for candidate in native_blank_candidates
                for source in (candidate.get("member_sources") or [candidate.get("detection_source")])
            )
            has_form_candidates = any(
                source == "form_blank_region"
                for candidate in native_blank_candidates
                for source in (candidate.get("member_sources") or [candidate.get("detection_source")])
            )
            path_groups = _extract_path_operation_groups(ops, visual_page) if has_path_candidates else []
            form_groups = _extract_form_xobject_operation_groups(ops, page, visual_page) if has_form_candidates else []
            text_ranges = [(int(item["start"]), int(item["end"])) for item in objects]
            path_starts: dict[int, list[int]] = {}
            path_ends: dict[int, list[int]] = {}
            claimed_path_groups: set[int] = set()
            claimed_form_groups: set[int] = set()

            def map_visual_candidate(candidate: dict[str, Any], *, native_blank: bool) -> None:
                nonlocal visual_candidates_unmapped, visual_spans_generated, visual_path_mcids
                nonlocal checkbox_spans_generated, checkbox_candidates_unmapped
                if candidate.get("raster_only"):
                    visual_candidates_unmapped += 1
                    if candidate.get("activity_role") == "checkbox_control":
                        checkbox_candidates_unmapped += 1
                    visual_kind = str(candidate.get("visual_kind") or "visual")
                    article = "an" if visual_kind[:1].lower() in {"a", "e", "i", "o", "u"} else "a"
                    page_warnings.append(
                        f"Page {page_number}: OpenCV detected {article} {visual_kind} mark inside a full-page scanned image. "
                        "The source page is encoded as one image object, so this mark has no independent PDF path to wrap in a separate Span. "
                        "The scan remains represented by its Figure tag; a separate mark tag requires OCR/region segmentation and is not fabricated."
                    )
                    return
                if float(candidate.get("confidence") or 0) < 0.68:
                    visual_candidates_unmapped += 1
                    if candidate.get("activity_role") == "checkbox_control":
                        checkbox_candidates_unmapped += 1
                    page_warnings.append(
                        f"Page {page_number}: a low-confidence visual candidate was not tagged automatically."
                    )
                    return

                members = candidate.get("member_bboxes") or [candidate.get("bbox")]
                sources = candidate.get("member_sources") or [candidate.get("detection_source")]
                matched_for_candidate: list[tuple[str, int, dict[str, Any]]] = []
                for member_index, member_box in enumerate(members):
                    if not isinstance(member_box, (list, tuple)) or len(member_box) < 4:
                        continue
                    source = sources[member_index] if member_index < len(sources) else candidate.get("detection_source")
                    member_candidate = dict(candidate)
                    member_candidate["bbox"] = list(member_box)
                    if native_blank:
                        member_candidate["visual_kind"] = "blank_line"
                    use_forms = source == "form_blank_region"
                    groups = form_groups if use_forms else path_groups
                    claimed = claimed_form_groups if use_forms else claimed_path_groups
                    candidate_group_matches: list[tuple[str, int, dict[str, Any]]] = []
                    for group_index, group in enumerate(groups):
                        if group_index in claimed:
                            continue
                        if not _path_group_matches_candidate(group, member_candidate):
                            continue
                        # Direct page paths inside BT/ET text objects are not
                        # isolated safely. Form /Do invocations are page ops and
                        # remain safe to wrap at their call site.
                        if not use_forms and any(
                            not (int(group["end"]) < t_start or int(group["start"]) > t_end)
                            for t_start, t_end in text_ranges
                        ):
                            continue
                        candidate_group_matches.append(("form" if use_forms else "path", group_index, group))
                        # A checkbox is a single semantic control. Collect its
                        # outer outline and any small internal tick/check paths
                        # under the same Span rather than creating a second tag.
                        if candidate.get("visual_kind") != "checkbox":
                            break
                    if candidate_group_matches:
                        for match in candidate_group_matches:
                            claimed.add(match[1])
                            matched_for_candidate.append(match)

                if not matched_for_candidate:
                    visual_candidates_unmapped += 1
                    if candidate.get("activity_role") == "checkbox_control":
                        checkbox_candidates_unmapped += 1
                    page_warnings.append(
                        f"Page {page_number}: detected a {candidate.get('visual_kind', 'blank response')} region, "
                        "but no isolated original PDF path/Form invocation matched it; no Span was fabricated."
                    )
                    return

                span_ref = ensure_element(candidate)
                actual_text = _span_actual_text(candidate, str(candidate.get("text") or ""))
                _deref(span_ref)[NameObject("/ActualText")] = TextStringObject(actual_text)
                for member_order, (_kind, _group_index, group) in enumerate(matched_for_candidate):
                    mcid = _add_mcr(
                        writer, page_ref, page_state, span_ref, "Span",
                        source_order=(page_number, int(group["start"]), member_order),
                    )
                    path_starts.setdefault(int(group["start"]), []).append(mcid)
                    path_ends.setdefault(int(group["end"]), []).append(mcid)
                    visual_path_mcids += 1
                candidate["_writer_span_mapped"] = True
                visual_spans_generated += 1
                if candidate.get("activity_role") == "checkbox_control":
                    checkbox_spans_generated += 1

            for candidate in native_blank_candidates:
                map_visual_candidate(candidate, native_blank=True)
            for candidate in native_checkbox_candidates:
                map_visual_candidate(candidate, native_blank=False)
            for candidate in visual_candidates:
                map_visual_candidate(candidate, native_blank=False)

            def append_ops_with_visual_markups(start_at: int, end_at: int) -> None:
                for absolute_index in range(start_at, end_at):
                    for mcid in path_starts.get(absolute_index, []):
                        output_ops.append(_bdc("Span", mcid))
                    output_ops.append(ops[absolute_index])
                    for _mcid in path_ends.get(absolute_index, []):
                        output_ops.append(_emc())

            # Table nodes are created on first encounter with their visible text so
            # the Table structure element enters the section in page content order.
            # Empty rows/cells are materialized after text processing below.
            for block_index, item in enumerate(objects, start=1):
                start_idx, end_idx = item["start"], item["end"]
                segment_ops = item["operations"]
                append_ops_with_visual_markups(cursor, start_idx)
                full_text, runs = _extract_text_show_runs(temp_page, temp_writer, segment_ops)
                _attach_text_trace_geometry(
                    runs,
                    text_trace_state,
                    text_trace_seqnos,
                    absolute_start_index=start_idx,
                )
                if not full_text.strip() or not runs:
                    # Non-text, unreadable, or unsupported text encodings remain
                    # visually intact and are reported when geometry review catches them.
                    output_ops.extend(segment_ops)
                    cursor = end_idx + 1
                    continue

                normalized_full, regions, offsets = _candidate_regions(
                    full_text, page_proposals, used_proposals, runs=runs,
                    consumed_proposal_counts=used_proposal_counts,
                )
                run_assignments: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
                page_footer_artifact_items = [
                    row for row in page_proposals
                    if row.get("tag_role") == "Artifact"
                    and row.get("activity_role") == "recurring_footer"
                ]
                page_number_footer_items = [
                    row for row in page_footer_artifact_items
                    if row.get("footer_kind") == "page_number"
                ]
                footer_text_items = [
                    row for row in page_footer_artifact_items
                    if row.get("footer_kind") in {"copyright", "publisher_mark"}
                ]
                for run in runs:
                    absolute_run_index = start_idx + int(run["local_index"])
                    footer_item = footer_rules.match_page_number_text_operator(
                        ops, absolute_run_index, str(run.get("text") or ""),
                        page_number_footer_items,
                        page_width=float(page.mediabox.width),
                        page_height=float(page.mediabox.height),
                    )
                    if footer_item is None:
                        footer_item = footer_rules.match_footer_text_operator(
                            ops, absolute_run_index, str(run.get("text") or ""),
                            footer_text_items,
                            page_width=float(page.mediabox.width),
                            page_height=float(page.mediabox.height),
                        )
                    proposal = None
                    if footer_item is not None:
                        proposal = next((
                            row for row in page_footer_artifact_items
                            if row.get("footer_kind") == footer_item.get("footer_kind")
                            and row.get("bbox") == footer_item.get("bbox")
                            and str(row.get("text") or "").strip() == str(footer_item.get("text") or "").strip()
                        ), None)
                    if proposal is None:
                        proposal = _map_run_to_region(run, regions, offsets)
                        if proposal is None or str(proposal.get("tag_role") or "") != "Lbl":
                            # A separate one-digit marker operation can be
                            # mislocated by the page text trace when the same
                            # digit occurs in a Form-XObject footer.  Reattach
                            # it to the matching Lbl only when its following
                            # same-LI paragraph and native word coordinates
                            # confirm the relationship.
                            recovered_label = _recover_standalone_list_label_run(
                                run, full_text, page_proposals
                            )
                            if recovered_label is not None:
                                proposal = recovered_label
                    # Mark proposal IDs as consumed only once a visible run is mapped.
                    if proposal and proposal.get("element_id"):
                        if str(proposal.get("tag_role")) not in {"TH", "TD"}:
                            mapped_id = str(proposal["element_id"])
                            used_proposals.add(mapped_id)
                            used_proposal_counts[mapped_id] = used_proposal_counts.get(mapped_id, 0) + 1
                    run_assignments.append((run, proposal))

                # Preserve every original BT/Tf/Tm/Tj/ET operator in order. Only
                # the selected text-show operations are wrapped in marked content.
                # BDC/EMC remain inside the BT..ET text object in this increment;
                # the renderer parity gate below must pass before output is published.
                default_p_ref: Any | None = None
                marked_by_local_index: dict[int, list[tuple[Any, bytes]]] = {}
                # Repeated text-show operators can be the visual lines of one
                # logical paragraph.  Give those operations ONE MCID rather
                # than one MCR per line.  This keeps the structure tree at one
                # text-content item under its P, while the original text
                # positioning operators still paint the same wrapped lines.
                coalesced_text_indices: set[int] = set()
                coalesced_start_by_index: dict[int, tuple[int, str]] = {}
                coalesced_end_indices: set[int] = set()
                assignment_index = 0
                while assignment_index < len(run_assignments):
                    run, proposal = run_assignments[assignment_index]
                    proposal_id = str(proposal.get("element_id") or "") if proposal else ""
                    can_coalesce = bool(
                        proposal
                        and str(proposal.get("tag_role") or "") == "P"
                        and str(proposal.get("activity_role") or "") in {"paragraph", "list_body_paragraph"}
                        and proposal_id
                        and not _has_inline_candidate(str(run.get("text") or "").strip("\r\n"))
                        and not _has_inline_child_proposal(proposal, page_proposals)
                    )
                    if not can_coalesce:
                        assignment_index += 1
                        continue
                    group_end = assignment_index + 1
                    while group_end < len(run_assignments):
                        next_run, next_proposal = run_assignments[group_end]
                        next_id = str(next_proposal.get("element_id") or "") if next_proposal else ""
                        if not (
                            next_proposal
                            and next_id == proposal_id
                            and str(next_proposal.get("tag_role") or "") == "P"
                            and str(next_proposal.get("activity_role") or "") == str(proposal.get("activity_role") or "")
                            and not _has_inline_candidate(str(next_run.get("text") or "").strip("\r\n"))
                            and not _has_inline_child_proposal(next_proposal, page_proposals)
                        ):
                            break
                        group_end += 1
                    group = run_assignments[assignment_index:group_end]
                    if len(group) >= 2:
                        group_runs = [row[0] for row in group]
                        group_has_list_marker = any(
                            list_rules.find_list_label_split(
                                grouped_run,
                                page_proposals,
                                proposal_map,
                                page,
                                ops,
                                start_idx + int(grouped_run["local_index"]),
                            ) is not None
                            for grouped_run in group_runs
                        )
                        if not group_has_list_marker:
                            first_local = int(group_runs[0]["local_index"])
                            last_local = int(group_runs[-1]["local_index"])
                            paragraph_ref = ensure_element(proposal)
                            paragraph_actual_text = re.sub(
                                r"\s+", " ", str(proposal.get("text") or "")
                            ).strip()
                            if paragraph_actual_text:
                                _deref(paragraph_ref)[NameObject("/ActualText")] = TextStringObject(paragraph_actual_text)
                            paragraph_mcid = _add_mcr(
                                writer,
                                page_ref,
                                page_state,
                                paragraph_ref,
                                "P",
                                source_order=(page_number, start_idx + first_local, 50),
                            )
                            coalesced_start_by_index[first_local] = (paragraph_mcid, "P")
                            coalesced_end_indices.add(last_local)
                            coalesced_text_indices.update(int(item[0]["local_index"]) for item in group)
                    assignment_index = group_end

                for run, proposal in run_assignments:
                    local_index = int(run["local_index"])
                    absolute_index = start_idx + local_index
                    if local_index in coalesced_text_indices:
                        if proposal and proposal.get("activity_role") == "list_body_paragraph":
                            tagged_list_body_paragraph_ids.add(str(proposal.get("element_id") or ""))
                        tagged_runs += 1
                        continue
                    bullet_split = None if (
                        proposal is not None and str(proposal.get("tag_role")) == "Artifact"
                    ) else list_rules.find_list_label_split(
                        run, page_proposals, proposal_map, page, ops, absolute_index
                    )
                    if bullet_split is not None:
                        label_proposal, bullet_span_proposal, body_proposal, marker_operation, body_operation = bullet_split
                        if bullet_span_proposal is not None:
                            marker_ref = ensure_element(bullet_span_proposal)
                            marker_role = "Span"
                            bullet_span_proposal["_writer_span_mapped"] = True
                            used_proposals.add(str(bullet_span_proposal["element_id"]))
                            inline_span_count += 1
                        else:
                            marker_ref = ensure_element(label_proposal)
                            marker_role = "Lbl"
                            # Preserve the visible marker as the semantic label
                            # replacement, matching the fallback-marker path.
                            marker_actual_text = str(label_proposal.get("text") or "").strip()
                            if marker_actual_text:
                                _deref(marker_ref)[NameObject("/ActualText")] = TextStringObject(marker_actual_text)
                        body_ref = ensure_element(body_proposal)
                        marker_mcid = _add_mcr(
                            writer, page_ref, page_state, marker_ref, marker_role,
                            source_order=(page_number, absolute_index, 0),
                        )
                        # List marker/body separation can make the body an
                        # independent text-show operation. Run the ordinary
                        # inline-span serializer over that body so blanks,
                        # checkbox glyphs and punctuation remain nested under
                        # the item's P inside LBody rather than being swallowed
                        # by the list-marker split.
                        body_text = str(run.get("text") or "").lstrip("\r\n \t")
                        label_text = str(label_proposal.get("text") or "").strip()
                        body_text = body_text[len(label_text):] if body_text.startswith(label_text) else body_text
                        body_inline_ops: list[tuple[Any, bytes]] = []
                        body_operands, body_operator = body_operation
                        if body_operator == b"Tj" and len(body_operands) == 1:
                            body_obj = body_operands[0]
                            body_raw = getattr(body_obj, "original_bytes", None)
                            if not isinstance(body_raw, bytes) and isinstance(body_obj, ByteStringObject):
                                body_raw = bytes(body_obj)
                            if isinstance(body_raw, bytes):
                                try:
                                    decoded_body = body_raw.decode("ascii")
                                except UnicodeDecodeError:
                                    decoded_body = ""
                                if decoded_body == body_text and _has_inline_candidate(decoded_body):
                                    body_inline_ops = _tag_split_tj(
                                        writer, page_ref, page_state, decoded_body, "P", body_ref,
                                        source_order=(page_number, absolute_index, 1),
                                    )
                        if not body_inline_ops and body_operator == b"TJ" and _has_inline_candidate(body_text):
                            body_inline_ops = _tag_split_tj_array(
                                writer, page_ref, page_state, body_operands, "P", body_ref,
                                source_order=(page_number, absolute_index, 1),
                            )
                        if body_inline_ops:
                            inline_span_count += sum(1 for part in _inline_segments(body_text) if part[0] == "span")
                            marked_body_ops = body_inline_ops
                        else:
                            body_mcid = _add_mcr(
                                writer, page_ref, page_state, body_ref, "P",
                                source_order=(page_number, absolute_index, 1),
                            )
                            marked_body_ops = _marked_ops("P", body_mcid, body_operation)
                        marked_by_local_index[local_index] = (
                            _marked_ops(marker_role, marker_mcid, marker_operation)
                            + marked_body_ops
                        )
                        used_proposals.add(str(label_proposal["element_id"]))
                        used_proposals.add(str(body_proposal["element_id"]))
                        tagged_list_body_paragraph_ids.add(str(body_proposal.get("element_id") or ""))
                        used_proposals.add(str(label_proposal.get("parent_proposal_id") or ""))
                        handled_list_marker_ids.add(str(label_proposal.get("element_id") or ""))
                        if bullet_span_proposal is not None:
                            handled_list_marker_ids.add(str(bullet_span_proposal.get("element_id") or ""))
                        tagged_runs += 1
                        continue

                    role = str(proposal.get("tag_role")) if proposal else "P"
                    if proposal is not None and role == "Artifact" and proposal.get("activity_role") == "recurring_footer":
                        # Confirmed recurring footer text remains visible but is
                        # marked as Pagination/Footer Artifact. It receives no
                        # StructElem, MCID or ParentTree entry.
                        footer_bdc = footer_rules.artifact_marked_content_begin(
                            bbox=proposal.get("bbox"), page_height=float(page.mediabox.height)
                        )
                        marked_by_local_index[local_index] = [
                            footer_bdc, (run["operands"], run["op"]), _emc()
                        ]
                        used_proposals.add(str(proposal.get("element_id") or ""))
                        footer_text_artifacts_generated += 1
                        continue

                    list_text_target = list_rules.resolve_text_target(
                        proposal, ensure_element=ensure_element, ensure_list_body=ensure_list_body
                    ) if proposal else None
                    if proposal and str(proposal.get("tag_role") or "") == "Lbl":
                        handled_list_marker_ids.add(str(proposal.get("element_id") or ""))
                    elif proposal and str(proposal.get("tag_role") or "") == "Span" and proposal.get("activity_role") == "list_bullet_marker":
                        handled_list_marker_ids.add(str(proposal.get("element_id") or ""))
                        handled_list_marker_ids.add(str(proposal.get("parent_proposal_id") or ""))
                    if list_text_target is not None:
                        target_ref, target_role = list_text_target
                    elif role in {"Span", "H1", "H2", "P", "TH", "TD"}:
                        target_ref = ensure_element(proposal)
                        target_role = role
                    else:
                        if default_p_ref is None:
                            default_p_ref = ensure_element(None, fallback_id=f"p{page_number}-bt{block_index}-default-p", fallback_role="P")
                        target_ref = default_p_ref
                        target_role = "P"

                    original_op = (run["operands"], run["op"])
                    run_text = str(run.get("text") or "").strip("\r\n")
                    marker_fallback_ops: list[tuple[Any, bytes]] = []
                    if proposal and role == "P" and proposal.get("activity_role") == "list_body_paragraph":
                        marker_fallback = list_rules.marker_fallback_for_body(
                            proposal, page_proposals, handled_list_marker_ids
                        )
                        if marker_fallback is not None:
                            marker_proposal = marker_fallback["marker_proposal"]
                            marker_ref = ensure_element(marker_proposal)
                            marker_role = str(marker_fallback["marker_role"])
                            marker_actual_text = str(marker_fallback["actual_text"])
                            marker_object = _deref(marker_ref)
                            marker_object[NameObject("/ActualText")] = TextStringObject(marker_actual_text)
                            marker_mcid = _add_mcr(
                                writer, page_ref, page_state, marker_ref, marker_role,
                                source_order=(page_number, absolute_index, 0),
                            )
                            # Empty marked content carries the detected label via
                            # ActualText without painting a duplicate marker.
                            marker_fallback_ops = [_bdc(marker_role, marker_mcid), _emc()]
                            if marker_role == "Span":
                                marker_proposal["_writer_span_mapped"] = True
                            handled_list_marker_ids.add(str(marker_fallback["label_proposal"].get("element_id") or ""))
                            handled_list_marker_ids.add(str(marker_proposal.get("element_id") or ""))
                    simple_ascii_tj = (
                        run["op"] == b"Tj"
                        and _get_ascii_string(run["operands"]) is not None
                        and _get_ascii_string(run["operands"]) == run_text
                        and _font_allows_ascii_split(page, ops, absolute_index)
                    )
                    actual_text_split_ops: list[tuple[Any, bytes]] = []
                    actual_text_split_count = 0
                    if proposal is not None and str(proposal.get("tag_role") or "") != "Span":
                        actual_text_split_ops, actual_text_split_count, actual_text_split_warnings = _actual_text_child_split_ops(
                            writer, page_ref, page_state, run, proposal, target_ref, target_role,
                            page_proposals,
                            page=page,
                            page_ops=ops,
                            page_number=page_number,
                            absolute_index=absolute_index,
                            ensure_element=ensure_element,
                        )
                        for warning in actual_text_split_warnings:
                            page_warnings.append(f"Page {page_number}: {warning}")
                    if actual_text_split_ops:
                        marked_by_local_index[local_index] = marker_fallback_ops + actual_text_split_ops
                        inline_span_count += actual_text_split_count
                        actual_text_span_count += actual_text_split_count
                        tagged_runs += 1
                        continue
                    if target_role in {"P", "H1", "H2", "LBody"} and _has_inline_candidate(run_text):
                        split_ops: list[tuple[Any, bytes]] = []
                        if simple_ascii_tj:
                            split_ops = _tag_split_tj(
                                writer, page_ref, page_state, run_text, target_role, target_ref,
                                source_order=(page_number, absolute_index, 1),
                            )
                        elif run["op"] == b"TJ":
                            split_ops = _tag_split_tj_array(
                                writer, page_ref, page_state, run["operands"], target_role, target_ref,
                                source_order=(page_number, absolute_index, 1),
                            )
                        if split_ops:
                            marked_by_local_index[local_index] = marker_fallback_ops + split_ops
                            if proposal and proposal.get("activity_role") == "list_body_paragraph":
                                tagged_list_body_paragraph_ids.add(str(proposal.get("element_id") or ""))
                            inline_span_count += sum(1 for part in _inline_segments(run_text) if part[0] == "span")
                            tagged_runs += 1
                            continue
                    if proposal and str(proposal.get("tag_role")) == "Span":
                        actual = _span_actual_text(proposal, run_text)
                        _deref(target_ref)[NameObject("/ActualText")] = TextStringObject(actual)
                        proposal["_writer_span_mapped"] = True
                        if proposal.get("actual_text_source") in ACTUAL_TEXT_SPLIT_SOURCES:
                            proposal["_writer_actual_text_mapped"] = True
                            actual_text_span_count += 1
                    mcid = _add_mcr(
                        writer, page_ref, page_state, target_ref, target_role,
                        source_order=(page_number, absolute_index, 50),
                    )
                    marked_by_local_index[local_index] = marker_fallback_ops + _marked_ops(target_role, mcid, original_op)
                    if proposal and str(proposal.get("tag_role") or "") == "Span":
                        proposal["_writer_span_mapped"] = True
                    if proposal and proposal.get("activity_role") == "list_body_paragraph":
                        tagged_list_body_paragraph_ids.add(str(proposal.get("element_id") or ""))
                    tagged_runs += 1
                    if _has_inline_candidate(run_text) and not simple_ascii_tj and target_role != "Span":
                        unsplit_span_count += 1
                        page_warnings.append(
                            f"Page {page_number}: an inline blank/symbol in a non-simple text run was preserved under {target_role}; review is required to create a separate Span."
                        )

                for local_index, op_item in enumerate(segment_ops):
                    group_start = coalesced_start_by_index.get(local_index)
                    if group_start is not None:
                        paragraph_mcid, paragraph_role = group_start
                        output_ops.append(_bdc(paragraph_role, paragraph_mcid))
                    if local_index in coalesced_text_indices:
                        output_ops.append(op_item)
                    elif local_index in marked_by_local_index:
                        output_ops.extend(marked_by_local_index[local_index])
                    else:
                        output_ops.append(op_item)
                    if local_index in coalesced_end_indices:
                        output_ops.append(_emc())

                cursor = end_idx + 1

            # Materialize remaining table structure nodes after visible text has been
            # processed. This retains empty worksheet response cells without forcing
            # the Table container to the beginning of the page reading order.
            for table_role in ("Table", "TR", "TH", "TD"):
                for table_proposal in page_proposals:
                    if str(table_proposal.get("tag_role") or "") == table_role:
                        ensure_element(table_proposal)

            append_ops_with_visual_markups(cursor, len(ops))
            list_fallbacks = list_rules.collect_writer_fallbacks(
                page_proposals, handled_list_marker_ids, tagged_list_body_paragraph_ids
            )
            for marker_fallback in list_fallbacks["markers"]:
                marker_proposal = marker_fallback["marker_proposal"]
                marker_ref = ensure_element(marker_proposal)
                marker_role = str(marker_fallback["marker_role"])
                actual_text = str(marker_fallback["actual_text"])
                if actual_text:
                    _deref(marker_ref)[NameObject("/ActualText")] = TextStringObject(actual_text)
                    marker_mcid = _add_mcr(
                        writer, page_ref, page_state, marker_ref, marker_role,
                        source_order=(page_number, absolute_index, 0),
                    )
                    output_ops.extend([_bdc(marker_role, marker_mcid), _emc()])
                    handled_list_marker_ids.add(str(marker_fallback["label_proposal"].get("element_id") or ""))
                    handled_list_marker_ids.add(str(marker_proposal.get("element_id") or ""))
                else:
                    page_warnings.append(
                        f"Page {page_number}: a list item marker had no recoverable label text and remains for manual review."
                    )
            for paragraph_proposal in list_fallbacks["body_paragraphs"]:
                paragraph_ref = ensure_element(paragraph_proposal)
                actual_text = list_rules.clean_list_body_actual_text(str(paragraph_proposal.get("text") or ""))
                if not actual_text:
                    page_warnings.append(
                        f"Page {page_number}: a detected list item body had no recoverable text and remains for manual review."
                    )
                    continue
                _deref(paragraph_ref)[NameObject("/ActualText")] = TextStringObject(actual_text)
                paragraph_mcid = _add_mcr(
                    writer, page_ref, page_state, paragraph_ref, "P",
                    source_order=(page_number, int(len(ops) + 1), 0),
                )
                output_ops.extend([_bdc("P", paragraph_mcid), _emc()])
                page_warnings.append(
                    f"Page {page_number}: list body text was preserved through ActualText because its source text-show operation could not be mapped directly."
                )
            ambiguous_duplicate_proposals = [
                proposal for proposal in page_proposals
                if proposal.get("_writer_geometry_ambiguous")
            ]
            if ambiguous_duplicate_proposals:
                page_warnings.append(
                    f"Page {page_number}: {len(ambiguous_duplicate_proposals)} repeated-text proposal(s) could not be linked to distinct original PDF positions. "
                    "Their text remains visually preserved under conservative fallback tagging and requires review."
                )
            list_rules.reorder_list_body_children(page_proposals, created_elements, _deref)
            # PyMuPDF's native image placement geometry is the primary source.
            # Keep every placement per resource, not just the first occurrence.
            image_bbox_by_name: dict[str, list[tuple[float, float, float, float]]] = {}
            image_name_by_xref = {
                int(item[0]): str(item[7]).lstrip("/")
                for item in visual_page.get_images(full=True)
                if len(item) > 7 and item[0] and item[7]
            }
            for image_info in visual_page.get_image_info(xrefs=True):
                image_xref = image_info.get("xref")
                image_bbox = image_info.get("bbox")
                image_name = image_name_by_xref.get(int(image_xref)) if image_xref else None
                if image_name and image_bbox and len(image_bbox) >= 4:
                    image_bbox_by_name.setdefault(image_name, []).append(
                        tuple(float(value) for value in image_bbox[:4])
                    )

            figure_rule = DEFAULT_RULE_REGISTRY.get_module("figure")
            image_count, image_link_count, image_warnings = figure_rule.tag_direct_images(
                writer, page, page_ref, sect_ref, output_ops, parent_nums,
                next_parent_tree_key, page_number, page_direct_children,
                page_direct_child_sort_keys, image_bbox_by_name, page_state,
                dereference=_deref, new_struct_elem=_new_struct_elem,
                add_object=lambda obj: _add_object(writer, obj),
                add_mcr=_add_mcr, bdc=_bdc, emc=_emc,
            )
            # A Form is treated as an image only when its complete nested content
            # is exactly one image placement and no other text/vector painting.
            safe_image_forms = _image_only_form_xobject_names(page, reader)
            form_operation_groups = (
                _extract_form_xobject_operation_groups(output_ops, page, visual_page)
                if safe_image_forms else []
            )
            form_image_count, form_image_link_count, form_image_warnings = figure_rule.tag_image_only_form_invocations(
                writer, page, page_ref, sect_ref, output_ops, form_operation_groups,
                safe_image_forms, parent_nums, next_parent_tree_key, page_number,
                page_direct_children, page_direct_child_sort_keys, page_state,
                dereference=_deref, new_struct_elem=_new_struct_elem,
                add_object=lambda obj: _add_object(writer, obj),
                add_mcr=_add_mcr, bdc=_bdc, emc=_emc,
            )
            image_count += form_image_count
            image_link_count += form_image_link_count
            image_warnings.extend(form_image_warnings)
            # A connected graphic organizer is one semantic Figure even when
            # it is drawn from many separate vector paths. Detect it from native
            # PyMuPDF drawing geometry, then map every member path to an MCID.
            vector_candidates = figure_rule.detect_vector_diagram_candidates(visual_page)
            vector_path_groups = _extract_path_operation_groups(output_ops, visual_page) if vector_candidates else []
            vector_figure_count, vector_figure_warnings = figure_rule.tag_vector_diagrams(
                writer, page_ref, sect_ref, output_ops, parent_nums, page_number,
                page_direct_children, page_direct_child_sort_keys, page_state,
                vector_candidates, vector_path_groups,
                new_struct_elem=_new_struct_elem, add_mcr=_add_mcr,
                bdc=_bdc, emc=_emc,
            )
            # Figure image invocations are wrapped as Figure marked content. This
            # avoids putting an image-object OBJR under Figure. The only OBJRs
            # generated by figure.py belong to genuine clickable Link annotations.
            footer_form_result = footer_rules.mark_recurring_footer_form_xobjects(
                writer, page, [row for row in page_proposals if row.get("tag_role") == "Artifact"],
                dereference=_deref, add_object=lambda obj: _add_object(writer, obj),
            )
            page_warnings.extend(footer_form_result.get("warnings", []))
            content.operations = output_ops
            new_stream = DecodedStreamObject()
            new_stream.set_data(content.get_data())
            page[NameObject("/Contents")] = _add_object(writer, new_stream)

            if page_state["next_mcid"]:
                page[NameObject("/StructParents")] = NumberObject(page_index)
                page[NameObject("/Tabs")] = NameObject("/S")
                page_parent_arrays.append((page_index, page_state["parent_array"]))
            # Reorder page-level text, table and direct-image nodes by visual position.
            # This corrects PDFs whose content streams emit cells before earlier titles.
            # The y/x strategy is a baseline for simple layouts; multi-column and
            # complex semantic reading order remains review-required.
            # Merge this page's MCID-to-source-operation positions, then
            # reorder inline semantic children so blank Spans sit between the
            # text that precedes and follows them in the original content.
            source_order_by_mcr.update(page_state.get("source_order_by_mcr", {}))
            for semantic_ref in list(created_elements.values()) + list(shared_struct_elements.values()):
                _reorder_semantic_children_by_source_order(semantic_ref, source_order_by_mcr)

            page_direct_children.sort(
                key=lambda element: page_direct_child_sort_keys.get(
                    id(element), (float("inf"), float("inf"), 0)
                )
            )
            section_children.extend(page_direct_children)

            total_image_figures += image_count
            total_vector_diagram_figures += vector_figure_count
            total_image_links += image_link_count
            total_visual_spans += visual_spans_generated
            total_visual_path_mcids += visual_path_mcids
            total_visual_candidates_unmapped += visual_candidates_unmapped
            page_span_proposals = [
                row for row in page_proposals if str(row.get("tag_role") or "") == "Span"
            ]
            page_span_mapped = sum(bool(row.get("_writer_span_mapped")) for row in page_span_proposals)
            page_span_intentionally_unmarked = sum(
                bool(row.get("_writer_span_intentionally_unmarked")) for row in page_span_proposals
            )
            # A proposal deliberately suppressed as a duplicate of an already
            # mapped inline answer is neither written nor unmapped. Report it
            # separately so an intentional de-duplication is not surfaced as a
            # false missing-Span warning.
            page_span_suppressed = sum(bool(row.get("writer_suppressed")) for row in page_span_proposals)
            page_span_unmapped = 0
            for span_candidate in page_span_proposals:
                if (
                    span_candidate.get("_writer_span_mapped")
                    or span_candidate.get("_writer_span_intentionally_unmarked")
                    or span_candidate.get("writer_suppressed")
                ):
                    continue
                page_span_unmapped += 1
                if span_candidate.get("_writer_geometry_ambiguous"):
                    reason = "its repeated text occurrence was geometrically ambiguous"
                elif span_candidate.get("raster_only"):
                    reason = "it belongs to a raster-only image region with no independent PDF text/path object"
                else:
                    reason = "no safe text or visual marked-content occurrence could be associated with it"
                page_warnings.append(
                    f"Page {page_number}: Span proposal {span_candidate.get('element_id')} was not written as a marked-content Span because {reason}."
                )
            for actual_candidate in page_proposals:
                if (
                    actual_candidate.get("actual_text_source") in ACTUAL_TEXT_SPLIT_SOURCES
                    and not actual_candidate.get("_writer_actual_text_mapped")
                    and not actual_candidate.get("writer_suppressed")
                ):
                    page_warnings.append(
                        f"Page {page_number}: ActualText candidate {actual_candidate.get('element_id')} "
                        "was detected but could not be safely mapped to a text-show occurrence; no ActualText was written."
                    )
            total_blank_spans_without_marked_content += blank_spans_without_marked_content
            total_checkbox_spans_generated += checkbox_spans_generated
            total_checkbox_candidates_unmapped += checkbox_candidates_unmapped
            total_footer_text_artifacts += footer_text_artifacts_generated
            total_footer_form_artifact_operations += int(footer_form_result.get("operations_marked", 0))
            total_footer_forms_updated += int(footer_form_result.get("forms_updated", 0))
            page_warnings.extend(image_warnings)
            page_warnings.extend(vector_figure_warnings)
            total_text_objects += len(objects)
            total_tagged_text_runs += tagged_runs
            total_inline_spans += inline_span_count
            total_actual_text_spans += actual_text_span_count
            total_unsplit_span_candidates += unsplit_span_count
            total_run_mapping_fallbacks += mapping_fallbacks
            all_warnings.extend(page_warnings)
            page_results.append({
                "page_number": page_number,
                "inline_span_owner_reassignments": inline_span_owner_reassignments,
                "span_proposals_total": len(page_span_proposals),
                "span_proposals_written": page_span_mapped,
                "span_proposals_intentionally_unmarked": page_span_intentionally_unmarked,
                "span_proposals_suppressed": page_span_suppressed,
                "span_proposals_unmapped": page_span_unmapped,
                "text_objects_found": len(objects),
                "text_runs_tagged": tagged_runs,
                "mcid_count": page_state["next_mcid"],
                "tag_counts": dict(page_state["tag_counts"]),
                "inline_spans_generated": inline_span_count,
                "actual_text_spans_generated": actual_text_span_count,
                "inline_span_candidates_not_split": unsplit_span_count,
                "image_figures_generated": image_count,
                "form_image_figures_generated": form_image_count,
                "vector_diagram_figures_generated": vector_figure_count,
                "figure_tags_generated": image_count + vector_figure_count,
                "image_links_generated": image_link_count,
                "opencv_visual_spans_generated": visual_spans_generated,
                "opencv_path_mcids_generated": visual_path_mcids,
                "opencv_candidates_unmapped": visual_candidates_unmapped,
                "blank_spans_without_marked_content": blank_spans_without_marked_content,
                "checkbox_spans_generated": checkbox_spans_generated,
                "checkbox_candidates_unmapped": checkbox_candidates_unmapped,
                "footer_text_artifacts_generated": footer_text_artifacts_generated,
                "footer_form_artifact_operations": int(footer_form_result.get("operations_marked", 0)),
                "footer_forms_updated": int(footer_form_result.get("forms_updated", 0)),
                "warnings": page_warnings,
            })

    finally:
        visual_document.close()


    _deref(sect_ref)[NameObject("/K")] = ArrayObject(section_children)
    nums = ArrayObject()
    for key, array in sorted(page_parent_arrays, key=lambda item: item[0]):
        nums.append(NumberObject(key)); nums.append(array)
    for key, figure_ref in sorted(parent_nums, key=lambda item: item[0]):
        nums.append(NumberObject(key)); nums.append(figure_ref)
    parent_tree_ref = _add_object(writer, DictionaryObject({NameObject("/Nums"): nums}))
    root_obj = _deref(root_ref)
    root_obj[NameObject("/ParentTree")] = parent_tree_ref
    root_obj[NameObject("/ParentTreeNextKey")] = NumberObject(next_parent_tree_key[0])

    from pypdf.generic import BooleanObject
    catalog = writer._root_object
    catalog[NameObject("/StructTreeRoot")] = root_ref
    catalog[NameObject("/MarkInfo")] = DictionaryObject({NameObject("/Marked"): BooleanObject(True)})
    original_language = _deref(catalog_in.get("/Lang")) if catalog_in else None
    catalog[NameObject("/Lang")] = TextStringObject(str(original_language) if original_language else document_language)
    catalog[NameObject("/ViewerPreferences")] = DictionaryObject({NameObject("/DisplayDocTitle"): BooleanObject(True)})

    # Global policy: paragraph text is exposed by its marked-content sequence.
    # Keep /ActualText on Span elements and remove it from every /P StructElem.
    paragraph_actual_text_removed = _remove_actual_text_from_paragraph_struct_elems(writer)
    span_actual_text_spacing_normalized = _normalize_span_actual_text_boundaries(writer)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("wb") as handle:
        writer.write(handle)

    structure = read_structure(str(output_path))
    text_result = _text_parity(source_path, output_path)
    text_coverage_result = audit_marked_content_text_coverage(output_path)
    visual_result = _visual_parity(source_path, output_path)
    source_hash = sha256_file(source_path)
    output_hash = sha256_file(output_path)
    audit = structure.get("parent_tree_audit", {})
    mcid_ref_count = len(structure.get("mcid_references", []))
    object_ref_count = sum(
        int(row.get("object_reference_count") or 0)
        for row in structure.get("elements", [])
    )
    has_structure = bool(structure.get("is_tagged"))
    has_content_references = mcid_ref_count > 0 or object_ref_count > 0
    no_orphan_refs = not audit.get("orphan_targets") and not audit.get("orphan_references")
    core_passed = (
        has_structure and has_content_references and no_orphan_refs
        and text_result.get("passed") is True
        and visual_result.get("checked") is True
        and visual_result.get("passed") is True
        and sha256_file(source_path) == source_hash
    )
    graphics = _graphics_inventory(source_path)
    generated_table_count = int(structure.get("tag_counts", {}).get("Table", 0))
    if generated_table_count:
        all_warnings.append(
            f"{generated_table_count} table structure(s) were generated using conservative grid rules; verify boundaries, header scope and cell reading order."
        )
    if graphics["drawing_objects"]:
        all_warnings.append(
            f"{graphics['drawing_objects']} vector drawing objects were inventoried but not yet semantically classified as Figure/Artifact/response marks."
        )
    if total_image_figures:
        all_warnings.append("Figure Alt text contains review placeholders; meaningful descriptions are required before accessibility sign-off.")
    needs_review = bool(generated_table_count or total_image_figures or total_vector_diagram_figures or total_unsplit_span_candidates or graphics["drawing_objects"] or all_warnings)
    result_status = "tagged_with_review_items" if core_passed and needs_review else ("tagged_core_text" if core_passed else "tagging_validation_failed")
    if not core_passed:
        output_path.unlink(missing_ok=True)
    return {
        "status": result_status,
        "output_filename": output_path.name if core_passed else None,
        "output_path": str(output_path) if core_passed else None,
        "source_sha256": source_hash,
        "output_sha256": output_hash if core_passed else None,
        "page_count": page_count,
        "text_objects_found": total_text_objects,
        "text_runs_tagged": total_tagged_text_runs,
        "inline_spans_generated": total_inline_spans,
        "actual_text_spans_generated": total_actual_text_spans,
        "paragraph_actual_text_removed_by_policy": paragraph_actual_text_removed,
        "span_actual_text_spacing_normalized": span_actual_text_spacing_normalized,
        "span_proposals_total": sum(int(row.get("span_proposals_total", 0)) for row in page_results),
        "span_proposals_written": sum(int(row.get("span_proposals_written", 0)) for row in page_results),
        "span_proposals_intentionally_unmarked": sum(int(row.get("span_proposals_intentionally_unmarked", 0)) for row in page_results),
        "span_proposals_suppressed": sum(int(row.get("span_proposals_suppressed", 0)) for row in page_results),
        "span_proposals_unmapped": sum(int(row.get("span_proposals_unmapped", 0)) for row in page_results),
        "inline_span_candidates_not_split": total_unsplit_span_candidates,
        "image_figures_generated": total_image_figures,
        "form_image_figures_generated": sum(int(row.get("form_image_figures_generated", 0)) for row in page_results),
        "vector_diagram_figures_generated": total_vector_diagram_figures,
        "figure_tags_generated": total_image_figures + total_vector_diagram_figures,
        "image_links_generated": total_image_links,
        "opencv_visual_spans_generated": total_visual_spans,
        "opencv_path_mcids_generated": total_visual_path_mcids,
        "opencv_candidates_unmapped": total_visual_candidates_unmapped,
        "blank_spans_without_marked_content": total_blank_spans_without_marked_content,
        "checkbox_spans_generated": total_checkbox_spans_generated,
        "checkbox_candidates_unmapped": total_checkbox_candidates_unmapped,
        "footer_text_artifacts_generated": total_footer_text_artifacts,
        "footer_form_artifact_operations": total_footer_form_artifact_operations,
        "footer_forms_updated": total_footer_forms_updated,
        "table_structures_generated": int(structure.get("tag_counts", {}).get("Table", 0)),
        "table_rows_generated": int(structure.get("tag_counts", {}).get("TR", 0)),
        "table_header_cells_generated": int(structure.get("tag_counts", {}).get("TH", 0)),
        "table_data_cells_generated": int(structure.get("tag_counts", {}).get("TD", 0)),
        "graphics_inventory": graphics,
        "tag_counts": structure.get("tag_counts", {}),
        "parent_tree_key_count": audit.get("parent_tree_key_count", 0),
        "mcid_reference_count": mcid_ref_count,
        "object_reference_count": object_ref_count,
        "parent_tree_audit": audit,
        "text_parity": text_result,
        "marked_content_text_coverage": text_coverage_result,
        "visual_parity": visual_result,
        "structure_warnings": structure.get("warnings", []),
        "page_results": page_results,
        "review_required": needs_review,
        "warnings": all_warnings,
        "pdfua_claim": False,
        "limitations": [
            "Table detection is conservative and calibrated to the supplied reference corpus; arbitrary table layouts require further evaluation.",
            "TH/TD Scope is inferred heuristically and requires review on complex or multi-level headers.",
            "Figure Alt text is a review placeholder and must be replaced with a meaningful alternative description.",
            "Complex-font inline Span splitting is conservatively skipped and reported.",
            f"{graphics.get('drawing_objects', 0)} vector drawing objects were inventoried; {total_visual_path_mcids} isolated path groups were mapped to OpenCV Span semantics, while remaining vector content still requires semantic classification.",
            "Direct image XObjects are tagged as Figure marked-content sequences. A Link structure is created for an image only when an actual actionable /Link annotation geometrically overlaps that image; ordinary image object references are never treated as hyperlinks.",
            "Static vector checkboxes are tagged as contextual Span controls. Interactive AcroForm widgets remain fail-safe blocked by intake and are not flattened into static checkboxes.",
            "Only confirmed recurring footer text/page numbers are converted to Pagination/Footer artifacts. Other Form XObject text and annotations remain outside this footer-specific increment.",
            "Page-level text, table and direct-image structure order is sorted by visual bounding boxes; multi-column, Form XObject and complex semantic reading order still require human review.",
            "PDF/UA conformance is not claimed; validate with veraPDF and screen-reader review.",
        ],
    }
