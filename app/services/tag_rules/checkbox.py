from __future__ import annotations

"""Static checkbox detection and semantic rules.

This module owns checkbox outline recognition, checked/unchecked state inference,
column-label association (T/F, True/False), and association with the nearest
semantic paragraph/list body/table cell. It proposes Span nodes only; the PDF
writer wraps the original vector paths so page appearance is unchanged.

Interactive AcroForm widgets are intentionally not converted into static Spans.
The current intake layer rejects unsupported interactive form fields rather than
flattening them or silently losing their field semantics.
"""

from typing import Any
import re

import fitz
import numpy as np

MIN_CHECKBOX_SIZE_PT = 5.5
MAX_CHECKBOX_SIZE_PT = 18.0
MIN_ASPECT_RATIO = 0.78
MAX_ASPECT_RATIO = 1.28
MAX_STROKE_WIDTH_PT = 1.8
ROW_VERTICAL_TOLERANCE_PT = 5.5
ROW_TEXT_RIGHT_GAP_PT = 40.0
ROW_TEXT_LEFT_GAP_PT = 280.0
COLUMN_HEADER_MAX_GAP_PT = 75.0
PAGE_FURNITURE_TOP_PT = 38.0
PAGE_FURNITURE_BOTTOM_PT = 30.0

_CHECK_INSTRUCTION = re.compile(
    r"\b(?:check|tick|select|choose|mark|indicate)\b(?:.{0,45}\b(?:box|boxes|ways|one|all|answer|answers|reason|reasons|correct)\b)?",
    re.IGNORECASE,
)
_HEADER_LABELS = {
    "t": "True", "true": "True",
    "f": "False", "false": "False",
    "yes": "Yes", "no": "No",
}
_CHECK_GLYPHS = {"✓", "✔", "☑", "☒", "✗", "✘", "×", "x", "X"}


def _box(value: Any) -> list[float] | None:
    try:
        if value is None or len(value) < 4:
            return None
        x0, y0, x1, y1 = (float(v) for v in value[:4])
    except (TypeError, ValueError):
        return None
    if x1 < x0:
        x0, x1 = x1, x0
    if y1 < y0:
        y0, y1 = y1, y0
    return [x0, y0, x1, y1]


def _center(box: list[float]) -> tuple[float, float]:
    return ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0)


def _area(box: list[float]) -> float:
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def _intersection(a: list[float], b: list[float]) -> list[float] | None:
    result = [max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])]
    if result[2] <= result[0] or result[3] <= result[1]:
        return None
    return result


def _intersection_over_smaller(a: list[float], b: list[float]) -> float:
    intersection = _intersection(a, b)
    if intersection is None:
        return 0.0
    smaller = min(_area(a), _area(b))
    if smaller <= 0:
        return 0.0
    return _area(intersection) / smaller


def _rect_outline(drawing: dict[str, Any]) -> bool:
    """Accept a simple unfilled rectangle path, not arbitrary square artwork."""
    if drawing.get("fill") is not None or drawing.get("color") is None:
        return False
    if drawing.get("type") not in {"s", "fs"}:
        return False
    try:
        if float(drawing.get("width") or 0.0) > MAX_STROKE_WIDTH_PT:
            return False
    except (TypeError, ValueError):
        return False

    items = list(drawing.get("items") or [])
    if len(items) == 1 and items[0] and items[0][0] == "re":
        return True

    # Some generators build a rectangle from four separate line segments.
    lines = [item for item in items if item and item[0] == "l" and len(item) >= 3]
    if len(lines) != 4 or len(items) != 4:
        return False
    endpoints: list[tuple[float, float]] = []
    for item in lines:
        p1, p2 = item[1], item[2]
        x1, y1, x2, y2 = float(p1.x), float(p1.y), float(p2.x), float(p2.y)
        if min(abs(x2 - x1), abs(y2 - y1)) > 0.65:
            return False
        endpoints.extend([(round(x1, 2), round(y1, 2)), (round(x2, 2), round(y2, 2))])
    return len(set(endpoints)) == 4


