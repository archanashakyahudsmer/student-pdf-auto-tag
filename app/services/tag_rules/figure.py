from __future__ import annotations

from typing import Any, Callable

from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NumberObject


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _image_annotation_overlap(
    page: Any,
    annotation: Any,
    image_bbox: tuple[float, float, float, float] | None,
    *,
    dereference: Callable[[Any], Any],
) -> float:
    """Return overlap ratio between an annotation rect and an image bbox.

    Annotation coordinates are stored in PDF user space (bottom-left origin),
    while image bboxes come from PyMuPDF (top-left origin). Convert the
    annotation rectangle into unrotated page coordinates before comparing.
    The ratio is relative to the smaller rectangle, allowing a link hit-area to
    be slightly larger than the image while rejecting incidental edge overlap.
    """
    if image_bbox is None:
        return 0.0
    rect = dereference(annotation.get("/Rect")) if hasattr(annotation, "get") else None
    if not isinstance(rect, (list, ArrayObject)) or len(rect) < 4:
        return 0.0
    values = [_as_float(dereference(v)) for v in rect[:4]]
    if any(v is None for v in values):
        return 0.0
    ax0, ay0, ax1, ay1 = values  # type: ignore[misc]

    media = page.mediabox
    media_left = float(media.left)
    media_top = float(media.top)
    # Convert PDF bottom-left coordinates to PyMuPDF's unrotated top-left page space.
    link_bbox = (
        ax0 - media_left,
        media_top - ay1,
        ax1 - media_left,
        media_top - ay0,
    )
    ix0, iy0, ix1, iy1 = image_bbox
    image_area = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    link_area = max(0.0, link_bbox[2] - link_bbox[0]) * max(0.0, link_bbox[3] - link_bbox[1])
    if image_area <= 0 or link_area <= 0:
        return 0.0
    overlap_width = max(0.0, min(ix1, link_bbox[2]) - max(ix0, link_bbox[0]))
    overlap_height = max(0.0, min(iy1, link_bbox[3]) - max(iy0, link_bbox[1]))
    overlap_area = overlap_width * overlap_height
    return overlap_area / min(image_area, link_area)


def _has_real_link_action(annotation: Any, dereference: Callable[[Any], Any]) -> bool:
    """Only real Link annotations with an action or destination are hyperlinks."""
    if not hasattr(annotation, "get"):
        return False
    if dereference(annotation.get("/Subtype")) != "/Link":
        return False
    if annotation.get("/Dest") is not None:
        return True
    action = dereference(annotation.get("/A"))
    if not hasattr(action, "get"):
        return False
    action_type = str(dereference(action.get("/S") or ""))
    return action_type in {"/URI", "/GoTo", "/GoToR", "/Named"}


def _find_link_annotations_for_images(
    writer: Any,
    page: Any,
    image_bbox_by_name: dict[str, tuple[float, float, float, float]],
    *,
    dereference: Callable[[Any], Any],
    add_object: Callable[[Any], Any],
) -> dict[str, Any]:
    """Map each image resource to an overlapping, actionable /Link annotation.

    Ordinary image XObjects, image object references, and other annotations are
    never interpreted as links. Only an actual /Subtype /Link annotation with a
    valid /A or /Dest and a strong geometric overlap is accepted.
    """
    annots_value = page.get("/Annots")
    annots = dereference(annots_value) if annots_value is not None else None
    if not isinstance(annots, (list, ArrayObject)):
        return {}

    best_by_image: dict[str, tuple[float, Any]] = {}
    for index, annotation_ref in enumerate(list(annots)):
        annotation = dereference(annotation_ref)
        if not _has_real_link_action(annotation, dereference):
            continue

        # OBJR requires an indirect annotation object. Promote a direct annotation
        # dictionary into the writer's object table if a non-conforming source uses one.
        if not hasattr(annotation_ref, "idnum"):
            annotation_ref = add_object(annotation)
            annots[index] = annotation_ref

        for image_name, image_bbox in image_bbox_by_name.items():
            overlap = _image_annotation_overlap(
                page, annotation, image_bbox, dereference=dereference
            )
            if overlap >= 0.80 and overlap > best_by_image.get(image_name, (0.0, None))[0]:
                best_by_image[image_name] = (overlap, annotation_ref)

    return {image_name: annotation_ref for image_name, (_score, annotation_ref) in best_by_image.items()}


