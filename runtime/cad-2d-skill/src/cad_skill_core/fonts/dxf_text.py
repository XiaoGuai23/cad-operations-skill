"""DXF display strings for font selection, inspection and private render copies."""

from __future__ import annotations

import re

from ezdxf.tools.text import MTextContext, MTextParser, TokenType, plain_mtext, plain_text

from cad_skill_core.dxf_safety import _R12_UNICODE, _printable_codepoint


_LABEL_TYPES = {"TEXT", "ATTRIB", "ATTDEF", "MTEXT", "DIMENSION"}
_SYMBOL = re.compile(r"%%([%cCdDpP])")
# Preserve ezdxf's existing %%c display convention. A literal U+2300
# (including its DXF Unicode escape) always requires the actual diameter glyph.
_DISPLAY = {"%": "%", "c": "Ø", "d": "°", "p": "±"}
_UNRESOLVED = re.compile(r"(?<!\\)\\U\+([0-9a-fA-F]{4})?")
_DAMAGED = re.compile(r"[\ufffd\ud800-\udfff]|锟斤拷")
_AMBIGUOUS_SQUARE = re.compile(r"□(?![ \t]*(?:\d|<>))")


def decode_dxf_text(raw: str) -> str:
    r"""Decode display tokens once, before MTEXT parsing.

    The same UTF-16 escape syntax applies to code-page and Unicode drawings.
    Consume exactly four hex digits per unit, including before a dimension.
    Reuse the R12 safeguards for surrogate pairs, literal backslashes and
    control characters. Keep unknown percent codes and inline formatting.
    """
    if "\\U+" in raw:
        raw = _R12_UNICODE.sub(_printable_codepoint, raw)
    if "%%" in raw:
        raw = _SYMBOL.sub(lambda m: _DISPLAY[m[1].lower()], raw)
    return raw


def _label(entity):
    # A multiline attribute's single-line field only contains the first line.
    if getattr(entity, "has_embedded_mtext_entity", False):
        return entity.virtual_mtext_entity()
    return entity


def _content(entity) -> str:
    if entity.dxftype() == "MTEXT":
        return entity.text
    return str(entity.dxf.get("text", "") or "")


def _plain(entity, decoded: str) -> str:
    if entity.dxftype() in {"MTEXT", "DIMENSION"}:
        return plain_mtext(decoded)
    return plain_text(decoded)


def visible_dxf_text(entity) -> str:
    """Read an annotation's text or dimension override without changing it."""
    label = _label(entity)
    return _plain(label, decode_dxf_text(_content(label)))


def mtext_glyph_runs(decoded: str, ctx: MTextContext | None = None):
    """Yield the actual font face and glyphs, excluding layout-only separators."""
    for token in MTextParser(decoded, ctx=ctx):
        if token.type == TokenType.WORD:
            yield token.ctx.font_face, token.data
        elif token.type == TokenType.STACK:
            yield token.ctx.font_face, "".join(token.data[:2])


def dxf_glyph_runs(entity):
    """Yield (inline font override or None, glyphs) for source font inspection."""
    label = _label(entity)
    decoded = decode_dxf_text(_content(label))
    if label.dxftype() in {"MTEXT", "DIMENSION"}:
        ctx = MTextContext()
        ctx.font_face = ctx.font_face._replace(filename="<base-style>")
        for face, text in mtext_glyph_runs(decoded, ctx):
            yield None if face == ctx.font_face else face, text
    else:
        yield None, plain_text(decoded)


def dxf_glyph_text(entity) -> str:
    """Collect glyphs for font matching, including both rows of stacked tolerances."""
    return "".join(text for _, text in dxf_glyph_runs(entity))


def dxf_text_issues(entity) -> tuple[str, ...]:
    """Distinguish known damage from ambiguous literal escapes and punctuation."""
    label = _label(entity)
    decoded = decode_dxf_text(_content(label))
    if not any(mark in decoded for mark in ("\\U+", "?", "？", "□", "锟")) and not _DAMAGED.search(decoded):
        return ()
    text = _plain(label, decoded)
    issues = []
    if _DAMAGED.search(text):
        issues.append("damaged_text")
    if "???" in text or "？？？" in text:
        issues.append("ambiguous_question_marks")
    # A square before a dimension denotes a square section. Other literal
    # squares warrant review, but do not by themselves prove missing glyphs.
    if _AMBIGUOUS_SQUARE.search(text):
        issues.append("ambiguous_square_marker")
    # Inspect before MTEXT consumes escaped backslashes. A repeated escape may
    # intentionally describe DXF syntax. Do not reinterpret it as a symbol.
    if "\\U+" in decoded:
        if "\\\\U+" in decoded:
            issues.append("ambiguous_unicode_escape")
        for match in _UNRESOLVED.finditer(decoded):
            if match[1] and chr(int(match[1], 16)).isprintable():
                issues.append("ambiguous_unicode_escape")
            else:
                issues.append("invalid_unicode_escape")
    return tuple(dict.fromkeys(issues))


def prepare_render_labels(private_doc) -> None:
    """Resolve labels in an isolated drawing before decomposing INSERTs and dimensions.

    Only call this on a deep copy or a private parse owned by a renderer. Editing
    decomposed virtual entities alone would leave the drawing pass unchanged.
    """
    for entity in private_doc.entitydb.values():
        if entity.dxftype() not in _LABEL_TYPES:
            continue
        label = _label(entity)
        raw = _content(label)
        decoded = decode_dxf_text(raw)
        if decoded == raw:
            continue
        if label.dxftype() == "MTEXT":
            label.text = decoded
            if label is not entity:
                entity.set_mtext(label, graphic_properties=False)
        else:
            label.dxf.text = decoded
