"""Side-by-side review sheets. Annotation numbers never confer edit permission."""
from __future__ import annotations

from io import BytesIO

from pypdf import PdfReader, PdfWriter, Transformation
from pypdf.annotations import Link
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A3, landscape
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfgen.canvas import Canvas

from .common import RevisionError
from .local_review import _box, _intersects
from .redline_pdf import _ensure_cid_font_info, _normalize_pdf_text

_W, _H = landscape(A3)
_PANEL = (_W - 92) / 2
_BOTTOM = 281
_COLORS = ("#b53838", "#00766b")
_INK, _MUTED = "#192f42", "#445c71"
_CATEGORIES = {
    "added": "新增", "deleted": "删除", "entity_type": "类型", "layer": "图层",
    "position": "位置", "dimension_value": "尺寸数值", "dimension_style": "标注样式",
    "text": "文字", "text_style": "文字样式", "radius": "半径", "geometry": "几何",
    "geometry_or_attributes": "几何或属性", "layer_state_changed": "图层设置",
    "paperspace_changed": "图纸空间", "drawing_units_changed": "图纸单位",
    "drawing_scale_changed": "图纸比例", "dimstyle_changed": "标注样式表",
    "linetype_changed": "线型表", "text_style_changed": "文字样式表",
}


def _value(data):
    if not data:
        return "—"
    parts = [f"#{data['handle']}  {data['dxftype']}  {data['layer']}"]
    if data.get("dxftype") == "DIMENSION" and data.get("text") in {"<>", ""}:
        parts.append("自动标注")
    elif "text" in data:
        parts.append(f"「{data['text']}」")
    if data.get("measurement") is not None:
        parts.append(f"测量 {data['measurement']}")
    if "radius" in data:
        parts.append(f"R{data['radius']:g}")
    if data.get("style"):
        parts.append(data["style"])
    for key in ("position", "end"):
        if data.get(key):
            parts.append("(" + ", ".join(f"{n:.9g}" for n in data[key][:2]) + ")")
    return "    ".join(parts)


def _structural_value(item, side):
    data = item.get(side)
    name = next((item[k] for k in ("layer", "layout", "style", "variable") if item.get(k)), "")
    if isinstance(data, dict):
        other = item.get("before" if side == "after" else "after") or {}
        return f"{name}  " + "  ".join(f"{k}={v}" for k, v in data.items() if other.get(k) != v)
    if item.get("handles"):
        return f"{name}  " + ("  ".join(f"#{h}" for h in item["handles"]) if side == "after" else "参见布局")
    return f"{name}  {data if data is not None else item.get('change', '待核对')}"


def _records(comparison, before, after, pairs):
    records = []
    by_handle = {}
    after_handles = {p["before_handle"]: p["after_handle"] for p in pairs}
    before_handles = {v: k for k, v in after_handles.items()}
    for change in comparison.get("changes", []):
        boxes = []
        for doc, side in ((before, "before"), (after, "after")):
            data = change.get(side)
            entity = doc.entitydb.get(data["handle"]) if data else None
            boxes.append(_box(entity) if entity is not None and entity.is_alive else None)
        records.append({
            "id": f"D{len(records) + 1:02d}", "boxes": boxes,
            "kind": "、".join(_CATEGORIES.get(k, k) for k in change["categories"]),
            "before": _value(change["before"]), "after": _value(change["after"]),
        })
        # A geometry proposal never removes an addition or deletion. Put
        # the other handle in the otherwise empty column as a review hint.
        if not change["after"]:
            peer = after_handles.get(change["before"]["handle"])
            missing = "after"
        elif not change["before"]:
            peer = before_handles.get(change["after"]["handle"])
            missing = "before"
        else:
            peer = None
        if peer is not None:
            present = "before" if missing == "after" else "after"
            by_handle[present, change[present]["handle"]] = records[-1]["id"]
            records[-1].update(candidate_handle=peer, candidate_side=missing)
            records[-1][missing] = f"换号候选  #{peer}    须核对"
    for row in records:
        if "candidate_handle" in row:
            other_item = by_handle.get((row["candidate_side"], row["candidate_handle"]))
            if other_item:
                row["candidate_item"] = other_item
    for change in comparison.get("structural_changes", []):
        records.append({
            "id": f"D{len(records) + 1:02d}", "boxes": [None, None],
            "kind": _CATEGORIES.get(change["code"], change["code"]),
            "before": _structural_value(change, "before"), "after": _structural_value(change, "after"),
        })
    return records


