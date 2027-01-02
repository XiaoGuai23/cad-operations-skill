"""Standalone health, tampering, topology, and collision auditor & cleaner for arbitrary legacy DXF drawings.

Works on ANY external/wild DXF without requiring internal DrawingSpec or LayoutPlan files:
1. Detects tampered or manually overridden dimensions (`TAMPERED_DIMENSION_TEXT`);
2. Detects exploded fake dimensions (`EXPLODED_DIMENSION_FRAGMENT`);
3. Detects open contour micro-gaps & unclosed loops blocking CNC/laser CAM (`OPEN_CONTOUR_GAP`),
   strictly scaled to the DXF's `$INSUNITS` physical units;
4. Detects 3D-true zero-length degenerate entities (`ZERO_LENGTH_DEGENERATE`) while preserving
   vertical Z edges and extruded thickness entities;
5. Detects overlapping duplicate entities (`DUPLICATE_OVERLAPPING_ENTITY`) while preserving
   geometry at distinct Z elevations, thicknesses, and extrusion normals;
6. Detects text-contour collisions (`TEXT_GEOMETRY_COLLISION`);
7. Diagnoses missing `$INSUNITS`, Layer `0` dumping, and nested `INSERT` blocks (`LAYER_AND_UNIT_HYGIENE`);
8. Provides deterministic atomic cleanup (`clean_legacy_dxf`) with before/after verification.
"""

from __future__ import annotations

from array import array
from dataclasses import asdict, dataclass, field, replace
import gc
import hashlib
from math import ceil, cos, floor, hypot, isfinite, radians, sin, tan
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any
from weakref import WeakKeyDictionary

import ezdxf
from ezdxf import bbox
from ezdxf.lldxf import validator
import numpy as np

from cad_skill_core.dxf_metadata import save_dxf
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.revision.post_verify import resolve_effective_dimlfac

from .drawing_structure import inspect_drawing_structure

_NON_CONTOUR_LAYER_RE = re.compile(
    r"(?:^0_DEFPOINTS$|^DEFPOINTS$|DIM|TEXT|NOTE|ANNO|CENTER|AXIS|HATCH|FRAME|BORDER|TITLE|GRID|VIEWPORT)",
    re.IGNORECASE,
)
_DIM_LAYER_RE = re.compile(r"(?:DIM|ANNO|标注|尺寸)", re.IGNORECASE)
_MTEXT_CTRL_RE = re.compile(r"\\[A-Za-z][^;]*;|[{}]")
_LEADING_COUNT_RE = re.compile(r"^\s*\d+\s*[xX×\-]\s*")
_TOL_SUFFIX_RE = re.compile(r"(?:±|\+-|\+|-|\().*$")
_NOMINAL_NUM_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)")
_HEX_NONZERO_MATCH = re.compile(r"^[0-9A-F]*[1-9A-F][0-9A-F]*\Z").match

# Physical millimetres per 1.0 drawing unit for standard DXF $INSUNITS codes
_DOC_UNIT_TO_MM: dict[int, float] = {
    1: 25.4,         # Inches
    2: 304.8,        # Feet
    3: 1_609_344.0,  # Miles
    4: 1.0,          # Millimeters
    5: 10.0,         # Centimeters
    6: 1000.0,       # Meters
    7: 1_000_000.0,  # Kilometers
    8: 2.54e-5,      # Microinches
    9: 0.0254,       # Mils
    10: 914.4,       # Yards
    13: 1e-3,        # Microns
    14: 100.0,       # Decimeters
}


def _mm_to_doc_units(mm_val: float, insunits: int) -> float:
    return float(mm_val) / _DOC_UNIT_TO_MM.get(int(insunits), 1.0)


def _doc_units_to_mm(doc_val: float, insunits: int) -> float:
    return float(doc_val) * _DOC_UNIT_TO_MM.get(int(insunits), 1.0)


def _quantize(val: float, quantum: float) -> int:
    return round(float(val) / max(quantum, 1e-12))


def _entity_thickness(ent: Any) -> float:
    if ent.dxf.is_supported("thickness") and ent.dxf.hasattr("thickness"):
        return float(ent.dxf.thickness)
    return 0.0


def _extrusion_key(ent: Any) -> tuple[float, float, float]:
    if ent.dxf.is_supported("extrusion") and ent.dxf.hasattr("extrusion"):
        ex = ent.dxf.extrusion
        return (round(float(ex.x), 4), round(float(ex.y), 4), round(float(ex.z), 4))
    return (0.0, 0.0, 1.0)


@dataclass(frozen=True, slots=True)
class LegacyAuditIssue:
    issue_id: str
    code: str
    severity: str  # "error" | "warning" | "info"
    category: str  # "tampering" | "topology" | "degeneracy" | "duplication" | "collision" | "hygiene"
    message_zh: str
    handles: tuple[str, ...]
    location_box: tuple[float, float, float, float] | None = None
    suggestion_zh: str = ""
    measured_value: float | None = None
    displayed_value: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_id": self.issue_id,
            "code": self.code,
            "severity": self.severity,
            "category": self.category,
            "message_zh": self.message_zh,
            "handles": list(self.handles),
            "location_box": list(self.location_box) if self.location_box is not None else None,
            "suggestion_zh": self.suggestion_zh,
            "measured_value": self.measured_value,
            "displayed_value": self.displayed_value,
        }


@dataclass(frozen=True, slots=True)
class LegacyAuditReport:
    dxf_path: str
    sha256: str
    insunits: int
    entity_count: int
    health_score: float
    grade: str
    status: str  # "healthy" | "warning" | "critical"
    summary: dict[str, int]
    issues: tuple[LegacyAuditIssue, ...] = field(default_factory=tuple)
    drawing_structure: dict[str, Any] = field(default_factory=dict)
    gear_contours: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "dxf_path": self.dxf_path,
            "sha256": self.sha256,
            "insunits": self.insunits,
            "entity_count": self.entity_count,
            "health_score": self.health_score,
            "grade": self.grade,
            "status": self.status,
            "summary": dict(self.summary),
            "issues": [item.to_dict() for item in self.issues],
            "drawing_structure": self.drawing_structure,
            **({"gear_contours": self.gear_contours} if self.gear_contours else {}),
        }


def _pad_box(x0: float, y0: float, x1: float, y1: float, pad: float = 3.0) -> tuple[float, float, float, float]:
    return (
        round(min(x0, x1) - pad, 5),
        round(min(y0, y1) - pad, 5),
        round(max(x0, x1) + pad, 5),
        round(max(y0, y1) + pad, 5),
    )


def _has_planar_default_extrusion(d_dict: dict[str, Any]) -> bool:
    if "extrusion" not in d_dict:
        return True
    ex = d_dict["extrusion"]
    return abs(float(ex.x)) <= 1e-6 and abs(float(ex.y)) <= 1e-6 and abs(float(ex.z) - 1.0) <= 1e-6


_NARROW_ASCII_TRANS = str.maketrans("", "", "iIl1.,:;|!' ")
_WIDE_ASCII_TRANS = str.maketrans("", "", "MW@#%&")
_TEXT_OBLIQUE_LIMIT = 85.0


def _estimate_text_run_width(raw_str: str, height: float, width_factor: float = 1.0) -> float:
    if not raw_str:
        return 0.0
    s = (
        raw_str.replace("%%c", "⌀")
        .replace("%%C", "⌀")
        .replace("%%d", "°")
        .replace("%%D", "°")
        .replace("%%p", "±")
        .replace("%%P", "±")
        if "%%" in raw_str
        else raw_str
    )
    n_tot = len(s)
    if s.isascii():
        n_narrow = n_tot - len(s.translate(_NARROW_ASCII_TRANS))
        n_wide = n_tot - len(s.translate(_WIDE_ASCII_TRANS))
        adv = (n_tot - n_narrow - n_wide) * 0.86 + n_narrow * 0.48 + n_wide * 1.05
    else:
        # Fast UTF-8 byte-delta count for CJK/non-ASCII vs ASCII characters
        n_ascii = sum(1 for ch in s if ord(ch) <= 127) if n_tot <= 16 else max(0, n_tot - (len(s.encode("utf-8")) - n_tot + 1) // 2)
        adv = (n_tot - n_ascii) * 1.08 + n_ascii * 0.86
    return adv * height * width_factor


def _analytic_entity_extents_2d(ent: Any) -> tuple[float, float, float, float] | None:
    """O(1) analytic 2D WCS bounding box `(x0, y0, x1, y1)` for planar primitives; returns `None` to trigger fallback."""
    dt = ent.DXFTYPE
    dxf_ns = ent.dxf
    d_dict = dxf_ns.__dict__

    if dt == "LINE":
        if "start" not in d_dict or "end" not in d_dict:
            return None
        sx, sy, _ = d_dict["start"]
        ex, ey, _ = d_dict["end"]
        if isfinite(sx) and isfinite(sy) and isfinite(ex) and isfinite(ey):
            return (sx if sx <= ex else ex, sy if sy <= ey else ey, ex if sx <= ex else sx, ey if sy <= ey else sy)
        return None

    if not _has_planar_default_extrusion(d_dict):
        return None

    if dt == "CIRCLE":
        if "center" not in d_dict or "radius" not in d_dict:
            return None
        cx, cy, _ = d_dict["center"]
        r = float(d_dict["radius"])
        if isfinite(cx) and isfinite(cy) and isfinite(r) and r >= 0.0:
            return (cx - r, cy - r, cx + r, cy + r)
        return None

    if dt == "ARC":
        if "center" not in d_dict or "radius" not in d_dict:
            return None
        cx, cy, _ = d_dict["center"]
        r = float(d_dict["radius"])
        if not (isfinite(cx) and isfinite(cy) and isfinite(r) and r >= 0.0):
            return None
        sa_raw = float(d_dict.get("start_angle", 0.0) or 0.0)
        ea_raw = float(d_dict.get("end_angle", 360.0) or 0.0)
        sa = sa_raw % 360.0
        ea = ea_raw % 360.0
        sweep = (ea - sa) % 360.0
        if sweep == 0.0 and abs(ea_raw - sa_raw) >= 360.0 - 1e-9:
            return (cx - r, cy - r, cx + r, cy + r)
        sa_r, ea_r = radians(sa), radians(ea)
        xs = [cx + r * cos(sa_r), cx + r * cos(ea_r)]
        ys = [cy + r * sin(sa_r), cy + r * sin(ea_r)]
        for ang_c, px_c, py_c in (
            (0.0, cx + r, cy),
            (90.0, cx, cy + r),
            (180.0, cx - r, cy),
            (270.0, cx, cy - r),
        ):
            if ((ang_c - sa) % 360.0) <= sweep + 1e-9:
                xs.append(px_c)
                ys.append(py_c)
        return (min(xs), min(ys), max(xs), max(ys))

    if dt == "LWPOLYLINE":
        if getattr(ent, "has_arc", False):
            return None
        pts = list(ent.get_points("xy"))
        if not pts:
            return None
        xs_p = [float(p[0]) for p in pts]
        ys_p = [float(p[1]) for p in pts]
        return (min(xs_p), min(ys_p), max(xs_p), max(ys_p))

    if dt == "SOLID":
        pts_s = [d_dict[k] for k in ("vtx0", "vtx1", "vtx2", "vtx3") if k in d_dict]
        if not pts_s:
            return None
        xs_s = [float(p.x) for p in pts_s]
        ys_s = [float(p.y) for p in pts_s]
        return (min(xs_s), min(ys_s), max(xs_s), max(ys_s))

    if dt == "TEXT":
        raw_t = d_dict.get("text", "")
        if not isinstance(raw_t, str):
            raw_t = str(raw_t or "")
        h = float(d_dict.get("height", 2.5) or 2.5)
        if h < 1e-4:
            h = 1e-4
        w_fac = abs(float(d_dict["width"])) if "width" in d_dict and d_dict["width"] else 1.0
        if w_fac < 1e-3:
            w_fac = 1e-3
        halign = int(d_dict["halign"]) if "halign" in d_dict and d_dict["halign"] else 0
        valign = int(d_dict["valign"]) if "valign" in d_dict and d_dict["valign"] else 0
        gen_flag = int(d_dict["text_generation_flag"]) if "text_generation_flag" in d_dict and d_dict["text_generation_flag"] else 0
        oblique_deg = float(d_dict["oblique"]) if "oblique" in d_dict and d_dict["oblique"] else 0.0
        if abs(oblique_deg) >= _TEXT_OBLIQUE_LIMIT:
            return None
        w_est = _estimate_text_run_width(raw_t, h, w_fac)

        if halign in (3, 5) and "insert" in d_dict and "align_point" in d_dict:
            x1_a, y1_a, _ = d_dict["insert"]
            x2_a, y2_a, _ = d_dict["align_point"]
            span_a = hypot(x2_a - x1_a, y2_a - y1_a)
            if span_a > 1e-6:
                ux, uy = (x2_a - x1_a) / span_a, (y2_a - y1_a) / span_a
                nx, ny = -uy, ux
                h_use = h * (span_a / max(w_est, 1e-4)) if halign == 3 else h
                ly0_a, ly1_a = (-0.28 * h_use, h_use)
                if gen_flag & 4:
                    ly0_a, ly1_a = -ly1_a, -ly0_a
                c_xs = [x1_a + ly * nx for ly in (ly0_a, ly1_a)] + [x2_a + ly * nx for ly in (ly0_a, ly1_a)]
                c_ys = [y1_a + ly * ny for ly in (ly0_a, ly1_a)] + [y2_a + ly * ny for ly in (ly0_a, ly1_a)]
                return (min(c_xs), min(c_ys), max(c_xs), max(c_ys))

        if (halign != 0 or valign != 0) and "align_point" in d_dict:
            ax, ay, _ = d_dict["align_point"]
        elif "insert" in d_dict:
            ax, ay, _ = d_dict["insert"]
        else:
            return None

        if not raw_t or raw_t.isspace():
            return (ax, ay, ax, ay)

        if halign == 0:
            lx0, lx1 = (-w_est, 0.0) if (gen_flag & 2) else (0.0, w_est)
        elif halign == 1 or halign == 4:
            lx0, lx1 = -0.5 * w_est, 0.5 * w_est
        elif halign == 2:
            lx0, lx1 = (0.0, w_est) if (gen_flag & 2) else (-w_est, 0.0)
        else:
            lx0, lx1 = 0.0, w_est

        if halign == 4 or valign == 2:
            ly0, ly1 = -0.64 * h, 0.64 * h
        elif valign == 1:
            ly0, ly1 = 0.0, 1.28 * h
        elif valign == 3:
            ly0, ly1 = -1.28 * h, 0.0
        else:
            ly0, ly1 = -0.28 * h, h

        if gen_flag & 4:
            ly0, ly1 = -ly1, -ly0

        rot_deg = float(d_dict["rotation"]) if "rotation" in d_dict and d_dict["rotation"] else 0.0
        if abs(rot_deg) <= 1e-6 and abs(oblique_deg) <= 1e-6:
            return (ax + lx0, ay + ly0, ax + lx1, ay + ly1)

        shear = tan(radians(oblique_deg)) if abs(oblique_deg) > 1e-6 else 0.0
        rot_r = radians(rot_deg)
        cr, sr = cos(rot_r), sin(rot_r)
        xs_t = [ax + (lx + ly * shear) * cr - ly * sr for lx in (lx0, lx1) for ly in (ly0, ly1)]
        ys_t = [ay + (lx + ly * shear) * sr + ly * cr for lx in (lx0, lx1) for ly in (ly0, ly1)]
        return (min(xs_t), min(ys_t), max(xs_t), max(ys_t))

    if dt == "MTEXT":
        if not dxf_ns.hasattr("insert"):
            return None
        ins_m = dxf_ns.insert
        ax_m, ay_m = float(ins_m.x), float(ins_m.y)
        raw_m = str(getattr(ent, "text", "") or "")
        plain_m = _MTEXT_CTRL_RE.sub("", raw_m.replace("\\P", "\n").replace("\\p", "\n"))
        if not plain_m.strip():
            return (ax_m, ay_m, ax_m, ay_m)
        char_h = max(float(dxf_ns.get("char_height", 2.5) or 2.5), 1e-4)
        col_w = float(dxf_ns.get("width", 0.0) or 0.0)
        lspace = max(float(dxf_ns.get("line_spacing_factor", 1.0) or 1.0), 0.25)
        raw_lines = plain_m.split("\n")
        line_widths = [_estimate_text_run_width(ln_s, char_h, 1.0) for ln_s in raw_lines]
        if col_w > 1e-3:
            n_lines = sum(max(1, int(ceil(lw / col_w))) for lw in line_widths)
            w_tot = min(max(line_widths, default=0.0), col_w)
        else:
            n_lines = max(1, len(raw_lines))
            w_tot = max(line_widths, default=0.0)
        h_tot = char_h * (1.28 + max(0, n_lines - 1) * 1.66 * lspace)
        ap_code = int(dxf_ns.get("attachment_point", 1) or 1)
        if not (1 <= ap_code <= 9):
            ap_code = 1
        v_slot, h_slot = divmod(ap_code - 1, 3)
        if h_slot == 0:
            lx0_m, lx1_m = 0.0, w_tot
        elif h_slot == 1:
            lx0_m, lx1_m = -0.5 * w_tot, 0.5 * w_tot
        else:
            lx0_m, lx1_m = -w_tot, 0.0

        if v_slot == 0:
            ly0_m, ly1_m = -h_tot, 0.0
        elif v_slot == 1:
            ly0_m, ly1_m = -0.5 * h_tot, 0.5 * h_tot
        else:
            ly0_m, ly1_m = 0.0, h_tot

        if dxf_ns.hasattr("text_direction"):
            td = dxf_ns.text_direction
            td_len = hypot(float(td.x), float(td.y))
            cr_m, sr_m = (float(td.x) / td_len, float(td.y) / td_len) if td_len > 1e-9 else (1.0, 0.0)
        else:
            rot_m = radians(float(dxf_ns.get("rotation", 0.0) or 0.0))
            cr_m, sr_m = cos(rot_m), sin(rot_m)

        if abs(cr_m - 1.0) <= 1e-6 and abs(sr_m) <= 1e-6:
            return (ax_m + lx0_m, ay_m + ly0_m, ax_m + lx1_m, ay_m + ly1_m)
        xs_m = [ax_m + lx * cr_m - ly * sr_m for lx in (lx0_m, lx1_m) for ly in (ly0_m, ly1_m)]
        ys_m = [ay_m + lx * sr_m + ly * cr_m for lx in (lx0_m, lx1_m) for ly in (ly0_m, ly1_m)]
        return (min(xs_m), min(ys_m), max(xs_m), max(ys_m))

    return None


def _entity_box(
    ent: Any,
    pad: float = 2.5,
    *,
    bbox_cache: bbox.Cache | None = None,
) -> tuple[float, float, float, float] | None:
    try:
        fast_ext = _analytic_entity_extents_2d(ent)
        if fast_ext is not None:
            return _pad_box(fast_ext[0], fast_ext[1], fast_ext[2], fast_ext[3], pad=pad)
    except Exception:
        pass
    try:
        ext = bbox.extents([ent], cache=bbox_cache)
        if ext.has_data and isfinite(ext.extmin.x) and isfinite(ext.extmax.x):
            return _pad_box(float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y), pad=pad)
    except Exception:
        pass
    dt = ent.dxftype()
    if dt == "LINE":
        s, e = ent.dxf.start, ent.dxf.end
        return _pad_box(float(s.x), float(s.y), float(e.x), float(e.y), pad=pad)
    if dt in {"CIRCLE", "ARC"}:
        c = ent.dxf.center
        r = max(0.0, float(ent.dxf.radius))
        return _pad_box(float(c.x) - r, float(c.y) - r, float(c.x) + r, float(c.y) + r, pad=pad)
    if dt in {"TEXT", "MTEXT"} and ent.dxf.hasattr("insert"):
        ins = ent.dxf.insert
        return _pad_box(float(ins.x), float(ins.y), float(ins.x) + 4.0, float(ins.y) + 4.0, pad=pad)
    return None


