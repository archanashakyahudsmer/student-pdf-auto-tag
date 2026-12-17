"""Red/pink strikethrough and correction-replacement detection.

Ported from Actual Text Tagger v3.10.13 and adapted for untagged PDFs.  This
module emits occurrence-specific Span proposals; it never edits the source PDF.
A horizontal red/pink vector line is considered a strikethrough only when it
crosses the vertical middle of native texttrace glyph boxes.  Replacement text
is associated by page, geometry and one-to-one ownership.  Ambiguous matches
remain review items.
"""
from __future__ import annotations

import re
from typing import Any, Callable

import fitz

from .color_family import is_red_or_pink

MAX_LINE_LENGTH = 300.0
MAX_STROKE_WIDTH = 2.5
MAX_REPLACEMENT_VERTICAL_GAP = 26.0
REPLACEMENT_TIE_MARGIN = 0.18

_WORD_RE = re.compile(r"[\w’'-]+", re.UNICODE)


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
    return [
        min(box[0] for box in valid), min(box[1] for box in valid),
        max(box[2] for box in valid), max(box[3] for box in valid),
    ]


def _red_horizontal_strokes(page: fitz.Page) -> list[dict[str, Any]]:
    """Return conservative red/pink horizontal line candidates.

    Underline-vs-strikethrough is not decided here.  The glyph vertical
    position test below distinguishes a mid-glyph strike from a baseline rule.
    """
    found: list[dict[str, Any]] = []
    for drawing_index, drawing in enumerate(page.get_drawings()):
        if not is_red_or_pink(drawing.get("color")):
            continue
        items = drawing.get("items") or []
        if len(items) != 1 or not items[0] or items[0][0] != "l":
            continue
        try:
            p1, p2 = items[0][1], items[0][2]
            x0, x1 = sorted((float(p1.x), float(p2.x)))
            y0, y1 = float(p1.y), float(p2.y)
            stroke_width = float(drawing.get("width") or 0.0)
        except (IndexError, TypeError, ValueError, AttributeError):
            continue
        length = x1 - x0
        if not (4.0 <= length <= MAX_LINE_LENGTH):
            continue
        if abs(y1 - y0) > 0.75 or stroke_width > MAX_STROKE_WIDTH:
            continue
        line_y = (y0 + y1) / 2.0
        found.append({
            "page_number": page.number + 1,
            "drawing_index": drawing_index,
            "bbox": [x0, line_y, x1, line_y],
            "line_y": line_y,
            "color": drawing.get("color"),
            "seqno": int(drawing.get("seqno", -1)),
            "stroke_width": stroke_width,
        })
    return found


def _trace_chars(trace: dict[str, Any]) -> list[tuple[str, list[float], int]]:
    output: list[tuple[str, list[float], int]] = []
    for index, glyph in enumerate(trace.get("chars", [])):
        if not glyph or len(glyph) < 4:
            continue
        try:
            codepoint = int(glyph[0])
            raw_box = glyph[3]
            box = [float(value) for value in raw_box[:4]]
        except (TypeError, ValueError, OverflowError, IndexError):
            continue
        if not (0 <= codepoint <= 0x10FFFF) or box[2] <= box[0] or box[3] <= box[1]:
            continue
        output.append((chr(codepoint), box, index))
    return output


def _crossed_glyphs(
    trace: dict[str, Any], line_box: list[float]
) -> tuple[list[tuple[str, list[float], int]], float] | None:
    """Select native glyphs whose vertical middle is crossed by a line."""
    if is_red_or_pink(trace.get("color")):
        return None
    chars = _trace_chars(trace)
    if not chars:
        return None
    x0, _y0, x1, _y1 = line_box
    line_y = (_y0 + _y1) / 2.0
    selected: list[tuple[str, list[float], int]] = []
    intervals: list[tuple[float, float]] = []
    for char, box, index in chars:
        height = box[3] - box[1]
        if height <= 0:
            continue
        vertical_position = (line_y - box[1]) / height
        # A strikethrough passes through the glyph body.  A baseline underline
        # sits at or below its lower edge and therefore fails this gate.
        if not 0.28 <= vertical_position <= 0.72:
            continue
        overlap = max(0.0, min(x1, box[2]) - max(x0, box[0]))
        if overlap <= 0.20:
            continue
        overlap_ratio = overlap / max(0.01, box[2] - box[0])
        center_inside = x0 - 0.2 <= (box[0] + box[2]) / 2.0 <= x1 + 0.2
        if overlap_ratio < 0.30 and not center_inside:
            continue
        selected.append((char, box, index))
        if not char.isspace():
            intervals.append((max(x0, box[0]), min(x1, box[2])))
    if not selected or not intervals:
        return None
    intervals.sort()
    union_width = 0.0
    start, end = intervals[0]
    for next_start, next_end in intervals[1:]:
        if next_start <= end:
            end = max(end, next_end)
        else:
            union_width += end - start
            start, end = next_start, next_end
    union_width += end - start
    coverage = min(1.0, union_width / max(0.01, x1 - x0))
    if coverage < 0.35:
        return None
    return selected, coverage