def _sheets(regions, records):
    # One number per original-coordinate difference. A long move can appear in
    # two separate crops. Keep non-graphical and off-window records in an index.
    shown = set()
    for index, region in enumerate(regions):
        rows = [r for r in records if any(box and _intersects(box, region) for box in r["boxes"])]
        shown.update(r["id"] for r in rows)
        for offset in range(0, max(1, len(rows)), 5):
            yield index, rows[offset:offset + 5]
    remaining = [r for r in records if r["id"] not in shown]
    for offset in range(0, max(int(not regions), len(remaining)), 18):
        yield None, remaining[offset:offset + 18]


def _fit_note(evidence):
    if evidence.get("status") != "estimated":
        return "无法可靠估计整体变换，需按原图复核。"
    transform = evidence["transform"]
    tx, ty = (0 if abs(x) < 1e-10 else x for x in transform["translation"])
    note = (f"估计平移 ({tx:.7g}, {ty:.7g})    旋转 {transform['rotation_deg']:.6g}°    "
            f"比例 {transform['scale']:.7g}    配准后仍有 {evidence['residual_count']} 项差异")
    residuals = evidence.get("residual_changes", [])
    if len(residuals) == 1 and residuals[0].get("delta") and "position" in residuals[0].get("categories", []):
        r = residuals[0]
        handles = f"#{r['handle']}"
        if r["after"]["handle"] != r["handle"]:
            handles += f" 至 #{r['after']['handle']}"
        note += f"    {handles} 另偏移 ({r['delta'][0]:.7g}, {r['delta'][1]:.7g})"
    return note


def _mark(c, view, box, x, number, color, occupied):
    left, bottom, width, height = view["axes_fraction"]
    x0, y0, x1, y1 = view["bounds"]
    if not _intersects(box, (x0, y0, x1, y1)):
        return False
    # Map the clipped model rectangle to exactly the axes used by the preview.
    sx, sy = _PANEL * width / (x1 - x0), _PANEL * .75 * height / (y1 - y0)
    a = x + left * _PANEL + (max(x0, box[0]) - x0) * sx
    b = _BOTTOM + bottom * _PANEL * .75 + (max(y0, box[1]) - y0) * sy
    w = (min(x1, box[2]) - max(x0, box[0])) * sx
    h = (min(y1, box[3]) - max(y0, box[1])) * sy
    c.setStrokeColor(HexColor(color))
    c.setFillColor(HexColor(color))
    c.setLineWidth(1.25)
    c.roundRect(a - 3, b - 3, w + 6, h + 6, 3, fill=0, stroke=1)
    # Place badges in the margin. Route each leader from a separate slot.
    px = max(x + 15, min(x + _PANEL - 15, a + w / 2))
    slots = [x + 18 + i * (_PANEL - 36) / 15 for i in range(16)]
    chosen = min((s for s in slots if s not in occupied), key=lambda s: abs(s - px))
    occupied.add(chosen)
    py = _BOTTOM + _PANEL * .75 + 2
    c.setLineWidth(.65)
    c.line(px, b + h + 3, chosen, py - 8)
    c.roundRect(chosen - 13, py - 8, 26, 16, 4, fill=1, stroke=0)
    c.setFont("Helvetica-Bold", 9)
    c.setFillColor(HexColor("#ffffff"))
    c.drawCentredString(chosen, py - 3, number)
    return True


