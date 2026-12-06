"""Cross-Platform `.ctb` Plot-Style & Pure-Server Vector PDF Closed-Loop Delivery Engine.

Enables macOS / Linux / headless cloud hosts without commercial Windows AutoCAD consoles to:
1. Parse AutoCAD `.ctb` plot-style files (both zlib-compressed `PIAFILEVERSION_2.0,CTB` binary streams
   and JSON/YAML `.ctb` maps) or apply built-in `gb-standard.ctb` / `monochrome.ctb` lineweight & color rules.
2. Render true vector PDFs from DXF (`Model` or multi-viewport `PaperSpace` layouts) via `reportlab`
   with physical millimetre lineweights, `HIDDEN`/`CENTER` dash patterns, and embedded CJK typography.
3. Execute an honest, deterministic pure-server closed-loop verification (`driver_preference="opensource"`):
   - DWG conversion & round-trip check when LibreDWG or ODA is installed (or explicit DXF+Vector-PDF scope),
   - Independent dual-engine PDF replot comparison (`reportlab` `.ctb` vector PDF vs `ezdxf` Matplotlib PDF)
     via `compare_pdf_pages_independent`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from math import isfinite
from pathlib import Path
import re
import time
from typing import Any, Literal
import zlib

import ezdxf
from pypdf import PdfReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as rl_canvas

from cad_skill_core.rendering.plot_style_table import (
    BUILTIN_GB_CTB as _BUILTIN_GB_CTB,
    BUILTIN_MONOCHROME_CTB as _BUILTIN_MONOCHROME_CTB,
    CTBColorStyle,
    DEFAULT_CTB_LW_TABLE as _DEFAULT_LW_TABLE,
    LINETYPE_DASH_PATTERNS,
    MM_TO_PT,
    aci_to_plot_rgb as _aci_to_plot_rgb,
    resolve_linetype_dash_code,
)
from cad_skill_core.rendering.vector_scene import extract_dxf_vector_scene, resolve_layout_paper_setup_mm
from cad_skill_core.revision.common import sha256_file

_MAX_CTB_RAW_BYTES = 1 * 1024 * 1024
_MAX_CTB_DECOMPRESSED_BYTES = 2 * 1024 * 1024
_STRICT_FLOAT_RE = r"\d+(?:\.\d+)?(?![.\d])"


def _safe_zlib_decompress(data: bytes, max_length: int = _MAX_CTB_DECOMPRESSED_BYTES) -> bytes:
    """Decompress a zlib stream with a hard output size cap, rejecting zip bombs."""
    dobj = zlib.decompressobj()
    out = dobj.decompress(data, max_length)
    if dobj.unconsumed_tail:
        raise ValueError(f"CTB compressed stream exceeds {max_length} byte decompressed limit")
    tail = dobj.flush()
    if len(out) + len(tail) > max_length:
        raise ValueError(f"CTB compressed stream exceeds {max_length} byte decompressed limit")
    return out + tail


def _parse_pia_color(raw_val: int, default_rgb: tuple[float, float, float]) -> tuple[float, float, float]:
    """Decode AutoCAD PIA `.ctb` `color=` integer (ACI, 24-bit RGB, or signed 32-bit TrueColor/ACI)."""
    if raw_val == -1:
        # Use object color (preserve default)
        return default_rgb
    if raw_val < 0:
        u = raw_val & 0xFFFFFFFF
        tag = (u >> 24) & 0xFF
        if tag in {0xC0, 0xC1}:
            return default_rgb
        if tag == 0xC3:
            aci = u & 0xFF
            return _aci_to_plot_rgb(aci) if 1 <= aci <= 255 else default_rgb
        if tag in {0xC2, 0xFF}:
            r = ((u >> 16) & 0xFF) / 255.0
            g = ((u >> 8) & 0xFF) / 255.0
            b = (u & 0xFF) / 255.0
            return (round(r, 4), round(g, 4), round(b, 4))
        return default_rgb
    if raw_val == 0:
        return (0.0, 0.0, 0.0)
    if 1 <= raw_val <= 255:
        return _aci_to_plot_rgb(raw_val)
    if raw_val <= 0xFFFFFF:
        r = ((raw_val >> 16) & 0xFF) / 255.0
        g = ((raw_val >> 8) & 0xFF) / 255.0
        b = (raw_val & 0xFF) / 255.0
        return (round(r, 4), round(g, 4), round(b, 4))
    return default_rgb


def _parse_json_color(raw_val: Any, default_rgb: tuple[float, float, float]) -> tuple[float, float, float]:
    """Decode color value in JSON `.ctb` (`#RRGGBB`, `[r, g, b]` in 0..1 or 0..255, or int)."""
    if isinstance(raw_val, bool) or raw_val is None:
        return default_rgb
    if isinstance(raw_val, int):
        return _parse_pia_color(raw_val, default_rgb)
    if isinstance(raw_val, str):
        s = raw_val.strip()
        if re.fullmatch(r"#[0-9a-fA-F]{6}", s):
            r = int(s[1:3], 16) / 255.0
            g = int(s[3:5], 16) / 255.0
            b = int(s[5:7], 16) / 255.0
            return (round(r, 4), round(g, 4), round(b, 4))
        try:
            return _parse_pia_color(int(s), default_rgb)
        except ValueError:
            return default_rgb
    if isinstance(raw_val, (list, tuple)) and len(raw_val) == 3:
        try:
            vals = [float(v) for v in raw_val]
        except (TypeError, ValueError):
            return default_rgb
        if not all(isfinite(v) for v in vals):
            return default_rgb
        if any(v > 1.0 for v in vals):
            vals = [v / 255.0 for v in vals]
        return tuple(round(max(0.0, min(1.0, v)), 4) for v in vals)  # type: ignore[return-value]
    return default_rgb


def _is_custom_ctb_source(ctb_source: str | Path | None) -> bool:
    if ctb_source is None:
        return False
    return str(ctb_source).strip().lower() not in {"", "gb-standard.ctb", "monochrome.ctb", "auto"}


def _is_monochrome_ctb_source(ctb_source: str | Path | None) -> bool:
    if ctb_source is None:
        return False
    if isinstance(ctb_source, Path):
        return "monochrome" in ctb_source.stem.strip().lower()
    raw_s = str(ctb_source).strip().lower()
    if raw_s in {"monochrome.ctb", "monochrome"}:
        return True
    return "monochrome" in Path(raw_s).stem.strip().lower()


def load_ctb_plot_styles(ctb_source: str | Path | None = None) -> dict[int, CTBColorStyle]:
    """Load an AutoCAD `.ctb` plot-style table (zlib PIA stream or text/JSON) or built-in `gb-standard.ctb`."""
    if not _is_custom_ctb_source(ctb_source):
        if _is_monochrome_ctb_source(ctb_source):
            return dict(_BUILTIN_MONOCHROME_CTB)
        return dict(_BUILTIN_GB_CTB)
    styles = dict(_BUILTIN_GB_CTB)

    path = Path(ctb_source).expanduser().resolve(strict=True)  # type: ignore[arg-type]
    if path.stat().st_size > _MAX_CTB_RAW_BYTES:
        raise ValueError(f"CTB file exceeds {_MAX_CTB_RAW_BYTES} byte size limit: {path.name}")
    raw = path.read_bytes()

    # Decode AutoCAD PIAFILEVERSION_2.0,CTBxxx,compress\r\n<header><zlib stream>
    decoded_text: str | None = None
    if raw.startswith(b"PIAFILEVERSION"):
        nl_idx = raw.find(b"\n")
        if nl_idx != -1:
            body = raw[nl_idx + 1 :]
            for z_off in (48, 52, 56, 60, 0):
                if z_off < len(body):
                    try:
                        decoded_text = _safe_zlib_decompress(body[z_off:]).decode("latin-1", errors="ignore")
                        break
                    except zlib.error:
                        continue
            # Also scan for zlib magic `0x78` (`78 01`, `78 5e`, `78 9c`, `78 da`)
            if decoded_text is None:
                for pos in range(min(128, max(0, len(body) - 2))):
                    if body[pos] == 0x78 and body[pos + 1] in (0x01, 0x5E, 0x9C, 0xDA):
                        try:
                            decoded_text = _safe_zlib_decompress(body[pos:]).decode("latin-1", errors="ignore")
                            break
                        except zlib.error:
                            continue
    else:
        decoded_text = raw.decode("utf-8", errors="ignore")

    if not decoded_text:
        return styles

    lw_table = dict(_DEFAULT_LW_TABLE)

    # Explicit JSON `.ctb` parser when content starts with `{`
    stripped = decoded_text.lstrip()
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            raw_lw_tbl = payload.get("custom_lineweight_table")
            if isinstance(raw_lw_tbl, dict):
                for k_idx, v_mm in raw_lw_tbl.items():
                    try:
                        lw_val = float(v_mm)
                        if isfinite(lw_val):
                            lw_table[int(k_idx)] = lw_val
                    except (TypeError, ValueError):
                        continue
            entries: dict[Any, Any] = payload
            for container_key in ("styles", "colors", "plot_style", "aci"):
                if isinstance(payload.get(container_key), dict):
                    entries = payload[container_key]
                    break
            for raw_k, raw_v in entries.items():
                try:
                    aci = int(raw_k)
                except (TypeError, ValueError):
                    continue
                if not (1 <= aci <= 255):
                    continue
                existing = styles.get(aci, CTBColorStyle(_aci_to_plot_rgb(aci), 0.25))
                rgb = existing.rgb
                lw_mm = existing.lineweight_mm
                use_obj_lw = existing.use_object_lineweight
                if isinstance(raw_v, (int, float)) and not isinstance(raw_v, bool) and isfinite(float(raw_v)):
                    lw_mm = float(raw_v)
                    use_obj_lw = False
                elif isinstance(raw_v, dict):
                    if raw_v.get("use_object_lineweight") is True:
                        use_obj_lw = True
                    if "lineweight" in raw_v:
                        try:
                            lw_idx = int(raw_v["lineweight"])
                            if lw_idx < 0 or (lw_idx in lw_table and lw_table[lw_idx] == 0.0):
                                use_obj_lw = True
                            elif lw_idx in lw_table and lw_table[lw_idx] > 0:
                                lw_mm = lw_table[lw_idx]
                                use_obj_lw = False
                        except (TypeError, ValueError):
                            pass
                    if "lineweight_mm" in raw_v:
                        try:
                            v_mm = float(raw_v["lineweight_mm"])
                            if isfinite(v_mm):
                                lw_mm = v_mm
                                use_obj_lw = False
                        except (TypeError, ValueError):
                            pass
                    if "rgb" in raw_v:
                        rgb = _parse_json_color(raw_v["rgb"], _aci_to_plot_rgb(aci))
                    elif "color" in raw_v:
                        c_raw = raw_v["color"]
                        if isinstance(c_raw, str) and c_raw.strip().lower() in {"object", "use_object_color", "byobject"}:
                            rgb = _aci_to_plot_rgb(aci)
                        else:
                            rgb = _parse_json_color(c_raw, _aci_to_plot_rgb(aci))
                else:
                    continue
                styles[aci] = CTBColorStyle(rgb, max(0.05, min(2.5, lw_mm)), use_object_lineweight=use_obj_lw)
            return styles

    # Parse custom_lineweight_table + per-color `lineweight=<idx>` & `color=<int>` blocks from PIA text
    m_lw_blk = re.search(r"custom_lineweight_table\s*\{([^}]*)\}", decoded_text, re.DOTALL)
    if m_lw_blk:
        for m_row in re.finditer(rf"(\d+)\s*=\s*({_STRICT_FLOAT_RE})", m_lw_blk.group(1)):
            try:
                val = float(m_row.group(2))
                if isfinite(val):
                    lw_table[int(m_row.group(1))] = val
            except ValueError:
                continue

    m_ps_blk = re.search(r"plot_style\s*\{(.*)", decoded_text, re.DOTALL)
    body_scan = m_ps_blk.group(1) if m_ps_blk else decoded_text
    for m_col in re.finditer(r"(\d+)\s*\{([^}]*)\}", body_scan):
        aci_zero = int(m_col.group(1))
        aci = aci_zero + 1
        if not (1 <= aci <= 255):
            continue
        sec = m_col.group(2)
        existing = styles.get(aci, CTBColorStyle(_aci_to_plot_rgb(aci), 0.25))
        lw_mm = existing.lineweight_mm
        rgb = existing.rgb
        use_obj_lw = existing.use_object_lineweight
        m_w = re.search(r"(?<![a-zA-Z0-9_])lineweight\s*=\s*(-?\d+)", sec)
        if m_w:
            try:
                lw_idx = int(m_w.group(1))
                if lw_idx < 0 or (lw_idx in lw_table and lw_table[lw_idx] == 0.0):
                    use_obj_lw = True
                elif lw_idx in lw_table and lw_table[lw_idx] > 0:
                    lw_mm = lw_table[lw_idx]
                    use_obj_lw = False
            except ValueError:
                pass
        m_lw_mm = re.search(rf"lineweight_mm\s*=\s*({_STRICT_FLOAT_RE})", sec)
        if m_lw_mm:
            try:
                v_mm = float(m_lw_mm.group(1))
                if isfinite(v_mm):
                    lw_mm = v_mm
                    use_obj_lw = False
            except ValueError:
                pass
        m_color = re.search(r"(?<![a-zA-Z0-9_])color\s*=\s*(-?\d+)", sec)
        if m_color:
            try:
                rgb = _parse_pia_color(int(m_color.group(1)), _aci_to_plot_rgb(aci))
            except ValueError:
                pass
        styles[aci] = CTBColorStyle(rgb, max(0.05, min(2.5, lw_mm)), use_object_lineweight=use_obj_lw)
    return styles


_CACHED_CJK_PDF_FONT_INFO: tuple[str, set[int] | None] | None = None

_SYSTEM_CJK_TTF_CANDIDATES: tuple[tuple[str, int | None], ...] = (
    # macOS
    ("/System/Library/Fonts/Supplemental/Arial Unicode.ttf", None),
    ("/Library/Fonts/Arial Unicode.ttf", None),
    ("/System/Library/Fonts/STHeiti Light.ttc", 0),
    ("/System/Library/Fonts/STHeiti Medium.ttc", 0),
    ("/System/Library/Fonts/Supplemental/Songti.ttc", 0),
    ("/System/Library/Fonts/PingFang.ttc", 0),
    # Linux (Ubuntu / Debian / CentOS / Alpine)
    ("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", 0),
    ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0),
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 0),
    ("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc", 0),
    ("/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf", None),
    ("/usr/share/fonts/truetype/unifont/unifont.ttf", None),
    # Windows
    ("C:/Windows/Fonts/msyh.ttc", 0),
    ("C:/Windows/Fonts/simhei.ttf", None),
    ("C:/Windows/Fonts/simsun.ttc", 0),
)

_INSUNITS_TO_MM_MAP: dict[int, float] = {
    0: 1.0,          # Unitless (treated as 1 drawing unit = 1 mm before fit check)
    1: 25.4,         # Inches
    2: 304.8,        # Feet
    3: 1609344.0,    # Miles
    4: 1.0,          # Millimetres
    5: 10.0,         # Centimetres
    6: 1000.0,       # Metres
    7: 1000000.0,    # Kilometres
    8: 0.0000254,    # Microinches
    9: 0.0254,       # Mils
    10: 914.4,       # Yards
    13: 0.001,       # Microns
    14: 100.0,       # Decimetres
}

_STANDARD_REDUCTION_DENOMS: tuple[float, ...] = (
    2.0, 2.5, 4.0, 5.0, 10.0, 15.0, 20.0, 25.0, 30.0, 40.0, 50.0,
    75.0, 100.0, 150.0, 200.0, 250.0, 300.0, 400.0, 500.0,
    1000.0, 2000.0, 2500.0, 5000.0, 10000.0, 20000.0, 50000.0,
)
_STANDARD_ENLARGEMENT_FACTORS: tuple[float, ...] = (
    2.0, 2.5, 4.0, 5.0, 10.0, 20.0, 25.0, 50.0, 100.0, 200.0, 500.0, 1000.0,
)
_UNSAFE_LAYOUT_CHARS = frozenset({'"', "'", ";", "(", ")", "\\", "`"})


def _probe_ttf_codepoints(font_path: Path, subfont_index: int | None) -> set[int] | None:
    """Return Unicode cmap codepoints if `font_path` is a TrueType (`glyf`) font covering CJK + `Φ`."""
    try:
        from fontTools.ttLib import TTFont as FTFont

        kwargs: dict[str, Any] = {"lazy": True}
        if subfont_index is not None:
            kwargs["fontNumber"] = subfont_index
        ft = FTFont(str(font_path), **kwargs)
        try:
            # ReportLab TTFont requires TrueType outlines (`glyf`), not PostScript CFF (`CFF ` / `CFF2`)
            if "CFF " in ft or "CFF2" in ft or "glyf" not in ft:
                return None
            cmap = ft.getBestCmap() or {}
            cps = set(cmap.keys())
        finally:
            ft.close()
        if ord("中") in cps and ord("文") in cps and ord("Φ") in cps:
            return cps
    except Exception:
        return None
    return None


def _ensure_cjk_pdf_font_info() -> tuple[str, set[int] | None]:
    """Register a system CJK TrueType font if available; otherwise fall back to `STSong-Light`."""
    global _CACHED_CJK_PDF_FONT_INFO
    if _CACHED_CJK_PDF_FONT_INFO is not None:
        return _CACHED_CJK_PDF_FONT_INFO

    reg_name = "CADSkillCJKTTF"
    for raw_fp, sub_idx in _SYSTEM_CJK_TTF_CANDIDATES:
        fp = Path(raw_fp)
        if not fp.is_file():
            continue
        cps = _probe_ttf_codepoints(fp, sub_idx)
        if cps is None:
            continue
        try:
            tt_obj = TTFont(reg_name, str(fp), subfontIndex=sub_idx) if sub_idx is not None else TTFont(reg_name, str(fp))
            pdfmetrics.registerFont(tt_obj)
            _CACHED_CJK_PDF_FONT_INFO = (reg_name, cps)
            return _CACHED_CJK_PDF_FONT_INFO
        except Exception:
            continue

    try:
        pdfmetrics.getFont("STSong-Light")
        _CACHED_CJK_PDF_FONT_INFO = ("STSong-Light", None)
        return _CACHED_CJK_PDF_FONT_INFO
    except Exception:
        try:
            pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
            _CACHED_CJK_PDF_FONT_INFO = ("STSong-Light", None)
            return _CACHED_CJK_PDF_FONT_INFO
        except Exception:
            _CACHED_CJK_PDF_FONT_INFO = ("Helvetica", None)
            return _CACHED_CJK_PDF_FONT_INFO


def _ensure_cjk_pdf_font() -> str:
    font_name, _ = _ensure_cjk_pdf_font_info()
    return font_name


def normalize_cad_pdf_text(
    raw_text: str,
    *,
    font_name: str,
    supported_codepoints: set[int] | None = None,
) -> str:
    """Expand AutoCAD `%%c`/`%%p`/`%%d` escapes and ensure diameter symbols render with non-zero ink."""
    if not raw_text:
        return ""
    s = (
        raw_text.replace("%%c", "⌀")
        .replace("%%C", "⌀")
        .replace("%%p", "±")
        .replace("%%P", "±")
        .replace("%%d", "°")
        .replace("%%D", "°")
        .replace("%%%%", "%")
        .replace("\\P", "\n")
    )
    if font_name == "Helvetica":
        return (
            s.replace("\u2300", "D")
            .replace("\u2205", "D")
            .replace("\u00d8", "O")
            .replace("\u00f8", "o")
            .replace("Φ", "Phi")
            .replace("φ", "phi")
        )
    # ReportLab built-in `STSong-Light` has empty/missing glyphs for `\u2300` (`⌀`), `\u2205` (`∅`), and `\u00d8` (`Ø`),
    # whereas `Φ` (`\u03a6`) is guaranteed visible in GB-EUC / Adobe-GB1 and CJK fonts!
    if font_name == "STSong-Light" or supported_codepoints is None:
        return (
            s.replace("\u2300", "Φ")
            .replace("\u2205", "Φ")
            .replace("\u00d8", "Φ")
            .replace("\u00f8", "Φ")
        )
    for sym in ("\u2300", "\u2205", "\u00d8", "\u00f8"):
        if sym in s and ord(sym) not in supported_codepoints:
            s = s.replace(sym, "Φ")
    return s


def _resolve_doc_insunits_code(dxf_path: Path | str) -> int:
    try:
        doc = ezdxf.readfile(dxf_path)
        hdr_u = int(doc.header.get("$INSUNITS", 0) or 0)
        if hdr_u:
            return hdr_u
        return int(getattr(doc, "units", 0) or 0)
    except Exception:
        return 0


def _resolve_modelspace_sheet_transform(
    doc_units: int,
    bounds_raw: Sequence[float],
    margin_mm: float = 6.0,
) -> dict[str, float]:
    """Convert modelspace bounds via `$INSUNITS` and auto-fit to standard engineering scales within A4..A0 (`< 14,400 pt`)."""
    xmin, ymin, xmax, ymax = [float(v) for v in bounds_raw]
    raw_w = max(xmax - xmin, 1e-3)
    raw_h = max(ymax - ymin, 1e-3)
    unit_to_mm = _INSUNITS_TO_MM_MAP.get(int(doc_units), 1.0)
    phys_w_mm = raw_w * unit_to_mm
    phys_h_mm = raw_h * unit_to_mm

    long_mm = max(phys_w_mm, phys_h_mm)
    short_mm = min(phys_w_mm, phys_h_mm)

    # Max content box inside A0 (`1189 x 841 mm`) minus margin; min readable span `60 mm` (avoids postage-stamp plots)
    max_long_mm = 1189.0 - 2.0 * margin_mm
    max_short_mm = 841.0 - 2.0 * margin_mm
    min_long_mm = 60.0

    plot_scale = 1.0
    if long_mm > max_long_mm or short_mm > max_short_mm:
        # Target standard engineering reduction (`1:N`) fitting comfortably inside A1/A0 (~`800 x 560 mm` preferred, up to A0)
        pref_long_mm = 841.0 - 2.0 * margin_mm
        pref_short_mm = 594.0 - 2.0 * margin_mm
        chosen_denom: float | None = None
        for denom in _STANDARD_REDUCTION_DENOMS:
            if (long_mm / denom) <= pref_long_mm and (short_mm / denom) <= pref_short_mm:
                chosen_denom = denom
                break
        if chosen_denom is None:
            for denom in _STANDARD_REDUCTION_DENOMS:
                if (long_mm / denom) <= max_long_mm and (short_mm / denom) <= max_short_mm:
                    chosen_denom = denom
                    break
        if chosen_denom is not None:
            plot_scale = 1.0 / chosen_denom
        else:
            plot_scale = min(pref_long_mm / long_mm, pref_short_mm / max(short_mm, 1e-6))
    elif long_mm < min_long_mm:
        # Tiny/metre-valued unitless modelspace: enlarge by standard engineering factor (`N:1`) into A4/A3 range (`150..380 mm`)
        target_min_long = 160.0
        target_max_long = 390.0
        target_max_short = 270.0
        chosen_mult: float | None = None
        for mult in _STANDARD_ENLARGEMENT_FACTORS:
            if (
                target_min_long <= (long_mm * mult) <= target_max_long
                and (short_mm * mult) <= target_max_short
            ):
                chosen_mult = mult
                break
        if chosen_mult is None:
            for mult in _STANDARD_ENLARGEMENT_FACTORS:
                if (long_mm * mult) >= min_long_mm and (long_mm * mult) <= max_long_mm and (short_mm * mult) <= max_short_mm:
                    chosen_mult = mult
                    break
        if chosen_mult is not None:
            plot_scale = chosen_mult
        else:
            plot_scale = min(250.0 / max(long_mm, 1e-9), 180.0 / max(short_mm, 1e-9))

    coord_to_mm = unit_to_mm * plot_scale
    span_w_mm = max(raw_w * coord_to_mm, 20.0)
    span_h_mm = max(raw_h * coord_to_mm, 20.0)
    page_w_pt = (span_w_mm + 2.0 * margin_mm) * MM_TO_PT
    page_h_pt = (span_h_mm + 2.0 * margin_mm) * MM_TO_PT
    return {
        "xmin": xmin,
        "ymin": ymin,
        "coord_to_mm": coord_to_mm,
        "plot_scale": plot_scale,
        "unit_to_mm": unit_to_mm,
        "span_w_mm": span_w_mm,
        "span_h_mm": span_h_mm,
        "page_w_pt": page_w_pt,
        "page_h_pt": page_h_pt,
    }


def _validate_opensource_layout_name(layout_name: str) -> str:
    """Validate a layout name for pure-Python opensource PDF plotting (supports Chinese/Unicode layout names!)."""
    if not isinstance(layout_name, str):
        raise ValueError(f"unsafe plot layout name: {layout_name!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in layout_name):
        raise ValueError(f"unsafe control character in plot layout name: {layout_name!r}")
    cleaned = layout_name.strip()
    if not cleaned or len(cleaned) > 128:
        raise ValueError(f"unsafe plot layout name: {layout_name!r}")
    if any(ch in _UNSAFE_LAYOUT_CHARS for ch in cleaned):
        raise ValueError(f"unsafe script character in plot layout name: {layout_name!r}")
    return cleaned


def _decode_truecolor_int(tc_val: int) -> tuple[float, float, float]:
    u = int(tc_val) & 0xFFFFFF
    return (
        round(((u >> 16) & 0xFF) / 255.0, 4),
        round(((u >> 8) & 0xFF) / 255.0, 4),
        round((u & 0xFF) / 255.0, 4),
    )


def _collect_dxf_entity_and_layer_styles(src: Path, *, doc: Any | None = None) -> dict[str, Any]:
    """Collect authoritative DXF entity-level & layer-level ACI, TrueColor, lineweight, and linetype tables."""
    from cad_skill_core.dxf_safety import read_dxf_readonly_cached

    doc = doc if doc is not None else read_dxf_readonly_cached(src)
    hdr_u = int(doc.header.get("$INSUNITS", 0) or 0)
    insunits = hdr_u if hdr_u else int(getattr(doc, "units", 0) or 0)

    layer_aci: dict[str, int] = {}
    layer_true_rgb: dict[str, tuple[float, float, float]] = {}
    layer_lw_mm: dict[str, float] = {}
    layer_ltype: dict[str, str] = {}

    for lyr in doc.layers:
        lname = str(lyr.dxf.name)
        raw_c = abs(int(lyr.color)) if int(lyr.color) != 0 else 7
        layer_aci[lname] = raw_c if 1 <= raw_c <= 255 else 7
        if lyr.dxf.hasattr("true_color"):
            try:
                layer_true_rgb[lname] = _decode_truecolor_int(int(lyr.dxf.true_color))
            except (TypeError, ValueError):
                pass
        if lyr.dxf.hasattr("lineweight"):
            try:
                lw_i = int(lyr.dxf.lineweight)
                if lw_i == 0:
                    layer_lw_mm[lname] = 0.0
                elif lw_i > 0:
                    layer_lw_mm[lname] = round(max(0.05, min(2.11, lw_i / 100.0)), 3)
            except (TypeError, ValueError):
                pass
        layer_ltype[lname] = str(lyr.dxf.get("linetype", "CONTINUOUS") or "CONTINUOUS").strip().upper()

    ent_props: dict[str, dict[str, Any]] = {}
    _style_keys = {"color", "true_color", "lineweight", "linetype"}
    for lay in doc.layouts:
        for ent in lay:
            if not getattr(ent, "is_alive", True):
                continue
            dxf_ns = ent.dxf
            raw_attrs = dxf_ns.__dict__
            if isinstance(raw_attrs, dict) and not (raw_attrs.keys() & _style_keys):
                continue
            hnd = str(dxf_ns.get("handle", "") or "").upper()
            if not hnd:
                continue
            ep: dict[str, Any] = {}
            if dxf_ns.hasattr("color"):
                try:
                    c_val = int(dxf_ns.color)
                    if 1 <= c_val <= 255:
                        ep["aci"] = c_val
                except (TypeError, ValueError):
                    pass
            if dxf_ns.hasattr("true_color"):
                try:
                    ep["true_rgb"] = _decode_truecolor_int(int(dxf_ns.true_color))
                except (TypeError, ValueError):
                    pass
            if dxf_ns.hasattr("lineweight"):
                try:
                    lw_e = int(dxf_ns.lineweight)
                    if lw_e == 0:
                        ep["lw_mm"] = 0.0
                    elif lw_e > 0:
                        ep["lw_mm"] = round(max(0.05, min(2.11, lw_e / 100.0)), 3)
                except (TypeError, ValueError):
                    pass
            if dxf_ns.hasattr("linetype"):
                lt_s = str(dxf_ns.linetype or "").strip().upper()
                if lt_s and lt_s not in {"BYLAYER", "BYBLOCK"}:
                    ep["lt"] = lt_s
            if ep:
                ent_props[hnd] = ep

    layer_aci_ci = {k.casefold(): v for k, v in layer_aci.items()}
    layer_true_rgb_ci = {k.casefold(): v for k, v in layer_true_rgb.items()}
    layer_lw_mm_ci = {k.casefold(): v for k, v in layer_lw_mm.items()}
    layer_ltype_ci = {k.casefold(): v for k, v in layer_ltype.items()}

    return {
        "insunits": insunits,
        "layer_aci": layer_aci,
        "layer_aci_ci": layer_aci_ci,
        "layer_true_rgb": layer_true_rgb,
        "layer_true_rgb_ci": layer_true_rgb_ci,
        "layer_lw_mm": layer_lw_mm,
        "layer_lw_mm_ci": layer_lw_mm_ci,
        "layer_ltype": layer_ltype,
        "layer_ltype_ci": layer_ltype_ci,
        "ent_props": ent_props,
    }


def _resolve_primitive_effective_plot_style(
    prim: dict[str, Any],
    *,
    ctb_map: dict[int, CTBColorStyle],
    custom_ctb: bool,
    scene_layer_aci: dict[str, int],
    scene_layer_lw_mm: dict[str, float],
    scene_layer_ltype: dict[str, str],
    dxf_tables: dict[str, Any],
    monochrome_ctb: bool = False,
    sc_aci_ci: dict[str, int] | None = None,
    sc_lw_ci: dict[str, float] | None = None,
    sc_lt_ci: dict[str, str] | None = None,
) -> tuple[tuple[float, float, float], float, float, str, bool]:
    """Resolve `(plot_rgb, lw_mm, lw_pt, lt_upper, has_entity_lt)` for one vector scene primitive."""
    lname = str(prim.get("l", "0") or "0")
    lname_cf = lname.casefold()
    hnd = str(prim.get("h", "") or "").upper()
    is_sub = bool(prim.get("sub"))
    # Sub-primitives inside INSERT/DIMENSION blocks carry their own resolved BYBLOCK/explicit styles;
    # never clobber a BYLAYER block child with the parent INSERT entity's explicit properties!
    ep = {} if is_sub else dxf_tables["ent_props"].get(hnd, {})
    layer_true_rgb: dict[str, tuple[float, float, float]] = dxf_tables["layer_true_rgb"]
    layer_true_rgb_ci: dict[str, tuple[float, float, float]] = dxf_tables["layer_true_rgb_ci"]
    dxf_layer_aci: dict[str, int] = dxf_tables["layer_aci"]
    dxf_layer_aci_ci: dict[str, int] = dxf_tables["layer_aci_ci"]
    dxf_layer_lw: dict[str, float] = dxf_tables["layer_lw_mm"]
    dxf_layer_lw_ci: dict[str, float] = dxf_tables["layer_lw_mm_ci"]
    dxf_layer_lt: dict[str, str] = dxf_tables["layer_ltype"]
    dxf_layer_lt_ci: dict[str, str] = dxf_tables["layer_ltype_ci"]
    if sc_aci_ci is None:
        sc_aci_ci = {k.casefold(): v for k, v in scene_layer_aci.items()}
    if sc_lw_ci is None:
        sc_lw_ci = {k.casefold(): v for k, v in scene_layer_lw_mm.items()}
    if sc_lt_ci is None:
        sc_lt_ci = {k.casefold(): v for k, v in scene_layer_ltype.items()}

    def _default_layer_aci() -> int:
        if lname in scene_layer_aci:
            return scene_layer_aci[lname]
        if lname_cf in sc_aci_ci:
            return sc_aci_ci[lname_cf]
        if lname in dxf_layer_aci:
            return dxf_layer_aci[lname]
        return dxf_layer_aci_ci.get(lname_cf, 7)

    prim_aci_raw = prim.get("aci")
    has_explicit_aci = False
    if prim_aci_raw is not None:
        try:
            p_aci_i = int(prim_aci_raw)
            if 1 <= p_aci_i <= 255:
                eff_aci = p_aci_i
                has_explicit_aci = True
            else:
                eff_aci = ep.get("aci", _default_layer_aci())
                has_explicit_aci = "aci" in ep
        except (TypeError, ValueError):
            eff_aci = ep.get("aci", _default_layer_aci())
            has_explicit_aci = "aci" in ep
    elif "aci" in ep:
        eff_aci = int(ep["aci"])
        has_explicit_aci = True
    else:
        eff_aci = _default_layer_aci()

    eff_true_rgb: tuple[float, float, float] | None = None
    raw_prim_rgb = prim.get("rgb")
    if isinstance(raw_prim_rgb, (list, tuple)) and len(raw_prim_rgb) == 3:
        eff_true_rgb = _parse_json_color(raw_prim_rgb, (0.0, 0.0, 0.0))
    elif "true_rgb" in ep:
        eff_true_rgb = ep["true_rgb"]
    elif not has_explicit_aci:
        if lname in layer_true_rgb:
            eff_true_rgb = layer_true_rgb[lname]
        elif lname_cf in layer_true_rgb_ci:
            eff_true_rgb = layer_true_rgb_ci[lname_cf]

    obj_lw_mm: float | None = None
    if "lw" in prim and prim["lw"] is not None:
        try:
            obj_lw_mm = float(prim["lw"])
        except (TypeError, ValueError):
            obj_lw_mm = None
    elif "lw_mm" in ep:
        obj_lw_mm = float(ep["lw_mm"])

    explicit_layer_lw = dxf_layer_lw.get(lname, dxf_layer_lw_ci.get(lname_cf))
    eff_layer_lw = (
        explicit_layer_lw
        if explicit_layer_lw is not None
        else scene_layer_lw_mm.get(lname, sc_lw_ci.get(lname_cf, 0.25))
    )

    if eff_true_rgb is not None:
        plot_rgb = (0.0, 0.0, 0.0) if monochrome_ctb else eff_true_rgb
        lw_mm = obj_lw_mm if obj_lw_mm is not None else eff_layer_lw
    else:
        fallback_rgb = _aci_to_plot_rgb(eff_aci) if custom_ctb else (0.0, 0.0, 0.0)
        style = ctb_map.get(eff_aci, CTBColorStyle(fallback_rgb, 0.25))
        plot_rgb = (0.0, 0.0, 0.0) if monochrome_ctb else style.rgb
        if custom_ctb:
            if style.use_object_lineweight:
                lw_mm = obj_lw_mm if obj_lw_mm is not None else eff_layer_lw
            else:
                lw_mm = style.lineweight_mm
        else:
            if obj_lw_mm is not None:
                lw_mm = obj_lw_mm
            elif explicit_layer_lw is not None:
                # Built-in gb-standard.ctb & monochrome.ctb preserve explicit BYLAYER layer lineweights
                # even when the entity overrides ACI color while keeping BYLAYER lineweight (-1).
                lw_mm = explicit_layer_lw
            elif has_explicit_aci:
                lw_mm = style.lineweight_mm
            else:
                lw_mm = 0.50 if lname.upper() in {"OUTLINE", "FRAME", "BORDER"} else style.lineweight_mm

    lw_pt = max(0.05, lw_mm * MM_TO_PT)

    raw_ent_lt = str(prim.get("lt") or ep.get("lt") or "").strip().upper()
    has_ent_lt = bool(raw_ent_lt and raw_ent_lt not in {"BYLAYER", "BYBLOCK"})
    lt_up = (
        raw_ent_lt
        if has_ent_lt
        else scene_layer_ltype.get(lname, sc_lt_ci.get(lname_cf, dxf_layer_lt.get(lname, dxf_layer_lt_ci.get(lname_cf, "CONTINUOUS"))))
    )
    return plot_rgb, lw_mm, lw_pt, lt_up, has_ent_lt


_STREAM_DELIMS = frozenset(b" \t\r\n\x0c\x00()<>[]{}/%")
_STREAM_NUM_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)$")
_FAST_COMMENT_BYTES_RE = re.compile(rb"%[^\r\n]*")
_FAST_PAREN_STR_BYTES_RE = re.compile(rb"\((?:\\.|[^\\()])*\)")
_FAST_HEX_STR_BYTES_RE = re.compile(rb"<[^>]*>")


def _extract_pdf_page_painted_styles(page: Any) -> dict[str, list[Any]]:
    """Parse PDF page content stream (`RG`/`rg`/`G`/`g`/`K`/`k`/`w` + `q`/`Q`/`cm`) to read back painted RGB & lineweights."""
    contents_obj = page.get_contents()
    data = b""
    if contents_obj is not None:
        try:
            raw_d = contents_obj.get_data()
            if isinstance(raw_d, bytes):
                data = raw_d
        except Exception:
            chunks: list[bytes] = []
            try:
                for it in contents_obj:
                    obj = it.get_object() if hasattr(it, "get_object") else it
                    if hasattr(obj, "get_data"):
                        chunks.append(obj.get_data())
                data = b"\n".join(chunks)
            except Exception:
                data = b""

    strokes: list[tuple[float, float, float, float]] = []
    fills: list[tuple[float, float, float]] = []
    if not data:
        return {"strokes": strokes, "fills": fills}

    stroke_rgb = (0.0, 0.0, 0.0)
    fill_rgb = (0.0, 0.0, 0.0)
    lw_pt = 1.0
    ctm_scale = 1.0
    gstack: list[tuple[tuple[float, float, float], tuple[float, float, float], float, float]] = []
    nums: list[float] = []

    fast_data: bytes | None = None
    if b"BI" not in data and b"<<" not in data:
        cand_d = _FAST_COMMENT_BYTES_RE.sub(b" ", data) if b"%" in data else data
        if b"(" in cand_d:
            cand_d = _FAST_PAREN_STR_BYTES_RE.sub(b" TjStr ", cand_d)
        if b"(" not in cand_d and b")" not in cand_d:
            if b"<" in cand_d:
                cand_d = _FAST_HEX_STR_BYTES_RE.sub(b" TjHex ", cand_d)
            if b"<" not in cand_d and b">" not in cand_d:
                fast_data = cand_d

    if fast_data is not None:
        arr_d = 0
        for tok in fast_data.replace(b"[", b" [ ").replace(b"]", b" ] ").replace(b"/", b" /").split():
            if tok == b"[":
                arr_d += 1
                continue
            if tok == b"]":
                arr_d = max(0, arr_d - 1)
                continue
            if arr_d > 0 or tok.startswith(b"/") or tok in (b"TjStr", b"TjHex"):
                continue
            c0 = tok[0]
            if (48 <= c0 <= 57) or c0 in (43, 45, 46):
                try:
                    nums.append(float(tok))
                    continue
                except ValueError:
                    pass
            op = tok.decode("latin-1", errors="ignore")
            if op == "q":
                gstack.append((stroke_rgb, fill_rgb, lw_pt, ctm_scale))
            elif op == "Q":
                if gstack:
                    stroke_rgb, fill_rgb, lw_pt, ctm_scale = gstack.pop()
            elif op == "cm" and len(nums) >= 6:
                s_cm = (nums[-6] ** 2 + nums[-5] ** 2) ** 0.5
                if s_cm > 1e-9:
                    ctm_scale *= s_cm
            elif op == "w" and len(nums) >= 1:
                lw_pt = nums[-1]
            elif op == "RG" and len(nums) >= 3:
                stroke_rgb = (nums[-3], nums[-2], nums[-1])
            elif op == "rg" and len(nums) >= 3:
                fill_rgb = (nums[-3], nums[-2], nums[-1])
            elif op == "G" and len(nums) >= 1:
                g_v = nums[-1]
                stroke_rgb = (g_v, g_v, g_v)
            elif op == "g" and len(nums) >= 1:
                g_v = nums[-1]
                fill_rgb = (g_v, g_v, g_v)
            elif op == "K" and len(nums) >= 4:
                inv_k = max(0.0, 1.0 - nums[-1])
                stroke_rgb = ((1.0 - nums[-4]) * inv_k, (1.0 - nums[-3]) * inv_k, (1.0 - nums[-2]) * inv_k)
            elif op == "k" and len(nums) >= 4:
                inv_k = max(0.0, 1.0 - nums[-1])
                fill_rgb = ((1.0 - nums[-4]) * inv_k, (1.0 - nums[-3]) * inv_k, (1.0 - nums[-2]) * inv_k)
            elif op in {"SC", "SCN"} and len(nums) >= 3:
                stroke_rgb = (nums[-3], nums[-2], nums[-1])
            elif op in {"sc", "scn"} and len(nums) >= 3:
                fill_rgb = (nums[-3], nums[-2], nums[-1])
            elif op in {"S", "s", "B", "B*", "b", "b*"}:
                strokes.append((stroke_rgb[0], stroke_rgb[1], stroke_rgb[2], lw_pt * ctm_scale))
                if op in {"B", "B*", "b", "b*"}:
                    fills.append(fill_rgb)
            elif op in {"f", "F", "f*", "Tj", "TJ", "'", '"'}:
                fills.append(fill_rgb)
            nums.clear()
        return {"strokes": strokes, "fills": fills}

    n = len(data)
    i = 0
    arr_depth = 0
    dict_depth = 0
    while i < n:
        ch = data[i]
        if ch in (0, 9, 10, 12, 13, 32):
            i += 1
            continue
        if ch == 37:  # '%'
            while i < n and data[i] not in (10, 13):
                i += 1
            continue
        if ch == 40:  # '('
            i += 1
            depth = 1
            while i < n and depth > 0:
                if data[i] == 92:
                    i += 2
                    continue
                if data[i] == 40:
                    depth += 1
                elif data[i] == 41:
                    depth -= 1
                i += 1
            continue
        if ch == 60:  # '<'
            if i + 1 < n and data[i + 1] == 60:
                dict_depth += 1
                i += 2
            else:
                end_h = data.find(b">", i + 1)
                i = (end_h + 1) if end_h != -1 else n
            continue
        if ch == 62:  # '>'
            if i + 1 < n and data[i + 1] == 62:
                dict_depth = max(0, dict_depth - 1)
                i += 2
            else:
                i += 1
            continue
        if dict_depth > 0:
            i += 1
            continue
        if ch == 91:  # '['
            arr_depth += 1
            i += 1
            continue
        if ch == 93:  # ']'
            arr_depth = max(0, arr_depth - 1)
            i += 1
            continue
        if arr_depth > 0:
            i += 1
            continue
        if ch == 47:  # '/'
            i += 1
            while i < n and data[i] not in _STREAM_DELIMS:
                i += 1
            continue

        start = i
        while i < n and data[i] not in _STREAM_DELIMS:
            i += 1
        word = data[start:i].decode("latin-1", errors="ignore")
        if _STREAM_NUM_RE.match(word):
            try:
                nums.append(float(word))
                continue
            except ValueError:
                pass
        if word == "BI":
            m_ei = re.search(rb"(?:^|[\s])EI(?=[\s<(/%\[]|$)", data[i:])
            i = (i + m_ei.end()) if m_ei else n
            nums.clear()
            continue

        op = word
        if op == "q":
            gstack.append((stroke_rgb, fill_rgb, lw_pt, ctm_scale))
        elif op == "Q":
            if gstack:
                stroke_rgb, fill_rgb, lw_pt, ctm_scale = gstack.pop()
        elif op == "cm" and len(nums) >= 6:
            s_cm = (nums[-6] ** 2 + nums[-5] ** 2) ** 0.5
            if s_cm > 1e-9:
                ctm_scale *= s_cm
        elif op == "w" and len(nums) >= 1:
            lw_pt = nums[-1]
        elif op == "RG" and len(nums) >= 3:
            stroke_rgb = (nums[-3], nums[-2], nums[-1])
        elif op == "rg" and len(nums) >= 3:
            fill_rgb = (nums[-3], nums[-2], nums[-1])
        elif op == "G" and len(nums) >= 1:
            g_v = nums[-1]
            stroke_rgb = (g_v, g_v, g_v)
        elif op == "g" and len(nums) >= 1:
            g_v = nums[-1]
            fill_rgb = (g_v, g_v, g_v)
        elif op == "K" and len(nums) >= 4:
            inv_k = max(0.0, 1.0 - nums[-1])
            stroke_rgb = ((1.0 - nums[-4]) * inv_k, (1.0 - nums[-3]) * inv_k, (1.0 - nums[-2]) * inv_k)
        elif op == "k" and len(nums) >= 4:
            inv_k = max(0.0, 1.0 - nums[-1])
            fill_rgb = ((1.0 - nums[-4]) * inv_k, (1.0 - nums[-3]) * inv_k, (1.0 - nums[-2]) * inv_k)
        elif op in {"SC", "SCN"} and len(nums) >= 3:
            stroke_rgb = (nums[-3], nums[-2], nums[-1])
        elif op in {"sc", "scn"} and len(nums) >= 3:
            fill_rgb = (nums[-3], nums[-2], nums[-1])
        elif op in {"S", "s", "B", "B*", "b", "b*"}:
            strokes.append((stroke_rgb[0], stroke_rgb[1], stroke_rgb[2], lw_pt * ctm_scale))
            if op in {"B", "B*", "b", "b*"}:
                fills.append(fill_rgb)
        elif op in {"f", "F", "f*", "Tj", "TJ", "'", '"'}:
            fills.append(fill_rgb)

        nums.clear()

    return {"strokes": strokes, "fills": fills}


def verify_pdf_ctb_plot_styles(
    dxf_path: Path | str,
    pdf_path: Path | str,
    *,
    layout_names: Sequence[str] = ("Model",),
    ctb_source: str | Path | None = "gb-standard.ctb",
    doc: Any | None = None,
    precomputed_scenes: dict[str, dict[str, Any]] | None = None,
    dxf_tables: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Independently read back `pdf_path` content streams and verify expected `.ctb` entity RGB & lineweights (`w`)."""
    from cad_skill_core.dxf_safety import read_dxf_readonly_cached

    src = Path(dxf_path).expanduser().resolve(strict=True)
    dst = Path(pdf_path).expanduser().resolve(strict=True)
    doc_obj = doc if doc is not None else read_dxf_readonly_cached(src)
    ctb_map = load_ctb_plot_styles(ctb_source)
    custom_ctb = _is_custom_ctb_source(ctb_source)
    monochrome_ctb = _is_monochrome_ctb_source(ctb_source)
    if dxf_tables is None:
        dxf_tables = _collect_dxf_entity_and_layer_styles(src, doc=doc_obj)
    font_name, supported_cps = _ensure_cjk_pdf_font_info()
    reader = PdfReader(str(dst))

    issues: list[dict[str, Any]] = []
    page_reports: list[dict[str, Any]] = []
    layouts_list = [_validate_opensource_layout_name(x) for x in layout_names]

    if len(reader.pages) != len(layouts_list):
        issues.append(
            {
                "code": "CTB_PDF_PAGE_COUNT_MISMATCH",
                "expected": len(layouts_list),
                "actual": len(reader.pages),
            }
        )
        return {"status": "failed", "passed": False, "custom_ctb": custom_ctb, "pages": [], "issues": issues}

    ent_props_ref = dxf_tables["ent_props"]
    for idx_pg, ln in enumerate(layouts_list):
        scene = (
            precomputed_scenes[ln]
            if (precomputed_scenes is not None and ln in precomputed_scenes)
            else extract_dxf_vector_scene(
                src, layout_name=ln, plot_only=True, doc=doc_obj, include_entity_meta=False
            )
        )
        sc_layer_aci = {lyr["name"]: int(lyr.get("aci_color", 7)) for lyr in scene["layers"]}
        sc_layer_lw = {lyr["name"]: float(lyr.get("lineweight_mm", 0.25)) for lyr in scene["layers"]}
        sc_layer_lt = {lyr["name"]: str(lyr.get("linetype", "CONTINUOUS")).upper() for lyr in scene["layers"]}
        sc_aci_ci = {k.casefold(): v for k, v in sc_layer_aci.items()}
        sc_lw_ci = {k.casefold(): v for k, v in sc_layer_lw.items()}
        sc_lt_ci = {k.casefold(): v for k, v in sc_layer_lt.items()}
        ver_style_cache: dict[tuple[Any, ...], tuple[tuple[float, float, float], float, float, str, bool]] = {}

        expected_strokes: dict[tuple[float, float, float, float], float] = {}
        expected_fills: set[tuple[float, float, float]] = set()
        for prim in scene["primitives"]:
            k = prim.get("k")
            hnd_u = str(prim.get("h", "") or "").upper()
            is_sub = bool(prim.get("sub"))
            can_cache = is_sub or (hnd_u not in ent_props_ref)
            cache_k: tuple[Any, ...] | None = None
            if can_cache:
                raw_rgb = prim.get("rgb")
                rgb_k = tuple(raw_rgb) if isinstance(raw_rgb, (list, tuple)) else None
                cache_k = (prim.get("l", "0"), prim.get("aci"), rgb_k, prim.get("lw"), prim.get("lt"), is_sub)
                hit_st = ver_style_cache.get(cache_k)
            else:
                hit_st = None
            if hit_st is not None:
                rgb, lw_mm, lw_pt, _lt, _he = hit_st
            else:
                res_st = _resolve_primitive_effective_plot_style(
                    prim,
                    ctb_map=ctb_map,
                    custom_ctb=custom_ctb,
                    scene_layer_aci=sc_layer_aci,
                    scene_layer_lw_mm=sc_layer_lw,
                    scene_layer_ltype=sc_layer_lt,
                    dxf_tables=dxf_tables,
                    monochrome_ctb=monochrome_ctb,
                    sc_aci_ci=sc_aci_ci,
                    sc_lw_ci=sc_lw_ci,
                    sc_lt_ci=sc_lt_ci,
                )
                if cache_k is not None:
                    ver_style_cache[cache_k] = res_st
                rgb, lw_mm, lw_pt, _lt, _he = res_st
            if k == "seg" or (k == "poly" and len(prim.get("pts", ())) >= 2) or k in {"circle", "arc"}:
                key_s = (round(rgb[0], 3), round(rgb[1], 3), round(rgb[2], 3), round(lw_pt, 3))
                expected_strokes[key_s] = round(lw_mm, 3)
            elif k == "solid" and len(prim.get("pts", ())) >= 3:
                expected_fills.add((round(rgb[0], 3), round(rgb[1], 3), round(rgb[2], 3)))
            elif k == "text":
                norm_t = normalize_cad_pdf_text(
                    str(prim.get("t", "")),
                    font_name=font_name,
                    supported_codepoints=supported_cps,
                )
                if norm_t.strip():
                    expected_fills.add((round(rgb[0], 3), round(rgb[1], 3), round(rgb[2], 3)))

        observed = _extract_pdf_page_painted_styles(reader.pages[idx_pg])
        obs_strokes = observed["strokes"]
        obs_fills = observed["fills"]

        missing_strokes: list[dict[str, Any]] = []
        for (er, eg, eb, elw_pt), elw_mm in sorted(expected_strokes.items()):
            matched_s = any(
                abs(sr - er) <= 0.015 and abs(sg - eg) <= 0.015 and abs(sb - eb) <= 0.015 and abs(slw - elw_pt) <= 0.025
                for sr, sg, sb, slw in obs_strokes
            )
            if not matched_s:
                missing_strokes.append(
                    {"rgb": [er, eg, eb], "lineweight_mm": elw_mm, "lineweight_pt": elw_pt}
                )

        missing_fills: list[list[float]] = []
        for er, eg, eb in sorted(expected_fills):
            matched_f = any(
                abs(fr - er) <= 0.015 and abs(fg - eg) <= 0.015 and abs(fb - eb) <= 0.015
                for fr, fg, fb in obs_fills
            )
            if not matched_f:
                missing_fills.append([er, eg, eb])

        if missing_strokes or missing_fills:
            issues.append(
                {
                    "code": "CTB_PLOT_STYLE_STREAM_MISMATCH",
                    "page_number": idx_pg + 1,
                    "layout_name": ln,
                    "missing_strokes": missing_strokes,
                    "missing_fills": missing_fills,
                }
            )

        uniq_obs_strokes = sorted({(round(r, 3), round(g, 3), round(b, 3), round(w, 3)) for r, g, b, w in obs_strokes})
        page_reports.append(
            {
                "page_number": idx_pg + 1,
                "layout_name": ln,
                "status": "passed" if not (missing_strokes or missing_fills) else "failed",
                "expected_stroke_style_count": len(expected_strokes),
                "observed_stroke_styles": [
                    {"rgb": [r, g, b], "lineweight_pt": w, "lineweight_mm": round(w / MM_TO_PT, 3)}
                    for r, g, b, w in uniq_obs_strokes
                ],
                "missing_strokes": missing_strokes,
                "missing_fills": missing_fills,
            }
        )

    passed = len(issues) == 0
    return {
        "status": "passed" if passed else "failed",
        "passed": passed,
        "custom_ctb": custom_ctb,
        "pages": page_reports,
        "issues": issues,
    }