def tag_direct_images(
    writer: Any,
    page: Any,
    page_ref: Any,
    section_ref: Any,
    page_ops: list[tuple[Any, bytes]],
    parent_nums: list[tuple[int, Any]],
    next_key: list[int],
    page_number: int,
    section_children: list[Any],
    direct_child_sort_keys: dict[int, tuple[float, float, int]],
    image_bbox_by_name: dict[str, Any],
    page_state: dict[str, Any],
    *,
    dereference: Callable[[Any], Any],
    new_struct_elem: Callable[..., Any],
    add_object: Callable[[Any], Any],
    add_mcr: Callable[..., int],
    bdc: Callable[[str, int], tuple[list[Any], bytes]],
    emc: Callable[[], tuple[list[Any], bytes]],
) -> tuple[int, int, list[str]]:
    """Tag every direct Image XObject placement as an individual Figure.

    PyMuPDF supplies the displayed bbox for each placement. Reusing the same
    image resource twice therefore creates two Figure elements and two MCIDs,
    rather than deduplicating the placements by their shared resource name.
    Non-clickable images are Figure > MCR; only real actionable Link annotations
    create a separate Link structure element and OBJR.
    """
    warnings: list[str] = []
    resources = dereference(page.get("/Resources"))
    xobjects = dereference(resources.get("/XObject")) if resources else None
    if not xobjects:
        return 0, 0, warnings

    def normalize_boxes(value: Any) -> list[tuple[float, float, float, float]]:
        if value is None:
            return []
        # Backward compatibility for callers passing a single bbox tuple.
        if isinstance(value, (list, tuple)) and len(value) >= 4 and all(
            isinstance(item, (int, float)) for item in value[:4]
        ):
            return [tuple(float(item) for item in value[:4])]
        output: list[tuple[float, float, float, float]] = []
        if isinstance(value, (list, tuple)):
            for bbox in value:
                try:
                    if len(bbox) >= 4:
                        output.append(tuple(float(item) for item in bbox[:4]))
                except (TypeError, ValueError):
                    continue
        return output

    normalized_boxes = {
        str(name).lstrip("/"): normalize_boxes(value)
        for name, value in image_bbox_by_name.items()
    }

    # Resolve only page-level /Image XObjects. Form content streams are never
    # guessed as images; an unsupported Form remains review-only until its own
    # nested content can be mapped exactly to a page invocation.
    image_resources: dict[str, tuple[Any, Any]] = {}
    for raw_name, xobject_ref in list(xobjects.items()):
        name = str(raw_name).lstrip("/")
        xobject = dereference(xobject_ref) if xobject_ref is not None else None
        if not hasattr(xobject, "get"):
            continue
        subtype = str(dereference(xobject.get("/Subtype") or ""))
        if subtype == "/Image":
            image_resources[name] = (xobject_ref, xobject)

    if not image_resources:
        return 0, 0, warnings

    image_records: list[dict[str, Any]] = []
    occurrence_counts: dict[str, int] = {}
    for operation_index, (operands, operator) in enumerate(page_ops):
        if operator != b"Do" or not operands:
            continue
        name = str(operands[0]).lstrip("/")
        resource = image_resources.get(name)
        if resource is None:
            continue
        occurrence_index = occurrence_counts.get(name, 0)
        occurrence_counts[name] = occurrence_index + 1
        xobject_ref, xobject = resource
        boxes = normalized_boxes.get(name, [])
        bbox = boxes[occurrence_index] if occurrence_index < len(boxes) else None
        # Image streams are content resources, never annotation targets.
        xobject.pop(NameObject("/StructParent"), None)
        image_records.append({
            "name": name,
            "key": f"{name}#{occurrence_index + 1}",
            "resource_ref": xobject_ref,
            "resource": xobject,
            "bbox": bbox,
            "operation_index": operation_index,
            "occurrence_index": occurrence_index + 1,
        })

    if not image_records:
        return 0, 0, warnings

    occurrence_bboxes = {
        record["key"]: record["bbox"]
        for record in image_records
        if record["bbox"] is not None
    }
    linked_annotation_by_occurrence = _find_link_annotations_for_images(
        writer, page, occurrence_bboxes,
        dereference=dereference, add_object=add_object,
    )

    def ref_key(ref: Any) -> tuple[int, int] | str:
        if hasattr(ref, "idnum"):
            return int(ref.idnum), int(getattr(ref, "generation", 0))
        return f"direct:{id(dereference(ref))}"

    linked_occurrences: dict[tuple[int, int] | str, list[dict[str, Any]]] = {}
    for record in image_records:
        annotation_ref = linked_annotation_by_occurrence.get(record["key"])
        if annotation_ref is not None:
            record["annotation_key"] = ref_key(annotation_ref)
            record["annotation_ref"] = annotation_ref
            linked_occurrences.setdefault(record["annotation_key"], []).append(record)

    annotation_to_link: dict[tuple[int, int] | str, Any] = {}
    for annotation_key, records in linked_occurrences.items():
        annotation_ref = records[0]["annotation_ref"]
        link_ref = new_struct_elem(writer, "Link", section_ref)
        annotation_to_link[annotation_key] = link_ref
        annotation = dereference(annotation_ref)
        struct_parent_key = next_key[0]
        next_key[0] += 1
        annotation[NameObject("/StructParent")] = NumberObject(struct_parent_key)
        annotation[NameObject("/P")] = page_ref
        objr = DictionaryObject({
            NameObject("/Type"): NameObject("/OBJR"),
            NameObject("/Obj"): annotation_ref,
            NameObject("/Pg"): page_ref,
        })
        dereference(link_ref)[NameObject("/K")].append(add_object(objr))
        parent_nums.append((struct_parent_key, link_ref))

    rewrite_at: dict[int, int] = {}
    figure_count = 0
    for record in image_records:
        annotation_key = record.get("annotation_key")
        parent_ref = annotation_to_link.get(annotation_key, section_ref)
        image_name = record["name"]
        occurrence_index = record["occurrence_index"]
        alt = (
            f"Image on page {page_number}, placement {occurrence_index} ({image_name}); "
            "provide a meaningful alternative description."
        )
        figure_ref = new_struct_elem(writer, "Figure", parent_ref, alt_text=alt)
        mcid = add_mcr(
            writer, page_ref, page_state, figure_ref, "Figure",
            source_order=(page_number, int(record["operation_index"]), 0),
        )
        if annotation_key is None:
            section_children.append(figure_ref)
            sort_ref = figure_ref
        else:
            dereference(parent_ref)[NameObject("/K")].insert(0, figure_ref)
            sort_ref = parent_ref
        bbox = record["bbox"]
        sequence = len(section_children) + figure_count
        if bbox:
            direct_child_sort_keys[id(sort_ref)] = (float(bbox[1]), float(bbox[0]), sequence)
        else:
            direct_child_sort_keys[id(sort_ref)] = (float("inf"), float("inf"), sequence)
        if annotation_key is not None and sort_ref not in section_children:
            section_children.append(sort_ref)
        rewrite_at[int(record["operation_index"])] = mcid
        figure_count += 1
        warnings.append(
            f"Figure on page {page_number} (image placement {occurrence_index}) has placeholder Alt text; "
            "a meaningful alternative description is required."
        )

    if rewrite_at:
        rewritten_ops: list[tuple[Any, bytes]] = []
        for operation_index, operation in enumerate(page_ops):
            mcid = rewrite_at.get(operation_index)
            if mcid is not None:
                rewritten_ops.extend([bdc("Figure", mcid), operation, emc()])
            else:
                rewritten_ops.append(operation)
        page_ops[:] = rewritten_ops

    # OBJRs belong only to genuine Link annotations, never to image resources.
    return figure_count, len(annotation_to_link), warnings

