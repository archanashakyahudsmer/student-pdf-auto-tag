"""Conservative Match-the-Following worksheet exception.

The detector is intentionally gated by an explicit exercise heading, two
well-separated columns, sequential left-side item markers, and sequential
right-side answer markers. A line/arrow by itself is never a trigger.

Only fully mapped candidates are converted. Ambiguous layouts are left for the
existing list/paragraph rules without changing their input.
"""
from __future__ import annotations

import re
from typing import Any

_MATCH_HEADING = re.compile(
    r"^\s*(?:(?:\d{1,2})[.)]?\s*)?(?:read[.!:]?\s*)?match\b.*$",
    re.IGNORECASE,
)
_CONNECT_HEADING = re.compile(
    r"^\s*(?:(?:\d{1,2})[.)]?\s*)?(?:read[.!:]?\s*)?"
    r"(?:draw\s+(?:a\s+)?lines?\s+(?:to\s+connect|to\s+match)|"
    r"connect\s+(?:each|the)\b.*\bto\b|"
    r"draw\s+(?:a\s+)?line\s+between|"
    r"draw\s+(?:a\s+)?line\s+from\b.*\bto\b)\b.*$",
    re.IGNORECASE,
)
_LEFT = re.compile(r"^\s*(?P<label>\d{1,2}[.)])(?:\s+(?P<body>.*?))?\s*$")
_RIGHT = re.compile(r"^\s*(?P<label>[a-z][.)])\s+(?P<body>\S.*)$", re.IGNORECASE)
_NEXT_EXERCISE = re.compile(r"^\s*\d{1,2}[.)]?\s+(?:read|write|look|work|complete|circle|choose|answer|listen|fill|match|draw|label|number)\b", re.I)


def _box(value: Any) -> list[float] | None:
    if not isinstance(value, (list, tuple)) or len(value) < 4:
        return None
    try:
        x0, y0, x1, y1 = (float(v) for v in value[:4])
    except (TypeError, ValueError):
        return None
    if x1 <= x0 or y1 < y0:
        return None
    return [x0, y0, x1, y1]


def _union(a: list[float], b: list[float]) -> list[float]:
    return [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]