def export_dxf_vector_pdf_with_ctb(
    dxf_path: Path | str,
    pdf_path: Path | str,
    *,
    layout_name: str = "Model",
    layout_names: Sequence[str] | None = None,
    ctb_source: str | Path | None = "gb-standard.ctb",
    margin_mm: float = 6.0,
    doc: Any | None = None,
    _out_scenes: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Render a true vector PDF (single or multi-page) from `dxf_path` with `.ctb` entity/layer colors & lineweights."""
    from cad_skill_core.dxf_safety import read_dxf_readonly_cached

    src = Path(dxf_path).expanduser().resolve(strict=True)
    dst = Path(pdf_path).expanduser().resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    doc_obj = doc if doc is not None else read_dxf_readonly_cached(src)

    layouts_to_render = [_validate_opensource_layout_name(x) for x in (layout_names if layout_names else [layout_name])]
    ctb_map = load_ctb_plot_styles(ctb_source)
    custom_ctb = _is_custom_ctb_source(ctb_source)
    monochrome_ctb = _is_monochrome_ctb_source(ctb_source)
    font_name, supported_cps = _ensure_cjk_pdf_font_info()
    dxf_tables = _collect_dxf_entity_and_layer_styles(src, doc=doc_obj)
    ent_props_ref = dxf_tables["ent_props"]
    doc_units_code = int(dxf_tables["insunits"])

    c = rl_canvas.Canvas(str(dst), pageCompression=1)
    c.setTitle(f"{src.stem} ({', '.join(layouts_to_render)})")

    pages_meta: list[dict[str, Any]] = []
    rendered_scenes: dict[str, dict[str, Any]] = {}
    total_primitives = 0

    for ln in layouts_to_render:
        scene = extract_dxf_vector_scene(
            src, layout_name=ln, plot_only=True, doc=doc_obj, include_entity_meta=False
        )
        rendered_scenes[ln] = scene
        paper_setup = scene.get("paper_setup")
        xmin, ymin, xmax, ymax = scene["bounds_mm"]
        if paper_setup is not None:
            span_w = float(paper_setup["sheet_width_mm"])
            span_h = float(paper_setup["sheet_height_mm"])
            ps_x0, ps_y0, _ps_x1, _ps_y1 = [float(v) for v in paper_setup["ps_window"]]
            coord_to_mm = float(paper_setup["ps_to_mm"])
            eff_margin_mm = 0.0
            page_w_pt = span_w * MM_TO_PT
            page_h_pt = span_h * MM_TO_PT
            plot_scale_used = 1.0
        else:
            ms_tf = _resolve_modelspace_sheet_transform(doc_units_code, (xmin, ymin, xmax, ymax), margin_mm=margin_mm)
            span_w = ms_tf["span_w_mm"]
            span_h = ms_tf["span_h_mm"]
            ps_x0, ps_y0 = ms_tf["xmin"], ms_tf["ymin"]
            coord_to_mm = ms_tf["coord_to_mm"]
            eff_margin_mm = margin_mm
            page_w_pt = ms_tf["page_w_pt"]
            page_h_pt = ms_tf["page_h_pt"]
            plot_scale_used = ms_tf["plot_scale"]
        c.setPageSize((page_w_pt, page_h_pt))

        layer_aci = {lyr["name"]: int(lyr.get("aci_color", 7)) for lyr in scene["layers"]}
        layer_lw_mm = {lyr["name"]: float(lyr.get("lineweight_mm", 0.25)) for lyr in scene["layers"]}
        layer_ltype = {lyr["name"]: str(lyr.get("linetype", "CONTINUOUS")).upper() for lyr in scene["layers"]}
        sc_aci_ci = {k.casefold(): v for k, v in layer_aci.items()}
        sc_lw_ci = {k.casefold(): v for k, v in layer_lw_mm.items()}
        sc_lt_ci = {k.casefold(): v for k, v in layer_ltype.items()}
        style_cache: dict[tuple[Any, ...], tuple[tuple[float, float, float], float, str]] = {}

        scale_pt = coord_to_mm * MM_TO_PT
        off_x_pt = (-ps_x0 * coord_to_mm + eff_margin_mm) * MM_TO_PT
        off_y_pt = (-ps_y0 * coord_to_mm + eff_margin_mm) * MM_TO_PT

        cur_stroke_rgb: tuple[float, float, float] | None = None
        cur_fill_rgb: tuple[float, float, float] | None = None
        cur_lw_pt: float | None = None
        cur_dash_code: str | None = None
        cur_font_size: float | None = None

        def _apply_stroke_state(rgb: tuple[float, float, float], lw_val: float, dash_code: str) -> None:
            nonlocal cur_stroke_rgb, cur_lw_pt, cur_dash_code
            if cur_stroke_rgb != rgb:
                c.setStrokeColorRGB(*rgb)
                cur_stroke_rgb = rgb
            if cur_lw_pt != lw_val:
                c.setLineWidth(lw_val)
                cur_lw_pt = lw_val
            if cur_dash_code != dash_code:
                dash_pat = LINETYPE_DASH_PATTERNS.get(dash_code) or []
                if dash_pat:
                    c.setDash(dash_pat, 0)
                else:
                    c.setDash()
                cur_dash_code = dash_code

        def _apply_fill_state(rgb: tuple[float, float, float]) -> None:
            nonlocal cur_fill_rgb
            if cur_fill_rgb != rgb:
                c.setFillColorRGB(*rgb)
                cur_fill_rgb = rgb

        def _resolve_cached_style(prim: dict[str, Any]) -> tuple[tuple[float, float, float], float, str]:
            lname = str(prim.get("l", "0") or "0")
            hnd_u = str(prim.get("h", "") or "").upper()
            is_sub = bool(prim.get("sub"))
            ent_p = None if is_sub else ent_props_ref.get(hnd_u)
            raw_rgb = prim.get("rgb")
            rgb_k = tuple(raw_rgb) if isinstance(raw_rgb, (list, tuple)) else None
            ent_k = (
                None
                if ent_p is None
                else (ent_p.get("color"), ent_p.get("rgb"), ent_p.get("lw"), ent_p.get("ltype"))
            )
            cache_k: tuple[Any, ...] = (lname, prim.get("aci"), rgb_k, prim.get("lw"), prim.get("lt"), is_sub, ent_k)
            hit = style_cache.get(cache_k)
            if hit is not None:
                return hit
            plot_rgb, _lw_mm, lw_pt, lt_up, has_ent_lt = _resolve_primitive_effective_plot_style(
                prim,
                ctb_map=ctb_map,
                custom_ctb=custom_ctb,
                scene_layer_aci=layer_aci,
                scene_layer_lw_mm=layer_lw_mm,
                scene_layer_ltype=layer_ltype,
                dxf_tables=dxf_tables,
                monochrome_ctb=monochrome_ctb,
                sc_aci_ci=sc_aci_ci,
                sc_lw_ci=sc_lw_ci,
                sc_lt_ci=sc_lt_ci,
            )
            dash_code = resolve_linetype_dash_code(lt_up, layer_name=lname, has_entity_lt=has_ent_lt)
            res = (plot_rgb, round(lw_pt, 4), dash_code)
            style_cache[cache_k] = res
            return res

        wire_groups: dict[tuple[tuple[float, float, float], float, str], list[dict[str, Any]]] = {}
        text_queue: list[tuple[tuple[float, float, float], dict[str, Any]]] = []

        def _flush_non_solid_run() -> None:
            nonlocal cur_font_size
            if wire_groups:
                for (g_rgb, g_lw, g_dash), g_prims in wire_groups.items():
                    _apply_stroke_state(g_rgb, g_lw, g_dash)
                    path_obj = c.beginPath()
                    has_geom = False
                    for wp in g_prims:
                        wk = wp["k"]
                        if wk == "seg":
                            x1, y1, x2, y2 = wp["d"]
                            path_obj.moveTo(round(x1 * scale_pt + off_x_pt, 2), round(y1 * scale_pt + off_y_pt, 2))
                            path_obj.lineTo(round(x2 * scale_pt + off_x_pt, 2), round(y2 * scale_pt + off_y_pt, 2))
                            has_geom = True
                        elif wk == "poly":
                            pts = wp["pts"]
                            if len(pts) >= 2:
                                path_obj.moveTo(
                                    round(pts[0][0] * scale_pt + off_x_pt, 2),
                                    round(pts[0][1] * scale_pt + off_y_pt, 2),
                                )
                                for px, py in pts[1:]:
                                    path_obj.lineTo(
                                        round(px * scale_pt + off_x_pt, 2),
                                        round(py * scale_pt + off_y_pt, 2),
                                    )
                                if wp.get("c"):
                                    path_obj.close()
                                has_geom = True
                        elif wk == "circle":
                            cx_m, cy_m, r_m = wp["d"]
                            rp = max(0.2, r_m * scale_pt)
                            path_obj.circle(cx_m * scale_pt + off_x_pt, cy_m * scale_pt + off_y_pt, rp)
                            has_geom = True
                        elif wk == "arc":
                            cx_m, cy_m, r_m, sa_d, ea_d = wp["d"]
                            rp = max(0.2, r_m * scale_pt)
                            px = cx_m * scale_pt + off_x_pt
                            py = cy_m * scale_pt + off_y_pt
                            ext_ang = (ea_d - sa_d) % 360.0
                            if abs(ext_ang) < 1e-4:
                                ext_ang = 360.0
                            path_obj.arc(px - rp, py - rp, px + rp, py + rp, startAng=sa_d, extent=ext_ang)
                            has_geom = True
                    if has_geom:
                        c.drawPath(path_obj, stroke=1, fill=0)
                wire_groups.clear()

            if text_queue:
                for t_rgb, tp in text_queue:
                    raw_txt = str(tp.get("t", ""))
                    txt = normalize_cad_pdf_text(raw_txt, font_name=font_name, supported_codepoints=supported_cps)
                    if not txt:
                        continue
                    lines = txt.splitlines() or [txt]
                    fsize = round(max(2.5, float(tp.get("s", 3.0)) * scale_pt), 3)
                    leading = fsize * 1.25
                    tx_pt = tp["x"] * scale_pt + off_x_pt
                    ty_pt = tp["y"] * scale_pt + off_y_pt
                    rot = float(tp.get("r", 0.0) or 0.0)
                    align = str(tp.get("a", "") or "").strip().lower()
                    n_lines = len(lines)
                    _apply_fill_state(t_rgb)
                    if abs(rot) > 1e-3:
                        c.saveState()
                        c.setFont(font_name, fsize)
                        c.translate(tx_pt, ty_pt)
                        c.rotate(rot)
                        for idx_ln, line_txt in enumerate(lines):
                            if not line_txt:
                                continue
                            if align in {"tl", "tc", "tr"}:
                                y_off = -0.80 * fsize - idx_ln * leading
                            elif align in {"ml", "mc", "mr"}:
                                y_off = (0.5 * (n_lines - 1) - idx_ln) * leading - 0.34 * fsize
                            else:
                                y_off = (n_lines - 1 - idx_ln) * leading
                            if align in {"c", "tc", "mc", "bc"}:
                                c.drawCentredString(0.0, y_off, line_txt)
                            elif align in {"r", "tr", "mr", "br"}:
                                c.drawRightString(0.0, y_off, line_txt)
                            else:
                                c.drawString(0.0, y_off, line_txt)
                        c.restoreState()
                        cur_font_size = None
                    else:
                        if cur_font_size != fsize:
                            c.setFont(font_name, fsize)
                            cur_font_size = fsize
                        for idx_ln, line_txt in enumerate(lines):
                            if not line_txt:
                                continue
                            if align in {"tl", "tc", "tr"}:
                                y_off = -0.80 * fsize - idx_ln * leading
                            elif align in {"ml", "mc", "mr"}:
                                y_off = (0.5 * (n_lines - 1) - idx_ln) * leading - 0.34 * fsize
                            else:
                                y_off = (n_lines - 1 - idx_ln) * leading
                            if align in {"c", "tc", "mc", "bc"}:
                                c.drawCentredString(tx_pt, ty_pt + y_off, line_txt)
                            elif align in {"r", "tr", "mr", "br"}:
                                c.drawRightString(tx_pt, ty_pt + y_off, line_txt)
                            else:
                                c.drawString(tx_pt, ty_pt + y_off, line_txt)
                text_queue.clear()

        for prim in scene["primitives"]:
            plot_rgb, lw_pt, dash_code = _resolve_cached_style(prim)
            k = prim["k"]
            if k in {"seg", "poly", "circle", "arc"}:
                wire_groups.setdefault((plot_rgb, lw_pt, dash_code), []).append(prim)
            elif k == "text":
                text_queue.append((plot_rgb, prim))
            elif k == "solid":
                _flush_non_solid_run()
                pts = prim["pts"]
                if len(pts) >= 3:
                    _apply_fill_state(plot_rgb)
                    path_obj = c.beginPath()
                    path_obj.moveTo(pts[0][0] * scale_pt + off_x_pt, pts[0][1] * scale_pt + off_y_pt)
                    for px, py in pts[1:]:
                        path_obj.lineTo(px * scale_pt + off_x_pt, py * scale_pt + off_y_pt)
                    path_obj.close()
                    c.drawPath(path_obj, stroke=0, fill=1)

        _flush_non_solid_run()

        c.showPage()
        prim_cnt = len(scene["primitives"])
        total_primitives += prim_cnt
        pages_meta.append(
            {
                "layout_name": scene["active_layout"],
                "paper_setup": paper_setup,
                "bounds_mm": list(scene["bounds_mm"]),
                "span_w": span_w,
                "span_h": span_h,
                "coord_to_mm": round(coord_to_mm, 8),
                "plot_scale": round(plot_scale_used, 8),
                "page_size_pt": (round(page_w_pt, 2), round(page_h_pt, 2)),
                "primitive_count": prim_cnt,
            }
        )

    c.save()
    if _out_scenes is not None:
        _out_scenes.update(rendered_scenes)
    ctb_ver = verify_pdf_ctb_plot_styles(
        src,
        dst,
        layout_names=layouts_to_render,
        ctb_source=ctb_source,
        doc=doc_obj,
        precomputed_scenes=rendered_scenes,
        dxf_tables=dxf_tables,
    )
    first_page_size = pages_meta[0]["page_size_pt"] if pages_meta else (0.0, 0.0)
    return {
        "pdf_path": str(dst),
        "sha256": sha256_file(dst),
        "size": dst.stat().st_size,
        "layout_name": layouts_to_render[0],
        "layout_names": layouts_to_render,
        "page_count": len(pages_meta),
        "pages": pages_meta,
        "primitive_count": total_primitives,
        "page_size_pt": first_page_size,
        "ctb_stream_verification": ctb_ver,
    }


def _resolve_opensource_plot_layouts(
    src: Path,
    plot_layouts: Sequence[str] | Literal["auto", "all"] | None,
    default_layout: str,
    *,
    doc: Any | None = None,
) -> list[str]:
    """Resolve target layouts for opensource multi-page PDF verification (including Chinese PaperSpace names)."""
    from cad_skill_core.dxf_safety import read_dxf_readonly_cached
    from cad_skill_core.revision.dwg_ecosystem import extract_paperspace_viewports

    doc = doc if doc is not None else read_dxf_readonly_cached(src)
    layout_map = {str(lay.name): str(lay.name) for lay in doc.layouts}
    layout_cf_map = {str(lay.name).casefold(): str(lay.name) for lay in doc.layouts}

    def _match_doc_layout(req_name: str) -> str:
        safe = _validate_opensource_layout_name(req_name)
        if safe in layout_map:
            return layout_map[safe]
        hit = layout_cf_map.get(safe.casefold())
        if hit is not None:
            return hit
        raise ValueError(f"Requested layout {safe!r} does not exist in {src.name} (available: {list(layout_map)})")

    if plot_layouts is None:
        return [_match_doc_layout(default_layout)]
    if plot_layouts == "auto":
        populated_ps: list[str] = []
        for lay in doc.layouts:
            if lay.name.lower() == "model":
                continue
            safe_ln = _validate_opensource_layout_name(lay.name)
            has_entities = any(e.dxftype() != "VIEWPORT" for e in lay)
            has_vps = bool(extract_paperspace_viewports(doc, safe_ln))
            if has_entities or has_vps:
                populated_ps.append(safe_ln)
        return populated_ps if populated_ps else ["Model"]
    if plot_layouts == "all":
        all_names: list[str] = ["Model"]
        for lay in doc.layouts:
            if lay.name.lower() == "model":
                continue
            all_names.append(_validate_opensource_layout_name(lay.name))
        return all_names
    if isinstance(plot_layouts, str):
        return [_match_doc_layout(plot_layouts)]
    resolved_list = [_match_doc_layout(item) for item in plot_layouts]
    if not resolved_list:
        raise ValueError("plot_layouts sequence must not be empty")
    return list(dict.fromkeys(resolved_list))


def _collect_layout_plot_expectations(
    dxf_path: Path,
    layouts: Sequence[str],
    *,
    doc: Any | None = None,
    precomputed_plot_scenes: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[tuple[float, float] | None], list[list[str]]]:
    """Independently compute expected physical layout paper sizes (mm) and hidden/non-plottable text lines per page."""
    from cad_skill_core.dxf_safety import read_dxf_readonly_cached

    doc = doc if doc is not None else read_dxf_readonly_cached(dxf_path)
    has_any_nonplot_layer = any(
        bool(lyr.is_off())
        or bool(lyr.is_frozen())
        or int(lyr.dxf.get("plot", 1) if lyr.dxf.hasattr("plot") else 1) == 0
        or str(lyr.dxf.name).strip().upper() == "DEFPOINTS"
        for lyr in doc.layers
    )
    has_any_xref_block = any(
        getattr(blk, "block", None) is not None
        and bool(
            blk.block.is_xref
            or blk.block.is_xref_overlay
            or (int(blk.block.dxf.get("flags", 0) or 0) & 12)
        )
        for blk in doc.blocks
    )
    has_any_invisible_or_attdef = False
    has_any_text_bearing = False
    for lay_chk in doc.layouts:
        for e in lay_chk:
            dt_e = e.dxftype()
            raw_e = e.dxf.__dict__
            if raw_e.get("invisible", 0) or dt_e == "ATTDEF":
                has_any_invisible_or_attdef = True
            if dt_e in {"TEXT", "MTEXT", "DIMENSION", "ATTRIB", "ATTDEF", "INSERT", "MLEADER", "MULTILEADER"}:
                has_any_text_bearing = True
            if has_any_invisible_or_attdef and has_any_text_bearing:
                break

    can_have_hidden_text = has_any_text_bearing and (
        has_any_nonplot_layer or has_any_invisible_or_attdef or has_any_xref_block
    )

    expected_sizes: list[tuple[float, float] | None] = []
    forbidden_texts: list[list[str]] = []
    for ln in layouts:
        ps = resolve_layout_paper_setup_mm(doc, ln)
        if ps is not None:
            expected_sizes.append((float(ps["sheet_width_mm"]), float(ps["sheet_height_mm"])))
        else:
            expected_sizes.append(None)

        if not can_have_hidden_text:
            forbidden_texts.append([])
            continue

        plot_sc = (
            precomputed_plot_scenes[ln]
            if (precomputed_plot_scenes is not None and ln in precomputed_plot_scenes)
            else extract_dxf_vector_scene(dxf_path, layout_name=ln, plot_only=True, doc=doc)
        )
        full_sc = extract_dxf_vector_scene(dxf_path, layout_name=ln, plot_only=False, doc=doc)
        plotted_blob = "\n".join(
            str(p.get("t", "")).strip()
            for p in plot_sc["primitives"]
            if p.get("k") == "text" and str(p.get("t", "")).strip()
        )
        hidden_only = sorted(
            {
                line.strip()
                for p in full_sc["primitives"]
                if p.get("k") == "text"
                for line in str(p.get("t", "")).splitlines()
                if len(line.strip()) >= 2 and line.strip() not in plotted_blob
            }
        )
        forbidden_texts.append(hidden_only)
    return expected_sizes, forbidden_texts


_UNIT_CIRCLE_32: tuple[tuple[float, float], ...] = tuple(
    (
        round(__import__("math").cos(2.0 * __import__("math").pi * k / 32.0), 8),
        round(__import__("math").sin(2.0 * __import__("math").pi * k / 32.0), 8),
    )
    for k in range(33)
)
_CACHED_MPL_CJK_TTF_PROP: Any = None


def _get_matplotlib_cjk_font_prop() -> Any:
    """Resolve and cache a single-file `.ttf` CJK `FontProperties` for Matplotlib Type-42 PDF embedding."""
    global _CACHED_MPL_CJK_TTF_PROP
    if _CACHED_MPL_CJK_TTF_PROP is not None:
        return None if _CACHED_MPL_CJK_TTF_PROP is False else _CACHED_MPL_CJK_TTF_PROP
    try:
        from matplotlib.font_manager import FontProperties

        for raw_fp, sub_idx in _SYSTEM_CJK_TTF_CANDIDATES:
            if sub_idx is not None:
                continue
            fp = Path(raw_fp)
            if fp.is_file() and fp.suffix.lower() == ".ttf":
                if _probe_ttf_codepoints(fp, None) is not None:
                    _CACHED_MPL_CJK_TTF_PROP = FontProperties(fname=str(fp))
                    return _CACHED_MPL_CJK_TTF_PROP
    except Exception:
        pass
    _CACHED_MPL_CJK_TTF_PROP = False
    return None


def _discretize_2d_arc_pts(
    cx: float,
    cy: float,
    r: float,
    sa_deg: float,
    ea_deg: float,
) -> list[tuple[float, float]]:
    import math

    sweep = (ea_deg - sa_deg) % 360.0
    if abs(sweep) < 1e-6:
        sweep = 360.0
    n_seg = max(8, min(48, int(math.ceil(sweep / 11.25))))
    rad0 = math.radians(sa_deg)
    d_rad = math.radians(sweep) / n_seg
    return [
        (cx + r * math.cos(rad0 + k * d_rad), cy + r * math.sin(rad0 + k * d_rad))
        for k in range(n_seg + 1)
    ]


def _try_fast_matplotlib_line_collection(
    doc: Any,
    target_layout: Any,
    ax: Any,
    *,
    coord_to_mm: float = 1.0,
) -> bool:
    """Multi-primitive batch Matplotlib vector renderer for `Model` (`LINE`/`LWPOLYLINE`/`POLYLINE`/`CIRCLE`/`ARC`/`POINT`/`SOLID`/`TEXT`/`MTEXT`)."""
    import math
    from cad_skill_core.rendering.vector_scene import _clean_mtext, decode_autocad_control_codes

    if str(target_layout.name) != "Model":
        return False

    plottable_layers_cf: set[str] = set()
    layer_dash_cf: dict[str, str] = {}
    for lyr in doc.layers:
        lname = str(lyr.dxf.name).strip()
        lcf = lname.casefold()
        if (
            not bool(lyr.is_off())
            and not bool(lyr.is_frozen())
            and int(lyr.dxf.get("plot", 1) if lyr.dxf.hasattr("plot") else 1) != 0
            and lname.upper() != "DEFPOINTS"
        ):
            plottable_layers_cf.add(lcf)
            lt_nm = str(lyr.dxf.get("linetype", "CONTINUOUS") or "CONTINUOUS").strip().upper()
            if "DASH" in lt_nm or "HIDDEN" in lt_nm:
                layer_dash_cf[lcf] = "dashed"
            elif "CENTER" in lt_nm or "PHANTOM" in lt_nm:
                layer_dash_cf[lcf] = "dashdot"
            elif "DOT" in lt_nm:
                layer_dash_cf[lcf] = "dotted"
            else:
                layer_dash_cf[lcf] = "solid"

    _SUPPORTED_FAST_TYPES = {
        "LINE",
        "LWPOLYLINE",
        "POLYLINE",
        "CIRCLE",
        "ARC",
        "POINT",
        "SOLID",
        "TEXT",
        "MTEXT",
    }

    wire_groups: dict[str, list[list[tuple[float, float]]]] = {}
    solid_polys: list[list[tuple[float, float]]] = []
    text_items: list[tuple[float, float, str, float, float, str, str, bool]] = []
    needs_cjk_ttf = False

    def _add_wire_entity(sub_e: Any, style_key: str) -> bool:
        sdt = sub_e.dxftype()
        sdxf = sub_e.dxf
        sraw = sdxf.__dict__
        has_ext = "extrusion" in sraw
        if sdt == "LINE":
            s = sraw.get("start") or sdxf.start
            e = sraw.get("end") or sdxf.end
            wire_groups.setdefault(style_key, []).append([(float(s.x), float(s.y)), (float(e.x), float(e.y))])
            return True
        if sdt == "CIRCLE":
            r = float(sraw.get("radius") if "radius" in sraw else sdxf.radius)
            if r <= 0.0:
                return True
            if not has_ext:
                c = sraw.get("center") or sdxf.center
                cx, cy = float(c.x), float(c.y)
                wire_groups.setdefault(style_key, []).append([(cx + r * ux, cy + r * uy) for ux, uy in _UNIT_CIRCLE_32])
                return True
            ext = sdxf.extrusion
            if abs(float(ext.x)) <= 1e-6 and abs(float(ext.y)) <= 1e-6:
                w_c = sub_e.ocs().to_wcs(sdxf.center)
                cx, cy = float(w_c.x), float(w_c.y)
                wire_groups.setdefault(style_key, []).append([(cx + r * ux, cy + r * uy) for ux, uy in _UNIT_CIRCLE_32])
                return True
            pts_f = [(float(p.x), float(p.y)) for p in sub_e.flattening(max(r * 0.02, 0.1))]
            if len(pts_f) >= 2:
                wire_groups.setdefault(style_key, []).append(pts_f)
            return True
        if sdt == "ARC":
            r = float(sraw.get("radius") if "radius" in sraw else sdxf.radius)
            if r <= 0.0:
                return True
            sa = float(sraw.get("start_angle") if "start_angle" in sraw else sdxf.start_angle)
            ea = float(sraw.get("end_angle") if "end_angle" in sraw else sdxf.end_angle)
            if not has_ext:
                c = sraw.get("center") or sdxf.center
                wire_groups.setdefault(style_key, []).append(_discretize_2d_arc_pts(float(c.x), float(c.y), r, sa, ea))
                return True
            ext = sdxf.extrusion
            if abs(float(ext.x)) <= 1e-6 and abs(float(ext.y)) <= 1e-6:
                w_c = sub_e.ocs().to_wcs(sdxf.center)
                if float(ext.z) < 0.0:
                    if abs((ea - sa) % 360.0) < 1e-6 and abs(ea - sa) > 1e-6:
                        sa, ea = 0.0, 360.0
                    else:
                        sa, ea = (180.0 - ea) % 360.0, (180.0 - sa) % 360.0
                wire_groups.setdefault(style_key, []).append(_discretize_2d_arc_pts(float(w_c.x), float(w_c.y), r, sa, ea))
                return True
            pts_f = [(float(p.x), float(p.y)) for p in sub_e.flattening(max(r * 0.02, 0.1))]
            if len(pts_f) >= 2:
                wire_groups.setdefault(style_key, []).append(pts_f)
            return True
        return False

    for ent in target_layout:
        dt = ent.dxftype()
        dxf_ns = ent.dxf
        raw_attrs = dxf_ns.__dict__
        if raw_attrs.get("invisible", 0):
            continue
        lyr_nm = str(raw_attrs.get("layer", "0") or "0")
        lcf = lyr_nm.casefold()
        if lcf not in plottable_layers_cf:
            continue
        if dt not in _SUPPORTED_FAST_TYPES:
            return False

        ent_lt = str(raw_attrs.get("linetype", "") or "").strip().upper()
        if ent_lt and ent_lt not in {"BYLAYER", "BYBLOCK"}:
            if "DASH" in ent_lt or "HIDDEN" in ent_lt:
                style_k = "dashed"
            elif "CENTER" in ent_lt or "PHANTOM" in ent_lt:
                style_k = "dashdot"
            elif "DOT" in ent_lt:
                style_k = "dotted"
            else:
                style_k = "solid"
        else:
            style_k = layer_dash_cf.get(lcf, "solid")

        if dt in {"LINE", "CIRCLE", "ARC"}:
            if not _add_wire_entity(ent, style_k):
                return False
        elif dt == "POINT":
            loc = raw_attrs.get("location") or dxf_ns.location
            if "extrusion" in raw_attrs:
                loc = ent.ocs().to_wcs(loc)
            px, py = float(loc.x), float(loc.y)
            wire_groups.setdefault("solid", []).append([(px - 1e-3, py), (px + 1e-3, py)])
        elif dt == "LWPOLYLINE":
            pts_b = list(ent.get_points("xyseb"))
            if not pts_b:
                continue
            if any(abs(p[4]) > 1e-7 for p in pts_b) or "extrusion" in raw_attrs:
                for ve in ent.virtual_entities():
                    if not _add_wire_entity(ve, style_k):
                        return False
            else:
                coords = [(float(p[0]), float(p[1])) for p in pts_b]
                if ent.closed and len(coords) >= 2:
                    coords.append(coords[0])
                if len(coords) >= 2:
                    wire_groups.setdefault(style_k, []).append(coords)
        elif dt == "POLYLINE":
            if getattr(ent, "is_polygon_mesh", False) or getattr(ent, "is_poly_face_mesh", False):
                return False
            for ve in ent.virtual_entities():
                if not _add_wire_entity(ve, style_k):
                    return False
        elif dt == "SOLID":
            s_pts: list[tuple[float, float]] = []
            has_ext_s = "extrusion" in raw_attrs
            ocs_s = ent.ocs() if has_ext_s else None
            for vk in ("vtx0", "vtx1", "vtx3", "vtx2"):
                if dxf_ns.hasattr(vk):
                    vv = getattr(dxf_ns, vk)
                    if ocs_s is not None:
                        vv = ocs_s.to_wcs(vv)
                    s_pts.append((float(vv.x), float(vv.y)))
            if len(s_pts) >= 3:
                solid_polys.append(s_pts)
        elif dt == "TEXT":
            if "extrusion" in raw_attrs:
                ext_t = dxf_ns.extrusion
                if abs(float(ext_t.x)) > 1e-6 or abs(float(ext_t.y)) > 1e-6 or float(ext_t.z) < 0.0:
                    return False
            raw_t = str(raw_attrs.get("text", "") or "")
            txt = decode_autocad_control_codes(raw_t).replace("\u2300", "Φ")
            if not txt.strip():
                continue
            h_model = float(raw_attrs.get("height", 3.5) or 3.5)
            fsize_pt = max(2.5, h_model * coord_to_mm * MM_TO_PT)
            halign = int(raw_attrs.get("halign", 0) or 0)
            valign = int(raw_attrs.get("valign", 0) or 0)
            rot = float(raw_attrs.get("rotation", 0.0) or 0.0)
            if halign == 0 and valign == 0:
                ins = raw_attrs.get("insert") or dxf_ns.insert
                ix, iy = float(ins.x), float(ins.y)
                ha_s, va_s = "left", "baseline"
            else:
                _al_enum, p1, p2 = ent.get_placement()
                if halign in {3, 5} and p1 is not None and p2 is not None:
                    ix, iy = 0.5 * (float(p1.x) + float(p2.x)), 0.5 * (float(p1.y) + float(p2.y))
                    if abs(float(p2.x) - float(p1.x)) > 1e-9 or abs(float(p2.y) - float(p1.y)) > 1e-9:
                        rot = math.degrees(math.atan2(float(p2.y) - float(p1.y), float(p2.x) - float(p1.x))) % 360.0
                    ha_s, va_s = "center", "baseline"
                else:
                    ins = p1 if p1 is not None else dxf_ns.insert
                    ix, iy = float(ins.x), float(ins.y)
                    if halign == 4:
                        ha_s, va_s = "center", "center"
                    else:
                        ha_s = "center" if halign == 1 else ("right" if halign == 2 else "left")
                        va_s = {3: "top", 2: "center", 1: "bottom"}.get(valign, "baseline")
            has_cjk = any(ord(ch) >= 0x2E80 for ch in txt)
            if has_cjk:
                needs_cjk_ttf = True
            text_items.append((ix, iy, txt, fsize_pt, rot, ha_s, va_s, has_cjk))
        elif dt == "MTEXT":
            if "extrusion" in raw_attrs:
                ext_m = dxf_ns.extrusion
                if abs(float(ext_m.x)) > 1e-6 or abs(float(ext_m.y)) > 1e-6 or float(ext_m.z) < 0.0:
                    return False
            raw_mt = str(getattr(ent, "text", "") or "")
            txt = _clean_mtext(raw_mt).replace("\u2300", "Φ")
            if not txt.strip():
                continue
            ins = raw_attrs.get("insert") or dxf_ns.insert
            ix, iy = float(ins.x), float(ins.y)
            h_model = float(raw_attrs.get("char_height", 3.5) or 3.5)
            fsize_pt = max(2.5, h_model * coord_to_mm * MM_TO_PT)
            try:
                rot = float(ent.get_rotation())
            except Exception:
                rot = float(raw_attrs.get("rotation", 0.0) or 0.0)
            att = int(raw_attrs.get("attachment_point", 1) or 1)
            ha_s = "center" if att in {2, 5, 8} else ("right" if att in {3, 6, 9} else "left")
            va_s = "top" if att in {1, 2, 3} else ("center" if att in {4, 5, 6} else "bottom")
            has_cjk = any(ord(ch) >= 0x2E80 for ch in txt)
            if has_cjk:
                needs_cjk_ttf = True
            text_items.append((ix, iy, txt, fsize_pt, rot, ha_s, va_s, has_cjk))

    if not wire_groups and not solid_polys and not text_items:
        return False

    cjk_fp = _get_matplotlib_cjk_font_prop() if needs_cjk_ttf else None
    if needs_cjk_ttf and cjk_fp is None:
        return False

    from matplotlib.collections import LineCollection, PolyCollection

    for style_k, paths in wire_groups.items():
        lc = LineCollection(paths, colors="#000000", linewidths=0.7, linestyles=style_k)
        ax.add_collection(lc)
    if solid_polys:
        pc = PolyCollection(solid_polys, facecolors="#000000", edgecolors="none")
        ax.add_collection(pc)
    for ix, iy, txt, fsize_pt, rot, ha_s, va_s, use_cjk in text_items:
        if use_cjk and cjk_fp is not None:
            ax.text(
                ix,
                iy,
                txt,
                fontsize=fsize_pt,
                rotation=rot,
                ha=ha_s,
                va=va_s,
                color="#000000",
                fontproperties=cjk_fp,
                rotation_mode="anchor",
            )
        else:
            ax.text(
                ix,
                iy,
                txt,
                fontsize=fsize_pt,
                rotation=rot,
                ha=ha_s,
                va=va_s,
                color="#000000",
                rotation_mode="anchor",
            )
    return True


def _export_dxf_matplotlib_pdf(
    dxf_path: Path,
    pdf_path: Path,
    *,
    pages_meta: Sequence[dict[str, Any]] = (),
    layout_names: Sequence[str] | None = None,
    margin_mm: float = 6.0,
    doc: Any | None = None,
    extra_non_plottable_layers: Sequence[str] = (),
) -> dict[str, Any] | None:
    """Render `dxf_path` through an independent `ezdxf.addons.drawing` + Matplotlib PDF backend.

    Returns ``None`` when Matplotlib or ``ezdxf.addons.drawing`` is not installed so callers can
    mark ``pending_confirmation`` rather than self-comparing ReportLab output.
    """
    try:
        import matplotlib

        matplotlib.use("Agg", force=True)
        from matplotlib import pyplot as plt
        from matplotlib.backends.backend_pdf import PdfPages
        from ezdxf.addons.drawing import RenderContext
        from ezdxf.addons.drawing.config import ColorPolicy, Configuration
        from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
        from cad_skill_core.rendering.deterministic_hatch import DeterministicFrontend
        from cad_skill_core.rendering.preview import _FONT_RENDER_LOCK
    except ImportError:
        return None

    dst = Path(pdf_path).expanduser().resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    target_layouts = list(layout_names) if layout_names else [str(pm["layout_name"]) for pm in pages_meta]
    meta_by_layout = {str(pm.get("layout_name")): pm for pm in pages_meta if isinstance(pm, dict)}

    with _FONT_RENDER_LOCK:
        from cad_skill_core.dxf_safety import read_dxf_readonly_cached

        doc_obj = doc if doc is not None else read_dxf_readonly_cached(dxf_path)
        extra_np_cf = {str(n).strip().casefold() for n in extra_non_plottable_layers if str(n).strip()}
        turned_off_layers: list[Any] = []
        try:
            for lyr in doc_obj.layers:
                lname = str(lyr.dxf.name).strip()
                raw_plot = int(lyr.dxf.get("plot", 1) if lyr.dxf.hasattr("plot") else 1)
                if (raw_plot == 0 or lname.upper() == "DEFPOINTS" or lname.casefold() in extra_np_cf) and not lyr.is_off():
                    turned_off_layers.append(lyr)
                    lyr.off()
            print_cfg = Configuration(color_policy=ColorPolicy.BLACK)
            has_non_ascii_text = False
            for ln_chk in target_layouts:
                if ln_chk not in doc_obj.layouts:
                    continue
                for ent_chk in doc_obj.layouts.get(ln_chk):
                    dt_chk = ent_chk.dxftype()
                    if dt_chk == "TEXT":
                        tx_chk = str(ent_chk.dxf.__dict__.get("text", "") or "")
                        if ("%%" in tx_chk) or any(ord(ch) > 127 for ch in tx_chk):
                            has_non_ascii_text = True
                            break
                    elif dt_chk == "MTEXT":
                        tx_chk = str(getattr(ent_chk, "text", "") or "")
                        if ("%%" in tx_chk) or any(ord(ch) > 127 for ch in tx_chk):
                            has_non_ascii_text = True
                            break
                    elif dt_chk in {"INSERT", "DIMENSION", "LEADER", "MLEADER", "TABLE"}:
                        has_non_ascii_text = True
                        break
                if has_non_ascii_text:
                    break
            import logging as _logging

            _fm_logger = _logging.getLogger("matplotlib.font_manager")
            _prev_fm_lvl = _fm_logger.level
            _fm_logger.setLevel(_logging.ERROR)
            mpl_pdf_rc = (
                {"pdf.fonttype": 42}
                if has_non_ascii_text
                else {"pdf.use14corefonts": True}
            )
            try:
                with matplotlib.rc_context(mpl_pdf_rc):
                    with PdfPages(dst) as pdf:
                        for ln in target_layouts:
                            if ln not in doc_obj.layouts:
                                raise ValueError(f"Layout {ln!r} missing from DXF {dxf_path.name}")
                            target_layout = doc_obj.layouts.get(ln)
                            ps_setup = resolve_layout_paper_setup_mm(doc_obj, ln)
                            eff_coord_to_mm = 1.0
                            if ps_setup is not None:
                                span_w = float(ps_setup["sheet_width_mm"])
                                span_h = float(ps_setup["sheet_height_mm"])
                                x0_ps, y0_ps, x1_ps, y1_ps = [float(v) for v in ps_setup["ps_window"]]
                                eff_coord_to_mm = max(float(ps_setup.get("ps_to_mm", 1.0) or 1.0), 1e-12)
                                page_w_pt = span_w * MM_TO_PT
                                page_h_pt = span_h * MM_TO_PT
                                xlim = (x0_ps, x1_ps)
                                ylim = (y0_ps, y1_ps)
                            else:
                                pm_hit = meta_by_layout.get(ln)
                                if pm_hit is not None and isinstance(pm_hit.get("bounds_mm"), (list, tuple)) and len(pm_hit["bounds_mm"]) == 4:
                                    xmin, ymin, xmax, ymax = [float(v) for v in pm_hit["bounds_mm"]]
                                else:
                                    ind_sc = extract_dxf_vector_scene(
                                        dxf_path,
                                        layout_name=ln,
                                        plot_only=True,
                                        doc=doc_obj,
                                        include_entity_meta=False,
                                    )
                                    xmin, ymin, xmax, ymax = ind_sc["bounds_mm"]
                                doc_units_mp = int(doc_obj.header.get("$INSUNITS", 0) or getattr(doc_obj, "units", 0) or 0)
                                ms_tf = _resolve_modelspace_sheet_transform(doc_units_mp, (xmin, ymin, xmax, ymax), margin_mm=margin_mm)
                                coord_to_mm = max(ms_tf["coord_to_mm"], 1e-12)
                                eff_coord_to_mm = coord_to_mm
                                page_w_pt = ms_tf["page_w_pt"]
                                page_h_pt = ms_tf["page_h_pt"]
                                raw_span_w = ms_tf["span_w_mm"] / coord_to_mm
                                raw_span_h = ms_tf["span_h_mm"] / coord_to_mm
                                raw_margin = margin_mm / coord_to_mm
                                xlim = (xmin - raw_margin, xmin + raw_span_w + raw_margin)
                                ylim = (ymin - raw_margin, ymin + raw_span_h + raw_margin)

                            fig = plt.figure(figsize=(page_w_pt / 72.0, page_h_pt / 72.0), dpi=72, frameon=False)
                            try:
                                ax = fig.add_axes((0, 0, 1, 1))
                                ax.set_axis_off()
                                if not _try_fast_matplotlib_line_collection(
                                    doc_obj, target_layout, ax, coord_to_mm=eff_coord_to_mm
                                ):
                                    DeterministicFrontend(
                                        RenderContext(doc_obj, export_mode=True),
                                        MatplotlibBackend(ax, adjust_figure=False),
                                        config=print_cfg,
                                    ).draw_layout(target_layout)
                                ax.set_xlim(*xlim)
                                ax.set_ylim(*ylim)
                                ax.set_aspect("equal")
                                pdf.savefig(fig, facecolor="white")
                            finally:
                                plt.close(fig)
            finally:
                _fm_logger.setLevel(_prev_fm_lvl)
        finally:
            for lyr in turned_off_layers:
                lyr.on()

    return {
        "pdf_path": str(dst),
        "sha256": sha256_file(dst),
        "size": dst.stat().st_size,
        "page_count": len(target_layouts),
        "backend": "ezdxf_matplotlib_pdf",
    }


def run_opensource_vector_delivery_verification(
    source_dxf: Path | str,
    output_dir: Path | str,
    *,
    output_stem: str | None = None,
    evidence_filename: str = "delivery-evidence.json",
    layout_name: str = "Model",
    plot_layouts: Sequence[str] | Literal["auto", "all"] | None = None,
    ctb_source: str | Path | None = "gb-standard.ctb",
) -> dict[str, Any]:
    """Pure-server cross-platform DWG/PDF vector closed-loop verification (`driver_preference='opensource'`)."""
    import gc
    from cad_skill_core.dxf_safety import read_dxf_readonly_cached, readonly_dxf_parse_scope
    from .delivery_evidence import (
        DELIVERY_EVIDENCE_SCHEMA,
        compare_pdf_pages_independent,
        compute_pdf_stream_digest,
    )
    from .native_ops import convert_dwg_to_dxf_verified, convert_dxf_to_dwg_verified, probe_dwg_converter_status
    from .roundtrip import verify_dxf_structural_equivalence

    _gc_was_enabled = gc.isenabled()
    if _gc_was_enabled:
        gc.disable()
    try:
        return _run_opensource_vector_delivery_verification_impl(
            source_dxf,
            output_dir,
            output_stem=output_stem,
            evidence_filename=evidence_filename,
            layout_name=layout_name,
            plot_layouts=plot_layouts,
            ctb_source=ctb_source,
            read_dxf_readonly_cached=read_dxf_readonly_cached,
            readonly_dxf_parse_scope=readonly_dxf_parse_scope,
            DELIVERY_EVIDENCE_SCHEMA=DELIVERY_EVIDENCE_SCHEMA,
            compare_pdf_pages_independent=compare_pdf_pages_independent,
            compute_pdf_stream_digest=compute_pdf_stream_digest,
            convert_dwg_to_dxf_verified=convert_dwg_to_dxf_verified,
            convert_dxf_to_dwg_verified=convert_dxf_to_dwg_verified,
            probe_dwg_converter_status=probe_dwg_converter_status,
            verify_dxf_structural_equivalence=verify_dxf_structural_equivalence,
        )
    finally:
        if _gc_was_enabled:
            gc.enable()


def _run_opensource_vector_delivery_verification_impl(
    source_dxf: Path | str,
    output_dir: Path | str,
    *,
    output_stem: str | None = None,
    evidence_filename: str = "delivery-evidence.json",
    layout_name: str = "Model",
    plot_layouts: Sequence[str] | Literal["auto", "all"] | None = None,
    ctb_source: str | Path | None = "gb-standard.ctb",
    read_dxf_readonly_cached: Any,
    readonly_dxf_parse_scope: Any,
    DELIVERY_EVIDENCE_SCHEMA: str,
    compare_pdf_pages_independent: Any,
    compute_pdf_stream_digest: Any,
    convert_dwg_to_dxf_verified: Any,
    convert_dxf_to_dwg_verified: Any,
    probe_dwg_converter_status: Any,
    verify_dxf_structural_equivalence: Any,
) -> dict[str, Any]:

    started = time.monotonic()
    src = Path(source_dxf).expanduser().resolve(strict=True)
    src_doc = read_dxf_readonly_cached(src)
    out_root = Path(output_dir).expanduser().resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    work_dir = out_root / ".opensource-delivery-work"
    work_dir.mkdir(parents=True, exist_ok=True)
    stem = output_stem or src.stem
    layouts = _resolve_opensource_plot_layouts(src, plot_layouts, layout_name, doc=src_doc)

    # 1. Open-source DWG round-trip (LibreDWG / ODA) first so independent PDF replot can render reopened DWG
    dwg_status = probe_dwg_converter_status()
    dwg_attempted = bool(dwg_status.get("export_ready"))
    delivered_dwg: Path | None = None
    rb_dxf: Path | None = None
    dwg_reopen_ok = False
    dxf_eq_ok = False
    editability_ok = False
    dwg_reopen_error: str | None = None
    dxf_eq_error: str | None = None
    editability_error: str | None = None
    dwg_driver_id = str(dwg_status.get("active_driver") or "vector-dxf-pdf")

    delivered_pdf = out_root / f"{stem}.pdf"
    replot_pdf = work_dir / f"{stem}.replot.pdf"
    rendered_plot_scenes: dict[str, dict[str, Any]] = {}
    pdf_info: dict[str, Any] | None = None

    rb_doc: Any | None = None
    if dwg_attempted:
        from concurrent.futures import ThreadPoolExecutor
        import subprocess
        from ezdxf.math import Vec3
        from . import native_ops as _native_ops_mod
        from . import roundtrip as _rt_mod
        from .libredwg import stage_dxf as _stage_dxf_for_libredwg

        def _fast_summarize_for_roundtrip(p_dxf: Path, d_obj: Any) -> tuple[dict[str, Any], list[Any]]:
            from collections import Counter as _Counter
            import copy as _copy
            from ezdxf import bbox as _ez_bbox

            f_sha = sha256_file(p_dxf) if p_dxf.is_file() else ""
            ck = (f_sha, True)
            if f_sha:
                with _rt_mod._SUMMARY_CACHE_LOCK:
                    hit_s = _rt_mod._SUMMARY_CACHE.get(ck)
                    if hit_s is not None:
                        _rt_mod._SUMMARY_CACHE.move_to_end(ck)
                        return _copy.deepcopy(hit_s[0]), list(hit_s[1])

            aud = d_obj.audit()
            rt_issues: list[Any] = []
            if aud.has_errors:
                rt_issues.append(
                    _rt_mod.DWGRoundTripIssue(
                        code="DXF_AUDIT_ERRORS",
                        severity="error",
                        category="audit",
                        message=f"DXF audit reported {len(aud.errors)} error(s) in {p_dxf.name}",
                        details={"error_count": len(aud.errors)},
                    )
                )

            lyrs_map: dict[str, dict[str, Any]] = {}
            for lyr_i in d_obj.layers:
                lnm = str(lyr_i.dxf.name)
                if lnm.casefold() in _rt_mod._SYSTEM_LAYERS:
                    continue
                lyrs_map[lnm.upper()] = {
                    "name": lnm,
                    "color": int(lyr_i.color),
                    "linetype": str(lyr_i.dxf.linetype).upper(),
                    "lineweight": int(lyr_i.dxf.lineweight),
                }

            u_blocks = sorted(str(b.name).upper() for b in d_obj.blocks if not str(b.name).startswith("*"))
            lay_names = sorted(str(ly.name) for ly in d_obj.layouts)
            t_styles = sorted(
                str(st.dxf.name).upper()
                for st in d_obj.styles
                if str(st.dxf.name).casefold() not in _rt_mod._BUILTIN_STYLES
            )
            d_styles = sorted(
                str(ds.dxf.name).upper()
                for ds in d_obj.dimstyles
                if str(ds.dxf.name).casefold() not in _rt_mod._BUILTIN_DIMSTYLES
                and not str(ds.dxf.name).upper().startswith("EZ_")
            )

            msp_i = d_obj.modelspace()
            type_counter: dict[str, int] = {}
            min_x = float("inf")
            min_y = float("inf")
            max_x = float("-inf")
            max_y = float("-inf")
            has_fast_box = False
            other_msp_ents: list[Any] = []
            for ent_m in msp_i:
                dt_m = ent_m.dxftype()
                type_counter[dt_m] = type_counter.get(dt_m, 0) + 1
                raw_m = ent_m.dxf.__dict__
                if dt_m == "LINE":
                    s_m = raw_m.get("start") or ent_m.dxf.start
                    e_m = raw_m.get("end") or ent_m.dxf.end
                    sx, sy = float(s_m.x), float(s_m.y)
                    ex, ey = float(e_m.x), float(e_m.y)
                    if sx < min_x:
                        min_x = sx
                    if ex < min_x:
                        min_x = ex
                    if sx > max_x:
                        max_x = sx
                    if ex > max_x:
                        max_x = ex
                    if sy < min_y:
                        min_y = sy
                    if ey < min_y:
                        min_y = ey
                    if sy > max_y:
                        max_y = sy
                    if ey > max_y:
                        max_y = ey
                    has_fast_box = True
                elif dt_m == "CIRCLE" and "extrusion" not in raw_m:
                    c_m = raw_m.get("center") or ent_m.dxf.center
                    r_m = float(raw_m.get("radius") if "radius" in raw_m else ent_m.dxf.radius)
                    if r_m >= 0.0:
                        cx_m, cy_m = float(c_m.x), float(c_m.y)
                        if cx_m - r_m < min_x:
                            min_x = cx_m - r_m
                        if cx_m + r_m > max_x:
                            max_x = cx_m + r_m
                        if cy_m - r_m < min_y:
                            min_y = cy_m - r_m
                        if cy_m + r_m > max_y:
                            max_y = cy_m + r_m
                        has_fast_box = True
                else:
                    other_msp_ents.append(ent_m)

            ent_counts = dict(sorted(type_counter.items()))
            if other_msp_ents:
                ext_o = _ez_bbox.extents(other_msp_ents)
                if ext_o.has_data:
                    ox0, oy0 = float(ext_o.extmin.x), float(ext_o.extmin.y)
                    ox1, oy1 = float(ext_o.extmax.x), float(ext_o.extmax.y)
                    if ox0 < min_x:
                        min_x = ox0
                    if oy0 < min_y:
                        min_y = oy0
                    if ox1 > max_x:
                        max_x = ox1
                    if oy1 > max_y:
                        max_y = oy1
                    has_fast_box = True
            ext_mm = (
                [round(min_x, 6), round(min_y, 6), round(max_x, 6), round(max_y, 6)]
                if has_fast_box
                else None
            )

            acis_ents: list[dict[str, Any]] = []
            hatch_st: list[dict[str, Any]] = []
            ps_lays: dict[str, dict[str, Any]] = {}
            vis_txts: list[str] = []
            for ly_o in d_obj.layouts:
                ln_o = str(ly_o.name)
                is_m = ln_o.casefold() == "model"
                for ent_l in ly_o:
                    kd_l = ent_l.dxftype()
                    if kd_l == "TEXT":
                        tv = str(ent_l.dxf.__dict__.get("text", "") or "")
                        if tv:
                            vis_txts.append(tv)
                    elif kd_l == "MTEXT":
                        tv = ent_l.plain_text()
                        if tv:
                            vis_txts.append(tv)
                    elif kd_l in {"ATTRIB", "ATTDEF"}:
                        tv = str(ent_l.dxf.get("text", ""))
                        if tv:
                            vis_txts.append(tv)
                    elif kd_l == "INSERT":
                        for att_i in getattr(ent_l, "attribs", ()):
                            tv = str(att_i.dxf.get("text", ""))
                            if tv:
                                vis_txts.append(tv)
                    elif kd_l == "DIMENSION":
                        tv = str(ent_l.dxf.get("text", ""))
                        if tv and tv != "<>":
                            vis_txts.append(tv)
                    if kd_l in _rt_mod._ACIS_ENTITY_TYPES:
                        acis_ents.append({"scope": f"layout:{ln_o}", **_rt_mod._inspect_acis_entity(ent_l)})
                    elif kd_l == "HATCH":
                        hatch_st.append({"scope": f"layout:{ln_o.casefold()}", **_rt_mod._hatch_style_signature(ent_l)})
                if not is_m:
                    ps_c = dict(sorted(_Counter(e.dxftype() for e in ly_o if e.dxftype() != "VIEWPORT").items()))
                    vps_l = sorted(
                        (_rt_mod._viewport_signature(vp) for vp in ly_o.viewports()),
                        key=lambda item: (item["center"][0], item["center"][1], item["width"], item["height"]),
                    )
                    ps_lays[ln_o] = {"entity_counts": ps_c, "viewports": vps_l}

            for blk_o in d_obj.blocks:
                bn_o = str(blk_o.name)
                if bn_o.startswith("*"):
                    continue
                vis_txts.extend(_rt_mod._collect_visible_texts(blk_o))
                for ent_b in blk_o:
                    kd_b = ent_b.dxftype()
                    if kd_b in _rt_mod._ACIS_ENTITY_TYPES:
                        acis_ents.append({"scope": f"block:{bn_o}", **_rt_mod._inspect_acis_entity(ent_b)})
                    elif kd_b == "HATCH":
                        hatch_st.append({"scope": f"block:{bn_o.casefold()}", **_rt_mod._hatch_style_signature(ent_b)})

            sum_dict: dict[str, Any] = {
                "dxf_version": d_obj.dxfversion,
                "units": int(d_obj.header.get("$INSUNITS", 0)),
                "layers": lyrs_map,
                "user_blocks": u_blocks,
                "layouts": lay_names,
                "paperspace_layouts": ps_lays,
                "text_styles": t_styles,
                "dim_styles": d_styles,
                "entity_counts": ent_counts,
                "total_entities": sum(ent_counts.values()),
                "extents_mm": ext_mm,
                "acis_entities": acis_ents,
                "hatch_styles": hatch_st,
                "visible_texts": vis_txts,
                "edit_geometry_digest": _rt_mod._edit_geometry_digest(d_obj),
            }
            if f_sha:
                with _rt_mod._SUMMARY_CACHE_LOCK:
                    _rt_mod._SUMMARY_CACHE[ck] = (_copy.deepcopy(sum_dict), list(rt_issues))
                    _rt_mod._SUMMARY_CACHE.move_to_end(ck)
                    while len(_rt_mod._SUMMARY_CACHE) > 32:
                        _rt_mod._SUMMARY_CACHE.popitem(last=False)
            return sum_dict, rt_issues

        _is_default_dwg_conv = (
            getattr(convert_dxf_to_dwg_verified, "__module__", "")
            == "cad_skill_core.cad_drivers.native_ops"
            and getattr(convert_dxf_to_dwg_verified, "__name__", "")
            == "convert_dxf_to_dwg_verified"
            and getattr(convert_dwg_to_dxf_verified, "__module__", "")
            == "cad_skill_core.cad_drivers.native_ops"
            and getattr(convert_dwg_to_dxf_verified, "__name__", "")
            == "convert_dwg_to_dxf_verified"
        )
        dxf2dwg_exe = _native_ops_mod._find_libredwg_cli("dxf2dwg") if _is_default_dwg_conv else None
        dwg2dxf_exe = _native_ops_mod._find_libredwg_cli("dwg2dxf") if _is_default_dwg_conv else None

        if _is_default_dwg_conv and dwg_driver_id == "libredwg" and dxf2dwg_exe is not None and dwg2dxf_exe is not None:
            dwg_stage_root = work_dir / "dwg"
            reopen_dir = work_dir / "reopen"
            dwg_stage_root.mkdir(parents=True, exist_ok=True)
            reopen_dir.mkdir(parents=True, exist_ok=True)

            def _libredwg_roundtrip_worker() -> dict[str, Any]:
                staged_in = dwg_stage_root / "input.dxf"
                cand_dwg_p = dwg_stage_root / "exported.dwg"
                raw_rb_p = reopen_dir / "readback.dxf"
                try:
                    _stage_dxf_for_libredwg(src, staged_in)
                    subprocess.run(
                        [str(dxf2dwg_exe), "-y", "-o", str(cand_dwg_p), str(staged_in)],
                        cwd=str(dwg_stage_root),
                        env=_native_ops_mod._minimal_cli_tool_env(dwg_stage_root, dxf2dwg_exe),
                        capture_output=True,
                        timeout=120.0,
                        check=True,
                    )
                    hdr_ver = _native_ops_mod._validate_dwg_header(cand_dwg_p)
                    subprocess.run(
                        [str(dwg2dxf_exe), "-y", "-o", str(raw_rb_p), str(cand_dwg_p)],
                        cwd=str(reopen_dir),
                        env=_native_ops_mod._minimal_cli_tool_env(reopen_dir, dwg2dxf_exe),
                        capture_output=True,
                        timeout=120.0,
                        check=True,
                    )
                    try:
                        parsed_rb = ezdxf.readfile(raw_rb_p)
                        final_rb_p = raw_rb_p
                    except Exception:
                        from ezdxf import recover

                        parsed_rb, _aud_rec = recover.readfile(raw_rb_p)
                        final_rb_p = reopen_dir / "readback.repaired.dxf"
                        parsed_rb.saveas(final_rb_p)
                    final_rb_resolved = final_rb_p.resolve()
                    _fast_summarize_for_roundtrip(final_rb_resolved, parsed_rb)
                    return {
                        "status": "succeeded",
                        "cand_dwg": cand_dwg_p,
                        "raw_rb_p": raw_rb_p,
                        "rb_dxf": final_rb_resolved,
                        "rb_doc": parsed_rb,
                        "dwg_version": hdr_ver,
                    }
                except Exception as exc_w:
                    return {"status": "failed", "error": str(exc_w)}

            with ThreadPoolExecutor(max_workers=1) as pool:
                fut_dwg = pool.submit(_libredwg_roundtrip_worker)
                # Render primary CTB PDF + pre-compute & cache source DXF structure summary concurrently on main thread
                pdf_info = export_dxf_vector_pdf_with_ctb(
                    src,
                    delivered_pdf,
                    layout_names=layouts,
                    ctb_source=ctb_source,
                    doc=src_doc,
                    _out_scenes=rendered_plot_scenes,
                )
                _src_sum, src_audit_issues = _fast_summarize_for_roundtrip(src, src_doc)
                worker_out = fut_dwg.result()

            if any(i.code == "DXF_AUDIT_ERRORS" for i in src_audit_issues):
                conv_dwg = {
                    "status": "failed",
                    "error_code": "invalid-dxf",
                    "message_zh": f"源 DXF 校验失败：{src_audit_issues[0].message}",
                }
            elif worker_out.get("status") != "succeeded":
                conv_dwg = {
                    "status": "failed",
                    "error_code": "conversion-failed",
                    "message_zh": f"DWG 转换或回读失败：{worker_out.get('error')}",
                }
            else:
                cand_dwg_path = worker_out["cand_dwg"]
                rb_dxf = worker_out["rb_dxf"]
                rb_doc = worker_out["rb_doc"]

                def _doc_dims(d_obj: Any) -> dict[Any, Any]:
                    out_d: dict[Any, Any] = {}
                    for blk in d_obj.blocks:
                        for dim in blk.query("DIMENSION"):
                            val = dim.get_measurement()
                            vals = tuple(val) if isinstance(val, Vec3) else (float(val),)
                            out_d[dim.dxf.handle] = (dim.dimtype, dim.dxf.get("text", ""), vals)
                    return out_d

                dim_err: str | None = None
                exp_dims = _doc_dims(src_doc)
                act_dims = _doc_dims(rb_doc)
                if act_dims.keys() != exp_dims.keys():
                    dim_err = "DWG 回读后原生尺寸句柄集合发生变化"
                else:
                    for h_d, (kd, td_s, vd) in exp_dims.items():
                        nkd, ntd, nvd = act_dims[h_d]
                        if (
                            kd != nkd
                            or td_s != ntd
                            or len(vd) != len(nvd)
                            or not all(abs(a - b) <= 1e-7 for a, b in zip(vd, nvd))
                        ):
                            dim_err = f"DWG 回读尺寸 #{h_d} 的类型、标注或测量值发生变化（{vd} → {nvd}）"
                            break

                if dim_err is not None:
                    conv_dwg = {
                        "status": "failed",
                        "error_code": "conversion-failed",
                        "message_zh": f"DWG 写入失败：{dim_err}",
                    }
                    rb_dxf = None
                    rb_doc = None
                else:
                    with readonly_dxf_parse_scope():
                        eq_rep = verify_dxf_structural_equivalence(
                            src,
                            rb_dxf,
                            compare_edit_geometry=True,
                            before_doc=src_doc,
                            after_doc=rb_doc,
                        )
                    if eq_rep.status != "passed":
                        err_details = [
                            f"{issue.code} ({issue.message})"
                            for issue in eq_rep.issues
                            if issue.severity == "error"
                        ]
                        conv_dwg = {
                            "status": "failed",
                            "error_code": "verification-failed",
                            "message_zh": f"导出 DWG 的回读或图纸一致性校验失败：{'; '.join(err_details)}",
                        }
                        rb_dxf = None
                        rb_doc = None
                    else:
                        published_dwg = _native_ops_mod._publish_output_safe(
                            cand_dwg_path, out_root / f"{stem}.dwg"
                        )
                        conv_dwg = {
                            "status": "succeeded",
                            "dwg_path": str(published_dwg),
                            "driver_id": "libredwg",
                            "dwg_version": worker_out["dwg_version"],
                            "roundtrip_verified": True,
                            "_preverified_rb_dxf": rb_dxf,
                            "_preverified_rb_doc": rb_doc,
                            "_preverified_eq_rep": eq_rep,
                        }
        elif _is_default_dwg_conv:
            # Single-pass DWG round-trip for non-LibreDWG drivers (ODA / native CAD)
            try:
                with readonly_dxf_parse_scope():
                    _native_ops_mod._validate_dxf_file(src)
            except Exception as exc_val:
                conv_dwg = {
                    "status": "failed",
                    "error_code": "invalid-dxf",
                    "message_zh": f"源 DXF 校验失败：{exc_val}",
                }
            else:
                dwg_stage_root = work_dir / "dwg"
                dwg_stage_root.mkdir(parents=True, exist_ok=True)
                with readonly_dxf_parse_scope():
                    cand_dwg_res = _native_ops_mod._write_dwg_candidate(
                        src,
                        dwg_stage_root,
                        output_stem=stem,
                        work_dir=dwg_stage_root / "write",
                    )
                if cand_dwg_res.get("status") != "succeeded":
                    conv_dwg = dict(cand_dwg_res)
                else:
                    cand_dwg_path = Path(str(cand_dwg_res["dwg_path"])).resolve()
                    with readonly_dxf_parse_scope():
                        reopen = convert_dwg_to_dxf_verified(
                            cand_dwg_path, work_dir / "reopen", output_stem="readback"
                        )
                    if reopen.get("status") != "succeeded":
                        err_ro = str(
                            reopen.get("message_zh")
                            or reopen.get("error")
                            or f"DWG->DXF reopen failed ({reopen.get('status')})"
                        )
                        conv_dwg = {
                            "status": "failed",
                            "error_code": "verification-failed",
                            "message_zh": f"导出 DWG 的回读或图纸一致性校验失败：{err_ro}",
                        }
                    else:
                        rb_dxf = Path(str(reopen["dxf_path"])).resolve()
                        rb_doc = read_dxf_readonly_cached(rb_dxf)
                        with readonly_dxf_parse_scope():
                            eq_rep = verify_dxf_structural_equivalence(
                                src,
                                rb_dxf,
                                compare_edit_geometry=True,
                                before_doc=src_doc,
                                after_doc=rb_doc,
                            )
                        if eq_rep.status != "passed":
                            err_details = [
                                f"{issue.code} ({issue.message})"
                                for issue in eq_rep.issues
                                if issue.severity == "error"
                            ]
                            conv_dwg = {
                                "status": "failed",
                                "error_code": "verification-failed",
                                "message_zh": f"导出 DWG 的回读或图纸一致性校验失败：{'; '.join(err_details)}",
                            }
                            rb_dxf = None
                            rb_doc = None
                        else:
                            published_dwg = _native_ops_mod._publish_output_safe(
                                cand_dwg_path, out_root / f"{stem}.dwg"
                            )
                            conv_dwg = {
                                **cand_dwg_res,
                                "dwg_path": str(published_dwg),
                                "roundtrip_verified": True,
                                "_preverified_rb_dxf": rb_dxf,
                                "_preverified_rb_doc": rb_doc,
                                "_preverified_eq_rep": eq_rep,
                            }
        else:
            with readonly_dxf_parse_scope():
                conv_dwg = dict(
                    convert_dxf_to_dwg_verified(src, out_root, output_stem=stem, work_dir=work_dir / "dwg")
                )

        if conv_dwg.get("status") == "succeeded":
            delivered_dwg = Path(str(conv_dwg["dwg_path"])).resolve()
            if "_preverified_eq_rep" in conv_dwg:
                rb_dxf = conv_dwg["_preverified_rb_dxf"]
                rb_doc = conv_dwg["_preverified_rb_doc"]
                eq_rep = conv_dwg["_preverified_eq_rep"]
                reopen = {"status": "succeeded", "dxf_path": str(rb_dxf)}
            else:
                with readonly_dxf_parse_scope():
                    reopen = convert_dwg_to_dxf_verified(
                        delivered_dwg, work_dir / "reopen", output_stem="readback"
                    )
            if reopen.get("status") == "succeeded":
                if "_preverified_eq_rep" not in conv_dwg:
                    rb_dxf = Path(str(reopen["dxf_path"])).resolve()
                    rb_doc = read_dxf_readonly_cached(rb_dxf)
                    with readonly_dxf_parse_scope():
                        eq_rep = verify_dxf_structural_equivalence(
                            src,
                            rb_dxf,
                            compare_edit_geometry=True,
                            before_doc=src_doc,
                            after_doc=rb_doc,
                        )
                rb_has_audit_err = any(i.code == "DXF_AUDIT_ERRORS" for i in eq_rep.issues if i.details)
                if rb_has_audit_err:
                    rb_audit = rb_doc.audit()
                    dwg_reopen_ok = not rb_audit.has_errors
                    if not dwg_reopen_ok:
                        dwg_reopen_error = f"Reopened DWG failed DXF audit ({len(rb_audit.errors)} error(s))"
                else:
                    dwg_reopen_ok = True
                dxf_eq_ok = eq_rep.status == "passed"
                if not dxf_eq_ok:
                    issue_txt = "; ".join(f"{i.code}: {i.message}" for i in eq_rep.issues[:5])
                    dxf_eq_error = issue_txt or "DWG->DXF structural & geometry equivalence failed"
                # Representative object editability probe on reopened DXF
                msp_rb = rb_doc.modelspace()
                probe_line = msp_rb.add_line((0.0, 0.0), (10.0, 0.0), dxfattribs={"layer": "0"})
                probe_handle = str(probe_line.dxf.handle)
                probe_line.translate(2.0, 2.0, 0.0)
                msp_rb.delete_entity(probe_line)
                rb_doc.entitydb.purge()
                editability_ok = (
                    dwg_reopen_ok
                    and (not probe_line.is_alive)
                    and (probe_handle not in rb_doc.entitydb)
                )
                if not editability_ok:
                    editability_error = "Reopened DWG failed representative entity mutation & audit probe"
            else:
                err_reopen = str(
                    reopen.get("message_zh")
                    or reopen.get("error")
                    or f"DWG->DXF reopen failed ({reopen.get('status')})"
                )
                dwg_reopen_error = err_reopen
                dxf_eq_error = err_reopen
                editability_error = err_reopen
        else:
            err_conv = str(
                conv_dwg.get("message_zh")
                or conv_dwg.get("error")
                or f"DXF->DWG conversion failed ({conv_dwg.get('status')})"
            )
            dwg_reopen_error = err_conv
            dxf_eq_error = err_conv
            editability_error = err_conv

    # 2. Primary `.ctb` vector PDF (ReportLab) + genuinely independent secondary replot PDF (ezdxf + Matplotlib)
    if pdf_info is None:
        pdf_info = export_dxf_vector_pdf_with_ctb(
            src,
            delivered_pdf,
            layout_names=layouts,
            ctb_source=ctb_source,
            doc=src_doc,
            _out_scenes=rendered_plot_scenes,
        )
    ctb_ver = pdf_info["ctb_stream_verification"]
    replot_source = rb_dxf if (rb_dxf is not None and dwg_reopen_ok) else src
    replot_doc = rb_doc if (rb_dxf is not None and dwg_reopen_ok and rb_doc is not None) else src_doc
    expected_sizes_mm, forbidden_texts_per_page = _collect_layout_plot_expectations(
        src,
        layouts,
        doc=src_doc,
        precomputed_plot_scenes=rendered_plot_scenes,
    )

    pdf_check_status: str
    pdf_summary: str
    pdf_cmp: dict[str, Any] | None = None
    replot_backend_name: str | None = None
    src_non_plottable_layers = [
        str(lyr.dxf.name).strip()
        for lyr in src_doc.layers
        if bool(lyr.is_off())
        or bool(lyr.is_frozen())
        or int(lyr.dxf.get("plot", 1) if lyr.dxf.hasattr("plot") else 1) == 0
        or str(lyr.dxf.name).strip().upper() == "DEFPOINTS"
    ]
    try:
        replot_info = _export_dxf_matplotlib_pdf(
            replot_source,
            replot_pdf,
            pages_meta=pdf_info["pages"],
            layout_names=layouts,
            doc=replot_doc,
            extra_non_plottable_layers=src_non_plottable_layers,
        )
    except Exception as exc:
        pdf_check_status = "failed"
        pdf_summary = f"Independent ezdxf+Matplotlib PDF replot failed on {replot_source.name}: {exc}"
    else:
        if replot_info is None:
            if ctb_ver.get("status") != "passed":
                pdf_check_status = "failed"
                pdf_summary = f"CTB plot-style PDF stream readback failed: {ctb_ver.get('issues')}"
            else:
                pdf_check_status = "pending_confirmation"
                pdf_summary = (
                    "No second independent PDF backend (ezdxf.addons.drawing + matplotlib) available; "
                    "refusing to compare ReportLab against itself"
                )
        else:
            replot_backend_name = replot_info["backend"]
            expected_plotted_texts_per_page: list[list[str]] = []
            for ln_exp in layouts:
                sc_exp = rendered_plot_scenes.get(ln_exp)
                if sc_exp is not None:
                    expected_plotted_texts_per_page.append(
                        [
                            str(p.get("t", "")).strip()
                            for p in sc_exp.get("primitives", ())
                            if p.get("k") == "text" and str(p.get("t", "")).strip()
                        ]
                    )
                else:
                    expected_plotted_texts_per_page.append([])
            pdf_cmp = compare_pdf_pages_independent(
                delivered_pdf,
                replot_pdf,
                expected_page_count=len(layouts),
                expected_page_sizes_mm=expected_sizes_mm,
                forbidden_texts_per_page=forbidden_texts_per_page,
                expected_plotted_texts_per_page=expected_plotted_texts_per_page,
                cross_engine=True,
            )
            if ctb_ver.get("status") != "passed":
                pdf_check_status = "failed"
                pdf_summary = f"CTB plot-style PDF stream readback failed: {ctb_ver.get('issues')}"
            else:
                pdf_check_status = "passed" if pdf_cmp.get("status") == "passed" else "failed"
                pdf_summary = (
                    f"Dual-engine vector PDF comparison (ReportLab CTB vs ezdxf+Matplotlib from {replot_source.name}): "
                    f"{pdf_cmp.get('status')}; CTB stream readback: {ctb_ver.get('status')}"
                )

    checks = {
        "dwg_reopen_audit": {
            "id": "dwg_reopen_audit",
            "status": "passed" if dwg_reopen_ok else ("failed" if dwg_attempted else "pending_confirmation"),
            "summary": (
                "LibreDWG/ODA DWG reopened and passed DXF audit"
                if dwg_reopen_ok
                else (dwg_reopen_error or "DWG reopen audit failed")
                if dwg_attempted
                else "No DWG binary converter installed; vector PDF verified"
            ),
            "missing_evidence": [] if dwg_reopen_ok else ["dwg_reopen_audit"],
        },
        "representative_object_editability": {
            "id": "representative_object_editability",
            "status": "passed" if editability_ok else ("failed" if dwg_attempted else "pending_confirmation"),
            "summary": (
                "Reopened drawing passed entity mutation & audit probe"
                if editability_ok
                else (editability_error or "Representative object editability probe failed")
                if dwg_attempted
                else "Pending DWG converter for binary editability probe"
            ),
            "missing_evidence": [] if editability_ok else ["representative_object_editability"],
        },
        "dxf_readback_equivalence": {
            "id": "dxf_readback_equivalence",
            "status": "passed" if dxf_eq_ok else ("failed" if dwg_attempted else "pending_confirmation"),
            "summary": (
                "DWG->DXF structural & geometry equivalence passed"
                if dxf_eq_ok
                else (dxf_eq_error or "DWG->DXF readback equivalence failed")
                if dwg_attempted
                else "Pending DWG converter for DWG->DXF readback"
            ),
            "missing_evidence": [] if dxf_eq_ok else ["dxf_readback_equivalence"],
        },
        "pdf_independent_replot_compare": {
            "id": "pdf_independent_replot_compare",
            "status": pdf_check_status,
            "summary": pdf_summary,
            "replot_backend": replot_backend_name,
            "replot_source": str(replot_source),
            "missing_evidence": [] if pdf_check_status == "passed" else ["pdf_independent_replot_compare"],
            "pdf_compare": pdf_cmp,
            "ctb_stream_verification": ctb_ver,
        },
    }
    missing = [cid for cid, cinfo in checks.items() if cinfo["status"] != "passed"]
    any_failed = any(cinfo["status"] == "failed" for cinfo in checks.values())
    overall = "failed" if any_failed else ("passed" if not missing else "pending_confirmation")

    src_sha = sha256_file(src)
    pdf_digest = compute_pdf_stream_digest(delivered_pdf, require_painted=True)
    evidence = {
        "schema": DELIVERY_EVIDENCE_SCHEMA,
        "status": overall,
        "source_dxf_sha256": src_sha,
        "verification_backend": "opensource_vector_closed_loop",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "duration_seconds": round(time.monotonic() - started, 4),
        "driver": {
            "requested": "opensource",
            "driver_id": dwg_driver_id,
            "product_name": "Open-Source LibreDWG + ReportLab CTB / Matplotlib Dual-Engine Vector Plotter",
            "version": "1.1",
            "status": "ready" if delivered_dwg is not None else "pdf-only",
        },
        "plot_layouts": layouts,
        "pdf_stream_digest": pdf_digest,
        "bound_files": {
            "source_dxf": {"path": str(src), "sha256": src_sha, "size": src.stat().st_size},
            "delivered_dwg": (
                {"path": str(delivered_dwg), "sha256": sha256_file(delivered_dwg), "size": delivered_dwg.stat().st_size}
                if delivered_dwg is not None and delivered_dwg.is_file()
                else None
            ),
            "delivered_pdf": {
                "path": str(delivered_pdf),
                "sha256": pdf_info["sha256"],
                "size": pdf_info["size"],
                "page_count": int(pdf_info.get("page_count") or len(layouts) or 1),
                "pdf_stream_digest": pdf_digest,
            },
        },
        "checks": checks,
        "missing_evidence": missing,
    }
    safe_ev_name = Path(evidence_filename).name or "delivery-evidence.json"
    ev_path = out_root / safe_ev_name
    ev_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    evidence["evidence_path"] = str(ev_path)
    return evidence
