"""Automatic DXF STYLE -> verified local TTF/TTC/OTF font mapping."""

from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Sequence

import ezdxf
from fontTools.ttLib import TTFont
from matplotlib.font_manager import findfont

from .dxf_text import dxf_glyph_runs, dxf_glyph_text

if TYPE_CHECKING:
    from .models import ResolvedFont


def _read_font_codepoints(font_path_str: str) -> frozenset[int]:
    p = Path(font_path_str)
    if not p.is_file():
        return frozenset()
    cps: set[int] = set()
    try:
        # The preview renderer binds face 0. A union of TTC faces can claim
        # coverage for glyphs that the selected face cannot actually draw.
        with TTFont(p, lazy=True, fontNumber=0 if p.suffix.lower() == ".ttc" else -1) as tt:
            cps.update(cp for cp, name in (tt.getBestCmap() or {}).items() if name and name != ".notdef")
    except Exception:
        return frozenset()
    return frozenset(cps)


_cached_font_codepoints = lru_cache(maxsize=64)(_read_font_codepoints)


def _font_covers_text(font_path: Path, chars: set[str]) -> bool:
    if not chars:
        return font_path.is_file()
    cps = _cached_font_codepoints(str(font_path.resolve()))
    if not cps:
        return False
    return all(ord(ch) in cps for ch in chars if ch.isprintable() and not ch.isspace())


def _text_style_name(doc, entity) -> str:
    if entity.dxftype() == "DIMENSION":
        name = entity.dxf.get("dimstyle", "Standard") or "Standard"
        if name in doc.dimstyles:
            return str(doc.dimstyles.get(name).dxf.get("dimtxsty", "Standard") or "Standard")
        return "Standard"
    return str(entity.dxf.get("style", "Standard") or "Standard")


def _collect_style_used_chars(doc: ezdxf.document.Drawing) -> dict[str, set[str]]:
    by_style: dict[str, set[str]] = {}
    all_chars: set[str] = set()
    for block in doc.blocks:
        for ent in block:
            if not ent.is_alive:
                continue
            dt = ent.dxftype()
            if dt == "INSERT":
                for attrib in ent.attribs:
                    style = str(attrib.dxf.get("style", "standard") or "standard").casefold()
                    chars = {c for c in dxf_glyph_text(attrib) if c.isprintable() and not c.isspace()}
                    by_style.setdefault(style, set()).update(chars)
                    all_chars.update(chars)
                continue
            if dt not in {"TEXT", "MTEXT", "ATTRIB", "ATTDEF", "DIMENSION"}:
                continue
            txt = dxf_glyph_text(ent)
            sname = _text_style_name(doc, ent).casefold()
            if dt == "DIMENSION":
                # The measurement itself lives in the anonymous dimension block.
                txt = txt.replace("<>", "")
            if txt:
                chars = {c for c in txt if c.isprintable() and not c.isspace()}
                by_style.setdefault(sname, set()).update(chars)
                all_chars.update(chars)
    by_style["*"] = all_chars
    return by_style


_FONT_FILE_SUFFIXES = (".ttf", ".ttc", ".otf")

# AutoCAD double-byte CJK BigFont SHX stems (must be stored in `STYLE.dxf.bigfont`, NEVER alone in `STYLE.dxf.font`)
CJK_BIGFONT_STEMS: frozenset[str] = frozenset(
    {
        "gbcbig",
        "hztxt",
        "hzfs",
        "hzkt",
        "hzst",
        "hzht",
        "hzxy",
        "gbeitc",
        "chineset",
        "bigfont",
        "chin2",
        "hzdx",
        "whgdtxt",
        "whgtxt",
        "tssdchn",
        "dayuxp",
        "ht64f",
        "fs64f",
    }
)

# Common AutoCAD single-byte Latin/Engineering SHX stems used as the primary `STYLE.dxf.font` paired with a BigFont
SINGLE_BYTE_SHX_STEMS: frozenset[str] = frozenset(
    {
        "gbenor",
        "simplex",
        "txt",
        "romans",
        "romand",
        "isocp",
        "isocpeur",
        "italic",
        "italicc",
        "complex",
        "monotxt",
        "tssdeng",
    }
)


def _shx_basename(font_name: str | None) -> str:
    raw = str(font_name or "").strip()
    if not raw:
        return ""
    return PureWindowsPath(raw).name if "\\" in raw else Path(raw).name


