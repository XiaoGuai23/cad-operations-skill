"""Redline PDF Markup Extraction, DXF Coordinate Registration & Automated Ledger Closeout Pipeline.

Turns review-center Redline PDFs (both standard PDF `/Annots` markups and flattened red-stroke vector
clouds/rectangles + callout text) into:
1. Registered CAD modelspace bounding boxes (`[xmin, ymin, xmax, ymax]`);
2. Hash-bound `cad-comment-ledger/v1` JSON (`validate_ledger`-verified machine predicates + manual review items);
3. Sequential zero-collateral surgical DXF revisions (`execute_nl_region_revision`);
4. Before/after visual evidence (`publish_comment_review`) + a formal Chinese Closeout Reply PDF (`redline-closeout-reply.pdf`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
from typing import Any

import ezdxf
from ezdxf import bbox as ez_bbox
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject, TextStringObject
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas

from .common import compare_untouched, sha256_file, snapshot_modelspace, values_close
from .intent_compiler import UnitContext, compile_redline_intent
from .ir_engine import _publish_new_revision
from .ledger import check_ledger, publish_comment_review, validate_ledger
from .nl_revise import (
    _UNIT_TOKEN_PATTERN,
    _circle_wcs_center_2d,
    _iter_insert_cells,
    _iter_virtual_circles_recursive,
    execute_nl_region_revision,
)
from .post_verify import resolve_document_dimlfac
from .workflow import UNITS


def _ensure_cid_font_info() -> tuple[str, set[int] | None]:
    from cad_skill_core.cad_drivers.vector_pdf_delivery import _ensure_cjk_pdf_font_info

    return _ensure_cjk_pdf_font_info()


def _ensure_cid_font() -> str:
    font_name, _ = _ensure_cid_font_info()
    return font_name


class RedlineCancelledError(RuntimeError):
    """Raised when cooperative cancellation aborts redline closeout at a step boundary."""


class CancellationToken:
    """Thread-safe cooperative cancellation token shared between SSE HTTP stream and worker loops."""

    def __init__(self, event: threading.Event | None = None) -> None:
        self._event = event if event is not None else threading.Event()
        self.reason: str = ""

    def cancel(self, reason: str = "") -> None:
        if reason:
            self.reason = str(reason)
        self._event.set()

    def set(self) -> None:
        self._event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def is_set(self) -> bool:
        return self._event.is_set()

    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            raise RedlineCancelledError("Redline closeout cancelled by client disconnect or token")


def _is_cancel_signaled(token: Any) -> bool:
    if token is None:
        return False
    if isinstance(token, CancellationToken):
        return token.is_cancelled
    is_set_fn = getattr(token, "is_set", None)
    if callable(is_set_fn):
        return bool(is_set_fn())
    if hasattr(token, "is_cancelled"):
        val = getattr(token, "is_cancelled")
        return bool(val() if callable(val) else val)
    if callable(token):
        return bool(token())
    return False


def _normalize_pdf_text(text: str, font_name: str, supported_cps: set[int] | None) -> str:
    from cad_skill_core.cad_drivers.vector_pdf_delivery import normalize_cad_pdf_text

    return normalize_cad_pdf_text(text, font_name=font_name, supported_codepoints=supported_cps)


def _doc_extents_box(doc: ezdxf.document.Drawing) -> tuple[float, float, float, float]:
    """Resolve authoritative sheet frame or modelspace bounding box."""
    msp = doc.modelspace()
    frame_ents = [
        e for e in msp
        if e.is_alive and str(e.dxf.get("layer", "")).upper() in {"FRAME", "BORDER", "TK", "图框", "SHEET"}
    ]
    ext = ez_bbox.extents(frame_ents) if frame_ents else None
    if ext is None or not ext.has_data:
        ext = ez_bbox.extents([e for e in msp if e.is_alive])
    if ext is None or not ext.has_data:
        return (0.0, 0.0, 420.0, 297.0)
    return (float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y))


# ---------------------------------------------------------------------------
# Pure-Python PDF Content-Stream Tokenizer, CTM Graphics Walker & Frame Finder
# ---------------------------------------------------------------------------

_Mat2D = tuple[float, float, float, float, float, float]
_IDENTITY_MAT2D: _Mat2D = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
_ISO_GB_SHEET_ASPECTS: tuple[float, ...] = (
    420.0 / 297.0,   # A0..A3 landscape (~1.4141)
    297.0 / 420.0,   # A4/A3 portrait (~0.7071)
    385.0 / 277.0,   # GB A3 inner frame (~1.3899)
    262.0 / 190.0,   # GB A4 landscape inner (~1.3789)
    180.0 / 277.0,   # GB A4 portrait inner (~0.6498)
    559.0 / 400.0,   # GB A2 inner (~1.3975)
    806.0 / 574.0,   # GB A1 inner (~1.4042)
    1154.0 / 821.0,  # GB A0 inner (~1.4056)
)


def _mat_mul(m1: _Mat2D, m2: _Mat2D) -> _Mat2D:
    """Multiply two PDF row-vector 2D affine matrices `m1 @ m2`."""
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        e1 * a2 + f1 * c2 + e2,
        e1 * b2 + f1 * d2 + f2,
    )


def _apply_mat(m: _Mat2D, x: float, y: float) -> tuple[float, float]:
    return (m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5])


def _is_red_rgb(rgb: tuple[float, float, float]) -> bool:
    r, g, b = rgb
    return (r >= 0.55) and (r > g + 0.22) and (r > b + 0.22) and (g <= 0.45) and (b <= 0.45)


def _cmyk_to_rgb(c: float, m: float, y: float, k: float) -> tuple[float, float, float]:
    inv_k = max(0.0, 1.0 - max(0.0, min(1.0, k)))
    return (
        max(0.0, min(1.0, (1.0 - c) * inv_k)),
        max(0.0, min(1.0, (1.0 - m) * inv_k)),
        max(0.0, min(1.0, (1.0 - y) * inv_k)),
    )


_PDF_DELIMS = frozenset(b" \t\r\n\x0c\x00()<>[]{}/%")
_PDF_NUM_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)$")


def _tokenize_pdf_stream(data: bytes) -> list[tuple[str, Any]]:
    """Tokenize a PDF content stream honoring comments, strings, arrays, dicts, inline images, and operators."""
    tokens: list[tuple[str, Any]] = []
    n = len(data)
    i = 0
    while i < n:
        ch = data[i]
        # Whitespace
        if ch in (0, 9, 10, 12, 13, 32):
            i += 1
            continue
        # Comment `% ... EOL`
        if ch == 37:  # '%'
            while i < n and data[i] not in (10, 13):
                i += 1
            continue
        # Literal string `(...)` with nested parens and backslash escapes
        if ch == 40:  # '('
            i += 1
            depth = 1
            buf = bytearray()
            while i < n and depth > 0:
                b = data[i]
                if b == 92:  # '\\'
                    i += 1
                    if i < n:
                        buf.append(data[i])
                        i += 1
                    continue
                if b == 40:
                    depth += 1
                    buf.append(b)
                elif b == 41:
                    depth -= 1
                    if depth > 0:
                        buf.append(b)
                else:
                    buf.append(b)
                i += 1
            tokens.append(("str", buf.decode("latin-1", errors="ignore")))
            continue
        # Dict `<<` / `>>` or Hex string `<...>`
        if ch == 60:  # '<'
            if i + 1 < n and data[i + 1] == 60:
                tokens.append(("dict_start", "<<"))
                i += 2
                continue
            i += 1
            end_h = data.find(b">", i)
            if end_h == -1:
                end_h = n
            tokens.append(("hex", data[i:end_h].decode("latin-1", errors="ignore")))
            i = end_h + 1
            continue
        if ch == 62:  # '>'
            if i + 1 < n and data[i + 1] == 62:
                tokens.append(("dict_end", ">>"))
                i += 2
            else:
                i += 1
            continue
        # Array `[` / `]`
        if ch == 91:  # '['
            tokens.append(("arr_start", "["))
            i += 1
            continue
        if ch == 93:  # ']'
            tokens.append(("arr_end", "]"))
            i += 1
            continue
        # Name `/Foo`
        if ch == 47:  # '/'
            start = i
            i += 1
            while i < n and data[i] not in _PDF_DELIMS:
                i += 1
            tokens.append(("name", data[start:i].decode("latin-1", errors="ignore")))
            continue
        # Regular word (number, bool, null, or operator)
        start = i
        while i < n and data[i] not in _PDF_DELIMS:
            i += 1
        word = data[start:i].decode("latin-1", errors="ignore")
        if _PDF_NUM_RE.match(word):
            try:
                tokens.append(("num", float(word)))
                continue
            except ValueError:
                pass
        if word == "BI":
            tokens.append(("op", "BI"))
            # Skip inline image header + raw `ID ... EI` data safely
            m_ei = re.search(rb"(?:^|[\s])EI(?=[\s<(/%\[]|$)", data[i:])
            if m_ei:
                i += m_ei.end()
            else:
                i = n
            continue
        tokens.append(("op", word))
    return tokens


def _merge_collinear_spans_2d(
    raw_spans: list[tuple[float, float, float]],
    *,
    coord_tol: float = 0.8,
    gap_tol: float = 1.6,
) -> list[tuple[float, float, float]]:
    if not raw_spans:
        return []
    buckets: list[list[tuple[float, float, float]]] = []
    for coord, t0, t1 in sorted(raw_spans, key=lambda it: (it[0], min(it[1], it[2]), max(it[1], it[2]))):
        lo, hi = min(t0, t1), max(t0, t1)
        if buckets and abs(coord - buckets[-1][0][0]) <= coord_tol:
            buckets[-1].append((coord, lo, hi))
        else:
            buckets.append([(coord, lo, hi)])
    merged: list[tuple[float, float, float]] = []
    for grp in buckets:
        avg_c = sum(it[0] for it in grp) / len(grp)
        ivs = sorted((it[1], it[2]) for it in grp)
        cs, ce = ivs[0]
        for ns, ne in ivs[1:]:
            if ns <= ce + gap_tol:
                ce = max(ce, ne)
            else:
                merged.append((avg_c, cs, ce))
                cs, ce = ns, ne
        merged.append((avg_c, cs, ce))
    return merged


def _reconstruct_rects_from_hv_spans(
    h_raw: list[tuple[float, float, float]],
    v_raw: list[tuple[float, float, float]],
    *,
    min_w: float,
    min_h: float,
    tol: float = 1.8,
) -> list[list[float]]:
    h_spans = [s for s in _merge_collinear_spans_2d(h_raw) if (s[2] - s[1]) >= min_w]
    v_spans = [s for s in _merge_collinear_spans_2d(v_raw) if (s[2] - s[1]) >= min_h]
    rects: list[list[float]] = []
    for ib in range(len(h_spans)):
        yb, xb0, xb1 = h_spans[ib]
        for it in range(ib + 1, len(h_spans)):
            yt, xt0, xt1 = h_spans[it]
            if (yt - yb) < min_h:
                continue
            for il in range(len(v_spans)):
                xl, yl0, yl1 = v_spans[il]
                if not (xb0 - tol <= xl <= xb1 + tol and xt0 - tol <= xl <= xt1 + tol):
                    continue
                if not (yl0 - tol <= yb and yl1 + tol >= yt):
                    continue
                for ir in range(il + 1, len(v_spans)):
                    xr, yr0, yr1 = v_spans[ir]
                    if (xr - xl) < min_w:
                        continue
                    if not (xb0 - tol <= xr <= xb1 + tol and xt0 - tol <= xr <= xt1 + tol):
                        continue
                    if not (yr0 - tol <= yb and yr1 + tol >= yt):
                        continue
                    if xb0 <= xl + tol and xb1 >= xr - tol and xt0 <= xl + tol and xt1 >= xr - tol:
                        rects.append([xl, yb, xr, yt])
    return rects


def _is_axis_aligned_rect_pts(pts: Sequence[tuple[float, float]], *, closed: bool, tol: float = 1.2) -> bool:
    if len(pts) < 4:
        return False
    if not closed and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) > 2.0:
        return False
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)
    if (xmax - xmin) < 3.0 or (ymax - ymin) < 3.0:
        return False
    on_perim = all(min(abs(px - xmin), abs(px - xmax), abs(py - ymin), abs(py - ymax)) <= tol for px, py in pts)
    corners_ok = all(
        any(math.hypot(px - cx, py - cy) <= tol * 1.5 for px, py in pts)
        for cx, cy in ((xmin, ymin), (xmax, ymin), (xmax, ymax), (xmin, ymax))
    )
    return on_perim and corners_ok


def _dedupe_boxes(boxes: Sequence[Sequence[float]], tol: float = 1.5) -> list[list[float]]:
    out: list[list[float]] = []
    for b in boxes:
        bx0, by0, bx1, by1 = float(b[0]), float(b[1]), float(b[2]), float(b[3])
        if any(
            abs(bx0 - ox0) <= tol and abs(by0 - oy0) <= tol and abs(bx1 - ox1) <= tol and abs(by1 - oy1) <= tol
            for ox0, oy0, ox1, oy1 in out
        ):
            continue
        out.append([bx0, by0, bx1, by1])
    return out


def _read_page_content_bytes(page: Any) -> bytes:
    contents_obj = page.get_contents()
    if contents_obj is None:
        return b""
    try:
        data = contents_obj.get_data()
        if isinstance(data, bytes):
            return data
    except Exception:
        pass
    chunks: list[bytes] = []
    try:
        for item in contents_obj:
            obj = item.get_object() if hasattr(item, "get_object") else item
            if hasattr(obj, "get_data"):
                chunks.append(obj.get_data())
    except Exception:
        return b""
    return b"\n".join(chunks)


def _parse_pdf_page_graphics(page: Any, *, init_ctm: _Mat2D = _IDENTITY_MAT2D) -> dict[str, Any]:
    """Walk PDF content stream (plus Form XObjects) to extract red markup shapes, drawn frames & red text anchors."""
    red_boxes: list[list[float]] = []
    red_h_segs: list[tuple[float, float, float]] = []
    red_v_segs: list[tuple[float, float, float]] = []
    drawn_non_red_rects: list[list[float]] = []
    non_red_h_segs: list[tuple[float, float, float]] = []
    non_red_v_segs: list[tuple[float, float, float]] = []
    non_red_xs: list[float] = []
    non_red_ys: list[float] = []
    red_text_anchors: list[tuple[float, float]] = []
    has_raster_image = False
    xobj_visits = 0
    max_xobj_visits = 64

    def _walk_stream(
        stream_bytes: bytes,
        resources_obj: Any,
        init_ctm: _Mat2D,
        init_stroke: tuple[float, float, float],
        init_fill: tuple[float, float, float],
        init_lw: float,
        depth: int,
        active_xobj_ids: frozenset[int] = frozenset(),
        allow_frame_rects: bool = True,
    ) -> None:
        nonlocal has_raster_image, xobj_visits
        if not stream_bytes or depth > 4:
            return
        xobjects: dict[str, Any] = {}
        try:
            res_d = resources_obj.get_object() if hasattr(resources_obj, "get_object") else resources_obj
            if isinstance(res_d, Mapping) and "/XObject" in res_d:
                xo = res_d["/XObject"]
                xo_d = xo.get_object() if hasattr(xo, "get_object") else xo
                if isinstance(xo_d, Mapping):
                    xobjects = {str(k): v for k, v in xo_d.items()}
        except Exception:
            xobjects = {}

        tokens = _tokenize_pdf_stream(stream_bytes)
        ctm = init_ctm
        stroke_rgb = init_stroke
        fill_rgb = init_fill
        lw = init_lw
        gstack: list[tuple[_Mat2D, tuple[float, float, float], tuple[float, float, float], float]] = []

        tm: _Mat2D = _IDENTITY_MAT2D
        tlm: _Mat2D = _IDENTITY_MAT2D
        t_leading = 0.0

        subpaths: list[dict[str, Any]] = []
        cur_pt: tuple[float, float] = (0.0, 0.0)
        operands: list[tuple[str, Any]] = []
        arr_depth = 0
        dict_depth = 0

        for kind, val in tokens:
            if kind == "dict_start":
                dict_depth += 1
                continue
            if kind == "dict_end":
                dict_depth = max(0, dict_depth - 1)
                continue
            if dict_depth > 0:
                continue
            if kind == "arr_start":
                arr_depth += 1
                operands.append(("arr", []))
                continue
            if kind == "arr_end":
                arr_depth = max(0, arr_depth - 1)
                continue
            if arr_depth > 0:
                if operands and operands[-1][0] == "arr":
                    operands[-1][1].append((kind, val))
                continue
            if kind != "op":
                operands.append((kind, val))
                continue

            op = str(val)
            nums = [float(v) for k, v in operands if k == "num"]

            if op == "q":
                gstack.append((ctm, stroke_rgb, fill_rgb, lw))
            elif op == "Q":
                if gstack:
                    ctm, stroke_rgb, fill_rgb, lw = gstack.pop()
            elif op == "cm" and len(nums) >= 6:
                m_cm: _Mat2D = (nums[-6], nums[-5], nums[-4], nums[-3], nums[-2], nums[-1])
                ctm = _mat_mul(m_cm, ctm)
            elif op == "w" and len(nums) >= 1:
                lw = nums[-1]
            elif op == "RG" and len(nums) >= 3:
                stroke_rgb = (nums[-3], nums[-2], nums[-1])
            elif op == "rg" and len(nums) >= 3:
                fill_rgb = (nums[-3], nums[-2], nums[-1])
            elif op == "G" and len(nums) >= 1:
                g_v = nums[-1]
                stroke_rgb = (g_v, g_v, g_v)
            elif op == "g" and len(nums) >= 1:
                g_v = nums[-1]
                fill_rgb = (g_v, g_v, g_v)
            elif op == "K" and len(nums) >= 4:
                stroke_rgb = _cmyk_to_rgb(nums[-4], nums[-3], nums[-2], nums[-1])
            elif op == "k" and len(nums) >= 4:
                fill_rgb = _cmyk_to_rgb(nums[-4], nums[-3], nums[-2], nums[-1])
            elif op in {"SC", "SCN"} and nums:
                if len(nums) >= 4:
                    stroke_rgb = _cmyk_to_rgb(nums[-4], nums[-3], nums[-2], nums[-1])
                elif len(nums) >= 3:
                    stroke_rgb = (nums[-3], nums[-2], nums[-1])
                elif len(nums) == 1:
                    stroke_rgb = (nums[0], nums[0], nums[0])
            elif op in {"sc", "scn"} and nums:
                if len(nums) >= 4:
                    fill_rgb = _cmyk_to_rgb(nums[-4], nums[-3], nums[-2], nums[-1])
                elif len(nums) >= 3:
                    fill_rgb = (nums[-3], nums[-2], nums[-1])
                elif len(nums) == 1:
                    fill_rgb = (nums[0], nums[0], nums[0])
            elif op == "BT":
                tm = _IDENTITY_MAT2D
                tlm = _IDENTITY_MAT2D
            elif op == "Tm" and len(nums) >= 6:
                tm = (nums[-6], nums[-5], nums[-4], nums[-3], nums[-2], nums[-1])
                tlm = tm
            elif op == "Td" and len(nums) >= 2:
                tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, nums[-2], nums[-1]), tlm)
                tm = tlm
            elif op == "TD" and len(nums) >= 2:
                t_leading = -nums[-1]
                tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, nums[-2], nums[-1]), tlm)
                tm = tlm
            elif op == "TL" and len(nums) >= 1:
                t_leading = nums[-1]
            elif op == "T*":
                tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, 0.0, -t_leading), tlm)
                tm = tlm
            elif op in {"Tj", "TJ", "'", '"'}:
                if op in {"'", '"'}:
                    # Per ISO 32000-1 Table 109, `"` sets Tw/Tc and advances by existing `Tl` without modifying `Tl`!
                    tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, 0.0, -t_leading), tlm)
                    tm = tlm
                tot_tm = _mat_mul(tm, ctm)
                if _is_red_rgb(fill_rgb) or _is_red_rgb(stroke_rgb):
                    red_text_anchors.append((tot_tm[4], tot_tm[5]))
            elif op == "m" and len(nums) >= 2:
                pt = _apply_mat(ctm, nums[-2], nums[-1])
                subpaths.append({"pts": [pt], "closed": False, "is_rect": False, "has_curve": False})
                cur_pt = pt
            elif op == "l" and len(nums) >= 2:
                pt = _apply_mat(ctm, nums[-2], nums[-1])
                if not subpaths:
                    subpaths.append({"pts": [cur_pt, pt], "closed": False, "is_rect": False, "has_curve": False})
                else:
                    subpaths[-1]["pts"].append(pt)
                cur_pt = pt
            elif op in {"c", "v", "y"} and ((op == "c" and len(nums) >= 6) or (op in {"v", "y"} and len(nums) >= 4)):
                p0 = cur_pt
                if op == "c":
                    p1 = _apply_mat(ctm, nums[-6], nums[-5])
                    p2 = _apply_mat(ctm, nums[-4], nums[-3])
                    p3 = _apply_mat(ctm, nums[-2], nums[-1])
                elif op == "v":
                    p1 = p0
                    p2 = _apply_mat(ctm, nums[-4], nums[-3])
                    p3 = _apply_mat(ctm, nums[-2], nums[-1])
                else:
                    p1 = _apply_mat(ctm, nums[-4], nums[-3])
                    p3 = _apply_mat(ctm, nums[-2], nums[-1])
                    p2 = p3
                if not subpaths:
                    subpaths.append({"pts": [p0], "closed": False, "is_rect": False, "has_curve": True})
                subpaths[-1]["has_curve"] = True
                for step_i in range(1, 9):
                    t_b = step_i / 8.0
                    mt = 1.0 - t_b
                    bx = (mt**3) * p0[0] + 3.0 * (mt**2) * t_b * p1[0] + 3.0 * mt * (t_b**2) * p2[0] + (t_b**3) * p3[0]
                    by = (mt**3) * p0[1] + 3.0 * (mt**2) * t_b * p1[1] + 3.0 * mt * (t_b**2) * p2[1] + (t_b**3) * p3[1]
                    subpaths[-1]["pts"].append((bx, by))
                cur_pt = p3
            elif op == "h":
                if subpaths:
                    subpaths[-1]["closed"] = True
                    if subpaths[-1]["pts"]:
                        cur_pt = subpaths[-1]["pts"][0]
            elif op == "re" and len(nums) >= 4:
                rx, ry, rw, rh = nums[-4], nums[-3], nums[-2], nums[-1]
                corners = [
                    _apply_mat(ctm, rx, ry),
                    _apply_mat(ctm, rx + rw, ry),
                    _apply_mat(ctm, rx + rw, ry + rh),
                    _apply_mat(ctm, rx, ry + rh),
                ]
                subpaths.append({"pts": corners, "closed": True, "is_rect": True, "has_curve": False})
                cur_pt = corners[0]
            elif op == "n":
                # Non-painting path end (e.g. `re W n` clipping path) -> MUST NOT record as visible border or markup!
                subpaths = []
            elif op in {"S", "s", "B", "B*", "b", "b*", "f", "F", "f*"}:
                has_stroke = op in {"S", "s", "B", "B*", "b", "b*"}
                has_fill = op in {"f", "F", "f*", "B", "B*", "b", "b*"}
                imp_close = op in {"s", "b", "b*", "f", "F", "f*"}
                is_red_paint = (has_stroke and _is_red_rgb(stroke_rgb)) or (
                    not has_stroke and has_fill and _is_red_rgb(fill_rgb)
                )
                for sp in subpaths:
                    pts: list[tuple[float, float]] = sp["pts"]
                    if len(pts) < 2:
                        continue
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    xmin, xmax = min(xs), max(xs)
                    ymin, ymax = min(ys), max(ys)
                    is_closed_sp = bool(sp["closed"]) or imp_close or (
                        len(pts) >= 3 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= 2.5
                    )
                    if is_red_paint:
                        if is_closed_sp and (xmax - xmin) >= 3.0 and (ymax - ymin) >= 3.0:
                            red_boxes.append([xmin, ymin, xmax, ymax])
                        elif has_stroke:
                            seq_pts = [*pts, pts[0]] if is_closed_sp else pts
                            for k_seg in range(len(seq_pts) - 1):
                                ax, ay = seq_pts[k_seg]
                                bx_p, by_p = seq_pts[k_seg + 1]
                                if abs(ay - by_p) <= 0.8 and abs(ax - bx_p) >= 4.0:
                                    red_h_segs.append(((ay + by_p) * 0.5, ax, bx_p))
                                elif abs(ax - bx_p) <= 0.8 and abs(ay - by_p) >= 4.0:
                                    red_v_segs.append(((ax + bx_p) * 0.5, ay, by_p))
                    else:
                        non_red_xs.extend([xmin, xmax])
                        non_red_ys.extend([ymin, ymax])
                        if has_stroke and allow_frame_rects:
                            if not sp["has_curve"] and _is_axis_aligned_rect_pts(pts, closed=is_closed_sp):
                                if (xmax - xmin) >= 40.0 and (ymax - ymin) >= 30.0:
                                    drawn_non_red_rects.append([xmin, ymin, xmax, ymax])
                            if not sp["has_curve"]:
                                seq_pts = [*pts, pts[0]] if is_closed_sp else pts
                                for k_seg in range(len(seq_pts) - 1):
                                    ax, ay = seq_pts[k_seg]
                                    bx_p, by_p = seq_pts[k_seg + 1]
                                    if abs(ay - by_p) <= 0.8 and abs(ax - bx_p) >= 20.0:
                                        non_red_h_segs.append(((ay + by_p) * 0.5, ax, bx_p))
                                    elif abs(ax - bx_p) <= 0.8 and abs(ay - by_p) >= 20.0:
                                        non_red_v_segs.append(((ax + bx_p) * 0.5, ay, by_p))
                subpaths = []
            elif op == "BI":
                has_raster_image = True
            elif op == "Do":
                name_ops = [str(v) for k, v in operands if k == "name"]
                if name_ops and name_ops[-1] in xobjects:
                    try:
                        xo_ref = xobjects[name_ops[-1]]
                        xo_obj = xo_ref.get_object() if hasattr(xo_ref, "get_object") else xo_ref
                        xo_subtype = str(xo_obj.get("/Subtype", ""))
                        if xo_subtype == "/Image":
                            has_raster_image = True
                        elif xo_subtype == "/Form":
                            xo_id = id(xo_obj)
                            if xo_id not in active_xobj_ids and xobj_visits < max_xobj_visits:
                                xobj_visits += 1
                                f_mat_raw = xo_obj.get("/Matrix")
                                f_ctm = ctm
                                child_allow_frame = allow_frame_rects
                                if f_mat_raw and len(f_mat_raw) >= 6:
                                    fm: _Mat2D = tuple(float(f_mat_raw[idx_m]) for idx_m in range(6))  # type: ignore[assignment]
                                    if abs(fm[1]) >= 1e-4 or abs(fm[2]) >= 1e-4:
                                        child_allow_frame = False
                                    f_ctm = _mat_mul(fm, ctm)
                                _walk_stream(
                                    xo_obj.get_data(),
                                    xo_obj.get("/Resources") or resources_obj,
                                    f_ctm,
                                    stroke_rgb,
                                    fill_rgb,
                                    lw,
                                    depth + 1,
                                    active_xobj_ids | {xo_id},
                                    child_allow_frame,
                                )
                    except Exception:
                        pass

            operands = []

    raw_bytes = _read_page_content_bytes(page)
    _walk_stream(
        raw_bytes,
        page.get("/Resources"),
        init_ctm,
        (0.0, 0.0, 0.0),
        (0.0, 0.0, 0.0),
        1.0,
        0,
    )

    if red_h_segs and red_v_segs:
        red_boxes.extend(_reconstruct_rects_from_hv_spans(red_h_segs, red_v_segs, min_w=4.0, min_h=4.0, tol=1.5))
    if non_red_h_segs and non_red_v_segs:
        drawn_non_red_rects.extend(
            _reconstruct_rects_from_hv_spans(non_red_h_segs, non_red_v_segs, min_w=50.0, min_h=40.0, tol=1.8)
        )

    non_red_bbox = (
        [min(non_red_xs), min(non_red_ys), max(non_red_xs), max(non_red_ys)]
        if non_red_xs and non_red_ys
        else None
    )
    return {
        "red_boxes": _dedupe_boxes(red_boxes, tol=1.5),
        "drawn_frame_rects_pt": _dedupe_boxes(drawn_non_red_rects, tol=1.5),
        "non_red_bbox_pt": non_red_bbox,
        "red_text_anchors": red_text_anchors,
        "has_raster_image": has_raster_image,
    }


def _extract_dxf_candidate_frames(doc: ezdxf.document.Drawing) -> list[tuple[float, float, float, float]]:
    """Extract authoritative sheet outer/inner frame rectangles from `doc` (excluding frameless part contours)."""
    msp = doc.modelspace()
    frame_layers = {"FRAME", "BORDER", "TK", "图框", "SHEET", "TITLE"}
    cands: list[list[float]] = []

    def _scan_layers(allowed: set[str], min_w: float, min_h: float) -> list[list[float]]:
        found: list[list[float]] = []
        h_raw: list[tuple[float, float, float]] = []
        v_raw: list[tuple[float, float, float]] = []
        for ent in msp:
            if not ent.is_alive:
                continue
            lay_u = str(ent.dxf.get("layer", "") or "").strip().upper()
            if lay_u not in allowed:
                continue
            dt = ent.dxftype()
            if dt in {"LWPOLYLINE", "POLYLINE"}:
                if dt == "LWPOLYLINE":
                    pts = [(float(p[0]), float(p[1])) for p in ent.get_points("xy")]
                    closed = bool(ent.closed)
                else:
                    pts = [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in ent.vertices]
                    closed = bool(ent.is_closed)
                if _is_axis_aligned_rect_pts(pts, closed=closed, tol=1.0):
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    if (max(xs) - min(xs)) >= min_w and (max(ys) - min(ys)) >= min_h:
                        found.append([min(xs), min(ys), max(xs), max(ys)])
            elif dt == "LINE":
                sx, sy = float(ent.dxf.start.x), float(ent.dxf.start.y)
                ex, ey = float(ent.dxf.end.x), float(ent.dxf.end.y)
                if abs(sy - ey) <= 0.5 and abs(sx - ex) >= 15.0:
                    h_raw.append(((sy + ey) * 0.5, sx, ex))
                elif abs(sx - ex) <= 0.5 and abs(sy - ey) >= 15.0:
                    v_raw.append(((sx + ex) * 0.5, sy, ey))
        if h_raw and v_raw:
            found.extend(_reconstruct_rects_from_hv_spans(h_raw, v_raw, min_w=min_w, min_h=min_h, tol=1.5))
        return _dedupe_boxes(found, tol=1.0)

    explicit_frames = _scan_layers(frame_layers, min_w=60.0, min_h=50.0)
    if explicit_frames:
        cands.extend(explicit_frames)
        has_disjoint_explicit = any(
            (b[0] >= a[2] - 1.0 or a[0] >= b[2] - 1.0 or b[1] >= a[3] - 1.0 or a[1] >= b[3] - 1.0)
            and (a[2] - a[0]) >= 120.0
            and (b[2] - b[0]) >= 120.0
            for idx_a, a in enumerate(explicit_frames)
            for b in explicit_frames[idx_a + 1 :]
        )
        if not has_disjoint_explicit:
            frame_ents = [
                e for e in msp if e.is_alive and str(e.dxf.get("layer", "")).strip().upper() in frame_layers
            ]
            ext_f = ez_bbox.extents(frame_ents) if frame_ents else None
            if ext_f is not None and ext_f.has_data:
                cands.append([float(ext_f.extmin.x), float(ext_f.extmin.y), float(ext_f.extmax.x), float(ext_f.extmax.y)])
    else:
        # Check layers "0" / "THIN" ONLY for genuine full-enclosing ISO/GB standard sheet frames
        all_ext = ez_bbox.extents([e for e in msp if e.is_alive])
        if all_ext is not None and all_ext.has_data:
            ax0, ay0, ax1, ay1 = float(all_ext.extmin.x), float(all_ext.extmin.y), float(all_ext.extmax.x), float(all_ext.extmax.y)
            aw, ah = max(1e-6, ax1 - ax0), max(1e-6, ay1 - ay0)
            ins_u = int(doc.header.get("$INSUNITS", 0) or getattr(doc, "units", 4) or 4)
            u_mm = {1: 25.4, 2: 304.8, 4: 1.0, 5: 10.0, 6: 1000.0}.get(ins_u, 1.0)
            zero_rects = _scan_layers({"0", "THIN"}, min_w=165.0 / u_mm, min_h=165.0 / u_mm)
            for rx0, ry0, rx1, ry1 in zero_rects:
                rw, rh = rx1 - rx0, ry1 - ry0
                if rw * u_mm < 175.0 or rh * u_mm < 175.0:
                    continue
                # Must enclose >= 96% of modelspace span
                if rx0 > ax0 + 0.04 * aw or ry0 > ay0 + 0.04 * ah or rx1 < ax1 - 0.04 * aw or ry1 < ay1 - 0.04 * ah:
                    continue
                ar = rw / max(rh, 1e-6)
                if any(abs(ar - iso_ar) / max(ar, iso_ar) <= 0.035 for iso_ar in _ISO_GB_SHEET_ASPECTS):
                    cands.append([rx0, ry0, rx1, ry1])

    deduped = _dedupe_boxes(cands, tol=1.0)
    deduped.sort(key=lambda r: (r[2] - r[0]) * (r[3] - r[1]), reverse=True)
    return [(r[0], r[1], r[2], r[3]) for r in deduped]


def _count_disjoint_matching_dxf_frames(
    cad_frames: Sequence[Sequence[float]],
    target_ar: float,
    *,
    aspect_tol: float = 0.05,
) -> int:
    """Count non-nested, pairwise-disjoint outer DXF sheet frames matching `target_ar`."""
    matching: list[tuple[float, list[float]]] = []
    for r in cad_frames:
        cw, ch = float(r[2]) - float(r[0]), float(r[3]) - float(r[1])
        if cw <= 1.0 or ch <= 1.0:
            continue
        ar_c = cw / ch
        if abs(ar_c - target_ar) / max(ar_c, target_ar, 1e-6) <= aspect_tol:
            matching.append((cw * ch, [float(r[0]), float(r[1]), float(r[2]), float(r[3])]))
    if len(matching) < 2:
        return len(matching)
    matching.sort(key=lambda it: it[0], reverse=True)
    outer_disjoint: list[tuple[float, list[float]]] = []
    for area, box in matching:
        # Skip inner margin frames nested inside an already-selected outer frame
        if any(
            box[0] >= ob[0] - 2.0 and box[1] >= ob[1] - 2.0 and box[2] <= ob[2] + 2.0 and box[3] <= ob[3] + 2.0
            for _, ob in outer_disjoint
        ):
            continue
        # Only count frames of comparable sheet scale that are spatially disjoint (`iou < 0.05`)
        if all(
            _rect_iou_and_center_dist(box, ob)[0] < 0.05 and 0.65 <= (area / max(oa, 1e-6)) <= 1.55
            for oa, ob in outer_disjoint
        ):
            outer_disjoint.append((area, box))
    return len(outer_disjoint)


def _match_drawn_pdf_frame_to_dxf(
    page_box_pt: Sequence[float],
    drawn_frame_rects_pt: Sequence[Sequence[float]],
    dxf_doc: ezdxf.document.Drawing,
    *,
    non_red_bbox_pt: Sequence[float] | None = None,
    aspect_tol: float = 0.04,
) -> tuple[list[float], list[float]] | None:
    """Match drawn non-red sheet border/inner-frame rectangle(s) on PDF against DXF sheet frames (`<= 4%` aspect error)."""
    if not drawn_frame_rects_pt:
        return None
    cad_frames = _extract_dxf_candidate_frames(dxf_doc)
    if not cad_frames:
        return None

    px0_pg, py0_pg, px1_pg, py1_pg = [float(v) for v in page_box_pt]
    pg_w = max(1.0, px1_pg - px0_pg)
    pg_h = max(1.0, py1_pg - py0_pg)

    plausible_pdf: list[list[float]] = []
    for r in drawn_frame_rects_pt:
        rx0, ry0, rx1, ry1 = [float(v) for v in r]
        rw, rh = rx1 - rx0, ry1 - ry0
        if rw < max(50.0, 0.15 * pg_w) or rh < max(40.0, 0.15 * pg_h):
            continue
        if rx0 < px0_pg - 6.0 or ry0 < py0_pg - 6.0 or rx1 > px1_pg + 6.0 or ry1 > py1_pg + 6.0:
            continue
        if non_red_bbox_pt is not None:
            nx0, ny0, nx1, ny1 = [float(v) for v in non_red_bbox_pt]
            nw, nh = max(1.0, nx1 - nx0), max(1.0, ny1 - ny0)
            if rw < 0.72 * nw or rh < 0.72 * nh:
                continue
        plausible_pdf.append([rx0, ry0, rx1, ry1])

    if not plausible_pdf:
        return None
    plausible_pdf.sort(key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), reverse=True)

    # If both PDF and DXF have nested outer + inner sheet frames, verify dual-frame consistency first
    if len(plausible_pdf) >= 2 and len(cad_frames) >= 2:
        p_out = plausible_pdf[0]
        c_out = cad_frames[0]
        po_w, po_h = p_out[2] - p_out[0], p_out[3] - p_out[1]
        co_w, co_h = c_out[2] - c_out[0], c_out[3] - c_out[1]
        ar_p = po_w / max(po_h, 1e-6)
        ar_c = co_w / max(co_h, 1e-6)
        if abs(ar_p - ar_c) / max(ar_p, ar_c) <= aspect_tol:
            for p_in in plausible_pdf[1:]:
                if p_in[0] < p_out[0] - 1.5 or p_in[1] < p_out[1] - 1.5 or p_in[2] > p_out[2] + 1.5 or p_in[3] > p_out[3] + 1.5:
                    continue
                pi_area_ratio = ((p_in[2] - p_in[0]) * (p_in[3] - p_in[1])) / max(po_w * po_h, 1e-6)
                for c_in in cad_frames[1:]:
                    ci_area_ratio = ((c_in[2] - c_in[0]) * (c_in[3] - c_in[1])) / max(co_w * co_h, 1e-6)
                    if abs(pi_area_ratio - ci_area_ratio) <= 0.06:
                        return list(p_out), list(c_out)

    # Match largest plausible PDF drawn frame(s) against CAD frame candidates within `aspect_tol`
    best_pair: tuple[float, float, list[float], list[float]] | None = None
    max_pdf_area = (plausible_pdf[0][2] - plausible_pdf[0][0]) * (plausible_pdf[0][3] - plausible_pdf[0][1])
    for p_rect in plausible_pdf:
        pw, ph = p_rect[2] - p_rect[0], p_rect[3] - p_rect[1]
        p_area = pw * ph
        if p_area < 0.65 * max_pdf_area:
            continue
        ar_p = pw / max(ph, 1e-6)
        for c_rect in cad_frames:
            cw, ch = c_rect[2] - c_rect[0], c_rect[3] - c_rect[1]
            ar_c = cw / max(ch, 1e-6)
            rel_err = abs(ar_p - ar_c) / max(ar_p, ar_c)
            if rel_err <= aspect_tol:
                # Score prioritizes minimal aspect error on largest enclosing frame
                score = (p_area / max(max_pdf_area, 1.0)) - 8.0 * rel_err
                if best_pair is None or score > best_pair[0]:
                    best_pair = (score, rel_err, list(p_rect), list(c_rect))
    if best_pair is not None:
        return best_pair[2], best_pair[3]
    return None


def _parse_calibration_points(
    calibration_points: Sequence[Any],
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    pairs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for item in calibration_points:
        if isinstance(item, Mapping):
            p_raw = item.get("pdf") or item.get("pdf_pt") or item.get("pdf_xy")
            c_raw = item.get("cad") or item.get("dxf") or item.get("cad_xy") or item.get("dxf_xy")
            if p_raw is not None and c_raw is not None and len(p_raw) >= 2 and len(c_raw) >= 2:
                pairs.append(((float(p_raw[0]), float(p_raw[1])), (float(c_raw[0]), float(c_raw[1]))))
        elif isinstance(item, Sequence) and len(item) == 2:
            p_raw, c_raw = item[0], item[1]
            if isinstance(p_raw, Sequence) and isinstance(c_raw, Sequence) and len(p_raw) >= 2 and len(c_raw) >= 2:
                pairs.append(((float(p_raw[0]), float(p_raw[1])), (float(c_raw[0]), float(c_raw[1]))))
    if len(pairs) < 2:
        raise ValueError("calibration_points requires at least 2 (pdf_xy, cad_xy) point pairs")
    return pairs


def _solve_3x3(mat: list[list[float]], rhs: list[float]) -> list[float] | None:
    a = [row[:] + [rhs[idx]] for idx, row in enumerate(mat)]
    for col in range(3):
        piv = max(range(col, 3), key=lambda r: abs(a[r][col]))
        if abs(a[piv][col]) < 1e-12:
            return None
        a[col], a[piv] = a[piv], a[col]
        div = a[col][col]
        for j in range(col, 4):
            a[col][j] /= div
        for r in range(3):
            if r != col:
                fac = a[r][col]
                for j in range(col, 4):
                    a[r][j] -= fac * a[col][j]
    return [a[0][3], a[1][3], a[2][3]]


def register_pdf_to_dxf_transform(
    pdf_page_box: Sequence[float],
    dxf_doc: ezdxf.document.Drawing,
    *,
    pdf_frame_box: Sequence[float] | None = None,
    cad_frame_box: Sequence[float] | None = None,
    calibration_points: Sequence[Any] | None = None,
    drawn_frame_rects_pt: Sequence[Sequence[float]] | None = None,
    non_red_bbox_pt: Sequence[float] | None = None,
    registration_source: str | None = None,
    transform_model: str = "auto",
) -> dict[str, Any]:
    """Compute isotropic similarity (2-point) or general 2D affine (>=3 non-collinear points) registration from PDF `(px, py)` to DXF `(cx, cy)`."""
    norm_tf_model = str(transform_model or "auto").strip().lower()
    if norm_tf_model not in {"auto", "similarity", "affine"}:
        raise ValueError(f"unsupported transform_model: {transform_model!r} (expected 'auto', 'similarity', or 'affine')")

    if calibration_points is not None:
        pairs = _parse_calibration_points(calibration_points)
        if norm_tf_model == "affine" and len(pairs) < 3:
            raise ValueError("general affine calibration requires at least 3 non-collinear calibration_points")

        if len(pairs) >= 3 and norm_tf_model != "similarity":
            # Least-squares 2x3 affine solve: [cx, cy] = [[m00, m01, m02], [m10, m11, m12]] @ [px, py, 1]
            ata = [[0.0, 0.0, 0.0] for _ in range(3)]
            atbx = [0.0, 0.0, 0.0]
            atby = [0.0, 0.0, 0.0]
            for (px, py), (cx, cy) in pairs:
                vec = (px, py, 1.0)
                for r_i in range(3):
                    atbx[r_i] += vec[r_i] * cx
                    atby[r_i] += vec[r_i] * cy
                    for c_i in range(3):
                        ata[r_i][c_i] += vec[r_i] * vec[c_i]
            sol_x = _solve_3x3(ata, atbx)
            sol_y = _solve_3x3(ata, atby)
            if sol_x is None or sol_y is None or abs(sol_x[0] * sol_y[1] - sol_x[1] * sol_y[0]) <= 1e-12:
                raise ValueError("general affine calibration requires at least 3 non-collinear calibration_points")
            c_ext = _doc_extents_box(dxf_doc)
            sx_est = math.hypot(sol_x[0], sol_y[0])
            sy_est = math.hypot(sol_x[1], sol_y[1])
            return {
                "pdf_origin": [float(pdf_page_box[0]), float(pdf_page_box[1])],
                "pdf_size": [
                    max(1e-6, float(pdf_page_box[2]) - float(pdf_page_box[0])),
                    max(1e-6, float(pdf_page_box[3]) - float(pdf_page_box[1])),
                ],
                "cad_origin": [sol_x[2], sol_y[2]],
                "cad_size": [max(1e-6, c_ext[2] - c_ext[0]), max(1e-6, c_ext[3] - c_ext[1])],
                "scale_x": sx_est,
                "scale_y": sy_est,
                "affine_matrix": [sol_x, sol_y],
                "transform_model": "affine",
                "registration_confidence": "explicit_calibration",
            }

        # Exact 2D similarity transform (uniform scale + rotation + translation):
        # preserves arbitrary PDF-to-CAD rotation (e.g. 45°/90°) for any 2 distinct point pairs!
        n_pts = float(len(pairs))
        pmx = sum(p[0][0] for p in pairs) / n_pts
        pmy = sum(p[0][1] for p in pairs) / n_pts
        cmx = sum(p[1][0] for p in pairs) / n_pts
        cmy = sum(p[1][1] for p in pairs) / n_pts
        plen2 = sum((px - pmx) ** 2 + (py - pmy) ** 2 for (px, py), _ in pairs)
        if plen2 <= 1e-9:
            raise ValueError("calibration_points PDF points must be distinct")
        num_a = sum((px - pmx) * (cx - cmx) + (py - pmy) * (cy - cmy) for (px, py), (cx, cy) in pairs)
        num_b = sum((px - pmx) * (cy - cmy) - (py - pmy) * (cx - cmx) for (px, py), (cx, cy) in pairs)
        a_sim = num_a / plen2
        b_sim = num_b / plen2
        s_iso = math.hypot(a_sim, b_sim)
        if s_iso <= 1e-9:
            raise ValueError("calibration_points CAD points must be distinct")
        tx_sim = cmx - (a_sim * pmx - b_sim * pmy)
        ty_sim = cmy - (b_sim * pmx + a_sim * pmy)
        (p0x, p0y), (c0x, c0y) = pairs[0]
        c_ext = _doc_extents_box(dxf_doc)
        return {
            "pdf_origin": [p0x, p0y],
            "pdf_size": [
                max(1e-6, float(pdf_page_box[2]) - float(pdf_page_box[0])),
                max(1e-6, float(pdf_page_box[3]) - float(pdf_page_box[1])),
            ],
            "cad_origin": [c0x, c0y],
            "cad_size": [max(1e-6, c_ext[2] - c_ext[0]), max(1e-6, c_ext[3] - c_ext[1])],
            "scale_x": s_iso,
            "scale_y": s_iso,
            "rotation_deg": round(math.degrees(math.atan2(b_sim, a_sim)), 6),
            "affine_matrix": [[a_sim, -b_sim, tx_sim], [b_sim, a_sim, ty_sim]],
            "transform_model": "similarity",
            "registration_confidence": "explicit_calibration",
        }

    eff_pdf_box: Sequence[float] | None = pdf_frame_box
    eff_cad_box: Sequence[float] | None = cad_frame_box
    confidence = "uncalibrated_page_fallback"

    if eff_cad_box is None and registration_source != "explicit_calibration":
        pg_ar = max(1e-6, float(pdf_page_box[2]) - float(pdf_page_box[0])) / max(
            1e-6, float(pdf_page_box[3]) - float(pdf_page_box[1])
        )
        cand_frames_chk = _extract_dxf_candidate_frames(dxf_doc)
        if _count_disjoint_matching_dxf_frames(cand_frames_chk, pg_ar) >= 2:
            c_ext_amb = _doc_extents_box(dxf_doc)
            pw_amb = max(1e-6, float(pdf_page_box[2]) - float(pdf_page_box[0]))
            ph_amb = max(1e-6, float(pdf_page_box[3]) - float(pdf_page_box[1]))
            cw_amb = max(1e-6, c_ext_amb[2] - c_ext_amb[0])
            ch_amb = max(1e-6, c_ext_amb[3] - c_ext_amb[1])
            return {
                "pdf_origin": [float(pdf_page_box[0]), float(pdf_page_box[1])],
                "pdf_size": [pw_amb, ph_amb],
                "cad_origin": [c_ext_amb[0], c_ext_amb[1]],
                "cad_size": [cw_amb, ch_amb],
                "scale_x": cw_amb / pw_amb,
                "scale_y": ch_amb / ph_amb,
                "pdf_frame_box": None,
                "cad_frame_box": [c_ext_amb[0], c_ext_amb[1], c_ext_amb[2], c_ext_amb[3]],
                "registration_confidence": "ambiguous_multisheet_dxf_frames",
            }

    if eff_pdf_box is not None:
        confidence = (
            registration_source
            if registration_source in {"exact_metadata", "explicit_calibration", "detected_drawn_frame"}
            else "exact_metadata"
        )
    elif drawn_frame_rects_pt:
        matched = _match_drawn_pdf_frame_to_dxf(
            pdf_page_box,
            drawn_frame_rects_pt,
            dxf_doc,
            non_red_bbox_pt=non_red_bbox_pt,
        )
        if matched is not None:
            eff_pdf_box, eff_cad_box = matched
            confidence = "detected_drawn_frame"

    px0, py0, px1, py1 = [float(v) for v in (eff_pdf_box or pdf_page_box)]
    pw = max(1e-6, px1 - px0)
    ph = max(1e-6, py1 - py0)
    cx0, cy0, cx1, cy1 = [float(v) for v in eff_cad_box] if eff_cad_box is not None else _doc_extents_box(dxf_doc)
    cw = max(1e-6, cx1 - cx0)
    ch = max(1e-6, cy1 - cy0)

    sx = cw / pw
    sy = ch / ph
    return {
        "pdf_origin": [px0, py0],
        "pdf_size": [pw, ph],
        "cad_origin": [cx0, cy0],
        "cad_size": [cw, ch],
        "scale_x": sx,
        "scale_y": sy,
        "pdf_frame_box": [px0, py0, px1, py1] if eff_pdf_box is not None else None,
        "cad_frame_box": [cx0, cy0, cx1, cy1],
        "registration_confidence": confidence,
    }


def _map_pdf_rect_to_cad(rect_pdf: Sequence[float], tf: Mapping[str, Any]) -> list[float]:
    rx0, ry0, rx1, ry1 = [float(v) for v in rect_pdf]
    aff = tf.get("affine_matrix")
    if aff is not None and len(aff) == 2:
        r0, r1 = aff[0], aff[1]
        pts_c = [
            (r0[0] * px + r0[1] * py + r0[2], r1[0] * px + r1[1] * py + r1[2])
            for px, py in ((rx0, ry0), (rx1, ry0), (rx1, ry1), (rx0, ry1))
        ]
        xs = [p[0] for p in pts_c]
        ys = [p[1] for p in pts_c]
        return [round(min(xs), 4), round(min(ys), 4), round(max(xs), 4), round(max(ys), 4)]
    px0, py0 = tf["pdf_origin"]
    cx0, cy0 = tf["cad_origin"]
    sx, sy = float(tf["scale_x"]), float(tf["scale_y"])
    x_min = cx0 + (min(rx0, rx1) - px0) * sx
    x_max = cx0 + (max(rx0, rx1) - px0) * sx
    y_min = cy0 + (min(ry0, ry1) - py0) * sy
    y_max = cy0 + (max(ry0, ry1) - py0) * sy
    return [round(x_min, 4), round(y_min, 4), round(x_max, 4), round(y_max, 4)]


def _filter_entities_in_registered_pdf_rect(
    cands: Sequence[Any],
    rect_pdf: Sequence[float] | None,
    tf: Mapping[str, Any] | None,
    pad_cad: float,
) -> list[Any]:
    """Eliminate circumscribed-AABB false-positive captures when `tf` carries a rotated affine registration."""
    if not cands or rect_pdf is None or tf is None:
        return list(cands)
    aff = tf.get("affine_matrix")
    if aff is None or len(aff) != 2:
        return list(cands)
    r0, r1 = aff[0], aff[1]
    if abs(float(r0[1])) <= 1e-6 and abs(float(r1[0])) <= 1e-6:
        return list(cands)
    m00, m01, m02 = float(r0[0]), float(r0[1]), float(r0[2])
    m10, m11, m12 = float(r1[0]), float(r1[1]), float(r1[2])
    det = m00 * m11 - m01 * m10
    if abs(det) <= 1e-12:
        return list(cands)

    sx_col = max(1e-6, math.hypot(m00, m10))
    sy_col = max(1e-6, math.hypot(m01, m11))
    mean_s = 0.5 * (sx_col + sy_col)
    pad_px = float(pad_cad) / sx_col
    pad_py = float(pad_cad) / sy_col
    rx0, ry0, rx1, ry1 = [float(v) for v in rect_pdf]
    bx0, bx1 = min(rx0, rx1) - pad_px, max(rx0, rx1) + pad_px
    by0, by1 = min(ry0, ry1) - pad_py, max(ry0, ry1) + pad_py

    def _cad_to_pdf(cx: float, cy: float) -> tuple[float, float]:
        dx = cx - m02
        dy = cy - m12
        return ((m11 * dx - m01 * dy) / det, (-m10 * dx + m00 * dy) / det)

    def _seg_hits_pdf_box(ax: float, ay: float, bx: float, by: float) -> bool:
        if max(ax, bx) < bx0 or min(ax, bx) > bx1 or max(ay, by) < by0 or min(ay, by) > by1:
            return False
        for k_s in range(17):
            t_s = k_s / 16.0
            sx = ax + (bx - ax) * t_s
            sy = ay + (by - ay) * t_s
            if bx0 <= sx <= bx1 and by0 <= sy <= by1:
                return True
        return False

    filtered: list[Any] = []
    for ent in cands:
        dt = ent.dxftype()
        if dt in {"CIRCLE", "ARC"}:
            c = ent.dxf.center
            if bool(ent.dxf.hasattr("extrusion")) and tuple(round(v, 4) for v in ent.dxf.extrusion) != (0.0, 0.0, 1.0):
                c = ent.ocs().to_wcs(c)
            px_c, py_c = _cad_to_pdf(float(c.x), float(c.y))
            r_pdf = abs(float(ent.dxf.radius)) / mean_s
            dx_r = max(0.0, min(rx0, rx1) - px_c, px_c - max(rx0, rx1))
            dy_r = max(0.0, min(ry0, ry1) - py_c, py_c - max(ry0, ry1))
            if math.hypot(dx_r, dy_r) <= r_pdf + max(pad_px, pad_py):
                filtered.append(ent)
            continue
        if dt == "LINE":
            p0 = _cad_to_pdf(float(ent.dxf.start.x), float(ent.dxf.start.y))
            p1 = _cad_to_pdf(float(ent.dxf.end.x), float(ent.dxf.end.y))
            if _seg_hits_pdf_box(p0[0], p0[1], p1[0], p1[1]):
                filtered.append(ent)
            continue
        if dt == "LWPOLYLINE":
            pts_lw = [_cad_to_pdf(float(pt[0]), float(pt[1])) for pt in ent.get_points("xy")]
            if ent.closed and len(pts_lw) >= 2:
                pts_lw.append(pts_lw[0])
            if len(pts_lw) == 1 and bx0 <= pts_lw[0][0] <= bx1 and by0 <= pts_lw[0][1] <= by1:
                filtered.append(ent)
            elif any(_seg_hits_pdf_box(a[0], a[1], b[0], b[1]) for a, b in zip(pts_lw, pts_lw[1:])):
                filtered.append(ent)
            continue
        try:
            ext_e = ez_bbox.extents([ent])
            if ext_e.has_data:
                cx0, cy0 = float(ext_e.extmin.x), float(ext_e.extmin.y)
                cx1, cy1 = float(ext_e.extmax.x), float(ext_e.extmax.y)
                p_corners = [
                    _cad_to_pdf(cx0, cy0),
                    _cad_to_pdf(cx1, cy0),
                    _cad_to_pdf(cx1, cy1),
                    _cad_to_pdf(cx0, cy1),
                ]
                pxs = [p[0] for p in p_corners]
                pys = [p[1] for p in p_corners]
                if max(pxs) >= bx0 and min(pxs) <= bx1 and max(pys) >= by0 and min(pys) <= by1:
                    filtered.append(ent)
                continue
        except Exception:
            pass
        filtered.append(ent)
    return filtered


_CALLOUT_PREFIX_RE = re.compile(r"^\[[A-Za-z0-9_\-]{1,16}\]\s*")
_REVIEW_VERB_RE = re.compile(
    r"(?:改为|改成|设为|调整|扩孔|扩大|加大|增加|删除|删掉|去掉|移除|移动|平移|偏移|往|向|核对|确认|复核|待|补充|取消|公差|粗糙度|材料|材质|[⌀∅ΦφØø]\s*\d|\b(?:change|modify|resize|delete|remove|move|shift|check)\b)",
    re.IGNORECASE,
)


def _clean_callout_label(raw_text: str) -> str:
    return _CALLOUT_PREFIX_RE.sub("", (raw_text or "").strip()).strip()


def _norm_markup_text_for_dedup(raw_text: str) -> str:
    s = _clean_callout_label(raw_text)
    for sym in ("\u2300", "\u2205", "\u00d8", "\u00f8", "φ", "Φ"):
        s = s.replace(sym, "Φ")
    s = re.sub(r"\bphi(?=\b|\d)", "Φ", s, flags=re.IGNORECASE)
    s = "".join(s.split()).lower()
    # A compact visual label ("Phi 18") can accompany a full annotation
    # ("改为 Ø18"). Keep negations, qualifiers and the entire number intact.
    return re.sub(r"^(?:改为|改成|调整为|设为)(?=φ\d)", "", s)


def _independent_box_comments(left: str, right: str) -> bool:
    """Allow an explicit edit beside a question or a veto on a different diameter."""
    a, b = compile_redline_intent(left), compile_redline_intent(right)
    if a.affirmative_text and b.affirmative_text:
        return False
    if not a.affirmative_text and not b.affirmative_text:
        return True
    held, edit = (b, a) if a.affirmative_text else (a, b)
    if held.rejected_clauses and all(c.reason in {"CONDITIONAL", "ADVISORY"} for c in held.rejected_clauses):
        return True
    # "暂不改为 Ø22" leaves an independent "改为 Ø18" valid, whereas a
    # blanket veto or a veto on the proposed size must pause the edit.
    if len(held.rejected_clauses) != 1 or held.rejected_clauses[0].reason != "NEGATED":
        return False
    target = rf"(?:改为|改成|调整为|设为)\s*[⌀∅ΦφØø]\s*(\d+(?:\.\d+)?)\s*({_UNIT_TOKEN_PATTERN})?$"
    veto = re.search(target, held.rejected_clauses[0].clause, re.IGNORECASE)
    proposed = re.search(target, edit.affirmative_text, re.IGNORECASE)
    return bool(veto and proposed and veto[2] == proposed[2] and float(veto[1]) != float(proposed[1]))


def _rect_iou_and_center_dist(a: Sequence[float], b: Sequence[float]) -> tuple[float, float]:
    ax0, ay0, ax1, ay1 = [float(v) for v in a]
    bx0, by0, bx1, by1 = [float(v) for v in b]
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    iw, ih = max(0.0, ix1 - ix0), max(0.0, iy1 - iy0)
    inter = iw * ih
    area_a = max(1e-6, (ax1 - ax0) * (ay1 - ay0))
    area_b = max(1e-6, (bx1 - bx0) * (by1 - by0))
    union = max(1e-6, area_a + area_b - inter)
    cdist = math.hypot(0.5 * (ax0 + ax1) - 0.5 * (bx0 + bx1), 0.5 * (ay0 + ay1) - 0.5 * (by0 + by1))
    return inter / union, cdist


def _box_to_box_distance(a: Sequence[float], b: Sequence[float]) -> float:
    ax0, ay0, ax1, ay1 = [float(v) for v in a]
    bx0, by0, bx1, by1 = [float(v) for v in b]
    dx = max(0.0, bx0 - ax1, ax0 - bx1)
    dy = max(0.0, by0 - ay1, ay0 - by1)
    return math.hypot(dx, dy)


def _resolve_page_upright_norm_transform(page: Any) -> tuple[_Mat2D, list[float]]:
    """Normalize raw PDF `/CropBox` (or `/MediaBox`) + `/Rotate` (`0/90/180/270` CW) into upright `[0, 0, vw, vh]`."""
    box_obj = getattr(page, "cropbox", None) or page.mediabox
    ux0 = min(float(box_obj.left), float(box_obj.right))
    ux1 = max(float(box_obj.left), float(box_obj.right))
    uy0 = min(float(box_obj.bottom), float(box_obj.top))
    uy1 = max(float(box_obj.bottom), float(box_obj.top))
    uw = max(1e-6, ux1 - ux0)
    uh = max(1e-6, uy1 - uy0)
    try:
        raw_rot = getattr(page, "rotation", None)
        if raw_rot is None:
            raw_rot = page.get("/Rotate", 0)
        rot = int(raw_rot or 0) % 360
    except (TypeError, ValueError):
        rot = 0
    if rot == 90:
        return (0.0, -1.0, 1.0, 0.0, -uy0, ux1), [0.0, 0.0, uh, uw]
    if rot == 180:
        return (-1.0, 0.0, 0.0, -1.0, ux1, uy1), [0.0, 0.0, uw, uh]
    if rot == 270:
        return (0.0, 1.0, -1.0, 0.0, uy1, -ux0), [0.0, 0.0, uh, uw]
    return (1.0, 0.0, 0.0, 1.0, -ux0, -uy0), [0.0, 0.0, uw, uh]


_GENERIC_VIEWER_SUBJ_NAMES: frozenset[str] = frozenset(
    {
        "rectangle",
        "square",
        "circle",
        "oval",
        "ellipse",
        "polygon",
        "polyline",
        "cloud",
        "line",
        "arrow",
        "ink",
        "freehand",
        "pencil",
        "highlight",
        "underline",
        "squiggly",
        "strikeout",
        "caret",
        "stamp",
        "freetext",
        "text box",
        "textbox",
        "typewriter",
        "callout",
        "sticky note",
        "note",
        "comment",
        "矩形",
        "正方形",
        "圆",
        "椭圆",
        "多边形",
        "折线",
        "云线",
        "直线",
        "箭头",
        "铅笔",
        "高亮",
        "文本框",
        "批注框",
        "注释",
    }
)


def _transform_pdf_rect_2d(rect_raw: Sequence[float], mat: _Mat2D) -> list[float]:
    rx0, ry0, rx1, ry1 = [float(v) for v in rect_raw]
    corners = [
        _apply_mat(mat, rx0, ry0),
        _apply_mat(mat, rx1, ry0),
        _apply_mat(mat, rx1, ry1),
        _apply_mat(mat, rx0, ry1),
    ]
    xs = [pt[0] for pt in corners]
    ys = [pt[1] for pt in corners]
    return [min(xs), min(ys), max(xs), max(ys)]


def _extract_single_page_markups(
    page: Any,
    *,
    page_number: int,
    next_seq: int,
) -> dict[str, Any]:
    m_page_norm, page_box = _resolve_page_upright_norm_transform(page)
    pdf_frame_box: list[float] | None = None
    target_dxf_hint: str | None = None
    annot_items: list[dict[str, Any]] = []

    # 1. Extract standard PDF `/Annots` annotations (`/FreeText`, `/Square`, `/Circle`, `/Polygon`, `/Ink`, `/Text`)
    annots = page.get("/Annots")
    if annots:
        annot_list = annots.get_object() if hasattr(annots, "get_object") else annots
        raw_annots: list[dict[str, Any]] = []
        for idx, a_ref in enumerate(annot_list):
            a_obj = a_ref.get_object() if hasattr(a_ref, "get_object") else a_ref
            subtype = str(a_obj.get("/Subtype", "")).lstrip("/")
            if subtype in {"Widget", "Link", "Watermark", "Popup"}:
                continue
            custom_nm = str(a_obj.get("/NM") or "")
            raw_contents_s = str(a_obj.get("/Contents") or "").strip()
            raw_subj_s = str(a_obj.get("/Subj") or "").strip()
            if raw_contents_s:
                contents = raw_contents_s
            elif raw_subj_s and raw_subj_s.lower() not in _GENERIC_VIEWER_SUBJ_NAMES:
                contents = raw_subj_s
            else:
                contents = ""
            if custom_nm == "CAD_SKILL_TARGET_DXF":
                if contents:
                    target_dxf_hint = contents
                continue
            rect_raw = a_obj.get("/Rect")
            if not rect_raw or len(rect_raw) != 4:
                continue
            rect = [float(v) for v in rect_raw]
            norm_rect = _transform_pdf_rect_2d(rect, m_page_norm)
            if custom_nm == "CAD_SKILL_SHEET_FRAME":
                pdf_frame_box = norm_rect
                if contents and not target_dxf_hint:
                    target_dxf_hint = contents
                continue
            raw_annots.append(
                {
                    "index": idx,
                    "subtype": subtype,
                    "rect_pdf": norm_rect,
                    "text": contents,
                }
            )

        # Pair geometric shapes (`Square`/`Circle`/`Polygon`/`Ink`) without text with overlapping/nearby `FreeText`
        shape_indices = [i for i, it in enumerate(raw_annots) if not it["text"] and it["subtype"] not in {"FreeText", "Text"}]
        text_only_indices = [i for i, it in enumerate(raw_annots) if it["text"] and it["subtype"] in {"FreeText", "Text"}]
        cand_annot_pairs: list[tuple[float, float, int, int]] = []
        for si in shape_indices:
            sr = raw_annots[si]["rect_pdf"]
            scx, scy = 0.5 * (sr[0] + sr[2]), 0.5 * (sr[1] + sr[3])
            for ti in text_only_indices:
                tr = raw_annots[ti]["rect_pdf"]
                edge_d = _box_to_box_distance(sr, tr)
                cent_d = math.hypot(scx - 0.5 * (tr[0] + tr[2]), scy - 0.5 * (tr[1] + tr[3]))
                if edge_d <= 65.0 or cent_d <= 85.0:
                    cand_annot_pairs.append((edge_d, cent_d, si, ti))
        cand_annot_pairs.sort(key=lambda x: (x[0], x[1]))
        used_idx: set[int] = set()
        paired_by_shape: dict[int, int] = {}
        for _ed, _cd, si, ti in cand_annot_pairs:
            if si not in used_idx and ti not in used_idx:
                used_idx.add(si)
                used_idx.add(ti)
                paired_by_shape[si] = ti

        for i, item in enumerate(raw_annots):
            if i in paired_by_shape:
                ti = paired_by_shape[i]
                annot_items.append(
                    {
                        "source_kind": f"pdf_annot_pair:{item['subtype']}",
                        "rect_pdf": item["rect_pdf"],
                        "text": raw_annots[ti]["text"],
                    }
                )
            elif i in used_idx:
                continue
            elif item["text"]:
                annot_items.append(
                    {
                        "source_kind": f"pdf_annot:{item['subtype']}",
                        "rect_pdf": item["rect_pdf"],
                        "text": item["text"],
                    }
                )
            elif item["subtype"] not in {"FreeText", "Text"}:
                # Unpaired geometric redline box without text -> MUST still surface for pending_confirmation!
                annot_items.append(
                    {
                        "source_kind": f"pdf_annot_unlabeled:{item['subtype']}",
                        "rect_pdf": item["rect_pdf"],
                        "text": "",
                        "unparsed_or_empty_text": True,
                    }
                )

    # 2. ALWAYS parse PDF content stream for drawn sheet frames + flattened red shapes + red text anchors
    gfx = _parse_pdf_page_graphics(page, init_ctm=m_page_norm)
    red_text_anchors: list[tuple[float, float]] = gfx["red_text_anchors"]

    raw_pos_texts: list[dict[str, Any]] = []

    def _visitor_body(text: str, cm: Any, tm: Any, font_dict: Any, font_size: float) -> None:
        del font_dict
        if not text or not text.strip():
            return
        m_cm: _Mat2D = (
            tuple(float(cm[k]) for k in range(6))  # type: ignore[assignment]
            if cm is not None and len(cm) >= 6
            else _IDENTITY_MAT2D
        )
        m_tm: _Mat2D = (
            tuple(float(tm[k]) for k in range(6))  # type: ignore[assignment]
            if tm is not None and len(tm) >= 6
            else _IDENTITY_MAT2D
        )
        tot = _mat_mul(_mat_mul(m_tm, m_cm), m_page_norm)
        px, py = tot[4], tot[5]
        mat_scale = max(math.hypot(tot[0], tot[1]), math.hypot(tot[2], tot[3]), 0.1)
        eff_fs = max(4.0, float(font_size or 10.0) * mat_scale)
        is_red_t = any(math.hypot(px - rx, py - ry) <= max(4.0, 0.5 * eff_fs) for rx, ry in red_text_anchors)
        for idx_ln, ln_raw in enumerate(text.splitlines()):
            t_clean = ln_raw.strip()
            if not t_clean:
                continue
            ly = py - idx_ln * eff_fs * 1.2
            est_w = max(eff_fs * 0.5, sum(0.95 if ord(ch) > 0x02FF else 0.55 for ch in t_clean) * eff_fs)
            raw_pos_texts.append(
                {
                    "x": px,
                    "y": ly,
                    "fs": eff_fs,
                    "text": t_clean,
                    "is_red": is_red_t,
                    "bbox": [px, ly - 0.2 * eff_fs, px + est_w, ly + 0.9 * eff_fs],
                }
            )

    page_text = ""
    try:
        page_text = page.extract_text(visitor_text=_visitor_body) or ""
    except Exception:
        try:
            page_text = page.extract_text() or ""
        except Exception:
            page_text = ""

    # Merge horizontally adjacent fragments emitted on the same baseline (e.g. CJK run + `Ø18` run)
    positioned_texts: list[dict[str, Any]] = []
    for item_t in raw_pos_texts:
        if positioned_texts:
            prev = positioned_texts[-1]
            same_line = abs(item_t["y"] - prev["y"]) <= 0.35 * max(item_t["fs"], prev["fs"])
            gap_x = item_t["bbox"][0] - prev["bbox"][2]
            max_gap = min(18.0, 2.0 * max(item_t["fs"], prev["fs"]))
            if same_line and item_t["is_red"] == prev["is_red"] and -2.0 <= gap_x <= max_gap:
                sep = " " if gap_x > 0.35 * prev["fs"] else ""
                prev["text"] = f"{prev['text']}{sep}{item_t['text']}"
                prev["bbox"][2] = max(prev["bbox"][2], item_t["bbox"][2])
                prev["bbox"][3] = max(prev["bbox"][3], item_t["bbox"][3])
                continue
        positioned_texts.append(dict(item_t))

    if not page_text and positioned_texts:
        page_text = "\n".join(str(it["text"]) for it in positioned_texts)

    # 3. Pair flattened red boxes with nearest unclaimed callout text via global min-distance bipartite matching
    red_rects: list[list[float]] = gfx["red_boxes"]
    flat_candidates: list[tuple[int, float, float, int, int]] = []
    for bi, rbox in enumerate(red_rects):
        rcx, rcy = 0.5 * (rbox[0] + rbox[2]), 0.5 * (rbox[1] + rbox[3])
        for ti, tinfo in enumerate(positioned_texts):
            t_str = str(tinfo["text"])
            edge_d = _box_to_box_distance(rbox, tinfo["bbox"])
            cent_d = math.hypot(0.5 * (tinfo["bbox"][0] + tinfo["bbox"][2]) - rcx, 0.5 * (tinfo["bbox"][1] + tinfo["bbox"][3]) - rcy)
            if tinfo["is_red"]:
                if edge_d <= 140.0:
                    flat_candidates.append((0, edge_d, cent_d, bi, ti))
            else:
                # Non-red callout text next to red box (deprioritize non-callout CAD labels inside box unless review verb)
                has_verb = bool(_REVIEW_VERB_RE.search(t_str))
                if has_verb and edge_d <= 100.0:
                    flat_candidates.append((1, edge_d, cent_d, bi, ti))
                elif edge_d <= 60.0:
                    flat_candidates.append((2, edge_d, cent_d, bi, ti))

    flat_candidates.sort(key=lambda x: (x[0], x[1], x[2]))
    claimed_boxes: set[int] = set()
    claimed_texts: set[int] = set()
    box_to_text_idx: dict[int, int] = {}
    for _tier, _ed, _cd, bi, ti in flat_candidates:
        if bi not in claimed_boxes and ti not in claimed_texts:
            claimed_boxes.add(bi)
            claimed_texts.add(ti)
            box_to_text_idx[bi] = ti

    flat_items: list[dict[str, Any]] = []
    for bi, rbox in enumerate(red_rects):
        if bi in box_to_text_idx:
            raw_lbl = str(positioned_texts[box_to_text_idx[bi]]["text"])
            cleaned_lbl = _clean_callout_label(raw_lbl)
            flat_items.append(
                {
                    "source_kind": "flattened_red_vector",
                    "rect_pdf": rbox,
                    "text": cleaned_lbl,
                    "raw_text": raw_lbl,
                    "unparsed_or_empty_text": not bool(cleaned_lbl),
                }
            )
        else:
            flat_items.append(
                {
                    "source_kind": "flattened_red_vector_unlabeled",
                    "rect_pdf": rbox,
                    "text": "",
                    "unparsed_or_empty_text": True,
                }
            )

    # 4. Compare native labels to one another too. A matching flattened copy
    # must not hide a second, contradictory annotation on the same box.
    combined_raw: list[dict[str, Any]] = []
    normalized: list[str] = []
    for item in [*annot_items, *flat_items]:
        label = _norm_markup_text_for_dedup(item["text"])
        duplicate = False
        conflicts = []
        for index, previous in enumerate(combined_raw):
            box = previous["rect_pdf"]
            iou, cdist = _rect_iou_and_center_dist(item["rect_pdf"], box)
            # Different renderers may pad a native shape's visual appearance.
            # Within a single representation, keep nearby distinct boxes apart.
            mixed = item["source_kind"].startswith("flattened") and previous["source_kind"].startswith("pdf_annot")
            if mixed:
                diag = max(8.0, math.hypot(box[2] - box[0], box[3] - box[1]))
                if not (iou >= 0.45 or (cdist <= 0.35 * diag and iou >= 0.20)):
                    continue
            elif iou < 0.98:
                continue
            if label == normalized[index] or not label:
                duplicate = True
                break
            elif not normalized[index]:
                previous["text"] = item["text"]
                previous.pop("unparsed_or_empty_text", None)
                normalized[index] = label
                duplicate = True
                break
            elif mixed or not _independent_box_comments(previous["text"], item["text"]):
                conflicts.append(previous)
        if not duplicate:
            for previous in conflicts:
                previous["conflicting_markup"] = item["conflicting_markup"] = True
            combined_raw.append(item)
            normalized.append(label)

    markups: list[dict[str, Any]] = []
    for mk_raw in combined_raw:
        mk_entry: dict[str, Any] = {
            "id": f"RL-{next_seq + len(markups):02d}",
            "page": page_number,
            "source_kind": mk_raw["source_kind"],
            "rect_pdf": mk_raw["rect_pdf"],
            "text": mk_raw["text"],
        }
        if mk_raw.get("unparsed_or_empty_text"):
            mk_entry["unparsed_or_empty_text"] = True
        if mk_raw.get("conflicting_markup"):
            mk_entry["conflicting_markup"] = True
        markups.append(mk_entry)

    explicit_dxf_names = [
        m.strip()
        for m in re.findall(r"([A-Za-z0-9_\-\u4e00-\u9fff]+\.dxf)", page_text, flags=re.IGNORECASE)
        if m.strip()
    ]
    explicit_drawing_nos = [
        m.strip()
        for m in re.findall(r"图号\s*[:：]\s*([A-Za-z0-9_\-\u4e00-\u9fff]+)", page_text)
        if m.strip()
    ]
    return {
        "page": page_number,
        "page_box_pt": page_box,
        "pdf_frame_box_pt": pdf_frame_box,
        "drawn_frame_rects_pt": gfx["drawn_frame_rects_pt"],
        "non_red_bbox_pt": gfx["non_red_bbox_pt"],
        "has_raster_image": bool(gfx.get("has_raster_image")),
        "target_dxf_hint": target_dxf_hint,
        "explicit_dxf_names": list(dict.fromkeys(explicit_dxf_names)),
        "explicit_drawing_nos": list(dict.fromkeys(explicit_drawing_nos)),
        "markup_count": len(markups),
        "markups": markups,
    }


def extract_redline_markups_from_pdf(pdf_path: Path | str) -> dict[str, Any]:
    """Extract PDF `/Annots` markups and flattened red-stroke vector boxes + callout texts across all pages."""
    p_path = Path(pdf_path).expanduser().resolve(strict=True)
    reader = PdfReader(str(p_path))
    if not reader.pages:
        raise ValueError(f"PDF has no pages: {p_path}")

    pages_info: list[dict[str, Any]] = []
    all_markups: list[dict[str, Any]] = []
    for page_idx, page in enumerate(reader.pages):
        p_res = _extract_single_page_markups(
            page,
            page_number=page_idx + 1,
            next_seq=len(all_markups) + 1,
        )
        pages_info.append(p_res)
        all_markups.extend(p_res["markups"])

    return {
        "pdf_path": str(p_path),
        "page_count": len(pages_info),
        "pages": pages_info,
        "page_box_pt": pages_info[0]["page_box_pt"],
        "pdf_frame_box_pt": pages_info[0]["pdf_frame_box_pt"],
        "markup_count": len(all_markups),
        "markups": all_markups,
    }


def create_redline_pdf_from_dxf(
    dxf_path: Path | str,
    output_pdf_path: Path | str,
    markups: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Create a vector Redline PDF aligned to `dxf_path` with both visual red clouds/boxes and PDF `/Annots`.

    Each item in `markups` takes:
      - `bounds_cad`: `[xmin, ymin, xmax, ymax]` in DXF modelspace coordinates
      - `text`: Chinese/English review comment string (e.g. `'将此处通孔直径改为 Ø18'`)
      - `id`: optional comment ID (e.g. `'C-01'`)
    """
    src_dxf = Path(dxf_path).expanduser().resolve(strict=True)
    out_pdf = Path(output_pdf_path).expanduser().resolve()
    out_pdf.parent.mkdir(parents=True, exist_ok=True)

    doc = ezdxf.readfile(src_dxf)
    cx0, cy0, cx1, cy1 = _doc_extents_box(doc)
    cw, ch = max(1.0, cx1 - cx0), max(1.0, cy1 - cy0)

    # A3 landscape PDF page (1190.55 x 841.89 pt) with 24 pt margin
    page_w, page_h = 1190.55, 841.89
    margin = 24.0
    scale = min((page_w - 2 * margin) / cw, (page_h - 2 * margin) / ch)
    fx0 = 0.5 * (page_w - cw * scale)
    fy0 = 0.5 * (page_h - ch * scale)
    fx1 = fx0 + cw * scale
    fy1 = fy0 + ch * scale

    def _cad_to_pdf(x: float, y: float) -> tuple[float, float]:
        return fx0 + (x - cx0) * scale, fy0 + (y - cy0) * scale

    def _draw_entity_recursive(ent: Any, depth: int = 0) -> None:
        if depth > 12 or not getattr(ent, "is_alive", True):
            return
        dt = ent.dxftype()
        if dt == "LINE":
            p1 = _cad_to_pdf(float(ent.dxf.start.x), float(ent.dxf.start.y))
            p2 = _cad_to_pdf(float(ent.dxf.end.x), float(ent.dxf.end.y))
            c.line(p1[0], p1[1], p2[0], p2[1])
        elif dt == "CIRCLE":
            wcx, wcy = _circle_wcs_center_2d(ent)
            pc = _cad_to_pdf(wcx, wcy)
            c.circle(pc[0], pc[1], max(0.2, float(ent.dxf.radius) * scale), stroke=1, fill=0)
        elif dt == "ARC":
            wcx, wcy = _circle_wcs_center_2d(ent)
            pc = _cad_to_pdf(wcx, wcy)
            rp = max(0.2, float(ent.dxf.radius) * scale)
            sa = float(ent.dxf.start_angle)
            ea = float(ent.dxf.end_angle)
            try:
                ext_v = ent.dxf.get("extrusion", (0.0, 0.0, 1.0))
                if float(ext_v.z) < 0.0:
                    # Mirror across Y axis in WCS: angle theta -> (180 - theta)
                    sa, ea = (180.0 - ea) % 360.0, (180.0 - sa) % 360.0
            except Exception:
                pass
            ext_ang = (ea - sa) % 360.0
            if abs(ext_ang) < 1e-4:
                ext_ang = 360.0
            c.arc(pc[0] - rp, pc[1] - rp, pc[0] + rp, pc[1] + rp, startAng=sa, extent=ext_ang)
        elif dt == "LWPOLYLINE":
            rows = list(ent.get_points("xyb"))
            has_bulge = any(abs(float(r[2])) > 1e-6 for r in rows)
            if has_bulge:
                try:
                    for ve in ent.virtual_entities():
                        _draw_entity_recursive(ve, depth + 1)
                    return
                except Exception:
                    pass
            pts = [_cad_to_pdf(float(r[0]), float(r[1])) for r in rows]
            if len(pts) >= 2:
                p_obj = c.beginPath()
                p_obj.moveTo(pts[0][0], pts[0][1])
                for px_i, py_i in pts[1:]:
                    p_obj.lineTo(px_i, py_i)
                if ent.closed:
                    p_obj.close()
                c.drawPath(p_obj, stroke=1, fill=0)
        elif dt in {"TEXT", "ATTRIB"}:
            raw_s = str(ent.dxf.get("text", "") or "")
            norm_s = _normalize_pdf_text(raw_s, font_name, supported_cps)
            if norm_s.strip():
                ins = ent.dxf.get("align_point") if (ent.dxf.hasattr("align_point") and (int(ent.dxf.get("halign", 0)) or int(ent.dxf.get("valign", 0)))) else ent.dxf.insert
                tx_p, ty_p = _cad_to_pdf(float(ins.x), float(ins.y))
                ch_h = max(4.0, float(ent.dxf.get("height", 2.5) or 2.5) * scale)
                rot = float(ent.dxf.get("rotation", 0.0) or 0.0)
                c.saveState()
                c.setFillColorRGB(0.15, 0.15, 0.15)
                c.setFont(font_name, ch_h)
                c.translate(tx_p, ty_p)
                if abs(rot) > 1e-3:
                    c.rotate(rot)
                halign = int(ent.dxf.get("halign", 0) or 0)
                if halign in {1, 4}:
                    c.drawCentredString(0.0, 0.0, norm_s)
                elif halign == 2:
                    c.drawRightString(0.0, 0.0, norm_s)
                else:
                    c.drawString(0.0, 0.0, norm_s)
                c.restoreState()
        elif dt == "MTEXT":
            raw_ms = ent.plain_text() if hasattr(ent, "plain_text") else str(ent.text or "")
            norm_ms = _normalize_pdf_text(raw_ms, font_name, supported_cps)
            if norm_ms.strip():
                ins = ent.dxf.insert
                tx_p, ty_p = _cad_to_pdf(float(ins.x), float(ins.y))
                ch_h = max(4.0, float(ent.dxf.get("char_height", 2.5) or 2.5) * scale)
                rot = float(ent.get_rotation() if hasattr(ent, "get_rotation") else (ent.dxf.get("rotation", 0.0) or 0.0))
                c.saveState()
                c.setFillColorRGB(0.15, 0.15, 0.15)
                c.setFont(font_name, ch_h)
                c.translate(tx_p, ty_p)
                if abs(rot) > 1e-3:
                    c.rotate(rot)
                for idx_l, ln_s in enumerate(norm_ms.splitlines()):
                    if ln_s:
                        c.drawString(0.0, -idx_l * ch_h * 1.25, ln_s)
                c.restoreState()
        elif dt == "INSERT":
            for att in getattr(ent, "attribs", ()):
                _draw_entity_recursive(att, depth + 1)
            for cell in _iter_insert_cells(ent):
                try:
                    v_ents = list(cell.virtual_entities())
                except Exception:
                    v_ents = []
                for ve in v_ents:
                    _draw_entity_recursive(ve, depth + 1)
        elif dt in {"POLYLINE", "DIMENSION", "LEADER", "MULTILEADER", "HATCH"}:
            try:
                for ve in ent.virtual_entities():
                    _draw_entity_recursive(ve, depth + 1)
            except Exception:
                pass
        elif dt in {"ELLIPSE", "SPLINE"}:
            try:
                pts_f = [_cad_to_pdf(float(p.x), float(p.y)) for p in ent.flattening(max(0.2, 1.0 / max(scale, 1e-3)))]
                if len(pts_f) >= 2:
                    p_obj = c.beginPath()
                    p_obj.moveTo(pts_f[0][0], pts_f[0][1])
                    for px_i, py_i in pts_f[1:]:
                        p_obj.lineTo(px_i, py_i)
                    c.drawPath(p_obj, stroke=1, fill=0)
            except Exception:
                pass

    tmp_visual_pdf = out_pdf.with_suffix(".visual_tmp.pdf")
    font_name, supported_cps = _ensure_cid_font_info()
    c = canvas.Canvas(str(tmp_visual_pdf), pagesize=(page_w, page_h), invariant=1)
    c.setStrokeColorRGB(0.15, 0.15, 0.15)
    c.setFillColorRGB(0.15, 0.15, 0.15)
    c.setLineWidth(0.5)

    for ent in doc.modelspace():
        if not ent.is_alive:
            continue
        _draw_entity_recursive(ent, 0)

    annot_specs: list[tuple[list[float], str]] = []
    c.setStrokeColorRGB(0.92, 0.10, 0.10)
    c.setFillColorRGB(0.92, 0.10, 0.10)
    c.setLineWidth(1.6)
    c.setFont(font_name, 10.0)
    for idx, mk in enumerate(markups):
        bx0, by0, bx1, by1 = [float(v) for v in mk["bounds_cad"]]
        px0, py0 = _cad_to_pdf(bx0, by0)
        px1, py1 = _cad_to_pdf(bx1, by1)
        rx, ry = min(px0, px1), min(py0, py1)
        rw, rh = max(4.0, abs(px1 - px0)), max(4.0, abs(py1 - py0))
        c.rect(rx, ry, rw, rh, stroke=1, fill=0)
        txt = str(mk["text"]).strip()
        cid = str(mk.get("id") or f"RL-{idx + 1:02d}")
        c.drawString(rx, ry + rh + 4.0, _normalize_pdf_text(f"[{cid}] {txt}", font_name, supported_cps))
        annot_specs.append(([rx, ry, rx + rw, ry + rh], txt))

    c.showPage()
    c.save()

    # Attach machine-readable PDF `/Annots` (including exact sheet frame calibration anchor)
    reader = PdfReader(str(tmp_visual_pdf))
    writer = PdfWriter()
    page = reader.pages[0]
    annots_arr = ArrayObject()

    frame_annot = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Square"),
            NameObject("/NM"): TextStringObject("CAD_SKILL_SHEET_FRAME"),
            NameObject("/Rect"): ArrayObject([FloatObject(fx0), FloatObject(fy0), FloatObject(fx1), FloatObject(fy1)]),
            NameObject("/Contents"): TextStringObject(""),
        }
    )
    annots_arr.append(writer._add_object(frame_annot))

    for r_pdf, txt in annot_specs:
        mk_annot = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Annot"),
                NameObject("/Subtype"): NameObject("/Square"),
                NameObject("/Rect"): ArrayObject([FloatObject(v) for v in r_pdf]),
                NameObject("/C"): ArrayObject([FloatObject(0.92), FloatObject(0.10), FloatObject(0.10)]),
                NameObject("/Contents"): TextStringObject(txt),
            }
        )
        annots_arr.append(writer._add_object(mk_annot))

    page[NameObject("/Annots")] = annots_arr
    writer.add_page(page)
    with out_pdf.open("wb") as fh:
        writer.write(fh)
    tmp_visual_pdf.unlink(missing_ok=True)

    return {
        "pdf_path": str(out_pdf),
        "markup_count": len(annot_specs),
        "frame_rect_pt": [round(fx0, 2), round(fy0, 2), round(fx1, 2), round(fy1, 2)],
    }


