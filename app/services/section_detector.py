from __future__ import annotations

"""Conservative page-section and visual-region ownership detection.

This module creates spatial ownership metadata before text occurrence matching.
It does not classify semantic tags or modify the PDF. A page may contain
numbered activity sections (for example, ``1 Read`` and ``2 Work in pairs``)
and independent framed regions (cards, tables, Partner A/B panels). Physical
word occurrences inherit the narrowest reliable region and its parent section.
"""

from typing import Any, Iterable
import re

from .position_aware_text import _valid_bbox


_ACTIVITY_RE = re.compile(
    r"^\s*(?P<number>\d{1,2})\s*[.)]?\s+"
    r"(?P<verb>read|work|write|match|complete|look|listen|watch|think|choose|"
    r"circle|check|answer|discuss|talk|imagine|brainstorm|ask|fill|put|use|"
    r"rewrite|describe|tell|share|find|make|say|order|select|label|draw|"
    r"compare|create|interview|research|summarize|plan|predict|review|"
    r"underline|correct|number|identify|classify|discuss)\b",
    re.IGNORECASE,
)


def _box_area(box: Iterable[float]) -> float:
    x0, y0, x1, y1 = [float(value) for value in box]
    return max(0.0, x1 - x0) * max(0.0, y1 - y0)


def _intersection(a: list[float], b: list[float]) -> float:
    return (
        max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
        * max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    )


def _overlap_ratio_of_box(box: list[float], container: list[float]) -> float:
    return _intersection(box, container) / max(0.01, _box_area(box))


def _line_segments(page: Any) -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float]]]:
    """Collect long native horizontal and vertical drawing segments."""
    horizontal: list[tuple[float, float, float]] = []  # y, x0, x1
    vertical: list[tuple[float, float, float]] = []    # x, y0, y1
    try:
        drawings = page.get_drawings()
    except Exception:
        drawings = []
    for drawing in drawings:
        for item in drawing.get("items", []):
            if not item or item[0] != "l" or len(item) < 3:
                continue
            try:
                p1, p2 = item[1], item[2]
                x0, y0 = float(p1.x), float(p1.y)
                x1, y1 = float(p2.x), float(p2.y)
            except Exception:
                continue
            if abs(y1 - y0) <= 1.25 and abs(x1 - x0) >= 70.0:
                horizontal.append(((y0 + y1) / 2.0, min(x0, x1), max(x0, x1)))
            elif abs(x1 - x0) <= 1.25 and abs(y1 - y0) >= 35.0:
                vertical.append(((x0 + x1) / 2.0, min(y0, y1), max(y0, y1)))
    return horizontal, vertical


def _dedupe_boxes(rows: list[tuple[list[float], str]]) -> list[tuple[list[float], str]]:
    """Merge near-identical frame paths while retaining distinct sibling panels."""
    output: list[tuple[list[float], str]] = []
    for box, kind in sorted(rows, key=lambda row: (_box_area(row[0]), row[0][1], row[0][0])):
        duplicate_index = None
        for index, (prior, _prior_kind) in enumerate(output):
            inter = _intersection(box, prior)
            smaller = min(_box_area(box), _box_area(prior))
            if smaller > 0 and inter / smaller >= 0.88:
                duplicate_index = index
                break
        if duplicate_index is None:
            output.append((box, kind))
            continue
        prior, prior_kind = output[duplicate_index]
        # Prefer the outer box when a card has a shadow/inner border.
        union = [min(box[0], prior[0]), min(box[1], prior[1]), max(box[2], prior[2]), max(box[3], prior[3])]
        output[duplicate_index] = (union, prior_kind if prior_kind == "table" else kind)
    return output


