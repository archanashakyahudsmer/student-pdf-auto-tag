from __future__ import annotations

import re
from collections import defaultdict
from typing import Any


def _normalize_text(value: Any) -> str:
    text = str(value or "").casefold()
    text = re.sub(r"\\s+", " ", text).strip()
    return text


def _bbox(proposal: dict[str, Any]) -> list[float] | None:
    raw = proposal.get("position_bbox") or proposal.get("bbox")
    if not isinstance(raw, (list, tuple)) or len(raw) < 4:
        return None
    try:
        box = [float(value) for value in raw[:4]]
    except (TypeError, ValueError):
        return None
    if box[2] <= box[0] or box[3] <= box[1]:
        return None
    return box


def _line_boxes(proposal: dict[str, Any]) -> list[list[float]]:
    """Return line-level geometry, falling back to the proposal bbox."""
    occurrences = proposal.get("position_occurrences")
    grouped: dict[str, list[list[float]]] = defaultdict(list)
    if isinstance(occurrences, list):
        for row in occurrences:
            if not isinstance(row, dict):
                continue
            raw = row.get("bbox")
            if not isinstance(raw, (list, tuple)) or len(raw) < 4:
                continue
            try:
                box = [float(value) for value in raw[:4]]
            except (TypeError, ValueError):
                continue
            if box[2] <= box[0] or box[3] <= box[1]:
                continue
            line_id = str(row.get("line_id") or "")
            if line_id:
                grouped[line_id].append(box)
    results: list[list[float]] = []
    for boxes in grouped.values():
        results.append([
            min(box[0] for box in boxes),
            min(box[1] for box in boxes),
            max(box[2] for box in boxes),
            max(box[3] for box in boxes),
        ])
    if results:
        return results
    fallback = _bbox(proposal)
    return [fallback] if fallback else []


def _same_baseline(left: list[float], right: list[float]) -> bool:
    left_h = max(0.1, left[3] - left[1])
    right_h = max(0.1, right[3] - right[1])
    vertical_overlap = max(0.0, min(left[3], right[3]) - max(left[1], right[1]))
    overlap_ratio = vertical_overlap / min(left_h, right_h)
    center_delta = abs(((left[1] + left[3]) / 2.0) - ((right[1] + right[3]) / 2.0))
    return overlap_ratio >= 0.60 and center_delta <= 4.5


def _coverage(inner: list[float], outer: list[float]) -> float:
    intersection = max(0.0, min(inner[2], outer[2]) - max(inner[0], outer[0])) * max(
        0.0, min(inner[3], outer[3]) - max(inner[1], outer[1])
    )
    area = max(0.01, (inner[2] - inner[0]) * (inner[3] - inner[1]))
    return intersection / area




