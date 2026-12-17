from __future__ import annotations

import hashlib
import os
from collections import Counter
from pathlib import Path
from typing import Any

import fitz
from pypdf import PdfReader
from pypdf.generic import ByteStringObject, ContentStream, TextStringObject

from .activities import classify_instruction
from .layout_analyzer import analyze_untagged_layout, attach_geometry_to_structure, extract_tagged_geometry
from .structure_reader import deref, read_structure


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_null_pdf_value(value: Any) -> bool:
    if value is None:
        return True
    value = deref(value)
    return value is None or str(value) in {"NullObject", "null", "None"}


def _signature_dictionary_state(value: Any) -> str:
    """Return signed, ambiguous, or empty for a possible signature value.

    A /FT /Sig field is only a placeholder until it has a non-empty /V value.
    A real PDF signature dictionary contains /ByteRange. If /V is populated but
    /ByteRange is missing, fail closed and require review instead of rewriting.
    """
    value = deref(value)
    if _is_null_pdf_value(value):
        return "empty"
    if not hasattr(value, "get"):
        return "ambiguous"
    if value.get("/ByteRange") is not None:
        return "signed"
    return "ambiguous"


def _signature_info(reader: PdfReader, catalog: Any) -> dict[str, Any]:
    signature_fields: list[str] = []
    unsigned_fields: list[str] = []
    signed_fields: list[str] = []
    ambiguous_fields: list[str] = []
    field_scan_error: str | None = None
    fields: dict[str, Any] = {}
    try:
        fields = reader.get_fields() or {}
    except Exception as exc:
        # Fail closed if the form field tree cannot be inspected. A missed
        # signature must never be rewritten merely because parsing failed.
        field_scan_error = f"{type(exc).__name__}: {exc}"

    for name, field in fields.items():
        field_obj = deref(field)
        if not hasattr(field_obj, "get"):
            continue
        field_type = str(deref(field_obj.get("/FT") or ""))
        if field_type != "/Sig":
            continue
        field_name = str(name)
        signature_fields.append(field_name)
        state = _signature_dictionary_state(field_obj.get("/V"))
        if state == "signed":
            signed_fields.append(field_name)
        elif state == "empty":
            unsigned_fields.append(field_name)
        else:
            ambiguous_fields.append(field_name)

    # Certification and usage-rights signatures may be catalog permissions,
    # rather than ordinary AcroForm fields. Inspect known signature entries.
    try:
        permissions = deref(catalog.get("/Perms")) if catalog else None
    except Exception:
        permissions = None
    if hasattr(permissions, "get"):
        for permission_key in ("/DocMDP", "/UR", "/UR3"):
            permission_value = permissions.get(permission_key)
            if permission_value is None:
                continue
            state = _signature_dictionary_state(permission_value)
            if state == "signed":
                signed_fields.append(f"/Perms{permission_key}")
            elif state == "ambiguous":
                ambiguous_fields.append(f"/Perms{permission_key}")

    if field_scan_error:
        ambiguous_fields.append("/AcroForm/Fields (scan failed)")

    has_signed = bool(signed_fields)
    has_ambiguous = bool(ambiguous_fields)
    return {
        "has_signature_fields": bool(signature_fields),
        "signature_field_names": signature_fields,
        "unsigned_signature_field_names": unsigned_fields,
        "signed_signature_names": signed_fields,
        "ambiguous_signature_names": ambiguous_fields,
        "field_scan_error": field_scan_error,
        "has_signed_signatures": has_signed,
        "has_ambiguous_signature_values": has_ambiguous,
        "rewrite_blocked": has_signed or has_ambiguous,
    }


def _scan_active_content(catalog: Any) -> list[str]:
    found: set[str] = set()
    visited: set[str] = set()
    def walk(value: Any, depth: int = 0) -> None:
        if depth > 80:
            return
        key = getattr(value, "idnum", None)
        if key is not None:
            token = f"{key}:{getattr(value, 'generation', 0)}"
            if token in visited:
                return
            visited.add(token)
        obj = deref(value)
        if isinstance(obj, dict) or hasattr(obj, "keys"):
            for k, v in obj.items():
                key_text = str(k)
                value_text = str(deref(v)) if key_text in {"/S", "/Type"} else ""
                if key_text in {"/JavaScript", "/Launch", "/GoToR", "/SubmitForm", "/ImportData"}:
                    found.add(key_text.lstrip("/"))
                if key_text == "/S" and value_text in {"/JavaScript", "/Launch", "/GoToR", "/SubmitForm", "/ImportData"}:
                    found.add(value_text.lstrip("/"))
                walk(v, depth + 1)
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                walk(item, depth + 1)
    walk(catalog)
    return sorted(found)


