"""Deterministic local font discovery and annotation resolution."""

from .dxf_text import decode_dxf_text, dxf_text_issues, visible_dxf_text
from .inventory import build_font_search_roots, discover_fonts
from .metrics import measure_text_width_mm
from .models import (
    FontFace,
    FontInventory,
    FontPolicy,
    ResolvedFont,
    ResolvedFontRun,
    load_font_policy,
    resolve_font_policy_path,
)
from .resolve import MissingGlyphError, resolve_font
from .style_map import build_auto_style_font_map, build_auto_style_font_map_for_doc

__all__ = [
    "FontFace",
    "FontInventory",
    "FontPolicy",
    "load_font_policy",
    "resolve_font_policy_path",
    "MissingGlyphError",
    "ResolvedFont",
    "ResolvedFontRun",
    "build_auto_style_font_map",
    "build_auto_style_font_map_for_doc",
    "build_font_search_roots",
    "decode_dxf_text",
    "discover_fonts",
    "dxf_text_issues",
    "measure_text_width_mm",
    "resolve_font",
    "visible_dxf_text",
]
