"""Strict rule for the combined word-unscrambling + definition-matching activity.

This detector is deliberately separate from generic Match-the-Following. It only
consumes the confirmed Impact 2e answer-key pattern when the instruction, five
numbered jumbled words, five lettered definitions, five distinct printed anagram
answers, and a complete one-to-one native connector graph are all present.
"""
from __future__ import annotations

import re
from typing import Any

_INSTRUCTION = re.compile(
    r"^\s*(?:(?P<activity_number>\d{1,2}[.)]?)\s+)?"
    r"read\.\s*unscramble\s+the\s+words?\s+and\s+write\s+them\s+on\s+the\s+line\.?\s*"
    r"then\s+draw\s+a\s+line\s+to\s+match\s+each\s+word\s+to\s+its\s+definition\.?\s*$",
    re.IGNORECASE,
)
_NUMBERED = re.compile(r"^\s*(?P<label>\d{1,2}[.)])\s+(?P<body>\S.*)$")
_LETTERED = re.compile(r"^\s*(?P<label>[a-z][.)])\s+(?P<body>\S.*)$", re.IGNORECASE)
_WORD = re.compile(r"^[^\W\d_]+(?:['’][^\W\d_]+)?$", re.UNICODE)
_ACTIVITY_PREFIX = re.compile(r"^\s*(?P<label>\d{1,2}[.)]?)\s+(?P<instruction>.*)$", re.DOTALL)


def _box(value: Any) -> list[float] | None:
    if not isinstance(value, (list, tuple)) or len(value) < 4:
        return None
    try:
        x0, y0, x1, y1 = (float(v) for v in value[:4])
    except (TypeError, ValueError):
        return None
    return [x0, y0, x1, y1] if x1 > x0 and y1 >= y0 else None


def _union_boxes(boxes: list[list[float]]) -> list[float] | None:
    valid = [box for box in boxes if _box(box) is not None]
    if not valid:
        return None
    return [
        min(box[0] for box in valid), min(box[1] for box in valid),
        max(box[2] for box in valid), max(box[3] for box in valid),
    ]


