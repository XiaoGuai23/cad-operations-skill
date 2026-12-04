"""Generic Tianzheng (TArch / T20 `TCH_*` / `TDb*`) `ACAD_PROXY_ENTITY` bitstream analyzer and reconstructor.

Handles real-world Tianzheng DWG/DXF files saved with `PROXYGRAPHICS=0` (8-byte empty proxy graphics)
where standard non-Tianzheng CAD viewers lose walls, doors, windows, columns, stairs, and text labels.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import struct
import tempfile
from typing import Any

import ezdxf
from ezdxf.document import Drawing
from ezdxf.enums import TextEntityAlignment


@dataclass(frozen=True, slots=True)
class DecodedWall:
    handle: str
    x1: float
    y1: float
    x2: float
    y2: float
    half_thickness_mm: float = 100.0


@dataclass(frozen=True, slots=True)
class DecodedOpening:
    handle: str
    host_wall_handle: str | None
    kind: str  # "window" | "door"
    tag: str
    x: float
    y: float
    ref_x: float
    ref_y: float
    width_mm: float
    height_mm: float
    sill_mm: float


@dataclass(frozen=True, slots=True)
class DecodedStair:
    handle: str
    x: float
    y: float
    clear_width_mm: float = 3700.0
    tread_mm: float = 300.0
    landing_mm: float = 1200.0
    well_gap_mm: float = 200.0


@dataclass(frozen=True, slots=True)
class DecodedColumn:
    handle: str
    x: float
    y: float
    size_mm: float = 500.0


@dataclass(frozen=True, slots=True)
class DecodedText:
    handle: str
    layer: str
    x: float
    y: float
    text: str


def _extract_proxy_payload(proxy_entity: Any) -> tuple[int, list[str], int, bytes]:
    sub = list(proxy_entity.acdb_proxy_entity)
    cid = next((int(v) for code, v in sub if code == 91), -1)
    pg_bytes = next((int(v) for code, v in sub if code == 92), 0)
    reacts = [str(v) for code, v in sub if code in (330, 340, 350, 360)]
    seen_93 = False
    chunks: list[bytes] = []
    for code, v in sub:
        if code == 93:
            seen_93 = True
        elif seen_93 and code == 310:
            chunks.append(bytes(v) if isinstance(v, (bytes, bytearray, memoryview)) else bytes.fromhex(str(v)))
    return cid, reacts, pg_bytes, b"".join(chunks)


def _scan_first_2bd(bits: str, start_bit: int, end_bit: int, coord_bounds: tuple[float, float, float, float]) -> list[tuple[float, float]]:
    xmin, ymin, xmax, ymax = coord_bounds
    pts: list[tuple[float, float]] = []
    limit = min(len(bits) - 132, end_bit)
    i = max(0, start_bit)
    while i <= limit:
        if bits[i : i + 2] == "00" and bits[i + 66 : i + 68] == "00":
            xb = bytes(int(bits[i + 2 + b * 8 : i + 10 + b * 8], 2) for b in range(8))
            yb = bytes(int(bits[i + 68 + b * 8 : i + 76 + b * 8], 2) for b in range(8))
            x, y = struct.unpack("<d", xb)[0], struct.unpack("<d", yb)[0]
            if math.isfinite(x) and math.isfinite(y) and xmin <= x <= xmax and ymin <= y <= ymax:
                pts.append((round(x, 2), round(y, 2)))
                i += 132
                continue
        i += 1
    return pts


def inspect_and_decode_tianzheng(
    doc: Drawing,
    *,
    coord_bounds: tuple[float, float, float, float] | None = None,
) -> dict[str, Any]:
    """Inspect `doc` for Tianzheng `TCH_*` classes and decode binary `ACAD_PROXY_ENTITY` geometry."""
    msp = doc.modelspace()
    classes = [str(c.dxf.name) for c in doc.classes]
    tch_classes = [c for c in classes if c.startswith("TCH_")]

    # Auto-estimate coordinate bounds from non-proxy entities if omitted
    if coord_bounds is None:
        xs: list[float] = []
        ys: list[float] = []
        for e in msp:
            dt = e.dxftype()
            if dt == "LINE":
                xs.extend((float(e.dxf.start.x), float(e.dxf.end.x)))
                ys.extend((float(e.dxf.start.y), float(e.dxf.end.y)))
            elif dt == "INSERT":
                xs.append(float(e.dxf.insert.x))
                ys.append(float(e.dxf.insert.y))
        if xs and ys:
            pad_x = max(10000.0, 0.15 * (max(xs) - min(xs)))
            pad_y = max(10000.0, 0.15 * (max(ys) - min(ys)))
            coord_bounds = (min(xs) - pad_x, min(ys) - pad_y, max(xs) + pad_x, max(ys) + pad_y)
        else:
            coord_bounds = (-1e7, -1e7, 1e7, 1e7)

    xmin, ymin, xmax, ymax = coord_bounds
    walls: list[DecodedWall] = []
    openings: list[DecodedOpening] = []
    stairs: list[DecodedStair] = []
    columns: list[DecodedColumn] = []
    texts: list[DecodedText] = []
    unrecognized_proxies: list[dict[str, Any]] = []
    proxy_counts: Counter[str] = Counter()
    empty_pg_count = 0

    for p in msp.query("ACAD_PROXY_ENTITY"):
        p_handle = str(p.dxf.handle)
        cid, reacts, pg_len, raw = _extract_proxy_payload(p)
        if pg_len <= 8:
            empty_pg_count += 1
        lyr = str(p.dxf.layer)
        proxy_counts[f"cid_{cid}:{lyr}"] += 1
        if not raw:
            unrecognized_proxies.append(
                {"handle": p_handle, "class_id": cid, "layer": lyr, "reason": "empty_proxy_payload"}
            )
            continue
        bits = "".join(f"{b:08b}" for b in raw)

        # 1. TDbWall: XOR-masked 6-double (x1, y1, z1=0, x2, y2, z2=0)
        if lyr.upper() == "WALL" or cid == 515:
            wall_pts: tuple[float, float, float, float] | None = None
            for sh in range(8):
                sb = bytes(int(bits[sh + k : sh + k + 8], 2) for k in range(0, len(bits) - sh - 7, 8))
                for pos in range(48, len(sb) - 47):
                    z1_c = sb[pos + 16 : pos + 24]
                    z2_c = sb[pos + 40 : pos + 48]
                    if len(set(z1_c)) == 1 and z1_c == z2_c:
                        mask = z1_c[0]
                        x1, y1, _, x2, y2, _ = struct.unpack("<6d", bytes(b ^ mask for b in sb[pos : pos + 48]))
                        if (
                            math.isfinite(x1)
                            and math.isfinite(y1)
                            and math.isfinite(x2)
                            and math.isfinite(y2)
                            and xmin <= x1 <= xmax
                            and ymin <= y1 <= ymax
                            and xmin <= x2 <= xmax
                            and ymin <= y2 <= ymax
                            and math.hypot(x2 - x1, y2 - y1) > 1.0
                        ):
                            wall_pts = (round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2))
                            break
                if wall_pts is not None:
                    break
            if wall_pts is not None:
                walls.append(DecodedWall(str(p.dxf.handle), *wall_pts, half_thickness_mm=100.0))
                continue

        # 2. TDbOpening: window/door on host wall
        if cid == 516 and lyr.upper() == "WINDOW":
            pts = _scan_first_2bd(bits, 450, len(bits), coord_bounds)
            if pts:
                dims: list[float] = []
                for i in range(600, min(len(bits) - 64, 920)):
                    by = bytes(int(bits[i + b * 8 : i + 8 + b * 8], 2) for b in range(8))
                    v = struct.unpack("<d", by)[0]
                    if 400.0 <= v <= 6000.0 and abs(v - round(v, 0)) < 0.01:
                        dims.append(float(round(v)))
                tag = ""
                for sh in range(8):
                    by = bytes(int(bits[sh + k : sh + k + 8], 2) for k in range(0, len(bits) - sh - 7, 8))
                    for m in re.finditer(rb"[CM][0-9]{1,3}\x00", by[40:]):
                        tag = m.group(0)[:-1].decode("ascii")
                        break
                    if tag:
                        break
                kind = "window" if tag.upper().startswith("C") else "door"
                w_mm = dims[1] if (kind == "window" and len(dims) >= 2) else (dims[0] if dims else 1000.0)
                h_mm = dims[2] if (kind == "window" and len(dims) >= 3) else (dims[1] if len(dims) >= 2 else 2100.0)
                sill_mm = dims[0] if (kind == "window" and len(dims) >= 2) else 0.0
                ref_pt = pts[1] if len(pts) >= 2 else pts[0]
                openings.append(
                    DecodedOpening(
                        handle=str(p.dxf.handle),
                        host_wall_handle=reacts[2] if len(reacts) >= 3 else None,
                        kind=kind,
                        tag=tag,
                        x=pts[0][0],
                        y=pts[0][1],
                        ref_x=ref_pt[0],
                        ref_y=ref_pt[1],
                        width_mm=w_mm,
                        height_mm=h_mm,
                        sill_mm=sill_mm,
                    )
                )
                continue

        # 3. TDbRectStair
        if cid == 518 or lyr.upper() == "STAIR":
            pts = _scan_first_2bd(bits, 580, 800, coord_bounds)
            if pts:
                stairs.append(DecodedStair(handle=str(p.dxf.handle), x=pts[0][0], y=pts[0][1]))
                continue

        # 4. TDbColumn
        if cid == 519 or lyr.upper() == "COLUMN":
            pts = _scan_first_2bd(bits, 450, 620, coord_bounds)
            if pts:
                columns.append(DecodedColumn(handle=str(p.dxf.handle), x=pts[0][0], y=pts[0][1]))
                continue

        # 5. TDbText
        if cid == 521 or "TEXT" in lyr.upper():
            pts = _scan_first_2bd(bits, 450, len(bits), coord_bounds)
            if pts:
                best_str: str | None = None
                for sh in range(8):
                    by = bytes(int(bits[sh + k : sh + k + 8], 2) for k in range(0, len(bits) - sh - 7, 8))
                    idx_t20 = by.find(b"T20d4")
                    if idx_t20 != -1:
                        for m in re.finditer(rb"(?:[\xa1-\xf7][\xa1-\xfe]|[A-Za-z0-9:/.\-_()% ]){1,50}\x00", by[idx_t20 + 20 :]):
                            if 10 <= m.start() <= 22:
                                try:
                                    s = m.group(0)[:-1].decode("gbk").strip()
                                    if s:
                                        best_str = s
                                        break
                                except Exception:
                                    pass
                        if best_str:
                            break
                if not best_str and len(bits) > 560:
                    by4 = bytes(int(bits[4 + k : 4 + k + 8], 2) for k in range(0, len(bits) - 11, 8))
                    for m in re.finditer(rb"(?:[\xa1-\xf7][\xa1-\xfe]|[A-Za-z0-9:/.\-_()% ]){1,50}\x00", by4[58:90]):
                        if m.start() <= 12:
                            try:
                                s = m.group(0)[:-1].decode("gbk").strip()
                                if s:
                                    best_str = s
                                    break
                            except Exception:
                                pass
                if best_str:
                    texts.append(DecodedText(p_handle, lyr, pts[0][0], pts[0][1], best_str))
                    continue

        unrecognized_proxies.append(
            {"handle": p_handle, "class_id": cid, "layer": lyr, "reason": "unsupported_proxy_class_or_payload"}
        )

    return {
        "tch_classes": tch_classes,
        "proxy_counts": dict(proxy_counts),
        "empty_proxy_graphics_count": empty_pg_count,
        "walls": walls,
        "openings": openings,
        "stairs": stairs,
        "columns": columns,
        "texts": texts,
        "unrecognized_proxies": unrecognized_proxies,
    }


analyze_tianzheng_proxies = inspect_and_decode_tianzheng


def reconstruct_tianzheng_entities_in_doc(
    doc: Drawing,
    *,
    remove_proxies: bool = True,
    text_style: str = "ARCH_STYLE",
    skip_window_and_header_texts: bool = False,
) -> dict[str, Any]:
    """Decode Tianzheng proxy entities in `doc` and emit standard editable CAD geometry onto `ARCH-*` layers.

    Only proxy entities that actually produced replacement CAD entities are deleted when `remove_proxies=True`;
    unrecognized or unreplaced proxy objects are preserved in-place and reported in `unrecognized_proxies`.
    """
    msp = doc.modelspace()
    decoded = inspect_and_decode_tianzheng(doc)
    replaced_handles: set[str] = set()
    unreplaced_proxies: list[dict[str, Any]] = list(decoded["unrecognized_proxies"])

    arch_layers = [
        ("ARCH-WALL", 8, "CONTINUOUS", 18),
        ("ARCH-WINDOW", 9, "CONTINUOUS", 13),
        ("ARCH-DOOR", 9, "CONTINUOUS", 13),
        ("ARCH-COLUMN", 8, "CONTINUOUS", 20),
        ("ARCH-STAIR", 8, "CONTINUOUS", 13),
        ("ARCH-TEXT", 9, "CONTINUOUS", 15),
    ]
    for lname, col, ltype, lw in arch_layers:
        if lname not in doc.layers:
            doc.layers.add(lname, color=col, linetype=ltype, lineweight=lw)

    eff_style = text_style if text_style in doc.styles else "Standard"

    openings_by_wall: dict[str, list[DecodedOpening]] = {}
    for op in decoded["openings"]:
        if op.host_wall_handle:
            openings_by_wall.setdefault(op.host_wall_handle, []).append(op)

    walls_emitted = 0
    openings_emitted = 0
    stairs_emitted = 0
    columns_emitted = 0
    texts_emitted = 0

    # 1. Double-line walls interrupted cleanly at door/window openings
    for w in decoded["walls"]:
        seg_len = math.hypot(w.x2 - w.x1, w.y2 - w.y1)
        if seg_len < 1.0:
            unreplaced_proxies.append(
                {"handle": w.handle, "class_id": 515, "layer": "WALL", "reason": "degenerate_wall_length"}
            )
            continue
        ux, uy = (w.x2 - w.x1) / seg_len, (w.y2 - w.y1) / seg_len
        nx, ny = -uy * w.half_thickness_mm, ux * w.half_thickness_mm

        ops = openings_by_wall.get(w.handle, [])
        spans: list[tuple[float, float, DecodedOpening]] = []
        for op in ops:
            t_mid = (op.x - w.x1) * ux + (op.y - w.y1) * uy
            t0 = max(0.0, t_mid - 0.5 * op.width_mm)
            t1 = min(seg_len, t_mid + 0.5 * op.width_mm)
            if t1 > t0 + 10.0:
                spans.append((t0, t1, op))
        spans.sort(key=lambda item: item[0])

        cur = 0.0
        emitted_wall_any = False
        for t0, t1, op in spans:
            if t0 > cur + 1.0:
                sx, sy = w.x1 + ux * cur, w.y1 + uy * cur
                ex, ey = w.x1 + ux * t0, w.y1 + uy * t0
                msp.add_line((sx + nx, sy + ny), (ex + nx, ey + ny), dxfattribs={"layer": "ARCH-WALL"})
                msp.add_line((sx - nx, sy - ny), (ex - nx, ey - ny), dxfattribs={"layer": "ARCH-WALL"})
                emitted_wall_any = True

            ox0, oy0 = w.x1 + ux * t0, w.y1 + uy * t0
            ox1, oy1 = w.x1 + ux * t1, w.y1 + uy * t1
            # Wall jamb end caps
            msp.add_line((ox0 + nx, oy0 + ny), (ox0 - nx, oy0 - ny), dxfattribs={"layer": "ARCH-WALL"})
            msp.add_line((ox1 + nx, oy1 + ny), (ox1 - nx, oy1 - ny), dxfattribs={"layer": "ARCH-WALL"})
            emitted_wall_any = True

            if op.kind == "window":
                msp.add_line((ox0 + nx, oy0 + ny), (ox1 + nx, oy1 + ny), dxfattribs={"layer": "ARCH-WINDOW"})
                msp.add_line((ox0 - nx, oy0 - ny), (ox1 - nx, oy1 - ny), dxfattribs={"layer": "ARCH-WINDOW"})
                msp.add_line((ox0 + 0.35 * nx, oy0 + 0.35 * ny), (ox1 + 0.35 * nx, oy1 + 0.35 * ny), dxfattribs={"layer": "ARCH-WINDOW"})
                msp.add_line((ox0 - 0.35 * nx, oy0 - 0.35 * ny), (ox1 - 0.35 * nx, oy1 - 0.35 * ny), dxfattribs={"layer": "ARCH-WINDOW"})
            else:
                # Door leaf + swing arc toward ref_x, ref_y side
                side_dot = (op.ref_x - op.x) * (-uy) + (op.ref_y - op.y) * ux
                swing_sign = 1.0 if side_dot >= 0.0 else -1.0
                snx, sny = -uy * swing_sign, ux * swing_sign
                w_eff = math.hypot(ox1 - ox0, oy1 - oy0)
                if w_eff >= 1500.0:  # Double leaf door
                    half = 0.5 * w_eff
                    msp.add_line((ox0, oy0), (ox0 + snx * half, oy0 + sny * half), dxfattribs={"layer": "ARCH-DOOR"})
                    msp.add_line((ox1, oy1), (ox1 + snx * half, oy1 + sny * half), dxfattribs={"layer": "ARCH-DOOR"})
                    ang_open = math.degrees(math.atan2(sny, snx))
                    ang_along = math.degrees(math.atan2(uy, ux))
                    a0, a1 = sorted(((ang_open % 360.0), (ang_along % 360.0)))
                    if a1 - a0 > 180.0:
                        msp.add_arc((ox0, oy0), half, a1, a0 + 360.0, dxfattribs={"layer": "ARCH-DOOR"})
                    else:
                        msp.add_arc((ox0, oy0), half, a0, a1, dxfattribs={"layer": "ARCH-DOOR"})
                    ang_rev = (ang_along + 180.0) % 360.0
                    b0, b1 = sorted(((ang_open % 360.0), ang_rev))
                    if b1 - b0 > 180.0:
                        msp.add_arc((ox1, oy1), half, b1, b0 + 360.0, dxfattribs={"layer": "ARCH-DOOR"})
                    else:
                        msp.add_arc((ox1, oy1), half, b0, b1, dxfattribs={"layer": "ARCH-DOOR"})
                else:
                    msp.add_line((ox0, oy0), (ox0 + snx * w_eff, oy0 + sny * w_eff), dxfattribs={"layer": "ARCH-DOOR"})
                    ang_open = math.degrees(math.atan2(sny, snx)) % 360.0
                    ang_along = math.degrees(math.atan2(uy, ux)) % 360.0
                    a0, a1 = sorted((ang_open, ang_along))
                    if a1 - a0 > 180.0:
                        msp.add_arc((ox0, oy0), w_eff, a1, a0 + 360.0, dxfattribs={"layer": "ARCH-DOOR"})
                    else:
                        msp.add_arc((ox0, oy0), w_eff, a0, a1, dxfattribs={"layer": "ARCH-DOOR"})
            replaced_handles.add(op.handle.upper())
            openings_emitted += 1
            cur = max(cur, t1)

        if seg_len > cur + 1.0:
            sx, sy = w.x1 + ux * cur, w.y1 + uy * cur
            msp.add_line((sx + nx, sy + ny), (w.x2 + nx, w.y2 + ny), dxfattribs={"layer": "ARCH-WALL"})
            msp.add_line((sx - nx, sy - ny), (w.x2 - nx, w.y2 - ny), dxfattribs={"layer": "ARCH-WALL"})
            emitted_wall_any = True

        if emitted_wall_any:
            replaced_handles.add(w.handle.upper())
            walls_emitted += 1

    for op in decoded["openings"]:
        if op.handle.upper() not in replaced_handles:
            unreplaced_proxies.append(
                {"handle": op.handle, "class_id": 516, "layer": "WINDOW", "reason": "opening_host_wall_not_reconstructed"}
            )

    # 2. Columns
    for col_item in decoded["columns"]:
        r = 0.5 * col_item.size_mm
        msp.add_lwpolyline(
            [
                (col_item.x - r, col_item.y - r),
                (col_item.x + r, col_item.y - r),
                (col_item.x + r, col_item.y + r),
                (col_item.x - r, col_item.y + r),
            ],
            close=True,
            dxfattribs={"layer": "ARCH-COLUMN"},
        )
        replaced_handles.add(col_item.handle.upper())
        columns_emitted += 1

    # 3. Double-flight stairs (`ref` at bottom-right inside stairwell)
    for st in decoded["stairs"]:
        x_right = st.x
        x_left = st.x - st.clear_width_mm
        y_bot = st.y + st.landing_mm
        flight_len = 9 * st.tread_mm
        y_top = y_bot + flight_len
        x_mid_l = 0.5 * (x_left + x_right) - 0.5 * st.well_gap_mm
        x_mid_r = 0.5 * (x_left + x_right) + 0.5 * st.well_gap_mm
        msp.add_lwpolyline(
            [(x_mid_l, y_bot), (x_mid_l, y_top), (x_mid_r, y_top), (x_mid_r, y_bot)],
            close=True,
            dxfattribs={"layer": "ARCH-STAIR"},
        )
        for step_i in range(10):
            sy = y_bot + step_i * st.tread_mm
            msp.add_line((x_left, sy), (x_mid_l, sy), dxfattribs={"layer": "ARCH-STAIR"})
            msp.add_line((x_mid_r, sy), (x_right, sy), dxfattribs={"layer": "ARCH-STAIR"})
        replaced_handles.add(st.handle.upper())
        stairs_emitted += 1

    # 4. Room & title text labels
    for txt in decoded["texts"]:
        if skip_window_and_header_texts:
            if txt.layer.upper() == "WINDOW" or "平面图" in txt.text or txt.text == "1:100":
                continue
        h_mm = 220.0 if txt.layer.upper() == "WINDOW" else (340.0 if len(txt.text) <= 4 else 300.0)
        t_ent = msp.add_text(
            txt.text,
            dxfattribs={"layer": "ARCH-TEXT", "style": eff_style, "height": h_mm, "width": 0.82},
        )
        t_ent.set_placement((txt.x, txt.y), align=TextEntityAlignment.MIDDLE_CENTER)
        replaced_handles.add(txt.handle.upper())
        texts_emitted += 1

    removed_proxy_count = 0
    if remove_proxies and replaced_handles:
        for p in list(msp.query("ACAD_PROXY_ENTITY")):
            if str(p.dxf.handle).upper() in replaced_handles:
                msp.delete_entity(p)
                removed_proxy_count += 1

    remaining_proxy_count = sum(1 for _ in msp.query("ACAD_PROXY_ENTITY"))
    return {
        "walls_reconstructed": walls_emitted,
        "openings_reconstructed": openings_emitted,
        "stairs_reconstructed": stairs_emitted,
        "columns_reconstructed": columns_emitted,
        "texts_reconstructed": texts_emitted,
        "removed_proxy_count": removed_proxy_count,
        "remaining_proxy_count": remaining_proxy_count,
        "unrecognized_proxy_count": len(unreplaced_proxies),
        "unrecognized_proxies": unreplaced_proxies,
        "tch_classes": decoded["tch_classes"],
    }


def reconstruct_tianzheng_file(
    source_path: Path | str,
    output_dxf_path: Path | str,
    *,
    remove_proxies: bool = True,
) -> dict[str, Any]:
    """Safely reconstruct a Tianzheng `.dwg` or `.dxf` into a separate `output_dxf_path` without mutating `source_path`."""
    from cad_skill_core.cad_drivers.native_ops import convert_dwg_to_dxf_verified

    src_tz = Path(source_path).expanduser().resolve(strict=True)
    out_tz = Path(output_dxf_path).expanduser().resolve(strict=False)
    if src_tz == out_tz or (out_tz.exists() and os.path.samefile(src_tz, out_tz)):
        raise ValueError(f"拒绝覆盖源图纸文件：输出路径 ({out_tz}) 不能与输入路径 ({src_tz}) 相同")

    out_tz.parent.mkdir(parents=True, exist_ok=True)
    if src_tz.suffix.lower() == ".dwg":
        with tempfile.TemporaryDirectory(prefix="tz-work-", dir=out_tz.parent) as tmp_tz:
            conv = convert_dwg_to_dxf_verified(src_tz, Path(tmp_tz), output_stem="converted")
            if conv.get("status") != "succeeded":
                raise ValueError(str(conv.get("message_zh") or "DWG conversion failed"))
            doc_tz = ezdxf.readfile(Path(str(conv["dxf_path"])))
    else:
        doc_tz = ezdxf.readfile(src_tz)

    stats_tz = reconstruct_tianzheng_entities_in_doc(doc_tz, remove_proxies=remove_proxies)
    doc_tz.audit()
    with tempfile.NamedTemporaryFile(
        prefix=f".{out_tz.stem}-",
        suffix=".dxf",
        dir=out_tz.parent,
        delete=False,
    ) as tf:
        tmp_path = Path(tf.name)
    try:
        doc_tz.saveas(tmp_path)
        os.replace(tmp_path, out_tz)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    return {
        "source_path": str(src_tz),
        "output_dxf": str(out_tz),
        **stats_tz,
    }