_SPACING_SUM = re.compile(
    r"([0-9]{1,9})\s*[×xX*]\s*([0-9]{1,12}(?:\.[0-9]{1,6})?)\s*=\s*([0-9]{1,18}(?:\.[0-9]{1,6})?)"
)


def _spacing_sum(text: str) -> tuple[str, bool] | None:
    """A dimension such as 20×100=2000 claims the total and the pitch, not just the pitch."""
    if "=" not in text:
        return None
    match = _SPACING_SUM.fullmatch(text.strip())
    if match is None:
        return None
    from decimal import Decimal

    count, pitch, total = match.groups()
    valid = Decimal(total) > 0 and Decimal(count) * Decimal(pitch) == Decimal(total)
    return total, valid


def _literal_tolerance(text: str, allowed: float) -> float:
    """Explicit numeric text cannot claim more precision than the stated value allows."""
    equation = _spacing_sum(text)
    value = equation[0] if equation else text.strip()
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        return allowed
    return min(allowed, 0.5 * 10.0 ** -len(value.partition(".")[2]))


def _parse_displayed_nominal(
    raw_text: str,
    measured_value: float | None = None,
) -> tuple[float | None, bool]:
    """Return `(nominal_value, is_thread_callout)` from an explicit dimension override string."""
    cleaned = _MTEXT_CTRL_RE.sub("", raw_text or "").strip()
    if not cleaned or cleaned == "<>":
        return None, False
    equation = _spacing_sum(cleaned)
    if equation:
        return float(equation[0]), False
    cleaned = (
        cleaned.replace("%%c", "⌀")
        .replace("%%C", "⌀")
        .replace("%%d", "°")
        .replace("%%D", "°")
        .replace("%%p", "±")
        .replace("%%P", "±")
    )
    if "<>" in cleaned:
        if measured_value is None or not isfinite(measured_value):
            return None, False
        pre, _, post = cleaned.partition("<>")
        pre_no_count = _LEADING_COUNT_RE.sub("", pre).strip()
        fmt_meas = f"{round(float(measured_value), 6):g}"
        if "." in fmt_meas and re.match(r"^\d", post):
            fmt_meas_int = str(int(round(float(measured_value))))
            cleaned = f"{pre_no_count}{fmt_meas_int}{post.replace('<>', fmt_meas_int)}".strip()
        else:
            cleaned = f"{pre_no_count}{fmt_meas}{post.replace('<>', fmt_meas)}".strip()
    else:
        cleaned = _LEADING_COUNT_RE.sub("", cleaned).strip()

    if cleaned.startswith("(") and cleaned.endswith(")") and len(cleaned) > 2:
        inner = cleaned[1:-1].strip()
        if inner and "(" not in inner and ")" not in inner:
            cleaned = inner
    is_thread = bool(re.match(r"^[Mm]\s*\d+", cleaned))
    cleaned_no_tol = _TOL_SUFFIX_RE.sub("", cleaned).strip()
    cleaned_no_prefix = re.sub(r"^(?:[⌀∅ØøΦφRrCcMm]|SR|S⌀|SΦ)\s*", "", cleaned_no_tol).strip()
    m = _NOMINAL_NUM_RE.match(cleaned_no_prefix)
    if not m:
        return None, is_thread
    val = float(m.group(1))
    return (val if isfinite(val) else None), is_thread


def _measure_true_dimension_geometry(ent: Any) -> float | None:
    """Compute true geometric distance/diameter/radius of a DIMENSION entity."""
    dtype = int(ent.dxf.get("dimtype", 0)) & 7
    dimlfac = 1.0 if dtype in {2, 5} else resolve_effective_dimlfac(getattr(ent, "doc", None), ent)

    measured: float | None = None
    already_scaled = False
    try:
        gm = ent.get_measurement()
        if isinstance(gm, (int, float)) and isfinite(gm) and float(gm) > 1e-6:
            measured = float(gm)
    except Exception:
        measured = None

    if measured is None:
        if dtype in {0, 1} and ent.dxf.hasattr("defpoint2") and ent.dxf.hasattr("defpoint3"):
            p2, p3 = ent.dxf.defpoint2, ent.dxf.defpoint3
            if dtype == 1:
                measured = hypot(
                    float(p3.x) - float(p2.x),
                    float(p3.y) - float(p2.y),
                    float(p3.z) - float(p2.z),
                )
            else:
                try:
                    ocs = ent.ocs()
                    o2 = ocs.from_wcs(p2)
                    o3 = ocs.from_wcs(p3)
                    dx, dy = float(o3.x) - float(o2.x), float(o3.y) - float(o2.y)
                except Exception:
                    dx, dy = float(p3.x) - float(p2.x), float(p3.y) - float(p2.y)
                ang = radians(float(ent.dxf.get("angle", 0.0)))
                proj = abs(dx * cos(ang) + dy * sin(ang))
                measured = proj if proj > 1e-5 else hypot(dx, dy)
        elif dtype in {3, 4} and ent.dxf.hasattr("defpoint") and ent.dxf.hasattr("defpoint4"):
            p0, p4 = ent.dxf.defpoint, ent.dxf.defpoint4
            measured = hypot(
                float(p4.x) - float(p0.x),
                float(p4.y) - float(p0.y),
                float(p4.z) - float(p0.z),
            )
        elif ent.dxf.hasattr("actual_measurement"):
            am = float(ent.dxf.actual_measurement)
            if isfinite(am) and am > 1e-6:
                measured = am
                already_scaled = True

    if measured is None or measured <= 1e-6:
        return None
    return measured if already_scaled else (measured * dimlfac)


def _segment_intersects_rect(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    rx0: float,
    ry0: float,
    rx1: float,
    ry1: float,
) -> bool:
    """Unrolled Liang-Barsky line segment vs axis-aligned rectangle intersection test."""
    if (x1 < rx0 and x2 < rx0) or (x1 > rx1 and x2 > rx1) or (y1 < ry0 and y2 < ry0) or (y1 > ry1 and y2 > ry1):
        return False
    dx = x2 - x1
    dy = y2 - y1
    if -1e-12 <= dy <= 1e-12 or -1e-12 <= dx <= 1e-12:
        return True
    if dx > 0.0:
        tx0 = (rx0 - x1) / dx
        tx1 = (rx1 - x1) / dx
    else:
        tx0 = (rx1 - x1) / dx
        tx1 = (rx0 - x1) / dx
    if dy > 0.0:
        ty0 = (ry0 - y1) / dy
        ty1 = (ry1 - y1) / dy
    else:
        ty0 = (ry1 - y1) / dy
        ty1 = (ry0 - y1) / dy
    u1 = tx0 if tx0 >= ty0 else ty0
    if u1 < 0.0:
        u1 = 0.0
    u2 = tx1 if tx1 <= ty1 else ty1
    if u2 > 1.0:
        u2 = 1.0
    return u1 <= u2


def _max_insert_nesting_depth(doc: ezdxf.document.Drawing, block_name: str, seen: set[str] | None = None) -> int:
    visited = set(seen or ())
    if block_name in visited or block_name not in doc.blocks:
        return 0
    visited.add(block_name)
    blk = doc.blocks.get(block_name)
    if blk is None:
        return 0
    sub_depths = [
        1 + _max_insert_nesting_depth(doc, str(child.dxf.name), visited)
        for child in blk
        if child.dxftype() == "INSERT"
    ]
    return max(sub_depths, default=1)


def _fast_text_anchor(ent: Any, dt: str) -> Any:
    dxf_ns = ent.dxf
    if dt == "TEXT":
        if (int(dxf_ns.get("halign", 0) or 0) != 0 or int(dxf_ns.get("valign", 0) or 0) != 0) and dxf_ns.hasattr("align_point"):
            return dxf_ns.align_point
    return dxf_ns.insert


def _is_valid_dxf_layer_name(name: str) -> bool:
    return bool(name) and (validator.is_valid_table_name(name) or validator.is_adsk_special_layer(name))


def _is_valid_dxf_block_name(name: str) -> bool:
    if not name:
        return False
    if name.startswith("*"):
        return len(name) > 1 and validator.is_valid_table_name(name[1:])
    return validator.is_valid_table_name(name)