# ---------------------------------------------------------------------------
# Native PyMuPDF Figure discovery
# ---------------------------------------------------------------------------


def _xy(point: Any) -> tuple[float, float] | None:
    try:
        return float(point[0]), float(point[1])
    except (TypeError, ValueError, IndexError):
        return None


def _ellipse_edge_distance(point: tuple[float, float], rect: Any) -> float:
    """Approximate distance from a point to an ellipse's boundary in points."""
    try:
        x0, y0, x1, y1 = float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)
    except Exception:
        try:
            x0, y0, x1, y1 = (float(value) for value in rect)
        except Exception:
            return float("inf")
    rx = max(0.1, (x1 - x0) / 2.0)
    ry = max(0.1, (y1 - y0) / 2.0)
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    px, py = point
    radial = (((px - cx) / rx) ** 2 + ((py - cy) / ry) ** 2) ** 0.5
    return abs(radial - 1.0) * min(rx, ry)


def detect_vector_diagram_candidates(
    visual_page: Any,
    *,
    minimum_nodes: int = 4,
    minimum_connectors: int = 3,
    edge_tolerance: float = 5.5,
) -> list[dict[str, Any]]:
    """Detect a connected, multi-node ellipse diagram from native PDF vectors.

    This deliberately does not classify arbitrary drawings, tables, underlines,
    arrows, or raster-image internals as Figures. A candidate must contain a
    connected component of at least four cubic-curve ellipse nodes joined by
    independent line connectors whose endpoints touch two different nodes.
    """
    try:
        drawings = visual_page.get_drawings()
    except Exception:
        return []

    nodes: list[dict[str, Any]] = []
    for drawing_index, drawing in enumerate(drawings):
        items = drawing.get("items") or []
        if len(items) != 4 or any(not item or item[0] != "c" for item in items):
            continue
        rect = drawing.get("rect")
        if rect is None:
            continue
        width = float(rect.width)
        height = float(rect.height)
        if width < 30.0 or height < 18.0:
            continue
        aspect = width / max(height, 0.1)
        if not 1.08 <= aspect <= 3.8:
            continue
        if drawing.get("color") is None:
            continue
        nodes.append({"drawing_index": drawing_index, "rect": rect})

    if len(nodes) < minimum_nodes:
        return []

    connectors: list[dict[str, Any]] = []
    for drawing_index, drawing in enumerate(drawings):
        items = drawing.get("items") or []
        if len(items) != 1 or items[0][0] != "l" or drawing.get("color") is None:
            continue
        start = _xy(items[0][1])
        end = _xy(items[0][2])
        if start is None or end is None:
            continue
        length = ((end[0] - start[0]) ** 2 + (end[1] - start[1]) ** 2) ** 0.5
        if not 7.0 <= length <= 180.0:
            continue
        touching_start = [
            index for index, node in enumerate(nodes)
            if _ellipse_edge_distance(start, node["rect"]) <= edge_tolerance
        ]
        touching_end = [
            index for index, node in enumerate(nodes)
            if _ellipse_edge_distance(end, node["rect"]) <= edge_tolerance
        ]
        pairs = [(left, right) for left in touching_start for right in touching_end if left != right]
        if not pairs:
            continue
        # Prefer the pair with the smallest combined endpoint-to-boundary error.
        pair = min(
            pairs,
            key=lambda pair: _ellipse_edge_distance(start, nodes[pair[0]]["rect"])
            + _ellipse_edge_distance(end, nodes[pair[1]]["rect"]),
        )
        connectors.append({
            "drawing_index": drawing_index,
            "start_node": pair[0],
            "end_node": pair[1],
            "rect": drawing.get("rect"),
        })

    adjacency: dict[int, set[int]] = {index: set() for index in range(len(nodes))}
    edges_by_component: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for connector in connectors:
        left, right = connector["start_node"], connector["end_node"]
        adjacency[left].add(right)
        adjacency[right].add(left)

    seen: set[int] = set()
    candidates: list[dict[str, Any]] = []
    for node_index in range(len(nodes)):
        if node_index in seen or not adjacency[node_index]:
            continue
        stack = [node_index]
        component: set[int] = set()
        while stack:
            current = stack.pop()
            if current in component:
                continue
            component.add(current)
            seen.add(current)
            stack.extend(adjacency[current] - component)
        component_edges = [
            edge for edge in connectors
            if edge["start_node"] in component and edge["end_node"] in component
        ]
        if len(component) < minimum_nodes or len(component_edges) < minimum_connectors:
            continue

        rects = [nodes[index]["rect"] for index in component]
        rects.extend(edge["rect"] for edge in component_edges if edge.get("rect") is not None)
        x0 = min(float(rect.x0) for rect in rects) - 5.0
        y0 = min(float(rect.y0) for rect in rects) - 5.0
        x1 = max(float(rect.x1) for rect in rects) + 5.0
        y1 = max(float(rect.y1) for rect in rects) + 5.0
        candidates.append({
            "bbox": (x0, y0, x1, y1),
            "node_count": len(component),
            "connector_count": len(component_edges),
            "drawing_indexes": sorted(
                [nodes[index]["drawing_index"] for index in component]
                + [edge["drawing_index"] for edge in component_edges]
            ),
            "detection_source": "pymupdf_native_vector_graph",
            "review_required": True,
        })

    return sorted(candidates, key=lambda row: (row["bbox"][1], row["bbox"][0]))


