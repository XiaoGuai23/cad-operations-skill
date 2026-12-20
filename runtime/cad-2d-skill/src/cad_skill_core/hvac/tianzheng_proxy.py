"""Generic Tianzheng (TArch / T20 `TCH_*` / `TDb*`) `ACAD_PROXY_ENTITY` bitstream analyzer and reconstructor.

Handles real-world Tianzheng DWG/DXF files saved with `PROXYGRAPHICS=0` (8-byte empty proxy graphics)
where standard non-Tianzheng CAD viewers lose walls, doors, windows, columns, stairs, and text labels.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
import math
import os
from pathlib import Path
import re
import struct
import tempfile
from typing import Any

from cad_skill_core.dxf_metadata import save_dxf
import ezdxf
from ezdxf.document import Drawing
from ezdxf.enums import TextEntityAlignment
from ezdxf.math import Matrix44
import numpy as np

_NAN_F8_SEP = struct.pack("<d", float("nan"))

MAX_ENTITY_PROXY_PAYLOAD_BYTES = 64 * 1024          # 64 KiB per proxy entity
MAX_DOC_PROXY_PAYLOAD_BYTES = 8 * 1024 * 1024       # 8 MiB total proxy payload budget per document
_HEAD_SCAN_BYTES = 4096                             # Bounded bitstream scan window per entity
_DEFAULT_CGCS2000_BOUNDS: tuple[float, float, float, float] = (-1e11, -1e11, 1e11, 1e11)
_MAX_SINGLE_WALL_LEN_MM = 5e7                       # 50 km upper bound on a single building wall segment

_AXIS_CLASS_NAMES = frozenset({"TDBAXIS", "TCH_AXIS", "TCH_AXISLINE", "TDBAXISLINE"})
_WALL_CLASS_NAMES = frozenset({"TCH_WALL", "TDBWALL"})
_OPENING_CLASS_NAMES = frozenset({"TCH_OPENING", "TDBOPENING", "TCH_DOOR", "TDBDOOR", "TCH_WINDOW", "TDBWINDOW"})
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
_TEXT_CLASS_NAMES = frozenset(
    {
        "TCH_TEXT",
        "TCH_MTEXT",
        "TDBTEXT",
        "TDBMTEXT",
        "TCH_SPACE",
        "TDBSPACE",
        "TCH_ROOM",
        "TDBROOM",
    }
)
_ARC_STAIR_CLASS_NAMES = frozenset({"TCH_ARCSTAIR", "TDBARCSTAIR"})
_DEFAULT_WALL_HALF_THICKNESS_MM = 120.0  # Standard 240 mm brick/concrete wall fallback


@dataclass(frozen=True, slots=True)
class DecodedWall:
    handle: str
    x1: float
    y1: float
    x2: float
    y2: float
    half_thickness_mm: float = _DEFAULT_WALL_HALF_THICKNESS_MM
    z_mm: float = 0.0
    block_name: str | None = None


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
    block_name: str | None = None


@dataclass(frozen=True, slots=True)
class DecodedStair:
    handle: str
    x: float
    y: float
    clear_width_mm: float = 3700.0
    tread_mm: float = 300.0
    landing_mm: float = 1200.0
    well_gap_mm: float = 200.0
    is_arc: bool = False
    inner_radius_mm: float = 1200.0
    outer_radius_mm: float = 2600.0
    start_angle_deg: float = 0.0
    end_angle_deg: float = 180.0
    arcs: tuple[tuple[float, float, float, float, float], ...] = ()
    polylines: tuple[tuple[tuple[float, float, float, bool], ...], ...] = ()
    lines: tuple[tuple[float, float, float, float], ...] = ()
    block_name: str | None = None


@dataclass(frozen=True, slots=True)
class DecodedColumn:
    handle: str
    x: float
    y: float
    size_mm: float = 500.0
    width_mm: float | None = None
    height_mm: float | None = None
    shape: str = "rect"  # "rect" | "circle"
    block_name: str | None = None
    rotation_deg: float = 0.0
    vertices: tuple[tuple[float, float], ...] = ()


@dataclass(frozen=True, slots=True)
class DecodedText:
    handle: str
    layer: str
    x: float
    y: float
    text: str
    block_name: str | None = None


@dataclass(frozen=True, slots=True)
class DecodedAxis:
    handle: str
    layer: str
    x1: float
    y1: float
    x2: float
    y2: float
    axis_id: str
    label: str
    orientation: str  # "vertical" | "horizontal" | "inclined"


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
        if tokens & _AXIS_CLASS_NAMES:
            return "axis"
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
    if lu in {"COLUMN", "A-COLS", "A-COLUMN", "ARCH-COLUMN"} or "COLUMN" in lu or "COLS" in lu:
        return "column"
    if (
        "TEXT" in lu
        or "ROOM" in lu
        or "SPACE" in lu
        or lu.startswith(("A-ANNO", "A-TEXT", "A-ROOM", "ARCH-ROOM"))
    ):
        return "text"
    return None


def _iter_tianzheng_target_containers(doc: Drawing) -> list[tuple[str | None, Any]]:
    """Yield `(None, doc.modelspace())` followed by all non-system user blocks in `doc.blocks`.

    Skips `*Model_Space*`, `*Paper_Space*`, and anonymous dimension blocks `*D*` so block-referenced
    standard floor plans (`INSERT` -> `BLOCK` / `XREF`) have their internal Tianzheng proxies
    reconstructed in place before any residual proxy cleanup runs.
    """
    targets: list[tuple[str | None, Any]] = [(None, doc.modelspace())]
    for blk in doc.blocks:
        bname = str(blk.name)
        bu = bname.upper()
        if bu.startswith(("*MODEL_SPACE", "*PAPER_SPACE", "*D")):
            continue
        targets.append((bname, blk))
    return targets


def _extract_proxy_payload(
    proxy_entity: Any,
    *,
    max_entity_bytes: int = MAX_ENTITY_PROXY_PAYLOAD_BYTES,
) -> tuple[int, list[str], int, bytes, str | None]:
    """Extract `AcDbProxyEntity` binary payload with per-entity byte cap and malformed-hex protection."""
    cid, reacts, pg_bytes, raw, _pg_raw, err_reason = _extract_proxy_payload_with_graphics(
        proxy_entity,
        max_entity_bytes=max_entity_bytes,
    )
    return cid, reacts, pg_bytes, raw, err_reason


def _extract_proxy_payload_with_graphics(
    proxy_entity: Any,
    *,
    max_entity_bytes: int = MAX_ENTITY_PROXY_PAYLOAD_BYTES,
) -> tuple[int, list[str], int, bytes, bytes, str | None]:
    """Extract both custom entity bitstream (after group 93) and AcGi proxy graphics stream (before group 93)."""
    sub = list(proxy_entity.acdb_proxy_entity)
    cid = next((int(v) for code, v in sub if code == 91), -1)
    pg_bytes = next((int(v) for code, v in sub if code == 92), 0)
    reacts = [str(v) for code, v in sub if code in (330, 340, 350, 360)]
    seen_93 = False
    chunks: list[bytes] = []
    pg_chunks: list[bytes] = []
    total = 0
    pg_total = 0
    for code, v in sub:
        if code == 93:
            seen_93 = True
        elif code == 310:
            if isinstance(v, (bytes, bytearray, memoryview)):
                chunk = bytes(v)
            else:
                hex_s = str(v).strip()
                if not hex_s:
                    continue
                cur_tot = total if seen_93 else pg_total
                if len(hex_s) // 2 + cur_tot > max_entity_bytes:
                    return cid, reacts, pg_bytes, b"", b"", "entity_payload_exceeded"
                try:
                    chunk = bytes.fromhex(hex_s)
                except ValueError:
                    return cid, reacts, pg_bytes, b"", b"", "malformed_hex"
            if seen_93:
                total += len(chunk)
                if total > max_entity_bytes:
                    return cid, reacts, pg_bytes, b"", b"", "entity_payload_exceeded"
                chunks.append(chunk)
            else:
                pg_total += len(chunk)
                if pg_total > max_entity_bytes:
                    return cid, reacts, pg_bytes, b"", b"", "entity_payload_exceeded"
                pg_chunks.append(chunk)
    return cid, reacts, pg_bytes, b"".join(chunks), b"".join(pg_chunks), None


def _safe_virtual_entities(proxy_entity: Any, pg_len: int) -> list[Any]:
    """Extract AcGi `virtual_entities()` safely when `PROXYGRAPHICS` stream is non-trivial."""
    if pg_len <= 8:
        return []
    try:
        return list(proxy_entity.virtual_entities())
    except Exception:
        return []


def _estimate_container_coord_bounds(
    container: Any,
    *,
    doc: Drawing | None = None,
    include_header_extents: bool = False,
) -> tuple[float, float, float, float]:
    """Estimate coordinate bounds from non-proxy geometry in `container`, falling back to CGCS2000 mm range."""
    xs: list[float] = []
    ys: list[float] = []

    def _push_xy(xv: float, yv: float) -> None:
        if math.isfinite(xv) and math.isfinite(yv) and abs(xv) <= 1e12 and abs(yv) <= 1e12:
            xs.append(xv)
            ys.append(yv)

    for e in container:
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

    if include_header_extents and doc is not None:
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


def _estimate_coord_bounds(doc: Drawing) -> tuple[float, float, float, float]:
    """Estimate coordinate bounds from standard geometry and header extents, falling back to CGCS2000 mm range."""
    return _estimate_container_coord_bounds(doc.modelspace(), doc=doc, include_header_extents=True)


def _scan_first_2bd_with_spans(
    shifted: list[bytes],
    total_bits: int,
    start_bit: int,
    end_bit: int,
    coord_bounds: tuple[float, float, float, float],
) -> list[tuple[tuple[float, float], int, int]]:
    """Scan DWG `2BD` (`00` + `<d` + `00` + `<d`) coordinate pairs returning `((x, y), start_bit, end_bit)`."""
    xmin, ymin, xmax, ymax = coord_bounds
    pts: list[tuple[tuple[float, float], int, int]] = []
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
                    and abs(x) >= 1e-3
                    and abs(y) >= 1e-3
                    and abs(x - 1.0) > 1e-12
                    and abs(y - 1.0) > 1e-12
                    and xmin <= x <= xmax
                    and ymin <= y <= ymax
                ):
                    pts.append(((round(x, 4), round(y, 4)), i, i + 132))
                    i += 132
                    continue
        i += 1
    return pts


def _scan_first_2bd_shifted(
    shifted: list[bytes],
    total_bits: int,
    start_bit: int,
    end_bit: int,
    coord_bounds: tuple[float, float, float, float],
) -> list[tuple[float, float]]:
    """Scan DWG `2BD` (`00` + `<d` + `00` + `<d`) coordinate pairs directly on pre-shifted byte views."""
    return [pt for pt, _, _ in _scan_first_2bd_with_spans(shifted, total_bits, start_bit, end_bit, coord_bounds)]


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


def _extract_wall_thickness_near_6d(sb: bytes, pos: int, mask: int) -> float | None:
    """Extract real wall thickness (`80..500 mm`) from `<2d` half-widths or `<d` thickness near a `<6d` wall record."""
    for try_mask in (mask, 0x00):
        # 1. Check `<2d` left/right half-widths immediately following or preceding `<6d`
        for off in (pos + 48, pos + 56, pos - 16):
            if 0 <= off and off + 16 <= len(sb):
                raw16 = bytes(b ^ try_mask for b in sb[off : off + 16])
                w_l, w_r = struct.unpack("<2d", raw16)
                if (
                    math.isfinite(w_l)
                    and math.isfinite(w_r)
                    and 40.0 <= w_l <= 250.0
                    and 40.0 <= w_r <= 250.0
                    and 80.0 <= (w_l + w_r) <= 500.0
                    and abs(w_l - round(w_l, 2)) < 1e-4
                    and abs(w_r - round(w_r, 2)) < 1e-4
                ):
                    return round(w_l + w_r, 2)
        # 2. Check single `<d` explicit wall thickness (`80..500 mm`)
        for off in (pos + 48, pos + 56, pos + 64, pos - 8, pos - 16):
            if 0 <= off and off + 8 <= len(sb):
                raw8 = bytes(b ^ try_mask for b in sb[off : off + 8])
                w_tot = struct.unpack("<d", raw8)[0]
                if (
                    math.isfinite(w_tot)
                    and 80.0 <= w_tot <= 500.0
                    and abs(w_tot - round(w_tot, 2)) < 1e-4
                ):
                    return round(w_tot, 2)
    return None


def _measure_parallel_wall_segments(
    segs: list[tuple[float, float, float, float]],
) -> tuple[float, float, float, float, float] | None:
    """Infer `(x1, y1, x2, y2, thickness_mm)` from parallel/anti-parallel wall boundary segments (`80..500 mm` apart)."""
    long_segs = [s for s in segs if math.hypot(s[2] - s[0], s[3] - s[1]) >= 80.0]
    best_pair: tuple[float, tuple[float, float, float, float, float]] | None = None
    for i in range(len(long_segs)):
        ax1, ay1, ax2, ay2 = long_segs[i]
        la = math.hypot(ax2 - ax1, ay2 - ay1)
        ux, uy = (ax2 - ax1) / la, (ay2 - ay1) / la
        for j in range(i + 1, len(long_segs)):
            bx1, by1, bx2, by2 = long_segs[j]
            lb = math.hypot(bx2 - bx1, by2 - by1)
            ux_b, uy_b = (bx2 - bx1) / lb, (by2 - by1) / lb
            if abs(ux * uy_b - uy * ux_b) > 0.03:
                continue
            d_perp = abs((bx1 - ax1) * (-uy) + (by1 - ay1) * ux)
            if not (80.0 <= d_perp <= 500.0):
                continue
            # Require meaningful longitudinal overlap
            tb1 = (bx1 - ax1) * ux + (by1 - ay1) * uy
            tb2 = (bx2 - ax1) * ux + (by2 - ay1) * uy
            lo_t = max(0.0, min(tb1, tb2))
            hi_t = min(la, max(tb1, tb2))
            overlap = hi_t - lo_t
            if overlap < 0.5 * min(la, lb):
                continue
            signed_off = (bx1 - ax1) * (-uy) + (by1 - ay1) * ux
            nx_half = -uy * (0.5 * signed_off)
            ny_half = ux * (0.5 * signed_off)
            t_min = min(0.0, tb1, tb2)
            t_max = max(la, tb1, tb2)
            cx1 = ax1 + ux * t_min + nx_half
            cy1 = ay1 + uy * t_min + ny_half
            cx2 = ax1 + ux * t_max + nx_half
            cy2 = ay1 + uy * t_max + ny_half
            cand = (round(cx1, 2), round(cy1, 2), round(cx2, 2), round(cy2, 2), round(d_perp, 2))
            if best_pair is None or overlap > best_pair[0]:
                best_pair = (overlap, cand)
    return best_pair[1] if best_pair is not None else None


def _lwpoly_xy_points(ve: Any) -> list[tuple[float, float]]:
    """Extract WCS `(x, y)` vertices from `LWPOLYLINE` (handling mirrored `extrusion == (0, 0, -1)`)."""
    try:
        ext = ve.dxf.get("extrusion", None)
        if ext is not None and abs(float(ext[2]) + 1.0) < 1e-3:
            return [(float(v.x), float(v.y)) for v in ve.vertices_in_wcs()]
    except Exception:
        pass
    return [(float(p[0]), float(p[1])) for p in ve.get_points("xy")]


def _extract_segments_from_virtual_entities(virt_ents: list[Any]) -> list[tuple[float, float, float, float]]:
    segs: list[tuple[float, float, float, float]] = []
    for ve in virt_ents:
        dt = ve.dxftype()
        if dt == "LINE":
            segs.append(
                (float(ve.dxf.start.x), float(ve.dxf.start.y), float(ve.dxf.end.x), float(ve.dxf.end.y))
            )
        elif dt == "LWPOLYLINE":
            pts = _lwpoly_xy_points(ve)
            for p1, p2 in zip(pts, pts[1:]):
                segs.append((p1[0], p1[1], p2[0], p2[1]))
            if bool(ve.closed) and len(pts) >= 3 and math.hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1]) > 1e-4:
                segs.append((pts[-1][0], pts[-1][1], pts[0][0], pts[0][1]))
        elif dt == "POLYLINE":
            pts = [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in ve.vertices]
            for p1, p2 in zip(pts, pts[1:]):
                segs.append((p1[0], p1[1], p2[0], p2[1]))
            if bool(ve.is_closed) and len(pts) >= 3 and math.hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1]) > 1e-4:
                segs.append((pts[-1][0], pts[-1][1], pts[0][0], pts[0][1]))
        elif dt == "HATCH":
            for path in getattr(ve, "paths", ()):
                if hasattr(path, "vertices"):
                    pts = [(float(v[0]), float(v[1])) for v in path.vertices]
                    for p1, p2 in zip(pts, pts[1:]):
                        segs.append((p1[0], p1[1], p2[0], p2[1]))
                    if getattr(path, "is_closed", True) and len(pts) >= 3 and math.hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1]) > 1e-4:
                        segs.append((pts[-1][0], pts[-1][1], pts[0][0], pts[0][1]))
                elif hasattr(path, "edges"):
                    for edge in path.edges:
                        if hasattr(edge, "start") and hasattr(edge, "end"):
                            segs.append(
                                (float(edge.start[0]), float(edge.start[1]), float(edge.end[0]), float(edge.end[1]))
                            )
        elif dt in {"SOLID", "TRACE"}:
            s_pts: list[tuple[float, float]] = []
            for vname in ("vtx0", "vtx1", "vtx3", "vtx2"):
                if ve.dxf.hasattr(vname):
                    vv = ve.dxf.get(vname)
                    s_pts.append((float(vv.x), float(vv.y)))
            if len(s_pts) >= 3:
                for p1, p2 in zip(s_pts, s_pts[1:]):
                    if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-4:
                        segs.append((p1[0], p1[1], p2[0], p2[1]))
                if math.hypot(s_pts[-1][0] - s_pts[0][0], s_pts[-1][1] - s_pts[0][1]) > 1e-4:
                    segs.append((s_pts[-1][0], s_pts[-1][1], s_pts[0][0], s_pts[0][1]))
    return segs


def _decode_wall_with_thickness_from_shifted(
    shifted: list[bytes],
    coord_bounds: tuple[float, float, float, float],
    virt_ents: list[Any] | None = None,
) -> tuple[float, float, float, float, float, float] | None:
    """Decode `(x1, y1, x2, y2, z_mm, half_thickness_mm)` from proxy graphics and/or XOR `<6d` bitstream."""
    virt_segs = _extract_segments_from_virtual_entities(virt_ents or [])
    virt_parallel = _measure_parallel_wall_segments(virt_segs) if virt_segs else None

    best_score = -10_000
    best_res: tuple[float, float, float, float, float, bytes, int, int] | None = None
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
                    best_res = (round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2), round(z1, 2), sb, pos, mask)

    if best_res is not None:
        x1, y1, x2, y2, z_mm, win_sb, win_pos, win_mask = best_res
        if virt_parallel is not None:
            half_t = round(0.5 * virt_parallel[4], 2)
        else:
            bin_thk = _extract_wall_thickness_near_6d(win_sb, win_pos, win_mask)
            half_t = round(0.5 * bin_thk, 2) if bin_thk is not None else _DEFAULT_WALL_HALF_THICKNESS_MM
        return (x1, y1, x2, y2, z_mm, half_t)

    if virt_parallel is not None:
        cx1, cy1, cx2, cy2, thk = virt_parallel
        return (cx1, cy1, cx2, cy2, 0.0, round(0.5 * thk, 2))

    # Fallback: scan unmasked/0x5B-masked 2D `<4d` parallel segment pairs in binary payload
    xmin, ymin, xmax, ymax = coord_bounds
    for sb in shifted[:2]:
        for mask in (0x00, 0x5B):
            dec_sb = bytes(b ^ mask for b in sb) if mask else sb
            cand_segs: list[tuple[float, float, float, float]] = []
            for pos in range(0, len(dec_sb) - 32 + 1, 8):
                sx1, sy1, sx2, sy2 = struct.unpack_from("<4d", dec_sb, pos)
                if (
                    all(math.isfinite(v) for v in (sx1, sy1, sx2, sy2))
                    and xmin <= sx1 <= xmax
                    and ymin <= sy1 <= ymax
                    and xmin <= sx2 <= xmax
                    and ymin <= sy2 <= ymax
                    and 80.0 <= math.hypot(sx2 - sx1, sy2 - sy1) <= _MAX_SINGLE_WALL_LEN_MM
                    and all(v == 0.0 or abs(v) >= 1e-3 for v in (sx1, sy1, sx2, sy2))
                ):
                    cand_segs.append((sx1, sy1, sx2, sy2))
            par = _measure_parallel_wall_segments(cand_segs)
            if par is not None:
                return (par[0], par[1], par[2], par[3], 0.0, round(0.5 * par[4], 2))
    return None


def _decode_wall_from_shifted(
    shifted: list[bytes],
    coord_bounds: tuple[float, float, float, float],
) -> tuple[float, float, float, float, float] | None:
    """Decode XOR-masked `<6d` `(x1, y1, z1, x2, y2, z2)` wall endpoints supporting both zero and non-zero `z`."""
    res = _decode_wall_with_thickness_from_shifted(shifted, coord_bounds)
    if res is None:
        return None
    return (res[0], res[1], res[2], res[3], res[4])


def _has_plausible_trailing_field(sb: bytes, after_xy_pos: int) -> bool:
    """Return True if bytes right after `<2d` `(x, y)` look like aligned CAD dimensions, null padding, or text."""
    rem = sb[after_xy_pos:]
    if len(rem) >= 8:
        if rem[:8] == b"\x00" * 8:
            return True
        v_nxt = struct.unpack_from("<d", rem, 0)[0]
        if math.isfinite(v_nxt) and 10.0 <= abs(v_nxt) <= 50000.0 and abs(v_nxt - round(v_nxt, 2)) < 1e-4:
            return True
    if len(rem) >= 4:
        u0 = rem[0] | (rem[1] << 8)
        if 0x4E00 <= u0 <= 0x9FFF:
            return True
        if 0xE4 <= rem[0] <= 0xE9 and 0x80 <= rem[1] <= 0xBF and 0x80 <= rem[2] <= 0xBF:
            return True
        if 0xB0 <= rem[0] <= 0xF7 and 0xA1 <= rem[1] <= 0xFE:
            return True
    if len(rem) >= 3:
        b0 = rem[0]
        if 0x30 <= b0 <= 0x39 or 0x41 <= b0 <= 0x5A or 0x61 <= b0 <= 0x7A:
            if rem[1] == 0 and len(rem) >= 4 and (0x20 <= rem[2] <= 0x7E or 0x4E <= rem[3] <= 0x9F):
                return True
            if 0x20 <= rem[1] <= 0x7E:
                return True
    return False


def _count_trailing_col_dims(sb: bytes, pos_after_xy: int, *, max_dims: int = 2) -> int:
    """Count consecutive plausible column section dimensions (`150..2500 mm`) starting at `pos_after_xy`."""
    cnt = 0
    for k in range(max_dims):
        off = pos_after_xy + 8 * k
        if off + 8 > len(sb):
            break
        v = struct.unpack_from("<d", sb, off)[0]
        if math.isfinite(v) and 150.0 <= v <= 2500.0 and abs(v - round(v, 1)) < 1e-4:
            cnt += 1
        else:
            break
    return cnt


def _column_pair_candidates(
    shifted: list[bytes],
    coord_bounds: tuple[float, float, float, float],
) -> list[tuple[int, int, float, float]]:
    """Collect possible XY and XYZ records preceding two consecutive dimensions.

    Every little-endian double in the accepted [150, 2500] mm range has
    high byte 0x40. Scan all byte alignments, then leave exact dimension,
    elevation and tie checks to the regular scorer.
    """
    xmin, ymin, xmax, ymax = coord_bounds
    candidates = []
    for si, sb in enumerate(shifted):
        if si and sb == shifted[0]:
            continue
        starts: set[int] = set()
        # Skip two doubles for XY and seven low bytes of the first dimension.
        high = sb.find(b"\x40", 23, len(sb) - 8)
        while high >= 0:
            if sb[high + 8] == 0x40 and 0x62 <= sb[high - 1] <= 0xA3:
                starts.add(high - 23)
                if high >= 31:
                    starts.add(high - 31)
            high = sb.find(b"\x40", high + 1, len(sb) - 8)
        for pos in sorted(starts):
            x, y, z_or_dim = struct.unpack_from("<3d", sb, pos)
            if (
                math.isfinite(x) and math.isfinite(y)
                and xmin <= x <= xmax and ymin <= y <= ymax
                and (x == 0.0 or abs(x) >= 1e-2)
                and (y == 0.0 or abs(y) >= 1e-2)
                and (x != 0.0 or y != 0.0 or z_or_dim != 0.0)
            ):
                candidates.append((si, pos, x, y))
    return candidates


def _scan_fallback_2d_point(
    shifted: list[bytes],
    coord_bounds: tuple[float, float, float, float],
    *,
    max_col_dims: int = 0,
) -> tuple[tuple[float, float], int, int] | None:
    """Scan `<2d` / `<3d` coordinate records across shifted views."""
    if max_col_dims >= 2:
        pairs = _column_pair_candidates(shifted, coord_bounds)
        if pairs:
            best, _ = _score_fallback_points(shifted, pairs, max_col_dims)
            # Any record with fewer than two dimensions scores at most
            # alignment 50 + one dimension (60+15) + shift 25 + XY 20+15.
            # Ties must still be resolved in full original stream order.
            if best is not None and best[0] > 50 + 60 + 15 + 25 + 20 + 15:
                return best[1], best[2], best[3]

    xmin, ymin, xmax, ymax = coord_bounds
    chunks: list[bytes] = []
    spans: list[tuple[int, int, int, int]] = []  # (d_start, d_end_pairs, si, off)
    cur_d = 0
    seen_first_sb: bytes | None = None
    for si, sb in enumerate(shifted):
        sb_len = len(sb)
        if sb_len < 16:
            continue
        if si == 0:
            seen_first_sb = sb
        elif sb == seen_first_sb:
            # Identical unshifted buffer at si > 0 always scores strictly below si == 0
            continue
        for off in range(8):
            n_d = (sb_len - off) // 8
            if n_d < 2:
                continue
            spans.append((cur_d, cur_d + n_d - 1, si, off))
            chunks.append(sb[off : off + n_d * 8])
            chunks.append(_NAN_F8_SEP)
            cur_d += n_d + 1

    if not spans:
        return None

    arr = np.frombuffer(b"".join(chunks), dtype="<f8")
    xs = arr[:-1]
    ys = arr[1:]
    # Exclude interior runs of all-zero padding `(0.0, 0.0)` followed by `0.0` (keep `(0,0)` only before non-zero dims/z)
    next_nonzero = np.empty(xs.shape, dtype=bool)
    if arr.size >= 3:
        next_nonzero[:-1] = arr[2:] != 0.0
        next_nonzero[-1] = False
    else:
        next_nonzero[:] = False
    both_zero = (xs == 0.0) & (ys == 0.0)
    mask = (
        np.isfinite(xs)
        & np.isfinite(ys)
        & (xs >= xmin)
        & (xs <= xmax)
        & (ys >= ymin)
        & (ys <= ymax)
        & ((~both_zero) | next_nonzero)
        & ((xs == 0.0) | (np.abs(xs) >= 1e-2))
        & ((ys == 0.0) | (np.abs(ys) >= 1e-2))
    )
    hit_idxs = np.flatnonzero(mask)
    if hit_idxs.size == 0:
        for si_z, sb_z in enumerate(shifted):
            z_off = sb_z.find(b"\x00" * 16, 16)
            if z_off >= 16 and xmin <= 0.0 <= xmax and ymin <= 0.0 <= ymax:
                return ((0.0, 0.0), si_z, z_off + 16)
        return None

    cands_ordered: list[tuple[int, int, float, float]] = []
    span_i = 0
    n_spans = len(spans)
    for idx in hit_idxs.tolist():
        while span_i + 1 < n_spans and idx >= spans[span_i][1]:
            span_i += 1
        d0, _d1, si, off = spans[span_i]
        pos = off + (idx - d0) * 8
        cands_ordered.append((si, pos, float(arr[idx]), float(arr[idx + 1])))
    cands_ordered.sort(key=lambda item: (item[0], item[1]))

    best_cand, zero_cand = _score_fallback_points(shifted, cands_ordered, max_col_dims)
    if best_cand is not None:
        return (best_cand[1], best_cand[2], best_cand[3])
    if zero_cand is not None:
        return zero_cand
    if xmin <= 0.0 <= xmax and ymin <= 0.0 <= ymax:
        for si_z, sb_z in enumerate(shifted):
            z_off = sb_z.find(b"\x00" * 16, 16)
            if z_off >= 16:
                return ((0.0, 0.0), si_z, z_off + 16)
    return None


def _score_fallback_points(
    shifted: list[bytes],
    cands_ordered: list[tuple[int, int, float, float]],
    max_col_dims: int,
) -> tuple[tuple[int, tuple[float, float], int, int] | None, tuple[tuple[float, float], int, int] | None]:
    best_cand: tuple[int, tuple[float, float], int, int] | None = None
    zero_cand: tuple[tuple[float, float], int, int] | None = None
    min_req_zero_dims = max(1, max_col_dims)
    for si, pos, x, y in cands_ordered:
        sb = shifted[si]
        trailing_dims = _count_trailing_col_dims(sb, pos + 16, max_dims=max_col_dims)
        dims_after_z = 0
        has_3d_z = False
        if (
            max_col_dims >= 1
            and trailing_dims == 0
            and (pos >= 24 or pos == 0)
            and pos + 24 + 8 * max_col_dims <= len(sb)
        ):
            z_val = struct.unpack_from("<d", sb, pos + 16)[0]
            if math.isfinite(z_val) and (
                z_val == 0.0 or (100.0 <= abs(z_val) <= 200000.0 and abs(z_val - round(z_val, 1)) < 1e-4)
            ):
                dims_after_z = _count_trailing_col_dims(sb, pos + 24, max_dims=max_col_dims)
                if dims_after_z >= max_col_dims:
                    has_3d_z = True

        eff_dims = dims_after_z if has_3d_z else trailing_dims
        after_xy_pos = (pos + 24) if has_3d_z else (pos + 16)

        if x == 0.0 and y == 0.0:
            if zero_cand is None and pos >= 16:
                zero_cand = ((0.0, 0.0), si, after_xy_pos)
            if eff_dims == 0:
                continue
            if pos < 16 and eff_dims < min_req_zero_dims:
                continue

        sc = -(pos // 8)
        if pos == 0 or (pos >= 8 and sb[pos - 8 : pos] == b"\x00" * 8):
            sc += 50
        if eff_dims >= 2:
            sc += 160 + (20 if has_3d_z else 0)
            after_wh = after_xy_pos + 16
            if after_wh + 8 <= len(sb):
                v_tail = struct.unpack_from("<d", sb, after_wh)[0]
                if sb[after_wh : after_wh + 8] == b"\x00" * 8 or (math.isfinite(v_tail) and abs(v_tail) < 360.0):
                    sc += 25
                else:
                    sc -= 60
        elif eff_dims == 1:
            sc += 60 + (15 if has_3d_z else 0)
            after_d = after_xy_pos + 8
            if max_col_dims == 1 and after_d + 8 <= len(sb):
                if sb[after_d : after_d + 8] == b"\x00" * 8:
                    sc += 35
        elif _has_plausible_trailing_field(sb, pos + 16):
            sc += 45
        if si == 0:
            sc += 25 if (pos % 8 == 0) else 12
        if math.hypot(x, y) >= 50.0:
            sc += 20
        if abs(x) >= 1.0 and abs(y) >= 1.0:
            sc += 15
        if x == 0.0 and y == 0.0:
            if not has_3d_z:
                sc -= 15
        elif x == 0.0 or y == 0.0:
            sc -= 5

        if best_cand is None or sc > best_cand[0]:
            best_cand = (sc, (round(x, 4), round(y, 4)), si, after_xy_pos)
    return best_cand, zero_cand


def _clean_polygon_vertices(
    raw_pts: Sequence[tuple[float, float]],
    *,
    dedup_tol_mm: float = 0.5,
) -> list[tuple[float, float]]:
    """Deduplicate near-identical consecutive vertices and remove collinear midpoint splits on a closed loop."""
    pts: list[tuple[float, float]] = []
    for px, py in raw_pts:
        if not (math.isfinite(px) and math.isfinite(py)):
            continue
        if pts and math.hypot(px - pts[-1][0], py - pts[-1][1]) <= dedup_tol_mm:
            continue
        pts.append((float(px), float(py)))
    while len(pts) >= 2 and math.hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1]) <= dedup_tol_mm:
        pts.pop()
    changed = True
    while changed and len(pts) >= 4:
        changed = False
        n = len(pts)
        for i in range(n):
            p_prev = pts[(i - 1) % n]
            p_cur = pts[i]
            p_next = pts[(i + 1) % n]
            v1x, v1y = p_cur[0] - p_prev[0], p_cur[1] - p_prev[1]
            v2x, v2y = p_next[0] - p_cur[0], p_next[1] - p_cur[1]
            l1 = math.hypot(v1x, v1y)
            l2 = math.hypot(v2x, v2y)
            if l1 <= dedup_tol_mm or l2 <= dedup_tol_mm:
                pts.pop(i)
                changed = True
                break
            sin_turn = abs(v1x * v2y - v1y * v2x) / (l1 * l2)
            if sin_turn < 1e-3:
                pts.pop(i)
                changed = True
                break
    return pts


def _polygon_area_and_centroid(pts: Sequence[tuple[float, float]]) -> tuple[float, float, float]:
    """Return `(abs_area, cx, cy)` via the shoelace formula."""
    n = len(pts)
    if n == 0:
        return (0.0, 0.0, 0.0)
    if n < 3:
        return (0.0, sum(p[0] for p in pts) / n, sum(p[1] for p in pts) / n)
    twice_a = 0.0
    cx_acc = 0.0
    cy_acc = 0.0
    for i in range(n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % n]
        cr = x0 * y1 - x1 * y0
        twice_a += cr
        cx_acc += (x0 + x1) * cr
        cy_acc += (y0 + y1) * cr
    area = 0.5 * abs(twice_a)
    if abs(twice_a) <= 1e-6:
        return (0.0, sum(p[0] for p in pts) / n, sum(p[1] for p in pts) / n)
    return (area, cx_acc / (3.0 * twice_a), cy_acc / (3.0 * twice_a))


def _convex_hull_2d(pts: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    """Compute 2D CCW convex hull (Andrew's monotone chain), dropping collinear edge points."""
    uniq_map: dict[tuple[int, int], tuple[float, float]] = {}
    for px, py in pts:
        if math.isfinite(px) and math.isfinite(py):
            uniq_map.setdefault((int(round(px * 100.0)), int(round(py * 100.0))), (float(px), float(py)))
    sorted_pts = sorted(uniq_map.values())
    if len(sorted_pts) <= 2:
        return sorted_pts

    def _cross(o: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[tuple[float, float]] = []
    for p in sorted_pts:
        while len(lower) >= 2 and _cross(lower[-2], lower[-1], p) <= 1e-4:
            lower.pop()
        lower.append(p)
    upper: list[tuple[float, float]] = []
    for p in reversed(sorted_pts):
        while len(upper) >= 2 and _cross(upper[-2], upper[-1], p) <= 1e-4:
            upper.pop()
        upper.append(p)
    return _clean_polygon_vertices(lower[:-1] + upper[:-1], dedup_tol_mm=0.25)


def _normalize_rect_angle_deg(angle_deg: float) -> float:
    """Normalize an undirected edge angle modulo 180° into `(-90.0, 90.0]`."""
    a = ((angle_deg + 90.0) % 180.0) - 90.0
    if a <= -90.0 + 1e-9:
        a += 180.0
    return 0.0 if abs(a) < 1e-5 else round(a, 4)


def _minimum_area_obb_2d(
    pts: Sequence[tuple[float, float]],
    *,
    ref_edge: tuple[float, float] | None = None,
) -> tuple[float, float, float, float, float, tuple[tuple[float, float], ...]] | None:
    """Compute exact minimum-area 2D oriented bounding box `(cx, cy, width_mm, height_mm, rotation_deg, corners)`."""
    hull = _convex_hull_2d(pts)
    if len(hull) < 3:
        return None

    best_area = float("inf")
    best_fit: tuple[tuple[float, float], float, float, float, float] | None = None
    nh = len(hull)
    for i in range(nh):
        x0, y0 = hull[i]
        x1, y1 = hull[(i + 1) % nh]
        el = math.hypot(x1 - x0, y1 - y0)
        if el < 1e-4:
            continue
        ux, uy = (x1 - x0) / el, (y1 - y0) / el
        vx, vy = -uy, ux
        us = [px * ux + py * uy for px, py in hull]
        vs = [px * vx + py * vy for px, py in hull]
        u_min, u_max = min(us), max(us)
        v_min, v_max = min(vs), max(vs)
        su = u_max - u_min
        sv = v_max - v_min
        area = su * sv
        if area < best_area - 1e-4:
            best_area = area
            best_fit = ((ux, uy), 0.5 * (u_min + u_max), 0.5 * (v_min + v_max), su, sv)

    if best_fit is None:
        return None
    (ux, uy), u_mid, v_mid, su, sv = best_fit
    vx, vy = -uy, ux
    cx = u_mid * ux + v_mid * vx
    cy = u_mid * uy + v_mid * vy

    # Axis-aligned fast path (`0°` mod `90°`): always map X-span -> width_mm, Y-span -> height_mm, rotation_deg -> 0.0
    if abs(uy) < 1e-3 or abs(ux) < 1e-3:
        if abs(uy) < 1e-3:
            w_mm, h_mm = su, sv
        else:
            w_mm, h_mm = sv, su
        rx, ry = 0.5 * w_mm, 0.5 * h_mm
        corners = (
            (round(cx - rx, 4), round(cy - ry, 4)),
            (round(cx + rx, 4), round(cy - ry, 4)),
            (round(cx + rx, 4), round(cy + ry, 4)),
            (round(cx - rx, 4), round(cy + ry, 4)),
        )
        return (round(cx, 2), round(cy, 2), round(w_mm, 2), round(h_mm, 2), 0.0, corners)

    choose_u = True
    if ref_edge is not None:
        rl = math.hypot(ref_edge[0], ref_edge[1])
        if rl > 1.0:
            rux, ruy = ref_edge[0] / rl, ref_edge[1] / rl
            sin_u = abs(rux * uy - ruy * ux)
            sin_v = abs(rux * vy - ruy * vx)
            if sin_u < 0.03 or sin_v < 0.03:
                choose_u = sin_u <= sin_v
    else:
        ang_u_norm = _normalize_rect_angle_deg(math.degrees(math.atan2(uy, ux)))
        choose_u = -45.0 < ang_u_norm <= 45.0

    if choose_u:
        e1x, e1y, w_mm, h_mm = ux, uy, su, sv
    else:
        e1x, e1y, w_mm, h_mm = vx, vy, sv, su

    rot_deg = _normalize_rect_angle_deg(math.degrees(math.atan2(e1y, e1x)))
    ang_rad = math.radians(rot_deg)
    c_a, s_a = math.cos(ang_rad), math.sin(ang_rad)
    rx, ry = 0.5 * w_mm, 0.5 * h_mm
    corners = tuple(
        (round(cx + sx * rx * c_a - sy * ry * s_a, 4), round(cy + sx * rx * s_a + sy * ry * c_a, 4))
        for sx, sy in ((-1.0, -1.0), (1.0, -1.0), (1.0, 1.0), (-1.0, 1.0))
    )
    return (round(cx, 2), round(cy, 2), round(w_mm, 2), round(h_mm, 2), rot_deg, corners)


def _trace_closed_polygon_from_segments(
    segs: Sequence[tuple[float, float, float, float]],
    *,
    snap_tol_mm: float = 0.6,
) -> list[tuple[float, float]] | None:
    """Reconstruct an ordered simple closed polygon loop from `LINE` segments when vertices have degree 2."""
    nodes: list[tuple[float, float]] = []

    def _node_id(px: float, py: float) -> int:
        for idx, (nx, ny) in enumerate(nodes):
            if math.hypot(px - nx, py - ny) <= snap_tol_mm:
                return idx
        nodes.append((px, py))
        return len(nodes) - 1

    adj: dict[int, list[int]] = {}
    seen_edges: set[tuple[int, int]] = set()
    first_directed: tuple[int, int] | None = None
    for x1, y1, x2, y2 in segs:
        if math.hypot(x2 - x1, y2 - y1) <= snap_tol_mm:
            continue
        u = _node_id(x1, y1)
        v = _node_id(x2, y2)
        if u == v:
            continue
        ek = (min(u, v), max(u, v))
        if ek in seen_edges:
            continue
        seen_edges.add(ek)
        adj.setdefault(u, []).append(v)
        adj.setdefault(v, []).append(u)
        if first_directed is None:
            first_directed = (u, v)

    if len(adj) < 3 or first_directed is None or any(len(nb) != 2 for nb in adj.values()):
        return None

    start_u, next_u = first_directed
    order = [start_u]
    prev_u = start_u
    cur_u = next_u
    while cur_u != start_u and len(order) <= len(adj):
        order.append(cur_u)
        nbs = adj[cur_u]
        cand_nxt = nbs[0] if nbs[1] == prev_u else nbs[1]
        prev_u, cur_u = cur_u, cand_nxt

    if cur_u != start_u or len(order) != len(adj):
        return None
    cleaned = _clean_polygon_vertices([nodes[idx] for idx in order], dedup_tol_mm=snap_tol_mm)
    return cleaned if len(cleaned) >= 3 else None


def _decode_column_from_virtual_entities(
    handle_s: str,
    virt_ents: list[Any],
    block_name: str | None,
) -> DecodedColumn | None:
    """Decode `TDbColumn` from `virtual_entities()` preserving exact rotated rectangle or polygonal vertices."""
    for ve in virt_ents:
        if ve.dxftype() == "CIRCLE":
            d_mm = round(2.0 * abs(float(ve.dxf.radius)), 2)
            if 150.0 <= d_mm <= 3500.0:
                return DecodedColumn(
                    handle=handle_s,
                    x=round(float(ve.dxf.center.x), 2),
                    y=round(float(ve.dxf.center.y), 2),
                    size_mm=d_mm,
                    width_mm=d_mm,
                    height_mm=d_mm,
                    shape="circle",
                    block_name=block_name,
                )

    closed_contours: list[list[tuple[float, float]]] = []
    for ve in virt_ents:
        dt = ve.dxftype()
        if dt == "LWPOLYLINE":
            pts = _lwpoly_xy_points(ve)
            if (bool(ve.closed) and len(pts) >= 3) or (
                len(pts) >= 4 and math.hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1]) <= 1.0
            ):
                cl = _clean_polygon_vertices(pts)
                if len(cl) >= 3:
                    closed_contours.append(cl)
        elif dt == "POLYLINE":
            pts = [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in ve.vertices]
            if (bool(ve.is_closed) and len(pts) >= 3) or (
                len(pts) >= 4 and math.hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1]) <= 1.0
            ):
                cl = _clean_polygon_vertices(pts)
                if len(cl) >= 3:
                    closed_contours.append(cl)
        elif dt == "HATCH":
            for path in getattr(ve, "paths", ()):
                if hasattr(path, "vertices"):
                    pts = [(float(v[0]), float(v[1])) for v in path.vertices]
                    if (getattr(path, "is_closed", True) and len(pts) >= 3) or (
                        len(pts) >= 4 and math.hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1]) <= 1.0
                    ):
                        cl = _clean_polygon_vertices(pts)
                        if len(cl) >= 3:
                            closed_contours.append(cl)
                elif hasattr(path, "edges"):
                    p_segs = [
                        (float(e.start[0]), float(e.start[1]), float(e.end[0]), float(e.end[1]))
                        for e in path.edges
                        if hasattr(e, "start") and hasattr(e, "end")
                    ]
                    traced = _trace_closed_polygon_from_segments(p_segs)
                    if traced is not None:
                        closed_contours.append(traced)
        elif dt in {"SOLID", "TRACE"}:
            s_pts = [
                (float(ve.dxf.get(vn).x), float(ve.dxf.get(vn).y))
                for vn in ("vtx0", "vtx1", "vtx3", "vtx2")
                if ve.dxf.hasattr(vn)
            ]
            cl = _clean_polygon_vertices(s_pts)
            if len(cl) >= 3:
                closed_contours.append(cl)

    virt_segs = _extract_segments_from_virtual_entities(virt_ents)
    if not closed_contours and len(virt_segs) >= 3:
        traced_loop = _trace_closed_polygon_from_segments(virt_segs)
        if traced_loop is not None:
            closed_contours.append(traced_loop)

    best_poly_cand: tuple[float, DecodedColumn] | None = None
    for contour in closed_contours:
        poly_area, poly_cx, poly_cy = _polygon_area_and_centroid(contour)
        if poly_area < 150.0 * 150.0 * 0.15:
            continue
        ref_e = (contour[1][0] - contour[0][0], contour[1][1] - contour[0][1]) if len(contour) >= 2 else None
        obb = _minimum_area_obb_2d(contour, ref_edge=ref_e)
        if obb is None:
            continue
        obb_cx, obb_cy, w_obb, h_obb, rot_deg, obb_corners = obb
        if not (150.0 <= min(w_obb, h_obb) and max(w_obb, h_obb) <= 3500.0):
            continue
        obb_area = w_obb * h_obb
        if poly_area < 0.15 * obb_area:
            continue
        if len(contour) == 4 and abs(poly_area - obb_area) <= 0.02 * obb_area:
            verts_out = obb_corners
            cx_out, cy_out = obb_cx, obb_cy
        else:
            verts_out = tuple((round(px, 4), round(py, 4)) for px, py in contour)
            cx_out, cy_out = round(poly_cx, 2), round(poly_cy, 2)
        cand_col = DecodedColumn(
            handle=handle_s,
            x=cx_out,
            y=cy_out,
            size_mm=max(w_obb, h_obb),
            width_mm=w_obb,
            height_mm=h_obb,
            shape="rect",
            block_name=block_name,
            rotation_deg=rot_deg,
            vertices=verts_out,
        )
        if best_poly_cand is None or poly_area > best_poly_cand[0]:
            best_poly_cand = (poly_area, cand_col)

    if best_poly_cand is not None:
        return best_poly_cand[1]

    if virt_segs:
        all_pts = [(s[0], s[1]) for s in virt_segs] + [(s[2], s[3]) for s in virt_segs]
        obb0 = _minimum_area_obb_2d(all_pts)
        if obb0 is not None:
            _, _, w0, h0, _, _ = obb0
            ref_seg_edge: tuple[float, float] | None = None
            for sx1, sy1, sx2, sy2 in virt_segs:
                sl = math.hypot(sx2 - sx1, sy2 - sy1)
                if abs(sl - w0) <= 3.0 or abs(sl - h0) <= 3.0:
                    ref_seg_edge = (sx2 - sx1, sy2 - sy1)
                    break
            obb = _minimum_area_obb_2d(all_pts, ref_edge=ref_seg_edge) or obb0
            obb_cx, obb_cy, w_obb, h_obb, rot_deg, obb_corners = obb
            if 150.0 <= min(w_obb, h_obb) and max(w_obb, h_obb) <= 3500.0:
                hull_pts = _convex_hull_2d(all_pts)
                hull_area, hull_cx, hull_cy = _polygon_area_and_centroid(hull_pts)
                obb_area = w_obb * h_obb
                if len(hull_pts) >= 5 and 0.50 * obb_area <= hull_area < 0.96 * obb_area:
                    verts_out = tuple((round(px, 4), round(py, 4)) for px, py in hull_pts)
                    cx_out, cy_out = round(hull_cx, 2), round(hull_cy, 2)
                else:
                    verts_out = obb_corners
                    cx_out, cy_out = obb_cx, obb_cy
                return DecodedColumn(
                    handle=handle_s,
                    x=cx_out,
                    y=cy_out,
                    size_mm=max(w_obb, h_obb),
                    width_mm=w_obb,
                    height_mm=h_obb,
                    shape="rect",
                    block_name=block_name,
                    rotation_deg=rot_deg,
                    vertices=verts_out,
                )
    return None