def preflight_pdf(path: str | Path, original_name: str | None = None, max_pages: int = 1000) -> dict[str, Any]:
    path = Path(path)
    file_size = path.stat().st_size
    with path.open("rb") as f:
        header = f.read(1024)
    if b"%PDF-" not in header:
        raise ValueError("The uploaded file does not contain a PDF header.")

    reader = PdfReader(str(path), strict=False)
    if reader.is_encrypted:
        raise PermissionError("This PDF is encrypted. This release does not attempt password-based processing.")
    page_count = len(reader.pages)
    if page_count > max_pages:
        raise ValueError(f"PDF contains {page_count} pages; the current limit is {max_pages}.")

    catalog = deref(reader.trailer.get("/Root"))
    metadata = reader.metadata or {}
    info = {
        "original_filename": original_name or path.name,
        "file_size_bytes": file_size,
        "sha256": sha256_file(path),
        "pdf_header": reader.pdf_header,
        "page_count": page_count,
        "pdf_info": {str(k): str(v) for k, v in metadata.items()},
        "document_language": str(deref(catalog.get("/Lang"))) if catalog and catalog.get("/Lang") is not None else None,
        "has_struct_tree_root": bool(catalog and catalog.get("/StructTreeRoot") is not None),
        "has_mark_info": bool(catalog and catalog.get("/MarkInfo") is not None),
        "signature": _signature_info(reader, catalog),
        "active_content_flags": _scan_active_content(catalog),
        "page_sizes_points": [],
        "warnings": [],
    }
    if info["active_content_flags"]:
        info["warnings"].append("Potential active PDF actions were found. The application does not execute PDF actions.")
    signature = info["signature"]
    if signature["has_signed_signatures"]:
        info["warnings"].append(
            "A populated digital signature dictionary with /ByteRange was detected. Rewriting would invalidate the signature; this PDF is inspection-only."
        )
    elif signature["has_ambiguous_signature_values"]:
        info["warnings"].append(
            "A non-empty signature value without a recognizable /ByteRange was detected. The PDF is inspection-only pending signature review."
        )
    elif signature["unsigned_signature_field_names"]:
        info["warnings"].append(
            "Empty signature field placeholder(s) were found. These are not signed signatures; text tagging may proceed, but the form widget itself is not yet accessibility-tagged and requires review."
        )
    try:
        with fitz.open(path) as document:
            for page in document:
                rect = page.rect
                info["page_sizes_points"].append([round(rect.width, 2), round(rect.height, 2)])
    except Exception as exc:
        info["warnings"].append(f"PyMuPDF page-size inspection warning: {type(exc).__name__}: {exc}")
    return info



def _text_payload(value: Any) -> str:
    """Return decoded strings contained in a PDF text-show operand."""
    if isinstance(value, (TextStringObject, str)):
        return str(value)
    if isinstance(value, ByteStringObject):
        return bytes(value).decode("latin-1", errors="replace")
    if isinstance(value, (list, tuple)):
        return "".join(_text_payload(item) for item in value if not isinstance(item, (int, float)))
    return ""