def is_cjk_bigfont_shx(font_name: str | None) -> bool:
    """Return True if `font_name` refers to a double-byte AutoCAD CJK BigFont SHX (e.g. `gbcbig`, `hztxt.shx`)."""
    base = _shx_basename(font_name)
    if not base or base.lower().endswith(_FONT_FILE_SUFFIXES):
        return False
    stem = base[:-4] if base.lower().endswith(".shx") else base
    return stem.casefold() in CJK_BIGFONT_STEMS


def is_single_byte_shx(font_name: str | None) -> bool:
    """Return True if `font_name` is a single-byte SHX shape font suitable for `STYLE.dxf.font`."""
    base = _shx_basename(font_name)
    if not base or base.lower().endswith(_FONT_FILE_SUFFIXES) or is_cjk_bigfont_shx(base):
        return False
    if base.lower().endswith(".shx"):
        return True
    return base.casefold() in SINGLE_BYTE_SHX_STEMS


def _ensure_shx_suffix(font_name: str) -> str:
    base = _shx_basename(font_name)
    return base if base.lower().endswith(".shx") else f"{base}.shx"


def normalize_shx_font_pair(
    primary_font: str,
    *,
    candidate_fonts: Sequence[str] = (),
    default_single_byte_shx: str = "simplex.shx",
) -> tuple[str, str]:
    """Normalize `(font, bigfont)` for DXF `STYLE` records.

    When `primary_font` or any entry in `candidate_fonts` is a CJK BigFont SHX (`gbcbig`, `hztxt`, `gbeitc`,
    `chineset`, etc.), pairs a single-byte SHX primary font (preferring `gbenor.shx` / `simplex.shx` from
    `primary_font` + `candidate_fonts`, defaulting to `simplex.shx`) with `bigfont = "<bigfont>.shx"`.
    Explicit `.ttf/.ttc/.otf` font files are never paired with an SHX `bigfont` (`(primary_font, "")`).
    """
    raw_primary = str(primary_font or "").strip()
    if raw_primary and _shx_basename(raw_primary).lower().endswith(_FONT_FILE_SUFFIXES):
        return raw_primary, ""
    ordered = [f for f in (primary_font, *candidate_fonts) if str(f or "").strip()]
    bigfont_hit = next((f for f in ordered if is_cjk_bigfont_shx(f)), None)
    if bigfont_hit is None:
        return primary_font, ""
    paired_bigfont = _ensure_shx_suffix(bigfont_hit)
    if raw_primary and not is_cjk_bigfont_shx(raw_primary) and not is_single_byte_shx(raw_primary):
        return raw_primary, paired_bigfont
    single_hit = next((f for f in ordered if is_single_byte_shx(f)), None)
    paired_primary = _ensure_shx_suffix(single_hit) if single_hit is not None else _ensure_shx_suffix(default_single_byte_shx)
    return paired_primary, paired_bigfont


def resolved_font_style_pair(resolved: ResolvedFont | None) -> tuple[str, str, str] | None:
    """Extract `(dxf_font, dxf_bigfont, raw_primary)` from a `ResolvedFont`."""
    if resolved is None or resolved.primary is None:
        return None
    raw_primary = resolved.primary_path.name if resolved.primary_path is not None else resolved.primary
    candidates: list[str] = [run.font for run in resolved.resolved_runs if run.font]
    for idx, fb_name in enumerate(resolved.fallbacks):
        fb_path = resolved.fallback_paths[idx] if idx < len(resolved.fallback_paths) else None
        candidates.append(fb_path.name if fb_path is not None else fb_name)
    exp_font, exp_big = normalize_shx_font_pair(raw_primary, candidate_fonts=candidates)
    return exp_font, exp_big, raw_primary


def dxf_style_matches_font_pair(
    style: object,
    expected_font: str,
    expected_bigfont: str,
    *,
    allow_unpaired_raw: str | None = None,
    exact_font_case: bool = False,
) -> bool:
    """Check whether a DXF `STYLE` table entry matches `(expected_font, expected_bigfont)`."""
    actual_font = str(getattr(style, "dxf").get("font", "") or "")
    actual_big = str(getattr(style, "dxf").get("bigfont", "") or "").strip()
    if not expected_bigfont:
        font_ok = (
            actual_font == expected_font
            if exact_font_case
            else actual_font.casefold() == expected_font.casefold()
        )
        return font_ok and actual_big == ""
    if actual_big.casefold() == expected_bigfont.casefold():
        if is_single_byte_shx(expected_font):
            if actual_font.casefold() == expected_font.casefold() or is_single_byte_shx(actual_font):
                return True
        else:
            font_ok = (
                actual_font == expected_font
                if exact_font_case
                else actual_font.casefold() == expected_font.casefold()
            )
            if font_ok:
                return True
    if allow_unpaired_raw and actual_big == "" and actual_font.casefold() in {
        allow_unpaired_raw.casefold(),
        f"{allow_unpaired_raw}.shx".casefold(),
    }:
        return True
    return False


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
    from .bundled_font import FONT_FILENAME, bundled_font_path
    # The reserved bundle name can never resolve to a duplicate system font.
    requested_basename = PureWindowsPath(raw).name if "\\" in raw else Path(raw).name
    if requested_basename.casefold() == FONT_FILENAME.casefold():
        return bundled_font_path()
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