def _find_entities_in_cad_box(
    doc: ezdxf.document.Drawing,
    box_cad: Sequence[float],
) -> list[Any]:
    bx0, by0, bx1, by1 = [float(v) for v in box_cad]
    matched: list[Any] = []
    for ent in doc.modelspace():
        if not ent.is_alive:
            continue
        layer_u = str(ent.dxf.get("layer", "")).upper()
        if layer_u in {"FRAME", "BORDER"}:
            continue
        try:
            eb = ez_bbox.extents([ent])
        except Exception:
            eb = None
        if eb is None or not eb.has_data:
            continue
        ex0, ey0, ex1, ey1 = float(eb.extmin.x), float(eb.extmin.y), float(eb.extmax.x), float(eb.extmax.y)
        # Overlap check
        if ex1 >= bx0 and ex0 <= bx1 and ey1 >= by0 and ey0 <= by1:
            matched.append(ent)
    return matched


def _searchable_entity_text_redline(ent: Any) -> str:
    dt = ent.dxftype()
    if dt == "TEXT":
        return str(ent.dxf.get("text", "") or "")
    if dt == "MTEXT":
        return ent.plain_text() if hasattr(ent, "plain_text") else str(ent.text or "")
    if dt == "INSERT":
        return " | ".join(str(a.dxf.get("text", "") or "") for a in getattr(ent, "attribs", ()))
    return ""


