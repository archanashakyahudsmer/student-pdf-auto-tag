"""Shared red/pink colour-family classification for PDF content.

Ported from Actual Text Tagger v3.10.13.  PyMuPDF text-trace and drawing
colours are classified by hue/chroma rather than a single worksheet-specific
hex value.
"""
from __future__ import annotations

import colorsys
from typing import Any

RED_HUE_START = 345.0
RED_HUE_END = 18.0
PINK_HUE_START = 295.0
PINK_HUE_END = 345.0
MIN_SATURATION = 0.035
MIN_VALUE = 0.10
MIN_RGB_CHROMA = 10


def rgb_from_color(value: Any) -> tuple[int, int, int] | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        if 0 <= value <= 0xFFFFFF:
            return ((value >> 16) & 255, (value >> 8) & 255, value & 255)
        return None
    if isinstance(value, str):
        raw = value.strip().removeprefix('#')
        if len(raw) == 6:
            try:
                return tuple(int(raw[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]
            except ValueError:
                return None
        return None
    if isinstance(value, (tuple, list)) and len(value) >= 3:
        try:
            channels = tuple(float(channel) for channel in value[:3])
        except (TypeError, ValueError, OverflowError):
            return None
        if not all(0.0 <= channel <= 255.0 for channel in channels):
            return None
        if all(0.0 <= channel <= 1.0 for channel in channels):
            return tuple(max(0, min(255, round(channel * 255))) for channel in channels)  # type: ignore[return-value]
        return tuple(max(0, min(255, round(channel))) for channel in channels)  # type: ignore[return-value]
    return None


def classify_red_pink(value: Any) -> str | None:
    rgb = rgb_from_color(value)
    if rgb is None:
        return None
    red, green, blue = (channel / 255.0 for channel in rgb)
    hue, saturation, brightness = colorsys.rgb_to_hsv(red, green, blue)
    hue_degrees = (hue * 360.0) % 360.0
    if saturation < MIN_SATURATION or brightness < MIN_VALUE or max(rgb) - min(rgb) < MIN_RGB_CHROMA:
        return None
    if hue_degrees >= RED_HUE_START or hue_degrees <= RED_HUE_END:
        if saturation < 0.55 and brightness > 0.70:
            return "pink"
        return "red"
    if PINK_HUE_START <= hue_degrees < PINK_HUE_END:
        return "pink"
    return None


def is_red_or_pink(value: Any) -> bool:
    return classify_red_pink(value) is not None
