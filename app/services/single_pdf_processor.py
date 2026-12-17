from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

import fitz
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, ContentStream, NameObject

from ..config import MAX_PAGES_PER_PDF
from .pdf_analyzer import _text_parity, _visual_parity, analyze_and_preserve_pdf, preflight_pdf
from .structure_reader import deref, object_key, read_structure


def _safe_stem(filename: str) -> str:
    stem = Path(filename).stem
    stem = re.sub(r"[^A-Za-z0-9._ -]+", "_", stem).strip(" ._")
    return (stem[:100] or "document")


def _write_pdf_with_parent_retry(writer: PdfWriter, destination: Path, *, attempts: int = 3) -> None:
    """Write a PDF while recovering from a transiently removed staging directory.

    A job's staging folder is normally created by the processor before this point.
    On Windows, however, an external file-system filter or concurrent workspace
    cleanup can remove that folder between mkdir() and open(). Re-create the
    parent immediately before each open and retry only that narrow race; errors
    raised while serializing the PDF are allowed to propagate unchanged.
    """
    destination = Path(destination)
    last_error: FileNotFoundError | None = None
    for attempt in range(max(1, attempts)):
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            handle = destination.open("wb")
        except FileNotFoundError as exc:
            last_error = exc
            if attempt + 1 >= max(1, attempts):
                raise
            continue
        with handle:
            writer.write(handle)
        return
    if last_error is not None:  # Defensive; the loop normally raises on its last attempt.
        raise last_error


def _remove_signature_fields_from_copy(source: Path, destination: Path, signature_info: dict[str, Any]) -> dict[str, Any]:
    """Create an unsigned working copy when the source contains only signature fields.

    The uploaded source is never modified. The new tagged PDF cannot retain the
    original digital signature, so this operation is explicitly reported in the
    completion message. Non-signature AcroForm fields and ambiguous signature
    dictionaries are rejected rather than silently removed.
    """
    if signature_info.get("has_ambiguous_signature_values"):
        names = ", ".join(signature_info.get("ambiguous_signature_names") or [])
        raise ValueError(
            "This PDF contains an unrecognized signature value and cannot be safely tagged automatically. "
            f"Please provide an unsigned copy. Details: {names or 'signature value could not be verified'}."
        )

    reader = PdfReader(str(source), strict=False)
    if reader.is_encrypted:
        raise PermissionError("This PDF is encrypted. Please upload an unlocked PDF.")

    try:
        fields = reader.get_fields() or {}
    except Exception as exc:
        raise ValueError(f"The PDF form fields could not be inspected safely: {type(exc).__name__}.") from exc

    signature_fields: list[str] = []
    unsupported_fields: list[str] = []
    for field_name, field_value in fields.items():
        field_obj = deref(field_value)
        field_type = str(deref(field_obj.get("/FT") or "")) if hasattr(field_obj, "get") else ""
        if field_type == "/Sig":
            signature_fields.append(str(field_name))
        else:
            unsupported_fields.append(str(field_name))

    if unsupported_fields:
        raise ValueError(
            "This PDF contains interactive form fields in addition to digital signatures. "
            "The current tagger cannot safely preserve and tag those controls yet. "
            f"Please provide a flattened or non-interactive copy. Fields: {', '.join(unsupported_fields[:8])}."
        )

    catalog = deref(reader.trailer.get("/Root"))
    has_permissions_signature = bool(deref(catalog.get("/Perms")) if catalog else None)
    if not signature_fields and not has_permissions_signature:
        return {"working_path": source, "signature_removed": False, "signature_fields_removed": []}

    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    writer.pdf_header = reader.pdf_header or "%PDF-1.7"

    # The new output is a derivative document. Remove the AcroForm signature
    # container and certification/usage-rights signature references from this
    # copy only. The source file on disk remains untouched.
    writer._root_object.pop(NameObject("/AcroForm"), None)
    writer._root_object.pop(NameObject("/Perms"), None)

    removed_widgets = 0
    for page in writer.pages:
        annots_value = page.get("/Annots")
        if annots_value is None:
            continue
        annotations = deref(annots_value)
        if not isinstance(annotations, (ArrayObject, list, tuple)):
            continue
        retained = ArrayObject()
        for annotation_ref in annotations:
            annotation = deref(annotation_ref)
            subtype = str(deref(annotation.get("/Subtype") or "")) if hasattr(annotation, "get") else ""
            if subtype == "/Widget":
                removed_widgets += 1
            else:
                retained.append(annotation_ref)
        if retained:
            page[NameObject("/Annots")] = retained
        else:
            page.pop(NameObject("/Annots"), None)

    _write_pdf_with_parent_retry(writer, destination)

    sanitized = PdfReader(str(destination), strict=False)
    remaining_fields = sanitized.get_fields() or {}
    if remaining_fields:
        destination.unlink(missing_ok=True)
        raise ValueError("Signature removal could not be verified. No tagged PDF was generated.")

    # Removing an invisible signature widget must not alter the page appearance.
    visual = _visual_parity(source, destination, render_scale=2.0, max_pages=MAX_PAGES_PER_PDF)
    text = _text_parity(source, destination)
    if visual.get("checked") is not True or visual.get("passed") is not True or text.get("passed") is not True:
        destination.unlink(missing_ok=True)
        raise ValueError(
            "The signature field has a visible appearance or changes document content. "
            "Automatic signature removal was stopped. Please provide an unsigned source PDF."
        )

    return {
        "working_path": destination,
        "signature_removed": bool(signature_fields or has_permissions_signature),
        "signed_signature_removed": bool(signature_info.get("has_signed_signatures")),
        "signature_fields_removed": signature_fields,
        "signature_widgets_removed": removed_widgets,
    }



