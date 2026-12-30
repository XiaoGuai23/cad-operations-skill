"""Distinguish native CAD dimensions, measured labels and geometry association."""
from __future__ import annotations

from collections import Counter
from math import isclose, isfinite
import re

from ezdxf.render.dim_base import format_text


_KINDS = ("linear", "aligned", "angular", "diameter", "radius", "angular_3p", "ordinate")
# ARC_DIMENSION shares subtype 5 with ordinary angular dimensions in older
# DXFs. A jogged radius also has different definition points from a radius.
SPECIAL_DIMENSIONS = {
    "ARC_DIMENSION": ("arc_length", "弧长"),
    "LARGE_RADIAL_DIMENSION": ("large_radius", "大半径折弯"),
}
NATIVE_DIMENSIONS = frozenset({"DIMENSION", *SPECIAL_DIMENSIONS})
_PLAIN = re.compile(
    r"(?P<count>[1-9][0-9]*[×xX]\s*)?(?P<symbol>%%[cC]|[⌀ΦφØ∅R])?(?P<number>[+-]?[0-9]+(?:[.,][0-9]+)?)"
)


def special_dimension_message(kind, handle) -> str:
    return (f"原生{SPECIAL_DIMENSIONS[kind][1]}标注 #{handle}（{kind}）的量值和关联几何"
            "暂不能自动核实，须人工复核，禁止正式交付")


def use_measured_text(dim, *, tolerance_suffix: str = "", allow_display_rounding: bool = False) -> bool:
    """Only on newly authored dimensions. Never infer geometry from loose lines.

    Keep the validated display block. Changing the override to a measured
    placeholder must represent exactly its original, formatted nominal.
    A supplied tolerance must come from the formatted source dimension.
    """
    if dim.dxftype() != "DIMENSION" or dim.dimtype not in (0, 1, 3, 4):
        return False
    raw = dim.dxf.get("text", "") or ""
    if tolerance_suffix and (not raw.endswith(tolerance_suffix) or "<>" in tolerance_suffix):
        return False
    label = _PLAIN.fullmatch(raw.removesuffix(tolerance_suffix))
    if not label:
        return False
    style = dim.override()
    if (style.get("dimlunit", 2) != 2 or style.get("dimpost", "")
            or any(style.get(k, 0) for k in ("dimalt", "dimtol", "dimlim"))):
        return False
    prefix = label["symbol"] or ""
    if dim.dimtype == 3:
        if prefix not in ("⌀", "%%c", "%%C"):
            return False
        prefix = ""  # Native diameter dimensions supply their own diameter sign.
    elif dim.dimtype == 4:
        if prefix != "R":
            return False
        prefix = ""
    elif prefix == "R":
        return False
    try:
        factor = float(style.get("dimlfac", 1.0))
        decimals = int(style.get("dimdec", 2))
        if not isfinite(factor) or factor <= 0 or not 0 <= decimals <= 8:
            return False
        rounding = style.get("dimrnd", 0)
        if rounding and (not allow_display_rounding or rounding != 10.0 ** -decimals):
            return False
        value = dim.get_measurement() * factor
        if not isclose(value, float(label["number"].replace(",", ".")), rel_tol=0, abs_tol=1e-7):
            return False
        expected = format_text(value, dimrnd=rounding or None, dimdec=decimals, dimzin=style.get("dimzin", 8),
                               dimdsep=style.get_decimal_separator())
    except (ArithmeticError, TypeError, ValueError, AttributeError):
        return False
    if expected != label["number"]:
        return False
    block = dim.get_geometry_block()
    if block is None:
        return False
    labels = [e for e in block if e.dxftype() in ("TEXT", "MTEXT")]
    if len(labels) != 1:
        return False
    displayed = labels[0].dxf.text if labels[0].dxftype() == "TEXT" else labels[0].text
    if re.sub("%%[cC]", "⌀", displayed) != re.sub("%%[cC]", "⌀", raw):
        return False
    dim.dxf.text = (label["count"] or "") + prefix + "<>" + tolerance_suffix
    return True


def text_mode(dim) -> str:
    """A literal override is still a native dimension. One space hides its value."""
    if dim.dxftype() in SPECIAL_DIMENSIONS:
        return "unverified"
    raw = dim.dxf.get("text", "") or ""
    if raw and not raw.strip():
        return "suppressed"
    if raw and raw.count("<>") != 1:
        return "overridden"
    post = dim.override().get("dimpost", "")
    if post and post.count("<>") != 1:
        return "overridden"
    return "measured"


def definition_distance(dim) -> float | None:
    """Return the unscaled distance for a measured, length-based dimension."""
    if dim.dimtype not in (0, 1, 3, 4) or text_mode(dim) != "measured":
        return None
    distance = float(dim.get_measurement())
    if not isfinite(distance):
        raise ValueError(f"#{dim.dxf.handle} 标注定义点无法计算有效距离")
    return distance


def cache_generated_distance(dim) -> None:
    """Supply group 42 to readers that do not recompute it. New objects only."""
    distance = definition_distance(dim)
    if distance is not None:
        dim.dxf.actual_measurement = distance


def dimension_summary(doc) -> dict:
    """Count stored dimensions once, excluding anonymous dimension graphics."""
    from .inspection.sheet_integrity import placed_graphics

    types, modes = Counter(), Counter()
    top_level = 0
    seen = set()
    for scope, entity, part in placed_graphics(doc):
        entity_type = entity.dxftype()
        if part or entity_type not in NATIVE_DIMENSIONS or id(entity) in seen:
            continue
        seen.add(id(entity))
        if not scope.startswith("block:"):
            top_level += 1
        if entity_type in SPECIAL_DIMENSIONS:
            types[SPECIAL_DIMENSIONS[entity_type][0]] += 1
        else:
            kind = entity.dimtype
            types[_KINDS[kind] if 0 <= kind < len(_KINDS) else "other"] += 1
        modes[text_mode(entity)] += 1
    return {
        "count": len(seen), "top_level": top_level, "in_blocks": len(seen) - top_level,
        "types": dict(sorted(types.items())), "measured": modes["measured"],
        "overridden": modes["overridden"], "suppressed": modes["suppressed"],
        **({"unverified": modes["unverified"]} if modes["unverified"] else {}),
        "geometry_association": "not_verified",
    }
