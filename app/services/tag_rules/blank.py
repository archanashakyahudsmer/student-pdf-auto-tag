from __future__ import annotations

"""Blank/response-space tagging rules.

This module owns response-space detection, answer/blank semantics, parent-context
selection, grouping of multi-line response areas, and inline paragraph linking.
It does not write PDF objects. The writer wraps the original line path or Form
XObject invocation so the visible source artwork is preserved.
"""

from typing import Any, Iterable
import re

MIN_LINE_WIDTH_PT = 14.0
MAX_LINE_HEIGHT_PT = 5.0
MIN_LINE_ASPECT = 6.0
MAX_LINE_PAGE_WIDTH_RATIO = 0.97
LINE_GROUP_GAP_PT = 32.0
LINE_X_TOLERANCE_PT = 8.0
MIN_LINE_WIDTH_FOR_GROUPING_PT = 220.0
MAX_PROMPT_CONTEXT_DISTANCE_PT = 280.0
PAGE_FURNITURE_TOP_RATIO = 0.065
PAGE_FURNITURE_BOTTOM_RATIO = 0.955
INLINE_VERTICAL_TOLERANCE_PT = 15.0
INLINE_HORIZONTAL_TOLERANCE_PT = 110.0


def _bbox(value: Any) -> list[float] | None:
    if not isinstance(value, (list, tuple)) or len(value) < 4:
        return None
    try:
        values = [float(v) for v in value[:4]]
    except (TypeError, ValueError):
        return None
    x0, y0, x1, y1 = values
    if x1 < x0:
        x0, x1 = x1, x0
    if y1 < y0:
        y0, y1 = y1, y0
    return [x0, y0, x1, y1]


def _area(box: Iterable[float]) -> float:
    x0, y0, x1, y1 = (float(v) for v in box)
    return max(0.0, x1 - x0) * max(0.0, y1 - y0)


def _intersection(a: Iterable[float], b: Iterable[float]) -> list[float] | None:
    ax0, ay0, ax1, ay1 = (float(v) for v in a)
    bx0, by0, bx1, by1 = (float(v) for v in b)
    result = [max(ax0, bx0), max(ay0, by0), min(ax1, bx1), min(ay1, by1)]
    if result[2] <= result[0] or result[3] <= result[1]:
        return None
    return result


def _intersection_over_smaller(a: Iterable[float], b: Iterable[float]) -> float:
    inter = _intersection(a, b)
    if inter is None:
        return 0.0
    smaller = min(_area(a), _area(b))
    return _area(inter) / smaller if smaller > 0 else 0.0


def _center(box: Iterable[float]) -> tuple[float, float]:
    x0, y0, x1, y1 = (float(v) for v in box)
    return ((x0 + x1) / 2.0, (y0 + y1) / 2.0)


def _proposal_text(row: dict[str, Any]) -> str:
    return re.sub(r"\s+", " ", str(row.get("text") or "")).strip()


def _proposal_bbox(row: dict[str, Any]) -> list[float] | None:
    return _bbox(row.get("bbox"))


def _rgb_saturation(color: Any) -> float:
    try:
        value = int(color)
    except (TypeError, ValueError):
        return 0.0
    red = ((value >> 16) & 255) / 255.0
    green = ((value >> 8) & 255) / 255.0
    blue = (value & 255) / 255.0
    high, low = max(red, green, blue), min(red, green, blue)
    return 0.0 if high <= 0 else (high - low) / high


def _page_text_spans(page: Any) -> list[dict[str, Any]]:
    """Extract every readable text span; answer color is evidence, not a gate.

    The supplied answer key uses both pink and gray answer text. Limiting the
    search to saturated colors misses legitimate answers such as ``sting``.
    A candidate is accepted only when the span geometrically overlaps a ruled
    response line, so ordinary prompt text nearby is not enough.
    """
    output: list[dict[str, Any]] = []
    try:
        raw = page.get_text("dict")
    except Exception:
        return output
    for block in raw.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                text = re.sub(r"\s+", " ", str(span.get("text") or "")).strip()
                box = _bbox(span.get("bbox"))
                if not text or box is None:
                    continue
                output.append({
                    "text": text,
                    "bbox": box,
                    "color": int(span.get("color", 0) or 0),
                    "saturation": _rgb_saturation(span.get("color", 0)),
                    "font": str(span.get("font") or ""),
                })
    return output


