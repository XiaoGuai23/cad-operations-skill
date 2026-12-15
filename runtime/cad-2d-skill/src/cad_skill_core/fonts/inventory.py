"""Deterministic discovery of locally installed AutoCAD and Windows fonts."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import logging
import os
from pathlib import Path
import stat
import struct
import threading
from typing import Sequence

from fontTools.ttLib import TTFont, TTLibError

from .models import FontFace, FontInventory


logging.getLogger("fontTools").setLevel(logging.ERROR)

_FONT_SUFFIXES = {".otf", ".shx", ".ttc", ".ttf"}
_DEFAULT_TTFONT = TTFont
_FontKey = tuple[str, int, int]
_FONT_FACE_CACHE: dict[_FontKey, FontFace | None] = {}
_FONT_CMAP_CACHE: dict[_FontKey, frozenset[str]] = {}
_FONT_FACE_CACHE_LOCK = threading.Lock()


class _LazyFontFace(FontFace):
    """`FontFace` subclass that defers expensive `cmap` table decompilation until first `.cmap` access."""

    __slots__ = ("_cmap_loader", "_resolved_cmap")

    def __init__(
        self,
        name: str,
        path: Path | None,
        format: str,
        cmap_loader: Callable[[], frozenset[str]],
    ) -> None:
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "path", path)
        object.__setattr__(self, "format", format)
        object.__setattr__(self, "_cmap_loader", cmap_loader)
        object.__setattr__(self, "_resolved_cmap", None)

    @property
    def cmap(self) -> frozenset[str]:  # type: ignore[override]
        loaded = self._resolved_cmap
        if loaded is None:
            loaded = self._cmap_loader()
            object.__setattr__(self, "_resolved_cmap", loaded)
        return loaded

    def __eq__(self, other: object) -> bool:
        if isinstance(other, FontFace):
            return (self.name, self.path, self.format, self.cmap) == (
                other.name,
                other.path,
                other.format,
                other.cmap,
            )
        return NotImplemented

    def __hash__(self) -> int:
        return hash((self.name, self.path, self.format, self.cmap))

    def __repr__(self) -> str:
        return (
            f"FontFace(name={self.name!r}, path={self.path!r}, "
            f"format={self.format!r}, cmap={self.cmap!r})"
        )


def build_font_search_roots(
    *,
    autocad_roots: Sequence[Path] = (),
    windows_roots: Sequence[Path] = (),
    include_system_roots: bool = False,
) -> tuple[Path, ...]:
    """Validate configured roots and return AutoCAD locations before OS font roots.

    The separate parameters make precedence a package contract rather than a
    convention imposed on every caller. Paths may be absent on a given machine;
    discovery safely ignores absent roots so configuration remains portable.
    """

    sys_roots: tuple[Path, ...] = ()
    if include_system_roots:
        sys_roots = (
            Path("/System/Library/Fonts"),
            Path("/System/Library/Fonts/Supplemental"),
            Path("/Library/Fonts"),
            Path.home() / "Library" / "Fonts",
            Path("/usr/share/fonts"),
            Path("/usr/local/share/fonts"),
            Path.home() / ".local" / "share" / "fonts",
        )
    roots = tuple(autocad_roots) + tuple(windows_roots) + sys_roots
    if any(not isinstance(root, Path) for root in roots):
        raise TypeError("font search roots must be pathlib.Path instances")
    return roots


def discover_fonts(search_roots: Sequence[Path]) -> FontInventory:
    """Discover fonts in root order, keeping AutoCAD roots ahead of Windows.

    Callers pass configured AutoCAD roots before the Windows Fonts directory.
    A duplicate family from a later root is ignored, so the order is stable and
    licenses remain local to the machine rather than copied into this package.
    """

    faces: list[FontFace] = []
    seen_names: set[str] = set()
    for root in search_roots:
        files = _font_candidates(root)
        # Opening many newly installed files on Windows can dominate discovery.
        # map yields in path order even when later names arrive first. Keep
        # duplicate selection single-threaded and cmap loading demand-driven.
        if os.name == "nt" and len(files) >= 16 and TTFont is _DEFAULT_TTFONT:
            with ThreadPoolExecutor(max_workers=16) as pool:
                candidates = tuple(pool.map(_read_font_cached, files))
        else:
            candidates = map(_read_font_cached, files)
        for face in candidates:
            if face is None or face.name.casefold() in seen_names:
                continue
            seen_names.add(face.name.casefold())
            faces.append(face)
    return FontInventory(tuple(faces))


def _font_candidates(root: Path) -> list[tuple[Path, _FontKey]]:
    """Reuse directory-entry metadata and resolve each ordinary parent once."""
    files: list[tuple[Path, _FontKey]] = []
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            canonical = directory.resolve()
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
                            continue
                        if os.path.splitext(entry.name)[1].casefold() not in _FONT_SUFFIXES or not entry.is_file():
                            continue
                        path = Path(entry.path)
                        metadata = entry.stat()
                        # A link can point outside the canonical parent.
                        reparse = getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        resolved = path.resolve() if entry.is_symlink() or reparse else canonical / entry.name
                        files.append((path, (str(resolved), metadata.st_size, metadata.st_mtime_ns)))
                    except OSError:
                        continue
        except OSError:
            continue
    # Every path has the same root prefix. Keep global relative-path order
    # even when a directory sorts between two files at the previous level.
    files.sort(key=lambda item: (str(item[0]).casefold(), str(item[0])))
    return files


def _fast_sfnt_family_name(path: Path, extension: str) -> tuple[bool, str | None]:
    """Read SFNT header + `name` table directly without constructing `TTFont` or decompiling `cmap`.

    Returns `(valid_sfnt_with_cmap, resolved_family_name_or_None_if_fallback_needed)`.
    """
    try:
        with path.open("rb") as stream:
            head = stream.read(12)
            if len(head) < 12:
                return False, None
            magic = head[:4]
            if magic == b"ttcf":
                ttc_rest = stream.read(4)
                if len(ttc_rest) < 4:
                    return False, None
                num_fonts = struct.unpack(">I", head[8:12])[0]
                if num_fonts < 1:
                    return False, None
                sfnt_offset = struct.unpack(">I", ttc_rest)[0]
                stream.seek(sfnt_offset)
                head = stream.read(12)
                if len(head) < 12:
                    return False, None
                magic = head[:4]
            if magic not in (b"\x00\x01\x00\x00", b"OTTO", b"true", b"typ1"):
                return False, None
            num_tables = struct.unpack(">H", head[4:6])[0]
            if num_tables == 0 or num_tables > 256:
                return False, None
            dir_bytes = stream.read(num_tables * 16)
            if len(dir_bytes) < num_tables * 16:
                return False, None
            name_off = -1
            name_len = 0
            has_cmap = False
            for idx in range(num_tables):
                base = idx * 16
                tag = dir_bytes[base : base + 4]
                if tag == b"cmap":
                    has_cmap = True
                elif tag == b"name":
                    name_off, name_len = struct.unpack(">II", dir_bytes[base + 8 : base + 16])
            if not has_cmap or name_off < 0 or name_len < 6 or name_len > 2_000_000:
                return False, None
            stream.seek(name_off)
            nbuf = stream.read(name_len)
            if len(nbuf) < 6:
                return False, None
            _fmt, count, str_offset = struct.unpack(">HHH", nbuf[:6])
            if 6 + count * 12 > len(nbuf):
                return True, None
            records_by_id: dict[int, list[tuple[int, int, bytes]]] = {16: [], 1: []}
            for idx in range(count):
                rbase = 6 + idx * 12
                pid, peid, _lang, nid, slen, soff = struct.unpack(">HHHHHH", nbuf[rbase : rbase + 12])
                if nid not in (16, 1):
                    continue
                s0 = str_offset + soff
                s1 = s0 + slen
                if s1 > len(nbuf):
                    continue
                records_by_id[nid].append((pid, peid, nbuf[s0:s1]))
            for nid in (16, 1):
                recs = records_by_id[nid]
                if not recs:
                    continue
                for pid, peid, raw_s in recs:
                    if pid in (0, 3) and (len(raw_s) % 2 == 0):
                        try:
                            val = raw_s.decode("utf-16-be").strip()
                        except UnicodeDecodeError:
                            continue
                        if val:
                            return True, val
                    elif pid == 1 and peid == 0 and all(b < 128 for b in raw_s):
                        val = raw_s.decode("ascii").strip()
                        if val:
                            return True, val
                return True, None
            return True, path.stem
    except OSError:
        return False, None


def _load_cmap_for_path(path: Path, key: _FontKey | None = None) -> frozenset[str]:
    if key is not None and TTFont is _DEFAULT_TTFONT:
        with _FONT_FACE_CACHE_LOCK:
            cached = _FONT_CMAP_CACHE.get(key)
        if cached is not None:
            return cached
    extension = path.suffix.casefold()
    try:
        with path.open("rb") as stream:
            with TTFont(
                stream,
                lazy=True,
                fontNumber=0 if extension == ".ttc" else -1,
            ) as font:
                resolved = frozenset(
                    chr(codepoint)
                    for table in font["cmap"].tables
                    if table.isUnicode()
                    for codepoint in table.cmap
                )
    except (OSError, TTLibError, KeyError):
        resolved = frozenset()
    if key is not None and TTFont is _DEFAULT_TTFONT:
        with _FONT_FACE_CACHE_LOCK:
            if len(_FONT_CMAP_CACHE) >= 4096:
                _FONT_CMAP_CACHE.clear()
            _FONT_CMAP_CACHE[key] = resolved
    return resolved


def _read_font_cached(candidate: tuple[Path, _FontKey]) -> FontFace | None:
    path, key = candidate
    if TTFont is not _DEFAULT_TTFONT:
        return _read_font(path)
    with _FONT_FACE_CACHE_LOCK:
        if key in _FONT_FACE_CACHE:
            return _FONT_FACE_CACHE[key]
    face = _read_font_lazy(path, key)
    with _FONT_FACE_CACHE_LOCK:
        if len(_FONT_FACE_CACHE) >= 4096:
            _FONT_FACE_CACHE.clear()
        _FONT_FACE_CACHE[key] = face
    return face


def _read_font_lazy(path: Path, key: _FontKey | None = None) -> FontFace | None:
    extension = path.suffix.casefold()
    if extension == ".shx":
        return FontFace(name=path.stem, path=path, format="shx")
    family_name: str | None = None
    if TTFont is _DEFAULT_TTFONT:
        valid_sfnt, fast_name = _fast_sfnt_family_name(path, extension)
        if not valid_sfnt:
            return None
        family_name = fast_name
    if family_name is None:
        try:
            with path.open("rb") as stream:
                with TTFont(
                    stream,
                    lazy=True,
                    fontNumber=0 if extension == ".ttc" else -1,
                ) as font:
                    if "cmap" not in font:
                        return None
                    family_name = _font_name(font, path)
        except (OSError, TTLibError, KeyError):
            return None
    return _LazyFontFace(
        name=family_name,
        path=path,
        format=extension.removeprefix("."),
        cmap_loader=lambda p=path, k=key: _load_cmap_for_path(p, k),
    )


def _read_font(path: Path) -> FontFace | None:
    extension = path.suffix.casefold()
    if extension == ".shx":
        # SHX is an AutoCAD shape format. It has no Unicode cmap we can
        # truthfully inspect, so its later selection requires render checking.
        return FontFace(name=path.stem, path=path, format="shx")
    try:
        # Own the stream so it is closed even when FontTools raises partway
        # through TTFont construction (before its context manager exists).
        with path.open("rb") as stream:
            with TTFont(
                stream,
                lazy=True,
                fontNumber=0 if extension == ".ttc" else -1,
            ) as font:
                if "cmap" not in font:
                    return None
                name = _font_name(font, path)
                if TTFont is not _DEFAULT_TTFONT:
                    return FontFace(
                        name=name,
                        path=path,
                        format=extension.removeprefix("."),
                        cmap=frozenset(
                            chr(codepoint)
                            for table in font["cmap"].tables
                            if table.isUnicode()
                            for codepoint in table.cmap
                        ),
                    )
                return _LazyFontFace(
                    name=name,
                    path=path,
                    format=extension.removeprefix("."),
                    cmap_loader=lambda p=path: _load_cmap_for_path(p, None),
                )
    except (OSError, TTLibError, KeyError):
        return None


def _font_name(font: TTFont, path: Path) -> str:
    names = font["name"].names
    for name_id in (16, 1):
        for record in names:
            if record.nameID == name_id:
                try:
                    value = record.toUnicode().strip()
                except UnicodeError:
                    continue
                if value:
                    return value
    return path.stem
