from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

import pdfplumber


_PERSON_LABEL = re.compile(r"^[A-Z][a-z]+(?:[’'-][A-Za-z]+)?$")


def _bbox_union(boxes: list[tuple[float, float, float, float]]) -> list[float] | None:
    if not boxes:
        return None
    return [
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    ]


def _cell_role(
    row_index: int,
    column_index: int,
    text: str,
    *,
    first_column_is_row_header: bool,
) -> tuple[str, str | None, str]:
    """Return a conservative table-cell role, optional Scope, and rationale.

    The table-level detector decides whether the first column behaves like a
    row-header column. A non-empty first row is treated as column headers.
    """
    value = re.sub(r"\s+", " ", text or "").strip()
    if row_index == 0 and value:
        return "TH", "Column", "first_row_column_header"
    if row_index > 0 and column_index == 0 and value and first_column_is_row_header:
        if _PERSON_LABEL.fullmatch(value):
            reason = "short_person_name_row_header"
        else:
            reason = "consistent_first_column_row_label"
        return "TH", "Row", reason
    return "TD", None, "data_cell"


def _first_column_behaves_as_row_header(extracted: list[list[str | None]]) -> bool:
    """Infer a row-header column from the repeated table pattern, not a name alone."""
    if len(extracted) < 2:
        return False
    width = max((len(row) for row in extracted), default=0)
    if width < 3:
        return False
    first_row = list(extracted[0] or [])
    first_cell_header_blank = not (str(first_row[0] or "").strip() if first_row else "")
    first_col_values = [str(row[0] or "").strip() if row else "" for row in extracted[1:]]
    first_col_coverage = sum(bool(value) for value in first_col_values) / max(1, len(first_col_values))
    if first_col_coverage < 0.70:
        return False
    if first_cell_header_blank and any(str(value or "").strip() for value in first_row[1:]):
        return True
    # A proper-name first column often labels rows (for example, Jon/Sara)
    # even when the top-left header cell contains text such as "Name".
    populated_first_col = [value for value in first_col_values if value]
    if len(populated_first_col) == len(first_col_values) and all(
        _PERSON_LABEL.fullmatch(value) for value in populated_first_col
    ):
        return True

    body_cells = [str(value or "").strip() for row in extracted[1:] for value in row[1:]]
    if not body_cells:
        return False
    empty_ratio = sum(not value for value in body_cells) / len(body_cells)
    # This captures matrix/survey worksheets where the first column contains
    # row labels and the remaining cells are intentionally blank response slots.
    return empty_ratio >= 0.60


def _table_is_semantic_candidate(page: Any, table: Any, extracted: list[list[str | None]]) -> tuple[bool, dict[str, Any]]:
    rows = list(getattr(table, "rows", []) or [])
    row_count = len(rows)
    column_count = max((len(getattr(row, "cells", []) or []) for row in rows), default=0)
    bbox = tuple(float(value) for value in table.bbox)
    x0, top, x1, bottom = bbox
    width = max(0.0, x1 - x0)
    height = max(0.0, bottom - top)
    nonempty = sum(bool(cell and str(cell).strip()) for row in (extracted or []) for cell in row)

    # This filter was calibrated against every page in the 238-page supplied
    # reference set: 42 raw pdfplumber candidates -> 12 known table instances.
    # It is intentionally conservative and is not a universal table detector.
    reasons = {
        "row_count": row_count,
        "column_count": column_count,
        "nonempty_cells": nonempty,
        "bbox": list(bbox),
        "width_ratio": round(width / max(float(page.width), 1.0), 4),
        "height_pt": round(height, 2),
    }
    accepted = (
        row_count >= 2
        and column_count >= 3
        and width >= float(page.width) * 0.65
        and height >= 50.0
        and nonempty >= 5
    )
    return accepted, reasons