def _rows(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for bi, block in enumerate(blocks):
        for li, source in enumerate(block.get("lines", [])):
            text = str(source.get("text") or "").strip()
            bbox = _box(source.get("bbox"))
            native_spans = list(source.get("native_spans") or [])
            if native_spans:
                ordered_spans = sorted(
                    (span for span in native_spans if str(span.get("text") or "").strip()),
                    key=lambda span: (_box(span.get("bbox")) or [0, 0, 0, 0])[0],
                )
                pieces: list[str] = []
                previous_box = None
                for span in ordered_spans:
                    span_text = str(span.get("text") or "").strip()
                    span_box = _box(span.get("bbox"))
                    if pieces and previous_box and span_box and span_box[0] - previous_box[2] > 1.5:
                        pieces.append(" ")
                    pieces.append(span_text)
                    previous_box = span_box or previous_box
                if pieces:
                    text = "".join(pieces).strip()
            if not text or bbox is None:
                continue
            rows.append({
                **source,
                "text": text,
                "bbox": bbox,
                "source_block_index": int(source.get("source_block_index", bi)),
                "source_line_index": int(source.get("source_line_index", li)),
                "native_spans": native_spans,
            })
    return sorted(rows, key=lambda r: (r["bbox"][1], r["bbox"][0]))


def _find_instruction(rows: list[dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """Find the exact instruction, allowing it to wrap within one native block."""
    matches: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    for start in range(len(rows)):
        first = rows[start]
        combined: list[dict[str, Any]] = []
        for end in range(start, min(len(rows), start + 4)):
            row = rows[end]
            if combined:
                previous = combined[-1]
                if row.get("source_block_index") != first.get("source_block_index"):
                    break
                if int(row.get("source_line_index", -1)) != int(previous.get("source_line_index", -1)) + 1:
                    break
                if row["bbox"][1] - previous["bbox"][3] > 8.0:
                    break
            combined.append(row)
            text = " ".join(str(item["text"]).strip() for item in combined)
            match = _INSTRUCTION.fullmatch(text)
            if match:
                bbox = _union_boxes([item["bbox"] for item in combined])
                heading = {
                    **first,
                    "text": text,
                    "bbox": bbox or first["bbox"],
                    "activity_number": match.group("activity_number"),
                    "instruction_text": re.sub(
                        r"^\s*\d{1,2}[.)]?\s+", "", text, count=1
                    ).strip(),
                }
                matches.append((heading, list(combined)))
                break
    return matches[0] if len(matches) == 1 else None


def _segments(page: Any) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    found = []
    if page is None or not hasattr(page, "get_drawings"):
        return found
    try:
        drawings = page.get_drawings()
    except Exception:
        return found
    for drawing in drawings:
        for item in drawing.get("items", []):
            if not item or item[0] != "l" or len(item) < 3:
                continue
            try:
                p1, p2 = item[1], item[2]
                a, b = (float(p1.x), float(p1.y)), (float(p2.x), float(p2.y))
            except Exception:
                continue
            dx, dy = abs(a[0] - b[0]), abs(a[1] - b[1])
            if dx >= 24.0 and (dy >= 3.0 or dy <= 2.5):
                found.append((a, b))
    return found


def _distance(point: tuple[float, float], box: list[float]) -> tuple[float, float]:
    x, y = point
    return (
        max(box[1] - y, 0.0, y - box[3]),
        max(box[0] - x, 0.0, x - box[2]),
    )


def _norm_word(value: str) -> str:
    return re.sub(r"[^a-z]", "", value.casefold())


def _anagram_match(jumbled: str, answer: str) -> bool:
    left, right = _norm_word(jumbled), _norm_word(answer)
    return bool(left and right and len(left) == len(right) and sorted(left) == sorted(right))


def _append_definition_continuation(
    current: dict[str, Any] | None, row: dict[str, Any], right_column_x: float | None,
) -> bool:
    """Attach a wrapped, unlabelled line to the immediately preceding definition."""
    if current is None or right_column_x is None:
        return False
    row_box = row["bbox"]
    current_box = current["bbox"]
    if abs(row_box[0] - right_column_x) > 9.0:
        return False
    if row_box[1] < current_box[1]:
        return False
    vertical_gap = row_box[1] - current_box[3]
    if vertical_gap < -2.0 or vertical_gap > 8.5:
        return False
    if _NUMBERED.fullmatch(row["text"]) or _LETTERED.fullmatch(row["text"]):
        return False
    if re.match(r"^\s*\d{1,2}[.)]?\s+(?:read|write|look|work|complete|circle|choose|answer|listen|fill)\b", row["text"], re.I):
        return False
    current["body"] = (str(current.get("body") or "").rstrip() + " " + row["text"].strip()).strip()
    current["text"] = (str(current.get("text") or "").rstrip() + " " + row["text"].strip()).strip()
    current["bbox"] = _union_boxes([current_box, row_box]) or current_box
    current.setdefault("rows", []).append(row)
    return True


def detect_unscramble_match(
    blocks: list[dict[str, Any]], page_number: int, page: Any = None,
) -> dict[str, Any]:
    rows = _rows(blocks)
    heading_match = _find_instruction(rows)
    if heading_match is None:
        return {"confirmed": False, "reason": "exact_instruction_not_unique", "proposals": [], "consumed_keys": set()}
    heading, heading_rows = heading_match
    heading_last = heading_rows[-1]

    region = []
    for row in rows:
        if (row.get("source_block_index"), row.get("source_line_index")) in {
            (item.get("source_block_index"), item.get("source_line_index")) for item in heading_rows
        }:
            continue
        if row["bbox"][1] < heading_last["bbox"][3] - 1.0:
            continue
        if row["bbox"][1] - heading_last["bbox"][3] > 300.0:
            break
        if re.match(r"^\s*\d{1,2}[.)]?\s+(?:read|write|look|work|complete|circle|choose|answer|listen|fill)\b", row["text"], re.I):
            break
        region.append(row)

    numbered: list[dict[str, Any]] = []
    lettered: list[dict[str, Any]] = []
    unmarked: list[dict[str, Any]] = []
    current_definition: dict[str, Any] | None = None
    right_column_x: float | None = None

    for row in region:
        nm = _NUMBERED.fullmatch(row["text"])
        lm = _LETTERED.fullmatch(row["text"])
        if nm:
            body_text = nm.group("body").strip().split()[0]
            body_span = next((
                (span_index, _box(native_span.get("bbox")))
                for span_index, native_span in enumerate(row.get("native_spans") or [])
                if body_text.casefold() in str(native_span.get("text") or "").casefold()
                and _box(native_span.get("bbox")) is not None
            ), (None, None))
            numbered.append({
                **row,
                "label": nm.group("label"),
                "body": body_text,
                "bbox": body_span[1] or row["bbox"],
                "word_span_index": body_span[0],
            })
        elif lm:
            current_definition = {
                **row,
                "label": lm.group("label"),
                "body": lm.group("body").strip(),
                "rows": [row],
            }
            lettered.append(current_definition)
            if right_column_x is None:
                right_column_x = float(row["bbox"][0])
        elif _append_definition_continuation(current_definition, row, right_column_x):
            pass

        # Native word occurrences are collected independently. The left-column
        # x-range filter below prevents definition words from becoming answers.
        if row.get("native_spans"):
            for span_index, native_span in enumerate(row["native_spans"]):
                span_text = str(native_span.get("text") or "").strip()
                span_box = _box(native_span.get("bbox"))
                if span_box is not None and _WORD.fullmatch(span_text):
                    unmarked.append({
                        **row,
                        "text": span_text,
                        "bbox": span_box,
                        "native_span_index": span_index,
                    })
        elif not nm and not lm and _WORD.fullmatch(row["text"]):
            unmarked.append(row)

    # Exact five-item layout confirmation; do not generalize from two columns
    # or connector lines alone.
    if len(numbered) != 5 or len(lettered) != 5:
        return {"confirmed": False, "reason": "expected_five_numbered_and_lettered_items", "proposals": [], "consumed_keys": set()}
    nums = [int(re.match(r"\d+", r["label"]).group()) for r in numbered]
    letters = [r["label"][0].casefold() for r in lettered]
    if nums != [1, 2, 3, 4, 5] or len(set(letters)) != 5:
        return {"confirmed": False, "reason": "item_markers_not_expected_sequence", "proposals": [], "consumed_keys": set()}
    if any(not _WORD.fullmatch(r["body"]) for r in numbered):
        return {"confirmed": False, "reason": "jumbled_word_not_single_word", "proposals": [], "consumed_keys": set()}

    # Each answer must be a distinct native text occurrence with exactly the
    # same letter multiset as its jumbled source word. No dictionary inference.
    answer_for_item: dict[int, dict[str, Any]] = {}
    used_answers: set[int] = set()
    left_boundary = min(r["bbox"][0] for r in lettered)
    for i, item in enumerate(numbered):
        candidates = [
            (abs((a["bbox"][1] + a["bbox"][3]) / 2 - (item["bbox"][1] + item["bbox"][3]) / 2),
             abs(a["bbox"][0] - item["bbox"][0]), j, a)
            for j, a in enumerate(unmarked)
            if j not in used_answers
            and not (
                a.get("source_block_index") == item.get("source_block_index")
                and a.get("source_line_index") == item.get("source_line_index")
                and a.get("native_span_index") == item.get("word_span_index")
            )
            and a["bbox"][0] > item["bbox"][0]
            and a["bbox"][0] < left_boundary
            and _anagram_match(item["body"], a["text"])
        ]
        if not candidates:
            return {"confirmed": False, "reason": "printed_unscrambled_answer_not_found", "proposals": [], "consumed_keys": set()}
        candidates.sort(key=lambda x: (x[0], x[1]))
        if len(candidates) > 1 and candidates[1][:2] == candidates[0][:2]:
            return {"confirmed": False, "reason": "answer_occurrence_ambiguous", "proposals": [], "consumed_keys": set()}
        _, _, answer_index, answer_row = candidates[0]
        answer_for_item[i] = answer_row
        used_answers.add(answer_index)

    # Confirm a complete one-to-one graph between each answer occurrence and
    # one right-column definition. Connector paths themselves remain visual.
    segments = _segments(page)
    if len(segments) < 5:
        return {"confirmed": False, "reason": "insufficient_native_connectors", "proposals": [], "consumed_keys": set()}
    pairing: dict[int, int] = {}
    used_right: set[int] = set()
    for p1, p2 in segments:
        lp, rp = sorted((p1, p2), key=lambda p: p[0])
        left_scores = sorted((_distance(lp, answer_for_item[i]["bbox"]), i) for i in range(5))
        right_scores = sorted((_distance(rp, row["bbox"]), j) for j, row in enumerate(lettered))
        if not left_scores or not right_scores:
            continue
        if left_scores[0][0][0] > 36 or left_scores[0][0][1] > 55:
            continue
        if right_scores[0][0][0] > 36 or right_scores[0][0][1] > 55:
            continue
        if len(left_scores) > 1 and left_scores[1][0][0] - left_scores[0][0][0] < 3 and abs(left_scores[1][0][1] - left_scores[0][0][1]) < 5:
            continue
        if len(right_scores) > 1 and right_scores[1][0][0] - right_scores[0][0][0] < 3 and abs(right_scores[1][0][1] - right_scores[0][0][1]) < 5:
            continue
        li, ri = left_scores[0][1], right_scores[0][1]
        if li in pairing or ri in used_right:
            return {"confirmed": False, "reason": "connector_graph_not_one_to_one", "proposals": [], "consumed_keys": set()}
        pairing[li] = ri
        used_right.add(ri)
    if len(pairing) != 5 or len(used_right) != 5:
        return {"confirmed": False, "reason": "connector_graph_incomplete", "proposals": [], "consumed_keys": set()}

    all_boxes = [heading["bbox"]] + [r["bbox"] for r in numbered + lettered] + [r["bbox"] for r in answer_for_item.values()]
    outer_bbox = _union_boxes(all_boxes) or heading["bbox"]
    prefix = f"p{page_number:04d}-unscramble-match"
    outer_l, outer_li, outer_lbl, outer_body = (
        f"{prefix}-{suffix}" for suffix in ("outer-l", "outer-li", "outer-lbl", "outer-body")
    )
    inner_l = f"{prefix}-inner-l"
    proposals: list[dict[str, Any]] = [
        {"element_id": outer_l, "page_number": page_number, "parent_proposal_id": None, "tag_role": "L", "suggested_role": "L", "activity_role": "unscramble_match_activity_list", "text": "", "bbox": outer_bbox, "confidence": .99, "evidence": ["exact_combined_instruction", "five_numbered_words", "five_lettered_definitions", "complete_connector_graph"], "review_required": False},
        {"element_id": outer_li, "page_number": page_number, "parent_proposal_id": outer_l, "tag_role": "LI", "suggested_role": "LI", "activity_role": "unscramble_match_activity_item", "text": "", "bbox": outer_bbox, "confidence": .99, "evidence": ["single_activity_item"], "review_required": False},
        {"element_id": outer_body, "page_number": page_number, "parent_proposal_id": outer_li, "tag_role": "LBody", "suggested_role": "LBody", "activity_role": "unscramble_match_activity_body", "text": "", "bbox": outer_bbox, "confidence": .99, "evidence": ["instruction_and_nested_word_list"], "review_required": False},
        {"element_id": f"{outer_body}-instruction-p", "page_number": page_number, "parent_proposal_id": outer_body, "tag_role": "P", "suggested_role": "P", "activity_role": "unscramble_match_instruction", "text": heading["instruction_text"], "bbox": heading["bbox"], "confidence": .99, "evidence": ["exact_instruction_text", "activity_marker_separated_from_instruction"], "review_required": False, "writer_list_label_split": bool(heading.get("activity_number")), "writer_allow_multiple_text_objects": True},
        {"element_id": inner_l, "page_number": page_number, "parent_proposal_id": outer_body, "tag_role": "L", "suggested_role": "L", "activity_role": "unscramble_match_word_list", "text": "", "bbox": outer_bbox, "confidence": .99, "evidence": ["five_sequential_numbered_jumbled_words"], "review_required": False},
    ]
    if heading.get("activity_number"):
        proposals.append({
            "element_id": outer_lbl,
            "page_number": page_number,
            "parent_proposal_id": outer_li,
            "tag_role": "Lbl",
            "suggested_role": "Lbl",
            "activity_role": "unscramble_match_activity_label",
            "text": str(heading["activity_number"]),
            "bbox": heading["bbox"],
            "confidence": .99,
            "evidence": ["visible_activity_number"],
            "review_required": False,
            "writer_list_label_split": True,
        })

    for i, item in enumerate(numbered):
        answer = answer_for_item[i]
        definition = lettered[pairing[i]]
        li_id = f"{inner_l}-li-{i+1:03d}"
        body_id = f"{li_id}-body"
        p_id = f"{body_id}-p"
        # The LI's identity/position follows the numbered left-hand item. The
        # right-hand definition is semantically associated by the connector,
        # but should not enlarge/reorder the left-hand list's geometry.
        item_box = _union_boxes([item["bbox"], answer["bbox"]]) or item["bbox"]
        proposals.extend([
            {"element_id": li_id, "page_number": page_number, "parent_proposal_id": inner_l, "tag_role": "LI", "suggested_role": "LI", "activity_role": "unscramble_match_word_item", "text": "", "bbox": item_box, "confidence": .99, "evidence": ["numbered_jumbled_word", "anagram_answer_occurrence", "connector_paired_definition"], "review_required": False},
            {"element_id": f"{li_id}-lbl", "page_number": page_number, "parent_proposal_id": li_id, "tag_role": "Lbl", "suggested_role": "Lbl", "activity_role": "unscramble_match_word_label", "text": item["label"], "bbox": item["bbox"], "confidence": .99, "evidence": ["visible_number_marker"], "review_required": False, "writer_list_label_split": True},
            {"element_id": body_id, "page_number": page_number, "parent_proposal_id": li_id, "tag_role": "LBody", "suggested_role": "LBody", "activity_role": "unscramble_match_word_body", "text": "", "bbox": item_box, "confidence": .99, "evidence": ["jumbled_word_and_two_inline_spans"], "review_required": False},
            {"element_id": p_id, "page_number": page_number, "parent_proposal_id": body_id, "tag_role": "P", "suggested_role": "P", "activity_role": "unscramble_match_word_paragraph", "text": item["body"], "bbox": item["bbox"], "confidence": .99, "evidence": ["original_jumbled_word_occurrence"], "review_required": False, "writer_allow_multiple_text_objects": True, "writer_list_label_split": True},
            {"element_id": f"{p_id}-answer-span", "page_number": page_number, "parent_proposal_id": p_id, "tag_role": "Span", "suggested_role": "Span", "activity_role": "unscramble_match_answer", "text": answer["text"], "bbox": answer["bbox"], "confidence": .99, "evidence": ["exact_anagram_letter_multiset", "native_answer_text_occurrence"], "review_required": False},
            {"element_id": f"{p_id}-definition-span", "page_number": page_number, "parent_proposal_id": p_id, "tag_role": "Span", "suggested_role": "Span", "activity_role": "unscramble_match_definition", "text": definition["text"], "bbox": definition["bbox"], "confidence": .99, "evidence": ["native_connector_endpoint_pairing", "definition_letter_and_text_preserved", "wrapped_definition_lines_joined" if len(definition.get("rows") or []) > 1 else "single_line_definition"], "review_required": False, "writer_allow_multiple_text_objects": True, "writer_text_object_limit": max(1, len(definition.get("rows") or [definition])), "writer_text_fragments": [{"text": row["text"], "bbox": row["bbox"]} for row in (definition.get("rows") or [definition])]},
        ])

    consumed_rows = list(heading_rows) + numbered
    for definition in lettered:
        consumed_rows.extend(definition.get("rows") or [definition])
    consumed_rows.extend(answer_for_item.values())
    consumed = {
        (int(row.get("source_block_index", -1)), int(row.get("source_line_index", -1)))
        for row in consumed_rows
    }
    return {
        "confirmed": True,
        "reason": "high_confidence_unscramble_and_definition_match",
        "proposals": proposals,
        "consumed_keys": consumed,
        "pairing": pairing,
        "word_count": 5,
        "definition_count": 5,
        "wrapped_definition_count": sum(1 for row in lettered if len(row.get("rows") or []) > 1),
        "wrapped_instruction_line_count": len(heading_rows),
    }
