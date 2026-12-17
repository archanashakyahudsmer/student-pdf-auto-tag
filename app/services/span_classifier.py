from __future__ import annotations

import re
from typing import Any


def classify_actual_text(actual_text: str | None) -> dict[str, Any]:
    """Classify the meaning of /ActualText without changing the PDF role."""
    raw = actual_text or ""
    text = re.sub(r"\s+", " ", raw).strip()
    low = text.casefold()

    if not text:
        category, confidence = "no_actual_text", 0.0
    elif re.search(r"blank\s+student'?s?\s+response\s+is", low):
        category, confidence = "answer_replacement", 0.99
    elif low == "blank" or low.startswith("blank "):
        category, confidence = "blank_response", 0.99
    elif "check box unchecked" in low or "checkbox unchecked" in low:
        category, confidence = "checkbox_unchecked", 0.99
    elif "check box checked" in low or "checkbox checked" in low:
        category, confidence = "checkbox_checked", 0.99
    elif "check box" in low or "checkbox" in low:
        category, confidence = "checkbox", 0.96
    elif "tick mark" in low or "check mark" in low:
        category, confidence = "tick_mark", 0.98
    elif "exclamation mark" in low:
        category, confidence = "punctuation_exclamation", 0.99
    elif "answer choice" in low and "circled" in low:
        category, confidence = "selected_circled_answer", 0.99
    elif "crossed out and replaced" in low:
        category, confidence = "text_correction_replacement", 0.99
    elif "striked out" in low or "strikethrough" in low or "struck through" in low:
        category, confidence = "formatting_strikethrough", 0.98
    elif " is bold" in low or low.endswith("bold"):
        category, confidence = "formatting_bold", 0.96
    elif "possible answers" in low:
        category, confidence = "possible_answer_guidance", 0.99
    elif "answers will vary" in low:
        category, confidence = "variable_answer_guidance", 0.99
    else:
        category, confidence = "inline_replacement_or_other", 0.60

    return {
        "semantic_category": category,
        "actual_text": raw,
        "classification_confidence": confidence,
    }


def detect_inline_span_candidates(text: str) -> list[dict[str, Any]]:
    """Find conservative visual/text candidates in untagged text.

    These classifications describe Span /ActualText semantics. The writer creates Span structure only when a text run can be mapped safely.
    """
    candidates: list[dict[str, Any]] = []
    patterns = [
        (r"_{2,}", "blank_response_candidate", 0.88, "underscore placeholder"),
        (r"…{2,}|\.{3,}", "blank_or_ellipsis_candidate", 0.55, "ellipsis-like placeholder"),
        (r"[□☐☑✓✔✗✘]", "checkbox_or_tick_candidate", 0.82, "checkbox/tick glyph"),
        (r"(?<!\w)!(?!\w)", "punctuation_exclamation_candidate", 0.48, "standalone exclamation mark"),
    ]
    for pattern, category, confidence, reason in patterns:
        for match in re.finditer(pattern, text):
            candidates.append({
                "start": match.start(),
                "end": match.end(),
                "matched_text": match.group(0),
                "semantic_category": category,
                "confidence": confidence,
                "reason": reason,
                "review_required": True,
            })
    return sorted(candidates, key=lambda item: item["start"])