def _answer_span_for_line(line_bbox: list[float], text_spans: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the native text occurrence placed on a response underline.

    The matching underline is detection evidence only. The returned bbox is the
    exact native text-span bbox, so the resulting /Span wraps the word/answer,
    never the long underline rule itself.
    """
    matches: list[tuple[float, float, int, str, dict[str, Any]]] = []
    lx0, ly0, lx1, ly1 = line_bbox
    line_width = max(1.0, lx1 - lx0)
    line_y = (ly0 + ly1) / 2.0
    for span in text_spans:
        sb = span["bbox"]
        sx0, sy0, sx1, sy1 = sb
        span_width = max(1.0, sx1 - sx0)
        horizontal = max(0.0, min(lx1, sx1) - max(lx0, sx0))
        if horizontal < min(5.0, span_width * 0.45):
            continue
        # A single short word with a same-length stroke is usually a text
        # underline/strike-through. Multi-word answer strings can legitimately
        # fill nearly the entire ruled line (common in answer-key table cells).
        word_count = len(str(span.get("text") or "").split())
        if word_count <= 1 and line_width < span_width * 1.45:
            continue
        if word_count > 1 and line_width < span_width * 0.72:
            continue
        # A text span just below a ruled line can be an answer-key entry, but
        # text on the next wrapped line can also sit within 3 pt of the rule.
        vertical_gap = max(0.0, sy0 - line_y, line_y - sy1)
        if vertical_gap > 3.6:
            continue
        overlap_ratio = horizontal / span_width
        line_center = (lx0 + lx1) / 2.0
        text_center = (sx0 + sx1) / 2.0
        center_score = 1.0 - min(1.0, abs(text_center - line_center) / max(1.0, line_width / 2.0))
        if center_score < 0.28:
            continue
        color_score = float(span.get("saturation") or 0.0)
        matches.append((overlap_ratio, center_score, int(color_score * 1000), span["text"].strip(), span))
    if not matches:
        return None
    matches.sort(key=lambda row: row[:3], reverse=True)
    selected = dict(matches[0][4])
    selected["text"] = matches[0][3]
    selected["bbox"] = list(matches[0][4]["bbox"])
    return selected


def _answer_for_line(line_bbox: list[float], text_spans: list[dict[str, Any]]) -> str | None:
    """Compatibility wrapper returning only the selected answer text."""
    match = _answer_span_for_line(line_bbox, text_spans)
    return str(match.get("text") or "").strip() if match else None


def _looks_like_text_decoration(line_bbox: list[float], text_spans: list[dict[str, Any]]) -> bool:
    """Reject underline/strike-through strokes that merely decorate a word."""
    x0, y0, x1, y1 = line_bbox
    line_width = max(1.0, x1 - x0)
    line_y = (y0 + y1) / 2.0
    for span in text_spans:
        sx0, sy0, sx1, sy1 = span["bbox"]
        span_width = max(1.0, sx1 - sx0)
        horizontal = max(0.0, min(x1, sx1) - max(x0, sx0))
        if horizontal < min(5.0, span_width * 0.78):
            continue
        vertical_gap = max(0.0, sy0 - line_y, line_y - sy1)
        # A stroke with approximately the same horizontal footprint as the
        # adjacent text is usually a text underline/strikethrough, including
        # multi-word emphasis. Callers exempt real table-cell response lines.
        if vertical_gap <= 2.4 and line_width <= span_width * 1.45:
            return True
    return False


def _is_diagram_connector_or_arrow(page: Any, line_bbox: list[float]) -> bool:
    """Reject horizontal diagram strokes that OpenCV/native rules may see as blanks."""
    x0, y0, x1, y1 = line_bbox
    y = (y0 + y1) / 2.0
    try:
        drawings = page.get_drawings()
    except Exception:
        return False

    diagonal_joins: dict[str, list[float]] = {"left": [], "right": []}
    curve_boxes: list[list[float]] = []
    for drawing in drawings:
        rect = drawing.get("rect")
        if any(item and item[0] == "c" for item in drawing.get("items", [])) and rect is not None:
            rb = _bbox([rect.x0, rect.y0, rect.x1, rect.y1])
            if rb:
                curve_boxes.append(rb)
        if drawing.get("fill") is not None or drawing.get("type") not in {"s", "fs"}:
            continue
        for item in drawing.get("items", []):
            if not item or item[0] != "l" or len(item) < 3:
                continue
            p1, p2 = item[1], item[2]
            ax, ay, bx, by = float(p1.x), float(p1.y), float(p2.x), float(p2.y)
            # Ignore the candidate itself and all near-horizontal strokes.
            if abs(by - ay) < 1.5:
                continue
            angle = abs(__import__("math").degrees(__import__("math").atan2(by - ay, bx - ax)))
            angle = min(angle, 180.0 - angle)
            if not 18.0 <= angle <= 72.0:
                continue
            length = ((bx - ax) ** 2 + (by - ay) ** 2) ** 0.5
            if length > 28.0:
                continue
            for side, sx in (("left", x0), ("right", x1)):
                if (abs(ax - sx) <= 2.0 and abs(ay - y) <= 2.0) or (abs(bx - sx) <= 2.0 and abs(by - y) <= 2.0):
                    diagonal_joins[side].append(angle)

    # Two short diagonals joining the same endpoint form an arrow head.
    if any(len(values) >= 2 for values in diagonal_joins.values()):
        return True

    def endpoint_touches_curve(x: float) -> bool:
        for bx0, by0, bx1, by1 in curve_boxes:
            # A connector generally terminates at a curve/ellipse boundary.
            if bx0 - 2.5 <= x <= bx1 + 2.5 and by0 - 3.5 <= y <= by1 + 3.5:
                horizontal_edge = min(abs(x - bx0), abs(x - bx1)) <= 3.5
                vertical_span = by0 - 3.5 <= y <= by1 + 3.5
                if horizontal_edge and vertical_span:
                    return True
        return False

    return endpoint_touches_curve(x0) and endpoint_touches_curve(x1)


def _has_colored_text_decoration(page: Any, line_bbox: list[float], text_spans: list[dict[str, Any]]) -> bool:
    """Reject short colored strokes that underline emphasized answer prose."""
    x0, y0, x1, y1 = line_bbox
    line_width = max(1.0, x1 - x0)
    line_y = (y0 + y1) / 2.0
    try:
        drawings = page.get_drawings()
    except Exception:
        return False
    for drawing in drawings:
        stroke = drawing.get("color")
        if not stroke or len(stroke) < 3:
            continue
        try:
            red, green, blue = (float(stroke[i]) for i in range(3))
        except (TypeError, ValueError):
            continue
        high, low = max(red, green, blue), min(red, green, blue)
        saturation = (high - low) / high if high > 0 else 0.0
        if saturation < 0.55:
            continue
        rect = drawing.get("rect")
        if rect is None:
            continue
        db = _bbox([float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)])
        if db is None or abs(((db[1] + db[3]) / 2.0) - line_y) > 1.2:
            continue
        if abs((db[2] - db[0]) - line_width) > 3.0:
            continue
        for span in text_spans:
            if float(span.get("saturation") or 0.0) < 0.55:
                continue
            sb = span["bbox"]
            vertical_gap = max(0.0, sb[1] - line_y, line_y - sb[3])
            horizontal = max(0.0, min(x1, sb[2]) - max(x0, sb[0]))
            if vertical_gap <= 3.8 and horizontal >= line_width * 0.85:
                return True
    return False


def _is_line_like(box: list[float], page: Any) -> bool:
    x0, y0, x1, y1 = box
    width, height = x1 - x0, y1 - y0
    page_width, page_height = float(page.rect.width), float(page.rect.height)
    if width < MIN_LINE_WIDTH_PT or height <= 0 or height > MAX_LINE_HEIGHT_PT:
        return False
    if width / max(height, 0.1) < MIN_LINE_ASPECT:
        return False
    if width > page_width * MAX_LINE_PAGE_WIDTH_RATIO:
        return False
    if y1 <= page_height * PAGE_FURNITURE_TOP_RATIO or y0 >= page_height * PAGE_FURNITURE_BOTTOM_RATIO:
        return False
    return True


def _deduplicated_form_lines(page: Any) -> list[list[float]]:
    """Find thin long Form/image invocations used as writing rules."""
    unique: dict[tuple[int, int, int, int], list[float]] = {}
    try:
        infos = page.get_image_info(xrefs=True)
    except Exception:
        infos = []
    for info in infos:
        box = _bbox(info.get("bbox"))
        if box is None or not _is_line_like(box, page):
            continue
        key = tuple(round(value * 2) for value in box)
        unique.setdefault(key, box)
    return sorted(unique.values(), key=lambda b: (b[1], b[0]))


def _deduplicated_vector_lines(page: Any) -> list[list[float]]:
    """Find direct horizontal response strokes, excluding frames/table rules.

    A horizontal segment whose two endpoints meet vertical strokes at the
    same Y is almost always a box/table/frame edge rather than a response
    blank. Real response rules in the reference PDFs are free horizontal
    strokes and do not close a rectangular border.
    """
    unique: dict[tuple[int, int, int, int], list[float]] = {}
    try:
        drawings = page.get_drawings()
    except Exception:
        drawings = []

    verticals: list[tuple[float, float, float]] = []
    for drawing in drawings:
        if drawing.get("fill") is not None or drawing.get("type") not in {"s", "fs"}:
            continue
        for item in drawing.get("items", []):
            if not item or item[0] != "l" or len(item) < 3:
                continue
            p1, p2 = item[1], item[2]
            x0, y0, x1, y1 = float(p1.x), float(p1.y), float(p2.x), float(p2.y)
            if abs(x1 - x0) <= 0.7 and abs(y1 - y0) >= 8.0:
                verticals.append((x0, min(y0, y1), max(y0, y1)))

    for drawing in drawings:
        if drawing.get("fill") is not None or drawing.get("type") not in {"s", "fs"}:
            continue
        stroke = drawing.get("color")
        if stroke is None:
            continue
        try:
            width = max(0.35, float(drawing.get("width") or 0.5))
        except (TypeError, ValueError):
            width = 0.5
        for item in drawing.get("items", []):
            if not item or item[0] != "l" or len(item) < 3:
                continue
            p1, p2 = item[1], item[2]
            x0, y0, x1, y1 = float(p1.x), float(p1.y), float(p2.x), float(p2.y)
            if abs(y1 - y0) > 0.65 or abs(x1 - x0) < MIN_LINE_WIDTH_PT:
                continue
            left, right = sorted((x0, x1))
            y = (y0 + y1) / 2.0
            # Skip a segment if both endpoints are attached to a vertical edge
            # at the same horizontal level (table cell, frame, or text box).
            def vertical_meets(x: float) -> bool:
                return any(abs(vx - x) <= 3.0 and vy0 - 1.5 <= y <= vy1 + 1.5 for vx, vy0, vy1 in verticals)
            if vertical_meets(left) and vertical_meets(right):
                continue
            half = max(0.45, width / 2.0)
            box = [left, y - half, right, y + half]
            if not _is_line_like(box, page):
                continue
            key = tuple(round(value * 2) for value in box)
            unique.setdefault(key, box)
    return sorted(unique.values(), key=lambda b: (b[1], b[0]))


def _is_frame_or_panel_edge(page: Any, box: list[float]) -> bool:
    """Return True when a horizontal stroke is part of a box/panel frame."""
    x0, y0, x1, y1 = box
    y = (y0 + y1) / 2.0
    try:
        drawings = page.get_drawings()
    except Exception:
        drawings = []
    verticals: list[tuple[float, float, float]] = []
    filled_panels: list[list[float]] = []
    for drawing in drawings:
        rect = _bbox(list(drawing.get("rect", []))) if drawing.get("rect") is not None else None
        if drawing.get("fill") is not None and rect:
            if rect[2] - rect[0] >= 240.0 and rect[3] - rect[1] >= 24.0:
                filled_panels.append(rect)
        if drawing.get("fill") is not None or drawing.get("type") not in {"s", "fs"}:
            continue
        for item in drawing.get("items", []):
            if not item or item[0] != "l" or len(item) < 3:
                continue
            p1, p2 = item[1], item[2]
            vx0, vy0, vx1, vy1 = float(p1.x), float(p1.y), float(p2.x), float(p2.y)
            if abs(vx1 - vx0) <= 0.7 and abs(vy1 - vy0) >= 8.0:
                verticals.append((vx0, min(vy0, vy1), max(vy0, vy1)))
    def vertical_meets(x: float) -> bool:
        return any(abs(vx - x) <= 3.0 and vy0 - 1.5 <= y <= vy1 + 1.5 for vx, vy0, vy1 in verticals)
    if vertical_meets(x0) and vertical_meets(x1):
        return True
    # A single bottom rule inside a large filled panel (e.g. a phrase-bank
    # card with shadow) is a visual box edge, not a learner response line.
    for panel in filled_panels:
        if panel[0] - 2 <= x0 and x1 <= panel[2] + 2 and panel[1] - 2 <= y <= panel[3] + 2:
            return True
    return False


def _all_response_lines(page: Any) -> list[dict[str, Any]]:
    """Merge form-based and direct-vector response lines without duplicates."""
    result: list[dict[str, Any]] = []
    forms = _deduplicated_form_lines(page)
    vectors = _deduplicated_vector_lines(page)
    for box in forms:
        result.append({"bbox": box, "source": "form_blank_region", "requires_form_mapping": True})
    for box in vectors:
        if any(_intersection_over_smaller(box, item["bbox"]) >= 0.72 for item in result):
            continue
        result.append({"bbox": box, "source": "vector_blank_region", "requires_path_mapping": True})
    result.sort(key=lambda row: (row["bbox"][1], row["bbox"][0]))
    return result


def _inside_table_cell(box: list[float], proposals: list[dict[str, Any]]) -> dict[str, Any] | None:
    cx, cy = _center(box)
    cells = []
    for row in proposals:
        if str(row.get("tag_role")) not in {"TD", "TH"}:
            continue
        pb = _proposal_bbox(row)
        if pb and pb[0] - 1.5 <= cx <= pb[2] + 1.5 and pb[1] - 1.5 <= cy <= pb[3] + 1.5:
            cells.append((_area(pb), row))
    if not cells:
        return None
    cells.sort(key=lambda pair: pair[0])
    cell = cells[0][1]
    cb = _proposal_bbox(cell)
    if cb:
        width_ratio = (box[2] - box[0]) / max(1.0, cb[2] - cb[0])
        edge_distance = min(abs(box[1] - cb[1]), abs(box[3] - cb[3]))
        if width_ratio >= 0.80 and edge_distance <= 2.5:
            return None
    return cell


def _distance_to_box(point: tuple[float, float], box: list[float]) -> float:
    x, y = point
    x0, y0, x1, y1 = box
    dx = max(0.0, x0 - x, x - x1)
    dy = max(0.0, y0 - y, y - y1)
    return (dx * dx + dy * dy) ** 0.5


def _distance_between_boxes(a: list[float], b: list[float]) -> float:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    dx = max(0.0, bx0 - ax1, ax0 - bx1)
    dy = max(0.0, by0 - ay1, ay0 - by1)
    return (dx * dx + dy * dy) ** 0.5


def _nearest_prompt(box: list[float], proposals: list[dict[str, Any]], *, exclude_text: str | None = None) -> dict[str, Any] | None:
    """Find the nearest semantic owner using the line's nearest edge.

    Measuring from the line centre incorrectly prefers a distant instruction
    paragraph over the sentence immediately before an inline blank. Box-to-box
    distance correctly recognizes a rule that begins where the sentence ends.
    """
    excluded = re.sub(r"\s+", " ", str(exclude_text or "")).strip().casefold()
    candidates: list[tuple[float, float, dict[str, Any]]] = []
    priority = {"P": 0.0, "LBody": 1.2, "LI": 2.0, "Sect": 3.0, "TD": 0.2, "TH": 0.2}
    marker_only = re.compile(r"^(?:\d{1,3}[.)]?|[A-Za-z][.)])$")
    for row in proposals:
        role = str(row.get("tag_role") or "")
        if role not in priority:
            continue
        text = _proposal_text(row).casefold()
        if role == "P" and (marker_only.fullmatch(text.strip()) or text.startswith("©") or
                            text.startswith("extend worksheet") or text in {"learning", "lear n in g"}):
            continue
        if excluded and role == "P" and text == excluded:
            continue
        pb = _proposal_bbox(row)
        if pb is None:
            continue
        distance = _distance_between_boxes(box, pb)
        if distance <= MAX_PROMPT_CONTEXT_DISTANCE_PT:
            # P gets a preference when the rule is inline/baseline-adjacent;
            # container roles win naturally when the rule sits below the P.
            candidates.append((distance + priority[role], -float(row.get("confidence") or 0), row))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][2]


def _inline_paragraph_fragments(
    line_box: list[float], answer: str, proposals: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return P text fragments on the same visual line as a filled blank."""
    line_cx, line_cy = _center(line_box)
    answer_norm = re.sub(r"\s+", " ", answer).strip().casefold()
    candidates: list[tuple[float, float, dict[str, Any]]] = []
    for row in proposals:
        if str(row.get("tag_role") or "") != "P":
            continue
        row_text = _proposal_text(row)
        if not row_text or row_text.casefold() == answer_norm:
            continue
        pb = _proposal_bbox(row)
        if pb is None:
            continue
        py = (pb[1] + pb[3]) / 2.0
        vertical_gap = abs(py - line_cy)
        if vertical_gap > INLINE_VERTICAL_TOLERANCE_PT:
            continue
        if pb[2] <= line_box[0]:
            horizontal_gap = line_box[0] - pb[2]
        elif pb[0] >= line_box[2]:
            horizontal_gap = pb[0] - line_box[2]
        else:
            horizontal_gap = 0.0
        if horizontal_gap > INLINE_HORIZONTAL_TOLERANCE_PT:
            continue
        # Distance to the blank region, not merely distance to page center.
        candidates.append((vertical_gap, horizontal_gap, row))
    candidates.sort(key=lambda item: (item[0], item[1]))
    return [row for _v, _h, row in candidates[:4]]


def _bind_inline_paragraphs(line_box: list[float], answer: str, proposals: list[dict[str, Any]]) -> str | None:
    """Coalesce split text fragments around an inline blank into one P node.

    Some PDFs store the text before and after an answer blank as independent
    text objects. They still belong to one sentence/paragraph. The writer uses
    ``structure_element_id`` to attach their separate MCIDs to one P element.
    """
    fragments = _inline_paragraph_fragments(line_box, answer, proposals)
    if not fragments:
        return None
    # A list/table cell provides a stronger semantic boundary than mere visual
    # proximity. Do not merge fragments from different parents.
    parent_ids = {str(row.get("parent_proposal_id") or "") for row in fragments}
    if len(parent_ids) > 1:
        return None
    canonical = str(fragments[0].get("structure_element_id") or fragments[0].get("element_id") or "")
    if not canonical:
        return None
    for row in fragments:
        row["structure_element_id"] = canonical
        row["paragraph_joined_by_blank"] = True
    # Prefer the fragment immediately before the response slot as the parent
    # proposal reference. Its element ID remains stable for ParentTree lookup.
    left = [row for row in fragments if (_proposal_bbox(row) or [0, 0, 0, 0])[2] <= line_box[0] + 4]
    if left:
        left.sort(key=lambda row: abs((_proposal_bbox(row) or [0, 0, 0, 0])[2] - line_box[0]))
        return str(left[0].get("element_id") or "") or None
    return str(fragments[0].get("element_id") or "") or None


def _nested_question_response_body(
    box: list[float], proposals: list[dict[str, Any]],
) -> str | None:
    """Assign a writing rule to the nearest nested numbered-question LBody.

    An outer exercise LBody can geometrically cover the entire question area.
    That broad parent must not win over the individual question whose answer
    space lies immediately below it. Only explicitly marked
    ``nested_question_list`` items participate, and the next question provides
    a hard lower boundary for the current question's response area.
    """
    by_id = {str(row.get("element_id") or ""): row for row in proposals if row.get("element_id")}
    candidates: list[tuple[float, str]] = []
    line_top = float(box[1])
    line_x0, line_x1 = float(box[0]), float(box[2])

    question_rows: dict[str, list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]]] = {}
    for paragraph in proposals:
        if paragraph.get("tag_role") != "P" or paragraph.get("activity_role") != "list_body_paragraph":
            continue
        body = by_id.get(str(paragraph.get("parent_proposal_id") or ""))
        if body is None or body.get("tag_role") != "LBody":
            continue
        item = by_id.get(str(body.get("parent_proposal_id") or ""))
        if item is None or item.get("tag_role") != "LI":
            continue
        list_node = by_id.get(str(item.get("parent_proposal_id") or ""))
        if list_node is None or list_node.get("tag_role") != "L" or list_node.get("activity_role") != "nested_question_list":
            continue
        list_id = str(list_node.get("element_id") or "")
        question_rows.setdefault(list_id, []).append((paragraph, body, item))

    for rows in question_rows.values():
        rows.sort(key=lambda triple: (_proposal_bbox(triple[0]) or [0, 0, 0, 0])[1])
        for index, (paragraph, body, _item) in enumerate(rows):
            prompt_box = _proposal_bbox(paragraph)
            if prompt_box is None:
                continue
            # A response rule must be below its question, not inline with or
            # above the text. It must also share a meaningful horizontal span.
            vertical_gap = line_top - float(prompt_box[3])
            if vertical_gap < -2.0 or vertical_gap > 200.0:
                continue
            overlap_width = max(0.0, min(line_x1, prompt_box[2]) - max(line_x0, prompt_box[0]))
            prompt_width = max(1.0, float(prompt_box[2]) - float(prompt_box[0]))
            if overlap_width / prompt_width < 0.35:
                continue
            if index + 1 < len(rows):
                next_box = _proposal_bbox(rows[index + 1][0])
                if next_box is not None and line_top >= float(next_box[1]) - 1.0:
                    continue
            candidates.append((vertical_gap, str(body.get("element_id") or "")))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1] or None


