from __future__ import annotations

import re
from statistics import median
from typing import Any

# Shared PDF-point tolerances for section paragraphs and list-body paragraphs.
# Punctuation is evidence about the text, never an automatic boundary by itself.
PARAGRAPH_SOFT_GAP_PT = 8.0
PARAGRAPH_SOFT_GAP_FONT_RATIO = 0.55
PARAGRAPH_HARD_GAP_PT = 22.0
PARAGRAPH_HARD_GAP_FONT_RATIO = 1.70
SAME_BASELINE_TOLERANCE_PT = 3.0
PARAGRAPH_INDENT_CHANGE_PT = 10.0

_TERMINAL_PUNCTUATION = re.compile(r"[.!?][\"'’”\)\]\}]*$")
_CONTINUATION_START = re.compile(
    r"^(?:and|or|but|because|which|that|while|when|where|as|so|to|of|for|with|from|by|in|on|at|however|therefore|also|instead|for example|in addition)\b",
    re.IGNORECASE,
)
_LIST_MARKER_AT_START = re.compile(
    r"^\s*(?:[0-9]+[.)]|[A-Za-z][.)]|[•●▪◦‣⁃–—-])\s+"
)
_INCOMPLETE_TAIL_WORDS = {
    "a", "an", "the", "all", "and", "or", "but", "because", "although",
    "as", "if", "when", "where", "which", "who", "whom", "whose", "that",
    "what", "while", "than", "to", "of", "for", "with", "from", "by",
    "in", "on", "at", "into", "onto", "over", "under", "between",
    "very", "more", "less", "your", "my", "his", "her", "their", "our",
    "its", "is", "are", "was", "were", "be", "been", "being", "am",
    "can", "could", "would", "should", "will", "may", "might", "must",
    "he's", "she's", "it's", "they're", "we're", "i'm", "you're",
}


def _text(item: dict[str, Any]) -> str:
    return re.sub(r"\s+", " ", str(item.get("text") or "")).strip()


def _bbox(item: dict[str, Any]) -> list[float] | None:
    raw = item.get("bbox")
    if not isinstance(raw, (list, tuple)) or len(raw) < 4:
        return None
    try:
        return [float(value) for value in raw[:4]]
    except (TypeError, ValueError):
        return None


def _font_size(item: dict[str, Any], fallback: float = 10.0) -> float:
    try:
        return max(float(item.get("font_size") or fallback), 1.0)
    except (TypeError, ValueError):
        return max(fallback, 1.0)


def _union_bbox(boxes: list[list[float] | None]) -> list[float] | None:
    valid = [box for box in boxes if box is not None]
    if not valid:
        return None
    return [min(b[0] for b in valid), min(b[1] for b in valid), max(b[2] for b in valid), max(b[3] for b in valid)]


def _same_source_block(previous: dict[str, Any], current: dict[str, Any]) -> bool:
    a, b = previous.get("source_block_index"), current.get("source_block_index")
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return a == b


def _starts_continuation(text: str) -> bool:
    clean = str(text or "").lstrip()
    if not clean or _LIST_MARKER_AT_START.match(clean):
        return False
    # Lowercase at a line/block start is strong evidence of a wrapped sentence.
    # Explicit connector words are also accepted, but case-sensitive: "The" or
    # "A." at the start of a new paragraph must not be mistaken for continuation.
    return clean[:1].islower() or bool(_CONTINUATION_START.match(clean))




def _ends_incomplete_clause(text: str) -> bool:
    """Return whether the final word normally requires following text."""
    clean = str(text or "").casefold().replace("’", "'").replace("‘", "'")
    clean = re.sub(r"[\s\"')\]\}.,;:!?]+$", "", clean)
    match = re.search(r"[a-z]+(?:'[a-z]+)?$", clean)
    return bool(match and match.group(0) in _INCOMPLETE_TAIL_WORDS)


def _starts_inline_punctuation(text: str) -> bool:
    return bool(re.match(r"^\s*[,.;:!?]", str(text or "")))