def _extract_binary_column_rotation_deg(sb: bytes, after_dims_pos: int) -> float:
    """Extract optional trailing rotation angle (`rad` in `[-2π, 2π]` or `deg` in `(-360°, 360°)`) after `<2d` `(w, h)`."""
    if after_dims_pos < 0 or after_dims_pos + 8 > len(sb):
        return 0.0
    raw_ang = struct.unpack_from("<d", sb, after_dims_pos)[0]
    if not math.isfinite(raw_ang) or abs(raw_ang) < 1e-6:
        return 0.0
    if 0.0 < abs(raw_ang) <= 2.0 * math.pi + 1e-6:
        # Clean terminating decimal degree inputs (e.g. `0.48`, `1.10`, `2.5`, `5.0`) stay in degrees;
        # transcendental `math.radians(deg)` / `atan2` values decode from radians!
        is_clean_decimal_deg = abs(raw_ang - round(raw_ang, 4)) <= 1e-9
        is_irrational_rad = (
            abs(raw_ang - round(raw_ang, 6)) > 1e-11
            or abs(raw_ang - round(raw_ang, 10)) > 1e-13
        )
        if not is_clean_decimal_deg and is_irrational_rad:
            deg_from_rad = math.degrees(raw_ang)
            if abs(deg_from_rad) >= 0.05:
                return _normalize_rect_angle_deg(deg_from_rad)
        deg_cand = math.degrees(raw_ang)
        if not is_clean_decimal_deg and abs(deg_cand) >= 1.0 and abs(deg_cand - round(deg_cand * 2.0) / 2.0) <= 1e-4:
            return _normalize_rect_angle_deg(deg_cand)
    if 0.05 <= abs(raw_ang) < 360.0:
        return _normalize_rect_angle_deg(raw_ang)
    return 0.0


