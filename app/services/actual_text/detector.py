"""Red/pink text, underline, strikethrough and replacement detection for untagged PDFs.

This module ports the colour semantics and conservative glyph-level underline
rules from Actual Text Tagger v3.10.13.  It emits proposals only; the existing
PDF structure writer remains responsible for creating Span elements and
/ActualText.  A detector must have a spatially credible parent proposal before
it is allowed to write anything.
"""
from __future__ import annotations

import re
from typing import Any

import fitz

from .color_family import classify_red_pink, is_red_or_pink

RESPONSE_PREFIX = "Blank student's response is"
ANSWERS_WILL_VARY_RE = re.compile(
    r"(?:students?[’']?\s+)?answers?\s+(?:will|may)\s+vary[.!?]*", re.IGNORECASE
)
_PARENT_ROLES = {"P", "LBody", "TH", "TD", "H1", "H2"}


def _norm(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _bbox(raw: Any) -> list[float] | None:
    try:
        if raw is None or len(raw) < 4:
            return None
        box = [float(value) for value in raw[:4]]
    except (TypeError, ValueError):
        return None
    if box[2] <= box[0] or box[3] <= box[1]:
        return None
    return box


def _union(boxes: list[list[float]]) -> list[float] | None:
    valid = [box for raw in boxes if (box := _bbox(raw)) is not None]
    if not valid:
        return None
    return [min(b[0] for b in valid), min(b[1] for b in valid), max(b[2] for b in valid), max(b[3] for b in valid)]


def _area(box: list[float]) -> float:
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def _coverage(inner: list[float], outer: list[float]) -> float:
    inter = max(0.0, min(inner[2], outer[2]) - max(inner[0], outer[0])) * max(
        0.0, min(inner[3], outer[3]) - max(inner[1], outer[1])
    )
    return inter / max(0.01, _area(inner))


def _find_parent(
    text: str,
    child_bbox: list[float],
    proposals: list[dict[str, Any]],
    *,
    allow_spatial_response_match: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    """Find one existing text owner for this exact visual occurrence.

    A red answer may be painted in a blank inside a sentence, so that answer
    string is intentionally absent from the source paragraph's extracted text.
    For red-text responses only, permit a tightly aligned P geometry match when
    the glyph is inside the paragraph's horizontal extent and on its baseline.
    The broader LI/LBody containers are not used for this fallback.
    """
    target = _norm(text)
    candidates: list[tuple[float, int, dict[str, Any], str]] = []
    role_priority = {"P": 0, "LBody": 1, "TD": 2, "TH": 2, "H1": 3, "H2": 3}
    child_center_x = (child_bbox[0] + child_bbox[2]) / 2.0
    child_center_y = (child_bbox[1] + child_bbox[3]) / 2.0
    for row in proposals:
        role = str(row.get("tag_role") or "")
        if role not in _PARENT_ROLES or not row.get("element_id"):
            continue
        parent_box = _bbox(row.get("bbox"))
        parent_text = _norm(row.get("text"))
        if parent_box is None:
            continue
        cover = _coverage(child_bbox, parent_box)
        area_ratio = _area(parent_box) / max(0.01, _area(child_bbox))
        parent_center_y = (parent_box[1] + parent_box[3]) / 2.0
        horizontal_inside = parent_box[0] - 2.0 <= child_center_x <= parent_box[2] + 2.0
        baseline_aligned = abs(child_center_y - parent_center_y) <= 6.0
        # Require real vertical overlap as well; the wider tolerance accounts
        # for slight font-box differences between answer glyphs and the source
        # paragraph line or underline target.
        vertical_overlap = max(0.0, min(child_bbox[3], parent_box[3]) - max(child_bbox[1], parent_box[1]))
        vertical_ratio = vertical_overlap / max(0.01, child_bbox[3] - child_bbox[1])
        aligned_geometry = horizontal_inside and baseline_aligned and vertical_ratio >= 0.55
        if target and target in parent_text and (cover >= 0.92 or aligned_geometry):
            candidates.append((area_ratio, role_priority.get(role, 9), row, "text_and_geometry"))
            continue

        if allow_spatial_response_match and role == "P" and aligned_geometry:
            candidates.append((area_ratio, role_priority.get(role, 9), row, "spatial_response_slot"))

    if not candidates:
        return None, "No single existing paragraph/list-body/table-cell proposal contained the detected text occurrence."
    candidates.sort(key=lambda item: (item[0], item[1]))
    if len(candidates) > 1:
        first, second = candidates[0], candidates[1]
        if abs(first[0] - second[0]) <= max(0.08, first[0] * 0.03) and first[1] == second[1]:
            return None, "Two existing text owners were geometrically indistinguishable; no parent was guessed."
    return candidates[0][2], candidates[0][3]


def _trace_text(trace: dict[str, Any]) -> str:
    chars: list[str] = []
    for glyph in trace.get("chars", []):
        if not glyph:
            continue
        try:
            codepoint = int(glyph[0])
        except (TypeError, ValueError, OverflowError):
            continue
        if 0 <= codepoint <= 0x10FFFF:
            chars.append(chr(codepoint))
    return "".join(chars)


def _trace_char_boxes(trace: dict[str, Any]) -> list[tuple[str, list[float]]]:
    output: list[tuple[str, list[float]]] = []
    for glyph in trace.get("chars", []):
        if not glyph or len(glyph) < 4:
            continue
        try:
            codepoint = int(glyph[0])
            box = _bbox(glyph[3])
        except (TypeError, ValueError):
            continue
        if box is not None and 0 <= codepoint <= 0x10FFFF:
            output.append((chr(codepoint), box))
    return output



def _split_trace_chars_into_visual_runs(
    chars: list[tuple[str, list[float]]],
    *,
    baseline_tolerance: float = 1.8,
    column_gap_floor: float = 15.0,
) -> list[list[tuple[str, list[float]]]]:
    """Split one texttrace span into independently positioned visual runs.

    PyMuPDF may combine many same-colour text operations from a worksheet into
    one trace whose character list spans several rows or columns. Treating that
    whole trace as one ActualText occurrence incorrectly merges multiple answers.
    First cluster glyphs by baseline, then split only at large horizontal gaps;
    ordinary word spacing remains part of the same phrase.
    """
    if not chars:
        return []

    ordered = sorted(
        chars,
        key=lambda item: ((item[1][1] + item[1][3]) / 2.0, item[1][0]),
    )
    baseline_groups: list[list[tuple[str, list[float]]]] = []
    for item in ordered:
        box = item[1]
        baseline = (box[1] + box[3]) / 2.0
        placed = False
        for group in reversed(baseline_groups[-3:]):
            group_baseline = sorted((entry[1][1] + entry[1][3]) / 2.0 for entry in group)
            median = group_baseline[len(group_baseline) // 2]
            if abs(baseline - median) <= baseline_tolerance:
                group.append(item)
                placed = True
                break
        if not placed:
            baseline_groups.append([item])

    visual_runs: list[list[tuple[str, list[float]]]] = []
    for line in baseline_groups:
        line = sorted(line, key=lambda item: item[1][0])
        heights = [max(0.1, item[1][3] - item[1][1]) for item in line]
        heights.sort()
        median_height = heights[len(heights) // 2]
        column_gap = max(column_gap_floor, median_height * 1.1)
        segments: list[list[tuple[str, list[float]]]] = [[]]
        previous_right: float | None = None
        for item in line:
            char, box = item
            if previous_right is not None and box[0] - previous_right > column_gap:
                if segments[-1]:
                    visual_runs.append(segments[-1])
                segments.append([])
            segments[-1].append(item)
            previous_right = max(previous_right or box[2], box[2])
        if segments[-1]:
            visual_runs.append(segments[-1])

    # Stable top-to-bottom, left-to-right order is useful for reports.
    visual_runs.sort(key=lambda run: (min(item[1][1] for item in run), min(item[1][0] for item in run)))
    return visual_runs

def _make_red_actual_text(text: str) -> tuple[str, str]:
    visible = re.sub(r"\s+", " ", text).strip()
    if not visible:
        return "", "empty"
    if ANSWERS_WILL_VARY_RE.fullmatch(visible):
        return visible, "answer_notice"
    return f"{RESPONSE_PREFIX} {visible}", "red_student_response"


def _red_text_candidates(page: fitz.Page, page_number: int) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for trace_index, trace in enumerate(page.get_texttrace()):
        family = classify_red_pink(trace.get("color"))
        if family is None or trace.get("type") not in (None, 0, 1):
            continue
        char_boxes = _trace_char_boxes(trace)
        for line_index, run_chars in enumerate(_split_trace_chars_into_visual_runs(char_boxes)):
            text = re.sub(r"\s+", " ", "".join(char for char, _box in run_chars)).strip()
            if not text:
                continue
            bbox = _union([box for _char, box in run_chars])
            if bbox is None:
                continue
            rgb = trace.get("color")
            try:
                color = "#" + "".join(f"{round(float(channel) * 255):02X}" for channel in rgb[:3])
            except (TypeError, ValueError):
                color = None
            actual_text, kind = _make_red_actual_text(text)
            found.append({
                "page_number": page_number,
                "text": text,
                "actual_text": actual_text,
                "actual_text_kind": kind,
                "color_family": family,
                "color": color,
                "bbox": bbox,
                "seqno": int(trace.get("seqno", trace_index)),
                "trace_index": trace_index,
                "line_index": line_index,
            })
    return sorted(found, key=lambda item: (item["seqno"], item["trace_index"], item["line_index"]))


def _is_red_underline_drawing(drawing: dict[str, Any]) -> bool:
    if not is_red_or_pink(drawing.get("color")):
        return False
    items = drawing.get("items", [])
    if len(items) != 1 or not items[0] or items[0][0] != "l":
        return False
    try:
        p1, p2 = items[0][1], items[0][2]
        stroke_width = float(drawing.get("width") or 0.0)
        dx = abs(float(p2.x) - float(p1.x))
        dy = abs(float(p2.y) - float(p1.y))
    except (IndexError, TypeError, ValueError, AttributeError):
        return False
    # Keep the legacy detector's conservative vector-line gate. Longer answer
    # rules are excluded and curved shapes remain for the later shape phase.
    return 4.0 <= dx <= 300.0 and dy <= 0.75 and stroke_width <= 2.5


def _glyph_indices_for_underline(line_box: list[float], line_y: float, chars: list[tuple[str, list[float]]]) -> list[int]:
    selected: list[int] = []
    for index, (char, box) in enumerate(chars):
        if char.isspace():
            continue
        vertical_gap = line_y - box[3]
        if not -1.2 <= vertical_gap <= 4.0:
            continue
        if box[2] - box[0] <= 0.05:
            if line_box[0] - 0.75 <= box[0] <= line_box[2] + 0.75:
                selected.append(index)
            continue
        overlap = max(0.0, min(line_box[2], box[2]) - max(line_box[0], box[0]))
        if overlap <= 0.25:
            continue
        overlap_ratio = overlap / max(0.01, box[2] - box[0])
        center = (box[0] + box[2]) / 2.0
        if overlap_ratio >= 0.35 or line_box[0] - 0.25 <= center <= line_box[2] + 0.25:
            selected.append(index)
    # Preserve directly touching terminal punctuation if the stroke ends at
    # its left edge (for example, an underlined phrase ending in a period).
    if selected:
        last = max(selected)
        for index in range(last + 1, min(len(chars), last + 4)):
            char, box = chars[index]
            if char not in ".,;:!?)]}\u2019\"":
                break
            if not -1.2 <= line_y - box[3] <= 4.0 or box[0] > line_box[2] + 2.5:
                break
            selected.append(index)
    return sorted(set(selected))


def _underline_candidates(page: fitz.Page, page_number: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    detections: list[dict[str, Any]] = []
    review: list[dict[str, Any]] = []
    traces = list(page.get_texttrace())
    trace_items: list[dict[str, Any]] = []
    for trace_index, trace in enumerate(traces):
        chars = _trace_char_boxes(trace)
        for line_index, run_chars in enumerate(_split_trace_chars_into_visual_runs(chars)):
            if run_chars:
                trace_items.append({
                    "trace": trace, "chars": run_chars, "trace_index": trace_index,
                    "line_index": line_index,
                })

    for drawing_index, drawing in enumerate(page.get_drawings()):
        if not _is_red_underline_drawing(drawing):
            continue
        item = drawing["items"][0]
        p1, p2 = item[1], item[2]
        x0, x1 = sorted((float(p1.x), float(p2.x)))
        line_y = (float(p1.y) + float(p2.y)) / 2.0
        line_box = [x0, line_y - 0.1, x1, line_y + 0.1]
        matches: list[tuple[float, dict[str, Any], list[int], str, list[float]]] = []
        for trace_item in trace_items:
            chars = trace_item["chars"]
            indexes = _glyph_indices_for_underline(line_box, line_y, chars)
            if not indexes:
                continue
            first, last = min(indexes), max(indexes)
            phrase = re.sub(r"\s+", " ", "".join(char for char, _box in chars[first:last + 1])).strip()
            if not phrase:
                continue
            glyph_bbox = _union([chars[i][1] for i in range(first, last + 1)])
            if glyph_bbox is None:
                continue
            covered_width = sum(max(0.0, min(x1, chars[i][1][2]) - max(x0, chars[i][1][0])) for i in indexes)
            coverage = min(1.0, covered_width / max(0.01, x1 - x0))
            gaps = [line_y - chars[i][1][3] for i in indexes]
            average_gap = sum(gaps) / max(1, len(gaps))
            score = coverage * 5.0 - abs(average_gap - 1.5) * 0.25
            matches.append((score, trace_item, indexes, phrase, glyph_bbox))
        matches.sort(key=lambda row: row[0], reverse=True)
        drawing_box = [x0, line_y - 0.5, x1, line_y + 0.5]
        if not matches:
            review.append({
                "page_number": page_number, "bbox": drawing_box,
                "reason": "A red/pink horizontal stroke was detected, but no text glyphs matched its underline baseline."
            })
            continue
        if len(matches) > 1 and abs(matches[0][0] - matches[1][0]) < 0.10:
            review.append({
                "page_number": page_number, "bbox": drawing_box,
                "underlined_text_candidate": matches[0][3],
                "reason": "The underline was similarly aligned with multiple text traces; no occurrence was guessed."
            })
            continue
        score, trace_item, indexes, phrase, glyph_bbox = matches[0]
        detections.append({
            "page_number": page_number,
            "text": phrase,
            "actual_text": f"Blank student's response {phrase} is underline",
            "actual_text_kind": "red_pink_underline",
            "color_family": classify_red_pink(drawing.get("color")),
            "bbox": glyph_bbox,
            "underline_bbox": drawing_box,
            "trace_seqno": int(trace_item["trace"].get("seqno", -1)),
            "trace_index": int(trace_item["trace_index"]),
            "line_index": int(trace_item.get("line_index", 0)),
            "drawing_index": drawing_index,
            "glyph_indices": indexes,
            "confidence_score": round(score, 4),
        })
    return detections, review


def detect_page_actual_text_proposals(
    page: fitz.Page,
    page_number: int,
    parent_proposals: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Create reviewable ActualText Span proposals for red text, underlines and strikes.

    It is intentionally restricted to text occurrences that can be attached to
    one existing semantic text owner. Unmatched or ambiguous detections are
    returned in the report and are not sent to the PDF writer.
    """
    red_items = _red_text_candidates(page, page_number)
    underline_items, underline_review = _underline_candidates(page, page_number)

    # Phase 3: identify red/pink correction strokes that cross black text, then
    # pair a nearby red replacement only when both occurrences share one
    # semantic parent.  Import locally to avoid a detector-module cycle: the
    # strikethrough implementation reuses this module's parent matcher.
    from .strikethrough import detect_page_strikethrough_proposals

    strikethrough_proposals, strikethrough_meta, consumed_red_keys = detect_page_strikethrough_proposals(
        page, page_number, parent_proposals, red_items, parent_matcher=_find_parent
    )

    # Phase 4: red/pink circles, ovals and rounded rectangles. Enclosure geometry
    # selects the exact visible glyph occurrence; the same strict semantic-parent
    # matcher used by red text and corrections decides who owns that occurrence.
    from .enclosures import detect_page_enclosure_proposals

    enclosure_proposals, enclosure_meta = detect_page_enclosure_proposals(
        page, page_number, parent_proposals, parent_matcher=_find_parent
    )

    # Phase 5: native tick/cross marks. Unicode mark glyphs are eligible only
    # when they form a standalone texttrace run; vector marks are mapped by
    # their direct PDF path operations in the existing writer. Both paths use
    # same-row semantic ownership and leave ambiguous marks for review.
    from .tick_cross import detect_page_tick_cross_proposals

    tick_cross_proposals, tick_cross_meta = detect_page_tick_cross_proposals(
        page, page_number, parent_proposals
    )
    handled_strike_boxes = strikethrough_meta.get("handled_strikethrough_line_bboxes", [])
    # The underline detector deliberately does not match a mid-glyph line to
    # the glyph bottom.  Remove its generic "no underline baseline" review
    # note when the same vector stroke was independently recognized as a
    # strikethrough candidate; retain all substantive strike/ambiguity reviews.
    def _same_stroke_box(left: Any, right: Any) -> bool:
        try:
            a = [float(value) for value in left[:4]]
            b = [float(value) for value in right[:4]]
        except (TypeError, ValueError, IndexError):
            return False
        return bool(
            len(a) == 4 and len(b) == 4
            and abs(a[0] - b[0]) <= 1.0
            and abs(a[2] - b[2]) <= 1.0
            and abs(((a[1] + a[3]) / 2.0) - ((b[1] + b[3]) / 2.0)) <= 1.5
        )
    underline_review = [
        item for item in underline_review
        if not (
            "no text glyphs matched its underline baseline" in str(item.get("reason", ""))
            and any(_same_stroke_box(item.get("bbox"), box) for box in handled_strike_boxes)
        )
    ]
    underline_review.extend(strikethrough_meta.get("review_items", []))
    enclosure_review = list(enclosure_meta.get("review_items", []))

    # Avoid overlapping ActualText ownership. A shape containing text already
    # targeted by an underline/strikethrough keeps the more precise line-based
    # proposal; the shape is reported for review rather than producing a second
    # competing Span over the same glyphs.
    mark_bboxes = [item.get("bbox") for item in underline_items]
    mark_bboxes.extend(item.get("bbox") for item in strikethrough_proposals)
    safe_enclosure_proposals: list[dict[str, Any]] = []
    for shape in enclosure_proposals:
        shape_box = _bbox(shape.get("bbox"))
        overlaps_mark = False
        if shape_box is not None:
            for mark_box_raw in mark_bboxes:
                mark_box = _bbox(mark_box_raw)
                if mark_box is None:
                    continue
                # A mark may cover only one word inside a phrase-enclosing shape.
                # If most of the mark's glyph area is inside the shape span, do
                # not create two overlapping ActualText child ranges.
                if _coverage(mark_box, shape_box) >= 0.82:
                    overlaps_mark = True
                    break
        if overlaps_mark:
            enclosure_review.append({
                **shape,
                "reason": "The enclosed text also has a separate underline/strikethrough ActualText target. The overlapping shape annotation was left for review.",
            })
        else:
            safe_enclosure_proposals.append(shape)
    enclosure_proposals = safe_enclosure_proposals

    available_red_items = [
        item for item in red_items
        if (int(item.get("trace_index", -1)), int(item.get("line_index", 0))) not in consumed_red_keys
    ]

    # If the same painted occurrence is both red text and red-underlined, the
    # underline description is more specific. Keep one Span to avoid competing
    # ActualText labels for the same glyphs.
    kept_red: list[dict[str, Any]] = []
    suppressed_red = 0
    suppressed_red_by_enclosure = 0
    for red in available_red_items:
        duplicate = any(
            _norm(red["text"]) == _norm(under["text"])
            and _coverage(red["bbox"], under["bbox"]) >= 0.85
            and _coverage(under["bbox"], red["bbox"]) >= 0.85
            for under in underline_items
        )
        enclosed_duplicate = any(
            _norm(red["text"]) == _norm(shape.get("text"))
            and _coverage(red["bbox"], shape.get("bbox")) >= 0.85
            and _coverage(shape.get("bbox"), red["bbox"]) >= 0.85
            for shape in enclosure_proposals
        )
        if duplicate:
            suppressed_red += 1
        elif enclosed_duplicate:
            suppressed_red_by_enclosure += 1
        else:
            kept_red.append(red)

    proposals: list[dict[str, Any]] = []
    review_items: list[dict[str, Any]] = list(underline_review) + enclosure_review + list(tick_cross_meta.get("review_items", []))
    counters = {"red_text": 0, "underline": 0}
    for source_kind, candidates in (("red_text", kept_red), ("underline", underline_items)):
        for candidate in candidates:
            parent, reason = _find_parent(
                candidate["text"], candidate["bbox"], parent_proposals,
                allow_spatial_response_match=(source_kind == "red_text"),
            )
            if parent is None:
                review_items.append({
                    **candidate,
                    "reason": reason,
                    "status": "review_required",
                })
                continue
            counters[source_kind] += 1
            suffix = counters[source_kind]
            proposals.append({
                "element_id": f"p{page_number:04d}-actualtext-{source_kind}-{suffix:03d}",
                "parent_proposal_id": str(parent["element_id"]),
                "page_number": int(page_number),
                "tag_role": "Span",
                "suggested_role": "Span",
                "activity_role": candidate["actual_text_kind"],
                "text": candidate["text"],
                "actual_text": candidate["actual_text"],
                "actual_text_source": source_kind,
                "bbox": list(candidate["bbox"]),
                "confidence": 0.98 if source_kind == "red_text" else 0.94,
                "evidence": [
                    "legacy_actual_text_tagger_v3_10_13_colour_rules" if source_kind == "red_text" else "legacy_actual_text_tagger_v3_10_13_underline_geometry",
                    "native_pymupdf_texttrace_glyph_geometry",
                    "independent_page_occurrence",
                    "existing_semantic_parent_confirmed" if reason == "text_and_geometry" else "spatial_response_slot_parent_confirmed",
                ],
                "review_required": False,
                "case_sensitive_mapping": True,
                "writer_split_required": source_kind == "underline",
                "source_seqno": candidate.get("seqno", candidate.get("trace_seqno")),
                "underline_bbox": candidate.get("underline_bbox"),
                "parent_match_strategy": reason,
            })

    strike_summary = strikethrough_meta.get("summary", {})
    summary = {
        "red_text_candidates": len(red_items),
        "red_text_proposals": counters["red_text"],
        "red_text_suppressed_by_more_specific_underline": suppressed_red,
        "red_text_suppressed_as_replacement": len(consumed_red_keys),
        "red_text_suppressed_by_enclosure": suppressed_red_by_enclosure,
        "underline_candidates": len(underline_items),
        "underline_proposals": counters["underline"],
        "strikethrough_candidates": int(strike_summary.get("strikethrough_candidates", 0)),
        "strikethrough_proposals": int(strike_summary.get("strikethrough_proposals", 0)),
        "replacement_pairs": int(strike_summary.get("replacement_pairs", 0)),
        "shape_candidates": int(enclosure_meta.get("summary", {}).get("shape_candidates", 0)),
        "circle_candidates": int(enclosure_meta.get("summary", {}).get("circle_candidates", 0)),
        "oval_candidates": int(enclosure_meta.get("summary", {}).get("oval_candidates", 0)),
        "rounded_rectangle_candidates": int(enclosure_meta.get("summary", {}).get("rounded_rectangle_candidates", 0)),
        "shape_proposals": len(enclosure_proposals),
        "circle_proposals": sum(1 for item in enclosure_proposals if item.get("actual_text_source") == "circle_enclosure"),
        "oval_proposals": sum(1 for item in enclosure_proposals if item.get("actual_text_source") == "oval_enclosure"),
        "rounded_rectangle_proposals": sum(1 for item in enclosure_proposals if item.get("actual_text_source") == "rounded_rectangle_enclosure"),
        "review_required_candidates": len(review_items),
        "pages": [int(page_number)],
        "method": "native_texttrace_colour_glyph_geometry_strikethrough_red_shape_enclosures_and_tick_cross_v0.4",
        "policy": "No text occurrence or correction relationship is assigned to a parent unless its own geometry and semantic owner agree; ambiguity remains for review.",
    }
    proposals.extend(strikethrough_proposals)
    proposals.extend(enclosure_proposals)
    proposals.extend(tick_cross_proposals)
    tick_summary = tick_cross_meta.get("summary", {})
    summary.update({
        "tick_cross_text_candidates": int(tick_summary.get("text_mark_candidates", 0)),
        "tick_cross_vector_candidates": int(tick_summary.get("vector_mark_candidates", 0)),
        "tick_cross_candidates": int(tick_summary.get("tick_candidates", 0)) + int(tick_summary.get("cross_candidates", 0)),
        "tick_cross_proposals": int(tick_summary.get("tick_cross_proposals", 0)),
        "tick_cross_suppressed_by_checkbox": int(tick_summary.get("tick_cross_suppressed_by_checkbox", 0)),
        "tick_proposals": int(tick_summary.get("tick_proposals", 0)),
        "cross_proposals": int(tick_summary.get("cross_proposals", 0)),
    })
    return proposals, {"summary": summary, "review_items": review_items}