def _mark_multi_column_source_blocks(lines: list[dict[str, Any]]) -> None:
    """Mark text blocks that contain repeated two-column baseline rows.

    Word banks and compact grids often store two or more independent items on
    each baseline. A same-baseline lowercase phrase in such a block must not be
    joined to the phrase in the neighboring column.
    """
    by_block: dict[Any, list[dict[str, Any]]] = {}
    for line in lines:
        block_id = line.get("source_block_index")
        if block_id is not None and _bbox(line) is not None:
            by_block.setdefault(block_id, []).append(line)

    for rows in by_block.values():
        baseline_groups: list[list[dict[str, Any]]] = []
        for row in sorted(rows, key=lambda item: (_bbox(item) or [0, 0, 0, 0])[1]):
            box = _bbox(row)
            assert box is not None
            center = (box[1] + box[3]) / 2.0
            group = next((
                candidate for candidate in baseline_groups
                if abs(((candidate[0]["_center_y"])) - center) <= max(3.0, 0.22 * _font_size(row))
            ), None)
            if group is None:
                row["_center_y"] = center
                baseline_groups.append([row])
            else:
                row["_center_y"] = center
                group.append(row)

        repeated_rows = [group for group in baseline_groups if len(group) >= 2]
        if len(repeated_rows) >= 2:
            # Require a repeated left/right x-position pattern, not just two
            # coincident fragments in one paragraph containing a blank.
            left_edges = [sorted(_bbox(row)[0] for row in group if _bbox(row)) for group in repeated_rows]
            if all(len(values) >= 2 for values in left_edges):
                first_columns = [values[0] for values in left_edges]
                second_columns = [values[-1] for values in left_edges]
                stable_columns = (
                    max(first_columns) - min(first_columns) <= 18.0
                    and max(second_columns) - min(second_columns) <= 24.0
                    and min(second_columns) - max(first_columns) >= 45.0
                )
                if stable_columns:
                    for row in rows:
                        row["_source_block_multicolumn"] = True


def _join_text(previous: str, current: str) -> str:
    left = str(previous or "").rstrip()
    right = str(current or "").lstrip()
    if not left:
        return right
    if not right:
        return left
    # Preserve printed hyphenation across a line break (e.g. "well-" + "known").
    # A punctuation fragment can also be emitted as a separate PDF text run
    # after an inline blank; do not insert a space before that punctuation.
    if right[:1] in ',.;:!?)]}”’':
        separator = ""
    else:
        separator = "" if left.endswith(("-", "\u00ad")) and right[:1].islower() else " "
    return left + separator + right


def _same_baseline(a: list[float], b: list[float], font_size: float) -> bool:
    ac = (a[1] + a[3]) / 2.0
    bc = (b[1] + b[3]) / 2.0
    return abs(bc - ac) <= max(SAME_BASELINE_TOLERANCE_PT, 0.22 * font_size)