def _count_page_mcid_markers(reader: PdfReader) -> int:
    """Count MCID-bearing BDC operators on pages and inside Form XObjects.

    This is used only when a catalog has a structure-tree shell but the
    structure reader cannot find any mapped MCRs. Such a file must not be
    stripped blindly if page or Form XObject streams still contain marked
    content IDs.
    """
    visited_forms: set[str] = set()

    def scan_stream(contents: Any, resources_value: Any) -> int:
        if contents is None:
            return 0
        total = 0
        resources = deref(resources_value)
        properties = deref(resources.get("/Properties")) if resources else None
        xobjects = deref(resources.get("/XObject")) if resources else None
        try:
            parsed = ContentStream(contents, reader)
            for operands, operator in parsed.operations:
                if operator == b"BDC" and len(operands) >= 2:
                    props = deref(operands[1])
                    if isinstance(operands[1], NameObject) and properties:
                        props = deref(properties.get(str(operands[1])))
                    if hasattr(props, "get") and props.get("/MCID") is not None:
                        total += 1
                elif operator == b"Do" and operands and xobjects:
                    xobject = deref(xobjects.get(str(operands[0])))
                    if not hasattr(xobject, "get") or str(deref(xobject.get("/Subtype") or "")) != "/Form":
                        continue
                    form_key = object_key(xobject) or f"direct-form:{id(xobject)}"
                    if form_key in visited_forms:
                        continue
                    visited_forms.add(form_key)
                    form_resources = xobject.get("/Resources") or resources
                    total += scan_stream(xobject, form_resources)
        except Exception as exc:
            raise ValueError(
                f"The PDF's marked-content stream could not be inspected safely ({type(exc).__name__}). "
                "No existing structure was removed."
            ) from exc
        return total

    count = 0
    for page in reader.pages:
        count += scan_stream(page.get_contents(), page.get("/Resources"))
    return count


def _remove_form_struct_parents(resources_value: Any, visited: set[str] | None = None) -> None:
    """Remove stale StructParents keys from Form XObjects in an empty-tree copy."""
    visited = visited if visited is not None else set()
    resources = deref(resources_value)
    xobjects = deref(resources.get("/XObject")) if resources else None
    if not xobjects:
        return
    for _name, xobject_ref in xobjects.items():
        xobject = deref(xobject_ref)
        if not hasattr(xobject, "get") or str(deref(xobject.get("/Subtype") or "")) != "/Form":
            continue
        key = object_key(xobject) or f"direct-form:{id(xobject)}"
        if key in visited:
            continue
        visited.add(key)
        xobject.pop(NameObject("/StructParents"), None)
        _remove_form_struct_parents(xobject.get("/Resources") or resources, visited)


