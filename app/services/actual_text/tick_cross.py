"""Native tick/cross ActualText detection for untagged PDFs.

Ported from Actual Text Tagger v3.10.13 and adapted to the proposal-first
architecture.  It handles Unicode text glyphs and isolated native vector paths.
Scanned-image marks and ambiguous/unsupported vectors are review-only.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Any

import fitz

from .color_family import classify_red_pink

_MARKS = {
    "\u2713": "tick",       # check mark
    "\u2714": "tick",       # heavy check mark
    "\u2611": "tick",       # ballot box with check
    "\u221a": "tick",       # check-like glyph used by some fonts
    "\U0001f5f8": "tick",   # light check mark
    "\u2716": "cross",      # heavy multiplication X
    "\u2717": "cross",      # ballot X
    "\u2718": "cross",      # heavy ballot X
    "\u00d7": "cross",      # multiplication sign
    "\u2715": "cross",      # multiplication X
    "\u2612": "cross",      # ballot box with X
    "\u274c": "cross",      # cross mark
    "\u2613": "cross",      # saltire
    "\u2a2f": "cross",      # vector/cross product
}
_PARENT_ROLES = {"P", "LBody", "TD", "TH"}


def _bbox(raw: Any) -> list[float] | None:
    try:
        values = [float(value) for value in raw[:4]]
    except (TypeError, ValueError, IndexError):
        return None
    if len(values) != 4 or values[2] <= values[0] or values[3] <= values[1]:
        return None
    return values


def _union(boxes: list[list[float]]) -> list[float] | None:
    valid = [box for raw in boxes if (box := _bbox(raw)) is not None]
    if not valid:
        return None
    return [min(b[0] for b in valid), min(b[1] for b in valid), max(b[2] for b in valid), max(b[3] for b in valid)]


def _color_kind(color: Any) -> str | None:
    family = classify_red_pink(color)
    if family:
        return family
    if not isinstance(color, (tuple, list)) or len(color) < 3:
        return None
    try:
        values = [float(value) for value in color[:3]]
    except (TypeError, ValueError, OverflowError):
        return None
    if max(values) <= 0.28 and max(values) - min(values) <= 0.12:
        return "black"
    return None


def _actual_text(mark_kind: str, color_kind: str) -> str:
    if color_kind == "black":
        return "Tick Mark" if mark_kind == "tick" else "Cross Mark"
    if mark_kind == "tick":
        return "CheckBox Checked"
    return "Blank student's response blank is incorrect statement"


def _raster_classify(page: fitz.Page, bbox: list[float]) -> str | None:
    """Classify a compact mark from rendered diagonal coverage (no OCR/OpenCV)."""
    rect = fitz.Rect(bbox)
    if not (3.5 <= rect.width <= 14.0 and 4.5 <= rect.height <= 14.0):
        return None
    ratio = rect.width / max(rect.height, 0.01)
    if not (0.40 <= ratio <= 1.65):
        return None
    clip = fitz.Rect(
        max(page.rect.x0, rect.x0 - 0.7), max(page.rect.y0, rect.y0 - 0.7),
        min(page.rect.x1, rect.x1 + 0.7), min(page.rect.y1, rect.y1 + 0.7),
    )
    try:
        pix = page.get_pixmap(matrix=fitz.Matrix(7, 7), clip=clip, colorspace=fitz.csGRAY, alpha=False)
    except Exception:
        return None
    if pix.n != 1 or pix.width < 8 or pix.height < 8:
        return None
    dark: list[tuple[int, int]] = []
    for y in range(pix.height):
        row = y * pix.stride
        for x in range(pix.width):
            if pix.samples[row + x] < 175:
                dark.append((x, y))
    if len(dark) < 12:
        return None
    min_x, max_x = min(x for x, _ in dark), max(x for x, _ in dark)
    min_y, max_y = min(y for _, y in dark), max(y for _, y in dark)
    pw, ph = max(1, max_x - min_x), max(1, max_y - min_y)
    main_dark = anti_dark = main_total = anti_total = 0
    band = 0.14
    dark_set = set(dark)
    for y in range(max_y - min_y + 1):
        ny = y / ph
        for x in range(max_x - min_x + 1):
            nx = x / pw
            on_main = abs(ny - nx) < band
            on_anti = abs(ny - (1.0 - nx)) < band
            point_dark = (x + min_x, y + min_y) in dark_set
            if on_main:
                main_total += 1
                main_dark += int(point_dark)
            if on_anti:
                anti_total += 1
                anti_dark += int(point_dark)
    if not main_total or not anti_total:
        return None
    main_cov, anti_cov = main_dark / main_total, anti_dark / anti_total
    weak, strong = sorted((main_cov, anti_cov))
    # A check mark has one dominant diagonal and a much shorter opposing leg,
    # so its weaker diagonal-band coverage is intentionally low. A true X has
    # substantial coverage in both bands. The lower dominant threshold reflects
    # the antialiased thin strokes common in born-digital worksheet PDFs.
    if strong >= 0.38 and weak >= 0.28:
        return "cross"
    if strong >= 0.27 and weak < 0.20:
        return "tick"
    return None


def _drawing_bbox(drawing: dict[str, Any]) -> list[float] | None:
    return _bbox(drawing.get("rect"))


def _bbox_gap(left: list[float], right: list[float]) -> float:
    dx = max(0.0, right[0] - left[2], left[0] - right[2])
    dy = max(0.0, right[1] - left[3], left[1] - right[3])
    return math.hypot(dx, dy)


def _cluster_vector_drawings(page: fitz.Page) -> list[dict[str, Any]]:
    """Cluster same-colour, endpoint-touching drawings into one compact glyph."""
    candidates: list[dict[str, Any]] = []
    for index, drawing in enumerate(page.get_drawings()):
        color_kind = _color_kind(drawing.get("color")) or _color_kind(drawing.get("fill"))
        bbox = _drawing_bbox(drawing)
        if color_kind not in {"black", "red", "pink"} or bbox is None:
            continue
        # Very thin horizontal/vertical rules and large diagram lines are not marks.
        if max(bbox[2] - bbox[0], bbox[3] - bbox[1]) > 16.0:
            continue
        items = drawing.get("items") or []
        if not items or not any(item and item[0] in {"l", "c", "qu"} for item in items):
            continue
        candidates.append({"index": index, "drawing": drawing, "bbox": bbox, "color_kind": color_kind})

    parent = list(range(len(candidates)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    for i, left in enumerate(candidates):
        for j in range(i + 1, len(candidates)):
            right = candidates[j]
            if left["color_kind"] != right["color_kind"]:
                continue
            # Only merge stroke paths that actually meet or almost meet.  This
            # allows a two-path X/check while keeping separate nearby marks apart.
            if _bbox_gap(left["bbox"], right["bbox"]) <= 1.2:
                union(i, j)

    groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for i, item in enumerate(candidates):
        groups[find(i)].append(item)

    output: list[dict[str, Any]] = []
    for members in groups.values():
        member_boxes = [item["bbox"] for item in members]
        group_box = _union(member_boxes)
        if group_box is None:
            continue
        if not (3.5 <= group_box[2] - group_box[0] <= 14.0 and 4.5 <= group_box[3] - group_box[1] <= 14.0):
            continue
        mark_kind = _raster_classify(page, group_box)
        if mark_kind is None:
            continue
        output.append({
            "mark_kind": mark_kind,
            "color_kind": members[0]["color_kind"],
            "bbox": group_box,
            "member_bboxes": member_boxes,
            "drawing_indices": [int(item["index"]) for item in members],
            "seqnos": [int(item["drawing"].get("seqno", -1)) for item in members],
            "glyph": "vector path",
            "source_kind": "vector",
        })
    return output


def _parent_for_mark(mark_bbox: list[float], parent_proposals: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
    """Attach a mark only to one text owner sharing its visual answer row."""
    x0, y0, x1, y1 = mark_bbox
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    role_priority = {"P": 0, "TD": 1, "TH": 1, "LBody": 2}
    ranked: list[tuple[float, float, int, float, dict[str, Any]]] = []
    for row in parent_proposals:
        role = str(row.get("tag_role") or "")
        if role not in _PARENT_ROLES or not row.get("element_id"):
            continue
        box = _bbox(row.get("bbox"))
        if box is None:
            continue
        vertical_gap = max(0.0, box[1] - cy, cy - box[3])
        if vertical_gap > 3.5:
            continue
        horizontal_gap = max(0.0, box[0] - cx, cx - box[2])
        if horizontal_gap > 24.0:
            continue
        # Prefer same-baseline, nearby, tightly scoped P proposals.
        center_y = (box[1] + box[3]) / 2.0
        row_height = max(1.0, box[3] - box[1])
        baseline_score = abs(cy - center_y) / row_height
        area = max(1.0, (box[2] - box[0]) * (box[3] - box[1]))
        ranked.append((vertical_gap, horizontal_gap, role_priority.get(role, 9), area, row))
    if not ranked:
        return None, "No existing paragraph/list-body/table-cell owner shared a sufficiently close answer row with this mark."
    ranked.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    if len(ranked) > 1:
        a, b = ranked[0], ranked[1]
        if abs(a[0] - b[0]) <= 0.4 and abs(a[1] - b[1]) <= 1.5 and a[2] == b[2] and abs(a[3] - b[3]) <= max(30.0, a[3] * 0.08):
            return None, "Two semantic owners are geometrically indistinguishable for this mark; no parent was guessed."
    return ranked[0][4], "same_visual_answer_row"


def _text_glyph_candidates(page: fitz.Page, page_number: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    detections: list[dict[str, Any]] = []
    review: list[dict[str, Any]] = []
    for trace_index, trace in enumerate(page.get_texttrace()):
        color_kind = _color_kind(trace.get("color"))
        if color_kind not in {"black", "red", "pink"}:
            continue
        chars = trace.get("chars") or []
        for char_index, glyph in enumerate(chars):
            if not glyph or len(glyph) < 4:
                continue
            try:
                char = chr(int(glyph[0]))
                bbox = _bbox(glyph[3])
            except (TypeError, ValueError, OverflowError):
                continue
            mark_kind = _MARKS.get(char)
            if mark_kind is None or bbox is None:
                continue
            # Text-show marks are written automatically only when the mark is
            # the sole glyph in its trace. Splitting a custom encoded glyph from
            # a mixed text run needs a verified byte-to-glyph map, so keep that
            # case for review rather than swallowing neighbouring text.
            if len(chars) != 1:
                review.append({
                    "page_number": page_number, "text": char, "bbox": bbox,
                    "reason": "A tick/cross glyph shares a texttrace run with other characters; exact encoded-byte splitting is not established.",
                })
                continue
            detections.append({
                "page_number": page_number, "mark_kind": mark_kind, "color_kind": color_kind,
                "text": char, "bbox": bbox, "glyph": char,
                "seqno": int(trace.get("seqno", trace_index)),
                "trace_index": trace_index, "char_index": char_index, "source_kind": "text_glyph",
            })
    return detections, review


def detect_page_tick_cross_proposals(
    page: fitz.Page,
    page_number: int,
    parent_proposals: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Detect native tick/cross marks and map each to one semantic owner.

    Colored ticks become ``CheckBox Checked``; colored crosses retain the legacy
    incorrect-statement wording. Black marks become concise ``Tick Mark`` or
    ``Cross Mark``. Unmatched and competing marks are left for review.
    """
    text_marks, text_review = _text_glyph_candidates(page, page_number)
    vector_marks = _cluster_vector_drawings(page)
    proposals: list[dict[str, Any]] = []
    review: list[dict[str, Any]] = list(text_review)
    seen: set[tuple[Any, ...]] = set()
    suppressed_by_checkbox = 0
    checkbox_controls = [
        row for row in parent_proposals
        if row.get("tag_role") == "Span" and row.get("activity_role") == "checkbox_control"
        and _bbox(row.get("bbox")) is not None
    ]
    for candidate in [*text_marks, *vector_marks]:
        bbox = _bbox(candidate.get("bbox"))
        if bbox is None:
            continue
        # Existing native checkbox proposals already express the control state
        # and own the outline path. Do not add a second mark Span for a tick/X
        # inside that same square; that would make assistive technology announce
        # both the checkbox state and a duplicate checkbox mark.
        mark_center = ((bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0)
        inside_checkbox = False
        for checkbox in checkbox_controls:
            checkbox_box = _bbox(checkbox.get("bbox"))
            if checkbox_box is None:
                continue
            inter = [
                max(bbox[0], checkbox_box[0]), max(bbox[1], checkbox_box[1]),
                min(bbox[2], checkbox_box[2]), min(bbox[3], checkbox_box[3]),
            ]
            intersection = max(0.0, inter[2] - inter[0]) * max(0.0, inter[3] - inter[1])
            mark_area = max(0.01, (bbox[2] - bbox[0]) * (bbox[3] - bbox[1]))
            center_inside = checkbox_box[0] - 0.6 <= mark_center[0] <= checkbox_box[2] + 0.6 and checkbox_box[1] - 0.6 <= mark_center[1] <= checkbox_box[3] + 0.6
            if center_inside and intersection / mark_area >= 0.72:
                inside_checkbox = True
                break
        if inside_checkbox:
            suppressed_by_checkbox += 1
            continue
        fingerprint = (
            candidate.get("mark_kind"), candidate.get("color_kind"),
            tuple(round(value, 1) for value in bbox),
        )
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        parent, parent_reason = _parent_for_mark(bbox, parent_proposals)
        actual = _actual_text(str(candidate["mark_kind"]), str(candidate["color_kind"]))
        if parent is None:
            review.append({
                **candidate, "page_number": page_number, "actual_text": actual,
                "status": "review_required", "reason": parent_reason,
            })
            continue
        source = "tick_cross_vector" if candidate.get("source_kind") == "vector" else "tick_cross_text"
        is_vector = source == "tick_cross_vector"
        element_id = f"p{page_number:04d}-actualtext-{source}-{len(proposals) + 1:03d}"
        proposal = {
            "element_id": element_id,
            "parent_proposal_id": str(parent["element_id"]),
            "page_number": int(page_number),
            "tag_role": "Span",
            "suggested_role": "Span",
            "activity_role": "tick_mark" if candidate["mark_kind"] == "tick" else "cross_mark",
            "text": str(candidate.get("text") or ""),
            "actual_text": actual,
            "actual_text_source": source,
            "bbox": list(bbox),
            "visual_kind": "tick_cross" if is_vector else "text_mark_glyph",
            "detection_source": "actual_text_tick_cross_vector" if is_vector else "actual_text_tick_cross_text",
            "member_bboxes": [list(value) for value in candidate.get("member_bboxes", [])],
            "member_sources": ["actual_text_tick_cross_vector"] * len(candidate.get("member_bboxes", [])),
            "seqnos": list(candidate.get("seqnos", [])),
            "source_seqno": candidate.get("seqno"),
            "mark_kind": str(candidate["mark_kind"]),
            "color_kind": str(candidate["color_kind"]),
            "confidence": 0.96 if is_vector else 0.99,
            "evidence": [
                "legacy_actual_text_tagger_v3_10_13_tick_cross_semantics",
                "native_pymupdf_texttrace_glyph" if not is_vector else "native_pymupdf_vector_path_and_raster_diagonal_geometry",
                "same_visual_answer_row_parent_confirmed",
                "independent_occurrence_coordinates",
            ],
            "review_required": False,
            "parent_match_strategy": parent_reason,
        }
        proposals.append(proposal)

    summary = {
        "text_mark_candidates": len(text_marks),
        "vector_mark_candidates": len(vector_marks),
        "tick_candidates": sum(1 for item in [*text_marks, *vector_marks] if item.get("mark_kind") == "tick"),
        "cross_candidates": sum(1 for item in [*text_marks, *vector_marks] if item.get("mark_kind") == "cross"),
        "tick_cross_proposals": len(proposals),
        "tick_cross_suppressed_by_checkbox": suppressed_by_checkbox,
        "tick_proposals": sum(1 for item in proposals if item.get("mark_kind") == "tick"),
        "cross_proposals": sum(1 for item in proposals if item.get("mark_kind") == "cross"),
        "review_required_candidates": len(review),
        "method": "native_unicode_tick_cross_and_vector_raster_diagonal_geometry_v0.1",
        "policy": "Only compact native marks mapped to one same-row semantic owner are tagged; mixed traces and ambiguous ownership remain review-only.",
    }
    return proposals, {"summary": summary, "review_items": review}
