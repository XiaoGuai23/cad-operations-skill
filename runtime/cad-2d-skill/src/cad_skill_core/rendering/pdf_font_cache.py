"""Bounded per-process TrueType subsets for Matplotlib's Unicode Type 42 PDF writer.

Repeated plots with the same set of glyphs can reuse the font program. Geometry,
positions, text order, the PDF streams and the independent checks are always rebuilt.
Calls run under the plotter's font render lock.
"""
from __future__ import annotations

import atexit
from hashlib import sha256
import os
from pathlib import Path
import struct
import sys
import tempfile
from typing import Any

from cad_skill_core._file_image import FileImage
from cad_skill_core.revision.common import sha256_file

_SUBSETS: dict[tuple[str, str, bool], tuple[Path, str]] = {}
_MAX_SUBSETS = 8
_MAX_FONT_BYTES = 2 * 1024 * 1024
_registered: FileImage | None = None


def remember_registered_face(face: Any) -> None:
    """Keep one reference to immutable bytes already retained by ReportLab."""
    global _registered
    data = getattr(face, "_ttf_data", None)
    filename = getattr(face, "filename", None)
    if (type(data) is bytes and 1024**2 <= len(data) <= 32 * 1024**2
            and isinstance(filename, (str, Path))):
        _registered = FileImage(Path(filename), data)


def font_file_digest(path: Path) -> str:
    image = _registered
    if image is not None and image.path == path:
        with path.open("rb", buffering=0) as src:
            return image.current_digest(src)
    return sha256_file(path)


def _release_subset(path: Path, pid: int, digest: str) -> None:
    if os.getpid() != pid:
        return
    for attempt in range(2):
        try:
            if path.is_symlink() or sha256_file(path) != digest:
                return
        except OSError:
            # A failed integrity check never authorizes cleanup.
            return
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            # FreeType may still hold the TTF open on Windows at shutdown.
            # Only release existing handles, then verify again before retrying.
            if os.name != "nt" or attempt:
                return
            manager = sys.modules.get("matplotlib.font_manager")
            clear = getattr(getattr(manager, "_get_font", None), "cache_clear", None)
            if clear is None:
                return
            clear()
        except OSError:
            return


def private_font_file(data: bytes) -> tuple[Path, str]:
    """Publish a closed, uniquely created file to this process's font cache."""
    digest = sha256(data).hexdigest()
    suffix = ".otf" if data.startswith(b"OTTO") else ".ttf"
    with tempfile.NamedTemporaryFile(prefix="cad-glyphs-", suffix=suffix, delete=False) as sink:
        path = Path(sink.name)
        atexit.register(_release_subset, path, os.getpid(), digest)
        sink.write(data)
    return path, digest


class _GlyphNames:
    """Collect component references while fontTools expands a static glyph."""

    # fontTools 4.69 also accepts extended GLYF data. Our reader only
    # extracts classic glyf outlines with 16-bit component references.
    extended = False

    def __init__(self, count: int) -> None:
        self.count = count
        # Include the recommended TrueType glyphs, as Matplotlib does.
        self.names = {0: ".notdef", 1: "g1", 2: "g2", 3: "g3"}
        self.pending = list(self.names)

    def getGlyphName(self, index: int) -> str:
        if not 0 <= index < self.count:
            raise ValueError("Unsupported glyph reference")
        if index not in self.names:
            if len(self.names) >= 4096:
                raise ValueError("Excessive number of component glyphs")
            self.names[index] = f"g{index}"
            self.pending.append(index)
        return self.names[index]


