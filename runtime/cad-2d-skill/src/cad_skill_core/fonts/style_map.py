"""Automatic DXF STYLE -> verified local TTF/TTC/OTF font mapping."""

from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path, PureWindowsPath
import re
from typing import Sequence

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


_FONT_FILE_SUFFIXES = (".ttf", ".ttc", ".otf")


def trusted_font_roots() -> tuple[Path, ...]:
    """Return trusted local OS and bundled matplotlib font directories."""
    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    roots: list[Path] = [win_fonts]
    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if local_appdata:
        roots.append(Path(local_appdata) / "Microsoft" / "Windows" / "Fonts")
    roots.extend(
        (
            Path("/System/Library/Fonts"),
            Path("/System/Library/Fonts/Supplemental"),
            Path("/Library/Fonts"),
            Path.home() / "Library" / "Fonts",
            Path.home() / ".local" / "share" / "fonts",
            Path.home() / ".fonts",
            Path("/usr/local/share/fonts"),
            Path("/usr/share/fonts"),
            Path("/usr/share/fonts/opentype/unifont"),
            Path("/usr/share/fonts/truetype/unifont"),
            Path("/usr/share/fonts/opentype/noto"),
            Path("/usr/share/fonts/truetype/wqy"),
        )
    )
    try:
        roots.append(Path(findfont("DejaVu Sans")).resolve().parent)
    except Exception:
        pass
    return tuple(roots)


def resolve_trusted_requested_font(
    requested: str,
    *,
    extra_roots: Sequence[Path] = (),
) -> Path | None:
    """Resolve a DXF STYLE font reference strictly within trusted font directories.

    Arbitrary host paths outside trusted font directories are never probed directly;
    instead only their basename is searched inside trusted font roots.
    """
    raw = str(requested or "").strip()
    if not raw:
        return None
    resolved_roots: list[Path] = []
    for root in (*extra_roots, *trusted_font_roots()):
        try:
            if root.is_dir():
                r_res = root.resolve()
                if r_res not in resolved_roots:
                    resolved_roots.append(r_res)
        except OSError:
            continue

    if "/" in raw or "\\" in raw:
        if not ("\\" in raw and os.name != "nt"):
            try:
                cand_direct = Path(raw).expanduser().resolve(strict=False)
            except (OSError, RuntimeError, ValueError):
                cand_direct = None
            if (
                cand_direct is not None
                and cand_direct.suffix.lower() in _FONT_FILE_SUFFIXES
                and any(cand_direct.is_relative_to(root) for root in resolved_roots)
                and cand_direct.is_file()
            ):
                return cand_direct

    req_name = PureWindowsPath(raw).name if "\\" in raw else Path(raw).name
    if not req_name or req_name in {".", ".."}:
        return None
    candidate_names = (
        (req_name,)
        if req_name.lower().endswith(_FONT_FILE_SUFFIXES)
        else (f"{req_name}.ttf", f"{req_name}.ttc", f"{req_name}.otf")
    )
    for root in resolved_roots:
        for cname in candidate_names:
            try:
                cand = (root / cname).resolve(strict=False)
                if cand.is_relative_to(root) and cand.is_file():
                    return cand
            except OSError:
                continue
    return None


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
            cand_p = resolve_trusted_requested_font(requested)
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