def _list_root_id(proposal: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> str | None:
    """Return the nearest owning L for a proposal nested in list structure."""
    current_id = str(proposal.get("parent_proposal_id") or "")
    visited: set[str] = set()
    while current_id and current_id not in visited:
        visited.add(current_id)
        current = by_id.get(current_id)
        if current is None:
            return None
        if str(current.get("tag_role") or "") == "L":
            return current_id
        current_id = str(current.get("parent_proposal_id") or "")
    return None

def _span_is_between_paragraph_fragments(
    span_box: list[float], line_boxes: list[list[float]], *, max_gap: float = 260.0,
) -> bool:
    """Return whether one paragraph has same-baseline text on both sides of a Span.

    Some PDFs paint a sentence before and after an answer as separate text
    objects. The answer sits in the horizontal gap, so it is neither adjacent
    to the left fragment nor overlapping the right fragment. Treating the two
    fragments as one logical P is safe only when both flank the exact Span on
    the same visual baseline.
    """
    for left_index, left in enumerate(line_boxes):
        if not _same_baseline(left, span_box):
            continue
        left_gap = span_box[0] - left[2]
        if left_gap < -4.0:
            continue
        for right_index, right in enumerate(line_boxes):
            if right_index == left_index or not _same_baseline(right, span_box):
                continue
            right_gap = right[0] - span_box[2]
            if right_gap < -4.0:
                continue
            total_gap = right[0] - left[2]
            if total_gap >= max(0.0, span_box[2] - span_box[0] - 8.0) and total_gap <= max_gap:
                return True
    return False


def _suppress_duplicate_filled_answer_spans(page_proposals: list[dict[str, Any]]) -> int:
    """Keep one Span when blank detection and colour detection target same answer.

    A completed answer printed over a response line can be found by both the
    native blank detector and the red/pink ActualText detector. When both
    proposals now share one P owner and their text/glyph geometry identify the
    same occurrence, keep the blank-response Span (which carries the intended
    answer replacement) and suppress the duplicate red-text Span.
    """
    by_parent: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in page_proposals:
        if row.get("tag_role") != "Span" or row.get("writer_suppressed"):
            continue
        parent_id = str(row.get("parent_proposal_id") or "")
        if parent_id:
            by_parent[parent_id].append(row)

    suppressed = 0
    for siblings in by_parent.values():
        blank_spans = [row for row in siblings if str(row.get("activity_role") or "") == "blank_response"]
        red_spans = [row for row in siblings if str(row.get("activity_role") or "") == "red_student_response"]
        for red in red_spans:
            red_text = _normalize_text(red.get("text"))
            red_box = _bbox(red)
            if not red_text or red_box is None:
                continue
            for blank in blank_spans:
                if _normalize_text(blank.get("text")) != red_text:
                    continue
                blank_box = _bbox(blank)
                if blank_box is None:
                    continue
                if _coverage(red_box, blank_box) < 0.82 or _coverage(blank_box, red_box) < 0.82:
                    continue
                red["writer_suppressed"] = True
                red["writer_suppression_reason"] = "duplicate_red_text_span_for_existing_filled_blank_response"
                evidence = list(red.get("evidence") or [])
                if "duplicate_filled_answer_span_suppressed" not in evidence:
                    evidence.append("duplicate_filled_answer_span_suppressed")
                red["evidence"] = evidence
                suppressed += 1
                break
    return suppressed


def reassign_inline_span_owners(page_proposals: list[dict[str, Any]]) -> int:
    """Attach a standalone Span paragraph to its logical owning paragraph.

    This is deliberately conservative. It only reassigns a Span when:
    - its current parent is a P proposal whose complete text is exactly the Span text;
    - that P has exactly one Span child (so no sibling content is discarded);
    - a unique P in the same semantic container either ends immediately to the
      left of the Span, or has same-baseline text fragments on both sides of it.

    The second geometry pattern handles sentences whose pre-answer and
    post-answer fragments are separate native PDF text objects. The redundant
    wrapper P is suppressed only after the Span has been reparented. If blank
    and colour detectors found the same filled answer, only one Span survives.
    Detection text, ActualText, coordinates, MCIDs, and other proposals are not
    altered.
    """
    by_id = {
        str(row.get("element_id")): row
        for row in page_proposals
        if row.get("element_id")
    }
    paragraphs = [
        row for row in page_proposals
        if str(row.get("tag_role") or "") == "P"
        and not row.get("writer_suppressed")
        and _bbox(row) is not None
    ]
    # Precompute line geometry once per candidate paragraph. Rebuilding every
    # paragraph's word groups for every Span makes large worksheet pages
    # needlessly quadratic in the number of occurrences.
    paragraph_line_boxes = {
        str(row.get("element_id") or ""): _line_boxes(row)
        for row in paragraphs
    }
    paragraphs_by_container: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in paragraphs:
        paragraphs_by_container[str(row.get("parent_proposal_id") or "")].append(row)

    spans_by_parent: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in page_proposals:
        if str(row.get("tag_role") or "") == "Span":
            parent_id = str(row.get("parent_proposal_id") or "")
            if parent_id:
                spans_by_parent[parent_id].append(row)

    reassigned = 0
    for span in page_proposals:
        if str(span.get("tag_role") or "") != "Span":
            continue
        source_parent_id = str(span.get("parent_proposal_id") or "")
        source_parent = by_id.get(source_parent_id)
        if not source_parent or str(source_parent.get("tag_role") or "") != "P":
            continue
        if source_parent.get("writer_suppressed"):
            continue

        # Only collapse a wrapper paragraph when the Span represents all of its
        # visible text. This protects legitimate paragraphs containing multiple
        # inline spans, ordinary text, or more than one semantic child.
        child_spans = spans_by_parent.get(source_parent_id, [])
        span_text = _normalize_text(span.get("text"))
        parent_text = _normalize_text(source_parent.get("text"))
        if not span_text or parent_text != span_text or len(child_spans) != 1:
            continue

        source_box = _bbox(span) or _bbox(source_parent)
        if not source_box:
            continue

        source_container = str(source_parent.get("parent_proposal_id") or "")
        source_list_root = _list_root_id(source_parent, by_id)
        candidates: list[tuple[float, dict[str, Any]]] = []

        # First consider paragraphs in the same exact semantic container. This
        # remains the only route for simple adjacent-span reassignment.
        local_candidates = list(paragraphs_by_container.get(source_container, []))
        # A numbered exercise may place the red answer's standalone P in the
        # preceding LI while the sentence P is in the next LI. Only the
        # bracketed-fragment geometry rule may cross that LI boundary, and only
        # within the same owning list.
        if source_list_root:
            local_ids = {str(row.get("element_id") or "") for row in local_candidates}
            for candidate in paragraphs:
                candidate_id = str(candidate.get("element_id") or "")
                if candidate_id in local_ids or not candidate_id:
                    continue
                if _list_root_id(candidate, by_id) == source_list_root:
                    local_candidates.append(candidate)

        for candidate in local_candidates:
            candidate_id = str(candidate.get("element_id") or "")
            if not candidate_id or candidate_id == source_parent_id:
                continue
            if candidate.get("shared_across_pages") or candidate.get("writer_suppressed"):
                continue

            line_boxes = paragraph_line_boxes.get(candidate_id, [])
            same_container = str(candidate.get("parent_proposal_id") or "") == source_container
            adjacent_gap: float | None = None
            if same_container:
                for line_box in line_boxes:
                    if not _same_baseline(line_box, source_box):
                        continue
                    gap = source_box[0] - line_box[2]
                    # Inline continuation: a small left-to-right gap only. Do not
                    # attach items across columns, question rows, or large whitespace.
                    if -6.0 <= gap <= 22.0:
                        adjacent_gap = abs(gap)
                        break
            if adjacent_gap is not None:
                candidates.append((adjacent_gap, candidate))
                continue

            # When one logical P was extracted as two native text fragments,
            # the answer may occupy the gap between them. Require two distinct
            # fragments on the same baseline that flank the full answer bbox.
            if _span_is_between_paragraph_fragments(source_box, line_boxes):
                candidates.append((0.5, candidate))

        if not candidates:
            continue
        candidates.sort(key=lambda item: item[0])
        if len(candidates) > 1 and abs(candidates[0][0] - candidates[1][0]) < 2.0:
            # Two equally plausible left-hand paragraphs means the owner is not
            # uniquely determined; retain the original paragraph/Span structure.
            continue

        owner = candidates[0][1]
        owner_id = str(owner.get("element_id") or "")
        if not owner_id:
            continue

        span["parent_proposal_id"] = owner_id
        span["inline_span_owner_reassigned_from"] = source_parent_id
        span["inline_span_owner_rule"] = "same_container_same_baseline_adjacent_text"
        evidence = list(span.get("evidence") or [])
        if "inline_span_reparented_to_adjacent_paragraph" not in evidence:
            evidence.append("inline_span_reparented_to_adjacent_paragraph")
        span["evidence"] = evidence

        source_parent["writer_suppressed"] = True
        source_parent["writer_suppression_reason"] = "redundant_paragraph_wrapper_for_inline_span"
        source_evidence = list(source_parent.get("evidence") or [])
        if "redundant_paragraph_wrapper_suppressed_after_inline_span_reparent" not in source_evidence:
            source_evidence.append("redundant_paragraph_wrapper_suppressed_after_inline_span_reparent")
        source_parent["evidence"] = source_evidence
        reassigned += 1

    _suppress_duplicate_filled_answer_spans(page_proposals)
    return reassigned