def _sparse_truetype(face: Any, characters: str) -> bytes | None:
    """Read only the needed outlines in large static TrueType fonts.

    The Type 42 batch writer positions text itself and looks up Unicode glyphs
    directly. Preserve the original outlines, hint programs and advances for
    those codepoints and all composite dependencies. Matplotlib still performs
    the final subset, encoding and PDF embedding.
    """
    from fontTools.fontBuilder import FontBuilder
    from fontTools.ttLib import TTFont
    from fontTools.ttLib.tables._g_l_y_f import Glyph
    from matplotlib.backends import _backend_pdf_ps
    from matplotlib.ft2font import FT2Font

    if face.num_glyphs < 4096 or len(characters) > 512:
        return None
    with TTFont(str(face.fname), lazy=True, recalcTimestamp=False) as src:
        if src["OS/2"].fsType & 0x302:
            raise PermissionError("This TrueType font disallows unrestricted outline subsetting")
        if (
            "glyf" not in src or src["post"].formatType != 3.0
            or any(tag in src for tag in (
                "GLYF", "CFF ", "CFF2", "VARC", "fvar", "COLR", "SVG ", "sbix", "CBDT",
            ))
            or src["maxp"].numGlyphs != face.num_glyphs
        ):
            return None
        names = _GlyphNames(face.num_glyphs)
        # A cached Matplotlib face can outlive a file replacement. Resolve
        # Unicode indices from the same open file as the outlines and advances.
        stream = src.reader.file
        current = FT2Font(stream)
        charmap = {ord(c): names.getGlyphName(current.get_char_index(ord(c))) for c in characters}
        if ".notdef" in charmap.values():
            return None
        offsets = src["loca"].locations
        table = src.reader.tables["glyf"]
        hmtx = src.getTableData("hmtx")
        count = src["hhea"].numberOfHMetrics
        if not 0 < count <= face.num_glyphs:
            return None
        glyphs, metrics = {}, {}
        while names.pending:
            i = names.pending.pop()
            start, end = offsets[i:i + 2]
            if not 0 <= start <= end <= table.length:
                return None
            stream.seek(table.offset + start)
            data = stream.read(end - start)
            if len(data) != end - start:
                return None
            glyph = Glyph(data)
            glyph.expand(names)
            name = names.names[i]
            glyphs[name] = glyph
            # After numberOfHMetrics the advance repeats for each extra bearing.
            if i < count:
                metrics[name] = struct.unpack_from(">Hh", hmtx, 4 * i)
            else:
                advance = struct.unpack_from(">H", hmtx, 4 * (count - 1))[0]
                bearing = struct.unpack_from(">h", hmtx, 4 * count + 2 * (i - count))[0]
                metrics[name] = (advance, bearing)
        builder = FontBuilder(src["head"].unitsPerEm)
        for tag in ("head", "maxp", "OS/2", "hhea", "name", "post", "fpgm", "prep", "cvt ", "gasp"):
            if tag in src:
                builder.font[tag] = src[tag]
        builder.setupGlyphOrder([names.names[i] for i in sorted(names.names)])
        builder.setupGlyf(glyphs)
        builder.setupHorizontalMetrics(metrics)
        builder.setupCharacterMap(charmap)
        return _backend_pdf_ps.font_as_file(builder.font).getvalue()


def subset_for_batch(
    face: Any, characters: str, *, verified_font: tuple[Path, str] | None = None
) -> Any:
    """Use a verified reduced font if available, or let Matplotlib embed the original."""
    from matplotlib import font_manager
    from matplotlib.backends import _backend_pdf_ps

    src = Path(face.fname)
    if src.suffix.lower() != ".ttf" or len(characters) > 2048 or not characters:
        return face
    # The per-file cache and sparse reader describe single-face fonts only.
    if getattr(face, "face_index", 0) != 0 or getattr(face, "num_faces", 1) != 1:
        return face
    try:
        # Only a private, content-bound plot can opt into sparse extraction.
        # Direct exports and caller-owned drawings use the backend's normal
        # subsetter. In either case verify the source again before publication.
        bound = verified_font if verified_font and verified_font[0] == src else None
        key = (bound[1] if bound else sha256_file(src), characters, bound is not None)
        cached = _SUBSETS.get(key)
        if cached is not None:
            path, digest = cached
            if bound and font_file_digest(src) != key[0]:
                return face
            if path.is_symlink() or sha256_file(path) != digest:
                return face
        else:
            if len(_SUBSETS) >= _MAX_SUBSETS:
                return face
            try:
                data = _sparse_truetype(face, characters) if bound else None
            except PermissionError:
                return face
            except Exception:
                # Fall back for unsupported fontTools versions and font layouts.
                data = None
            if data is None:
                from fontTools.ttLib import TTFont
                from matplotlib.ft2font import FT2Font

                with TTFont(str(src), lazy=True) as original:
                    if "OS/2" in original and original["OS/2"].fsType & 0x302:
                        return face
                    # A cached face can predate a file replacement. Resolve
                    # glyphs from this file and reject incomplete subsets.
                    current = FT2Font(original.reader.file)
                    glyphs = {current.get_char_index(ord(c)) for c in characters}
                    if 0 in glyphs:
                        return face
                if hasattr(_backend_pdf_ps, "SubsetResults"):
                    # Matplotlib 3.11 consumes a FontPath and glyph IDs.
                    font_path = font_manager.FontPath(str(src), 0)
                    with _backend_pdf_ps.get_glyphs_subset(font_path, glyphs) as subset:
                        data = _backend_pdf_ps.font_as_file(subset.font).getvalue()
                else:
                    with _backend_pdf_ps.get_glyphs_subset(str(src), characters) as subset:
                        data = _backend_pdf_ps.font_as_file(subset).getvalue()
            if len(data) > _MAX_FONT_BYTES or font_file_digest(src) != key[0]:
                return face
            path, digest = private_font_file(data)
        subset_face = font_manager.get_font(str(path))
        if all(subset_face.get_char_index(ord(c)) for c in characters):
            if cached is None:
                _SUBSETS[key] = (path, digest)
            return subset_face
    except Exception:
        # Subsetting is optional. Preserve the normal backend on unsupported versions,
        # nonstandard font tables, or filesystems without a writable temp directory.
        pass
    return face
