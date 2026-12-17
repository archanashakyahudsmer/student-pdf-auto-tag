from __future__ import annotations

import re
from typing import Any

ACTIVITY_PATTERNS: list[tuple[str, str, float]] = [
    ("match_following", r"\bmatch\s+(?:the\s+)?following\b|\bmatch\s+the\s+words\b|\bmatch\s+the\s+pictures\b", 0.96),
    ("circle_select", r"\bcircle\b|\bchoose\s+the\s+(?:correct|right)\b|\bselect\s+(?:the|an?)\s+answer\b", 0.95),
    ("complete_family_chart", r"\bcomplete\s+(?:the\s+)?(?:family\s+)?(?:tree|chart)\b|\bfamily\s+tree\b", 0.94),
    ("complete_conversation", r"\bcomplete\s+(?:the\s+)?conversation\b|\bcomplete\s+the\s+dialog(?:ue)?\b", 0.96),
    ("word_bank_completion", r"\bword\s+bank\b|\buse\s+the\s+words?\s+(?:in|from)\s+the\s+box\b|\buse\s+words?\s+(?:in|from)\s+the\s+box\b", 0.91),
    ("image_labeling", r"\blabel\s+(?:the|each|the following)\b|\bwrite\s+the\s+names?\s+under\b", 0.88),
    ("true_false", r"\btrue\s+or\s+false\b|\btrue\s*/\s*false\b", 0.97),
    ("checkbox_response", r"\bcheck\s+the\s+(?:box|boxes)\b|\btick\s+the\s+(?:box|boxes)\b", 0.93),
    ("reading_comprehension", r"\bread\s+(?:the\s+)?(?:text|passage|story)\b", 0.80),
    ("question_answer", r"\banswer\s+the\s+questions?\b|\bask\s+and\s+answer\b", 0.90),
    ("free_response_writing", r"\bwrite\s+(?:about|a|an|your)\b|\bwrite\s+sentences?\b", 0.78),
    ("draw_visual_response", r"\bdraw\b|\bcomplete\s+the\s+picture\b", 0.80),
    ("role_play", r"\brole[- ]play\b|\bwork\s+with\s+a\s+partner\b|\bpractice\s+the\s+conversation\b", 0.90),
    ("sentence_completion", r"\bcomplete\s+the\s+sentences?\b|\bfill\s+in\s+the\s+blanks?\b", 0.91),
]


def classify_instruction(text: str) -> list[dict[str, Any]]:
    normalized = re.sub(r"\s+", " ", text).strip()
    results: list[dict[str, Any]] = []
    for category, pattern, confidence in ACTIVITY_PATTERNS:
        if re.search(pattern, normalized, flags=re.IGNORECASE):
            results.append({
                "activity_type": category,
                "instruction_text": normalized,
                "confidence": confidence,
                "evidence": "instruction_phrase_rule",
                "review_required": confidence < 0.9,
            })
    if not results and re.match(r"^(?:look|read|write|complete|circle|check|choose|answer|talk|ask|tell|draw|label|work)\b", normalized, re.I):
        results.append({
            "activity_type": "instruction_unclassified",
            "instruction_text": normalized,
            "confidence": 0.50,
            "evidence": "instruction_verb_candidate",
            "review_required": True,
        })
    return results
