"""Verified private fallback provided by the Windows installer (no OS registration)."""
from __future__ import annotations

from functools import lru_cache
from hashlib import file_digest
from pathlib import Path

from fontTools.ttLib import TTFont, TTLibError

from .models import FontFace, FontInventory

FONT_FILENAME = "cad-skill-unifont-16.0.04.otf"
FONT_SHA256 = "0e3981ab552231b5a2a870f2b61741903a4bf25c23ef5aeb05fdced1b3c7af4d"
POLICY_NAME = "CAD Skill Unifont"
_BUNDLE_DIR = Path(__file__).resolve().parent / "bundled"


def bundled_font_path() -> Path | None:
    """Accept only the pinned font bytes at the package-owned location."""
    path = _BUNDLE_DIR / FONT_FILENAME
    try:
        if not path.is_file() or path.is_symlink() or path.resolve() != path:
            return None
        with path.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != FONT_SHA256:
                return None
        return path
    except OSError:
        return None


@lru_cache(maxsize=2)
def _verified_face(path: Path, digest: str) -> FontFace | None:
    # Path and pinned content identity prevent a stale local face from becoming
    # the fallback. The caller rechecks bytes before invoking this cache.
    try:
        with TTFont(path, lazy=True) as font:
            glyphs = frozenset(chr(cp) for cp, name in (font.getBestCmap() or {}).items()
                               if name and name != ".notdef")
        if not glyphs:
            return None
        return FontFace(POLICY_NAME, path, "otf", glyphs)
    except (OSError, TTLibError, KeyError):
        return None


def with_bundled_fallback(inventory: FontInventory) -> FontInventory:
    path = bundled_font_path()
    face = _verified_face(path, FONT_SHA256) if path else None
    if face is None:
        return inventory
    # This private policy name is reserved. Do not let an unrelated locally
    # installed font with the same name shadow the authenticated fallback.
    return FontInventory(tuple(f for f in inventory.fonts if f.name.casefold() != POLICY_NAME.casefold()) + (face,))