def _infer_ledger_checks_for_comment(
    text: str,
    candidates: Sequence[Any],
    *,
    doc: ezdxf.document.Drawing | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, Any]], list[str], bool]:
    """Return `(targets, machine_checks, manual_checks, is_auto_executable)`."""
    doc_units = int(getattr(doc, "units", 4) or 4) if doc is not None else 4
    circles = [
        e for e in candidates
        if e.dxftype() == "CIRCLE" and str(e.dxf.get("layer", "")).upper() not in {"CENTER", "DIM"}
    ]
    circle_inserts = [
        e for e in candidates
        if e.dxftype() == "INSERT" and bool(_iter_virtual_circles_recursive(e, doc=doc))
    ]
    texts = [
        e for e in candidates
        if e.dxftype() in {"TEXT", "MTEXT"}
        or (e.dxftype() == "INSERT" and len(list(getattr(e, "attribs", ()))) > 0)
    ]
    all_valid = circles or circle_inserts or texts or list(candidates)
    if not all_valid:
        return [], [], [f"人工复核区域批注：{text}"], False

    clean_t = (text or "").strip()
    if not clean_t:
        targets = [{"handle": str(all_valid[0].dxf.handle).upper()}]
        return targets, [], ["红线批注框缺少说明文字，待确认修改指令"], False

    cand_h_list = [str(e.dxf.handle).upper() for e in candidates]
    redline_ast = compile_redline_intent(clean_t, doc=doc, doc_units=doc_units, candidate_handles=cand_h_list)
    unit_ctx = redline_ast.unit_context
    if not redline_ast.affirmative_text:
        targets = [{"handle": str(all_valid[0].dxf.handle).upper()}]
        if any(r.reason in {"CONDITIONAL", "ADVISORY"} for r in redline_ast.rejected_clauses):
            return targets, [], [f"疑问/条件/不确定审图批注，待确认修改指令：{clean_t}"], False
        return targets, [], [f"否定/保留类审图批注，待人工复核：{clean_t}"], False

    clean_t = redline_ast.affirmative_text
    has_negation = False
    has_plural_quantifier = bool(
        re.search(r"(?:两|双|各|全部|所有|\d+\s*[-×xX个处]\s*(?:孔|圆|螺栓)|\bboth\b|\ball\b)", clean_t, re.IGNORECASE)
    )

    def _has_multiple_distinct_circles(c_list_chk: Sequence[Any]) -> bool:
        centers_u: list[tuple[float, float]] = []
        for c_e in c_list_chk:
            wx, wy = _circle_wcs_center_2d(c_e)
            if not any(math.hypot(wx - ox, wy - oy) <= 1.5 for ox, oy in centers_u):
                centers_u.append((wx, wy))
        return len(centers_u) > 1

    # 1. Hole diameter resize on direct CIRCLE or circle-bearing INSERT: e.g. "将Ø12孔改为Ø18" / "改为 Ø18" / "扩大 4mm"
    has_circle_kw = bool(
        re.search(r"(?:直径|孔径|圆孔|通孔|螺栓孔|安装孔|扩孔|\bdiameter\b|\bhole\b|[⌀∅ΦφØø]\s*\d)", clean_t, re.IGNORECASE)
    )
    m_old_to_new_d = re.search(
        rf"(?:原|旧|由|从|把|将|\bchange\b|\bresize\b)?\s*(?:直径|孔径|通孔|圆孔|螺栓孔|安装孔|孔|\bhole\b|\bdiameter\b|[⌀∅ΦφØø])?\s*[⌀∅ΦφØø]?\s*"
        rf"(?P<old>\d+(?:\.\d+)?)\s*(?P<old_unit>{_UNIT_TOKEN_PATTERN})?\s*的?\s*"
        rf"(?:通孔|圆孔|螺栓孔|安装孔|孔|圆|孔径|直径|\bhole\b|\bdiameter\b)?\s*(?:孔径|直径|\bdiameter\b)?\s*"
        rf"(?:(?:统一|全部|均|都|一律|同时)\s*)?(?:改为|改成|改到|设为|调整为|扩孔至|扩至|扩到|变成|改|->|→|=>|⇒|\bto\b)\s*"
        rf"[⌀∅ΦφØø]?\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?",
        clean_t,
        re.IGNORECASE,
    )
    m_abs_d = m_old_to_new_d
    if not m_abs_d:
        m_abs_d = re.search(
            rf"(?:(?:直径|孔径|\bdiameter\b|\bhole\b)\s*(?:改为|改成|改到|设为|调整为|扩孔至|扩至|扩到|变成|=|:|：|\bto\b)|"
            rf"(?:改为|改成|改到|设为|调整为|扩孔至|扩至|扩到|变成|\bresize\s+(?:hole\s+)?to\b|\bchange\s+(?:diameter\s+)?to\b)\s*(?:直径|孔径|\bdiameter\b)?)\s*"
            rf"[⌀∅ΦφØø]?\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?",
            clean_t,
            re.IGNORECASE,
        )
    if not m_abs_d and not re.search(r"(?:改为|改成|改到|设为|调整为|扩孔至|扩至|扩到|变成|->|→|=>|⇒|\bto\b)", clean_t, re.IGNORECASE):
        m_abs_d = re.search(
            rf"(?:直径|孔径|[⌀∅ΦφØø])\s*(?:=|:|：)?\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?",
            clean_t,
            re.IGNORECASE,
        )

    if m_abs_d and (circles or circle_inserts) and (has_circle_kw or not texts):
        if not m_old_to_new_d and re.search(r"(?:[⌀∅ΦφØø]|直径|孔径)\s*\d", clean_t[:m_abs_d.start()]):
            # A qualifier we do not parse must not erase an earlier source dimension.
            return [{"handle": str(all_valid[0].dxf.handle).upper()}], [], [
                f"批注声明原尺寸但未能确认其与目标尺寸的关系，待复核：{clean_t}"
            ], False
        new_r = 0.5 * unit_ctx.scale_to_model(float(m_abs_d.group("val")), m_abs_d.group("unit"))
        if m_old_to_new_d:
            # Use the same parse and units for both dimensions. An explicit old
            # diameter must never fall back to the smallest nearby hole.
            old_d = unit_ctx.scale_to_model(
                float(m_old_to_new_d.group("old")),
                m_old_to_new_d.group("old_unit") or m_old_to_new_d.group("unit"),
            )
            tol = max(0.15 * unit_ctx.to_model_scale, old_d * 0.02)

            def _matches_source(circle: Any) -> bool:
                return abs(2.0 * float(circle.dxf.radius) - old_d) <= tol

            circles = [c for c in circles if _matches_source(c)]
            circle_inserts = [
                ins for ins in circle_inserts
                if all(_matches_source(c) for c in _iter_virtual_circles_recursive(ins, doc=doc))
            ]
            if not circles and not circle_inserts:
                return [{"handle": str(all_valid[0].dxf.handle).upper()}], [], [
                    f"目标对象复核未通过：批注声明原尺寸 Ø{m_old_to_new_d.group('old')} 与候选图元实测尺寸不符，待确认：{clean_t}"
                ], False
        if circles:
            target_circles = circles
            if not m_old_to_new_d:
                min_r = min(float(c.dxf.radius) for c in circles)
                target_circles = [c for c in circles if abs(float(c.dxf.radius) - min_r) <= max(0.25, min_r * 0.15)]
            targets = [{"handle": str(c.dxf.handle).upper()} for c in target_circles]
            if _has_multiple_distinct_circles(target_circles) and not has_plural_quantifier:
                return targets, [], [f"红线批注框覆盖多个同规格候选孔位，目标位置待确认：{clean_t}"], False
            checks = [
                {
                    "type": "property",
                    "target": {"handle": str(c.dxf.handle).upper()},
                    "attribute": "radius",
                    "value": round(new_r, 6),
                }
                for c in target_circles
            ]
            return targets, checks, [], True
        target_ins = list(circle_inserts)
        targets = [{"handle": str(ins.dxf.handle).upper()} for ins in target_ins]
        if len(target_ins) > 1 and not has_plural_quantifier:
            return targets, [], [f"红线批注框覆盖多个块参照孔位，目标位置待确认：{clean_t}"], False
        # Under `single_instance` explosion, original INSERT is decomposed (`absent`) and new CIRCLE radius check is bound post-step
        checks = [
            {"type": "absent", "target": {"handle": str(ins.dxf.handle).upper()}}
            for ins in target_ins
        ]
        return targets, checks, [], True

    m_delta_d = re.search(
        rf"(?:扩大|加大|增加|扩孔)\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?",
        clean_t,
        re.IGNORECASE,
    )
    if m_delta_d and (circles or circle_inserts) and not re.search(r"移动|平移|移", clean_t):
        delta_model = unit_ctx.scale_to_model(float(m_delta_d.group("val")), m_delta_d.group("unit"))
        if circles:
            min_r = min(float(c.dxf.radius) for c in circles)
            target_circles = [c for c in circles if abs(float(c.dxf.radius) - min_r) <= max(0.25, min_r * 0.15)]
            targets = [{"handle": str(c.dxf.handle).upper()} for c in target_circles]
            if _has_multiple_distinct_circles(target_circles) and not has_plural_quantifier:
                return targets, [], [f"红线批注框覆盖多个同规格候选孔位，目标位置待确认：{clean_t}"], False
            new_r = min_r + 0.5 * delta_model
            checks = [
                {
                    "type": "property",
                    "target": {"handle": str(c.dxf.handle).upper()},
                    "attribute": "radius",
                    "value": round(new_r, 6),
                }
                for c in target_circles
            ]
            return targets, checks, [], True
        target_ins = list(circle_inserts)
        targets = [{"handle": str(ins.dxf.handle).upper()} for ins in target_ins]
        if len(target_ins) > 1 and not has_plural_quantifier:
            return targets, [], [f"红线批注框覆盖多个块参照孔位，目标位置待确认：{clean_t}"], False
        checks = [{"type": "absent", "target": {"handle": str(ins.dxf.handle).upper()}} for ins in target_ins]
        return targets, checks, [], True

    # 2. Delete entity: e.g. "删除此孔" / "去掉这个圆"
    if re.search(r"(?:删除|删掉|去掉|移除|\bdelete\b|\bremove\b)", clean_t, re.IGNORECASE) and not has_negation:
        primary = circles if circles else (circle_inserts if circle_inserts else list(candidates[:1]))
        targets = [{"handle": str(e.dxf.handle).upper()} for e in primary]
        checks = [{"type": "absent", "target": {"handle": str(e.dxf.handle).upper()}} for e in primary]
        return targets, checks, [], True

    # 3. Move / Translate entity: e.g. "往右移 15" / "向上平移 10" / "move right 15"
    m_move = re.search(
        rf"(?:往|向)?\s*(?P<dir>左|右|上|下|\bleft\b|\bright\b|\bup\b|\bdown\b)\s*(?:平移|移动|移|偏(?:移)?|\b(?:move|shift|translate|offset)\b)\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?",
        clean_t,
        re.IGNORECASE,
    ) or re.search(
        rf"(?:平移|移动|偏移|\b(?:move|shift|translate|offset)\b)\s*(?:往|向|to(?:\s+the)?)?\s*(?P<dir>左|右|上|下|\bleft\b|\bright\b|\bup\b|\bdown\b)\s*(?:by\s+)?(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?",
        clean_t,
        re.IGNORECASE,
    )
    if m_move and not has_negation:
        d_tok = m_move.group("dir").lower()
        dist = unit_ctx.scale_to_model(float(m_move.group("val")), m_move.group("unit"))
        dx = -dist if d_tok in {"左", "left"} else (dist if d_tok in {"右", "right"} else 0.0)
        dy = dist if d_tok in {"上", "up"} else (-dist if d_tok in {"下", "down"} else 0.0)
        mv_cands = [e for e in candidates if str(e.dxf.get("layer", "")).upper() not in {"FRAME", "BORDER"}]
        if mv_cands:
            targets = [{"handle": str(e.dxf.handle).upper()} for e in mv_cands]
            checks = []
            for e in mv_cands:
                eh = str(e.dxf.handle).upper()
                dt = e.dxftype()
                if dt in {"CIRCLE", "ARC"} and e.dxf.hasattr("center"):
                    cp = e.dxf.center
                    checks.append(
                        {
                            "type": "property",
                            "target": {"handle": eh},
                            "attribute": "center",
                            "value": [round(float(cp.x) + dx, 6), round(float(cp.y) + dy, 6), round(float(cp.z), 6)],
                        }
                    )
                elif dt == "LINE":
                    sp, ep = e.dxf.start, e.dxf.end
                    checks.append(
                        {
                            "type": "property",
                            "target": {"handle": eh},
                            "attribute": "start",
                            "value": [round(float(sp.x) + dx, 6), round(float(sp.y) + dy, 6), round(float(sp.z), 6)],
                        }
                    )
                    checks.append(
                        {
                            "type": "property",
                            "target": {"handle": eh},
                            "attribute": "end",
                            "value": [round(float(ep.x) + dx, 6), round(float(ep.y) + dy, 6), round(float(ep.z), 6)],
                        }
                    )
                elif dt in {"TEXT", "MTEXT", "INSERT"} and e.dxf.hasattr("insert"):
                    ip = e.dxf.insert
                    checks.append(
                        {
                            "type": "property",
                            "target": {"handle": eh},
                            "attribute": "insert",
                            "value": [round(float(ip.x) + dx, 6), round(float(ip.y) + dy, 6), round(float(ip.z), 6)],
                        }
                    )
                else:
                    checks.append({"type": "present", "target": {"handle": eh}, "entity_type": dt})
            return targets, checks, [], True

    # 4. Text / Material / Roughness / Block ATTRIB replacement: e.g. "把 调质处理 改成 正火处理", "材料改成 40Cr"
    if texts and not has_negation:
        m_ra = re.search(
            r"(?:粗糙度\s*(?:改成|改为|设为)?|(?:改成|改为|设为)\s*)Ra\s*(?P<ra>\d+(?:\.\d+)?)",
            clean_t,
            re.IGNORECASE,
        ) or re.search(r"粗糙度\s*(?:改成|改为|设为)?\s*(?P<ra>\d+(?:\.\d+)?)", clean_t)
        if m_ra:
            new_ra = f"Ra {m_ra.group('ra')}"
            ra_ents = [e for e in texts if "ra" in _searchable_entity_text_redline(e).lower()] or [texts[0]]
            targets = [{"handle": str(e.dxf.handle).upper()} for e in ra_ents]
            checks = [
                {
                    "type": "property",
                    "target": {"handle": str(e.dxf.handle).upper()},
                    "attribute": "text",
                    "value": new_ra,
                }
                for e in ra_ents
            ]
            return targets, checks, [], True

        m_pair = re.search(r"把\s*(?P<old>.+?)\s*(?:改成|改为|替换成|换成)\s*(?P<new>.+)$", clean_t)
        if m_pair:
            old_sub = m_pair.group("old").strip()
            new_sub = m_pair.group("new").strip()
            matched_t = [e for e in texts if old_sub in _searchable_entity_text_redline(e)]
            if matched_t:
                targets = [{"handle": str(e.dxf.handle).upper()} for e in matched_t]
                checks = []
                for e in matched_t:
                    eh = str(e.dxf.handle).upper()
                    dt = e.dxftype()
                    if dt == "TEXT":
                        exp_txt = str(e.dxf.get("text", "") or "").replace(old_sub, new_sub)
                    elif dt == "MTEXT":
                        exp_txt = str(e.text or "").replace(old_sub, new_sub)
                    else:
                        exp_txt = new_sub
                        for att in getattr(e, "attribs", ()):
                            cur_a = str(att.dxf.get("text", "") or "")
                            if old_sub in cur_a:
                                exp_txt = cur_a.replace(old_sub, new_sub)
                                break
                    checks.append(
                        {
                            "type": "property",
                            "target": {"handle": eh},
                            "attribute": "text",
                            "value": exp_txt,
                        }
                    )
                return targets, checks, [], True

        m_mat = re.search(r"(?:材料|材质)\s*(?:改成|改为|设为|换成)[:：]?\s*(?P<new>.+)$", clean_t)
        m_set_txt = re.search(
            r"(?:(?P<field>图号|图名|标题|比例|材料|材质|文字|文本|公差|基准)\s*(?:改成|改为|设为|换成)|(?:改为|改成))\s*[:：]?\s*(?P<new>[^，。]+)$",
            clean_t,
        )
        if m_mat or m_set_txt:
            new_val = (m_mat.group("new") if m_mat else m_set_txt.group("new")).strip()  # type: ignore[union-attr]
            if m_mat:
                mat_cands = [
                    e
                    for e in texts
                    if e.dxftype() == "INSERT"
                    or str(e.dxf.get("text", "") or "").strip() not in {"材料", "MATL", "图名", "TITLE"}
                ]
                t_ent = mat_cands[-1] if mat_cands else texts[0]
            else:
                ins_cands = [e for e in texts if e.dxftype() == "INSERT"]
                field_h = (m_set_txt.group("field") or "") if m_set_txt else ""
                t_ent = ins_cands[0] if (ins_cands and field_h) else texts[0]
            eh = str(t_ent.dxf.handle).upper()
            exp_val = (
                f"材料：{new_val}"
                if (t_ent.dxftype() == "TEXT" and "材料：" in str(t_ent.dxf.get("text", "") or ""))
                else new_val
            )
            return (
                [{"handle": eh}],
                [{"type": "property", "target": {"handle": eh}, "attribute": "text", "value": exp_val}],
                [],
                True,
            )

    # 5. Fallback: bind to primary entity in region as manual check if non-deterministic
    targets = [{"handle": str(all_valid[0].dxf.handle).upper()}]
    return targets, [], [f"人工复核审图意见：{text}"], False


