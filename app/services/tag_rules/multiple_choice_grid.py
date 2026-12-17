"""Coordinate-first detection for horizontally arranged multiple-choice choices.

The detector identifies numbered question anchors and answer-choice groups; it
never creates PDF structure nodes. The list rule converts these relationships
into the existing L/LI/Lbl/LBody/P proposal tree, and the PDF writer remains
responsible for serialization.

Supported answer layouts include:

* one baseline with a, b, c, d in separate X columns;
* two baselines with two aligned X columns (for example a/c on row one and
  b/d on row two); and
* multiple option markers stored in one extracted source line, split using
  native word-occurrence coordinates.

Question anchors may be complete sentence questions. Reading order is based on
PDF geometry, not source content-stream order.
"""
from __future__ import annotations

import re
from typing import Any


_SELECTION_CUES = (
    re.compile(
        r"\b(?:circle|select|choose|mark)\b.{0,120}\b(?:correct\s+letters?|letters?|answers?|options?)\b",
        re.I,
    ),
    re.compile(r"\b(?:choose|select)\s+all\s+that\s+apply\b", re.I),
)
_EXERCISE_START = re.compile(
    r"^\s*\d+\s*(?:[.)]|\t|\s)\s*(?:read|look\s+at|work\s+with|complete|fill|write|listen|check|choose|select|circle|answer|match|underline)\b",
    re.I,
)
_NUMBERED_ITEM = re.compile(r"^\s*(?P<label>\d+[.)])\s+(?P<body>\S.*)$")
_OPTION_LINE = re.compile(r"^\s*(?P<label>[A-Da-d][.)])\s+(?P<body>\S.*)$")
_INLINE_OPTION_MARKER = re.compile(r"(?<!\S)(?P<label>[A-Da-d][.)])(?=\s+)")
_OPTION_TOKEN = re.compile(r"^[A-Da-d][.)]$")

# Tolerances are PDF points.
_BASELINE_TOLERANCE_PT = 3.5
_MIN_HORIZONTAL_SPREAD_PT = 60.0
_MIN_COLUMN_GAP_PT = 22.0
_MAX_PROMPT_DISTANCE_PT = 300.0
_MAX_OPTION_BLOCK_GAP_PT = 150.0
_MAX_TWO_ROW_GAP_PT = 72.0
_COLUMN_ALIGNMENT_TOLERANCE_PT = 28.0


def _bbox(line: dict[str, Any]) -> list[float] | None:
    raw = line.get("bbox")
    if not isinstance(raw, (list, tuple)) or len(raw) < 4:
        return None
    try:
        box = [float(value) for value in raw[:4]]
    except (TypeError, ValueError):
        return None
    if box[2] <= box[0] or box[3] <= box[1]:
        return None
    return box


def _union_bbox(boxes: list[list[float]]) -> list[float] | None:
    valid = [box for box in boxes if isinstance(box, (list, tuple)) and len(box) >= 4]
    if not valid:
        return None
    return [
        min(float(box[0]) for box in valid),
        min(float(box[1]) for box in valid),
        max(float(box[2]) for box in valid),
        max(float(box[3]) for box in valid),
    ]


