from __future__ import annotations

from typing import Any, Callable

from pypdf.generic import NameObject


def create_section(
    writer: Any,
    document_ref: Any,
    new_struct_elem: Callable[..., Any],
    dereference: Callable[[Any], Any],
) -> Any:
    """Create the top-level Sect and attach it beneath Document."""
    section_ref = new_struct_elem(writer, "Sect", document_ref)
    dereference(document_ref)[NameObject("/K")] = section_ref
    return section_ref