def should_join_paragraph_lines(
    previous: dict[str, Any], current: dict[str, Any], *, context: str = "section"
) -> bool:
    """Decide whether extracted lines belong to one complete logical paragraph.

    One P may contain several sentences. PDF text-block identity and terminal
    punctuation are clues, not paragraph boundaries. For separate text blocks,
    normal baseline spacing and column alignment allow uppercase continuation;
    larger gaps, list-like repeated starts, first-line indentation and column
    shifts protect separate worksheet items and table cells.
    """
    previous_text, current_text = _text(previous), _text(current)
    previous_box, current_box = _bbox(previous), _bbox(current)
    if not previous_text or not current_text or previous_box is None or current_box is None:
        return False

    font_size = max(_font_size(previous), _font_size(current))
    same_block = _same_source_block(previous, current)
    gap = current_box[1] - previous_box[3]
    indent_delta = current_box[0] - previous_box[0]
    indent_tolerance = max(7.0, 0.55 * font_size)
    same_indent = abs(indent_delta) <= indent_tolerance
    same_style = abs(_font_size(previous) - _font_size(current)) <= max(1.5, 0.12 * font_size)
    terminal = bool(_TERMINAL_PUNCTUATION.search(previous_text))
    starts_continuation = _starts_continuation(current_text)
    starts_marker = bool(_LIST_MARKER_AT_START.match(current_text))
    ends_soft = previous_text.endswith((",", ";", ":", "—", "–", "-", "\u00ad"))

    if starts_marker or not same_style:
        return False

    # Lines assigned to different page-level columns never belong to the same
    # paragraph, even when the PDF stores both columns in a single text block.
    if (previous.get("_page_multicolumn") and current.get("_page_multicolumn")
            and previous.get("_page_column_index") != current.get("_page_column_index")):
        return False

    same_baseline = _same_baseline(previous_box, current_box, font_size)
    if same_baseline:
        # These are separate text fragments on one printed baseline. Join only
        # when the text proves they are pieces of the same sentence/blank slot;
        # do not merge neighboring table cells or word-bank columns.
        if (not same_block or previous.get("_source_block_multicolumn") or current.get("_source_block_multicolumn")
                or previous.get("_page_multicolumn") or current.get("_page_multicolumn")):
            return False
        if _starts_inline_punctuation(current_text):
            return True
        # A single PDF text block can contain several runs on one printed line
        # when blanks/answer spaces interrupt the sentence. Reassemble these
        # fragments before evaluating the following visual line. Repeated
        # two-column blocks are marked above and remain protected.
        if current_box[0] >= previous_box[0] - 2.0:
            return True
        return not terminal and _ends_incomplete_clause(previous_text)

    # A real column transition moves right and returns near the top of the next
    # column. It is not an ordinary nearby block or a table-cell transition.
    column_transition = (
        indent_delta >= max(70.0, 2.5 * font_size)
        and current_box[1] <= previous_box[1] - max(18.0, 1.5 * font_size)
    )
    if column_transition:
        return (not terminal) or ends_soft or starts_continuation

    # Large horizontal movement on the same vertical progression is more likely
    # another column/cell than a continuation of the same paragraph. Modest
    # hanging indents are permitted within LBody.
    normal_line_gap = max(4.5, 0.35 * font_size)
    soft_gap = max(PARAGRAPH_SOFT_GAP_PT, PARAGRAPH_SOFT_GAP_FONT_RATIO * font_size)
    hard_gap = max(PARAGRAPH_HARD_GAP_PT, PARAGRAPH_HARD_GAP_FONT_RATIO * font_size)
    follows_fragmented_baseline = bool(
        previous.get("_same_line_fragments")
        and same_block
        and not previous.get("_source_block_multicolumn")
        and not current.get("_source_block_multicolumn")
    )
    max_same_column_shift = max(24.0, 1.8 * font_size) if context == "list_body" else max(18.0, 1.4 * font_size)
    # Worksheet text can resume at a different x-coordinate after an inline
    # blank. Continuation wording and a normal line pitch are supporting cues.
    continuation_text_flow = starts_continuation and gap <= max(soft_gap, normal_line_gap * 1.5)
    if abs(indent_delta) > max_same_column_shift and not (follows_fragmented_baseline or continuation_text_flow):
        return False
    if gap < -max(2.0, 0.20 * font_size):
        return False
    if gap >= hard_gap:
        return False

    # Rightward first-line indent is a paragraph-start cue. In an LBody, a
    # modest rightward shift is often just a hanging indent; require spacing too.
    starts_indented_paragraph = (        indent_delta >= max(PARAGRAPH_INDENT_CHANGE_PT, 0.70 * font_size)
        and not (previous.get("_same_line_fragments") and indent_delta <= max(18.0, 1.5 * font_size))
        and not follows_fragmented_baseline
        and (context != "list_body" or gap > normal_line_gap)
    )
    if starts_indented_paragraph:
        return False

    if same_block:
        if gap <= soft_gap:
            return True
        if ends_soft or starts_continuation:
            return True
        return False

    # Across distinct source blocks, require normal line pitch for an automatic
    # join. This supports uppercase sentence continuation after a period while
    # keeping nearby but separate options/prompts as separate P elements.
    same_column = abs(indent_delta) <= max_same_column_shift
    if gap <= normal_line_gap and same_column:
        return True

    # A slightly wider gap is accepted only with strong continuation evidence.
    if (ends_soft or (starts_continuation and not terminal)) and gap <= min(hard_gap, soft_gap * 1.5) and same_column:
        return True

    if terminal and gap > soft_gap:
        return False
    return False


