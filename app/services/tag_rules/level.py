from __future__ import annotations

import re
from statistics import median
from typing import Any

# Heading recognition is deliberately conservative. Bold text alone is not a
# heading: worksheets frequently use bold for exercise instructions and inline
# emphasis inside ordinary paragraphs.
HEADING_LEVEL_RULES: tuple[dict[str, Any], ...] = (
    {
        "role": "H1",
        "minimum_size_ratio": 1.55,
        "maximum_text_length": 100,
        "confidence": 0.90,
        "evidence": "large_standalone_title_font",
        "requires_bold": False,
    },
    {
        "role": "H2",
        "minimum_size_ratio": 1.22,
        "maximum_text_length": 100,
        "confidence": 0.80,
        "evidence": "standalone_heading_font_and_weight",
    },
)

_EXERCISE_INSTRUCTION = re.compile(
    r"^(?:read|write|look\s+at|complete|fill\s+in|match|circle|choose|check|"
    r"listen|work\s+with|answer|discuss|talk\s+about|ask|tell|describe|draw|"
    r"number|underline|correct|say|repeat|unscramble|put|use|compare|share|"
    r"think|watch|imagine|make)\b",
    re.IGNORECASE,
)

_SENTENCE_END = re.compile(r"[.!?;:]\s*$")


def _heading_style(item: dict[str, Any]) -> tuple[float, bool, bool] | None:
    """Return a stable line style; reject mixed-style paragraph aggregates."""
    lines = item.get("paragraph_lines")
    if not isinstance(lines, list) or not lines:
        lines = [item]

    sizes: list[float] = []
    bold_flags: list[bool] = []
    has_mixed_style = any(bool(line.get("mixed_font_style")) for line in lines)
    for line in lines:
        if line.get("mixed_font_size"):
            return None
        try:
            size = float(line.get("font_size") or 0.0)
        except (TypeError, ValueError):
            return None
        if size <= 0:
            return None
        sizes.append(size)
        bold_flags.append(bool(line.get("bold")))

    center_size = median(sizes)
    tolerance = max(0.75, center_size * 0.08)
    if max(sizes) - min(sizes) > tolerance:
        return None

    # A wrapped, multi-line heading is possible, but its lines must share the
    # same typography. A paragraph containing one bold line is not a heading.
    if len(set(bold_flags)) > 1:
        has_mixed_style = True
    return center_size, all(bold_flags), has_mixed_style


def classify_heading_level(item: dict[str, Any], baseline: float) -> tuple[str, float, str] | None:
    """Return (H-role, confidence, evidence), or None when the line is not a heading.

    The rule rejects paragraph-sized aggregates, mixed typography, ordinary
    sentence text and worksheet instructions before applying size thresholds.
    """
    text = str(item.get("text") or "").strip()
    if not text or item.get("role_override"):
        return None
    if len(text) > 100 or _EXERCISE_INSTRUCTION.match(text):
        return None
    if _SENTENCE_END.search(text):
        return None

    try:
        line_count = int(item.get("line_count") or len(item.get("paragraph_lines") or []) or 1)
    except (TypeError, ValueError):
        line_count = 1
    if line_count > 2:
        return None

    style = _heading_style(item)
    if style is None:
        return None
    size, is_bold, has_mixed_style = style
    baseline_value = max(float(baseline or 10.0), 0.1)
    ratio = size / baseline_value
    is_short = len(text) <= 100
    word_count = len(text.split())

    for rule in HEADING_LEVEL_RULES:
        role = str(rule["role"])
        if not is_short or ratio < float(rule["minimum_size_ratio"]):
            continue
        # Mixed bold/regular typography is allowed for a very large H1 title
        # (e.g. "Unit 8 Unit Opener"), but not for an H2 candidate.
        if has_mixed_style and role != "H1":
            continue
        if rule.get("requires_bold") and not is_bold:
            continue
        # H2 must be a single standalone line with at least two words.
        # Bold headings need 1.22x size contrast; non-bold headings need a
        # stronger size contrast and title-case wording. This excludes common
        # short worksheet answers (e.g. "backpack", "Wednesday", "on the desk").
        if role == "H2":
            if line_count != 1 or word_count < 2:
                continue
            if not is_bold:
                title_words = [word for word in re.findall(r"[A-Za-z][A-Za-z'-]*", text)]
                title_case = bool(title_words) and sum(word[0].isupper() for word in title_words) / len(title_words) >= 0.70
                if ratio < 1.40 or not title_case:
                    continue
        return str(rule["role"]), float(rule["confidence"]), str(rule["evidence"])
    return None