def _render_closeout_reply_pdf(
    output_pdf: Path,
    *,
    source_dxf: Path,
    revised_dxf: Path,
    comment_report: Mapping[str, Any],
    execution_records: Sequence[Mapping[str, Any]],
) -> None:
    font_name, supported_cps = _ensure_cid_font_info()
    c = canvas.Canvas(str(output_pdf), pagesize=A4, invariant=1)
    w, h = A4
    y = h - 48.0
    c.setFont(font_name, 15.0)
    c.drawString(42.0, y, "CAD 审图红线批注自动改图与逐条销项回复单")
    y -= 24.0
    c.setFont(font_name, 9.5)
    c.drawString(42.0, y, f"原图文件: {source_dxf.name}  (SHA-256: {str(comment_report.get('before_sha256', ''))[:16]}...)")
    y -= 15.0
    c.drawString(42.0, y, f"修订文件: {revised_dxf.name}  (SHA-256: {str(comment_report.get('after_sha256', ''))[:16]}...)")
    y -= 15.0
    c.drawString(42.0, y, f"台账核验总状态: {comment_report.get('status')}")
    y -= 24.0

    exec_by_id = {str(r["id"]): r for r in execution_records}
    for item in comment_report.get("comments", []):
        if y < 95.0:
            c.showPage()
            y = h - 48.0
        cid = str(item["id"])
        ex = exec_by_id.get(cid, {})
        c.setStrokeColorRGB(0.75, 0.75, 0.75)
        c.line(42.0, y + 8.0, w - 42.0, y + 8.0)
        c.setFont(font_name, 10.5)
        c.drawString(42.0, y - 6.0, _normalize_pdf_text(f"[{cid}] 审查意见: {item['text']}", font_name, supported_cps))
        y -= 20.0
        c.setFont(font_name, 9.2)
        handles_s = ", ".join(t.get("handle", "") for t in item.get("targets", []))
        act_sum = _normalize_pdf_text(str(ex.get("action_summary", "人工复核项")), font_name, supported_cps)
        c.drawString(54.0, y, f"定位图元句柄: {handles_s}   |   自动改图动作: {act_sum}")
        y -= 15.0
        c.drawString(54.0, y, f"机器闭环核验结论: {item['status']}")
        y -= 22.0

    c.showPage()
    c.save()


