from __future__ import annotations

from typing import Any, Callable

from pypdf.generic import DictionaryObject, NameObject


def create_document_root(
    writer: Any,
    add_object: Callable[[Any, Any], Any],
    new_struct_elem: Callable[..., Any],
    dereference: Callable[[Any], Any],
) -> tuple[Any, Any]:
    """Create the PDF StructTreeRoot and its Document element."""
    root_ref = add_object(writer, DictionaryObject({NameObject("/Type"): NameObject("/StructTreeRoot")}))
    document_ref = new_struct_elem(writer, "Document", root_ref)
    dereference(root_ref)[NameObject("/K")] = document_ref
    return root_ref, document_ref