def _referenced_labels(doc):
    """Follow layout references without creating virtual entities in a shared DXF."""
    todo = list(doc.layouts)
    seen = set()
    hidden = {layer.dxf.name.casefold() for layer in doc.layers if layer.is_off() or layer.is_frozen()}
    while todo:
        block = todo.pop()
        if block.block_record_handle in seen:
            continue
        seen.add(block.block_record_handle)
        for ent in block:
            kind = ent.dxftype()
            if kind not in {"INSERT", "DIMENSION", "TEXT", "MTEXT", "ATTRIB", "ATTDEF"}:
                continue
            if not ent.is_alive or ent.dxf.layer.casefold() in hidden or ent.dxf.get("invisible", 0):
                continue
            if kind == "INSERT":
                for attr in ent.attribs:
                    if not attr.is_invisible and not attr.dxf.get("invisible", 0) and attr.dxf.layer.casefold() not in hidden:
                        yield attr
                child = doc.blocks.get(ent.dxf.name)
                if child is not None:
                    todo.append(child)
            elif kind == "DIMENSION":
                geometry = doc.blocks.get(ent.dxf.get("geometry", ""))
                if geometry is not None:
                    todo.append(geometry)
                else:
                    yield ent
            else:
                if kind == "ATTDEF" and not ent.is_const:
                    continue
                if not getattr(ent, "is_invisible", False):
                    yield ent


def inspect_glyph_coverage(doc: ezdxf.document.Drawing) -> dict[str, list[dict]]:
    """Check original STYLE face-0 cmap coverage only, never bind a substitute.

    This opt-in evidence does not claim a successful render or native SHX
    verification. Read each font afresh once per inspection to avoid stale
    path-only cache hits after local font changes.
    """
    used = {}
    pending, findings, observations = [], [], []
    for entity in _referenced_labels(doc):
        name = _text_style_name(doc, entity)
        if entity.dxftype() == "DIMENSION":
            override = entity.dxf.get("text", "") or ""
            if not override or "<>" in override:
                pending.append({"code": "dimension_glyphs_unverified", "handle": entity.dxf.handle, "style": name})
        for inline, text in dxf_glyph_runs(entity):
            if entity.dxftype() == "DIMENSION":
                text = text.replace("<>", "")
            chars = {c for c in text if c.isprintable() and not c.isspace()}
            if not chars:
                continue
            required, handles = used.setdefault((name.casefold(), inline), (set(), []))
            required.update(chars)
            if len(handles) < 10 and entity.dxf.handle not in handles:
                handles.append(entity.dxf.handle)

    cmaps = {}
    for (name, inline), (chars, handles) in used.items():
        style = doc.styles.get(name) if name in doc.styles else None
        source = str(style.dxf.get("font", "") or "").strip() if style else ""
        bigfont = str(style.dxf.get("bigfont", "") or "").strip() if style else ""
        row = {"style": style.dxf.name if style else name, "source_font": source,
               "bigfont": bigfont, "characters": "".join(sorted(chars)), "sample_handles": handles}
        if inline:
            row.update(inline_family=inline.family, inline_style=inline.style)
            status = "inline_font_unverified"
        elif bigfont or is_single_byte_shx(source) or is_cjk_bigfont_shx(source):
            status = "shx_glyphs_unverified"
        else:
            # Never probe paths supplied by a drawing, including UNC shares.
            # A trusted basename match cannot prove an external source path.
            basename = _shx_basename(source)
            path = resolve_trusted_requested_font(basename) if basename and ":" not in basename else None
            if path is None:
                status = "font_unavailable"
            elif source != basename and Path(source) != path:
                row["candidate_font"] = str(path)
                status = "font_substitution_required"
            else:
                row["path"] = str(path)
                if path not in cmaps:
                    cmaps[path] = _read_font_codepoints(str(path))
                cmap = cmaps[path]
                if not cmap:
                    status = "font_cmap_unavailable"
                elif missing := sorted(c for c in chars if ord(c) not in cmap):
                    row.update(missing_characters="".join(missing),
                               missing_codepoints=[f"U+{ord(c):04X}" for c in missing])
                    status = "missing_glyphs"
                else:
                    status = "covered"
        row["status"] = status
        observations.append(row)
        if status != "covered":
            bucket = findings if status == "missing_glyphs" else pending
            bucket.append({"code": status, **row})
    return {"observations": observations, "findings": findings, "pending": pending}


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
    return _style_map_for_chars(doc, _collect_style_used_chars(doc), shx_only=shx_only)