def _collect_dxf_sheet_identifiers(dxf_file: Path, doc: ezdxf.document.Drawing) -> tuple[set[str], str]:
    tokens: set[str] = {dxf_file.name.lower(), dxf_file.stem.lower()}
    text_parts: list[str] = []
    for ent in doc.modelspace():
        if not ent.is_alive:
            continue
        dt = ent.dxftype()
        if dt == "TEXT":
            s = str(ent.dxf.get("text", "") or "").strip()
            if s:
                text_parts.append(s)
        elif dt == "MTEXT":
            s = str(ent.plain_text() if hasattr(ent, "plain_text") else ent.text).strip()
            if s:
                text_parts.append(s)
        elif dt == "INSERT" and hasattr(ent, "attribs"):
            for att in ent.attribs:
                tag_u = str(att.dxf.get("tag", "") or "").upper()
                val_s = str(att.dxf.get("text", "") or "").strip()
                if val_s:
                    text_parts.append(val_s)
                    if tag_u in {"DWGNO", "DRAWING_NO", "SHEET_NO", "图号"}:
                        tokens.add(val_s.lower())
    joined = "\n".join(text_parts)
    for m_no in re.findall(r"图号\s*[:：]\s*([A-Za-z0-9_\-\u4e00-\u9fff]+)", joined):
        if m_no.strip():
            tokens.add(m_no.strip().lower())
    return tokens, joined.lower()


