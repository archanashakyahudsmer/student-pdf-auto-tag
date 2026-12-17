from __future__ import annotations

from collections import defaultdict
from statistics import median
from typing import Any

import fitz
import pdfplumber

from .activities import classify_instruction
from .position_aware_text import (
    annotate_proposals_with_occurrences,
    attach_occurrences_to_line,
    extract_page_occurrences,
)
from .tag_rules import DEFAULT_RULE_REGISTRY, run_text_rules
from .visual_detector import detect_page_visual_candidates
from .actual_text import detect_page_actual_text_proposals
from .section_detector import (
    detect_page_sections,
    apply_section_ownership_to_occurrences,
    apply_section_ownership_to_lines,
    apply_section_ownership_to_proposals,
)

def _bbox_union(boxes: list[tuple[float, float, float, float]]) -> list[float] | None:
    if not boxes:
        return None
    return [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)]



def _line_intersection_coverage(line_bbox: list[float], cell_bboxes: list[list[float]]) -> float:
    """Measure how much of a text line is covered by detected table cells."""
    x0, y0, x1, y1 = (float(v) for v in line_bbox)
    area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    if area <= 0:
        return 0.0
    covered = 0.0
    for cell in cell_bboxes:
        cx0, cy0, cx1, cy1 = (float(v) for v in cell)
        covered += (
            max(0.0, min(x1, cx1) - max(x0, cx0))
            * max(0.0, min(y1, cy1) - max(y0, cy0))
        )
    return min(1.0, covered / area)


def exclude_table_owned_text_lines(
    blocks: list[dict[str, Any]], table_proposals: list[dict[str, Any]], *, coverage_threshold: float = 0.55
) -> tuple[list[dict[str, Any]], int]:
    """Remove cell-owned text baselines before list and paragraph rules run.

    This is deliberately line-level, not block-level: an exercise instruction
    and a table may share a PDF text block, and the instruction must remain
    available to list detection even when the table's cell text is excluded.
    The original source PDF and its text-show operators are never modified.
    """
    cell_bboxes = [
        [float(v) for v in row["bbox"]]
        for row in table_proposals
        if row.get("tag_role") in {"TH", "TD"}
        and isinstance(row.get("bbox"), (list, tuple))
        and len(row["bbox"]) == 4
    ]
    if not cell_bboxes:
        return blocks, 0

    filtered_blocks: list[dict[str, Any]] = []
    excluded_count = 0
    for block in blocks:
        kept_lines: list[dict[str, Any]] = []
        for line in block.get("lines", []):
            bbox = line.get("bbox")
            if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                coverage = _line_intersection_coverage([float(v) for v in bbox], cell_bboxes)
                if coverage >= coverage_threshold:
                    excluded_count += 1
                    continue
            kept_lines.append(dict(line))
        if not kept_lines:
            continue
        kept_boxes = [tuple(float(v) for v in line["bbox"]) for line in kept_lines if line.get("bbox") and len(line["bbox"]) == 4]
        block_bbox = _bbox_union(kept_boxes) or block.get("bbox")
        filtered_blocks.append({
            **block,
            "bbox": list(block_bbox) if block_bbox else block_bbox,
            "lines": kept_lines,
            "text": "\n".join(str(line.get("text") or "") for line in kept_lines),
        })
    return filtered_blocks, excluded_count

