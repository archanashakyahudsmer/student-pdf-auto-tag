from __future__ import annotations

"""Conservative matching of semantic proposals to physical PDF word occurrences.

Text equality is evidence, never identity.  Every assignment is constrained by
page coordinates and, whenever possible, an exact ordered token sequence.  If
a broad proposal bbox contains more copies of a word than its text requires,
the matcher reports ambiguity instead of choosing the first visual occurrence.
"""

from collections import Counter, defaultdict
from typing import Any, Iterable


def _bbox(row: dict[str, Any]) -> tuple[float, float, float, float] | None:
    raw = row.get("bbox")
    if not isinstance(raw, (list, tuple)) or len(raw) < 4:
        return None
    try:
        x0, y0, x1, y1 = (float(value) for value in raw[:4])
    except (TypeError, ValueError):
        return None
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1, y1


def _sort_key(row: dict[str, Any]) -> tuple[float, float, int, int, int]:
    box = _bbox(row) or (0.0, 0.0, 0.0, 0.0)
    return (
        round(box[1], 1),
        round(box[0], 1),
        int(row.get("block_no", -1)),
        int(row.get("line_no", -1)),
        int(row.get("extraction_ordinal", 0)),
    )



def _visually_adjacent(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Whether two native words plausibly form neighboring text in reading order."""
    left_box = _bbox(left)
    right_box = _bbox(right)
    if left_box is None or right_box is None:
        return False
    lx0, ly0, lx1, ly1 = left_box
    rx0, ry0, rx1, ry1 = right_box
    left_height = max(1.0, ly1 - ly0)
    right_height = max(1.0, ry1 - ry0)
    line_height = max(left_height, right_height)
    vertical_gap = max(0.0, ry0 - ly1)
    horizontal_gap = rx0 - lx1
    same_visual_line = (
        abs(((ly0 + ly1) / 2.0) - ((ry0 + ry1) / 2.0)) <= max(2.5, line_height * 0.35)
        and -4.0 <= horizontal_gap <= max(18.0, line_height * 3.0)
    )
    if same_visual_line:
        return True

    same_block_wrapped_line = (
        int(left.get("block_no", -1)) >= 0
        and int(left.get("block_no", -1)) == int(right.get("block_no", -2))
        and int(right.get("line_no", -1)) == int(left.get("line_no", -2)) + 1
        and vertical_gap <= max(12.0, line_height * 2.2)
        and rx0 <= lx0 + max(30.0, line_height * 3.0)
    )
    return same_block_wrapped_line


def find_exact_token_windows(
    expected_tokens: list[str],
    spatial_occurrences: Iterable[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """Return every contiguous spatial token window equal to ``expected_tokens``."""
    if not expected_tokens:
        return []
    ordered = sorted(spatial_occurrences, key=_sort_key)
    values = [str(row.get("normalized_text") or "") for row in ordered]
    width = len(expected_tokens)
    windows: list[list[dict[str, Any]]] = []
    for start in range(0, len(values) - width + 1):
        if values[start:start + width] != expected_tokens:
            continue
        window = ordered[start:start + width]
        if all(_visually_adjacent(window[index], window[index + 1]) for index in range(width - 1)):
            windows.append(window)
    return windows


def match_spatial_occurrences(
    expected_tokens: list[str],
    spatial_occurrences: Iterable[dict[str, Any]],
    *,
    allow_multiple_blocks: bool = False,
) -> dict[str, Any]:
    """Match a proposal's token sequence to unique physical occurrences.

    Resolution order:
      1. One exact contiguous sequence inside the proposal bbox is accepted.
      2. Multiple exact sequences are ambiguous; none is selected.
      3. When no exact sequence exists, token inventory is used only if each
         token has no more physical candidates than the proposal requires.
      4. Excess duplicate candidates for a token are held for review.

    This deliberately avoids the previous Counter-and-first-match behaviour.
    """
    ordered = sorted(list(spatial_occurrences), key=_sort_key)
    if not expected_tokens or not ordered:
        return {
            "selected": [],
            "ambiguous": [],
            "status": "no_spatial_token_match",
            "method": "none",
        }

    windows = find_exact_token_windows(expected_tokens, ordered)
    if len(windows) == 1:
        selected = windows[0]
        return {
            "selected": selected,
            "ambiguous": [],
            "status": "matched_exact_sequence",
            "method": "exact_spatial_token_sequence",
        }
    if len(windows) > 1:
        ambiguous_by_id = {
            str(row.get("occurrence_id") or id(row)): row
            for window in windows for row in window
        }
        return {
            "selected": [],
            "ambiguous": list(ambiguous_by_id.values()),
            "status": "ambiguous_repeated_sequence",
            "method": "multiple_exact_spatial_token_sequences",
        }

    # If the exact expected words are present in reading order but are not
    # visually adjacent, they may be split across independent columns/cells.
    # Do not recombine them merely because their token inventory matches.
    required_tokens = set(expected_tokens)
    ordered_expected = [
        str(row.get("normalized_text") or "")
        for row in ordered
        if str(row.get("normalized_text") or "") in required_tokens
    ]
    if len(expected_tokens) > 1 and ordered_expected == expected_tokens and not allow_multiple_blocks:
        return {
            "selected": [],
            "ambiguous": [
                row for row in ordered
                if str(row.get("normalized_text") or "") in required_tokens
            ],
            "status": "ambiguous_noncontiguous_token_sequence",
            "method": "matching_tokens_are_not_visually_adjacent",
        }

    # If a multi-word proposal spans several native text blocks but cannot be
    # matched as one visually contiguous sequence, the words may belong to
    # separate table cells/cards. Do not recombine a token inventory across
    # those independent blocks.
    candidate_blocks = {int(row.get("block_no", -1)) for row in ordered}
    if len(expected_tokens) > 1 and len(candidate_blocks - {-1}) > 1 and not allow_multiple_blocks:
        return {
            "selected": [],
            "ambiguous": [
                row for row in ordered
                if str(row.get("normalized_text") or "") in set(expected_tokens)
            ],
            "status": "ambiguous_disjoint_text_blocks",
            "method": "multi_block_sequence_not_contiguous",
        }

    required = Counter(expected_tokens)
    available: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in ordered:
        token = str(row.get("normalized_text") or "")
        if token in required:
            available[token].append(row)

    selected: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []
    for token, required_count in required.items():
        candidates = available.get(token, [])
        if len(candidates) > required_count:
            ambiguous.extend(candidates)
            continue
        selected.extend(candidates)

    selected_ids = {str(row.get("occurrence_id") or id(row)) for row in selected}
    ambiguous = [
        row for row in ambiguous
        if str(row.get("occurrence_id") or id(row)) not in selected_ids
    ]
    if ambiguous and selected:
        status = "matched_partial_with_ambiguous_repeats"
        method = "token_inventory_with_duplicate_review"
    elif ambiguous:
        status = "ambiguous_repeated_token"
        method = "duplicate_token_candidates_exceed_proposal_text"
    elif selected:
        status = "matched_token_inventory"
        method = "unique_token_inventory"
    else:
        status = "no_spatial_token_match"
        method = "none"
    return {
        "selected": sorted(selected, key=_sort_key),
        "ambiguous": sorted(ambiguous, key=_sort_key),
        "status": status,
        "method": method,
    }


def select_unique_best_geometry_match(
    matches: Iterable[tuple[Any, Any]],
    *,
    overlap_tolerance: float = 0.005,
    distance_tolerance: float = 1.0,
) -> dict[str, Any]:
    """Choose one geometrically best match, or explicitly report a near tie.

    Each row is ``(score_tuple, payload)`` where score[0] is overlap and
    score[1] is negative center distance.  Equal/near-equal candidates are not
    broken by iteration or source-text order.
    """
    rows = [(score, payload) for score, payload in matches if score is not None]
    if not rows:
        return {"selected": None, "ambiguous": False, "candidates": []}
    rows.sort(key=lambda row: row[0], reverse=True)
    best_score, best_payload = rows[0]
    best_overlap = float(best_score[0])
    best_distance = -float(best_score[1])
    near_ties = []
    for score, payload in rows[1:]:
        overlap = float(score[0])
        distance = -float(score[1])
        if (
            abs(best_overlap - overlap) <= overlap_tolerance
            and abs(best_distance - distance) <= distance_tolerance
        ):
            near_ties.append(payload)
    if near_ties:
        return {
            "selected": None,
            "ambiguous": True,
            "candidates": [best_payload, *near_ties],
        }
    return {"selected": best_payload, "ambiguous": False, "candidates": [best_payload]}