def _resolve_page_target_dxf(
    page_info: Mapping[str, Any],
    *,
    candidate_dxfs: Sequence[Path],
    dxf_docs: Mapping[Path, ezdxf.document.Drawing],
    dxf_ident_map: Mapping[Path, tuple[set[str], str]],
    page_dxf_map_norm: Mapping[int, Path],
) -> tuple[Path | None, str, str | None]:
    page_no = int(page_info["page"])
    if page_no in page_dxf_map_norm:
        return page_dxf_map_norm[page_no], "explicit_page_map", None

    hint_raw = str(page_info.get("target_dxf_hint") or "").strip()
    if hint_raw:
        hint_l = Path(hint_raw).name.lower()
        hint_stem_l = Path(hint_raw).stem.lower()
        matches = [
            p
            for p in candidate_dxfs
            if p.name.lower() == hint_l or p.stem.lower() == hint_stem_l or hint_raw.lower() in dxf_ident_map[p][0]
        ]
        if len(matches) == 1:
            return matches[0], "target_dxf_annot", None
        if not matches:
            return None, "unmatched_target_dxf_annot", f"第 {page_no} 页标注目标图纸 {hint_raw!r} 不在候选图纸列表中"
        return None, "ambiguous_target_dxf_annot", f"第 {page_no} 页标注目标图纸 {hint_raw!r} 同时匹配多张候选图纸"

    exp_names = [str(x).lower() for x in (page_info.get("explicit_dxf_names") or [])]
    exp_nos = [str(x).lower() for x in (page_info.get("explicit_drawing_nos") or [])]
    if exp_names or exp_nos:
        matched_cands: list[Path] = []
        for cand in candidate_dxfs:
            toks, full_txt_l = dxf_ident_map[cand]
            name_hit = any(nm == cand.name.lower() or Path(nm).stem.lower() == cand.stem.lower() for nm in exp_names)
            no_hit = any(no in toks or no in full_txt_l or no == cand.stem.lower() for no in exp_nos)
            if name_hit or no_hit:
                matched_cands.append(cand)
        if len(matched_cands) == 1:
            return matched_cands[0], "matched_sheet_identifier", None
        if len(matched_cands) == 0:
            label_s = ", ".join([*exp_names, *exp_nos])
            return None, "unmatched_sheet_identifier", f"第 {page_no} 页图号/文件名 ({label_s}) 与所给图纸不匹配"
        return None, "ambiguous_sheet_identifier", f"第 {page_no} 页图号/文件名同时匹配 {len(matched_cands)} 张图纸"

    if len(candidate_dxfs) > 1:
        return (
            None,
            "ambiguous_multi_sheet_pending_confirmation",
            f"第 {page_no} 页缺少明确图号或文件名标识，无法在 {len(candidate_dxfs)} 张候选图纸间唯一关联",
        )

    only_dxf = candidate_dxfs[0]
    has_drawn_match = (
        _match_drawn_pdf_frame_to_dxf(
            page_info["page_box_pt"],
            page_info.get("drawn_frame_rects_pt") or (),
            dxf_docs[only_dxf],
            non_red_bbox_pt=page_info.get("non_red_bbox_pt"),
        )
        is not None
    )
    if page_info.get("pdf_frame_box_pt") is None and not has_drawn_match:
        pb = page_info["page_box_pt"]
        pw = max(1e-6, float(pb[2]) - float(pb[0]))
        ph = max(1e-6, float(pb[3]) - float(pb[1]))
        cx0, cy0, cx1, cy1 = _doc_extents_box(dxf_docs[only_dxf])
        cw = max(1e-6, cx1 - cx0)
        ch = max(1e-6, cy1 - cy0)
        pdf_ar = pw / ph
        cad_ar = cw / ch
        if abs(pdf_ar - cad_ar) / max(pdf_ar, cad_ar) > 0.35:
            return (
                None,
                "aspect_ratio_mismatch_pending_confirmation",
                f"第 {page_no} 页幅面宽高比 ({pdf_ar:.2f}) 与图纸 ({cad_ar:.2f}) 明显不符，图纸归属待确认",
            )
    return only_dxf, "single_target_dxf", None


def _verify_redline_step(
    before: ezdxf.document.Drawing,
    baseline: Path,
    target: Path,
    result: Mapping[str, Any],
    pre_handles_set: set[str],
    expected_sha256: str,
) -> tuple[ezdxf.document.Drawing, set[str], set[str]]:
    """Check one candidate against the pre-edit plan, independently of the mutation log."""
    from cad_skill_core.inspection.revision_scope import match_planned_additions, structural_changes

    handles = result.get("authorized_handles")
    plan = result.get("planned_additions")
    if not isinstance(handles, list) or not all(isinstance(h, str) and h.strip() for h in handles):
        raise ValueError("缺少有效的原图元授权清单 authorized_handles")
    if not isinstance(plan, list):
        raise ValueError("缺少有效的新增图元计划 planned_additions")
    permitted = {h.upper() for h in handles}
    if not permitted <= pre_handles_set:
        raise ValueError(f"授权句柄不在修订前的模型空间内：{sorted(permitted - pre_handles_set)}")
    if result.get("baseline_sha256") != expected_sha256 or sha256_file(baseline) != expected_sha256:
        raise ValueError("红线修订基线与上一步图纸不符 (baseline_sha256)")

    after = ezdxf.readfile(target)
    added, differences = match_planned_additions(before, after, plan)
    if differences:
        raise ValueError(f"重读后新增图元与计划不符：{differences}")
    unexpected = compare_untouched(snapshot_modelspace(before), snapshot_modelspace(after), permitted | added, 1e-4)
    if unexpected:
        raise ValueError(f"重读后检测到未经授权的模型空间变更：{unexpected}")
    changes = structural_changes(
        before, after, baseline, target, tolerance=1e-4, permitted_additions=added, permitted_changes=permitted,
    )
    if changes:
        raise ValueError(f"重读后检测到未经授权的图纸结构变更：{changes}")
    if result.get("new_sha256") != sha256_file(target):
        raise ValueError("红线修订结果与候选图纸不符 (new_sha256)")
    return after, permitted, added


def _verify_revised_dxf_and_neighbors(
    before_doc: ezdxf.document.Drawing,
    final_dxf_path: Path,
    *,
    approved_mutated_handles: set[str],
    approved_added_handles: set[str],
    non_move_resized_circle_handles: set[str],
) -> dict[str, Any]:
    """Independently re-read `final_dxf_path` and verify both target geometry and untouched neighbor entities."""
    after_doc = ezdxf.readfile(final_dxf_path)
    before_snap = {k.upper(): v for k, v in snapshot_modelspace(before_doc).items()}
    after_snap = {k.upper(): v for k, v in snapshot_modelspace(after_doc).items()}

    before_circles: dict[str, tuple[tuple[float, float], float]] = {
        str(e.dxf.handle).upper(): (_circle_wcs_center_2d(e), float(e.dxf.radius))
        for e in before_doc.modelspace()
        if e.is_alive and e.dxftype() == "CIRCLE"
    }
    after_circles: dict[str, tuple[tuple[float, float], float]] = {
        str(e.dxf.handle).upper(): (_circle_wcs_center_2d(e), float(e.dxf.radius))
        for e in after_doc.modelspace()
        if e.is_alive and e.dxftype() == "CIRCLE"
    }

    violations: list[dict[str, Any]] = []
    verified_neighbors: list[str] = []
    untouched_expected = sorted(h for h in before_snap if h not in approved_mutated_handles)

    for h in untouched_expected:
        if h not in after_snap:
            violations.append({"code": "UNTOUCHED_ENTITY_DELETED", "handle": h})
            continue
        if not values_close(before_snap[h], after_snap[h], 1e-4):
            violations.append({"code": "UNTOUCHED_ENTITY_MUTATED", "handle": h})
            continue
        if h in before_circles:
            if h not in after_circles:
                violations.append({"code": "NEIGHBOR_CIRCLE_MISSING", "handle": h})
                continue
            (bx, by), br = before_circles[h]
            (ax, ay), ar = after_circles[h]
            if math.hypot(ax - bx, ay - by) > 1e-4 or abs(ar - br) > 1e-4:
                violations.append(
                    {
                        "code": "NEIGHBOR_CIRCLE_GEOMETRY_DRIFT",
                        "handle": h,
                        "before": {"center": [bx, by], "radius": br},
                        "after": {"center": [ax, ay], "radius": ar},
                    }
                )
                continue
            verified_neighbors.append(h)

    # Verify resized circles kept their exact WCS center (preventing shifted-hole collateral edits)
    for ch in sorted(non_move_resized_circle_handles):
        if ch in before_circles and ch in after_circles:
            (bx, by), _ = before_circles[ch]
            (ax, ay), _ = after_circles[ch]
            if math.hypot(ax - bx, ay - by) > 1e-3:
                violations.append(
                    {
                        "code": "TARGET_CIRCLE_CENTER_SHIFTED",
                        "handle": ch,
                        "before_center": [bx, by],
                        "after_center": [ax, ay],
                    }
                )

    unexpected_added = sorted((set(after_snap) - set(before_snap)) - approved_added_handles)
    for uh in unexpected_added:
        violations.append({"code": "UNEXPECTED_ENTITY_ADDED", "handle": uh})

    return {
        "passed": len(violations) == 0,
        "verified_target_handles": sorted(approved_mutated_handles),
        "verified_unchanged_neighbor_handles": verified_neighbors,
        "unchanged_entity_count": len(untouched_expected) - sum(
            1 for v in violations if v["code"] in {"UNTOUCHED_ENTITY_DELETED", "UNTOUCHED_ENTITY_MUTATED"}
        ),
        "violations": violations,
    }