def _readonly_structural_audit_with_scan(
    doc: ezdxf.document.Drawing,
) -> tuple[list[dict[str, str]], list[Any] | None, bool]:
    """Zero-mutation read-only DXF structural auditor + single-pass ModelSpace & structure scan."""
    errors: list[dict[str, str]] = []

    rootdict = getattr(doc, "rootdict", None)
    if rootdict is None or getattr(rootdict, "dxftype", lambda: "")() != "DICTIONARY":
        errors.append({"code": "ROOT_DICT_NOT_FOUND", "message": "Missing or invalid DXF root dictionary"})
        return errors, None, False

    for req_key in ("ACAD_GROUP", "ACAD_PLOTSTYLENAME"):
        try:
            if req_key not in rootdict:
                errors.append({"code": "MISSING_REQUIRED_ROOT_DICT_ENTRY", "message": f"Missing rootdict entry: {req_key}"})
        except Exception:
            errors.append({"code": "MISSING_REQUIRED_ROOT_DICT_ENTRY", "message": f"Corrupt rootdict lookup: {req_key}"})

    if rootdict.dxf.hasattr("owner") and str(rootdict.dxf.owner) != "0":
        errors.append({"code": "INVALID_OWNER_HANDLE", "message": f"Invalid rootdict owner handle: {rootdict.dxf.owner}"})

    tables = getattr(doc, "tables", None)
    if tables is None:
        errors.append({"code": "TABLE_NOT_FOUND", "message": "Missing DXF TABLES section"})
        return errors, None, False

    known_linetypes: set[str] = {"bylayer", "byblock"}
    known_styles: set[str] = set()
    known_dimstyles: set[str] = set()
    known_blocks: set[str] = set()
    valid_layer_cache: dict[str, bool] = {}

    # 1. Validate symbol tables (`linetypes`, `layers`, `styles`, `dimstyles`, `appids`, `block_records`)
    seen_lt: set[str] = set()
    for lt_ent in getattr(doc, "linetypes", ()):
        if not lt_ent.is_alive:
            continue
        lt_name = str(lt_ent.dxf.get("name", "") or "")
        if not lt_name or not validator.is_valid_table_name(lt_name):
            errors.append({"code": "INVALID_TABLE_NAME", "message": f"Invalid linetype name {lt_name!r}"})
        lt_key = validator.make_table_key(lt_name)
        if lt_key in seen_lt:
            errors.append({"code": "DUPLICATE_TABLE_ENTRY_NAME", "message": f"Duplicate linetype {lt_name!r}"})
        seen_lt.add(lt_key)
        known_linetypes.add(lt_key)

    seen_lyr: set[str] = set()
    for lyr_ent in getattr(doc, "layers", ()):
        if not lyr_ent.is_alive:
            continue
        lyr_name = str(lyr_ent.dxf.get("name", "") or "")
        l_ok = _is_valid_dxf_layer_name(lyr_name)
        valid_layer_cache[lyr_name] = l_ok
        if not l_ok:
            errors.append({"code": "INVALID_LAYER_NAME", "message": f"Invalid layer table name {lyr_name!r}"})
        l_key = validator.make_table_key(lyr_name)
        if l_key in seen_lyr:
            errors.append({"code": "DUPLICATE_TABLE_ENTRY_NAME", "message": f"Duplicate layer {lyr_name!r}"})
        seen_lyr.add(l_key)
        if lyr_ent.dxf.hasattr("linetype"):
            lyr_lt_k = validator.make_table_key(str(lyr_ent.dxf.linetype))
            if lyr_lt_k not in known_linetypes:
                errors.append({"code": "UNDEFINED_LINETYPE", "message": f"Layer {lyr_name!r} references undefined linetype {lyr_ent.dxf.linetype!r}"})

    seen_st: set[str] = set()
    for st_ent in getattr(doc, "styles", ()):
        if not st_ent.is_alive:
            continue
        st_name = str(st_ent.dxf.get("name", "") or "")
        is_shape_font = (int(st_ent.dxf.get("flags", 0) or 0) & 1) != 0
        if st_name == "" and is_shape_font:
            continue
        if not st_name or not validator.is_valid_table_name(st_name):
            errors.append({"code": "INVALID_TABLE_NAME", "message": f"Invalid text style name {st_name!r}"})
        st_key = validator.make_table_key(st_name)
        if st_key in seen_st:
            errors.append({"code": "DUPLICATE_TABLE_ENTRY_NAME", "message": f"Duplicate text style {st_name!r}"})
        seen_st.add(st_key)
        known_styles.add(st_key)

    seen_ds: set[str] = set()
    for ds_ent in getattr(doc, "dimstyles", ()):
        if not ds_ent.is_alive:
            continue
        ds_name = str(ds_ent.dxf.get("name", "") or "")
        if not ds_name or not validator.is_valid_table_name(ds_name):
            errors.append({"code": "INVALID_DIMSTYLE", "message": f"Invalid dimstyle name {ds_name!r}"})
        ds_key = validator.make_table_key(ds_name)
        if ds_key in seen_ds:
            errors.append({"code": "DUPLICATE_TABLE_ENTRY_NAME", "message": f"Duplicate dimstyle {ds_name!r}"})
        seen_ds.add(ds_key)
        known_dimstyles.add(ds_key)

    seen_app: set[str] = set()
    for app_ent in getattr(doc, "appids", ()):
        if not app_ent.is_alive:
            continue
        app_name = str(app_ent.dxf.get("name", "") or "")
        if not app_name or not validator.is_valid_table_name(app_name):
            errors.append({"code": "INVALID_TABLE_NAME", "message": f"Invalid appid name {app_name!r}"})
        app_key = validator.make_table_key(app_name)
        if app_key in seen_app:
            errors.append({"code": "DUPLICATE_TABLE_ENTRY_NAME", "message": f"Duplicate appid {app_name!r}"})
        seen_app.add(app_key)

    seen_br: set[str] = set()
    for br_ent in getattr(doc, "block_records", ()):
        if not br_ent.is_alive:
            continue
        br_name = str(br_ent.dxf.get("name", "") or "")
        if not _is_valid_dxf_block_name(br_name):
            errors.append({"code": "INVALID_TABLE_NAME", "message": f"Invalid block_record name {br_name!r}"})
        br_key = validator.make_table_key(br_name)
        if br_key in seen_br:
            errors.append({"code": "DUPLICATE_TABLE_ENTRY_NAME", "message": f"Duplicate block_record {br_name!r}"})
        seen_br.add(br_key)
        known_blocks.add(br_key)

    try:
        msp = doc.modelspace()
        msp_br_handle = getattr(msp, "block_record_handle", None)
    except Exception:
        errors.append({"code": "MODELSPACE_NOT_FOUND", "message": "Missing ModelSpace layout"})
        return errors, None, False

    blocks_sec = getattr(doc, "blocks", None)
    if blocks_sec is None:
        errors.append({"code": "TABLE_NOT_FOUND", "message": "Missing BLOCKS section"})
        return errors, None, False

    has_non_layout_blocks = False
    for blk in blocks_sec:
        if not getattr(blk, "is_any_layout", False):
            has_non_layout_blocks = True
        b_nm = str(getattr(blk, "name", "") or "")
        if not _is_valid_dxf_block_name(b_nm):
            errors.append({"code": "INVALID_TABLE_NAME", "message": f"Invalid block name {b_nm!r}"})
        known_blocks.add(validator.make_table_key(b_nm))

    # 2. Read-only entity handle, owner, layer, linetype/style/dimstyle & INSERT block reference validation
    entitydb = getattr(doc, "entitydb", None)
    # ezdxf 1.4.x stores the handle map in _database. Retain the generic mapping
    # fallback for alternate document adapters and validate each entity's identity.
    entitydb_entries = getattr(entitydb, "entries", getattr(entitydb, "_database", entitydb))
    edb_get = entitydb_entries.get if isinstance(entitydb_entries, dict) else None
    seen_handles: set[str] = set()
    seen_handles_add = seen_handles.add
    block_dep_graph: dict[str, list[str]] = {}
    valid_owner_cache: dict[str, bool] = {}
    valid_lt_cache: dict[str, bool] = {}
    valid_st_cache: dict[str, bool] = {}
    valid_ds_cache: dict[str, bool] = {}
    has_any_insert = False
    has_paper_viewport = False
    msp_entities: list[Any] = []
    msp_append = msp_entities.append

    def _audit_slow_entity(ent: Any, blk_key_owner: str | None) -> None:
        d_dict = ent.dxf.__dict__
        raw_h = d_dict.get("handle")
        if not raw_h:
            errors.append({"code": "INVALID_ENTITY_HANDLE", "message": f"Missing handle on {ent.DXFTYPE}"})
        else:
            h_str = raw_h if type(raw_h) is str else str(raw_h)
            h_up = h_str.upper()
            try:
                h_num = int(h_up, 16)
            except ValueError:
                h_num = -1
            if h_num <= 0:
                errors.append({"code": "INVALID_ENTITY_HANDLE", "message": f"Invalid hex handle {h_str!r}"})
            else:
                if h_up in seen_handles:
                    errors.append({"code": "INVALID_ENTITY_HANDLE", "message": f"Duplicate entity handle {h_up}"})
                else:
                    seen_handles_add(h_up)
                if entitydb_entries is not None and h_str not in entitydb_entries and h_up not in entitydb_entries:
                    errors.append({"code": "INVALID_ENTITY_HANDLE", "message": f"Handle {h_up} missing from entitydb"})

        if "owner" in d_dict:
            raw_own = d_dict["owner"]
            own_s = raw_own if type(raw_own) is str else str(raw_own or "")
            own_ok = valid_owner_cache.get(own_s)
            if own_ok is None:
                own_ok = (
                    bool(own_s)
                    and own_s != "0"
                    and validator.is_handle(own_s)
                    and (entitydb_entries is None or own_s in entitydb_entries or own_s.upper() in entitydb_entries)
                )
                valid_owner_cache[own_s] = own_ok
            if not own_ok:
                errors.append({"code": "INVALID_OWNER_HANDLE", "message": f"Invalid owner handle {own_s!r}"})

        if "layer" in d_dict:
            raw_lyr = d_dict["layer"]
            e_lyr = raw_lyr if type(raw_lyr) is str else str(raw_lyr)
            l_valid = valid_layer_cache.get(e_lyr)
            if l_valid is None:
                l_valid = _is_valid_dxf_layer_name(e_lyr)
                valid_layer_cache[e_lyr] = l_valid
            if not l_valid:
                errors.append({"code": "INVALID_LAYER_NAME", "message": f"Invalid entity layer name {e_lyr!r}"})

    for blk in blocks_sec:
        is_layout_blk = bool(getattr(blk, "is_any_layout", False))
        blk_br_h = getattr(blk, "block_record_handle", None)
        is_msp_blk = msp_br_handle is not None and blk_br_h == msp_br_handle
        is_paper_blk = is_layout_blk and not is_msp_blk
        b_key_own = None if is_layout_blk else validator.make_table_key(str(blk.name))
        for ent in blk:
            dxf_ns = getattr(ent, "dxf", None)
            if dxf_ns is None:
                continue
            if is_msp_blk:
                msp_append(ent)
            d_dict = dxf_ns.__dict__
            raw_h = d_dict.get("handle")
            if (
                edb_get is not None
                and type(raw_h) is str
                and edb_get(raw_h) is ent
                and raw_h not in seen_handles
                and _HEX_NONZERO_MATCH(raw_h) is not None
            ):
                seen_handles_add(raw_h)
                if "owner" in d_dict:
                    raw_own = d_dict["owner"]
                    own_ok = valid_owner_cache.get(raw_own) if type(raw_own) is str else None
                    if own_ok is None:
                        own_s = raw_own if type(raw_own) is str else str(raw_own or "")
                        own_ok = (
                            bool(own_s)
                            and own_s != "0"
                            and validator.is_handle(own_s)
                            and (own_s in entitydb_entries or own_s.upper() in entitydb_entries)
                        )
                        valid_owner_cache[own_s] = own_ok
                    if not own_ok:
                        errors.append({"code": "INVALID_OWNER_HANDLE", "message": f"Invalid owner handle {raw_own!r}"})
                if "layer" in d_dict:
                    raw_lyr = d_dict["layer"]
                    l_valid = valid_layer_cache.get(raw_lyr) if type(raw_lyr) is str else None
                    if l_valid is None:
                        e_lyr = raw_lyr if type(raw_lyr) is str else str(raw_lyr)
                        l_valid = _is_valid_dxf_layer_name(e_lyr)
                        valid_layer_cache[e_lyr] = l_valid
                    if not l_valid:
                        errors.append({"code": "INVALID_LAYER_NAME", "message": f"Invalid entity layer name {raw_lyr!r}"})
            else:
                _audit_slow_entity(ent, b_key_own)

            if "linetype" in d_dict:
                lt_s = str(d_dict["linetype"])
                lt_ok = valid_lt_cache.get(lt_s)
                if lt_ok is None:
                    lt_ok = validator.make_table_key(lt_s) in known_linetypes
                    valid_lt_cache[lt_s] = lt_ok
                if not lt_ok:
                    errors.append({"code": "UNDEFINED_LINETYPE", "message": f"Undefined linetype {lt_s!r}"})

            if "style" in d_dict:
                st_s = str(d_dict["style"])
                if st_s:
                    st_ok = valid_st_cache.get(st_s)
                    if st_ok is None:
                        st_ok = validator.make_table_key(st_s) in known_styles
                        valid_st_cache[st_s] = st_ok
                    if not st_ok:
                        errors.append({"code": "UNDEFINED_TEXT_STYLE", "message": f"Undefined text style {st_s!r}"})

            if "dimstyle" in d_dict:
                ds_s = str(d_dict["dimstyle"])
                if ds_s:
                    ds_ok = valid_ds_cache.get(ds_s)
                    if ds_ok is None:
                        ds_ok = validator.make_table_key(ds_s) in known_dimstyles
                        valid_ds_cache[ds_s] = ds_ok
                    if not ds_ok:
                        errors.append({"code": "UNDEFINED_DIMENSION_STYLE", "message": f"Undefined dimstyle {ds_s!r}"})

            if "color" in d_dict:
                col_v = d_dict["color"]
                if type(col_v) is not int or col_v < 0 or col_v > 257:
                    try:
                        ci = int(col_v)
                    except (TypeError, ValueError):
                        ci = -1
                    if ci < 0 or ci > 257:
                        errors.append({"code": "INVALID_COLOR_INDEX", "message": f"Invalid ACI color {col_v!r}"})

            dt_e = ent.DXFTYPE
            if dt_e == "INSERT":
                has_any_insert = True
                ins_name = str(d_dict.get("name") or "")
                ins_k = validator.make_table_key(ins_name) if ins_name else ""
                if not ins_name or not _is_valid_dxf_block_name(ins_name) or ins_k not in known_blocks:
                    errors.append({"code": "UNDEFINED_BLOCK", "message": f"Undefined or invalid INSERT block {ins_name!r}"})
                elif b_key_own is not None:
                    block_dep_graph.setdefault(b_key_own, []).append(ins_k)
                for att_e in getattr(ent, "attribs", ()):
                    if getattr(att_e, "dxf", None) is not None:
                        _audit_slow_entity(att_e, None)
                        att_d = att_e.dxf.__dict__
                        if "linetype" in att_d and validator.make_table_key(str(att_d["linetype"])) not in known_linetypes:
                            errors.append({"code": "UNDEFINED_LINETYPE", "message": f"Undefined linetype {att_d['linetype']!r}"})
                        if "style" in att_d and att_d["style"] and validator.make_table_key(str(att_d["style"])) not in known_styles:
                            errors.append({"code": "UNDEFINED_TEXT_STYLE", "message": f"Undefined text style {att_d['style']!r}"})
            elif dt_e == "SPLINE":
                deg = int(d_dict.get("degree", 3) or 3)
                n_cp = len(ent.control_points)
                n_kn = len(ent.knots)
                n_fp = len(ent.fit_points)
                if (
                    (n_cp == 0 and n_fp < 2)
                    or (n_cp == 0 and n_kn > 0)
                    or (n_cp > 0 and (n_cp < deg + 1 or (n_kn > 0 and n_kn != n_cp + deg + 1)))
                ):
                    errors.append({"code": "INVALID_SPLINE_DEFINITION", "message": "Invalid SPLINE knot/control/fit point count"})
            elif is_paper_blk and dt_e == "VIEWPORT":
                has_paper_viewport = True

    # 3. Read-only DFS block reference cycle check
    if block_dep_graph:
        visit_state: dict[str, int] = {}

        def _has_blk_cycle(bk: str) -> bool:
            st_b = visit_state.get(bk, 0)
            if st_b == 1:
                return True
            if st_b == 2:
                return False
            visit_state[bk] = 1
            for child_bk in block_dep_graph.get(bk, ()):
                if _has_blk_cycle(child_bk):
                    return True
            visit_state[bk] = 2
            return False

        for start_bk in list(block_dep_graph.keys()):
            if visit_state.get(start_bk, 0) == 0 and _has_blk_cycle(start_bk):
                errors.append({"code": "INVALID_BLOCK_REFERENCE_CYCLE", "message": f"Cyclic block reference at {start_bk!r}"})

    can_fast_struct = not has_non_layout_blocks and not has_any_insert and not has_paper_viewport
    return errors, msp_entities, can_fast_struct


def _readonly_structural_audit(doc: ezdxf.document.Drawing) -> list[dict[str, str]]:
    """Zero-mutation read-only DXF structural auditor (never alters `doc` tables, entities, or trashcan)."""
    return _readonly_structural_audit_with_scan(doc)[0]


def _readonly_structural_error_count(doc: ezdxf.document.Drawing) -> int:
    """Non-mutating O(N) DXF structural sanity check (never alters `dxf_doc` tables or trashcan)."""
    return len(_readonly_structural_audit_with_scan(doc)[0])


_PLANAR_AUDITS: WeakKeyDictionary = WeakKeyDictionary()
_PLANAR_LOCK = threading.Lock()


def _planar_snapshot(entities: list[Any]) -> list[Any] | None:
    """Capture exact modelspace inputs for repeat audits of simple planar drawings.

    No identity-only or stat-only reuse. In particular, LWPolyline vertices live
    outside the DXF namespace and may be edited in place between two requests.
    """
    state = []
    for entity in entities:
        kind = entity.DXFTYPE
        if kind not in {"LINE", "CIRCLE", "ARC", "LWPOLYLINE", "TEXT"}:
            return None
        fields = entity.dxf.__dict__.copy()
        fields.pop("_entity", None)  # do not retain the document through its entities
        if "extrusion" in fields and not _has_planar_default_extrusion(fields):
            return None
        # Outside the analytic TEXT path, ezdxf computes extents from the
        # current style and installed font. Neither is part of this snapshot.
        if kind == "TEXT" and (
            "insert" not in fields or abs(float(fields.get("oblique") or 0.0)) >= _TEXT_OBLIQUE_LIMIT
        ):
            return None
        vertices = entity.lwpoints.values.tobytes() if kind == "LWPOLYLINE" else None
        state.append((kind, fields, vertices))
    return state


def _matches_planar_snapshot(entities: list[Any], state: list[Any]) -> bool:
    """Compare all current fields in order without retaining a second whole sheet."""
    if len(entities) != len(state):
        return False
    for entity, (kind, fields, vertices) in zip(entities, state):
        if entity.DXFTYPE != kind:
            return False
        current = entity.dxf.__dict__.copy()
        current.pop("_entity", None)
        if current != fields or ("extrusion" in current and not _has_planar_default_extrusion(current)):
            return False
        if kind == "LWPOLYLINE" and entity.lwpoints.values.tobytes() != vertices:
            return False
    return True


