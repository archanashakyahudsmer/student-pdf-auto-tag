from __future__ import annotations

"""OpenCV visual evidence integrated into the existing PDF layout analysis.

The detector supplements native PDF text, image, table, and path analysis. It
emits candidate Span proposals for blank-response lines/boxes, arrows, and
circled marks. Small embedded illustrations remain protected from duplicate
Span detection, while full-page scan images are analyzed because they contain
the worksheet content itself. The writer must still map candidates to native
PDF paths before creating separate marked content; scan-only findings remain
review items rather than fabricated tags.
"""

from dataclasses import dataclass
from math import degrees, hypot
from typing import Any, Iterable

import cv2
import fitz
import numpy as np


@dataclass(frozen=True)
class _Segment:
    x1: float
    y1: float
    x2: float
    y2: float

    @property
    def length(self) -> float:
        return hypot(self.x2 - self.x1, self.y2 - self.y1)

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return (
            min(self.x1, self.x2),
            min(self.y1, self.y2),
            max(self.x1, self.x2),
            max(self.y1, self.y2),
        )


def _segments_from_hough_lines(raw_lines: Any) -> list[_Segment]:
    """Normalize OpenCV HoughLinesP output across supported array layouts.

    OpenCV builds commonly return ``(N, 1, 4)``. Some builds/wrappers return
    ``(N, 4)`` instead. Indexing ``row[0]`` assumes the former and turns the
    first x-coordinate into a scalar for the latter, which caused:
    ``TypeError: 'numpy.int32' object is not iterable``.
    """
    if raw_lines is None:
        return []

    try:
        values = np.asarray(raw_lines)
    except (TypeError, ValueError):
        return []

    if values.size == 0 or values.size % 4 != 0:
        return []

    # Both (N, 1, 4) and (N, 4), as well as a single (4,) line, normalize
    # safely to rows of x1, y1, x2, y2.
    try:
        rows = values.reshape(-1, 4)
    except ValueError:
        return []

    segments: list[_Segment] = []
    for row in rows:
        try:
            x1, y1, x2, y2 = (float(value) for value in row)
        except (TypeError, ValueError, OverflowError):
            continue
        if not np.isfinite((x1, y1, x2, y2)).all():
            continue
        segments.append(_Segment(x1, y1, x2, y2))
    return segments


def _rect_iou(a: Iterable[float], b: Iterable[float]) -> float:
    ax0, ay0, ax1, ay1 = (float(v) for v in a)
    bx0, by0, bx1, by1 = (float(v) for v in b)
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    area_a = max(0.0, ax1 - ax0) * max(0.0, ay1 - ay0)
    area_b = max(0.0, bx1 - bx0) * max(0.0, by1 - by0)
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def _intersection_over_smaller(a: Iterable[float], b: Iterable[float]) -> float:
    ax0, ay0, ax1, ay1 = (float(v) for v in a)
    bx0, by0, bx1, by1 = (float(v) for v in b)
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    area_a = max(0.0, ax1 - ax0) * max(0.0, ay1 - ay0)
    area_b = max(0.0, bx1 - bx0) * max(0.0, by1 - by0)
    smaller = min(area_a, area_b)
    return inter / smaller if smaller > 0 else 0.0


def _to_page_bbox(page: fitz.Page, pixel_bbox: tuple[int, int, int, int], pix: fitz.Pixmap) -> list[float]:
    """Map a rendered (rotated display) pixel bbox to unrotated PyMuPDF page points."""
    x0, y0, x1, y1 = pixel_bbox
    rect = page.rect
    display = fitz.Rect(
        rect.x0 + (x0 / max(pix.width, 1)) * rect.width,
        rect.y0 + (y0 / max(pix.height, 1)) * rect.height,
        rect.x0 + (x1 / max(pix.width, 1)) * rect.width,
        rect.y0 + (y1 / max(pix.height, 1)) * rect.height,
    )
    if page.rotation:
        display = display * page.derotation_matrix
    return [round(float(value), 3) for value in display]


def _to_display_bbox(page: fitz.Page, page_bbox: Iterable[float]) -> tuple[float, float, float, float]:
    rect = fitz.Rect(tuple(float(v) for v in page_bbox))
    if page.rotation:
        rect = rect * page.rotation_matrix
    return (float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1))


def _text_bboxes(page: fitz.Page) -> list[list[float]]:
    """Return non-whitespace glyph boxes, not broad text-span rectangles.

    Span rectangles often include leading/trailing spaces. Masking those wide
    rectangles can erase an adjacent arrowhead or response line. Character
    boxes preserve the text exclusion guarantee without masking whitespace.
    """
    boxes: list[list[float]] = []
    raw = page.get_text("rawdict")
    for block in raw.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                chars = span.get("chars") or []
                if chars:
                    for char in chars:
                        value = str(char.get("c") or "")
                        bbox = char.get("bbox")
                        if value.isspace() or not bbox or len(bbox) != 4:
                            continue
                        boxes.append(list(_to_display_bbox(page, bbox)))
                else:
                    value = str(span.get("text") or "").strip()
                    bbox = span.get("bbox")
                    if value and bbox and len(bbox) == 4:
                        boxes.append(list(_to_display_bbox(page, bbox)))
    return boxes


def _image_bboxes(page: fitz.Page) -> list[list[float]]:
    boxes: list[list[float]] = []
    try:
        for image in page.get_image_info(xrefs=True):
            bbox = image.get("bbox")
            if bbox and len(bbox) == 4:
                boxes.append(list(_to_display_bbox(page, bbox)))
    except Exception:
        # Image inventory is a suppression layer only. If it cannot be read,
        # the caller receives a warning and visual candidates remain review-only.
        return []
    return boxes



def _full_page_raster_bboxes(
    page: fitz.Page,
    image_boxes: list[list[float]],
    *,
    minimum_area_ratio: float = 0.72,
    minimum_width_ratio: float = 0.84,
    minimum_height_ratio: float = 0.84,
) -> list[list[float]]:
    """Identify image XObjects that behave like a scanned page background.

    A full-page scan is content, not an illustration to suppress. The thresholds
    intentionally require broad coverage in both dimensions so a large figure or
    photograph in a worksheet is not mistaken for a scanned page.
    """
    page_rect = page.rect
    page_area = max(float(page_rect.width) * float(page_rect.height), 1.0)
    page_width = max(float(page_rect.width), 1.0)
    page_height = max(float(page_rect.height), 1.0)
    output: list[list[float]] = []
    for bbox in image_boxes:
        x0, y0, x1, y1 = (float(v) for v in bbox)
        width = max(0.0, min(x1, page_rect.x1) - max(x0, page_rect.x0))
        height = max(0.0, min(y1, page_rect.y1) - max(y0, page_rect.y0))
        area_ratio = (width * height) / page_area
        width_ratio = width / page_width
        height_ratio = height / page_height
        if (
            area_ratio >= minimum_area_ratio
            and width_ratio >= minimum_width_ratio
            and height_ratio >= minimum_height_ratio
        ):
            output.append(bbox)
    return output