def _candidate_boxes(page: Any) -> list[list[float]]:
    output: list[list[float]] = []
    page_height = float(page.rect.height)
    for drawing in page.get_drawings():
        if not _rect_outline(drawing):
            continue
        raw = drawing.get("rect")
        box = _box([raw.x0, raw.y0, raw.x1, raw.y1] if raw else None)
        if box is None:
            continue
        width = box[2] - box[0]
        height = box[3] - box[1]
        if not (MIN_CHECKBOX_SIZE_PT <= width <= MAX_CHECKBOX_SIZE_PT):
            continue
        if not (MIN_CHECKBOX_SIZE_PT <= height <= MAX_CHECKBOX_SIZE_PT):
            continue
        aspect = width / max(height, 0.01)
        if not (MIN_ASPECT_RATIO <= aspect <= MAX_ASPECT_RATIO):
            continue
        if box[1] < PAGE_FURNITURE_TOP_PT or box[3] > page_height - PAGE_FURNITURE_BOTTOM_PT:
            continue
        output.append(box)

    # Nested/focus outlines can produce duplicate candidates. Keep the smallest
    # outline at a common center; the interior, not the border color, determines
    # the checkbox state.
    kept: list[list[float]] = []
    for candidate in sorted(output, key=lambda row: (_area(row), row[1], row[0])):
        if any(
            _intersection_over_smaller(candidate, previous) >= 0.72
            and abs(_center(candidate)[0] - _center(previous)[0]) <= 1.5
            and abs(_center(candidate)[1] - _center(previous)[1]) <= 1.5
            for previous in kept
        ):
            continue
        kept.append(candidate)
    return sorted(kept, key=lambda row: (row[1], row[0]))