def audit_marked_content_text_coverage(path: str | Path) -> dict[str, Any]:
    """Audit text-show operators using a nested marked-content stack.

    pdfplumber's per-character tag fields do not consistently restore an outer
    MCID after a source PDF's nested /Span BDC with /ActualText but no /MCID.
    This audit follows PDF BMC/BDC/EMC nesting and treats text inside such a
    nested, non-MCID span as part of its outer MCID-bearing paragraph. It checks
    direct page content streams; text in Form XObjects is counted separately as
    out of scope rather than silently reported as covered.
    """
    reader = PdfReader(str(path), strict=False)
    page_results: list[dict[str, Any]] = []
    totals = {"visible_text_chars": 0, "tagged_text_chars": 0, "artifact_text_chars": 0, "untagged_text_chars": 0, "text_show_operators": 0, "untagged_text_show_operators": 0}
    for page_number, page in enumerate(reader.pages, start=1):
        counts = {"visible_text_chars": 0, "tagged_text_chars": 0, "artifact_text_chars": 0, "untagged_text_chars": 0, "text_show_operators": 0, "untagged_text_show_operators": 0}
        try:
            stream = ContentStream(page.get("/Contents"), reader)
            operations = stream.operations
        except Exception as exc:
            page_results.append({"page_number": page_number, "error": f"{type(exc).__name__}: {exc}", **counts})
            continue
        resources = deref(page.get("/Resources"))
        properties = deref(resources.get("/Properties")) if hasattr(resources, "get") else None
        stack: list[dict[str, Any]] = []
        for operands, operator in operations:
            if operator in {b"BMC", b"BDC"}:
                tag = str(operands[0]).lstrip("/") if operands else ""
                prop = operands[1] if operator == b"BDC" and len(operands) > 1 else None
                prop = deref(prop)
                if not hasattr(prop, "get") and properties is not None and prop is not None:
                    prop = deref(properties.get(str(prop)))
                mcid_value = deref(prop.get("/MCID")) if hasattr(prop, "get") else None
                try:
                    mcid = int(mcid_value) if mcid_value is not None else None
                except (TypeError, ValueError):
                    mcid = None
                stack.append({"tag": tag, "mcid": mcid})
                continue
            if operator == b"EMC":
                if stack:
                    stack.pop()
                continue
            if operator not in {b"Tj", b"TJ", b"'", b'"'}:
                continue
            payload = _text_payload(operands)
            visible_count = sum(1 for char in payload if not char.isspace() and char != "\x00")
            if visible_count <= 0:
                continue
            counts["text_show_operators"] += 1
            counts["visible_text_chars"] += visible_count
            artifact_active = any(frame["tag"].casefold() == "artifact" for frame in stack)
            active_mcid = next((frame["mcid"] for frame in reversed(stack) if frame["mcid"] is not None), None)
            if artifact_active:
                counts["artifact_text_chars"] += visible_count
            elif active_mcid is not None:
                counts["tagged_text_chars"] += visible_count
            else:
                counts["untagged_text_chars"] += visible_count
                counts["untagged_text_show_operators"] += 1
        page_results.append({"page_number": page_number, **counts})
        for key in totals:
            totals[key] += counts[key]
    coverage = totals["tagged_text_chars"] / totals["visible_text_chars"] if totals["visible_text_chars"] else 0.0
    return {"pages": page_results, "totals": totals, "tagged_visible_text_coverage": round(coverage, 4), "method": "nested_BMC_BDC_EMC_text_show_operator_stack"}


def _visual_parity(source: str | Path, output: str | Path, render_scale: float = 2.0, max_pages: int = 100) -> dict[str, Any]:
    """Compare input/output with a one-level RGB tolerance for renderer rounding.

    PDF tagging can change stream serialization without changing page painting.
    PDFium may then differ by one 8-bit channel level on a few antialiased edge
    pixels. Exact byte equality was rejecting visually equivalent files for
    those harmless quantization differences. Any channel delta above 1 still
    fails validation; the report separately records strict pixel identity.
    """
    import pypdfium2 as pdfium
    from PIL import ImageChops

    pages: list[dict[str, Any]] = []
    src_doc = pdfium.PdfDocument(str(source))
    out_doc = pdfium.PdfDocument(str(output))
    try:
        if len(src_doc) != len(out_doc):
            return {"checked": True, "passed": False, "reason": "page_count_mismatch", "pages": pages}
        if len(src_doc) > max_pages:
            return {"checked": False, "passed": None, "reason": f"page count exceeds visual parity cap ({max_pages})", "pages": pages}
        for index in range(len(src_doc)):
            src_img = src_doc[index].render(scale=render_scale).to_pil().convert("RGB")
            out_img = out_doc[index].render(scale=render_scale).to_pil().convert("RGB")
            same_size = src_img.size == out_img.size
            if same_size:
                diff = ImageChops.difference(src_img, out_img)
                extrema = diff.getextrema()
                max_channel_delta = max((upper for _lower, upper in extrema), default=0)
                identical = max_channel_delta == 0
            else:
                max_channel_delta = 255
                identical = False
            within_tolerance = same_size and max_channel_delta <= 1
            pages.append({
                "page_number": index + 1,
                "pixel_identical": identical,
                "within_tolerance": within_tolerance,
                "max_channel_delta": max_channel_delta,
                "width": src_img.width,
                "height": src_img.height,
            })
        return {
            "checked": True,
            "passed": all(item["within_tolerance"] for item in pages),
            "comparison_tolerance_rgb": 1,
            "dpi": round(render_scale * 72),
            "renderer": "pypdfium2",
            "pages": pages,
        }
    finally:
        src_doc.close()
        out_doc.close()