def tag_vector_diagrams(
    writer: Any,
    page_ref: Any,
    section_ref: Any,
    page_ops: list[tuple[Any, bytes]],
    parent_nums: list[tuple[int, Any]],
    page_number: int,
    section_children: list[Any],
    direct_child_sort_keys: dict[int, tuple[float, float, int]],
    page_state: dict[str, Any],
    candidates: list[dict[str, Any]],
    path_groups: list[dict[str, Any]],
    *,
    new_struct_elem: Callable[..., Any],
    add_mcr: Callable[..., int],
    bdc: Callable[[str, int], tuple[list[Any], bytes]],
    emc: Callable[[], tuple[list[Any], bytes]],
) -> tuple[int, list[str]]:
    """Tag each connected native vector diagram as one Figure with many MCRs."""
    warnings: list[str] = []
    rewrite_starts: dict[int, list[tuple[int, int]]] = {}
    rewrite_ends: dict[int, list[int]] = {}
    figure_count = 0
    claimed_groups: set[int] = set()

    for candidate_index, candidate in enumerate(candidates):
        cb = tuple(float(value) for value in candidate.get("bbox", ()))
        if len(cb) != 4:
            continue
        matched: list[dict[str, Any]] = []
        for group_index, group in enumerate(path_groups):
            if group_index in claimed_groups:
                continue
            gb = tuple(float(value) for value in group.get("bbox", ()))
            if len(gb) != 4:
                continue
            # The candidate bbox includes a small halo around each node to
            # capture its shadow/fill path as well as the ellipse outline.
            if (
                gb[0] >= cb[0] - 1.5 and gb[1] >= cb[1] - 1.5
                and gb[2] <= cb[2] + 1.5 and gb[3] <= cb[3] + 1.5
            ):
                matched.append(group)

        if not matched:
            warnings.append(
                f"Page {page_number}: a native vector diagram was detected but its source drawing operations could not be mapped safely; it remains for manual review."
            )
            continue

        alt = (
            f"Graphic organizer on page {page_number} with {candidate.get('node_count', 0)} connected nodes; "
            "provide a meaningful description of the diagram and its relationships."
        )
        figure_ref = new_struct_elem(writer, "Figure", section_ref, alt_text=alt)
        section_children.append(figure_ref)
        sort_key = (
            float(cb[1]), float(cb[0]), len(section_children)
        )
        direct_child_sort_keys[id(figure_ref)] = sort_key

        for group in sorted(matched, key=lambda item: int(item.get("start", 0))):
            start = int(group["start"])
            end = int(group["end"])
            mcid = add_mcr(
                writer, page_ref, page_state, figure_ref, "Figure",
                source_order=(page_number, start, 0),
            )
            rewrite_starts.setdefault(start, []).append((end, mcid))
            rewrite_ends.setdefault(end, []).append(mcid)
            # Locate this path group once only: diagram candidates must not share
            # ownership of a source painting operation.
            claimed_groups.add(path_groups.index(group))

        figure_count += 1
        warnings.append(
            f"Figure on page {page_number} contains a native vector graphic; its Alt text is a review placeholder and needs a meaningful description."
        )

    if rewrite_starts:
        rewritten: list[tuple[Any, bytes]] = []
        for index, operation in enumerate(page_ops):
            for _end, mcid in rewrite_starts.get(index, []):
                rewritten.append(bdc("Figure", mcid))
            rewritten.append(operation)
            if index in rewrite_ends:
                for _mcid in rewrite_ends[index]:
                    rewritten.append(emc())
        page_ops[:] = rewritten

    return figure_count, warnings