def extract_tagged_geometry(path: str) -> dict[str, Any]:
    pages: list[dict[str, Any]] = []
    total_chars = 0
    tagged_chars = 0
    artifact_chars = 0
    untagged_chars = 0
    with pdfplumber.open(path) as pdf:
        for page_number, page in enumerate(pdf.pages, start=1):
            groups: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
            page_total = page_tagged = page_artifact = page_untagged = 0
            for char in page.chars:
                page_total += 1
                total_chars += 1
                tag = char.get("tag")
                mcid = char.get("mcid")
                if mcid is not None:
                    page_tagged += 1
                    tagged_chars += 1
                    groups[(str(tag or ""), int(mcid))].append(char)
                elif str(tag or "").casefold() == "artifact":
                    page_artifact += 1
                    artifact_chars += 1
                else:
                    page_untagged += 1
                    untagged_chars += 1
            group_rows = []
            for (tag, mcid), chars in groups.items():
                bbox = _bbox_union([
                    (float(c["x0"]), float(c["top"]), float(c["x1"]), float(c["bottom"]))
                    for c in chars
                ])
                text = "".join(str(c.get("text", "")) for c in chars)
                group_rows.append({
                    "page_number": page_number,
                    "tag_role": tag.lstrip("/"),
                    "mcid": mcid,
                    "text": text,
                    "bbox": bbox,
                    "character_count": len(chars),
                })
            pages.append({
                "page_number": page_number,
                "page_width": float(page.width),
                "page_height": float(page.height),
                "tagged_geometry_groups": group_rows,
                "character_counts": {
                    "total": page_total,
                    "tagged": page_tagged,
                    "artifact": page_artifact,
                    "untagged": page_untagged,
                },
            })
    coverage = (tagged_chars / total_chars) if total_chars else 0.0
    return {
        "pages": pages,
        "character_counts": {
            "total": total_chars,
            "tagged": tagged_chars,
            "artifact": artifact_chars,
            "untagged": untagged_chars,
        },
        "tagged_character_coverage": round(coverage, 4),
    }


def attach_geometry_to_structure(structure: dict[str, Any], geometry: dict[str, Any]) -> list[dict[str, Any]]:
    group_map: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
    for page in geometry.get("pages", []):
        for group in page.get("tagged_geometry_groups", []):
            group_map[(page["page_number"], group["mcid"])].append(group)

    output: list[dict[str, Any]] = []
    for source in structure.get("elements", []):
        row = dict(source)
        matches: list[dict[str, Any]] = []
        for ref in source.get("mcids", []):
            page_number = ref.get("page_number") or source.get("page_number")
            if page_number is None:
                continue
            matches.extend(group_map.get((int(page_number), int(ref["mcid"])), []))
        row["geometry_matches"] = matches
        row["text"] = "".join(match.get("text", "") for match in matches).strip() or None
        boxes = [tuple(match["bbox"]) for match in matches if match.get("bbox")]
        row["bbox"] = _bbox_union(boxes)
        output.append(row)
    return output


def _line_records(block: dict[str, Any], source_block_index: int = 0) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    for source_line_index, line in enumerate(block.get("lines", [])):
        spans = line.get("spans", [])
        text = "".join(str(span.get("text", "")) for span in spans).strip()
        if not text:
            continue
        visible_spans = [span for span in spans if str(span.get("text", "")).strip()]
        sizes = [float(span.get("size", 0)) for span in visible_spans]
        fonts = [str(span.get("font", "")) for span in visible_spans]
        bbox = line.get("bbox") or block.get("bbox")
        normalized_font_names = [name.casefold() for name in fonts]
        bold_flags = [
            any(token in name for token in ("bold", "semibold", "demi", "heavy", "black", "cndm", "cnbd"))
            for name in normalized_font_names
        ]
        nonzero_sizes = [size for size in sizes if size > 0]
        size_min = min(nonzero_sizes) if nonzero_sizes else 0.0
        size_max = max(nonzero_sizes) if nonzero_sizes else 0.0
        size_center = median(nonzero_sizes) if nonzero_sizes else 0.0
        lines.append({
            "text": text,
            "bbox": [float(v) for v in bbox] if bbox else None,
            "font_size": size_center,
            "font_size_min": size_min,
            "font_size_max": size_max,
            "mixed_font_size": bool(nonzero_sizes) and (size_max - size_min) > max(0.75, size_center * 0.08),
            "fonts": fonts,
            # Bold is true only when all visible spans on the line are bold.
            # Inline bold emphasis must not promote an entire paragraph to H2.
            "bold": bool(bold_flags) and all(bold_flags),
            "mixed_font_style": bool(bold_flags) and any(bold_flags) and not all(bold_flags),
            "italic": any("italic" in name or "oblique" in name for name in normalized_font_names),
            "source_block_index": source_block_index,
            "source_line_index": source_line_index,
            "source_block_bbox": [float(v) for v in block.get("bbox", [])] if block.get("bbox") else None,
            # Keep native span occurrences so specialized activity rules can
            # distinguish adjacent answer text from the jumbled word even when
            # PyMuPDF groups both spans into one visual line.
            "native_spans": [
                {
                    "text": str(span.get("text", "")),
                    "bbox": [float(v) for v in span.get("bbox", [])] if span.get("bbox") else None,
                    "font_size": float(span.get("size", 0.0) or 0.0),
                    "font": str(span.get("font", "")),
                    "color": span.get("color"),
                }
                for span in visible_spans
            ],
        })
    return lines