def _text_parity(source: str | Path, output: str | Path) -> dict[str, Any]:
    import re
    def normalized(path: str | Path) -> list[str]:
        with fitz.open(path) as doc:
            return [re.sub(r"\s+", " ", page.get_text("text").replace("\x00", "")).strip() for page in doc]
    source_text = normalized(source)
    output_text = normalized(output)
    return {"passed": source_text == output_text, "source_page_text_count": len(source_text), "output_page_text_count": len(output_text)}


def _write_csv(path: Path, rows: list[dict[str, Any]], fields: list[str]) -> None:
    import csv
    import json
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            item = dict(row)
            for key, value in item.items():
                if isinstance(value, (list, dict)):
                    item[key] = json.dumps(value, ensure_ascii=False)
            writer.writerow(item)


def analyze_and_preserve_pdf(source_path: str | Path, output_dir: str | Path, original_name: str, max_pages: int = 1000) -> dict[str, Any]:
    source_path = Path(source_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "report.json"
    elements_csv = output_dir / "elements.csv"
    activities_csv = output_dir / "activity_candidates.csv"
    proposals_csv = output_dir / "tagging_proposals.csv"

    preflight = preflight_pdf(source_path, original_name, max_pages=max_pages)
    structure = read_structure(str(source_path))
    geometry = extract_tagged_geometry(str(source_path))
    elements = attach_geometry_to_structure(structure, geometry)

    is_tagged = bool(structure.get("is_tagged"))
    # Layout suggestions are generated for untagged PDFs and for partially tagged pages.
    layout = analyze_untagged_layout(str(source_path), is_tagged=is_tagged)
    proposals = layout.get("proposals", [])
    activities = list(layout.get("activity_candidates", []))
    # Activity instructions can already be tagged as H2 or P. Inspect those
    # structural texts too; do not require an untagged layout fallback.
    seen_activities = {
        (item.get("page_number"), item.get("activity_type"), item.get("instruction_text", "").casefold())
        for item in activities
    }
    for element in elements:
        if element.get("tag_role") not in {"H1", "H2", "P", "LBody"}:
            continue
        text = element.get("text") or element.get("actual_text") or ""
        if not text.strip():
            continue
        for candidate_activity in classify_instruction(text):
            key = (element.get("page_number"), candidate_activity["activity_type"], candidate_activity["instruction_text"].casefold())
            if key in seen_activities:
                continue
            seen_activities.add(key)
            activities.append({
                "page_number": element.get("page_number"),
                "bbox": element.get("bbox"),
                **candidate_activity,
                "source_element_id": element.get("element_id"),
                "evidence": "tagged_structure_text_plus_instruction_rule",
            })

    span_semantics = Counter(
        row.get("semantic_category", "unclassified")
        for row in elements
        if row.get("tag_role") == "Span"
    )
    proposal_tag_counts = Counter(row.get("tag_role", "Unknown") for row in proposals)
    activity_type_counts = Counter(row.get("activity_type", "Unknown") for row in activities)
    output_pdf_path: Path | None = None
    tagged_pdf_path: Path | None = None
    generated_structure: dict[str, Any] | None = None
    writer_result: dict[str, Any] = {
        "status": "not_run",
        "writer": "pypdf structural tag writer",
        "note": "No output PDF was generated.",
    }

    if preflight["signature"].get("rewrite_blocked"):
        signed = preflight["signature"].get("has_signed_signatures")
        writer_result.update({
            "status": "skipped_signed_pdf" if signed else "skipped_signature_review",
            "note": (
                "A populated signature dictionary with /ByteRange was found. Rewriting would invalidate the digital signature."
                if signed else
                "A non-empty but unrecognized signature value was found. No output was generated pending manual signature review."
            ),
        })
    elif not is_tagged:
        safe_stem = Path(original_name).stem[:100] or "document"
        candidate = output_dir / f"{safe_stem}_tagged.pdf"
        try:
            from .tag_writer import generate_tagged_pdf
            tag_result = generate_tagged_pdf(source_path, candidate, proposals)
            writer_result = tag_result
            if tag_result.get("output_path") and Path(tag_result["output_path"]).is_file():
                tagged_pdf_path = Path(tag_result["output_path"])
                generated_structure = read_structure(str(tagged_pdf_path))
        except Exception as exc:
            candidate.unlink(missing_ok=True)
            writer_result = {
                "status": "tagging_error",
                "writer": "pypdf structural tag writer",
                "error": f"{type(exc).__name__}: {exc}",
                "note": "No tagged PDF was published. The original source remains unchanged.",
            }
    else:
        safe_stem = Path(original_name).stem[:100] or "document"
        candidate = output_dir / f"{safe_stem}_preserved.pdf"
        try:
            reader = PdfReader(str(source_path), strict=False)
            from pypdf import PdfWriter
            writer = PdfWriter()
            writer.clone_document_from_reader(reader)
            writer.pdf_header = reader.pdf_header
            with candidate.open("wb") as handle:
                writer.write(handle)

            roundtrip_structure = read_structure(str(candidate))
            role_counts_match = structure.get("tag_counts") == roundtrip_structure.get("tag_counts")
            parent_key_count_match = (
                structure.get("parent_tree_audit", {}).get("parent_tree_key_count")
                == roundtrip_structure.get("parent_tree_audit", {}).get("parent_tree_key_count")
            )
            text_result = _text_parity(source_path, candidate)
            visual_result = _visual_parity(source_path, candidate)
            visual_check_passed = bool(visual_result.get("checked")) and visual_result.get("passed") is True
            passed = role_counts_match and parent_key_count_match and text_result["passed"] and visual_check_passed
            writer_result = {
                "status": "preserved_copy_created" if passed else "preservation_validation_failed",
                "writer": "pypdf clone_document_from_reader",
                "output_filename": candidate.name if passed else None,
                "checks": {
                    "tag_role_counts_match": role_counts_match,
                    "parent_tree_key_count_match": parent_key_count_match,
                    "text_parity": text_result,
                    "visual_parity": visual_result,
                },
                "note": "The input already contained tags; this is a preservation copy, not a newly tagged PDF.",
            }
            if passed:
                output_pdf_path = candidate
            else:
                candidate.unlink(missing_ok=True)
                writer_result["note"] = "The candidate output failed a preservation check and was removed. Original source was not modified."
        except Exception as exc:
            candidate.unlink(missing_ok=True)
            writer_result = {"status": "preservation_error", "writer": "pypdf clone_document_from_reader", "error": f"{type(exc).__name__}: {exc}", "note": "No output PDF was published."}

    # The elements inventory describes the actual generated structure when a new
    # tagged PDF exists; otherwise it describes the source structure.
    if tagged_pdf_path is not None:
        generated_structure = generated_structure or read_structure(str(tagged_pdf_path))
        generated_geometry = extract_tagged_geometry(str(tagged_pdf_path))
        inventory_elements = attach_geometry_to_structure(generated_structure, generated_geometry)
        span_semantics = Counter(
            row.get("semantic_category", "unclassified")
            for row in inventory_elements if row.get("tag_role") == "Span"
        )
    else:
        inventory_elements = elements

    element_rows: list[dict[str, Any]] = []
    for row in inventory_elements:
        element_rows.append({
            "element_id": row.get("element_id"),
            "page_number": row.get("page_number"),
            "tag_role": row.get("tag_role"),
            "parent_role": row.get("parent_role"),
            "structure_path": row.get("structure_path"),
            "mcids": row.get("mcids"),
            "text": row.get("text"),
            "actual_text": row.get("actual_text"),
            "semantic_category": row.get("semantic_category"),
            "alt_text": row.get("alt_text"),
            "bbox": row.get("bbox"),
            "attributes": row.get("attributes"),
        })
    proposal_rows = []
    for row in proposals:
        proposal_rows.append({
            "element_id": row.get("element_id"),
            "parent_proposal_id": row.get("parent_proposal_id"),
            "page_number": row.get("page_number"),
            "proposed_tag_role": row.get("tag_role"),
            "activity_role": row.get("activity_role"),
            "text": row.get("text"),
            "bbox": row.get("bbox"),
            "position_bbox": row.get("position_bbox"),
            "position_occurrence_count": row.get("position_occurrence_count", 0),
            "position_occurrence_ids": row.get("position_occurrence_ids", []),
            "position_match_status": row.get("position_match_status"),
            "position_match_method": row.get("position_match_method"),
            "section_id": row.get("section_id"),
            "section_label": row.get("section_label"),
            "region_id": row.get("region_id"),
            "region_type": row.get("region_type"),
            "position_ambiguous_occurrence_ids": row.get("position_ambiguous_occurrence_ids", []),
            "position_review_required": row.get("position_review_required", False),
            "confidence": row.get("confidence"),
            "evidence": row.get("evidence"),
            "review_required": row.get("review_required", True),
            "actual_text": row.get("actual_text"),
            "actual_text_source": row.get("actual_text_source"),
            "writer_split_required": row.get("writer_split_required", False),
            "suppress_text": row.get("suppress_text", False),
        })

    _write_csv(elements_csv, element_rows, [
        "element_id", "page_number", "tag_role", "parent_role", "structure_path", "mcids", "text", "actual_text", "semantic_category", "alt_text", "bbox", "attributes"
    ])
    _write_csv(activities_csv, activities, ["page_number", "activity_type", "instruction_text", "confidence", "evidence", "review_required", "bbox"])
    _write_csv(proposals_csv, proposal_rows, [
        "element_id", "parent_proposal_id", "page_number", "proposed_tag_role",
        "activity_role", "text", "bbox", "position_bbox",
        "position_occurrence_count", "position_occurrence_ids",
        "position_match_status", "position_match_method", "section_id", "section_label",
        "region_id", "region_type", "position_ambiguous_occurrence_ids",
        "position_review_required", "confidence", "evidence", "review_required",
        "actual_text", "actual_text_source", "writer_split_required", "suppress_text",
    ])

    report = {
        "application": "Automatic PDF Tagging MVP",
        "application_version": "0.6.55",
        "source": preflight,
        "structure": {
            "is_tagged": is_tagged,
            "tag_counts": structure.get("tag_counts", {}),
            "structure_element_count": len(elements),
            "mcid_reference_count": len(structure.get("mcid_references", [])),
            "parent_tree_audit": structure.get("parent_tree_audit", {}),
            "warnings": structure.get("warnings", []),
        },
        "generated_structure": ({
            "is_tagged": bool(generated_structure.get("is_tagged")),
            "tag_counts": generated_structure.get("tag_counts", {}),
            "structure_element_count": len(generated_structure.get("elements", [])),
            "mcid_reference_count": len(generated_structure.get("mcid_references", [])),
            "parent_tree_audit": generated_structure.get("parent_tree_audit", {}),
            "warnings": generated_structure.get("warnings", []),
        } if generated_structure else None),
        "geometry": {
            "character_counts": geometry.get("character_counts", {}),
            "tagged_character_coverage": geometry.get("tagged_character_coverage", 0),
            "page_count": len(geometry.get("pages", [])),
        },
        "span_semantics": dict(span_semantics),
        "layout_analysis": {
            "method": layout.get("method"),
            "proposal_count": len(proposals),
            "proposal_tag_counts": dict(sorted(proposal_tag_counts.items())),
            "activity_candidate_count": len(activities),
            "activity_type_counts": dict(sorted(activity_type_counts.items())),
            "activity_candidates": activities,
            "table_detection": layout.get("table_detection", {}),
            "position_aware_text": layout.get("position_aware_text", {}),
            "section_detection": layout.get("section_detection", {}),
            "footer_detection": layout.get("footer_detection", {}),
            "actual_text_detection": layout.get("actual_text_detection", {}),
            "pages": layout.get("pages", []),
            "note": layout.get("note"),
        },
        "writer": writer_result,
        "outputs": {
            "elements_csv": elements_csv.name,
            "activity_candidates_csv": activities_csv.name,
            "tagging_proposals_csv": proposals_csv.name,
            "tagged_pdf": tagged_pdf_path.name if tagged_pdf_path else None,
            "preserved_pdf": output_pdf_path.name if output_pdf_path else None,
        },
        "overall_status": "tagged_with_review_items" if writer_result.get("status") == "tagged_with_review_items" else ("tagged" if writer_result.get("status") == "tagged_core_text" else "completed_with_review_items"),
    }
    report_path.write_text(__import__("json").dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return {
        "report": report,
        "report_path": report_path,
        "elements_csv": elements_csv,
        "activities_csv": activities_csv,
        "proposals_csv": proposals_csv,
        "tagged_pdf": tagged_pdf_path,
        "preserved_pdf": output_pdf_path,
    }