def _nearby_text_score(candidate: tuple[float, float, float, float], text_boxes: list[list[float]]) -> tuple[float, bool]:
    """Return proximity score and whether the mark looks like an underline."""
    x0, y0, x1, y1 = candidate
    best = float("inf")
    underline_like = False
    for tx0, ty0, tx1, ty1 in text_boxes:
        vertical_gap = max(0.0, ty0 - y1, y0 - ty1)
        horizontal_overlap = max(0.0, min(x1, tx1) - max(x0, tx0)) / max(1.0, min(x1 - x0, tx1 - tx0))
        # A thin stroke directly beneath and horizontally under a word is more
        # likely typographic underlining than an answer-response line.
        if y0 >= ty1 - 1.2 and y0 - ty1 <= 3.2 and horizontal_overlap >= 0.35:
            underline_like = True
        dx = max(0.0, tx0 - x1, x0 - tx1)
        dy = max(0.0, ty0 - y1, y0 - ty1)
        distance = hypot(dx, dy)
        best = min(best, distance)
    if best <= 28:
        return 0.88, underline_like
    if best <= 52:
        return 0.72, underline_like
    return 0.56, underline_like


def _overlaps_any(bbox: Iterable[float], boxes: list[list[float]], threshold: float = 0.18) -> bool:
    return any(_intersection_over_smaller(bbox, other) >= threshold for other in boxes)


def _is_inside_any(bbox: Iterable[float], boxes: list[list[float]], padding: float = 1.5) -> bool:
    x0, y0, x1, y1 = (float(v) for v in bbox)
    for bx0, by0, bx1, by1 in boxes:
        if x0 >= bx0 - padding and y0 >= by0 - padding and x1 <= bx1 + padding and y1 <= by1 + padding:
            return True
    return False


def _deduplicate(rows: list[dict[str, Any]], iou_threshold: float = 0.55) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for row in sorted(rows, key=lambda item: float(item.get("confidence", 0)), reverse=True):
        bbox = row.get("bbox")
        if not bbox:
            continue
        if any(_rect_iou(bbox, other.get("bbox") or []) >= iou_threshold for other in output):
            continue
        output.append(row)
    return sorted(output, key=lambda item: (item.get("bbox", [0, 0])[1], item.get("bbox", [0, 0])[0]))



def _box_adjacency(a: Iterable[float], b: Iterable[float], tolerance: float = 2.5) -> tuple[bool, bool]:
    """Return (vertical-neighbour, horizontal-neighbour) for cell-like boxes."""
    ax0, ay0, ax1, ay1 = (float(v) for v in a)
    bx0, by0, bx1, by1 = (float(v) for v in b)
    vertical_overlap = max(0.0, min(ay1, by1) - max(ay0, by0))
    horizontal_overlap = max(0.0, min(ax1, bx1) - max(ax0, bx0))
    min_vertical = max(1.0, min(ay1 - ay0, by1 - by0))
    min_horizontal = max(1.0, min(ax1 - ax0, bx1 - bx0))
    shared_vertical = min(abs(ax1 - bx0), abs(bx1 - ax0)) <= tolerance and vertical_overlap / min_vertical >= 0.38
    shared_horizontal = min(abs(ay1 - by0), abs(by1 - ay0)) <= tolerance and horizontal_overlap / min_horizontal >= 0.38
    return shared_vertical, shared_horizontal


def _grid_box_indices(boxes: list[dict[str, Any]]) -> set[int]:
    """Find groups of adjacent outlined cells that should not become blank Spans.

    A response grid is a chart/table-like visual, not a set of individual blank
    answer boxes. Require at least three connected cells and both row and column
    adjacency so two independent answer boxes remain eligible.
    """
    adjacency: dict[int, set[int]] = {i: set() for i in range(len(boxes))}
    has_vertical = False
    has_horizontal = False
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            vertical, horizontal = _box_adjacency(boxes[i]["bbox"], boxes[j]["bbox"])
            if vertical or horizontal:
                adjacency[i].add(j)
                adjacency[j].add(i)
                has_vertical = has_vertical or vertical
                has_horizontal = has_horizontal or horizontal
    grid_indices: set[int] = set()
    visited: set[int] = set()
    for start in range(len(boxes)):
        if start in visited:
            continue
        component: set[int] = set()
        stack = [start]
        while stack:
            current = stack.pop()
            if current in visited:
                continue
            visited.add(current)
            component.add(current)
            stack.extend(adjacency[current] - visited)
        if len(component) < 3:
            continue
        vertical_edges = horizontal_edges = False
        items = sorted(component)
        for pos, i in enumerate(items):
            for j in items[pos + 1:]:
                vertical, horizontal = _box_adjacency(boxes[i]["bbox"], boxes[j]["bbox"])
                vertical_edges |= vertical
                horizontal_edges |= horizontal
        if vertical_edges and horizontal_edges:
            grid_indices.update(component)
    return grid_indices


def _enclosing_grid_box_indices(boxes: list[dict[str, Any]], grid_indices: set[int]) -> set[int]:
    """Suppress an outer border that encloses a detected multi-cell grid.

    OpenCV contour retrieval may return the grid's outside border as a separate
    large rectangle in addition to its individual cells. The outer rectangle
    must not be mistaken for one large blank-response box.
    """
    suppressed: set[int] = set()
    for outer_index, outer in enumerate(boxes):
        if outer_index in grid_indices:
            continue
        ox0, oy0, ox1, oy1 = (float(v) for v in outer["bbox"])
        outer_area = max(0.0, ox1 - ox0) * max(0.0, oy1 - oy0)
        contained: list[int] = []
        for inner_index, inner in enumerate(boxes):
            if inner_index == outer_index:
                continue
            ix0, iy0, ix1, iy1 = (float(v) for v in inner["bbox"])
            inner_area = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
            if inner_area <= 0 or inner_area >= outer_area * 0.72:
                continue
            margin = 2.5
            inside = (
                ix0 >= ox0 - margin and iy0 >= oy0 - margin
                and ix1 <= ox1 + margin and iy1 <= oy1 + margin
            )
            if inside:
                contained.append(inner_index)
        if len(contained) < 3:
            continue
        child_boxes = [boxes[index]["bbox"] for index in contained]
        centers_x = sorted({round((float(b[0]) + float(b[2])) / 2.0, 1) for b in child_boxes})
        centers_y = sorted({round((float(b[1]) + float(b[3])) / 2.0, 1) for b in child_boxes})
        # A table/grid has at least two columns and two rows among its enclosed
        # cells. A large single response rectangle does not satisfy this test.
        if len(centers_x) >= 2 and len(centers_y) >= 2:
            suppressed.add(outer_index)
    return suppressed