def _is_untagged_block(block_bbox: list[float], page_chars: list[dict[str, Any]], is_tagged: bool) -> bool:
    if not is_tagged:
        return True
    x0, y0, x1, y1 = block_bbox
    seen = 0
    untagged = 0
    for char in page_chars:
        cx = (float(char["x0"]) + float(char["x1"])) / 2
        cy = (float(char["top"]) + float(char["bottom"])) / 2
        if x0 <= cx <= x1 and y0 <= cy <= y1:
            seen += 1
            tag = str(char.get("tag") or "").casefold()
            if char.get("mcid") is None and tag != "artifact":
                untagged += 1
    return seen > 0 and untagged / seen >= 0.35


def analyze_untagged_layout(path: str, is_tagged: bool = False) -> dict[str, Any]:
    """Heuristic role proposals for untagged/unmapped text. Never writes PDF tags."""
    proposals: list[dict[str, Any]] = []
    activities: list[dict[str, Any]] = []
    layout_pages: list[dict[str, Any]] = []
    table_detection_pages: list[dict[str, Any]] = []
    visual_detection_pages: list[dict[str, Any]] = []
    blank_detection_pages: list[dict[str, Any]] = []
    checkbox_detection_pages: list[dict[str, Any]] = []
    page_dimensions: dict[int, tuple[float, float]] = {}
    position_page_summaries: list[dict[str, Any]] = []
    actual_text_page_summaries: list[dict[str, Any]] = []
    actual_text_review_items: list[dict[str, Any]] = []
    section_detection_pages: list[dict[str, Any]] = []

    with pdfplumber.open(path) as plumber, fitz.open(path) as document:
        footer_rules = DEFAULT_RULE_REGISTRY.get_module("footer")
        footer_document = footer_rules.analyze_document_pages(plumber.pages)
        for page_index, page in enumerate(document):
            page_number = page_index + 1
            page_dimensions[page_number] = (float(page.rect.width), float(page.rect.height))
            pdf_chars = plumber.pages[page_index].chars
            # Native word occurrences are indexed independently of their text.
            # Every repeated word on the page therefore has its own X/Y box
            # and stable page-local occurrence ID.
            page_occurrences = extract_page_occurrences(page, page_number)
            footer_items = footer_document.get("by_page", {}).get(page_number, [])
            footer_bboxes = [item.get("bbox") for item in footer_items if item.get("bbox")]
            page_dict = page.get_text("dict", sort=True)
            blocks: list[dict[str, Any]] = []
            all_sizes: list[float] = []
            for source_block_index, block in enumerate(page_dict.get("blocks", [])):
                if block.get("type") != 0 or not block.get("lines"):
                    continue
                filtered_block = footer_rules.remove_footer_spans_from_text_block(block, footer_items)
                # Section ownership is established after table/frame geometry is
                # known. Do not attach repeated word occurrences to broad lines yet.
                lines = _line_records(filtered_block, source_block_index)
                if not lines:
                    continue
                bbox = [float(v) for v in block.get("bbox", [0, 0, 0, 0])]
                if is_tagged and not _is_untagged_block(bbox, pdf_chars, True):
                    continue
                for line in lines:
                    if line["font_size"]:
                        all_sizes.append(line["font_size"])
                blocks.append({"bbox": bbox, "lines": lines, "text": "\n".join(line["text"] for line in lines)})

            # Detect table geometry before list/paragraph rules. Cell-owned text
            # lines are reserved for the table rule so they cannot also become
            # LBody/P proposals. Instructions immediately above the table remain
            # in the filtered block set and keep their normal list semantics.
            table_result = DEFAULT_RULE_REGISTRY.detect_table_proposals(
                plumber.pages[page_index], page_number, []
            )
            table_proposals = table_result["proposals"]
            table_meta = table_result["metadata"]

            # Determine the page's activity sections and independent framed
            # regions before attaching native words to lines/proposals. For
            # example, a phrase in a Read card and the same phrase in Partner A
            # or Partner B must be matched only within its own section/region.
            section_model = detect_page_sections(
                page, page_number, blocks, table_proposals
            )
            section_occurrence_meta = apply_section_ownership_to_occurrences(
                page_occurrences, section_model
            )
            apply_section_ownership_to_lines(blocks, section_model)
            for block in blocks:
                block["lines"] = [
                    attach_occurrences_to_line(line, page_occurrences)
                    for line in block.get("lines", [])
                ]
            section_detection_pages.append({
                "page_number": page_number,
                "activity_anchor_count": section_model.get("activity_anchor_count", 0),
                "section_count": len(section_model.get("sections", [])),
                "framed_region_count": section_model.get("framed_region_count", 0),
                "sections": section_model.get("sections", []),
                "regions": section_model.get("regions", []),
                **section_occurrence_meta,
                "method": section_model.get("method"),
            })

            table_rule_blocks, table_owned_lines_excluded = exclude_table_owned_text_lines(
                blocks, table_proposals
            )
            # Keep the page-wide typography baseline from the complete native
            # text layer. Table exclusion should not make a lone page title the
            # median (and thereby hide a genuine H1) on sparse worksheets.
            baseline = median(all_sizes) if all_sizes else 10.0

            # Activity and text semantics are derived only from non-table lines.
            for block in table_rule_blocks:
                activity_text = " ".join(line["text"] for line in block["lines"])
                for activity in classify_instruction(activity_text):
                    activities.append({
                        "page_number": page_number,
                        "bbox": block["bbox"],
                        **activity,
                    })

            text_result = run_text_rules(table_rule_blocks, page_number, baseline, DEFAULT_RULE_REGISTRY, page=page)
            page_proposals: list[dict[str, Any]] = list(text_result["proposals"])

            # Reconcile ownership after the instruction/list hierarchy exists:
            # each Table is attached to the appropriate LBody when spatial
            # evidence supports it, and each populated cell gets one child P.
            ownership_meta = DEFAULT_RULE_REGISTRY.reconcile_table_ownership(
                page_proposals, table_proposals
            )
            nested_table_content = (
                int(ownership_meta.get("tables_attached_to_list_bodies", 0))
                + int(ownership_meta.get("table_cell_paragraphs_created", 0))
            )
            page_proposals.extend(table_proposals)
            # Footer proposals are appended only after ordinary content/table
            # classification. They represent confirmed recurring items, not P
            # elements, and are written as /Artifact without MCIDs or StructElems.
            footer_proposals = footer_rules.build_artifact_proposals(page_number, footer_items)
            page_proposals.extend(footer_proposals)
            table_boxes = table_result["table_bboxes"]

            # Blank response spaces are a distinct inline Span rule. Detect
            # source Form-XObject lines and direct vector strokes before the
            # supplemental OpenCV fallback so the writer can tag original PDF
            # operations without rasterizing or drawing replacement content.
            blank_rules = DEFAULT_RULE_REGISTRY.get_module("blank")
            blank_proposals, blank_meta = blank_rules.detect_blank_proposals(
                page, page_number, page_proposals, table_bboxes=table_boxes
            )
            page_proposals, detached_answer_meta = blank_rules.reconcile_detached_answer_text_ownership(
                page_proposals, blank_proposals
            )
            blank_meta.update(detached_answer_meta)
            page_proposals.extend(blank_proposals)

            # Static checkbox outlines are a separate semantic control rule.
            # The module associates each small square with its existing P, LBody
            # or table-cell parent; the writer later wraps the original vector path.
            checkbox_rules = DEFAULT_RULE_REGISTRY.get_module("checkbox")
            checkbox_proposals, checkbox_meta = checkbox_rules.detect_checkbox_proposals(
                page, page_number, page_proposals, table_bboxes=table_boxes
            )
            page_proposals.extend(checkbox_proposals)

            # OpenCV remains in the same unified analysis flow for visual marks
            # that are not represented by a directly mappable source rule.
            visual_proposals, visual_meta = detect_page_visual_candidates(
                page, page_number, table_bboxes=table_boxes, exclude_bboxes=footer_bboxes
            )
            visual_proposals, blank_enrich_meta = blank_rules.enrich_visual_blank_candidates(
                page, visual_proposals, page_proposals
            )
            visual_proposals, blank_duplicate_count = blank_rules.remove_duplicate_visual_blanks(
                blank_proposals, visual_proposals
            )
            page_proposals.extend(visual_proposals)
            # Standalone numeric answer markers are not lists until their
            # corresponding drawn response rules are confirmed. Reconcile the
            # text and native blank geometry now, after both evidence sources
            # have been collected, to create L > LI > Lbl + LBody > Span.
            list_rules = DEFAULT_RULE_REGISTRY.get_module("list")
            numbered_blank_meta = list_rules.attach_numbered_blank_response_lists(
                page_proposals, page_number, page_occurrences=page_occurrences
            )
            numbered_group_meta = list_rules.merge_consecutive_numbered_list_fragments(
                page_proposals, page_number
            )
            # ActualText detection is additive: it consumes the now-established
            # semantic proposals and adds child Span candidates for native red/
            # pink text and red/pink underline marks. It does not reclassify the
            # existing P/L/LBody/table proposals or rewrite visible content.
            actual_text_proposals, actual_text_meta = detect_page_actual_text_proposals(
                page, page_number, page_proposals
            )
            page_proposals.extend(actual_text_proposals)
            actual_text_page_summaries.append(actual_text_meta.get("summary", {}))
            actual_text_review_items.extend(actual_text_meta.get("review_items", []))
            # Enrich all textual proposal families with word-level occurrence IDs.
            # This is intentionally after table/list/answer reconciliation so
            # paragraphs, headings, list labels/bodies, table cells and inline
            # answer spans share one coordinate-aware evidence layer.
            section_proposal_meta = apply_section_ownership_to_proposals(
                page_proposals, section_model
            )
            position_meta = annotate_proposals_with_occurrences(
                page_proposals, page_occurrences
            )
            position_meta.update(section_proposal_meta)
            position_page_summaries.append(position_meta)
            blank_meta.update(blank_enrich_meta)
            blank_meta["duplicate_opencv_blank_candidates_removed"] = blank_duplicate_count
            blank_detection_pages.append(blank_meta)
            checkbox_detection_pages.append(checkbox_meta)
            visual_detection_pages.append(visual_meta)
            table_detection_pages.append({
                **table_meta,
                "nested_content_proposals": nested_table_content,
                "table_owned_text_lines_excluded": table_owned_lines_excluded,
                **ownership_meta,
            })

            proposals.extend(page_proposals)
            layout_pages.append({
                "page_number": page_number,
                "page_width": round(float(page.rect.width), 2),
                "page_height": round(float(page.rect.height), 2),
                "text_block_count_considered": len(blocks),
                "proposal_count": len(page_proposals),
                "median_font_size_pt": round(baseline, 2),
                "table_candidates": table_meta.get("raw_candidates", 0),
                "tables_detected": table_meta.get("accepted_tables", 0),
                "table_owned_text_lines_excluded": table_owned_lines_excluded,
                "table_cell_paragraphs_created": int(ownership_meta.get("table_cell_paragraphs_created", 0)),
                "tables_attached_to_list_bodies": int(ownership_meta.get("tables_attached_to_list_bodies", 0)),
                "opencv_visual_candidates": visual_meta.get("candidate_count", 0),
                "blank_span_candidates": blank_meta.get("blank_span_proposals", 0),
                "numbered_blank_lists_detected": numbered_blank_meta.get("lists", 0),
                "numbered_blank_list_items_detected": numbered_blank_meta.get("items", 0),
                "numbered_blank_spans_created": numbered_blank_meta.get("spans", 0),
                "numbered_list_fragments_merged": numbered_group_meta.get("merged_lists", 0),
                "numbered_list_items_merged": numbered_group_meta.get("merged_items", 0),
                "numbered_markers_recovered": numbered_group_meta.get("recovered_markers", 0),
                "numbered_list_paragraphs_reassigned": numbered_group_meta.get("reassigned_paragraphs", 0),
                "checkbox_span_candidates": checkbox_meta.get("checkbox_span_proposals", 0),
                "actual_text_red_text_candidates": actual_text_meta.get("summary", {}).get("red_text_candidates", 0),
                "actual_text_red_text_proposals": actual_text_meta.get("summary", {}).get("red_text_proposals", 0),
                "actual_text_underline_candidates": actual_text_meta.get("summary", {}).get("underline_candidates", 0),
                "actual_text_underline_proposals": actual_text_meta.get("summary", {}).get("underline_proposals", 0),
                "actual_text_strikethrough_candidates": actual_text_meta.get("summary", {}).get("strikethrough_candidates", 0),
                "actual_text_strikethrough_proposals": actual_text_meta.get("summary", {}).get("strikethrough_proposals", 0),
                "actual_text_replacement_pairs": actual_text_meta.get("summary", {}).get("replacement_pairs", 0),
                "actual_text_shape_candidates": actual_text_meta.get("summary", {}).get("shape_candidates", 0),
                "actual_text_shape_proposals": actual_text_meta.get("summary", {}).get("shape_proposals", 0),
                "actual_text_circle_proposals": actual_text_meta.get("summary", {}).get("circle_proposals", 0),
                "actual_text_oval_proposals": actual_text_meta.get("summary", {}).get("oval_proposals", 0),
                "actual_text_rounded_rectangle_proposals": actual_text_meta.get("summary", {}).get("rounded_rectangle_proposals", 0),
                "actual_text_tick_cross_candidates": actual_text_meta.get("summary", {}).get("tick_cross_candidates", 0),
                "actual_text_tick_cross_proposals": actual_text_meta.get("summary", {}).get("tick_cross_proposals", 0),
                "actual_text_tick_cross_suppressed_by_checkbox": actual_text_meta.get("summary", {}).get("tick_cross_suppressed_by_checkbox", 0),
                "actual_text_tick_proposals": actual_text_meta.get("summary", {}).get("tick_proposals", 0),
                "actual_text_cross_proposals": actual_text_meta.get("summary", {}).get("cross_proposals", 0),
                "footer_artifact_candidates": len(footer_proposals),
                "position_aware_text": position_meta,
                "section_count": len(section_model.get("sections", [])),
                "activity_anchor_count": section_model.get("activity_anchor_count", 0),
                "framed_region_count": section_model.get("framed_region_count", 0),
                "section_scoped_proposals": section_proposal_meta.get("proposals_with_section", 0),
                "region_scoped_proposals": section_proposal_meta.get("proposals_with_region", 0),
            })

    # High-confidence prose that visibly continues across a page boundary may
    # share one P StructElem. The page-specific proposal fragments retain their
    # own matching text and geometry for MCID mapping.
    paragraph_rules = DEFAULT_RULE_REGISTRY.get_module("paragraph")
    proposals = paragraph_rules.stitch_cross_page_section_paragraphs(proposals, page_dimensions)

    detected_table_count = sum(int(row.get("accepted_tables", 0)) for row in table_detection_pages)
    raw_table_candidate_count = sum(int(row.get("raw_candidates", 0)) for row in table_detection_pages)
    position_aware_summary = {
        "method": "pymupdf_words_bbox_occurrence_index_v3_section_scoped",
        "coordinate_space": "PyMuPDF page points",
        "page_count": len(position_page_summaries),
        "occurrence_count": sum(int(row.get("occurrence_count", 0)) for row in position_page_summaries),
        "proposals_with_occurrence_matches": sum(int(row.get("proposals_with_occurrence_matches", 0)) for row in position_page_summaries),
        "matched_occurrence_count": sum(int(row.get("matched_occurrence_count", 0)) for row in position_page_summaries),
        "assigned_occurrence_count": sum(int(row.get("assigned_occurrence_count", 0)) for row in position_page_summaries),
        "ambiguous_occurrence_count": sum(int(row.get("ambiguous_occurrence_count", 0)) for row in position_page_summaries),
        "proposals_with_ambiguous_repeats": sum(int(row.get("proposals_with_ambiguous_repeats", 0)) for row in position_page_summaries),
        "ambiguous_repeated_candidate_count": sum(int(row.get("ambiguous_repeated_candidate_count", 0)) for row in position_page_summaries),
        "unassigned_occurrence_count": sum(int(row.get("unassigned_occurrence_count", 0)) for row in position_page_summaries),
        "section_scoped_proposal_count": sum(int(row.get("section_scoped_proposal_count", 0)) for row in position_page_summaries),
        "region_scoped_proposal_count": sum(int(row.get("region_scoped_proposal_count", 0)) for row in position_page_summaries),
        "section_review_required_proposal_count": sum(int(row.get("section_review_required_proposal_count", 0)) for row in position_page_summaries),
    }
    return {
        "proposals": proposals,
        "position_aware_text": position_aware_summary,
        "section_detection": {
            "pages": section_detection_pages,
            "activity_anchor_count": sum(int(row.get("activity_anchor_count", 0)) for row in section_detection_pages),
            "section_count": sum(int(row.get("section_count", 0)) for row in section_detection_pages),
            "framed_region_count": sum(int(row.get("framed_region_count", 0)) for row in section_detection_pages),
            "method": "numbered_activity_anchor_plus_native_frame_table_image_regions_v1",
        },
        "activity_candidates": activities,
        "pages": layout_pages,
        "table_detection": {
            "raw_candidates": raw_table_candidate_count,
            "accepted_tables": detected_table_count,
            "pages": table_detection_pages,
            "method": "table_first_geometry_then_cell_text_ownership_v0.2",
        },
        "visual_detection": {
            "pages": visual_detection_pages,
            "candidate_count": sum(int(row.get("candidate_count", 0)) for row in visual_detection_pages),
            "method": "opencv_visual_evidence_layer_v0.6.11",
        },
        "blank_detection": {
            "pages": blank_detection_pages,
            "candidate_count": sum(int(row.get("blank_span_proposals", 0)) for row in blank_detection_pages),
            "method": "contextual_pdf_line_and_form_blank_spans_v0.6.11",
        },
        "checkbox_detection": {
            "pages": checkbox_detection_pages,
            "candidate_count": sum(int(row.get("checkbox_span_proposals", 0)) for row in checkbox_detection_pages),
            "method": "native_vector_checkbox_outline_and_context_v0.6.11",
        },
        "footer_detection": footer_document.get("summary", {}),
        "actual_text_detection": {
            "red_text_candidates": sum(int(row.get("red_text_candidates", 0)) for row in actual_text_page_summaries),
            "red_text_proposals": sum(int(row.get("red_text_proposals", 0)) for row in actual_text_page_summaries),
            "red_text_suppressed_by_more_specific_underline": sum(int(row.get("red_text_suppressed_by_more_specific_underline", 0)) for row in actual_text_page_summaries),
            "underline_candidates": sum(int(row.get("underline_candidates", 0)) for row in actual_text_page_summaries),
            "underline_proposals": sum(int(row.get("underline_proposals", 0)) for row in actual_text_page_summaries),
            "strikethrough_candidates": sum(int(row.get("strikethrough_candidates", 0)) for row in actual_text_page_summaries),
            "strikethrough_proposals": sum(int(row.get("strikethrough_proposals", 0)) for row in actual_text_page_summaries),
            "replacement_pairs": sum(int(row.get("replacement_pairs", 0)) for row in actual_text_page_summaries),
            "red_text_suppressed_as_replacement": sum(int(row.get("red_text_suppressed_as_replacement", 0)) for row in actual_text_page_summaries),
            "red_text_suppressed_by_enclosure": sum(int(row.get("red_text_suppressed_by_enclosure", 0)) for row in actual_text_page_summaries),
            "shape_candidates": sum(int(row.get("shape_candidates", 0)) for row in actual_text_page_summaries),
            "circle_candidates": sum(int(row.get("circle_candidates", 0)) for row in actual_text_page_summaries),
            "oval_candidates": sum(int(row.get("oval_candidates", 0)) for row in actual_text_page_summaries),
            "rounded_rectangle_candidates": sum(int(row.get("rounded_rectangle_candidates", 0)) for row in actual_text_page_summaries),
            "shape_proposals": sum(int(row.get("shape_proposals", 0)) for row in actual_text_page_summaries),
            "circle_proposals": sum(int(row.get("circle_proposals", 0)) for row in actual_text_page_summaries),
            "oval_proposals": sum(int(row.get("oval_proposals", 0)) for row in actual_text_page_summaries),
            "rounded_rectangle_proposals": sum(int(row.get("rounded_rectangle_proposals", 0)) for row in actual_text_page_summaries),
            "tick_cross_candidates": sum(int(row.get("tick_cross_candidates", 0)) for row in actual_text_page_summaries),
            "tick_cross_proposals": sum(int(row.get("tick_cross_proposals", 0)) for row in actual_text_page_summaries),
            "tick_cross_suppressed_by_checkbox": sum(int(row.get("tick_cross_suppressed_by_checkbox", 0)) for row in actual_text_page_summaries),
            "tick_proposals": sum(int(row.get("tick_proposals", 0)) for row in actual_text_page_summaries),
            "cross_proposals": sum(int(row.get("cross_proposals", 0)) for row in actual_text_page_summaries),
            "review_required_candidates": len(actual_text_review_items),
            "method": "native_texttrace_colour_geometry_strikethrough_and_red_shape_enclosures_v0.3",
            "pages": actual_text_page_summaries,
            "review_items": actual_text_review_items,
            "policy": "No text occurrence is assigned to a parent unless its own geometry and text agree; ambiguity remains for review.",
        },
        "method": "registry_driven_tag_rules_plus_actual_text_v0.1_plus_opencv_nonfigure_and_footer_artifacts_v0.6.17",
        "note": "Deterministic proposals supplied to the structural PDF tag writer; uncertain proposals remain review-required.",
    }