def _last_baseline_context(lines: list[dict[str, Any]]) -> dict[str, Any]:
    """Combine only the final visual baseline for the next line decision."""
    if not lines:
        return {}
    anchor = lines[-1]
    anchor_box = _bbox(anchor)
    if anchor_box is None:
        return dict(anchor)
    font_size = _font_size(anchor)
    cluster: list[dict[str, Any]] = []
    for row in reversed(lines):
        row_box = _bbox(row)
        if row_box is None or not _same_baseline(row_box, anchor_box, font_size):
            break
        cluster.append(row)
    cluster.reverse()
    context = dict(cluster[0])
    text = ""
    for row in cluster:
        text = _join_text(text, _text(row))
    context["text"] = text
    context["bbox"] = _union_bbox([_bbox(row) for row in cluster])
    context["font_size"] = max(_font_size(row) for row in cluster)
    if all(row.get("source_block_index") == cluster[0].get("source_block_index") for row in cluster):
        context["source_block_index"] = cluster[0].get("source_block_index")
    else:
        context.pop("source_block_index", None)
    context["_source_block_multicolumn"] = any(row.get("_source_block_multicolumn") for row in cluster)
    context["_same_line_fragments"] = len(cluster) > 1
    return context


def annotate_multi_column_page_layout(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    """Mark repeated page-level text columns even when PDF text is split into blocks.

    Many PDFs store each visual row/cell in a separate text block. The older
    source-block-only check could therefore miss a two-column reference chart
    when each block contained only one or two lines. This pass looks for the
    same pair of x anchors on at least three distinct baselines across the page.
    It does not merge text; it supplies conservative column-boundary evidence
    to the paragraph grouper.
    """
    lines = [line for block in blocks for line in block.get("lines", []) if _text(line) and _bbox(line)]
    if len(lines) < 4:
        return {"detected": False, "column_anchors": [], "paired_baselines": 0}

    baseline_groups: list[list[dict[str, Any]]] = []
    for line in sorted(lines, key=lambda row: ((_bbox(row) or [0, 0, 0, 0])[1], (_bbox(row) or [0, 0, 0, 0])[0])):
        box = _bbox(line)
        assert box is not None
        center = (box[1] + box[3]) / 2.0
        tolerance = max(3.0, 0.22 * _font_size(line))
        group = next((candidate for candidate in baseline_groups
                      if abs(float(candidate[0]["_page_center_y"]) - center) <= tolerance), None)
        if group is None:
            line["_page_center_y"] = center
            baseline_groups.append([line])
        else:
            line["_page_center_y"] = center
            group.append(line)

    paired = [group for group in baseline_groups if len(group) >= 2]
    if len(paired) < 3:
        return {"detected": False, "column_anchors": [], "paired_baselines": len(paired)}

    # Cluster starts into stable column anchors (within a modest typographic tolerance).
    starts = sorted((_bbox(line) or [0, 0, 0, 0])[0] for line in lines)
    anchor_clusters: list[list[float]] = []
    for x0 in starts:
        if not anchor_clusters or x0 - sum(anchor_clusters[-1]) / len(anchor_clusters[-1]) > 18.0:
            anchor_clusters.append([x0])
        else:
            anchor_clusters[-1].append(x0)
    anchors = [sum(cluster) / len(cluster) for cluster in anchor_clusters if len(cluster) >= 2]
    if len(anchors) < 2:
        return {"detected": False, "column_anchors": anchors, "paired_baselines": len(paired)}

    # Find a stable pair that co-occurs on at least three baselines.
    best_pair: tuple[float, float] | None = None
    best_count = 0
    for left_index, left in enumerate(anchors):
        for right in anchors[left_index + 1:]:
            if right - left < 60.0:
                continue
            count = 0
            for group in paired:
                xs = [(_bbox(line) or [0, 0, 0, 0])[0] for line in group]
                has_left = any(abs(x - left) <= 18.0 for x in xs)
                has_right = any(abs(x - right) <= 18.0 for x in xs)
                if has_left and has_right:
                    count += 1
            if count > best_count:
                best_count, best_pair = count, (left, right)

    if best_pair is None or best_count < 3:
        return {"detected": False, "column_anchors": anchors, "paired_baselines": best_count}

    left, right = best_pair
    marked = 0
    for line in lines:
        x0 = (_bbox(line) or [0, 0, 0, 0])[0]
        if abs(x0 - left) <= 18.0:
            line["_page_multicolumn"] = True
            line["_page_column_index"] = 0
            marked += 1
        elif abs(x0 - right) <= 18.0:
            line["_page_multicolumn"] = True
            line["_page_column_index"] = 1
            marked += 1
    return {
        "detected": marked > 0,
        "column_anchors": [round(left, 2), round(right, 2)],
        "paired_baselines": best_count,
        "marked_lines": marked,
    }

def annotate_multi_column_source_blocks(lines: list[dict[str, Any]]) -> None:
    """Annotate repeated left/right baseline grids before list-body grouping."""
    _mark_multi_column_source_blocks(lines)


def combine_paragraph_lines(lines: list[dict[str, Any]]) -> dict[str, Any]:
    """Combine visual line records into one paragraph candidate."""
    usable = [line for line in lines if _text(line)]
    if not usable:
        return {}
    combined = dict(usable[0])
    combined_text = ""
    for line in usable:
        combined_text = _join_text(combined_text, _text(line))
    combined["text"] = combined_text
    combined["bbox"] = _union_bbox([_bbox(line) for line in usable])
    line_sizes = [_font_size(line) for line in usable]
    combined["font_size"] = median(line_sizes)
    bold_flags = [bool(line.get("bold")) for line in usable]
    combined["bold"] = bool(bold_flags) and all(bold_flags)
    combined["mixed_font_style"] = any(bool(line.get("mixed_font_style")) for line in usable) or len(set(bold_flags)) > 1
    combined["mixed_font_size"] = any(bool(line.get("mixed_font_size")) for line in usable) or (
        max(line_sizes) - min(line_sizes) > max(0.75, median(line_sizes) * 0.08)
    )
    combined["fonts"] = list(dict.fromkeys(font for line in usable for font in (line.get("fonts") or []) if font))
    combined["line_count"] = len(usable)
    combined["source_line_indices"] = [line.get("source_line_index") for line in usable]
    combined["source_block_indices"] = list(dict.fromkeys(
        line.get("source_block_index") for line in usable if line.get("source_block_index") is not None
    ))
    combined["paragraph_lines"] = [dict(line) for line in usable]
    return combined


def group_paragraph_lines(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group unlisted text lines into logical paragraphs, preserving block order."""
    ordered = sorted(
        [line for line in lines if _text(line)],
        key=lambda row: (
            int(row.get("source_block_index", 10**9)),
            int(row.get("source_line_index", 10**9)),
            (_bbox(row) or [0.0, 0.0, 0.0, 0.0])[1],
            (_bbox(row) or [0.0, 0.0, 0.0, 0.0])[0],
        ),
    )
    _mark_multi_column_source_blocks(ordered)
    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for line in ordered:
        previous_context = _last_baseline_context(current) if current else None
        if previous_context and should_join_paragraph_lines(previous_context, line, context="section"):
            current.append(line)
        else:
            if current:
                groups.append(current)
            current = [line]
    if current:
        groups.append(current)
    return [combine_paragraph_lines(group) for group in groups]


def build_paragraph_proposal(
    item: dict[str, Any], page_number: int, index: int, *,
    parent_proposal_id: str | None = None,
    element_id: str | None = None,
    activity_role: str | None = None,
) -> dict[str, Any] | None:
    """Build a P proposal for one complete paragraph, retaining its parent."""
    text = _text(item)
    if not text:
        return None
    if item.get("role_override"):
        role = str(item["role_override"])
        confidence = float(item.get("confidence_override", 0.65))
        evidence = str(item.get("evidence_override", "activity_specific_layout_pattern"))
        resolved_activity = str(item.get("activity_role_override") or activity_role or "paragraph")
    else:
        role = "P"
        confidence = float(item.get("paragraph_confidence", 0.86))
        evidence = str(item.get("paragraph_evidence") or "complete_paragraph_text_block")
        resolved_activity = activity_role or "paragraph"

    proposal = {
        "element_id": element_id or f"p{page_number:04d}-proposal-{role.casefold()}-{index:03d}",
        "page_number": page_number,
        "tag_role": role,
        "suggested_role": role,
        "activity_role": resolved_activity,
        "text": text,
        "bbox": _bbox(item),
        "font_size": _font_size(item),
        "fonts": list(item.get("fonts") or []),
        "confidence": confidence,
        "evidence": [evidence, "logical_paragraph_boundary", "font_metrics", "page_layout"],
        "review_required": True,
        "line_count": int(item.get("line_count") or 1),
    }
    if parent_proposal_id:
        proposal["parent_proposal_id"] = parent_proposal_id
    if item.get("source_block_indices"):
        proposal["source_block_indices"] = list(item["source_block_indices"])
    if item.get("source_block_index") is not None:
        proposal["source_block_index"] = item.get("source_block_index")
    if item.get("source_line_index") is not None:
        proposal["source_line_index"] = item.get("source_line_index")
    if item.get("paragraph_lines"):
        proposal["paragraph_line_bounds"] = [_bbox(line) for line in item["paragraph_lines"] if _bbox(line)]
    return proposal


def build_paragraph_proposals(items: list[dict[str, Any]], page_number: int, index_start: int = 1) -> list[dict[str, Any]]:
    """Build one P per logical paragraph from extracted lines."""
    output: list[dict[str, Any]] = []
    for index, candidate in enumerate(group_paragraph_lines(items), start=index_start):
        proposal = build_paragraph_proposal(candidate, page_number, index)
        if proposal is not None:
            output.append(proposal)
    return output


def append_line_to_paragraphs(
    paragraphs: list[dict[str, Any]], line: dict[str, Any], page_number: int, *,
    parent_proposal_id: str, id_prefix: str,
    activity_role: str = "list_body_paragraph",
    evidence: tuple[str, ...] = ("list_item_body_text", "preserved_item_context"),
    confidence: float = 0.90,
) -> dict[str, Any] | None:
    """Append a list-body line to its current P or create another P in same LBody."""
    text, box = _text(line), _bbox(line)
    if not text or box is None:
        return None
    previous_line = paragraphs[-1].get("_paragraph_last_line") if paragraphs else None
    if paragraphs and should_join_paragraph_lines(previous_line or paragraphs[-1], line, context="list_body"):
        last = paragraphs[-1]
        last["text"] = _join_text(str(last.get("text") or ""), text).strip()
        last["bbox"] = _union_bbox([_bbox(last), box]) or box
        last["line_count"] = int(last.get("line_count") or 1) + 1
        last.setdefault("evidence", []).append("wrapped_or_continuing_list_body_line")
        last.setdefault("paragraph_line_bounds", []).append(box)
        if line.get("source_block_index") is not None:
            last.setdefault("source_block_indices", []).append(line.get("source_block_index"))
        previous_box = _bbox(previous_line or last)
        if previous_box is not None and _same_baseline(previous_box, box, max(_font_size(previous_line or last), _font_size(line))):
            last["_paragraph_last_line"] = _last_baseline_context([
                *(last.get("_paragraph_baseline_fragments") or [dict(previous_line or last)]),
                dict(line),
            ])
            last.setdefault("_paragraph_baseline_fragments", []).append(dict(line))
        else:
            last["_paragraph_last_line"] = dict(line)
            last["_paragraph_baseline_fragments"] = [dict(line)]
        return last

    paragraph_index = len(paragraphs) + 1
    candidate = {**line, "text": text, "bbox": box, "paragraph_confidence": confidence,
                 "paragraph_evidence": "list_item_body_text", "line_count": 1}
    proposal = build_paragraph_proposal(
        candidate, page_number, paragraph_index,
        parent_proposal_id=parent_proposal_id,
        element_id=f"{id_prefix}-p-{paragraph_index:02d}",
        activity_role=activity_role,
    )
    if proposal is None:
        return None
    proposal["evidence"] = list(evidence) + ["logical_paragraph_boundary"]
    proposal["paragraph_line_bounds"] = [box]
    proposal["_paragraph_last_line"] = dict(line)
    proposal["_paragraph_baseline_fragments"] = [dict(line)]
    paragraphs.append(proposal)
    return proposal

def _cross_page_content_bounds(
    proposals: list[dict[str, Any]],
) -> dict[int, tuple[float, float, float, float]]:
    """Return visible text-content bounds for each page, excluding page furniture.

    Physical page margins vary widely between publishers. Using the last text
    content on a page is more reliable than assuming that every continuing
    paragraph must end within a fixed number of points from the MediaBox edge.
    """
    content_roles = {"P", "H1", "H2", "H3", "H4", "H5", "H6", "LI", "Lbl", "LBody"}
    boxes_by_page: dict[int, list[list[float]]] = {}
    for row in proposals:
        if str(row.get("tag_role") or "") not in content_roles:
            continue
        activity = str(row.get("activity_role") or "").casefold()
        if row.get("artifact") or "footer" in activity or "pagination" in activity or "page_number" in activity:
            continue
        try:
            page_number = int(row.get("page_number") or 0)
        except (TypeError, ValueError):
            continue
        box = _bbox(row)
        if box is not None:
            boxes_by_page.setdefault(page_number, []).append(box)

    result: dict[int, tuple[float, float, float, float]] = {}
    for page_number, boxes in boxes_by_page.items():
        result[page_number] = (
            min(box[0] for box in boxes),
            min(box[1] for box in boxes),
            max(box[2] for box in boxes),
            max(box[3] for box in boxes),
        )
    return result


def _normalized_font_names(values: Any) -> set[str]:
    """Normalize PDF subset font names before comparing page fragments."""
    result: set[str] = set()
    if not isinstance(values, (list, tuple, set)):
        return result
    for value in values:
        name = str(value or "").strip()
        # PDF embedded subsets commonly use a six-letter prefix such as
        # ABCDEF+ArialMT. The prefix changes between pages, not the typeface.
        name = re.sub(r"^[A-Z]{6}\+", "", name)
        if name:
            result.add(name.casefold())
    return result


def stitch_cross_page_section_paragraphs(
    proposals: list[dict[str, Any]],
    page_dimensions: dict[int, tuple[float, float]],
) -> list[dict[str, Any]]:
    """Share one P across a high-confidence page break without changing parentage.

    Section paragraphs share the document Sect. A list-body or table-cell P is
    considered only when both page fragments reference the same parent proposal
    ID. Page-boundary checks use text-content bounds as well as physical margins,
    so large publisher margins do not force an otherwise continuous paragraph
    into separate P elements. Parent chains are marked shared so the writer can
    reuse the exact L/LI/LBody or Table/TR/TH/TD nodes across pages.
    """
    by_parent_page: dict[str, dict[int, list[dict[str, Any]]]] = {}
    proposals_by_id: dict[str, list[dict[str, Any]]] = {}
    content_bounds = _cross_page_content_bounds(proposals)
    for row in proposals:
        proposal_id = str(row.get("element_id") or "")
        if proposal_id:
            proposals_by_id.setdefault(proposal_id, []).append(row)
        if row.get("tag_role") != "P":
            continue
        try:
            page_number = int(row.get("page_number") or 0)
        except (TypeError, ValueError):
            continue
        parent_key = str(row.get("parent_proposal_id") or "__section__")
        by_parent_page.setdefault(parent_key, {}).setdefault(page_number, []).append(row)

    def mark_shared_parent_chain(parent_id: str) -> None:
        """Mark the same logical parent and its ancestor chain for writer reuse."""
        visited: set[str] = set()
        cursor = parent_id
        while cursor and cursor not in visited:
            visited.add(cursor)
            parent_rows = proposals_by_id.get(cursor, [])
            if not parent_rows:
                break
            parent_row = parent_rows[0]
            for parent_variant in parent_rows:
                parent_variant["shared_across_pages"] = True
            parent_role = str(parent_row.get("tag_role") or "")
            # Lbl and LBody are siblings beneath LI. Reuse both when an LI is
            # shared so the writer does not append a duplicate label on page 2.
            if parent_role == "LI":
                for sibling_rows in proposals_by_id.values():
                    if sibling_rows and str(sibling_rows[0].get("parent_proposal_id") or "") == cursor:
                        for sibling in sibling_rows:
                            sibling["shared_across_pages"] = True
            cursor = str(parent_row.get("parent_proposal_id") or "")

    for page_number, (_page_width, page_height) in sorted(page_dimensions.items()):
        next_page = page_number + 1
        next_dimensions = page_dimensions.get(next_page)
        if not next_dimensions:
            continue
        _next_width, next_height = next_dimensions
        for parent_key, page_rows in by_parent_page.items():
            current_page_rows = page_rows.get(page_number, [])
            next_page_rows = page_rows.get(next_page, [])
            if not current_page_rows or not next_page_rows:
                continue
            current_rows = sorted(
                [row for row in current_page_rows if (_bbox(row) or [0, 0, 0, 0])[1] < page_height * 0.95],
                key=lambda row: (_bbox(row) or [0, 0, 0, 0])[1],
            )
            next_rows = sorted(
                [row for row in next_page_rows if (_bbox(row) or [0, 0, 0, 0])[1] <= min(300.0, next_height * 0.38)],
                key=lambda row: (_bbox(row) or [0, 0, 0, 0])[1],
            )
            if not current_rows or not next_rows:
                continue
            previous, following = current_rows[-1], next_rows[0]
            previous_box, following_box = _bbox(previous), _bbox(following)
            if previous_box is None or following_box is None:
                continue

            previous_text, following_text = _text(previous), _text(following)
            if not previous_text or not following_text:
                continue

            font_size = max(_font_size(previous), _font_size(following))
            previous_fonts = _normalized_font_names(previous.get("fonts") or [])
            following_fonts = _normalized_font_names(following.get("fonts") or [])
            font_compatible = not previous_fonts or not following_fonts or bool(previous_fonts & following_fonts)
            # Layout engines can shift a paragraph's starting edge slightly
            # between pages because of crop boxes, font metrics, or indentation.
            x_tolerance = max(18.0, 1.4 * font_size)
            x_compatible = abs(previous_box[0] - following_box[0]) <= x_tolerance
            size_compatible = abs(_font_size(previous) - _font_size(following)) <= max(2.0, 0.18 * font_size)

            # A paragraph can finish well above the physical page edge when a
            # publisher reserves a large footer/margin. Accept either a nearby
            # physical edge or the last line of the page's actual text-content
            # area. This avoids the former hard 72 pt / 10% page-height cutoff.
            page_bounds = content_bounds.get(page_number)
            content_bottom = page_bounds[3] if page_bounds else page_height
            at_content_end = previous_box[3] >= content_bottom - max(28.0, 2.2 * font_size)
            near_physical_bottom = previous_box[3] >= page_height - max(120.0, page_height * 0.16)
            if not (at_content_end or near_physical_bottom):
                continue

            next_bounds = content_bounds.get(next_page)
            content_top = next_bounds[1] if next_bounds else 0.0
            at_content_start = following_box[1] <= content_top + max(120.0, next_height * 0.24)
            near_physical_top = following_box[1] <= min(300.0, next_height * 0.38)
            if not (at_content_start or near_physical_top):
                continue

            terminal = bool(_TERMINAL_PUNCTUATION.search(previous_text))
            ends_soft = previous_text.endswith((",", ";", ":", "—", "-", "–", "\u00ad"))
            # A lower-case start, an explicit connector (case-insensitive), or
            # unfinished/soft punctuation strongly signals continuation. For
            # uppercase continuation after a sentence, retain the original
            # full-line safeguard so a new paragraph is not merged merely
            # because both pages use flush-left formatting.
            page_width = page_dimensions[page_number][0]
            ends_at_right_edge = previous_box[2] >= page_width - max(55.0, 0.10 * page_width)
            text_continues = (
                following_text[:1].islower()
                or bool(_CONTINUATION_START.match(following_text))
                or ends_soft
                or not terminal
                or (terminal and ends_at_right_edge)
            )
            if not (font_compatible and x_compatible and size_compatible and text_continues):
                continue

            shared_id = str(previous.get("element_id") or "")
            if not shared_id:
                continue
            following["element_id"] = shared_id
            for row in (previous, following):
                row["shared_across_pages"] = True
                row["logical_paragraph_id"] = shared_id
                row.setdefault("evidence", []).append("high_confidence_cross_page_paragraph_continuation")
                row["review_required"] = True
            if parent_key != "__section__":
                mark_shared_parent_chain(parent_key)

    return proposals


# Backwards-compatible alias for modules or integrations that used the earlier
# section-only name. The implementation now also supports stable nested parents.
stitch_cross_page_paragraphs = stitch_cross_page_section_paragraphs