def _style_map_for_chars(
    doc: ezdxf.document.Drawing, used_by_style: dict[str, set[str]], *, shx_only: bool,
) -> dict[str, str]:
    all_used = used_by_style.get("*", set())

    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    cjk_candidates = [
        win_fonts / "msyh.ttc",
        win_fonts / "Deng.ttf",
        win_fonts / "NotoSansSC-VF.ttf",
        win_fonts / "simhei.ttf",
        win_fonts / "simsun.ttc",
        win_fonts / "simfang.ttf",
        win_fonts / "ARIALUNI.ttf",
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
    from .bundled_font import bundled_font_path
    private_font = bundled_font_path()
    if private_font is not None:
        cjk_candidates.append(private_font)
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
        bigfont_req = str(style.dxf.get("bigfont", "")).strip()
        has_cjk_bigfont = is_cjk_bigfont_shx(bigfont_req) or is_cjk_bigfont_shx(requested)
        if shx_only and _shx_basename(requested).lower().endswith(_FONT_FILE_SUFFIXES):
            continue
        chosen: Path | None = None
        if requested and not is_cjk_bigfont_shx(requested):
            cand_p = resolve_trusted_requested_font(requested)
            if cand_p is not None and _font_covers_text(cand_p, style_chars):
                chosen = cand_p
        if chosen is None:
            if not has_cjk_bigfont and (not style_chars or all(ord(ch) < 128 for ch in style_chars)):
                chosen = default_latin if _font_covers_text(default_latin, style_chars) else (default_cjk or default_latin)
            else:
                chosen = next(
                    (p for p in existing_cjk if _font_covers_text(p, style_chars)),
                    default_latin if _font_covers_text(default_latin, style_chars) else (default_cjk or default_latin),
                )
        mapping[exact_name if shx_only else sname] = str(chosen)
    return mapping


def verified_style_replacements(
    doc: ezdxf.document.Drawing, names: Sequence[str] | None = None, *,
    include_declared: bool = False,
) -> dict[str, tuple[Path, str]]:
    """Return full-coverage local fonts for used non-ASCII styles.

    By default return only substitutions, preserving generated STYLE behavior.
    A renderer can request the verified declared fonts too: their presence on
    disk does not establish that its separate font cache resolves them. Never
    edit the document.
    """
    allowed = None if names is None else {name.casefold() for name in names}
    used = _collect_style_used_chars(doc)
    choices: dict[str, str] | None = None
    result: dict[str, tuple[Path, str]] = {}
    for style in doc.styles:
        name = str(style.dxf.name)
        key = name.casefold()
        if allowed is not None and key not in allowed:
            continue
        chars = used.get(key, set())
        if not any(ord(ch) > 127 for ch in chars):
            continue
        requested = resolve_trusted_requested_font(style.dxf.get("font", ""))
        if requested and _font_covers_text(requested, chars):
            if include_declared:
                result[name] = (requested, "".join(sorted(chars)))
            continue
        if choices is None:
            choices = _style_map_for_chars(doc, used, shx_only=False)
        if key not in choices:
            continue
        candidate = Path(choices[key]).resolve()
        if _font_covers_text(candidate, chars):
            result[name] = (candidate, "".join(sorted(chars)))
    return result


def apply_generated_style_fonts(doc: ezdxf.document.Drawing, names: Sequence[str]) -> None:
    """Bind generator-owned defaults after all block, dimension and annotation text is known."""
    for name, (font, _) in verified_style_replacements(doc, names).items():
        doc.styles.get(name).dxf.font = font.name


def build_auto_style_font_map(dxf_path: Path) -> dict[str, str]:
    """Build a verified style->TTF/TTC path mapping for every STYLE in a DXF."""
    from cad_skill_core.dxf_safety import read_dxf_readonly_cached

    doc = read_dxf_readonly_cached(dxf_path)
    return build_auto_style_font_map_for_doc(doc, shx_only=False)
