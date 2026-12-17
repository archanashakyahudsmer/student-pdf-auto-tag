from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from pypdf import PdfReader
from pypdf.generic import ArrayObject, ByteStringObject, IndirectObject
from pypdf.generic._utils import decode_pdfdocencoding

from .span_classifier import classify_actual_text


def deref(value: Any) -> Any:
    if isinstance(value, IndirectObject):
        try:
            return value.get_object()
        except Exception:
            return value
    return value


def object_key(value: Any) -> str | None:
    if isinstance(value, IndirectObject):
        return f"{value.idnum}:{value.generation}"
    value = deref(value)
    ref = getattr(value, "indirect_reference", None)
    if isinstance(ref, IndirectObject):
        return f"{ref.idnum}:{ref.generation}"
    return None


def clean_text(value: Any) -> str | None:
    value = deref(value)
    if value is None:
        return None
    # Some source PDFs store /ActualText as an ASCII byte string with a trailing
    # NUL rather than a PDF TextStringObject. Decode the original bytes instead
    # of letting pypdf interpret them as PDFDocEncoding.
    if isinstance(value, ByteStringObject):
        raw = bytes(value)
        try:
            if raw.startswith(b"\xfe\xff"):
                return raw[2:].decode("utf-16-be", errors="replace").rstrip("\x00")
            if raw.startswith(b"\xff\xfe"):
                return raw[2:].decode("utf-16-le", errors="replace").rstrip("\x00")
            trimmed = raw.rstrip(b"\x00")
            try:
                return decode_pdfdocencoding(trimmed)
            except Exception:
                return trimmed.decode("utf-8", errors="replace")
        except Exception:
            return raw.rstrip(b"\x00").decode("latin-1", errors="replace")
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").rstrip("\x00")
    try:
        return str(value).rstrip("\x00")
    except Exception:
        return None


def page_reference_index(reader: PdfReader) -> dict[str, int]:
    result: dict[str, int] = {}
    for index, page in enumerate(reader.pages, start=1):
        key = object_key(page)
        if key:
            result[key] = index
    return result


def _walk_number_tree(node: Any, output: dict[int, Any], visited: set[str]) -> None:
    node_key = object_key(node)
    if node_key and node_key in visited:
        return
    if node_key:
        visited.add(node_key)
    obj = deref(node)
    if not hasattr(obj, "get"):
        return
    nums = deref(obj.get("/Nums"))
    if isinstance(nums, (list, ArrayObject)):
        for index in range(0, len(nums) - 1, 2):
            try:
                key = int(deref(nums[index]))
                output[key] = nums[index + 1]
            except Exception:
                continue
    kids = deref(obj.get("/Kids"))
    if isinstance(kids, (list, ArrayObject)):
        for kid in kids:
            _walk_number_tree(kid, output, visited)


def extract_parent_tree(reader: PdfReader) -> dict[int, Any]:
    catalog = deref(reader.trailer.get("/Root"))
    struct_root = deref(catalog.get("/StructTreeRoot")) if catalog else None
    if not struct_root:
        return {}
    parent_tree = struct_root.get("/ParentTree")
    result: dict[int, Any] = {}
    _walk_number_tree(parent_tree, result, set())
    return result


def _walk_structure_kids(
    item: Any,
    *,
    parent_index: int | None,
    parent_role: str | None,
    parent_path: list[str],
    inherited_page: int | None,
    page_map: dict[str, int],
    rows: list[dict[str, Any]],
    mcid_refs: list[dict[str, Any]],
    visited: set[str],
    depth: int = 0,
) -> None:
    if depth > 200:
        return

    if isinstance(item, (list, ArrayObject)):
        for child in item:
            _walk_structure_kids(
                child,
                parent_index=parent_index,
                parent_role=parent_role,
                parent_path=parent_path,
                inherited_page=inherited_page,
                page_map=page_map,
                rows=rows,
                mcid_refs=mcid_refs,
                visited=visited,
                depth=depth + 1,
            )
        return

    raw_key = object_key(item)
    if raw_key and raw_key in visited:
        return
    if raw_key:
        visited.add(raw_key)

    obj = deref(item)
    if isinstance(obj, (int, float)):
        if parent_index is not None:
            mcid_refs.append({
                "element_index": parent_index,
                "page_number": inherited_page,
                "mcid": int(obj),
                "reference_type": "integer_kid",
                "object_ref": raw_key,
            })
        return

    if not hasattr(obj, "get"):
        return

    obj_type = str(deref(obj.get("/Type")) or "")
    if obj_type == "/MCR" or obj.get("/MCID") is not None:
        mcid = obj.get("/MCID")
        page_number = inherited_page
        page_ref = obj.get("/Pg")
        if page_ref is not None:
            page_number = page_map.get(object_key(page_ref) or "", page_number)
        try:
            mcid_value = int(deref(mcid)) if mcid is not None else None
        except Exception:
            mcid_value = None
        if parent_index is not None and mcid_value is not None:
            mcid_refs.append({
                "element_index": parent_index,
                "page_number": page_number,
                "mcid": mcid_value,
                "reference_type": "mcr",
                "object_ref": raw_key,
                "stream_ref": object_key(obj.get("/Stm")) if obj.get("/Stm") is not None else None,
            })
        return

    role = clean_text(obj.get("/S"))
    if role is None:
        # Non-structure dictionaries such as OBJR are intentionally not made nodes.
        if obj_type == "/OBJR":
            if parent_index is not None:
                rows[parent_index]["object_reference_count"] += 1
            return
        return

    page_number = inherited_page
    if obj.get("/Pg") is not None:
        page_number = page_map.get(object_key(obj.get("/Pg")) or "", page_number)

    index = len(rows)
    path = parent_path + [role.lstrip("/")]
    row: dict[str, Any] = {
        "element_index": index,
        "element_id": f"struct-{index + 1:05d}",
        "tag_role": role.lstrip("/"),
        "parent_index": parent_index,
        "parent_role": parent_role,
        "structure_path": "/".join(path),
        "page_number": page_number,
        "object_ref": raw_key,
        "title": clean_text(obj.get("/T")),
        "actual_text": clean_text(obj.get("/ActualText")),
        "alt_text": clean_text(obj.get("/Alt")),
        "language": clean_text(obj.get("/Lang")),
        "mcids": [],
        "object_reference_count": 0,
        "attributes": {},
    }

    attrs = deref(obj.get("/A"))
    if attrs is not None:
        if isinstance(attrs, (list, ArrayObject)):
            attr_items = [deref(a) for a in attrs]
        else:
            attr_items = [attrs]
        for attr in attr_items:
            if hasattr(attr, "get"):
                for key in ("/O", "/Scope", "/RowSpan", "/ColSpan", "/Headers", "/ListNumbering"):
                    if attr.get(key) is not None:
                        row["attributes"][key.lstrip("/")] = clean_text(attr.get(key))

    if row["tag_role"] == "Span":
        row.update(classify_actual_text(row["actual_text"]))
    rows.append(row)

    kids = obj.get("/K")
    if kids is not None:
        _walk_structure_kids(
            kids,
            parent_index=index,
            parent_role=row["tag_role"],
            parent_path=path,
            inherited_page=page_number,
            page_map=page_map,
            rows=rows,
            mcid_refs=mcid_refs,
            visited=visited,
            depth=depth + 1,
        )


