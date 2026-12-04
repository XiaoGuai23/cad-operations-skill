"""Automatic DXF STYLE -> verified local TTF/TTC/OTF font mapping."""

from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path
import re

import ezdxf
from fontTools.ttLib import TTCollection, TTFont
from matplotlib.font_manager import findfont

_MTEXT_ESCAPE_RE = re.compile(r"\\[A-Za-z][^;]*;|[{}]")


@lru_cache(maxsize=64)
def _cached_font_codepoints(font_path_str: str) -> frozenset[int]:
    p = Path(font_path_str)
    if not p.is_file():
        return frozenset()
    cps: set[int] = set()
    try:
        if p.suffix.lower() == ".ttc":
            with TTCollection(p) as coll:
                for tt in coll.fonts:
                    cmap = tt.getBestCmap() or {}
                    cps.update(cmap.keys())
        else:
            with TTFont(p, lazy=True) as tt:
                cmap = tt.getBestCmap() or {}
                cps.update(cmap.keys())
    except Exception:
        return frozenset()
    return frozenset(cps)


def _font_covers_text(font_path: Path, chars: set[str]) -> bool:
    if not chars:
        return font_path.is_file()
    cps = _cached_font_codepoints(str(font_path.resolve()))
    if not cps:
        return False
    return all(ord(ch) in cps for ch in chars if ch.isprintable() and not ch.isspace())


def _collect_style_used_chars(doc: ezdxf.document.Drawing) -> dict[str, set[str]]:
    by_style: dict[str, set[str]] = {}
    all_chars: set[str] = set()
    for block in doc.blocks:
        for ent in block:
            if not ent.is_alive:
                continue
            dt = ent.dxftype()
            if dt not in {"TEXT", "MTEXT", "ATTRIB", "ATTDEF", "DIMENSION"}:
                continue
            txt = ""
            sname = "standard"
            if dt in {"TEXT", "ATTRIB", "ATTDEF"}:
                sname = str(ent.dxf.get("style", "standard") or "standard").casefold()
                txt = str(ent.dxf.get("text", "") or "")
            elif dt == "MTEXT":
                sname = str(ent.dxf.get("style", "standard") or "standard").casefold()
                txt = _MTEXT_ESCAPE_RE.sub("", ent.plain_text() or "")
            elif dt == "DIMENSION":
                txt = str(ent.dxf.get("text", "") or "")
                dimstyle_name = str(ent.dxf.get("dimstyle", "Standard") or "Standard")
                if dimstyle_name in doc.dimstyles:
                    ds = doc.dimstyles.get(dimstyle_name)
                    sname = str(ds.dxf.get("dimtxsty", "standard") or "standard").casefold()
            if txt:
                chars = {c for c in txt if c.isprintable() and not c.isspace()}
                by_style.setdefault(sname, set()).update(chars)
                all_chars.update(chars)
    by_style["*"] = all_chars
    return by_style


def build_auto_style_font_map_for_doc(
    doc: ezdxf.document.Drawing,
    *,
    shx_only: bool = False,
) -> dict[str, str]:
    """Build a verified style->TTF/TTC/OTF path mapping for styles in an open DXF document.

    When ``shx_only=True``, only styles referencing SHX/shape fonts (or empty built-in
    names like ``txt``) are mapped so missing explicit ``.ttf/.ttc/.otf`` references
    still fail loudly.
    """
    used_by_style = _collect_style_used_chars(doc)
    all_used = used_by_style.get("*", set())

    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    cjk_candidates = [
        win_fonts / "msyh.ttc",
        win_fonts / "Deng.ttf",
        win_fonts / "NotoSansSC-VF.ttf",
        win_fonts / "simhei.ttf",
        win_fonts / "simsun.ttc",
        win_fonts / "simfang.ttf",
        win_fonts / "cad-ci-unifont-16.0.04.otf",
        Path.home() / ".local" / "share" / "fonts" / "cad-ci-unifont-16.0.04.otf",
        Path.home() / ".fonts" / "cad-ci-unifont-16.0.04.otf",
        Path("/usr/local/share/fonts/cad-ci-unifont-16.0.04.otf"),
        Path("/usr/share/fonts/opentype/unifont/unifont.otf"),
        Path("/usr/share/fonts/truetype/unifont/unifont.ttf"),
        Path("/System/Library/Fonts/STHeiti Light.ttc"),
        Path("/System/Library/Fonts/STHeiti Medium.ttc"),
        Path("/System/Library/Fonts/Supplemental/Songti.ttc"),
        Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"),
    ]
    existing_cjk = [p.resolve() for p in cjk_candidates if p.is_file()]
    default_cjk = next(
        (p for p in existing_cjk if _font_covers_text(p, all_used)),
        existing_cjk[0] if existing_cjk else None,
    )
    default_latin = Path(findfont("DejaVu Sans")).resolve()

    mapping: dict[str, str] = {}
    for style in doc.styles:
        exact_name = str(style.dxf.name)
        sname = exact_name.casefold()
        style_chars = used_by_style.get(sname) or all_used
        requested = str(style.dxf.get("font", "")).strip()
        if shx_only and requested.lower().endswith((".ttf", ".ttc", ".otf")):
            continue
        chosen: Path | None = None
        if requested:
            req_name = Path(requested).name
            cand_p: Path | None = None
            if Path(requested).is_file() and req_name.lower().endswith((".ttf", ".ttc", ".otf")):
                cand_p = Path(requested).resolve()
            elif (win_fonts / req_name).is_file() and req_name.lower().endswith((".ttf", ".ttc", ".otf")):
                cand_p = (win_fonts / req_name).resolve()
            elif not req_name.lower().endswith((".ttf", ".ttc", ".otf")) and (win_fonts / f"{req_name}.ttf").is_file():
                cand_p = (win_fonts / f"{req_name}.ttf").resolve()
            if cand_p is not None and _font_covers_text(cand_p, style_chars):
                chosen = cand_p
        if chosen is None:
            if not style_chars or all(ord(ch) < 128 for ch in style_chars):
                chosen = default_latin if _font_covers_text(default_latin, style_chars) else (default_cjk or default_latin)
            else:
                chosen = next(
                    (p for p in existing_cjk if _font_covers_text(p, style_chars)),
                    default_cjk if default_cjk is not None else default_latin,
                )
        mapping[exact_name if shx_only else sname] = str(chosen)
    return mapping


def build_auto_style_font_map(dxf_path: Path) -> dict[str, str]:
    """Build a verified style->TTF/TTC path mapping for every STYLE in a DXF."""
    doc = ezdxf.readfile(dxf_path)
    return build_auto_style_font_map_for_doc(doc, shx_only=False)