def _strip_empty_structure_tree_copy(source: Path, destination: Path) -> dict[str, Any]:
    """Remove an empty/stale structure-tree shell from a working copy only.

    This is allowed only after the caller verifies that the structure reader
    found no mapped MCIDs/OBJRs and that page content streams contain no MCID
    markers. The original upload is never modified.
    """
    reader = PdfReader(str(source), strict=False)
    if reader.is_encrypted:
        raise PermissionError("This PDF is encrypted. Please upload an unlocked PDF.")
    if _count_page_mcid_markers(reader):
        raise ValueError(
            "An incomplete PDF tag structure was detected: page content still contains MCID markers, "
            "but they are not mapped by the structure tree. Please upload the original untagged PDF; "
            "automatic repair of this partial structure is not enabled yet."
        )

    writer = PdfWriter()
    writer.clone_document_from_reader(reader)
    writer.pdf_header = reader.pdf_header or "%PDF-1.7"
    writer._root_object.pop(NameObject("/StructTreeRoot"), None)
    writer._root_object.pop(NameObject("/MarkInfo"), None)
    for page in writer.pages:
        page.pop(NameObject("/StructParents"), None)
        _remove_form_struct_parents(page.get("/Resources"))

    _write_pdf_with_parent_retry(writer, destination)

    visual = _visual_parity(source, destination, render_scale=2.0, max_pages=MAX_PAGES_PER_PDF)
    text = _text_parity(source, destination)
    if visual.get("checked") is not True or visual.get("passed") is not True or text.get("passed") is not True:
        destination.unlink(missing_ok=True)
        raise ValueError(
            "The empty structure-tree shell could not be removed without changing the PDF's appearance or text. "
            "No tagged PDF was generated."
        )
    return {"working_path": destination, "empty_structure_tree_removed": True}


def _publish_existing_tagged_pdf(
    job_dir: Path, source: Path, upload_name: str, structure: dict[str, Any]
) -> dict[str, Any]:
    """Return a validated existing tagged PDF unchanged instead of failing or double-tagging it."""
    audit = structure.get("parent_tree_audit", {})
    if (
        audit.get("orphan_targets")
        or audit.get("orphan_references")
        or (structure.get("mcid_references") and not audit.get("parent_tree_key_count"))
    ):
        raise ValueError(
            "This PDF contains an existing but incomplete or inconsistent tag structure. "
            "It was not changed. Please upload the original untagged PDF so a fresh tagged copy can be generated."
        )
    final_dir = job_dir / "output"
    final_dir.mkdir(parents=True, exist_ok=True)
    output_name = f"{_safe_stem(upload_name)}_TAGGED.pdf"
    final_path = final_dir / output_name
    shutil.copy2(source, final_path)
    check = read_structure(str(final_path))
    if not check.get("is_tagged") or not (check.get("mcid_references") or any(
        int(row.get("object_reference_count") or 0) > 0 for row in check.get("elements", [])
    )):
        final_path.unlink(missing_ok=True)
        raise RuntimeError("The existing PDF tag structure could not be confirmed after copying. No download is available.")
    shutil.rmtree(job_dir / "internal", ignore_errors=True)
    shutil.rmtree(job_dir / "staging", ignore_errors=True)
    return {
        "output_path": final_path,
        "output_filename": output_name,
        "message": "This PDF already contains a usable tag structure. It was kept unchanged and is ready to download; no duplicate tags were added.",
        "already_tagged": True,
    }

