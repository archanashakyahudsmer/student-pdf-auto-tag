from __future__ import annotations

"""Position-aware text occurrence indexing for native, selectable PDF text.

The same token may occur many times on one page.  This module therefore never
uses token text as an identity: every extracted word receives a stable,
page-local occurrence ID and its own PDF-point bounding box.

This module is analysis-only.  It does not modify PDF content streams or write
structure elements; it supplies spatial evidence to layout proposals and the
PDF writer.
"""

from collections import defaultdict
from typing import Any, Iterable
import re
import unicodedata

from .occurrence_matcher import match_spatial_occurrences


_TEXT_ROLES = {"P", "H1", "H2", "H3", "H4", "H5", "H6", "LI", "Lbl", "LBody", "TH", "TD", "Span"}
_OWNER_PRIORITY = {
    "Span": 100,  # answer-bearing / inline semantic spans
    "Lbl": 95,
    "P": 90,
    "H1": 90,
    "H2": 90,
    "H3": 90,
    "H4": 90,
    "H5": 90,
    "H6": 90,
    "TH": 80,
    "TD": 80,
    "LI": 40,
    "LBody": 30,
}


def normalize_word(value: Any) -> str:
    """Normalize one PDF word for comparison without discarding its identity."""
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return "".join(char for char in text if char.isalnum())


def tokenize_words(value: Any) -> list[str]:
    """Return normalized alphanumeric word tokens in source order."""
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    tokens = re.findall(r"[^\W_]+(?:['’][^\W_]+)?", text, flags=re.UNICODE)
    return [normalize_word(token) for token in tokens if normalize_word(token)]


def _valid_bbox(raw: Any) -> list[float] | None:
    if not isinstance(raw, (tuple, list)) or len(raw) < 4:
        return None
    try:
        x0, y0, x1, y1 = (float(value) for value in raw[:4])
    except (TypeError, ValueError):
        return None
    if x1 <= x0 or y1 <= y0:
        return None
    return [x0, y0, x1, y1]


def bbox_union(boxes: Iterable[list[float] | tuple[float, ...]]) -> list[float] | None:
    valid = [_valid_bbox(box) for box in boxes]
    valid = [box for box in valid if box is not None]
    if not valid:
        return None
    return [
        min(box[0] for box in valid),
        min(box[1] for box in valid),
        max(box[2] for box in valid),
        max(box[3] for box in valid),
    ]


def _intersection_area(a: list[float], b: list[float]) -> float:
    width = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    height = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    return width * height


def occurrence_coverage(occurrence_bbox: list[float], region_bbox: list[float]) -> float:
    area = max(0.01, (occurrence_bbox[2] - occurrence_bbox[0]) * (occurrence_bbox[3] - occurrence_bbox[1]))
    return _intersection_area(occurrence_bbox, region_bbox) / area


