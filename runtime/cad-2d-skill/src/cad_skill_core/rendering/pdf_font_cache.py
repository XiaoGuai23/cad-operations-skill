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
import tempfile
from typing import Any

from cad_skill_core.revision.common import sha256_file

_SUBSETS: dict[tuple[str, str], tuple[Path, str]] = {}
_MAX_SUBSETS = 8
_MAX_FONT_BYTES = 2 * 1024 * 1024


def _release_subset(path: Path, pid: int) -> None:
    if os.getpid() != pid:
        return
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        # Windows keeps the TTF open while FreeType holds its face. Release those
        # process-local handles at interpreter shutdown, never between plotting jobs.
        if os.name == "nt":
            from matplotlib import font_manager
            clear = getattr(getattr(font_manager, "_get_font", None), "cache_clear", None)
            if clear is not None:
                clear()
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def subset_for_batch(face: Any, characters: str) -> Any:
    """Use a verified reduced font if available, or let Matplotlib embed the original."""
    from matplotlib import font_manager
    from matplotlib.backends import _backend_pdf_ps

    src = Path(face.fname)
    if src.suffix.lower() != ".ttf" or len(characters) > 2048 or not characters:
        return face
    try:
        key = (sha256_file(src), characters)
        cached = _SUBSETS.get(key)
        if cached is not None:
            path, digest = cached
            if path.is_symlink() or sha256_file(path) != digest:
                return face
        else:
            if len(_SUBSETS) >= _MAX_SUBSETS:
                return face
            with _backend_pdf_ps.get_glyphs_subset(str(src), characters) as subset:
                data = _backend_pdf_ps.font_as_file(subset).getvalue()
            if len(data) > _MAX_FONT_BYTES or sha256_file(src) != key[0]:
                return face
            with tempfile.NamedTemporaryFile(prefix="cad-glyphs-", suffix=".ttf", delete=False) as sink:
                path = Path(sink.name)
                atexit.register(_release_subset, path, os.getpid())
                sink.write(data)
            _SUBSETS[key] = (path, sha256(data).hexdigest())
        subset_face = font_manager.get_font(str(path))
        if all(subset_face.get_char_index(ord(c)) for c in characters):
            return subset_face
    except Exception:
        # Subsetting is optional. Preserve the normal backend on unsupported versions,
        # nonstandard font tables, or filesystems without a writable temp directory.
        pass
    return face