def _line_character_columns(line: dict[str, Any], *, gap_threshold: float) -> list[dict[str, Any]]:
    """Split one extracted text baseline at large physical gaps between columns."""
    chars = sorted(list(line.get("chars") or []), key=lambda char: float(char.get("x0", 0)))
    if not chars:
        return []
    groups: list[list[dict[str, Any]]] = []
    for char in chars:
        if not groups or float(char.get("x0", 0)) - float(groups[-1][-1].get("x1", 0)) > gap_threshold:
            groups.append([char])
        else:
            groups[-1].append(char)
    output: list[dict[str, Any]] = []
    for group in groups:
        # pdfplumber's character list commonly omits the literal space glyph
        # from positioned text. Reconstruct word gaps from the geometry before
        # using these fragments as cell text, otherwise generated P proposals
        # contain strings such as "Askingforfeelings" that cannot map back to
        # the original text-show operators.
        sizes = [float(char.get("size") or 0.0) for char in group if float(char.get("size") or 0.0) > 0]
        typical_size = sorted(sizes)[len(sizes) // 2] if sizes else 10.0
        word_gap = max(1.1, typical_size * 0.17)
        pieces: list[str] = []
        previous: dict[str, Any] | None = None
        for char in group:
            if previous is not None:
                gap = float(char.get("x0", 0)) - float(previous.get("x1", 0))
                if gap >= word_gap:
                    pieces.append(" ")
            pieces.append(str(char.get("text") or ""))
            previous = char
        text = "".join(pieces).strip()
        if not text:
            continue
        output.append({
            "text": re.sub(r"\s+", " ", text),
            "bbox": [
                min(float(char["x0"]) for char in group),
                min(float(char["top"]) for char in group),
                max(float(char["x1"]) for char in group),
                max(float(char["bottom"]) for char in group),
            ],
        })
    return output


def _detect_framed_two_column_reference_chart(
    page: Any, page_number: int, existing_proposals: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Infer a two-column reference table from a framed panel and repeated text columns.

    This handles worksheet reference charts whose cells are laid out as two text
    columns but have no full internal grid for pdfplumber's table finder. It
    deliberately requires a panel frame, a full-width header separator, and at
    least three repeated paired baselines. Large exercise panels with one text
    column therefore remain ordinary content rather than being misclassified.
    """
    proposals: list[dict[str, Any]] = []
    diagnostics: dict[str, Any] = {"inferred_two_column_tables": 0, "inferred_candidates_rejected": []}
    if any(row.get("tag_role") == "Table" and row.get("page_number") == page_number for row in existing_proposals):
        return proposals, diagnostics

    width = float(page.width)
    gap_threshold = max(26.0, width * 0.04)
    text_lines = page.extract_text_lines(strip=True, return_chars=True) or []
    rect_candidates = []
    for rect in getattr(page, "rects", []) or []:
        rw = float(rect.get("x1", 0)) - float(rect.get("x0", 0))
        rh = float(rect.get("bottom", 0)) - float(rect.get("top", 0))
        if rw >= width * 0.55 and rh >= 80.0:
            rect_candidates.append(rect)

    # Prefer the innermost frame: many designed worksheets use a shadow plus
    # a thin inset border around the same chart.
    rect_candidates.sort(key=lambda rect: (
        (float(rect.get("x1", 0)) - float(rect.get("x0", 0)))
        * (float(rect.get("bottom", 0)) - float(rect.get("top", 0)))
    ))
    for rect_index, rect in enumerate(rect_candidates):
        x0, x1 = float(rect["x0"]), float(rect["x1"])
        top, bottom = float(rect["top"]), float(rect["bottom"])
        panel_width = x1 - x0
        panel_height = bottom - top
        if panel_width <= 0 or panel_height <= 0:
            continue
        header_rules = [line for line in (getattr(page, "lines", []) or [])
                        if abs(float(line.get("x0", 0)) - x0) <= 12.0
                        and abs(float(line.get("x1", 0)) - x1) <= 12.0
                        and top + 8.0 <= float(line.get("top", -1)) <= top + panel_height * 0.42
                        and float(line.get("height", 0)) <= 1.5]
        if not header_rules:
            continue
        separator_y = min(float(line["top"]) for line in header_rules)
        fragments: list[dict[str, Any]] = []
        for line in text_lines:
            if float(line.get("top", -1)) < top or float(line.get("bottom", 10**9)) > bottom:
                continue
            for fragment in _line_character_columns(line, gap_threshold=gap_threshold):
                fb = fragment["bbox"]
                if fb[0] >= x0 - 5.0 and fb[2] <= x1 + 5.0:
                    fragments.append(fragment)
        if not fragments:
            continue

        # Establish stable anchors by clustering fragment starts.
        starts = sorted(fragment["bbox"][0] for fragment in fragments)
        anchor_clusters: list[list[float]] = []
        for value in starts:
            if not anchor_clusters or value - sum(anchor_clusters[-1]) / len(anchor_clusters[-1]) > 18.0:
                anchor_clusters.append([value])
            else:
                anchor_clusters[-1].append(value)
        anchors = [sum(group) / len(group) for group in anchor_clusters if len(group) >= 2]
        if len(anchors) < 2:
            diagnostics["inferred_candidates_rejected"].append({"rect_index": rect_index, "reason": "insufficient_repeated_columns"})
            continue
        left_anchor, right_anchor = anchors[0], anchors[-1]
        if right_anchor - left_anchor < 70.0 or len(anchors) > 2:
            diagnostics["inferred_candidates_rejected"].append({"rect_index": rect_index, "reason": "not_a_two_column_layout", "anchors": [round(v, 1) for v in anchors]})
            continue

        left_fragments = [f for f in fragments if abs(f["bbox"][0] - left_anchor) <= 18.0]
        right_fragments = [f for f in fragments if abs(f["bbox"][0] - right_anchor) <= 18.0]
        # Paired baselines are the key safeguard against classifying a boxed
        # prompt with a single long text line as a reference chart.
        paired_count = 0
        for left_fragment in left_fragments:
            ly = (left_fragment["bbox"][1] + left_fragment["bbox"][3]) / 2.0
            if any(abs(ly - (right["bbox"][1] + right["bbox"][3]) / 2.0) <= 3.5 for right in right_fragments):
                paired_count += 1
        if len(left_fragments) < 3 or len(right_fragments) < 4 or paired_count < 3:
            diagnostics["inferred_candidates_rejected"].append({
                "rect_index": rect_index, "reason": "insufficient_paired_baselines",
                "left_fragments": len(left_fragments), "right_fragments": len(right_fragments),
                "paired_baselines": paired_count,
            })
            continue

        header_left = [f for f in left_fragments if f["bbox"][1] < separator_y]
        header_right = [f for f in right_fragments if f["bbox"][1] < separator_y]
        body_left = sorted([f for f in left_fragments if f["bbox"][1] > separator_y], key=lambda f: f["bbox"][1])
        body_right = sorted([f for f in right_fragments if f["bbox"][1] > separator_y], key=lambda f: f["bbox"][1])
        if not header_left or not header_right or len(body_left) < 2:
            diagnostics["inferred_candidates_rejected"].append({"rect_index": rect_index, "reason": "missing_header_or_body"})
            continue

        table_id = f"p{page_number:04d}-inferred-two-column-table-{rect_index + 1:02d}"
        # Place the cell boundary in the actual whitespace gutter, not halfway
        # between column starts: a long left-column question may extend far to
        # the right of its starting anchor.
        left_content_end = max(float(fragment["bbox"][2]) for fragment in left_fragments)
        right_content_start = min(float(fragment["bbox"][0]) for fragment in right_fragments)
        if right_content_start - left_content_end < 18.0:
            diagnostics["inferred_candidates_rejected"].append({"rect_index": rect_index, "reason": "columns_do_not_have_a_clear_gutter"})
            continue
        mid_x = (left_content_end + right_content_start) / 2.0
        header_top = min(header_left[0]["bbox"][1], header_right[0]["bbox"][1]) - 5.0
        proposals.append({
            "element_id": table_id, "page_number": page_number,
            "tag_role": "Table", "suggested_role": "Table",
            "activity_role": "inferred_reference_chart",
            "text": "", "bbox": [x0, top, x1, bottom], "confidence": 0.84,
            "evidence": ["framed_reference_chart_panel", "header_separator_rule", "repeated_two_column_text_anchors"],
            "review_required": True,
            "table_evidence": {"row_count": 4, "column_count": 2, "column_anchors": [round(left_anchor, 2), round(right_anchor, 2)], "paired_baselines": paired_count},
        })

        def add_row(row_index: int, y_top: float, y_bottom: float, left_cell_text: str, right_cell_text: str, header: bool = False) -> None:
            row_id = f"{table_id}-tr-{row_index:03d}"
            proposals.append({
                "element_id": row_id, "parent_proposal_id": table_id,
                "page_number": page_number, "tag_role": "TR", "suggested_role": "TR",
                "activity_role": "table_row", "text": "",
                "bbox": [x0, y_top, x1, y_bottom], "confidence": 0.84,
                "evidence": ["inferred_two_column_reference_chart_row"], "review_required": True,
            })
            for col_index, (cell_text, cell_box) in enumerate((
                (left_cell_text, [x0, y_top, mid_x, y_bottom]),
                (right_cell_text, [mid_x, y_top, x1, y_bottom]),
            ), start=1):
                role = "TH" if header else "TD"
                cell_id = f"{row_id}-c{col_index:02d}"
                proposals.append({
                    "element_id": cell_id, "parent_proposal_id": row_id,
                    "page_number": page_number, "tag_role": role, "suggested_role": role,
                    "activity_role": "table_header_cell" if header else "table_data_cell",
                    # Retain extracted text until the table ownership pass
                    # creates one child P proposal and then clears text on TH/TD.
                    "text": re.sub(r"\s+", " ", str(cell_text or "")).strip(),
                    "bbox": cell_box, "confidence": 0.82,
                    "evidence": ["inferred_two_column_reference_chart_cell"], "review_required": True,
                    **({"scope": "Column"} if header else {}),
                })

        header_text_left = "\n".join(f["text"] for f in sorted(header_left, key=lambda f: f["bbox"][1]))
        header_text_right = "\n".join(f["text"] for f in sorted(header_right, key=lambda f: f["bbox"][1]))
        add_row(1, top, separator_y, header_text_left, header_text_right, header=True)

        # Every left-column prompt begins a data row; right-column lines are
        # assigned until the next left prompt, preserving multi-line answers.
        left_starts = [float(f["bbox"][1]) for f in body_left]
        row_starts: list[float] = []
        for y in left_starts:
            if not row_starts or y - row_starts[-1] > 7.0:
                row_starts.append(y)
        if len(row_starts) < 2:
            diagnostics["inferred_candidates_rejected"].append({"rect_index": rect_index, "reason": "not_enough_prompt_rows"})
            # Remove the just-created header/table proposals rather than leave an incomplete tree.
            proposals = [row for row in proposals if not (str(row.get("element_id") or "").startswith(table_id))]
            continue
        body_top = separator_y
        for row_position, start_y in enumerate(row_starts):
            row_index = row_position + 2
            next_y = row_starts[row_position + 1] if row_position + 1 < len(row_starts) else bottom
            left_group = [f for f in body_left if start_y - 4.0 <= f["bbox"][1] < next_y]
            right_group = [f for f in body_right if start_y - 4.0 <= f["bbox"][1] < next_y]
            if not left_group:
                continue
            y_top = body_top if row_index == 2 else start_y - 2.0
            y_bottom = next_y if next_y < bottom else bottom
            add_row(row_index, y_top, y_bottom,
                    "\n".join(f["text"] for f in sorted(left_group, key=lambda f: f["bbox"][1])),
                    "\n".join(f["text"] for f in sorted(right_group, key=lambda f: f["bbox"][1])))

        diagnostics["inferred_two_column_tables"] += 1
        diagnostics["inferred_two_column_table_evidence"] = {
            "bbox": [round(v, 2) for v in (x0, top, x1, bottom)],
            "column_anchors": [round(left_anchor, 2), round(right_anchor, 2)],
            "paired_baselines": paired_count,
            "body_rows": len(row_starts),
        }
        break
    return proposals, diagnostics


def detect_page_table_proposals(page: Any, page_number: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Detect high-confidence table candidates on one pdfplumber page.

    Returns structure proposals for Table, TR, TH and TD. Empty cells with a
    usable geometric cell box are retained as empty structure elements.
    """
    proposals: list[dict[str, Any]] = []
    raw_count = 0
    accepted_count = 0
    rejected: list[dict[str, Any]] = []
    try:
        tables = page.find_tables()
    except Exception as exc:
        return [], {
            "page_number": page_number,
            "raw_candidates": 0,
            "accepted_tables": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }

    for table_index, table in enumerate(tables, start=1):
        raw_count += 1
        try:
            extracted = table.extract() or []
            accepted, evidence = _table_is_semantic_candidate(page, table, extracted)
            if not accepted:
                rejected.append({"table_index": table_index, **evidence})
                continue

            accepted_count += 1
            table_id = f"p{page_number:04d}-table-{accepted_count:02d}"
            table_bbox = [float(value) for value in table.bbox]
            table_rows = list(getattr(table, "rows", []) or [])
            indexed_rows: list[tuple[float, int, Any]] = []
            for original_index, row in enumerate(table_rows):
                row_cell_boxes = [box for box in (getattr(row, "cells", []) or []) if box]
                top_values = [float(box[1]) for box in row_cell_boxes if len(box) >= 4]
                row_top = min(top_values) if top_values else float("inf")
                indexed_rows.append((row_top, original_index, row))
            # pdfplumber's discovered row sequence can follow content-stream
            # order rather than visual order. Sort rows by their geometry before
            # assigning TH/TD roles and emitting TR children.
            indexed_rows.sort(key=lambda item: (item[0], item[1]))
            visual_extracted = [
                extracted[original_index] if original_index < len(extracted) else []
                for _row_top, original_index, _row in indexed_rows
            ]
            table_text = " ".join(
                re.sub(r"\s+", " ", str(cell or "")).strip()
                for row in visual_extracted for cell in row if cell and str(cell).strip()
            )
            proposals.append({
                "element_id": table_id,
                "page_number": page_number,
                "tag_role": "Table",
                "suggested_role": "Table",
                "activity_role": "data_table",
                "text": table_text,
                "bbox": table_bbox,
                "confidence": 0.88,
                "evidence": ["pdfplumber_find_tables", "multirow_multicolumn", "wide_grid_filter"],
                "review_required": True,
                "table_evidence": {
                    **evidence,
                    "first_column_is_row_header": _first_column_behaves_as_row_header(visual_extracted),
                },
            })

            first_column_is_row_header = _first_column_behaves_as_row_header(visual_extracted)
            for row_index, (_row_top, original_index, row) in enumerate(indexed_rows):
                cell_boxes = list(getattr(row, "cells", []) or [])
                row_boxes = [tuple(float(v) for v in box) for box in cell_boxes if box]
                row_bbox = _bbox_union(row_boxes)
                row_id = f"{table_id}-tr-{row_index + 1:03d}"
                proposals.append({
                    "element_id": row_id,
                    "parent_proposal_id": table_id,
                    "page_number": page_number,
                    "tag_role": "TR",
                    "suggested_role": "TR",
                    "activity_role": "table_row",
                    "text": " ".join(str(c or "").strip() for c in (visual_extracted[row_index] if row_index < len(visual_extracted) else []) if c),
                    "bbox": row_bbox,
                    "confidence": 0.88,
                    "evidence": ["pdfplumber_table_row_geometry"],
                    "review_required": True,
                })

                extracted_row = visual_extracted[row_index] if row_index < len(visual_extracted) else []
                for column_index, cell_box in enumerate(cell_boxes):
                    if not cell_box:
                        # None represents a geometry gap/spanned-cell continuation;
                        # do not invent a separate cell for it.
                        continue
                    cell_text = extracted_row[column_index] if column_index < len(extracted_row) else ""
                    role, scope, rationale = _cell_role(
                        row_index,
                        column_index,
                        str(cell_text or ""),
                        first_column_is_row_header=first_column_is_row_header,
                    )
                    cell_id = f"{table_id}-r{row_index + 1:03d}-c{column_index + 1:03d}"
                    proposal = {
                        "element_id": cell_id,
                        "parent_proposal_id": row_id,
                        "page_number": page_number,
                        "tag_role": role,
                        "suggested_role": role,
                        "activity_role": "table_header_cell" if role == "TH" else "table_data_cell",
                        "text": re.sub(r"\s+", " ", str(cell_text or "")).strip(),
                        "bbox": [float(value) for value in cell_box],
                        "confidence": 0.84 if role == "TH" else 0.82,
                        "evidence": ["pdfplumber_table_cell_geometry", rationale],
                        "review_required": True,
                    }
                    if scope:
                        proposal["scope"] = scope
                    proposals.append(proposal)
        except Exception as exc:
            rejected.append({"table_index": table_index, "error": f"{type(exc).__name__}: {exc}"})

    inferred_proposals, inferred_meta = _detect_framed_two_column_reference_chart(
        page, page_number, proposals
    )
    if inferred_proposals:
        proposals.extend(inferred_proposals)
        accepted_count += int(inferred_meta.get("inferred_two_column_tables", 0))

    return proposals, {
        "page_number": page_number,
        "raw_candidates": raw_count + int(inferred_meta.get("inferred_two_column_tables", 0)),
        "accepted_tables": accepted_count,
        "rejected_candidates": rejected,
        **inferred_meta,
    }


def nest_content_proposals_in_table_cells(
    page_proposals: list[dict[str, Any]],
    table_proposals: list[dict[str, Any]],
) -> int:
    """Nest P/H/L containers inside the smallest table cell containing them."""
    cells = [row for row in table_proposals if row.get("tag_role") in {"TH", "TD"} and row.get("bbox")]
    nested = 0
    attachable_roles = {"P", "H1", "H2", "L"}
    for proposal in page_proposals:
        if proposal.get("tag_role") not in attachable_roles or proposal.get("parent_proposal_id"):
            continue
        bbox = proposal.get("bbox")
        if not bbox or len(bbox) != 4:
            continue
        x0, y0, x1, y1 = (float(v) for v in bbox)
        area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
        if area <= 0:
            continue
        candidates: list[tuple[float, dict[str, Any]]] = []
        for cell in cells:
            cx0, cy0, cx1, cy1 = (float(v) for v in cell["bbox"])
            ix0, iy0 = max(x0, cx0), max(y0, cy0)
            ix1, iy1 = min(x1, cx1), min(y1, cy1)
            intersection = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
            if intersection / area >= 0.85:
                cell_area = max(0.0, cx1 - cx0) * max(0.0, cy1 - cy0)
                candidates.append((cell_area, cell))
        if candidates:
            _area, chosen = min(candidates, key=lambda item: item[0])
            proposal["parent_proposal_id"] = chosen["element_id"]
            proposal.setdefault("evidence", []).append("nested_inside_table_cell")
            proposal["writer_allow_multiple_text_objects"] = True
            proposal["multi_text_object_mapping"] = "same_logical_table_cell"
            nested += 1
    return nested


def _bbox_intersection_area(box_a: list[float], box_b: list[float]) -> float:
    ax0, ay0, ax1, ay1 = (float(v) for v in box_a)
    bx0, by0, bx1, by1 = (float(v) for v in box_b)
    return (
        max(0.0, min(ax1, bx1) - max(ax0, bx0))
        * max(0.0, min(ay1, by1) - max(ay0, by0))
    )


def _bbox_area(box: list[float]) -> float:
    x0, y0, x1, y1 = (float(v) for v in box)
    return max(0.0, x1 - x0) * max(0.0, y1 - y0)


def _best_list_body_owner(
    table: dict[str, Any], list_bodies: list[dict[str, Any]], *, max_gap_pt: float = 52.0
) -> dict[str, Any] | None:
    """Find the preceding exercise LBody that owns a nearby table.

    Tables are often placed immediately below the instruction rather than
    inside the instruction's text bbox. A pure containment test therefore
    misses common worksheet layouts. This combines table-area overlap, x-axis
    alignment and a bounded vertical gap, then selects the nearest preceding
    LBody so unrelated earlier exercises are not captured.
    """
    table_box = [float(v) for v in table.get("bbox", [])]
    if len(table_box) != 4:
        return None
    tx0, ty0, tx1, ty1 = table_box
    table_area = _bbox_area(table_box)
    table_width = max(1.0, tx1 - tx0)
    candidates: list[tuple[float, float, dict[str, Any]]] = []
    for body in list_bodies:
        body_box = body.get("bbox")
        if not isinstance(body_box, (list, tuple)) or len(body_box) != 4:
            continue
        bx0, by0, bx1, by1 = (float(v) for v in body_box)
        if by0 > ty0 + 5.0:
            continue
        vertical_gap = ty0 - by1
        overlap_area = _bbox_intersection_area(table_box, [bx0, by0, bx1, by1])
        table_coverage = overlap_area / table_area if table_area > 0 else 0.0
        horizontal_overlap = max(0.0, min(tx1, bx1) - max(tx0, bx0)) / table_width
        left_edge_delta = abs(tx0 - bx0)
        is_overlapping = table_coverage >= 0.18
        is_following = (
            -8.0 <= vertical_gap <= max_gap_pt
            and (horizontal_overlap >= 0.22 or left_edge_delta <= 44.0)
        )
        if not (is_overlapping or is_following):
            continue
        # Prefer a body that touches/overlaps the table or has the smallest
        # positive gap; use stronger horizontal alignment as the tie-breaker.
        gap_score = 0.0 if is_overlapping else max(0.0, vertical_gap)
        candidates.append((gap_score, -max(horizontal_overlap, table_coverage), body))
    if not candidates:
        return None
    candidates.sort(key=lambda row: (row[0], row[1]))
    return candidates[0][2]


def reconcile_table_content_ownership(
    page_proposals: list[dict[str, Any]],
    table_proposals: list[dict[str, Any]],
) -> dict[str, int]:
    """Assign a single semantic owner to each detected table-cell text run.

    A table can be a child of an exercise LBody, but its populated cells own
    their text through nested P elements. The TH/TD proposals themselves are
    text-neutral so the writer never has two competing candidates for a cell.
    """
    tables = [row for row in table_proposals if row.get("tag_role") == "Table" and row.get("bbox")]
    cells = [row for row in table_proposals if row.get("tag_role") in {"TH", "TD"} and row.get("bbox")]
    page_numbers = {int(row.get("page_number") or 0) for row in tables}
    list_bodies = [
        row for row in page_proposals
        if row.get("tag_role") == "LBody"
        and int(row.get("page_number") or 0) in page_numbers
        and row.get("bbox")
    ]

    attached_tables = 0
    created_cell_paragraphs = 0
    cell_by_table_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    row_to_table = {
        str(row.get("element_id")): str(row.get("parent_proposal_id") or "")
        for row in table_proposals if row.get("tag_role") == "TR"
    }
    for cell in cells:
        table_id = row_to_table.get(str(cell.get("parent_proposal_id") or ""))
        if table_id:
            cell_by_table_id[table_id].append(cell)

    for table in tables:
        page_number = int(table.get("page_number") or 0)
        same_page_bodies = [body for body in list_bodies if int(body.get("page_number") or 0) == page_number]
        owner = _best_list_body_owner(table, same_page_bodies)
        if owner is not None and not table.get("parent_proposal_id"):
            table["parent_proposal_id"] = owner["element_id"]
            table.setdefault("evidence", []).append("table_first_attached_to_nearest_exercise_lbody")
            attached_tables += 1

        for cell in cell_by_table_id.get(str(table.get("element_id")), []):
            raw_text = str(cell.get("text") or "")
            cell_text = re.sub(r"\s+", " ", raw_text).strip()
            # A populated cell's text is represented only by its nested P.
            cell["source_cell_text"] = raw_text
            cell["text"] = ""
            if not cell_text:
                continue
            cell_id = str(cell.get("element_id") or "")
            page_proposals.append({
                "element_id": f"{cell_id}-content-p",
                "page_number": page_number,
                "tag_role": "P",
                "suggested_role": "P",
                "activity_role": "table_cell_paragraph",
                "text": cell_text,
                "bbox": list(cell["bbox"]),
                "confidence": float(cell.get("confidence") or 0.82),
                "evidence": ["table_first_cell_text_ownership", "text_show_runs_reserved_for_cell_p"],
                "review_required": True,
                "parent_proposal_id": cell_id,
                # Allow reuse only when the detected cell text itself spans
                # multiple visual lines. A short repeated header (for example,
                # "Noun" in two charts) must be consumed by its own cell, not
                # reused by the first matching cell from another table.
                "writer_allow_multiple_text_objects": len(cell_text.split()) > 1,
                "writer_text_object_limit": max(1, len(cell_text.split())),
                "multi_text_object_mapping": "same_logical_table_cell",
                "case_sensitive_mapping": True,
            })
            created_cell_paragraphs += 1

    return {
        "tables_attached_to_list_bodies": attached_tables,
        "table_cell_paragraphs_created": created_cell_paragraphs,
    }

def detect_table_rule(
    plumber_page: Any,
    page_number: int,
    existing_proposals: list[dict[str, Any]],
) -> dict[str, Any]:
    """Detect table geometry before list/paragraph rules; ownership is reconciled later."""
    table_proposals, table_meta = detect_page_table_proposals(plumber_page, page_number)
    return {
        "proposals": table_proposals,
        "metadata": {**table_meta, "nested_content_proposals": 0},
        "table_bboxes": [
            row["bbox"] for row in table_proposals
            if row.get("tag_role") == "Table" and row.get("bbox")
        ],
    }