def write_diff_review(folder, report, before, after):
    """Combine the two already rendered vectors and an inspectable change index."""
    comparison = report["geometry_comparison"]
    summary = comparison.get("summary", {})
    regions = report["regions"]
    views = report["render_evidence"]
    registration = report["registration_evidence"]
    pairs = registration.get("handle_pairs") or comparison.get("reidentified", [])
    records = _records(comparison, before, after, pairs)
    sheets = list(_sheets(regions, records))
    locations = {}
    for number, (region, rows) in enumerate(sheets, 1):
        if region is not None:
            for row in rows:
                for side, box in enumerate(row["boxes"]):
                    if box and _intersects(box, regions[region]):
                        locations.setdefault((row["id"], side), number)
    font, supported = _ensure_cid_font_info()
    for row in records:
        if "candidate_item" in row:
            side = row["candidate_side"]
            other_page = locations.get((row["candidate_item"], int(side == "after")))
            if other_page:
                row["candidate_page"] = other_page
                row[side] += f"    见第 {other_page} 页 {row['candidate_item']}"
    page_map = []
    links = []
    overlay = BytesIO()
    c = Canvas(overlay, pagesize=(_W, _H), invariant=1)

    def label(x, y, text, size=11, color=_INK, limit=None):
        value = _normalize_pdf_text(" ".join(str(text).splitlines()).replace("\t", " "), font, supported)
        if limit and pdfmetrics.stringWidth(value, font, size) > limit:
            while value and pdfmetrics.stringWidth(value + "...", font, size) > limit:
                value = value[:-1]
            value += "..."
        c.setFillColor(HexColor(color))
        c.setFont(font, size)
        c.drawString(x, y, value)

    limited = bool(comparison.get("truncated") or comparison.get("status") != "compared")
    for page, (idx, rows) in enumerate(sheets, 1):
        info = {"page": page, "region": idx + 1 if idx is not None else None,
                "items": [row["id"] for row in rows], "before": [], "after": []}
        page_map.append(info)
        c.setFillColor(HexColor(_INK))
        c.rect(36, _H - 39, _W - 72, 3, fill=1, stroke=0)
        label(36, _H - 75, "图纸差异复核", 23)
        raw = report["strict_summary"]
        candidate_label = "配准换号候选" if registration.get("handle_pairs") else "换号候选"
        candidate_count = len(pairs) if registration.get("handle_pairs") else summary.get("reidentified", 0)
        label(232, _H - 72, f"原始句柄    新增 {raw['added']}     删除 {raw['deleted']}     修改 {raw['modified']}"
              f"       {candidate_label} {candidate_count}     结构变化 {summary.get('structural', 0)}", 12, _MUTED, _W - 370)
        label(_W - 130, _H - 73, f"第 {page} / {len(sheets)} 页", 12)
        if idx is not None:
            box = ", ".join(f"{v:.8g}" for v in regions[idx])
            label(36, _H - 99, f"区域 {idx + 1}   [ {box} ]   两侧同坐标、同比例", 10, _MUTED, 542)
            label(56 + _PANEL, _H - 99, _fit_note(report["registration_evidence"]), 10, _MUTED, _PANEL)
            for side, (key, caption, x) in enumerate((("before", "修改前", 36), ("after", "修改后", 56 + _PANEL))):
                label(x, _H - 122, caption, 14, _COLORS[side])
                c.setStrokeColor(HexColor("#c7d2dc"))
                c.setLineWidth(.7)
                c.rect(x, _BOTTOM, _PANEL, _PANEL * .75, fill=0, stroke=1)
                occupied = set()
                for row in rows:
                    if row["boxes"][side] and _mark(c, views[key]["views"][idx], row["boxes"][side],
                                                     x, row["id"], _COLORS[side], occupied):
                        info[key].append(row["id"])
                if rows and not info[key]:
                    related = sorted({
                        locations[peer, side] for r in rows for peer in [r.get("candidate_item", r["id"])]
                        if (peer, side) in locations and locations[peer, side] != page
                    })
                    info[key + "_pages"] = related
                    if related:
                        message = "对应位置见第 " + "、".join(map(str, related)) + " 页"
                    elif any(r.get("candidate_handle") for r in rows):
                        message = "换号候选见下表，请对照原图核实"
                    elif all(r["boxes"][side] is None for r in rows):
                        message = "本版没有本组对应对象或可定位的边界"
                    else:
                        message = "本组对象位于指定视窗之外"
                    label(x + 86, _H - 121, message, 11, _MUTED, _PANEL - 90)
            y = _BOTTOM - 30
        else:
            label(36, _H - 109, "结构与视窗外记录    图纸空间变动请对照原布局复核" if rows else
                  "比图记录    请结合原始句柄与换号候选复核", 12, _MUTED)
            y = _H - 145
        c.setFillColor(HexColor("#e6eef3"))
        c.rect(36, y - 8, _W - 72, 25, fill=1, stroke=0)
        for x, heading in ((44, "编号"), (100, "变更内容"), (253, "修改前"), (705, "修改后")):
            label(x, y, heading, 11)
        if not rows:
            note = "该区域没有可标出的原坐标差异" if idx is not None else "没有可列出的几何或结构差异"
            label(44, y - 32, "证据不完整，请查阅比图报告" if limited else note, 12, _MUTED)
            if pairs and not records:
                for n in range(0, min(32, len(pairs)), 8):
                    group = "        ".join(f"#{p['before_handle']} 至 #{p['after_handle']}" for p in pairs[n:n+8])
                    label(44, y - 60 - n // 8 * 24, "全图换号候选    " + group, 10, _MUTED, _W - 88)
        for n, row in enumerate(rows):
            ry = y - 31 - n * 32
            label(44, ry, row["id"])
            label(100, ry, row["kind"], 10, limit=147)
            for side, x, width in (("before", 253, 442), ("after", 705, 437)):
                target = row.get("candidate_page") if row.get("candidate_side") == side else None
                linked = target and target != page
                label(x, ry, row[side], 10, "#125591" if linked else _INK, limit=width)
                if linked:
                    links.append((page - 1, target - 1, (x, ry - 6, x + width, ry + 15)))
            c.setStrokeColor(HexColor("#dce3e7"))
            c.setLineWidth(.55)
            c.line(36, ry - 8, _W - 36, ry - 8)
        label(36, 47, "差异有歧义或明细不完整，请查阅 JSON 并人工复核。" if limited else
              "按原坐标标示变更范围。长文字以 JSON 为准，换号候选须人工确认。", 10, _COLORS[0] if limited else _MUTED)
        label(36, 27, f"SHA-256    旧图 {report['before_sha256'][:16]}     新图 {report['after_sha256'][:16]}     仅供审图", 9, _MUTED)
        c.showPage()
    c.save()
    overlay.seek(0)
    labels = PdfReader(overlay)
    writer = PdfWriter()
    readers = [PdfReader(str(folder / views[key]["pdf"])) for key in ("before", "after")] if regions else []
    for n, (idx, _) in enumerate(sheets):
        dest = writer.add_blank_page(_W, _H)
        if idx is not None:
            for reader, x in zip(readers, (36, 56 + _PANEL)):
                source = reader.pages[idx]
                sx = _PANEL / float(source.mediabox.width)
                height = float(source.mediabox.height)
                if not (abs(sx * height - .75 * _PANEL) <= 1e-6):
                    raise RevisionError("unexpected preview page format")
                # Omit the source panel's own preview caption above the axes.
                source.cropbox.top = height * .93
                dest.merge_transformed_page(source, Transformation().scale(sx).translate(x, _BOTTOM))
        dest.merge_page(labels.pages[n])
    for source, target, rect in links:
        annotation = writer.add_annotation(source, Link(rect=rect, target_page_index=target))
        # Use an explicit local page reference. Some pypdf versions leave
        # the numerical index used for remote documents in the destination.
        annotation["/Dest"][0] = writer.pages[target].indirect_reference
    dest_path = folder / "comparison.pdf"
    with dest_path.open("xb") as stream:
        writer.write(stream)
    if len(PdfReader(str(dest_path)).pages) != len(sheets):
        raise RevisionError("comparison PDF is incomplete")
    return {"file": dest_path.name, "page_count": len(sheets), "pages": page_map, "records": records,
            "candidate_pairs": pairs, "limited": limited, "manual_visual_review_required": True}
