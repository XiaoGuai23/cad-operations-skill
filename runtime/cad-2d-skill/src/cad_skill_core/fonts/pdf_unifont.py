"""Preserve PDF font metrics and support trusted local GNU Unifont fallbacks."""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
from pathlib import Path
import threading

from fontTools.fontBuilder import FontBuilder
from fontTools.pens.cu2quPen import Cu2QuPen
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib import TTFont as OpenType
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont, TTFontFace

from .style_map import resolve_trusted_requested_font

_LOCK = threading.Lock()
_PROBES = {ord(c) for c in "中文Φ⌀Ø∅X"}
_UNIFONT_FILES = ("unifont.ttf", "unifont.otf", "cad-ci-unifont-16.0.04.otf")


def preserve_shared_advances(face: TTFontFace) -> None:
    """Keep the embedded hmtx in font units without changing PDF text widths."""
    metrics = getattr(face, "hmetrics", None)
    if not metrics:
        return
    # After numberOfHMetrics the font stores only bearings. ReportLab can
    # reuse a PDF-scaled advance here, then write it back as a raw font value.
    count = int.from_bytes(face.get_table("hhea")[34:36], "big")
    if 0 < count < len(metrics):
        advance = metrics[count - 1][0]
        if metrics[count][0] != advance:
            for index in range(count, len(metrics)):
                metrics[index] = (advance, metrics[index][1])


def _truetype_program(src: OpenType, codes: set[int], name: str) -> bytes:
    """Convert only the requested CFF outlines, preserving advances and bearings."""
    units = src["head"].unitsPerEm
    source = src.getGlyphSet()
    cmap = src.getBestCmap()
    selected = {cp: cmap[cp] for cp in sorted(codes | {32}) if cp in cmap and cp}
    order = list(dict.fromkeys((".notdef", *selected.values())))
    glyphs, metrics = {}, {}
    for glyph_name in order:
        pen = TTGlyphPen(None)
        source[glyph_name].draw(Cu2QuPen(pen, max_err=units / 1000, reverse_direction=True))
        glyph = pen.glyph()
        glyph.recalcBounds(None)
        glyphs[glyph_name] = glyph
        metrics[glyph_name] = (src["hmtx"][glyph_name][0], glyph.xMin)
    if any(glyphs[selected[cp]].numberOfContours <= 0 for cp in codes & _PROBES):
        raise ValueError("empty Unifont probe glyph")

    builder = FontBuilder(units, isTTF=True)
    builder.setupGlyphOrder(order)
    builder.setupCharacterMap(selected)
    builder.setupGlyf(glyphs)
    builder.setupHorizontalMetrics(metrics)
    builder.setupHorizontalHeader(ascent=src["hhea"].ascent, descent=src["hhea"].descent)
    names = {i: src["name"].getDebugName(i) for i in (0, 1, 2, 13, 14)}
    builder.setupNameTable({**{i: v for i, v in names.items() if v}, 4: name, 6: name})
    os2 = src["OS/2"]
    builder.setupOS2(sCapHeight=os2.sCapHeight, fsType=os2.fsType,
                     sTypoAscender=os2.sTypoAscender, sTypoDescender=os2.sTypoDescender,
                     usWinAscent=os2.usWinAscent, usWinDescent=os2.usWinDescent)
    builder.setupPost(keepGlyphNames=False)
    out = BytesIO()
    builder.save(out)
    return out.getvalue()


class _UnifontFace(TTFontFace):
    """Let ReportLab allocate its usual 8-bit subsets. Keep the source immutable."""

    def __init__(self, src: OpenType, data: bytes, path: Path, name: str, seed: bytes):
        super().__init__(BytesIO(seed))
        self.filename = str(path)
        self._data = data
        self._pdf_name = name
        cmap = src.getBestCmap()
        self.charToGlyph = {cp: src.getGlyphID(g) for cp, g in cmap.items() if g != ".notdef"}
        head = src["head"]
        scale = 1000 / head.unitsPerEm
        widths = src["hmtx"].metrics
        self.charWidths = {cp: widths[cmap[cp]][0] * scale for cp in self.charToGlyph}
        self.bbox = [v * scale for v in (head.xMin, head.yMin, head.xMax, head.yMax)]

    def makeSubset(self, subset):
        # A fresh reader avoids sharing lazy CFF table state between documents.
        with OpenType(BytesIO(self._data)) as src:
            program = _truetype_program(src, set(subset), self._pdf_name)
        face = TTFontFace(BytesIO(program))
        preserve_shared_advances(face)
        return face.makeSubset(subset)


def _load(path: Path) -> TTFont | None:
    if path.stat().st_size > 32 * 1024 * 1024:
        return None
    data = path.read_bytes()
    # Byte-identical files can have different DXF STYLE basenames.
    digest = sha256(bytes(path))
    digest.update(data)
    name = "CADUnifont" + digest.hexdigest()[:20]
    if name in pdfmetrics.getRegisteredFontNames():
        return pdfmetrics.getFont(name)
    with OpenType(BytesIO(data)) as src:
        # Restricted, no subsetting and bitmap-only rights preclude this fallback.
        if src["OS/2"].fsType & 0x302 or src["name"].getBestFamilyName() != "Unifont":
            return None
        cmap = src.getBestCmap() or {}
        if len({cmap.get(cp) for cp in _PROBES} - {None, ".notdef"}) != len(_PROBES):
            return None
        if "glyf" in src:
            font = TTFont(name, BytesIO(data))
            preserve_shared_advances(font.face)
            font.face.name = name.encode("ascii")
            font.face.filename = str(path)
        elif "CFF " in src:
            seed = _truetype_program(src, _PROBES, name)
            font = TTFont(name, BytesIO(seed))
            font.shapable = False
            font.face = _UnifontFace(src, data, path, name, seed)
        else:
            return None
    pdfmetrics.registerFont(font)
    return pdfmetrics.getFont(name)


def pdf_unifont(required: set[str]) -> TTFont | None:
    """Look up fixed basenames under the same trusted roots as the outline renderer."""
    from .bundled_font import bundled_font_path
    with _LOCK:
        paths = [resolve_trusted_requested_font(filename) for filename in _UNIFONT_FILES]
        paths.append(bundled_font_path())
        for path in paths:
            if path is None:
                continue
            try:
                font = _load(path)
                if font and all(ord(c) in font.face.charWidths for c in required):
                    return font
            except Exception:
                # Invalid or unreadable local fonts must not suppress the strict
                # missing-glyph error or prevent trying the next trusted face.
                continue
    return None