def _parent_tree_audit(parent_tree: dict[int, Any], reachable_refs: set[str]) -> dict[str, Any]:
    key_details: list[dict[str, Any]] = []
    orphan_targets: list[dict[str, Any]] = []
    total_slots = 0
    missing_slots = 0
    for key, value in sorted(parent_tree.items()):
        obj = deref(value)
        if isinstance(obj, (list, ArrayObject)):
            slots = len(obj)
            total_slots += slots
            missing = 0
            for slot_index, target in enumerate(obj):
                if target is None or str(deref(target)) == "NullObject":
                    missing += 1
                    missing_slots += 1
                    continue
                target_ref = object_key(target)
                if target_ref and target_ref not in reachable_refs:
                    orphan_targets.append({
                        "parent_tree_key": key,
                        "slot_or_mcid": slot_index,
                        "target_ref": target_ref,
                        "target_role": clean_text(deref(target).get("/S")) if hasattr(deref(target), "get") else None,
                    })
            key_details.append({"key": key, "slot_count": slots, "null_slots": missing})
        else:
            key_details.append({"key": key, "slot_count": None, "value_type": type(obj).__name__})
    return {
        "parent_tree_key_count": len(parent_tree),
        "parent_tree_total_array_slots": total_slots,
        "parent_tree_null_slots": missing_slots,
        "orphan_targets": orphan_targets,
        "keys": key_details,
    }


def read_structure(path: str) -> dict[str, Any]:
    reader = PdfReader(path, strict=False)
    catalog = deref(reader.trailer.get("/Root"))
    struct_root = deref(catalog.get("/StructTreeRoot")) if catalog else None
    if not struct_root:
        return {
            "is_tagged": False,
            "tag_counts": {},
            "elements": [],
            "mcid_references": [],
            "parent_tree_audit": {"parent_tree_key_count": 0, "parent_tree_total_array_slots": 0, "parent_tree_null_slots": 0, "orphan_targets": [], "keys": []},
            "warnings": ["No /StructTreeRoot was found. This PDF is untagged or its tagging structure is missing."],
        }

    page_map = page_reference_index(reader)
    rows: list[dict[str, Any]] = []
    mcid_refs: list[dict[str, Any]] = []
    root_k = struct_root.get("/K")
    _walk_structure_kids(
        root_k,
        parent_index=None,
        parent_role=None,
        parent_path=[],
        inherited_page=None,
        page_map=page_map,
        rows=rows,
        mcid_refs=mcid_refs,
        visited=set(),
    )

    by_index: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for ref in mcid_refs:
        by_index[ref["element_index"]].append(ref)
    for row in rows:
        refs = by_index.get(row["element_index"], [])
        row["mcids"] = refs
        if len(refs) == 1 and row.get("page_number") is None:
            row["page_number"] = refs[0].get("page_number")

    parent_tree = extract_parent_tree(reader)
    reachable_refs = {row["object_ref"] for row in rows if row.get("object_ref")}
    parent_audit = _parent_tree_audit(parent_tree, reachable_refs)

    counts = Counter(row["tag_role"] for row in rows)
    warnings: list[str] = []
    if parent_audit["orphan_targets"]:
        warnings.append(f"ParentTree contains {len(parent_audit['orphan_targets'])} target reference(s) not reached by the current StructTreeRoot traversal. Treat as a source-structure review finding, not an automatic conformance verdict.")
    if parent_audit["parent_tree_null_slots"]:
        warnings.append(f"ParentTree contains {parent_audit['parent_tree_null_slots']} null slot(s).")

    return {
        "is_tagged": True,
        "tag_counts": dict(sorted(counts.items())),
        "elements": rows,
        "mcid_references": mcid_refs,
        "parent_tree_audit": parent_audit,
        "warnings": warnings,
    }