def audit_legacy_dxf(
    dxf_path: Path | str | Any = None,
    *,
    gap_tolerance_mm: float = 2.0,
    dim_rel_tol: float = 0.02,
    dim_abs_tol: float = 0.15,
    dxf_doc: Any | None = None,
) -> LegacyAuditReport:
    """Run standalone engineering health, tampering, topology & collision audit on any DXF file or in-memory Drawing."""
    if dxf_doc is None and dxf_path is not None and hasattr(dxf_path, "modelspace"):
        dxf_doc = dxf_path
        dxf_path = getattr(dxf_doc, "filename", None)

    if dxf_doc is not None:
        doc = dxf_doc
        if dxf_path is not None and str(dxf_path) != "":
            cand_p = Path(dxf_path).expanduser()
            if cand_p.is_file():
                resolved_p = cand_p.resolve()
                resolved_str = str(resolved_p)
                digest = sha256_file(resolved_p)
            else:
                resolved_str = str(cand_p)
                digest = hashlib.sha256(f"in-memory:{resolved_str}:{len(doc.entitydb)}".encode("utf-8")).hexdigest()
        else:
            doc_fn = getattr(doc, "filename", None)
            if doc_fn and Path(doc_fn).expanduser().is_file():
                resolved_p = Path(doc_fn).expanduser().resolve()
                resolved_str = str(resolved_p)
                digest = sha256_file(resolved_p)
            else:
                resolved_str = str(doc_fn or "<in_memory_dxf>")
                digest = hashlib.sha256(f"in-memory:{len(doc.entitydb)}".encode("utf-8")).hexdigest()
    else:
        if dxf_path is None or str(dxf_path) == "":
            raise ValueError("dxf_path or dxf_doc must be provided")
        resolved_p = Path(dxf_path).expanduser().resolve(strict=True)
        resolved_str = str(resolved_p)
        digest = sha256_file(resolved_p)
        doc = ezdxf.readfile(resolved_p)

    # Zero-mutation read-only structural audit across ALL paths (disk, in-memory `dxf_doc`, and >2,000 entities)
    edb_obj = getattr(doc, "entitydb", None)
    was_gc_top = gc.isenabled()
    if was_gc_top and edb_obj is not None and len(edb_obj) >= 2000:
        gc.disable()
    try:
        struct_errs, scanned_msp_entities, can_fast_struct = _readonly_structural_audit_with_scan(doc)
        structural_err_cnt = len(struct_errs)
        if can_fast_struct:
            drawing_structure = {
                "blocks": [],
                "unresolved_inserts": [],
                "paper_layouts": [
                    {"name": layout.name, "viewports": []}
                    for layout in doc.layouts
                    if not layout.is_modelspace
                ],
            }
        else:
            drawing_structure = inspect_drawing_structure(doc)
        if scanned_msp_entities is not None:
            entities = scanned_msp_entities
        else:
            try:
                msp = doc.modelspace()
                entities = [e for e in msp if getattr(e, "dxf", None) is not None]
            except Exception:
                entities = []
                structural_err_cnt += 1
    finally:
        if was_gc_top:
            gc.enable()
    insunits = int(getattr(doc, "units", 0) or 0)
    # Always perform the structural checks above. Reuse only immutable geometry
    # findings, after checking current attributes, entity order, units and tolerances.
    from .gear_review import describe_issue, review_gears

    gear_check = review_gears(doc, name=Path(resolved_str).name)
    has_gears = gear_check["status"] != "not_applicable"
    state = None
    if not has_gears and dxf_doc is not None and can_fast_struct and not structural_err_cnt and len(entities) >= 2000:
        params = (insunits, gap_tolerance_mm, dim_rel_tol, dim_abs_tol)
        with _PLANAR_LOCK:
            previous = _PLANAR_AUDITS.get(doc)
        if previous is not None and previous[0] == params and _matches_planar_snapshot(entities, previous[1]):
            cached = previous[2]
            return replace(cached, dxf_path=resolved_str, sha256=digest,
                           summary=dict(cached.summary), drawing_structure=drawing_structure)
        state = _planar_snapshot(entities)
    bbox_cache = bbox.Cache()
    gap_tol_doc = _mm_to_doc_units(gap_tolerance_mm, insunits)
    degen_tol_doc = _mm_to_doc_units(1e-4, insunits)
    coord_q = _mm_to_doc_units(1e-3, insunits)
    text_q = _mm_to_doc_units(1e-2, insunits)
    snap_q = _mm_to_doc_units(0.002, insunits)
    pad_doc = _mm_to_doc_units(3.0, insunits)
    dim_abs_doc = _mm_to_doc_units(dim_abs_tol, insunits)

    issues: list[LegacyAuditIssue] = []

    def gap_guidance(*handles: str) -> str:
        # A short gap is evidence to review, never a connectivity decision.
        # Evaluate both members because only one may belong to a device.
        for handle in handles:
            entity = doc.entitydb.get(handle)
            if entity is not None and str(entity.dxf.get("layer", "0")).upper() in {"EQUIP", "WIRE", "BUS"}:
                return "若为接线图，请核对设备符号、端子及导线走向。保留有意断开的部位，勿仅凭间距自动连接。"
        return "请确认此处是否为填充或下料所需的闭合边界。确认漏接后再修补微缝。"

    def _emit(
        code: str,
        severity: str,
        category: str,
        message_zh: str,
        handles: list[str] | tuple[str, ...],
        location_box: tuple[float, float, float, float] | None = None,
        suggestion_zh: str = "",
        measured_value: float | None = None,
        displayed_value: float | None = None,
    ) -> None:
        idx = len(issues) + 1
        issues.append(
            LegacyAuditIssue(
                issue_id=f"LEG-{idx:03d}",
                code=code,
                severity=severity,
                category=category,
                message_zh=message_zh,
                handles=tuple(str(h).upper() for h in handles if h),
                location_box=location_box,
                suggestion_zh=suggestion_zh,
                measured_value=round(measured_value, 5) if measured_value is not None else None,
                displayed_value=round(displayed_value, 5) if displayed_value is not None else None,
            )
        )

    for finding in gear_check["issues"]:
        a, b = finding.get("start"), finding.get("end")
        _emit(
            finding["code"], "error" if finding["severity"] == "error" else "warning",
            "topology", describe_issue(finding), finding.get("handles", ()),
            location_box=_pad_box(*a, *b, pad=pad_doc) if a and b else None,
            suggestion_zh="核对轮缘、孔口及剖切面后的可见投影。装配按轴身遮挡裁剪，保留孔槽留白。",
        )

    if structural_err_cnt > 0:
        _emit(
            "DXF_STRUCTURAL_ERROR",
            "error",
            "hygiene",
            f"DXF 底层结构审计检出 {structural_err_cnt} 处句柄或表记录损坏",
            (),
            suggestion_zh="建议先执行结构修复或重新导出标准 R2018 DXF。",
        )

    # ------------------------------------------------------------------
    # 1. Layer, Unit & Block Hygiene
    # ------------------------------------------------------------------
    if insunits == 0:
        _emit(
            "UNITLESS_DRAWING",
            "warning",
            "hygiene",
            "图纸未设置物理单位（$INSUNITS = 0），跨软件导入或英制/公制混用极易导致比例失真",
            (),
            suggestion_zh="建议将 $INSUNITS 显式归一化为 4（毫米 mm）。",
        )

    layer0_count = 0
    inserts: list[Any] = []
    dimensions_list: list[Any] = []
    solids_list: list[Any] = []
    all_lines: list[Any] = []
    text_entities: list[Any] = []
    for e in entities:
        e_dict = e.dxf.__dict__
        if e_dict.get("layer", "0") == "0":
            layer0_count += 1
        dt_e = e.DXFTYPE
        if dt_e == "LINE":
            all_lines.append(e)
        elif dt_e == "TEXT" or dt_e == "MTEXT":
            text_entities.append(e)
        elif dt_e == "INSERT":
            inserts.append(e)
        elif dt_e == "DIMENSION":
            dimensions_list.append(e)
        elif dt_e == "SOLID":
            solids_list.append(e)

    if len(entities) >= 6 and layer0_count / len(entities) >= 0.80:
        _emit(
            "LAYER_ZERO_DUMPING",
            "warning",
            "hygiene",
            f"共 {layer0_count}/{len(entities)} 个图元（{layer0_count * 100 // len(entities)}%）全部堆叠在默认 0 图层，缺少轮廓/中心线/尺寸分层",
            tuple(str(e.dxf.handle) for e in entities[:6]),
            suggestion_zh="建议按 GB/T 图层规范拆分 OUTLINE、CENTER、DIM、TEXT、HATCH。",
        )

    deep_inserts: list[tuple[Any, int]] = []
    for ins in inserts:
        bname = str(ins.dxf.get("name", ""))
        if bname.startswith("*"):
            continue
        depth = _max_insert_nesting_depth(doc, bname)
        if depth >= 2:
            deep_inserts.append((ins, depth))
    if deep_inserts:
        top_ins, max_d = max(deep_inserts, key=lambda item: item[1])
        _emit(
            "NESTED_BLOCK_REFERENCE",
            "warning",
            "hygiene",
            f"检测到 {len(deep_inserts)} 处多层嵌套块引用（最深 {max_d} 层，块名 {top_ins.dxf.name!r}），可能导致下游审图与 CAM 漏读内部轮廓",
            tuple(str(i.dxf.handle) for i, _ in deep_inserts[:6]),
            location_box=_entity_box(top_ins, pad=pad_doc, bbox_cache=bbox_cache),
            suggestion_zh="建议对多层嵌套图块执行受控展开或统一块基点与单位。",
        )

    # ------------------------------------------------------------------
    # 2. Tampered Dimensions & Exploded Fake Dimensions
    # ------------------------------------------------------------------
    for ent in dimensions_list:
        raw_txt = str(ent.dxf.get("text", "")).strip()
        if not raw_txt or raw_txt == "<>":
            continue
        true_val = _measure_true_dimension_geometry(ent)
        if true_val is None:
            continue
        disp_val, is_thread = _parse_displayed_nominal(raw_txt, measured_value=true_val)
        if disp_val is None:
            continue
        if is_thread and 0.72 * disp_val <= true_val <= 1.05 * disp_val:
            continue
        allowed_diff = max(dim_abs_doc, abs(disp_val) * dim_rel_tol)
        label = _MTEXT_CTRL_RE.sub("", raw_txt).strip()
        equation = _spacing_sum(label)
        # The legacy screen has its own documented tolerance for ordinary
        # unscaled drawings. Scaled paper views must not amplify it. Formal
        # acceptance checks the precision of every linear numeric override.
        if (int(ent.dxf.get("dimtype", 0)) & 7) in (0, 1) and (
            equation is not None or resolve_effective_dimlfac(doc, ent) != 1.0
        ):
            allowed_diff = _literal_tolerance(label, allowed_diff)
        invalid_sum = equation is not None and not equation[1]
        if invalid_sum or abs(disp_val - true_val) > allowed_diff:
            _emit(
                "TAMPERED_DIMENSION_TEXT",
                "error",
                "tampering",
                (f"标注 #{ent.dxf.handle} 分段间距乘积与总长不一致「{raw_txt}」" if invalid_sum else
                 f"篡改尺寸告警：标注 #{ent.dxf.handle} 显示文字为「{raw_txt}」（标称 {disp_val:g}），但几何实测值为 {true_val:.3f}（偏差 {abs(disp_val - true_val):.3f}）"),
                (str(ent.dxf.handle),),
                location_box=_entity_box(ent, pad=pad_doc * 1.3, bbox_cache=bbox_cache),
                suggestion_zh="请核对是否人为手动改写了尺寸文字而未同步修改几何图形（假尺寸高危隐患）！",
                measured_value=true_val,
                displayed_value=disp_val,
            )

    # Detect exploded dimensions: numeric TEXT near a LINE accompanied by small SOLID arrowheads or on DIM layer
    arrow_min_doc = _mm_to_doc_units(0.8, insunits)
    arrow_max_doc = _mm_to_doc_units(12.0, insunits)
    arrow_near_doc = _mm_to_doc_units(6.0, insunits)
    text_near_doc = _mm_to_doc_units(8.5, insunits)
    min_dim_line_doc = _mm_to_doc_units(3.0, insunits)

    arrow_tips: list[tuple[float, float, str]] = []
    for sol in solids_list:
        if _entity_box(sol, pad=0.0, bbox_cache=bbox_cache) is None:
            continue
        pts = [getattr(sol.dxf, k) for k in ("vtx0", "vtx1", "vtx2", "vtx3") if sol.dxf.hasattr(k)]
        if len(pts) >= 3:
            xs = [float(p.x) for p in pts]
            ys = [float(p.y) for p in pts]
            span = hypot(max(xs) - min(xs), max(ys) - min(ys))
            if arrow_min_doc <= span <= arrow_max_doc:
                arrow_tips.append((sum(xs) / len(xs), sum(ys) / len(ys), str(sol.dxf.handle)))

    cand_num_texts: list[tuple[Any, str, float, float, float, float, bool]] = []
    if all_lines and text_entities:
        dim_lyr_cache: dict[str, bool] = {}
        has_arrows = bool(arrow_tips)
        for txt_ent in text_entities:
            t_dict_n = txt_ent.dxf.__dict__
            t_lyr_n = str(t_dict_n.get("layer", "0"))
            t_is_dim_lyr = dim_lyr_cache.get(t_lyr_n)
            if t_is_dim_lyr is None:
                t_is_dim_lyr = _DIM_LAYER_RE.search(t_lyr_n) is not None
                dim_lyr_cache[t_lyr_n] = t_is_dim_lyr
            if not has_arrows and not t_is_dim_lyr:
                continue
            dt_n = txt_ent.DXFTYPE
            raw_t = str(t_dict_n.get("text", "")).strip() if dt_n == "TEXT" else txt_ent.plain_text().strip()
            if not raw_t or len(raw_t) > 18:
                continue
            disp_v, _ = _parse_displayed_nominal(raw_t)
            if disp_v is None:
                continue
            t_ins = _fast_text_anchor(txt_ent, dt_n)
            tx, ty, tz = t_ins
            cand_num_texts.append((txt_ent, raw_t, disp_v, tx, ty, tz, t_is_dim_lyr))

    if cand_num_texts and all_lines and (arrow_tips or any(it[6] for it in cand_num_texts)):
        t_cell = max(text_near_doc * (1.0 + 1e-7), 1e-6)
        line_mid_grid: dict[tuple[int, int], list[tuple[int, Any, float, float, float, float, float, float, float, float, bool]]] = {}
        for ln_idx, ln in enumerate(all_lines):
            s, e = ln.dxf.start, ln.dxf.end
            x1, y1, z1 = float(s.x), float(s.y), float(s.z)
            x2, y2, z2 = float(e.x), float(e.y), float(e.z)
            seg_len = hypot(x2 - x1, y2 - y1, z2 - z1)
            if seg_len <= min_dim_line_doc:
                continue
            mx, my = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
            mz = 0.5 * (z1 + z2)
            ln_is_dim = _DIM_LAYER_RE.search(str(ln.dxf.get("layer", "0"))) is not None
            if not arrow_tips and not ln_is_dim:
                continue
            gk = (floor(mx / t_cell), floor(my / t_cell))
            line_mid_grid.setdefault(gk, []).append((ln_idx, ln, x1, y1, x2, y2, mx, my, mz, seg_len, ln_is_dim))

        if line_mid_grid:
            for txt_ent, raw_t, disp_v, tx, ty, tz, t_is_dim_lyr in cand_num_texts:
                if not arrow_tips and not t_is_dim_lyr:
                    continue
                tcx, tcy = floor(tx / t_cell), floor(ty / t_cell)
                near_cands: list[tuple[int, Any, float, float, float, float, float, float, float, float, bool]] = []
                for dx_l in (-1, 0, 1):
                    for dy_l in (-1, 0, 1):
                        b_ln = line_mid_grid.get((tcx + dx_l, tcy + dy_l))
                        if b_ln:
                            near_cands.extend(b_ln)
                if not near_cands:
                    continue
                near_cands.sort(key=lambda item: item[0])
                for _, ln, x1, y1, x2, y2, mx, my, mz, seg_len, ln_is_dim in near_cands:
                    if abs(tz - mz) > text_near_doc:
                        continue
                    if hypot(tx - mx, ty - my) > text_near_doc:
                        continue
                    near_arrows = (
                        [
                            ah
                            for ax, ay, ah in arrow_tips
                            if min(hypot(ax - x1, ay - y1), hypot(ax - x2, ay - y2)) <= arrow_near_doc
                        ]
                        if arrow_tips
                        else []
                    )
                    is_dim_like = bool(near_arrows) or (ln_is_dim and t_is_dim_lyr)
                    if not is_dim_like:
                        continue
                    involved = [str(txt_ent.dxf.handle), str(ln.dxf.handle), *near_arrows[:2]]
                    comb_box = _pad_box(min(x1, x2, tx), min(y1, y2, ty), max(x1, x2, tx), max(y1, y2, ty), pad=pad_doc)
                    _emit(
                        "EXPLODED_DIMENSION_FRAGMENT",
                        "warning",
                        "hygiene",
                        f"检测到炸开的散落尺寸标注（文字「{raw_t}」与独立线段 #{ln.dxf.handle} 分离，失去关联性）",
                        involved,
                        location_box=comb_box,
                        suggestion_zh="建议替换为原生关联 DIMENSION 标注，避免改图时尺寸与图形脱节。",
                        measured_value=seg_len,
                        displayed_value=disp_v,
                    )
                    if abs(disp_v - seg_len) > max(_mm_to_doc_units(0.5, insunits), abs(disp_v) * 0.03):
                        _emit(
                            "TAMPERED_DIMENSION_TEXT",
                            "error",
                            "tampering",
                            f"炸开假尺寸告警：散落文字 #{txt_ent.dxf.handle} 标称「{raw_t}」（{disp_v:g}），但对应尺寸线 #{ln.dxf.handle} 实测长度为 {seg_len:.3f}",
                            involved,
                            location_box=comb_box,
                            suggestion_zh="散落标注数值与实测线段长度严重不符，请立即复核真实设计尺寸！",
                            measured_value=seg_len,
                            displayed_value=disp_v,
                        )
                    break

    # ------------------------------------------------------------------
    # 3. 3D-Aware Zero-Length Entities & Elevation-Preserving Duplicates
    # ------------------------------------------------------------------
    seen_lines: dict[Any, str] = {}
    seen_circles: dict[tuple[Any, ...], str] = {}
    seen_texts: dict[tuple[Any, ...], str] = {}
    contour_coords_buf = array("d")
    contour_handles: list[str] = []
    coll_seg_buf = array("d")
    coll_seg_handles: list[str] = []
    collect_coll_segs = len(text_entities) > 0
    lyr_meta_cache: dict[str, tuple[str, bool, int]] = {}
    inv_coord_q = 1.0 / max(coord_q, 1e-12)
    inv_text_q = 1.0 / max(text_q, 1e-12)
    inv_snap_q = 1.0 / max(snap_q, 1e-12)
    default_ext_k = (0.0, 0.0, 1.0)
    degen_tol_sq = degen_tol_doc * degen_tol_doc
    c_buf_ext = contour_coords_buf.extend
    c_h_app = contour_handles.append
    coll_buf_ext = coll_seg_buf.extend
    coll_h_app = coll_seg_handles.append

    was_gc_enabled = gc.isenabled()
    if was_gc_enabled and len(entities) >= 2000:
        gc.disable()
    try:
        for ent in entities:
            dt = ent.DXFTYPE
            dxf_ns = ent.dxf
            d_dict = dxf_ns.__dict__
            raw_eh = d_dict.get("handle", "")
            eh = raw_eh.upper() if type(raw_eh) is str else str(raw_eh).upper()
            raw_lyr = d_dict.get("layer", "0")
            lyr = raw_lyr if type(raw_lyr) is str else str(raw_lyr)
            meta_l = lyr_meta_cache.get(lyr)
            if meta_l is None:
                meta_l = (lyr.upper(), _NON_CONTOUR_LAYER_RE.search(lyr) is not None, len(lyr_meta_cache) + 1)
                lyr_meta_cache[lyr] = meta_l
            lyr_up, is_nc, lyr_id = meta_l
            thick = float(d_dict["thickness"]) if "thickness" in d_dict else 0.0
            if "extrusion" in d_dict:
                ex_v = d_dict["extrusion"]
                ext_k = (round(float(ex_v.x), 4), round(float(ex_v.y), 4), round(float(ex_v.z), 4))
            else:
                ext_k = default_ext_k

            if dt == "LINE":
                s, e = d_dict["start"], d_dict["end"]
                x1, y1, z1 = s
                x2, y2, z2 = e
                dx_ln = x2 - x1
                dy_ln = y2 - y1
                dz_ln = z2 - z1
                if collect_coll_segs and (not is_nc or lyr == "0") and (-gap_tol_doc <= dz_ln <= gap_tol_doc):
                    coll_buf_ext((x1, y1, x2, y2, 0.5 * (z1 + z2)))
                    coll_h_app(eh)
                seg_len_sq = dx_ln * dx_ln + dy_ln * dy_ln + dz_ln * dz_ln
                if seg_len_sq <= degen_tol_sq and abs(thick) <= degen_tol_doc:
                    seg_len_3d = hypot(dx_ln, dy_ln, dz_ln)
                    _emit(
                        "ZERO_LENGTH_DEGENERATE",
                        "warning",
                        "degeneracy",
                        f"零长退化直线 #{eh}（图层 {lyr}，坐标 ({x1:.3f}, {y1:.3f}, {z1:.3f})，三维长度 {seg_len_3d:.6f}）",
                        (eh,),
                        location_box=_pad_box(x1, y1, x2, y2, pad=pad_doc),
                        suggestion_zh="可使用自动清洗移除零长退化线段。",
                    )
                    continue
                if z1 == 0.0 and z2 == 0.0 and thick == 0.0 and ext_k is default_ext_k:
                    pa_2d = ((floor(x1 * inv_coord_q + 0.5) & 0xFFFFFFFF) << 32) | (floor(y1 * inv_coord_q + 0.5) & 0xFFFFFFFF)
                    pb_2d = ((floor(x2 * inv_coord_q + 0.5) & 0xFFFFFFFF) << 32) | (floor(y2 * inv_coord_q + 0.5) & 0xFFFFFFFF)
                    canon_key: Any = (
                        (lyr_id << 128) | (pa_2d << 64) | pb_2d
                        if pa_2d <= pb_2d
                        else (lyr_id << 128) | (pb_2d << 64) | pa_2d
                    )
                else:
                    p_a = (floor(x1 * inv_coord_q + 0.5), floor(y1 * inv_coord_q + 0.5), floor(z1 * inv_coord_q + 0.5))
                    p_b = (floor(x2 * inv_coord_q + 0.5), floor(y2 * inv_coord_q + 0.5), floor(z2 * inv_coord_q + 0.5))
                    canon_key = (
                        lyr_up,
                        p_a if p_a <= p_b else p_b,
                        p_b if p_a <= p_b else p_a,
                        0 if thick == 0.0 else floor(thick * inv_coord_q + 0.5),
                        ext_k,
                    )
                if canon_key in seen_lines:
                    first_h = seen_lines[canon_key]
                    seg_len_3d = hypot(dx_ln, dy_ln, dz_ln)
                    _emit(
                        "DUPLICATE_OVERLAPPING_ENTITY",
                        "warning",
                        "duplication",
                        f"重叠重线 #{eh} 与 #{first_h} 完全重合（图层 {lyr}，长度 {seg_len_3d:.3f}）",
                        (first_h, eh),
                        location_box=_pad_box(x1, y1, x2, y2, pad=pad_doc),
                        suggestion_zh="重线会导致激光切割二次烧蚀或审图计数异常，建议去重清洗。",
                    )
                else:
                    seen_lines[canon_key] = eh
                    if not is_nc and (dx_ln * dx_ln + dy_ln * dy_ln) > degen_tol_sq:
                        c_buf_ext((x1, y1, z1, x2, y2, z2))
                        c_h_app(eh)

            elif dt == "CIRCLE" or dt == "ARC":
                c = d_dict["center"]
                cx, cy, cz = c
                r = float(d_dict["radius"])
                if r <= degen_tol_doc:
                    _emit(
                        "ZERO_LENGTH_DEGENERATE",
                        "warning",
                        "degeneracy",
                        f"退化零半径{('圆' if dt == 'CIRCLE' else '圆弧')} #{eh}（圆心 ({cx:.3f}, {cy:.3f}, {cz:.3f})，半径 {r:.6f}）",
                        (eh,),
                        location_box=_pad_box(cx, cy, cx, cy, pad=pad_doc),
                        suggestion_zh="建议移除退化圆/圆弧。",
                    )
                    continue
                if dt == "CIRCLE":
                    ckey = (
                        lyr_up,
                        round(cx * inv_coord_q),
                        round(cy * inv_coord_q),
                        round(cz * inv_coord_q),
                        round(r * inv_coord_q),
                        0 if thick == 0.0 else round(thick * inv_coord_q),
                        ext_k,
                    )
                    if ckey in seen_circles:
                        first_h = seen_circles[ckey]
                        _emit(
                            "DUPLICATE_OVERLAPPING_ENTITY",
                            "warning",
                            "duplication",
                            f"重复同心同高程等径圆 #{eh} 与 #{first_h} 完全叠放（圆心 ({cx:.2f}, {cy:.2f}, {cz:.2f})，⌀{2 * r:.2f}）",
                            (first_h, eh),
                            location_box=_pad_box(cx - r, cy - r, cx + r, cy + r, pad=pad_doc),
                            suggestion_zh="建议去重保留单个圆图元。",
                        )
                    else:
                        seen_circles[ckey] = eh
                elif not is_nc:
                    sa = radians(float(dxf_ns.start_angle))
                    ea = radians(float(dxf_ns.end_angle))
                    ax1, ay1 = cx + r * cos(sa), cy + r * sin(sa)
                    ax2, ay2 = cx + r * cos(ea), cy + r * sin(ea)
                    if ext_k == default_ext_k:
                        contour_coords_buf.extend((ax1, ay1, cz, ax2, ay2, cz))
                        contour_handles.append(eh)
                    else:
                        ocs = ent.ocs()
                        w1 = ocs.to_wcs((ax1, ay1, cz))
                        w2 = ocs.to_wcs((ax2, ay2, cz))
                        contour_coords_buf.extend((float(w1.x), float(w1.y), float(w1.z), float(w2.x), float(w2.y), float(w2.z)))
                        contour_handles.append(eh)

            elif dt == "LWPOLYLINE":
                elev = float(d_dict.get("elevation", 0.0))
                pts = [(float(x), float(y)) for x, y in ent.get_points("xy")]
                if collect_coll_segs and (not is_nc or lyr == "0"):
                    cnt_c = len(pts) if ent.closed else max(0, len(pts) - 1)
                    for idx_p in range(cnt_c):
                        p0_c, p1_c = pts[idx_p], pts[(idx_p + 1) % len(pts)]
                        coll_buf_ext((p0_c[0], p0_c[1], p1_c[0], p1_c[1], elev))
                        coll_h_app(eh)
                ocs = ent.ocs()
                if len(pts) < 2 and abs(thick) <= degen_tol_doc:
                    px, py = pts[0] if pts else (0.0, 0.0)
                    wp = ocs.to_wcs((px, py, elev))
                    _emit(
                        "ZERO_LENGTH_DEGENERATE",
                        "warning",
                        "degeneracy",
                        f"退化单顶点多段线 #{eh}（顶点数 {len(pts)}）",
                        (eh,),
                        location_box=_pad_box(float(wp.x), float(wp.y), float(wp.x), float(wp.y), pad=pad_doc),
                        suggestion_zh="建议删除退化多段线。",
                    )
                    continue
                path_len = sum(hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) for i in range(max(0, len(pts) - 1)))
                if path_len <= degen_tol_doc and abs(thick) <= degen_tol_doc:
                    px, py = pts[0] if pts else (0.0, 0.0)
                    wp = ocs.to_wcs((px, py, elev))
                    _emit(
                        "ZERO_LENGTH_DEGENERATE",
                        "warning",
                        "degeneracy",
                        f"零长退化多段线 #{eh}（总长 {path_len:.6f}）",
                        (eh,),
                        location_box=_pad_box(float(wp.x), float(wp.y), float(wp.x), float(wp.y), pad=pad_doc),
                        suggestion_zh="建议删除退化多段线。",
                    )
                    continue
                if not is_nc and len(pts) >= 2:
                    if not ent.closed and len(pts) >= 3:
                        close_gap = hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1])
                        w0 = ocs.to_wcs((pts[0][0], pts[0][1], elev))
                        wl = ocs.to_wcs((pts[-1][0], pts[-1][1], elev))
                        if degen_tol_doc < close_gap <= gap_tol_doc:
                            gap_mm = _doc_units_to_mm(close_gap, insunits)
                            _emit(
                                "OPEN_CONTOUR_GAP",
                                "error",
                                "topology",
                                f"轮廓多段线 #{eh} 首尾未闭合，存在 {gap_mm:.3f} mm 微小断口",
                                (eh,),
                                location_box=_pad_box(float(wl.x), float(wl.y), float(w0.x), float(w0.y), pad=pad_doc),
                                suggestion_zh=gap_guidance(eh),
                                measured_value=close_gap,
                            )
                        elif close_gap > gap_tol_doc:
                            contour_coords_buf.extend((float(w0.x), float(w0.y), float(w0.z), float(wl.x), float(wl.y), float(wl.z)))
                            contour_handles.append(eh)
                    elif not ent.closed and len(pts) == 2:
                        w0 = ocs.to_wcs((pts[0][0], pts[0][1], elev))
                        w1 = ocs.to_wcs((pts[1][0], pts[1][1], elev))
                        contour_coords_buf.extend((float(w0.x), float(w0.y), float(w0.z), float(w1.x), float(w1.y), float(w1.z)))
                        contour_handles.append(eh)

            elif dt == "TEXT" or dt == "MTEXT":
                txt_s = str(d_dict.get("text", "")).strip() if dt == "TEXT" else ent.plain_text().strip()
                if dt == "TEXT":
                    ins = (
                        d_dict["align_point"]
                        if ((d_dict.get("halign", 0) or 0) != 0 or (d_dict.get("valign", 0) or 0) != 0) and "align_point" in d_dict
                        else d_dict["insert"]
                    )
                else:
                    ins = d_dict["insert"]
                tx, ty, tz = ins
                if not txt_s:
                    _emit(
                        "ZERO_LENGTH_DEGENERATE",
                        "info",
                        "degeneracy",
                        f"空白文字图元 #{eh}（坐标 ({tx:.2f}, {ty:.2f})）",
                        (eh,),
                        location_box=_pad_box(tx, ty, tx + pad_doc, ty + pad_doc, pad=pad_doc),
                        suggestion_zh="请先核对标题栏、图例或表格中的预留字段。确认不再需要后再清理空白文字。"
                    )
                    continue
                h_val = float(d_dict.get("height" if dt == "TEXT" else "char_height", 3.5))
                rot_val = round(float(d_dict["rotation"]), 2) if "rotation" in d_dict else 0.0
                tkey = (
                    lyr_up,
                    floor(tx * inv_text_q + 0.5),
                    floor(ty * inv_text_q + 0.5),
                    floor(tz * inv_text_q + 0.5),
                    floor(h_val * inv_coord_q + 0.5),
                    rot_val,
                    txt_s,
                )
                if tkey in seen_texts:
                    first_h = seen_texts[tkey]
                    _emit(
                        "DUPLICATE_OVERLAPPING_ENTITY",
                        "warning",
                        "duplication",
                        f"重复叠放文字 #{eh} 与 #{first_h}（「{txt_s}」在 ({tx:.2f}, {ty:.2f}, {tz:.2f}) 完全重叠）",
                        (first_h, eh),
                        location_box=_pad_box(tx, ty, tx + pad_doc * 2.0, ty + pad_doc, pad=pad_doc),
                        suggestion_zh="建议删除重复叠放文字。",
                    )
                else:
                    seen_texts[tkey] = eh

        # ------------------------------------------------------------------
        # 4. 3D- & Unit-Aware Open Contour Endpoint Graph Micro-Gap Analysis
        # ------------------------------------------------------------------
        pre_p4_len = len(issues)
        reported_gap_pairs: set[tuple[str, str]] = set()
        used_vec_gaps = gap_tol_doc <= degen_tol_doc
        n_c_segs = len(contour_handles)
        # DWG decimal round trips can perturb symmetric endpoint distances by a
        # few ulps. Rank in 1e-9 mm bins, then by endpoint order. Both paths use
        # the original distance for eligibility, reporting and geometry.
        gap_rank_scale = 1.0 / _mm_to_doc_units(1e-9, insunits)
        if n_c_segs >= 64 and not used_vec_gaps:
            pts_all = np.frombuffer(contour_coords_buf, dtype=np.float64).reshape(n_c_segs * 2, 3)
            seg_handles = contour_handles
            q_all = np.rint(pts_all * inv_snap_q).astype(np.int64)
            q_min = q_all.min(axis=0)
            q_rel = q_all - q_min
            sx_q = int(q_rel[:, 0].max()) + 2
            sy_q = int(q_rel[:, 1].max()) + 2
            sz_q = int(q_rel[:, 2].max()) + 2
            if sx_q * sy_q * sz_q < (1 << 61):
                keys_snap = q_rel[:, 0] + q_rel[:, 1] * sx_q + q_rel[:, 2] * (sx_q * sy_q)
                order_s = np.argsort(keys_snap, kind="mergesort")
                ks_sorted = keys_snap[order_s]
                n_ep = ks_sorted.shape[0]
                diff_prev = np.empty(n_ep, dtype=bool)
                diff_prev[0] = True
                diff_prev[1:] = ks_sorted[1:] != ks_sorted[:-1]
                diff_next = np.empty(n_ep, dtype=bool)
                diff_next[-1] = True
                diff_next[:-1] = ks_sorted[:-1] != ks_sorted[1:]
                singleton_ep_idx = np.sort(order_s[diff_prev & diff_next])
                n_dang = singleton_ep_idx.shape[0]
                if n_dang < 2:
                    used_vec_gaps = True
                else:
                    d_pts = pts_all[singleton_ep_idx]
                    d_seg_idx = singleton_ep_idx >> 1
                    inv_cell = 1.0 / (max(gap_tol_doc, 1e-6) * (1.0 + 1e-12))
                    c_xyz = np.floor(d_pts * inv_cell).astype(np.int64)
                    c_min = c_xyz.min(axis=0)
                    c_rel = c_xyz - c_min + 1
                    sc_x = int(c_rel[:, 0].max()) + 3
                    sc_y = int(c_rel[:, 1].max()) + 3
                    sc_z = int(c_rel[:, 2].max()) + 3
                    if sc_x * sc_y * sc_z < (1 << 61):
                        used_vec_gaps = True
                        stride_cy = sc_x
                        stride_cz = sc_x * sc_y
                        ck_arr = c_rel[:, 0] + c_rel[:, 1] * stride_cy + c_rel[:, 2] * stride_cz
                        order_c = np.argsort(ck_arr, kind="mergesort")
                        ck_sorted = ck_arr[order_c]
                        u_keys, u_starts, u_counts = np.unique(ck_sorted, return_index=True, return_counts=True)
                        n_uk = u_keys.shape[0]
                        z_offsets = (0,) if int(c_xyz[:, 2].min()) == int(c_xyz[:, 2].max()) else (-stride_cz, 0, stride_cz)
                        pos_offsets = [
                            dk_v
                            for dz_o in z_offsets
                            for dy_o in (-1, 0, 1)
                            for dx_o in (-1, 0, 1)
                            if (dk_v := dx_o + dy_o * stride_cy + dz_o) > 0
                        ]
                        pair_i_chunks: list[np.ndarray] = []
                        pair_j_chunks: list[np.ndarray] = []
                        ar_uk = np.arange(n_uk, dtype=np.int64)

                        # Intra-cell (`dk == 0`) pairs with `gi < gj`
                        multi_u = ar_uk[u_counts >= 2]
                        if multi_u.size > 0:
                            c_mu = u_counts[multi_u]
                            tot_mu = c_mu * c_mu
                            n_tot_mu = int(tot_mu.sum())
                            rep_mu = np.repeat(np.arange(multi_u.shape[0], dtype=np.int64), tot_mu)
                            loc_mu = np.arange(n_tot_mu, dtype=np.int64) - np.repeat(np.cumsum(tot_mu) - tot_mu, tot_mu)
                            cd_mu = c_mu[rep_mu]
                            gi_0 = order_c[u_starts[multi_u[rep_mu]] + (loc_mu // cd_mu)]
                            gj_0 = order_c[u_starts[multi_u[rep_mu]] + (loc_mu % cd_mu)]
                            m_0 = (gi_0 < gj_0) & (d_seg_idx[gi_0] != d_seg_idx[gj_0])
                            if np.any(m_0):
                                pair_i_chunks.append(gi_0[m_0])
                                pair_j_chunks.append(gj_0[m_0])

                        # Symmetric half-space inter-cell (`dk > 0`) pairs normalized to `(min(gi, gj), max(gi, gj))`
                        for dk in pos_offsets:
                            target_k = u_keys + dk
                            pos = np.searchsorted(u_keys, target_k)
                            valid_u = (pos < n_uk) & (u_keys[np.minimum(pos, n_uk - 1)] == target_k)
                            if not np.any(valid_u):
                                continue
                            src_u = ar_uk[valid_u]
                            dst_u = pos[valid_u]
                            c_src = u_counts[src_u]
                            c_dst = u_counts[dst_u]
                            tot_p = c_src * c_dst
                            n_tot_p = int(tot_p.sum())
                            if n_tot_p == 0:
                                continue
                            rep_cell = np.repeat(np.arange(src_u.shape[0], dtype=np.int64), tot_p)
                            cum_p = np.cumsum(tot_p)
                            loc_idx = np.arange(n_tot_p, dtype=np.int64) - np.repeat(cum_p - tot_p, tot_p)
                            cd_rep = c_dst[rep_cell]
                            li = loc_idx // cd_rep
                            lj = loc_idx % cd_rep
                            gi = order_c[u_starts[src_u[rep_cell]] + li]
                            gj = order_c[u_starts[dst_u[rep_cell]] + lj]
                            m_neq = d_seg_idx[gi] != d_seg_idx[gj]
                            if np.any(m_neq):
                                gi_n = gi[m_neq]
                                gj_n = gj[m_neq]
                                pair_i_chunks.append(np.minimum(gi_n, gj_n))
                                pair_j_chunks.append(np.maximum(gi_n, gj_n))

                        if pair_i_chunks:
                            pi_v = pair_i_chunks[0] if len(pair_i_chunks) == 1 else np.concatenate(pair_i_chunks)
                            pj_v = pair_j_chunks[0] if len(pair_j_chunks) == 1 else np.concatenate(pair_j_chunks)
                            diff_v = d_pts[pj_v] - d_pts[pi_v]
                            distances = np.sqrt(np.einsum("ij,ij->i", diff_v, diff_v))
                            eligible = (distances > degen_tol_doc) & (distances <= gap_tol_doc)
                            if np.any(eligible):
                                pi_v = pi_v[eligible]
                                pj_v = pj_v[eligible]
                                distances = distances[eligible]
                                ranks = np.rint(distances * gap_rank_scale)
                                lex_o = np.lexsort((pj_v, ranks, pi_v))
                                pi_s = pi_v[lex_o]
                                pj_s = pj_v[lex_o]
                                first_i = np.empty(pi_s.shape[0], dtype=bool)
                                first_i[0] = True
                                first_i[1:] = pi_s[1:] != pi_s[:-1]
                                win_i = pi_s[first_i]
                                win_j = pj_s[first_i]
                                win_d = distances[lex_o[first_i]]
                                if win_i.size > 0:
                                    si_arr = d_seg_idx[win_i]
                                    sj_arr = d_seg_idx[win_j]
                                    if structural_err_cnt == 0 and n_c_segs < (1 << 30):
                                        # Fast order-preserving segment-pair deduplication in NumPy
                                        pk64 = (np.minimum(si_arr, sj_arr) << 32) | np.maximum(si_arr, sj_arr)
                                        ord_pk = np.argsort(pk64, kind="mergesort")
                                        pk_s = pk64[ord_pk]
                                        f_pk = np.empty(pk_s.shape[0], dtype=bool)
                                        f_pk[0] = True
                                        f_pk[1:] = pk_s[1:] != pk_s[:-1]
                                        if not np.all(f_pk):
                                            keep_w = np.sort(ord_pk[f_pk])
                                            win_i = win_i[keep_w]
                                            win_j = win_j[keep_w]
                                            win_d = win_d[keep_w]
                                            si_arr = si_arr[keep_w]
                                            sj_arr = sj_arr[keep_w]
                                        unit_scale_mm = _DOC_UNIT_TO_MM.get(int(insunits), 1.0)
                                        p_wi = d_pts[win_i]
                                        p_wj = d_pts[win_j]
                                        bx0_l = np.round(np.minimum(p_wi[:, 0], p_wj[:, 0]) - pad_doc, 5).tolist()
                                        by0_l = np.round(np.minimum(p_wi[:, 1], p_wj[:, 1]) - pad_doc, 5).tolist()
                                        bx1_l = np.round(np.maximum(p_wi[:, 0], p_wj[:, 0]) + pad_doc, 5).tolist()
                                        by1_l = np.round(np.maximum(p_wi[:, 1], p_wj[:, 1]) + pad_doc, 5).tolist()
                                        win_d_r = np.round(win_d, 5).tolist()
                                        win_mm_l = (win_d * unit_scale_mm).tolist()
                                        seg_i_l = si_arr.tolist()
                                        seg_j_l = sj_arr.tolist()
                                        base_iss = len(issues)
                                        issues.extend(
                                            LegacyAuditIssue(
                                                issue_id=f"LEG-{base_iss + k_w + 1:03d}",
                                                code="OPEN_CONTOUR_GAP",
                                                severity="error",
                                                category="topology",
                                                message_zh=f"轮廓断线微缝：图元 #{seg_handles[si_w]} 与 #{seg_handles[seg_j_l[k_w]]} 端点未闭合，间距 {win_mm_l[k_w]:.3f} mm",
                                                handles=(seg_handles[si_w], seg_handles[seg_j_l[k_w]]),
                                                location_box=(bx0_l[k_w], by0_l[k_w], bx1_l[k_w], by1_l[k_w]),
                                                suggestion_zh=gap_guidance(seg_handles[si_w], seg_handles[seg_j_l[k_w]]),
                                                measured_value=win_d_r[k_w],
                                            )
                                            for k_w, si_w in enumerate(seg_i_l)
                                        )
                                    else:
                                        unit_scale_mm = _DOC_UNIT_TO_MM.get(int(insunits), 1.0)
                                        p_wi = d_pts[win_i]
                                        p_wj = d_pts[win_j]
                                        bx0_l = np.round(np.minimum(p_wi[:, 0], p_wj[:, 0]) - pad_doc, 5).tolist()
                                        by0_l = np.round(np.minimum(p_wi[:, 1], p_wj[:, 1]) - pad_doc, 5).tolist()
                                        bx1_l = np.round(np.maximum(p_wi[:, 0], p_wj[:, 0]) + pad_doc, 5).tolist()
                                        by1_l = np.round(np.maximum(p_wi[:, 1], p_wj[:, 1]) + pad_doc, 5).tolist()
                                        win_d_r = np.round(win_d, 5).tolist()
                                        win_mm_l = (win_d * unit_scale_mm).tolist()
                                        seg_i_l = si_arr.tolist()
                                        seg_j_l = sj_arr.tolist()
                                        base_iss = len(issues)
                                        iss_app = issues.append
                                        rep_add = reported_gap_pairs.add
                                        for k_w, si_w in enumerate(seg_i_l):
                                            ha = seg_handles[si_w]
                                            hb = seg_handles[seg_j_l[k_w]]
                                            if ha == hb:
                                                continue
                                            pk_w = (ha, hb) if ha <= hb else (hb, ha)
                                            if pk_w in reported_gap_pairs:
                                                continue
                                            rep_add(pk_w)
                                            base_iss += 1
                                            iss_app(
                                                LegacyAuditIssue(
                                                    issue_id=f"LEG-{base_iss:03d}",
                                                    code="OPEN_CONTOUR_GAP",
                                                    severity="error",
                                                    category="topology",
                                                    message_zh=f"轮廓断线微缝：图元 #{ha} 与 #{hb} 端点未闭合，间距 {win_mm_l[k_w]:.3f} mm",
                                                    handles=(ha, hb),
                                                    location_box=(bx0_l[k_w], by0_l[k_w], bx1_l[k_w], by1_l[k_w]),
                                                    suggestion_zh=gap_guidance(ha, hb),
                                                    measured_value=win_d_r[k_w],
                                                )
                                            )

        if not used_vec_gaps:
            node_buckets: dict[tuple[int, int, int], list[tuple[float, float, float, str]]] = {}
            for c_idx in range(n_c_segs):
                off_c = c_idx * 6
                x1 = contour_coords_buf[off_c]
                y1 = contour_coords_buf[off_c + 1]
                z1 = contour_coords_buf[off_c + 2]
                x2 = contour_coords_buf[off_c + 3]
                y2 = contour_coords_buf[off_c + 4]
                z2 = contour_coords_buf[off_c + 5]
                eh = contour_handles[c_idx]
                k1 = (round(x1 * inv_snap_q), round(y1 * inv_snap_q), 0 if z1 == 0.0 else round(z1 * inv_snap_q))
                b1 = node_buckets.get(k1)
                if b1 is None:
                    node_buckets[k1] = [(x1, y1, z1, eh)]
                else:
                    b1.append((x1, y1, z1, eh))
                k2 = (round(x2 * inv_snap_q), round(y2 * inv_snap_q), 0 if z2 == 0.0 else round(z2 * inv_snap_q))
                b2 = node_buckets.get(k2)
                if b2 is None:
                    node_buckets[k2] = [(x2, y2, z2, eh)]
                else:
                    b2.append((x2, y2, z2, eh))

            dangling_nodes: list[tuple[float, float, float, str]] = [
                items[0] for items in node_buckets.values() if len(items) == 1
            ]
            if len(dangling_nodes) >= 2 and gap_tol_doc > degen_tol_doc:
                inv_cell = 1.0 / (max(gap_tol_doc, 1e-6) * (1.0 + 1e-12))
                gap_tol_sq = gap_tol_doc * gap_tol_doc * (1.0 + 1e-11)
                unit_scale_mm = _DOC_UNIT_TO_MM.get(int(insunits), 1.0)
                distinct_cz: set[int] = set()
                node_cells: list[tuple[int, int, int]] = []
                for px, py, pz, _ in dangling_nodes:
                    cz_n = 0 if pz == 0.0 else floor(pz * inv_cell)
                    ck_n = (floor(px * inv_cell), floor(py * inv_cell), cz_n)
                    node_cells.append(ck_n)
                    distinct_cz.add(cz_n)

                grid_3d: dict[tuple[int, int, int], list[tuple[int, float, float, float, str]]] = {}
                for idx_n, (px, py, pz, ha) in enumerate(dangling_nodes):
                    ck_n = node_cells[idx_n]
                    bk3 = grid_3d.get(ck_n)
                    if bk3 is None:
                        grid_3d[ck_n] = [(idx_n, px, py, pz, ha)]
                    else:
                        bk3.append((idx_n, px, py, pz, ha))

                single_z_p = len(distinct_cz) == 1
                for i, (px, py, pz, ha) in enumerate(dangling_nodes):
                    cx_i, cy_i, cz_i = node_cells[i]
                    z_neighbors = (cz_i,) if single_z_p else tuple(zn for zn in (cz_i - 1, cz_i, cz_i + 1) if zn in distinct_cz)
                    best_j = -1
                    best_d = gap_tol_doc + 1.0
                    best_key = None
                    for dx_c in (-1, 0, 1):
                        nx_c = cx_i + dx_c
                        for dy_c in (-1, 0, 1):
                            ny_c = cy_i + dy_c
                            for nz_c in z_neighbors:
                                bucket_c = grid_3d.get((nx_c, ny_c, nz_c))
                                if not bucket_c:
                                    continue
                                for j, qx, qy, qz, hb in bucket_c:
                                    if j <= i or ha == hb:
                                        continue
                                    ddx = qx - px
                                    ddy = qy - py
                                    ddz = qz - pz
                                    d2 = ddx * ddx + ddy * ddy + ddz * ddz
                                    if d2 > gap_tol_sq:
                                        continue
                                    d = hypot(ddx, ddy, ddz)
                                    if not degen_tol_doc < d <= gap_tol_doc:
                                        continue
                                    rank_key = (round(d * gap_rank_scale), j)
                                    if best_key is None or rank_key < best_key:
                                        best_key = rank_key
                                        best_d = d
                                        best_j = j
                    if best_j >= 0:
                        qx, qy, qz, hb = dangling_nodes[best_j]
                        pair_key = (ha, hb) if ha <= hb else (hb, ha)
                        if pair_key not in reported_gap_pairs:
                            reported_gap_pairs.add(pair_key)
                            gap_mm = best_d * unit_scale_mm
                            _emit(
                                "OPEN_CONTOUR_GAP",
                                "error",
                                "topology",
                                f"轮廓断线微缝：图元 #{ha} 与 #{hb} 端点未闭合，间距 {gap_mm:.3f} mm",
                                (ha, hb),
                                location_box=_pad_box(px, py, qx, qy, pad=pad_doc),
                                suggestion_zh=gap_guidance(ha, hb),
                                measured_value=best_d,
                            )

        # ------------------------------------------------------------------
        # 5. Text-Geometry Collision (Same Elevation Plane)
        # ------------------------------------------------------------------
        pre_p5_len = len(issues)
        min_box_doc = _mm_to_doc_units(1.2, insunits)
        cand_coll_texts: list[tuple[Any, str, str, float, float, float]] = []
        for txt_ent in text_entities:
            dt = txt_ent.DXFTYPE
            t_dict = txt_ent.dxf.__dict__
            if "rotation" in t_dict:
                rot = abs(float(t_dict["rotation"])) % 180.0
                if rot > 8.0 and abs(rot - 180.0) > 8.0:
                    continue
            txt_s = str(t_dict.get("text", "")).strip() if dt == "TEXT" else txt_ent.plain_text().strip()
            if len(txt_s) < 2:
                continue
            if dt == "TEXT":
                ins_pt = (
                    t_dict["align_point"]
                    if ((t_dict.get("halign", 0) or 0) != 0 or (t_dict.get("valign", 0) or 0) != 0) and "align_point" in t_dict
                    else t_dict["insert"]
                )
            else:
                ins_pt = t_dict["insert"]
            ix_t, iy_t, iz_t = ins_pt
            cand_coll_texts.append((txt_ent, dt, txt_s, ix_t, iy_t, iz_t))

        n_coll_segs = len(coll_seg_handles)
        if cand_coll_texts and n_coll_segs > 0:
            seg_cell = max(_mm_to_doc_units(10.0, insunits), 1e-3)
            inv_seg_cell = 1.0 / seg_cell
            used_vec_coll = False
            if n_coll_segs >= 64 and len(cand_coll_texts) >= 16:
                txt_rect_buf = array("d")
                txt_outer_buf = array("d")
                txt_meta_v: list[tuple[str, str]] = []
                tr_ext = txt_rect_buf.extend
                to_ext = txt_outer_buf.extend
                tm_app = txt_meta_v.append
                has_non_planar_txt = False
                for txt_ent, dt, txt_s, tx_p, ty_p, tz in cand_coll_texts:
                    fast_box = _analytic_entity_extents_2d(txt_ent)
                    if fast_box is None:
                        has_non_planar_txt = True
                        break
                    bx0, by0, bx1, by1 = fast_box
                    bw, bh = bx1 - bx0, by1 - by0
                    if bw <= min_box_doc or bh <= min_box_doc:
                        continue
                    raw_th = txt_ent.dxf.__dict__.get("handle", "")
                    th = raw_th.upper() if type(raw_th) is str else str(raw_th).upper()
                    tr_ext((bx0 + bw * 0.18, by0 + bh * 0.20, bx1 - bw * 0.18, by1 - bh * 0.20, tz))
                    to_ext((bx0, by0, bx1, by1))
                    tm_app((th, txt_s))

                if not has_non_planar_txt:
                    used_vec_coll = True
                    n_tm = len(txt_meta_v)
                    if n_tm > 0:
                        segs_arr = np.frombuffer(coll_seg_buf, dtype=np.float64).reshape(n_coll_segs, 5)
                        rects_arr = np.frombuffer(txt_rect_buf, dtype=np.float64).reshape(n_tm, 5)
                        outers_arr = np.frombuffer(txt_outer_buf, dtype=np.float64).reshape(n_tm, 4)

                        sx0_a = np.minimum(segs_arr[:, 0], segs_arr[:, 2])
                        sx1_a = np.maximum(segs_arr[:, 0], segs_arr[:, 2])
                        sy0_a = np.minimum(segs_arr[:, 1], segs_arr[:, 3])
                        sy1_a = np.maximum(segs_arr[:, 1], segs_arr[:, 3])
                        sc0x = np.floor(sx0_a * inv_seg_cell).astype(np.int64)
                        sc1x = np.floor(sx1_a * inv_seg_cell).astype(np.int64)
                        sc0y = np.floor(sy0_a * inv_seg_cell).astype(np.int64)
                        sc1y = np.floor(sy1_a * inv_seg_cell).astype(np.int64)
                        s_ny = sc1y - sc0y + 1
                        s_ncells = (sc1x - sc0x + 1) * s_ny

                        s_single = s_ncells == 1
                        s_multi = (s_ncells > 1) & (s_ncells <= 64)
                        over_si = np.flatnonzero(s_ncells > 64)

                        sk_parts: list[np.ndarray] = []
                        si_parts: list[np.ndarray] = []
                        if np.any(s_single):
                            si_1 = np.flatnonzero(s_single)
                            sk_1 = (sc0x[si_1] << 32) | (sc0y[si_1] & np.int64(0xFFFFFFFF))
                            sk_parts.append(sk_1)
                            si_parts.append(si_1)
                        if np.any(s_multi):
                            si_m = np.flatnonzero(s_multi)
                            cnt_m = s_ncells[si_m]
                            tot_m = int(cnt_m.sum())
                            rep_m = np.repeat(np.arange(si_m.shape[0], dtype=np.int64), cnt_m)
                            loc_m = np.arange(tot_m, dtype=np.int64) - np.repeat(np.cumsum(cnt_m) - cnt_m, cnt_m)
                            ny_m = s_ny[si_m][rep_m]
                            gx_m = sc0x[si_m][rep_m] + (loc_m // ny_m)
                            gy_m = sc0y[si_m][rep_m] + (loc_m % ny_m)
                            sk_parts.append((gx_m << 32) | (gy_m & np.int64(0xFFFFFFFF)))
                            si_parts.append(si_m[rep_m])

                        cand_ti_parts: list[np.ndarray] = []
                        cand_si_parts: list[np.ndarray] = []

                        qc0x = np.floor(rects_arr[:, 0] * inv_seg_cell).astype(np.int64)
                        qc1x = np.floor(rects_arr[:, 2] * inv_seg_cell).astype(np.int64)
                        qc0y = np.floor(rects_arr[:, 1] * inv_seg_cell).astype(np.int64)
                        qc1y = np.floor(rects_arr[:, 3] * inv_seg_cell).astype(np.int64)
                        q_ny = qc1y - qc0y + 1
                        q_ncells = (qc1x - qc0x + 1) * q_ny
                        q_over = np.flatnonzero(q_ncells > 256)
                        q_grid = q_ncells <= 256

                        if q_over.size > 0:
                            cand_ti_parts.append(np.repeat(q_over, n_coll_segs))
                            cand_si_parts.append(np.tile(np.arange(n_coll_segs, dtype=np.int64), q_over.shape[0]))
                        if over_si.size > 0 and np.any(q_grid):
                            qg_idx = np.flatnonzero(q_grid)
                            cand_ti_parts.append(np.repeat(qg_idx, over_si.shape[0]))
                            cand_si_parts.append(np.tile(over_si, qg_idx.shape[0]))

                        if sk_parts and np.any(q_grid):
                            all_sk = sk_parts[0] if len(sk_parts) == 1 else np.concatenate(sk_parts)
                            all_si = si_parts[0] if len(si_parts) == 1 else np.concatenate(si_parts)
                            ord_sk = np.argsort(all_sk, kind="mergesort")
                            sk_sorted = all_sk[ord_sk]
                            si_sorted = all_si[ord_sk]
                            u_sk, u_sstart, u_scnt = np.unique(sk_sorted, return_index=True, return_counts=True)
                            n_usk = u_sk.shape[0]

                            q_single = q_ncells == 1
                            q_multi = (q_ncells > 1) & q_grid
                            qk_parts: list[np.ndarray] = []
                            qi_parts: list[np.ndarray] = []
                            if np.any(q_single):
                                qi_1 = np.flatnonzero(q_single)
                                qk_parts.append((qc0x[qi_1] << 32) | (qc0y[qi_1] & np.int64(0xFFFFFFFF)))
                                qi_parts.append(qi_1)
                            if np.any(q_multi):
                                qi_m = np.flatnonzero(q_multi)
                                qcnt_m = q_ncells[qi_m]
                                qtot_m = int(qcnt_m.sum())
                                qrep_m = np.repeat(np.arange(qi_m.shape[0], dtype=np.int64), qcnt_m)
                                qloc_m = np.arange(qtot_m, dtype=np.int64) - np.repeat(np.cumsum(qcnt_m) - qcnt_m, qcnt_m)
                                qny_m = q_ny[qi_m][qrep_m]
                                qx_m = qc0x[qi_m][qrep_m] + (qloc_m // qny_m)
                                qy_m = qc0y[qi_m][qrep_m] + (qloc_m % qny_m)
                                qk_parts.append((qx_m << 32) | (qy_m & np.int64(0xFFFFFFFF)))
                                qi_parts.append(qi_m[qrep_m])

                            if qk_parts:
                                all_qk = qk_parts[0] if len(qk_parts) == 1 else np.concatenate(qk_parts)
                                all_qi = qi_parts[0] if len(qi_parts) == 1 else np.concatenate(qi_parts)
                                pos_q = np.searchsorted(u_sk, all_qk)
                                hit_q = (pos_q < n_usk) & (u_sk[np.minimum(pos_q, n_usk - 1)] == all_qk)
                                if np.any(hit_q):
                                    qi_v = all_qi[hit_q]
                                    pu_v = pos_q[hit_q]
                                    sc_v = u_scnt[pu_v]
                                    tot_cs = int(sc_v.sum())
                                    if tot_cs > 0:
                                        rep_cs = np.repeat(np.arange(qi_v.shape[0], dtype=np.int64), sc_v)
                                        loc_cs = np.arange(tot_cs, dtype=np.int64) - np.repeat(np.cumsum(sc_v) - sc_v, sc_v)
                                        cand_ti_parts.append(qi_v[rep_cs])
                                        cand_si_parts.append(si_sorted[u_sstart[pu_v[rep_cs]] + loc_cs])

                        if cand_ti_parts:
                            c_ti = cand_ti_parts[0] if len(cand_ti_parts) == 1 else np.concatenate(cand_ti_parts)
                            c_si = cand_si_parts[0] if len(cand_si_parts) == 1 else np.concatenate(cand_si_parts)
                            ok_b = (
                                (np.abs(segs_arr[c_si, 4] - rects_arr[c_ti, 4]) <= gap_tol_doc)
                                & (sx1_a[c_si] >= rects_arr[c_ti, 0])
                                & (sx0_a[c_si] <= rects_arr[c_ti, 2])
                                & (sy1_a[c_si] >= rects_arr[c_ti, 1])
                                & (sy0_a[c_si] <= rects_arr[c_ti, 3])
                            )
                            if np.any(ok_b):
                                ti_b = c_ti[ok_b]
                                si_b = c_si[ok_b]
                                x1_b = segs_arr[si_b, 0]
                                y1_b = segs_arr[si_b, 1]
                                dx_b = segs_arr[si_b, 2] - x1_b
                                dy_b = segs_arr[si_b, 3] - y1_b
                                rx0_b = rects_arr[ti_b, 0]
                                ry0_b = rects_arr[ti_b, 1]
                                rx1_b = rects_arr[ti_b, 2]
                                ry1_b = rects_arr[ti_b, 3]
                                t0_b = np.zeros(ti_b.shape[0], dtype=np.float64)
                                t1_b = np.ones(ti_b.shape[0], dtype=np.float64)
                                lb_ok = np.ones(ti_b.shape[0], dtype=bool)
                                for p_v, q_v in ((-dx_b, x1_b - rx0_b), (dx_b, rx1_b - x1_b), (-dy_b, y1_b - ry0_b), (dy_b, ry1_b - y1_b)):
                                    par_m = np.abs(p_v) <= 1e-15
                                    lb_ok &= (~par_m) | (q_v >= -1e-12)
                                    neg_m = p_v < -1e-15
                                    if np.any(neg_m):
                                        t0_b[neg_m] = np.maximum(t0_b[neg_m], q_v[neg_m] / p_v[neg_m])
                                    pos_m = p_v > 1e-15
                                    if np.any(pos_m):
                                        t1_b[pos_m] = np.minimum(t1_b[pos_m], q_v[pos_m] / p_v[pos_m])
                                lb_ok &= t0_b <= (t1_b + 1e-12)
                                if np.any(lb_ok):
                                    ti_h = ti_b[lb_ok]
                                    si_h = si_b[lb_ok]
                                    min_si = np.full(n_tm, n_coll_segs, dtype=np.int64)
                                    np.minimum.at(min_si, ti_h, si_h)
                                    hit_t_idx = np.flatnonzero(min_si < n_coll_segs)
                                    if hit_t_idx.size > 0:
                                        ob_hit = np.round(
                                            np.column_stack(
                                                [
                                                    outers_arr[hit_t_idx, 0] - pad_doc,
                                                    outers_arr[hit_t_idx, 1] - pad_doc,
                                                    outers_arr[hit_t_idx, 2] + pad_doc,
                                                    outers_arr[hit_t_idx, 3] + pad_doc,
                                                ]
                                            ),
                                            5,
                                        )
                                        ob0_l = ob_hit[:, 0].tolist()
                                        ob1_l = ob_hit[:, 1].tolist()
                                        ob2_l = ob_hit[:, 2].tolist()
                                        ob3_l = ob_hit[:, 3].tolist()
                                        hit_t_l = hit_t_idx.tolist()
                                        hit_s_l = min_si[hit_t_idx].tolist()
                                        base_col = len(issues)
                                        iss_app_c = issues.append
                                        for k_c, t_idx_c in enumerate(hit_t_l):
                                            th_c, txt_s_c = txt_meta_v[t_idx_c]
                                            s_idx_c = hit_s_l[k_c]
                                            gh_c = coll_seg_handles[s_idx_c]
                                            if gh_c == th_c:
                                                # Rare self-handle fallback: pick lowest non-self colliding seg
                                                sub_m = (ti_h == t_idx_c) & np.array(
                                                    [coll_seg_handles[s_x] != th_c for s_x in si_h.tolist()],
                                                    dtype=bool,
                                                )
                                                if not np.any(sub_m):
                                                    continue
                                                gh_c = coll_seg_handles[int(si_h[sub_m].min())]
                                            base_col += 1
                                            iss_app_c(
                                                LegacyAuditIssue(
                                                    issue_id=f"LEG-{base_col:03d}",
                                                    code="TEXT_GEOMETRY_COLLISION",
                                                    severity="warning",
                                                    category="collision",
                                                    message_zh=f"文字压线：文字 #{th_c}（「{txt_s_c[:18]}」）与轮廓线 #{gh_c} 发生穿过干涉",
                                                    handles=(th_c, gh_c),
                                                    location_box=(ob0_l[k_c], ob1_l[k_c], ob2_l[k_c], ob3_l[k_c]),
                                                    suggestion_zh="建议平移文字避让轮廓线或开启背景遮罩。",
                                                )
                                            )

            if not used_vec_coll:
                seg_grid_i: dict[int, list[int]] = {}
                seg_grid_get = seg_grid_i.get
                oversized_seg_idxs: list[int] = []
                for s_idx in range(n_coll_segs):
                    off_s = s_idx * 5
                    gx1 = coll_seg_buf[off_s]
                    gy1 = coll_seg_buf[off_s + 1]
                    gx2 = coll_seg_buf[off_s + 2]
                    gy2 = coll_seg_buf[off_s + 3]
                    sx0, sx1 = (gx1, gx2) if gx1 <= gx2 else (gx2, gx1)
                    sy0, sy1 = (gy1, gy2) if gy1 <= gy2 else (gy2, gy1)
                    c0x, c1x = floor(sx0 * inv_seg_cell), floor(sx1 * inv_seg_cell)
                    c0y, c1y = floor(sy0 * inv_seg_cell), floor(sy1 * inv_seg_cell)
                    if c0x == c1x and c0y == c1y:
                        k_sg = (c0x << 32) | (c0y & 0xFFFFFFFF)
                        b_sg = seg_grid_get(k_sg)
                        if b_sg is None:
                            seg_grid_i[k_sg] = [s_idx]
                        else:
                            b_sg.append(s_idx)
                    elif (c1x - c0x + 1) * (c1y - c0y + 1) > 64:
                        oversized_seg_idxs.append(s_idx)
                    else:
                        for gx_c in range(c0x, c1x + 1):
                            gx_sh = gx_c << 32
                            for gy_c in range(c0y, c1y + 1):
                                k_sg = gx_sh | (gy_c & 0xFFFFFFFF)
                                b_sg = seg_grid_get(k_sg)
                                if b_sg is None:
                                    seg_grid_i[k_sg] = [s_idx]
                                else:
                                    b_sg.append(s_idx)

                seen_stamp = [0] * n_coll_segs
                stamp_counter = 0

                def _find_first_colliding_seg(rx0: float, ry0: float, rx1: float, ry1: float, th_skip: str, tz_ref: float) -> int:
                    nonlocal stamp_counter
                    q0x, q1x = floor(rx0 * inv_seg_cell), floor(rx1 * inv_seg_cell)
                    q0y, q1y = floor(ry0 * inv_seg_cell), floor(ry1 * inv_seg_cell)
                    best_idx = -1
                    if (q1x - q0x + 1) * (q1y - q0y + 1) > 256:
                        for s_i in range(n_coll_segs):
                            off_i = s_i * 5
                            if coll_seg_handles[s_i] == th_skip or abs(coll_seg_buf[off_i + 4] - tz_ref) > gap_tol_doc:
                                continue
                            if _segment_intersects_rect(
                                coll_seg_buf[off_i],
                                coll_seg_buf[off_i + 1],
                                coll_seg_buf[off_i + 2],
                                coll_seg_buf[off_i + 3],
                                rx0,
                                ry0,
                                rx1,
                                ry1,
                            ):
                                return s_i
                        return -1

                    for s_i in oversized_seg_idxs:
                        off_i = s_i * 5
                        if (
                            coll_seg_handles[s_i] != th_skip
                            and abs(coll_seg_buf[off_i + 4] - tz_ref) <= gap_tol_doc
                            and _segment_intersects_rect(
                                coll_seg_buf[off_i],
                                coll_seg_buf[off_i + 1],
                                coll_seg_buf[off_i + 2],
                                coll_seg_buf[off_i + 3],
                                rx0,
                                ry0,
                                rx1,
                                ry1,
                            )
                        ):
                            best_idx = s_i
                            break

                    if q0x == q1x and q0y == q1y:
                        b_s = seg_grid_get((q0x << 32) | (q0y & 0xFFFFFFFF))
                        if b_s:
                            for s_i in b_s:
                                if best_idx >= 0 and s_i >= best_idx:
                                    break
                                off_i = s_i * 5
                                if (
                                    coll_seg_handles[s_i] != th_skip
                                    and abs(coll_seg_buf[off_i + 4] - tz_ref) <= gap_tol_doc
                                    and _segment_intersects_rect(
                                        coll_seg_buf[off_i],
                                        coll_seg_buf[off_i + 1],
                                        coll_seg_buf[off_i + 2],
                                        coll_seg_buf[off_i + 3],
                                        rx0,
                                        ry0,
                                        rx1,
                                        ry1,
                                    )
                                ):
                                    best_idx = s_i
                                    break
                        return best_idx

                    stamp_counter += 1
                    cur_st = stamp_counter
                    for qx_c in range(q0x, q1x + 1):
                        qx_sh = qx_c << 32
                        for qy_c in range(q0y, q1y + 1):
                            b_s = seg_grid_get(qx_sh | (qy_c & 0xFFFFFFFF))
                            if not b_s:
                                continue
                            for s_i in b_s:
                                if best_idx >= 0 and s_i >= best_idx:
                                    break
                                if seen_stamp[s_i] == cur_st:
                                    continue
                                seen_stamp[s_i] = cur_st
                                off_i = s_i * 5
                                if coll_seg_handles[s_i] == th_skip or abs(coll_seg_buf[off_i + 4] - tz_ref) > gap_tol_doc:
                                    continue
                                if _segment_intersects_rect(
                                    coll_seg_buf[off_i],
                                    coll_seg_buf[off_i + 1],
                                    coll_seg_buf[off_i + 2],
                                    coll_seg_buf[off_i + 3],
                                    rx0,
                                    ry0,
                                    rx1,
                                    ry1,
                                ):
                                    best_idx = s_i
                                    break
                    return best_idx

                for txt_ent, dt, txt_s, tx_p, ty_p, tz in cand_coll_texts:
                    dxf_t = txt_ent.dxf
                    raw_th = dxf_t.__dict__.get("handle", "")
                    th = raw_th.upper() if type(raw_th) is str else str(raw_th).upper()

                    fast_box = _analytic_entity_extents_2d(txt_ent)
                    if fast_box is not None:
                        bx0, by0, bx1, by1 = fast_box
                    else:
                        h_est = max(float(dxf_t.get("height" if dt == "TEXT" else "char_height", 3.5) or 3.5), 1e-3)
                        w_fac = max(float(dxf_t.get("width", 1.0) or 1.0), 1.0) if dt == "TEXT" else 1.0
                        n_lines_est = txt_s.count("\n") + 1
                        reach_x = max(
                            h_est * (len(txt_s) * 1.4 + 4.0) * w_fac,
                            float(dxf_t.get("width", 0.0) or 0.0) * 1.2 if dt == "MTEXT" else 0.0,
                            _mm_to_doc_units(12.0, insunits),
                        )
                        reach_y = max(h_est * (n_lines_est * 2.2 + 2.0), _mm_to_doc_units(8.0, insunits))
                        ox0, oy0, ox1, oy1 = tx_p - reach_x, ty_p - reach_y, tx_p + reach_x, ty_p + reach_y
                        if _find_first_colliding_seg(ox0, oy0, ox1, oy1, th, tz) < 0:
                            continue
                        raw_box = _entity_box(txt_ent, pad=0.0, bbox_cache=bbox_cache)
                        if raw_box is None:
                            continue
                        bx0, by0, bx1, by1 = raw_box

                    bw, bh = bx1 - bx0, by1 - by0
                    if bw <= min_box_doc or bh <= min_box_doc:
                        continue
                    ix0, iy0 = bx0 + bw * 0.18, by0 + bh * 0.20
                    ix1, iy1 = bx1 - bw * 0.18, by1 - bh * 0.20
                    hit_seg_i = _find_first_colliding_seg(ix0, iy0, ix1, iy1, th, tz)
                    if hit_seg_i >= 0:
                        gh = coll_seg_handles[hit_seg_i]
                        idx_col = len(issues) + 1
                        issues.append(
                            LegacyAuditIssue(
                                issue_id=f"LEG-{idx_col:03d}",
                                code="TEXT_GEOMETRY_COLLISION",
                                severity="warning",
                                category="collision",
                                message_zh=f"文字压线：文字 #{th}（「{txt_s[:18]}」）与轮廓线 #{gh} 发生穿过干涉",
                                handles=(th, gh),
                                location_box=(
                                    round(bx0 - pad_doc, 5),
                                    round(by0 - pad_doc, 5),
                                    round(bx1 + pad_doc, 5),
                                    round(by1 + pad_doc, 5),
                                ),
                                suggestion_zh="建议平移文字避让轮廓线或开启背景遮罩。",
                            )
                        )
    finally:
        if was_gc_enabled:
            gc.enable()

    # ------------------------------------------------------------------
    # 6. Compute Overall Health Score & Grade (O(1) Bulk-Aware Aggregation)
    # ------------------------------------------------------------------
    p4_added = pre_p5_len - pre_p4_len
    p5_added = len(issues) - pre_p5_len
    err_cnt = p4_added
    warn_cnt = p5_added
    info_cnt = 0
    tampering_cnt = 0
    topology_cnt = p4_added
    degen_cnt = 0
    dup_cnt = 0
    coll_cnt = p5_added
    for iss in issues[:pre_p4_len]:
        sev = iss.severity
        if sev == "error":
            err_cnt += 1
        elif sev == "warning":
            warn_cnt += 1
        else:
            info_cnt += 1
        cat = iss.category
        if cat == "topology":
            topology_cnt += 1
        elif cat == "collision":
            coll_cnt += 1
        elif cat == "duplication":
            dup_cnt += 1
        elif cat == "degeneracy":
            degen_cnt += 1
        elif cat == "tampering":
            tampering_cnt += 1

    penalty = err_cnt * 22.0 + warn_cnt * 7.5 + info_cnt * 1.5
    score = round(max(0.0, 100.0 - penalty), 1)
    if err_cnt > 0:
        status = "critical"
    elif warn_cnt > 0:
        status = "warning"
    else:
        status = "healthy"

    if score >= 92.0 and err_cnt == 0:
        grade = "S"
    elif score >= 82.0 and err_cnt == 0:
        grade = "A"
    elif score >= 70.0:
        grade = "B"
    elif score >= 55.0:
        grade = "C"
    else:
        grade = "D"

    summary = {
        "errors": err_cnt,
        "warnings": warn_cnt,
        "infos": info_cnt,
        "total_issues": len(issues),
        "tampering_count": tampering_cnt,
        "topology_gap_count": topology_cnt,
        "degenerate_count": degen_cnt,
        "duplicate_count": dup_cnt,
        "collision_count": coll_cnt,
    }

    result = LegacyAuditReport(
        dxf_path=resolved_str,
        sha256=digest,
        insunits=insunits,
        entity_count=len(entities),
        health_score=score,
        grade=grade,
        status=status,
        summary=summary,
        issues=tuple(issues),
        drawing_structure=drawing_structure,
        gear_contours=gear_check if has_gears else None,
    )
    if state is not None:
        with _PLANAR_LOCK:
            if doc not in _PLANAR_AUDITS and len(_PLANAR_AUDITS) >= 2:
                _PLANAR_AUDITS.popitem()
            _PLANAR_AUDITS[doc] = params, state, replace(result, summary=dict(summary), drawing_structure={})
    return result


def audit_drawing(
    dxf_path: Path | str | Any = None,
    *,
    gap_tolerance_mm: float = 2.0,
    dim_rel_tol: float = 0.02,
    dim_abs_tol: float = 0.15,
    dxf_doc: Any | None = None,
) -> LegacyAuditReport:
    """Audit a DXF drawing from path or pre-parsed in-memory `dxf_doc` without redundant `ezdxf.readfile`."""
    return audit_legacy_dxf(
        dxf_path,
        gap_tolerance_mm=gap_tolerance_mm,
        dim_rel_tol=dim_rel_tol,
        dim_abs_tol=dim_abs_tol,
        dxf_doc=dxf_doc,
    )


def clean_legacy_dxf(
    dxf_path: Path | str,
    output_path: Path | str,
    *,
    remove_zero_length: bool = True,
    remove_duplicates: bool = True,
    close_micro_gaps_tol: float = 0.8,
    normalize_insunits: int | None = 4,
) -> dict[str, Any]:
    """Deterministically clean degenerate entities, duplicates & micro-gaps on a copy of a legacy DXF.

    Note: `close_micro_gaps_tol` is specified in physical millimetres (mm) and is automatically
    converted to the drawing's `$INSUNITS` before snapping endpoints.
    """
    src = Path(dxf_path).expanduser().resolve(strict=True)
    out = Path(output_path).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    doc = ezdxf.readfile(src)
    before_report = audit_legacy_dxf(src, gap_tolerance_mm=max(2.0, close_micro_gaps_tol), dxf_doc=doc)
    msp = doc.modelspace()

    removed_degenerate: list[str] = []
    removed_duplicates: list[str] = []
    snapped_gap_handles: list[str] = []

    orig_units = int(getattr(doc, "units", 0) or 0)
    if normalize_insunits is not None and orig_units == 0:
        doc.units = int(normalize_insunits)
    effective_units = int(getattr(doc, "units", 0) or 0)

    degen_tol_doc = _mm_to_doc_units(1e-4, effective_units)
    gap_tol_doc = _mm_to_doc_units(close_micro_gaps_tol, effective_units)
    coord_q = _mm_to_doc_units(1e-3, effective_units)
    text_q = _mm_to_doc_units(1e-2, effective_units)
    snap_q = _mm_to_doc_units(0.002, effective_units)

    # Pass 1: Remove 3D-true zero-length / degenerate entities (preserves vertical Z edges & extruded thickness!)
    if remove_zero_length:
        for ent in list(msp):
            if not ent.is_alive:
                continue
            dt = ent.dxftype()
            eh = str(ent.dxf.handle).upper()
            thick = abs(_entity_thickness(ent))
            drop = False
            if dt == "LINE":
                s, e = ent.dxf.start, ent.dxf.end
                len_3d = hypot(float(e.x) - float(s.x), float(e.y) - float(s.y), float(e.z) - float(s.z))
                drop = len_3d <= degen_tol_doc and thick <= degen_tol_doc
            elif dt in {"CIRCLE", "ARC"}:
                drop = float(ent.dxf.radius) <= degen_tol_doc
            elif dt == "LWPOLYLINE":
                pts = [(float(x), float(y)) for x, y in ent.get_points("xy")]
                path_len = sum(
                    hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) for i in range(max(0, len(pts) - 1))
                )
                drop = (len(pts) < 2 or path_len <= degen_tol_doc) and thick <= degen_tol_doc
            elif dt in {"TEXT", "MTEXT"}:
                txt_s = str(ent.dxf.get("text", "")).strip() if dt == "TEXT" else ent.plain_text().strip()
                drop = not txt_s
            if drop:
                msp.delete_entity(ent)
                removed_degenerate.append(eh)

    # Pass 2: Deduplicate exact 3D overlapping LINE / CIRCLE / LWPOLYLINE / TEXT (preserves distinct Z heights!)
    if remove_duplicates:
        seen_ln: set[tuple[Any, ...]] = set()
        seen_cir: set[tuple[Any, ...]] = set()
        seen_poly: set[tuple[Any, ...]] = set()
        seen_txt: set[tuple[Any, ...]] = set()
        for ent in list(msp):
            if not ent.is_alive:
                continue
            dt = ent.dxftype()
            eh = str(ent.dxf.handle).upper()
            lyr = str(ent.dxf.get("layer", "0")).upper()
            thick_q = _quantize(_entity_thickness(ent), coord_q)
            ext_k = _extrusion_key(ent)

            if dt == "LINE":
                s, e = ent.dxf.start, ent.dxf.end
                pa = (_quantize(float(s.x), coord_q), _quantize(float(s.y), coord_q), _quantize(float(s.z), coord_q))
                pb = (_quantize(float(e.x), coord_q), _quantize(float(e.y), coord_q), _quantize(float(e.z), coord_q))
                key = (lyr, min(pa, pb), max(pa, pb), thick_q, ext_k)
                if key in seen_ln:
                    msp.delete_entity(ent)
                    removed_duplicates.append(eh)
                else:
                    seen_ln.add(key)
            elif dt == "CIRCLE":
                c = ent.dxf.center
                key_c = (
                    lyr,
                    _quantize(float(c.x), coord_q),
                    _quantize(float(c.y), coord_q),
                    _quantize(float(c.z), coord_q),
                    _quantize(float(ent.dxf.radius), coord_q),
                    thick_q,
                    ext_k,
                )
                if key_c in seen_cir:
                    msp.delete_entity(ent)
                    removed_duplicates.append(eh)
                else:
                    seen_cir.add(key_c)
            elif dt == "LWPOLYLINE":
                elev_q = _quantize(float(ent.dxf.get("elevation", 0.0)), coord_q)
                pts_q = tuple(
                    (_quantize(float(x), coord_q), _quantize(float(y), coord_q), round(float(b), 4))
                    for x, y, _, _, b in ent.get_points("xyseb")
                )
                key_p = (lyr, elev_q, bool(ent.closed), pts_q, thick_q, ext_k)
                if key_p in seen_poly:
                    msp.delete_entity(ent)
                    removed_duplicates.append(eh)
                else:
                    seen_poly.add(key_p)
            elif dt in {"TEXT", "MTEXT"}:
                txt_s = str(ent.dxf.get("text", "")).strip() if dt == "TEXT" else ent.plain_text().strip()
                ins = (ent.get_placement()[1] or ent.dxf.insert) if dt == "TEXT" else ent.dxf.insert
                h_val = float(ent.dxf.get("height" if dt == "TEXT" else "char_height", 3.5))
                rot_val = round(float(ent.dxf.get("rotation", 0.0)), 2)
                key_t = (
                    lyr,
                    _quantize(float(ins.x), text_q),
                    _quantize(float(ins.y), text_q),
                    _quantize(float(ins.z), text_q),
                    _quantize(h_val, coord_q),
                    rot_val,
                    txt_s,
                )
                if key_t in seen_txt:
                    msp.delete_entity(ent)
                    removed_duplicates.append(eh)
                else:
                    seen_txt.add(key_t)

    # Pass 3: Close micro-gaps using $INSUNITS-scaled tolerance & 3D Z-elevation matching
    if close_micro_gaps_tol > 0.0:
        contour_lines: list[Any] = []
        for ent in msp:
            if not ent.is_alive:
                continue
            lyr = str(ent.dxf.get("layer", "0"))
            if _NON_CONTOUR_LAYER_RE.search(lyr):
                continue
            if ent.dxftype() == "LWPOLYLINE" and not ent.closed:
                pts = list(ent.get_points("xyseb"))
                if len(pts) >= 3:
                    x0, y0 = float(pts[0][0]), float(pts[0][1])
                    xl, yl = float(pts[-1][0]), float(pts[-1][1])
                    d_close = hypot(xl - x0, yl - y0)
                    if 0.0 < d_close <= gap_tol_doc:
                        is_redundant_last = False
                        if len(pts) >= 4 and abs(float(pts[-2][4])) < 1e-9 and abs(float(pts[-1][4])) < 1e-9:
                            if d_close <= degen_tol_doc:
                                is_redundant_last = True
                            else:
                                xp, yp = float(pts[-2][0]), float(pts[-2][1])
                                ux, uy = xl - xp, yl - yp
                                gx, gy = x0 - xl, y0 - yl
                                len_u = hypot(ux, uy)
                                if len_u > degen_tol_doc:
                                    cross = abs(ux * gy - uy * gx)
                                    perp_dist = cross / len_u
                                    collinear_tol = _mm_to_doc_units(1e-2, effective_units)
                                    if perp_dist <= collinear_tol and cross <= 0.05 * len_u * d_close:
                                        is_redundant_last = True
                        if is_redundant_last:
                            ent.set_points(pts[:-1], format="xyseb")
                        ent.closed = True
                        snapped_gap_handles.append(str(ent.dxf.handle).upper())
            elif ent.dxftype() == "LINE":
                s, e = ent.dxf.start, ent.dxf.end
                if hypot(float(e.x) - float(s.x), float(e.y) - float(s.y)) > degen_tol_doc:
                    contour_lines.append(ent)

        buckets: dict[tuple[int, int, int], list[tuple[Any, str, float, float, float]]] = {}
        for ln in contour_lines:
            s, e = ln.dxf.start, ln.dxf.end
            for attr, px, py, pz in (
                ("start", float(s.x), float(s.y), float(s.z)),
                ("end", float(e.x), float(e.y), float(e.z)),
            ):
                k = (_quantize(px, snap_q), _quantize(py, snap_q), _quantize(pz, snap_q))
                buckets.setdefault(k, []).append((ln, attr, px, py, pz))
        dangling = [items[0] for items in buckets.values() if len(items) == 1]
        used_idx: set[int] = set()
        if len(dangling) >= 2 and gap_tol_doc > degen_tol_doc:
            c_size_cln = max(gap_tol_doc, 1e-6) * (1.0 + 1e-12)
            gap_sq_cln = gap_tol_doc * gap_tol_doc * (1.0 + 1e-11)
            cln_grid: dict[tuple[int, int, int], list[tuple[int, Any, float, float, float]]] = {}
            cln_cz: set[int] = set()
            cln_cells: list[tuple[int, int, int]] = []
            for idx_d, (ln_d, _, dx_v, dy_v, dz_v) in enumerate(dangling):
                ck_d = (floor(dx_v / c_size_cln), floor(dy_v / c_size_cln), floor(dz_v / c_size_cln))
                cln_cells.append(ck_d)
                cln_cz.add(ck_d[2])
                cln_grid.setdefault(ck_d, []).append((idx_d, ln_d, dx_v, dy_v, dz_v))
            one_z_cln = len(cln_cz) == 1
            for i, (ln_a, attr_a, ax, ay, az) in enumerate(dangling):
                if i in used_idx:
                    continue
                cx_d, cy_d, cz_d = cln_cells[i]
                z_nb = (cz_d,) if one_z_cln else tuple(zn for zn in (cz_d - 1, cz_d, cz_d + 1) if zn in cln_cz)
                match_j = -1
                match_pt: tuple[float, float, float] | None = None
                for dx_c in (-1, 0, 1):
                    for dy_c in (-1, 0, 1):
                        for nz_c in z_nb:
                            b_d = cln_grid.get((cx_d + dx_c, cy_d + dy_c, nz_c))
                            if not b_d:
                                continue
                            for j, ln_b, bx, by, bz in b_d:
                                if j <= i or j in used_idx or ln_a.dxf.handle == ln_b.dxf.handle:
                                    continue
                                if match_j >= 0 and j >= match_j:
                                    continue
                                ddx, ddy, ddz = bx - ax, by - ay, bz - az
                                if ddx * ddx + ddy * ddy + ddz * ddz > gap_sq_cln:
                                    continue
                                dist_3d = hypot(ddx, ddy, ddz)
                                if degen_tol_doc < dist_3d <= gap_tol_doc:
                                    match_j = j
                                    match_pt = (bx, by, bz)
                if match_j >= 0 and match_pt is not None:
                    setattr(ln_a.dxf, attr_a, match_pt)
                    snapped_gap_handles.append(str(ln_a.dxf.handle).upper())
                    used_idx.add(i)
                    used_idx.add(match_j)

    audit_res = doc.audit()
    if audit_res.has_errors:
        raise ValueError(f"cleaned DXF failed ezdxf audit with {len(audit_res.errors)} errors")

    with tempfile.NamedTemporaryFile(
        mode="wb",
        dir=out.parent,
        prefix=f".{out.stem}-",
        suffix=".dxf",
        delete=False,
    ) as tf:
        tmp_out = Path(tf.name)
    try:
        save_dxf(doc, tmp_out)
        os.replace(tmp_out, out)
    finally:
        tmp_out.unlink(missing_ok=True)

    after_report = audit_legacy_dxf(out, gap_tolerance_mm=max(2.0, close_micro_gaps_tol))
    return {
        "status": "cleaned",
        "source_path": str(src),
        "output_path": str(out),
        "before_sha256": before_report.sha256,
        "after_sha256": after_report.sha256,
        "removed_degenerate_handles": removed_degenerate,
        "removed_duplicate_handles": removed_duplicates,
        "snapped_gap_handles": snapped_gap_handles,
        "before_health_score": before_report.health_score,
        "after_health_score": after_report.health_score,
        "before_grade": before_report.grade,
        "after_grade": after_report.grade,
        "before_summary": before_report.summary,
        "after_summary": after_report.summary,
        "after_audit": after_report.to_dict(),
    }