def tag_image_only_form_invocations(
    writer: Any,
    page: Any,
    page_ref: Any,
    section_ref: Any,
    page_ops: list[tuple[Any, bytes]],
    form_groups: list[dict[str, Any]],
    image_only_form_names: set[str],
    parent_nums: list[tuple[int, Any]],
    next_key: list[int],
    page_number: int,
    section_children: list[Any],
    direct_child_sort_keys: dict[int, tuple[float, float, int]],
    page_state: dict[str, Any],
    *,
    dereference: Callable[[Any], Any],
    new_struct_elem: Callable[..., Any],
    add_object: Callable[[Any], Any],
    add_mcr: Callable[..., int],
    bdc: Callable[[str, int], tuple[list[Any], bytes]],
    emc: Callable[[], tuple[list[Any], bytes]],
) -> tuple[int, int, list[str]]:
    """Tag page-level invocations of Forms that contain exactly one image.

    This intentionally excludes Forms that mix text/vector painting with an
    image, because claiming the complete Form as one Figure would hide unrelated
    content. A safe one-image wrapper gets one Figure MCID per invocation.
    """
    warnings: list[str] = []
    occurrences: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for group in form_groups:
        name = str(group.get("xobject_name") or "").lstrip("/")
        if name not in image_only_form_names:
            continue
        operation_index = int(group.get("start", -1))
        if operation_index < 0 or operation_index >= len(page_ops):
            continue
        counts[name] = counts.get(name, 0) + 1
        bbox_values = group.get("bbox")
        bbox = tuple(float(value) for value in bbox_values[:4]) if bbox_values and len(bbox_values) >= 4 else None
        occurrences.append({
            "name": name,
            "key": f"Form:{name}#{counts[name]}",
            "operation_index": operation_index,
            "bbox": bbox,
            "occurrence_index": counts[name],
        })
    if not occurrences:
        return 0, 0, warnings

    bboxes = {item["key"]: item["bbox"] for item in occurrences if item["bbox"] is not None}
    linked = _find_link_annotations_for_images(
        writer, page, bboxes, dereference=dereference, add_object=add_object
    )

    def ref_key(ref: Any) -> tuple[int, int] | str:
        if hasattr(ref, "idnum"):
            return int(ref.idnum), int(getattr(ref, "generation", 0))
        return f"direct:{id(dereference(ref))}"

    by_annotation: dict[tuple[int, int] | str, list[dict[str, Any]]] = {}
    for item in occurrences:
        annotation_ref = linked.get(item["key"])
        if annotation_ref is not None:
            item["annotation_ref"] = annotation_ref
            item["annotation_key"] = ref_key(annotation_ref)
            by_annotation.setdefault(item["annotation_key"], []).append(item)

    annotation_to_link: dict[tuple[int, int] | str, Any] = {}
    for annotation_key, items in by_annotation.items():
        annotation_ref = items[0]["annotation_ref"]
        link_ref = new_struct_elem(writer, "Link", section_ref)
        annotation_to_link[annotation_key] = link_ref
        annotation = dereference(annotation_ref)
        parent_key = next_key[0]
        next_key[0] += 1
        annotation[NameObject("/StructParent")] = NumberObject(parent_key)
        annotation[NameObject("/P")] = page_ref
        objr = DictionaryObject({
            NameObject("/Type"): NameObject("/OBJR"),
            NameObject("/Obj"): annotation_ref,
            NameObject("/Pg"): page_ref,
        })
        dereference(link_ref)[NameObject("/K")].append(add_object(objr))
        parent_nums.append((parent_key, link_ref))

    rewrite_at: dict[int, int] = {}
    for item in occurrences:
        annotation_key = item.get("annotation_key")
        parent_ref = annotation_to_link.get(annotation_key, section_ref)
        figure_ref = new_struct_elem(
            writer, "Figure", parent_ref,
            alt_text=(
                f"Embedded image on page {page_number}, Form {item['name']}, placement {item['occurrence_index']}; "
                "provide a meaningful alternative description."
            ),
        )
        mcid = add_mcr(
            writer, page_ref, page_state, figure_ref, "Figure",
            source_order=(page_number, item["operation_index"], 0),
        )
        if annotation_key is None:
            section_children.append(figure_ref)
            sort_ref = figure_ref
        else:
            dereference(parent_ref)[NameObject("/K")].insert(0, figure_ref)
            sort_ref = parent_ref
        bbox = item["bbox"]
        sequence = len(section_children)
        direct_child_sort_keys[id(sort_ref)] = (
            (float(bbox[1]), float(bbox[0]), sequence) if bbox
            else (float("inf"), float("inf"), sequence)
        )
        if annotation_key is not None and sort_ref not in section_children:
            section_children.append(sort_ref)
        rewrite_at[item["operation_index"]] = mcid
        warnings.append(
            f"Figure on page {page_number} (image-only Form {item['name']}) has placeholder Alt text; provide a meaningful description."
        )

    rewritten_ops: list[tuple[Any, bytes]] = []
    for index, operation in enumerate(page_ops):
        mcid = rewrite_at.get(index)
        if mcid is not None:
            rewritten_ops.extend([bdc("Figure", mcid), operation, emc()])
        else:
            rewritten_ops.append(operation)
    page_ops[:] = rewritten_ops
    return len(occurrences), len(annotation_to_link), warnings
