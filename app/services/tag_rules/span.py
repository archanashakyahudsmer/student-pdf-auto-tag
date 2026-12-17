from __future__ import annotations

from typing import Any

from ..span_classifier import detect_inline_span_candidates


def build_inline_span_proposals(
    parent_proposal: dict[str, Any],
    *,
    page_number: int,
    evidence_context: str | None = None,
) -> list[dict[str, Any]]:
    """Build inline Span proposals nested under an existing text proposal."""
    parent_id = str(parent_proposal.get("element_id") or "")
    text = str(parent_proposal.get("text") or "")
    if not parent_id or not text:
        return []

    proposals: list[dict[str, Any]] = []
    for span_index, candidate in enumerate(detect_inline_span_candidates(text), start=1):
        evidence = [candidate["reason"], "inline_text_pattern"]
        if evidence_context:
            evidence.append(evidence_context)
        proposals.append({
            "element_id": f"{parent_id}-span-{span_index:02d}",
            "parent_proposal_id": parent_id,
            "page_number": page_number,
            "tag_role": "Span",
            "suggested_role": "Span",
            "activity_role": candidate["semantic_category"],
            "text": candidate["matched_text"],
            "bbox": parent_proposal.get("bbox"),
            "confidence": candidate["confidence"],
            "evidence": evidence,
            "review_required": True,
            "character_range": [candidate["start"], candidate["end"]],
        })
    return proposals