def _records(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for block_index, block in enumerate(blocks):
        for line_index, raw_line in enumerate(block.get("lines", [])):
            text = str(raw_line.get("text") or "").strip()
            box = _bbox(raw_line)
            if not text or box is None:
                continue
            line = dict(raw_line)
            line.setdefault("source_block_index", block_index)
            line.setdefault("source_line_index", line_index)
            records.append({
                "line": line,
                "block_index": block_index,
                "line_index": int(line.get("source_line_index", line_index)),
                "bbox": box,
                "text": text,
                "font_size": float(line.get("font_size") or 10.0),
            })
    records.sort(key=lambda row: (
        round(row["bbox"][1], 2), round(row["bbox"][0], 2),
        row["block_index"], row["line_index"],
    ))
    return records


def _is_selection_prompt(text: str) -> bool:
    return any(pattern.search(text) for pattern in _SELECTION_CUES)


def _question_anchor(record: dict[str, Any]) -> dict[str, Any] | None:
    """Accept a numbered topic or a complete question sentence as an anchor."""
    match = _NUMBERED_ITEM.match(record["text"])
    if not match:
        return None
    body = match.group("body").strip()
    if not body:
        return None
    # Do not mistake an embedded instruction for one of the learner's questions.
    if re.match(r"^(?:read|write|complete|circle|select|choose|answer|match|listen|check)\b", body, re.I):
        return None
    return {
        "label": match.group("label"),
        "body": body,
        "line": record["line"],
        "block_index": record["block_index"],
        "line_index": record["line_index"],
        "bbox": list(record["bbox"]),
        "font_size": record["font_size"],
    }


def _positioned_inline_options(record: dict[str, Any], matches: list[re.Match[str]]) -> list[dict[str, Any]]:
    """Split multiple choices in one text line using native word coordinates.

    A line bbox is not sufficient here: it can span both choices and would make
    each option appear to own all the text. Require word-level marker and body
    geometry so the resulting Lbl and LBody/P proposals remain independently
    mappable by the existing writer.
    """
    line = record["line"]
    raw_occurrences = line.get("position_occurrences")
    if not isinstance(raw_occurrences, list) or not raw_occurrences:
        return []

    occurrences: list[dict[str, Any]] = []
    for occurrence in raw_occurrences:
        text = str(occurrence.get("text") or "").strip()
        box = occurrence.get("bbox")
        if not text or not isinstance(box, (list, tuple)) or len(box) < 4:
            continue
        occurrences.append({**occurrence, "bbox": [float(value) for value in box[:4]]})
    occurrences.sort(key=lambda row: (round(row["bbox"][1], 2), row["bbox"][0]))
    marker_occurrences = [
        row for row in occurrences
        if _OPTION_TOKEN.fullmatch(str(row.get("text") or "").strip())
    ]
    if len(marker_occurrences) < len(matches):
        return []

    # Map each visible marker from the extracted text to a unique coordinate
    # occurrence. The same-line case is intentionally coordinate-first.
    marker_rows: list[dict[str, Any]] = []
    used: set[int] = set()
    for match in matches:
        label = match.group("label")
        marker_index = next((
            index for index, occurrence in enumerate(marker_occurrences)
            if index not in used and str(occurrence.get("text") or "").casefold() == label.casefold()
        ), None)
        if marker_index is None:
            return []
        used.add(marker_index)
        marker_rows.append({"match": match, "occurrence_index": marker_index, "occurrence": marker_occurrences[marker_index]})

    # A single extracted line normally represents one visual baseline. Sort
    # marker rows by X; this also makes the split deterministic when source
    # extraction order differs from visual order.
    marker_rows.sort(key=lambda row: (row["occurrence"]["bbox"][1], row["occurrence"]["bbox"][0]))
    output: list[dict[str, Any]] = []
    for marker_position, marker_row in enumerate(marker_rows):
        marker = marker_row["occurrence"]
        marker_box = marker["bbox"]
        next_marker = marker_rows[marker_position + 1]["occurrence"] if marker_position + 1 < len(marker_rows) else None
        right_limit = float(next_marker["bbox"][0]) - 0.5 if next_marker else float("inf")
        marker_y = (marker_box[1] + marker_box[3]) / 2.0
        body_occurrences = [
            occurrence for occurrence in occurrences
            if occurrence is not marker
            and occurrence["bbox"][0] >= marker_box[2] - 1.0
            and occurrence["bbox"][0] < right_limit
            and abs(((occurrence["bbox"][1] + occurrence["bbox"][3]) / 2.0) - marker_y) <= _BASELINE_TOLERANCE_PT + 2.0
        ]
        body_occurrences.sort(key=lambda row: row["bbox"][0])
        if not body_occurrences:
            continue

        source_match = marker_row["match"]
        next_text_marker = next((
            row for row in matches
            if row.start() > source_match.start()
        ), None)
        body_start = source_match.end()
        body_end = next_text_marker.start() if next_text_marker else len(record["text"])
        body = record["text"][body_start:body_end].strip()
        if not body:
            continue

        option_box = _union_bbox([marker_box] + [row["bbox"] for row in body_occurrences])
        body_box = _union_bbox([row["bbox"] for row in body_occurrences])
        if option_box is None or body_box is None:
            continue
        # The cloned line carries only this option's native occurrences. This
        # prevents _position_split_bboxes from sweeping the next option into
        # this option's body when two markers share a source line.
        option_line = {
            **line,
            "text": f"{source_match.group('label')} {body}",
            "bbox": option_box,
            "position_occurrences": [marker, *body_occurrences],
            "position_occurrence_ids": [
                str(row.get("occurrence_id")) for row in [marker, *body_occurrences]
                if row.get("occurrence_id")
            ],
        }
        output.append({
            "label": source_match.group("label"),
            "body": body,
            "line": option_line,
            "block_index": record["block_index"],
            "line_index": record["line_index"],
            "bbox": option_box,
            "body_bbox": body_box,
            "font_size": record["font_size"],
        })
    return output


def _option_candidates(record: dict[str, Any]) -> list[dict[str, Any]]:
    """Return one or more option records represented by a source text line."""
    text = record["text"]
    matches = list(_INLINE_OPTION_MARKER.finditer(text))
    if len(matches) >= 2:
        return _positioned_inline_options(record, matches)

    match = _OPTION_LINE.match(text)
    if not match:
        return []
    body = match.group("body").strip()
    if not body:
        return []

    line = record["line"]
    label = match.group("label")
    candidate_line = dict(line)
    # When geometry is present, keep only the words belonging to this option.
    # This is also helpful for repeated text and precise list-marker splitting.
    occurrences = line.get("position_occurrences")
    body_occurrences: list[dict[str, Any]] = []
    marker_occurrence: dict[str, Any] | None = None
    if isinstance(occurrences, list) and occurrences:
        marker_index = next((
            index for index, row in enumerate(occurrences)
            if str(row.get("text") or "").strip().casefold() == label.casefold()
        ), None)
        if marker_index is not None:
            marker_occurrence = occurrences[marker_index]
            marker_box = marker_occurrence.get("bbox")
            if isinstance(marker_box, (list, tuple)) and len(marker_box) >= 4:
                marker_right = float(marker_box[2])
                body_occurrences = [
                    row for row in occurrences[marker_index + 1:]
                    if isinstance(row.get("bbox"), (list, tuple)) and len(row["bbox"]) >= 4
                    and float(row["bbox"][0]) >= marker_right - 1.0
                ]
                body_box = _union_bbox([[float(value) for value in row["bbox"][:4]] for row in body_occurrences])
                option_box = _union_bbox([[float(value) for value in marker_box[:4]]] + [
                    [float(value) for value in row["bbox"][:4]] for row in body_occurrences
                ])
                if body_box is not None and option_box is not None:
                    candidate_line["bbox"] = option_box
                    candidate_line["position_occurrences"] = [marker_occurrence, *body_occurrences]
                    candidate_line["position_occurrence_ids"] = [
                        str(row.get("occurrence_id")) for row in [marker_occurrence, *body_occurrences]
                        if row.get("occurrence_id")
                    ]
                    candidate_line["text"] = f"{label} {body}"
                    return [{
                        "label": label, "body": body, "line": candidate_line,
                        "block_index": record["block_index"], "line_index": record["line_index"],
                        "bbox": option_box, "body_bbox": body_box, "font_size": record["font_size"],
                    }]

    return [{
        "label": label,
        "body": body,
        "line": candidate_line,
        "block_index": record["block_index"],
        "line_index": record["line_index"],
        "bbox": list(record["bbox"]),
        "font_size": record["font_size"],
    }]


def _cluster_option_rows(candidates: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    candidates = sorted(candidates, key=lambda row: (row["bbox"][1], row["bbox"][0]))
    rows: list[list[dict[str, Any]]] = []
    for candidate in candidates:
        top = candidate["bbox"][1]
        target = next((
            row for row in rows
            if abs(top - sum(item["bbox"][1] for item in row) / len(row)) <= _BASELINE_TOLERANCE_PT
        ), None)
        if target is None:
            rows.append([candidate])
        else:
            target.append(candidate)
    for row in rows:
        row.sort(key=lambda item: (item["bbox"][0], item["bbox"][1]))
    return rows


def _row_has_spatial_columns(row: list[dict[str, Any]]) -> bool:
    if len(row) < 2:
        return False
    xs = [float(item["bbox"][0]) for item in row]
    gaps = [xs[index + 1] - xs[index] for index in range(len(xs) - 1)]
    return bool(gaps and min(gaps) >= _MIN_COLUMN_GAP_PT and max(xs) - min(xs) >= _MIN_HORIZONTAL_SPREAD_PT)


def _valid_option_layout(candidates: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str] | None:
    """Validate either a one-baseline row or a two-baseline/two-column grid."""
    if len(candidates) not in {3, 4}:
        return None
    labels = [str(item["label"])[0].casefold() for item in candidates]
    if len(set(labels)) != len(labels) or labels[0] != "a":
        return None
    if set(labels) != set("abcd"[:len(labels)]):
        return None

    rows = _cluster_option_rows(candidates)
    if len(rows) == 1:
        row = rows[0]
        visual_labels = [str(item["label"])[0].casefold() for item in row]
        if visual_labels != list("abcd"[:len(row)]) or not _row_has_spatial_columns(row):
            return None
        return sorted(row, key=lambda item: str(item["label"])[0].casefold()), "one_baseline_four_columns"

    if len(candidates) != 4 or len(rows) != 2 or any(len(row) != 2 for row in rows):
        return None
    first, second = rows
    y_gap = abs(sum(row["bbox"][1] for row in second) / 2.0 - sum(row["bbox"][1] for row in first) / 2.0)
    if y_gap <= _BASELINE_TOLERANCE_PT or y_gap > _MAX_TWO_ROW_GAP_PT:
        return None
    if not _row_has_spatial_columns(first) or not _row_has_spatial_columns(second):
        return None
    if any(abs(float(left["bbox"][0]) - float(right["bbox"][0])) > _COLUMN_ALIGNMENT_TOLERANCE_PT
           for left, right in zip(first, second)):
        return None
    first_labels = {str(item["label"])[0].casefold() for item in first}
    second_labels = {str(item["label"])[0].casefold() for item in second}
    row_label_sets = {frozenset(first_labels), frozenset(second_labels)}
    if row_label_sets not in {
        frozenset({frozenset({"a", "c"}), frozenset({"b", "d"})}),
        frozenset({frozenset({"a", "b"}), frozenset({"c", "d"})}),
    }:
        return None
    return sorted(candidates, key=lambda item: str(item["label"])[0].casefold()), "two_baselines_two_columns"


def _options_for_question(
    question: dict[str, Any],
    next_question: dict[str, Any] | None,
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str] | None:
    qbox = question["bbox"]
    lower = qbox[3] - _BASELINE_TOLERANCE_PT
    upper = next_question["bbox"][1] - 1.0 if next_question else qbox[3] + _MAX_OPTION_BLOCK_GAP_PT
    upper = min(upper, qbox[3] + _MAX_OPTION_BLOCK_GAP_PT)
    if upper <= lower:
        return None

    candidates: list[dict[str, Any]] = []
    for record in records:
        top = record["bbox"][1]
        if top < lower or top >= upper or top - qbox[3] > _MAX_OPTION_BLOCK_GAP_PT:
            continue
        candidates.extend(_option_candidates(record))

    # A valid set is tied to exactly one question region. Extra option markers
    # make the region ambiguous rather than silently dropping or reassigning an
    # answer choice.
    if len(candidates) not in {3, 4}:
        return None
    return _valid_option_layout(candidates)


def _column_alignment_is_consistent(groups: list[dict[str, Any]]) -> bool:
    """Check that repeated question groups use a stable X-column layout."""
    if len(groups) < 2:
        return True
    reference_group = groups[0]
    reference = [float(item["bbox"][0]) for item in reference_group["options"]]
    comparable = 0
    for group in groups[1:]:
        # A worksheet may mix one-row and two-row answer layouts. Compare only
        # groups using the same visual layout; different layouts are validated
        # independently and must not invalidate one another.
        if group["layout"] != reference_group["layout"]:
            continue
        xs = [float(item["bbox"][0]) for item in group["options"]]
        if len(xs) != len(reference):
            continue
        comparable += 1
        if any(abs(left - right) > _COLUMN_ALIGNMENT_TOLERANCE_PT for left, right in zip(reference, xs)):
            return False
    return True


def detect_horizontal_multiple_choice_grids(
    blocks: list[dict[str, Any]], page_number: int,
) -> dict[tuple[int, int], dict[str, Any]]:
    """Detect per-question option grids under an explicit selection instruction.

    The question boundary is the next numbered anchor belonging to the same
    selection prompt. Complete sentence questions are accepted; options may be
    lowercase or uppercase and may occupy one or two baselines. Each output
    option retains its own source line, bbox, and word-occurrence subset.
    """
    records = _records(blocks)
    if not records:
        return {}

    anchors: list[dict[str, Any]] = []
    active_prompt: dict[str, Any] | None = None
    for record in records:
        text = record["text"]
        if _is_selection_prompt(text):
            active_prompt = record
            continue
        if _EXERCISE_START.match(text):
            active_prompt = None
            continue
        if active_prompt is None:
            continue
        qbox, pbox = record["bbox"], active_prompt["bbox"]
        if qbox[1] < pbox[3] - _BASELINE_TOLERANCE_PT:
            continue
        if qbox[1] - pbox[3] > _MAX_PROMPT_DISTANCE_PT:
            active_prompt = None
            continue
        question = _question_anchor(record)
        if question is None:
            continue
        question["prompt_key"] = (active_prompt["block_index"], active_prompt["line_index"])
        anchors.append(question)

    if not anchors:
        return {}

    anchors.sort(key=lambda row: (row["bbox"][1], row["bbox"][0]))
    groups: list[dict[str, Any]] = []
    for index, question in enumerate(anchors):
        prompt_key = question["prompt_key"]
        next_question = next((
            candidate for candidate in anchors[index + 1:]
            if candidate["prompt_key"] == prompt_key
        ), None)
        match = _options_for_question(question, next_question, records)
        if match is None:
            continue
        options, layout_name = match
        groups.append({"question": question, "options": options, "prompt_key": prompt_key, "layout": layout_name})

    if not groups or not _column_alignment_is_consistent(groups):
        return {}

    output: dict[tuple[int, int], dict[str, Any]] = {}
    for group in groups:
        question = group["question"]
        question_key = (question["block_index"], question["line_index"])
        option_keys = {
            (option["block_index"], option["line_index"])
            for option in group["options"]
        }
        output[question_key] = {
            "question_label": question["label"],
            "question_body": question["body"],
            "question_line": question["line"],
            "question_block_index": question["block_index"],
            "question_line_index": question["line_index"],
            "options": group["options"],
            "consumed_keys": option_keys,
            "evidence": [
                "selection_activity_instruction",
                "numbered_question_anchor",
                "complete_sentence_question_allowed",
                group["layout"],
                "lowercase_and_uppercase_option_markers",
                "option_text_split_by_word_coordinates_when_inline",
                "left_to_right_column_alignment",
                "next_question_vertical_boundary",
            ],
            "page_number": page_number,
        }
    return output
