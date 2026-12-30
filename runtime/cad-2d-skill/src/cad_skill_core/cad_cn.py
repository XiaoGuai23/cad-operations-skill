"""Normalize new Chinese mechanical sheets and audit DXF/DWG delivery copies.

Run without --generated for a read-only audit. Only --generated normalizes
a newly generated sheet. A protected frame is always an audit-only input.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile

import ezdxf
from ezdxf.lldxf.encoding import decode_dxf_unicode
from cad_skill_core.dimension_labels import (
    cache_generated_distance, definition_distance, dimension_summary, text_mode, use_measured_text,
)
from fontTools.ttLib import TTFont
from cad_skill_core.drawing_time import DrawingTime, current_drawing_time
from cad_skill_core.drawing_effort import drawing_plan
from cad_skill_core.drawing_time_io import prepare_checked_dxf, read_times
from cad_skill_core.dxf_metadata import save_dxf
from cad_skill_core.dxf_safety import read_dxf_private
from cad_skill_core.cad_drivers.native_ops import convert_dwg_to_dxf_verified, convert_dxf_to_dwg_verified
from cad_skill_core.cad_drivers.libredwg import prepare_converter_input

from cad_skill_core.cad_drivers.bylayer import ByLayerSelection
from cad_skill_core.inspection.native_editability import inspect_native_editability
from cad_skill_core.inspection.sheet_baseline import compare_dimensions, frame_geometry_check
from cad_skill_core.inspection.sheet_integrity import (
    DIM_COLORS as COLORS,
    LAYERS,
    LINETYPES,
    dimension_formats,
    follows_layer as follows,
    inspect_sheet_integrity,
    plotted_texts,
)

TARGETS = set(LINETYPES)
TEXT = {"TEXT", "MTEXT", "ATTRIB", "ATTDEF"}
FONTS = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
SUSPECT = re.compile(r"[\ufffd\ud800-\udfff]|\?{2,}|^\?$|(?<=[\u3400-\u9fff])\?\s*(?=[\d\u3400-\u9fff])")
INLINE = re.compile(r"\\[fF][^;]*;")
DIMLIKE = re.compile(r"^\s*(?:\d+\s*[xX×-]\s*)?(?:(?:%%[Cc]|[⌀ΦφØRr∅])\s*)?[+-]?\d+(?:[.,]\d+)?(?:\s*(?:mm|°|±.*|[Hh]\d+))?\s*$")

def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()

def load(path, scratch, *, reader=None):
    if path.suffix.lower() == ".dwg":
        res = convert_dwg_to_dxf_verified(path, scratch, libredwg_only=True,
                                          **({"_required_reader": reader} if reader is not None else {}))
        if res["status"] != "succeeded":
            raise ValueError(res.get("message_zh", "DWG 回读失败"))
        path = Path(res["dxf_path"])
    elif path.suffix.lower() != ".dxf":
        raise ValueError("仅支持 DXF、DWG。其他格式请先提取图框并核对图幅。")
    return read_dxf_private(path)

def top(doc):
    for layout in doc.layouts:
        for e in layout:
            yield e

def all_graphics(doc):
    for block in doc.blocks:
        for e in block:
            yield e
            if e.dxftype() == "INSERT":
                yield from e.attribs

def strings(doc):
    for e in all_graphics(doc):
        k = e.dxftype()
        if k in TEXT:
            raw = e.text if k == "MTEXT" else e.dxf.text
            yield e, e.dxf.style, raw
        elif k == "DIMENSION":
            yield e, e.override().get("dimtxsty", "Standard") or "Standard", e.dxf.get("text", "")

def text_map(doc):
    return Counter((e.dxftype(), e.dxf.layer, s.casefold(), decode_dxf_unicode(t))
                   for e, s, t in strings(doc) if t)


def _style_formats(doc):
    return {style.dxf.name: (style.dxf.dimpost or "", style.dxf.dimapost or "")
            for style in doc.dimstyles if style.dxf.dimpost or style.dxf.dimapost}


def _delivery_source(source, stage, report):
    """Only a requested export may use a private, time-corrected DXF."""
    choice = current_drawing_time()
    if choice.created_utc is None:
        try:
            read_times(source)
        except (ValueError, OverflowError):
            corrected = stage / "corrected.dxf"
            try:
                _, checked = prepare_checked_dxf(source, corrected, DrawingTime(), auto_time=True)
            except (ValueError, OverflowError) as exc:
                if choice.duration_seconds is not None:
                    raise
                report["pending"].append(f"原图时间无法核实，保留原创建时间和绘制时长，请复核。{exc}")
                return source
            report["source_time_corrections"] = checked["time_corrections"]
            source = corrected
    if choice == DrawingTime():
        return source
    timed = stage / "timed.dxf"
    prepare_checked_dxf(source, timed, choice)
    return timed


def _save_generated(doc, path):
    """Protect DIMPOST / DIMAPOST that ezdxf 1.4 omits from R2007+ DIMSTYLE.

    Only the private, newly serialized UTF-8 DXF is processed. Insert missing
    groups 3 and 4 after the DIMSTYLE flags, never edit a source or alter
    ezdxf's process-wide export tables. Readback must independently match.
    """
    from ezdxf.entities.dimstyle import EXPORT_MAP_R2007

    for entity in top(doc):
        if entity.dxftype() == "DIMENSION" and entity.dxf.layer in TARGETS:
            cache_generated_distance(entity)
    missing = [(code, field) for code, field in ((3, "dimpost"), (4, "dimapost"))
               if field not in EXPORT_MAP_R2007]
    styles = {}
    for style in doc.dimstyles:
        extra = bytearray()
        for code, field in missing:
            value = style.dxf.get(field, "")
            if not value:
                continue
            if any(c in value for c in "\n\r\0"):
                raise ValueError("标注样式含非法换行或空字符，请复核原文")
            extra.extend(f"{code:3}\r\n{value}\r\n".encode("utf-8"))
        if extra:
            styles[style.dxf.handle.encode("ascii")] = extra
    if not styles:
        save_dxf(doc, path)
        return
    if doc.dxfversion < ezdxf.DXF2007:
        raise ValueError("含标注前后缀的生成副本必须使用 Unicode DXF")
    plain = path.with_name("unformatted.dxf")
    save_dxf(doc, plain)
    with plain.open("rb") as src, path.open("xb") as out:
        active = False
        handle = None
        for group, value in zip(src, src, strict=True):
            code = group.strip()
            if code == b"0":
                active = value.strip() == b"DIMSTYLE"
                handle = None
            out.write(group)
            out.write(value)
            if not active:
                continue
            if code == b"105":
                handle = value.strip()
            elif code == b"70" and handle in styles:
                out.write(styles.pop(handle))
        if styles:
            raise ValueError("未找到需要保留前后缀的标注样式，停止交付")

@lru_cache(maxsize=64)
def cmap(name):
    if not name or Path(name).name != name or not name.lower().endswith((".ttf", ".ttc", ".otf")):
        return frozenset()
    p = FONTS / name
    if not p.is_file():
        return frozenset()
    with TTFont(p, fontNumber=0, lazy=True) as f:
        return frozenset(f.getBestCmap() or {})

def font_strings(doc):
    for e, style, raw in strings(doc):
        yield e, style, raw
        if e.dxftype() == "DIMENSION":
            for _, field in dimension_formats(e):
                yield e, style, field

def font_check(doc, fix, changes, pending):
    chars = defaultdict(set)
    for e, style, raw in font_strings(doc):
        if not raw:
            continue
        if INLINE.search(raw):
            pending.append(f"#{e.dxf.handle} 含内嵌字体，需复核")
        value = decode_dxf_unicode(raw)
        value = re.sub(r"%%[cC]", "⌀", value)
        value = re.sub(r"%%[dD]", "°", value)
        value = re.sub(r"%%[pP]", "±", value)
        chars[style].update(ord(c) for c in value if ord(c) > 31 and not c.isspace())
    for style, points in chars.items():
        if style not in doc.styles:
            pending.append(f"缺文字样式 {style}")
            continue
        st = doc.styles.get(style)
        name = st.dxf.font
        missing = points - cmap(name)
        if not missing:
            continue
        candidate = next((n for n in ("ARIALUNI.ttf", "msyh.ttc", "simfang.ttf", "simsun.ttc")
                          if points <= cmap(n)), None)
        if fix and candidate:
            if st.has_extended_font_data:
                st.discard_extended_font_data()
            st.dxf.font = candidate
            st.dxf.bigfont = ""
            changes.append(f"样式 {style} 从 {name} 改用 {candidate}")
        else:
            pending.append(f"样式 {style} / {name} 字形待核对 " +
                           " ".join(f"U+{c:04X}" for c in sorted(missing)[:12]))
    return {s: doc.styles.get(s).dxf.font for s in chars if s in doc.styles}

def bylayer(e):
    e.dxf.color = 256
    e.dxf.discard("true_color")
    e.dxf.discard("color_name")

def locked(e):
    return e.dxf.color != 256 or e.dxf.hasattr("true_color") or e.dxf.hasattr("color_name")

def dynamic(d):
    return use_measured_text(d)

def normalize(doc, changes, pending, *, presentation=None):
    from cad_skill_core.drawing_modes import validate_presentation
    validate_presentation(presentation)
    if any(b.block.is_xref or b.block.is_xref_overlay for b in doc.blocks):
        raise ValueError("含外参，请在模板或受控改图流程中处理")
    if any(e.dxftype() == "ACAD_PROXY_ENTITY" for e in all_graphics(doc)):
        raise ValueError("含代理对象，禁止全图重设")
    before = doc.dxfversion
    if before < ezdxf.DXF2007:
        prepare_converter_input(doc)
        if doc.dxfversion < ezdxf.DXF2007:
            doc.dxfversion = ezdxf.DXF2010
        changes.append(f"转换输入从 {before} 升为 {doc.dxfversion} UTF-8")
        for e,_,raw in strings(doc):
            # Do not turn escaped markup into executable MTEXT sequences.
            decoded = re.sub(r"(?<!\\)\\U\+([0-9a-fA-F]{4})(?![0-9a-fA-F])",
                             lambda m: chr(int(m[1],16)) if 127 < int(m[1],16) < 0xD800
                             or 0xDFFF < int(m[1],16) < 0xFFFE else m[0], raw)
            if decoded != raw:
                if e.dxftype() == "MTEXT":
                    e.text = decoded
                else:
                    e.dxf.text = decoded
    from cad_skill_core.standards import load_standard
    from cad_skill_core.geometry.dxf_writer import _add_linetypes
    profile = load_standard("gb-mechanical")
    _add_linetypes(doc, profile)
    for old,(new,aci) in LAYERS.items():
        if old in doc.layers:
            if new in doc.layers:
                raise ValueError(f"{old} 与 {new} 同时存在，不能自动合并")
            doc.layers.get(old).rename(new)
            for header in ("$CLAYER","$DIMLAYER","$HPLAYER"):
                if str(doc.header.get(header,"")).upper() == old:
                    doc.header[header] = new
            changes.append(f"{old} → {new}")
        if new not in doc.layers:
            ls = profile.layers[old]
            doc.layers.add(new, color=aci, linetype=ls.linetype, lineweight=round(ls.lineweight_mm*100))
        lay = doc.layers.get(new)
        if lay.is_locked() or lay.is_off() or lay.is_frozen():
            raise ValueError(f"{new} 已锁定、关闭或冻结，请按模板处理")
        if not presentation:
            lay.color = aci
            lay.dxf.discard("true_color")
        if lay.dxf.lineweight == -3:
            lay.dxf.lineweight = round(profile.layers[old].lineweight_mm * 100)
        if lay.dxf.linetype.upper() != LINETYPES[new]:
            changes.append(f"{new} 线型 {lay.dxf.linetype} → {LINETYPES[new]}")
            lay.dxf.linetype = LINETYPES[new]
    doc.header["$CECOLOR"] = 256
    doc.header["$CELTYPE"] = "BYLAYER"
    doc.header["$CELWEIGHT"] = -1
    doc.header["$DIMASSOC"] = 2
    for key in COLORS:
        doc.header["$"+key.upper()] = 256
    if "DIM" in doc.dimstyles:
        doc.header["$DIMSTYLE"] = "DIM"
    if not presentation:
        for style in doc.dimstyles:
            for key in COLORS:
                style.dxf.set(key, 256)
    count = linetypes = 0
    from cad_skill_core.inspection.engineering_style import SITE_LAYERS, prepare_site_layers
    targets = TARGETS
    if prepare_site_layers(doc, presentation=presentation):
        targets = TARGETS.union(SITE_LAYERS)
        changes.append("分设建筑、道路、绿化、文字和标注线层")
    if not presentation:
        # This path is limited to a user-declared, template-free new drawing.
        # Preserve ByBlock inside reusable symbols, not fixed colors on layer 0.
        for e in top(doc):
            if e.dxftype() != "VIEWPORT" and locked(e):
                count += 1
                bylayer(e)
    for e in all_graphics(doc):
        if e.dxf.layer not in targets:
            continue
        if not presentation and locked(e):
            count += 1
            bylayer(e)
        if e.dxf.linetype.upper() != "BYLAYER":
            linetypes += 1
            e.dxf.linetype = "BYLAYER"
        if e.dxftype() != "DIMENSION":
            continue
        if dynamic(e):
            changes.append(f"#{e.dxf.handle} 已核对尺寸和显示格式，恢复 {e.dxf.text}")
        override = e.override()
        if not presentation and any(key in override.dimstyle_attribs for key in COLORS):
            for key in COLORS:
                override[key] = 256
            override.commit()
        block = e.get_geometry_block()
        if not presentation and block is not None:
            for part in block:
                if part.dxf.layer in ("0", "标注线") and locked(part):
                    bylayer(part)
    changes.append(f"按明确的{presentation}用途保留配色，线型覆盖 {linetypes} 处" if presentation else
                   f"清理对象颜色覆盖 {count} 处，线型覆盖 {linetypes} 处，标注三色随层")
    font_check(doc, True, changes, pending)

def _border_rectangles(entities, ancestors=()):
    """Recognize axis-aligned paper borders, including simple nested inserts."""
    spans = defaultdict(set)
    vertical = set()
    for e in entities:
        kind = e.dxftype()
        if kind == "INSERT":
            name = e.dxf.name.casefold()
            if name not in ancestors and len(ancestors) < 8:
                yield from _border_rectangles(e.virtual_entities(), (*ancestors, name))
        elif kind == "LINE":
            (x0, x1), (y0, y1) = (
                sorted((round(e.dxf.start[i], 5), round(e.dxf.end[i], 5))) for i in (0, 1)
            )
            if y0 == y1 and x0 < x1:
                spans[x0, y0].add(x1)
            elif x0 == x1 and y0 < y1:
                vertical.add((x0, y0, y1))
        elif kind in ("LWPOLYLINE", "POLYLINE"):
            if kind == "POLYLINE" and not e.is_2d_polyline:
                continue
            if len(e) not in (4, 5) or e.has_arc:
                continue
            points = list(e.vertices_in_wcs() if kind == "LWPOLYLINE" else e.points_in_wcs())
            if len(points) == 5 and points[-1].isclose(points[0]):
                points.pop()
            elif not e.is_closed:
                continue
            corners = {(round(p.x, 5), round(p.y, 5)) for p in points}
            xs = {p[0] for p in corners}
            ys = {p[1] for p in corners}
            if len(corners) == 4 and len(xs) == len(ys) == 2:
                yield min(xs), min(ys), max(xs), max(ys)
    for x0, y0, y1 in vertical:
        for x1 in spans.get((x0, y0), set()) & spans.get((x0, y1), set()):
            if (x1, y0, y1) in vertical:
                yield x0, y0, x1, y1


def _extra_border(original, current):
    # The outermost rectangle is the reference. Existing inner margins and
    # title tables stay intact. Do not classify small part outlines as borders.
    outer = max(_border_rectangles(original), default=None,
                key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
    if outer is None:
        return False
    existing = {e.dxf.handle for e in original}
    new = (e for e in current if e.dxf.handle not in existing)
    dx, dy = 0.04 * (outer[2] - outer[0]), 0.04 * (outer[3] - outer[1])
    return any(all(abs(a - b) <= tol for a, b, tol in zip(outer, rect, (dx, dy, dx, dy)))
               for rect in _border_rectangles(new))


def frame_check(doc, frame, errors, pending=None):
    """Verify baseline handles from an actual template copy, not just a similar rectangle."""
    from cad_skill_core.cad_drivers.roundtrip import _viewport_signature

    def owners(drawing):
        result = {}
        layouts = {layout.block_record_handle: layout.name for layout in drawing.layouts}
        for block in drawing.blocks:
            space = ("layout", layouts[block.block_record_handle]) if block.block_record_handle in layouts else ("block", block.name)
            for obj in block:
                result[obj.dxf.handle] = space
                if obj.dxftype()=="INSERT":
                    for att in obj.attribs:
                        result[att.dxf.handle] = (*space, obj.dxf.handle)
        return result
    original_spaces, current_spaces = owners(frame), owners(doc)
    if doc.units != frame.units:
        errors.append("模板单位已变")
    for layout in frame.layouts:
        if layout.name not in doc.layouts:
            errors.append("缺模板布局 " + layout.name)
            continue
        current = doc.layouts.get(layout.name)
        if _extra_border(layout, current):
            errors.append(f"布局 {layout.name} 出现与原框重叠的新增边框，请取消重复套图")
        if layout.is_any_paperspace:
            for key in ("paper_width", "paper_height", "plot_rotation", "current_style_sheet","paper_size",
                        "plot_configuration_file","plot_type","plot_paper_units","plot_layout_flags",
                        "left_margin","right_margin","top_margin","bottom_margin","scale_numerator","scale_denominator",
                        "plot_origin_x_offset", "plot_origin_y_offset", "plot_window_x1", "plot_window_x2",
                        "plot_window_y1", "plot_window_y2"):
                if getattr(layout.dxf,key) != getattr(current.dxf,key):
                    errors.append(f"布局 {layout.name} 的 {key} 已变")
            existing_views = [v for v in layout.viewports() if v.dxf.id > 1]
            for view in current.viewports():
                if view.dxf.id <= 1 or view.dxf.handle in original_spaces:
                    continue  # Some converters add a missing implicit paper viewport.
                if any(view.dxf.center.isclose(v.dxf.center)
                       and math.isclose(view.dxf.height, v.dxf.height)
                       and math.isclose(view.dxf.width, v.dxf.width) for v in existing_views):
                    errors.append(f"布局 {layout.name} 的新增视口 #{view.dxf.handle} 与模板视口重叠")
    for layer in frame.layers:
        name = layer.dxf.name
        if name not in doc.layers:
            errors.append("缺模板层 " + name)
            continue
        other = doc.layers.get(name)
        if any(getattr(layer.dxf,k) != getattr(other.dxf,k)
               for k in ("color","true_color","linetype","lineweight","plot","flags")):
            errors.append("模板层属性已变 " + name)
    checked = 0
    for e in all_graphics(frame):
        k = e.dxftype()
        dest = doc.entitydb.get(e.dxf.handle)
        if not dest or dest.dxftype() != k:
            errors.append(f"模板对象 #{e.dxf.handle} 缺失或类型变化")
            continue
        if original_spaces.get(e.dxf.handle) != current_spaces.get(e.dxf.handle):
            errors.append(f"模板对象 #{e.dxf.handle} 所属布局或块已变")
        keys = ("layer","linetype","color","true_color","lineweight","insert","start","end","name",
                "rotation","xscale","yscale","zscale","tag","center","radius","style","height")
        if k in ("TEXT","MTEXT","ATTDEF"):
            keys += ("text",)
        diff = any(e.dxf.get(key)!=dest.dxf.get(key) for key in keys if e.dxf.is_supported(key))
        if k == "LWPOLYLINE":
            diff |= (e.closed, e.get_points()) != (dest.closed,dest.get_points())
        if k == "POLYLINE":
            def vertices(poly):
                return [(v.dxf.location, v.dxf.bulge, v.dxf.start_width, v.dxf.end_width) for v in poly.vertices]
            diff |= (e.is_closed, vertices(e)) != (dest.is_closed, vertices(dest))
        if k == "ARC":
            diff |= (e.dxf.start_angle, e.dxf.end_angle) != (dest.dxf.start_angle, dest.dxf.end_angle)
        if k == "VIEWPORT":
            before_view, after_view = _viewport_signature(e), _viewport_signature(dest)
            changed = [key for key in before_view if before_view[key] != after_view[key]]
            for key in ("clipping_boundary_handle", "front_clip_plane_z_value", "back_clip_plane_z_value"):
                if (getattr(e.dxf, key) or 0) != (getattr(dest.dxf, key) or 0):
                    changed.append(key)
            if changed:
                errors.append(f"模板视口 #{e.dxf.handle} 的位置、比例或可见性变化 ({', '.join(changed)})")
        if diff:
            errors.append(f"模板对象 #{e.dxf.handle} 布局或固定内容变化，须复核")
        checked += 1
    if not checked:
        errors.append("图框无可核对对象")
    model_border = max(_border_rectangles(frame.modelspace()), default=None,
                       key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
    frame_geometry_check(doc, original_spaces, model_border, errors, pending if pending is not None else [])
    return checked

def audit(doc, minimum, required, pending, errors, strict=False, *, template=False, presentation=None):
    from cad_skill_core.inspection.unified_acceptance import _cross_check_geometry_associations

    dims = [e for e in top(doc) if e.dxftype()=="DIMENSION"]
    native = inspect_native_editability(doc, require_geometry=bool(strict or template or minimum))
    if minimum is not None and len(dims) < minimum:
        label = "可用于比对的普通原生尺寸" if native["native_dimensions"].get("unverified") else "原生尺寸"
        errors.append(f"布局顶层仅 {len(dims)} 个{label}，至少需要 {minimum} 个")
    for item in native["findings"]:
        if item["code"] == "no_native_geometry":
            errors.append("未找到图框以外的原生零件几何，请先完成可编辑转绘")
        elif item["code"] == "special_dimension_requires_review":
            errors.append(item["message_zh"])
        else:
            errors.append(f"{item['container']} 中 #{item['handle']} {item['entity_type']} "
                          "为底图、外部引用或未验证对象，不能作为原生转绘交付")
    faults, reviews = inspect_sheet_integrity(doc, mechanical=False if template else True if strict else None)
    if presentation:
        reviews = [i for i in reviews if i["code"] not in {
            "MECHANICAL_OBJECT_COLOR", "MECHANICAL_DIMENSION_COLOR", "MECHANICAL_DEFAULT_COLOR"}]
    errors.extend(item["message_zh"] for item in faults)
    pending.extend(item["message_zh"] for item in reviews)
    unresolved = []
    if dims:
        mismatches = _cross_check_geometry_associations(doc, unverified_out=unresolved)
        errors.extend(item["message_zh"] for item in mismatches)
        pending.extend(item["message_zh"] for item in unresolved)
    for e, style, raw in strings(doc):
        if SUSPECT.search(decode_dxf_unicode(raw)):
            errors.append(f"#{e.dxf.handle} {e.dxf.layer} 含问号或损坏字符，须核原文")
        if re.search(r"(?<!\\)\\x[0-9a-fA-F]{2}",raw):
            pending.append(f"#{e.dxf.handle} 非标准十六进制转义，须核原文")
        if e.dxftype()=="DIMENSION":
            if text_mode(e) != "measured":
                pending.append(f"#{e.dxf.handle} 尺寸显示文字被覆盖 {raw!r}")
            if e.get_geometry_block() is None:
                pending.append(f"#{e.dxf.handle} 无尺寸显示块")
            if not template and not presentation and any(not follows(e.override().get(c,0)) for c in COLORS):
                pending.append(f"#{e.dxf.handle} 标注颜色需复核")
        if not presentation and re.search(r"\\[cC]\d+;",raw):
            pending.append(f"#{e.dxf.handle} 文字内有局部指定色")
    isolated = []
    for layout in doc.layouts:
        for e in layout:
            if e.dxftype() in ("TEXT","MTEXT") and e.dxf.layer.upper() in {"DIM","标注线","尺寸","尺寸标注"}:
                if DIMLIKE.match(e.plain_text()):
                    isolated.append(e.dxf.handle)
    if isolated:
        pending.append("尺寸层上有独立数字文字，需核对是否为散线尺寸 " + ", ".join(isolated[:18]))
    bad = [e.dxf.handle for e in all_graphics(doc)
           if (e.dxf.layer in TARGETS or e.dxf.layer.upper() in LAYERS) and locked(e)]
    if bad and not template and not presentation:
        (errors if strict else pending).append("对象未随层 " + ", ".join(bad[:18]))
    if not template and not presentation and not follows(doc.header.get("$CECOLOR")):
        pending.append(f"新对象默认色 $CECOLOR={doc.header.get('$CECOLOR')}")
    if not template and doc.header.get("$DIMASSOC")!=2:
        pending.append("DIMASSOC 未设为 2")
    for lay in doc.layers:
        if SUSPECT.search(lay.dxf.name):
            errors.append("图层名可能损坏 " + lay.dxf.name)
    if strict:
        for dim in dims:
            if dim.dxf.layer not in TARGETS:
                continue
            distance = definition_distance(dim)
            if distance is not None and not math.isclose(
                dim.dxf.get("actual_measurement", math.nan), distance, rel_tol=1e-9, abs_tol=1e-7
            ):
                errors.append(f"#{dim.dxf.handle} 原生标注缓存与定义点测量值不一致")
        for layer,aci in LAYERS.values():
            if layer not in doc.layers or (not presentation and doc.layers.get(layer).color != aci):
                errors.append(f"{layer} 图层或配色不符合默认值")
    texts = "\n".join(plotted_texts(doc)) if required else ""
    visible = re.sub(r"%%[cC]", "⌀", texts)
    visible = re.sub(r"%%[pP]", "±", visible)
    visible = re.sub(r"%%[dD]", "°", visible)
    for word in required:
        if word not in texts and word not in visible:
            errors.append(f"找不到要求的原文 {word!r}")
    fonts = font_check(doc, False, [], pending)
    return {"layers":{l.dxf.name:l.color for l in doc.layers},"styles":fonts,
            "native_editability": native,
            "dimensions":len(dims), "dynamic":sum(text_mode(e)=="measured" for e in dims),
            "native_dimensions":dimension_summary(doc),
            "object_color_overrides":len(bad),"CECOLOR":doc.header.get("$CECOLOR"),
            "DIMASSOC":doc.header.get("$DIMASSOC"),"default_layer":doc.header.get("$CLAYER")}

def run(args):
    from cad_skill_core.drawing_modes import validate_presentation
    presentation = validate_presentation(getattr(args, "presentation", None))
    from cad_skill_core.inspection.gear_review import (
        can_deliver, describe_issue, gear_summary, review_gears, verify_gear_readback,
    )
    from cad_skill_core.cad_drivers.native_ops import _publish_output_safe

    src = args.input.resolve(strict=True)
    if args.generated and (args.frame or src.suffix.lower() != ".dxf"):
        raise ValueError("仅新生成的无模板 DXF 能用 --generated")
    if args.generated and args.out is None:
        raise ValueError("--generated 要求独立的新输出目录")
    if args.dwg and not args.out:
        raise ValueError("--dwg 要求 --out")
    if args.dwg and src.suffix.lower() != ".dxf":
        raise ValueError("请先对 DWG 副本完成转绘，传入制作好的 DXF")
    if args.minimum is not None and args.minimum < 0:
        raise ValueError("--minimum 不得为负")
    if args.out:
        args.out.mkdir(parents=True,exist_ok=False)
    errors, pending, changes = [], [], []
    report = dict(source=src.name, sha256=sha(src), changes=changes, errors=errors, pending=pending,
                  native_cad="未实测", frame="未提供", artifact_role="working_copy",
                  delivery_allowed=False, origin="external")
    with tempfile.TemporaryDirectory(dir=args.out) as tmp:
        stage = Path(tmp)
        candidate = _delivery_source(src, stage, report) if args.generated or args.dwg else src
        doc = load(candidate,stage/"src")
        baseline = None
        if getattr(args, "dimension_baseline", None):
            baseline_path = args.dimension_baseline.resolve(strict=True)
            if baseline_path.samefile(src):
                raise ValueError("尺寸基准必须是独立的已核准图纸")
            baseline_digest = sha(baseline_path)
            baseline = load(baseline_path, stage/"baseline")
            report["dimension_baseline"] = {"name": baseline_path.name, "sha256": baseline_digest}
        if args.frame:
            path = args.frame.resolve(strict=True)
            frame_digest = sha(path)
            if path==src or frame_digest==report["sha256"]:
                raise ValueError("图框和成图相同，不能用于证明套图")
            frame = load(path,stage/"frame")
            report["frame"] = dict(name=path.name,sha256=frame_digest,
                                   checked_objects=frame_check(doc,frame,errors,pending))
        if args.generated:
            before = text_map(doc)
            source_formats = _style_formats(doc)
            normalize(doc, changes, pending, presentation=presentation)
            candidate = stage/"sheet.dxf"
            _save_generated(doc, candidate)
            from cad_skill_core.writer_copy import check_writer_fields
            check_writer_fields(candidate)
            doc = read_dxf_private(candidate)
            if _style_formats(doc) != source_formats:
                errors.append("转换前后标注样式的 DIMPOST 或 DIMAPOST 变化")
            other = text_map(doc)
            def unchanged(c):
                return Counter((k,s,t) for (k,l,s,t),n in c.items() if k!="DIMENSION" for _ in range(n))
            if unchanged(before)!=unchanged(other):
                errors.append("转换前后文字变化")
        elif args.dwg and doc.dxfversion < ezdxf.DXF2007:
            raise ValueError("请先按原码页读取模板或旧图，在独立的 R2010 以上 Unicode 副本上制图并复核")
        report["drawing"] = audit(doc, args.minimum,args.require,pending,errors,args.generated,
                                  template=bool(args.frame), presentation=presentation)
        report["drawing_time_plan"] = drawing_plan(doc, native=report["drawing"]["native_editability"])
        # Inspect the normalized geometry. Only visible object outlines can count,
        # never DIMENSION graphics or the edge of a filled region on its own.
        gears = report["gear_contours"] = review_gears(
            doc, name=src.name, expected_count=getattr(args, "expect_sections", None),
        )

        def record_gear_issues(result, prefix=""):
            if not can_deliver(result):
                target = errors if result["status"] == "failed" else pending
                target.append(prefix + gear_summary(result))
                target.extend(prefix + describe_issue(i) for i in result["issues"])

        record_gear_issues(gears)
        contours_ok = can_deliver(gears)
        if baseline is not None:
            report["dimension_baseline"]["checked_dimensions"] = compare_dimensions(doc, baseline, errors)
        elif args.minimum is None:
            pending.append("未提供尺寸数量基线，不判断是否漏标")
        if sha(src)!=report["sha256"]:
            raise ValueError("输入已变化，中止")
        candidate_sha = sha(candidate)
        from .inspection.workflow import resolve_spec_path, review_drawing
        # --generated requests normalization. It is not a source credential.
        inspected = candidate if candidate.suffix.lower() == ".dxf" else stage/"src"/"converted.dxf"
        review = review_drawing(inspected, spec_path=resolve_spec_path(src), formal=False, document=doc,
                                presentation=presentation)
        report["workflow"] = review
        report["origin"] = review["origin"]
        for problem in review["issues"]:
            (errors if problem["severity"] == "error" else pending).append(problem["message"])
        if args.dwg and not errors and contours_ok:
            result = convert_dxf_to_dwg_verified(
                candidate, stage/"encoded", libredwg_only=True, preserve_default_color=True,
            )
            report["conversion"] = {key: result[key] for key in (
                "status", "engine_id", "readback_engine_id", "engine_attempts", "fallback_used",
                "roundtrip_verified", "error_code"
            ) if key in result}
            if result["status"]!="succeeded":
                errors.append(result.get("message_zh","DWG 转换失败"))
            else:
                dwg = Path(result["dwg_path"])
                requested = ByLayerSelection.from_drawing(doc, include_default=True)
                verified_sha = sha(dwg)
                reader = result.get("readback_engine_id")
                reopened = (load(dwg, stage/"read", reader=reader)
                            if reader in ("libredwg-alt", "acadsharp") else load(dwg, stage/"read"))
                report["readback"] = audit(reopened,args.minimum,args.require,pending,errors,args.generated,
                                           template=bool(args.frame), presentation=presentation)
                from cad_skill_core.inspection.engineering_style import inspect_engineering_style
                style = inspect_engineering_style(reopened, presentation=getattr(args, "presentation", None))
                report["readback"]["engineering_style"] = style
                errors.extend("DWG 回读 " + item["message"] for item in style["issues"])
                again = report["readback"]["gear_contours"] = verify_gear_readback(reopened, gears)
                record_gear_issues(again, "DWG 回读  ")
                contours_ok = can_deliver(again)
                if args.frame:
                    report["frame"]["readback_objects"] = frame_check(reopened,frame,errors,pending)
                if baseline is not None:
                    report["dimension_baseline"]["readback_dimensions"] = compare_dimensions(reopened, baseline, errors)
                if _style_formats(doc) != _style_formats(reopened):
                    errors.append("DWG 回读标注样式的 DIMPOST 或 DIMAPOST 变化")
                try:
                    requested.verify_readback(reopened)
                except ValueError as exc:
                    errors.append(str(exc))
                if doc.header.get("$CLAYER")!=reopened.header.get("$CLAYER"):
                    errors.append("DWG 当前层变化")
                if text_map(doc)!=text_map(reopened):
                    errors.append("DWG 回读文字、样式或所在层不一致")
                if report["readback"]["native_dimensions"]!=report["drawing"]["native_dimensions"]:
                    errors.append("DWG 回读后的原生标注类型、数量或读数方式发生变化")
                if report["readback"]["dynamic"]!=report["drawing"]["dynamic"]:
                    errors.append("DWG 动态尺寸数量变化")
                if sha(dwg) != verified_sha:
                    errors.append("DWG 在回读期间发生变化，停止交付")
        if args.frame and sha(path) != frame_digest:
            errors.append("原图框在核对期间发生变化")
        if baseline is not None and sha(baseline_path) != baseline_digest:
            errors.append("尺寸基准在核对期间发生变化")
        if sha(src) != report["sha256"] or sha(candidate) != candidate_sha:
            errors.append("输入或生成图在核对期间发生变化")
        if args.generated and not errors and contours_ok:
            published = _publish_output_safe(candidate, args.out/"sheet.dxf", expected_sha256=candidate_sha)
            report["dxf_sha256"] = sha(published)
            if published.name != "sheet.dxf" or report["dxf_sha256"] != candidate_sha:
                errors.append("交付 DXF 目标已被占用或内容已变更")
        if args.dwg and not errors and contours_ok:
            published = _publish_output_safe(dwg, args.out/"sheet.dwg", expected_sha256=verified_sha)
            report["dwg_sha256"] = sha(published)
            report["readback_dwg_sha256"] = verified_sha
            if published.name != "sheet.dwg" or report["dwg_sha256"] != verified_sha:
                errors.append("交付 DWG 目标已被占用或与回读 DWG 的哈希不一致")
        if (args.dwg or args.generated) and not errors and contours_ok:
            report["writer_fields_remaining"] = []
    report["errors"] = list(dict.fromkeys(errors))
    report["pending"] = list(dict.fromkeys(pending))
    report["status"] = "blocked" if errors else "review" if pending else "checked"
    if args.out:
        (args.out/"report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    return report

def main():
    """Keep JSON and help readable on pipes using a legacy Windows code page."""
    restore = []
    try:
        for stream in (sys.stdout, sys.stderr):
            encoding = getattr(stream, "encoding", None)
            if encoding and encoding.lower() not in ("utf-8", "utf8") and hasattr(stream, "reconfigure"):
                previous = (stream, encoding, stream.errors)
                stream.reconfigure(encoding="utf-8", errors="backslashreplace")
                restore.append(previous)
        return _run_cli()
    finally:
        for stream, encoding, errors in reversed(restore):
            stream.reconfigure(encoding=encoding, errors=errors)


def _run_cli():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("input", type=Path)
    from cad_skill_core.drawing_modes import PRESENTATIONS
    p.add_argument("--presentation", choices=PRESENTATIONS, help="仅限用户明确指定的彩色表现用途")
    p.add_argument("--out", type=Path, help="new output directory, must not exist")
    p.add_argument("--generated", action="store_true",help="仅整理新生成、无模板的机械或总平面 DXF")
    p.add_argument("--dwg",action="store_true",help="create and verify a DWG copy from DXF")
    p.add_argument("--frame",type=Path,help="audit a drawing made on a copy of this task's frame")
    p.add_argument("--minimum",type=int,help="minimum native top-level DIMENSIONs from design baseline")
    p.add_argument("--expect-sections", type=int, help="最少应出现的齿轮轴向剖视数，默认按图形检查")
    p.add_argument("--dimension-baseline", type=Path, help="match all top-level dimensions against an approved DXF/DWG")
    p.add_argument("--require",action="append",default=[],help="required source text, repeatable")
    args=p.parse_args()
    try:
        result=run(args)
    except Exception as exc:
        result=dict(status="blocked",errors=[str(exc)])
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return {"checked":0,"review":2,"blocked":1}[result["status"]]

if __name__=="__main__":
    sys.exit(main())
