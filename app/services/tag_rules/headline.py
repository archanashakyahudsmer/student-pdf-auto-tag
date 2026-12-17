from __future__ import annotations

from typing import Any

from .level import classify_heading_level


def build_headline_proposal(
    item: dict[str, Any], page_number: int, index: int, baseline: float
) -> dict[str, Any] | None:
    """Build an H1/H2 proposal when the independent level rule accepts a line."""
    decision = classify_heading_level(item, baseline)
    if decision is None:
        return None
    role, confidence, evidence = decision
    text = str(item.get("text") or "").strip()
    return {
        "element_id": f"p{page_number:04d}-proposal-{role.casefold()}-{index:03d}",
        "page_number": page_number,
        "tag_role": role,
        "suggested_role": role,
        "activity_role": "heading",
        "text": text,
        "bbox": item.get("bbox"),
        "confidence": confidence,
        "evidence": [evidence, "font_metrics", "page_layout"],
        "review_required": True,
    }