def _rotated_rect_vertices(
    cx: float,
    cy: float,
    width_mm: float,
    height_mm: float,
    rotation_deg: float,
) -> tuple[tuple[float, float], ...]:
    ang_rad = math.radians(rotation_deg)
    c_a, s_a = math.cos(ang_rad), math.sin(ang_rad)
    rx, ry = 0.5 * width_mm, 0.5 * height_mm
    return tuple(
        (round(cx + sx * rx * c_a - sy * ry * s_a, 4), round(cy + sx * rx * s_a + sy * ry * c_a, 4))
        for sx, sy in ((-1.0, -1.0), (1.0, -1.0), (1.0, 1.0), (-1.0, 1.0))
    )


def _decode_column_entity(
    handle_s: str,
    shifted: list[bytes],
    head_bits: int,
    coord_bounds: tuple[float, float, float, float],
    virt_ents: list[Any],
    block_name: str | None,
) -> DecodedColumn | None:
    """Decode `TDbColumn` from proxy graphics (`CIRCLE` / rotated `LWPOLYLINE` / polygon) or binary section parameters."""
    # 1. Proxy graphics stream (`virtual_entities`) gives exact circular diameter, rotated rectangle, or polygon
    virt_col = _decode_column_from_virtual_entities(handle_s, virt_ents, block_name)
    if virt_col is not None:
        return virt_col

    # 2. Binary `2BD` or `<2d` center + section dimensions (+ optional rotation angle)
    has_circle_hint = any(tok in shifted[0].upper() for tok in (b"CIRC", b"ROUND", b"CYL"))
    max_col_dims = 1 if has_circle_hint else 2
    pts_primary = _scan_first_2bd_with_spans(shifted, head_bits, 450, 620, coord_bounds)
    pts = pts_primary or _scan_first_2bd_with_spans(shifted, head_bits, 128, min(head_bits, 960), coord_bounds)
    fb = _scan_fallback_2d_point(shifted, coord_bounds, max_col_dims=max_col_dims)
    scan_after_byte = 76
    scan_shift_idx = 0
    xy_start_bit = 0
    xy_end_bit = 0
    prim_trivial = bool(pts_primary) and abs(pts_primary[0][0][0]) <= 1.0 and abs(pts_primary[0][0][1]) <= 1.0
    fb_has_dims = fb is not None and _count_trailing_col_dims(shifted[fb[1]], fb[2], max_dims=max_col_dims) >= 1
    if pts_primary and not (prim_trivial and fb is not None and (math.hypot(fb[0][0], fb[0][1]) > 10.0 or fb_has_dims)):
        (cx, cy), xy_start_bit, xy_end_bit = pts_primary[0]
        scan_after_byte = max(76, (xy_end_bit + 7) // 8)
    elif fb is not None and (math.hypot(fb[0][0], fb[0][1]) > 10.0 or fb_has_dims):
        (cx, cy), scan_shift_idx, scan_after_byte = fb
        xy_start_bit = max(0, (scan_after_byte - 16) * 8 + scan_shift_idx)
        xy_end_bit = scan_after_byte * 8 + scan_shift_idx
    elif pts:
        (cx, cy), xy_start_bit, xy_end_bit = pts[0]
        scan_after_byte = (xy_end_bit + 7) // 8
    elif fb is not None:
        (cx, cy), scan_shift_idx, scan_after_byte = fb
        xy_start_bit = max(0, (scan_after_byte - 16) * 8 + scan_shift_idx)
        xy_end_bit = scan_after_byte * 8 + scan_shift_idx
    else:
        return None

    has_circle_hint = any(tok in shifted[0].upper() for tok in (b"CIRC", b"ROUND", b"CYL"))
    sec_dims: list[float] = []
    sec_rot_deg = 0.0
    for si in (scan_shift_idx, *[k for k in range(8) if k != scan_shift_idx]):
        sb = shifted[si]
        start_b = scan_after_byte if (si == scan_shift_idx and scan_after_byte + 8 <= len(sb)) else 16
        pos = max(0, start_b)
        found_here: list[float] = []
        end_pos_here = pos
        while pos + 8 <= min(len(sb), start_b + 140):
            cand_bit0 = pos * 8 + si
            cand_bit1 = cand_bit0 + 64
            if not (cand_bit1 <= xy_start_bit or cand_bit0 >= xy_end_bit):
                pos += 1
                continue
            val = struct.unpack_from("<d", sb, pos)[0]
            if (
                math.isfinite(val)
                and 150.0 <= val <= 2500.0
                and abs(val - round(val, 1)) < 1e-4
            ):
                found_here.append(round(val, 2))
                pos += 8
                end_pos_here = pos
                if len(found_here) >= 2:
                    break
                continue
            pos += 1
        if len(found_here) > len(sec_dims):
            sec_dims = found_here
            if len(found_here) >= 2:
                sec_rot_deg = _extract_binary_column_rotation_deg(sb, end_pos_here)
        if len(sec_dims) >= 2:
            break

    if len(sec_dims) >= 2 and not has_circle_hint:
        w_mm, h_mm = sec_dims[0], sec_dims[1]
        bin_verts = _rotated_rect_vertices(cx, cy, w_mm, h_mm, sec_rot_deg) if abs(sec_rot_deg) > 1e-6 else ()
        return DecodedColumn(
            handle=handle_s,
            x=cx,
            y=cy,
            size_mm=max(w_mm, h_mm),
            width_mm=w_mm,
            height_mm=h_mm,
            shape="rect",
            block_name=block_name,
            rotation_deg=sec_rot_deg,
            vertices=bin_verts,
        )
    if len(sec_dims) == 1 or (has_circle_hint and sec_dims):
        d_mm = sec_dims[0]
        return DecodedColumn(
            handle=handle_s,
            x=cx,
            y=cy,
            size_mm=d_mm,
            width_mm=d_mm,
            height_mm=d_mm,
            shape="circle",
            block_name=block_name,
        )
    return DecodedColumn(
        handle=handle_s,
        x=cx,
        y=cy,
        size_mm=500.0,
        width_mm=500.0,
        height_mm=500.0,
        shape="circle" if has_circle_hint else "rect",
        block_name=block_name,
    )


def _decode_stair_entity(
    handle_s: str,
    cls_tokens: set[str],
    shifted: list[bytes],
    head_bits: int,
    coord_bounds: tuple[float, float, float, float],
    virt_ents: list[Any],
    block_name: str | None,
) -> DecodedStair | None:
    """Decode `TDbStair` / `TDbArcStair` preserving curved `ARC` & `LWPOLYLINE` treads when present."""
    arcs_out: list[tuple[float, float, float, float, float]] = []
    polys_out: list[tuple[tuple[float, float, float, bool], ...]] = []
    lines_out: list[tuple[float, float, float, float]] = []
    anchor_xs: list[float] = []
    anchor_ys: list[float] = []

    for ve in virt_ents:
        dt = ve.dxftype()
        if dt == "ARC":
            acx, acy = float(ve.dxf.center.x), float(ve.dxf.center.y)
            ar = abs(float(ve.dxf.radius))
            a0 = float(ve.dxf.start_angle)
            a1 = float(ve.dxf.end_angle)
            if ar > 10.0:
                arcs_out.append((round(acx, 2), round(acy, 2), round(ar, 2), round(a0, 3), round(a1, 3)))
                anchor_xs.append(acx)
                anchor_ys.append(acy)
        elif dt == "LWPOLYLINE":
            is_cl = bool(ve.closed)
            wcs_xy = _lwpoly_xy_points(ve)
            raw_b = [float(p[4]) for p in ve.get_points("xyseb")]
            ext_z = float(ve.dxf.get("extrusion", (0.0, 0.0, 1.0))[2])
            b_sign = -1.0 if ext_z < -0.5 else 1.0
            pts_b = tuple(
                (round(px, 2), round(py, 2), round(b_sign * bv, 5), is_cl)
                for (px, py), bv in zip(wcs_xy, raw_b)
            )
            if len(pts_b) >= 2:
                polys_out.append(pts_b)
                anchor_xs.extend(p[0] for p in pts_b)
                anchor_ys.extend(p[1] for p in pts_b)
        elif dt == "LINE":
            lx1, ly1 = float(ve.dxf.start.x), float(ve.dxf.start.y)
            lx2, ly2 = float(ve.dxf.end.x), float(ve.dxf.end.y)
            if math.hypot(lx2 - lx1, ly2 - ly1) > 5.0:
                lines_out.append((round(lx1, 2), round(ly1, 2), round(lx2, 2), round(ly2, 2)))
                anchor_xs.extend((lx1, lx2))
                anchor_ys.extend((ly1, ly2))

    if arcs_out or polys_out or lines_out:
        cx_s = round(sum(anchor_xs) / len(anchor_xs), 2) if anchor_xs else 0.0
        cy_s = round(sum(anchor_ys) / len(anchor_ys), 2) if anchor_ys else 0.0
        return DecodedStair(
            handle=handle_s,
            x=cx_s,
            y=cy_s,
            is_arc=bool(arcs_out) or any(any(abs(p[2]) > 1e-4 for p in pl) for pl in polys_out),
            arcs=tuple(arcs_out),
            polylines=tuple(polys_out),
            lines=tuple(lines_out),
            block_name=block_name,
        )

    is_arc_cls = bool(cls_tokens & _ARC_STAIR_CLASS_NAMES)
    pts_primary = _scan_first_2bd_with_spans(shifted, head_bits, 580, 800, coord_bounds)
    pts = pts_primary or _scan_first_2bd_with_spans(shifted, head_bits, 128, min(head_bits, 1024), coord_bounds)
    fb = _scan_fallback_2d_point(shifted, coord_bounds)
    scan_shift_idx = 0
    scan_after_byte = 80
    st_xy_b0 = 0
    st_xy_b1 = 0
    prim_trivial = bool(pts_primary) and abs(pts_primary[0][0][0]) <= 1.0 and abs(pts_primary[0][0][1]) <= 1.0
    if pts_primary and not (prim_trivial and fb is not None and math.hypot(fb[0][0], fb[0][1]) > 10.0):
        (sx, sy), st_xy_b0, st_xy_b1 = pts_primary[0]
        scan_after_byte = max(80, (st_xy_b1 + 7) // 8)
    elif fb is not None and math.hypot(fb[0][0], fb[0][1]) > 10.0:
        (sx, sy), scan_shift_idx, scan_after_byte = fb
        st_xy_b0 = max(0, (scan_after_byte - 16) * 8 + scan_shift_idx)
        st_xy_b1 = scan_after_byte * 8 + scan_shift_idx
    elif pts:
        (sx, sy), st_xy_b0, st_xy_b1 = pts[0]
        scan_after_byte = (st_xy_b1 + 7) // 8
    elif fb is not None:
        (sx, sy), scan_shift_idx, scan_after_byte = fb
        st_xy_b0 = max(0, (scan_after_byte - 16) * 8 + scan_shift_idx)
        st_xy_b1 = scan_after_byte * 8 + scan_shift_idx
    else:
        return None

    if is_arc_cls or b"ARC" in shifted[0].upper():
        radii: list[float] = []
        angles: list[float] = []
        cand_starts: list[tuple[int, int]] = [(scan_shift_idx, max(0, scan_after_byte))]
        if fb is not None:
            cand_starts.append((fb[1], max(0, fb[2])))
        cand_starts.extend((si, 16) for si in range(8))
        for si_try, start_try in cand_starts:
            sb_try = shifted[si_try]
            r_here: list[float] = []
            a_here: list[float] = []
            pos = start_try
            while pos + 8 <= min(len(sb_try), start_try + 140):
                cb0 = pos * 8 + si_try
                cb1 = cb0 + 64
                if not (cb1 <= st_xy_b0 or cb0 >= st_xy_b1):
                    pos += 1
                    continue
                v = struct.unpack_from("<d", sb_try, pos)[0]
                if math.isfinite(v) and abs(v - round(v, 2)) < 1e-4:
                    if 300.0 <= v <= 12000.0 and len(r_here) < 2:
                        r_here.append(round(v, 2))
                        pos += 8
                        continue
                    if 0.0 <= v <= 360.0 and len(r_here) >= 2 and len(a_here) < 2:
                        a_here.append(round(v, 2))
                        pos += 8
                        continue
                pos += 1
            if len(r_here) > len(radii):
                radii = r_here
                angles = a_here
            if len(radii) >= 2:
                break
        r_in = min(radii) if len(radii) >= 2 else 1200.0
        r_out = max(radii) if len(radii) >= 2 else (max(r_in + 1200.0, radii[0] + 1200.0) if radii else 2600.0)
        if r_out - r_in < 400.0:
            r_out = r_in + 1200.0
        a0 = angles[0] if len(angles) >= 2 else 0.0
        a1 = angles[1] if len(angles) >= 2 and abs(angles[1] - angles[0]) >= 15.0 else 180.0
        return DecodedStair(
            handle=handle_s,
            x=sx,
            y=sy,
            is_arc=True,
            inner_radius_mm=r_in,
            outer_radius_mm=r_out,
            start_angle_deg=a0,
            end_angle_deg=a1,
            block_name=block_name,
        )

    return DecodedStair(handle=handle_s, x=sx, y=sy, block_name=block_name)


def _is_plausible_cad_label(s: str) -> bool:
    s_clean = s.strip()
    if not s_clean or len(s_clean) > 48:
        return False
    if any(ord(ch) < 32 or ch in {"\ufffd", "\u25a1"} for ch in s_clean):
        return False
    cjk_cnt = sum(1 for ch in s_clean if 0x4E00 <= ord(ch) <= 0x9FFF)
    ascii_ok = all(0x20 <= ord(ch) <= 0x7E or 0x4E00 <= ord(ch) <= 0x9FFF or ch in "±×°℃㎡³²（）—～·" for ch in s_clean)
    return ascii_ok and (cjk_cnt >= 1 or len(s_clean) >= 2)


def _decode_text_from_shifted_and_virtual(
    shifted: list[bytes],
    head_bits: int,
    virt_ents: list[Any],
) -> str | None:
    """Extract room/annotation text across AcGi virtual entities, T20d4 GBK, UTF-16LE, UTF-8, and GB18030."""
    # 1. Proxy graphics `TEXT` / `MTEXT`
    for ve in virt_ents:
        dt = ve.dxftype()
        if dt == "TEXT":
            s = str(ve.dxf.get("text", "") or "").strip()
            if s:
                return s
        elif dt == "MTEXT":
            s = str(ve.plain_text() if hasattr(ve, "plain_text") else (ve.text or "")).strip()
            if s:
                return s

    # 2. Legacy T20d4 header & fixed bit-offset GBK fast path
    for by in shifted:
        idx_t20 = by.find(b"T20d4")
        if idx_t20 != -1:
            for m in re.finditer(
                rb"(?:[\xa1-\xf7][\xa1-\xfe]|[A-Za-z0-9:/.\-_()% ]){1,50}\x00",
                by[idx_t20 + 20 :],
            ):
                if 10 <= m.start() <= 22:
                    try:
                        s = m.group(0)[:-1].decode("gb18030").strip()
                        if s:
                            return s
                    except UnicodeDecodeError:
                        pass
    if head_bits > 560 and len(shifted[4]) > 60:
        by4 = shifted[4]
        for m in re.finditer(
            rb"(?:[\xa1-\xf7][\xa1-\xfe]|[A-Za-z0-9:/.\-_()% ]){1,50}\x00",
            by4[58:90],
        ):
            if m.start() <= 12:
                try:
                    s = m.group(0)[:-1].decode("gb18030").strip()
                    if s and _is_plausible_cad_label(s):
                        return s
                except UnicodeDecodeError:
                    pass

    # 3. Scan byte-aligned stream (sh=0) across UTF-8 -> UTF-16LE -> GB18030 first,
    #    then bit-shifted streams (sh=1..7) so multi-byte encodings never collide across shifts.
    utf8_pat = re.compile(rb"(?:[\xe4-\xe9][\x80-\xbf]{2}|[A-Za-z0-9:/.\-_()% ]){2,48}\x00")
    gb_pat = re.compile(rb"(?:[\xb0-\xf7][\xa1-\xfe]|[A-Za-z0-9:/.\-_()% ]){2,48}\x00")

    for sh_idx, by in enumerate(shifted):
        # 3a. UTF-8 null-terminated multi-byte CJK sequences (e.g. "办公室")
        for m in utf8_pat.finditer(by[16:] if len(by) > 20 else by):
            raw_tok = m.group(0)[:-1]
            if not re.search(rb"[\xe4-\xe9][\x80-\xbf]{2}", raw_tok):
                continue
            try:
                cand = raw_tok.decode("utf-8").strip()
            except UnicodeDecodeError:
                continue
            if sum(1 for ch in cand if 0x4E00 <= ord(ch) <= 0x9FFF) >= 2 and _is_plausible_cad_label(cand):
                return cand

        # 3b. UTF-16LE null-terminated or length-prefixed Chinese room/space labels (e.g. "卧室")
        for parity in (0, 1):
            view = by[parity:]
            idx = 0
            n_b = len(view) - 1
            while idx + 4 <= n_b:
                u0 = view[idx] | (view[idx + 1] << 8)
                if 0x4E00 <= u0 <= 0x9FFF or (0x30 <= u0 <= 0x5A):
                    chars: list[str] = []
                    j = idx
                    cjk_count = 0
                    while j + 2 <= len(view) and len(chars) < 24:
                        code_u = view[j] | (view[j + 1] << 8)
                        if code_u == 0:
                            break
                        if 0x4E00 <= code_u <= 0x9FFF:
                            ch_u = chr(code_u)
                            if sh_idx > 0:
                                try:
                                    ch_u.encode("gb2312")
                                except UnicodeEncodeError:
                                    chars.clear()
                                    break
                            chars.append(ch_u)
                            cjk_count += 1
                            j += 2
                        elif 0x20 <= code_u <= 0x7E or chr(code_u) in "（）—～·㎡":
                            chars.append(chr(code_u))
                            j += 2
                        else:
                            chars.clear()
                            break
                    has_null_term = j + 2 <= len(view) and view[j] == 0 and view[j + 1] == 0
                    has_len_prefix = idx >= 2 and (
                        (view[idx - 2] | (view[idx - 1] << 8)) in {len(chars), len(chars) * 2}
                        or view[idx - 1] in {len(chars), len(chars) * 2}
                    )
                    if chars and cjk_count >= 2 and (has_null_term or has_len_prefix):
                        cand = "".join(chars).strip()
                        if _is_plausible_cad_label(cand):
                            return cand
                idx += 2

        # 3c. GB18030 / GBK common Hanzi (`0xB0A1..0xF7FE`) null-terminated sequences (e.g. "客厅")
        for m in gb_pat.finditer(by[16:] if len(by) > 20 else by):
            raw_tok = m.group(0)[:-1]
            if not re.search(rb"[\xb0-\xf7][\xa1-\xfe]", raw_tok):
                continue
            try:
                cand = raw_tok.decode("gb18030").strip()
            except UnicodeDecodeError:
                continue
            if sum(1 for ch in cand if 0x4E00 <= ord(ch) <= 0x9FFF) >= 2 and _is_plausible_cad_label(cand):
                return cand

    return None


def _collect_block_insert_transforms(doc: Drawing, *, max_depth: int = 8) -> dict[str, list[tuple[str, Matrix44]]]:
    """Collect world-space `Matrix44` affine transforms for all user-block `INSERT` chains from `doc.modelspace()`."""
    by_block: dict[str, list[tuple[str, Matrix44]]] = {}

    def _walk(container: Any, parent_m: Matrix44, prefix_h: str, visited: frozenset[str], depth: int) -> None:
        if depth > max_depth:
            return
        for ins in container.query("INSERT"):
            if not ins.is_alive:
                continue
            bname = str(ins.dxf.get("name", "") or "")
            bu = bname.upper()
            if not bname or bu.startswith(("*MODEL_SPACE", "*PAPER_SPACE", "*D")) or bu in visited:
                continue
            ins_h = str(ins.dxf.handle)
            chain_h = f"{prefix_h}>{ins_h}" if prefix_h else ins_h
            m_count = int(ins.dxf.get("row_count", 1) or 1)
            n_count = int(ins.dxf.get("column_count", 1) or 1)
            sub_inserts = list(ins.multi_insert()) if (m_count > 1 or n_count > 1) else [ins]
            for idx_sub, sub_ins in enumerate(sub_inserts):
                try:
                    local_m = sub_ins.matrix44()
                except Exception:
                    continue
                world_m = local_m @ parent_m
                sub_h = f"{chain_h}[{idx_sub}]" if len(sub_inserts) > 1 else chain_h
                by_block.setdefault(bname, []).append((sub_h, world_m))
                if bname in doc.blocks:
                    _walk(doc.blocks.get(bname), world_m, sub_h, visited | {bu}, depth + 1)

    _walk(doc.modelspace(), Matrix44(), "", frozenset(), 0)
    return by_block


def _matrix44_2d_components(m44: Matrix44) -> tuple[float, float, float, float, float, float, float]:
    """Return `(ox, oy, ax, ay, bx, by, det_2d)` such that `W(x, y) = (ox + ax*x + bx*y, oy + ay*x + by*y)`."""
    ox, oy, _ = m44.transform((0.0, 0.0, 0.0))
    x1, y1, _ = m44.transform((1.0, 0.0, 0.0))
    x2, y2, _ = m44.transform((0.0, 1.0, 0.0))
    ax, ay = x1 - ox, y1 - oy
    bx, by = x2 - ox, y2 - oy
    return ox, oy, ax, ay, bx, by, (ax * by - ay * bx)


def _is_identity_2d_matrix(m44: Matrix44) -> bool:
    ox, oy, ax, ay, bx, by, _ = _matrix44_2d_components(m44)
    return (
        abs(ox) < 1e-6
        and abs(oy) < 1e-6
        and abs(ax - 1.0) < 1e-7
        and abs(ay) < 1e-7
        and abs(bx) < 1e-7
        and abs(by - 1.0) < 1e-7
    )


def _inverse_bounds_2d(
    world_bounds: tuple[float, float, float, float],
    ins_list: list[tuple[str, Matrix44]],
) -> tuple[float, float, float, float]:
    """Map explicit `world_bounds` back into block-local coordinate bounds across all `INSERT`s of a block."""
    wxmin, wymin, wxmax, wymax = world_bounds
    corners_w = ((wxmin, wymin, 0.0), (wxmax, wymin, 0.0), (wxmax, wymax, 0.0), (wxmin, wymax, 0.0))
    lxs: list[float] = []
    lys: list[float] = []
    for _, m44 in ins_list:
        try:
            inv_m = m44.copy()
            inv_m.inverse()
            for cw in corners_w:
                lx, ly, _ = inv_m.transform(cw)
                if math.isfinite(lx) and math.isfinite(ly):
                    lxs.append(lx)
                    lys.append(ly)
        except Exception:
            return _DEFAULT_CGCS2000_BOUNDS
    if not lxs or not lys:
        return world_bounds
    pad_x = max(2000.0, 0.05 * (max(lxs) - min(lxs)))
    pad_y = max(2000.0, 0.05 * (max(lys) - min(lys)))
    return (min(lxs) - pad_x, min(lys) - pad_y, max(lxs) + pad_x, max(lys) + pad_y)


def _transform_decoded_wall(w: DecodedWall, m44: Matrix44, handle_out: str) -> DecodedWall:
    if _is_identity_2d_matrix(m44):
        return DecodedWall(
            handle_out,
            w.x1,
            w.y1,
            w.x2,
            w.y2,
            half_thickness_mm=w.half_thickness_mm,
            z_mm=w.z_mm,
            block_name=w.block_name,
        )
    wx1, wy1, wz1 = m44.transform((w.x1, w.y1, w.z_mm))
    wx2, wy2, _ = m44.transform((w.x2, w.y2, w.z_mm))
    loc_len = math.hypot(w.x2 - w.x1, w.y2 - w.y1)
    w_len = math.hypot(wx2 - wx1, wy2 - wy1)
    if loc_len > 1e-6 and w_len > 1e-6:
        nlx, nly = -(w.y2 - w.y1) / loc_len, (w.x2 - w.x1) / loc_len
        wnx, wny, _ = m44.transform((w.x1 + nlx * w.half_thickness_mm, w.y1 + nly * w.half_thickness_mm, w.z_mm))
        half_thk_w = abs((wnx - wx1) * (-(wy2 - wy1) / w_len) + (wny - wy1) * ((wx2 - wx1) / w_len))
    else:
        _, _, ax, ay, bx, by, _ = _matrix44_2d_components(m44)
        half_thk_w = w.half_thickness_mm * 0.5 * (math.hypot(ax, ay) + math.hypot(bx, by))
    return DecodedWall(
        handle_out,
        round(wx1, 4),
        round(wy1, 4),
        round(wx2, 4),
        round(wy2, 4),
        half_thickness_mm=round(half_thk_w, 2),
        z_mm=round(wz1, 2),
        block_name=w.block_name,
    )


def _transform_decoded_opening(
    op: DecodedOpening,
    m44: Matrix44,
    handle_out: str,
    host_wall_handle_out: str | None,
    local_host_wall: DecodedWall | None = None,
) -> DecodedOpening:
    if _is_identity_2d_matrix(m44):
        return DecodedOpening(
            handle=handle_out,
            host_wall_handle=host_wall_handle_out,
            kind=op.kind,
            tag=op.tag,
            x=op.x,
            y=op.y,
            ref_x=op.ref_x,
            ref_y=op.ref_y,
            width_mm=op.width_mm,
            height_mm=op.height_mm,
            sill_mm=op.sill_mm,
            block_name=op.block_name,
        )
    wx, wy, _ = m44.transform((op.x, op.y, 0.0))
    wrx, wry, _ = m44.transform((op.ref_x, op.ref_y, 0.0))
    _, _, ax, ay, bx, by, _ = _matrix44_2d_components(m44)
    if local_host_wall is not None:
        wl_len = math.hypot(local_host_wall.x2 - local_host_wall.x1, local_host_wall.y2 - local_host_wall.y1)
        if wl_len > 1e-6:
            ux_l = (local_host_wall.x2 - local_host_wall.x1) / wl_len
            uy_l = (local_host_wall.y2 - local_host_wall.y1) / wl_len
            along_scale = math.hypot(ax * ux_l + bx * uy_l, ay * ux_l + by * uy_l)
        else:
            along_scale = 0.5 * (math.hypot(ax, ay) + math.hypot(bx, by))
    else:
        along_scale = 0.5 * (math.hypot(ax, ay) + math.hypot(bx, by))
    return DecodedOpening(
        handle=handle_out,
        host_wall_handle=host_wall_handle_out,
        kind=op.kind,
        tag=op.tag,
        x=round(wx, 4),
        y=round(wy, 4),
        ref_x=round(wrx, 4),
        ref_y=round(wry, 4),
        width_mm=round(op.width_mm * along_scale, 2),
        height_mm=op.height_mm,
        sill_mm=op.sill_mm,
        block_name=op.block_name,
    )


def _transform_arc_angles_2d(
    cx: float,
    cy: float,
    r: float,
    a0_deg: float,
    a1_deg: float,
    m44: Matrix44,
    det_2d: float,
    uniform_scale: float,
) -> tuple[float, float, float, float, float]:
    wcx, wcy, _ = m44.transform((cx, cy, 0.0))
    p0x, p0y, _ = m44.transform((cx + r * math.cos(math.radians(a0_deg)), cy + r * math.sin(math.radians(a0_deg)), 0.0))
    p1x, p1y, _ = m44.transform((cx + r * math.cos(math.radians(a1_deg)), cy + r * math.sin(math.radians(a1_deg)), 0.0))
    wa0 = math.degrees(math.atan2(p0y - wcy, p0x - wcx)) % 360.0
    wa1 = math.degrees(math.atan2(p1y - wcy, p1x - wcx)) % 360.0
    if det_2d < 0.0:
        wa0, wa1 = wa1, wa0
    return (round(wcx, 2), round(wcy, 2), round(r * uniform_scale, 2), round(wa0, 3), round(wa1, 3))


def _transform_decoded_stair(st: DecodedStair, m44: Matrix44, handle_out: str) -> DecodedStair:
    if _is_identity_2d_matrix(m44):
        return DecodedStair(
            handle=handle_out,
            x=st.x,
            y=st.y,
            clear_width_mm=st.clear_width_mm,
            tread_mm=st.tread_mm,
            landing_mm=st.landing_mm,
            well_gap_mm=st.well_gap_mm,
            is_arc=st.is_arc,
            inner_radius_mm=st.inner_radius_mm,
            outer_radius_mm=st.outer_radius_mm,
            start_angle_deg=st.start_angle_deg,
            end_angle_deg=st.end_angle_deg,
            arcs=st.arcs,
            polylines=st.polylines,
            lines=st.lines,
            block_name=st.block_name,
        )
    wx, wy, _ = m44.transform((st.x, st.y, 0.0))
    _, _, ax, ay, bx, by, det_2d = _matrix44_2d_components(m44)
    sx_mag = math.hypot(ax, ay)
    sy_mag = math.hypot(bx, by)
    uni_s = 0.5 * (sx_mag + sy_mag)
    b_sign = -1.0 if det_2d < 0.0 else 1.0

    arcs_w = tuple(
        _transform_arc_angles_2d(acx, acy, ar, a0, a1, m44, det_2d, uni_s)
        for acx, acy, ar, a0, a1 in st.arcs
    )
    polys_w = tuple(
        tuple(
            (round(tx, 2), round(ty, 2), round(b_sign * pt[2], 5), pt[3])
            for pt in pl
            for tx, ty, _ in (m44.transform((pt[0], pt[1], 0.0)),)
        )
        for pl in st.polylines
    )
    lines_w = tuple(
        (round(tx1, 2), round(ty1, 2), round(tx2, 2), round(ty2, 2))
        for lx1, ly1, lx2, ly2 in st.lines
        for (tx1, ty1, _), (tx2, ty2, _) in ((m44.transform((lx1, ly1, 0.0)), m44.transform((lx2, ly2, 0.0))),)
    )
    _, _, r_in_w, sa_w, ea_w = _transform_arc_angles_2d(
        st.x, st.y, st.inner_radius_mm, st.start_angle_deg, st.end_angle_deg, m44, det_2d, uni_s
    )
    return DecodedStair(
        handle=handle_out,
        x=round(wx, 4),
        y=round(wy, 4),
        clear_width_mm=round(st.clear_width_mm * sx_mag, 2),
        tread_mm=round(st.tread_mm * sy_mag, 2),
        landing_mm=round(st.landing_mm * sy_mag, 2),
        well_gap_mm=round(st.well_gap_mm * sx_mag, 2),
        is_arc=st.is_arc,
        inner_radius_mm=r_in_w,
        outer_radius_mm=round(st.outer_radius_mm * uni_s, 2),
        start_angle_deg=sa_w,
        end_angle_deg=ea_w,
        arcs=arcs_w,
        polylines=polys_w,
        lines=lines_w,
        block_name=st.block_name,
    )


def _transform_decoded_column(col: DecodedColumn, m44: Matrix44, handle_out: str) -> DecodedColumn:
    if _is_identity_2d_matrix(m44):
        return DecodedColumn(
            handle=handle_out,
            x=col.x,
            y=col.y,
            size_mm=col.size_mm,
            width_mm=col.width_mm,
            height_mm=col.height_mm,
            shape=col.shape,
            block_name=col.block_name,
            rotation_deg=col.rotation_deg,
            vertices=col.vertices,
        )
    wx, wy, _ = m44.transform((col.x, col.y, 0.0))
    _, _, ax, ay, bx, by, det_2d = _matrix44_2d_components(m44)
    sx_mag = math.hypot(ax, ay)
    sy_mag = math.hypot(bx, by)

    if col.shape == "circle":
        if abs(sx_mag - sy_mag) <= 1e-4 * max(sx_mag, sy_mag, 1.0):
            d_w = round(col.size_mm * 0.5 * (sx_mag + sy_mag), 2)
            return DecodedColumn(
                handle=handle_out,
                x=round(wx, 4),
                y=round(wy, 4),
                size_mm=d_w,
                width_mm=d_w,
                height_mm=d_w,
                shape="circle",
                block_name=col.block_name,
            )
        r_loc = 0.5 * col.size_mm
        ell_pts = [
            (tx, ty)
            for k in range(24)
            for tx, ty, _ in (
                m44.transform((col.x + r_loc * math.cos(2.0 * math.pi * k / 24), col.y + r_loc * math.sin(2.0 * math.pi * k / 24), 0.0)),
            )
        ]
        if det_2d < 0.0:
            ell_pts.reverse()
        w_ell = round(col.size_mm * sx_mag, 2)
        h_ell = round(col.size_mm * sy_mag, 2)
        rot_ell = _normalize_rect_angle_deg(math.degrees(math.atan2(ay, ax)))
        return DecodedColumn(
            handle=handle_out,
            x=round(wx, 4),
            y=round(wy, 4),
            size_mm=max(w_ell, h_ell),
            width_mm=w_ell,
            height_mm=h_ell,
            shape="rect",
            block_name=col.block_name,
            rotation_deg=rot_ell,
            vertices=tuple((round(px, 4), round(py, 4)) for px, py in ell_pts),
        )

    w_loc = col.width_mm if col.width_mm is not None else col.size_mm
    h_loc = col.height_mm if col.height_mm is not None else col.size_mm
    pts_loc = list(col.vertices) if len(col.vertices) >= 3 else list(_rotated_rect_vertices(col.x, col.y, w_loc, h_loc, col.rotation_deg))
    pts_raw_w = [(tx, ty) for px, py in pts_loc for tx, ty, _ in (m44.transform((px, py, 0.0)),)]
    pts_ccw_w = list(reversed(pts_raw_w)) if det_2d < 0.0 else list(pts_raw_w)
    verts_out = tuple((round(px, 4), round(py, 4)) for px, py in pts_ccw_w)

    if len(pts_raw_w) == 4:
        e1x, e1y = pts_raw_w[1][0] - pts_raw_w[0][0], pts_raw_w[1][1] - pts_raw_w[0][1]
        e2x, e2y = pts_raw_w[3][0] - pts_raw_w[0][0], pts_raw_w[3][1] - pts_raw_w[0][1]
        l1 = math.hypot(e1x, e1y)
        l2 = math.hypot(e2x, e2y)
        if l1 > 1e-4 and l2 > 1e-4 and abs(e1x * e2x + e1y * e2y) <= 1e-3 * l1 * l2:
            if abs(e1y) <= 1e-4 * l1 or abs(e1x) <= 1e-4 * l1:
                w_out = round(l1 if abs(e1y) <= abs(e1x) else l2, 2)
                h_out = round(l2 if abs(e1y) <= abs(e1x) else l1, 2)
                rot_out = 0.0
            else:
                w_out = round(l1, 2)
                h_out = round(l2, 2)
                rot_out = _normalize_rect_angle_deg(math.degrees(math.atan2(e1y, e1x)))
            return DecodedColumn(
                handle=handle_out,
                x=round(wx, 4),
                y=round(wy, 4),
                size_mm=max(w_out, h_out),
                width_mm=w_out,
                height_mm=h_out,
                shape="rect",
                block_name=col.block_name,
                rotation_deg=rot_out,
                vertices=verts_out,
            )

    obb = _minimum_area_obb_2d(pts_ccw_w)
    if obb is not None:
        _, _, w_obb, h_obb, rot_obb, _ = obb
    else:
        w_obb = round(w_loc * sx_mag, 2)
        h_obb = round(h_loc * sy_mag, 2)
        rot_obb = 0.0
    return DecodedColumn(
        handle=handle_out,
        x=round(wx, 4),
        y=round(wy, 4),
        size_mm=max(w_obb, h_obb),
        width_mm=w_obb,
        height_mm=h_obb,
        shape="rect",
        block_name=col.block_name,
        rotation_deg=rot_obb,
        vertices=verts_out,
    )


_AXIS_HEADER_IGNORE_RE = re.compile(
    r"^(?:TDB[A-Z0-9_]*|TCH_[A-Z0-9_]*|T20[A-Z0-9_]*|TARCH[A-Z0-9_]*|ACDB[A-Z0-9_]*|AXIS|DOTE|CIRC[A-Z0-9_]*)$",
    re.IGNORECASE,
)
_AXIS_LABEL_TOKEN_RE = re.compile(
    r"^(?:[0-9]{1,3}|[A-Za-z]{1,2}|[0-9A-Za-z]{1,3}[/-][0-9A-Za-z]{1,3}|[\u2460-\u2473]|轴[0-9A-Za-z]{1,3})$"
)
_MTEXT_WRAP_RE = re.compile(r"\{?\\[A-Za-z0-9]+[^;]*;|[{}]")


def _axis_orientation(x1: float, y1: float, x2: float, y2: float) -> str:
    dx = abs(x2 - x1)
    dy = abs(y2 - y1)
    seg_len = math.hypot(dx, dy)
    if seg_len <= 1e-6:
        return "horizontal"
    if dx <= max(1.0, 0.015 * seg_len):
        return "vertical"
    if dy <= max(1.0, 0.015 * seg_len):
        return "horizontal"
    return "inclined"


def _clean_axis_label_candidate(raw_s: str) -> str | None:
    s = _MTEXT_WRAP_RE.sub("", raw_s).strip()
    if not s or len(s) > 12:
        return None
    if _AXIS_HEADER_IGNORE_RE.match(s):
        return None
    if not _AXIS_LABEL_TOKEN_RE.match(s):
        return None
    if len(s) <= 2 and s.isalpha():
        s = s.upper()
    return s


def _extract_axis_label_from_region(buf: bytes, *, is_immediate_tail: bool) -> tuple[str, bool] | None:
    """Extract `(label, is_immediate)` from a byte slice outside decoded axis float coordinates."""
    if not buf:
        return None

    # 1. Strip any leading class-name ASCII header (e.g. `TDbAxis\x00` / `TCH_AXIS\x00`) when scanning prefix
    scan_buf = buf
    base_off = 0
    if not is_immediate_tail:
        m_hdr = re.match(rb"^[A-Za-z][A-Za-z0-9_]{2,24}\x00+", scan_buf)
        if m_hdr and _AXIS_HEADER_IGNORE_RE.match(m_hdr.group(0).rstrip(b"\x00").decode("ascii", errors="ignore")):
            base_off = m_hdr.end()
            scan_buf = scan_buf[base_off:]
            if not scan_buf:
                return None

    # 2. Check explicit length-prefixed strings right at start of `scan_buf` (1-byte, uint16-LE, uint32-LE)
    for hdr_len, fmt in ((1, "<B"), (2, "<H"), (4, "<I")):
        if len(scan_buf) > hdr_len:
            str_len = struct.unpack_from(fmt, scan_buf, 0)[0]
            if 1 <= str_len <= 10 and hdr_len + str_len <= len(scan_buf):
                after_pos = hdr_len + str_len
                if after_pos == len(scan_buf) or scan_buf[after_pos] == 0:
                    raw_slice = scan_buf[hdr_len:after_pos].rstrip(b"\x00")
                    for enc in ("utf-8", "gb18030"):
                        try:
                            cand = _clean_axis_label_candidate(raw_slice.decode(enc))
                            if cand:
                                return (cand, is_immediate_tail)
                        except UnicodeDecodeError:
                            pass
            # UTF-16LE char-count or byte-count prefix
            if 1 <= str_len <= 16 and hdr_len + str_len * 2 <= len(scan_buf) and str_len <= 8:
                raw_u16 = scan_buf[hdr_len : hdr_len + str_len * 2]
                try:
                    cand = _clean_axis_label_candidate(raw_u16.decode("utf-16le").rstrip("\x00"))
                    if cand:
                        return (cand, is_immediate_tail)
                except UnicodeDecodeError:
                    pass

    # 3. Check UTF-16LE null-terminated axis labels (`"1\x00"`, `"12\x00"`, `"A\x00"`, `"1/A\x00"`)
    for m16 in re.finditer(rb"(?:[0-9A-Za-z/\-]\x00){2,8}\x00\x00", scan_buf):
        st = m16.start()
        if st == 0 or scan_buf[st - 1] == 0 or st in (1, 2, 4):
            try:
                cand = _clean_axis_label_candidate(m16.group(0)[:-2].decode("utf-16le"))
                if cand:
                    return (cand, is_immediate_tail and st <= 4)
            except UnicodeDecodeError:
                pass

    # 4. Check UTF-8 / GB18030 / ASCII null-terminated (or end-of-buffer) axis labels
    for m8 in re.finditer(
        rb"(?:[\xe2][\x91][\xa0-\xb3]|[\xa1-\xa9][\x40-\xfe]|[0-9A-Za-z/\-]){1,8}(?:\x00|$)",
        scan_buf,
    ):
        raw_tok = m8.group(0).rstrip(b"\x00")
        if not raw_tok:
            continue
        st = m8.start()
        end_p = m8.end()
        has_null_or_eof = (end_p <= len(scan_buf) and end_p > len(raw_tok) + st) or (st + len(raw_tok) == len(scan_buf))
        if not has_null_or_eof:
            continue
        # Require clean left boundary (`st == 0` or preceded by `\x00`)
        if st > 0 and scan_buf[st - 1] != 0:
            continue
        # Guard against IEEE-754 `<d` high exponent byte (e.g. `131072.0` -> `00*7 + 0x41` at `off % 8 == 7`)
        abs_st = base_off + st
        if len(raw_tok) == 1 and st >= 7 and (abs_st % 8 == 7) and scan_buf[st - 7 : st] == b"\x00" * 7:
            continue
        for enc in ("utf-8", "gb18030"):
            try:
                dec_s = raw_tok.decode(enc)
            except UnicodeDecodeError:
                continue
            cand = _clean_axis_label_candidate(dec_s)
            if cand:
                return (cand, is_immediate_tail and st <= 4)

    return None


def _decode_axis_entity(
    handle_s: str,
    lyr: str,
    shifted: list[bytes],
    head_bits: int,
    coord_bounds: tuple[float, float, float, float],
    virt_ents: list[Any],
) -> DecodedAxis | None:
    """Decode `TDbAxis` / `TCH_AXIS` / `TCH_AXISLINE` / `TDBAXISLINE` from proxy graphics and/or binary payload."""
    virt_label: str | None = None
    for ve in virt_ents:
        dt = ve.dxftype()
        if dt == "TEXT":
            cand = _clean_axis_label_candidate(str(ve.dxf.get("text", "") or ""))
            if cand:
                virt_label = cand
                break
        elif dt == "MTEXT":
            raw_mt = str(ve.plain_text() if hasattr(ve, "plain_text") else (ve.text or ""))
            cand = _clean_axis_label_candidate(raw_mt)
            if cand:
                virt_label = cand
                break
        elif dt == "INSERT" and hasattr(ve, "attribs"):
            for att in ve.attribs:
                cand = _clean_axis_label_candidate(str(att.dxf.get("text", "") or ""))
                if cand:
                    virt_label = cand
                    break
            if virt_label:
                break

    # 1. Proxy graphics axis line (`LINE` / `LWPOLYLINE` / `POLYLINE`)
    virt_segs = [
        s for s in _extract_segments_from_virtual_entities(virt_ents) if math.hypot(s[2] - s[0], s[3] - s[1]) >= 100.0
    ]
    if virt_segs:
        s_max = max(virt_segs, key=lambda s: math.hypot(s[2] - s[0], s[3] - s[1]))
        l_max = math.hypot(s_max[2] - s_max[0], s_max[3] - s_max[1])
        ux, uy = (s_max[2] - s_max[0]) / l_max, (s_max[3] - s_max[1]) / l_max
        t_vals = [0.0, l_max]
        for sx1, sy1, sx2, sy2 in virt_segs:
            ls = math.hypot(sx2 - sx1, sy2 - sy1)
            uxs, uys = (sx2 - sx1) / ls, (sy2 - sy1) / ls
            if abs(ux * uys - uy * uxs) <= 0.015:
                d_perp = abs((sx1 - s_max[0]) * (-uy) + (sy1 - s_max[1]) * ux)
                if d_perp <= 5.0:
                    t_vals.append((sx1 - s_max[0]) * ux + (sy1 - s_max[1]) * uy)
                    t_vals.append((sx2 - s_max[0]) * ux + (sy2 - s_max[1]) * uy)
        t0, t1 = min(t_vals), max(t_vals)
        ax1 = round(s_max[0] + ux * t0, 4)
        ay1 = round(s_max[1] + uy * t0, 4)
        ax2 = round(s_max[0] + ux * t1, 4)
        ay2 = round(s_max[1] + uy * t1, 4)
        lbl = virt_label or ""
        if not lbl and shifted and shifted[0]:
            for sh_b in shifted:
                got_lbl = _extract_axis_label_from_region(sh_b, is_immediate_tail=False)
                if got_lbl is not None:
                    lbl = got_lbl[0]
                    break
        orient = _axis_orientation(ax1, ay1, ax2, ay2)
        aid = lbl if lbl else f"AXIS_{handle_s}"
        return DecodedAxis(
            handle=handle_s,
            layer=lyr,
            x1=ax1,
            y1=ay1,
            x2=ax2,
            y2=ay2,
            axis_id=aid,
            label=lbl,
            orientation=orient,
        )

    # 2. Binary `<6d` / `<4d` / `2BD` coordinate pairs + embedded UTF-8/GBK/UTF-16LE/ASCII axis label
    xmin, ymin, xmax, ymax = coord_bounds
    best_axis_cand: tuple[int, float, float, float, float, str] | None = None

    def _score_axis_coords(
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        si: int,
        pos: int,
        dec_buf: bytes,
        coord_end: int,
        extra_bonus: int,
    ) -> None:
        nonlocal best_axis_cand
        if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
            return
        for v in (x1, y1, x2, y2):
            if v != 0.0 and abs(v) < 1e-3:
                return
        if not (xmin <= x1 <= xmax and ymin <= y1 <= ymax and xmin <= x2 <= xmax and ymin <= y2 <= ymax):
            return
        seg_len = math.hypot(x2 - x1, y2 - y1)
        if not (100.0 <= seg_len <= _MAX_SINGLE_WALL_LEN_MM):
            return

        sc = extra_bonus
        for v in (x1, y1, x2, y2):
            if abs(v - round(v, 4)) < 1e-6:
                sc += 20
            if abs(v - round(v)) < 1e-6:
                sc += 5
        if abs(x1 - x2) < 1e-4 or abs(y1 - y2) < 1e-4:
            sc += 80
        nz_cnt = sum(1 for v in (x1, y1, x2, y2) if abs(v) >= 1e-3)
        sc += 25 * nz_cnt
        if not (x1 == 0.0 and y1 == 0.0) and not (x2 == 0.0 and y2 == 0.0):
            sc += 30
        if seg_len >= 500.0:
            sc += 25
        if seg_len >= 2000.0:
            sc += 15
        if si == 0:
            sc += 20
        if pos % 8 == 0:
            sc += 10
        if pos == 0 or (pos >= 2 and any(b != 0 for b in dec_buf[max(0, pos - 8) : pos])):
            sc += 15

        lbl_res = _extract_axis_label_from_region(dec_buf[coord_end:], is_immediate_tail=True)
        if lbl_res is None and pos > 0:
            lbl_res = _extract_axis_label_from_region(dec_buf[:pos], is_immediate_tail=False)
        lbl_str = virt_label or (lbl_res[0] if lbl_res is not None else "")
        if lbl_res is not None and lbl_res[1]:
            sc += 40
        elif lbl_res is not None:
            sc += 15

        if best_axis_cand is None or sc > best_axis_cand[0]:
            best_axis_cand = (sc, round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4), lbl_str)

    for si, sb in enumerate(shifted):
        sb_len = len(sb)
        # 2a. `<6d` `(x1, y1, z1, x2, y2, z2)` (both XOR-masked and unmasked)
        if sb_len >= 48:
            for pos in range(0, sb_len - 48 + 1):
                z1_c = sb[pos + 16 : pos + 24]
                if z1_c != sb[pos + 40 : pos + 48]:
                    continue
                win = sb[pos : pos + 48]
                for mask in _candidate_xor_masks(win, z1_c):
                    dec48 = bytes(b ^ mask for b in win)
                    vals6 = struct.unpack("<6d", dec48)
                    if not _valid_wall_6d(vals6, coord_bounds):
                        continue
                    dec_full = bytes(b ^ mask for b in sb) if mask else sb
                    mask_bonus = 45 if (mask != 0 or vals6[2] != 0.0) else 0
                    _score_axis_coords(
                        vals6[0], vals6[1], vals6[3], vals6[4], si, pos, dec_full, pos + 48, mask_bonus
                    )

        # 2b. `<4d` `(x1, y1, x2, y2)` (unmasked and standard `0x5B` XOR-masked)
        if sb_len >= 32:
            for mask in (0x00, 0x5B):
                dec_sb = bytes(b ^ mask for b in sb) if mask else sb
                mask_bonus = 35 if mask != 0 else 0
                for pos in range(0, sb_len - 32 + 1):
                    x1, y1, x2, y2 = struct.unpack_from("<4d", dec_sb, pos)
                    _score_axis_coords(x1, y1, x2, y2, si, pos, dec_sb, pos + 32, mask_bonus)

    # 2c. DWG `2BD` bit-packed coordinate pairs fallback
    if head_bits >= 264:
        pts_2bd = _scan_first_2bd_with_spans(shifted, head_bits, 0, min(head_bits, 2048), coord_bounds)
        if len(pts_2bd) >= 2:
            (p1x, p1y), b0_s, _ = pts_2bd[0]
            (p2x, p2y), _, b1_e = pts_2bd[1]
            end_byte = min(len(shifted[0]), (b1_e + 7) // 8)
            _score_axis_coords(p1x, p1y, p2x, p2y, 0, b0_s // 8, shifted[0], end_byte, 20)

    if best_axis_cand is None:
        return None
    _, ax1, ay1, ax2, ay2, lbl = best_axis_cand
    if not lbl and shifted:
        for sh_b in shifted:
            got_lbl = _extract_axis_label_from_region(sh_b, is_immediate_tail=False)
            if got_lbl is not None:
                lbl = got_lbl[0]
                break
    orient = _axis_orientation(ax1, ay1, ax2, ay2)
    aid = lbl if lbl else f"AXIS_{handle_s}"
    return DecodedAxis(
        handle=handle_s,
        layer=lyr,
        x1=ax1,
        y1=ay1,
        x2=ax2,
        y2=ay2,
        axis_id=aid,
        label=lbl,
        orientation=orient,
    )


def _transform_decoded_axis(ax: DecodedAxis, m44: Matrix44, handle_out: str) -> DecodedAxis:
    if _is_identity_2d_matrix(m44):
        return DecodedAxis(
            handle=handle_out,
            layer=ax.layer,
            x1=ax.x1,
            y1=ax.y1,
            x2=ax.x2,
            y2=ax.y2,
            axis_id=ax.axis_id,
            label=ax.label,
            orientation=ax.orientation,
        )
    wx1, wy1, _ = m44.transform((ax.x1, ax.y1, 0.0))
    wx2, wy2, _ = m44.transform((ax.x2, ax.y2, 0.0))
    rx1, ry1, rx2, ry2 = round(wx1, 4), round(wy1, 4), round(wx2, 4), round(wy2, 4)
    return DecodedAxis(
        handle=handle_out,
        layer=ax.layer,
        x1=rx1,
        y1=ry1,
        x2=rx2,
        y2=ry2,
        axis_id=ax.axis_id,
        label=ax.label,
        orientation=_axis_orientation(rx1, ry1, rx2, ry2),
    )


def _transform_decoded_text(txt: DecodedText, m44: Matrix44, handle_out: str) -> DecodedText:
    if _is_identity_2d_matrix(m44):
        return DecodedText(handle_out, txt.layer, txt.x, txt.y, txt.text, block_name=txt.block_name)
    wx, wy, _ = m44.transform((txt.x, txt.y, 0.0))
    return DecodedText(handle_out, txt.layer, round(wx, 4), round(wy, 4), txt.text, block_name=txt.block_name)


def _decode_tianzheng_containers_local(
    doc: Drawing,
    *,
    coord_bounds: tuple[float, float, float, float] | None = None,
    max_entity_payload_bytes: int = MAX_ENTITY_PROXY_PAYLOAD_BYTES,
    max_doc_payload_bytes: int = MAX_DOC_PROXY_PAYLOAD_BYTES,
    include_blocks: bool = True,
    block_inserts: Mapping[str, list[tuple[str, Matrix44]]] | None = None,
) -> dict[str, Any]:
    """Decode `doc` (`modelspace` + user `blocks`) in each container's own local coordinate frame."""
    tch_classes, class_by_id = _build_class_map(doc)
    msp_bounds = coord_bounds if coord_bounds is not None else _estimate_coord_bounds(doc)
    ins_map = block_inserts if block_inserts is not None else (_collect_block_insert_transforms(doc) if include_blocks else {})

    axes_with_blocks: list[tuple[str | None, DecodedAxis]] = []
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

    containers = _iter_tianzheng_target_containers(doc) if include_blocks else [(None, doc.modelspace())]

    for blk_name, container in containers:
        proxies_in_container = list(container.query("ACAD_PROXY_ENTITY"))
        if not proxies_in_container:
            continue
        if coord_bounds is not None:
            if blk_name is None:
                eff_bounds = coord_bounds
            else:
                blk_ins = ins_map.get(blk_name, [])
                eff_bounds = _inverse_bounds_2d(coord_bounds, blk_ins) if blk_ins else coord_bounds
        elif blk_name is None:
            eff_bounds = msp_bounds
        else:
            eff_bounds = _estimate_container_coord_bounds(container, doc=None, include_header_extents=False)

        for p in proxies_in_container:
            p_handle = str(p.dxf.handle)
            cid, reacts, pg_len, raw, pg_raw, err_reason = _extract_proxy_payload_with_graphics(
                p,
                max_entity_bytes=max_entity_payload_bytes,
            )
            if pg_len <= 8:
                empty_pg_count += 1
            lyr = str(p.dxf.layer)
            cls_pair = class_by_id.get(cid, ("", ""))
            cls_tokens = {t for t in cls_pair if t}
            cls_lbl = cls_pair[0] or cls_pair[1] or f"cid_{cid}"
            proxy_counts[f"{cls_lbl}:{lyr}"] += 1

            if err_reason == "entity_payload_exceeded":
                skipped_oversize_count += 1
                unrecognized_proxies.append(
                    {"handle": p_handle, "class_id": cid, "layer": lyr, "block": blk_name, "reason": "entity_payload_exceeded"}
                )
                continue
            if err_reason == "malformed_hex":
                skipped_malformed_count += 1
                unrecognized_proxies.append(
                    {"handle": p_handle, "class_id": cid, "layer": lyr, "block": blk_name, "reason": "malformed_hex"}
                )
                continue

            virt_ents = _safe_virtual_entities(p, pg_len)
            payload_len = len(raw) + len(pg_raw)
            if not raw and not virt_ents:
                unrecognized_proxies.append(
                    {"handle": p_handle, "class_id": cid, "layer": lyr, "block": blk_name, "reason": "empty_proxy_payload"}
                )
                continue
            if total_payload_bytes + payload_len > max_doc_payload_bytes:
                skipped_budget_count += 1
                unrecognized_proxies.append(
                    {"handle": p_handle, "class_id": cid, "layer": lyr, "block": blk_name, "reason": "doc_payload_budget_exceeded"}
                )
                continue
            total_payload_bytes += payload_len

            kind_dispatch = _classify_proxy_kind(cid, lyr, class_by_id)
            if kind_dispatch is None and cid not in class_by_id and raw:
                m_cls_sig = re.match(rb"^([A-Za-z0-9_]{5,24})\x00", raw[:32])
                if m_cls_sig and m_cls_sig.group(1).decode("ascii", errors="ignore").upper() in _AXIS_CLASS_NAMES:
                    kind_dispatch = "axis"
            if kind_dispatch is None:
                unrecognized_proxies.append(
                    {"handle": p_handle, "class_id": cid, "layer": lyr, "block": blk_name, "reason": "unsupported_proxy_class_or_payload"}
                )
                continue

            head = raw[: min(len(raw), _HEAD_SCAN_BYTES)]
            shifted = [_shift_bytes(head, sh) for sh in range(8)] if head else [b""] * 8
            head_bits = len(head) * 8
            handle_s = p_handle

            # 0. TDbAxis / TCH_AXIS / TCH_AXISLINE / TDBAXISLINE
            if kind_dispatch == "axis":
                ax_dec = _decode_axis_entity(handle_s, lyr, shifted, head_bits, eff_bounds, virt_ents)
                if ax_dec is None and blk_name is not None and eff_bounds != _DEFAULT_CGCS2000_BOUNDS:
                    ax_dec = _decode_axis_entity(
                        handle_s, lyr, shifted, head_bits, _DEFAULT_CGCS2000_BOUNDS, virt_ents
                    )
                if ax_dec is not None:
                    axes_with_blocks.append((blk_name, ax_dec))
                    continue

            # 1. TDbWall / TCH_WALL: real thickness (`80..500 mm`, fallback `240 mm`) + XOR `<6d` / proxy graphics
            elif kind_dispatch == "wall":
                wall_res = _decode_wall_with_thickness_from_shifted(shifted, eff_bounds, virt_ents=virt_ents)
                if wall_res is None and blk_name is not None and eff_bounds != _DEFAULT_CGCS2000_BOUNDS:
                    wall_res = _decode_wall_with_thickness_from_shifted(
                        shifted, _DEFAULT_CGCS2000_BOUNDS, virt_ents=virt_ents
                    )
                if wall_res is not None:
                    x1, y1, x2, y2, z_mm, half_thk = wall_res
                    walls.append(
                        DecodedWall(
                            handle_s,
                            x1,
                            y1,
                            x2,
                            y2,
                            half_thickness_mm=half_thk,
                            z_mm=z_mm,
                            block_name=blk_name,
                        )
                    )
                    continue

            # 2. TDbOpening / TCH_OPENING: window or door opening
            elif kind_dispatch == "opening":
                pts = _scan_first_2bd_shifted(shifted, head_bits, 450, head_bits, eff_bounds)
                if not pts and head_bits >= 132:
                    pts = _scan_first_2bd_shifted(shifted, head_bits, 64, head_bits, eff_bounds)
                if not pts and virt_ents:
                    v_segs = _extract_segments_from_virtual_entities(virt_ents)
                    if v_segs:
                        vxs = [x for s in v_segs for x in (s[0], s[2])]
                        vys = [y for s in v_segs for y in (s[1], s[3])]
                        pts = [(round(0.5 * (min(vxs) + max(vxs)), 2), round(0.5 * (min(vys) + max(vys)), 2))]
                if not pts:
                    fb_op = _scan_fallback_2d_point(shifted, eff_bounds)
                    if fb_op is None and blk_name is not None and eff_bounds != _DEFAULT_CGCS2000_BOUNDS:
                        fb_op = _scan_fallback_2d_point(shifted, _DEFAULT_CGCS2000_BOUNDS)
                    if fb_op is not None:
                        pts = [fb_op[0]]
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
                    elif cls_tokens & {"TCH_DOOR", "TDBDOOR"}:
                        op_kind = "door"
                    elif cls_tokens & {"TCH_WINDOW", "TDBWINDOW"}:
                        op_kind = "window"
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
                            block_name=blk_name,
                        )
                    )
                    continue

            # 3. TDbStair / TDbRectStair / TDbArcStair
            elif kind_dispatch == "stair":
                st_dec = _decode_stair_entity(
                    handle_s, cls_tokens, shifted, head_bits, eff_bounds, virt_ents, blk_name
                )
                if st_dec is None and blk_name is not None and eff_bounds != _DEFAULT_CGCS2000_BOUNDS:
                    st_dec = _decode_stair_entity(
                        handle_s, cls_tokens, shifted, head_bits, _DEFAULT_CGCS2000_BOUNDS, virt_ents, blk_name
                    )
                if st_dec is not None:
                    stairs.append(st_dec)
                    continue

            # 4. TDbColumn / TCH_COLUMN
            elif kind_dispatch == "column":
                col_dec = _decode_column_entity(handle_s, shifted, head_bits, eff_bounds, virt_ents, blk_name)
                if col_dec is None and blk_name is not None and eff_bounds != _DEFAULT_CGCS2000_BOUNDS:
                    col_dec = _decode_column_entity(
                        handle_s, shifted, head_bits, _DEFAULT_CGCS2000_BOUNDS, virt_ents, blk_name
                    )
                if col_dec is not None:
                    columns.append(col_dec)
                    continue

            # 5. TDbRoom / TDbSpace / TDbText / TDbMText
            elif kind_dispatch == "text":
                pts = _scan_first_2bd_shifted(shifted, head_bits, 450, head_bits, eff_bounds)
                if not pts and head_bits >= 132:
                    pts = _scan_first_2bd_shifted(shifted, head_bits, 64, head_bits, eff_bounds)
                if not pts and virt_ents:
                    for ve in virt_ents:
                        if ve.dxftype() in {"TEXT", "MTEXT"} and ve.dxf.hasattr("insert"):
                            pts = [(round(float(ve.dxf.insert.x), 2), round(float(ve.dxf.insert.y), 2))]
                            break
                if not pts:
                    fb_txt = _scan_fallback_2d_point(shifted, eff_bounds)
                    if fb_txt is None and blk_name is not None and eff_bounds != _DEFAULT_CGCS2000_BOUNDS:
                        fb_txt = _scan_fallback_2d_point(shifted, _DEFAULT_CGCS2000_BOUNDS)
                    if fb_txt is not None:
                        pts = [fb_txt[0]]
                if pts:
                    best_str = _decode_text_from_shifted_and_virtual(shifted, head_bits, virt_ents)
                    if best_str:
                        texts.append(DecodedText(p_handle, lyr, pts[0][0], pts[0][1], best_str, block_name=blk_name))
                        continue

            unrecognized_proxies.append(
                {
                    "handle": p_handle,
                    "class_id": cid,
                    "layer": lyr,
                    "block": blk_name,
                    "reason": "unsupported_proxy_class_or_payload",
                }
            )

    axes_local = [ax for _, ax in axes_with_blocks]
    return {
        "tch_classes": tch_classes,
        "class_by_id": {k: v[0] or v[1] for k, v in class_by_id.items()},
        "proxy_counts": dict(proxy_counts),
        "empty_proxy_graphics_count": empty_pg_count,
        "skipped_oversize_count": skipped_oversize_count,
        "skipped_malformed_count": skipped_malformed_count,
        "skipped_budget_count": skipped_budget_count,
        "axes": [asdict(ax) for ax in axes_local],
        "decoded_axis_count": len(axes_local),
        "_axes_with_blocks": axes_with_blocks,
        "walls": walls,
        "openings": openings,
        "stairs": stairs,
        "columns": columns,
        "texts": texts,
        "unrecognized_proxies": unrecognized_proxies,
    }


def _apply_insert_transforms_to_decoded(
    local_decoded: Mapping[str, Any],
    block_inserts: Mapping[str, list[tuple[str, Matrix44]]],
    *,
    coord_bounds: tuple[float, float, float, float] | None = None,
) -> dict[str, Any]:
    """Project container-local decoded entities through `INSERT` affine matrices into world coordinates."""
    local_wall_by_key: dict[tuple[str | None, str], DecodedWall] = {
        (w.block_name, w.handle.upper()): w for w in local_decoded["walls"]
    }

    def _in_bounds(px: float, py: float) -> bool:
        if coord_bounds is None:
            return True
        return coord_bounds[0] <= px <= coord_bounds[2] and coord_bounds[1] <= py <= coord_bounds[3]

    def _instances_for_block(bname: str | None) -> list[tuple[str, Matrix44]]:
        if bname is None:
            return [("", Matrix44())]
        ins_list = block_inserts.get(bname, [])
        return ins_list if ins_list else [("", Matrix44())]

    axes_w: list[DecodedAxis] = []
    for blk_name_ax, ax in local_decoded.get("_axes_with_blocks", ()):
        insts = _instances_for_block(blk_name_ax)
        multi = len(insts) > 1
        for ins_h, m44 in insts:
            h_out = f"{ins_h}:{ax.handle}" if (multi and ins_h) else ax.handle
            tax = _transform_decoded_axis(ax, m44, h_out)
            if _in_bounds(tax.x1, tax.y1) and _in_bounds(tax.x2, tax.y2):
                axes_w.append(tax)

    walls_w: list[DecodedWall] = []
    for w in local_decoded["walls"]:
        insts = _instances_for_block(w.block_name)
        multi = len(insts) > 1
        for ins_h, m44 in insts:
            h_out = f"{ins_h}:{w.handle}" if (multi and ins_h) else w.handle
            tw = _transform_decoded_wall(w, m44, h_out)
            if _in_bounds(tw.x1, tw.y1) and _in_bounds(tw.x2, tw.y2):
                walls_w.append(tw)

    openings_w: list[DecodedOpening] = []
    for op in local_decoded["openings"]:
        insts = _instances_for_block(op.block_name)
        multi = len(insts) > 1
        host_loc = (
            local_wall_by_key.get((op.block_name, op.host_wall_handle.upper()))
            if op.host_wall_handle is not None
            else None
        )
        for ins_h, m44 in insts:
            h_out = f"{ins_h}:{op.handle}" if (multi and ins_h) else op.handle
            hw_out = (
                f"{ins_h}:{op.host_wall_handle}"
                if (multi and ins_h and op.host_wall_handle is not None)
                else op.host_wall_handle
            )
            top = _transform_decoded_opening(op, m44, h_out, hw_out, local_host_wall=host_loc)
            if _in_bounds(top.x, top.y):
                openings_w.append(top)

    stairs_w: list[DecodedStair] = []
    for st in local_decoded["stairs"]:
        insts = _instances_for_block(st.block_name)
        multi = len(insts) > 1
        for ins_h, m44 in insts:
            h_out = f"{ins_h}:{st.handle}" if (multi and ins_h) else st.handle
            tst = _transform_decoded_stair(st, m44, h_out)
            if _in_bounds(tst.x, tst.y):
                stairs_w.append(tst)

    columns_w: list[DecodedColumn] = []
    for col in local_decoded["columns"]:
        insts = _instances_for_block(col.block_name)
        multi = len(insts) > 1
        for ins_h, m44 in insts:
            h_out = f"{ins_h}:{col.handle}" if (multi and ins_h) else col.handle
            tcol = _transform_decoded_column(col, m44, h_out)
            if _in_bounds(tcol.x, tcol.y):
                columns_w.append(tcol)

    texts_w: list[DecodedText] = []
    for txt in local_decoded["texts"]:
        insts = _instances_for_block(txt.block_name)
        multi = len(insts) > 1
        for ins_h, m44 in insts:
            h_out = f"{ins_h}:{txt.handle}" if (multi and ins_h) else txt.handle
            ttxt = _transform_decoded_text(txt, m44, h_out)
            if _in_bounds(ttxt.x, ttxt.y):
                texts_w.append(ttxt)

    out_world = {
        k: v for k, v in local_decoded.items() if not k.startswith("_")
    }
    out_world.update(
        {
            "axes": [asdict(ax) for ax in axes_w],
            "decoded_axis_count": len(axes_w),
            "walls": walls_w,
            "openings": openings_w,
            "stairs": stairs_w,
            "columns": columns_w,
            "texts": texts_w,
        }
    )
    return out_world


def inspect_and_decode_tianzheng(
    doc: Drawing | str | Path,
    *,
    coord_bounds: tuple[float, float, float, float] | None = None,
    max_entity_payload_bytes: int = MAX_ENTITY_PROXY_PAYLOAD_BYTES,
    max_doc_payload_bytes: int = MAX_DOC_PROXY_PAYLOAD_BYTES,
    include_blocks: bool = True,
) -> dict[str, Any]:
    """Inspect `doc` (`modelspace` + user `blocks`) for Tianzheng `TCH_*`/`TDb*` proxy geometry in world coordinates."""
    if isinstance(doc, (str, Path)):
        doc = ezdxf.readfile(Path(doc).expanduser().resolve())
    block_inserts = _collect_block_insert_transforms(doc) if include_blocks else {}
    local_decoded = _decode_tianzheng_containers_local(
        doc,
        coord_bounds=coord_bounds,
        max_entity_payload_bytes=max_entity_payload_bytes,
        max_doc_payload_bytes=max_doc_payload_bytes,
        include_blocks=include_blocks,
        block_inserts=block_inserts,
    )
    if not include_blocks or not block_inserts:
        return {k: v for k, v in local_decoded.items() if not k.startswith("_")}
    return _apply_insert_transforms_to_decoded(local_decoded, block_inserts, coord_bounds=coord_bounds)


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


def _line_intersection_2d(
    p1: tuple[float, float],
    d1: tuple[float, float],
    p2: tuple[float, float],
    d2: tuple[float, float],
) -> tuple[float, float] | None:
    """Intersect infinite 2D lines `p1 + t*d1` and `p2 + s*d2`."""
    denom = d1[0] * d2[1] - d1[1] * d2[0]
    if abs(denom) < 1e-6:
        return None
    dx, dy = p2[0] - p1[0], p2[1] - p1[1]
    t = (dx * d2[1] - dy * d2[0]) / denom
    return (p1[0] + t * d1[0], p1[1] + t * d1[1])


def _snap_and_miter_container_walls(
    container_walls: list[DecodedWall],
) -> list[tuple[DecodedWall, tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float], bool, bool]]:
    """Snap near L-corner wall endpoints within tolerance and compute mitered `(start_plus, start_minus, end_plus, end_minus, start_connected, end_connected)`."""
    n_w = len(container_walls)
    pts_mut: list[list[float]] = [[w.x1, w.y1, w.x2, w.y2] for w in container_walls]
    corner_mate_start: dict[int, tuple[int, int]] = {}
    corner_mate_end: dict[int, tuple[int, int]] = {}

    # 1. Snap near L-corner centerline endpoints within tolerance `max(h1 + h2 + 60, 300 mm)`
    for i in range(n_w):
        wi = container_walls[i]
        li = math.hypot(pts_mut[i][2] - pts_mut[i][0], pts_mut[i][3] - pts_mut[i][1])
        if li < 1.0:
            continue
        uxi, uyi = (pts_mut[i][2] - pts_mut[i][0]) / li, (pts_mut[i][3] - pts_mut[i][1])
        for j in range(i + 1, n_w):
            wj = container_walls[j]
            lj = math.hypot(pts_mut[j][2] - pts_mut[j][0], pts_mut[j][3] - pts_mut[j][1])
            if lj < 1.0:
                continue
            uxj, uyj = (pts_mut[j][2] - pts_mut[j][0]) / lj, (pts_mut[j][3] - pts_mut[j][1])
            sin_ang = abs(uxi * uyj - uyi * uxj)
            if sin_ang < 0.20:
                continue
            snap_tol = max(wi.half_thickness_mm + wj.half_thickness_mm + 60.0, 300.0)
            for ei in (0, 1):
                px_i, py_i = pts_mut[i][2 * ei], pts_mut[i][2 * ei + 1]
                for ej in (0, 1):
                    px_j, py_j = pts_mut[j][2 * ej], pts_mut[j][2 * ej + 1]
                    if math.hypot(px_i - px_j, py_i - py_j) <= snap_tol:
                        inter = _line_intersection_2d(
                            (pts_mut[i][0], pts_mut[i][1]),
                            (uxi, uyi),
                            (pts_mut[j][0], pts_mut[j][1]),
                            (uxj, uyj),
                        )
                        if inter is not None and (
                            math.hypot(inter[0] - px_i, inter[1] - py_i) <= snap_tol * 1.5
                            and math.hypot(inter[0] - px_j, inter[1] - py_j) <= snap_tol * 1.5
                        ):
                            pts_mut[i][2 * ei], pts_mut[i][2 * ei + 1] = inter[0], inter[1]
                            pts_mut[j][2 * ej], pts_mut[j][2 * ej + 1] = inter[0], inter[1]
                            if ei == 0 and i not in corner_mate_start:
                                corner_mate_start[i] = (j, ej)
                            elif ei == 1 and i not in corner_mate_end:
                                corner_mate_end[i] = (j, ej)
                            if ej == 0 and j not in corner_mate_start:
                                corner_mate_start[j] = (i, ei)
                            elif ej == 1 and j not in corner_mate_end:
                                corner_mate_end[j] = (i, ei)

    results: list[
        tuple[DecodedWall, tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float], bool, bool]
    ] = []
    for i, w in enumerate(container_walls):
        x1, y1, x2, y2 = pts_mut[i]
        seg_len = math.hypot(x2 - x1, y2 - y1)
        if seg_len < 1.0:
            results.append((w, (x1, y1), (x1, y1), (x2, y2), (x2, y2), False, False))
            continue
        ux, uy = (x2 - x1) / seg_len, (y2 - y1) / seg_len
        nx, ny = -uy * w.half_thickness_mm, ux * w.half_thickness_mm
        s_plus = (x1 + nx, y1 + ny)
        s_minus = (x1 - nx, y1 - ny)
        e_plus = (x2 + nx, y2 + ny)
        e_minus = (x2 - nx, y2 - ny)
        s_conn = False
        e_conn = False

        if i in corner_mate_start:
            j, ej = corner_mate_start[i]
            xj1, yj1, xj2, yj2 = pts_mut[j]
            # Directed ray away from shared corner (x1, y1) along mate j
            ox_away, oy_away = (xj2 - xj1, yj2 - yj1) if ej == 0 else (xj1 - xj2, yj1 - yj2)
            lj = math.hypot(ox_away, oy_away)
            if lj >= 1.0:
                u2x, u2y = ox_away / lj, oy_away / lj
                n2x, n2y = -u2y * container_walls[j].half_thickness_mm, u2x * container_walls[j].half_thickness_mm
                # Along ray A->B1 (`+u1`), `+n1` pairs continuously with `-n2` of ray A->B2 (`+u2`)
                m_plus = _line_intersection_2d(s_plus, (ux, uy), (x1 - n2x, y1 - n2y), (u2x, u2y))
                m_minus = _line_intersection_2d(s_minus, (ux, uy), (x1 + n2x, y1 + n2y), (u2x, u2y))
                max_miter = 4.0 * max(w.half_thickness_mm, container_walls[j].half_thickness_mm)
                if (
                    m_plus is not None
                    and m_minus is not None
                    and math.hypot(m_plus[0] - x1, m_plus[1] - y1) <= max_miter
                    and math.hypot(m_minus[0] - x1, m_minus[1] - y1) <= max_miter
                ):
                    s_plus = m_plus
                    s_minus = m_minus
                    s_conn = True

        if i in corner_mate_end:
            j, ej = corner_mate_end[i]
            xj1, yj1, xj2, yj2 = pts_mut[j]
            # Directed ray away from shared corner (x2, y2): for `w`, away ray is `(-ux, -uy)` whose left normal is `(-nx, -ny)`
            ox_away, oy_away = (xj2 - xj1, yj2 - yj1) if ej == 0 else (xj1 - xj2, yj1 - yj2)
            lj = math.hypot(ox_away, oy_away)
            if lj >= 1.0:
                u2x, u2y = ox_away / lj, oy_away / lj
                n2x, n2y = -u2y * container_walls[j].half_thickness_mm, u2x * container_walls[j].half_thickness_mm
                # For away ray `(-ux, -uy)`, `+n_away = (-nx, -ny)` corresponds to `e_minus`, pairing with `(x2 - n2x, y2 - n2y)`!
                m_minus = _line_intersection_2d(e_minus, (-ux, -uy), (x2 - n2x, y2 - n2y), (u2x, u2y))
                m_plus = _line_intersection_2d(e_plus, (-ux, -uy), (x2 + n2x, y2 + n2y), (u2x, u2y))
                max_miter = 4.0 * max(w.half_thickness_mm, container_walls[j].half_thickness_mm)
                if (
                    m_plus is not None
                    and m_minus is not None
                    and math.hypot(m_plus[0] - x2, m_plus[1] - y2) <= max_miter
                    and math.hypot(m_minus[0] - x2, m_minus[1] - y2) <= max_miter
                ):
                    e_plus = m_plus
                    e_minus = m_minus
                    e_conn = True

        snapped_w = DecodedWall(
            w.handle,
            round(x1, 2),
            round(y1, 2),
            round(x2, 2),
            round(y2, 2),
            half_thickness_mm=w.half_thickness_mm,
            z_mm=w.z_mm,
            block_name=w.block_name,
        )
        results.append((snapped_w, s_plus, s_minus, e_plus, e_minus, s_conn, e_conn))
    return results