def _resolve_parent(
    box: list[float], proposals: list[dict[str, Any]], *, filled: bool, answer: str | None = None,
) -> str | None:
    """Return the correct P/LBody/cell parent proposal for a blank.

    A blank is a child of P only when it is inline with that paragraph's text.
    Otherwise it belongs directly to its LBody or table cell. This prevents a
    nearby instruction paragraph from owning a separate response-writing area.
    """
    cell = _inside_table_cell(box, proposals)
    if cell is not None:
        cell_id = str(cell.get("element_id") or "")
        cell_paragraphs = [
            row for row in proposals
            if row.get("tag_role") == "P"
            and str(row.get("parent_proposal_id") or "") == cell_id
            and _proposal_bbox(row)
            and (_proposal_text(row).casefold() != str(answer or "").casefold() or not filled)
        ]
        inline_parent = _bind_inline_paragraphs(box, answer or "", cell_paragraphs)
        if inline_parent:
            return inline_parent
        if filled:
            overlapping = [
                row for row in cell_paragraphs
                if _intersection_over_smaller(box, _proposal_bbox(row)) >= 0.12
            ]
            if overlapping:
                return str(overlapping[0].get("element_id") or cell_id)
        return cell_id

    # Empty blanks can also split an inline sentence into before/after text
    # fragments. Bind those fragments to one P just as we do for answer-filled
    # blanks, while keeping separate list items/table cells isolated.
    inline_parent = _bind_inline_paragraphs(box, answer or "", proposals)
    if inline_parent:
        return inline_parent

    nested_question_body = _nested_question_response_body(box, proposals)
    if nested_question_body:
        return nested_question_body

    prompt = _nearest_prompt(box, proposals, exclude_text=answer if filled else None)
    if prompt is None:
        return None
    role = str(prompt.get("tag_role") or "")
    prompt_id = str(prompt.get("element_id") or "")
    if role == "P":
        if filled:
            return prompt_id
        parent_id = str(prompt.get("parent_proposal_id") or "")
        parent = next((r for r in proposals if str(r.get("element_id") or "") == parent_id), None)
        if parent and str(parent.get("tag_role") or "") == "LBody":
            pb = _proposal_bbox(prompt)
            if pb and box[1] >= pb[3] - 1.0:
                return parent_id
        return prompt_id
    if role == "LBody":
        return prompt_id
    if role == "LI":
        body_id = prompt_id + "-body"
        if any(str(r.get("element_id") or "") == body_id for r in proposals):
            return body_id
    return prompt_id