def _detect_frame_regions(page: Any, page_width: float, page_height: float) -> list[tuple[list[float], str]]:
    page_area = max(1.0, page_width * page_height)
    candidates: list[tuple[list[float], str]] = []

    # First use explicit rectangle drawing operators. This is the most reliable
    # cue for framed word banks, facts cards and Partner A/B conversation panels.
    try:
        drawings = page.get_drawings()
    except Exception:
        drawings = []
    for drawing in drawings:
        for item in drawing.get("items", []):
            if not item or item[0] != "re" or len(item) < 2:
                continue
            try:
                rect = item[1]
                box = [float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)]
            except Exception:
                continue
            width, height = box[2] - box[0], box[3] - box[1]
            area = _box_area(box)
            if (
                width >= page_width * 0.18
                and height >= max(28.0, page_height * 0.035)
                and area >= page_area * 0.008
                and width / max(height, 1.0) >= 1.25
                and area <= page_area * 0.78
            ):
                candidates.append((box, "framed_region"))

    # Some worksheet tables are drawn as independent horizontal and vertical
    # rules rather than a single rectangle operator. Reconstruct a region only
    # when all four sides have strong geometric support.
    horizontal, vertical = _line_segments(page)
    horizontal.sort(key=lambda row: row[0])
    vertical.sort(key=lambda row: row[0])
    for left_index, left in enumerate(vertical):
        for right in vertical[left_index + 1:]:
            width = right[0] - left[0]
            if width < page_width * 0.18:
                continue
            overlap_top = max(left[1], right[1])
            overlap_bottom = min(left[2], right[2])
            if overlap_bottom - overlap_top < max(45.0, page_height * 0.07):
                continue
            top_lines = [
                row for row in horizontal
                if overlap_top - 28.0 <= row[0] <= overlap_top + 5.0
                and min(row[2], right[0]) - max(row[1], left[0]) >= width * 0.78
            ]
            bottom_lines = [
                row for row in horizontal
                if overlap_bottom - 5.0 <= row[0] <= overlap_bottom + 28.0
                and min(row[2], right[0]) - max(row[1], left[0]) >= width * 0.78
            ]
            if not top_lines or not bottom_lines:
                continue
            top = max(top_lines, key=lambda row: row[2] - row[1])[0]
            bottom = max(bottom_lines, key=lambda row: row[2] - row[1])[0]
            box = [left[0], min(top, overlap_top), right[0], max(bottom, overlap_bottom)]
            width2, height2 = box[2] - box[0], box[3] - box[1]
            area = _box_area(box)
            if (
                width2 >= page_width * 0.18
                and height2 >= max(48.0, page_height * 0.07)
                and area >= page_area * 0.012
                and width2 / max(height2, 1.0) >= 1.2
                and area <= page_area * 0.78
            ):
                candidates.append((box, "ruled_panel"))

    # Large placed images may provide a visual boundary for selectable text
    # printed over a card image. They are used only as grouping regions, never
    # converted into Figure proposals by this module.
    try:
        for image_info in page.get_images(full=True):
            xref = int(image_info[0])
            for rect in page.get_image_rects(xref):
                box = [float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)]
                width, height = box[2] - box[0], box[3] - box[1]
                area = _box_area(box)
                if (
                    width >= page_width * 0.20
                    and height >= page_height * 0.06
                    and width / max(height, 1.0) >= 1.2
                    and page_area * 0.01 <= area <= page_area * 0.78
                ):
                    candidates.append((box, "image_panel"))
    except Exception:
        pass

    return _dedupe_boxes(candidates)


def _activity_anchors(
    lines: list[dict[str, Any]],
    regions: list[tuple[list[float], str]],
    page_number: int,
) -> list[dict[str, Any]]:
    anchors: list[dict[str, Any]] = []
    for line_index, line in enumerate(lines):
        text = str(line.get("text") or "").strip()
        bbox = _valid_bbox(line.get("bbox"))
        if not text or bbox is None or len(text) > 220:
            continue
        match = _ACTIVITY_RE.match(text)
        if not match:
            continue
        center_x = (bbox[0] + bbox[2]) / 2.0
        center_y = (bbox[1] + bbox[3]) / 2.0
        # Numbered questions inside cards/tables are not page-level activity
        # boundaries. A genuine activity instruction normally sits outside its
        # own framed content region.
        if any(
            box[0] - 1.5 <= center_x <= box[2] + 1.5
            and box[1] - 1.5 <= center_y <= box[3] + 1.5
            for box, _kind in regions
        ):
            continue
        number = match.group("number")
        verb = match.group("verb").casefold()
        anchors.append({
            "page_number": int(page_number),
            "anchor_index": int(line_index),
            "activity_number": number,
            "activity_verb": verb,
            "anchor_text": text,
            "bbox": bbox,
            "y": center_y,
        })
    anchors.sort(key=lambda row: (row["y"], row["bbox"][0], row["anchor_index"]))

    # Multiple copies of the same extracted anchor line can occur in a PDF's
    # text layer. Collapse only near-identical geometry/text pairs.
    deduped: list[dict[str, Any]] = []
    for anchor in anchors:
        if any(
            anchor["activity_number"] == prior["activity_number"]
            and anchor["anchor_text"].casefold() == prior["anchor_text"].casefold()
            and abs(anchor["y"] - prior["y"]) <= 2.0
            and abs(anchor["bbox"][0] - prior["bbox"][0]) <= 3.0
            for prior in deduped
        ):
            continue
        deduped.append(anchor)
    return deduped