def run_redline_pdf_to_closeout(
    dxf_path: Path | str,
    redline_pdf_path: Path | str,
    output_dir: Path | str,
    *,
    auto_execute: bool = True,
    dxf_paths: Sequence[Path | str] | None = None,
    page_dxf_map: Mapping[int | str, Path | str] | None = None,
    pdf_frame_box: Sequence[float] | None = None,
    cad_frame_box: Sequence[float] | None = None,
    calibration_points: Sequence[Any] | None = None,
    page_calibrations: Mapping[int | str, Mapping[str, Any]] | None = None,
    transform_model: str = "auto",
    step_callback: Callable[[dict[str, Any]], None] | None = None,
    cancel_token: CancellationToken | threading.Event | Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Execute end-to-end Redline PDF ingestion -> per-page DXF association -> CommentLedger -> surgical revision -> closeout reply."""
    src_dxf = Path(dxf_path).expanduser().resolve(strict=True)
    src_pdf = Path(redline_pdf_path).expanduser().resolve(strict=True)
    out_root = Path(output_dir).expanduser().resolve()

    def _abort_if_cancelled(working_copy: Path | None = None) -> None:
        if _is_cancel_signaled(cancel_token):
            # A peer may have published files during processing. Never remove a shared tree.
            if working_copy is not None:
                working_copy.unlink(missing_ok=True)
            raise RedlineCancelledError("Redline closeout cancelled at cooperative boundary")

    _abort_if_cancelled()
    out_root.mkdir(parents=True, exist_ok=True)

    candidate_dxfs: list[Path] = [src_dxf]
    for extra_p in dxf_paths or ():
        rp = Path(extra_p).expanduser().resolve(strict=True)
        if rp not in candidate_dxfs:
            candidate_dxfs.append(rp)

    page_dxf_map_norm: dict[int, Path] = {}
    for k_pg, v_p in (page_dxf_map or {}).items():
        rp = Path(v_p).expanduser().resolve(strict=True)
        page_dxf_map_norm[int(k_pg)] = rp
        if rp not in candidate_dxfs:
            candidate_dxfs.append(rp)

    page_cal_norm: dict[int, Mapping[str, Any]] = {
        int(k_pg): v_cal for k_pg, v_cal in (page_calibrations or {}).items()
    }

    dxf_docs: dict[Path, ezdxf.document.Drawing] = {p: ezdxf.readfile(p) for p in candidate_dxfs}
    dxf_shas: dict[Path, str] = {p: sha256_file(p) for p in candidate_dxfs}
    dxf_ident_map: dict[Path, tuple[set[str], str]] = {
        p: _collect_dxf_sheet_identifiers(p, dxf_docs[p]) for p in candidate_dxfs
    }

    extracted = extract_redline_markups_from_pdf(src_pdf)
    total_pdf_markup_count = int(extracted["markup_count"])
    if total_pdf_markup_count == 0:
        raise ValueError(f"no redline markups found in PDF: {src_pdf}")

    comments_by_dxf: dict[Path, list[dict[str, Any]]] = {p: [] for p in candidate_dxfs}
    exec_plan_by_dxf: dict[Path, list[dict[str, Any]]] = {p: [] for p in candidate_dxfs}
    pending_conf_meta_by_id: dict[str, dict[str, str]] = {}
    page_associations: list[dict[str, Any]] = []
    pending_pages: list[dict[str, Any]] = []
    unattached_pending_markups: list[dict[str, Any]] = []
    has_pending_confirmation = False

    def _fallback_anchor_entity(d_obj: ezdxf.document.Drawing) -> Any | None:
        return next(
            (e for e in d_obj.modelspace() if e.is_alive and str(e.dxf.get("layer", "")).upper() != "FRAME"),
            next((e for e in d_obj.modelspace() if e.is_alive), None),
        )

    for p_info in extracted["pages"]:
        p_no = int(p_info["page"])
        p_markups = list(p_info["markups"])
        if not p_markups:
            page_associations.append(
                {
                    "page": p_no,
                    "markup_count": 0,
                    "target_dxf": None,
                    "association_status": "empty_page_no_markups",
                    "registration_confidence": None,
                    "pending_confirmation": False,
                }
            )
            continue

        has_explicit_cal_for_page = (
            p_no in page_cal_norm or pdf_frame_box is not None or calibration_points is not None
        )
        if has_explicit_cal_for_page and p_no not in page_dxf_map_norm and len(candidate_dxfs) == 1:
            target_dxf, assoc_status, pending_reason = candidate_dxfs[0], "explicit_calibration_single_dxf", None
        else:
            target_dxf, assoc_status, pending_reason = _resolve_page_target_dxf(
                p_info,
                candidate_dxfs=candidate_dxfs,
                dxf_docs=dxf_docs,
                dxf_ident_map=dxf_ident_map,
                page_dxf_map_norm=page_dxf_map_norm,
            )

        if target_dxf is None:
            pending_rec = {
                "page": p_no,
                "markup_count": len(p_markups),
                "markup_ids": [m["id"] for m in p_markups],
                "association_status": assoc_status,
                "reason": pending_reason or f"第 {p_no} 页对应图纸待确认",
            }
            pending_pages.append(pending_rec)
            page_associations.append(
                {
                    "page": p_no,
                    "markup_count": len(p_markups),
                    "target_dxf": None,
                    "association_status": assoc_status,
                    "registration_confidence": None,
                    "pending_confirmation": True,
                    "reason": pending_rec["reason"],
                }
            )
            fb_primary = _fallback_anchor_entity(dxf_docs[src_dxf])
            for mk in p_markups:
                mk_txt_disp = mk["text"] or "[无文字红框批注]"
                if fb_primary is not None:
                    fh = str(fb_primary.dxf.handle).upper()
                    comments_by_dxf[src_dxf].append(
                        {
                            "id": mk["id"],
                            "text": f"[第{p_no}页图纸归属待确认] {mk_txt_disp}",
                            "source": {
                                "pdf": src_pdf.name,
                                "page": p_no,
                                "markup_kind": mk["source_kind"],
                                "rect_pdf": [round(v, 2) for v in mk["rect_pdf"]],
                                "target_dxf": None,
                                "association_status": assoc_status,
                            },
                            "targets": [{"handle": fh}],
                            "checks": [],
                            "manual_checks": [f"待确认第 {p_no} 页对应图纸（{pending_rec['reason']}）后再执行批注：{mk_txt_disp}"],
                        }
                    )
                    exec_plan_by_dxf[src_dxf].append(
                        {
                            "id": mk["id"],
                            "page": p_no,
                            "text": mk_txt_disp,
                            "bounds": None,
                            "candidate_handles": [fh],
                            "auto_executable": False,
                            "pending_reason": pending_rec["reason"],
                        }
                    )
                else:
                    unattached_pending_markups.append({"page": p_no, **mk, "reason": pending_rec["reason"]})
            continue

        t_doc = dxf_docs[target_dxf]
        p_cal = page_cal_norm.get(p_no, {})
        eff_cal_pts = p_cal.get("calibration_points", calibration_points)
        eff_pdf_fb = p_cal.get("pdf_frame_box", pdf_frame_box)
        eff_cad_fb = p_cal.get("cad_frame_box", cad_frame_box)
        eff_tf_model = str(p_cal.get("transform_model", transform_model) or "auto")
        if eff_cal_pts is not None or eff_pdf_fb is not None:
            tf = register_pdf_to_dxf_transform(
                p_info["page_box_pt"],
                t_doc,
                pdf_frame_box=eff_pdf_fb,
                cad_frame_box=eff_cad_fb,
                calibration_points=eff_cal_pts,
                registration_source="explicit_calibration",
                transform_model=eff_tf_model,
            )
        elif p_info.get("pdf_frame_box_pt") is not None:
            tf = register_pdf_to_dxf_transform(
                p_info["page_box_pt"],
                t_doc,
                pdf_frame_box=p_info["pdf_frame_box_pt"],
                registration_source="exact_metadata",
            )
        else:
            tf = register_pdf_to_dxf_transform(
                p_info["page_box_pt"],
                t_doc,
                drawn_frame_rects_pt=p_info.get("drawn_frame_rects_pt"),
                non_red_bbox_pt=p_info.get("non_red_bbox_pt"),
            )
            if (
                tf.get("registration_confidence") == "uncalibrated_page_fallback"
                and p_info.get("non_red_bbox_pt") is None
                and not p_info.get("drawn_frame_rects_pt")
                and not p_info.get("has_raster_image")
            ):
                cad_frames_1to1 = _extract_dxf_candidate_frames(t_doc)
                if cad_frames_1to1:
                    cf0 = cad_frames_1to1[0]
                    ins_u = int(t_doc.header.get("$INSUNITS", 0) or getattr(t_doc, "units", 4) or 4)
                    u_mm = {1: 25.4, 2: 304.8, 4: 1.0, 5: 10.0, 6: 1000.0}.get(ins_u, 1.0)
                    pg_box = p_info["page_box_pt"]
                    pg_w_mm = (float(pg_box[2]) - float(pg_box[0])) * (25.4 / 72.0)
                    pg_h_mm = (float(pg_box[3]) - float(pg_box[1])) * (25.4 / 72.0)
                    cf_w_mm = (cf0[2] - cf0[0]) * u_mm
                    cf_h_mm = (cf0[3] - cf0[1]) * u_mm
                    pg_ar_1to1 = max(1e-6, pg_w_mm) / max(1e-6, pg_h_mm)
                    if _count_disjoint_matching_dxf_frames(cad_frames_1to1, pg_ar_1to1) >= 2:
                        tf["registration_confidence"] = "ambiguous_multisheet_dxf_frames"
                    elif (
                        abs(cf0[0] * u_mm) <= 0.5
                        and abs(cf0[1] * u_mm) <= 0.5
                        and abs(pg_w_mm - cf_w_mm) <= 0.5
                        and abs(pg_h_mm - cf_h_mm) <= 0.5
                    ):
                        tf = register_pdf_to_dxf_transform(
                            pg_box,
                            t_doc,
                            pdf_frame_box=pg_box,
                            cad_frame_box=cf0,
                            registration_source="exact_metadata",
                        )
                        tf["registration_confidence"] = "exact_1to1_sheet_overlay"

        reg_conf = str(tf.get("registration_confidence") or "uncalibrated_page_fallback")
        uncalibrated_page = reg_conf in {"uncalibrated_page_fallback", "ambiguous_multisheet_dxf_frames"}
        if uncalibrated_page:
            has_pending_confirmation = True
            pending_pages.append(
                {
                    "page": p_no,
                    "markup_count": len(p_markups),
                    "markup_ids": [m["id"] for m in p_markups],
                    "association_status": "uncalibrated_pdf_registration",
                    "registration_confidence": reg_conf,
                    "reason": "uncalibrated_pdf_registration",
                }
            )

        page_unmatched_markups = 0
        for mk in p_markups:
            cad_box = _map_pdf_rect_to_cad(mk["rect_pdf"], tf)
            min_cad_dim = min(float(tf["cad_size"][0]), float(tf["cad_size"][1]))
            pad_cad = min(1.5, max(0.02, 0.03 * min_cad_dim)) if min_cad_dim < 50.0 else 1.5
            padded_box = [cad_box[0] - pad_cad, cad_box[1] - pad_cad, cad_box[2] + pad_cad, cad_box[3] + pad_cad]
            raw_mk_txt = str(mk.get("text") or "").strip()
            disp_mk_txt = raw_mk_txt or "[无文字红框批注]"

            if uncalibrated_page:
                cands = _find_entities_in_cad_box(t_doc, padded_box)
                targets = [{"handle": str(cands[0].dxf.handle).upper()}] if cands else []
                checks = []
                manual_checks = [
                    f"外部 PDF 缺少图框或校准锚点（uncalibrated_pdf_registration），待确认比例与偏移后再执行：{disp_mk_txt}"
                ]
                auto_ok = False
                item_pending_reason = "uncalibrated_pdf_registration"
                pending_conf_meta_by_id[mk["id"]] = {
                    "status": "pending_confirmation",
                    "reason": "uncalibrated_pdf_registration",
                }
            else:
                cands = _filter_entities_in_registered_pdf_rect(
                    _find_entities_in_cad_box(t_doc, padded_box),
                    mk["rect_pdf"],
                    tf,
                    pad_cad,
                )
                targets, checks, manual_checks, auto_ok = _infer_ledger_checks_for_comment(raw_mk_txt, cands, doc=t_doc)
                item_pending_reason = ""
                if mk.get("conflicting_markup"):
                    checks = []
                    auto_ok = False
                    item_pending_reason = "conflicting_markup_text"
                    manual_checks = ["同一区域的审图意见不一致，待确认后再修改"]
                elif mk.get("unparsed_or_empty_text") or not raw_mk_txt:
                    checks = []
                    auto_ok = False
                    item_pending_reason = "unparsed_or_empty_markup_text"
                    manual_checks = ["红线批注框缺少可解析文字，待设计师确认修改指令"]
                elif not cands:
                    page_unmatched_markups += 1
                    manual_checks = [
                        f"第 {p_no} 页批注区域在 {target_dxf.name} 中未匹配到图元（图纸归属或坐标范围待确认）：{disp_mk_txt}"
                    ]
                    checks = []
                    auto_ok = False
                    item_pending_reason = "empty_target_region"
                elif not auto_ok:
                    joined_mc = " ".join(manual_checks)
                    if "批注声明原尺寸" in joined_mc:
                        item_pending_reason = "target_entity_source_spec_mismatch"
                    elif "目标位置待确认" in joined_mc:
                        item_pending_reason = "ambiguous_target_position"
                    elif "疑问/不确定" in joined_mc:
                        item_pending_reason = "question_or_uncertain_markup"
                    else:
                        item_pending_reason = "non_deterministic_markup_instruction"

                if not auto_ok:
                    has_pending_confirmation = True
                    pending_conf_meta_by_id[mk["id"]] = {
                        "status": "pending_confirmation",
                        "reason": item_pending_reason or "pending_confirmation",
                    }

            used_fallback_anchor = False
            if not targets:
                fallback_ent = _fallback_anchor_entity(t_doc)
                if fallback_ent is None:
                    unattached_pending_markups.append(
                        {"page": p_no, **mk, "reason": f"{target_dxf.name} 无可用图元句柄"}
                    )
                    continue
                targets = [{"handle": str(fallback_ent.dxf.handle).upper()}]
                used_fallback_anchor = True
            c_entry: dict[str, Any] = {
                "id": mk["id"],
                "text": disp_mk_txt,
                "source": {
                    "pdf": src_pdf.name,
                    "page": p_no,
                    "target_dxf": target_dxf.name,
                    "association_status": assoc_status,
                    "registration_confidence": reg_conf,
                    "markup_kind": mk["source_kind"],
                    "rect_pdf": [round(v, 2) for v in mk["rect_pdf"]],
                    **({"fallback_anchor_only": True} if used_fallback_anchor else {}),
                },
                "targets": targets,
                "checks": checks,
                "manual_checks": manual_checks,
                "bounds": padded_box,
            }
            comments_by_dxf[target_dxf].append(c_entry)
            exec_plan_by_dxf[target_dxf].append(
                {
                    "id": mk["id"],
                    "page": p_no,
                    "text": disp_mk_txt,
                    "bounds": padded_box,
                    "rect_pdf": list(mk["rect_pdf"]),
                    "pad_cad": pad_cad,
                    "tf": tf,
                    "candidate_handles": [] if used_fallback_anchor else [t["handle"] for t in targets],
                    "auto_executable": auto_ok,
                    "registration_confidence": reg_conf,
                    "pending_reason": item_pending_reason if not auto_ok else None,
                }
            )

        is_page_pending = (
            uncalibrated_page
            or (page_unmatched_markups == len(p_markups) and p_no > 1 and assoc_status == "single_target_dxf")
        )
        if not uncalibrated_page and is_page_pending:
            pending_pages.append(
                {
                    "page": p_no,
                    "markup_count": len(p_markups),
                    "markup_ids": [m["id"] for m in p_markups],
                    "association_status": "unmatched_entities_pending_confirmation",
                    "registration_confidence": reg_conf,
                    "reason": f"第 {p_no} 页全部批注区域在 {target_dxf.name} 内均无匹配图元，对应图纸待确认",
                }
            )
        page_associations.append(
            {
                "page": p_no,
                "markup_count": len(p_markups),
                "target_dxf": target_dxf.name,
                "association_status": assoc_status,
                "registration_confidence": reg_conf,
                "registration_mode": tf.get("registration_mode"),
                "rotation_deg": tf.get("rotation_deg"),
                "has_raster_image": bool(p_info.get("has_raster_image", False)),
                "pdf_frame_box_pt": tf.get("pdf_frame_box"),
                "cad_frame_box": tf.get("cad_frame_box"),
                "pending_confirmation": bool(is_page_pending),
            }
        )

    registered_markup_count = (
        sum(len(v) for v in comments_by_dxf.values()) + len(unattached_pending_markups)
    )

    sheet_results: list[dict[str, Any]] = []
    all_execution_records: list[dict[str, Any]] = []
    primary_result: dict[str, Any] | None = None

    active_dxfs = [p for p in candidate_dxfs if comments_by_dxf[p] or p == src_dxf]
    # Check every sheet before writing the first one. Ledger hash verification
    # happens after the copy, too late to protect a source named "drawing.dxf".
    inputs = [*candidate_dxfs, src_pdf]
    reply_pdf = out_root / "redline-closeout-reply.pdf"
    output_paths = [reply_pdf]
    sheet_paths: dict[Path, tuple[Path, Path]] = {}
    for idx_dxf, cur_src_dxf in enumerate(active_dxfs):
        sheet_sub = out_root if cur_src_dxf == src_dxf else out_root / f"sheet_{idx_dxf + 1:02d}_{cur_src_dxf.stem}"
        final_dxf = out_root / ("drawing.dxf" if cur_src_dxf == src_dxf else cur_src_dxf.name)
        sheet_paths[cur_src_dxf] = sheet_sub, final_dxf
        output_paths.extend((
            final_dxf, sheet_sub / "working_baseline.dxf", sheet_sub / "initial-comment-ledger.json",
            sheet_sub / "comment-ledger.json", sheet_sub / "comment-report.json",
        ))
        # A previous run's intermediate drawing can itself be the new input.
        # A step or review directory must never be reused.
        owned_dirs = [sheet_sub / "comment_review"]
        if auto_execute:
            for step_no, planned in enumerate(exec_plan_by_dxf[cur_src_dxf], 1):
                if planned["auto_executable"]:
                    step = sheet_sub / f"step_{step_no:02d}_{planned['id']}"
                    owned_dirs.append(step)
                    output_paths.append(step / "revised.dxf")
        for directory in owned_dirs:
            if any(p.is_relative_to(directory.resolve()) for p in inputs):
                raise ValueError(f"Redline output directory contains an input file: {directory}")
        output_paths.extend(owned_dirs)
    if len({p.resolve() for p in output_paths}) != len(output_paths):
        raise ValueError("Redline output paths collide; use distinct drawing names")
    for dest in output_paths:
        if dest.exists() and any(dest.samefile(src) for src in inputs):
            raise ValueError(f"Redline output would overwrite an input file; use a separate output directory: {dest}")
        if os.path.lexists(dest):
            raise ValueError(f"红线修订目标已存在，请使用新的输出目录：{dest}")

    for cur_src_dxf, (sheet_sub, final_dxf) in sheet_paths.items():
        _abort_if_cancelled()
        doc_cur = dxf_docs[cur_src_dxf]
        sha_cur = dxf_shas[cur_src_dxf]
        inv_unit = next((k for k, v in UNITS.items() if v == doc_cur.units), "mm")
        c_list = comments_by_dxf[cur_src_dxf]
        e_plan = exec_plan_by_dxf[cur_src_dxf]

        sheet_sub.mkdir(parents=True, exist_ok=True)

        ledger_dict: dict[str, Any] = {
            "schema": "cad-comment-ledger/v1",
            "drawing_sha256": sha_cur,
            "units": inv_unit,
            "tolerance": 1e-3,
            "padding": 6.0,
            "comments": c_list,
        }
        if c_list:
            validate_ledger(ledger_dict, sha_cur, doc_cur)

        initial_ledger_path = sheet_sub / "initial-comment-ledger.json"
        # Exclusive creation also separates concurrent jobs that both passed preflight.
        with initial_ledger_path.open("x", encoding="utf-8") as ledger_file:
            json.dump(ledger_dict, ledger_file, ensure_ascii=False, indent=2)

        working_dxf = sheet_sub / "working_baseline.dxf"
        with cur_src_dxf.open("rb") as source, working_dxf.open("xb") as working:
            shutil.copyfileobj(source, working)
        if sha256_file(working_dxf) != sha_cur:
            raise ValueError("红线修订基线已变化 (baseline_sha256)")
        current_dxf = working_dxf
        current_sha = sha_cur
        exec_records_sheet: list[dict[str, Any]] = []
        approved_mutated_handles: set[str] = set()
        approved_added_handles: set[str] = set()
        non_move_resized_circles: set[str] = set()

        if auto_execute:
            for step_idx, item in enumerate(e_plan):
                _abort_if_cancelled(working_dxf)
                if item["auto_executable"]:
                    # Another page can address the same hole. Revalidate the
                    # approved handles and source dimensions against the live DXF.
                    cur_step_doc = ezdxf.readfile(current_dxf)
                    live_cands = _filter_entities_in_registered_pdf_rect(
                        _find_entities_in_cad_box(cur_step_doc, item["bounds"]),
                        item.get("rect_pdf"),
                        item.get("tf"),
                        float(item.get("pad_cad", 1.5)),
                    )
                    live_targets, _, live_manual, live_ok = _infer_ledger_checks_for_comment(
                        item["text"], live_cands, doc=cur_step_doc,
                    )
                    step_handles = [t["handle"] for t in live_targets]
                    if not live_ok or set(step_handles) != set(item["candidate_handles"]):
                        item["auto_executable"] = False
                        item["pending_reason"] = "target_changed_since_registration"
                        has_pending_confirmation = True
                        pending_conf_meta_by_id[item["id"]] = {
                            "status": "pending_confirmation",
                            "reason": item["pending_reason"],
                        }
                        comment = c_list[step_idx]
                        comment["checks"] = []
                        comment["manual_checks"] = live_manual or ["前序修改已改变红框内的目标，待复核后再执行"]
                        initial_ledger_path.write_text(json.dumps(ledger_dict, ensure_ascii=False, indent=2), encoding="utf-8")
                if not item["auto_executable"]:
                    p_meta = pending_conf_meta_by_id.get(item["id"])
                    skip_ast = compile_redline_intent(
                        str(item.get("text") or ""),
                        doc=doc_cur,
                        candidate_handles=item.get("candidate_handles") or (),
                    )
                    skip_rec = {
                        "id": item["id"],
                        "page": item["page"],
                        "target_dxf": cur_src_dxf.name,
                        "executed": False,
                        "status": p_meta["status"] if p_meta else "pending_manual_review",
                        "reason": p_meta["reason"] if p_meta else item.get("pending_reason"),
                        "action_summary": item.get("pending_reason") or "保留人工复核（未触发自动几何修改）",
                        "intent_ast": skip_ast.model_dump(mode="json"),
                    }
                    exec_records_sheet.append(skip_rec)
                    if step_callback is not None:
                        step_callback(
                            {
                                "step_index": step_idx + 1,
                                "total_steps": len(e_plan),
                                "record": skip_rec,
                                "before_dxf": str(current_dxf),
                                "after_dxf": str(current_dxf),
                                "target_dxf": cur_src_dxf.name,
                            }
                        )
                    continue
                step_dir = sheet_sub / f"step_{step_idx + 1:02d}_{item['id']}"
                prev_step_dxf = current_dxf
                by_h_step = {str(e.dxf.handle).upper(): e for e in cur_step_doc.modelspace() if e.is_alive}
                eff_step_box = list(item["bounds"])
                # When non-INSERT entities (e.g. long TEXT/MTEXT or LINE being translated) slightly extend past a tight
                # redline box, expand `region_box` to cover the resolved target handles so OutsideRegionGeometryPreservedCheck aligns
                if step_handles and all(by_h_step.get(sh) is not None and by_h_step[sh].dxftype() != "INSERT" for sh in step_handles):
                    try:
                        ext_t = ez_bbox.extents([by_h_step[sh] for sh in step_handles if sh in by_h_step])
                        if ext_t.has_data:
                            eff_step_box = [
                                min(eff_step_box[0], float(ext_t.extmin.x) - 0.5),
                                min(eff_step_box[1], float(ext_t.extmin.y) - 0.5),
                                max(eff_step_box[2], float(ext_t.extmax.x) + 0.5),
                                max(eff_step_box[3], float(ext_t.extmax.y) + 0.5),
                            ]
                    except Exception:
                        pass

                # Support relative hole enlargement ("扩大 4mm") by resolving target nominal diameter in mm when applicable
                approved_diam_mm: float | None = None
                m_rel_d = re.search(
                    rf"(?:扩大|加大|增加|扩孔)\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?",
                    str(item["text"]),
                    re.IGNORECASE,
                )
                if m_rel_d and not re.search(r"移动|平移|移", str(item["text"])):
                    unit_ctx_s = UnitContext.from_doc(cur_step_doc)
                    delta_model_s = unit_ctx_s.scale_to_model(float(m_rel_d.group("val")), m_rel_d.group("unit"))
                    base_radii_s: list[float] = []
                    for sh in step_handles:
                        se = by_h_step.get(sh)
                        if se is None:
                            continue
                        if se.dxftype() == "CIRCLE":
                            base_radii_s.append(float(se.dxf.radius))
                        elif se.dxftype() == "INSERT":
                            for vc in _iter_virtual_circles_recursive(se, doc=cur_step_doc):
                                base_radii_s.append(float(vc.dxf.radius))
                    if base_radii_s:
                        new_diam_model_s = 2.0 * min(base_radii_s) + delta_model_s
                        approved_diam_mm = round(new_diam_model_s / unit_ctx_s.to_model_scale, 6)

                try:
                    rev_res = execute_nl_region_revision(
                        current_dxf,
                        step_dir,
                        item["text"],
                        region_box=eff_step_box,
                        candidate_handles=step_handles,
                        approved_diameter=approved_diam_mm,
                        block_edit_mode="single_instance",
                        expected_sha256=current_sha,
                    )
                    raw_out_step = rev_res.get("output_path") or rev_res.get("output_dxf")
                    rev_mode = str(rev_res.get("mode") or "")
                    out_step_dxf = None
                    if raw_out_step and rev_mode not in {"inspection", "noop", "block_scope_confirmation", "blocked"}:
                        out_step_dxf = Path(raw_out_step)
                        post_step_doc, permitted, added = _verify_redline_step(
                            cur_step_doc, current_dxf, out_step_dxf, rev_res, set(by_h_step), current_sha,
                        )
                except RedlineCancelledError:
                    raise
                except Exception as step_exc:
                    err_reason = f"单条审图意见自动改图受阻已隔离降级为人工复核：{step_exc}"
                    has_pending_confirmation = True
                    pending_conf_meta_by_id[item["id"]] = {
                        "status": "pending_manual_review",
                        "reason": err_reason,
                    }
                    c_entry_match = next((ce for ce in c_list if ce["id"] == item["id"]), None)
                    if c_entry_match is not None:
                        c_entry_match["checks"] = []
                        c_entry_match["manual_checks"] = [err_reason]
                        initial_ledger_path.write_text(
                            json.dumps(ledger_dict, ensure_ascii=False, indent=2),
                            encoding="utf-8",
                        )
                    exec_records_sheet.append(
                        {
                            "id": item["id"],
                            "page": item["page"],
                            "target_dxf": cur_src_dxf.name,
                            "executed": False,
                            "status": "pending_manual_review",
                            "reason": err_reason,
                            "action_summary": err_reason,
                        }
                    )
                    continue
                if out_step_dxf is None:
                    fallback_reason = str(
                        rev_res.get("summary_zh")
                        or rev_res.get("reason")
                        or f"non_mutating_revision_mode:{rev_mode or 'none'}"
                    )
                    has_pending_confirmation = True
                    pending_conf_meta_by_id[item["id"]] = {
                        "status": "pending_confirmation",
                        "reason": fallback_reason,
                    }
                    c_entry_match = next((ce for ce in c_list if ce["id"] == item["id"]), None)
                    if c_entry_match is not None:
                        c_entry_match["checks"] = []
                        if not c_entry_match.get("manual_checks"):
                            c_entry_match["manual_checks"] = [f"待确认审图意见：{item['text']}"]
                        initial_ledger_path.write_text(
                            json.dumps(ledger_dict, ensure_ascii=False, indent=2),
                            encoding="utf-8",
                        )
                    exec_records_sheet.append(
                        {
                            "id": item["id"],
                            "page": item["page"],
                            "target_dxf": cur_src_dxf.name,
                            "executed": False,
                            "status": "pending_confirmation",
                            "reason": fallback_reason,
                            "action": rev_res.get("action"),
                            "action_summary": fallback_reason,
                        }
                    )
                    continue
                current_dxf = out_step_dxf
                current_sha = rev_res["new_sha256"]
                approved_mutated_handles.update(permitted)
                approved_added_handles.update(added)
                if rev_res.get("action") in {"resize_circle", "resize_circles"}:
                    non_move_resized_circles.update(str(sh).upper() for sh in step_handles)

                # Bind newly materialized CIRCLE radius checks when an INSERT block hole was exploded and resized!
                if rev_res.get("action") == "resize_single_insert_circle":
                    post_by_h = {str(e.dxf.handle).upper(): e for e in post_step_doc.modelspace() if e.is_alive}
                    c_entry_match = next((ce for ce in c_list if ce["id"] == item["id"]), None)
                    if c_entry_match is not None:
                        unit_ctx_post = UnitContext.from_doc(post_step_doc)
                        exp_ins_r: float | None = None
                        m_abs_ins = re.search(
                            rf"(?:直径|孔径|[⌀∅ΦφØø]|改为|改成|设为|调整为|扩孔至|扩至|扩到|\bto\b)\s*[⌀∅ΦφØø]?\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?",
                            str(item["text"]),
                            re.IGNORECASE,
                        )
                        if approved_diam_mm is not None:
                            approved_post_unit = None if unit_ctx_post.doc_units == 0 else "mm"
                            exp_ins_r = 0.5 * unit_ctx_post.scale_to_model(approved_diam_mm, approved_post_unit)
                        elif m_abs_ins:
                            exp_ins_r = 0.5 * unit_ctx_post.scale_to_model(
                                float(m_abs_ins.group("val")), m_abs_ins.group("unit")
                            )
                        for mhu in sorted(added):
                            me = post_by_h.get(mhu)
                            if me is not None and me.dxftype() == "CIRCLE" and str(me.dxf.get("layer", "")).upper() not in {"CENTER", "DIM"}:
                                bx0_s, by0_s, bx1_s, by1_s = eff_step_box
                                wcx_m, wcy_m = _circle_wcs_center_2d(me)
                                if bx0_s - 2.0 <= wcx_m <= bx1_s + 2.0 and by0_s - 2.0 <= wcy_m <= by1_s + 2.0:
                                    c_entry_match["checks"].append(
                                        {
                                            "type": "property",
                                            "target": {"handle": mhu},
                                            "attribute": "radius",
                                            "value": round(exp_ins_r if exp_ins_r is not None else float(me.dxf.radius), 6),
                                        }
                                    )
                step_rec = {
                    "id": item["id"],
                    "page": item["page"],
                    "target_dxf": cur_src_dxf.name,
                    "executed": True,
                    "status": "checks_passed",
                    "action": rev_res.get("action"),
                    "action_summary": rev_res.get("summary_zh", "已完成局部改图"),
                    "modified_handles": rev_res.get("modified_handles", []),
                    "added_handles": rev_res.get("added_handles", []),
                    "deleted_handles": rev_res.get("deleted_handles", []),
                    "intent_ast": rev_res.get("intent_ast"),
                    "post_verification": rev_res.get("verification"),
                }
                exec_records_sheet.append(step_rec)
                if step_callback is not None:
                    step_callback(
                        {
                            "step_index": step_idx + 1,
                            "total_steps": len(e_plan),
                            "record": step_rec,
                            "before_dxf": str(prev_step_dxf),
                            "after_dxf": str(current_dxf),
                            "target_dxf": cur_src_dxf.name,
                        }
                    )
                _abort_if_cancelled(working_dxf)
        else:
            for item in e_plan:
                if item["auto_executable"]:
                    exec_records_sheet.append(
                        {
                            "id": item["id"],
                            "page": item["page"],
                            "target_dxf": cur_src_dxf.name,
                            "executed": False,
                            "status": "preview_ready",
                            "reason": None,
                            "action_summary": "预览模式（auto_execute=False）：已完成坐标配准与台账生成，待确认执行改图",
                        }
                    )
                else:
                    p_meta = pending_conf_meta_by_id.get(item["id"])
                    exec_records_sheet.append(
                        {
                            "id": item["id"],
                            "page": item["page"],
                            "target_dxf": cur_src_dxf.name,
                            "executed": False,
                            "status": p_meta["status"] if p_meta else "pending_manual_review",
                            "reason": p_meta["reason"] if p_meta else item.get("pending_reason"),
                            "action_summary": item.get("pending_reason") or "保留人工复核（未触发自动几何修改）",
                        }
                    )

        with tempfile.TemporaryDirectory(prefix=".redline-", dir=final_dxf.parent) as folder:
            staged = Path(folder) / "candidate.dxf"
            shutil.copyfile(current_dxf, staged)
            if sha256_file(staged) != current_sha:
                raise ValueError("红线修订结果在发布前已变化 (new_sha256)")
            if sha256_file(cur_src_dxf) != sha_cur:
                raise ValueError("红线修订原图在发布前已变化 (baseline_sha256)")
            _publish_new_revision(staged, final_dxf)
        working_dxf.unlink(missing_ok=True)

        neighbor_ver = _verify_revised_dxf_and_neighbors(
            doc_cur,
            final_dxf,
            approved_mutated_handles=approved_mutated_handles,
            approved_added_handles=approved_added_handles,
            non_move_resized_circle_handles=non_move_resized_circles,
        )

        review_dir = sheet_sub / "comment_review"
        if c_list:
            comment_report = publish_comment_review(cur_src_dxf, final_dxf, ledger_dict, review_dir)
            shutil.copy2(review_dir / "comment-ledger.json", sheet_sub / "comment-ledger.json")
            plan_by_id = {str(it["id"]): it for it in e_plan}
            if auto_execute:
                after_doc = ezdxf.readfile(final_dxf)
                rebased_ledger = json.loads((sheet_sub / "comment-ledger.json").read_text(encoding="utf-8"))
                post_check = check_ledger(after_doc, rebased_ledger, before=doc_cur)
                s_status = str(post_check["status"])

                # Propagate explicit `pending_confirmation` item status & reason into comment_report
                sheet_has_pc = False
                for c_rep in comment_report.get("comments", []):
                    cid_r = str(c_rep.get("id") or "")
                    if cid_r in pending_conf_meta_by_id and c_rep.get("status") != "failed":
                        c_rep["status"] = "pending_confirmation"
                        c_rep["reason"] = pending_conf_meta_by_id[cid_r]["reason"]
                        sheet_has_pc = True
                if not neighbor_ver["passed"]:
                    s_status = "failed"
                elif s_status != "failed" and sheet_has_pc:
                    s_status = "pending_confirmation"
            else:
                sheet_has_pc = False
                sheet_has_preview = False
                for c_rep in comment_report.get("comments", []):
                    cid_r = str(c_rep.get("id") or "")
                    if cid_r in pending_conf_meta_by_id:
                        c_rep["status"] = "pending_confirmation"
                        c_rep["reason"] = pending_conf_meta_by_id[cid_r]["reason"]
                        sheet_has_pc = True
                    elif plan_by_id.get(cid_r, {}).get("auto_executable"):
                        c_rep["status"] = "preview_ready"
                        sheet_has_preview = True
                    else:
                        c_rep["status"] = "pending_manual_review"
                if not neighbor_ver["passed"]:
                    s_status = "failed"
                elif sheet_has_pc:
                    s_status = "pending_confirmation"
                elif sheet_has_preview:
                    s_status = "preview_ready"
                else:
                    s_status = "pending_manual_review"
                comment_report["checks_passed"] = False
            comment_report["status"] = s_status
            comment_report["artifact_neighbor_verification"] = neighbor_ver
            rep_json_txt = json.dumps(comment_report, ensure_ascii=False, indent=2)
            (review_dir / "comment-report.json").write_text(rep_json_txt, encoding="utf-8")
            (sheet_sub / "comment-report.json").write_text(rep_json_txt, encoding="utf-8")
        else:
            comment_report = {
                "status": (
                    "failed"
                    if not neighbor_ver["passed"]
                    else ("preview_ready" if not auto_execute and not has_pending_confirmation else "pending_manual_review")
                ),
                "before_sha256": sha_cur,
                "after_sha256": sha256_file(final_dxf),
                "comments": [],
                "artifact_neighbor_verification": neighbor_ver,
            }
            s_status = str(comment_report["status"])

        s_rec = {
            "source_dxf": str(cur_src_dxf),
            "revised_dxf": str(final_dxf),
            "status": s_status,
            "checks_passed": s_status == "checks_passed",
            "markup_count": len(c_list),
            "executed_count": sum(1 for r in exec_records_sheet if r["executed"]),
            "comment_ledger_path": str(sheet_sub / "comment-ledger.json") if c_list else None,
            "comment_report_path": str(sheet_sub / "comment-report.json") if c_list else None,
            "review_html_path": str(review_dir / "index.html") if c_list else None,
            "artifact_neighbor_verification": neighbor_ver,
            "comment_report": comment_report,
        }
        sheet_results.append(s_rec)
        all_execution_records.extend(exec_records_sheet)
        if cur_src_dxf == src_dxf:
            primary_result = s_rec

    assert primary_result is not None
    # Aggregate comment report across all sheets for the formal Closeout Reply PDF
    merged_comments: list[dict[str, Any]] = []
    for sr in sheet_results:
        merged_comments.extend(sr["comment_report"].get("comments", []))
    for um in unattached_pending_markups:
        merged_comments.append(
            {
                "id": um["id"],
                "text": f"[第{um['page']}页待确认] {um['text']}",
                "targets": [],
                "status": "pending_confirmation" if has_pending_confirmation else "pending_manual_review",
                "reason": um.get("reason"),
            }
        )

    sheet_statuses = [sr["status"] for sr in sheet_results if sr["markup_count"] > 0]
    count_mismatch = registered_markup_count != total_pdf_markup_count
    if count_mismatch or any(st == "failed" for st in sheet_statuses):
        overall_status = "failed"
    elif has_pending_confirmation or any(st == "pending_confirmation" for st in sheet_statuses):
        overall_status = "pending_confirmation"
    elif (
        not auto_execute
        and sheet_statuses
        and not pending_pages
        and not unattached_pending_markups
        and any(st == "preview_ready" for st in sheet_statuses)
    ):
        overall_status = "preview_ready"
    elif pending_pages or unattached_pending_markups or not sheet_statuses or any(st != "checks_passed" for st in sheet_statuses):
        overall_status = "pending_manual_review"
    else:
        overall_status = "checks_passed"

    merged_report_for_pdf = {
        **primary_result["comment_report"],
        "status": overall_status,
        "checks_passed": overall_status == "checks_passed",
        "comments": merged_comments,
    }
    _abort_if_cancelled()
    _render_closeout_reply_pdf(
        reply_pdf,
        source_dxf=src_dxf,
        revised_dxf=Path(primary_result["revised_dxf"]),
        comment_report=merged_report_for_pdf,
        execution_records=all_execution_records,
    )

    page_confs = [pa["registration_confidence"] for pa in page_associations if pa.get("registration_confidence")]
    top_reg_conf = (
        "uncalibrated_page_fallback"
        if "uncalibrated_page_fallback" in page_confs
        else (page_confs[0] if page_confs else "uncalibrated_page_fallback")
    )

    return {
        "status": overall_status,
        "checks_passed": overall_status == "checks_passed",
        "registration_confidence": top_reg_conf,
        "source_dxf": str(src_dxf),
        "redline_pdf": str(src_pdf),
        "revised_dxf": primary_result["revised_dxf"],
        "comment_ledger_path": str(out_root / "comment-ledger.json"),
        "comment_report_path": str(out_root / "comment-report.json"),
        "review_html_path": str(out_root / "comment_review" / "index.html"),
        "closeout_reply_pdf": str(reply_pdf),
        "page_count": extracted["page_count"],
        "page_associations": page_associations,
        "pending_pages": pending_pages,
        "total_pdf_markup_count": total_pdf_markup_count,
        "registered_markup_count": registered_markup_count,
        "markup_count": registered_markup_count,
        "executed_count": sum(1 for r in all_execution_records if r["executed"]),
        "execution_records": all_execution_records,
        "artifact_neighbor_verification": primary_result["artifact_neighbor_verification"],
        "sheet_results": sheet_results,
        "comment_report": merged_report_for_pdf,
    }


closeout_redline_pdf = run_redline_pdf_to_closeout
