"""Generic Tianzheng (TArch / T20 `TCH_*` / `TDb*`) `ACAD_PROXY_ENTITY` bitstream analyzer and reconstructor.

Handles real-world Tianzheng DWG/DXF files saved with `PROXYGRAPHICS=0` (8-byte empty proxy graphics)
where standard non-Tianzheng CAD viewers lose walls, doors, windows, columns, stairs, and text labels.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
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

MAX_ENTITY_PROXY_PAYLOAD_BYTES = 64 * 1024          # 64 KiB per proxy entity
MAX_DOC_PROXY_PAYLOAD_BYTES = 8 * 1024 * 1024       # 8 MiB total proxy payload budget per document
_HEAD_SCAN_BYTES = 4096                             # Bounded bitstream scan window per entity
_DEFAULT_CGCS2000_BOUNDS: tuple[float, float, float, float] = (-1e11, -1e11, 1e11, 1e11)
_MAX_SINGLE_WALL_LEN_MM = 5e7                       # 50 km upper bound on a single building wall segment

_WALL_CLASS_NAMES = frozenset({"TCH_WALL", "TDBWALL"})
_OPENING_CLASS_NAMES = frozenset({"TCH_OPENING", "TDBOPENING"})
_STAIR_CLASS_NAMES = frozenset(
    {
        "TCH_RECTSTAIR",
        "TDBRECTSTAIR",
        "TCH_ARCSTAIR",
        "TDBARCSTAIR",
        "TCH_MULTISTAIR",
        "TDBMULTISTAIR",
        "TCH_STAIR",
        "TDBSTAIR",
    }
)
_COLUMN_CLASS_NAMES = frozenset({"TCH_COLUMN", "TDBCOLUMN"})
_TEXT_CLASS_NAMES = frozenset({"TCH_TEXT", "TCH_MTEXT", "TDBTEXT", "TDBMTEXT"})


@dataclass(frozen=True, slots=True)
class DecodedWall:
    handle: str
    x1: float
    y1: float
    x2: float
    y2: float
    half_thickness_mm: float = 100.0
    z_mm: float = 0.0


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


def _shift_bytes(raw: bytes, bit_shift: int) -> bytes:
    """Bit-shift `raw` left by `bit_shift` (0..7) bits without string expansion."""
    s = bit_shift & 7
    if s == 0 or not raw:
        return bytes(raw)
    if len(raw) < 2:
        return b""
    r = 8 - s
    mv = memoryview(raw)
    return bytes(((mv[i] << s) & 0xFF) | (mv[i + 1] >> r) for i in range(len(mv) - 1))


def _build_class_map(doc: Drawing) -> tuple[list[str], dict[int, tuple[str, str]]]:
    """Build dynamic `class_id -> (dxf_class_name_upper, cpp_class_name_upper)` from `doc.classes`."""
    tch_classes: list[str] = []
    class_by_id: dict[int, tuple[str, str]] = {}
    for idx, cls_entry in enumerate(doc.classes):
        raw_name = str(getattr(cls_entry.dxf, "name", "") or "")
        cpp_name = str(getattr(cls_entry.dxf, "cpp_class_name", "") or "")
        if raw_name.upper().startswith("TCH_") or cpp_name.upper().startswith("TDB"):
            tch_classes.append(raw_name or cpp_name)
        pair = (raw_name.upper(), cpp_name.upper())
        class_by_id[500 + idx] = pair
        explicit_cid = getattr(cls_entry, "class_id", None)
        if explicit_cid is None and hasattr(cls_entry, "dxf") and cls_entry.dxf.hasattr("class_id"):
            explicit_cid = cls_entry.dxf.get("class_id")
        if isinstance(explicit_cid, int) and explicit_cid >= 500:
            class_by_id[explicit_cid] = pair
    return tch_classes, class_by_id


def _classify_proxy_kind(
    cid: int,
    layer: str,
    class_by_id: Mapping[int, tuple[str, str]],
) -> str | None:
    """Dispatch Tianzheng proxy kind dynamically by `doc.classes` entry first, then safe layer fallback."""
    if cid in class_by_id:
        dxf_name, cpp_name = class_by_id[cid]
        tokens = {t for t in (dxf_name, cpp_name) if t}
        if tokens & _WALL_CLASS_NAMES:
            return "wall"
        if tokens & _OPENING_CLASS_NAMES:
            return "opening"
        if tokens & _STAIR_CLASS_NAMES:
            return "stair"
        if tokens & _COLUMN_CLASS_NAMES:
            return "column"
        if tokens & _TEXT_CLASS_NAMES:
            return "text"
        # Known non-supported class in `doc.classes` (e.g. TCH_DIMENSION2, TCH_AXIS_LABEL, TCH_CURTAIN_WALL):
        # never misclassify by layer name when class table explicitly identifies another class!
        if tokens:
            return None

    lu = layer.strip().upper()
    if lu in {"WALL", "A-WALL", "ARCH-WALL"} or lu.endswith("-WALL") and "CURT" not in lu:
        return "wall"
    if (
        lu in {"WINDOW", "DOOR", "A-WIND", "A-WINDOW", "A-DOOR", "ARCH-WINDOW", "ARCH-DOOR", "LVTRY_WINDOW"}
        or lu.startswith(("A-DOOR", "A-WIND", "DOOR", "WINDOW"))
    ):
        return "opening"
    if lu in {"STAIR", "A-STAIR", "A-STRS", "ARCH-STAIR"} or "STAIR" in lu:
        return "stair"
    if lu in {"COLUMN", "A-COLS", "A-COLUMN", "ARCH-COLUMN"} or "COLUMN" in lu:
        return "column"
    if "TEXT" in lu or lu.startswith(("A-ANNO", "A-TEXT")):
        return "text"
    return None


def _extract_proxy_payload(
    proxy_entity: Any,
    *,
    max_entity_bytes: int = MAX_ENTITY_PROXY_PAYLOAD_BYTES,
) -> tuple[int, list[str], int, bytes, str | None]:
    """Extract `AcDbProxyEntity` binary payload with per-entity byte cap and malformed-hex protection."""
    sub = list(proxy_entity.acdb_proxy_entity)
    cid = next((int(v) for code, v in sub if code == 91), -1)
    pg_bytes = next((int(v) for code, v in sub if code == 92), 0)
    reacts = [str(v) for code, v in sub if code in (330, 340, 350, 360)]
    seen_93 = False
    chunks: list[bytes] = []
    total = 0
    for code, v in sub:
        if code == 93:
            seen_93 = True
        elif seen_93 and code == 310:
            if isinstance(v, (bytes, bytearray, memoryview)):
                chunk = bytes(v)
            else:
                hex_s = str(v).strip()
                if not hex_s:
                    continue
                if len(hex_s) // 2 + total > max_entity_bytes:
                    return cid, reacts, pg_bytes, b"", "entity_payload_exceeded"
                try:
                    chunk = bytes.fromhex(hex_s)
                except ValueError:
                    return cid, reacts, pg_bytes, b"", "malformed_hex"
            total += len(chunk)
            if total > max_entity_bytes:
                return cid, reacts, pg_bytes, b"", "entity_payload_exceeded"
            chunks.append(chunk)
    return cid, reacts, pg_bytes, b"".join(chunks), None


def _estimate_coord_bounds(doc: Drawing) -> tuple[float, float, float, float]:
    """Estimate coordinate bounds from standard geometry and header extents, falling back to CGCS2000 mm range."""
    msp = doc.modelspace()
    xs: list[float] = []
    ys: list[float] = []

    def _push_xy(xv: float, yv: float) -> None:
        if math.isfinite(xv) and math.isfinite(yv) and abs(xv) <= 1e12 and abs(yv) <= 1e12:
            xs.append(xv)
            ys.append(yv)

    for e in msp:
        dt = e.dxftype()
        if dt == "LINE":
            _push_xy(float(e.dxf.start.x), float(e.dxf.start.y))
            _push_xy(float(e.dxf.end.x), float(e.dxf.end.y))
        elif dt in {"INSERT", "TEXT", "MTEXT"} and e.dxf.hasattr("insert"):
            _push_xy(float(e.dxf.insert.x), float(e.dxf.insert.y))
        elif dt == "LWPOLYLINE":
            for px, py in e.get_points("xy"):
                _push_xy(float(px), float(py))
        elif dt == "POLYLINE":
            for vert in e.vertices:
                _push_xy(float(vert.dxf.location.x), float(vert.dxf.location.y))
        elif dt in {"CIRCLE", "ARC"} and e.dxf.hasattr("center"):
            cx, cy = float(e.dxf.center.x), float(e.dxf.center.y)
            r = abs(float(e.dxf.get("radius", 0.0) or 0.0))
            _push_xy(cx - r, cy - r)
            _push_xy(cx + r, cy + r)

    extmin = doc.header.get("$EXTMIN", None)
    extmax = doc.header.get("$EXTMAX", None)
    if extmin is not None and extmax is not None:
        try:
            ex0, ey0 = float(extmin[0]), float(extmin[1])
            ex1, ey1 = float(extmax[0]), float(extmax[1])
            if (
                math.isfinite(ex0)
                and math.isfinite(ey0)
                and math.isfinite(ex1)
                and math.isfinite(ey1)
                and ex1 > ex0
                and ey1 > ey0
                and abs(ex0) <= 1e12
                and abs(ex1) <= 1e12
                and abs(ey0) <= 1e12
                and abs(ey1) <= 1e12
            ):
                _push_xy(ex0, ey0)
                _push_xy(ex1, ey1)
        except (TypeError, ValueError, IndexError):
            pass

    if xs and ys:
        pad_x = max(10000.0, 0.15 * (max(xs) - min(xs)))
        pad_y = max(10000.0, 0.15 * (max(ys) - min(ys)))
        return (min(xs) - pad_x, min(ys) - pad_y, max(xs) + pad_x, max(ys) + pad_y)
    return _DEFAULT_CGCS2000_BOUNDS


def _scan_first_2bd_shifted(
    shifted: list[bytes],
    total_bits: int,
    start_bit: int,
    end_bit: int,
    coord_bounds: tuple[float, float, float, float],
) -> list[tuple[float, float]]:
    """Scan DWG `2BD` (`00` + `<d` + `00` + `<d`) coordinate pairs directly on pre-shifted byte views."""
    xmin, ymin, xmax, ymax = coord_bounds
    pts: list[tuple[float, float]] = []
    limit = min(total_bits - 132, end_bit)
    i = max(0, start_bit)
    while i <= limit:
        b0, s0 = divmod(i, 8)
        b2, s2 = divmod(i + 66, 8)
        if b2 < len(shifted[s2]) and (shifted[s0][b0] & 0xC0) == 0 and (shifted[s2][b2] & 0xC0) == 0:
            bx, sx = divmod(i + 2, 8)
            by, sy = divmod(i + 68, 8)
            if bx + 8 <= len(shifted[sx]) and by + 8 <= len(shifted[sy]):
                x = struct.unpack_from("<d", shifted[sx], bx)[0]
                y = struct.unpack_from("<d", shifted[sy], by)[0]
                if (
                    math.isfinite(x)
                    and math.isfinite(y)
                    and (x == 0.0 or abs(x) >= 1e-3)
                    and (y == 0.0 or abs(y) >= 1e-3)
                    and xmin <= x <= xmax
                    and ymin <= y <= ymax
                ):
                    pts.append((round(x, 2), round(y, 2)))
                    i += 132
                    continue
        i += 1
    return pts


def _candidate_xor_masks(window48: bytes, z1_c: bytes) -> list[int]:
    """Infer candidate 1-byte XOR masks for `TDbWall` `<6d` across both `z==0` and `z1==z2!=0` elevations."""
    cands: list[int] = []

    def _add(m: int) -> None:
        mv = m & 0xFF
        if mv not in cands:
            cands.append(mv)

    if len(set(z1_c)) == 1:
        _add(z1_c[0])
    # Trailing IEEE-754 mantissa zero bytes (`0x00 ^ mask == mask`)
    _add(z1_c[0])
    _add(z1_c[1])
    _add(z1_c[2])
    for byte_val, _ in Counter(window48).most_common(3):
        _add(byte_val)
    # Standard TArch/T20 XOR key & unmasked fallback
    _add(0x5B)
    _add(0x00)
    # IEEE-754 `<d` sign+exponent high-byte inference (handles repeating mantissas like z=3.3m where no byte is 0x00)
    for exp_hi in (0x40, 0x41, 0x3F, 0xC0, 0xC1, 0xBF, 0x42, 0xC2):
        _add(z1_c[7] ^ exp_hi)
    return cands


def _valid_wall_6d(
    vals: tuple[float, float, float, float, float, float],
    coord_bounds: tuple[float, float, float, float],
) -> bool:
    x1, y1, z1, x2, y2, z2 = vals
    if not all(math.isfinite(v) for v in vals):
        return False
    if z1 != z2 or abs(z1) > 1e7 or (z1 != 0.0 and abs(z1) < 1e-4):
        return False
    for v in (x1, y1, x2, y2):
        if v != 0.0 and abs(v) < 1e-3:
            return False
    xmin, ymin, xmax, ymax = coord_bounds
    if not (xmin <= x1 <= xmax and ymin <= y1 <= ymax and xmin <= x2 <= xmax and ymin <= y2 <= ymax):
        return False
    seg_len = math.hypot(x2 - x1, y2 - y1)
    return 1.0 < seg_len <= _MAX_SINGLE_WALL_LEN_MM


def _score_wall_6d(
    vals: tuple[float, float, float, float, float, float],
    dec: bytes,
) -> int:
    """Score a candidate `<6d` wall tuple so true bit-alignment & XOR mask always beat shifted/padding coincidences."""
    x1, y1, z1, x2, y2, _ = vals
    score = 0
    for v in (x1, y1, z1, x2, y2):
        if abs(v - round(v, 4)) < 1e-6:
            score += 20
    for v in (x1, y1, x2, y2):
        if abs(v - round(v)) < 1e-6:
            score += 5
    score += sum(1 for i in range(6) for b in dec[i * 8 : i * 8 + 4] if b == 0)
    if abs(x1 - x2) < 1e-4 or abs(y1 - y2) < 1e-4:
        score += 10
    if abs(z1) <= 500_000.0:
        score += 10
    if x1 == 0.0 and y1 == 0.0 and z1 == 0.0:
        score -= 60
    return score


def _decode_wall_from_shifted(
    shifted: list[bytes],
    coord_bounds: tuple[float, float, float, float],
) -> tuple[float, float, float, float, float] | None:
    """Decode XOR-masked `<6d` `(x1, y1, z1, x2, y2, z2)` wall endpoints supporting both zero and non-zero `z`."""
    best_score = -10_000
    best_res: tuple[float, float, float, float, float] | None = None
    for sb in shifted:
        limit_pos = len(sb) - 48
        if limit_pos < 0:
            continue
        start_pos = 32 if limit_pos >= 32 else 0
        for pos in range(start_pos, limit_pos + 1):
            z1_c = sb[pos + 16 : pos + 24]
            if z1_c != sb[pos + 40 : pos + 48]:
                continue
            win = sb[pos : pos + 48]
            for mask in _candidate_xor_masks(win, z1_c):
                dec = bytes(b ^ mask for b in win)
                vals = struct.unpack("<6d", dec)
                if not _valid_wall_6d(vals, coord_bounds):
                    continue
                sc = _score_wall_6d(vals, dec)
                if sc > best_score:
                    best_score = sc
                    x1, y1, z1, x2, y2, _ = vals
                    best_res = (round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2), round(z1, 2))
    return best_res


def inspect_and_decode_tianzheng(
    doc: Drawing,
    *,
    coord_bounds: tuple[float, float, float, float] | None = None,
    max_entity_payload_bytes: int = MAX_ENTITY_PROXY_PAYLOAD_BYTES,
    max_doc_payload_bytes: int = MAX_DOC_PROXY_PAYLOAD_BYTES,
) -> dict[str, Any]:
    """Inspect `doc` for Tianzheng `TCH_*`/`TDb*` classes and decode binary `ACAD_PROXY_ENTITY` geometry."""
    msp = doc.modelspace()
    tch_classes, class_by_id = _build_class_map(doc)

    if coord_bounds is None:
        coord_bounds = _estimate_coord_bounds(doc)

    walls: list[DecodedWall] = []
    openings: list[DecodedOpening] = []
    stairs: list[DecodedStair] = []
    columns: list[DecodedColumn] = []
    texts: list[DecodedText] = []
    unrecognized_proxies: list[dict[str, Any]] = []
    proxy_counts: Counter[str] = Counter()
    empty_pg_count = 0
    skipped_oversize_count = 0
    skipped_malformed_count = 0
    skipped_budget_count = 0
    total_payload_bytes = 0

    for p in msp.query("ACAD_PROXY_ENTITY"):
        p_handle = str(p.dxf.handle)
        cid, reacts, pg_len, raw, err_reason = _extract_proxy_payload(
            p,
            max_entity_bytes=max_entity_payload_bytes,
        )
        if pg_len <= 8:
            empty_pg_count += 1
        lyr = str(p.dxf.layer)
        cls_pair = class_by_id.get(cid, ("", ""))
        cls_lbl = cls_pair[0] or cls_pair[1] or f"cid_{cid}"
        proxy_counts[f"{cls_lbl}:{lyr}"] += 1

        if err_reason == "entity_payload_exceeded":
            skipped_oversize_count += 1
            unrecognized_proxies.append(
                {"handle": p_handle, "class_id": cid, "layer": lyr, "reason": "entity_payload_exceeded"}
            )
            continue
        if err_reason == "malformed_hex":
            skipped_malformed_count += 1
            unrecognized_proxies.append(
                {"handle": p_handle, "class_id": cid, "layer": lyr, "reason": "malformed_hex"}
            )
            continue
        if not raw:
            unrecognized_proxies.append(
                {"handle": p_handle, "class_id": cid, "layer": lyr, "reason": "empty_proxy_payload"}
            )
            continue
        if total_payload_bytes + len(raw) > max_doc_payload_bytes:
            skipped_budget_count += 1
            unrecognized_proxies.append(
                {"handle": p_handle, "class_id": cid, "layer": lyr, "reason": "doc_payload_budget_exceeded"}
            )
            continue
        total_payload_bytes += len(raw)

        kind_dispatch = _classify_proxy_kind(cid, lyr, class_by_id)
        if kind_dispatch is None:
            unrecognized_proxies.append(
                {"handle": p_handle, "class_id": cid, "layer": lyr, "reason": "unsupported_proxy_class_or_payload"}
            )
            continue

        head = raw[: min(len(raw), _HEAD_SCAN_BYTES)]
        shifted = [_shift_bytes(head, sh) for sh in range(8)]
        head_bits = len(head) * 8
        handle_s = p_handle

        # 1. TDbWall / TCH_WALL: XOR-masked 6-double (x1, y1, z1, x2, y2, z2) with z1 == z2
        if kind_dispatch == "wall":
            wall_res = _decode_wall_from_shifted(shifted, coord_bounds)
            if wall_res is not None:
                x1, y1, x2, y2, z_mm = wall_res
                walls.append(DecodedWall(handle_s, x1, y1, x2, y2, half_thickness_mm=100.0, z_mm=z_mm))
                continue

        # 2. TDbOpening / TCH_OPENING: window or door opening
        elif kind_dispatch == "opening":
            pts = _scan_first_2bd_shifted(shifted, head_bits, 450, head_bits, coord_bounds)
            if pts:
                dims: list[float] = []
                dim_limit = min(head_bits - 64, 920)
                for i in range(600, max(600, dim_limit)):
                    bi, si = divmod(i, 8)
                    if bi + 8 <= len(shifted[si]):
                        v = struct.unpack_from("<d", shifted[si], bi)[0]
                        if math.isfinite(v) and 400.0 <= v <= 6000.0 and abs(v - round(v, 0)) < 0.01:
                            dims.append(float(round(v)))
                tag = ""
                for by in shifted:
                    for m in re.finditer(rb"(?:FM|JM|MC|LC|[CM])[0-9]{1,4}\x00", by[40:]):
                        tag = m.group(0)[:-1].decode("ascii", errors="ignore")
                        if tag:
                            break
                    if tag:
                        break
                tu = tag.upper()
                lu = lyr.upper()
                if tu:
                    op_kind = "window" if tu.startswith(("C", "LC", "TC", "BC")) else "door"
                else:
                    op_kind = "window" if "WIND" in lu else "door"
                w_mm = dims[1] if (op_kind == "window" and len(dims) >= 2) else (dims[0] if dims else 1000.0)
                h_mm = dims[2] if (op_kind == "window" and len(dims) >= 3) else (dims[1] if len(dims) >= 2 else 2100.0)
                sill_mm = dims[0] if (op_kind == "window" and len(dims) >= 2) else 0.0
                ref_pt = pts[1] if len(pts) >= 2 else pts[0]
                openings.append(
                    DecodedOpening(
                        handle=handle_s,
                        host_wall_handle=reacts[2] if len(reacts) >= 3 else None,
                        kind=op_kind,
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

        # 3. TDbRectStair / TCH_RECTSTAIR
        elif kind_dispatch == "stair":
            pts = _scan_first_2bd_shifted(shifted, head_bits, 580, 800, coord_bounds)
            if pts:
                stairs.append(DecodedStair(handle=handle_s, x=pts[0][0], y=pts[0][1]))
                continue

        # 4. TDbColumn / TCH_COLUMN
        elif kind_dispatch == "column":
            pts = _scan_first_2bd_shifted(shifted, head_bits, 450, 620, coord_bounds)
            if pts:
                columns.append(DecodedColumn(handle=handle_s, x=pts[0][0], y=pts[0][1]))
                continue

        # 5. TDbText / TDbMText / TCH_TEXT / TCH_MTEXT
        elif kind_dispatch == "text":
            pts = _scan_first_2bd_shifted(shifted, head_bits, 450, head_bits, coord_bounds)
            if pts:
                best_str: str | None = None
                for by in shifted:
                    idx_t20 = by.find(b"T20d4")
                    if idx_t20 != -1:
                        for m in re.finditer(
                            rb"(?:[\xa1-\xf7][\xa1-\xfe]|[A-Za-z0-9:/.\-_()% ]){1,50}\x00",
                            by[idx_t20 + 20 :],
                        ):
                            if 10 <= m.start() <= 22:
                                try:
                                    s = m.group(0)[:-1].decode("gbk").strip()
                                    if s:
                                        best_str = s
                                        break
                                except UnicodeDecodeError:
                                    pass
                        if best_str:
                            break
                if not best_str and head_bits > 560 and len(shifted[4]) > 60:
                    by4 = shifted[4]
                    for m in re.finditer(
                        rb"(?:[\xa1-\xf7][\xa1-\xfe]|[A-Za-z0-9:/.\-_()% ]){1,50}\x00",
                        by4[58:90],
                    ):
                        if m.start() <= 12:
                            try:
                                s = m.group(0)[:-1].decode("gbk").strip()
                                if s:
                                    best_str = s
                                    break
                            except UnicodeDecodeError:
                                pass
                if best_str:
                    texts.append(DecodedText(p_handle, lyr, pts[0][0], pts[0][1], best_str))
                    continue

        unrecognized_proxies.append(
            {"handle": p_handle, "class_id": cid, "layer": lyr, "reason": "unsupported_proxy_class_or_payload"}
        )

    return {
        "tch_classes": tch_classes,
        "class_by_id": {k: v[0] or v[1] for k, v in class_by_id.items()},
        "proxy_counts": dict(proxy_counts),
        "empty_proxy_graphics_count": empty_pg_count,
        "skipped_oversize_count": skipped_oversize_count,
        "skipped_malformed_count": skipped_malformed_count,
        "skipped_budget_count": skipped_budget_count,
        "walls": walls,
        "openings": openings,
        "stairs": stairs,
        "columns": columns,
        "texts": texts,
        "unrecognized_proxies": unrecognized_proxies,
    }


analyze_tianzheng_proxies = inspect_and_decode_tianzheng


def _draw_opening_geometry(
    msp: Any,
    op: DecodedOpening,
    ox0: float,
    oy0: float,
    ox1: float,
    oy1: float,
    ux: float,
    uy: float,
    nx: float,
    ny: float,
) -> None:
    if op.kind == "window":
        msp.add_line((ox0 + nx, oy0 + ny), (ox1 + nx, oy1 + ny), dxfattribs={"layer": "ARCH-WINDOW"})
        msp.add_line((ox0 - nx, oy0 - ny), (ox1 - nx, oy1 - ny), dxfattribs={"layer": "ARCH-WINDOW"})
        msp.add_line((ox0 + 0.35 * nx, oy0 + 0.35 * ny), (ox1 + 0.35 * nx, oy1 + 0.35 * ny), dxfattribs={"layer": "ARCH-WINDOW"})
        msp.add_line((ox0 - 0.35 * nx, oy0 - 0.35 * ny), (ox1 - 0.35 * nx, oy1 - 0.35 * ny), dxfattribs={"layer": "ARCH-WINDOW"})
    else:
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


def reconstruct_tianzheng_entities_in_doc(
    doc: Drawing,
    *,
    remove_proxies: bool = True,
    remove_all_proxies: bool = False,
    text_style: str = "ARCH_STYLE",
    skip_window_and_header_texts: bool = False,
) -> dict[str, Any]:
    """Decode Tianzheng proxy entities in `doc` and emit standard editable CAD geometry onto `ARCH-*` layers.

    When `remove_proxies=True` (default), ONLY proxy entities whose geometry was successfully decoded
    and reconstructed (`reconstructed_handles`) are deleted, preserving unsupported Tianzheng dimension,
    axis-bubble, or symbol proxies intact and reporting them in `unrecognized_proxies`.
    Pass `remove_all_proxies=True` only when stripping all proxies.
    """
    msp = doc.modelspace()
    decoded = inspect_and_decode_tianzheng(doc)
    reconstructed_handles: set[str] = set()
    reconstructed_handles_upper: set[str] = set()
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

    walls_reconstructed = 0
    openings_reconstructed = 0
    stairs_reconstructed = 0
    columns_reconstructed = 0
    texts_reconstructed = 0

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
            msp.add_line((ox0 + nx, oy0 + ny), (ox0 - nx, oy0 - ny), dxfattribs={"layer": "ARCH-WALL"})
            msp.add_line((ox1 + nx, oy1 + ny), (ox1 - nx, oy1 - ny), dxfattribs={"layer": "ARCH-WALL"})
            emitted_wall_any = True

            _draw_opening_geometry(msp, op, ox0, oy0, ox1, oy1, ux, uy, nx, ny)
            reconstructed_handles.add(op.handle)
            reconstructed_handles_upper.add(op.handle.upper())
            openings_reconstructed += 1
            cur = max(cur, t1)

        if seg_len > cur + 1.0:
            sx, sy = w.x1 + ux * cur, w.y1 + uy * cur
            msp.add_line((sx + nx, sy + ny), (w.x2 + nx, w.y2 + ny), dxfattribs={"layer": "ARCH-WALL"})
            msp.add_line((sx - nx, sy - ny), (w.x2 - nx, w.y2 - ny), dxfattribs={"layer": "ARCH-WALL"})
            emitted_wall_any = True

        if emitted_wall_any:
            reconstructed_handles.add(w.handle)
            reconstructed_handles_upper.add(w.handle.upper())
            walls_reconstructed += 1

    # Standalone openings without a host wall reactor; hosted openings whose wall wasn't reconstructed are preserved
    for op in decoded["openings"]:
        if op.handle.upper() in reconstructed_handles_upper:
            continue
        if op.host_wall_handle is not None:
            unreplaced_proxies.append(
                {"handle": op.handle, "class_id": 516, "layer": "WINDOW", "reason": "opening_host_wall_not_reconstructed"}
            )
            continue
        half_w = 0.5 * max(op.width_mm, 200.0)
        _draw_opening_geometry(
            msp,
            op,
            op.x - half_w,
            op.y,
            op.x + half_w,
            op.y,
            1.0,
            0.0,
            0.0,
            100.0,
        )
        reconstructed_handles.add(op.handle)
        reconstructed_handles_upper.add(op.handle.upper())
        openings_reconstructed += 1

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
        reconstructed_handles.add(col_item.handle)
        reconstructed_handles_upper.add(col_item.handle.upper())
        columns_reconstructed += 1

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
        reconstructed_handles.add(st.handle)
        reconstructed_handles_upper.add(st.handle.upper())
        stairs_reconstructed += 1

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
        reconstructed_handles.add(txt.handle)
        reconstructed_handles_upper.add(txt.handle.upper())
        texts_reconstructed += 1

    removed_proxy_count = 0
    preserved_proxy_count = 0
    for p in list(msp.query("ACAD_PROXY_ENTITY")):
        ph = str(p.dxf.handle)
        if remove_proxies and (remove_all_proxies or ph.upper() in reconstructed_handles_upper):
            msp.delete_entity(p)
            removed_proxy_count += 1
        else:
            preserved_proxy_count += 1

    remaining_proxy_count = preserved_proxy_count
    return {
        "walls_reconstructed": walls_reconstructed,
        "openings_reconstructed": openings_reconstructed,
        "stairs_reconstructed": stairs_reconstructed,
        "columns_reconstructed": columns_reconstructed,
        "texts_reconstructed": texts_reconstructed,
        "reconstructed_handles": sorted(reconstructed_handles),
        "removed_proxy_count": removed_proxy_count,
        "preserved_proxy_count": preserved_proxy_count,
        "remaining_proxy_count": remaining_proxy_count,
        "unrecognized_proxy_count": len(unreplaced_proxies),
        "unrecognized_proxies": unreplaced_proxies,
        "tch_classes": decoded["tch_classes"],
    }


class TianzhengAuditError(RuntimeError):
    """Raised when a reconstructed Tianzheng DXF fails `doc.audit()` before output commit."""

    def __init__(self, message: str, *, audit_errors: list[Any], stats: dict[str, Any]) -> None:
        super().__init__(message)
        self.audit_errors = audit_errors
        self.stats = stats


def reconstruct_tianzheng_file(
    source_path: Path | str,
    output_dxf_path: Path | str,
    *,
    remove_proxies: bool = True,
    remove_all_proxies: bool = False,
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

    stats_tz = reconstruct_tianzheng_entities_in_doc(
        doc_tz,
        remove_proxies=remove_proxies,
        remove_all_proxies=remove_all_proxies,
    )
    auditor_tz = doc_tz.audit()
    if auditor_tz.has_errors:
        err_list = list(auditor_tz.errors)
        err_summary = "; ".join(str(err) for err in err_list[:5])
        raise TianzhengAuditError(
            f"reconstructed DXF failed audit ({len(err_list)} errors): {err_summary}",
            audit_errors=err_list,
            stats=stats_tz,
        )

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
    finally:
        tmp_path.unlink(missing_ok=True)

    return {
        "source_path": str(src_tz),
        "output_dxf": str(out_tz),
        **stats_tz,
    }
