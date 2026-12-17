"""Red/pink circle, oval and rounded-rectangle ActualText detection.

Adapted from Actual Text Tagger v3.10.13.  This module is proposal-only:
text must be physically enclosed by one native vector outline and must map to
one existing semantic owner before the PDF writer may create an ActualText Span.
"""
from __future__ import annotations

import re
import statistics
from typing import Any, Callable

import fitz

from .color_family import is_red_or_pink

_WORD_RE = re.compile(r"^[^\W\d_]+(?:['’\-][^\W\d_]+)*$", re.UNICODE)
_OPTION_RE = re.compile(r"^([A-Za-z])\.?$")


def _norm(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _rect(raw: Any) -> fitz.Rect | None:
    try:
        result = fitz.Rect(raw)
    except (TypeError, ValueError, RuntimeError):
        return None
    if result.is_empty or result.width <= 0 or result.height <= 0:
        return None
    return result


def _is_circle(drawing: dict[str, Any]) -> bool:
    if not is_red_or_pink(drawing.get("color")):
        return False
    rect = _rect(drawing.get("rect"))
    if rect is None:
        return False
    width, height = rect.width, rect.height
    if not (11.0 <= width <= 28.0 and 11.0 <= height <= 28.0):
        return False
    if abs(width - height) / max(width, height) > 0.22:
        return False
    items = drawing.get("items") or []
    return sum(1 for item in items if item and item[0] == "c") >= 4


def _is_rounded_rectangle(drawing: dict[str, Any]) -> bool:
    if not is_red_or_pink(drawing.get("color")):
        return False
    rect = _rect(drawing.get("rect"))
    if rect is None:
        return False
    width, height = rect.width, rect.height
    if not (12.0 <= width <= 260.0 and 8.0 <= height <= 42.0):
        return False
    ratio = width / max(height, 0.01)
    if not (0.65 <= ratio <= 18.0):
        return False
    items = drawing.get("items") or []
    kinds = [item[0] for item in items if item]
    if len(kinds) != 8 or kinds.count("c") != 4 or kinds.count("l") != 4:
        return False
    if kinds not in (["c", "l"] * 4, ["l", "c"] * 4):
        return False
    try:
        first, last = items[0][1], items[-1][-1]
        return abs(float(first.x) - float(last.x)) <= 1.2 and abs(float(first.y) - float(last.y)) <= 1.2
    except (AttributeError, IndexError, TypeError, ValueError):
        return False


def _is_oval(drawing: dict[str, Any]) -> bool:
    if not is_red_or_pink(drawing.get("color")):
        return False
    rect = _rect(drawing.get("rect"))
    if rect is None:
        return False
    width, height = rect.width, rect.height
    if not (18.0 <= width <= 300.0 and 10.0 <= height <= 60.0):
        return False
    ratio = width / max(height, 0.01)
    if not (1.18 <= ratio <= 14.0):
        return False
    try:
        if float(drawing.get("width") or 0.0) > 3.0:
            return False
    except (TypeError, ValueError):
        return False
    items = drawing.get("items") or []
    kinds = [item[0] for item in items if item]
    if not (4 <= len(kinds) <= 8) or any(kind != "c" for kind in kinds):
        return False
    try:
        first, last = items[0][1], items[-1][-1]
        return abs(float(first.x) - float(last.x)) <= 1.2 and abs(float(first.y) - float(last.y)) <= 1.2
    except (AttributeError, IndexError, TypeError, ValueError):
        return False


def _shape_kind(drawing: dict[str, Any]) -> str | None:
    # A near-circular answer mark must not be swallowed by the broader oval rule.
    if _is_circle(drawing):
        return "circle"
    if _is_rounded_rectangle(drawing):
        return "rounded_rectangle"
    if _is_oval(drawing):
        return "oval"
    return None


def _contained_visual_text(page: fitz.Page, enclosure: fitz.Rect) -> tuple[str | None, list[float] | None, str | None, list[int], list[tuple[int, int]]]:
    """Read one visual text row inside the outline, never by page text order.

    Characters are selected by their own glyph centres. This isolates one
    physical occurrence when identical words also appear elsewhere on the page.
    Multiple visual rows, overlapping duplicate glyph records or empty shapes
    are rejected for review rather than concatenated arbitrarily.
    """
    glyphs: list[tuple[str, fitz.Rect, int, int]] = []
    seen: set[tuple[Any, ...]] = set()
    traces = list(page.get_texttrace())
    for trace_index, trace in enumerate(traces):
        for glyph_index, glyph in enumerate(trace.get("chars", [])):
            if not glyph or len(glyph) < 4:
                continue
            try:
                codepoint = int(glyph[0])
                box = fitz.Rect(glyph[3])
            except (TypeError, ValueError, RuntimeError, IndexError, OverflowError):
                continue
            if not (0 <= codepoint <= 0x10FFFF) or box.is_empty:
                continue
            char = chr(codepoint)
            center = fitz.Point((box.x0 + box.x1) / 2.0, (box.y0 + box.y1) / 2.0)
            if not enclosure.contains(center):
                continue
            key = (char, round(box.x0, 2), round(box.y0, 2), round(box.x1, 2), round(box.y1, 2))
            if key in seen:
                continue
            seen.add(key)
            glyphs.append((char, box, trace_index, glyph_index))

    if not glyphs:
        return None, None, "The red/pink enclosure contains no selectable native text glyphs.", [], []

    # One horizontal text row is supported. A shape containing multiple lines
    # may be a diagram or grouped content and is intentionally sent to review.
    glyphs.sort(key=lambda item: ((item[1].y0 + item[1].y1) / 2.0, item[1].x0))
    rows: list[list[tuple[str, fitz.Rect, int, int]]] = []
    for item in glyphs:
        center_y = (item[1].y0 + item[1].y1) / 2.0
        target = None
        for row in reversed(rows[-3:]):
            row_centers = [(entry[1].y0 + entry[1].y1) / 2.0 for entry in row]
            if abs(center_y - statistics.median(row_centers)) <= 2.2:
                target = row
                break
        if target is None:
            rows.append([item])
        else:
            target.append(item)
    if len(rows) != 1:
        return None, None, "The enclosure contains more than one visual text row; no phrase was guessed.", sorted({g[2] for g in glyphs}), sorted({(g[2], g[3]) for g in glyphs})

    ordered = sorted(rows[0], key=lambda item: item[1].x0)
    heights = [item[1].height for item in ordered if not item[0].isspace() and item[1].height > 0]
    median_height = statistics.median(heights) if heights else 10.0
    inferred_space_gap = max(2.0, median_height * 0.20)
    parts: list[str] = []
    previous: tuple[str, fitz.Rect, int, int] | None = None
    for item in ordered:
        char, box, _trace_index, _glyph_index = item
        if char.isspace():
            if parts and parts[-1] != " ":
                parts.append(" ")
        else:
            if previous is not None and not previous[0].isspace() and box.x0 - previous[1].x1 > inferred_space_gap:
                if parts and parts[-1] != " ":
                    parts.append(" ")
            parts.append(char)
        previous = item

    text = re.sub(r"\s+", " ", "".join(parts)).strip()
    text_glyphs = [item for item in ordered if not item[0].isspace()]
    if not text or not text_glyphs:
        return None, None, "The enclosure text could not be reconstructed safely.", sorted({g[2] for g in glyphs}), sorted({(g[2], g[3]) for g in glyphs})
    bbox = [
        min(item[1].x0 for item in text_glyphs),
        min(item[1].y0 for item in text_glyphs),
        max(item[1].x1 for item in text_glyphs),
        max(item[1].y1 for item in text_glyphs),
    ]
    return text, bbox, None, sorted({g[2] for g in glyphs}), sorted({(g[2], g[3]) for g in glyphs})



def _contained_circle_word(page: fitz.Page, enclosure: fitz.Rect) -> tuple[str | None, list[float] | None, str | None, list[int], list[tuple[int, int]]]:
    """Identify one complete word/option label inside a small answer circle.

    A small circle's bounding box may overlap neighbouring characters even when
    it visually surrounds only one token. Use the word centre and word-box
    coverage, not every glyph centre in the circle, to avoid collecting pieces
    of adjacent words (for example, the tail of "Option" and the start of
    "selected" around a circled "a").
    """
    words: list[tuple[str, fitz.Rect]] = []
    try:
        for item in page.get_text("words"):
            if len(item) < 5:
                continue
            word_text = re.sub(r"\s+", " ", str(item[4])).strip()
            word_box = fitz.Rect(item[:4])
            if not word_text or word_box.is_empty:
                continue
            center = fitz.Point((word_box.x0 + word_box.x1) / 2.0, (word_box.y0 + word_box.y1) / 2.0)
            if not enclosure.contains(center):
                continue
            inter = word_box & enclosure
            coverage = inter.get_area() / max(word_box.get_area(), 0.01)
            if coverage >= 0.70:
                words.append((word_text, word_box))
    except Exception:
        return None, None, "The word-level text geometry inside the circle could not be read.", [], []

    # Same word and same geometry can be emitted more than once by a PDF layer.
    unique: dict[tuple[Any, ...], tuple[str, fitz.Rect]] = {}
    for text, box in words:
        key = (text, round(box.x0, 2), round(box.y0, 2), round(box.x1, 2), round(box.y1, 2))
        unique[key] = (text, box)
    words = list(unique.values())
    if len(words) != 1:
        return None, None, "The small circle did not enclose exactly one complete text token; no token was guessed.", [], []

    text, word_box = words[0]
    glyph_ids: list[tuple[int, int]] = []
    trace_ids: set[int] = set()
    for trace_index, trace in enumerate(page.get_texttrace()):
        for glyph_index, glyph in enumerate(trace.get("chars", [])):
            if not glyph or len(glyph) < 4:
                continue
            try:
                codepoint = int(glyph[0])
                glyph_box = fitz.Rect(glyph[3])
            except (TypeError, ValueError, RuntimeError, IndexError, OverflowError):
                continue
            if not (0 <= codepoint <= 0x10FFFF) or glyph_box.is_empty:
                continue
            center = fitz.Point((glyph_box.x0 + glyph_box.x1) / 2.0, (glyph_box.y0 + glyph_box.y1) / 2.0)
            if word_box.contains(center):
                glyph_ids.append((trace_index, glyph_index))
                trace_ids.add(trace_index)
    if not glyph_ids:
        return None, None, "The circled token has no native glyph-level occurrence mapping.", [], []
    bbox = [float(word_box.x0), float(word_box.y0), float(word_box.x1), float(word_box.y1)]
    return text, bbox, None, sorted(trace_ids), sorted(glyph_ids)

def _actual_text(kind: str, text: str) -> tuple[str | None, str | None]:
    clean = re.sub(r"\s+", " ", text).strip()
    if kind == "circle":
        option = _OPTION_RE.fullmatch(clean)
        if option:
            letter = option.group(1).lower()
            return f"Answer choice {letter} is circled", "circled_answer_choice"
        if _WORD_RE.fullmatch(clean) and len(clean) >= 2:
            return f"{clean} student's response {clean} is circled", "circled_word"
        return None, None
    if not clean:
        return None, None
    return f"{clean} student's response {clean} is circled", f"circled_{kind}"


def _find_shape_parent(
    text: str,
    bbox: list[float],
    proposals: list[dict[str, Any]],
    parent_matcher: Callable[..., tuple[dict[str, Any] | None, str]],
) -> tuple[dict[str, Any] | None, str]:
    parent, strategy = parent_matcher(text, bbox, proposals)
    if parent is not None:
        return parent, strategy

    # Answer-option letters are often isolated Lbl elements. Extend the same
    # exact-text + geometry rule only for that one-character circle case.
    if _OPTION_RE.fullmatch(text.strip()):
        matches: list[tuple[float, dict[str, Any]]] = []
        for row in proposals:
            if str(row.get("tag_role") or "") != "Lbl" or _norm(row.get("text")) not in {_norm(text), _norm(text.rstrip("."))}:
                continue
            try:
                parent_box = [float(value) for value in row.get("bbox", [])[:4]]
            except (TypeError, ValueError):
                continue
            if len(parent_box) != 4 or parent_box[2] <= parent_box[0] or parent_box[3] <= parent_box[1]:
                continue
            inter_w = max(0.0, min(bbox[2], parent_box[2]) - max(bbox[0], parent_box[0]))
            inter_h = max(0.0, min(bbox[3], parent_box[3]) - max(bbox[1], parent_box[1]))
            cover = inter_w * inter_h / max(0.01, (bbox[2] - bbox[0]) * (bbox[3] - bbox[1]))
            if cover >= 0.80:
                area_ratio = ((parent_box[2] - parent_box[0]) * (parent_box[3] - parent_box[1])) / max(
                    0.01, (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
                )
                matches.append((area_ratio, row))
        matches.sort(key=lambda item: item[0])
        if matches:
            if len(matches) > 1 and abs(matches[0][0] - matches[1][0]) <= max(0.08, matches[0][0] * 0.03):
                return None, "Multiple option-label owners were geometrically indistinguishable; no parent was guessed."
            return matches[0][1], "exact_option_label_geometry"
    return None, strategy


def detect_page_enclosure_proposals(
    page: fitz.Page,
    page_number: int,
    parent_proposals: list[dict[str, Any]],
    *,
    parent_matcher: Callable[..., tuple[dict[str, Any] | None, str]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Detect red/pink circles, ovals and rounded boxes around native text.

    Each enclosure can claim only one exact physical text occurrence. Two
    shapes around one occurrence, one shape around multiple rows, or multiple
    plausible parents are review-only.
    """
    candidates: list[dict[str, Any]] = []
    review: list[dict[str, Any]] = []
    drawings = list(page.get_drawings())
    for drawing_index, drawing in enumerate(drawings):
        kind = _shape_kind(drawing)
        if kind is None:
            continue
        rect = _rect(drawing.get("rect"))
        if rect is None:
            continue
        if kind == "circle":
            text, bbox, text_error, trace_indexes, glyph_ids = _contained_circle_word(page, rect)
        else:
            text, bbox, text_error, trace_indexes, glyph_ids = _contained_visual_text(page, rect)
        detail = {
            "page_number": int(page_number),
            "shape_type": kind,
            "bbox": [round(float(value), 2) for value in rect],
            "drawing_index": int(drawing_index),
            "drawing_seqno": int(drawing.get("seqno", -1)),
            "enclosed_text": text,
            "text_bbox": bbox,
            "trace_indices": trace_indexes,
            "glyph_ids": glyph_ids,
        }
        if text_error:
            review.append({**detail, "reason": text_error})
            continue
        actual_text, actual_kind = _actual_text(kind, text or "")
        if actual_text is None or actual_kind is None:
            review.append({
                **detail,
                "reason": "Circle ActualText is supported only for one option letter or one complete multi-character word; other content remains for review.",
            })
            continue
        if bbox is None:
            review.append({**detail, "reason": "Enclosed text has no valid glyph bounding box."})
            continue
        parent, match_strategy = _find_shape_parent(text or "", bbox, parent_proposals, parent_matcher)
        if parent is None:
            review.append({**detail, "reason": match_strategy})
            continue
        candidates.append({
            **detail,
            "text": text,
            "actual_text": actual_text,
            "actual_text_kind": actual_kind,
            "parent_proposal_id": str(parent.get("element_id") or ""),
            "parent_role": str(parent.get("tag_role") or ""),
            "parent_match_strategy": match_strategy,
            "confidence": 0.97 if match_strategy in {"text_and_geometry", "exact_option_label_geometry"} else 0.92,
        })

    # Enforce one-to-one ownership at the glyph level. Distinct shapes may
    # legitimately enclose different words in the same paragraph or even in
    # the same texttrace, so trace index and parent ID alone are not identities.
    # Only overlapping physical glyph sets constitute a collision.
    claimed: dict[Any, list[int]] = {}
    for index, item in enumerate(candidates):
        for value in item.get("glyph_ids") or []:
            claimed.setdefault(tuple(value), []).append(index)
        conflicted = {idx for indexes in claimed.values() if len(indexes) > 1 for idx in indexes}
        if conflicted:
            for index in sorted(conflicted):
                review.append({**candidates[index], "reason": "More than one red/pink enclosure competed for the same text occurrence or semantic owner; no shape ActualText was assigned."})
            candidates = [item for index, item in enumerate(candidates) if index not in conflicted]

    proposals: list[dict[str, Any]] = []
    source_counts: dict[str, int] = {}
    for candidate in candidates:
        source = f"{candidate['shape_type']}_enclosure"
        source_counts[source] = source_counts.get(source, 0) + 1
        proposals.append({
            "element_id": f"p{page_number:04d}-actualtext-{source}-{source_counts[source]:03d}",
            "parent_proposal_id": candidate["parent_proposal_id"],
            "page_number": int(page_number),
            "tag_role": "Span",
            "suggested_role": "Span",
            "activity_role": candidate["actual_text_kind"],
            "text": candidate["text"],
            "actual_text": candidate["actual_text"],
            "actual_text_source": source,
            "bbox": list(candidate["text_bbox"]),
            "confidence": float(candidate["confidence"]),
            "evidence": [
                "legacy_actual_text_tagger_v3_10_13_red_shape_geometry",
                "native_pymupdf_texttrace_glyph_centres_inside_enclosure",
                "unique_physical_text_occurrence",
                "existing_semantic_parent_confirmed",
                candidate["shape_type"],
            ],
            "review_required": False,
            "case_sensitive_mapping": True,
            "writer_split_required": True,
            "source_seqno": candidate.get("drawing_seqno"),
            "shape_bbox": candidate.get("bbox"),
            "shape_type": candidate["shape_type"],
            "parent_match_strategy": candidate["parent_match_strategy"],
        })

    summary = {
        "shape_candidates": sum(1 for drawing in drawings if _shape_kind(drawing) is not None),
        "circle_candidates": sum(1 for row in candidates if row["shape_type"] == "circle") + sum(1 for row in review if row.get("shape_type") == "circle"),
        "oval_candidates": sum(1 for row in candidates if row["shape_type"] == "oval") + sum(1 for row in review if row.get("shape_type") == "oval"),
        "rounded_rectangle_candidates": sum(1 for row in candidates if row["shape_type"] == "rounded_rectangle") + sum(1 for row in review if row.get("shape_type") == "rounded_rectangle"),
        "shape_proposals": len(proposals),
        "circle_proposals": sum(1 for row in proposals if row["actual_text_source"] == "circle_enclosure"),
        "oval_proposals": sum(1 for row in proposals if row["actual_text_source"] == "oval_enclosure"),
        "rounded_rectangle_proposals": sum(1 for row in proposals if row["actual_text_source"] == "rounded_rectangle_enclosure"),
        "review_required_candidates": len(review),
        "method": "legacy_red_shape_geometry_plus_native_texttrace_occurrence_mapping_v0.1",
        "policy": "One shape, one exact visual text occurrence, one semantic parent; ambiguous enclosures remain review-only.",
    }
    return proposals, {"summary": summary, "review_items": review}
