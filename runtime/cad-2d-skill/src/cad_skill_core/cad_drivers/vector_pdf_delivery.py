"""Cross-Platform `.ctb` Plot-Style & Pure-Server Vector PDF Closed-Loop Delivery Engine.

Enables macOS / Linux / headless cloud hosts without commercial Windows AutoCAD consoles to:
1. Parse AutoCAD `.ctb` plot-style files (both zlib-compressed `PIAFILEVERSION_2.0,CTB` binary streams
   and JSON/YAML `.ctb` maps) or apply built-in `gb-standard.ctb` / `monochrome.ctb` lineweight & color rules.
2. Render true vector PDFs from DXF (`Model` or multi-viewport `PaperSpace` layouts) via `reportlab`
   with physical millimetre lineweights, `HIDDEN`/`CENTER` dash patterns, and embedded CJK typography.
3. Execute an honest, deterministic pure-server closed-loop verification (`driver_preference="opensource"`):
   - DWG conversion & round-trip check when both LibreDWG tools are installed (or explicit DXF+Vector-PDF scope),
   - Independent dual-engine PDF replot comparison (`reportlab` `.ctb` vector PDF vs `ezdxf` Matplotlib PDF)
     via `compare_pdf_pages_independent`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import json
from math import isfinite
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
from typing import Any, Literal, NamedTuple
import zlib

import ezdxf
from pypdf import PdfReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as rl_canvas

from cad_skill_core.dxf_metadata import save_dxf
from cad_skill_core.dxf_safety import decode_r12_labels, read_dxf_private as _private_drawing
from . import _delivery_reuse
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
from cad_skill_core.rendering.pdf_font_cache import font_file_digest, remember_registered_face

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
_CJK_FONT_LOCK = threading.RLock()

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
    ("C:/Windows/Fonts/ARIALUNI.TTF", None),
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
    """Return the selected face and its actual coverage from one registration."""
    global _CACHED_CJK_PDF_FONT_INFO
    with _CJK_FONT_LOCK:
        if _CACHED_CJK_PDF_FONT_INFO is None:
            _CACHED_CJK_PDF_FONT_INFO = _select_cjk_pdf_font()
        return _CACHED_CJK_PDF_FONT_INFO


def _select_cjk_pdf_font() -> tuple[str, set[int] | None]:
    from hashlib import sha256
    from io import BytesIO
    from cad_skill_core.fonts.pdf_unifont import pdf_unifont, preserve_shared_advances

    required = {ord(c) for c in "中文Φ"}
    symbols = {ord(c) for c in "⌀Ø∅"}
    fallback = None
    for raw_fp, sub_idx in _SYSTEM_CJK_TTF_CANDIDATES:
        fp = Path(raw_fp)
        if not fp.is_file():
            continue
        try:
            # ReportLab aliases both registry and PostScript names. Two font
            # versions can share a family name while covering different glyphs.
            data = fp.read_bytes()
            identity = sha256(bytes(fp))
            identity.update(data)
            name = f"CADSkillCJKTTF{identity.hexdigest()[:20]}-{sub_idx or 0}"
            font = TTFont(name, BytesIO(data), subfontIndex=sub_idx or 0)
            font.face.filename = str(fp)
            font.face.name = name.encode("ascii")
            widths = getattr(font.face, "charWidths", None)
            cps = set(widths) if isinstance(widths, dict) else _probe_ttf_codepoints(fp, sub_idx)
            if not cps or not required <= cps:
                continue
            preserve_shared_advances(font.face)
            if symbols <= cps:
                pdfmetrics.registerFont(font)
                remember_registered_face(font.face)
                return name, cps
            if fallback is None:
                fallback = (font, cps)
        except Exception:
            continue

    # An empty candidate list explicitly disables local font probing.
    if _SYSTEM_CJK_TTF_CANDIDATES:
        common = pdf_unifont(set("中文Φ⌀Ø∅"))
        if common is not None:
            return common.fontName, set(common.face.charWidths)
    if fallback is not None:
        font, cps = fallback
        try:
            pdfmetrics.registerFont(font)
            remember_registered_face(font.face)
            return font.fontName, cps
        except Exception:
            pass

    try:
        pdfmetrics.getFont("STSong-Light")
    except Exception:
        try:
            pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        except Exception:
            return "Helvetica", None
    return "STSong-Light", None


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
_FAST_ARRAY_BYTES_RE = re.compile(rb"\[[^\[\]]*\]")
_FAST_PAINT_STYLE_TOK_RE = re.compile(
    rb"(?<![A-Za-z0-9_.*+-/])(?:cm|RG|rg|SCN|SC|scn|sc|K|k|w|G|g|q|Q|B\*|b\*|f\*|[SsBbfF]|Tj|TJ|['\"])(?![A-Za-z0-9_*])"
)


def _extract_pdf_page_painted_styles(page: Any, *, extract_positions: bool = True) -> dict[str, list[Any]]:
    """Parse PDF page content stream (`RG`/`rg`/`G`/`g`/`K`/`k`/`w` + `q`/`Q`/`cm`) to read back painted RGB, lineweights & coordinates."""
    import math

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
    positioned_strokes: list[dict[str, Any]] = []
    if not data:
        return {"strokes": strokes, "fills": fills, "positioned_strokes": positioned_strokes}

    stroke_rgb = (0.0, 0.0, 0.0)
    fill_rgb = (0.0, 0.0, 0.0)
    lw_pt = 1.0
    ctm_scale = 1.0
    gstack: list[tuple[tuple[float, float, float], tuple[float, float, float], float, float]] = []
    nums: list[float] = []

    fast_data: bytes | None = None
    if not extract_positions and b"BI" not in data and b"<<" not in data:
        cand_d = _FAST_COMMENT_BYTES_RE.sub(b" ", data) if b"%" in data else data
        if b"(" in cand_d:
            cand_d = _FAST_PAREN_STR_BYTES_RE.sub(b" TjStr ", cand_d)
        if b"(" not in cand_d and b")" not in cand_d:
            if b"<" in cand_d:
                cand_d = _FAST_HEX_STR_BYTES_RE.sub(b" TjHex ", cand_d)
            if b"<" not in cand_d and b">" not in cand_d:
                fast_data = cand_d

    if fast_data is not None:
        if len(fast_data) > 16384:
            scan_d = _FAST_ARRAY_BYTES_RE.sub(b" [] ", fast_data) if b"[" in fast_data else fast_data
            if b"[" not in scan_d or scan_d.count(b"[") == scan_d.count(b"[]"):
                ws_ps = b" \t\r\n\x0c\x00"
                seen_strokes_f: set[tuple[float, float, float, float]] = set()
                seen_fills_f: set[tuple[float, float, float]] = set()

                def _prev_floats(end_pos: int, cnt: int) -> list[float] | None:
                    vals_rev: list[float] = []
                    cur_p = end_pos
                    for _ in range(cnt):
                        while cur_p > 0 and scan_d[cur_p - 1] in ws_ps:
                            cur_p -= 1
                        te = cur_p
                        while cur_p > 0 and scan_d[cur_p - 1] not in ws_ps:
                            cur_p -= 1
                        if cur_p == te:
                            return None
                        try:
                            vals_rev.append(float(scan_d[cur_p:te]))
                        except ValueError:
                            return None
                    vals_rev.reverse()
                    return vals_rev

                for m_ps in _FAST_PAINT_STYLE_TOK_RE.finditer(scan_d):
                    op_b = m_ps.group(0)
                    p0 = m_ps.start()
                    if op_b == b"q":
                        gstack.append((stroke_rgb, fill_rgb, lw_pt, ctm_scale))
                    elif op_b == b"Q":
                        if gstack:
                            stroke_rgb, fill_rgb, lw_pt, ctm_scale = gstack.pop()
                    elif op_b == b"cm":
                        v6 = _prev_floats(p0, 6)
                        if v6 is not None:
                            s_cm = (v6[0] ** 2 + v6[1] ** 2) ** 0.5
                            if s_cm > 1e-9:
                                ctm_scale *= s_cm
                    elif op_b in (b"w", b"G", b"g"):
                        v1_l = _prev_floats(p0, 1)
                        if v1_l is not None:
                            v1 = v1_l[0]
                            if op_b == b"w":
                                lw_pt = v1
                            elif op_b == b"G":
                                stroke_rgb = (v1, v1, v1)
                            else:
                                fill_rgb = (v1, v1, v1)
                    elif op_b in (b"RG", b"rg", b"SC", b"SCN", b"sc", b"scn"):
                        v3 = _prev_floats(p0, 3)
                        if v3 is not None:
                            rgb_3 = (v3[0], v3[1], v3[2])
                            if op_b in (b"RG", b"SC", b"SCN"):
                                stroke_rgb = rgb_3
                            else:
                                fill_rgb = rgb_3
                    elif op_b in (b"K", b"k"):
                        v4 = _prev_floats(p0, 4)
                        if v4 is not None:
                            inv_k = max(0.0, 1.0 - v4[3])
                            rgb_k = ((1.0 - v4[0]) * inv_k, (1.0 - v4[1]) * inv_k, (1.0 - v4[2]) * inv_k)
                            if op_b == b"K":
                                stroke_rgb = rgb_k
                            else:
                                fill_rgb = rgb_k
                    elif op_b in (b"S", b"s", b"B", b"B*", b"b", b"b*"):
                        st_tup = (stroke_rgb[0], stroke_rgb[1], stroke_rgb[2], lw_pt * ctm_scale)
                        if st_tup not in seen_strokes_f:
                            seen_strokes_f.add(st_tup)
                            strokes.append(st_tup)
                        if op_b in (b"B", b"B*", b"b", b"b*") and fill_rgb not in seen_fills_f:
                            seen_fills_f.add(fill_rgb)
                            fills.append(fill_rgb)
                    elif op_b in (b"f", b"F", b"f*", b"Tj", b"TJ", b"'", b'"'):
                        if fill_rgb not in seen_fills_f:
                            seen_fills_f.add(fill_rgb)
                            fills.append(fill_rgb)
                return {"strokes": strokes, "fills": fills, "positioned_strokes": positioned_strokes}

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
        return {"strokes": strokes, "fills": fills, "positioned_strokes": positioned_strokes}

    ctm: tuple[float, float, float, float, float, float] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    gstack_pos: list[
        tuple[
            tuple[float, float, float],
            tuple[float, float, float],
            float,
            tuple[float, float, float, float, float, float],
        ]
    ] = []
    cur_pt: tuple[float, float] = (0.0, 0.0)
    subpath_start: tuple[float, float] = (0.0, 0.0)
    path_pts: list[tuple[float, float]] = []

    def _ctm_mul(
        m1: tuple[float, float, float, float, float, float],
        m2: tuple[float, float, float, float, float, float],
    ) -> tuple[float, float, float, float, float, float]:
        a1, b1, c1, d1, e1, f1 = m1
        a2, b2, c2, d2, e2, f2 = m2
        return (
            a1 * a2 + b1 * c2,
            a1 * b2 + b1 * d2,
            c1 * a2 + d1 * c2,
            c1 * b2 + d1 * d2,
            e1 * a2 + f1 * c2 + e2,
            e1 * b2 + f1 * d2 + f2,
        )

    def _ctm_pt(x: float, y: float) -> tuple[float, float]:
        return (ctm[0] * x + ctm[2] * y + ctm[4], ctm[1] * x + ctm[3] * y + ctm[5])

    def _ctm_scale_val() -> float:
        sx = math.hypot(ctm[0], ctm[1])
        sy = math.hypot(ctm[2], ctm[3])
        s = 0.5 * (sx + sy) if (sx > 1e-9 and sy > 1e-9) else max(sx, sy)
        return s if s > 1e-9 else 1.0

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
            gstack_pos.append((stroke_rgb, fill_rgb, lw_pt, ctm))
        elif op == "Q":
            if gstack_pos:
                stroke_rgb, fill_rgb, lw_pt, ctm = gstack_pos.pop()
        elif op == "cm" and len(nums) >= 6:
            ctm = _ctm_mul((nums[-6], nums[-5], nums[-4], nums[-3], nums[-2], nums[-1]), ctm)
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
        elif op == "m" and len(nums) >= 2:
            pt_m = _ctm_pt(nums[-2], nums[-1])
            cur_pt = pt_m
            subpath_start = pt_m
            path_pts.append(pt_m)
        elif op == "l" and len(nums) >= 2:
            pt_l = _ctm_pt(nums[-2], nums[-1])
            if not path_pts:
                path_pts.append(cur_pt)
            path_pts.append(pt_l)
            cur_pt = pt_l
        elif op in {"c", "v", "y"} and ((op == "c" and len(nums) >= 6) or (op in {"v", "y"} and len(nums) >= 4)):
            p0 = cur_pt
            if op == "c":
                p1 = _ctm_pt(nums[-6], nums[-5])
                p2 = _ctm_pt(nums[-4], nums[-3])
                p3 = _ctm_pt(nums[-2], nums[-1])
            elif op == "v":
                p1 = p0
                p2 = _ctm_pt(nums[-4], nums[-3])
                p3 = _ctm_pt(nums[-2], nums[-1])
            else:
                p1 = _ctm_pt(nums[-4], nums[-3])
                p3 = _ctm_pt(nums[-2], nums[-1])
                p2 = p3
            if not path_pts:
                path_pts.append(p0)
            for s_idx in range(1, 9):
                tb = s_idx / 8.0
                mt = 1.0 - tb
                bx = (mt**3) * p0[0] + 3.0 * (mt**2) * tb * p1[0] + 3.0 * mt * (tb**2) * p2[0] + (tb**3) * p3[0]
                by = (mt**3) * p0[1] + 3.0 * (mt**2) * tb * p1[1] + 3.0 * mt * (tb**2) * p2[1] + (tb**3) * p3[1]
                path_pts.append((bx, by))
            cur_pt = p3
        elif op == "h":
            if path_pts:
                path_pts.append(subpath_start)
                cur_pt = subpath_start
        elif op == "re" and len(nums) >= 4:
            rx, ry, rw, rh = nums[-4], nums[-3], nums[-2], nums[-1]
            c_pts = [_ctm_pt(rx, ry), _ctm_pt(rx + rw, ry), _ctm_pt(rx + rw, ry + rh), _ctm_pt(rx, ry + rh), _ctm_pt(rx, ry)]
            path_pts.extend(c_pts)
            cur_pt = c_pts[0]
            subpath_start = c_pts[0]
        elif op == "n":
            path_pts.clear()
        elif op in {"S", "s", "B", "B*", "b", "b*"}:
            eff_lw = lw_pt * _ctm_scale_val()
            strokes.append((stroke_rgb[0], stroke_rgb[1], stroke_rgb[2], eff_lw))
            if len(path_pts) >= 2:
                if op in {"s", "b", "b*"} and path_pts[-1] != subpath_start:
                    path_pts.append(subpath_start)
                pxs = [p[0] for p in path_pts]
                pys = [p[1] for p in path_pts]
                positioned_strokes.append(
                    {
                        "rgb": stroke_rgb,
                        "lw_pt": eff_lw,
                        "bbox_pt": (min(pxs), min(pys), max(pxs), max(pys)),
                        "p0_pt": path_pts[0],
                        "p1_pt": path_pts[-1],
                        "n_pts": len(path_pts),
                    }
                )
            path_pts.clear()
            if op in {"B", "B*", "b", "b*"}:
                fills.append(fill_rgb)
        elif op in {"f", "F", "f*", "Tj", "TJ", "'", '"'}:
            fills.append(fill_rgb)
            if op in {"f", "F", "f*"}:
                path_pts.clear()

        nums.clear()

    return {"strokes": strokes, "fills": fills, "positioned_strokes": positioned_strokes}


def _cap_to_em_scale(cap_height: float, em_size: float) -> float:
    """DXF uses the height of a capital letter, PDF sets the size of the em."""
    if not (isfinite(cap_height) and isfinite(em_size) and 0.0 < cap_height <= em_size):
        return 1.0
    return em_size / cap_height if cap_height >= 0.25 * em_size else 1.0


def _reportlab_cap_scale(font_name: str) -> float:
    # ReportLab normalizes font face metrics to the 1000-unit PDF convention.
    face = pdfmetrics.getFont(font_name).face
    return _cap_to_em_scale(float(getattr(face, "capHeight", 0) or 0), 1000.0)


def _plot_text_factors(doc: Any, primitive: dict[str, Any]) -> tuple[float, float]:
    """Resolve direct text properties without treating MTEXT box width as glyph stretch."""
    entity = doc.entitydb.get(primitive.get("h"))
    if entity is not None:
        kind = entity.dxftype()
        if kind in ("TEXT", "ATTRIB"):
            width = float(entity.dxf.get("width", 1.0))
            if isfinite(width) and width > 0.0:
                return width, 1.0
        elif kind == "MTEXT":
            spacing = float(entity.dxf.get("line_spacing_factor", 1.0))
            if isfinite(spacing) and spacing > 0.0:
                return 1.0, spacing
    return 1.0, 1.0


def _plot_bounds(scene: dict[str, Any], doc: Any, font_name: str) -> tuple[float, float, float, float]:
    """Allow for actual text advances on content-sized sheets. Never resize a paper layout."""
    from math import cos, radians, sin

    xmin, ymin, xmax, ymax = scene["bounds_mm"]
    setup = scene.get("paper_setup")
    if setup is not None and "model_sheet_mm_v1" not in setup:
        return xmin, ymin, xmax, ymax
    scale = _reportlab_cap_scale(font_name)
    # ReportLab's built-in Helvetica exposes its cap height as ascent.
    core_scale = _cap_to_em_scale(pdfmetrics.getAscent("Helvetica"), 1000.0)
    for p in scene["primitives"]:
        if p["k"] != "text":
            continue
        lines = str(p.get("t", "")).splitlines()
        if not lines:
            continue
        width, spacing = _plot_text_factors(doc, p)
        cap = float(p.get("s", 3.0))
        size = cap * scale
        advance = max(pdfmetrics.stringWidth(line, font_name, size) for line in lines)
        # The independent PDF backend uses Helvetica for ASCII drawings.
        # In particular the CID fallback has a much narrower W. Fit the
        # common model window to both advances before rotating the label.
        if font_name != "Helvetica" and all(line.isascii() for line in lines):
            core_width = max(pdfmetrics.stringWidth(line, "Helvetica", cap * core_scale) for line in lines)
            advance = max(advance, core_width)
        advance *= width
        height = cap * (1.0 + (len(lines) - 1) * (5.0 / 3.0) * spacing)
        align = str(p.get("a", "") or "").strip().lower()
        left = -advance if align.endswith("r") else (-0.5 * advance if align.endswith("c") else 0.0)
        bottom = -height if align.startswith("t") else (-0.5 * height if align.startswith("m") else 0.0)
        x, y = float(p["x"]), float(p["y"])
        angle = radians(float(p.get("r", 0.0) or 0.0))
        if not angle:
            xmin, xmax = min(xmin, x + left), max(xmax, x + left + advance)
            ymin, ymax = min(ymin, y + bottom), max(ymax, y + bottom + height)
            continue
        c, s = cos(angle), sin(angle)
        for dx in (left, left + advance):
            for dy in (bottom, bottom + height):
                px, py = x + c * dx - s * dy, y + s * dx + c * dy
                xmin, xmax = min(xmin, px), max(xmax, px)
                ymin, ymax = min(ymin, py), max(ymax, py)
    if setup is not None:
        # Generated sheets have an explicit frame inset by 10 mm. Check all
        # plotted content (including actual text advances) before fixing the page.
        expected = (10, 10, setup["sheet_width_mm"] - 10, setup["sheet_height_mm"] - 10)
        if scene.get("preview_truncated") or not all(
            abs(value - edge) <= 0.1 for value, edge in zip((xmin, ymin, xmax, ymax), expected)
        ):
            raise ValueError("Drawing bounds conflict with the generated model sheet")
    return xmin, ymin, xmax, ymax


def _baseline_offset(align: str, index: int, count: int, cap: float, leading: float) -> float:
    if align.startswith("t"):
        return -cap - index * leading
    if align.startswith("m"):
        return (0.5 * (count - 1) - index) * leading - 0.5 * cap
    return (count - 1 - index) * leading


def _plot_document(path: Path, doc: Any | None) -> Any:
    """Use the same legacy label decoding for file and in-memory plot inputs."""
    if doc is not None:
        return decode_r12_labels(doc, copy_on_change=True)
    from cad_skill_core.dxf_safety import read_dxf_readonly_cached

    return read_dxf_readonly_cached(path)


def verify_pdf_ctb_plot_styles(
    dxf_path: Path | str,
    pdf_path: Path | str,
    *,
    layout_names: Sequence[str] = ("Model",),
    ctb_source: str | Path | None = "gb-standard.ctb",
    doc: Any | None = None,
    precomputed_scenes: dict[str, dict[str, Any]] | None = None,
    dxf_tables: dict[str, Any] | None = None,
    _pdf_bytes: bytes | None = None,
    _precomputed_expected: dict[
        str, tuple[dict[tuple[float, float, float, float], float], set[tuple[float, float, float]]]
    ]
    | None = None,
) -> dict[str, Any]:
    """Independently read back `pdf_path` content streams and verify expected `.ctb` entity RGB & lineweights (`w`)."""
    import io as _io_ver

    src = Path(dxf_path).expanduser().resolve(strict=True)
    dst = Path(pdf_path).expanduser().resolve(strict=True)
    doc_obj = _plot_document(src, doc)
    ctb_map = load_ctb_plot_styles(ctb_source)
    custom_ctb = _is_custom_ctb_source(ctb_source)
    monochrome_ctb = _is_monochrome_ctb_source(ctb_source)
    if dxf_tables is None and _precomputed_expected is None:
        dxf_tables = _collect_dxf_entity_and_layer_styles(src, doc=doc_obj)
    font_name, supported_cps = _ensure_cjk_pdf_font_info()
    reader = PdfReader(_io_ver.BytesIO(_pdf_bytes)) if _pdf_bytes is not None else PdfReader(str(dst))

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

    import math

    ent_props_ref = dxf_tables["ent_props"] if dxf_tables is not None else {}
    for idx_pg, ln in enumerate(layouts_list):
        pdf_page = reader.pages[idx_pg]
        expected_prim_strokes: list[dict[str, Any]] = []
        use_fast_bulk = False
        if _precomputed_expected is not None and ln in _precomputed_expected:
            expected_strokes, expected_fills = _precomputed_expected[ln]
            sc_pre = precomputed_scenes.get(ln) if precomputed_scenes is not None else None
            use_fast_bulk = bool(sc_pre is None or len(sc_pre.get("primitives", ())) > 2000)
        if not use_fast_bulk:
            if dxf_tables is None:
                dxf_tables = _collect_dxf_entity_and_layer_styles(src, doc=doc_obj)
                ent_props_ref = dxf_tables["ent_props"]
            scene = (
                precomputed_scenes[ln]
                if (precomputed_scenes is not None and ln in precomputed_scenes)
                else _supplement_scene_with_solid_hatches(
                    doc_obj,
                    ln,
                    extract_dxf_vector_scene(
                        src, layout_name=ln, plot_only=True, doc=doc_obj, include_entity_meta=False
                    ),
                )
            )
            do_entity_pos_check = len(scene["primitives"]) <= 2000
            doc_units_code = int(dxf_tables["insunits"])
            paper_setup = scene.get("paper_setup")
            xmin, ymin, xmax, ymax = _plot_bounds(scene, doc_obj, font_name)
            mb = pdf_page.mediabox
            actual_pw_pt = abs(float(mb.right) - float(mb.left))
            if paper_setup is not None:
                ps_x0, ps_y0, _ps_x1, _ps_y1 = [float(v) for v in paper_setup["ps_window"]]
                coord_to_mm = float(paper_setup["ps_to_mm"])
                eff_margin_mm = 0.0
            else:
                ms_tf = _resolve_modelspace_sheet_transform(doc_units_code, (xmin, ymin, xmax, ymax), margin_mm=6.0)
                ps_x0, ps_y0 = float(ms_tf["xmin"]), float(ms_tf["ymin"])
                coord_to_mm = float(ms_tf["coord_to_mm"])
                span_w_mm = float(ms_tf["span_w_mm"])
                eff_margin_mm = max(0.0, 0.5 * (actual_pw_pt / MM_TO_PT - span_w_mm))

            def _vtx(wx: float, _x0: float = ps_x0, _sc: float = coord_to_mm, _m: float = eff_margin_mm) -> float:
                return ((wx - _x0) * _sc + _m) * MM_TO_PT

            def _vty(wy: float, _y0: float = ps_y0, _sc: float = coord_to_mm, _m: float = eff_margin_mm) -> float:
                return ((wy - _y0) * _sc + _m) * MM_TO_PT

            sc_layer_aci = {lyr["name"]: int(lyr.get("aci_color", 7)) for lyr in scene["layers"]}
            sc_layer_lw = {lyr["name"]: float(lyr.get("lineweight_mm", 0.25)) for lyr in scene["layers"]}
            sc_layer_lt = {lyr["name"]: str(lyr.get("linetype", "CONTINUOUS")).upper() for lyr in scene["layers"]}
            sc_aci_ci = {k.casefold(): v for k, v in sc_layer_aci.items()}
            sc_lw_ci = {k.casefold(): v for k, v in sc_layer_lw.items()}
            sc_lt_ci = {k.casefold(): v for k, v in sc_layer_lt.items()}
            ver_style_cache: dict[tuple[Any, ...], tuple[tuple[float, float, float], float, float, str, bool]] = {}

            expected_strokes = {}
            expected_fills = set()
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
                    if do_entity_pos_check:
                        if k == "seg":
                            x1, y1, x2, y2 = prim["d"]
                            px1, py1, px2, py2 = _vtx(x1), _vty(y1), _vtx(x2), _vty(y2)
                            expected_prim_strokes.append(
                                {
                                    "kind": "seg",
                                    "handle": prim.get("h"),
                                    "layer": prim.get("l"),
                                    "rgb": rgb,
                                    "lw_pt": lw_pt,
                                    "lw_mm": lw_mm,
                                    "bbox_pt": (min(px1, px2), min(py1, py2), max(px1, px2), max(py1, py2)),
                                    "endpoints_pt": ((px1, py1), (px2, py2)),
                                }
                            )
                        elif k == "poly":
                            p_pts = [(_vtx(px), _vty(py)) for px, py in prim["pts"]]
                            pxs = [p[0] for p in p_pts]
                            pys = [p[1] for p in p_pts]
                            expected_prim_strokes.append(
                                {
                                    "kind": "poly",
                                    "handle": prim.get("h"),
                                    "layer": prim.get("l"),
                                    "rgb": rgb,
                                    "lw_pt": lw_pt,
                                    "lw_mm": lw_mm,
                                    "bbox_pt": (min(pxs), min(pys), max(pxs), max(pys)),
                                }
                            )
                        elif k == "circle":
                            cx_m, cy_m, r_m = prim["d"]
                            pcx, pcy = _vtx(cx_m), _vty(cy_m)
                            rp = max(0.2, r_m * coord_to_mm * MM_TO_PT)
                            expected_prim_strokes.append(
                                {
                                    "kind": "circle",
                                    "handle": prim.get("h"),
                                    "layer": prim.get("l"),
                                    "rgb": rgb,
                                    "lw_pt": lw_pt,
                                    "lw_mm": lw_mm,
                                    "bbox_pt": (pcx - rp, pcy - rp, pcx + rp, pcy + rp),
                                }
                            )
                        elif k == "arc":
                            cx_m, cy_m, r_m, sa_d, ea_d = prim["d"]
                            pcx, pcy = _vtx(cx_m), _vty(cy_m)
                            rp = max(0.2, r_m * coord_to_mm * MM_TO_PT)
                            ext_ang = (ea_d - sa_d) % 360.0
                            if abs(ext_ang) < 1e-4:
                                ext_ang = 360.0
                            ang_samples = [math.radians(sa_d + ext_ang * (si / 16.0)) for si in range(17)]
                            axs = [pcx + rp * math.cos(a) for a in ang_samples]
                            ays = [pcy + rp * math.sin(a) for a in ang_samples]
                            expected_prim_strokes.append(
                                {
                                    "kind": "arc",
                                    "handle": prim.get("h"),
                                    "layer": prim.get("l"),
                                    "rgb": rgb,
                                    "lw_pt": lw_pt,
                                    "lw_mm": lw_mm,
                                    "bbox_pt": (min(axs), min(ays), max(axs), max(ays)),
                                }
                            )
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

        need_pos_parse = bool(expected_prim_strokes) and (_precomputed_expected is None)
        observed = _extract_pdf_page_painted_styles(pdf_page, extract_positions=need_pos_parse)
        obs_strokes = observed["strokes"]
        obs_fills = observed["fills"]
        obs_pos_strokes = observed.get("positioned_strokes", [])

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

        per_entity_mismatches: list[dict[str, Any]] = []
        if need_pos_parse and obs_pos_strokes:
            for ep in expected_prim_strokes:
                eb0, eb1, eb2, eb3 = ep["bbox_pt"]
                geom_tol = max(1.8, 0.9 * float(ep["lw_pt"]))
                er, eg, eb_c = ep["rgb"]
                elw_pt = float(ep["lw_pt"])

                geom_hits: list[dict[str, Any]] = []
                for op_s in obs_pos_strokes:
                    ob0, ob1, ob2, ob3 = op_s["bbox_pt"]
                    if (
                        abs(ob0 - eb0) <= geom_tol
                        and abs(ob1 - eb1) <= geom_tol
                        and abs(ob2 - eb2) <= geom_tol
                        and abs(ob3 - eb3) <= geom_tol
                    ):
                        if ep["kind"] == "seg":
                            (ex1, ey1), (ex2, ey2) = ep["endpoints_pt"]
                            ox1, oy1 = op_s["p0_pt"]
                            ox2, oy2 = op_s["p1_pt"]
                            fwd = math.hypot(ox1 - ex1, oy1 - ey1) <= geom_tol and math.hypot(ox2 - ex2, oy2 - ey2) <= geom_tol
                            rev = math.hypot(ox1 - ex2, oy1 - ey2) <= geom_tol and math.hypot(ox2 - ex1, oy2 - ey1) <= geom_tol
                            if not (fwd or rev):
                                continue
                        geom_hits.append(op_s)

                style_matched = any(
                    abs(gh["rgb"][0] - er) <= 0.015
                    and abs(gh["rgb"][1] - eg) <= 0.015
                    and abs(gh["rgb"][2] - eb_c) <= 0.015
                    and abs(gh["lw_pt"] - elw_pt) <= 0.025
                    for gh in geom_hits
                )
                if not style_matched:
                    actual_at_loc = [
                        {
                            "rgb": [round(gh["rgb"][0], 3), round(gh["rgb"][1], 3), round(gh["rgb"][2], 3)],
                            "lineweight_pt": round(gh["lw_pt"], 3),
                            "lineweight_mm": round(gh["lw_pt"] / MM_TO_PT, 3),
                        }
                        for gh in geom_hits[:3]
                    ]
                    per_entity_mismatches.append(
                        {
                            "kind": ep["kind"],
                            "handle": ep["handle"],
                            "layer": ep["layer"],
                            "bbox_pt": [round(eb0, 2), round(eb1, 2), round(eb2, 2), round(eb3, 2)],
                            "expected_style": {
                                "rgb": [round(er, 3), round(eg, 3), round(eb_c, 3)],
                                "lineweight_pt": round(elw_pt, 3),
                                "lineweight_mm": round(float(ep["lw_mm"]), 3),
                            },
                            "observed_at_location": actual_at_loc,
                        }
                    )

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
        if per_entity_mismatches:
            issues.append(
                {
                    "code": "CTB_ENTITY_PLOT_STYLE_MISMATCH",
                    "page_number": idx_pg + 1,
                    "layout_name": ln,
                    "mismatch_count": len(per_entity_mismatches),
                    "mismatches": per_entity_mismatches[:20],
                }
            )

        uniq_obs_strokes = sorted({(round(r, 3), round(g, 3), round(b, 3), round(w, 3)) for r, g, b, w in obs_strokes})
        page_ok = not (missing_strokes or missing_fills or per_entity_mismatches)
        page_reports.append(
            {
                "page_number": idx_pg + 1,
                "layout_name": ln,
                "status": "passed" if page_ok else "failed",
                "expected_stroke_style_count": len(expected_strokes),
                "verified_entity_stroke_count": len(expected_prim_strokes) - len(per_entity_mismatches),
                "entity_style_mismatch_count": len(per_entity_mismatches),
                "observed_stroke_styles": [
                    {"rgb": [r, g, b], "lineweight_pt": w, "lineweight_mm": round(w / MM_TO_PT, 3)}
                    for r, g, b, w in uniq_obs_strokes
                ],
                "missing_strokes": missing_strokes,
                "missing_fills": missing_fills,
                "entity_style_mismatches": per_entity_mismatches[:20],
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


_SIMPLE_MTEXT_WRAP_RE = re.compile(r"^\{(?:\\[WwCcFfQqTtHhAa][^{};]*;)+([^{}]*)\}$", re.DOTALL)


def _fast_clean_mtext_plain(raw_mt: str, fallback_clean_mtext: Any) -> str:
    """Fast-path MTEXT plain-text decoder for simple `{...;text\\Ptext}` strings without nested groups."""
    if not raw_mt:
        return ""
    if "%%" in raw_mt:
        return fallback_clean_mtext(raw_mt)
    if "\\" not in raw_mt and "{" not in raw_mt and "}" not in raw_mt:
        return raw_mt
    s = raw_mt
    m_w = _SIMPLE_MTEXT_WRAP_RE.match(s)
    if m_w is not None:
        s = m_w.group(1)
    elif "{" in s or "}" in s:
        return fallback_clean_mtext(raw_mt)
    check = s.replace("\\P", "\n")
    if "\\" not in check:
        return "\n".join(line.rstrip("\r") for line in check.splitlines())
    return fallback_clean_mtext(raw_mt)


def _format_pdf_bezier_arc_cmd(px: float, py: float, rp: float, sa_d: float, ext_ang: float, *, close_ring: bool = False) -> str:
    """Format cubic Bézier PDF path operators (`m` + `c`) for a circular arc or full circle in points."""
    import math as _math_arc

    n_frag = max(1, int(_math_arc.ceil(abs(ext_ang) / 90.0)))
    frag_deg = ext_ang / n_frag
    half_rad = _math_arc.radians(frag_deg) * 0.5
    sin_h = _math_arc.sin(half_rad)
    kappa = abs((4.0 / 3.0) * (1.0 - _math_arc.cos(half_rad)) / sin_h) if abs(sin_h) > 1e-9 else 0.0
    if frag_deg < 0.0:
        kappa = -kappa
    th0 = _math_arc.radians(sa_d)
    c0, s0 = _math_arc.cos(th0), _math_arc.sin(th0)
    parts: list[str] = [f"{px + rp * c0:.2f} {py + rp * s0:.2f} m"]
    for i_f in range(1, n_frag + 1):
        th1 = _math_arc.radians(sa_d + i_f * frag_deg)
        c1, s1 = _math_arc.cos(th1), _math_arc.sin(th1)
        x1 = px + rp * (c0 - kappa * s0)
        y1 = py + rp * (s0 + kappa * c0)
        x2 = px + rp * (c1 + kappa * s1)
        y2 = py + rp * (s1 - kappa * c1)
        x3 = px + rp * c1
        y3 = py + rp * s1
        parts.append(f"{x1:.2f} {y1:.2f} {x2:.2f} {y2:.2f} {x3:.2f} {y3:.2f} c")
        c0, s0 = c1, s1
    if close_ring:
        parts.append("h")
    return " ".join(parts)


def _try_fast_extract_modelspace_plot_scene_and_tables(doc_obj: Any) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Single-pass ModelSpace plot scene + style table builder for flat 2D drawings (`W13-Perf-1a`)."""
    import math as _math_sc
    from ezdxf.render import hatching as _hatching_sc
    from cad_skill_core.rendering.plot_style_table import (
        aci_theme_hex_pair as _aci_colors_sc,
        resolve_layer_default_lineweight_mm as _resolve_layer_lw_sc,
    )
    from cad_skill_core.rendering.vector_scene import (
        _MTEXT_ATTACH_MAP as _mt_attach_sc,
        _SCENE_PRIMITIVE_LIMIT as _prim_limit_sc,
        _clean_mtext as _clean_mtext_sc,
        _min_text_height_for_units as _min_txt_h_sc,
        _primitive_bounds as _prim_bounds_sc,
        _round_text_size as _round_txt_sz_sc,
        decode_autocad_control_codes as _dec_ctrl_sc,
    )

    for blk in doc_obj.blocks:
        blk_rec = getattr(blk, "block", None)
        if blk_rec is not None and bool(
            blk_rec.is_xref or blk_rec.is_xref_overlay or (int(blk_rec.dxf.get("flags", 0) or 0) & 12)
        ):
            return None

    hdr_u = int(doc_obj.header.get("$INSUNITS", 0) or 0)
    insunits = hdr_u if hdr_u else int(getattr(doc_obj, "units", 0) or 0)
    min_text_h = _min_txt_h_sc(int(doc_obj.header.get("$INSUNITS", 4)))

    layer_aci: dict[str, int] = {}
    layer_true_rgb: dict[str, tuple[float, float, float]] = {}
    layer_lw_mm: dict[str, float] = {}
    layer_ltype: dict[str, str] = {}
    layer_defs: dict[str, dict[str, Any]] = {}
    layer_canon_ci: dict[str, str] = {}
    non_plot_cf: set[str] = {"defpoints"}

    for lyr in doc_obj.layers:
        lname = str(lyr.dxf.name)
        lcf = lname.casefold()
        raw_c_signed = int(lyr.color)
        raw_c = abs(raw_c_signed) if raw_c_signed != 0 else 7
        layer_aci[lname] = raw_c if 1 <= raw_c <= 255 else 7
        if lyr.dxf.hasattr("true_color"):
            try:
                layer_true_rgb[lname] = _decode_truecolor_int(int(lyr.dxf.true_color))
            except (TypeError, ValueError):
                pass
        raw_lw_i = -3
        if lyr.dxf.hasattr("lineweight"):
            try:
                raw_lw_i = int(lyr.dxf.lineweight)
                if raw_lw_i == 0:
                    layer_lw_mm[lname] = 0.0
                elif raw_lw_i > 0:
                    layer_lw_mm[lname] = round(max(0.05, min(2.11, raw_lw_i / 100.0)), 3)
            except (TypeError, ValueError):
                raw_lw_i = -3
        lt_s = str(lyr.dxf.get("linetype", "CONTINUOUS") or "CONTINUOUS").strip().upper()
        layer_ltype[lname] = lt_s
        is_off = bool(lyr.is_off())
        is_frozen = bool(lyr.is_frozen())
        raw_plot = int(lyr.dxf.get("plot", 1) if lyr.dxf.hasattr("plot") else 1)
        is_plot = (not is_off) and (not is_frozen) and (raw_plot != 0) and (lname.strip().upper() != "DEFPOINTS")
        if not is_plot:
            non_plot_cf.add(lcf)
        dh, lh = _aci_colors_sc(raw_c_signed)
        layer_canon_ci[lcf] = lname
        layer_defs[lname] = {
            "name": lname,
            "aci": raw_c_signed,
            "aci_color": raw_c_signed,
            "hex_dark": dh,
            "hex_light": lh,
            "linetype": lt_s,
            "lineweight_mm": _resolve_layer_lw_sc(lname, raw_lw_i),
            "is_off": is_off,
            "is_frozen": is_frozen,
            "plot": is_plot,
            "plottable": is_plot,
            "count": 0,
        }

    def _bump_layer_count(ln: str, delta: int = 1) -> None:
        ld = layer_defs.get(ln)
        if ld is None:
            lcf_n = ln.casefold()
            canon_n = layer_canon_ci.get(lcf_n)
            if canon_n and canon_n in layer_defs:
                ld = {**layer_defs[canon_n], "name": ln, "count": 0}
            else:
                dh_f, lh_f = _aci_colors_sc(7)
                fb_p = ln.strip().upper() != "DEFPOINTS"
                ld = {
                    "name": ln,
                    "aci": 7,
                    "aci_color": 7,
                    "hex_dark": dh_f,
                    "hex_light": lh_f,
                    "linetype": "CONTINUOUS",
                    "lineweight_mm": _resolve_layer_lw_sc(ln, -3),
                    "is_off": False,
                    "is_frozen": False,
                    "plot": fb_p,
                    "plottable": fb_p,
                    "count": 0,
                }
            layer_defs[ln] = ld
        ld["count"] += delta

    _FAST_MSP_TYPES = frozenset({"LINE", "LWPOLYLINE", "CIRCLE", "ARC", "HATCH", "TEXT", "MTEXT", "SOLID", "POINT"})
    _STYLE_ATTR_KEYS = {"color", "true_color", "lineweight", "linetype"}

    ent_props: dict[str, dict[str, Any]] = {}
    primitives: list[dict[str, Any]] = []
    msp = doc_obj.modelspace()

    def _attach_ovr(p_dict: dict[str, Any]) -> dict[str, Any]:
        if ovr_aci is not None:
            p_dict["aci"] = ovr_aci
        if ovr_rgb is not None:
            p_dict["rgb"] = ovr_rgb
        if ovr_lw is not None:
            p_dict["lw"] = ovr_lw
        if ovr_lt is not None:
            p_dict["lt"] = ovr_lt
        return p_dict

    @lru_cache(maxsize=8192)
    def rounded(value: float) -> float:
        return round(value, 3)

    def round3(value: float) -> float:
        # Preserve signed zero and per-type rounding, including NumPy scalars.
        return rounded(value) if type(value) is float and value else round(value, 3)

    @lru_cache(maxsize=128)
    def skip_layer(name: str) -> bool:
        return name.strip().casefold() in non_plot_cf

    for ent in msp:
        if not getattr(ent, "is_alive", True):
            continue
        dt = ent.dxftype()
        if dt == "MESH":
            continue
        if dt not in _FAST_MSP_TYPES:
            return None
        dxf_ns = ent.dxf
        raw_d = dxf_ns.__dict__
        if raw_d.get("invisible", 0):
            continue
        lname = str(raw_d.get("layer", "0") or "0")
        if skip_layer(lname):
            continue
        ext_chk = raw_d.get("extrusion")
        if ext_chk is not None and (
            abs(float(ext_chk.x)) > 1e-6 or abs(float(ext_chk.y)) > 1e-6 or float(ext_chk.z) <= 0.0
        ):
            return None

        hnd = str(raw_d.get("handle", "") or "").upper()
        ovr_aci: int | None = None
        ovr_rgb: list[int] | None = None
        ovr_lw: float | None = None
        ovr_lt: str | None = None
        if not _STYLE_ATTR_KEYS.isdisjoint(raw_d):
            ep: dict[str, Any] = {}
            if "color" in raw_d:
                try:
                    c_val = int(raw_d["color"])
                    if 1 <= c_val <= 255:
                        ep["aci"] = c_val
                        ovr_aci = c_val
                except (TypeError, ValueError):
                    pass
            if "true_color" in raw_d:
                try:
                    tc_u = int(raw_d["true_color"]) & 0xFFFFFF
                    ep["true_rgb"] = _decode_truecolor_int(tc_u)
                    ovr_rgb = [(tc_u >> 16) & 0xFF, (tc_u >> 8) & 0xFF, tc_u & 0xFF]
                except (TypeError, ValueError):
                    pass
            if "lineweight" in raw_d:
                try:
                    lw_e = int(raw_d["lineweight"])
                    if lw_e == 0:
                        ep["lw_mm"] = 0.0
                        ovr_lw = 0.0
                    elif lw_e > 0:
                        ovr_lw = round(max(0.05, min(2.11, lw_e / 100.0)), 3)
                        ep["lw_mm"] = ovr_lw
                except (TypeError, ValueError):
                    pass
            if "linetype" in raw_d:
                lt_e = str(raw_d["linetype"] or "").strip().upper()
                if lt_e and lt_e not in {"BYLAYER", "BYBLOCK"}:
                    ep["lt"] = lt_e
                    ovr_lt = lt_e
            if ep and hnd:
                ent_props[hnd] = ep

        has_ovr = (ovr_aci is not None) or (ovr_rgb is not None) or (ovr_lw is not None) or (ovr_lt is not None)

        before_cnt = len(primitives)
        if dt == "LINE":
            s_pt = raw_d.get("start") or dxf_ns.start
            e_pt = raw_d.get("end") or dxf_ns.end
            p_ln: dict[str, Any] = {
                "k": "seg",
                "h": hnd,
                "l": lname,
                "d": [round3(float(s_pt.x)), round3(float(s_pt.y)), round3(float(e_pt.x)), round3(float(e_pt.y))],
            }
            primitives.append(_attach_ovr(p_ln) if has_ovr else p_ln)
        elif dt == "LWPOLYLINE":
            lw_obj = getattr(ent, "lwpoints", None)
            lw_vals = getattr(lw_obj, "values", None) if lw_obj is not None else None
            pts_b = lw_vals.tolist() if (lw_vals is not None and hasattr(lw_vals, "tolist")) else list(ent.get_points("xyseb"))
            if not pts_b:
                continue
            is_cl = bool(ent.closed)
            if any(abs(p[4]) > 1e-7 for p in pts_b):
                coords: list[tuple[float, float]] = [(float(pts_b[0][0]), float(pts_b[0][1]))]
                n_lw = len(pts_b)
                for idx_p in range(n_lw - 1):
                    p0 = pts_b[idx_p]
                    p1 = pts_b[idx_p + 1]
                    _append_bulged_2d_segment(coords, float(p0[0]), float(p0[1]), float(p1[0]), float(p1[1]), float(p0[4]))
                if is_cl and n_lw >= 2:
                    pn = pts_b[-1]
                    pf = pts_b[0]
                    _append_bulged_2d_segment(coords, float(pn[0]), float(pn[1]), float(pf[0]), float(pf[1]), float(pn[4]))
                pts_out = [[round3(cx), round3(cy)] for cx, cy in coords]
                close_flag = False if is_cl else False
            else:
                pts_out = [[round3(float(p[0])), round3(float(p[1]))] for p in pts_b]
                close_flag = is_cl
            if len(pts_out) >= 2:
                p_pl: dict[str, Any] = {"k": "poly", "h": hnd, "l": lname, "pts": pts_out, "c": close_flag}
                primitives.append(_attach_ovr(p_pl) if has_ovr else p_pl)
        elif dt == "CIRCLE":
            c_pt = raw_d.get("center") or dxf_ns.center
            r_v = float(raw_d.get("radius") if "radius" in raw_d else dxf_ns.radius)
            p_ci: dict[str, Any] = {"k": "circle", "h": hnd, "l": lname, "d": [round3(float(c_pt.x)), round3(float(c_pt.y)), round3(r_v)]}
            primitives.append(_attach_ovr(p_ci) if has_ovr else p_ci)
        elif dt == "ARC":
            c_pt = raw_d.get("center") or dxf_ns.center
            r_v = float(raw_d.get("radius") if "radius" in raw_d else dxf_ns.radius)
            sa_v = float(raw_d.get("start_angle") if "start_angle" in raw_d else dxf_ns.start_angle)
            ea_v = float(raw_d.get("end_angle") if "end_angle" in raw_d else dxf_ns.end_angle)
            p_ar: dict[str, Any] = {
                "k": "arc",
                "h": hnd,
                "l": lname,
                "d": [round3(float(c_pt.x)), round3(float(c_pt.y)), round3(r_v), round3(sa_v), round3(ea_v)],
            }
            primitives.append(_attach_ovr(p_ar) if has_ovr else p_ar)
        elif dt == "HATCH":
            is_solid = bool(int(raw_d.get("solid_fill", 0) or 0)) or (
                str(raw_d.get("pattern_name", "SOLID") or "SOLID").strip().upper() == "SOLID"
            )
            if is_solid:
                rings = _extract_hatch_boundary_polygons_2d(ent)
                valid_rings = [[[round(px, 3), round(py, 3)] for px, py in rg] for rg in rings if len(rg) >= 3]
                if valid_rings:
                    p_sh: dict[str, Any] = {"k": "solid", "h": hnd, "l": lname, "pts": valid_rings[0]}
                    if len(valid_rings) > 1:
                        p_sh["holes"] = valid_rings[1:]
                    primitives.append(_attach_ovr(p_sh) if has_ovr else p_sh)
            else:
                try:
                    for ls, le in _plot_hatch_segments(ent, _hatching_sc):
                        p_hl: dict[str, Any] = {
                            "k": "seg",
                            "h": hnd,
                            "l": lname,
                            "d": [round3(float(ls.x)), round3(float(ls.y)), round3(float(le.x)), round3(float(le.y))],
                        }
                        primitives.append(_attach_ovr(p_hl) if has_ovr else p_hl)
                except Exception:
                    pass
        elif dt == "TEXT":
            raw_tx = str(raw_d.get("text", "") or "")
            txt_dec = _dec_ctrl_sc(raw_tx) if ("%%" in raw_tx) else raw_tx
            if txt_dec.strip():
                halign = int(raw_d.get("halign", 0) or 0)
                valign = int(raw_d.get("valign", 0) or 0)
                rot_t = float(raw_d.get("rotation", 0.0) or 0.0)
                h_t = float(raw_d.get("height", 3.5) or 3.5)
                align_mode = ""
                if halign == 0 and valign == 0:
                    ins_t = raw_d.get("insert") or dxf_ns.insert
                    ix, iy = float(ins_t.x), float(ins_t.y)
                else:
                    _al_enum, p1, p2 = ent.get_placement()
                    if halign in {3, 5} and p1 is not None and p2 is not None:
                        ix, iy = 0.5 * (float(p1.x) + float(p2.x)), 0.5 * (float(p1.y) + float(p2.y))
                        if abs(float(p2.x) - float(p1.x)) > 1e-9 or abs(float(p2.y) - float(p1.y)) > 1e-9:
                            rot_t = _math_sc.degrees(_math_sc.atan2(float(p2.y) - float(p1.y), float(p2.x) - float(p1.x))) % 360.0
                    else:
                        ins_t = p1 if p1 is not None else dxf_ns.insert
                        ix, iy = float(ins_t.x), float(ins_t.y)
                    if halign == 4:
                        align_mode = "mc"
                    else:
                        v_pref = {3: "t", 2: "m", 1: "b"}.get(valign, "")
                        h_suf = "c" if halign in {1, 3, 5} else ("r" if halign == 2 else "l")
                        if v_pref:
                            align_mode = f"{v_pref}{h_suf}"
                        elif h_suf != "l":
                            align_mode = h_suf
                p_tx: dict[str, Any] = {
                    "k": "text",
                    "h": hnd,
                    "l": lname,
                    "x": round3(ix),
                    "y": round3(iy),
                    "s": _round_txt_sz_sc(h_t, min_text_h),
                    "r": round(rot_t % 360.0, 2) if abs(rot_t) > 1e-6 else 0.0,
                    "t": txt_dec,
                }
                if align_mode:
                    p_tx["a"] = align_mode
                primitives.append(_attach_ovr(p_tx) if has_ovr else p_tx)
        elif dt == "MTEXT":
            raw_mt = str(getattr(ent, "text", "") or "")
            txt_m = _fast_clean_mtext_plain(raw_mt, _clean_mtext_sc)
            if txt_m.strip():
                ins_m = raw_d.get("insert") or dxf_ns.insert
                ix_m, iy_m = float(ins_m.x), float(ins_m.y)
                h_m = float(raw_d.get("char_height", 3.5) or 3.5)
                if "text_direction" in raw_d:
                    try:
                        rot_m = float(ent.get_rotation())
                    except Exception:
                        rot_m = float(raw_d.get("rotation", 0.0) or 0.0)
                else:
                    rot_m = float(raw_d.get("rotation", 0.0) or 0.0)
                att_pt = int(raw_d.get("attachment_point", 1) or 1)
                align_m = _mt_attach_sc.get(att_pt, "tl")
                p_mt: dict[str, Any] = {
                    "k": "text",
                    "h": hnd,
                    "l": lname,
                    "x": round3(ix_m),
                    "y": round3(iy_m),
                    "s": _round_txt_sz_sc(h_m, min_text_h),
                    "r": round(rot_m % 360.0, 2) if abs(rot_m) > 1e-6 else 0.0,
                    "t": txt_m,
                    "a": align_m,
                }
                primitives.append(_attach_ovr(p_mt) if has_ovr else p_mt)
        elif dt == "SOLID":
            pts_s: list[list[float]] = []
            for vk in ("vtx0", "vtx1", "vtx3", "vtx2"):
                if dxf_ns.hasattr(vk):
                    vv = getattr(dxf_ns, vk)
                    pts_s.append([round3(float(vv.x)), round3(float(vv.y))])
            if len(pts_s) >= 3:
                p_so: dict[str, Any] = {"k": "solid", "h": hnd, "l": lname, "pts": pts_s}
                primitives.append(_attach_ovr(p_so) if has_ovr else p_so)
        elif dt == "POINT":
            loc_p = raw_d.get("location") or dxf_ns.location
            rx_p, ry_p = round3(float(loc_p.x)), round3(float(loc_p.y))
            p_pt: dict[str, Any] = {"k": "seg", "h": hnd, "l": lname, "d": [rx_p, ry_p, rx_p, ry_p]}
            primitives.append(_attach_ovr(p_pt) if has_ovr else p_pt)

        added_n = len(primitives) - before_cnt
        if added_n > 0:
            _bump_layer_count(lname, added_n)
        if len(primitives) >= _prim_limit_sc:
            return None

    prim_b = _prim_bounds_sc(primitives)
    if prim_b is None:
        return None

    tables_out = {
        "insunits": insunits,
        "layer_aci": layer_aci,
        "layer_aci_ci": {k.casefold(): v for k, v in layer_aci.items()},
        "layer_true_rgb": layer_true_rgb,
        "layer_true_rgb_ci": {k.casefold(): v for k, v in layer_true_rgb.items()},
        "layer_lw_mm": layer_lw_mm,
        "layer_lw_mm_ci": {k.casefold(): v for k, v in layer_lw_mm.items()},
        "layer_ltype": layer_ltype,
        "layer_ltype_ci": {k.casefold(): v for k, v in layer_ltype.items()},
        "ent_props": ent_props,
    }
    scene_out = {
        "active_layout": "Model",
        "paper_setup": resolve_layout_paper_setup_mm(doc_obj, "Model"),
        "layers": list(layer_defs.values()),
        "primitives": primitives,
        "bounds_mm": prim_b,
    }
    return scene_out, tables_out


