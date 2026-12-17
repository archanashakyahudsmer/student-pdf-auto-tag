"""Conservative recurring-footer detection and PDF artifact support.

The detector only identifies footer *items* with both role and repetition
 evidence. It never classifies a whole bottom band as decorative. The PDF
writer may convert confirmed items to Pagination/Footer artifacts while
keeping the original visible operators in place.
"""
from __future__ import annotations

import math
import re
import statistics
from collections import defaultdict
from typing import Any, Iterable


_COPYRIGHT_RE = re.compile(
    r"(?:©|\bcopyright\b|\ball\s+rights\s+reserved\b)", re.IGNORECASE
)
_PUBLISHER_FOOTER_RE = re.compile(
    r"\b(?:cengage\s+learning|national\s+geographic\s+learning)\b",
    re.IGNORECASE,
)
_PAGE_NUMBER_RE = re.compile(r"^\d{1,4}$")
_WHITESPACE_RE = re.compile(r"\s+")


def _norm_text(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", str(value or "")).strip().casefold()


def _dedupe_chars(chars: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse exact-overlap duplicate glyph records without merging real glyphs."""
    seen: set[tuple[Any, ...]] = set()
    output: list[dict[str, Any]] = []
    for char in chars:
        text = str(char.get("text") or "")
        if not text:
            continue
        key = (
            text,
            round(float(char.get("x0", 0.0)), 2),
            round(float(char.get("top", 0.0)), 2),
            round(float(char.get("x1", 0.0)), 2),
            round(float(char.get("bottom", 0.0)), 2),
            str(char.get("fontname") or ""),
            round(float(char.get("size", 0.0)), 2),
        )
        if key in seen:
            continue
        seen.add(key)
        output.append(char)
    return output


def _cluster_by_top(chars: list[dict[str, Any]], tolerance: float = 1.8) -> list[list[dict[str, Any]]]:
    groups: list[list[dict[str, Any]]] = []
    for char in sorted(chars, key=lambda item: (float(item.get("top", 0.0)), float(item.get("x0", 0.0)))):
        top = float(char.get("top", 0.0))
        if not groups:
            groups.append([char])
            continue
        prior_top = statistics.median(float(item.get("top", 0.0)) for item in groups[-1])
        if abs(top - prior_top) <= tolerance:
            groups[-1].append(char)
        else:
            groups.append([char])
    return groups


def _chunk_line(chars: list[dict[str, Any]], *, gap_floor: float = 18.0) -> list[list[dict[str, Any]]]:
    """Split spatially separate footer items (e.g. copyright and folio)."""
    if not chars:
        return []
    ordered = sorted(chars, key=lambda item: float(item.get("x0", 0.0)))
    chunks: list[list[dict[str, Any]]] = [[ordered[0]]]
    for char in ordered[1:]:
        previous = chunks[-1][-1]
        gap = float(char.get("x0", 0.0)) - float(previous.get("x1", 0.0))
        size = statistics.median(float(item.get("size", 0.0)) for item in chunks[-1])
        if gap > max(gap_floor, size * 1.8):
            chunks.append([char])
        else:
            chunks[-1].append(char)
    return chunks


def _item_from_chars(chars: list[dict[str, Any]], page_number: int, page_width: float, page_height: float) -> dict[str, Any] | None:
    if not chars:
        return None
    ordered = sorted(chars, key=lambda item: float(item.get("x0", 0.0)))
    text = "".join(str(item.get("text") or "") for item in ordered)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if not text:
        return None
    bbox = [
        min(float(item.get("x0", 0.0)) for item in ordered),
        min(float(item.get("top", 0.0)) for item in ordered),
        max(float(item.get("x1", 0.0)) for item in ordered),
        max(float(item.get("bottom", 0.0)) for item in ordered),
    ]
    sizes = [float(item.get("size", 0.0)) for item in ordered if float(item.get("size", 0.0)) > 0]
    return {
        "page_number": int(page_number),
        "text": text,
        "normalized_text": _norm_text(text),
        "bbox": bbox,
        "font_size": round(statistics.median(sizes), 2) if sizes else 0.0,
        "fonts": sorted({str(item.get("fontname") or "") for item in ordered if item.get("fontname")}),
        "page_width": float(page_width),
        "page_height": float(page_height),
        "top_ratio": bbox[1] / max(float(page_height), 1.0),
        "bottom_ratio": bbox[3] / max(float(page_height), 1.0),
        "x0_ratio": bbox[0] / max(float(page_width), 1.0),
        "x1_ratio": bbox[2] / max(float(page_width), 1.0),
    }


def _is_tight_bottom_item(item: dict[str, Any]) -> bool:
    """Position is only a gate; it is never sufficient to classify a footer."""
    return (
        float(item["top_ratio"]) >= 0.94
        and float(item["bottom_ratio"]) <= 0.995
        and (float(item["bbox"][3]) - float(item["bbox"][1])) <= 24.0
    )


def _footer_text_kind(item: dict[str, Any]) -> str | None:
    """Return a footer-specific text role; position alone never supplies it."""
    text = str(item.get("text") or "")
    if not _is_tight_bottom_item(item):
        return None
    if _COPYRIGHT_RE.search(text):
        return "copyright"
    if _PUBLISHER_FOOTER_RE.search(text):
        return "publisher_mark"
    return None


def _page_number_alignment(item: dict[str, Any]) -> str | None:
    text = str(item.get("text") or "").strip()
    if not _PAGE_NUMBER_RE.fullmatch(text) or not _is_tight_bottom_item(item):
        return None
    x0, _top, x1, _bottom = item["bbox"]
    width = float(item["page_width"])
    item_width = float(x1) - float(x0)
    if item_width > 34.0:
        return None
    if float(item["x1_ratio"]) >= 0.86:
        return "right"
    if float(item["x0_ratio"]) <= 0.14:
        return "left"
    center_ratio = ((float(x0) + float(x1)) / 2.0) / max(width, 1.0)
    if abs(center_ratio - 0.5) <= 0.07:
        return "center"
    return None


def _min_recurrence(page_count: int) -> int:
    # A single-page document cannot establish recurrence from page evidence.
    return max(2, int(math.ceil(max(page_count, 1) * 0.60)))


def analyze_document_pages(pdf_pages: Iterable[Any]) -> dict[str, Any]:
    """Find recurring copyright/footer text and page numbers across a PDF.

    ``pdf_pages`` is the list-like ``pdfplumber.PDF.pages`` collection. Detection
    is conservative: exact footer-role cues plus repeated bottom placement are
    required. Ordinary repeated worksheet instructions are not candidates.
    """
    pages = list(pdf_pages)
    page_count = len(pages)
    min_recurrence = _min_recurrence(page_count)
    raw_items_by_page: dict[int, list[dict[str, Any]]] = {}
    for page_number, page in enumerate(pages, start=1):
        chars = _dedupe_chars(page.chars)
        chunks: list[dict[str, Any]] = []
        for line_chars in _cluster_by_top(chars):
            for chunk_chars in _chunk_line(line_chars):
                item = _item_from_chars(chunk_chars, page_number, float(page.width), float(page.height))
                if item and _is_tight_bottom_item(item):
                    chunks.append(item)
        raw_items_by_page[page_number] = chunks

    confirmed: dict[int, list[dict[str, Any]]] = defaultdict(list)
    footer_text_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for items in raw_items_by_page.values():
        for item in items:
            footer_kind = _footer_text_kind(item)
            if footer_kind:
                footer_text_groups[(footer_kind, item["normalized_text"])].append(item)

    for (footer_kind, fingerprint), occurrences in footer_text_groups.items():
        unique_pages = {int(item["page_number"]) for item in occurrences}
        if len(unique_pages) < min_recurrence:
            continue
        # Repetition of the same legal/publisher footer phrase is role evidence;
        # ensure its baseline and left anchor are still stable across pages.
        median_top = statistics.median(float(item["top_ratio"]) for item in occurrences)
        median_x0 = statistics.median(float(item["x0_ratio"]) for item in occurrences)
        stable = all(
            abs(float(item["top_ratio"]) - median_top) <= 0.012
            and abs(float(item["x0_ratio"]) - median_x0) <= 0.02
            for item in occurrences
        )
        if stable:
            for item in occurrences:
                confirmed[int(item["page_number"])].append({
                    **item,
                    "footer_kind": footer_kind,
                    "artifact_type": "Pagination",
                    "artifact_subtype": "Footer",
                    "artifact_attached": "Bottom",
                    "confidence": 0.99 if len(unique_pages) == page_count else 0.94,
                    "evidence": ["footer_specific_legal_or_publisher_text_role", "repeated_on_pages", "stable_footer_position"],
                    "recurring_page_count": len(unique_pages),
                    "document_page_count": page_count,
                })

    # Page numbers may change and may restart at worksheet boundaries. Compare
    # their repeated alignment, baseline, font size and right/left/center anchor,
    # not a single document-wide monotonic sequence.
    number_candidates: list[dict[str, Any]] = []
    for items in raw_items_by_page.values():
        for item in items:
            alignment = _page_number_alignment(item)
            if alignment:
                number_candidates.append({**item, "alignment": alignment})

    number_groups: list[list[dict[str, Any]]] = []
    for item in sorted(number_candidates, key=lambda row: (row["alignment"], row["top_ratio"], row["page_number"])):
        placed = False
        for group in number_groups:
            exemplar = group[0]
            if exemplar["alignment"] != item["alignment"]:
                continue
            median_top = statistics.median(float(member["top_ratio"]) for member in group)
            median_size = statistics.median(float(member["font_size"]) for member in group)
            if (
                abs(float(item["top_ratio"]) - median_top) <= 0.012
                and abs(float(item["font_size"]) - median_size) <= 2.0
            ):
                group.append(item)
                placed = True
                break
        if not placed:
            number_groups.append([item])

    confirmed_number_pages: set[int] = set()
    for group in number_groups:
        unique_pages = {int(item["page_number"]) for item in group}
        if len(unique_pages) < min_recurrence:
            continue
        median_top = statistics.median(float(item["top_ratio"]) for item in group)
        median_x1 = statistics.median(float(item["x1_ratio"]) for item in group)
        median_x0 = statistics.median(float(item["x0_ratio"]) for item in group)
        stable = all(
            abs(float(item["top_ratio"]) - median_top) <= 0.012
            and abs(float(item["x1_ratio"]) - median_x1) <= 0.025
            if item["alignment"] == "right"
            else abs(float(item["top_ratio"]) - median_top) <= 0.012
            and abs(float(item["x0_ratio"]) - median_x0) <= 0.025
            for item in group
        )
        if not stable:
            continue
        alignment = group[0]["alignment"]
        for item in group:
            page_number = int(item["page_number"])
            if page_number in confirmed_number_pages:
                continue
            confirmed_number_pages.add(page_number)
            confirmed[page_number].append({
                **item,
                "footer_kind": "page_number",
                "artifact_type": "Pagination",
                "artifact_subtype": "Footer",
                "artifact_attached": "Bottom",
                "confidence": 0.98 if len(unique_pages) == page_count else 0.92,
                "evidence": ["isolated_numeric_folio", "repeated_footer_alignment", "stable_baseline", f"{alignment}_aligned"],
                "recurring_page_count": len(unique_pages),
                "document_page_count": page_count,
                "numbering_pattern": "page values may reset at worksheet/document-section boundaries",
            })

    by_page: dict[int, list[dict[str, Any]]] = {}
    for page_number in range(1, page_count + 1):
        items = confirmed.get(page_number, [])
        # Stable visual order: copyright at left first, page number at right last.
        items.sort(key=lambda item: (float(item["bbox"][1]), float(item["bbox"][0])))
        by_page[page_number] = items

    copyright_total = sum(1 for items in by_page.values() for item in items if item["footer_kind"] == "copyright")
    publisher_total = sum(1 for items in by_page.values() for item in items if item["footer_kind"] == "publisher_mark")
    number_total = sum(1 for items in by_page.values() for item in items if item["footer_kind"] == "page_number")
    footer_text_total = copyright_total + publisher_total
    return {
        "by_page": by_page,
        "summary": {
            "page_count": page_count,
            "minimum_recurrence_pages": min_recurrence,
            "copyright_artifacts_detected": copyright_total,
            "publisher_mark_artifacts_detected": publisher_total,
            "footer_text_artifacts_detected": footer_text_total,
            "page_number_artifacts_detected": number_total,
            "footer_artifacts_detected": footer_text_total + number_total,
            "method": "pdfplumber_native_text_geometry_plus_cross_page_repetition_v0.1",
            "policy": "Only role-qualified recurring bottom items are artifacts; no fixed bottom strip is excluded.",
        },
    }


def build_artifact_proposals(page_number: int, footer_items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    proposals: list[dict[str, Any]] = []
    for index, item in enumerate(footer_items, start=1):
        kind = str(item.get("footer_kind") or "footer")
        proposals.append({
            "element_id": f"p{int(page_number)}-footer-{kind}-{index}",
            "page_number": int(page_number),
            "tag_role": "Artifact",
            "activity_role": "recurring_footer",
            "text": str(item.get("text") or ""),
            "bbox": list(item.get("bbox") or []),
            "footer_kind": kind,
            "artifact_type": str(item.get("artifact_type") or "Pagination"),
            "artifact_subtype": str(item.get("artifact_subtype") or "Footer"),
            "artifact_attached": str(item.get("artifact_attached") or "Bottom"),
            "confidence": float(item.get("confidence") or 0.0),
            "evidence": list(item.get("evidence") or []),
            "recurring_page_count": int(item.get("recurring_page_count") or 0),
            "document_page_count": int(item.get("document_page_count") or 0),
            "requires_review": False,
        })
    return proposals


def match_footer_text_operator(
    operations: list[tuple[Any, bytes]],
    absolute_op_index: int,
    run_text: str,
    footer_items: Iterable[dict[str, Any]],
    *,
    page_width: float,
    page_height: float,
) -> dict[str, Any] | None:
    """Match a direct copyright/publisher footer text operator by its exact bbox."""
    value = _norm_text(run_text)
    if not value:
        return None
    candidates = [
        item for item in footer_items
        if item.get("footer_kind") in {"copyright", "publisher_mark"}
        and _norm_text(str(item.get("text") or "")) == value
        and item.get("bbox")
    ]
    if not candidates or absolute_op_index < 0 or absolute_op_index >= len(operations):
        return None
    operands, operator = operations[absolute_op_index]
    if operator not in {b"Tj", b"TJ"} or _norm_text(_visible_text_from_show_operator(operands, operator)) != value:
        return None

    text_matrix: list[float] | None = None
    for prior_operands, prior_operator in reversed(operations[:absolute_op_index]):
        if prior_operator in {b"Tj", b"TJ", b"'", b'"', b"Td", b"TD", b"T*"}:
            return None
        if prior_operator == b"Tm":
            try:
                text_matrix = [float(item) for item in prior_operands[:6]]
            except (TypeError, ValueError):
                return None
            break
    if text_matrix is None or len(text_matrix) != 6:
        return None

    for prior_operands, prior_operator in operations[:absolute_op_index]:
        if prior_operator == b"cm":
            try:
                matrix = [float(item) for item in prior_operands[:6]]
            except (TypeError, ValueError):
                return None
            if len(matrix) == 6 and any(
                abs(actual - expected) > 1e-4
                for actual, expected in zip(matrix, (1, 0, 0, 1, 0, 0))
            ):
                return None

    x, y = text_matrix[4], text_matrix[5]
    if x < 0 or x > float(page_width) or y < 0 or y > float(page_height):
        return None
    for item in candidates:
        x0, top, x1, bottom = [float(part) for part in item["bbox"][:4]]
        y0_pdf = float(page_height) - bottom
        y1_pdf = float(page_height) - top
        if x0 - 3.0 <= x <= x1 + 3.0 and y0_pdf - 4.0 <= y <= y1_pdf + 4.0:
            return item
    return None


def match_page_number_text_operator(
    operations: list[tuple[Any, bytes]],
    absolute_op_index: int,
    run_text: str,
    footer_items: Iterable[dict[str, Any]],
    *,
    page_width: float,
    page_height: float,
) -> dict[str, Any] | None:
    """Match a page-number text-show operator to its exact recurring footer box.

    Text-only substring matching is unsafe for folios because the same digit
    may also occur in a question/list label elsewhere on the page. This helper
    requires an isolated numeric show operator and a nearby direct text matrix;
    transformed or ambiguous operations are deliberately left untouched.
    """
    import re

    value = str(run_text or "").strip()
    if not re.fullmatch(r"\d{1,4}", value):
        return None
    candidates = [
        item for item in footer_items
        if item.get("footer_kind") == "page_number"
        and str(item.get("text") or "").strip() == value
        and item.get("bbox")
    ]
    if not candidates or absolute_op_index < 0 or absolute_op_index >= len(operations):
        return None

    operands, operator = operations[absolute_op_index]
    if operator not in {b"Tj", b"TJ"} or _visible_text_from_show_operator(operands, operator).strip() != value:
        return None

    text_matrix: list[float] | None = None
    for prior_operands, prior_operator in reversed(operations[:absolute_op_index]):
        if prior_operator in {b"Tj", b"TJ", b"'", b'"', b"Td", b"TD", b"T*"}:
            return None
        if prior_operator == b"Tm":
            try:
                text_matrix = [float(item) for item in prior_operands[:6]]
            except (TypeError, ValueError):
                return None
            break
    if text_matrix is None or len(text_matrix) != 6:
        return None

    # Current examples use an untransformed page-level text matrix. Fail closed
    # if a content-stream CTM was changed before this operation.
    for prior_operands, prior_operator in operations[:absolute_op_index]:
        if prior_operator == b"cm":
            try:
                matrix = [float(item) for item in prior_operands[:6]]
            except (TypeError, ValueError):
                return None
            if len(matrix) == 6 and any(
                abs(actual - expected) > 1e-4
                for actual, expected in zip(matrix, (1, 0, 0, 1, 0, 0))
            ):
                return None

    x, y = text_matrix[4], text_matrix[5]
    if x < 0 or x > float(page_width) or y < 0 or y > float(page_height):
        return None
    for item in candidates:
        x0, top, x1, bottom = [float(part) for part in item["bbox"][:4]]
        y0_pdf = float(page_height) - bottom
        y1_pdf = float(page_height) - top
        if x0 - 3.0 <= x <= x1 + 3.0 and y0_pdf - 4.0 <= y <= y1_pdf + 4.0:
            return item
    return None


def overlaps_bbox(first: Iterable[float], second: Iterable[float], threshold: float = 0.30) -> bool:
    a = [float(value) for value in first]
    b = [float(value) for value in second]
    if len(a) < 4 or len(b) < 4:
        return False
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    intersection = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    denominator = min(area_a, area_b)
    if denominator <= 0:
        return False
    return intersection / denominator >= threshold


def remove_footer_spans_from_text_block(
    block: dict[str, Any], footer_items: Iterable[dict[str, Any]]
) -> dict[str, Any]:
    """Return a shallow copy without only the confirmed footer text spans."""
    excluded_boxes = [item.get("bbox") for item in footer_items if item.get("bbox")]
    if not excluded_boxes:
        return block
    copied = dict(block)
    lines: list[dict[str, Any]] = []
    for line in block.get("lines", []):
        line_copy = dict(line)
        spans = []
        for span in line.get("spans", []):
            bbox = span.get("bbox")
            if bbox and any(overlaps_bbox(bbox, footer_bbox, threshold=0.40) for footer_bbox in excluded_boxes):
                continue
            spans.append(span)
        line_copy["spans"] = spans
        if any(str(span.get("text") or "").strip() for span in spans):
            lines.append(line_copy)
    copied["lines"] = lines
    if lines:
        copied["bbox"] = [
            min(float(line.get("bbox", block.get("bbox", [0, 0, 0, 0]))[0]) for line in lines),
            min(float(line.get("bbox", block.get("bbox", [0, 0, 0, 0]))[1]) for line in lines),
            max(float(line.get("bbox", block.get("bbox", [0, 0, 0, 0]))[2]) for line in lines),
            max(float(line.get("bbox", block.get("bbox", [0, 0, 0, 0]))[3]) for line in lines),
        ]
    return copied


def artifact_marked_content_begin(*, bbox: Iterable[float] | None = None, page_height: float | None = None) -> tuple[list[Any], bytes]:
    """Build ``/Artifact << /Type /Pagination /Subtype /Footer ... >> BDC``.

    BBox is expressed in default PDF user space (bottom-left origin). When the
    source bbox is a PyMuPDF/pdfplumber top-origin rectangle, convert it using
    the page height before adding it. Form-XObject wrappers omit BBox because
    their local-to-page transform may be distinct.
    """
    from pypdf.generic import ArrayObject, DictionaryObject, NameObject, FloatObject

    properties = DictionaryObject({
        NameObject("/Type"): NameObject("/Pagination"),
        NameObject("/Subtype"): NameObject("/Footer"),
        NameObject("/Attached"): ArrayObject([NameObject("/Bottom")]),
    })
    if bbox is not None and page_height is not None:
        values = [float(value) for value in bbox]
        if len(values) >= 4:
            x0, top, x1, bottom = values[:4]
            pdf_bbox = [x0, float(page_height) - bottom, x1, float(page_height) - top]
            properties[NameObject("/BBox")] = ArrayObject([FloatObject(value) for value in pdf_bbox])
    return ([NameObject("/Artifact"), properties], b"BDC")


def _visible_text_from_show_operator(operands: Any, operator: bytes) -> str:
    from pypdf.generic import ArrayObject, TextStringObject, ByteStringObject

    values: list[str] = []
    if operator == b"TJ" and operands and isinstance(operands[0], (list, ArrayObject)):
        items = operands[0]
    else:
        items = operands
    if not isinstance(items, (list, ArrayObject)):
        items = [items]
    for item in items:
        if isinstance(item, TextStringObject):
            values.append(str(item))
        elif isinstance(item, ByteStringObject):
            try:
                values.append(bytes(item).decode("latin-1"))
            except Exception:
                continue
    return "".join(values)


def _is_identity_form(form: Any) -> bool:
    matrix = form.get("/Matrix") if hasattr(form, "get") else None
    if matrix is None:
        return True
    values = [float(value) for value in matrix]
    return len(values) == 6 and all(
        abs(actual - expected) <= 1e-4
        for actual, expected in zip(values, (1.0, 0.0, 0.0, 1.0, 0.0, 0.0))
    )


def _form_footer_text_operations(form: Any, footer_items: Iterable[dict[str, Any]], page_height: float) -> list[tuple[int, dict[str, Any]]]:
    """Locate recognised footer text show operators inside a page Form XObject.

    We require a matching recurring copyright item, an identity Form matrix and
    a text matrix close to the bottom edge. Unrecognised Form content is left
    alone; this prevents a shared full-page Form (which may also carry a header)
    from being wholly artifacted.
    """
    from pypdf import PdfWriter
    from pypdf.generic import ContentStream

    items = [
        item for item in footer_items
        if item.get("footer_kind") in {"copyright", "publisher_mark"}
    ]
    if not items or not _is_identity_form(form):
        return []
    expected = [_norm_text(item.get("text") or "") for item in items]
    stream = ContentStream(form, PdfWriter())
    operations = stream.operations
    current_tm: list[float] | None = None
    matches: list[tuple[int, dict[str, Any]]] = []
    for index, (operands, operator) in enumerate(operations):
        if operator == b"Tm" and len(operands) >= 6:
            current_tm = [float(value) for value in operands[:6]]
            continue
        if operator not in {b"Tj", b"TJ", b"'", b'"'}:
            continue
        if current_tm is None:
            continue
        # The Form's text matrix is in bottom-origin local user coordinates.
        tx, ty = current_tm[4], current_tm[5]
        if ty < 0 or ty > min(72.0, float(page_height) * 0.10) or tx > float(page_height) * 0.55:
            continue
        text = _visible_text_from_show_operator(operands, operator)
        normalized = _norm_text(text)
        if not normalized:
            continue
        for item, target in zip(items, expected):
            if target and target in normalized:
                matches.append((index, item))
                break
    return matches


def mark_recurring_footer_form_xobjects(
    writer: Any,
    page: Any,
    footer_items: Iterable[dict[str, Any]],
    *,
    dereference: Any,
    add_object: Any,
) -> dict[str, Any]:
    """Mark confirmed copyright text inside direct page Form XObjects as Artifact.

    This is intentionally narrow and only touches matching text-show operations
    in identity-matrix Form XObjects. It does not artifact the Form invocation,
    the publisher mark at the top of that Form, unrelated paths, or page content.
    """
    from pypdf.generic import ContentStream, DecodedStreamObject, NameObject

    footer_items = list(footer_items)
    resources_ref = page.get("/Resources")
    resources = dereference(resources_ref) if resources_ref is not None else None
    if not resources or resources.get("/XObject") is None:
        return {"operations_marked": 0, "forms_updated": 0, "warnings": []}
    xobjects = dereference(resources.get("/XObject"))
    if not hasattr(xobjects, "items"):
        return {"operations_marked": 0, "forms_updated": 0, "warnings": []}

    from pypdf.generic import DictionaryObject
    updated_xobjects = DictionaryObject({key: value for key, value in xobjects.items()})

    total_ops = 0
    forms_updated = 0
    warnings: list[str] = []
    page_height = float(page.mediabox.height)
    for name, form_ref in list(xobjects.items()):
        form = dereference(form_ref)
        if not hasattr(form, "get") or str(dereference(form.get("/Subtype") or "")) != "/Form":
            continue
        matches = _form_footer_text_operations(form, footer_items, page_height)
        if not matches:
            continue
        try:
            content = ContentStream(form_ref, writer)
            operations = content.operations
            match_by_index = {index: item for index, item in matches}
            output_ops: list[tuple[Any, bytes]] = []
            for index, operation in enumerate(operations):
                item = match_by_index.get(index)
                if item is not None:
                    output_ops.append(artifact_marked_content_begin())
                    output_ops.append(operation)
                    output_ops.append(([], b"EMC"))
                    total_ops += 1
                else:
                    output_ops.append(operation)
            new_content = ContentStream(None, writer)
            new_content.operations = output_ops
            new_stream = DecodedStreamObject()
            for key, value in form.items():
                if str(key) not in {"/Length", "/Filter", "/DecodeParms"}:
                    new_stream[key] = value
            new_stream.set_data(new_content.get_data())
            updated_xobjects[name] = add_object(new_stream)
            forms_updated += 1
        except Exception as exc:
            warnings.append(
                f"Footer copyright text was identified in Form XObject {name}, but its marked-content wrapper could not be safely written ({type(exc).__name__}). The item was preserved and needs review."
            )

    if forms_updated:
        # Clone the resource dictionary so the updated XObject reference is local
        # to this page and cannot alter a different page that may share resources.
        from pypdf.generic import DictionaryObject
        copied_resources = DictionaryObject({key: value for key, value in resources.items()})
        copied_resources[NameObject("/XObject")] = updated_xobjects
        page[NameObject("/Resources")] = add_object(copied_resources)
    return {"operations_marked": total_ops, "forms_updated": forms_updated, "warnings": warnings}