def _line_rows(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for bi, block in enumerate(blocks):
        for li, source in enumerate(block.get("lines", [])):
            text = str(source.get("text") or "").strip()
            bbox = _box(source.get("bbox"))
            if not text or bbox is None:
                continue
            rows.append({**source, "text": text, "bbox": bbox,
                         "source_block_index": int(source.get("source_block_index", bi)),
                         "source_line_index": int(source.get("source_line_index", li))})
    return sorted(rows, key=lambda row: (row["bbox"][1], row["bbox"][0]))


def _segments(page: Any) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Return terminal pairs for native straight/polyline connector paths.

    PDF paths may be stored as one drawing with several line items, or as
    adjacent drawing operations. Join only line segments whose endpoints
    physically touch. A simple path must have exactly two terminal endpoints
    and no branch; intersections in the middle of crossing lines do not join.
    """
    if page is None or not hasattr(page, "get_drawings"):
        return []
    try:
        drawings = page.get_drawings()
    except Exception:
        return []

    edges: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for drawing in drawings:
        for item in drawing.get("items", []):
            if not item or item[0] != "l" or len(item) < 3:
                continue
            try:
                p1, p2 = item[1], item[2]
                a = (float(p1.x), float(p1.y))
                b = (float(p2.x), float(p2.y))
            except Exception:
                continue
            dx, dy = abs(b[0] - a[0]), abs(b[1] - a[1])
            length = (dx * dx + dy * dy) ** 0.5
            # Vertical strokes are usually table/border lines. Other slopes,
            # including near-horizontal connectors, are retained and later
            # verified against the two candidate text columns.
            if length >= 18.0 and dx >= 12.0:
                edges.append((a, b))

    if not edges:
        return []

    tolerance = 1.6
    parent = list(range(len(edges)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(a_index: int, b_index: int) -> None:
        ra, rb = find(a_index), find(b_index)
        if ra != rb:
            parent[rb] = ra

    for i, (a1, b1) in enumerate(edges):
        for j in range(i + 1, len(edges)):
            a2, b2 = edges[j]
            closest = min(
                ((a1[0]-a2[0])**2 + (a1[1]-a2[1])**2)**0.5,
                ((a1[0]-b2[0])**2 + (a1[1]-b2[1])**2)**0.5,
                ((b1[0]-a2[0])**2 + (b1[1]-a2[1])**2)**0.5,
                ((b1[0]-b2[0])**2 + (b1[1]-b2[1])**2)**0.5,
            )
            if closest <= tolerance:
                union(i, j)

    components: dict[int, list[int]] = {}
    for i in range(len(edges)):
        components.setdefault(find(i), []).append(i)

    paths: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for component in components.values():
        nodes: list[dict[str, Any]] = []
        for edge_index in component:
            for point in edges[edge_index]:
                node_index = next(
                    (idx for idx, node in enumerate(nodes)
                     if ((node["point"][0]-point[0])**2 + (node["point"][1]-point[1])**2)**0.5 <= tolerance),
                    None,
                )
                if node_index is None:
                    nodes.append({"point": point, "degree": 1})
                else:
                    nodes[node_index]["degree"] += 1

        terminal_nodes = [node for node in nodes if node["degree"] == 1]
        if len(terminal_nodes) == 2 and all(node["degree"] <= 2 for node in nodes):
            terminals = (terminal_nodes[0]["point"], terminal_nodes[1]["point"])
            dx = abs(terminals[1][0] - terminals[0][0])
            dy = abs(terminals[1][1] - terminals[0][1])
            if (dx * dx + dy * dy) ** 0.5 >= 40.0:
                paths.append(terminals)

    return paths


def _endpoint_score(point: tuple[float, float], box: list[float]) -> tuple[float, float]:
    """Rank endpoint ownership by baseline distance before text-length distance.

    Connector endpoints commonly stop in the whitespace after a short or long
    left-side phrase, so horizontal distance must not outweigh row alignment.
    """
    x, y = point
    dx = max(box[0] - x, 0.0, x - box[2])
    dy = max(box[1] - y, 0.0, y - box[3])
    return dy, dx


def _pair_rows(left: list[dict[str, Any]], right: list[dict[str, Any]], page: Any) -> dict[int, int] | None:
    """Map left row indices to right row indices using native connector paths."""
    all_paths = _segments(page)
    if all_paths:
        left_y_min = min(row["bbox"][1] for row in left) - 18.0
        left_y_max = max(row["bbox"][3] for row in left) + 18.0
        right_y_min = min(row["bbox"][1] for row in right) - 18.0
        right_y_max = max(row["bbox"][3] for row in right) + 18.0

        mapping: dict[int, int] = {}
        used_right: set[int] = set()
        accepted_paths = 0
        for p1, p2 in all_paths:
            # Sort terminals by x so left/right ownership is stable even when
            # the vector path itself was authored in reverse direction.
            lp, rp = sorted((p1, p2), key=lambda point: point[0])
            # Ignore connector-like strokes outside this exact matching
            # exercise (e.g. answer underlines in a later activity).
            if not (left_y_min <= lp[1] <= left_y_max and right_y_min <= rp[1] <= right_y_max):
                continue
            left_candidates = sorted((_endpoint_score(lp, row["bbox"]), i) for i, row in enumerate(left))
            right_candidates = sorted((_endpoint_score(rp, row["bbox"]), i) for i, row in enumerate(right))
            if not left_candidates or not right_candidates:
                continue
            if left_candidates[0][0][0] > 70.0 or left_candidates[0][0][1] > 85.0:
                continue
            if right_candidates[0][0][0] > 28.0 or right_candidates[0][0][1] > 28.0:
                continue
            if len(left_candidates) > 1 and left_candidates[1][0][0] - left_candidates[0][0][0] < 5.0 and abs(left_candidates[1][0][1] - left_candidates[0][0][1]) < 8.0:
                continue
            if len(right_candidates) > 1 and right_candidates[1][0][0] - right_candidates[0][0][0] < 5.0 and abs(right_candidates[1][0][1] - right_candidates[0][0][1]) < 8.0:
                continue
            li, ri = left_candidates[0][1], right_candidates[0][1]
            if li in mapping or ri in used_right:
                return None
            mapping[li] = ri
            used_right.add(ri)
            accepted_paths += 1

        if accepted_paths and len(mapping) == len(left) == len(right):
            return mapping
        # A partial connector graph is ambiguous; do not infer missing pairs.
        return None

    # Same-baseline placement is not proof of a semantic match: worksheet
    # columns are often printed in row order while correct answers are shuffled.
    return None


def detect_match_following(
    blocks: list[dict[str, Any]], page_number: int, page: Any = None,
) -> dict[str, Any]:
    """Return confirmed Match-the-Following proposals and source line keys.

    Classification requires an explicit heading, at least two sequential
    numbered rows on the left, at least two sequential lettered answers on the
    right, a clear two-column gap, and an unambiguous one-to-one pairing.
    """
    rows = _line_rows(blocks)
    headings = [
        i for i, row in enumerate(rows)
        if _MATCH_HEADING.fullmatch(row["text"]) or _CONNECT_HEADING.fullmatch(row["text"])
    ]
    if len(headings) != 1:
        return {"confirmed": False, "reason": "explicit_heading_not_unique", "proposals": [], "consumed_keys": set()}

    hidx = headings[0]
    heading = rows[hidx]
    region_rows: list[dict[str, Any]] = []
    for row in rows[hidx + 1:]:
        if row["bbox"][1] - heading["bbox"][3] > 360.0:
            break
        if _NEXT_EXERCISE.match(row["text"]):
            break
        region_rows.append(row)

    left: list[dict[str, Any]] = []
    right: list[dict[str, Any]] = []
    for row in region_rows:
        lm = _LEFT.fullmatch(row["text"])
        rm = _RIGHT.fullmatch(row["text"])
        if lm:
            left.append({**row, "label": lm.group("label"), "body": (lm.group("body") or "").strip()})
        elif rm:
            right.append({**row, "label": rm.group("label"), "body": rm.group("body").strip()})

    if len(left) < 2 or len(right) < 2:
        return {"confirmed": False, "reason": "insufficient_marked_rows", "proposals": [], "consumed_keys": set()}

    # Image-only left entries have no textual body to own. Until the detector
    # can associate native Figure proposals with these numbered rows, do not
    # confirm them as text-based matching items or consume their markers.
    if any(not row["body"] for row in left):
        return {"confirmed": False, "reason": "image_or_empty_left_item_requires_figure_association", "proposals": [], "consumed_keys": set()}
    left_numbers = [int(re.match(r"\d+", row["label"]).group()) for row in left]
    right_letters = [row["label"].rstrip(".)").casefold() for row in right]
    if left_numbers != list(range(left_numbers[0], left_numbers[0] + len(left))):
        return {"confirmed": False, "reason": "left_sequence_not_consecutive", "proposals": [], "consumed_keys": set()}
    if right_letters != [chr(ord(right_letters[0]) + i) for i in range(len(right_letters))]:
        return {"confirmed": False, "reason": "right_sequence_not_consecutive", "proposals": [], "consumed_keys": set()}

    left_center = sum((r["bbox"][0] + r["bbox"][2]) / 2 for r in left) / len(left)
    right_center = sum((r["bbox"][0] + r["bbox"][2]) / 2 for r in right) / len(right)
    if right_center - left_center < 90.0:
        return {"confirmed": False, "reason": "columns_not_distinct", "proposals": [], "consumed_keys": set()}
    if max(r["bbox"][2] for r in left) >= min(r["bbox"][0] for r in right) - 10.0:
        return {"confirmed": False, "reason": "columns_overlap", "proposals": [], "consumed_keys": set()}

    pairing = _pair_rows(left, right, page)
    if pairing is None or len(pairing) != len(left) or len(left) != len(right):
        return {"confirmed": False, "reason": "pairing_ambiguous", "proposals": [], "consumed_keys": set()}

    list_id = f"p{page_number:04d}-match-list-001"
    all_row_boxes = [row["bbox"] for row in left + right]
    list_bbox = [min(box[0] for box in all_row_boxes), min(box[1] for box in all_row_boxes),
                 max(box[2] for box in all_row_boxes), max(box[3] for box in all_row_boxes)]
    proposals: list[dict[str, Any]] = [{
        "element_id": list_id, "page_number": page_number, "parent_proposal_id": None,
        "tag_role": "L", "suggested_role": "L", "activity_role": "match_following_list",
        "text": "", "bbox": list_bbox,
        "confidence": 0.97,
        "evidence": ["explicit_match_heading", "two_distinct_columns", "sequential_left_numbering",
                     "sequential_right_lettering", "one_to_one_pairing"],
        "review_required": False,
    }]
    for index, lrow in enumerate(left, start=1):
        rrow = right[pairing[index - 1]]
        li_id = f"{list_id}-li-{index:03d}"
        body_id = f"{li_id}-body"
        left_box = lrow["bbox"]
        right_box = rrow["bbox"]
        item_box = _union(left_box, right_box)
        proposals.extend([
            {"element_id": li_id, "page_number": page_number, "parent_proposal_id": list_id,
             "tag_role": "LI", "suggested_role": "LI", "activity_role": "match_following_item",
             "text": "", "bbox": item_box, "confidence": 0.96,
             "evidence": ["numbered_left_item", "paired_right_answer"], "review_required": False},
            {"element_id": f"{li_id}-lbl", "page_number": page_number, "parent_proposal_id": li_id,
             "tag_role": "Lbl", "suggested_role": "Lbl", "activity_role": "match_following_label",
             "text": lrow["label"], "bbox": left_box, "confidence": 0.98,
             "evidence": ["visible_left_sequence_marker"], "review_required": False},
            {"element_id": body_id, "page_number": page_number, "parent_proposal_id": li_id,
             "tag_role": "LBody", "suggested_role": "LBody", "activity_role": "match_following_body",
             "text": "", "bbox": item_box, "confidence": 0.96,
             "evidence": ["left_column_content", "right_answer_owned_by_matching_item"], "review_required": False},
        ])
        if lrow["body"]:
            proposals.append({
                "element_id": f"{body_id}-question-p", "page_number": page_number,
                "parent_proposal_id": body_id, "tag_role": "P", "suggested_role": "P",
                "activity_role": "match_following_question", "text": lrow["body"],
                "bbox": left_box, "confidence": 0.96,
                "evidence": ["left_column_question_text"], "review_required": False,
            })
        answer_p_id = f"{body_id}-answer-p"
        proposals.append({
            "element_id": answer_p_id, "page_number": page_number, "parent_proposal_id": body_id,
            "tag_role": "P", "suggested_role": "P", "activity_role": "match_following_answer_container",
            # This P is a semantic container; the visible answer text is owned
            # by its child Span so the writer does not consume the same run twice.
            "text": "", "bbox": right_box, "confidence": 0.96,
            "evidence": ["paired_right_column_answer", "native_connector_or_strict_row_alignment"],
            "review_required": False,
        })
        proposals.append({
            "element_id": f"{answer_p_id}-span", "page_number": page_number,
            "parent_proposal_id": answer_p_id, "tag_role": "Span", "suggested_role": "Span",
            "activity_role": "match_following_answer", "text": rrow["text"],
            "bbox": right_box, "confidence": 0.96,
            "evidence": ["right_column_answer_text"], "review_required": False,
        })

    consumed = {
        (int(row.get("source_block_index", -1)), int(row.get("source_line_index", -1)))
        for row in left + right
    }
    return {"confirmed": True, "reason": "high_confidence_match_following", "proposals": proposals,
            "consumed_keys": consumed, "left_count": len(left), "right_count": len(right),
            "pairing": pairing}