def generate_single_tagged_pdf(job_dir: str | Path, upload_path: str | Path, upload_name: str) -> dict[str, Any]:
    """Generate one tagged PDF. Internal QA files are deleted before returning."""
    job_dir = Path(job_dir).resolve()
    upload_path = Path(upload_path).resolve()
    internal_dir = job_dir / "internal"
    staging_dir = job_dir / "staging"
    output_dir = job_dir / "output"
    internal_dir.mkdir(parents=True, exist_ok=True)
    staging_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    preflight = preflight_pdf(upload_path, upload_name, max_pages=MAX_PAGES_PER_PDF)
    working_path = upload_path

    # Do not fail merely because /StructTreeRoot exists. First determine whether
    # it contains real, mapped structural content. If it is already tagged,
    # return that PDF unchanged. If it is only an empty shell, remove that shell
    # from a temporary copy and continue with fresh tagging.
    if preflight.get("has_struct_tree_root"):
        existing_structure = read_structure(str(upload_path))
        existing_mcid_refs = existing_structure.get("mcid_references", [])
        existing_object_refs = sum(
            int(row.get("object_reference_count") or 0) for row in existing_structure.get("elements", [])
        )
        if existing_mcid_refs or existing_object_refs:
            return _publish_existing_tagged_pdf(job_dir, upload_path, upload_name, existing_structure)

        staging_shell = staging_dir / f"{_safe_stem(upload_name)}_without_empty_structure.pdf"
        shell_result = _strip_empty_structure_tree_copy(upload_path, staging_shell)
        working_path = Path(shell_result["working_path"])

    signature_info = preflight.get("signature") or {}
    signed_or_placeholder = bool(
        signature_info.get("has_signature_fields")
        or signature_info.get("has_signed_signatures")
        or signature_info.get("has_ambiguous_signature_values")
        or signature_info.get("signed_signature_names")
        or signature_info.get("ambiguous_signature_names")
    )

    signature_result = {"signature_removed": False, "signature_fields_removed": []}
    if signed_or_placeholder:
        staging_pdf = staging_dir / f"{_safe_stem(upload_name)}_unsigned_working_copy.pdf"
        signature_result = _remove_signature_fields_from_copy(working_path, staging_pdf, signature_info)
        working_path = Path(signature_result["working_path"])

    analysis_dir = internal_dir / "analysis"
    result = analyze_and_preserve_pdf(working_path, analysis_dir, upload_name, max_pages=MAX_PAGES_PER_PDF)
    tagged_source = result.get("tagged_pdf")
    writer_result = result.get("report", {}).get("writer", {})
    if not tagged_source or not Path(tagged_source).is_file():
        message = writer_result.get("note") or writer_result.get("error") or "The tagging engine did not produce a PDF."
        raise RuntimeError(str(message))

    tagged_source = Path(tagged_source)
    generated_structure = read_structure(str(tagged_source))
    audit = generated_structure.get("parent_tree_audit", {})
    if not generated_structure.get("is_tagged"):
        raise RuntimeError("The generated file does not contain a PDF structure tree. No output was published.")
    generated_object_refs = sum(
        int(row.get("object_reference_count") or 0)
        for row in generated_structure.get("elements", [])
    )
    if not generated_structure.get("mcid_references") and generated_object_refs == 0:
        raise RuntimeError("No marked-content or tagged-object references were generated. No output was published.")
    if audit.get("orphan_targets") or audit.get("orphan_references"):
        raise RuntimeError("The generated PDF contains unresolved ParentTree references. No output was published.")

    output_name = f"{_safe_stem(upload_name)}_TAGGED.pdf"
    final_path = output_dir / output_name
    shutil.copy2(tagged_source, final_path)

    # Final verification on the exact file that will be downloaded.
    final_structure = read_structure(str(final_path))
    if not final_structure.get("is_tagged") or final_structure.get("parent_tree_audit", {}).get("orphan_targets") or final_structure.get("parent_tree_audit", {}).get("orphan_references"):
        final_path.unlink(missing_ok=True)
        raise RuntimeError("Final PDF validation failed. No download is available.")

    # Only the PDF is retained for the user-facing download. JSON/CSV QA files,
    # temporary sources and intermediate copies are removed.
    shutil.rmtree(internal_dir, ignore_errors=True)
    shutil.rmtree(staging_dir, ignore_errors=True)

    message = "Your tagged PDF is ready to download."
    writer_warnings = writer_result.get("warnings") or []
    scanned_image_warnings = [
        warning for warning in writer_warnings
        if "full-page scanned image" in str(warning).casefold()
    ]
    if scanned_image_warnings:
        message += (
            " This PDF contains full-page scanned images represented by Figure tags. "
            "Visual marks inside those scans are not yet separate Span tags; OCR/region segmentation "
            "and meaningful Figure descriptions are still required for full accessibility review."
        )
    if 'shell_result' in locals() and shell_result.get("empty_structure_tree_removed"):
        message += " An empty structure-tree shell was removed from a temporary copy before tagging."
    if signature_result.get("signed_signature_removed"):
        message += " The original digital signature was not carried into the new PDF; your uploaded source was not changed."
    elif signature_result.get("signature_removed"):
        message += " An empty signature placeholder was removed from the new PDF; your uploaded source was not changed."

    return {"output_path": final_path, "output_filename": output_name, "message": message}