def _selected_text_and_bbox(
    trace: dict[str, Any], selected: list[tuple[str, list[float], int]]
) -> tuple[str, list[float] | None, list[int]]:
    ordered = sorted(selected, key=lambda item: item[2])
    text = re.sub(r"\s+", " ", "".join(item[0] for item in ordered)).strip()
    box = _union([item[1] for item in ordered])
    return text, box, [item[2] for item in ordered]


def _replacement_score(
    line_box: list[float], candidate_box: list[float], *, max_vertical_gap: float = MAX_REPLACEMENT_VERTICAL_GAP
) -> tuple[float, dict[str, float]] | None:
    lx0, ly0, lx1, ly1 = line_box
    cx0, cy0, cx1, cy1 = candidate_box
    line_y = (ly0 + ly1) / 2.0
    line_width = lx1 - lx0
    candidate_width = cx1 - cx0
    if line_width <= 0 or candidate_width <= 0:
        return None
    vertical_gap = line_y - cy1
    if vertical_gap < -1.8 or vertical_gap > max_vertical_gap:
        return None
    overlap = max(0.0, min(lx1, cx1) - max(lx0, cx0))
    line_coverage = overlap / line_width
    candidate_coverage = overlap / candidate_width
    if line_coverage < 0.62 or candidate_coverage < 0.14:
        return None
    line_center = (lx0 + lx1) / 2.0
    candidate_center = (cx0 + cx1) / 2.0
    center_delta = abs(line_center - candidate_center)
    center_limit = max(8.0, max(line_width, candidate_width) * 0.24)
    if center_delta > center_limit:
        return None
    gap_penalty = max(0.0, vertical_gap) / max_vertical_gap
    center_penalty = center_delta / max(center_limit, 0.01)
    score = 4.0 * line_coverage + 2.0 * candidate_coverage - 0.45 * gap_penalty - 0.45 * center_penalty
    return score, {
        "vertical_gap": round(vertical_gap, 3),
        "line_coverage": round(line_coverage, 3),
        "replacement_coverage": round(candidate_coverage, 3),
        "center_delta": round(center_delta, 3),
    }


def _replacement_actual_text(crossed_text: str, replacement_text: str) -> str:
    crossed = re.sub(r"\s+", " ", crossed_text).strip()
    replacement = re.sub(r"\s+", " ", replacement_text).strip()
    if not crossed or not replacement:
        raise ValueError("Both crossed-out and replacement text are required.")
    crossed_label = "word" if len(_WORD_RE.findall(crossed)) == 1 else "text"
    replacement_label = "word" if len(_WORD_RE.findall(replacement)) == 1 else "text"
    return (
        f'The {crossed_label} "{crossed}" is crossed out and replaced '
        f'with the {replacement_label} "{replacement}"'
    )


def _strikethrough_actual_text(crossed_text: str) -> str:
    phrase = re.sub(r"\s+", " ", crossed_text).strip()
    return f"Blank Student's response {phrase} is strikethrough"