def _proposal_index(proposals: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(row.get("element_id")): row for row in proposals if row.get("element_id")}


def _semantic_owner_id(parent_id: str | None, proposals: list[dict[str, Any]]) -> str | None:
    """Normalize P/LBody ancestry to the owning LBody or table cell."""
    by_id = _proposal_index(proposals)
    current = by_id.get(str(parent_id or ""))
    visited: set[str] = set()
    while current is not None:
        current_id = str(current.get("element_id") or "")
        if current_id in visited:
            break
        visited.add(current_id)
        role = str(current.get("tag_role") or "")
        if role in {"LBody", "TD", "TH"}:
            return current_id
        parent = str(current.get("parent_proposal_id") or "")
        current = by_id.get(parent)
    return str(parent_id) if parent_id else None


def _should_break_between_lines(
    previous: dict[str, Any], current: dict[str, Any], proposals: list[dict[str, Any]],
) -> bool:
    prev_box, curr_box = previous["bbox"], current["bbox"]
    gap = curr_box[1] - prev_box[3]
    if gap < -1.0 or gap > LINE_GROUP_GAP_PT:
        return True
    for row in proposals:
        if str(row.get("tag_role") or "") not in {"P", "LI"}:
            continue
        pb = _proposal_bbox(row)
        if pb is None:
            continue
        # An intervening paragraph/item marks a new response target. Ignore
        # the prompt that directly overlaps either response-rule baseline.
        wholly_between = pb[1] >= prev_box[3] - 1.0 and pb[3] <= curr_box[1] + 1.0
        overlaps_rule_y = not (pb[3] < prev_box[1] - 2.0 or pb[1] > curr_box[3] + 2.0)
        if wholly_between and not overlaps_rule_y:
            return True
    return False