def extract_page_occurrences(page: Any, page_number: int) -> list[dict[str, Any]]:
    """Extract every native PDF word as an independent spatial occurrence.

    PyMuPDF's ``words`` output includes the word bbox and source block/line/word
    indices.  ``sort=False`` retains the extraction order while occurrence IDs
    remain independent of that order and never depend on the token string.
    Coordinates use the same unrotated PDF-point space as ``page.get_text``.
    """
    occurrences: list[dict[str, Any]] = []
    try:
        words = page.get_text("words", sort=False)
    except Exception:
        words = []

    for ordinal, raw in enumerate(words):
        if not isinstance(raw, (tuple, list)) or len(raw) < 8:
            continue
        bbox = _valid_bbox(raw[:4])
        text = str(raw[4] or "")
        normalized = normalize_word(text)
        if bbox is None or not normalized:
            continue
        try:
            block_no, line_no, word_no = int(raw[5]), int(raw[6]), int(raw[7])
        except (TypeError, ValueError):
            block_no, line_no, word_no = -1, -1, ordinal
        line_id = f"p{page_number:04d}-b{block_no:04d}-l{line_no:04d}"
        occurrence_id = f"{line_id}-w{word_no:04d}-o{ordinal:06d}"
        occurrences.append({
            "occurrence_id": occurrence_id,
            "page_number": int(page_number),
            "text": text,
            "normalized_text": normalized,
            "bbox": bbox,
            "center": [(bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0],
            "line_id": line_id,
            "block_no": block_no,
            "line_no": line_no,
            "word_no": word_no,
            "extraction_ordinal": ordinal,
            "owner_proposal_id": None,
            "owner_role": None,
            "ownership_status": "unassigned",
        })
    return occurrences


def attach_occurrences_to_line(
    line: dict[str, Any],
    occurrences: list[dict[str, Any]],
    *,
    padding: float = 1.5,
) -> dict[str, Any]:
    """Attach only uniquely matched physical word occurrences to one line.

    If a broad line bbox contains several identical copies but its text calls
    for fewer occurrences, no copy is selected by visual or extraction order.
    """
    bbox = _valid_bbox(line.get("bbox"))
    tokens = tokenize_words(line.get("text"))
    if line.get("section_review_required"):
        expanded = (
            [bbox[0] - padding, bbox[1] - padding, bbox[2] + padding, bbox[3] + padding]
            if bbox is not None else None
        )
        ambiguous_occurrences = [
            row for row in occurrences
            if expanded is not None and occurrence_coverage(row["bbox"], expanded) >= 0.25
        ]
        return {
            **line,
            "position_occurrence_ids": [],
            "position_occurrences": [],
            "position_ambiguous_occurrence_ids": [row["occurrence_id"] for row in ambiguous_occurrences],
            "position_match_status": "ambiguous_section_region_ownership",
        }
    if bbox is None or not tokens:
        return {
            **line,
            "position_occurrence_ids": [],
            "position_occurrences": [],
            "position_ambiguous_occurrence_ids": [],
            "position_match_status": "no_text_or_bbox",
        }

    expanded = [bbox[0] - padding, bbox[1] - padding, bbox[2] + padding, bbox[3] + padding]
    line_section = line.get("section_id")
    line_region = line.get("region_id")
    spatial = [
        occurrence for occurrence in occurrences
        if occurrence_coverage(occurrence["bbox"], expanded) >= 0.35
        and (not line_section or not occurrence.get("section_id") or occurrence.get("section_id") == line_section)
        and (not line_region or not occurrence.get("region_id") or occurrence.get("region_id") == line_region)
    ]
    match = match_spatial_occurrences(tokens, spatial)
    selected = match["selected"]
    ambiguous = match["ambiguous"]
    return {
        **line,
        "position_line_id": f"p{int(occurrences[0]['page_number']):04d}-line-{line.get('source_block_index', 'x')}-{line.get('source_line_index', 'x')}" if occurrences else None,
        "position_occurrence_ids": [row["occurrence_id"] for row in selected],
        "position_occurrences": [
            {"occurrence_id": row["occurrence_id"], "text": row["text"], "bbox": list(row["bbox"]), "line_id": row["line_id"]}
            for row in selected
        ],
        "position_ambiguous_occurrence_ids": [
            str(row.get("occurrence_id") or "") for row in ambiguous
        ],
        "position_match_status": match["status"],
        "section_id": line.get("section_id"),
        "section_label": line.get("section_label"),
        "region_id": line.get("region_id"),
        "region_type": line.get("region_type"),
    }


def _proposal_text(proposal: dict[str, Any]) -> str:
    return str(
        proposal.get("text")
        or proposal.get("source_cell_text")
        or proposal.get("actual_text")
        or ""
    )


def _candidate_occurrences_for_proposal(
    proposal: dict[str, Any],
    occurrences: list[dict[str, Any]],
    *,
    minimum_coverage: float,
) -> list[dict[str, Any]]:
    """Return exact local occurrences; never resolve duplicate tokens by order."""
    bbox = _valid_bbox(proposal.get("bbox"))
    tokens = tokenize_words(_proposal_text(proposal))
    if bbox is None or not tokens:
        proposal["position_ambiguous_occurrence_ids"] = []
        proposal["position_match_status"] = "no_text_or_bbox"
        return []

    if proposal.get("section_review_required") or proposal.get("region_status") == "ambiguous_overlapping_regions":
        proposal["position_ambiguous_occurrence_ids"] = [
            str(row.get("occurrence_id") or "")
            for row in occurrences
            if row.get("section_id") == proposal.get("section_id")
        ]
        proposal["position_match_status"] = "ambiguous_section_region_ownership"
        proposal["position_match_method"] = "section_region_overlap_review"
        proposal["position_review_required"] = True
        return []

    proposal_section = proposal.get("section_id")
    proposal_region = proposal.get("region_id")
    spatial: list[dict[str, Any]] = []
    for occurrence in occurrences:
        # Section and subregion identity are hard constraints, not ranking hints.
        # A repeated phrase in Partner A cannot be consumed by a Partner B
        # proposal even when both phrases have identical normalized text.
        if proposal_section and occurrence.get("section_id") and occurrence.get("section_id") != proposal_section:
            continue
        if proposal_region and occurrence.get("region_id") and occurrence.get("region_id") != proposal_region:
            continue
        coverage = occurrence_coverage(occurrence["bbox"], bbox)
        center = occurrence["center"]
        center_inside = (
            bbox[0] - 0.5 <= center[0] <= bbox[2] + 0.5
            and bbox[1] - 0.5 <= center[1] <= bbox[3] + 0.5
        )
        if coverage >= minimum_coverage or center_inside:
            spatial.append(occurrence)

    allow_multiple_blocks = bool(
        proposal.get("writer_allow_multiple_text_objects")
        or proposal.get("writer_text_object_limit")
    )
    match = match_spatial_occurrences(
        tokens, spatial, allow_multiple_blocks=allow_multiple_blocks
    )
    selected = match["selected"]
    ambiguous = match["ambiguous"]
    proposal["position_ambiguous_occurrence_ids"] = [
        str(row.get("occurrence_id") or "") for row in ambiguous
    ]
    proposal["position_match_status"] = match["status"]
    proposal["position_match_method"] = match["method"]
    if ambiguous:
        proposal["position_review_required"] = True
    else:
        proposal.pop("position_review_required", None)
    return selected


def annotate_proposals_with_occurrences(
    proposals: list[dict[str, Any]],
    occurrences: list[dict[str, Any]],
    *,
    minimum_coverage: float = 0.55,
) -> dict[str, Any]:
    """Attach coordinate-derived occurrence evidence and resolve unique owners.

    Each proposal receives only token occurrences that both match its text and
    fall inside its own bbox.  Repeated equal words in distant regions therefore
    receive different IDs.  An occurrence with tied, equally specific owners is
    marked ambiguous instead of being arbitrarily assigned.
    """
    occurrence_by_id = {row["occurrence_id"]: row for row in occurrences}
    candidates_by_occurrence: dict[str, list[dict[str, Any]]] = defaultdict(list)
    proposal_count = 0

    for proposal in proposals:
        role = str(proposal.get("tag_role") or "")
        if role not in _TEXT_ROLES:
            continue
        text = _proposal_text(proposal)
        if not text or not _valid_bbox(proposal.get("bbox")):
            proposal["position_occurrence_ids"] = []
            proposal["position_occurrence_count"] = 0
            proposal["position_match_status"] = "no_text_or_bbox"
            proposal["position_match_method"] = "none"
            proposal["position_ambiguous_occurrence_ids"] = []
            continue

        selected = _candidate_occurrences_for_proposal(
            proposal, occurrences, minimum_coverage=minimum_coverage
        )
        ids = [row["occurrence_id"] for row in selected]
        proposal["position_occurrence_ids"] = ids
        proposal["position_occurrence_count"] = len(ids)
        proposal["position_bbox"] = bbox_union(row["bbox"] for row in selected)
        line_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in selected:
            line_groups[row["line_id"]].append(row)
            candidates_by_occurrence[row["occurrence_id"]].append(proposal)
        ordered_lines = sorted(
            line_groups.items(),
            key=lambda pair: (min(row["bbox"][1] for row in pair[1]), min(row["bbox"][0] for row in pair[1])),
        )
        proposal["position_lines"] = [
            {
                "line_id": line_id,
                "bbox": bbox_union(row["bbox"] for row in group),
                "occurrence_ids": [row["occurrence_id"] for row in group],
                "text": " ".join(row["text"] for row in sorted(group, key=lambda item: item["bbox"][0])),
            }
            for line_id, group in ordered_lines
        ]
        # Keep the per-word boxes, not only the union of the whole proposal.
        # A proposal may contain a repeated phrase (or overlap another proposal
        # that contains that phrase). The writer can then match a text-show run
        # to the exact local word window instead of a broad union bbox.
        ordered_occurrences = [
            row
            for _line_id, group in ordered_lines
            for row in sorted(group, key=lambda item: (item["bbox"][0], item["extraction_ordinal"]))
        ]
        proposal["position_occurrences"] = [
            {
                "occurrence_id": row["occurrence_id"],
                "text": row["text"],
                "normalized_text": row["normalized_text"],
                "bbox": list(row["bbox"]),
                "line_id": row["line_id"],
                "block_no": row["block_no"],
                "line_no": row["line_no"],
                "word_no": row["word_no"],
                "extraction_ordinal": row["extraction_ordinal"],
                "section_id": row.get("section_id"),
                "section_label": row.get("section_label"),
                "region_id": row.get("region_id"),
                "region_type": row.get("region_type"),
            }
            for row in ordered_occurrences
        ]
        proposal_count += 1

    ambiguous = 0
    assigned = 0
    for occurrence_id, candidates in candidates_by_occurrence.items():
        occurrence = occurrence_by_id[occurrence_id]
        ranked: list[tuple[tuple[int, float, float], dict[str, Any]]] = []
        for proposal in candidates:
            role = str(proposal.get("tag_role") or "")
            bbox = _valid_bbox(proposal.get("bbox")) or occurrence["bbox"]
            coverage = occurrence_coverage(occurrence["bbox"], bbox)
            area = max(0.01, (bbox[2] - bbox[0]) * (bbox[3] - bbox[1]))
            # Prefer semantic leaves and the tightest containing region.
            score = (_OWNER_PRIORITY.get(role, 0), round(coverage, 6), -round(area, 4))
            ranked.append((score, proposal))
        ranked.sort(key=lambda row: row[0], reverse=True)
        if not ranked:
            continue
        best_score = ranked[0][0]
        best = [proposal for score, proposal in ranked if score == best_score]
        if len(best) != 1:
            occurrence["ownership_status"] = "ambiguous"
            occurrence["candidate_proposal_ids"] = [str(row.get("element_id") or "") for row in best]
            ambiguous += 1
            continue
        owner = best[0]
        occurrence["owner_proposal_id"] = str(owner.get("element_id") or "") or None
        occurrence["owner_role"] = str(owner.get("tag_role") or "") or None
        occurrence["ownership_status"] = "assigned"
        assigned += 1

    matched_ids = set(candidates_by_occurrence)
    return {
        "method": "pymupdf_words_bbox_occurrence_index_v3_section_scoped",
        "occurrence_count": len(occurrences),
        "proposals_with_occurrence_matches": proposal_count,
        "matched_occurrence_count": len(matched_ids),
        "assigned_occurrence_count": assigned,
        "ambiguous_occurrence_count": ambiguous,
        "proposals_with_ambiguous_repeats": sum(1 for row in proposals if row.get("position_ambiguous_occurrence_ids")),
        "ambiguous_repeated_candidate_count": len({
            occurrence_id
            for row in proposals
            for occurrence_id in row.get("position_ambiguous_occurrence_ids", [])
            if occurrence_id
        }),
        "unassigned_occurrence_count": max(0, len(occurrences) - len(matched_ids)),
        "coordinate_space": "PyMuPDF page points",
        "section_scoped_proposal_count": sum(1 for row in proposals if row.get("section_id")),
        "region_scoped_proposal_count": sum(1 for row in proposals if row.get("region_id")),
        "section_review_required_proposal_count": sum(1 for row in proposals if row.get("section_review_required")),
    }


def occurrence_bbox_for_proposal(proposal: dict[str, Any]) -> list[float] | None:
    """Return the tight word-occurrence bbox, falling back to proposal bbox."""
    return _valid_bbox(proposal.get("position_bbox")) or _valid_bbox(proposal.get("bbox"))