def detect_page_sections(
    page: Any,
    page_number: int,
    blocks: list[dict[str, Any]],
    table_proposals: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build hierarchical page activity sections and framed subregions.

    ``blocks`` contains the page's extracted text blocks and line records.
    A section starts at a numbered activity instruction and ends at the next
    activity instruction. Large framed/table/image panels become independent
    child regions, so Partner A and Partner B remain separate even when they
    belong to the same numbered activity.
    """
    page_width = float(page.rect.width)
    page_height = float(page.rect.height)
    lines = [line for block in blocks for line in block.get("lines", [])]
    regions = _detect_frame_regions(page, page_width, page_height)
    for table in table_proposals or []:
        if str(table.get("tag_role") or "") != "Table":
            continue
        box = _valid_bbox(table.get("bbox"))
        if box:
            regions.append((box, "table"))
    regions = _dedupe_boxes(regions)

    anchors = _activity_anchors(lines, regions, page_number)
    sections: list[dict[str, Any]] = []
    if anchors:
        first_y = max(0.0, anchors[0]["bbox"][1] - 2.0)
        if first_y > 12.0:
            sections.append({
                "section_id": f"p{page_number:04d}-section-prelude",
                "page_number": int(page_number),
                "section_kind": "page_prelude",
                "section_label": "Page prelude",
                "anchor_text": None,
                "bbox": [0.0, 0.0, page_width, first_y],
            })
        for index, anchor in enumerate(anchors):
            top = max(0.0, float(anchor["bbox"][1]) - 2.0)
            next_top = (
                max(top + 2.0, float(anchors[index + 1]["bbox"][1]) - 2.0)
                if index + 1 < len(anchors) else page_height
            )
            label = f"Activity {anchor['activity_number']} — {anchor['activity_verb'].title()}"
            sections.append({
                "section_id": f"p{page_number:04d}-section-a{index + 1:02d}-{anchor['activity_number']}",
                "page_number": int(page_number),
                "section_kind": "numbered_activity",
                "section_label": label,
                "activity_number": anchor["activity_number"],
                "activity_verb": anchor["activity_verb"],
                "anchor_text": anchor["anchor_text"],
                "anchor_bbox": list(anchor["bbox"]),
                "bbox": [0.0, top, page_width, next_top],
            })
    else:
        sections.append({
            "section_id": f"p{page_number:04d}-section-default",
            "page_number": int(page_number),
            "section_kind": "page_default",
            "section_label": "Page content",
            "anchor_text": None,
            "bbox": [0.0, 0.0, page_width, page_height],
        })

    def section_for_point(x: float, y: float) -> dict[str, Any] | None:
        candidates = [
            section for section in sections
            if section["bbox"][1] - 0.5 <= y <= section["bbox"][3] + 0.5
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda row: abs(((row["bbox"][1] + row["bbox"][3]) / 2.0) - y))

    region_rows: list[dict[str, Any]] = []
    for index, (box, kind) in enumerate(sorted(regions, key=lambda row: (row[0][1], row[0][0], _box_area(row[0]))), start=1):
        center_x = (box[0] + box[2]) / 2.0
        center_y = (box[1] + box[3]) / 2.0
        owner_section = section_for_point(center_x, center_y)
        region_rows.append({
            "region_id": f"p{page_number:04d}-region-r{index:03d}",
            "page_number": int(page_number),
            "region_type": kind,
            "bbox": list(box),
            "section_id": owner_section["section_id"] if owner_section else None,
            "section_label": owner_section["section_label"] if owner_section else None,
        })

    return {
        "page_number": int(page_number),
        "page_width": page_width,
        "page_height": page_height,
        "sections": sections,
        "regions": region_rows,
        "activity_anchor_count": len(anchors),
        "framed_region_count": len(region_rows),
        "method": "numbered_activity_anchor_plus_native_frame_table_image_regions_v1",
    }


def resolve_bbox_ownership(bbox: Any, section_model: dict[str, Any]) -> dict[str, Any]:
    """Resolve one bbox to a section and optional smallest containing region."""
    box = _valid_bbox(bbox)
    if box is None:
        return {"section_id": None, "region_id": None, "section_status": "no_bbox", "region_status": "no_bbox"}
    center_x = (box[0] + box[2]) / 2.0
    center_y = (box[1] + box[3]) / 2.0
    sections = list(section_model.get("sections", []))
    section_candidates = [
        row for row in sections
        if row.get("bbox") and float(row["bbox"][1]) - 0.5 <= center_y <= float(row["bbox"][3]) + 0.5
    ]
    if not section_candidates:
        section = sections[-1] if sections else None
        section_status = "fallback_page_section" if section else "unresolved"
    else:
        section = min(
            section_candidates,
            key=lambda row: abs(((float(row["bbox"][1]) + float(row["bbox"][3])) / 2.0) - center_y),
        )
        section_status = "matched_activity_section" if section.get("section_kind") == "numbered_activity" else "matched_page_section"

    # A proposal bbox that substantially spans two activity sections must not
    # inherit whichever section happens to contain its centre. This catches
    # broad union boxes that could otherwise pull a matching phrase across an
    # activity boundary.
    overlapping_sections = [
        row for row in sections
        if row.get("bbox") and _overlap_ratio_of_box(box, [float(v) for v in row["bbox"]]) >= 0.14
    ]
    if len(overlapping_sections) > 1:
        return {
            "section_id": None,
            "section_label": None,
            "section_status": "ambiguous_bbox_crosses_sections",
            "region_id": None,
            "region_type": None,
            "region_status": "not_resolved_cross_section_bbox",
            "region_candidate_ids": [],
            "section_candidate_ids": [row.get("section_id") for row in overlapping_sections],
            "section_review_required": True,
        }

    candidate_regions: list[tuple[float, float, dict[str, Any]]] = []
    for region in section_model.get("regions", []):
        region_box = _valid_bbox(region.get("bbox"))
        if region_box is None:
            continue
        if section and region.get("section_id") not in {None, section.get("section_id")}:
            continue
        if not (region_box[0] - 1.0 <= center_x <= region_box[2] + 1.0 and region_box[1] - 1.0 <= center_y <= region_box[3] + 1.0):
            continue
        area = _box_area(box)
        coverage = _intersection(box, region_box) / max(0.01, area)
        if coverage >= 0.72:
            candidate_regions.append((_box_area(region_box), coverage, region))

    overlapping_regions = [
        row for row in section_model.get("regions", [])
        if row.get("bbox") and _overlap_ratio_of_box(box, [float(v) for v in row["bbox"]]) >= 0.14
    ]
    if len(overlapping_regions) > 1 and not candidate_regions:
        return {
            "section_id": section.get("section_id") if section else None,
            "section_label": section.get("section_label") if section else None,
            "section_status": section_status,
            "region_id": None,
            "region_type": None,
            "region_status": "ambiguous_bbox_crosses_regions",
            "region_candidate_ids": [row.get("region_id") for row in overlapping_regions],
            "section_candidate_ids": [],
            "section_review_required": True,
        }

    candidate_regions.sort(key=lambda row: row[0])
    region = candidate_regions[0][2] if candidate_regions else None
    region_status = "matched_containing_region" if region else "no_containing_region"
    ambiguous = False
    if len(candidate_regions) > 1:
        smallest, second = candidate_regions[0], candidate_regions[1]
        if second[0] <= smallest[0] * 1.08 and abs(second[1] - smallest[1]) <= 0.04:
            ambiguous = True
            region = None
            region_status = "ambiguous_overlapping_regions"

    return {
        "section_id": section.get("section_id") if section else None,
        "section_label": section.get("section_label") if section else None,
        "section_status": section_status,
        "region_id": region.get("region_id") if region else None,
        "region_type": region.get("region_type") if region else None,
        "region_status": region_status,
        "region_candidate_ids": [row[2].get("region_id") for row in candidate_regions] if ambiguous else [],
        "section_review_required": bool(ambiguous),
    }


def apply_section_ownership_to_occurrences(
    occurrences: list[dict[str, Any]], section_model: dict[str, Any]
) -> dict[str, int]:
    for occurrence in occurrences:
        resolved = resolve_bbox_ownership(occurrence.get("bbox"), section_model)
        occurrence.update(resolved)
    return {
        "occurrence_count": len(occurrences),
        "occurrences_with_section": sum(1 for row in occurrences if row.get("section_id")),
        "occurrences_with_region": sum(1 for row in occurrences if row.get("region_id")),
        "occurrences_with_ambiguous_region": sum(1 for row in occurrences if row.get("section_review_required")),
    }


def apply_section_ownership_to_lines(
    blocks: list[dict[str, Any]], section_model: dict[str, Any]
) -> None:
    for block in blocks:
        for line in block.get("lines", []):
            line.update(resolve_bbox_ownership(line.get("bbox"), section_model))


def apply_section_ownership_to_proposals(
    proposals: list[dict[str, Any]], section_model: dict[str, Any]
) -> dict[str, int]:
    eligible = 0
    ambiguous = 0
    text_roles = {"P", "H1", "H2", "H3", "H4", "H5", "H6", "LI", "Lbl", "LBody", "TH", "TD", "Span"}
    for proposal in proposals:
        if not _valid_bbox(proposal.get("bbox")):
            continue
        resolved = resolve_bbox_ownership(proposal.get("bbox"), section_model)
        proposal.update(resolved)
        if resolved.get("section_id"):
            eligible += 1
        # Empty structural containers (L/LI/LBody) can legitimately span
        # child regions. Only text-bearing proposals need occurrence review.
        has_text = bool(
            str(proposal.get("text") or proposal.get("source_cell_text") or proposal.get("actual_text") or "").strip()
        )
        if resolved.get("section_review_required") and str(proposal.get("tag_role") or "") in text_roles and has_text:
            proposal["position_review_required"] = True
            ambiguous += 1
    return {"proposals_with_section": eligible, "proposals_with_ambiguous_region": ambiguous}