def _union(boxes: list[list[float]]) -> list[float]:
    return [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)]


def _make_blank_proposal(
    *, page_number: int, index: int, member_rows: list[dict[str, Any]], parent_id: str | None,
) -> dict[str, Any]:
    member_boxes = [
        list(row.get("response_line_bbox") or row["bbox"])
        for row in member_rows
    ]
    answer_text = member_rows[0].get("answer") if len(member_rows) == 1 else None
    answer_boxes = [
        list(row["answer_bbox"])
        for row in member_rows
        if row.get("answer_bbox") and len(row["answer_bbox"]) >= 4
    ]
    # A filled response is text, not a blank line. Its Span geometry must be
    # the native glyph bbox; retain the original underline only as evidence.
    box = _union(answer_boxes) if answer_text and answer_boxes else _union(member_boxes)
    actual_text = f"Blank student's response is {answer_text}" if answer_text else "Blank"
    sources = {str(row.get("source") or "") for row in member_rows}
    source = next(iter(sources)) if len(sources) == 1 else "mixed_blank_region"
    proposal = {
        "element_id": f"p{page_number:04d}-blank-span-{index:03d}",
        "page_number": page_number,
        "tag_role": "Span",
        "suggested_role": "Span",
        "activity_role": "blank_response",
        "semantic_category": "blank_response",
        "visual_kind": "blank_form_area" if len(member_rows) > 1 else "blank_form_line",
        "text": answer_text or "Blank",
        "actual_text": actual_text,
        "answer_text": answer_text,
        "bbox": box,
        "member_bboxes": member_boxes,
        "answer_text_bbox": box if answer_text else None,
        "response_line_bboxes": member_boxes,
        "member_sources": [str(row.get("source") or "") for row in member_rows],
        "confidence": 0.94 if answer_text else (0.92 if len(member_rows) > 1 else 0.84),
        "evidence": ["thin_horizontal_response_rule", "original_pdf_line_geometry", "blank_context_assignment"],
        "detection_source": source,
        "requires_form_mapping": any(row.get("requires_form_mapping") for row in member_rows),
        "requires_path_mapping": any(row.get("requires_path_mapping") for row in member_rows),
        "review_required": True,
    }
    if parent_id:
        proposal["parent_proposal_id"] = parent_id
    return proposal