def reconstruct_tianzheng_entities_in_doc(
    doc: Drawing,
    *,
    remove_proxies: bool = True,
    remove_all_proxies: bool = False,
    text_style: str = "ARCH_STYLE",
    skip_window_and_header_texts: bool = False,
    close_wall_ends: bool | None = None,
) -> dict[str, Any]:
    """Decode Tianzheng proxy entities in `doc` (`modelspace` + user `blocks`) onto `ARCH-*` layers.

    When `remove_proxies=True` (default), ONLY proxy entities whose geometry was successfully decoded
    and reconstructed (`reconstructed_handles`) are deleted, preserving unsupported Tianzheng dimension,
    axis-bubble, or symbol proxies intact and reporting them in `unrecognized_proxies`.
    Pass `remove_all_proxies=True` only when stripping all proxies.
    """
    block_inserts = _collect_block_insert_transforms(doc)
    decoded = _decode_tianzheng_containers_local(doc, include_blocks=True, block_inserts=block_inserts)
    world_decoded = (
        _apply_insert_transforms_to_decoded(decoded, block_inserts)
        if block_inserts
        else decoded
    )
    reconstructed_handles: set[str] = set()
    reconstructed_handles_upper: set[str] = set()
    unreplaced_proxies: list[dict[str, Any]] = list(decoded["unrecognized_proxies"])

    axis_ltype = "CENTER" if "CENTER" in doc.linetypes else "CONTINUOUS"
    arch_layers = [
        ("ARCH-AXIS", 8, axis_ltype, 13),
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
    containers_by_key: dict[str | None, Any] = dict(_iter_tianzheng_target_containers(doc))

    openings_by_wall: dict[tuple[str | None, str], list[DecodedOpening]] = {}
    for op in decoded["openings"]:
        if op.host_wall_handle:
            openings_by_wall.setdefault((op.block_name, op.host_wall_handle.upper()), []).append(op)

    axes_reconstructed = 0
    walls_reconstructed = 0
    openings_reconstructed = 0
    stairs_reconstructed = 0
    columns_reconstructed = 0
    texts_reconstructed = 0
    blocks_reconstructed: set[str] = set()

    # Group walls by target container (`None` for modelspace, `blk_name` for user blocks)
    walls_by_container: dict[str | None, list[DecodedWall]] = {}
    for w in decoded["walls"]:
        walls_by_container.setdefault(w.block_name, []).append(w)

    # 1. Double-line walls with L-corner mitering, end-cap closure, and door/window openings
    for blk_key, c_walls in walls_by_container.items():
        target_layout = containers_by_key.get(blk_key, doc.modelspace())
        mitered_walls = _snap_and_miter_container_walls(c_walls)
        cap_free_ends = close_wall_ends if close_wall_ends is not None else (len(c_walls) >= 2 or blk_key is not None)

        for w, s_plus, s_minus, e_plus, e_minus, s_conn, e_conn in mitered_walls:
            seg_len = math.hypot(w.x2 - w.x1, w.y2 - w.y1)
            if seg_len < 1.0:
                unreplaced_proxies.append(
                    {
                        "handle": w.handle,
                        "class_id": 515,
                        "layer": "WALL",
                        "block": blk_key,
                        "reason": "degenerate_wall_length",
                    }
                )
                continue
            ux, uy = (w.x2 - w.x1) / seg_len, (w.y2 - w.y1) / seg_len
            nx, ny = -uy * w.half_thickness_mm, ux * w.half_thickness_mm

            ops = openings_by_wall.get((blk_key, w.handle.upper()), [])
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
            for idx_sp, (t0, t1, op) in enumerate(spans):
                if t0 > cur + 1.0:
                    p_a_plus = s_plus if idx_sp == 0 and cur == 0.0 else (w.x1 + ux * cur + nx, w.y1 + uy * cur + ny)
                    p_a_minus = s_minus if idx_sp == 0 and cur == 0.0 else (w.x1 + ux * cur - nx, w.y1 + uy * cur - ny)
                    ex, ey = w.x1 + ux * t0, w.y1 + uy * t0
                    target_layout.add_line(p_a_plus, (ex + nx, ey + ny), dxfattribs={"layer": "ARCH-WALL"})
                    target_layout.add_line(p_a_minus, (ex - nx, ey - ny), dxfattribs={"layer": "ARCH-WALL"})
                    if idx_sp == 0 and cur == 0.0 and cap_free_ends and not s_conn:
                        target_layout.add_line(s_plus, s_minus, dxfattribs={"layer": "ARCH-WALL"})
                    emitted_wall_any = True

                ox0, oy0 = w.x1 + ux * t0, w.y1 + uy * t0
                ox1, oy1 = w.x1 + ux * t1, w.y1 + uy * t1
                target_layout.add_line((ox0 + nx, oy0 + ny), (ox0 - nx, oy0 - ny), dxfattribs={"layer": "ARCH-WALL"})
                target_layout.add_line((ox1 + nx, oy1 + ny), (ox1 - nx, oy1 - ny), dxfattribs={"layer": "ARCH-WALL"})
                emitted_wall_any = True

                _draw_opening_geometry(target_layout, op, ox0, oy0, ox1, oy1, ux, uy, nx, ny)
                reconstructed_handles.add(op.handle)
                reconstructed_handles_upper.add(op.handle.upper())
                openings_reconstructed += 1
                cur = max(cur, t1)

            if seg_len > cur + 1.0:
                p_a_plus = s_plus if cur == 0.0 else (w.x1 + ux * cur + nx, w.y1 + uy * cur + ny)
                p_a_minus = s_minus if cur == 0.0 else (w.x1 + ux * cur - nx, w.y1 + uy * cur - ny)
                target_layout.add_line(p_a_plus, e_plus, dxfattribs={"layer": "ARCH-WALL"})
                target_layout.add_line(p_a_minus, e_minus, dxfattribs={"layer": "ARCH-WALL"})
                if cur == 0.0 and cap_free_ends and not s_conn:
                    target_layout.add_line(s_plus, s_minus, dxfattribs={"layer": "ARCH-WALL"})
                if cap_free_ends and not e_conn:
                    target_layout.add_line(e_plus, e_minus, dxfattribs={"layer": "ARCH-WALL"})
                emitted_wall_any = True

            if emitted_wall_any:
                reconstructed_handles.add(w.handle)
                reconstructed_handles_upper.add(w.handle.upper())
                walls_reconstructed += 1
                if blk_key is not None:
                    blocks_reconstructed.add(blk_key)

    # Standalone openings without a host wall reactor; hosted openings whose wall wasn't reconstructed are preserved
    for op in decoded["openings"]:
        if op.handle.upper() in reconstructed_handles_upper:
            continue
        if op.host_wall_handle is not None:
            unreplaced_proxies.append(
                {
                    "handle": op.handle,
                    "class_id": 516,
                    "layer": "WINDOW",
                    "block": op.block_name,
                    "reason": "opening_host_wall_not_reconstructed",
                }
            )
            continue
        target_layout = containers_by_key.get(op.block_name, doc.modelspace())
        half_w = 0.5 * max(op.width_mm, 200.0)
        _draw_opening_geometry(
            target_layout,
            op,
            op.x - half_w,
            op.y,
            op.x + half_w,
            op.y,
            1.0,
            0.0,
            0.0,
            _DEFAULT_WALL_HALF_THICKNESS_MM,
        )
        reconstructed_handles.add(op.handle)
        reconstructed_handles_upper.add(op.handle.upper())
        openings_reconstructed += 1
        if op.block_name is not None:
            blocks_reconstructed.add(op.block_name)

    # 2. Columns (exact polygonal/rotated `vertices`, rotated `w × h` `LWPOLYLINE`, or circular `CIRCLE`)
    for col_item in decoded["columns"]:
        target_layout = containers_by_key.get(col_item.block_name, doc.modelspace())
        if col_item.shape == "circle":
            target_layout.add_circle(
                (col_item.x, col_item.y),
                0.5 * max(col_item.size_mm, 100.0),
                dxfattribs={"layer": "ARCH-COLUMN"},
            )
        elif len(col_item.vertices) >= 3:
            target_layout.add_lwpolyline(
                list(col_item.vertices),
                close=True,
                dxfattribs={"layer": "ARCH-COLUMN"},
            )
        else:
            w_eff = col_item.width_mm if col_item.width_mm is not None else col_item.size_mm
            h_eff = col_item.height_mm if col_item.height_mm is not None else col_item.size_mm
            if abs(col_item.rotation_deg) > 1e-6:
                col_pts = list(_rotated_rect_vertices(col_item.x, col_item.y, w_eff, h_eff, col_item.rotation_deg))
            else:
                rx, ry = 0.5 * w_eff, 0.5 * h_eff
                col_pts = [
                    (col_item.x - rx, col_item.y - ry),
                    (col_item.x + rx, col_item.y - ry),
                    (col_item.x + rx, col_item.y + ry),
                    (col_item.x - rx, col_item.y + ry),
                ]
            target_layout.add_lwpolyline(
                col_pts,
                close=True,
                dxfattribs={"layer": "ARCH-COLUMN"},
            )
        reconstructed_handles.add(col_item.handle)
        reconstructed_handles_upper.add(col_item.handle.upper())
        columns_reconstructed += 1
        if col_item.block_name is not None:
            blocks_reconstructed.add(col_item.block_name)

    # 3. Stairs (preserving proxy-graphics curved `ARC`/`LWPOLYLINE` treads, `TDbArcStair` radial arcs, or double-flight)
    for st in decoded["stairs"]:
        target_layout = containers_by_key.get(st.block_name, doc.modelspace())
        if st.arcs or st.polylines or st.lines:
            for acx, acy, ar, a0, a1 in st.arcs:
                target_layout.add_arc((acx, acy), ar, a0, a1, dxfattribs={"layer": "ARCH-STAIR"})
            for pl in st.polylines:
                is_cl = bool(pl[0][3]) if pl else False
                xyb_pts = [(pt[0], pt[1], pt[2]) for pt in pl]
                target_layout.add_lwpolyline(
                    xyb_pts,
                    format="xyb",
                    close=is_cl,
                    dxfattribs={"layer": "ARCH-STAIR"},
                )
            for lx1, ly1, lx2, ly2 in st.lines:
                target_layout.add_line((lx1, ly1), (lx2, ly2), dxfattribs={"layer": "ARCH-STAIR"})
        elif st.is_arc:
            r_in = max(200.0, st.inner_radius_mm)
            r_out = max(r_in + 400.0, st.outer_radius_mm)
            r_mid = 0.5 * (r_in + r_out)
            a0, a1 = st.start_angle_deg, st.end_angle_deg
            sweep = (a1 - a0) % 360.0
            if sweep < 1e-3:
                sweep = 180.0
                a1 = a0 + sweep
            target_layout.add_arc((st.x, st.y), r_in, a0, a1, dxfattribs={"layer": "ARCH-STAIR"})
            target_layout.add_arc((st.x, st.y), r_out, a0, a1, dxfattribs={"layer": "ARCH-STAIR"})
            target_layout.add_arc((st.x, st.y), r_mid, a0, a1, dxfattribs={"layer": "ARCH-STAIR"})
            n_treads = max(6, min(24, int(round(math.radians(sweep) * r_mid / max(st.tread_mm, 240.0)))))
            for step_i in range(n_treads + 1):
                ang_rad = math.radians(a0 + (sweep * step_i) / n_treads)
                c_a, s_a = math.cos(ang_rad), math.sin(ang_rad)
                target_layout.add_line(
                    (st.x + r_in * c_a, st.y + r_in * s_a),
                    (st.x + r_out * c_a, st.y + r_out * s_a),
                    dxfattribs={"layer": "ARCH-STAIR"},
                )
        else:
            x_right = st.x
            x_left = st.x - st.clear_width_mm
            y_bot = st.y + st.landing_mm
            flight_len = 9 * st.tread_mm
            y_top = y_bot + flight_len
            x_mid_l = 0.5 * (x_left + x_right) - 0.5 * st.well_gap_mm
            x_mid_r = 0.5 * (x_left + x_right) + 0.5 * st.well_gap_mm
            target_layout.add_lwpolyline(
                [(x_mid_l, y_bot), (x_mid_l, y_top), (x_mid_r, y_top), (x_mid_r, y_bot)],
                close=True,
                dxfattribs={"layer": "ARCH-STAIR"},
            )
            for step_i in range(10):
                sy = y_bot + step_i * st.tread_mm
                target_layout.add_line((x_left, sy), (x_mid_l, sy), dxfattribs={"layer": "ARCH-STAIR"})
                target_layout.add_line((x_mid_r, sy), (x_right, sy), dxfattribs={"layer": "ARCH-STAIR"})
        reconstructed_handles.add(st.handle)
        reconstructed_handles_upper.add(st.handle.upper())
        stairs_reconstructed += 1
        if st.block_name is not None:
            blocks_reconstructed.add(st.block_name)

    # 4. Room & title text labels (UTF-16LE / UTF-8 / GB18030)
    for txt in decoded["texts"]:
        if skip_window_and_header_texts:
            if txt.layer.upper() == "WINDOW" or "平面图" in txt.text or txt.text == "1:100":
                continue
        target_layout = containers_by_key.get(txt.block_name, doc.modelspace())
        h_mm = 220.0 if txt.layer.upper() == "WINDOW" else (340.0 if len(txt.text) <= 4 else 300.0)
        t_ent = target_layout.add_text(
            txt.text,
            dxfattribs={"layer": "ARCH-TEXT", "style": eff_style, "height": h_mm, "width": 0.82},
        )
        t_ent.set_placement((txt.x, txt.y), align=TextEntityAlignment.MIDDLE_CENTER)
        reconstructed_handles.add(txt.handle)
        reconstructed_handles_upper.add(txt.handle.upper())
        texts_reconstructed += 1
        if txt.block_name is not None:
            blocks_reconstructed.add(txt.block_name)

    # 5. Architectural grid axes (`TDbAxis` / `TCH_AXIS` / `TCH_AXISLINE` / `TDBAXISLINE`)
    for blk_key_ax, ax_item in decoded.get("_axes_with_blocks", ()):
        ax_len = math.hypot(ax_item.x2 - ax_item.x1, ax_item.y2 - ax_item.y1)
        if ax_len < 1.0:
            continue
        target_layout = containers_by_key.get(blk_key_ax, doc.modelspace())
        target_layout.add_line(
            (ax_item.x1, ax_item.y1),
            (ax_item.x2, ax_item.y2),
            dxfattribs={"layer": "ARCH-AXIS"},
        )
        if ax_item.label:
            has_existing_bubble = False
            for te in target_layout:
                if te.dxftype() not in {"TEXT", "MTEXT"} or not te.dxf.hasattr("insert"):
                    continue
                raw_t = (
                    str(te.dxf.get("text", "") or "").strip()
                    if te.dxftype() == "TEXT"
                    else str(te.plain_text() if hasattr(te, "plain_text") else (te.text or "")).strip()
                )
                if raw_t == ax_item.label:
                    tx, ty = float(te.dxf.insert.x), float(te.dxf.insert.y)
                    if (
                        math.hypot(tx - ax_item.x1, ty - ax_item.y1) <= 1200.0
                        or math.hypot(tx - ax_item.x2, ty - ax_item.y2) <= 1200.0
                    ):
                        has_existing_bubble = True
                        break
            if not has_existing_bubble:
                if ax_item.orientation == "vertical":
                    if ax_item.y1 <= ax_item.y2:
                        sx, sy, ex, ey = ax_item.x1, ax_item.y1, ax_item.x2, ax_item.y2
                    else:
                        sx, sy, ex, ey = ax_item.x2, ax_item.y2, ax_item.x1, ax_item.y1
                elif ax_item.x1 <= ax_item.x2:
                    sx, sy, ex, ey = ax_item.x1, ax_item.y1, ax_item.x2, ax_item.y2
                else:
                    sx, sy, ex, ey = ax_item.x2, ax_item.y2, ax_item.x1, ax_item.y1
                ux_a, uy_a = (ex - sx) / ax_len, (ey - sy) / ax_len
                bub_r = 350.0
                bx, by = sx - ux_a * bub_r, sy - uy_a * bub_r
                target_layout.add_circle((bx, by), bub_r, dxfattribs={"layer": "ARCH-AXIS"})
                ax_t = target_layout.add_text(
                    ax_item.label,
                    dxfattribs={"layer": "ARCH-AXIS", "style": eff_style, "height": 350.0, "width": 0.8},
                )
                ax_t.set_placement((bx, by), align=TextEntityAlignment.MIDDLE_CENTER)
        reconstructed_handles.add(ax_item.handle)
        reconstructed_handles_upper.add(ax_item.handle.upper())
        axes_reconstructed += 1
        if blk_key_ax is not None:
            blocks_reconstructed.add(blk_key_ax)

    removed_proxy_count = 0
    preserved_proxy_count = 0
    for _blk_key, target_layout in containers_by_key.items():
        for p in list(target_layout.query("ACAD_PROXY_ENTITY")):
            ph = str(p.dxf.handle)
            if remove_proxies and (remove_all_proxies or ph.upper() in reconstructed_handles_upper):
                target_layout.delete_entity(p)
                removed_proxy_count += 1
            else:
                preserved_proxy_count += 1

    remaining_proxy_count = preserved_proxy_count
    return {
        "axes_reconstructed": axes_reconstructed,
        "walls_reconstructed": walls_reconstructed,
        "openings_reconstructed": openings_reconstructed,
        "stairs_reconstructed": stairs_reconstructed,
        "columns_reconstructed": columns_reconstructed,
        "texts_reconstructed": texts_reconstructed,
        "world_axes_reconstructed": sum(
            1 for a in world_decoded["axes"] if str(a["handle"]).split(":")[-1].upper() in reconstructed_handles_upper
        ),
        "world_walls_reconstructed": sum(
            1 for w in world_decoded["walls"] if w.handle.split(":")[-1].upper() in reconstructed_handles_upper
        ),
        "world_openings_reconstructed": sum(
            1 for op in world_decoded["openings"] if op.handle.split(":")[-1].upper() in reconstructed_handles_upper
        ),
        "world_stairs_reconstructed": sum(
            1 for st in world_decoded["stairs"] if st.handle.split(":")[-1].upper() in reconstructed_handles_upper
        ),
        "world_columns_reconstructed": sum(
            1 for col in world_decoded["columns"] if col.handle.split(":")[-1].upper() in reconstructed_handles_upper
        ),
        "world_texts_reconstructed": sum(
            1 for txt in world_decoded["texts"] if txt.handle.split(":")[-1].upper() in reconstructed_handles_upper
        ),
        "blocks_reconstructed": sorted(blocks_reconstructed),
        "reconstructed_handles": sorted(reconstructed_handles),
        "removed_proxy_count": removed_proxy_count,
        "preserved_proxy_count": preserved_proxy_count,
        "remaining_proxy_count": remaining_proxy_count,
        "unrecognized_proxy_count": len(unreplaced_proxies),
        "unrecognized_proxies": unreplaced_proxies,
        "tch_classes": decoded["tch_classes"],
    }


reconstruct_tianzheng_proxies = reconstruct_tianzheng_entities_in_doc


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
            conv = convert_dwg_to_dxf_verified(src_tz, Path(tmp_tz), output_stem="converted", allow_dxf_passthrough=True)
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
        save_dxf(doc_tz, tmp_path)
        os.replace(tmp_path, out_tz)
    finally:
        tmp_path.unlink(missing_ok=True)

    return {
        "source_path": str(src_tz),
        "output_dxf": str(out_tz),
        **stats_tz,
    }