def detect_page_strikethrough_proposals(
    page: fitz.Page,
    page_number: int,
    parent_proposals: list[dict[str, Any]],
    red_text_candidates: list[dict[str, Any]],
    *,
    parent_matcher: Callable[..., tuple[dict[str, Any] | None, str]],
) -> tuple[list[dict[str, Any]], dict[str, Any], set[tuple[int, int]]]:
    """Detect crossed text, optionally pair it with one red correction above.

    A paired correction is represented by one semantic ActualText on the
    crossed-out glyphs.  Its separately painted red replacement run gets a
    whitespace ActualText Span so assistive technology does not announce the
    replacement twice.  If either mapping is ambiguous, the system keeps the
    simple strikethrough and leaves the red text as its ordinary red-response
    candidate; no guessed replacement is emitted.

    Returns proposals, diagnostics and (trace_index, line_index) keys for red
    candidates consumed as replacement words.
    """
    strokes = _red_horizontal_strokes(page)
    traces = list(page.get_texttrace())
    review_items: list[dict[str, Any]] = []
    provisional: list[dict[str, Any]] = []

    for stroke in strokes:
        line_box = stroke["bbox"]
        crossed_options: list[tuple[float, int, dict[str, Any], list[tuple[str, list[float], int]], float]] = []
        for trace_index, trace in enumerate(traces):
            matched = _crossed_glyphs(trace, line_box)
            if matched is None:
                continue
            selected, coverage = matched
            text, bbox, _indices = _selected_text_and_bbox(trace, selected)
            if not text or bbox is None:
                continue
            nonspace = sum(not char.isspace() for char, _box, _index in selected)
            score = coverage * 10.0 + min(nonspace, 20) * 0.05
            crossed_options.append((score, trace_index, trace, selected, coverage))
        crossed_options.sort(key=lambda item: item[0], reverse=True)
        if not crossed_options:
            continue
        if (
            len(crossed_options) > 1
            and abs(crossed_options[0][0] - crossed_options[1][0]) < 0.05
            and _selected_text_and_bbox(crossed_options[0][2], crossed_options[0][3])[0]
            != _selected_text_and_bbox(crossed_options[1][2], crossed_options[1][3])[0]
        ):
            review_items.append({
                "page_number": page_number,
                "bbox": line_box,
                "reason": "The red/pink line crosses multiple equally plausible text traces; no strikethrough occurrence was selected.",
            })
            continue
        _score, trace_index, trace, selected, coverage = crossed_options[0]
        crossed_text, crossed_bbox, glyph_indices = _selected_text_and_bbox(trace, selected)
        if not crossed_text or crossed_bbox is None:
            continue
        provisional.append({
            "stroke": stroke,
            "trace": trace,
            "text": crossed_text,
            "bbox": crossed_bbox,
            "glyph_indices": glyph_indices,
            "trace_seqno": int(trace.get("seqno", -1)),
            "trace_index": trace_index,
            "coverage": coverage,
        })

    # Assign a red replacement only when the best spatial match is clearly
    # better than its alternative.  The same red occurrence cannot serve two
    # strike lines.
    for item in provisional:
        scored: list[tuple[float, int, dict[str, Any], dict[str, float]]] = []
        for candidate_index, candidate in enumerate(red_text_candidates):
            if _norm(candidate.get("text")) == _norm(item["text"]):
                continue
            candidate_bbox = _bbox(candidate.get("bbox"))
            if candidate_bbox is None:
                continue
            result = _replacement_score(item["stroke"]["bbox"], candidate_bbox)
            if result is not None:
                scored.append((result[0], candidate_index, candidate, result[1]))
        scored.sort(key=lambda row: row[0], reverse=True)
        item["replacement_match"] = None
        if not scored:
            continue
        if len(scored) > 1 and scored[0][0] - scored[1][0] <= REPLACEMENT_TIE_MARGIN:
            item["replacement_ambiguous"] = [scored[0][2].get("text"), scored[1][2].get("text")]
            review_items.append({
                "page_number": page_number,
                "bbox": item["stroke"]["bbox"],
                "strikethrough_text": item["text"],
                "candidate_texts": item["replacement_ambiguous"],
                "reason": "More than one red/pink correction is similarly aligned with the crossed text; a replacement was not guessed.",
            })
            continue
        item["replacement_match"] = {
            "candidate_index": scored[0][1],
            "candidate": scored[0][2],
            "score": scored[0][0],
            "metrics": scored[0][3],
        }

    candidate_claims: dict[int, list[dict[str, Any]]] = {}
    for item in provisional:
        replacement = item.get("replacement_match")
        if replacement:
            candidate_claims.setdefault(replacement["candidate_index"], []).append(item)
    conflict_candidate_indices = {key for key, claims in candidate_claims.items() if len(claims) > 1}
    for candidate_index in conflict_candidate_indices:
        for item in candidate_claims[candidate_index]:
            item["replacement_match"] = None
            review_items.append({
                "page_number": page_number,
                "bbox": item["stroke"]["bbox"],
                "strikethrough_text": item["text"],
                "reason": "One red replacement occurrence was matched to multiple strike lines; all conflicting replacement pairings were left for review.",
            })

    proposals: list[dict[str, Any]] = []
    consumed_red_keys: set[tuple[int, int]] = set()
    counters = {"strikethrough": 0, "replacement_text": 0}
    for item in provisional:
        parent, parent_reason = parent_matcher(
            item["text"], item["bbox"], parent_proposals, allow_spatial_response_match=False
        )
        if parent is None:
            review_items.append({
                "page_number": page_number,
                "text": item["text"],
                "bbox": item["bbox"],
                "reason": f"Strikethrough glyphs were detected, but semantic ownership was not unique: {parent_reason}",
            })
            continue

        replacement = item.get("replacement_match")
        replacement_parent = None
        replacement_parent_reason = ""
        if replacement:
            candidate = replacement["candidate"]
            replacement_parent, replacement_parent_reason = parent_matcher(
                candidate["text"], candidate["bbox"], parent_proposals,
                allow_spatial_response_match=True,
            )
            # Corrections are often printed in a separate small text block
            # immediately above the crossed word.  Permit a different parent
            # only after each occurrence independently resolves to exactly one
            # semantic owner and the replacement geometry already passes the
            # strict same-line overlap/vertical-gap checks above.
            if replacement_parent is None:
                review_items.append({
                    "page_number": page_number,
                    "bbox": item["stroke"]["bbox"],
                    "strikethrough_text": item["text"],
                    "replacement_text": candidate.get("text"),
                    "reason": "The replacement text did not map to one unique semantic owner; kept the simple strikethrough description.",
                })
                replacement = None

        counters["strikethrough"] += 1
        strike_actual = (
            _replacement_actual_text(item["text"], replacement["candidate"]["text"])
            if replacement else _strikethrough_actual_text(item["text"])
        )
        proposals.append({
            "element_id": f"p{page_number:04d}-actualtext-strikethrough-{counters['strikethrough']:03d}",
            "parent_proposal_id": str(parent["element_id"]),
            "page_number": int(page_number),
            "tag_role": "Span",
            "suggested_role": "Span",
            "activity_role": "strikethrough_replacement" if replacement else "strikethrough_response",
            "text": item["text"],
            "actual_text": strike_actual,
            "actual_text_source": "strikethrough",
            "bbox": list(item["bbox"]),
            "confidence": 0.97 if replacement else 0.95,
            "evidence": [
                "legacy_actual_text_tagger_v3_10_13_red_strikethrough_geometry",
                "native_pymupdf_texttrace_glyph_geometry",
                "mid_glyph_vertical_position_not_underline_baseline",
                "unique_semantic_parent_confirmed",
                "unique_red_replacement_geometry" if replacement else "no_replacement_pair_required",
            ],
            "review_required": False,
            "case_sensitive_mapping": True,
            "writer_split_required": True,
            "source_seqno": item["trace_seqno"],
            "trace_index": item["trace_index"],
            "glyph_indices": item["glyph_indices"],
            "strike_line_bbox": list(item["stroke"]["bbox"]),
            "parent_match_strategy": parent_reason,
        })

        if replacement:
            candidate = replacement["candidate"]
            replacement_parent = replacement_parent
            candidate_trace_index = int(candidate.get("trace_index", -1))
            candidate_line_index = int(candidate.get("line_index", 0))
            # The replacement's meaning is carried by the struck Span's
            # combined ActualText.  Suppress its separate painted occurrence
            # to avoid announcing the replacement twice.
            counters["replacement_text"] += 1
            proposals.append({
                "element_id": f"p{page_number:04d}-actualtext-replacement-{counters['replacement_text']:03d}",
                "parent_proposal_id": str(replacement_parent["element_id"]),
                "page_number": int(page_number),
                "tag_role": "Span",
                "suggested_role": "Span",
                "activity_role": "replacement_text_suppression",
                "text": str(candidate["text"]),
                "actual_text": " ",
                "actual_text_source": "replacement_text",
                "suppress_text": True,
                "bbox": list(candidate["bbox"]),
                "confidence": 0.97,
                "evidence": [
                    "replacement_included_in_crossed_text_actualtext",
                    "one_to_one_red_replacement_geometry",
                    "replacement_semantic_parent_independently_confirmed",
                ],
                "review_required": False,
                "case_sensitive_mapping": True,
                "writer_split_required": True,
                "source_seqno": candidate.get("seqno"),
                "trace_index": candidate_trace_index,
                "line_index": candidate_line_index,
                "parent_match_strategy": replacement_parent_reason,
            })
            consumed_red_keys.add((candidate_trace_index, candidate_line_index))

    summary = {
        "strikethrough_candidates": len(provisional),
        "strikethrough_proposals": counters["strikethrough"],
        "replacement_pairs": counters["replacement_text"],
        "replacement_candidates": sum(1 for item in red_text_candidates if is_red_or_pink(item.get("color"))),
        "review_required_candidates": len(review_items),
        "method": "red_vector_mid_glyph_crossing_plus_occurrence_geometry_v0.1",
        "policy": "Only unique mid-glyph strokes with unique text ownership are tagged; ambiguous correction relationships remain separate and reviewable.",
    }
    return proposals, {
        "summary": summary,
        "review_items": review_items,
        "handled_strikethrough_line_bboxes": [list(item["bbox"]) for item in strokes],
    }, consumed_red_keys