def reconcile_detached_answer_text_ownership(
    content_proposals: list[dict[str, Any]],
    blank_proposals: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Move detached filled-answer text into its coordinate-matched blank Span.

    Some worksheet PDFs draw the answer over a response rule but emit the word
    as a separate text block, often before the numbered question in extraction
    order. The list parser may initially place that short P in the outer
    exercise LBody. When a filled blank Span is already owned by a question P
    inside a nested numbered-question list, use exact answer text plus overlap
    with that Span's native response-rule geometry to transfer the occurrence
    to the answer Span. The rule member boxes stay unchanged for vector mapping.
    """
    by_id = {
        str(row.get("element_id") or ""): row
        for row in [*content_proposals, *blank_proposals]
        if row.get("element_id")
    }

    def list_root_for_paragraph(paragraph_id: str) -> str | None:
        paragraph = by_id.get(paragraph_id)
        if paragraph is None or paragraph.get("tag_role") != "P":
            return None
        current_id = str(paragraph.get("parent_proposal_id") or "")
        visited: set[str] = set()
        while current_id and current_id not in visited:
            visited.add(current_id)
            current = by_id.get(current_id)
            if current is None:
                return None
            if current.get("tag_role") == "L":
                return current_id
            current_id = str(current.get("parent_proposal_id") or "")
        return None

    def is_nested_question_paragraph(paragraph_id: str) -> bool:
        paragraph = by_id.get(paragraph_id)
        body = by_id.get(str(paragraph.get("parent_proposal_id") or "")) if paragraph else None
        item = by_id.get(str(body.get("parent_proposal_id") or "")) if body else None
        list_node = by_id.get(str(item.get("parent_proposal_id") or "")) if item else None
        return bool(
            body and body.get("tag_role") == "LBody"
            and item and item.get("tag_role") == "LI"
            and list_node and list_node.get("tag_role") == "L"
            and list_node.get("activity_role") == "nested_question_list"
        )

    paragraphs = [
        row for row in content_proposals
        if row.get("tag_role") == "P"
        and row.get("activity_role") == "list_body_paragraph"
        and _proposal_text(row)
    ]
    consumed_ids: set[str] = set()
    reconciled = 0
    ambiguous = 0

    def normalize(value: Any) -> str:
        return re.sub(r"\s+", " ", str(value or "")).strip().casefold()

    for blank_row in blank_proposals:
        answer = normalize(blank_row.get("answer_text"))
        if not answer or blank_row.get("activity_role") != "blank_response":
            continue
        owner_id = str(blank_row.get("parent_proposal_id") or "")
        owner_list_root = list_root_for_paragraph(owner_id)
        owner_is_nested_question = is_nested_question_paragraph(owner_id)
        # Preserve the established nested-question path. For ordinary numbered
        # activity lists, allow a detached answer P from an adjacent LI only
        # when both proposals resolve to the same L and the answer glyphs
        # overlap the exact response-rule geometry.
        if not owner_is_nested_question and not owner_list_root:
            continue
        line_boxes = [
            box for box in (blank_row.get("member_bboxes") or [blank_row.get("bbox")])
            if isinstance(box, (tuple, list)) and len(box) >= 4
        ]
        if not line_boxes:
            continue

        ranked: list[tuple[float, float, dict[str, Any], list[float]]] = []
        for paragraph in paragraphs:
            proposal_id = str(paragraph.get("element_id") or "")
            if not proposal_id or proposal_id in consumed_ids or normalize(_proposal_text(paragraph)) != answer:
                continue
            if not owner_is_nested_question and list_root_for_paragraph(proposal_id) != owner_list_root:
                continue
            pbox = _proposal_bbox(paragraph)
            if pbox is None:
                continue
            for raw_line_box in line_boxes:
                line_box = [float(value) for value in raw_line_box[:4]]
                horizontal_overlap = max(0.0, min(pbox[2], line_box[2]) - max(pbox[0], line_box[0]))
                paragraph_width = max(1.0, pbox[2] - pbox[0])
                overlap_ratio = horizontal_overlap / paragraph_width
                vertical_gap = max(0.0, line_box[1] - pbox[3], pbox[1] - line_box[3])
                if overlap_ratio < 0.72 or vertical_gap > 10.0:
                    continue
                ranked.append((vertical_gap, -overlap_ratio, paragraph, pbox))

        if not ranked:
            continue
        ranked.sort(key=lambda item: (item[0], item[1]))
        best = ranked[0]
        # If two visually identical answer fragments are equally close to the
        # same response rule, retain both as reviewable paragraphs; do not pick
        # an arbitrary global text match.
        if len(ranked) > 1 and abs(ranked[1][0] - best[0]) < 0.5 and abs(ranked[1][1] - best[1]) < 0.01:
            ambiguous += 1
            continue

        paragraph = best[2]
        paragraph_box = best[3]
        blank_box = _proposal_bbox(blank_row)
        if blank_box is None:
            continue
        blank_row["bbox"] = _union([blank_box, paragraph_box])
        blank_row["answer_text_bbox"] = paragraph_box
        blank_row["answer_text_source_proposal_id"] = str(paragraph.get("element_id") or "")
        blank_row["evidence"] = list(blank_row.get("evidence") or []) + [
            "detached_answer_text_matched_by_exact_text_and_response_rule_coordinates",
            "answer_text_occurrence_transferred_to_blank_span",
        ]
        consumed_ids.add(str(paragraph.get("element_id") or ""))
        reconciled += 1

    remaining = [
        row for row in content_proposals
        if str(row.get("element_id") or "") not in consumed_ids
    ]
    return remaining, {
        "detached_answer_paragraphs_reconciled": reconciled,
        "ambiguous_detached_answer_matches_reviewed": ambiguous,
    }


def _dedupe_lines(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    for row in sorted(lines, key=lambda item: (item["bbox"][1], item["bbox"][0], -_area(item["bbox"]))):
        if any(_intersection_over_smaller(row["bbox"], previous["bbox"]) >= 0.82 for previous in kept):
            continue
        kept.append(row)
    return kept


def _missing_prompt_context_proposals(
    page: Any, page_number: int, lines: list[dict[str, Any]], proposals: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Create a P proposal only for real nearby prompt text missing from rules.

    This is a conservative fallback for layouts where the paragraph/list rule
    failed to emit a prompt (for example, the second and third question on a
    worksheet page). It never creates a P for a blank line itself.
    """
    if not lines:
        return []
    try:
        page_dict = page.get_text("dict", sort=True)
    except Exception:
        return []
    existing_p = [row for row in proposals if row.get("tag_role") == "P" and _proposal_bbox(row)]
    created: list[dict[str, Any]] = []
    page_h = float(page.rect.height)
    for block_index, block in enumerate(page_dict.get("blocks", []), start=1):
        if block.get("type") != 0 or not block.get("lines"):
            continue
        box = _bbox(block.get("bbox"))
        if box is None or box[1] < page_h * 0.08 or box[3] > page_h * 0.94:
            continue
        pieces: list[str] = []
        for line in block.get("lines", []):
            text = "".join(str(span.get("text") or "") for span in line.get("spans", [])).strip()
            if text:
                pieces.append(text)
        text = re.sub(r"\s+", " ", " ".join(pieces)).strip()
        if len(text) < 18:
            continue
        # Only add text blocks that are close to at least one response field.
        nearby_line = min((_distance_between_boxes(box, row["bbox"]) for row in lines), default=9999.0)
        if nearby_line > 155.0:
            continue
        already_covered = False
        for row in existing_p + created:
            pb = _proposal_bbox(row)
            if pb and (_intersection_over_smaller(box, pb) >= 0.48 or
                       _proposal_text(row).casefold() in text.casefold() and len(_proposal_text(row)) >= 18):
                already_covered = True
                break
        if already_covered:
            continue
        # Require a question/instruction-like text block, not arbitrary text
        # near a writing area (e.g. body passage above it).
        if not (text.endswith(("?", ".", ":")) or re.match(r"^\d+[.)]\s+", text)):
            continue
        created.append({
            "element_id": f"p{page_number:04d}-blank-context-p-{block_index:03d}",
            "page_number": page_number,
            "tag_role": "P",
            "suggested_role": "P",
            "activity_role": "blank_prompt_context",
            "text": text,
            "bbox": box,
            "confidence": 0.78,
            "evidence": ["native_pdf_text_block", "nearby_response_area", "missing_prompt_fallback"],
            "review_required": True,
        })
    return created


def _inherit_line_parent(
    line: dict[str, Any], accepted: list[dict[str, Any]], proposals: list[dict[str, Any]],
) -> str | None:
    """Propagate the owner through a continuous multi-line response field."""
    box = line["bbox"]
    for previous in reversed(accepted):
        pb = previous["bbox"]
        gap = box[1] - pb[3]
        if gap < -1.0 or gap > LINE_GROUP_GAP_PT:
            continue
        if _should_break_between_lines(previous, line, proposals):
            continue
        same_right_edge = abs(box[2] - pb[2]) <= 10.0
        same_left_edge = abs(box[0] - pb[0]) <= 10.0
        previous_width = max(0.0, pb[2] - pb[0])
        current_width = max(0.0, box[2] - box[0])
        if same_left_edge and same_right_edge:
            return previous.get("parent_id")
        # Common worksheet pattern: the first response line begins at the end
        # of a sentence, then the writing area continues with a full-width line.
        # Only propagate from a clearly partial line to a following full-width
        # line; never do the reverse (which would merge adjacent list items).
        if same_right_edge and previous_width < current_width * 0.80 and current_width >= MIN_LINE_WIDTH_FOR_GROUPING_PT:
            return previous.get("parent_id")
        # A response may start at the end of a sentence then continue on a
        # full-width line below. Inherit if both lines belong to the same LI /
        # LBody / table-cell owner, even if the first line has a shorter width.
        if _semantic_owner_id(previous.get("parent_id"), proposals) == _semantic_owner_id(line.get("parent_id"), proposals):
            return previous.get("parent_id")
    return None


def detect_blank_proposals(
    page: Any, page_number: int, existing_proposals: list[dict[str, Any]], *,
    table_bboxes: list[list[float]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Detect meaningful blank/response lines and assign their semantic parent.

    Each logical writing area becomes one Span; multiple source rules are kept
    as multiple marked-content references on that one Span. Short numbered
    answer lines remain independent blank Spans. Table/frame borders and
    text-decoration strokes are not response blanks.
    """
    lines = _dedupe_lines(_all_response_lines(page))
    text_spans = _page_text_spans(page)
    decorative_rejected = 0
    filtered_lines: list[dict[str, Any]] = []
    for row in lines:
        box = row["bbox"]
        # If the line belongs to a real table cell, same-width text/line
        # overlap may be an answer written on a response rule, not decoration.
        cell_context = _inside_table_cell(box, existing_proposals)
        text_decoration = _looks_like_text_decoration(box, text_spans) and cell_context is None
        if text_decoration or _has_colored_text_decoration(page, box, text_spans) or _is_diagram_connector_or_arrow(page, box):
            decorative_rejected += 1
            continue
        filtered_lines.append(row)
    lines = filtered_lines

    context_proposals = _missing_prompt_context_proposals(page, page_number, lines, existing_proposals)
    working_proposals = [*existing_proposals, *context_proposals]
    accepted: list[dict[str, Any]] = []
    excluded_table = 0
    excluded_context = 0
    for line in lines:
        line_box = line["bbox"]
        if _is_frame_or_panel_edge(page, line_box):
            excluded_table += 1
            continue
        if table_bboxes and any(_intersection_over_smaller(line_box, tb) > 0.65 for tb in table_bboxes if _bbox(tb)):
            cell = _inside_table_cell(line_box, working_proposals)
            if cell is None:
                excluded_table += 1
                continue
        answer_span = _answer_span_for_line(line_box, text_spans)
        answer = str(answer_span.get("text") or "").strip() if answer_span else None
        cell = _inside_table_cell(line_box, working_proposals)
        if cell is not None and answer:
            # Answer-key chart cells frequently wrap the visible response over
            # two lines. Use the complete cell text for ActualText, removing
            # exercise/order markers that are not part of the answer.
            cell_text = _proposal_text(cell)
            cell_answer = re.sub(r"(?<!\w)\d{1,3}[.)]\s*", " ", cell_text)
            cell_answer = re.sub(r"\s+", " ", cell_answer).strip()
            if len(cell_answer) >= len(answer) and len(cell_answer.split()) >= 2:
                answer = cell_answer
        inherited_parent = None if answer else _inherit_line_parent(line, accepted, working_proposals)
        parent_id = inherited_parent or _resolve_parent(line_box, working_proposals, filled=bool(answer), answer=answer)
        prompt = _nearest_prompt(line_box, working_proposals, exclude_text=answer if answer else None)
        if parent_id is None and prompt is not None:
            parent_id = str(prompt.get("element_id") or "") or None
        if parent_id is None:
            excluded_context += 1
            continue
        accepted.append({
            **line,
            "parent_id": parent_id,
            "answer": answer,
            # Keep the source rule for line ownership/vector evidence, but
            # separately retain the text geometry for the actual child Span.
            "response_line_bbox": list(line_box),
            "answer_bbox": list(answer_span["bbox"]) if answer_span else None,
        })

    filled_rows = [row for row in accepted if row["answer"]]
    empty_rows = [row for row in accepted if not row["answer"]]
    output: list[dict[str, Any]] = list(context_proposals)
    for row in filled_rows:
        output.append(_make_blank_proposal(
            page_number=page_number, index=len(output) + 1,
            member_rows=[row], parent_id=row["parent_id"],
        ))

    empty_rows.sort(key=lambda row: (row["bbox"][1], row["bbox"][0]))
    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for row in empty_rows:
        if current:
            previous = current[-1]
            prev_box, curr_box = previous["bbox"], row["bbox"]
            gap = curr_box[1] - prev_box[3]
            same_owner = _semantic_owner_id(previous["parent_id"], working_proposals) == _semantic_owner_id(row["parent_id"], working_proposals)
            same_edges = (
                abs(prev_box[0] - curr_box[0]) <= LINE_X_TOLERANCE_PT
                and abs(prev_box[2] - curr_box[2]) <= max(
                    LINE_X_TOLERANCE_PT,
                    0.025 * max(prev_box[2] - prev_box[0], curr_box[2] - curr_box[0]),
                )
            )
            same_right_edge = abs(prev_box[2] - curr_box[2]) <= 10.0
            is_short_answer_line = (prev_box[2] - prev_box[0]) < MIN_LINE_WIDTH_FOR_GROUPING_PT or (curr_box[2] - curr_box[0]) < MIN_LINE_WIDTH_FOR_GROUPING_PT
            continuation = same_owner and gap <= LINE_GROUP_GAP_PT and same_right_edge and not is_short_answer_line
            aligned_group = same_edges and same_owner and not is_short_answer_line
            if not ((aligned_group or continuation) and not _should_break_between_lines(previous, row, working_proposals)):
                groups.append(current)
                current = []
            else:
                # All visual lines in one logical response use the owner of
                # the first line, preserving P/LBody/TD context consistently.
                row["parent_id"] = current[0]["parent_id"]
        current.append(row)
    if current:
        groups.append(current)

    for group in groups:
        output.append(_make_blank_proposal(
            page_number=page_number, index=len(output) + 1,
            member_rows=group, parent_id=group[0]["parent_id"],
        ))

    # Empty table cells become blank Spans only when nearby worksheet wording
    # indicates that the table is an exercise/response chart. Some genuine
    # response charts say "Fill in the chart"; others use prompts such as
    # "How many have you seen before?" while leaving cells for the learner.
    # A spare layout cell in an ordinary data table is not enough evidence.
    cell_blank_count = 0
    explicit_table_instruction = re.compile(
        r"\b(?:fill in|complete|write in|add to)\b.{0,80}\b(?:chart|table|grid)\b", re.I
    )
    indirect_response_chart_instruction = re.compile(
        r"\bhow many (?:of (?:these|them) )?have you seen before\b"
        r"|\blook at the words related to\b.{0,100}\bhow many\b"
        r"|\badd (?:them|additional forms|more forms)\b.{0,60}\b(?:chart|table|grid)\b",
        re.I,
    )
    table_rows = [row for row in working_proposals if row.get("tag_role") == "Table"]
    for table_row in table_rows:
        tb = _proposal_bbox(table_row)
        if not tb:
            continue
        instructions = []
        for row in working_proposals:
            if row.get("tag_role") != "P":
                continue
            prompt_box = _proposal_bbox(row)
            if prompt_box is None or prompt_box[3] > tb[1] + 10.0 or tb[1] - prompt_box[3] > 180.0:
                continue
            text = _proposal_text(row)
            if explicit_table_instruction.search(text):
                instructions.append((row, "explicit_fill_chart_instruction"))
            elif indirect_response_chart_instruction.search(text):
                instructions.append((row, "partial_response_chart_instruction"))
        if not instructions:
            continue
        # Prefer the closest qualifying instruction above this table. The
        # evidence class remains attached to the Span for later QA/reporting.
        instruction, instruction_evidence = min(
            instructions,
            key=lambda pair: tb[1] - (_proposal_bbox(pair[0]) or tb)[3],
        )
        parent_row_ids = {
            str(x.get("element_id") or "")
            for x in working_proposals
            if x.get("tag_role") == "TR" and x.get("parent_proposal_id") == table_row.get("element_id")
        }
        cells = [
            row for row in working_proposals
            if row.get("tag_role") == "TD" and row.get("parent_proposal_id") in parent_row_ids
        ]
        populated_cells = sum(1 for cell in cells if _proposal_text(cell))
        empty_cells = [cell for cell in cells if not _proposal_text(cell)]
        if populated_cells < 2 or not empty_cells:
            continue
        for cell in empty_cells:
            cb = _proposal_bbox(cell)
            if not cb or cb[2] - cb[0] < 12.0 or cb[3] - cb[1] < 8.0:
                continue
            if any(row.get("parent_proposal_id") == cell.get("element_id") and row.get("tag_role") == "Span" for row in output):
                continue
            output.append({
                "element_id": f"p{page_number:04d}-blank-cell-{cell.get('element_id')}",
                "page_number": page_number,
                "tag_role": "Span", "suggested_role": "Span",
                "activity_role": "blank_response", "semantic_category": "blank_response",
                "visual_kind": "blank_table_cell", "text": "Blank",
                "actual_text": "Blank for student response", "answer_text": None,
                "bbox": [cb[0] + 2.0, cb[1] + 2.0, cb[2] - 2.0, cb[3] - 2.0],
                "parent_proposal_id": cell.get("element_id"),
                "confidence": 0.76 if instruction_evidence == "explicit_fill_chart_instruction" else 0.70,
                "evidence": ["empty_table_cell", instruction_evidence, str(instruction.get("element_id") or "")],
                "detection_source": "empty_table_cell",
                "review_required": True,
                "no_marked_content_required": True,
            })
            cell_blank_count += 1

    return output, {
        "page_number": page_number,
        "response_rule_candidates": len(lines),
        "blank_span_proposals": sum(1 for row in output if row.get("activity_role") == "blank_response"),
        "answer_bearing_blanks": len(filled_rows),
        "empty_response_rules": len(empty_rows),
        "empty_response_areas": len(groups),
        "response_rules_suppressed_as_table_edges": excluded_table,
        "response_rules_without_context": excluded_context,
        "text_decoration_rules_rejected": decorative_rejected,
        "missing_prompt_paragraphs_added": len(context_proposals),
        "empty_table_cell_blanks_added": cell_blank_count,
    }


# Backwards-compatible name retained for early development scripts.
def detect_form_blank_proposals(
    page: Any, page_number: int, existing_proposals: list[dict[str, Any]], *,
    table_bboxes: list[list[float]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    return detect_blank_proposals(page, page_number, existing_proposals, table_bboxes=table_bboxes)


def enrich_visual_blank_candidates(
    page: Any, candidates: list[dict[str, Any]], existing_proposals: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Attach OpenCV-detected blanks to their semantic parent/answer text."""
    text_spans = _page_text_spans(page)
    output: list[dict[str, Any]] = []
    enriched = 0
    rejected_as_frame = 0
    rejected_as_text_decoration = 0
    for source in candidates:
        row = dict(source)
        if row.get("tag_role") != "Span" or row.get("activity_role") != "blank_response":
            output.append(row)
            continue
        box = _bbox(row.get("bbox"))
        if box is None:
            output.append(row)
            continue
        if box[2] - box[0] < 30.0:
            rejected_as_text_decoration += 1
            continue
        if _is_frame_or_panel_edge(page, box):
            rejected_as_frame += 1
            continue
        cell_context = _inside_table_cell(box, existing_proposals)
        text_decoration = _looks_like_text_decoration(box, text_spans) and cell_context is None
        if text_decoration or _has_colored_text_decoration(page, box, text_spans) or _is_diagram_connector_or_arrow(page, box):
            rejected_as_text_decoration += 1
            continue
        answer_span = _answer_span_for_line(box, text_spans)
        answer = str(answer_span.get("text") or "").strip() if answer_span else None
        parent_id = _resolve_parent(box, existing_proposals, filled=bool(answer), answer=answer)
        if parent_id:
            row["parent_proposal_id"] = parent_id
        if answer:
            # Keep line geometry as vector evidence, but target the actual
            # answer glyphs for the semantic Span / marked-content occurrence.
            row["response_line_bbox"] = list(box)
            row["member_bboxes"] = list(row.get("member_bboxes") or [list(box)])
            row["answer_text_bbox"] = list(answer_span["bbox"])
            row["bbox"] = list(answer_span["bbox"])
            row["text"] = answer
            row["actual_text"] = f"Blank student's response is {answer}"
            row["answer_text"] = answer
            row["evidence"] = list(row.get("evidence") or []) + [
                "answer_text_over_response_rule",
                "span_bbox_uses_native_answer_glyphs_not_underline",
            ]
        else:
            row["actual_text"] = "Blank"
        row["blank_parent_context"] = "resolved" if parent_id else "unresolved"
        enriched += 1
        output.append(row)
    return output, {
        "visual_blank_candidates_enriched": enriched,
        "visual_blank_candidates_rejected_as_frames": rejected_as_frame,
        "visual_blank_candidates_rejected_as_text_decoration": rejected_as_text_decoration,
    }


def remove_duplicate_visual_blanks(
    blank_proposals: list[dict[str, Any]], visual_proposals: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Drop OpenCV blank candidates already represented by native line rules."""
    native_boxes = [
        member
        for proposal in blank_proposals
        for member in proposal.get("member_bboxes", [])
        if _bbox(member)
    ]
    kept: list[dict[str, Any]] = []
    removed = 0
    for row in visual_proposals:
        if row.get("tag_role") == "Span" and row.get("activity_role") == "blank_response":
            box = _bbox(row.get("bbox"))
            if box and any(_intersection_over_smaller(box, native) >= 0.58 for native in native_boxes):
                removed += 1
                continue
        kept.append(row)
    return kept, removed


def span_actual_text(proposal: dict[str, Any]) -> str | None:
    """Return exact blank ActualText without manufacturing an answer."""
    role = str(proposal.get("activity_role") or proposal.get("semantic_category") or "").casefold()
    if role != "blank_response":
        return None
    actual = str(proposal.get("actual_text") or "").strip()
    if actual:
        return actual
    answer = str(proposal.get("answer_text") or "").strip()
    return f"Blank student's response is {answer}" if answer else "Blank"
