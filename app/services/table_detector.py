"""Backward-compatible imports for the modular table tag rule.

New code should import from app.services.tag_rules.table.
"""
from .tag_rules.table import (
    _cell_role,
    _first_column_behaves_as_row_header,
    _table_is_semantic_candidate,
    detect_page_table_proposals,
    nest_content_proposals_in_table_cells,
)

__all__ = [
    "detect_page_table_proposals",
    "nest_content_proposals_in_table_cells",
]