def _cached_ctb_key(
    doc: Any, src: Path, layouts: list[str], margin_mm: float,
    font_name: str, coverage: set[int] | None, ctb: dict[int, CTBColorStyle],
    custom: bool, monochrome: bool, cap_scale: float,
) -> tuple[Any, ...] | None:
    digest = _delivery_reuse.plot_digest(doc, "source")
    if digest is None or custom or layouts != ["Model"]:
        return None
    # A registered face can change under the same name. Bind both its file
    # contents and the selected subfont/coverage, including the symbol policy.
    face = pdfmetrics.getFont(font_name).face
    filename = getattr(face, "filename", None)
    if not filename or not isinstance(filename, (str, Path)):
        return None
    try:
        font_sha = font_file_digest(Path(filename))
    except OSError:
        return None
    return (digest, src.stem, margin_mm, font_name, font_sha, cap_scale, frozenset(coverage or ()),
            repr(ctb), monochrome, repr(LINETYPE_DASH_PATTERNS))


def _finish_ctb_plot(
    src: Path, dst: Path, doc_obj: Any, layouts_to_render: list[str],
    ctb_source: str | Path | None, pdf_bytes: bytes, pages_meta: list[dict[str, Any]],
    rendered_scenes: dict[str, dict[str, Any]], precomputed_expected_by_layout: dict[str, Any],
    dxf_tables: dict[str, Any] | None, _out_scenes: dict[str, dict[str, Any]] | None,
    *, reused: bool,
) -> dict[str, Any]:
    import hashlib as _hashlib_rl

    dst.write_bytes(pdf_bytes)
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
        _pdf_bytes=pdf_bytes,
        _precomputed_expected=precomputed_expected_by_layout,
    )
    first_page_size = pages_meta[0]["page_size_pt"] if pages_meta else (0.0, 0.0)
    return {
        "pdf_path": str(dst),
        "sha256": _hashlib_rl.sha256(pdf_bytes).hexdigest(),
        "size": len(pdf_bytes),
        "layout_name": layouts_to_render[0],
        "layout_names": layouts_to_render,
        "page_count": len(pages_meta),
        "pages": pages_meta,
        "primitive_count": sum(p["primitive_count"] for p in pages_meta),
        "render_reused": reused,
        "page_size_pt": first_page_size,
        "ctb_stream_verification": ctb_ver,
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
    src = Path(dxf_path).expanduser().resolve(strict=True)
    dst = Path(pdf_path).expanduser().resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    doc_obj = _plot_document(src, doc)

    layouts_to_render = [_validate_opensource_layout_name(x) for x in (layout_names if layout_names else [layout_name])]
    ctb_map = load_ctb_plot_styles(ctb_source)
    custom_ctb = _is_custom_ctb_source(ctb_source)
    monochrome_ctb = _is_monochrome_ctb_source(ctb_source)
    font_name, supported_cps = _ensure_cjk_pdf_font_info()
    cap_scale = _reportlab_cap_scale(font_name)

    key = _cached_ctb_key(
        doc_obj, src, layouts_to_render, margin_mm, font_name, supported_cps,
        ctb_map, custom_ctb, monochrome_ctb, cap_scale,
    )
    cached = _delivery_reuse.previous_plot("reportlab", key)
    if cached is not None:
        pdf_bytes, (pages_meta, rendered_scenes, expected) = cached
        return _finish_ctb_plot(
            src, dst, doc_obj, layouts_to_render, ctb_source, pdf_bytes, pages_meta,
            rendered_scenes, expected, None, _out_scenes, reused=True,
        )

    fast_ms_pair = (
        _try_fast_extract_modelspace_plot_scene_and_tables(doc_obj)
        if layouts_to_render == ["Model"]
        else None
    )
    if fast_ms_pair is not None:
        fast_ms_scene, dxf_tables = fast_ms_pair
    else:
        fast_ms_scene = None
        dxf_tables = _collect_dxf_entity_and_layer_styles(src, doc=doc_obj)
    ent_props_ref = dxf_tables["ent_props"]
    doc_units_code = int(dxf_tables["insunits"])

    import io as _io
    from reportlab import rl_config as _rl_cfg

    _prev_rl_a85 = getattr(_rl_cfg, "useA85", 1)
    _rl_cfg.useA85 = 0
    rl_buf = _io.BytesIO()
    precomputed_expected_by_layout: dict[
        str, tuple[dict[tuple[float, float, float, float], float], set[tuple[float, float, float]]]
    ] = {}
    try:
        c = rl_canvas.Canvas(rl_buf, pageCompression=1)
        c.setTitle(f"{src.stem} ({', '.join(layouts_to_render)})")

        pages_meta: list[dict[str, Any]] = []
        rendered_scenes: dict[str, dict[str, Any]] = {}

        for ln in layouts_to_render:
            if ln == "Model" and fast_ms_scene is not None:
                scene = fast_ms_scene
            else:
                scene = _supplement_scene_with_solid_hatches(
                    doc_obj,
                    ln,
                    extract_dxf_vector_scene(
                        src, layout_name=ln, plot_only=True, doc=doc_obj, include_entity_meta=False
                    ),
                )
            rendered_scenes[ln] = scene
            paper_setup = scene.get("paper_setup")
            xmin, ymin, xmax, ymax = _plot_bounds(scene, doc_obj, font_name)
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
            style_cache: dict[tuple[Any, ...], tuple[tuple[float, float, float], float, float, str]] = {}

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

            def _resolve_cached_style(prim: dict[str, Any]) -> tuple[tuple[float, float, float], float, float, str]:
                lname = str(prim.get("l", "0") or "0")
                hnd_u = str(prim.get("h", "") or "").upper()
                is_sub = bool(prim.get("sub"))
                ent_p = None if is_sub else ent_props_ref.get(hnd_u)
                if (
                    ent_p is None and not is_sub and "aci" not in prim
                    and "rgb" not in prim and "lw" not in prim and "lt" not in prim
                ):
                    cache_k: tuple[Any, ...] = (lname,)
                else:
                    raw_rgb = prim.get("rgb")
                    rgb_k = tuple(raw_rgb) if isinstance(raw_rgb, (list, tuple)) else None
                    ent_k = (
                        None
                        if ent_p is None
                        else (ent_p.get("aci"), ent_p.get("true_rgb"), ent_p.get("lw_mm"), ent_p.get("lt"))
                    )
                    cache_k = (lname, prim.get("aci"), rgb_k, prim.get("lw"), prim.get("lt"), is_sub, ent_k)
                hit = style_cache.get(cache_k)
                if hit is not None:
                    return hit
                plot_rgb, lw_mm, lw_pt, lt_up, has_ent_lt = _resolve_primitive_effective_plot_style(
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
                res = (plot_rgb, round(lw_mm, 3), round(lw_pt, 4), dash_code)
                style_cache[cache_k] = res
                return res

            page_exp_strokes: dict[tuple[float, float, float, float], float] = {}
            page_exp_fills: set[tuple[float, float, float]] = set()
            wire_groups: dict[tuple[tuple[float, float, float], float, str], list[dict[str, Any]]] = {}
            text_queue: list[tuple[tuple[float, float, float], dict[str, Any]]] = []

            def _flush_non_solid_run() -> None:
                nonlocal cur_font_size
                if wire_groups:
                    raw_code_list = getattr(c, "_code", None)
                    is_fast_list = isinstance(raw_code_list, list)
                    for (g_rgb, g_lw, g_dash), g_prims in wire_groups.items():
                        _apply_stroke_state(g_rgb, g_lw, g_dash)
                        fast_cmds: list[str] = []
                        path_obj = None
                        has_curve = False
                        for wp in g_prims:
                            wk = wp["k"]
                            if is_fast_list:
                                if wk == "seg":
                                    x1, y1, x2, y2 = wp["d"]
                                    fast_cmds.append(
                                        f"{x1 * scale_pt + off_x_pt:.2f} {y1 * scale_pt + off_y_pt:.2f} m "
                                        f"{x2 * scale_pt + off_x_pt:.2f} {y2 * scale_pt + off_y_pt:.2f} l"
                                    )
                                elif wk == "poly":
                                    pts = wp["pts"]
                                    if len(pts) >= 2:
                                        tail_l = " ".join(
                                            f"{px * scale_pt + off_x_pt:.2f} {py * scale_pt + off_y_pt:.2f} l"
                                            for px, py in pts[1:]
                                        )
                                        close_tok = " h" if wp.get("c") else ""
                                        fast_cmds.append(
                                            f"{pts[0][0] * scale_pt + off_x_pt:.2f} {pts[0][1] * scale_pt + off_y_pt:.2f} m "
                                            f"{tail_l}{close_tok}"
                                        )
                                elif wk == "arc":
                                    cx_m, cy_m, r_m, sa_d, ea_d = wp["d"]
                                    rp = max(0.2, r_m * scale_pt)
                                    ext_ang = (ea_d - sa_d) % 360.0
                                    if abs(ext_ang) < 1e-4:
                                        ext_ang = 360.0
                                    fast_cmds.append(
                                        _format_pdf_bezier_arc_cmd(
                                            cx_m * scale_pt + off_x_pt,
                                            cy_m * scale_pt + off_y_pt,
                                            rp,
                                            sa_d,
                                            ext_ang,
                                        )
                                    )
                                elif wk == "circle":
                                    cx_m, cy_m, r_m = wp["d"]
                                    rp = max(0.2, r_m * scale_pt)
                                    fast_cmds.append(
                                        _format_pdf_bezier_arc_cmd(
                                            cx_m * scale_pt + off_x_pt,
                                            cy_m * scale_pt + off_y_pt,
                                            rp,
                                            0.0,
                                            360.0,
                                            close_ring=True,
                                        )
                                    )
                            else:
                                if path_obj is None:
                                    path_obj = c.beginPath()
                                if wk == "seg":
                                    x1, y1, x2, y2 = wp["d"]
                                    path_obj.moveTo(round(x1 * scale_pt + off_x_pt, 2), round(y1 * scale_pt + off_y_pt, 2))
                                    path_obj.lineTo(round(x2 * scale_pt + off_x_pt, 2), round(y2 * scale_pt + off_y_pt, 2))
                                    has_curve = True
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
                                        has_curve = True
                                elif wk == "circle":
                                    cx_m, cy_m, r_m = wp["d"]
                                    rp = max(0.2, r_m * scale_pt)
                                    path_obj.circle(cx_m * scale_pt + off_x_pt, cy_m * scale_pt + off_y_pt, rp)
                                    has_curve = True
                                elif wk == "arc":
                                    cx_m, cy_m, r_m, sa_d, ea_d = wp["d"]
                                    rp = max(0.2, r_m * scale_pt)
                                    px = cx_m * scale_pt + off_x_pt
                                    py = cy_m * scale_pt + off_y_pt
                                    ext_ang = (ea_d - sa_d) % 360.0
                                    if abs(ext_ang) < 1e-4:
                                        ext_ang = 360.0
                                    path_obj.arc(px - rp, py - rp, px + rp, py + rp, startAng=sa_d, extent=ext_ang)
                                    has_curve = True
                            if len(fast_cmds) >= 2048 and is_fast_list:
                                raw_code_list.append("\n".join(fast_cmds) + "\nS")
                                fast_cmds.clear()
                        if fast_cmds and is_fast_list:
                            raw_code_list.append("\n".join(fast_cmds) + "\nS")
                        if has_curve and path_obj is not None:
                            c.drawPath(path_obj, stroke=1, fill=0)
                    wire_groups.clear()

                if text_queue:
                    active_tx_obj: Any = None
                    active_tx_rgb: tuple[float, float, float] | None = None
                    active_tx_fsize: float | None = None
                    for t_rgb, tp in text_queue:
                        raw_txt = str(tp.get("t", ""))
                        txt = normalize_cad_pdf_text(raw_txt, font_name=font_name, supported_codepoints=supported_cps)
                        if not txt:
                            continue
                        if txt.strip():
                            page_exp_fills.add((round(t_rgb[0], 3), round(t_rgb[1], 3), round(t_rgb[2], 3)))
                        lines = txt.splitlines() or [txt]
                        width_factor, line_spacing = _plot_text_factors(doc_obj, tp)
                        cap = float(tp.get("s", 3.0)) * scale_pt
                        fsize = round(max(2.5, cap * cap_scale), 3)
                        leading = cap * (5.0 / 3.0) * line_spacing
                        tx_pt = tp["x"] * scale_pt + off_x_pt
                        ty_pt = tp["y"] * scale_pt + off_y_pt
                        rot = float(tp.get("r", 0.0) or 0.0)
                        align = str(tp.get("a", "") or "").strip().lower()
                        n_lines = len(lines)
                        if abs(rot) > 1e-3 or width_factor != 1.0:
                            if active_tx_obj is not None:
                                c.drawText(active_tx_obj)
                                active_tx_obj = None
                                active_tx_rgb = None
                                active_tx_fsize = None
                            _apply_fill_state(t_rgb)
                            c.saveState()
                            c.setFont(font_name, fsize)
                            c.translate(tx_pt, ty_pt)
                            c.rotate(rot)
                            c.scale(width_factor, 1.0)
                            for idx_ln, line_txt in enumerate(lines):
                                if not line_txt:
                                    continue
                                y_off = _baseline_offset(align, idx_ln, n_lines, cap, leading)
                                if align in {"c", "tc", "mc", "bc"}:
                                    c.drawCentredString(0.0, y_off, line_txt)
                                elif align in {"r", "tr", "mr", "br"}:
                                    c.drawRightString(0.0, y_off, line_txt)
                                else:
                                    c.drawString(0.0, y_off, line_txt)
                            c.restoreState()
                            cur_font_size = None
                        else:
                            if active_tx_obj is not None and active_tx_rgb != t_rgb:
                                c.drawText(active_tx_obj)
                                active_tx_obj = None
                                active_tx_fsize = None
                            if active_tx_obj is None:
                                _apply_fill_state(t_rgb)
                                active_tx_obj = c.beginText()
                                # Each line has an explicit origin. ReportLab's
                                # cursor-free form avoids measuring it again.
                                emit_line = getattr(active_tx_obj, "_textOut", active_tx_obj.textOut)
                                active_tx_rgb = t_rgb
                                active_tx_fsize = None
                            if active_tx_fsize != fsize:
                                active_tx_obj.setFont(font_name, fsize)
                                active_tx_fsize = fsize
                                cur_font_size = fsize
                            for idx_ln, line_txt in enumerate(lines):
                                if not line_txt:
                                    continue
                                y_off = _baseline_offset(align, idx_ln, n_lines, cap, leading)
                                draw_x = tx_pt
                                if align in {"c", "tc", "mc", "bc"}:
                                    draw_x = tx_pt - 0.5 * c.stringWidth(line_txt, font_name, fsize)
                                elif align in {"r", "tr", "mr", "br"}:
                                    draw_x = tx_pt - c.stringWidth(line_txt, font_name, fsize)
                                active_tx_obj.setTextOrigin(draw_x, ty_pt + y_off)
                                emit_line(line_txt)
                    if active_tx_obj is not None:
                        c.drawText(active_tx_obj)
                    text_queue.clear()

            last_stroke = None
            for prim in scene["primitives"]:
                plot_rgb, lw_mm_v, lw_pt, dash_code = _resolve_cached_style(prim)
                k = prim["k"]
                if k in {"seg", "poly", "circle", "arc"}:
                    stroke = (plot_rgb, lw_pt, lw_mm_v)
                    if stroke != last_stroke and (k != "poly" or len(prim.get("pts", ())) >= 2):
                        page_exp_strokes[(round(plot_rgb[0], 3), round(plot_rgb[1], 3), round(plot_rgb[2], 3), round(lw_pt, 3))] = lw_mm_v
                        last_stroke = stroke
                    wire_groups.setdefault((plot_rgb, lw_pt, dash_code), []).append(prim)
                elif k == "text":
                    text_queue.append((plot_rgb, prim))
                elif k == "solid":
                    _flush_non_solid_run()
                    pts = prim["pts"]
                    if len(pts) >= 3:
                        page_exp_fills.add((round(plot_rgb[0], 3), round(plot_rgb[1], 3), round(plot_rgb[2], 3)))
                        _apply_fill_state(plot_rgb)
                        path_obj = c.beginPath()
                        path_obj.moveTo(pts[0][0] * scale_pt + off_x_pt, pts[0][1] * scale_pt + off_y_pt)
                        for px, py in pts[1:]:
                            path_obj.lineTo(px * scale_pt + off_x_pt, py * scale_pt + off_y_pt)
                        path_obj.close()
                        if "holes" in prim:
                            for h_ring in prim["holes"]:
                                if len(h_ring) >= 3:
                                    path_obj.moveTo(
                                        h_ring[0][0] * scale_pt + off_x_pt,
                                        h_ring[0][1] * scale_pt + off_y_pt,
                                    )
                                    for hpx, hpy in h_ring[1:]:
                                        path_obj.lineTo(hpx * scale_pt + off_x_pt, hpy * scale_pt + off_y_pt)
                                    path_obj.close()
                            c.drawPath(path_obj, stroke=0, fill=1, fillMode=0)
                        else:
                            c.drawPath(path_obj, stroke=0, fill=1)

            _flush_non_solid_run()
            precomputed_expected_by_layout[ln] = (page_exp_strokes, page_exp_fills)

            c.showPage()
            prim_cnt = len(scene["primitives"])
            pages_meta.append(
                {
                    "layout_name": scene["active_layout"],
                    "paper_setup": paper_setup,
                    "bounds_mm": [xmin, ymin, xmax, ymax],
                    "span_w": span_w,
                    "span_h": span_h,
                    "coord_to_mm": round(coord_to_mm, 8),
                    "plot_scale": round(plot_scale_used, 8),
                    "page_size_pt": (round(page_w_pt, 2), round(page_h_pt, 2)),
                    "primitive_count": prim_cnt,
                }
            )

        c.save()
        pdf_bytes = rl_buf.getvalue()
    finally:
        _rl_cfg.useA85 = _prev_rl_a85
    if fast_ms_pair is not None and pages_meta[0]["primitive_count"] > 2000:
        _delivery_reuse.remember_plot(
            "reportlab", key, pdf_bytes, (pages_meta, rendered_scenes, precomputed_expected_by_layout),
        )
    return _finish_ctb_plot(
        src, dst, doc_obj, layouts_to_render, ctb_source, pdf_bytes, pages_meta,
        rendered_scenes, precomputed_expected_by_layout, dxf_tables, _out_scenes, reused=False,
    )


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
    doc = _plot_document(dxf_path, doc)
    nonplot_layers_cf: set[str] = {"defpoints"}
    for lyr in doc.layers:
        lname = str(lyr.dxf.name).strip()
        if (
            bool(lyr.is_off())
            or bool(lyr.is_frozen())
            or int(lyr.dxf.get("plot", 1) if lyr.dxf.hasattr("plot") else 1) == 0
            or lname.upper() == "DEFPOINTS"
        ):
            nonplot_layers_cf.add(lname.casefold())

    has_any_xref_block = any(
        getattr(blk, "block", None) is not None
        and bool(
            blk.block.is_xref
            or blk.block.is_xref_overlay
            or (int(blk.block.dxf.get("flags", 0) or 0) & 12)
        )
        for blk in doc.blocks
    )
    has_entity_on_nonplot_layer = False
    has_any_invisible_or_attdef = False
    has_any_text_bearing = False
    has_block_ref_or_dim = False
    for lay_chk in doc.layouts:
        for e in lay_chk:
            dt_e = e.dxftype()
            raw_e = e.dxf.__dict__
            e_layer_cf = str(raw_e.get("layer", "0")).strip().casefold()
            if e_layer_cf in nonplot_layers_cf:
                has_entity_on_nonplot_layer = True
            if raw_e.get("invisible", 0) or dt_e == "ATTDEF":
                has_any_invisible_or_attdef = True
            if dt_e in {"TEXT", "MTEXT", "DIMENSION", "ATTRIB", "ATTDEF", "INSERT", "MLEADER", "MULTILEADER"}:
                has_any_text_bearing = True
            if dt_e in {"INSERT", "DIMENSION"}:
                has_block_ref_or_dim = True
                if dt_e == "INSERT":
                    for att in getattr(e, "attribs", ()):
                        att_raw = att.dxf.__dict__
                        if str(att_raw.get("layer", "0")).strip().casefold() in nonplot_layers_cf:
                            has_entity_on_nonplot_layer = True
                        if att_raw.get("invisible", 0):
                            has_any_invisible_or_attdef = True

    if has_block_ref_or_dim and not (has_entity_on_nonplot_layer and has_any_invisible_or_attdef and has_any_text_bearing):
        for blk in doc.blocks:
            if getattr(blk, "is_any_layout", False):
                continue
            for be in blk:
                bdt = be.dxftype()
                braw = be.dxf.__dict__
                if str(braw.get("layer", "0")).strip().casefold() in nonplot_layers_cf:
                    has_entity_on_nonplot_layer = True
                if braw.get("invisible", 0) or bdt == "ATTDEF":
                    has_any_invisible_or_attdef = True
                if bdt in {"TEXT", "MTEXT", "DIMENSION", "ATTRIB", "ATTDEF", "MLEADER", "MULTILEADER"}:
                    has_any_text_bearing = True

    can_have_hidden_text = has_any_text_bearing and (
        has_entity_on_nonplot_layer or has_any_invisible_or_attdef or has_any_xref_block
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
_CACHED_MPL_CJK_TTF_PATH: str | None = None
_CACHED_MPL_CJK_FT2FONT: Any = None
_CACHED_MPL_CJK_FALLBACK_PROP: Any = None
_CACHED_MPL_CJK_FALLBACK_FT2FONT: Any = None
_EXTRACTED_TTC_TTF_CACHE: dict[tuple[str, int], tuple[Path, str]] = {}
_CACHED_MPL_CJK_ADVANCE_EM: dict[tuple[Any, int], float] = {}
_CACHED_MPL_FONT_PROP_BY_SIZE: dict[tuple[bool, float], Any] = {}
_MPL_SUBSET_CACHE_INSTALLED: bool = False
_CJK_PROBE_CODEPOINTS: tuple[int, ...] = (ord("中"), ord("文"), ord("给"), ord("管"), ord("Φ"))


def _is_valid_cjk_ft2font(ft_cand: Any, font_name_hint: str) -> bool:
    """Verify `ft_cand` maps all CJK + `Φ` probe codepoints to distinct non-zero glyph indices (excluding LastResort)."""
    low_nm = font_name_hint.lower()
    if "lastresort" in low_nm:
        return False
    fam_nm = str(getattr(ft_cand, "family_name", "") or "").lower()
    if "lastresort" in fam_nm:
        return False
    gids = [int(ft_cand.get_char_index(cp)) for cp in _CJK_PROBE_CODEPOINTS]
    return (0 not in gids) and (len(set(gids)) == len(_CJK_PROBE_CODEPOINTS))


def _extract_ttc_subfont_cached_ttf(ttc_path: Path | str, subfont_index: int = 0) -> Path | None:
    """Extract a single verified face without renaming files on the temp volume."""
    from io import BytesIO
    from fontTools.ttLib import TTCollection
    from cad_skill_core.rendering.pdf_font_cache import private_font_file

    src_p = Path(ttc_path)
    if subfont_index < 0 or not src_p.is_file():
        return None
    try:
        key = (sha256_file(src_p), subfont_index)
        cached = _EXTRACTED_TTC_TTF_CACHE.get(key)
        if cached is not None:
            path, digest = cached
            if path.is_file() and not path.is_symlink() and sha256_file(path) == digest:
                return path
        buffer = BytesIO()
        with TTCollection(src_p, lazy=True) as collection:
            if subfont_index >= len(collection.fonts):
                return None
            collection.fonts[subfont_index].save(buffer)
        if sha256_file(src_p) != key[0]:
            return None
        entry = private_font_file(buffer.getvalue())
        _EXTRACTED_TTC_TTF_CACHE[key] = entry
        return entry[0]
    except Exception:
        return None


def _scan_system_cjk_font_candidates() -> tuple[list[Path], list[tuple[Path, int]]]:
    """Collect ordered single-face (`.ttf`/`.otf`) and collection (`.ttc`/`.otc`) CJK font candidates across OSes."""
    import os as _os
    from matplotlib.font_manager import fontManager

    single_face: list[Path] = []
    collections: list[tuple[Path, int]] = []
    for raw_fp, sub_idx in _SYSTEM_CJK_TTF_CANDIDATES:
        p_sys = Path(raw_fp)
        if sub_idx is None and p_sys.suffix.lower() in {".ttf", ".otf"}:
            single_face.append(p_sys)
        else:
            collections.append((p_sys, int(sub_idx or 0)))

    font_dirs: list[Path] = [
        Path.home() / ".local" / "share" / "fonts",
        Path.home() / ".fonts",
        Path.home() / "Library" / "Fonts",
        Path("/usr/local/share/fonts"),
        Path("/usr/share/fonts"),
    ]
    windir = _os.environ.get("WINDIR")
    if windir:
        font_dirs.append(Path(windir) / "Fonts")
    local_app = _os.environ.get("LOCALAPPDATA")
    if local_app:
        font_dirs.append(Path(local_app) / "Microsoft" / "Windows" / "Fonts")
    runner_tmp = _os.environ.get("RUNNER_TEMP")
    if runner_tmp:
        font_dirs.append(Path(runner_tmp))

    pref_kw = ("unifont", "noto", "cjk", "wqy", "simhei", "simsun", "msyh", "heiti", "songti", "pingfang", "droid", "unicode")
    dir_singles: list[Path] = []
    dir_colls: list[tuple[Path, int]] = []
    seen_dirs: set[str] = set()

    def _collect_dir(d_p: Path, depth: int) -> None:
        d_s = str(d_p)
        if d_s in seen_dirs or depth > 2 or not d_p.is_dir():
            return
        seen_dirs.add(d_s)
        try:
            for child in d_p.iterdir():
                if child.is_dir():
                    if depth < 2:
                        _collect_dir(child, depth + 1)
                    continue
                suf = child.suffix.lower()
                if suf in {".ttf", ".otf"} and "lastresort" not in child.name.lower():
                    dir_singles.append(child)
                elif suf in {".ttc", ".otc"}:
                    dir_colls.append((child, 0))
        except OSError:
            pass

    for fdir in font_dirs:
        _collect_dir(fdir, 0)

    def _rank_path(p_item: Path) -> tuple[int, str]:
        low = p_item.name.lower()
        return (0 if any(k in low for k in pref_kw) else 1, low)

    dir_singles.sort(key=_rank_path)
    dir_colls.sort(key=lambda item: _rank_path(item[0]))
    single_face.extend(dir_singles)
    collections.extend(dir_colls)

    for fm_entry in getattr(fontManager, "ttflist", ()):
        fname = getattr(fm_entry, "fname", None)
        if not isinstance(fname, str):
            continue
        low_f = fname.lower()
        if "lastresort" in low_f:
            continue
        if low_f.endswith((".ttf", ".otf")):
            single_face.append(Path(fname))
        elif low_f.endswith((".ttc", ".otc")):
            collections.append((Path(fname), 0))
    return single_face, collections


def _resolve_cjk_mpl_font_and_ft2() -> tuple[Any, str | None, Any]:
    """Locate a working CJK `FontProperties` + `FT2Font` across `.ttf`, `.otf`, and `.ttc` (with `TTCollection` fallback)."""
    from matplotlib.font_manager import FontProperties, get_font

    single_face, collections = _scan_system_cjk_font_candidates()
    seen_paths: set[str] = set()

    for fp in single_face:
        fp_str = str(fp)
        if fp_str in seen_paths:
            continue
        seen_paths.add(fp_str)
        if not fp.is_file():
            continue
        try:
            ft_cand = get_font(fp_str)
            if _is_valid_cjk_ft2font(ft_cand, fp.name):
                return FontProperties(fname=fp_str), fp_str, ft_cand
        except Exception:
            continue

    seen_colls: set[tuple[str, int]] = set()
    for fp_c, sub_i in collections:
        ck = (str(fp_c), int(sub_i))
        if ck in seen_colls:
            continue
        seen_colls.add(ck)
        if not fp_c.is_file():
            continue
        if int(sub_i) == 0:
            try:
                ft_direct = get_font(str(fp_c))
                if _is_valid_cjk_ft2font(ft_direct, fp_c.name):
                    return FontProperties(fname=str(fp_c)), str(fp_c), ft_direct
            except Exception:
                pass
        extracted_ttf = _extract_ttc_subfont_cached_ttf(fp_c, int(sub_i))
        if extracted_ttf is not None:
            try:
                ext_s = str(extracted_ttf)
                ft_ext = get_font(ext_s)
                if _is_valid_cjk_ft2font(ft_ext, fp_c.name):
                    return FontProperties(fname=ext_s), ext_s, ft_ext
            except Exception:
                continue

    # The offline bundle's font is private and never registered with the OS.
    from cad_skill_core.fonts.bundled_font import bundled_font_path

    private_font = bundled_font_path()
    if private_font is not None:
        try:
            ft = get_font(str(private_font))
            if _is_valid_cjk_ft2font(ft, private_font.name):
                return FontProperties(fname=str(private_font)), str(private_font), ft
        except Exception:
            pass
    return None, None, None


def _get_matplotlib_cjk_font_prop() -> Any:
    """Resolve and cache a CJK `.ttf`/`.otf`/`.ttc` `FontProperties` and its `FT2Font` metrics handle across macOS/Linux/Windows."""
    global _CACHED_MPL_CJK_TTF_PROP, _CACHED_MPL_CJK_TTF_PATH, _CACHED_MPL_CJK_FT2FONT
    if _CACHED_MPL_CJK_TTF_PROP is not None:
        return None if _CACHED_MPL_CJK_TTF_PROP is False else _CACHED_MPL_CJK_TTF_PROP
    try:
        prop, p_str, ft_obj = _resolve_cjk_mpl_font_and_ft2()
        if prop is not None:
            _CACHED_MPL_CJK_TTF_PATH = p_str
            _CACHED_MPL_CJK_TTF_PROP = prop
            _CACHED_MPL_CJK_FT2FONT = ft_obj
            return _CACHED_MPL_CJK_TTF_PROP
    except Exception:
        pass
    _CACHED_MPL_CJK_TTF_PROP = False
    return None


def _get_matplotlib_cjk_fallback_font_prop() -> Any:
    """Secondary `.otf`/`.ttc`/default `FT2Font` resolver so `_FastBatchTextArtist` stays fast even if primary `.ttf` cache is disabled."""
    global _CACHED_MPL_CJK_FALLBACK_PROP, _CACHED_MPL_CJK_FALLBACK_FT2FONT
    if _CACHED_MPL_CJK_FALLBACK_PROP is not None:
        return _CACHED_MPL_CJK_FALLBACK_PROP
    from matplotlib.font_manager import FontProperties, findfont, get_font

    try:
        prop, _p_str, ft_obj = _resolve_cjk_mpl_font_and_ft2()
        if prop is not None:
            _CACHED_MPL_CJK_FALLBACK_PROP = prop
            _CACHED_MPL_CJK_FALLBACK_FT2FONT = ft_obj
            return prop
    except Exception:
        pass
    fb_prop = FontProperties()
    try:
        _CACHED_MPL_CJK_FALLBACK_FT2FONT = get_font(findfont(fb_prop))
    except Exception:
        _CACHED_MPL_CJK_FALLBACK_FT2FONT = None
    _CACHED_MPL_CJK_FALLBACK_PROP = fb_prop
    return fb_prop


def _get_cached_mpl_font_prop_sized(size_pt: float, *, use_cjk: bool) -> Any:
    sz = round(float(size_pt), 2)
    key = (use_cjk, sz)
    hit = _CACHED_MPL_FONT_PROP_BY_SIZE.get(key)
    if hit is not None:
        return hit
    from matplotlib.font_manager import FontProperties

    if use_cjk:
        base = _get_matplotlib_cjk_font_prop() or _get_matplotlib_cjk_fallback_font_prop()
        prop = base.copy() if base is not None else FontProperties()
    else:
        prop = FontProperties()
    prop.set_size(sz)
    if len(_CACHED_MPL_FONT_PROP_BY_SIZE) < 256:
        _CACHED_MPL_FONT_PROP_BY_SIZE[key] = prop
    return prop


@lru_cache(maxsize=1)
def _mpl_core_metrics() -> Any:
    """Metrics of the default PDF core sans face for ASCII-only batches."""
    import matplotlib
    from matplotlib._afm import AFM

    path = Path(matplotlib.get_data_path()) / "fonts" / "pdfcorefonts" / "Helvetica.afm"
    with path.open("rb") as stream:
        return AFM(stream)


def _mpl_cap_scale(ft: Any) -> float:
    """Read the independent renderer's actual cap-height, in its own font units."""
    if ft is None:
        return _cap_to_em_scale(_mpl_core_metrics().get_capheight(), 1000.0)
    from matplotlib import ft2font

    flags = getattr(ft2font, "LoadFlags", None)
    if flags is not None:
        unscaled = flags.NO_SCALE | flags.NO_HINTING
    else:  # Matplotlib < 3.10
        unscaled = ft2font.LOAD_NO_SCALE | ft2font.LOAD_NO_HINTING
    if not ft.get_char_index(ord("X")):
        return 1.0
    glyph = ft.load_char(ord("X"), flags=unscaled)
    return _cap_to_em_scale(float(glyph.height), float(ft.units_per_EM))


def _measure_cached_ttf_width_pt(
    text: str, fsize_pt: float, *, use_cjk: bool, face: Any = None,
    verified_font: tuple[Path, str] | None = None,
) -> float:
    """Fast O(|text|) text advance width in points backed by process-level cached glyph em-widths."""
    if not text:
        return 0.0
    ft_obj = (face or _CACHED_MPL_CJK_FT2FONT or _CACHED_MPL_CJK_FALLBACK_FT2FONT) if use_cjk else None
    if ft_obj is None:
        # AFM's bounding-box tuple reports the kerned advance at index 2.
        return _mpl_core_metrics().get_str_bbox_and_descent(text)[2] * fsize_pt / 1000.0
    em_total = 0.0
    # Do not retain a fresh plot's open file through the advance cache.
    identity = verified_font or ft_obj
    for ch in text:
        cp = ord(ch)
        key = (identity, cp)
        adv_em = _CACHED_MPL_CJK_ADVANCE_EM.get(key)
        if adv_em is None:
            try:
                ft_obj.set_size(100.0, 72.0)
                glyph = ft_obj.load_char(cp)
                adv_em = float(glyph.linearHoriAdvance) / (65536.0 * 100.0)
                if not (0.05 <= adv_em <= 2.0):
                    adv_em = 1.0 if cp >= 0x2E80 else 0.56
            except Exception:
                adv_em = 1.0 if cp >= 0x2E80 else 0.56
            if len(_CACHED_MPL_CJK_ADVANCE_EM) < 8192:
                _CACHED_MPL_CJK_ADVANCE_EM[key] = adv_em
        em_total += adv_em
    return em_total * fsize_pt


@lru_cache(maxsize=512)
def _arc_steps(r: float, start: float, step: float, count: int) -> tuple[tuple[float, float], ...]:
    """Reuse only invariant relative offsets for repeated arc segments."""
    from math import cos, sin

    return tuple((r * cos(start + k * step), r * sin(start + k * step)) for k in range(1, count + 1))


def _append_bulged_2d_segment(
    coords: list[tuple[float, float]],
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    bulge: float,
) -> None:
    """Append discretized 2D arc vertices from `(x0, y0)` to `(x1, y1)` for DXF bulge `tan(theta/4)`."""
    import math

    if abs(bulge) <= 1e-7:
        coords.append((x1, y1))
        return
    dx = x1 - x0
    dy = y1 - y0
    chord = math.hypot(dx, dy)
    if chord <= 1e-9:
        coords.append((x1, y1))
        return
    theta = 4.0 * math.atan(bulge)
    r = 0.25 * chord * (1.0 + bulge * bulge) / abs(bulge)
    d_center = 0.25 * chord * (1.0 - bulge * bulge) / bulge
    mx = 0.5 * (x0 + x1)
    my = 0.5 * (y0 + y1)
    cx = mx - d_center * (dy / chord)
    cy = my + d_center * (dx / chord)
    ang0 = math.atan2(y0 - cy, x0 - cx)
    r_scale = max(0.35, min(1.0, r / 8.0))
    n_seg = max(4, min(32, int(math.ceil(abs(math.degrees(theta)) * r_scale / 15.0))))
    d_ang = theta / n_seg
    for offset_x, offset_y in _arc_steps(r, ang0, d_ang, n_seg):
        coords.append((cx + offset_x, cy + offset_y))


def _plot_hatch_segments(entity: Any, hatching: Any) -> Any:
    """Clip continuous parallel lines to a simple boundary in drawing coordinates.

    Both renderers compute their own segments. Use ezdxf's absolute baseline
    and half-open edge convention so translated shapes keep the pattern phase.
    Holes, dashes, curved edges and ambiguous intersections use the general
    hatch engine without retaining any provisional segments.
    """
    import math
    from ezdxf.math import Vec2

    def general():
        return hatching.hatch_entity(entity, jiggle_origin=False)

    if (
        len(entity.paths) != 1 or not entity.pattern or len(entity.pattern.lines) != 1
        or entity.pattern.lines[0].dash_length_items or entity.ocs().transform
    ):
        return general()
    boundary = entity.paths[0]
    if boundary.path_type_flags != 3 or not boundary.is_closed:
        return general()
    vertices = boundary.vertices
    if not 3 <= len(vertices) <= 64 or any(p[2] for p in vertices):
        return general()
    try:
        baseline = next(hatching.pattern_baselines(entity, jiggle_origin=False))
        pitch = baseline.normal_distance
        if abs(pitch) < 1e-3 or not math.isfinite(pitch):
            return general()
        polygon = [Vec2(p) for p in vertices]
        crossings: dict[int, list[Vec2]] = {}
        a = polygon[0]
        da = baseline.signed_distance(a)
        first = math.ceil(da / pitch)
        for b in polygon[1:] + polygon[:1]:
            # The general engine discards near-zero edges using both absolute
            # and relative tolerances, even when a baseline runs between them.
            if a.isclose(b):
                return general()
            db = baseline.signed_distance(b)
            last = math.ceil(db / pitch)
            low, high = (first, last) if first <= last else (last, first)
            if high - low > 2048:
                return general()
            for index in range(low, high):
                distance = index * pitch
                if abs(da - distance) < 1e-12:
                    if abs(db - distance) < 1e-12:
                        return general()  # Collinear, not a single intersection.
                    point = a
                elif abs(db - distance) < 1e-12:
                    point = b
                elif da < distance < db or db < distance < da:
                    point = a.lerp(b, abs((da - distance) / (da - db)))
                else:
                    return general()
                crossings.setdefault(index, []).append(point)
            a, da, first = b, db, last
        segments = []
        for hits in crossings.values():
            if len(hits) != 2:
                return general()
            a, b = hits
            if not a.isclose(b):
                segments.append((b, a) if b.round(10) < a.round(10) else (a, b))
        return segments
    except (AttributeError, TypeError, ValueError, IndexError, ArithmeticError, StopIteration):
        return general()


def _extract_hatch_boundary_polygons_2d(ent: Any) -> list[list[tuple[float, float]]]:
    """Extract 2D WCS boundary rings from a DXF `HATCH` (`PolylinePath` with bulge + `EdgePath`)."""
    from ezdxf import path as ez_path

    raw_attrs = ent.dxf.__dict__
    has_ext = "extrusion" in raw_attrs
    ocs = ent.ocs() if has_ext and ent.ocs().transform else None
    elev_pt = raw_attrs.get("elevation")
    elev_z = float(elev_pt.z) if elev_pt is not None and hasattr(elev_pt, "z") else 0.0

    rings: list[list[tuple[float, float]]] = []
    for hp in getattr(ent, "paths", ()):
        if hasattr(hp, "vertices") and ocs is None:
            verts = list(getattr(hp, "vertices", ()))
            if len(verts) < 2:
                continue
            is_closed = bool(getattr(hp, "is_closed", True))
            coords: list[tuple[float, float]] = [(float(verts[0][0]), float(verts[0][1]))]
            n_v = len(verts)
            for idx_v in range(n_v - 1):
                v0 = verts[idx_v]
                v1 = verts[idx_v + 1]
                b0 = float(v0[2]) if len(v0) > 2 else 0.0
                _append_bulged_2d_segment(coords, float(v0[0]), float(v0[1]), float(v1[0]), float(v1[1]), b0)
            if is_closed:
                vn = verts[-1]
                v_first = verts[0]
                bn = float(vn[2]) if len(vn) > 2 else 0.0
                _append_bulged_2d_segment(coords, float(vn[0]), float(vn[1]), float(v_first[0]), float(v_first[1]), bn)
            if len(coords) >= 2:
                rings.append(coords)
        else:
            try:
                p_obj = ez_path.from_hatch_boundary_path(hp, ocs=ocs, elevation=elev_z)
                pts_f = [(float(v.x), float(v.y)) for v in p_obj.flattening(0.25)]
                if len(pts_f) >= 2:
                    rings.append(pts_f)
            except Exception:
                continue
    return rings


def _supplement_scene_with_solid_hatches(
    doc_obj: Any,
    layout_name: str,
    scene: dict[str, Any],
) -> dict[str, Any]:
    """Supplement `extract_dxf_vector_scene` output with `SOLID` / unhatched `HATCH` boundary fills."""
    if layout_name not in doc_obj.layouts:
        return scene
    target_layout = doc_obj.layouts.get(layout_name)
    non_plot_cf: set[str] = {"defpoints"}
    for lyr in doc_obj.layers:
        lname = str(lyr.dxf.name).strip()
        if (
            bool(lyr.is_off())
            or bool(lyr.is_frozen())
            or int(lyr.dxf.get("plot", 1) if lyr.dxf.hasattr("plot") else 1) == 0
        ):
            non_plot_cf.add(lname.casefold())

    cand_hatches: list[Any] = []
    for ent in target_layout:
        if ent.dxftype() != "HATCH":
            continue
        raw_h = ent.dxf.__dict__
        if raw_h.get("invisible", 0):
            continue
        lyr_nm = str(raw_h.get("layer", "0") or "0")
        if lyr_nm.casefold() in non_plot_cf:
            continue
        is_solid = bool(int(raw_h.get("solid_fill", 0) or 0)) or (
            str(raw_h.get("pattern_name", "SOLID") or "SOLID").strip().upper() == "SOLID"
        )
        if is_solid:
            cand_hatches.append(ent)

    if not cand_hatches:
        return scene

    existing_handles = {str(p.get("h", "")).upper() for p in scene.get("primitives", ())}
    added_prims: list[dict[str, Any]] = []
    b_xmin, b_ymin, b_xmax, b_ymax = [float(v) for v in scene["bounds_mm"]]
    had_prev_geom = len(scene.get("primitives", ())) > 0

    for h_ent in cand_hatches:
        hnd = str(h_ent.dxf.__dict__.get("handle", "") or "").upper()
        if hnd and hnd in existing_handles:
            continue
        rings = _extract_hatch_boundary_polygons_2d(h_ent)
        valid_rings = [[[round(px, 3), round(py, 3)] for px, py in rg] for rg in rings if len(rg) >= 3]
        if not valid_rings:
            continue
        lyr_nm = str(h_ent.dxf.__dict__.get("layer", "0") or "0")
        raw_col = int(h_ent.dxf.__dict__.get("color", 256) or 256)
        prim_h: dict[str, Any] = {
            "k": "solid",
            "h": hnd,
            "l": lyr_nm,
            "pts": valid_rings[0],
        }
        if len(valid_rings) > 1:
            prim_h["holes"] = valid_rings[1:]
        if 1 <= raw_col <= 255:
            prim_h["aci"] = raw_col
        if "true_color" in h_ent.dxf.__dict__:
            try:
                tc_i = int(h_ent.dxf.true_color) & 0xFFFFFF
                prim_h["rgb"] = [(tc_i >> 16) & 0xFF, (tc_i >> 8) & 0xFF, tc_i & 0xFF]
            except Exception:
                pass
        added_prims.append(prim_h)
        for rg in valid_rings:
            for rx, ry in rg:
                if not had_prev_geom:
                    b_xmin = b_xmax = rx
                    b_ymin = b_ymax = ry
                    had_prev_geom = True
                else:
                    if rx < b_xmin:
                        b_xmin = rx
                    if rx > b_xmax:
                        b_xmax = rx
                    if ry < b_ymin:
                        b_ymin = ry
                    if ry > b_ymax:
                        b_ymax = ry

    if not added_prims:
        return scene
    out_sc = dict(scene)
    out_sc["primitives"] = [*scene.get("primitives", ()), *added_prims]
    out_sc["bounds_mm"] = [round(b_xmin, 3), round(b_ymin, 3), round(b_xmax, 3), round(b_ymax, 3)]
    return out_sc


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
    r_scale = max(0.35, min(1.0, r / 8.0))
    n_seg = max(5, min(48, int(math.ceil(sweep * r_scale / 14.0))))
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
    extra_non_plottable_cf: set[str] | None = None,
    verified_font: tuple[Path, str] | None = None,
) -> bool:
    """Multi-primitive batch Matplotlib vector renderer for `Model` (including `HATCH`, CJK `TEXT`/`MTEXT`, bulged `LWPOLYLINE`, and undeclared layers)."""
    import math
    from ezdxf.render import hatching
    from cad_skill_core.rendering.vector_scene import _clean_mtext, decode_autocad_control_codes

    if str(target_layout.name) != "Model":
        return False

    non_plottable_layers_cf: set[str] = {"defpoints"}
    if extra_non_plottable_cf:
        non_plottable_layers_cf.update(extra_non_plottable_cf)
    def dash_style(name: str) -> str:
        if "CENTER" in name or "DASHDOT" in name or "PHANTOM" in name or "DIVIDE" in name:
            return "dashdot"
        if "DASH" in name or "HIDDEN" in name:
            return "dashed"
        return "dotted" if "DOT" in name else "solid"

    # This independent plot reads the saved DWG's DXF properties, without
    # copying strokes from the primary CTB output. DXF 370 is in 0.01 mm.
    # Use the same 0.25 mm default as the ezdxf frontend for negative
    # non-BYLAYER weights in Model and a hairline floor of 0.05 PDF points.
    default_width = 0.25 * MM_TO_PT

    def stroke_width(value: int) -> float:
        return max(0.05, value * 0.01 * MM_TO_PT) if value >= 0 else default_width

    layer_styles: dict[str, tuple[str, float]] = {}
    for lyr in doc.layers:
        lname = str(lyr.dxf.name).strip()
        lcf = lname.casefold()
        if (
            bool(lyr.is_off())
            or bool(lyr.is_frozen())
            or int(lyr.dxf.get("plot", 1) if lyr.dxf.hasattr("plot") else 1) == 0
            or lcf == "defpoints"
        ):
            non_plottable_layers_cf.add(lcf)
        else:
            lt_nm = str(lyr.dxf.get("linetype", "CONTINUOUS") or "CONTINUOUS").strip().upper()
            layer_styles[lcf] = (dash_style(lt_nm), stroke_width(lyr.dxf.lineweight))

    _SUPPORTED_FAST_TYPES = {
        "LINE",
        "LWPOLYLINE",
        "POLYLINE",
        "CIRCLE",
        "ARC",
        "ELLIPSE",
        "SPLINE",
        "HATCH",
        "POINT",
        "SOLID",
        "TEXT",
        "MTEXT",
    }

    wire_groups: dict[tuple[str, float], list[list[tuple[float, float]]]] = {}
    solid_polys: list[list[tuple[float, float]]] = []
    compound_solid_rings: list[list[list[tuple[float, float]]]] = []
    text_items: list[tuple[float, float, str, float, float, str, str, float, float]] = []
    needs_cjk_ttf = False

    def _add_wire_entity(sub_e: Any, style_key: tuple[str, float]) -> bool:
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
        if lcf in non_plottable_layers_cf:
            continue
        if dt not in _SUPPORTED_FAST_TYPES:
            return False

        style_k = layer_styles.get(lcf, ("solid", default_width))
        ent_lt = str(raw_attrs.get("linetype", "") or "").strip().upper()
        if ent_lt and ent_lt not in {"BYLAYER", "BYBLOCK"}:
            style_k = (dash_style(ent_lt), style_k[1])
        weight = raw_attrs.get("lineweight", -1)
        if weight != -1:
            style_k = (style_k[0], stroke_width(weight))

        if dt in {"LINE", "CIRCLE", "ARC"}:
            if not _add_wire_entity(ent, style_k):
                return False
        elif dt == "POINT":
            loc = raw_attrs.get("location") or dxf_ns.location
            if "extrusion" in raw_attrs:
                loc = ent.ocs().to_wcs(loc)
            px, py = float(loc.x), float(loc.y)
            wire_groups.setdefault(("solid", style_k[1]), []).append([(px - 1e-3, py), (px + 1e-3, py)])
        elif dt == "LWPOLYLINE":
            if "extrusion" in raw_attrs:
                for ve in ent.virtual_entities():
                    if not _add_wire_entity(ve, style_k):
                        return False
            else:
                lw_obj = getattr(ent, "lwpoints", None)
                lw_vals = getattr(lw_obj, "values", None) if lw_obj is not None else None
                pts_b = lw_vals.tolist() if (lw_vals is not None and hasattr(lw_vals, "tolist")) else list(ent.get_points("xyseb"))
                if not pts_b:
                    continue
                is_cl = bool(ent.closed)
                if any(abs(p[4]) > 1e-7 for p in pts_b):
                    coords: list[tuple[float, float]] = [(float(pts_b[0][0]), float(pts_b[0][1]))]
                    n_lw = len(pts_b)
                    for idx_p in range(n_lw - 1):
                        p0 = pts_b[idx_p]
                        p1 = pts_b[idx_p + 1]
                        _append_bulged_2d_segment(coords, float(p0[0]), float(p0[1]), float(p1[0]), float(p1[1]), float(p0[4]))
                    if is_cl and n_lw >= 2:
                        pn = pts_b[-1]
                        pf = pts_b[0]
                        _append_bulged_2d_segment(coords, float(pn[0]), float(pn[1]), float(pf[0]), float(pf[1]), float(pn[4]))
                    if len(coords) >= 2:
                        wire_groups.setdefault(style_k, []).append(coords)
                else:
                    coords = [(float(p[0]), float(p[1])) for p in pts_b]
                    if is_cl and len(coords) >= 2:
                        coords.append(coords[0])
                    if len(coords) >= 2:
                        wire_groups.setdefault(style_k, []).append(coords)
        elif dt == "POLYLINE":
            if getattr(ent, "is_polygon_mesh", False) or getattr(ent, "is_poly_face_mesh", False):
                return False
            for ve in ent.virtual_entities():
                if not _add_wire_entity(ve, style_k):
                    return False
        elif dt == "ELLIPSE":
            try:
                pts_el = [(float(p.x), float(p.y)) for p in ent.vertices(ent.params(36))]
                if len(pts_el) >= 2:
                    wire_groups.setdefault(style_k, []).append(pts_el)
            except Exception:
                return False
        elif dt == "SPLINE":
            try:
                pts_sp = [(float(p.x), float(p.y)) for p in ent.flattening(0.5)]
                if len(pts_sp) >= 2:
                    wire_groups.setdefault(style_k, []).append(pts_sp)
            except Exception:
                return False
        elif dt == "HATCH":
            is_solid_h = bool(int(raw_attrs.get("solid_fill", 0) or 0)) or (
                str(raw_attrs.get("pattern_name", "SOLID") or "SOLID").strip().upper() == "SOLID"
            )
            if is_solid_h:
                rings_h = [rg for rg in _extract_hatch_boundary_polygons_2d(ent) if len(rg) >= 3]
                if len(rings_h) == 1:
                    solid_polys.append(rings_h[0])
                elif len(rings_h) > 1:
                    compound_solid_rings.append(rings_h)
            else:
                emitted_h = 0
                dst_solid_lines = wire_groups.setdefault(("solid", style_k[1]), [])
                try:
                    for ls, le in _plot_hatch_segments(ent, hatching):
                        dst_solid_lines.append([(float(ls.x), float(ls.y)), (float(le.x), float(le.y))])
                        emitted_h += 1
                except Exception:
                    emitted_h = 0
                if emitted_h == 0:
                    for rg_fb in _extract_hatch_boundary_polygons_2d(ent):
                        if len(rg_fb) >= 2:
                            wire_groups.setdefault(style_k, []).append(rg_fb)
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
            txt = decode_autocad_control_codes(raw_t)
            if not txt.strip():
                continue
            h_model = float(raw_attrs.get("height", 3.5) or 3.5)
            width_factor = float(raw_attrs.get("width", 1.0))
            if not isfinite(width_factor) or width_factor <= 0.0:
                return False
            cap_pt = h_model * coord_to_mm * MM_TO_PT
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
            needs_cjk_ttf = needs_cjk_ttf or not txt.isascii()
            text_items.append((ix, iy, txt, cap_pt, rot, ha_s, va_s, width_factor, 1.0))
        elif dt == "MTEXT":
            if "extrusion" in raw_attrs:
                ext_m = dxf_ns.extrusion
                if abs(float(ext_m.x)) > 1e-6 or abs(float(ext_m.y)) > 1e-6 or float(ext_m.z) < 0.0:
                    return False
            raw_mt = str(getattr(ent, "text", "") or "")
            txt = _fast_clean_mtext_plain(raw_mt, _clean_mtext)
            if not txt.strip():
                continue
            ins = raw_attrs.get("insert") or dxf_ns.insert
            ix, iy = float(ins.x), float(ins.y)
            h_model = float(raw_attrs.get("char_height", 3.5) or 3.5)
            spacing = float(raw_attrs.get("line_spacing_factor", 1.0))
            if not isfinite(spacing) or spacing <= 0.0:
                return False
            cap_pt = h_model * coord_to_mm * MM_TO_PT
            if "text_direction" in raw_attrs:
                try:
                    rot = float(ent.get_rotation())
                except Exception:
                    rot = float(raw_attrs.get("rotation", 0.0) or 0.0)
            else:
                rot = float(raw_attrs.get("rotation", 0.0) or 0.0)
            att = int(raw_attrs.get("attachment_point", 1) or 1)
            ha_s = "center" if att in {2, 5, 8} else ("right" if att in {3, 6, 9} else "left")
            va_s = "top" if att in {1, 2, 3} else ("center" if att in {4, 5, 6} else "bottom")
            needs_cjk_ttf = needs_cjk_ttf or not txt.isascii()
            text_items.append((ix, iy, txt, cap_pt, rot, ha_s, va_s, 1.0, spacing))

    if not wire_groups and not solid_polys and not compound_solid_rings and not text_items:
        return False

    # All pages in a multi-page PDF use the same core/TrueType setting.
    if text_items:
        import matplotlib as mpl
        needs_cjk_ttf = needs_cjk_ttf or not mpl.rcParams["pdf.use14corefonts"]
    cjk_fp = None
    if needs_cjk_ttf:
        cjk_fp = _get_matplotlib_cjk_font_prop()
        if cjk_fp is None:
            cjk_fp = _get_matplotlib_cjk_fallback_font_prop()
        if cjk_fp is None:
            return False

    active_ft = (_CACHED_MPL_CJK_FT2FONT or _CACHED_MPL_CJK_FALLBACK_FT2FONT) if needs_cjk_ttf else None
    if text_items:
        try:
            if needs_cjk_ttf:
                if verified_font is not None:
                    # Matplotlib caches faces by path. Open the current face once
                    # per fresh render so a replaced font updates coverage, width,
                    # cap height and glyph indices together. Replots use the PDF
                    # cache keyed by the font digest before reaching this point.
                    from matplotlib.ft2font import FT2Font

                    if not cjk_fp.get_file() or Path(cjk_fp.get_file()) != verified_font[0]:
                        return False
                    active_ft = FT2Font(str(verified_font[0]), mpl.rcParams["text.hinting_factor"])
                # Check the whole page before adding artists. A missing glyph or
                # a failed font lookup must use the checked outline renderer.
                chars = set()
                for item in text_items:
                    chars.update(item[2])
                if active_ft is None or any(not active_ft.get_char_index(ord(c)) for c in chars
                                            if c.isprintable() and not c.isspace()):
                    return False
            cap_scale = _mpl_cap_scale(active_ft)
        except (ImportError, AttributeError, OSError, RuntimeError, ValueError):
            return False

    from matplotlib.artist import Artist
    from matplotlib.collections import LineCollection, PolyCollection
    from matplotlib.patches import PathPatch
    from matplotlib.path import Path as MplPath
    import numpy as np

    class _FastBatchWireArtist(Artist):
        def __init__(self, style_groups: dict[tuple[str, float], list[list[tuple[float, float]]]]) -> None:
            super().__init__()
            self._groups = style_groups

        def draw(self, renderer: Any) -> None:
            if not self.get_visible() or not self._groups:
                return
            if hasattr(renderer, "file"):
                try:
                    from matplotlib.backends.backend_pdf import Verbatim as _PdfVerbatim

                    pdf_file = renderer.file
                    dash_pdf = {
                        "solid": "[] 0 d",
                        "dashed": "[3.5 2.0] 0 d",
                        "dashdot": "[4.5 1.8 1.0 1.8] 0 d",
                        "dotted": "[1.0 1.8] 0 d",
                    }
                    chunks: list[str] = ["q 0 0 0 RG 1 j"]
                    for (st_k, width_pt), p_list in self._groups.items():
                        if not p_list:
                            continue
                        verts_l: list[tuple[float, float]] = []
                        lengths_l: list[int] = []
                        for sp in p_list:
                            if len(sp) >= 2:
                                verts_l.extend(sp)
                                lengths_l.append(len(sp))
                        if not verts_l:
                            continue
                        from itertools import chain

                        # All vertices above are explicit (x, y) pairs. Keep every coordinate.
                        xy = np.fromiter(chain.from_iterable(verts_l), dtype=np.float64).reshape((len(verts_l), 2))
                        display = self.axes.transData.transform(xy)
                        # A heavy round cap can span a complete dash gap.
                        chunks.append(f"{width_pt:.6f} w {1 if st_k == 'solid' else 0} J")
                        chunks.append(dash_pdf.get(st_k, "[] 0 d"))
                        if len(verts_l) >= 1024:
                            commands = _matplotlib_wire_commands(display, lengths_l)
                            if commands is not None:
                                chunks.extend(commands)
                                continue
                        disp_list = display.tolist()
                        pos_v = 0
                        sub_cmds: list[str] = []
                        for ln_p in lengths_l:
                            if ln_p == 2:
                                p0 = disp_list[pos_v]
                                p1 = disp_list[pos_v + 1]
                                sub_cmds.append(f"{p0[0]:.2f} {p0[1]:.2f} m {p1[0]:.2f} {p1[1]:.2f} l")
                            else:
                                seg_pts = disp_list[pos_v : pos_v + ln_p]
                                p0 = seg_pts[0]
                                tail_s = " ".join(f"{pt[0]:.2f} {pt[1]:.2f} l" for pt in seg_pts[1:])
                                sub_cmds.append(f"{p0[0]:.2f} {p0[1]:.2f} m {tail_s}")
                            pos_v += ln_p
                            if len(sub_cmds) >= 2048:
                                chunks.append("\n".join(sub_cmds))
                                chunks.append("S")
                                sub_cmds.clear()
                        if sub_cmds:
                            chunks.append("\n".join(sub_cmds))
                            chunks.append("S")
                    chunks.append("Q")
                    pdf_file.output(_PdfVerbatim("\n".join(chunks).encode("ascii")))
                    return
                except Exception:
                    pass

            _moveto = int(MplPath.MOVETO)
            _lineto = int(MplPath.LINETO)
            for (st_k, width_pt), p_list in self._groups.items():
                flat_v: list[tuple[float, float]] = []
                flat_c: list[int] = []
                for sp in p_list:
                    if len(sp) >= 2:
                        flat_v.extend(sp)
                        flat_c.append(_moveto)
                        flat_c.extend([_lineto] * (len(sp) - 1))
                if flat_v:
                    p_patch = PathPatch(
                        MplPath(np.asarray(flat_v, dtype=np.float64), np.asarray(flat_c, dtype=np.uint8)),
                        facecolor="none",
                        edgecolor="#000000",
                        linewidth=width_pt,
                        linestyle=st_k,
                    )
                    p_patch.axes = self.axes
                    p_patch.set_transform(self.axes.transData)
                    p_patch.draw(renderer)

    if any(wire_groups.values()):
        ax.add_artist(_FastBatchWireArtist(wire_groups))
    if solid_polys:
        pc = PolyCollection(solid_polys, facecolors="#000000", edgecolors="none")
        ax.add_collection(pc)
    for rings_comp in compound_solid_rings:
        verts_m: list[tuple[float, float]] = []
        codes_m: list[int] = []
        for rg_c in rings_comp:
            verts_m.append(rg_c[0])
            codes_m.append(MplPath.MOVETO)
            for pt_c in rg_c[1:]:
                verts_m.append(pt_c)
                codes_m.append(MplPath.LINETO)
            verts_m.append(rg_c[0])
            codes_m.append(MplPath.CLOSEPOLY)
        mp_comp = MplPath(verts_m, codes_m)
        try:
            mp_comp.fill_rule = "evenodd"  # type: ignore[attr-defined]
        except Exception:
            pass
        ax.add_patch(PathPatch(mp_comp, facecolor="#000000", edgecolor="none"))

    if text_items:
        # Pre-expand multi-line strings and alignment offsets in points once before Artist.draw
        line_records: list[tuple[float, float, str, float, float, float, float, float]] = []
        use_cjk = cjk_fp is not None
        for ix, iy, txt, cap_pt, rot, ha_s, va_s, width_factor, spacing in text_items:
            fsize_pt = max(2.5, cap_pt * cap_scale)
            lines = txt.splitlines() or [txt]
            n_lines = len(lines)
            leading = cap_pt * (5.0 / 3.0) * spacing
            for idx_ln, line_txt in enumerate(lines):
                if not line_txt:
                    continue
                if va_s == "top":
                    dy_pt = -cap_pt - idx_ln * leading
                elif va_s == "center":
                    dy_pt = (0.5 * (n_lines - 1) - idx_ln) * leading - 0.5 * cap_pt
                else:
                    dy_pt = (n_lines - 1 - idx_ln) * leading
                if ha_s == "left":
                    dx_pt = 0.0
                else:
                    w_pt = _measure_cached_ttf_width_pt(
                        line_txt, fsize_pt, use_cjk=use_cjk, face=active_ft, verified_font=verified_font,
                    ) * width_factor
                    dx_pt = -0.5 * w_pt if ha_s == "center" else -w_pt
                line_records.append((ix, iy, line_txt, fsize_pt, rot, dx_pt, dy_pt, width_factor))

        if line_records:
            class _FastBatchTextArtist(Artist):
                def __init__(
                    self,
                    recs: list[tuple[float, float, str, float, float, float, float, float]],
                    base_cjk_prop: Any,
                ) -> None:
                    super().__init__()
                    self._recs = recs
                    self._base_cjk_prop = base_cjk_prop

                def draw(self, renderer: Any) -> None:
                    if not self.get_visible() or not self._recs:
                        return
                    import matplotlib as _mpl

                    gc = renderer.new_gc()
                    gc.set_foreground("#000000")
                    xy_arr = np.array([(r[0], r[1]) for r in self._recs], dtype=np.float64)
                    disp_xy = self.axes.transData.transform(xy_arr)
                    px_per_pt = float(renderer.points_to_pixels(1.0))

                    # Ultra-fast atomic buffered `BT ... ET` PDF stream emitter for TTF/OTF/TTC batch text
                    if (
                        self._base_cjk_prop is not None
                        and not _mpl.rcParams.get("pdf.use14corefonts", False)
                        and hasattr(renderer, "file")
                        and (hasattr(renderer, "_encode_glyphs") or hasattr(renderer, "encode_string"))
                        and hasattr(renderer, "_get_font_ttf")
                    ):
                        try:
                            from matplotlib.backends.backend_pdf import (
                                Verbatim as _PdfVerbatimTxt,
                                pdfRepr as _pdf_repr_fn,
                            )
                            renderer.check_gc(gc, gc._rgb)
                            ft_font = active_ft if verified_font is not None else renderer._get_font_ttf(self._base_cjk_prop)
                            pdf_file = renderer.file
                            tracker = pdf_file._character_tracker
                            fonttype_i = int(_mpl.rcParams.get("pdf.fonttype", 3) or 3)
                            # Matplotlib 3.10 tracks Unicode code points per file. Newer backends
                            # allocate per-subset glyph codes. Buffer both paths until ET is ready.
                            unicode_codes = not hasattr(renderer, "_encode_glyphs")
                            if unicode_codes:
                                if fonttype_i != 42:
                                    raise ValueError("Multibyte PDF text requires a Unicode font")
                                distinct = set("".join(rec[2] for rec in self._recs))
                                if any(ord(c) > 0xFFFF or not ft_font.get_char_index(ord(c)) for c in distinct):
                                    raise ValueError("Use standard renderer for font fallback")
                                chars = "".join(sorted(distinct))
                                if len(self._recs) >= 100:
                                    from cad_skill_core.rendering.pdf_font_cache import subset_for_batch

                                    ft_font = subset_for_batch(ft_font, chars, verified_font=verified_font)
                                tracker.track(ft_font, chars)
                                font_token = _pdf_repr_fn(pdf_file.fontName(ft_font.fname))
                            else:
                                from matplotlib.font_manager import FontPath as _FontPath

                                fpath = _FontPath(ft_font.fname, ft_font.face_index)
                            char_cache: dict[str, tuple[int, int, float]] = {}
                            font_repr_cache: dict[int, bytes] = {}
                            bt_lines: list[bytes] = [b"BT"]
                            cur_ft_sz: tuple[int, float] | None = None
                            for idx_r, (_ix, _iy, l_txt, f_sz, rot_d, dx_p, dy_p, stretch) in enumerate(self._recs):
                                bx = float(disp_xy[idx_r, 0])
                                by = float(disp_xy[idx_r, 1])
                                has_rot = abs(rot_d) > 1e-6
                                if has_rot:
                                    rad_r = math.radians(rot_d)
                                    ca_r, sa_r = math.cos(rad_r), math.sin(rad_r)
                                else:
                                    ca_r, sa_r = 1.0, 0.0
                                if abs(dx_p) > 1e-6 or abs(dy_p) > 1e-6:
                                    sx = dx_p * px_per_pt
                                    sy = dy_p * px_per_pt
                                    if has_rot:
                                        bx += sx * ca_r - sy * sa_r
                                        by += sx * sa_r + sy * ca_r
                                    else:
                                        bx += sx
                                        by += sy
                                sz_r = round(float(f_sz), 3)
                                if has_rot or stretch != 1.0:
                                    bt_lines.append(
                                        f"{ca_r * stretch:.6f} {sa_r * stretch:.6f} {-sa_r:.6f} {ca_r:.6f} {bx:.2f} {by:.2f} Tm".encode("ascii")
                                    )
                                else:
                                    bt_lines.append(f"1 0 0 1 {bx:.2f} {by:.2f} Tm".encode("ascii"))
                                if unicode_codes:
                                    if cur_ft_sz != (0, sz_r):
                                        bt_lines.append(font_token + f" {sz_r:g} Tf".encode("ascii"))
                                        cur_ft_sz = (0, sz_r)
                                    bt_lines.append(_pdf_repr_fn(renderer.encode_string(l_txt, fonttype_i)) + b" Tj")
                                    continue
                                cur_sub: int | None = None
                                buf_codes: list[int] = []
                                for ch in l_txt:
                                    c_info = char_cache.get(ch)
                                    if c_info is None:
                                        cp_i = ord(ch)
                                        gi = ft_font.get_char_index(cp_i)
                                        sub_i, ccode_i = tracker.track_glyph(ft_font, cp_i, gi)
                                        c_info = (sub_i, ccode_i, 0.0)
                                        char_cache[ch] = c_info
                                    sub_i, ccode_i, _ = c_info
                                    if cur_sub is not None and sub_i != cur_sub and buf_codes:
                                        ft_b = font_repr_cache.get(cur_sub)
                                        if ft_b is None:
                                            raw_fn = _pdf_repr_fn(pdf_file.fontName(fpath, cur_sub))
                                            ft_b = raw_fn if isinstance(raw_fn, bytes) else str(raw_fn).encode("latin-1")
                                            font_repr_cache[cur_sub] = ft_b
                                        if cur_ft_sz != (cur_sub, sz_r):
                                            bt_lines.append(ft_b + f" {sz_r:g} Tf".encode("ascii"))
                                            cur_ft_sz = (cur_sub, sz_r)
                                        g_rep = _pdf_repr_fn(renderer._encode_glyphs(buf_codes, fonttype_i))
                                        g_b = g_rep if isinstance(g_rep, bytes) else str(g_rep).encode("latin-1")
                                        bt_lines.append(g_b + b" Tj")
                                        buf_codes = []
                                    cur_sub = sub_i
                                    buf_codes.append(ccode_i)
                                if cur_sub is not None and buf_codes:
                                    ft_b = font_repr_cache.get(cur_sub)
                                    if ft_b is None:
                                        raw_fn = _pdf_repr_fn(pdf_file.fontName(fpath, cur_sub))
                                        ft_b = raw_fn if isinstance(raw_fn, bytes) else str(raw_fn).encode("latin-1")
                                        font_repr_cache[cur_sub] = ft_b
                                    if cur_ft_sz != (cur_sub, sz_r):
                                        bt_lines.append(ft_b + f" {sz_r:g} Tf".encode("ascii"))
                                        cur_ft_sz = (cur_sub, sz_r)
                                    g_rep = _pdf_repr_fn(renderer._encode_glyphs(buf_codes, fonttype_i))
                                    g_b = g_rep if isinstance(g_rep, bytes) else str(g_rep).encode("latin-1")
                                    bt_lines.append(g_b + b" Tj")
                            bt_lines.append(b"ET")
                            pdf_file.output(_PdfVerbatimTxt(b"\n".join(bt_lines)))
                            gc.restore()
                            return
                        except Exception:
                            pass

                    for idx_r, (_ix, _iy, l_txt, f_sz, rot_d, dx_p, dy_p, stretch) in enumerate(self._recs):
                        bx = float(disp_xy[idx_r, 0])
                        by = float(disp_xy[idx_r, 1])
                        if abs(dx_p) > 1e-6 or abs(dy_p) > 1e-6:
                            sx = dx_p * px_per_pt
                            sy = dy_p * px_per_pt
                            if abs(rot_d) > 1e-6:
                                rad_r = math.radians(rot_d)
                                ca_r, sa_r = math.cos(rad_r), math.sin(rad_r)
                                bx += sx * ca_r - sy * sa_r
                                by += sx * sa_r + sy * ca_r
                            else:
                                bx += sx
                                by += sy
                        prop_sz = _get_cached_mpl_font_prop_sized(f_sz, use_cjk=self._base_cjk_prop is not None)
                        if stretch == 1.0:
                            renderer.draw_text(gc, bx, by, l_txt, prop_sz, rot_d, ismath=False)
                            continue
                        # Core fonts and standard glyph fallback also need local x scaling.
                        from matplotlib.backends.backend_pdf import Op

                        rad = math.radians(rot_d)
                        ca, sa = math.cos(rad), math.sin(rad)
                        renderer.check_gc(gc, gc._rgb)
                        output = renderer.file.output
                        output(Op.gsave, ca * stretch, sa * stretch, -sa, ca, bx, by, Op.concat_matrix)
                        try:
                            renderer.draw_text(gc, 0.0, 0.0, l_txt, prop_sz, 0.0, ismath=False)
                        finally:
                            output(Op.grestore)
                    gc.restore()

            ax.add_artist(_FastBatchTextArtist(line_records, cjk_fp))
    return True


def _matplotlib_wire_commands(points: Any, lengths: list[int]) -> list[str] | None:
    """Use Matplotlib's own unsimplified path encoder with our original precision."""
    import numpy as np
    from matplotlib.path import Path as MplPath

    if not np.isfinite(points).all():
        return None
    try:
        from matplotlib import _path

        offsets = np.zeros(len(lengths) + 1, dtype=np.intp)
        np.cumsum(lengths, out=offsets[1:])
        codes = np.full(len(points), MplPath.LINETO, dtype=np.uint8)
        codes[offsets[:-1]] = MplPath.MOVETO
        commands = []
        for start in range(0, len(lengths), 2048):
            end = min(start + 2048, len(lengths))
            i, j = offsets[start], offsets[end]
            path = MplPath(points[i:j], codes[i:j])
            raw = _path.convert_to_string(
                path, None, None, False, None, 2, [b"m", b"l", b"", b"c", b"h"], True,
            )
            # Never accept a backend that silently coalesced or dropped paths.
            if raw.count(b" m") != end - start or raw.count(b" l") != j - i - (end - start):
                return None
            commands.extend((raw.decode("ascii"), "S"))
        return commands
    except (ImportError, AttributeError, TypeError, ValueError, RuntimeError, OverflowError):
        return None


class _ReplotKey(NamedTuple):
    role: str
    digest: str
    pages: str
    margin: float
    nonplot: frozenset[str]
    font: tuple[Path, str] | None
    font_properties: str
    mpl_version: str
    rc: str
    fast_deflate: bool = False


def _cached_replot_key(
    doc: Any, layouts: list[str], pages: Sequence[dict[str, Any]], margin: float,
    nonplot: set[str], has_non_ascii: bool, mpl: Any,
) -> _ReplotKey | None:
    # When DWG conversion is unavailable, the independent renderer uses
    # the verified source. Keep its cache separate from both the primary
    # plot and any byte-identical conversion readback.
    role: Literal["source", "readback"] = "readback"
    digest = _delivery_reuse.plot_digest(doc, role)
    if digest is None:
        role = "source"
        digest = _delivery_reuse.plot_digest(doc, role)
    if digest is None or layouts != ["Model"]:
        return None
    if has_non_ascii:
        prop = _get_matplotlib_cjk_font_prop() or _get_matplotlib_cjk_fallback_font_prop()
        path = prop.get_file() if prop is not None else None
        if not path:
            return None
        try:
            font = (Path(path), font_file_digest(Path(path)))
        except OSError:
            return None
    else:
        font = None
    return _ReplotKey(
        role, digest, json.dumps(pages, sort_keys=True), margin, frozenset(nonplot),
        font, str(prop) if font else "", mpl.__version__, repr(sorted(mpl.rcParams.copy().items())),
    )


def _write_replot(
    dst: Path, mpl_pdf_bytes: bytes, target_layouts: list[str],
    outline_fonts: list[dict[str, str]], *, reused: bool,
) -> dict[str, Any]:
    dst.write_bytes(mpl_pdf_bytes)
    import hashlib as _hashlib_mpl

    return {
        "pdf_path": str(dst),
        "sha256": _hashlib_mpl.sha256(mpl_pdf_bytes).hexdigest(),
        "size": len(mpl_pdf_bytes),
        "page_count": len(target_layouts),
        "render_reused": reused,
        "backend": "ezdxf_matplotlib_pdf",
        "outline_font_replacements": outline_fonts,
    }


def _draw_viewport_edges(doc: Any, layout: Any, ax: Any, non_plot: set[str]) -> None:
    """The ezdxf frontend projects each model view but omits its paper-space edge."""
    if not layout.is_any_paperspace:
        return
    from cad_skill_core.revision.dwg_ecosystem import extract_paperspace_viewports

    for view in extract_paperspace_viewports(doc, layout.name):
        name = view["layer"]
        if name.casefold() in non_plot or name.casefold() == "defpoints":
            continue
        layer = doc.layers.get(name) if name in doc.layers else None
        if layer is not None and (layer.is_off() or layer.is_frozen() or not layer.dxf.plot):
            continue
        viewport = doc.entitydb.get(view["handle"])
        if viewport is None or viewport.dxf.get("invisible", 0):
            continue
        if viewport.dxf.get("clipping_boundary_handle", "0") not in ("", "0", None):
            # A separate clipping entity owns its outline. Never add a second rectangle.
            continue
        weight = int(viewport.dxf.get("lineweight", -1))
        if weight == -1 and layer is not None:
            weight = int(layer.dxf.get("lineweight", -3))
        width_mm = weight / 100 if weight >= 0 else 0.25
        x0, y0, x1, y1 = view["paper_clip_box"]
        ax.plot([x0, x1, x1, x0, x0], [y0, y0, y1, y1, y0],
                color="black", linewidth=max(0.05, width_mm * MM_TO_PT), solid_joinstyle="miter")


def _export_dxf_matplotlib_pdf(
    dxf_path: Path,
    pdf_path: Path,
    *,
    pages_meta: Sequence[dict[str, Any]] = (),
    layout_names: Sequence[str] | None = None,
    margin_mm: float = 6.0,
    doc: Any | None = None,
    extra_non_plottable_layers: Sequence[str] = (),
    primary_pdf_size: int | None = None,
) -> dict[str, Any] | None:
    """Render `dxf_path` through an independent `ezdxf.addons.drawing` + Matplotlib PDF backend.

    Returns ``None`` when Matplotlib or ``ezdxf.addons.drawing`` is not installed so callers can
    mark ``pending_confirmation`` rather than self-comparing ReportLab output.
    """
    try:
        import matplotlib
        from matplotlib.backends.backend_pdf import FigureCanvasPdf, PdfPages
        from matplotlib.figure import Figure
        from cad_skill_core.rendering.preview import _FONT_RENDER_LOCK
    except ImportError:
        return None

    dst = Path(pdf_path).expanduser().resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    target_layouts = list(layout_names) if layout_names else [str(pm["layout_name"]) for pm in pages_meta]
    meta_by_layout = {str(pm.get("layout_name")): pm for pm in pages_meta if isinstance(pm, dict)}
    outline_fonts: list[dict[str, str]] = []

    with _FONT_RENDER_LOCK:
        doc_obj = _plot_document(dxf_path, doc)
        extra_np_cf = {str(n).strip().casefold() for n in extra_non_plottable_layers if str(n).strip()}
        turned_off_layers: list[Any] = []
        try:
            for lyr in doc_obj.layers:
                lname = str(lyr.dxf.name).strip()
                raw_plot = int(lyr.dxf.get("plot", 1) if lyr.dxf.hasattr("plot") else 1)
                if (raw_plot == 0 or lname.upper() == "DEFPOINTS" or lname.casefold() in extra_np_cf) and not lyr.is_off():
                    turned_off_layers.append(lyr)
                    lyr.off()
            print_cfg: Any = None
            has_non_ascii_text = False
            for ln_chk in target_layouts:
                if ln_chk not in doc_obj.layouts:
                    continue
                lay_chk_obj = doc_obj.layouts.get(ln_chk)
                ent_seq = getattr(getattr(lay_chk_obj, "entity_space", None), "entities", None)
                iter_chk = reversed(ent_seq) if isinstance(ent_seq, list) else lay_chk_obj
                for ent_chk in iter_chk:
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
            key = _cached_replot_key(
                doc_obj, target_layouts, pages_meta, margin_mm, extra_np_cf, has_non_ascii_text, matplotlib,
            )
            cached = _delivery_reuse.previous_plot("matplotlib", key)
            if cached is not None:
                return _write_replot(dst, cached[0], target_layouts, cached[1], reused=True)
            # A normal replot is always usable, including a previous size fallback.
            # A low-compression copy may be larger; recheck the actual pair on
            # every hit so a different primary can never lower raster resolution.
            fast_deflate = False
            if (key is not None and primary_pdf_size is not None and primary_pdf_size > 0
                    and matplotlib.rcParams["pdf.compression"] == matplotlib.rcParamsDefault["pdf.compression"] == 6):
                fast_key = key._replace(fast_deflate=True)
                cached = _delivery_reuse.previous_plot("matplotlib", fast_key)
                if cached is None:
                    key, fast_deflate = fast_key, True
                elif primary_pdf_size > 400_000 or len(cached[0]) <= 400_000:
                    return _write_replot(dst, cached[0], target_layouts, cached[1], reused=True)
            import io as _io_mpl
            import logging as _logging

            _fm_logger = _logging.getLogger("matplotlib.font_manager")
            _prev_fm_lvl = _fm_logger.level
            _fm_logger.setLevel(_logging.ERROR)
            mpl_pdf_rc = (
                {"pdf.fonttype": 42, "pdf.use14corefonts": False}
                if has_non_ascii_text
                else {"pdf.use14corefonts": True}
            )
            if fast_deflate:
                mpl_pdf_rc["pdf.compression"] = 1
            mpl_buf = _io_mpl.BytesIO()
            try:
                with matplotlib.rc_context(mpl_pdf_rc):
                    with PdfPages(mpl_buf) as pdf:
                        for ln in target_layouts:
                            if ln not in doc_obj.layouts:
                                raise ValueError(f"Layout {ln!r} missing from DXF {dxf_path.name}")
                            target_layout = doc_obj.layouts.get(ln)
                            pm_hit = meta_by_layout.get(ln)
                            source_setup = (pm_hit or {}).get("paper_setup") or {}
                            ps_setup = resolve_layout_paper_setup_mm(
                                doc_obj, ln, source_model_sheet=source_setup.get("model_sheet_mm_v1")
                            )
                            if ps_setup is not None and "model_sheet_mm_v1" in ps_setup:
                                # Recheck the readback geometry even if conversion lost the marker.
                                ind_sc = extract_dxf_vector_scene(
                                    dxf_path, layout_name=ln, plot_only=True, doc=doc_obj, include_entity_meta=False
                                )
                                ind_sc = _supplement_scene_with_solid_hatches(doc_obj, ln, ind_sc)
                                _plot_bounds({**ind_sc, "paper_setup": ps_setup}, doc_obj, _ensure_cjk_pdf_font())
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
                                    ind_sc = _supplement_scene_with_solid_hatches(doc_obj, ln, ind_sc)
                                    xmin, ymin, xmax, ymax = _plot_bounds(ind_sc, doc_obj, _ensure_cjk_pdf_font())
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

                            fig = Figure(figsize=(page_w_pt / 72.0, page_h_pt / 72.0), dpi=72, frameon=False)
                            FigureCanvasPdf(fig)
                            ax = fig.add_axes((0, 0, 1, 1))
                            ax.set_axis_off()
                            if not _try_fast_matplotlib_line_collection(
                                doc_obj,
                                target_layout,
                                ax,
                                coord_to_mm=eff_coord_to_mm,
                                extra_non_plottable_cf=extra_np_cf,
                                verified_font=key.font if key is not None else None,
                            ):
                                # The general glyph path can depend on external fonts.
                                key = None
                                from ezdxf.addons.drawing.config import ColorPolicy, Configuration
                                from cad_skill_core.rendering.glyph_paths import (
                                    GlyphAwareMatplotlibBackend, draw_checked_outline_layout,
                                )

                                if print_cfg is None:
                                    # RenderContext resolves weights in mm. Matplotlib expects
                                    # points and otherwise raises thin strokes to one display pixel.
                                    print_cfg = Configuration(
                                        color_policy=ColorPolicy.BLACK,
                                        lineweight_scaling=MM_TO_PT,
                                        min_lineweight=0.05,
                                    )
                                outline_fonts.extend(draw_checked_outline_layout(
                                    doc_obj, target_layout,
                                    GlyphAwareMatplotlibBackend(ax, adjust_figure=False),
                                    print_cfg,
                                ))
                                _draw_viewport_edges(doc_obj, target_layout, ax, extra_np_cf)
                            ax.set_xlim(*xlim)
                            ax.set_ylim(*ylim)
                            ax.set_aspect("equal")
                            pdf.savefig(fig, facecolor="white")
            finally:
                _fm_logger.setLevel(_prev_fm_lvl)
        finally:
            for lyr in turned_off_layers:
                lyr.on()

    mpl_pdf_bytes = mpl_buf.getvalue()
    if fast_deflate and primary_pdf_size is not None and primary_pdf_size <= 400_000 < len(mpl_pdf_bytes):
        # Do not publish or cache a copy that could lower the independent
        # comparison resolution. No primary size on retry disables fast deflate.
        return _export_dxf_matplotlib_pdf(
            dxf_path, dst, pages_meta=pages_meta, layout_names=target_layouts, margin_mm=margin_mm,
            doc=doc_obj, extra_non_plottable_layers=extra_non_plottable_layers,
        )
    _delivery_reuse.remember_plot("matplotlib", key, mpl_pdf_bytes, outline_fonts)
    return _write_replot(dst, mpl_pdf_bytes, target_layouts, outline_fonts, reused=False)


_LIBREDWG_ROUNDTRIP_CACHE: dict[tuple[str, ...], dict[str, Any]] = {}
_LIBREDWG_CACHE_LOCK = threading.Lock()


def _interior_mtext(
    entity: Any, bounds: tuple[float, float, float, float], faces: dict[Any, Any],
) -> bool:
    """Prove an unrotated top-left MTEXT rectangle is inside existing bounds.

    Match ezdxf 1.4.4 MTextPrimitive's font, wrapping and line metrics. This
    only removes redundant *interior* paths. Keep all edges, unknown layouts
    and other implementations on the normal ezdxf extents path.
    """
    if ezdxf.__version__ != "1.4.4":
        return False
    from ezdxf.disassemble import fonts, get_font_name, text_wrap

    raw = entity.dxf.__dict__
    if (entity.columns is not None or raw.get("attachment_point", 1) != 1
            or raw.get("width", 0) or raw.get("defined_height", 0) or raw.get("rotation", 0)
            or raw.get("flow_direction", 1) != 1 or raw.get("line_spacing_style", 1) != 1
            or raw.get("line_spacing_factor", 1) != 1
            or "rect_width" in raw or "rect_height" in raw
            or tuple(raw.get("extrusion", (0, 0, 1))) != (0, 0, 1)
            or tuple(raw.get("text_direction", (1, 0, 0))) != (1, 0, 0)):
        return False
    xmin, ymin, xmax, ymax = bounds
    x, y, z = entity.dxf.insert
    if z != 0 or not (xmin < x < xmax and ymin < y < ymax):
        return False
    name = get_font_name(entity)
    cap = entity.dxf.char_height
    key = (name, cap)
    if key not in faces:
        if len(faces) >= 64:
            return False
        faces[key] = fonts.make_font(name, cap, 1.0)
    face = faces[key]
    lines = text_wrap(entity.plain_text(split=False), 0, face.text_width)
    if not lines:
        return False
    width = face.text_width(max(lines, key=len) or " ")
    line = face.measurements.total_height
    step = face.measurements.cap_height * entity.dxf.line_spacing_factor * 1.67
    height = line * len(lines) + (step - line) * (len(lines) - 1)
    return 0 < width and 0 < height and x + width < xmax and y - height > ymin


def _check_delivery_file(path: Path, expected_sha: str) -> None:
    if not path.is_file() or sha256_file(path) != expected_sha:
        raise ValueError(f"File changed during delivery verification: {path.name}")


def _probe_readback_entity(doc: Any) -> dict[str, Any] | None:
    """Exercise a copy of an existing unlocked object in the private readback."""
    from ezdxf.math import Vec3

    def anchor(entity: Any) -> Vec3:
        kind = entity.dxftype()
        if kind == "LWPOLYLINE":
            return next(entity.vertices_in_wcs())
        if kind in {"CIRCLE", "ARC"}:
            return entity.ocs().to_wcs(entity.dxf.center)
        if kind == "TEXT":
            return entity.ocs().to_wcs(entity.dxf.insert)
        if kind == "MTEXT":
            return entity.dxf.insert
        return entity.dxf.start

    locked = {layer.dxf.name.casefold() for layer in doc.layers if layer.is_locked() or layer.is_frozen()}
    for layout in doc.layouts:
        for entity in layout:
            kind = entity.dxftype()
            if kind not in {"LINE", "CIRCLE", "ARC", "LWPOLYLINE", "TEXT", "MTEXT"}:
                continue
            if entity.dxf.layer.casefold() in locked or (kind == "LWPOLYLINE" and not len(entity)):
                continue
            before = anchor(entity)
            offset = Vec3(2.0, 2.0, 0.0)
            duplicate = entity.copy()
            layout.add_entity(duplicate)
            clone_handle = duplicate.dxf.handle
            try:
                duplicate.translate(*offset)
                delta = anchor(duplicate) - before
            finally:
                layout.delete_entity(duplicate)
                doc.entitydb.purge()
            return {
                "mode": "readback_entity_copy", "layout": layout.name,
                "handle": entity.dxf.handle, "entity_type": kind, "layer": entity.dxf.layer,
                "translated": delta.isclose(offset, abs_tol=1e-7),
                "removed": not duplicate.is_alive and clone_handle not in doc.entitydb,
                "original_unchanged": entity.is_alive and anchor(entity) == before,
            }
    return None


def _dimension_readback_error(source: Any, reopened: Any) -> str | None:
    """Check every native dimension, including dimensions stored in blocks."""
    from .libredwg import _compare_dimensions, _document_dimensions

    try:
        _compare_dimensions(_document_dimensions(source), _document_dimensions(reopened), rel_tol=0)
    except ValueError as exc:
        return str(exc)
    return None


def _retry_offline_delivery(
    src: Path, src_sha: str, src_doc: Any, work: Path, out: Path, stem: str, *, tried_primary: bool,
    failed_writer: bool, convert: Any, check_gear_export: Any, attempts: list[dict[str, Any]],
) -> dict[str, Any]:
    """Keep a retry private until its exact successful readback passes the delivery checks."""
    from ..autocad.models import _reject_reparse_components
    from ..dimension_labels import dimension_summary
    from ..dxf_safety import readonly_dxf_parse_scope
    from ..writer_copy import check_writer_fields
    from ._libredwg_dimdec import evidence_digest, valid_saved_evidence
    from .bylayer import ByLayerSelection
    from .delivery_evidence import OFFLINE_ENGINE_DRIVERS, _verify_dwg_structural_integrity
    from .native_ops import _publish_output_safe
    from .roundtrip import verify_dxf_structural_equivalence

    def checked_artifact(path: str, directory: Path, suffix: str, digest: str) -> Path:
        candidate = Path(path)
        _reject_reparse_components(candidate, "offline_result")
        if candidate.parent != directory or candidate.suffix.lower() != suffix:
            raise ValueError("备用转换文件不在独立验证目录")
        _check_delivery_file(candidate, digest)
        return candidate

    retry = Path(tempfile.mkdtemp(prefix="fb-", dir=work))
    candidates, readbacks = retry / "dwg", retry / "readback"
    _check_delivery_file(src, src_sha)
    with readonly_dxf_parse_scope():
        result = convert(
            src, candidates, output_stem=stem, work_dir=retry, libredwg_only=True,
            _skip_primary_pair=tried_primary, _skip_primary_writer=failed_writer, _verified_readback_dir=readbacks,
        )
    attempts.extend(result.get("engine_attempts", []))
    if result.get("status") != "succeeded":
        return result
    if (result.get("roundtrip_verified") is not True
            or OFFLINE_ENGINE_DRIVERS[result["engine_id"]] != result["driver_id"]
            or OFFLINE_ENGINE_DRIVERS[result["readback_engine_id"]] != result["readback_driver_id"]):
        raise ValueError("备用转换未完成受支持的离线双向验证")

    dwg_sha, rb_sha = result["_verified_dwg_sha256"], result["_verified_readback_sha256"]
    dwg = checked_artifact(result["dwg_path"], candidates, ".dwg", dwg_sha)
    rb = checked_artifact(result["_verified_readback_path"], readbacks, ".dxf", rb_sha)
    _verify_dwg_structural_integrity(dwg)
    readback_doc = _private_drawing(rb)
    ByLayerSelection.from_drawing(src_doc).verify_readback(readback_doc)
    check_writer_fields(rb)
    check_gear_export(readback_doc)
    dimensions = dimension_summary(readback_doc)
    if dimensions != dimension_summary(src_doc):
        raise ValueError("DWG 回读后原生标注类型、数量或读数方式发生变化")
    error = _dimension_readback_error(src_doc, readback_doc)
    if error:
        raise ValueError(error)
    with readonly_dxf_parse_scope():
        report = verify_dxf_structural_equivalence(
            src, rb, compare_edit_geometry=True, before_doc=src_doc, after_doc=readback_doc,
        )
    if report.status != "passed" or any(i.code == "DXF_AUDIT_ERRORS" for i in report.issues):
        raise ValueError("DWG 回读未通过图纸结构和几何核验 " + ", ".join(i.code for i in report.issues[:6]))
    proof = result.get("dimension_precision")
    if proof is not None and (
        result["readback_driver_id"] != "libredwg" or not valid_saved_evidence(
            {"dwg_evidence": proof},
            {"conversion_reused": False, "dimdec_evidence_sha256": evidence_digest(proof),
             "readback_dwg_sha256": dwg_sha, "readback_dxf_sha256": rb_sha},
            {"sha256": dwg_sha},
        )
    ):
        raise ValueError("标注精度证据与备用转换文件不一致")
    _check_delivery_file(src, src_sha)
    _check_delivery_file(rb, rb_sha)
    _check_delivery_file(dwg, dwg_sha)
    published = _publish_output_safe(dwg, out / f"{stem}.dwg", expected_sha256=dwg_sha)
    return {
        **result, "dwg_path": str(published), "native_dimensions": dimensions,
        "_preverified_rb_dxf": rb, "_preverified_rb_doc": readback_doc, "_preverified_eq_rep": report,
    }


def _delivery_cli_pair(status: dict[str, Any]) -> tuple[Path | None, Path | None]:
    """Route a freshly probed private installation without repeating discovery.

    Only the known private paths can take this route. The encoder and reader
    each verify their program and libraries both before and after execution.
    """
    from . import native_ops, offline_engines

    if status.get("bundled") is True:
        root = offline_engines.bundle_root()
        if root is not None:
            writer, reader = root / "dwg/dxf2dwg.exe", root / "dwg/dwg2dxf.exe"
            if status.get("dxf2dwg_path") == str(writer) and status.get("dwg2dxf_path") == str(reader):
                return writer, reader
    return native_ops._find_libredwg_cli("dxf2dwg"), native_ops._find_libredwg_cli("dwg2dxf")


def run_opensource_vector_delivery_verification(
    source_dxf: Path | str,
    output_dir: Path | str,
    *,
    presentation: str | None = None,
    output_stem: str | None = None,
    evidence_filename: str = "delivery-evidence.json",
    layout_name: str = "Model",
    plot_layouts: Sequence[str] | Literal["auto", "all"] | None = None,
    ctb_source: str | Path | None = "gb-standard.ctb",
    dxf_doc: Any | None = None,
) -> dict[str, Any]:
    """Verify the saved drawing. Only the content-bound read-only cache can
    supply a preloaded source. Unbound or edited `dxf_doc` hints cannot replace
    the bytes named in the evidence.
    """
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
            presentation=presentation,
            output_stem=output_stem,
            evidence_filename=evidence_filename,
            layout_name=layout_name,
            plot_layouts=plot_layouts,
            ctb_source=ctb_source,
            dxf_doc=dxf_doc,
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
    presentation: str | None = None,
    output_stem: str | None = None,
    evidence_filename: str = "delivery-evidence.json",
    layout_name: str = "Model",
    plot_layouts: Sequence[str] | Literal["auto", "all"] | None = None,
    ctb_source: str | Path | None = "gb-standard.ctb",
    dxf_doc: Any | None = None,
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
    src_sha = sha256_file(src)
    source_graph = None
    standalone = False
    from ._libredwg_plot import LibraryChecks
    checks = LibraryChecks()
    if _delivery_reuse.large_dxf(src):
        with checks.preparing():
            src_doc = _delivery_reuse.private_copy(src, src_sha, "source", _private_drawing, _check_delivery_file)
        standalone = _delivery_reuse._standalone(src_doc)
    else:
        src_doc = read_dxf_readonly_cached(src, _expected_sha256=src_sha)
    from ..inspection.gear_review import can_deliver, gear_summary, review_gears, verify_gear_readback

    gear_source = review_gears(src_doc, name=src.name)
    if not can_deliver(gear_source):
        raise ValueError(gear_summary(gear_source))
    gear_readback = None
    from ..inspection.engineering_style import inspect_engineering_style
    source_style = inspect_engineering_style(src_doc, presentation=presentation)
    readback_style = None

    def require_editable_structure(review):
        # A locked layer needs a separate edit probe. A verification copy
        # may still diagnose other layouts, never authorize formal delivery.
        for problem in review["issues"]:
            if problem["code"] != "LOCKED_CONTENT":
                raise ValueError(problem["message"])

    require_editable_structure(source_style)

    def check_gear_export(reopened: Any) -> None:
        nonlocal gear_readback, readback_style
        readback_style = inspect_engineering_style(reopened, presentation=presentation)
        require_editable_structure(readback_style)
        gear_readback = verify_gear_readback(reopened, gear_source)
        if not can_deliver(gear_readback):
            raise ValueError("DWG 回读  " + gear_summary(gear_readback))

    from .delivery_evidence import _delivery_json_path, _seal_delivery_evidence
    from .native_ops import _checked_output_stem, _publish_output_safe
    from cad_skill_core.revision.common import atomic_write_text
    from cad_skill_core.autocad.models import _reject_reparse_components

    stem = _checked_output_stem(output_stem if output_stem is not None else src.stem)
    raw_output = Path(output_dir).expanduser()
    _reject_reparse_components(raw_output, "output_dir")
    out_root = raw_output.resolve()
    ev_path = _delivery_json_path(out_root, evidence_filename)
    out_root.mkdir(parents=True, exist_ok=True)
    work_dir = out_root / ".opensource-delivery-work"
    _reject_reparse_components(work_dir, "delivery_work_directory")
    try:
        work_dir.mkdir()
    except FileExistsError:
        # Never reuse another run's private DWG, readback or replot paths.
        work_dir = Path(tempfile.mkdtemp(prefix="run-", dir=work_dir))
    layouts = _resolve_opensource_plot_layouts(src, plot_layouts, layout_name, doc=src_doc)

    # 1. Use only offline engines for both sides of this round trip.
    with checks.bind():
        dwg_status = probe_dwg_converter_status(libredwg_only=True)
    if not standalone or not dwg_status.get("bundled"):
        checks.clear()
    dwg_attempted = bool(dwg_status.get("export_ready") and dwg_status.get("active_driver") in ("libredwg", "acadsharp"))
    delivered_dwg: Path | None = None
    rb_dxf: Path | None = None
    dwg_sha: str | None = None
    rb_sha: str | None = None
    conversion_reused = False
    verified_dimensions = None
    dwg_reopen_ok = False
    dxf_eq_ok = False
    layer_state_check = None
    edit_geometry_check = None
    dimdec_evidence = None
    editability_ok = False
    editability_probe = None
    editability_pending = not dwg_attempted
    dwg_reopen_error: str | None = None
    dxf_eq_error: str | None = None
    editability_error: str | None = None
    dwg_driver_id = dwg_status["active_driver"] if dwg_attempted else "vector-dxf-pdf"
    engines: dict[str, str] = {}
    engine_attempts: list[dict[str, Any]] = []
    fallback_used = False

    delivered_pdf = work_dir / f"{stem}.pdf"
    replot_pdf = work_dir / f"{stem}.replot.pdf"
    rendered_plot_scenes: dict[str, dict[str, Any]] = {}
    pdf_info: dict[str, Any] | None = None

    def _render_primary() -> dict[str, Any]:
        nonlocal source_graph
        # Index the private source before plotting, while a separate process
        # converts a candidate. Always check the input again before publishing.
        if standalone:
            from cad_skill_core.revision.dwg_ecosystem import _standalone_delivery_graph
            source_graph = _standalone_delivery_graph(src, src_sha, src_doc)
        with _delivery_reuse.plotting(src_doc, src_sha, "source"):
            return export_dxf_vector_pdf_with_ctb(
                src, delivered_pdf, layout_names=layouts, ctb_source=ctb_source,
                doc=src_doc, _out_scenes=rendered_plot_scenes,
            )

    rb_doc: Any | None = None
    if dwg_attempted:
        from concurrent.futures import ThreadPoolExecutor
        from . import native_ops as _native_ops_mod
        from .offline_engines import attempt, check_dxf_boundary, error_result
        from . import roundtrip as _rt_mod
        from .libredwg import encode_dwg, nonplot_layers_for_writer, read_dwg, stage_dxf as _stage_dxf_for_libredwg
        from ..writer_copy import check_writer_fields
        from ..dimension_labels import dimension_summary
        from .bylayer import ByLayerSelection
        from ._libredwg_dimdec import evidence_digest, resolve_dimdec

        def _fast_summarize_for_roundtrip(
            p_dxf: Path, d_obj: Any, expected_sha: str,
        ) -> tuple[dict[str, Any], list[Any]]:
            import copy as _copy
            from ezdxf import bbox as _ez_bbox

            # Bind the parsed document to the bytes observed *before* parsing.
            # A concurrent replacement must never receive the earlier summary.
            _check_delivery_file(p_dxf, expected_sha)
            ck = (expected_sha, True)
            with _rt_mod._SUMMARY_CACHE_LOCK:
                hit_s = _rt_mod._SUMMARY_CACHE.get(ck)
                if hit_s is not None:
                    _rt_mod._SUMMARY_CACHE.move_to_end(ck)
                    return _copy.deepcopy(hit_s[0]), list(hit_s[1])

            # audit() may repair a drawing in place. Keep the shared source and
            # its handle generator untouched, including when running in parallel.
            if d_obj is src_doc:
                d_obj = _delivery_reuse.private_copy(
                    p_dxf, expected_sha, "source", _private_drawing, _check_delivery_file,
                )
            elif _delivery_reuse.has_snapshot("readback", expected_sha):
                # Inspect a detached copy. An audit fix must not become part of
                # the plot or of the reversible edit probe on the saved export.
                d_obj = _delivery_reuse.private_copy(
                    p_dxf, expected_sha, "readback", _private_drawing, _check_delivery_file,
                )
            # A reader can silently collapse a duplicate table handle.
            # Cache the same raw-file check as the regular round-trip path.
            duplicate = _rt_mod._duplicate_handle_issue(p_dxf)
            aud = d_obj.audit()
            rt_issues: list[Any] = []
            if duplicate is not None:
                rt_issues.append(duplicate)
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
                elif dt_m == "LWPOLYLINE" and "extrusion" not in raw_m:
                    lw_o = getattr(ent_m, "lwpoints", None)
                    lw_v = getattr(lw_o, "values", None) if lw_o is not None else None
                    pts_lw = lw_v.tolist() if (lw_v is not None and hasattr(lw_v, "tolist")) else list(ent_m.get_points("xyseb"))
                    if pts_lw:
                        max_b_abs = 0.0
                        lx0 = lx1 = float(pts_lw[0][0])
                        ly0 = ly1 = float(pts_lw[0][1])
                        for pv in pts_lw:
                            px_v, py_v = float(pv[0]), float(pv[1])
                            if px_v < lx0:
                                lx0 = px_v
                            elif px_v > lx1:
                                lx1 = px_v
                            if py_v < ly0:
                                ly0 = py_v
                            elif py_v > ly1:
                                ly1 = py_v
                            bv = abs(float(pv[4])) if len(pv) > 4 else 0.0
                            if bv > max_b_abs:
                                max_b_abs = bv
                        if max_b_abs <= 1e-7:
                            if lx0 < min_x:
                                min_x = lx0
                            if lx1 > max_x:
                                max_x = lx1
                            if ly0 < min_y:
                                min_y = ly0
                            if ly1 > max_y:
                                max_y = ly1
                            has_fast_box = True
                        else:
                            pad_b = 0.55 * max_b_abs * max(lx1 - lx0, ly1 - ly0, 1.0)
                            if not (has_fast_box and lx0 - pad_b >= min_x and ly0 - pad_b >= min_y and lx1 + pad_b <= max_x and ly1 + pad_b <= max_y):
                                other_msp_ents.append(ent_m)
                elif dt_m == "ARC" and "extrusion" not in raw_m:
                    c_a = raw_m.get("center") or ent_m.dxf.center
                    r_a = float(raw_m.get("radius") if "radius" in raw_m else ent_m.dxf.radius)
                    if r_a >= 0.0:
                        cx_a, cy_a = float(c_a.x), float(c_a.y)
                        if not (has_fast_box and cx_a - r_a >= min_x and cy_a - r_a >= min_y and cx_a + r_a <= max_x and cy_a + r_a <= max_y):
                            other_msp_ents.append(ent_m)
                elif dt_m in {"TEXT", "MTEXT"} and (
                    "extrusion" not in raw_m
                    or (
                        abs(float(raw_m["extrusion"].x)) <= 1e-6
                        and abs(float(raw_m["extrusion"].y)) <= 1e-6
                        and float(raw_m["extrusion"].z) > 0.0
                    )
                ):
                    ins_t = raw_m.get("insert") or ent_m.dxf.insert
                    tx_t, ty_t = float(ins_t.x), float(ins_t.y)
                    h_t = max(float(raw_m.get("height" if dt_m == "TEXT" else "char_height", 3.5) or 3.5), 1.0)
                    rot_t_b = float(raw_m.get("rotation", 0.0) or 0.0)
                    raw_s_t = str(raw_m.get("text", "") if dt_m == "TEXT" else getattr(ent_m, "text", "") or "")
                    if (
                        abs(rot_t_b) <= 1e-6
                        and (
                            "text_direction" not in raw_m
                            or (
                                dt_m == "MTEXT"
                                # LibreDWG spells out the default +X axis.
                                # A real turn, wrapping or non-default layout
                                # must still use the general bounds path.
                                and tuple(raw_m["text_direction"]) == (1.0, 0.0, 0.0)
                                and not any(code in raw_s_t for code in ("\\", "{", "}", "^", "%", "\n"))
                                and raw_m.get("width", 0) == raw_m.get("defined_height", 0) == 0
                                and raw_m.get("flow_direction", 1) == raw_m.get("line_spacing_style", 1) == 1
                                and raw_m.get("line_spacing_factor", 1.0) == 1.0
                                and not ent_m.has_columns
                            )
                        )
                        and (
                            (dt_m == "TEXT" and int(raw_m.get("halign", 0) or 0) == 0 and int(raw_m.get("valign", 0) or 0) == 0)
                            or (dt_m == "MTEXT" and int(raw_m.get("attachment_point", 1) or 1) == 1)
                        )
                    ):
                        if dt_m == "TEXT":
                            bx0_t = tx_t - 0.5 * h_t
                            bx1_t = tx_t + max(len(raw_s_t), 2) * h_t * 1.15
                            by0_t = ty_t - 0.5 * h_t
                            by1_t = ty_t + 1.4 * h_t
                        else:
                            n_ln_m = raw_s_t.count("\\P") + raw_s_t.count("\n") + 1
                            max_ch_m = max((len(seg_m) for seg_m in raw_s_t.split("\\P")), default=4)
                            bx0_t = tx_t - 0.5 * h_t
                            bx1_t = tx_t + max(max_ch_m, 2) * h_t * 1.15
                            by0_t = ty_t - n_ln_m * h_t * 2.0
                            by1_t = ty_t + 0.5 * h_t
                        if not (has_fast_box and bx0_t >= min_x and by0_t >= min_y and bx1_t <= max_x and by1_t <= max_y):
                            other_msp_ents.append(ent_m)
                    else:
                        pad_t = max(len(raw_s_t), 6) * h_t * 1.5
                        if not (has_fast_box and tx_t - pad_t >= min_x and ty_t - pad_t >= min_y and tx_t + pad_t <= max_x and ty_t + pad_t <= max_y):
                            other_msp_ents.append(ent_m)
                elif dt_m == "HATCH" and (
                    "extrusion" not in raw_m
                    or (
                        abs(float(raw_m["extrusion"].x)) <= 1e-6
                        and abs(float(raw_m["extrusion"].y)) <= 1e-6
                        and float(raw_m["extrusion"].z) > 0.0
                    )
                ):
                    all_poly_plain = True
                    hx0 = hy0 = float("inf")
                    hx1 = hy1 = float("-inf")
                    for hp_m in getattr(ent_m, "paths", ()):
                        if not hasattr(hp_m, "vertices"):
                            all_poly_plain = False
                            break
                        for hv in getattr(hp_m, "vertices", ()):
                            if len(hv) > 2 and abs(float(hv[2])) > 1e-7:
                                all_poly_plain = False
                                break
                            vx_h, vy_h = float(hv[0]), float(hv[1])
                            if vx_h < hx0:
                                hx0 = vx_h
                            if vx_h > hx1:
                                hx1 = vx_h
                            if vy_h < hy0:
                                hy0 = vy_h
                            if vy_h > hy1:
                                hy1 = vy_h
                    if all_poly_plain and hx0 <= hx1:
                        if hx0 < min_x:
                            min_x = hx0
                        if hx1 > max_x:
                            max_x = hx1
                        if hy0 < min_y:
                            min_y = hy0
                        if hy1 > max_y:
                            max_y = hy1
                        has_fast_box = True
                    else:
                        other_msp_ents.append(ent_m)
                else:
                    other_msp_ents.append(ent_m)

            ent_counts = dict(sorted(type_counter.items()))
            if len(other_msp_ents) >= 64 and has_fast_box and all(
                isfinite(v) for v in (min_x, min_y, max_x, max_y)
            ):
                faces: dict[Any, Any] = {}
                bounds = min_x, min_y, max_x, max_y
                try:
                    other_msp_ents = [
                        entity for entity in other_msp_ents
                        if entity.dxftype() != "MTEXT" or not _interior_mtext(entity, bounds, faces)
                    ]
                except (AttributeError, ImportError, TypeError, ValueError, LookupError, ArithmeticError,
                        RuntimeError, OSError):
                    # Use the original, complete list on any unsupported layout or font.
                    pass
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
            edit_records: list[str] = []

            used_styles: set[str] = set()
            precision = {}
            _append_edit_rec = _rt_mod._edit_record_writer(edit_records, used_styles, precision)

            import hashlib as _hashlib_ed
            from cad_skill_core.rendering.vector_scene import _clean_mtext as _rt_clean_mt

            for ly_o in d_obj.layouts:
                ln_o = str(ly_o.name)
                ln_cf_o = ln_o.casefold()
                is_m = ln_cf_o == "model"
                sc_tup_l = ("layout", ln_cf_o)
                sc_pref_l = json.dumps(["layout", ln_cf_o], separators=(",", ":"))
                for ent_l in ly_o:
                    kd_l = ent_l.dxftype()
                    mt_cached: str | None = None
                    hs_cached: dict[str, Any] | None = None
                    if kd_l == "TEXT":
                        tv = str(ent_l.dxf.__dict__.get("text", "") or "")
                        if tv:
                            vis_txts.append(tv)
                    elif kd_l == "MTEXT":
                        raw_mt_l = str(getattr(ent_l, "text", "") or "")
                        if "%%" not in raw_mt_l:
                            mt_cached = _fast_clean_mtext_plain(raw_mt_l, ent_l.plain_text)
                        else:
                            mt_cached = ent_l.plain_text()
                        if mt_cached:
                            vis_txts.append(mt_cached)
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
                        hs_cached = _rt_mod._hatch_style_signature(ent_l)
                        hatch_st.append({"scope": f"layout:{ln_cf_o}", **hs_cached})
                    _append_edit_rec(sc_tup_l, sc_pref_l, ent_l, kd_l, pre_mtext=mt_cached, pre_hsig=hs_cached)
                if not is_m:
                    implicit = _rt_mod._implicit_main_viewport(ly_o)
                    ps_lays[ln_o] = _rt_mod._paperspace_summary(ly_o, implicit)
                    _rt_mod._append_paper_setup(edit_records, sc_tup_l, ps_lays[ln_o]["plot_setup"])
                    if implicit is not None:
                        _append_edit_rec(sc_tup_l, sc_pref_l, implicit, "VIEWPORT")

            for blk_o in d_obj.blocks:
                bn_o = str(blk_o.name)
                if bn_o.startswith("*"):
                    continue
                bn_cf_o = bn_o.casefold()
                sc_tup_b = ("block", bn_cf_o)
                sc_pref_b = json.dumps(["block", bn_cf_o], separators=(",", ":"))
                vis_txts.extend(_rt_mod._collect_visible_texts(blk_o))
                for ent_b in blk_o:
                    kd_b = ent_b.dxftype()
                    hs_b: dict[str, Any] | None = None
                    if kd_b in _rt_mod._ACIS_ENTITY_TYPES:
                        acis_ents.append({"scope": f"block:{bn_o}", **_rt_mod._inspect_acis_entity(ent_b)})
                    elif kd_b == "HATCH":
                        hs_b = _rt_mod._hatch_style_signature(ent_b)
                        hatch_st.append({"scope": f"block:{bn_cf_o}", **hs_b})
                    _append_edit_rec(sc_tup_b, sc_pref_b, ent_b, kd_b, pre_hsig=hs_b)

            edit_digest_hex = _hashlib_ed.sha256("\n".join(sorted(edit_records)).encode()).hexdigest()
            sum_dict: dict[str, Any] = {
                "dxf_version": d_obj.dxfversion,
                "units": int(d_obj.header.get("$INSUNITS", 0)),
                "layers": lyrs_map,
                "layer_states": _rt_mod._layer_states(d_obj),
                "user_blocks": u_blocks,
                "layouts": lay_names,
                "paperspace_layouts": ps_lays,
                "text_styles": t_styles,
                "used_text_styles": _rt_mod._used_text_styles(d_obj, used_styles),
                "dimension_precision": precision,
                "dim_styles": d_styles,
                "entity_counts": ent_counts,
                "total_entities": sum(ent_counts.values()),
                "extents_mm": ext_mm,
                "acis_entities": acis_ents,
                "hatch_styles": hatch_st,
                "visible_texts": vis_txts,
                "edit_geometry_digest": edit_digest_hex,
            }
            _check_delivery_file(p_dxf, expected_sha)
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
        dxf2dwg_exe, dwg2dxf_exe = _delivery_cli_pair(dwg_status) if _is_default_dwg_conv else (None, None)

        primary_available = (dwg_driver_id == "libredwg" and dxf2dwg_exe is not None and dwg2dxf_exe is not None)
        primary_operation = "delivery"
        if _is_default_dwg_conv and primary_available:
            bylayer = ByLayerSelection.from_drawing(src_doc)
            dwg_stage_root = work_dir / "dwg"
            reopen_dir = work_dir / "reopen"
            dwg_stage_root.mkdir(parents=True, exist_ok=True)
            reopen_dir.mkdir(parents=True, exist_ok=True)

            declared_layers_cf = {str(lyr.dxf.name).strip().casefold() for lyr in src_doc.layers}
            missing_undeclared_layers: list[str] = []
            needs_main_view = any(
                layout.is_any_paperspace and _rt_mod._implicit_main_viewport(layout) is not None
                for layout in src_doc.layouts
            )
            has_any_dimension_ent = False
            for ly_chk in src_doc.layouts:
                for ent_chk in ly_chk:
                    if ent_chk.dxftype() == "DIMENSION":
                        has_any_dimension_ent = True
                    ln_raw = str(ent_chk.dxf.__dict__.get("layer", "0") or "0").strip()
                    if ln_raw:
                        ln_cf = ln_raw.casefold()
                        if ln_cf not in declared_layers_cf:
                            declared_layers_cf.add(ln_cf)
                            missing_undeclared_layers.append(ln_raw)
            if not has_any_dimension_ent:
                for blk_chk in src_doc.blocks:
                    if str(blk_chk.name).startswith("*Model_Space") or str(blk_chk.name).startswith("*Paper_Space"):
                        continue
                    if any(e_b.dxftype() == "DIMENSION" for e_b in blk_chk):
                        has_any_dimension_ent = True
                        break

            has_any_xref_blk = any(
                getattr(blk_x, "block", None) is not None
                and bool(
                    blk_x.block.is_xref
                    or blk_x.block.is_xref_overlay
                    or (int(blk_x.block.dxf.get("flags", 0) or 0) & 12)
                )
                for blk_x in src_doc.blocks
            )
            nonplot = nonplot_layers_for_writer(src_doc, dxf2dwg_exe)
            try:
                rt_cache_key = (
                    (
                        src_sha,
                        str(dxf2dwg_exe), sha256_file(Path(dxf2dwg_exe)),
                        str(dwg2dxf_exe), sha256_file(Path(dwg2dxf_exe)),
                        *nonplot,
                    )
                    if not has_any_xref_blk
                    else None
                )
            except OSError:
                rt_cache_key = None

            with _LIBREDWG_CACHE_LOCK:
                rt_cached_hit = _LIBREDWG_ROUNDTRIP_CACHE.get(rt_cache_key) if rt_cache_key is not None else None
            if rt_cached_hit is not None:
                try:
                    cached_readback = zlib.decompress(rt_cached_hit["rb_dxf_zlib"])
                    check_writer_fields(cached_readback)
                except (ValueError, zlib.error):
                    # Reject stale exports before creating any staged files.
                    with _LIBREDWG_CACHE_LOCK:
                        _LIBREDWG_ROUNDTRIP_CACHE.pop(rt_cache_key, None)
                    rt_cached_hit = None
            if rt_cached_hit is not None:
                checks.clear()
                conversion_reused = True
                cand_dwg_p_hit = dwg_stage_root / "exported.dwg"
                cand_dwg_p_hit.write_bytes(rt_cached_hit["dwg_bytes"])
                _native_ops_mod._validate_dwg_header(cand_dwg_p_hit)
                rb_hit_p = (reopen_dir / "readback.dxf").resolve()
                rb_hit_p.write_bytes(cached_readback)
                del cached_readback
                rb_sha = rt_cached_hit["rb_sha256"]
                dwg_sha = rt_cached_hit["dwg_sha256"]
                _check_delivery_file(rb_hit_p, rb_sha)
                _check_delivery_file(cand_dwg_p_hit, dwg_sha)
                rb_doc = _delivery_reuse.private_copy(
                    rb_hit_p, rb_sha, "readback", _private_drawing, _check_delivery_file,
                )
                bylayer.verify_readback(rb_doc)
                verified_dimensions = dimension_summary(rb_doc)
                if verified_dimensions != dimension_summary(src_doc):
                    raise ValueError("缓存 DWG 的原生标注与当前源图不一致")
                check_gear_export(rb_doc)
                _check_delivery_file(src, src_sha)
                _check_delivery_file(Path(dxf2dwg_exe), rt_cache_key[2])
                _check_delivery_file(Path(dwg2dxf_exe), rt_cache_key[4])
                published_dwg = _native_ops_mod._publish_output_safe(
                    cand_dwg_p_hit, out_root / f"{stem}.dwg", expected_sha256=dwg_sha
                )
                rb_dxf = rb_hit_p
                conv_dwg = {
                    "status": "succeeded",
                    "dwg_path": str(published_dwg),
                    "driver_id": "libredwg",
                    "dwg_version": rt_cached_hit["dwg_version"],
                    "roundtrip_verified": True,
                    "_preverified_rb_dxf": rb_dxf,
                    "_preverified_rb_doc": rb_doc,
                    "_preverified_eq_rep": rt_cached_hit["eq_rep"],
                }
            else:
                ready = threading.Event() if standalone and dwg_status.get("bundled") else None
                reading = threading.Event() if ready else None

                def _libredwg_roundtrip_worker() -> dict[str, Any]:
                    staged_in = dwg_stage_root / "input.dxf"
                    cand_dwg_p = dwg_stage_root / "exported.dwg"
                    raw_rb_p = reopen_dir / "readback.dxf"
                    operation = "write"
                    try:
                        stage_src_dxf = src
                        if missing_undeclared_layers or needs_main_view or src_doc.dxfversion == ezdxf.DXF12:
                            from .libredwg import prepare_converter_input

                            norm_src_p = dwg_stage_root / "undeclared_layers_declared.dxf"
                            norm_doc = _private_drawing(src)
                            prepare_converter_input(norm_doc)
                            for m_ln in missing_undeclared_layers:
                                if m_ln not in norm_doc.layers:
                                    norm_doc.layers.add(m_ln)
                            save_dxf(norm_doc, norm_src_p)
                            stage_src_dxf = norm_src_p
                        if has_any_dimension_ent:
                            _stage_dxf_for_libredwg(stage_src_dxf, staged_in)
                            dxf_in_for_cli = staged_in
                        else:
                            dxf_in_for_cli = stage_src_dxf
                        encode_dwg(
                            dxf2dwg_exe, dxf_in_for_cli, cand_dwg_p,
                            env=_native_ops_mod._minimal_cli_tool_env(dwg_stage_root, dxf2dwg_exe),
                            timeout=120.0, nonplot=nonplot,
                            **({"ready": ready.set} if ready else {}),
                        )
                        # No later fix-ups: the next hash, readback, cache and
                        # publication must all refer to exactly these DWG bytes.
                        bylayer.preserve_candidate(cand_dwg_p, dxf2dwg_exe)
                        hdr_ver = _native_ops_mod._validate_dwg_header(cand_dwg_p)
                        exported_sha = sha256_file(cand_dwg_p)
                        operation = "readback"
                        read_dwg(
                            dwg2dxf_exe, cand_dwg_p, raw_rb_p,
                            env=_native_ops_mod._minimal_cli_tool_env(reopen_dir, dwg2dxf_exe),
                            timeout=120.0,
                            **({"ready": reading.set} if reading else {}),
                        )
                        check_dxf_boundary(raw_rb_p)
                        raw_sha = sha256_file(raw_rb_p)
                        decoded, dimdec = resolve_dimdec(
                            cand_dwg_p, raw_rb_p, dwg2dxf_exe, dwg_sha256=exported_sha,
                            raw_sha256=raw_sha, timeout=120.0,
                        )
                        return {
                            "status": "succeeded",
                            "cand_dwg": cand_dwg_p,
                            "dwg_sha256": exported_sha,
                            "raw_rb_p": raw_rb_p,
                            "raw_rb_sha256": raw_sha,
                            "decoded_rb_p": decoded,
                            "dimdec": dimdec,
                            "dwg_version": hdr_ver,
                        }
                    except (subprocess.SubprocessError, TimeoutError) as exc_w:
                        failure = error_result(exc_w, "写入 DWG " if operation == "write" else "回读 DWG ")
                        return {**failure, "operation": operation}
                    except Exception as exc_w:
                        return {"status": "failed", "operation": operation, "error": str(exc_w)}

                def _roundtrip() -> dict[str, Any]:
                    try:
                        with checks.bind():
                            return _libredwg_roundtrip_worker()
                    finally:
                        # Release both waits even if validation or launch failed.
                        if ready is not None and reading is not None:
                            ready.set()
                            reading.set()

                with ThreadPoolExecutor(max_workers=1) as pool:
                    fut_dwg = pool.submit(_roundtrip)
                    # Stage without contending with the renderer for the GIL.
                    # Draw while the writer runs, audit while the reader runs.
                    if ready is not None:
                        ready.wait()
                    pdf_info = _render_primary()
                    prepared = None
                    if reading is not None:
                        # A repeated primary plot can leave the writer busy.
                        # Prepare only an isolated copy; the actual DWG and its
                        # freshly reopened bytes are verified in the usual order.
                        if pdf_info.get("render_reused") and not reading.is_set():
                            prepared = _delivery_reuse.prepare_readback()
                        reading.wait()
                    if (reading is not None and not fut_dwg.done()
                            and pdf_info.get("size", 0) >= 64 * 1024
                            and pdf_info["ctb_stream_verification"]["status"] == "passed"):
                        from .delivery_evidence import _prepare_plot_page

                        _prepare_plot_page(delivered_pdf, pdf_info["sha256"], pdf_info["size"])
                    _, src_audit_issues = _fast_summarize_for_roundtrip(src, src_doc, src_sha)
                    worker_out = fut_dwg.result()
                checks.clear()

                src_error = next((i for i in src_audit_issues if i.severity == "error"), None)
                if worker_out.get("status") == "succeeded" and src_error is None:
                    # Read the actual export at every size. Matching geometry digests
                    # cannot stand in for a reopened drawing, its layers or its audit.
                    raw_rb_done = worker_out["decoded_rb_p"]
                    dwg_sha = worker_out["dwg_sha256"]
                    dimdec_evidence = worker_out["dimdec"]
                    rb_sha = dimdec_evidence["decoded_dxf_sha256"] if dimdec_evidence else worker_out["raw_rb_sha256"]
                    if dimdec_evidence:
                        _check_delivery_file(worker_out["raw_rb_p"], worker_out["raw_rb_sha256"])
                    _check_delivery_file(worker_out["cand_dwg"], dwg_sha)
                    _check_delivery_file(raw_rb_done, rb_sha)
                    try:
                        try:
                            parsed_rb = _delivery_reuse.private_copy(
                                raw_rb_done, rb_sha, "readback", _private_drawing, _check_delivery_file,
                                prepared=prepared,
                            )
                            prepared = None
                            final_rb_p = raw_rb_done
                        except (OSError, ezdxf.DXFError, UnicodeError):
                            if dimdec_evidence:
                                raise  # Never repair a second time after decoding from the DWG.
                            from ezdxf import recover

                            parsed_rb, recovery = recover.readfile(raw_rb_done)
                            if recovery.has_errors:
                                raise ValueError(f"DXF recovery reported {len(recovery.errors)} error(s)")
                            final_rb_p = reopen_dir / "readback.repaired.dxf"
                            save_dxf(parsed_rb, final_rb_p)
                            _check_delivery_file(raw_rb_done, rb_sha)
                            rb_sha = sha256_file(final_rb_p)
                        final_rb_resolved = final_rb_p.resolve()
                        bylayer.verify_readback(parsed_rb)
                        _fast_summarize_for_roundtrip(final_rb_resolved, parsed_rb, rb_sha)
                        worker_out["rb_dxf"] = final_rb_resolved
                        worker_out["rb_doc"] = parsed_rb
                    except Exception as exc_rb:
                        _check_delivery_file(worker_out["raw_rb_p"], worker_out["raw_rb_sha256"])
                        worker_out = {"status": "failed", "error": str(exc_rb)}

                if src_error is not None:
                    conv_dwg = {
                        "status": "failed",
                        "error_code": "invalid-dxf",
                        "message_zh": f"源 DXF 校验失败：{src_error.code} ({src_error.message})",
                    }
                elif worker_out.get("status") != "succeeded":
                    primary_operation = worker_out.get("operation", "readback")
                    conv_dwg = {
                        "status": "failed",
                        "error_code": worker_out.get("error_code", "conversion-failed"),
                        "message_zh": worker_out.get("message_zh") or f"DWG 转换或回读失败：{worker_out.get('error')}",
                        **({"exit_code": worker_out["exit_code"]} if "exit_code" in worker_out else {}),
                    }
                else:
                    cand_dwg_path = worker_out["cand_dwg"]
                    rb_dxf = worker_out["rb_dxf"]
                    rb_doc = worker_out["rb_doc"]

                    dim_err = _dimension_readback_error(src_doc, rb_doc) if has_any_dimension_ent else None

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
                        writer_error = None
                        try:
                            check_writer_fields(worker_out["raw_rb_p"])
                            check_gear_export(rb_doc)
                            verified_dimensions = dimension_summary(rb_doc)
                            if verified_dimensions != dimension_summary(src_doc):
                                raise ValueError("原生标注类型、数量或读数方式发生变化")
                        except (OSError, ValueError) as exc:
                            writer_error = str(exc)
                        if eq_rep.status != "passed" or writer_error:
                            layer_state_check = _rt_mod._layer_state_check(eq_rep)
                            edit_geometry_check = _rt_mod._edit_geometry_check(eq_rep)
                            err_details = [
                                f"{issue.code} ({issue.message})"
                                for issue in eq_rep.issues
                                if issue.severity == "error"
                            ]
                            if writer_error:
                                err_details.append(writer_error)
                            conv_dwg = {
                                "status": "failed",
                                "error_code": "verification-failed",
                                "message_zh": f"导出 DWG 的回读或图纸一致性校验失败：{'; '.join(err_details)}",
                            }
                            rb_dxf = None
                            rb_doc = None
                        else:
                            # Do not bind a replacement made after export or during parsing.
                            _check_delivery_file(cand_dwg_path, dwg_sha)
                            _check_delivery_file(rb_dxf, rb_sha)
                            if dimdec_evidence:
                                _check_delivery_file(worker_out["raw_rb_p"], worker_out["raw_rb_sha256"])
                            if rt_cache_key is not None:
                                _check_delivery_file(Path(dxf2dwg_exe), rt_cache_key[2])
                                _check_delivery_file(Path(dwg2dxf_exe), rt_cache_key[4])
                            _check_delivery_file(src, src_sha)
                            published_dwg = _native_ops_mod._publish_output_safe(
                                cand_dwg_path, out_root / f"{stem}.dwg", expected_sha256=dwg_sha
                            )
                            if rt_cache_key is not None and not dimdec_evidence:
                                try:
                                    cached = {
                                        "dwg_bytes": cand_dwg_path.read_bytes(),
                                        "rb_dxf_zlib": zlib.compress(rb_dxf.read_bytes(), level=1),
                                        "dwg_sha256": dwg_sha,
                                        "rb_sha256": rb_sha,
                                        "dwg_version": worker_out["dwg_version"],
                                        "eq_rep": eq_rep,
                                    }
                                    _check_delivery_file(src, src_sha)
                                    with _LIBREDWG_CACHE_LOCK:
                                        _LIBREDWG_ROUNDTRIP_CACHE[rt_cache_key] = cached
                                        while len(_LIBREDWG_ROUNDTRIP_CACHE) > 8:
                                            _LIBREDWG_ROUNDTRIP_CACHE.pop(next(iter(_LIBREDWG_ROUNDTRIP_CACHE)))
                                except OSError:
                                    pass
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
            conv_dwg = {"status": "unavailable", "error_code": "not-installed"}
        else:
            with readonly_dxf_parse_scope():
                conv_dwg = dict(
                    convert_dxf_to_dwg_verified(
                        src, out_root, output_stem=stem, work_dir=work_dir / "dwg", libredwg_only=True,
                    )
                )

        if _is_default_dwg_conv:
            if primary_available:
                engine_attempts.append(attempt("libredwg", "cache" if conversion_reused else primary_operation, conv_dwg))
            if (conv_dwg.get("error_code") in ("conversion-failed", "verification-failed", "not-installed",
                                               "timeout", "engine-crashed")
                    and _native_ops_mod.has_offline_fallback()):
                # No candidate from an unsuccessful attempt may become evidence for the next one.
                primary_result = conv_dwg
                dwg_sha = rb_sha = rb_dxf = rb_doc = None
                dimdec_evidence = verified_dimensions = gear_readback = readback_style = None
                edit_geometry_check = layer_state_check = None
                conversion_reused = False
                previous_attempts = len(engine_attempts)
                try:
                    conv_dwg = _retry_offline_delivery(
                        src, src_sha, src_doc, work_dir, out_root, stem, tried_primary=primary_available,
                        failed_writer=primary_operation == "write",
                        convert=convert_dxf_to_dwg_verified, check_gear_export=check_gear_export,
                        attempts=engine_attempts,
                    )
                except (OSError, ValueError, TypeError, KeyError, RuntimeError, ezdxf.DXFError) as exc:
                    conv_dwg = {"status": "failed", "error_code": "verification-failed", "message_zh": str(exc)}
                    if len(engine_attempts) > previous_attempts:
                        engine_attempts.append(attempt(engine_attempts[-1]["engine_id"], "delivery", conv_dwg))
                if conv_dwg.get("status") == "succeeded":
                    fallback_used = (conv_dwg["engine_id"] != "libredwg"
                                     or conv_dwg["readback_engine_id"] != "libredwg")
                    dwg_driver_id = conv_dwg["driver_id"]
                    dwg_sha = conv_dwg["_verified_dwg_sha256"]
                    rb_sha = conv_dwg["_verified_readback_sha256"]
                    dimdec_evidence = conv_dwg.get("dimension_precision")
                    verified_dimensions = conv_dwg["native_dimensions"]
                elif primary_result.get("message_zh"):
                    detail = conv_dwg.get("message_zh", "")
                    if conv_dwg.get("status") == "unavailable":
                        conv_dwg = dict(primary_result)
                    conv_dwg["message_zh"] = f"{primary_result['message_zh']} / 备用转换未通过 {detail}"
            elif not primary_available:
                # The primary disappeared between discovery and use. Without a trusted
                # offline alternative, retain the PDF and require separate DWG review.
                dwg_attempted = False
                editability_pending = True
                dwg_driver_id = "vector-dxf-pdf"

        if conv_dwg.get("status") == "succeeded":
            engines = {
                "engine_id": conv_dwg.get("engine_id", dwg_driver_id),
                "readback_driver_id": conv_dwg.get("readback_driver_id", dwg_driver_id),
                "readback_engine_id": conv_dwg.get("readback_engine_id", dwg_driver_id),
            }
            delivered_dwg = Path(str(conv_dwg["dwg_path"])).resolve()
            dwg_sha = dwg_sha or sha256_file(delivered_dwg)
            if "_preverified_eq_rep" in conv_dwg:
                rb_dxf = conv_dwg["_preverified_rb_dxf"]
                rb_doc = conv_dwg["_preverified_rb_doc"]
                eq_rep = conv_dwg["_preverified_eq_rep"]
                reopen = {"status": "succeeded", "dxf_path": str(rb_dxf)}
            else:
                with readonly_dxf_parse_scope():
                    reopen = convert_dwg_to_dxf_verified(
                        delivered_dwg, work_dir / "reopen", output_stem="readback", libredwg_only=True,
                    )
            if reopen.get("status") == "succeeded":
                if "_preverified_eq_rep" not in conv_dwg:
                    rb_dxf = Path(str(reopen["dxf_path"])).resolve()
                    rb_sha = sha256_file(rb_dxf)
                    rb_doc = _private_drawing(rb_dxf)
                    with readonly_dxf_parse_scope():
                        eq_rep = verify_dxf_structural_equivalence(
                            src,
                            rb_dxf,
                            compare_edit_geometry=True,
                            before_doc=src_doc,
                            after_doc=rb_doc,
                        )
                rb_sha = rb_sha or sha256_file(rb_dxf)
                rb_has_audit_err = any(i.code == "DXF_AUDIT_ERRORS" for i in eq_rep.issues if i.details)
                if rb_has_audit_err:
                    rb_audit = rb_doc.audit()
                    dwg_reopen_ok = not rb_audit.has_errors
                    if not dwg_reopen_ok:
                        dwg_reopen_error = f"Reopened DWG failed DXF audit ({len(rb_audit.errors)} error(s))"
                else:
                    dwg_reopen_ok = True
                if dwg_reopen_ok and "_preverified_eq_rep" not in conv_dwg:
                    try:
                        check_writer_fields(rb_dxf)
                        check_gear_export(rb_doc)
                        verified_dimensions = dimension_summary(rb_doc)
                        if verified_dimensions != dimension_summary(src_doc):
                            raise ValueError("DWG 回读后原生标注类型、数量或读数方式发生变化")
                    except (OSError, ValueError) as exc:
                        dwg_reopen_ok = False
                        dwg_reopen_error = str(exc)
                dxf_eq_ok = eq_rep.status == "passed"
                layer_state_check = _rt_mod._layer_state_check(eq_rep)
                edit_geometry_check = _rt_mod._edit_geometry_check(eq_rep)
                if not dxf_eq_ok:
                    issue_txt = "; ".join(f"{i.code}: {i.message}" for i in eq_rep.issues[:5])
                    dxf_eq_error = issue_txt or "DWG->DXF structural & geometry equivalence failed"
                if dwg_reopen_ok:
                    try:
                        editability_probe = _probe_readback_entity(rb_doc)
                    except (ezdxf.DXFError, ArithmeticError, AttributeError, TypeError, ValueError, RuntimeError) as exc:
                        editability_error = f"Readback entity copy probe failed: {exc}"
                    else:
                        if editability_probe is None:
                            editability_pending = True
                            editability_error = "No supported entity on an unlocked, thawed readback layer"
                        else:
                            editability_ok = all(editability_probe[k] for k in ("translated", "removed", "original_unchanged"))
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
        if dimdec_evidence and edit_geometry_check is not None:
            edit_geometry_check["dimension_precision"]["dwg_evidence"] = dimdec_evidence

    # 2. Primary `.ctb` vector PDF (ReportLab) + genuinely independent secondary replot PDF (ezdxf + Matplotlib)
    if pdf_info is None:
        pdf_info = _render_primary()
    _check_delivery_file(src, src_sha)
    delivered_pdf = _publish_output_safe(
        delivered_pdf, out_root / f"{stem}.pdf", expected_sha256=pdf_info["sha256"]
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
    replot_sha: str | None = None
    src_non_plottable_layers = [
        str(lyr.dxf.name).strip()
        for lyr in src_doc.layers
        if bool(lyr.is_off())
        or bool(lyr.is_frozen())
        or int(lyr.dxf.get("plot", 1) if lyr.dxf.hasattr("plot") else 1) == 0
        or str(lyr.dxf.name).strip().upper() == "DEFPOINTS"
    ]
    replot_info = None
    try:
        source_replot = replot_source == src and replot_doc is src_doc
        replot_digest = src_sha if source_replot else (rb_sha if replot_doc is rb_doc else None)
        with _delivery_reuse.plotting(replot_doc, replot_digest, "source" if source_replot else "readback"):
            replot_info = _export_dxf_matplotlib_pdf(
                replot_source,
                replot_pdf,
                pages_meta=pdf_info["pages"],
                layout_names=layouts,
                doc=replot_doc,
                extra_non_plottable_layers=src_non_plottable_layers,
                primary_pdf_size=pdf_info["size"],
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
            replot_sha = replot_info.get("sha256") or sha256_file(replot_pdf)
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

    from cad_skill_core.inspection.native_editability import check_viewport_content

    projection_pages = check_viewport_content(src_doc, rendered_plot_scenes)
    empty_pages = [p["layout"] for p in projection_pages if p["projected_geometry"] == 0]
    if empty_pages:
        pdf_check_status = "failed"
        pdf_summary = "布局的打印范围内未找到视口投影的模型几何，请核对视口、冻结层与打印窗口。 " + ", ".join(empty_pages)

    checks = {
        "dwg_reopen_audit": {
            "id": "dwg_reopen_audit",
            **engines,
            "conversion_reused": conversion_reused,
            "readback_dwg_sha256": dwg_sha if delivered_dwg is not None and dwg_reopen_ok else None,
            "readback_dxf_sha256": rb_sha if rb_dxf is not None else None,
            **({"writer_fields_remaining": [], "native_dimensions": verified_dimensions}
               if dwg_reopen_ok and verified_dimensions is not None else {}),
            **({"dimdec_evidence_sha256": evidence_digest(dimdec_evidence)} if dimdec_evidence else {}),
            "status": "passed" if dwg_reopen_ok else ("failed" if dwg_attempted else "pending_confirmation"),
            "summary": (
                f"{engines.get('readback_engine_id')} reopened the DWG and the DXF audit passed"
                if dwg_reopen_ok
                else (dwg_reopen_error or "DWG reopen audit failed")
                if dwg_attempted
                else "An offline reader and writer are required for DWG verification"
            ),
            "missing_evidence": [] if dwg_reopen_ok else ["dwg_reopen_audit"],
        },
        "representative_object_editability": {
            "id": "representative_object_editability",
            "status": "passed" if editability_ok else ("pending_confirmation" if editability_pending else "failed"),
            "probe": editability_probe,
            "summary": (
                "Copied, translated and removed a readback entity clone without moving the original"
                if editability_ok
                else (editability_error or "Representative object editability probe failed")
                if dwg_attempted
                else "Pending DWG converter for binary editability probe"
            ),
            "missing_evidence": [] if editability_ok else ["representative_object_editability"],
        },
        "dxf_readback_equivalence": {
            "id": "dxf_readback_equivalence",
            "layer_state_check": layer_state_check,
            "edit_geometry_check": edit_geometry_check,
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
            "primary_render_reused": bool(pdf_info.get("render_reused")),
            "replot_render_reused": bool((replot_info or {}).get("render_reused")),
            "viewport_content": projection_pages,
            "outline_font_replacements": (replot_info or {}).get("outline_font_replacements", []),
            "missing_evidence": [] if pdf_check_status == "passed" else ["pdf_independent_replot_compare"],
            "pdf_compare": pdf_cmp,
            "ctb_stream_verification": ctb_ver,
        },
    }
    missing = [cid for cid, cinfo in checks.items() if cinfo["status"] != "passed"]
    if any(r is not None and r["status"] != "passed" for r in (source_style, readback_style)):
        missing.append("engineering_style")
    any_failed = any(cinfo["status"] == "failed" for cinfo in checks.values())
    overall = "failed" if any_failed else ("passed" if not missing else "pending_confirmation")

    pdf_digest = compute_pdf_stream_digest(delivered_pdf, require_painted=True)
    _check_delivery_file(src, src_sha)
    _check_delivery_file(delivered_pdf, pdf_info["sha256"])
    if replot_sha:
        _check_delivery_file(replot_pdf, replot_sha)
    if delivered_dwg is not None and dwg_sha:
        _check_delivery_file(delivered_dwg, dwg_sha)
    if rb_dxf is not None and rb_sha:
        _check_delivery_file(rb_dxf, rb_sha)
    evidence = {
        "schema": DELIVERY_EVIDENCE_SCHEMA,
        "delivery_allowed": False, "artifact_role": "verification_copy",
        "status": overall,
        "source_dxf_sha256": src_sha,
        "engineering_style": {"source": source_style, "readback": readback_style},
        **({"gear_contours": {"source": gear_source, "readback": gear_readback}}
           if gear_source["status"] != "not_applicable" else {}),
        **({"source_entity_graph": source_graph} if source_graph is not None else {}),
        "preloaded_source_reused": dxf_doc is not None and src_doc is dxf_doc,
        "verification_backend": "opensource_vector_closed_loop",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "duration_seconds": round(time.monotonic() - started, 4),
        "driver": {
            "requested": "opensource",
            "driver_id": dwg_driver_id,
            **engines,
            "engine_attempts": engine_attempts,
            "fallback_used": fallback_used,
            "product_name": "Offline DWG + ReportLab CTB / Matplotlib Dual-Engine Vector Plotter",
            "version": "1.2",
            "status": "ready" if delivered_dwg is not None else "pdf-only",
        },
        "plot_layouts": layouts,
        "pdf_stream_digest": pdf_digest,
        "bound_files": {
            "source_dxf": {"path": str(src), "sha256": src_sha, "size": src.stat().st_size},
            "delivered_dwg": (
                {"path": str(delivered_dwg), "sha256": dwg_sha, "size": delivered_dwg.stat().st_size}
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
    _seal_delivery_evidence(evidence)
    atomic_write_text(ev_path, json.dumps(evidence, ensure_ascii=False, indent=2))
    evidence["evidence_path"] = str(ev_path)
    return evidence