def _text_lines(page: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        page_dict = page.get_text("dict", sort=True)
    except Exception:
        return rows
    for block in page_dict.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            parts = [str(span.get("text") or "") for span in line.get("spans", [])]
            text = re.sub(r"\s+", " ", "".join(parts)).strip()
            bbox = _box(line.get("bbox"))
            if not text or bbox is None:
                continue
            rows.append({"text": text, "bbox": bbox})
    return rows


def _same_row_line(box: list[float], lines: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Find the visible phrase/question on the checkbox's row."""
    cx, cy = _center(box)
    candidates: list[tuple[float, float, dict[str, Any]]] = []
    for line in lines:
        lb = line["bbox"]
        ly = (lb[1] + lb[3]) / 2.0
        vertical = abs(ly - cy)
        if vertical > ROW_VERTICAL_TOLERANCE_PT:
            continue
        if lb[0] >= box[2]:
            horizontal = lb[0] - box[2]
            if horizontal > ROW_TEXT_RIGHT_GAP_PT:
                continue
        elif lb[2] <= box[0]:
            horizontal = box[0] - lb[2]
            if horizontal > ROW_TEXT_LEFT_GAP_PT:
                continue
        else:
            horizontal = 0.0
        # Prefer the nearest baseline; if tied, prefer text immediately to the
        # right, which is the usual printed checkbox + option layout.
        candidates.append((vertical, horizontal, line))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][2]


def _proposal_text(row: dict[str, Any]) -> str:
    return re.sub(r"\s+", " ", str(row.get("text") or "")).strip()


def _proposal_box(row: dict[str, Any]) -> list[float] | None:
    return _box(row.get("bbox"))


def _parent_for_line(
    box: list[float], line: dict[str, Any] | None, proposals: list[dict[str, Any]],
) -> str | None:
    """Choose P first, then the correct LBody or table cell as fallback."""
    line_text = re.sub(r"\s+", " ", str((line or {}).get("text") or "")).strip().casefold()
    line_box = _proposal_box(line or {})
    p_matches: list[tuple[float, float, str]] = []
    if line_box is not None:
        line_cx, line_cy = _center(line_box)
        for row in proposals:
            if str(row.get("tag_role") or "") != "P":
                continue
            rb = _proposal_box(row)
            if rb is None:
                continue
            text = _proposal_text(row).casefold()
            if line_text and line_text not in text and text not in line_text:
                # Text may be joined differently by OCR/PyMuPDF, so geometry
                # remains a fallback but must still overlap the same row.
                pass
            if not (rb[0] - 2.0 <= line_cx <= rb[2] + 2.0 and rb[1] - 2.0 <= line_cy <= rb[3] + 2.0):
                continue
            row_height = max(1.0, rb[3] - rb[1])
            row_area = max(1.0, _area(rb))
            contains_text = 0.0 if (line_text and (line_text in text or text in line_text)) else 1.0
            # Prefer the paragraph whose text actually contains the same line;
            # the smaller geometry breaks ties for distinct paragraphs.
            p_matches.append((contains_text, row_area + row_height, str(row.get("element_id") or "")))
    if p_matches:
        p_matches.sort()
        return p_matches[0][2] or None

    bx = _center(box)
    structural: list[tuple[int, float, str]] = []
    for row in proposals:
        role = str(row.get("tag_role") or "")
        if role not in {"LBody", "TD", "TH"}:
            continue
        rb = _proposal_box(row)
        if rb is None or not (rb[0] - 1.0 <= bx[0] <= rb[2] + 1.0 and rb[1] - 1.0 <= bx[1] <= rb[3] + 1.0):
            continue
        priority = {"TD": 0, "TH": 0, "LBody": 1}[role]
        structural.append((priority, _area(rb), str(row.get("element_id") or "")))
    if structural:
        structural.sort()
        return structural[0][2] or None
    return None


def _ancestor_ids(proposal_id: str | None, proposals: list[dict[str, Any]]) -> set[str]:
    by_id = {str(row.get("element_id") or ""): row for row in proposals if row.get("element_id")}
    result: set[str] = set()
    current = by_id.get(str(proposal_id or ""))
    while current is not None:
        current_id = str(current.get("element_id") or "")
        if not current_id or current_id in result:
            break
        result.add(current_id)
        current = by_id.get(str(current.get("parent_proposal_id") or ""))
    return result


def _instruction_context(
    box: list[float], parent_id: str | None, proposals: list[dict[str, Any]],
) -> bool:
    parent_ancestors = _ancestor_ids(parent_id, proposals)
    cx, cy = _center(box)
    for row in proposals:
        if str(row.get("tag_role") or "") not in {"P", "H1", "H2"}:
            continue
        text = _proposal_text(row)
        if not _CHECK_INSTRUCTION.search(text):
            continue
        rb = _proposal_box(row)
        if rb is None:
            continue
        distance = max(0.0, rb[1] - box[3], box[1] - rb[3])
        row_parent = str(row.get("parent_proposal_id") or "")
        shared_context = bool(parent_ancestors & _ancestor_ids(row_parent, proposals))
        if distance <= 210.0 and (shared_context or abs(_center(rb)[0] - cx) <= 230.0):
            return True
    return False


def _column_label(box: list[float], lines: list[dict[str, Any]]) -> str | None:
    cx = _center(box)[0]
    candidates: list[tuple[float, str]] = []
    for line in lines:
        text = re.sub(r"\s+", " ", str(line.get("text") or "")).strip().casefold().rstrip(".:)")
        label = _HEADER_LABELS.get(text)
        if label is None:
            continue
        lb = line["bbox"]
        vertical_gap = box[1] - lb[3]
        if vertical_gap < -1.0 or vertical_gap > COLUMN_HEADER_MAX_GAP_PT:
            continue
        horizontal = abs(_center(lb)[0] - cx)
        if horizontal > 20.0:
            continue
        candidates.append((vertical_gap + horizontal * 0.25, label))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def _state_from_interior(page: Any, box: list[float]) -> tuple[str, float, int]:
    """Read only the box interior, so a colored focus border is not a check."""
    inset = 1.35
    clip = fitz.Rect(box[0] + inset, box[1] + inset, box[2] - inset, box[3] - inset)
    if clip.width <= 1 or clip.height <= 1:
        return "unknown", 0.0, 0
    try:
        pix = page.get_pixmap(
            matrix=fitz.Matrix(5.0, 5.0), clip=clip,
            colorspace=fitz.csGRAY, alpha=False,
        )
        pixels = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
        dark = pixels < 135
        count = int(dark.sum())
        if count < 3:
            return "unchecked", 0.97, count
        ys, xs = np.where(dark)
        spread_x = int(xs.max() - xs.min() + 1) if len(xs) else 0
        spread_y = int(ys.max() - ys.min() + 1) if len(ys) else 0
        if count >= 3 and spread_x >= 2 and spread_y >= 2:
            return "checked", 0.91, count
        return "unknown", 0.55, count
    except Exception:
        return "unknown", 0.0, 0


def _has_checkbox_group_context(
    index: int, box: list[float], candidates: list[list[float]],
    line: dict[str, Any] | None, parent_id: str | None,
    page_lines: list[dict[str, Any]], proposals: list[dict[str, Any]],
) -> tuple[bool, str | None]:
    header_label = _column_label(box, page_lines)
    if header_label:
        return True, header_label
    if _instruction_context(box, parent_id, proposals):
        return True, None

    # A repeated, vertically aligned set of small squares with text on the
    # same row is a checklist even when the instruction itself is not in the
    # local text block. A lone square without context is not auto-classified.
    cx = _center(box)[0]
    aligned = [
        other for other in candidates
        if abs(_center(other)[0] - cx) <= 3.5
        and abs(_center(other)[1] - _center(box)[1]) > 4.0
        and abs(_center(other)[1] - _center(box)[1]) <= 170.0
    ]
    if len(aligned) >= 1 and line is not None:
        return True, None
    return False, None


def detect_checkbox_proposals(
    page: Any,
    page_number: int,
    proposals: list[dict[str, Any]],
    *,
    table_bboxes: list[list[float]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Detect static small-square checkboxes and propose contextual Span nodes.

    The visual outline is mapped later by the PDF writer to its original path
    operation. No paragraph/list item is created here. A checkbox with no
    reliable prompt/row/column context is left untagged and counted for review.
    """
    meta = {
        "page_number": page_number,
        "raw_square_outline_candidates": 0,
        "checkbox_span_proposals": 0,
        "unchecked": 0,
        "checked": 0,
        "unknown_state": 0,
        "missing_parent": 0,
        "rejected_without_context": 0,
        "interactive_widgets_seen": 0,
        "method": "native_vector_checkbox_outline_and_context_v0.6.11",
    }
    try:
        widget_iter = page.widgets()
        meta["interactive_widgets_seen"] = len(list(widget_iter)) if widget_iter else 0
    except Exception:
        meta["interactive_widgets_seen"] = 0

    candidates = _candidate_boxes(page)
    meta["raw_square_outline_candidates"] = len(candidates)
    if not candidates:
        return [], meta
    lines = _text_lines(page)
    output: list[dict[str, Any]] = []

    for index, box in enumerate(candidates, start=1):
        same_row = _same_row_line(box, lines)
        parent_id = _parent_for_line(box, same_row, proposals)
        has_context, column_label = _has_checkbox_group_context(
            index, box, candidates, same_row, parent_id, lines, proposals
        )
        if not has_context:
            meta["rejected_without_context"] += 1
            continue
        if parent_id is None:
            meta["missing_parent"] += 1
            continue

        state, state_confidence, interior_dark_pixels = _state_from_interior(page, box)
        if state == "unknown":
            meta["unknown_state"] += 1
        else:
            meta[state] += 1

        if column_label:
            actual_text = f"{column_label}, {state}" if state != "unknown" else f"{column_label}, state unclear"
        else:
            actual_text = f"Checkbox, {state}" if state != "unknown" else "Checkbox, state unclear"

        proposal = {
            "element_id": f"p{page_number:04d}-checkbox-span-{index:03d}",
            "page_number": page_number,
            "tag_role": "Span",
            "suggested_role": "Span",
            "activity_role": "checkbox_control",
            "semantic_category": f"checkbox_{state}",
            "visual_kind": "checkbox",
            "text": actual_text,
            "actual_text": actual_text,
            "checkbox_state": state,
            "checkbox_column_label": column_label,
            "associated_text": str((same_row or {}).get("text") or ""),
            "associated_text_bbox": list((same_row or {}).get("bbox") or []),
            "bbox": list(box),
            "member_bboxes": [list(box)],
            "member_sources": ["native_checkbox_region"],
            "confidence": round(min(0.97, state_confidence if state != "unknown" else 0.6), 2),
            "evidence": [
                "small_unfilled_square_vector_outline",
                "nearby_row_text_or_checkbox_instruction",
                "interior_state_inspection",
            ],
            "detection_source": "native_checkbox_region",
            "requires_path_mapping": True,
            "review_required": state == "unknown" or (column_label is None and same_row is None),
            "interior_dark_pixel_count": interior_dark_pixels,
        }
        proposal["parent_proposal_id"] = parent_id
        output.append(proposal)

    # When more than one checkbox row belongs to a paragraph proposal, a PDF
    # generator may have emitted each row as a separate BT/ET text object even
    # though the paragraph rule correctly groups them into one logical P. Mark
    # that parent so the writer can map later text objects back to the same P
    # instead of creating a fallback paragraph outside the LBody/cell.
    checkbox_counts_by_parent: dict[str, int] = {}
    for proposal in output:
        parent_id = str(proposal.get("parent_proposal_id") or "")
        if parent_id:
            checkbox_counts_by_parent[parent_id] = checkbox_counts_by_parent.get(parent_id, 0) + 1
    reusable_parent_ids = {
        parent_id for parent_id, count in checkbox_counts_by_parent.items() if count > 1
    }
    if reusable_parent_ids:
        for proposal in proposals:
            if (
                str(proposal.get("tag_role") or "") == "P"
                and str(proposal.get("element_id") or "") in reusable_parent_ids
            ):
                proposal["writer_allow_multiple_text_objects"] = True

    meta["checkbox_span_proposals"] = len(output)
    meta["paragraph_parents_reused_across_text_objects"] = len(reusable_parent_ids)
    return output, meta


def checkbox_actual_text(proposal: dict[str, Any]) -> str:
    value = str(proposal.get("actual_text") or proposal.get("text") or "Checkbox, state unclear")
    return value.strip() or "Checkbox, state unclear"