def _detect_grid_region_bboxes(
    binary: np.ndarray,
    scale_x: float,
    scale_y: float,
    page: fitz.Page,
    pix: fitz.Pixmap,
) -> list[list[float]]:
    """Detect connected multi-row/multi-column line grids before mark detection.

    This is intentionally conservative: require at least three horizontal and
    three vertical long strokes with a dense intersection pattern. It suppresses
    worksheet T-charts/tables from becoming blank-response boxes or connector
    Spans. A single empty rectangle is not classified as a grid.
    """
    horizontal_kernel = cv2.getStructuringElement(
        cv2.MORPH_RECT, (max(18, int(round(22.0 * scale_x))), 1)
    )
    vertical_kernel = cv2.getStructuringElement(
        cv2.MORPH_RECT, (1, max(18, int(round(22.0 * scale_y))))
    )
    horizontal_mask = cv2.morphologyEx(binary, cv2.MORPH_OPEN, horizontal_kernel)
    vertical_mask = cv2.morphologyEx(binary, cv2.MORPH_OPEN, vertical_kernel)

    horizontal_segments: list[tuple[int, int, int, int]] = []
    vertical_segments: list[tuple[int, int, int, int]] = []
    horizontal_contours, _ = cv2.findContours(horizontal_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    vertical_contours, _ = cv2.findContours(vertical_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    min_h_px = max(22, int(round(22.0 * scale_x)))
    min_v_px = max(22, int(round(22.0 * scale_y)))

    for contour in horizontal_contours:
        x, y, width, height = cv2.boundingRect(contour)
        if width >= min_h_px and height <= max(4, int(round(3.0 * scale_y))):
            horizontal_segments.append((x, y, x + width, y + height))
    for contour in vertical_contours:
        x, y, width, height = cv2.boundingRect(contour)
        if height >= min_v_px and width <= max(4, int(round(3.0 * scale_x))):
            vertical_segments.append((x, y, x + width, y + height))

    if len(horizontal_segments) < 3 or len(vertical_segments) < 3:
        return []

    # Build a bipartite intersection graph so two nearby unrelated drawings are
    # not merged into one large grid region.
    node_count = len(horizontal_segments) + len(vertical_segments)
    adjacency: dict[int, set[int]] = {index: set() for index in range(node_count)}
    for h_index, (hx0, hy0, hx1, hy1) in enumerate(horizontal_segments):
        hy = (hy0 + hy1) / 2.0
        for v_index, (vx0, vy0, vx1, vy1) in enumerate(vertical_segments):
            vx = (vx0 + vx1) / 2.0
            if hx0 - 2 <= vx <= hx1 + 2 and vy0 - 2 <= hy <= vy1 + 2:
                right_node = len(horizontal_segments) + v_index
                adjacency[h_index].add(right_node)
                adjacency[right_node].add(h_index)

    regions: list[list[float]] = []
    visited: set[int] = set()
    for start in range(node_count):
        if start in visited or not adjacency[start]:
            continue
        component: set[int] = set()
        stack = [start]
        while stack:
            current = stack.pop()
            if current in visited:
                continue
            visited.add(current)
            component.add(current)
            stack.extend(adjacency[current] - visited)
        h_ids = sorted(index for index in component if index < len(horizontal_segments))
        v_ids = sorted(index - len(horizontal_segments) for index in component if index >= len(horizontal_segments))
        if len(h_ids) < 3 or len(v_ids) < 3:
            continue
        intersections = sum(len(adjacency[index]) for index in h_ids)
        density = intersections / float(len(h_ids) * len(v_ids))
        if density < 0.62:
            continue
        segment_rows = [horizontal_segments[index] for index in h_ids]
        segment_rows.extend(vertical_segments[index] for index in v_ids)
        px0 = min(row[0] for row in segment_rows)
        py0 = min(row[1] for row in segment_rows)
        px1 = max(row[2] for row in segment_rows)
        py1 = max(row[3] for row in segment_rows)
        page_bbox = _to_page_bbox(page, (px0, py0, px1, py1), pix)
        regions.append(list(_to_display_bbox(page, page_bbox)))

    # Merge duplicate/overlapping regions from nested line components.
    merged: list[list[float]] = []
    for bbox in sorted(regions, key=lambda item: (item[1], item[0])):
        match = next((row for row in merged if _rect_iou(row, bbox) >= 0.55), None)
        if match is None:
            merged.append(bbox)
        else:
            match[0] = min(match[0], bbox[0])
            match[1] = min(match[1], bbox[1])
            match[2] = max(match[2], bbox[2])
            match[3] = max(match[3], bbox[3])
    return merged


def _closed_vector_shape_bboxes(page: fitz.Page) -> list[list[float]]:
    """Find native outlined/fill shapes that can terminate diagram connectors."""
    output: list[list[float]] = []
    try:
        drawings = page.get_drawings()
    except Exception:
        return output
    for drawing in drawings:
        rect = drawing.get("rect")
        items = drawing.get("items") or []
        if rect is None or len(items) < 3:
            continue
        width, height = float(rect.width), float(rect.height)
        if not (12.0 <= width <= 190.0 and 8.0 <= height <= 110.0):
            continue
        ratio = width / max(height, 0.01)
        if not 0.35 <= ratio <= 4.2:
            continue
        item_kinds = [str(item[0]) for item in items if item]
        curved = item_kinds.count("c") >= 2
        rectangular = "re" in item_kinds
        closed_lines = item_kinds.count("l") >= 4
        if drawing.get("fill") is None and not (curved or rectangular or closed_lines):
            continue
        output.append(list(_to_display_bbox(page, [rect.x0, rect.y0, rect.x1, rect.y1])))
    return output


def _near_shape_edge(point: tuple[float, float], bbox: list[float], tolerance: float = 5.5) -> bool:
    x, y = point
    x0, y0, x1, y1 = (float(v) for v in bbox)
    inside_y = y0 - tolerance <= y <= y1 + tolerance
    inside_x = x0 - tolerance <= x <= x1 + tolerance
    near_vertical_edge = min(abs(x - x0), abs(x - x1)) <= tolerance
    near_horizontal_edge = min(abs(y - y0), abs(y - y1)) <= tolerance
    return (inside_y and near_vertical_edge) or (inside_x and near_horizontal_edge)


def _is_shape_to_shape_connector(bbox: Iterable[float], shape_boxes: list[list[float]]) -> bool:
    """Exclude a line whose two endpoints visibly meet separate diagram shapes."""
    x0, y0, x1, y1 = (float(v) for v in bbox)
    first, second = (x0, (y0 + y1) / 2.0), (x1, (y0 + y1) / 2.0)
    first_matches = [i for i, shape in enumerate(shape_boxes) if _near_shape_edge(first, shape)]
    second_matches = [i for i, shape in enumerate(shape_boxes) if _near_shape_edge(second, shape)]
    return any(i != j for i in first_matches for j in second_matches)



def _is_header_or_footer_band(bbox: Iterable[float], page: fitz.Page) -> bool:
    """Retain the legacy top-running-brand guard; footer filtering is item-specific.

    A bottom-page band is deliberately not excluded here. Confirmed recurring
    footer objects are filtered using their own detected bounding boxes, so a
    response line, blank, question, figure or table near the page bottom remains
    eligible for detection.
    """
    _x0, y0, _x1, y1 = (float(v) for v in bbox)
    page_height = float(page.rect.height)
    return y1 <= page_height * 0.065

def _dark_binary(gray: np.ndarray) -> np.ndarray:
    # Otsu is robust for clean born-digital worksheets and avoids assuming one
    # absolute page background intensity. Invert so ink/lines are foreground.
    blur = cv2.GaussianBlur(gray, (3, 3), 0)
    _threshold, binary = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    return binary


def _detect_horizontal_blank_lines(
    binary: np.ndarray,
    scale_x: float,
    scale_y: float,
    page: fitz.Page,
    pix: fitz.Pixmap,
    text_boxes: list[list[float]],
    table_boxes: list[list[float]],
    image_boxes: list[list[float]],
) -> list[dict[str, Any]]:
    min_width_px = max(24, int(round(22.0 * scale_x)))
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (min_width_px, 1))
    horizontal = cv2.morphologyEx(binary, cv2.MORPH_OPEN, kernel)
    contours, _ = cv2.findContours(horizontal, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    rows: list[dict[str, Any]] = []
    page_display_width = float(page.rect.width)
    for contour in contours:
        x, y, width, height = cv2.boundingRect(contour)
        width_pt = width / max(scale_x, 0.01)
        height_pt = height / max(scale_y, 0.01)
        if width_pt < 22.0 or height_pt > 2.8:
            continue
        if width_pt > page_display_width * 0.78:
            # Very wide rules are usually page dividers or decorative separators.
            continue
        pixel_bbox = (x, y, x + width, y + height)
        page_bbox = _to_page_bbox(page, pixel_bbox, pix)
        display_bbox = _to_display_bbox(page, page_bbox)
        if _overlaps_any(display_bbox, table_boxes, 0.08):
            continue
        if _overlaps_any(display_bbox, image_boxes, 0.15):
            continue
        if _overlaps_any(display_bbox, text_boxes, 0.03):
            continue
        nearby_score, underline_like = _nearby_text_score(display_bbox, text_boxes)
        if underline_like:
            continue
        evidence = ["opencv_horizontal_morphology", "thin_long_stroke"]
        if nearby_score >= 0.7:
            evidence.append("nearby_prompt_or_text")
        rows.append({
            "element_id": f"p{page.number + 1:04d}-opencv-blank-line-{len(rows) + 1:03d}",
            "page_number": page.number + 1,
            "tag_role": "Span",
            "suggested_role": "Span",
            "activity_role": "blank_response",
            "semantic_category": "blank_response",
            "visual_kind": "blank_line",
            "text": "Blank",
            "actual_text": "Blank",
            "bbox": page_bbox,
            "confidence": round(min(0.91, nearby_score), 2),
            "evidence": evidence,
            "detection_source": "opencv_raster_fallback",
            "requires_pdf_path_mapping": True,
            "review_required": True,
        })
    return rows


def _detect_empty_response_boxes(
    binary: np.ndarray,
    scale_x: float,
    scale_y: float,
    page: fitz.Page,
    pix: fitz.Pixmap,
    text_boxes: list[list[float]],
    table_boxes: list[list[float]],
    image_boxes: list[list[float]],
) -> list[dict[str, Any]]:
    contours, _ = cv2.findContours(binary, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    rows: list[dict[str, Any]] = []
    for contour in contours:
        perimeter = cv2.arcLength(contour, True)
        if perimeter <= 0:
            continue
        approx = cv2.approxPolyDP(contour, 0.025 * perimeter, True)
        if len(approx) not in {4, 5} or not cv2.isContourConvex(approx):
            continue
        x, y, width, height = cv2.boundingRect(approx)
        width_pt, height_pt = width / max(scale_x, 0.01), height / max(scale_y, 0.01)
        if width_pt < 12 or height_pt < 8 or width_pt > 180 or height_pt > 90:
            continue
        aspect = width_pt / max(height_pt, 0.01)
        if aspect < 0.35 or aspect > 12:
            continue
        # Very small boxes are more likely checkboxes. They are handled by a
        # dedicated mark detector in a later increment, not called blanks.
        if width_pt < 14 and height_pt < 14:
            continue
        pixel_bbox = (x, y, x + width, y + height)
        page_bbox = _to_page_bbox(page, pixel_bbox, pix)
        display_bbox = _to_display_bbox(page, page_bbox)
        if _overlaps_any(display_bbox, table_boxes, 0.08):
            continue
        if _overlaps_any(display_bbox, image_boxes, 0.15):
            continue
        if _overlaps_any(display_bbox, text_boxes, 0.08):
            continue
        nearby_score, _underline_like = _nearby_text_score(display_bbox, text_boxes)
        rows.append({
            "element_id": f"p{page.number + 1:04d}-opencv-blank-box-{len(rows) + 1:03d}",
            "page_number": page.number + 1,
            "tag_role": "Span",
            "suggested_role": "Span",
            "activity_role": "blank_response",
            "semantic_category": "blank_response",
            "visual_kind": "blank_box",
            "text": "Blank",
            "actual_text": "Blank",
            "bbox": page_bbox,
            "confidence": round(min(0.87, nearby_score), 2),
            "evidence": ["opencv_contour", "closed_response_rectangle"],
            "detection_source": "opencv_raster_fallback",
            "requires_pdf_path_mapping": True,
            "review_required": True,
        })
    return rows


def _angle_deg(v1: tuple[float, float], v2: tuple[float, float]) -> float:
    dot = v1[0] * v2[0] + v1[1] * v2[1]
    n1 = hypot(*v1)
    n2 = hypot(*v2)
    if n1 <= 1e-6 or n2 <= 1e-6:
        return 0.0
    cosine = max(-1.0, min(1.0, dot / (n1 * n2)))
    return degrees(float(np.arccos(cosine)))


def _endpoint_pair(segment: _Segment, point: tuple[float, float]) -> tuple[float, tuple[float, float]]:
    first = (segment.x1, segment.y1)
    second = (segment.x2, segment.y2)
    d1 = hypot(first[0] - point[0], first[1] - point[1])
    d2 = hypot(second[0] - point[0], second[1] - point[1])
    return (d1, second) if d1 <= d2 else (d2, first)


def _arrow_direction(tail: tuple[float, float], tip: tuple[float, float]) -> str:
    dx = tip[0] - tail[0]
    dy = tip[1] - tail[1]
    if abs(dx) >= abs(dy) * 1.35:
        return "right" if dx >= 0 else "left"
    if abs(dy) >= abs(dx) * 1.35:
        return "down" if dy >= 0 else "up"
    if dx >= 0 and dy < 0:
        return "up-right"
    if dx >= 0 and dy >= 0:
        return "down-right"
    if dx < 0 and dy < 0:
        return "up-left"
    return "down-left"



def _detect_filled_triangle_arrows(
    binary: np.ndarray,
    scale_x: float,
    scale_y: float,
    page: fitz.Page,
    pix: fitz.Pixmap,
    text_boxes: list[list[float]],
    table_boxes: list[list[float]],
    image_boxes: list[list[float]],
) -> list[dict[str, Any]]:
    """Detect filled triangular arrowheads connected to a native-looking shaft."""
    contours, _ = cv2.findContours(binary, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    edges = cv2.Canny(255 - binary, 55, 145, apertureSize=3)
    min_scale = min(scale_x, scale_y)
    shafts_raw = cv2.HoughLinesP(
        edges,
        rho=1,
        theta=np.pi / 180,
        threshold=max(18, int(round(9 * min_scale))),
        minLineLength=max(22, int(round(12 * min_scale))),
        maxLineGap=max(3, int(round(3 * min_scale))),
    )
    if shafts_raw is None:
        return []
    shafts = _segments_from_hough_lines(shafts_raw)
    rows: list[dict[str, Any]] = []
    seen: set[tuple[int, int, int, int]] = set()
    min_area = max(7.0, 2.0 * min_scale * min_scale)
    max_area = max(260.0, 80.0 * min_scale * min_scale)
    tip_tolerance = max(4.0, 3.0 * min_scale)

    for contour in contours:
        area = abs(float(cv2.contourArea(contour)))
        if area < min_area or area > max_area:
            continue
        perimeter = float(cv2.arcLength(contour, True))
        if perimeter <= 0:
            continue
        approx = cv2.approxPolyDP(contour, 0.09 * perimeter, True)
        if len(approx) != 3 or not cv2.isContourConvex(approx):
            continue
        points = [(float(point[0][0]), float(point[0][1])) for point in approx]
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        width, height = max(xs) - min(xs), max(ys) - min(ys)
        if width < 2.0 or height < 2.0 or width > 28 * min_scale or height > 28 * min_scale:
            continue
        match: tuple[_Segment, tuple[float, float], tuple[float, float]] | None = None
        best_score = float("inf")
        for tip_index, tip in enumerate(points):
            base_points = [points[i] for i in range(3) if i != tip_index]
            base_mid = ((base_points[0][0] + base_points[1][0]) / 2, (base_points[0][1] + base_points[1][1]) / 2)
            axis = (tip[0] - base_mid[0], tip[1] - base_mid[1])
            axis_len = hypot(*axis)
            if axis_len < 2:
                continue
            axis_unit = (axis[0] / axis_len, axis[1] / axis_len)
            for shaft in shafts:
                if shaft.length < max(18.0, 12.0 * min_scale):
                    continue
                for end, tail in (((shaft.x1, shaft.y1), (shaft.x2, shaft.y2)), ((shaft.x2, shaft.y2), (shaft.x1, shaft.y1))):
                    tip_gap = hypot(end[0] - tip[0], end[1] - tip[1])
                    if tip_gap > tip_tolerance:
                        continue
                    direction = (end[0] - tail[0], end[1] - tail[1])
                    angle = _angle_deg(direction, axis)
                    if angle > 32.0:
                        continue
                    # Arrow shafts should approach the tip from the triangle base.
                    projection = (tip[0] - tail[0]) * axis_unit[0] + (tip[1] - tail[1]) * axis_unit[1]
                    if projection <= axis_len * 0.5:
                        continue
                    score = tip_gap + angle * 0.12
                    if score < best_score:
                        best_score = score
                        match = (shaft, tip, tail)
        if match is None:
            continue
        shaft, tip, tail = match
        all_points = [*points, (shaft.x1, shaft.y1), (shaft.x2, shaft.y2)]
        min_x, max_x = min(p[0] for p in all_points), max(p[0] for p in all_points)
        min_y, max_y = min(p[1] for p in all_points), max(p[1] for p in all_points)
        pixel_bbox = (int(min_x), int(min_y), int(max_x + 1), int(max_y + 1))
        page_bbox = _to_page_bbox(page, pixel_bbox, pix)
        display_bbox = _to_display_bbox(page, page_bbox)
        if _overlaps_any(display_bbox, table_boxes, 0.08) or _overlaps_any(display_bbox, image_boxes, 0.15):
            continue
        if _overlaps_any(display_bbox, text_boxes, 0.08):
            continue
        direction = _arrow_direction(tail, tip)
        key = tuple(int(round(value / max(min_scale, 0.01))) for value in (min_x, min_y, max_x, max_y))
        if key in seen:
            continue
        seen.add(key)
        actual_text = f"Arrow pointing {direction}"
        rows.append({
            "element_id": f"p{page.number + 1:04d}-opencv-filled-arrow-{len(rows) + 1:03d}",
            "page_number": page.number + 1,
            "tag_role": "Span",
            "suggested_role": "Span",
            "activity_role": "arrow_mark",
            "semantic_category": "arrow_mark",
            "visual_kind": "arrow",
            "text": actual_text,
            "actual_text": actual_text,
            "bbox": page_bbox,
            "confidence": 0.91,
            "evidence": ["opencv_filled_triangle_contour", "hough_shaft_to_triangle_tip_match"],
            "detection_source": "opencv_raster_fallback",
            "requires_pdf_path_mapping": True,
            "review_required": True,
        })
    return rows

def _detect_arrow_candidates(
    binary: np.ndarray,
    scale_x: float,
    scale_y: float,
    page: fitz.Page,
    pix: fitz.Pixmap,
    text_boxes: list[list[float]],
    table_boxes: list[list[float]],
    image_boxes: list[list[float]],
) -> list[dict[str, Any]]:
    # Text, tables and embedded images are masked before Hough processing. This
    # reduces false positives (letters/underlines/grid borders) and runtime.
    edges = cv2.Canny(255 - binary, 55, 145, apertureSize=3)
    min_scale = min(scale_x, scale_y)
    min_shaft = max(28, int(round(18.0 * min_scale)))
    max_gap = max(3, int(round(3.0 * min_scale)))
    raw_shafts = cv2.HoughLinesP(
        edges,
        rho=1,
        theta=np.pi / 180,
        threshold=max(24, int(round(12 * min_scale))),
        minLineLength=min_shaft,
        maxLineGap=max_gap,
    )
    if raw_shafts is None:
        return []
    shafts = _segments_from_hough_lines(raw_shafts)
    min_head = max(5, int(round(3.0 * min_scale)))
    max_head = max(min_head + 1, int(round(22.0 * min_scale)))
    tip_radius = max(10, int(round(26.0 * min_scale)))
    rows: list[dict[str, Any]] = []
    used_keys: set[tuple[int, int, int, int]] = set()

    for shaft in shafts:
        if shaft.length < min_shaft:
            continue
        shaft_vec = (shaft.x2 - shaft.x1, shaft.y2 - shaft.y1)
        shaft_unit = (shaft_vec[0] / shaft.length, shaft_vec[1] / shaft.length)
        for tip, tail in (((shaft.x1, shaft.y1), (shaft.x2, shaft.y2)), ((shaft.x2, shaft.y2), (shaft.x1, shaft.y1))):
            tx, ty = int(round(tip[0])), int(round(tip[1]))
            x0, y0 = max(0, tx - tip_radius), max(0, ty - tip_radius)
            x1, y1 = min(edges.shape[1], tx + tip_radius + 1), min(edges.shape[0], ty + tip_radius + 1)
            crop = edges[y0:y1, x0:x1]
            if crop.size == 0:
                continue
            local = cv2.HoughLinesP(
                crop,
                rho=1,
                theta=np.pi / 180,
                threshold=max(5, int(round(3 * min_scale))),
                minLineLength=min_head,
                maxLineGap=max(2, int(round(2.5 * min_scale))),
            )
            if local is None:
                continue
            arms: list[tuple[_Segment, tuple[float, float]]] = []
            for local_segment in _segments_from_hough_lines(local):
                ax1 = local_segment.x1 + x0
                ay1 = local_segment.y1 + y0
                ax2 = local_segment.x2 + x0
                ay2 = local_segment.y2 + y0
                arm = _Segment(ax1, ay1, ax2, ay2)
                if arm.length < min_head or arm.length > max_head:
                    continue
                endpoint_distance, other = _endpoint_pair(arm, tip)
                if endpoint_distance > max(5.0, 2.8 * min_scale):
                    continue
                vector = (other[0] - tip[0], other[1] - tip[1])
                angle_to_back = _angle_deg(vector, (-shaft_unit[0], -shaft_unit[1]))
                if 22.0 <= angle_to_back <= 72.0:
                    arms.append((arm, other))
            found_pair = None
            for i in range(len(arms)):
                for j in range(i + 1, len(arms)):
                    a, b = arms[i][1], arms[j][1]
                    va, vb = (a[0] - tip[0], a[1] - tip[1]), (b[0] - tip[0], b[1] - tip[1])
                    cross = va[0] * vb[1] - va[1] * vb[0]
                    arm_angle = _angle_deg(va, vb)
                    if 35.0 <= arm_angle <= 105.0 and abs(cross) > 0:
                        found_pair = (arms[i], arms[j])
                        break
                if found_pair:
                    break
            if not found_pair:
                continue
            points = [tail, tip, found_pair[0][1], found_pair[1][1]]
            min_x = min(point[0] for point in points)
            min_y = min(point[1] for point in points)
            max_x = max(point[0] for point in points)
            max_y = max(point[1] for point in points)
            pixel_bbox = (int(min_x), int(min_y), int(max_x + 1), int(max_y + 1))
            page_bbox = _to_page_bbox(page, pixel_bbox, pix)
            display_bbox = _to_display_bbox(page, page_bbox)
            if _overlaps_any(display_bbox, table_boxes, 0.08) or _overlaps_any(display_bbox, image_boxes, 0.15):
                continue
            # Text is masked above, with a second geometry check to guard glyphs
            # that were not removed because of unusual fonts or clipping.
            if _overlaps_any(display_bbox, text_boxes, 0.08):
                continue
            direction = _arrow_direction(tail, tip)
            actual_text = f"Arrow pointing {direction}"
            key = tuple(int(round(value / max(scale_x, 0.01))) for value in (min_x, min_y, max_x, max_y))
            if key in used_keys:
                continue
            used_keys.add(key)
            rows.append({
                "element_id": f"p{page.number + 1:04d}-opencv-arrow-{len(rows) + 1:03d}",
                "page_number": page.number + 1,
                "tag_role": "Span",
                "suggested_role": "Span",
                "activity_role": "arrow_mark",
                "semantic_category": "arrow_mark",
                "visual_kind": "arrow",
                "text": actual_text,
                "actual_text": actual_text,
                "bbox": page_bbox,
                "confidence": 0.82,
                "evidence": ["opencv_canny", "hough_line_segments", "two_sided_arrowhead_geometry"],
                "detection_source": "opencv_raster_fallback",
                "requires_pdf_path_mapping": True,
                "review_required": True,
            })
    return _deduplicate(rows, iou_threshold=0.42)




def _detect_arrow_connected_components(
    binary: np.ndarray,
    scale_x: float,
    scale_y: float,
    page: fitz.Page,
    pix: fitz.Pixmap,
    text_boxes: list[list[float]],
    table_boxes: list[list[float]],
    image_boxes: list[list[float]],
) -> list[dict[str, Any]]:
    """Detect filled arrowheads joined to a thin shaft as one raster component.

    Some source PDFs paint the shaft and filled triangular head as separate
    vector paths that touch. Their raster union is one contour, not a standalone
    triangle. A PCA projection-width profile recognizes the thin shaft followed
    by a widened head while excluding ordinary rules and text glyphs.
    """
    count, labels, stats, centroids = cv2.connectedComponentsWithStats(binary, 8)
    min_scale = min(scale_x, scale_y)
    min_major = max(34.0, 18.0 * min_scale)
    max_major = 520.0 * min_scale
    small_shapes = _small_filled_shape_bboxes(page)
    rows: list[dict[str, Any]] = []
    for label in range(1, count):
        x, y, width, height, area = (int(v) for v in stats[label])
        if area < 20 or area > 1600:
            continue
        if max(width, height) < min_major or max(width, height) > max_major:
            continue
        if min(width, height) < 3 or min(width, height) > max(18.0, 14.0 * min_scale):
            continue
        local = (labels[y:y + height, x:x + width] == label).astype(np.uint8)
        ys, xs = np.nonzero(local)
        if len(xs) < 20:
            continue
        points = np.column_stack((xs.astype(np.float32), ys.astype(np.float32)))
        mean, eigenvectors, _eigenvalues = cv2.PCACompute2(points, mean=None)
        axis = eigenvectors[0]
        perpendicular = eigenvectors[1]
        projections = (points - mean) @ axis
        widths = (points - mean) @ perpendicular
        low, high = float(projections.min()), float(projections.max())
        length = high - low
        if length < min_major:
            continue
        bin_count = 12
        edges = np.linspace(low, high, bin_count + 1)
        profile: list[float] = []
        for bin_index in range(bin_count):
            mask = (projections >= edges[bin_index]) & (projections <= edges[bin_index + 1] if bin_index == bin_count - 1 else projections < edges[bin_index + 1])
            values = widths[mask]
            profile.append(float(values.max() - values.min() + 1.0) if len(values) else 0.0)
        start_width = float(np.median([v for v in profile[:3] if v > 0] or [0.0]))
        end_width = float(np.median([v for v in profile[-3:] if v > 0] or [0.0]))
        head_width = max(start_width, end_width)
        shaft_width = min(start_width, end_width)
        if shaft_width <= 0 or head_width < max(4.0, 2.5 * min_scale) or head_width / shaft_width < 2.4:
            continue
        head_at_high = end_width >= start_width
        center = mean.reshape(2)
        if head_at_high:
            tail_vec = center + axis * low
            tip_vec = center + axis * high
        else:
            tail_vec = center + axis * high
            tip_vec = center + axis * low
        tail = (float(tail_vec[0] + x), float(tail_vec[1] + y))
        tip = (float(tip_vec[0] + x), float(tip_vec[1] + y))
        pixel_bbox = (x, y, x + width, y + height)
        page_bbox = _to_page_bbox(page, pixel_bbox, pix)
        display_bbox = _to_display_bbox(page, page_bbox)
        if _overlaps_any(display_bbox, table_boxes, 0.08) or _overlaps_any(display_bbox, image_boxes, 0.15):
            continue
        if _overlaps_any(display_bbox, text_boxes, 0.08):
            continue
        if _center_inside_any(display_bbox, small_shapes):
            continue
        direction = _arrow_direction(tail, tip)
        actual_text = f"Arrow pointing {direction}"
        rows.append({
            "element_id": f"p{page.number + 1:04d}-opencv-component-arrow-{len(rows) + 1:03d}",
            "page_number": page.number + 1,
            "tag_role": "Span",
            "suggested_role": "Span",
            "activity_role": "arrow_mark",
            "semantic_category": "arrow_mark",
            "visual_kind": "arrow",
            "text": actual_text,
            "actual_text": actual_text,
            "bbox": page_bbox,
            "confidence": 0.93,
            "evidence": ["opencv_connected_component", "pca_shaft_head_width_profile"],
            "detection_source": "opencv_raster_fallback",
            "requires_pdf_path_mapping": True,
            "review_required": True,
        })
    return _deduplicate(rows, iou_threshold=0.25)

def _small_filled_shape_bboxes(page: fitz.Page) -> list[list[float]]:
    """Inventory compact filled vector shapes (e.g. numbered circular badges).

    These shapes are not response arrows. Their interiors are excluded from
    arrow classification to avoid treating a stylized numeral/badge as a mark.
    """
    output: list[list[float]] = []
    try:
        drawings = page.get_drawings()
    except Exception:
        return output
    for drawing in drawings:
        if drawing.get("fill") is None:
            continue
        rect = drawing.get("rect")
        if rect is None:
            continue
        width, height = float(rect.width), float(rect.height)
        if not (10.0 <= width <= 34.0 and 10.0 <= height <= 34.0):
            continue
        ratio = width / max(height, 0.01)
        if not 0.72 <= ratio <= 1.38:
            continue
        output.append(list(_to_display_bbox(page, [rect.x0, rect.y0, rect.x1, rect.y1])))
    return output


def _detect_circled_marks(
    binary: np.ndarray,
    scale_x: float,
    scale_y: float,
    page: fitz.Page,
    pix: fitz.Pixmap,
    text_boxes: list[list[float]],
    table_boxes: list[list[float]],
    image_boxes: list[list[float]],
) -> list[dict[str, Any]]:
    """Detect hand-drawn/vector circle outlines such as circled answer options.

    Text glyphs are masked before this function is called, so a letter inside a
    circle does not break the circle contour. Filled dots and tiny circular
    badges are excluded; only reasonably sized ring-like contours are emitted.
    """
    contours, _ = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    rows: list[dict[str, Any]] = []
    min_side_px = max(10, int(round(7.0 * min(scale_x, scale_y))))
    max_side_px = max(min_side_px + 1, int(round(54.0 * max(scale_x, scale_y))))

    for contour in contours:
        perimeter = float(cv2.arcLength(contour, True))
        if perimeter <= 0:
            continue
        x, y, width, height = cv2.boundingRect(contour)
        if width < min_side_px or height < min_side_px:
            continue
        if width > max_side_px or height > max_side_px:
            continue
        aspect = width / max(float(height), 1.0)
        if not 0.78 <= aspect <= 1.28 or len(contour) < 5:
            continue

        # fitEllipse is more reliable than contour circularity for a thin ring:
        # RETR_EXTERNAL traces both sides of an outlined mark, which makes its
        # area/perimeter circularity artificially low.
        try:
            (center_x, center_y), (axis_a, axis_b), angle = cv2.fitEllipse(contour)
        except cv2.error:
            continue
        radius_a, radius_b = max(float(axis_a) / 2.0, 1.0), max(float(axis_b) / 2.0, 1.0)
        ellipse_ratio = min(radius_a, radius_b) / max(radius_a, radius_b)
        if ellipse_ratio < 0.72:
            continue
        points = contour.reshape(-1, 2).astype(np.float32)
        theta = np.deg2rad(float(angle))
        cos_theta, sin_theta = float(np.cos(theta)), float(np.sin(theta))
        dx = points[:, 0] - float(center_x)
        dy = points[:, 1] - float(center_y)
        rotated_x = dx * cos_theta + dy * sin_theta
        rotated_y = -dx * sin_theta + dy * cos_theta
        normalized_radius = np.sqrt((rotated_x / radius_a) ** 2 + (rotated_y / radius_b) ** 2)
        radial_spread = float(np.std(normalized_radius))
        if radial_spread > 0.22:
            continue

        pixel_bbox = (x, y, x + width, y + height)
        page_bbox = _to_page_bbox(page, pixel_bbox, pix)
        display_bbox = _to_display_bbox(page, page_bbox)
        if _overlaps_any(display_bbox, table_boxes, 0.10):
            continue
        if _overlaps_any(display_bbox, image_boxes, 0.15):
            continue

        roi = binary[y:y + height, x:x + width]
        if roi.size == 0:
            continue
        ink_ratio = float(np.count_nonzero(roi)) / float(roi.size)
        # A circle outline has relatively little ink in its bounding rectangle.
        # Solid round bullets, dots and filled badges have a much larger ratio.
        if ink_ratio > 0.34:
            continue

        contains_text = any(
            (float(box[0]) + float(box[2])) / 2.0 >= display_bbox[0]
            and (float(box[0]) + float(box[2])) / 2.0 <= display_bbox[2]
            and (float(box[1]) + float(box[3])) / 2.0 >= display_bbox[1]
            and (float(box[1]) + float(box[3])) / 2.0 <= display_bbox[3]
            for box in text_boxes
        )
        label = "Circled answer" if contains_text else "Circle mark"
        rows.append({
            "element_id": f"p{page.number + 1:04d}-opencv-circle-{len(rows) + 1:03d}",
            "page_number": page.number + 1,
            "tag_role": "Span",
            "suggested_role": "Span",
            "activity_role": "circled_answer" if contains_text else "graphical_circle",
            "semantic_category": "circled_answer" if contains_text else "graphical_symbol",
            "visual_kind": "circle",
            "text": label,
            "actual_text": label,
            "bbox": page_bbox,
            "confidence": 0.82 if contains_text else 0.72,
            "evidence": ["opencv_contour", "near_circular_outline", "low_fill_ratio"],
            "detection_source": "opencv_raster_fallback",
            "requires_pdf_path_mapping": True,
            "review_required": True,
        })
    return _deduplicate(rows, iou_threshold=0.45)


def _center_inside_any(bbox: Iterable[float], boxes: list[list[float]], padding: float = 0.0) -> bool:
    x0, y0, x1, y1 = (float(v) for v in bbox)
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    return any(bx0 - padding <= cx <= bx1 + padding and by0 - padding <= cy <= by1 + padding for bx0, by0, bx1, by1 in boxes)

def detect_page_visual_candidates(
    page: fitz.Page,
    page_number: int,
    *,
    table_bboxes: list[list[float]] | None = None,
    exclude_bboxes: list[list[float]] | None = None,
    render_scale: float = 1.8,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Detect blank lines/boxes, arrows, and circled marks in the unified flow.

    All candidates use unrotated PyMuPDF page-point coordinates. Ordinary
    embedded images and table regions are excluded to prevent duplicate Span
    content. Full-page scan images are deliberately analyzed because they are
    the page's primary content, not standalone illustrations. Scan-only marks
    still require OCR/segmentation or native path mapping before separate tags
    can be written.
    """
    if cv2 is None:  # pragma: no cover - import is a required dependency in releases
        return [], {"page_number": page_number, "status": "opencv_unavailable", "error": "OpenCV is not installed."}

    scale = float(render_scale)
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csGRAY, alpha=False)
    gray = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
    binary = _dark_binary(gray)

    text_boxes = _text_bboxes(page)
    image_boxes = _image_bboxes(page)
    full_page_raster_boxes = _full_page_raster_bboxes(page, image_boxes)
    # Only ordinary embedded illustrations are suppressed. Full-page raster
    # scans must remain visible to the detector or the scan's response lines,
    # arrows and circles would all disappear before OpenCV can inspect them.
    embedded_image_boxes = [
        bbox for bbox in image_boxes
        if not any(_intersection_over_smaller(bbox, scan_bbox) >= 0.90 for scan_bbox in full_page_raster_boxes)
    ]
    table_boxes_display = [_to_display_bbox(page, bbox) for bbox in (table_bboxes or []) if bbox and len(bbox) == 4]
    diagram_shape_boxes = _closed_vector_shape_bboxes(page)

    # Mask native text, ordinary illustration and table regions in the
    # detection-only raster. This never changes the source PDF or writer input.
    visual_binary = binary.copy()
    for boxes_to_mask, pad in ((text_boxes, 1), (embedded_image_boxes, 3), (table_boxes_display, 3)):
        for bx0, by0, bx1, by1 in boxes_to_mask:
            px0 = max(0, int((bx0 - page.rect.x0) / max(page.rect.width, 1.0) * pix.width) - pad)
            py0 = max(0, int((by0 - page.rect.y0) / max(page.rect.height, 1.0) * pix.height) - pad)
            px1 = min(pix.width, int((bx1 - page.rect.x0) / max(page.rect.width, 1.0) * pix.width) + pad + 1)
            py1 = min(pix.height, int((by1 - page.rect.y0) / max(page.rect.height, 1.0) * pix.height) + pad + 1)
            if px1 > px0 and py1 > py0:
                visual_binary[py0:py1, px0:px1] = 0

    detected_grid_boxes = _detect_grid_region_bboxes(visual_binary, scale, scale, page, pix)
    protected_table_boxes = [*table_boxes_display, *detected_grid_boxes]
    for bx0, by0, bx1, by1 in detected_grid_boxes:
        px0 = max(0, int((bx0 - page.rect.x0) / max(page.rect.width, 1.0) * pix.width) - 3)
        py0 = max(0, int((by0 - page.rect.y0) / max(page.rect.height, 1.0) * pix.height) - 3)
        px1 = min(pix.width, int((bx1 - page.rect.x0) / max(page.rect.width, 1.0) * pix.width) + 4)
        py1 = min(pix.height, int((by1 - page.rect.y0) / max(page.rect.height, 1.0) * pix.height) + 4)
        if px1 > px0 and py1 > py0:
            visual_binary[py0:py1, px0:px1] = 0

    blanks = _detect_horizontal_blank_lines(
        visual_binary, scale, scale, page, pix, text_boxes, protected_table_boxes, embedded_image_boxes
    )
    boxes = _detect_empty_response_boxes(
        visual_binary, scale, scale, page, pix, text_boxes, protected_table_boxes, embedded_image_boxes
    )
    open_arrows = _detect_arrow_candidates(
        visual_binary, scale, scale, page, pix, text_boxes, protected_table_boxes, embedded_image_boxes
    )
    filled_arrows = _detect_filled_triangle_arrows(
        visual_binary, scale, scale, page, pix, text_boxes, protected_table_boxes, embedded_image_boxes
    )
    component_arrows = _detect_arrow_connected_components(
        visual_binary, scale, scale, page, pix, text_boxes, protected_table_boxes, embedded_image_boxes
    )
    arrows = _deduplicate([*open_arrows, *filled_arrows, *component_arrows], iou_threshold=0.32)
    small_filled_shapes = _small_filled_shape_bboxes(page)
    arrows = [row for row in arrows if not _center_inside_any(_to_display_bbox(page, row["bbox"]), small_filled_shapes)]

    circles = _detect_circled_marks(
        visual_binary, scale, scale, page, pix, text_boxes, protected_table_boxes, embedded_image_boxes
    )
    # A closed answer box also produces four long-edge line contours. Keep the
    # box as one semantic blank candidate and suppress its edge-line duplicates.
    # Suppress multi-cell grids such as T-charts. Their boxes and borders are
    # native graphic/table content, not independent blank response Spans.
    grid_indices = _grid_box_indices(boxes)
    enclosing_grid_indices = _enclosing_grid_box_indices(boxes, grid_indices)
    all_grid_box_indices = grid_indices | enclosing_grid_indices
    grid_boxes = [boxes[index]["bbox"] for index in sorted(all_grid_box_indices)]
    grid_boxes.extend(protected_table_boxes)
    safe_boxes = [row for index, row in enumerate(boxes) if index not in all_grid_box_indices]

    box_bboxes = [row["bbox"] for row in safe_boxes]
    arrow_bboxes = [row["bbox"] for row in arrows]
    filtered_blanks = []
    box_edge_suppressed = 0
    grid_line_suppressed = 0
    arrow_overlap_suppressed = 0
    connector_line_suppressed = 0
    for line in blanks:
        line_box = line["bbox"]
        is_box_edge = False
        for box_box in box_bboxes:
            lx0, ly0, lx1, ly1 = line_box
            bx0, by0, bx1, by1 = box_box
            horizontal_overlap = max(0.0, min(lx1, bx1) - max(lx0, bx0)) / max(1.0, lx1 - lx0)
            near_edge = min(abs(ly0 - by0), abs(ly0 - by1)) <= 2.2
            if horizontal_overlap >= 0.65 and near_edge:
                is_box_edge = True
                box_edge_suppressed += 1
                break
        inside_grid = _overlaps_any(line_box, grid_boxes, 0.12)
        if inside_grid:
            grid_line_suppressed += 1
        overlaps_arrow = any(_intersection_over_smaller(line_box, arrow_box) >= 0.5 for arrow_box in arrow_bboxes)
        if overlaps_arrow:
            arrow_overlap_suppressed += 1
        connector_line = _is_shape_to_shape_connector(_to_display_bbox(page, line_box), diagram_shape_boxes)
        if connector_line:
            connector_line_suppressed += 1
        if not is_box_edge and not inside_grid and not overlaps_arrow and not connector_line:
            filtered_blanks.append(line)

    # Running brands, folios and footer furniture are already handled as page
    # decorations; they should never become response Span candidates.
    all_visual = [*filtered_blanks, *safe_boxes, *arrows, *circles]
    deduplicated_visual = _deduplicate(all_visual)
    # Only suppress exact, confirmed footer elements. Do not drop all candidates
    # because they happen to lie in a fixed bottom band.
    footer_boxes = [list(map(float, box[:4])) for box in (exclude_bboxes or []) if box and len(box) >= 4]
    candidates = [row for row in deduplicated_visual if not _is_header_or_footer_band(row["bbox"], page)]
    top_band_suppressed = len(deduplicated_visual) - len(candidates)
    before_footer_suppression = len(candidates)
    candidates = [
        row for row in candidates
        if not any(_intersection_over_smaller(row["bbox"], footer_box) >= 0.30 for footer_box in footer_boxes)
    ]
    footer_content_suppressed = before_footer_suppression - len(candidates)
    header_footer_suppressed = top_band_suppressed + footer_content_suppressed
    final_kind_counts = {
        kind: sum(1 for row in candidates if row.get("visual_kind") == kind)
        for kind in ("blank_line", "blank_box", "arrow", "circle")
    }
    for candidate in candidates:
        candidate["opencv_version"] = cv2.__version__
        candidate["render_scale"] = scale
        candidate["coordinate_space"] = "PyMuPDF-unrotated-points"
        candidate_display_bbox = _to_display_bbox(page, candidate["bbox"])
        candidate["raster_only"] = any(
            _intersection_over_smaller(candidate_display_bbox, scan_bbox) >= 0.65
            for scan_bbox in full_page_raster_boxes
        )
        candidate["path_mapping_status"] = (
            "requires_raster_semantic_mapping" if candidate["raster_only"] else "pending_writer_match"
        )
        candidate["review_required"] = True

    return candidates, {
        "page_number": page_number,
        "status": "completed",
        "opencv_version": cv2.__version__,
        "render_scale": scale,
        "detected_blank_lines": len(blanks),
        "detected_blank_boxes": len(boxes),
        "detected_arrows": len(arrows),
        "detected_arrows_open_or_triangle": len(open_arrows) + len(filled_arrows),
        "detected_arrows_connected_component": len(component_arrows),
        "detected_circled_marks": len(circles),
        "full_page_raster_regions_analyzed": len(full_page_raster_boxes),
        "embedded_image_regions_suppressed": len(embedded_image_boxes),
        "detected_grid_cells_suppressed": len(grid_indices),
        "enclosing_grid_borders_suppressed": len(enclosing_grid_indices),
        "visual_grid_regions_suppressed": len(detected_grid_boxes),
        "header_footer_candidates_suppressed": header_footer_suppressed,
        "top_running_band_suppressed": top_band_suppressed,
        "confirmed_footer_object_suppressed": footer_content_suppressed,
        "compact_filled_shape_regions_excluded": len(small_filled_shapes),
        "diagram_shape_regions_considered": len(diagram_shape_boxes),
        "blank_line_box_edges_suppressed": box_edge_suppressed,
        "blank_lines_inside_grid_suppressed": grid_line_suppressed,
        "blank_lines_overlapping_arrows_suppressed": arrow_overlap_suppressed,
        "shape_to_shape_connector_lines_suppressed": connector_line_suppressed,
        "candidate_count": len(candidates),
        "final_blank_line_candidates": final_kind_counts["blank_line"],
        "final_blank_box_candidates": final_kind_counts["blank_box"],
        "final_arrow_candidates": final_kind_counts["arrow"],
        "final_circle_candidates": final_kind_counts["circle"],
        "excluded_native_text_regions": len(text_boxes),
        "excluded_native_image_regions": len(embedded_image_boxes),
        "excluded_table_regions": len(protected_table_boxes),
        "writer_path_mapping_required": True,
    }
