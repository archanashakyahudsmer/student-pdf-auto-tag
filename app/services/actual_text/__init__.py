"""ActualText detection subpackage (ported incrementally from v3.10.13)."""
from .color_family import classify_red_pink, is_red_or_pink, rgb_from_color
from .detector import detect_page_actual_text_proposals
from .enclosures import detect_page_enclosure_proposals
from .tick_cross import detect_page_tick_cross_proposals

__all__ = ["classify_red_pink", "is_red_or_pink", "rgb_from_color", "detect_page_actual_text_proposals", "detect_page_enclosure_proposals", "detect_page_tick_cross_proposals"]
