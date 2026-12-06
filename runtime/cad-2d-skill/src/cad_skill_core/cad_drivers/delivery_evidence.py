"""Formal DWG/PDF delivery evidence chain (`cad-delivery-evidence/v1`).

Binds four concrete native CAD delivery verifications to the exact SHA-256 digests of the
delivered `.dxf`, `.dwg`, and single/multi-page `.pdf` artifacts:
1. `dwg_reopen_audit`: Reopen the saved `.dwg` in an isolated native CAD console session and run `AUDIT`.
2. `representative_object_editability`: Copy the saved `.dwg` into a disposable sandbox (never mutating
   the published `.dwg`), probe representative native entities (`DIMENSION`, `MULTILEADER`/`LEADER`,
   `LWPOLYLINE`/`CIRCLE`/`LINE`) with an allowlisted native edit + save + `DXFOUT` check, and verify the
   published `.dwg` SHA-256 remains untouched.
3. `dxf_readback_equivalence`: Export `readback.dxf` from the saved `.dwg` via native `DXFOUT` and verify
   structural & geometric equivalence against `source_dxf`.
4. `pdf_independent_replot_compare`: Independently re-plot all target layouts from the saved `.dwg` in a
   separate process and compare `delivered.pdf` vs `replot.pdf` page-by-page (page count, mediaBox/cropBox
   dimensions, rotation, vector content-stream operators, text parity, and optional raster diff).

Primary target driver: Windows AutoCAD Core Console (defaulting to AutoCAD 2023+ / `autocad` driver),
while cleanly supporting multi-version AutoCAD (2021-2026), ZWCAD, and GstarCAD console drivers.
When no native CAD console is installed, returns `status="pending_confirmation"` with explicit
`missing_evidence` rather than falsely claiming a native pass.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timezone
import hashlib
import json
from math import hypot, isfinite
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import Any, Literal

import ezdxf
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ContentStream

from cad_skill_core.autocad.models import _reject_reparse_components
from cad_skill_core.revision.common import sha256_file

from .models import (
    NativeCADInstallation,
    format_scr_plot_layout,
    validate_safe_plot_layout_name,
)
from .native_ops import (
    _DXFOUT_SENTINEL,
    _get_base_exec,
    _hold_installation_binaries,
    _minimal_driver_env,
    _publish_output_safe,
    _validate_dwg_header,
    _validate_dxf_file,
)
from .registry import select_preferred_installation
from .roundtrip import verify_dxf_structural_equivalence
from .vendors import build_console_command

DELIVERY_EVIDENCE_SCHEMA = "cad-delivery-evidence/v1"
REOPEN_AUDIT_SENTINEL = "CAD_SKILL_DWG_REOPEN_VERIFIED"
EDITABILITY_PROBE_SENTINEL = "CAD_SKILL_EDITABILITY_VERIFIED"
PLOT_CONVERT_SENTINEL = "CAD_SKILL_DWG_PLOT_VERIFIED"
REPLOT_VERIFY_SENTINEL = "CAD_SKILL_PDF_REPLOT_VERIFIED"

ALL_FORMAL_DELIVERY_CHECKS: tuple[str, ...] = (
    "dwg_reopen_audit",
    "representative_object_editability",
    "dxf_readback_equivalence",
    "pdf_independent_replot_compare",
)

_AUDIT_NONZERO_ERRORS_RE = re.compile(
    r"total\s+errors\s+found\s+([1-9]\d*)",
    re.IGNORECASE,
)

_VECTOR_PATH_OPS = frozenset(
    {
        b"m",
        b"l",
        b"c",
        b"v",
        b"y",
        b"h",
        b"re",
        b"S",
        b"s",
        b"f",
        b"F",
        b"f*",
        b"B",
        b"B*",
        b"b",
        b"b*",
    }
)
_TEXT_OPS = frozenset({b"BT", b"ET", b"Tj", b"TJ", b"'", b'"'})
_XOBJECT_OPS = frozenset({b"Do", b"BI"})


def _safe_layout_token(layout_name: str) -> str:
    return validate_safe_plot_layout_name(layout_name)


def resolve_plot_layouts(
    source_dxf: Path,
    plot_layouts: Sequence[str] | Literal["auto", "all"] | None = None,
) -> list[str]:
    """Resolve ordered plot layout names from `source_dxf` without duplicating layouts or permitting injection."""
    doc = ezdxf.readfile(source_dxf)
    available_layouts = [layout.name for layout in doc.layouts]
    non_model: list[str] = []
    seen_auto: set[str] = set()
    for name in available_layouts:
        if name.lower() == "model":
            continue
        if not name.isascii():
            continue
        tok = _safe_layout_token(name)
        if tok not in seen_auto:
            seen_auto.add(tok)
            non_model.append(tok)

    if plot_layouts is None or plot_layouts == "auto":
        return non_model if non_model else ["Model"]
    if plot_layouts == "all":
        ordered = ["Model", *non_model]
        return ordered
    if isinstance(plot_layouts, str):
        return [_safe_layout_token(plot_layouts)]
    resolved: list[str] = []
    seen: set[str] = set()
    for raw in plot_layouts:
        tok = _safe_layout_token(str(raw))
        if tok not in seen:
            seen.add(tok)
            resolved.append(tok)
    if not resolved:
        raise ValueError("plot_layouts cannot be empty")
    return resolved


def _mat_mul_2d(
    outer: tuple[float, float, float, float, float, float],
    inner: tuple[float, float, float, float, float, float],
) -> tuple[float, float, float, float, float, float]:
    """Compose two 2D PDF affine matrices `[a, b, c, d, e, f]`, applying `inner` first then `outer`."""
    oa, ob, oc, od, oe, of_ = outer
    ia, ib, ic, id_, ie, if_ = inner
    return (
        oa * ia + oc * ib,
        ob * ia + od * ib,
        oa * ic + oc * id_,
        ob * ic + od * id_,
        oa * ie + oc * if_ + oe,
        ob * ie + od * if_ + of_,
    )


def _apply_mat_2d(
    mat: tuple[float, float, float, float, float, float], x: float, y: float
) -> tuple[float, float]:
    a, b, c, d, e, f = mat
    return (a * x + c * y + e, b * x + d * y + f)


def _extract_tj_text(op_bytes: bytes, operands: Sequence[Any]) -> str:
    if op_bytes == b"Tj" and operands:
        return str(operands[0])
    if op_bytes == b"TJ" and operands and isinstance(operands[0], (list, tuple)):
        return "".join(str(item) for item in operands[0] if not isinstance(item, (int, float)))
    if op_bytes == b"'" and operands:
        return str(operands[0])
    if op_bytes == b'"' and len(operands) >= 3:
        return str(operands[2])
    return ""


def _extract_page_signature(reader: PdfReader, page_index: int) -> dict[str, Any]:
    page = reader.pages[page_index]
    mb = page.mediabox
    cb = page.cropbox
    width_pt = round(float(mb.width), 3)
    height_pt = round(float(mb.height), 3)
    crop_w_pt = round(float(cb.width), 3)
    crop_h_pt = round(float(cb.height), 3)
    rotation = int(page.get("/Rotate", 0) or 0) % 360

    op_counter: Counter[str] = Counter()
    vector_op_count = 0
    text_op_count = 0
    xobject_op_count = 0
    coord_fingerprint = hashlib.sha256()
    raw_stream_len = 0
    path_xs: list[float] = []
    path_ys: list[float] = []
    sample_path_pts: list[tuple[float, float]] = []
    text_runs: list[dict[str, Any]] = []

    ident = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    ctm = ident
    cur_font_size = 10.0
    cur_leading = 12.0
    gstate_stack: list[tuple[tuple[float, float, float, float, float, float], float, float]] = []
    tm = ident
    tlm = ident

    def _record_pt(lx: float, ly: float) -> None:
        gx, gy = _apply_mat_2d(ctm, lx, ly)
        if isfinite(gx) and isfinite(gy):
            path_xs.append(gx)
            path_ys.append(gy)
            if len(sample_path_pts) < 50_000:
                sample_path_pts.append((round(gx, 2), round(gy, 2)))

    contents = page.get_contents()
    if contents is not None:
        try:
            raw_data = contents.get_data()
            raw_stream_len = len(raw_data or b"")
        except Exception:
            raw_stream_len = 0
        try:
            cs = ContentStream(contents, reader)
            for operands, operator in cs.operations:
                op_bytes = operator if isinstance(operator, bytes) else str(operator).encode("latin1", "replace")
                op_name = op_bytes.decode("latin1", "replace")
                op_counter[op_name] += 1
                if op_bytes in _VECTOR_PATH_OPS:
                    vector_op_count += 1
                elif op_bytes in _TEXT_OPS:
                    text_op_count += 1
                elif op_bytes in _XOBJECT_OPS:
                    xobject_op_count += 1

                if op_bytes == b"q":
                    gstate_stack.append((ctm, cur_font_size, cur_leading))
                elif op_bytes == b"Q" and gstate_stack:
                    ctm, cur_font_size, cur_leading = gstate_stack.pop()
                elif op_bytes == b"cm" and len(operands) >= 6:
                    try:
                        m6 = tuple(float(operands[i]) for i in range(6))
                        if all(isfinite(v) for v in m6):
                            ctm = _mat_mul_2d(ctm, m6)  # type: ignore[arg-type]
                    except (TypeError, ValueError):
                        pass
                elif op_bytes == b"BT":
                    tm = ident
                    tlm = ident
                elif op_bytes == b"Tf" and len(operands) >= 2:
                    try:
                        fs_val = abs(float(operands[1]))
                        if isfinite(fs_val) and fs_val > 0.0:
                            cur_font_size = fs_val
                    except (TypeError, ValueError):
                        pass
                elif op_bytes == b"TL" and len(operands) >= 1:
                    try:
                        tl_val = float(operands[0])
                        if isfinite(tl_val):
                            cur_leading = tl_val
                    except (TypeError, ValueError):
                        pass
                elif op_bytes == b"Tm" and len(operands) >= 6:
                    try:
                        tm6 = tuple(float(operands[i]) for i in range(6))
                        if all(isfinite(v) for v in tm6):
                            tm = tm6  # type: ignore[assignment]
                            tlm = tm6  # type: ignore[assignment]
                    except (TypeError, ValueError):
                        pass
                elif op_bytes in {b"Td", b"TD"} and len(operands) >= 2:
                    try:
                        tx, ty = float(operands[0]), float(operands[1])
                        if isfinite(tx) and isfinite(ty):
                            if op_bytes == b"TD":
                                cur_leading = -ty
                            tlm = _mat_mul_2d(tlm, (1.0, 0.0, 0.0, 1.0, tx, ty))
                            tm = tlm
                    except (TypeError, ValueError):
                        pass
                elif op_bytes == b"T*":
                    tlm = _mat_mul_2d(tlm, (1.0, 0.0, 0.0, 1.0, 0.0, -cur_leading))
                    tm = tlm
                elif op_bytes in {b"Tj", b"TJ", b"'", b'"'}:
                    if op_bytes in {b"'", b'"'}:
                        tlm = _mat_mul_2d(tlm, (1.0, 0.0, 0.0, 1.0, 0.0, -cur_leading))
                        tm = tlm
                    txt_piece = _extract_tj_text(op_bytes, operands)
                    non_ws = "".join(txt_piece.split())
                    if non_ws:
                        full_tm = _mat_mul_2d(ctm, tm)
                        scale_xy = max(1e-3, (full_tm[0] ** 2 + full_tm[1] ** 2) ** 0.5)
                        eff_fs = max(3.0, scale_xy * max(cur_font_size, 1.0))
                        w_local = max(0.6, len(non_ws) * 0.52) * max(cur_font_size, 1.0)
                        h_top = 0.9 * max(cur_font_size, 1.0)
                        h_bot = -0.25 * max(cur_font_size, 1.0)
                        corners = [
                            _apply_mat_2d(full_tm, 0.0, h_bot),
                            _apply_mat_2d(full_tm, w_local, h_bot),
                            _apply_mat_2d(full_tm, w_local, h_top),
                            _apply_mat_2d(full_tm, 0.0, h_top),
                        ]
                        cxs = [pt[0] for pt in corners if isfinite(pt[0])]
                        cys = [pt[1] for pt in corners if isfinite(pt[1])]
                        if cxs and cys:
                            text_runs.append(
                                {
                                    "text": txt_piece.strip(),
                                    "bbox_pt": [
                                        round(min(cxs), 2),
                                        round(min(cys), 2),
                                        round(max(cxs), 2),
                                        round(max(cys), 2),
                                    ],
                                    "font_size_pt": round(eff_fs, 2),
                                }
                            )

                if op_bytes in {b"m", b"l"} and len(operands) >= 2:
                    try:
                        _record_pt(float(operands[0]), float(operands[1]))
                    except (TypeError, ValueError):
                        pass
                elif op_bytes in {b"v", b"y"} and len(operands) >= 4:
                    try:
                        coords = [float(operands[i]) for i in range(4)]
                        if all(isfinite(v) for v in coords):
                            _record_pt(coords[0], coords[1])
                            _record_pt(coords[2], coords[3])
                    except (TypeError, ValueError):
                        pass
                elif op_bytes == b"c" and len(operands) >= 6:
                    try:
                        coords = [float(operands[i]) for i in range(6)]
                        if all(isfinite(v) for v in coords):
                            _record_pt(coords[0], coords[1])
                            _record_pt(coords[2], coords[3])
                            _record_pt(coords[4], coords[5])
                    except (TypeError, ValueError):
                        pass
                norm_ops: list[str] = []
                for operand in operands:
                    if isinstance(operand, (int, float)) and isfinite(float(operand)):
                        norm_ops.append(f"{round(float(operand), 2):.2f}")
                    else:
                        norm_ops.append(str(operand))
                coord_fingerprint.update(f"{op_name}:{'|'.join(norm_ops)}\n".encode("utf-8", "replace"))
        except Exception:
            if raw_stream_len > 0:
                coord_fingerprint.update(contents.get_data())

    try:
        extracted_text = " ".join((page.extract_text() or "").split())
    except Exception:
        extracted_text = ""

    path_bbox_pt = (
        [round(min(path_xs), 2), round(min(path_ys), 2), round(max(path_xs), 2), round(max(path_ys), 2)]
        if path_xs and path_ys
        else None
    )
    all_xs = list(path_xs)
    all_ys = list(path_ys)
    for tr in text_runs:
        tb = tr["bbox_pt"]
        all_xs.extend((tb[0], tb[2]))
        all_ys.extend((tb[1], tb[3]))
    content_bbox_pt = (
        [round(min(all_xs), 2), round(min(all_ys), 2), round(max(all_xs), 2), round(max(all_ys), 2)]
        if all_xs and all_ys
        else None
    )

    total_draw_ops = vector_op_count + text_op_count + xobject_op_count
    return {
        "page_index": page_index,
        "page_number": page_index + 1,
        "width_pt": width_pt,
        "height_pt": height_pt,
        "crop_width_pt": crop_w_pt,
        "crop_height_pt": crop_h_pt,
        "rotation": rotation,
        "stream_bytes": raw_stream_len,
        "vector_op_count": vector_op_count,
        "text_op_count": text_op_count,
        "xobject_op_count": xobject_op_count,
        "total_draw_ops": total_draw_ops,
        "extracted_text": extracted_text,
        "text_runs": text_runs,
        "sample_path_pts": sample_path_pts,
        "path_bbox_pt": path_bbox_pt,
        "content_bbox_pt": content_bbox_pt,
        "operator_counts": dict(sorted(op_counter.items())),
        "content_signature_sha256": coord_fingerprint.hexdigest(),
    }


def _optional_raster_page_diff(pdf_a: Path, pdf_b: Path, page_count: int) -> list[dict[str, Any]] | None:
    """Compute optional per-page raster pixel difference if `pypdfium2` is installed."""
    try:
        import numpy as np
        import pypdfium2 as pdfium  # type: ignore[import-not-found]
    except Exception:
        return None

    diffs: list[dict[str, Any]] = []
    doc_a = pdfium.PdfDocument(str(pdf_a))
    doc_b = pdfium.PdfDocument(str(pdf_b))
    try:
        for idx in range(page_count):
            bmp_a = doc_a[idx].render(scale=1.5).to_numpy()
            bmp_b = doc_b[idx].render(scale=1.5).to_numpy()
            if bmp_a.shape != bmp_b.shape:
                diffs.append(
                    {
                        "page_number": idx + 1,
                        "shape_match": False,
                        "mean_abs_diff_ratio": 1.0,
                    }
                )
                continue
            diff_ratio = float(np.mean(np.abs(bmp_a.astype(np.float32) - bmp_b.astype(np.float32))) / 255.0)
            ink_a = float(np.mean(bmp_a < 245))
            ink_b = float(np.mean(bmp_b < 245))
            diffs.append(
                {
                    "page_number": idx + 1,
                    "shape_match": True,
                    "mean_abs_diff_ratio": round(diff_ratio, 6),
                    "ink_ratio_delivered": round(ink_a, 6),
                    "ink_ratio_replot": round(ink_b, 6),
                }
            )
    finally:
        doc_a.close()
        doc_b.close()
    return diffs


def compare_pdf_pages_independent(
    delivered_pdf: Path | str,
    replot_pdf: Path | str,
    *,
    expected_page_count: int | None = None,
    expected_page_sizes_mm: Sequence[tuple[float, float] | None] | None = None,
    expected_page_size_tol_mm: float = 1.0,
    forbidden_texts_per_page: Sequence[Sequence[str]] | None = None,
    page_size_tol_pt: float = 0.5,
    op_count_rel_tol: float = 0.02,
    raster_diff_tol: float = 0.015,
    cross_engine: bool = False,
) -> dict[str, Any]:
    """Compare a delivered single/multi-page PDF against an independent re-plot PDF page-by-page."""
    path_a = Path(delivered_pdf).expanduser().resolve(strict=True)
    path_b = Path(replot_pdf).expanduser().resolve(strict=True)

    for label, path in (("delivered_pdf", path_a), ("replot_pdf", path_b)):
        if path.stat().st_size == 0 or path.read_bytes()[:5] != b"%PDF-":
            return {
                "status": "failed",
                "code": "INVALID_PDF_HEADER",
                "message": f"{label} is empty or lacks %PDF- header: {path}",
                "delivered_pdf_sha256": sha256_file(path_a) if path_a.is_file() else None,
                "replot_pdf_sha256": sha256_file(path_b) if path_b.is_file() else None,
                "pages": [],
            }

    reader_a = PdfReader(path_a)
    reader_b = PdfReader(path_b)
    count_a = len(reader_a.pages)
    count_b = len(reader_b.pages)

    issues: list[dict[str, Any]] = []
    if count_a < 1:
        issues.append({"code": "PDF_EMPTY_PAGES", "message": "delivered PDF contains 0 pages"})
    if count_a != count_b:
        issues.append(
            {
                "code": "PDF_PAGE_COUNT_MISMATCH",
                "message": f"delivered PDF has {count_a} page(s), independent re-plot has {count_b} page(s)",
                "delivered_pages": count_a,
                "replot_pages": count_b,
            }
        )
    if expected_page_count is not None and count_a != expected_page_count:
        issues.append(
            {
                "code": "PDF_EXPECTED_LAYOUT_COUNT_MISMATCH",
                "message": f"expected {expected_page_count} plotted page(s), got {count_a}",
            }
        )

    common_pages = min(count_a, count_b)
    raster_diffs = _optional_raster_page_diff(path_a, path_b, common_pages) if common_pages > 0 else None
    page_reports: list[dict[str, Any]] = []

    for idx in range(common_pages):
        sig_a = _extract_page_signature(reader_a, idx)
        sig_b = _extract_page_signature(reader_b, idx)
        page_issues: list[str] = []

        if sig_a["stream_bytes"] == 0 or sig_a["total_draw_ops"] == 0:
            page_issues.append("PDF_BLANK_PAGE_DELIVERED")
        if sig_b["stream_bytes"] == 0 or sig_b["total_draw_ops"] == 0:
            page_issues.append("PDF_BLANK_PAGE_REPLOT")

        if (
            abs(sig_a["width_pt"] - sig_b["width_pt"]) > page_size_tol_pt
            or abs(sig_a["height_pt"] - sig_b["height_pt"]) > page_size_tol_pt
            or abs(sig_a["crop_width_pt"] - sig_b["crop_width_pt"]) > page_size_tol_pt
            or abs(sig_a["crop_height_pt"] - sig_b["crop_height_pt"]) > page_size_tol_pt
        ):
            page_issues.append("PDF_PAGE_SIZE_MISMATCH")

        if expected_page_sizes_mm is not None and idx < len(expected_page_sizes_mm):
            exp_size = expected_page_sizes_mm[idx]
            if exp_size is not None:
                exp_w_pt = float(exp_size[0]) * (72.0 / 25.4)
                exp_h_pt = float(exp_size[1]) * (72.0 / 25.4)
                tol_exp_pt = max(page_size_tol_pt, float(expected_page_size_tol_mm) * (72.0 / 25.4))
                if (
                    abs(sig_a["width_pt"] - exp_w_pt) > tol_exp_pt
                    or abs(sig_a["height_pt"] - exp_h_pt) > tol_exp_pt
                    or abs(sig_a["crop_width_pt"] - exp_w_pt) > tol_exp_pt
                    or abs(sig_a["crop_height_pt"] - exp_h_pt) > tol_exp_pt
                ):
                    page_issues.append("PDF_LAYOUT_PAPER_SIZE_MISMATCH")

        if forbidden_texts_per_page is not None and idx < len(forbidden_texts_per_page):
            forb_list = [str(ft).strip() for ft in forbidden_texts_per_page[idx] if len(str(ft).strip()) >= 2]
            if forb_list:
                haystack = sig_a["extracted_text"] + "\n" + "\n".join(r["text"] for r in sig_a.get("text_runs", ()))
                if any(ft in haystack for ft in forb_list):
                    page_issues.append("PDF_HIDDEN_LAYER_TEXT_PLOTTED")

        if sig_a["rotation"] != sig_b["rotation"]:
            page_issues.append("PDF_PAGE_ROTATION_MISMATCH")

        if cross_engine:
            bbox_a = sig_a.get("content_bbox_pt") or sig_a.get("path_bbox_pt")
            bbox_b = sig_b.get("content_bbox_pt") or sig_b.get("path_bbox_pt")
            if bbox_a is not None and bbox_b is not None:
                ax0, ay0, ax1, ay1 = bbox_a
                bx0, by0, bx1, by1 = bbox_b
                span_ref = max(sig_a["width_pt"], sig_a["height_pt"], 1.0)
                if sig_a["text_op_count"] == 0 and sig_b["text_op_count"] == 0:
                    tol_pt = max(6.0, 0.05 * span_ref)
                    if (
                        abs(ax0 - bx0) > tol_pt
                        or abs(ay0 - by0) > tol_pt
                        or abs(ax1 - bx1) > tol_pt
                        or abs(ay1 - by1) > tol_pt
                    ):
                        page_issues.append("PDF_PAGE_GEOMETRY_BBOX_DRIFT")
                else:
                    tol_pt = max(12.0, 0.08 * span_ref)
                    if (
                        bx0 > ax0 + tol_pt
                        or by0 > ay0 + tol_pt
                        or bx1 < ax1 - tol_pt
                        or by1 < ay1 - tol_pt
                        or ax0 > bx0 + tol_pt
                        or ay0 > by0 + tol_pt
                        or ax1 < bx1 - tol_pt
                        or ay1 < by1 - tol_pt
                    ):
                        page_issues.append("PDF_PAGE_GEOMETRY_BBOX_DRIFT")

            runs_a = sig_a.get("text_runs", [])
            runs_b = sig_b.get("text_runs", [])
            if runs_a and runs_b:
                norm_txt_a = "".join(sig_a["extracted_text"].split())
                norm_txt_b = "".join(sig_b["extracted_text"].split())
                if norm_txt_a != norm_txt_b:
                    page_issues.append("PDF_PAGE_TEXT_MISMATCH")
            elif runs_a and sig_b["text_op_count"] == 0:
                pts_b = sig_b.get("sample_path_pts", [])
                for tr in runs_a:
                    non_ws = "".join(str(tr.get("text", "")).split())
                    if len(non_ws) < 2:
                        continue
                    bx0, by0, bx1, by1 = tr["bbox_pt"]
                    fs = float(tr.get("font_size_pt", 8.0))
                    pad = max(10.0, 1.5 * fs)
                    near_cnt = sum(
                        1 for px, py in pts_b if (bx0 - pad) <= px <= (bx1 + pad) and (by0 - pad) <= py <= (by1 + pad)
                    )
                    if near_cnt < (2 if len(non_ws) <= 2 else 3):
                        page_issues.append("PDF_PAGE_UNMATCHED_TEXT_ANNOTATION")
                        break
            elif runs_b and sig_a["text_op_count"] == 0:
                pts_a = sig_a.get("sample_path_pts", [])
                for tr in runs_b:
                    non_ws = "".join(str(tr.get("text", "")).split())
                    if len(non_ws) < 2:
                        continue
                    bx0, by0, bx1, by1 = tr["bbox_pt"]
                    fs = float(tr.get("font_size_pt", 8.0))
                    pad = max(10.0, 1.5 * fs)
                    near_cnt = sum(
                        1 for px, py in pts_a if (bx0 - pad) <= px <= (bx1 + pad) and (by0 - pad) <= py <= (by1 + pad)
                    )
                    if near_cnt < (2 if len(non_ws) <= 2 else 3):
                        page_issues.append("PDF_PAGE_UNMATCHED_TEXT_ANNOTATION")
                        break
        else:
            if sig_a["extracted_text"] != sig_b["extracted_text"]:
                page_issues.append("PDF_PAGE_TEXT_MISMATCH")

            max_ops = max(sig_a["total_draw_ops"], sig_b["total_draw_ops"], 1)
            op_delta_ratio = abs(sig_a["total_draw_ops"] - sig_b["total_draw_ops"]) / max_ops
            if op_delta_ratio > op_count_rel_tol:
                page_issues.append("PDF_PAGE_DRAW_OPS_DRIFT")
            elif (
                sig_a["total_draw_ops"] == sig_b["total_draw_ops"]
                and sig_a["content_signature_sha256"] != sig_b["content_signature_sha256"]
            ):
                page_issues.append("PDF_PAGE_GEOMETRY_STREAM_MISMATCH")

        raster_entry = raster_diffs[idx] if raster_diffs is not None and idx < len(raster_diffs) else None
        effective_raster_tol = max(raster_diff_tol, 0.08) if cross_engine else raster_diff_tol
        if raster_entry is not None:
            if not raster_entry.get("shape_match", True) or float(raster_entry.get("mean_abs_diff_ratio", 0.0)) > effective_raster_tol:
                page_issues.append("PDF_PAGE_RASTER_DIFF_EXCEEDED")

        page_ok = len(page_issues) == 0
        if not page_ok:
            for code in page_issues:
                issues.append(
                    {
                        "code": code,
                        "page_number": idx + 1,
                        "message": f"Page {idx + 1} failed independent re-plot check: {code}",
                    }
                )

        page_reports.append(
            {
                "page_number": idx + 1,
                "status": "passed" if page_ok else "failed",
                "width_pt": sig_a["width_pt"],
                "height_pt": sig_a["height_pt"],
                "rotation": sig_a["rotation"],
                "delivered_draw_ops": sig_a["total_draw_ops"],
                "replot_draw_ops": sig_b["total_draw_ops"],
                "delivered_stream_bytes": sig_a["stream_bytes"],
                "replot_stream_bytes": sig_b["stream_bytes"],
                "delivered_path_bbox_pt": sig_a.get("path_bbox_pt"),
                "replot_path_bbox_pt": sig_b.get("path_bbox_pt"),
                "text_parity": sig_a["extracted_text"] == sig_b["extracted_text"],
                "content_signature_match": sig_a["content_signature_sha256"] == sig_b["content_signature_sha256"],
                "delivered_content_signature": sig_a["content_signature_sha256"],
                "replot_content_signature": sig_b["content_signature_sha256"],
                "raster_check": raster_entry,
                "issues": page_issues,
            }
        )

    sha_a = sha256_file(path_a)
    sha_b = sha256_file(path_b)
    passed = len(issues) == 0 and count_a >= 1 and count_a == count_b
    return {
        "status": "passed" if passed else "failed",
        "comparison_mode": "cross_engine_independent" if cross_engine else "same_engine_strict",
        "engines_distinct": sha_a != sha_b,
        "delivered_pdf": str(path_a),
        "delivered_pdf_sha256": sha_a,
        "replot_pdf": str(path_b),
        "replot_pdf_sha256": sha_b,
        "page_count": count_a,
        "replot_page_count": count_b,
        "raster_engine_used": raster_diffs is not None,
        "pages": page_reports,
        "issues": issues,
    }


def _merge_single_page_pdfs(page_pdfs: Sequence[Path], destination: Path) -> None:
    if len(page_pdfs) == 1:
        shutil.copyfile(page_pdfs[0], destination)
        return
    writer = PdfWriter()
    for p in page_pdfs:
        reader = PdfReader(p)
        for page in reader.pages:
            writer.add_page(page)
    with destination.open("wb") as stream:
        writer.write(stream)


def _summarize_representative_entities(dxf_path: Path) -> dict[str, Any]:
    from cad_skill_core.inspection.legacy_audit import audit_legacy_dxf

    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()
    type_counts: Counter[str] = Counter()
    sample_coord_anchor: tuple[float, float] | None = None

    for ent in msp:
        if not ent.is_alive:
            continue
        dt = ent.dxftype()
        type_counts[dt] += 1
        if sample_coord_anchor is None:
            if dt == "CIRCLE" and ent.dxf.hasattr("center"):
                c = ent.dxf.center
                sample_coord_anchor = (round(float(c.x), 4), round(float(c.y), 4))
            elif dt == "LINE" and ent.dxf.hasattr("start"):
                s = ent.dxf.start
                sample_coord_anchor = (round(float(s.x), 4), round(float(s.y), 4))
            elif dt == "LWPOLYLINE":
                pts = list(ent.get_points())
                if pts:
                    sample_coord_anchor = (round(float(pts[0][0]), 4), round(float(pts[0][1]), 4))

    legacy = audit_legacy_dxf(dxf_path)
    exploded_dim_issues = [i.to_dict() for i in legacy.issues if i.code == "EXPLODED_DIMENSION_FRAGMENT"]
    tampered_dim_issues = [i.to_dict() for i in legacy.issues if i.code == "TAMPERED_DIMENSION_TEXT"]

    return {
        "entity_counts": dict(sorted(type_counts.items())),
        "native_dimension_count": type_counts.get("DIMENSION", 0),
        "native_leader_count": type_counts.get("MULTILEADER", 0) + type_counts.get("LEADER", 0),
        "native_polyline_count": type_counts.get("LWPOLYLINE", 0) + type_counts.get("POLYLINE", 0),
        "native_curve_count": type_counts.get("CIRCLE", 0) + type_counts.get("ARC", 0) + type_counts.get("LINE", 0),
        "sample_coord_anchor": list(sample_coord_anchor) if sample_coord_anchor is not None else None,
        "exploded_dimension_issues": exploded_dim_issues,
        "tampered_dimension_issues": tampered_dim_issues,
    }


def _detect_coordinate_shift_after_probe(before_dxf: Path, probed_dxf: Path, shift_dx: float = 10.0) -> dict[str, Any]:
    """Verify that the native `_MOVE _All` probe on the disposable DWG copy actually shifted modelspace geometry."""
    doc_before = ezdxf.readfile(before_dxf)
    doc_after = ezdxf.readfile(probed_dxf)

    def _first_anchor(doc: ezdxf.document.Drawing) -> tuple[float, float] | None:
        for ent in doc.modelspace():
            if not ent.is_alive:
                continue
            dt = ent.dxftype()
            if dt == "CIRCLE" and ent.dxf.hasattr("center"):
                return (float(ent.dxf.center.x), float(ent.dxf.center.y))
            if dt == "LINE" and ent.dxf.hasattr("start"):
                return (float(ent.dxf.start.x), float(ent.dxf.start.y))
            if dt == "LWPOLYLINE":
                pts = list(ent.get_points())
                if pts:
                    return (float(pts[0][0]), float(pts[0][1]))
        return None

    a0 = _first_anchor(doc_before)
    a1 = _first_anchor(doc_after)
    counts_before = Counter(e.dxftype() for e in doc_before.modelspace() if e.is_alive)
    counts_after = Counter(e.dxftype() for e in doc_after.modelspace() if e.is_alive)

    if a0 is None or a1 is None:
        return {
            "shifted": counts_before == counts_after and sum(counts_after.values()) > 0,
            "measured_shift_mm": None,
            "entity_counts_preserved": dict(counts_before) == dict(counts_after),
            "counts_before": dict(counts_before),
            "counts_after": dict(counts_after),
        }

    dist = hypot(a1[0] - a0[0], a1[1] - a0[1])
    return {
        "shifted": abs(dist - abs(shift_dx)) <= 0.5,
        "measured_shift_mm": round(dist, 4),
        "expected_shift_mm": abs(shift_dx),
        "entity_counts_preserved": dict(counts_before) == dict(counts_after),
        "counts_before": dict(counts_before),
        "counts_after": dict(counts_after),
    }


def _run_console_script(
    installation: NativeCADInstallation,
    *,
    stage_dir: Path,
    input_file: Path,
    script_text: str,
    required_sentinel: str,
    timeout_seconds: float,
) -> tuple[bool, str, Path, Path]:
    script_path = stage_dir / "step.scr"
    stdout_path = stage_dir / "stdout.log"
    stderr_path = stage_dir / "stderr.log"
    script_path.write_text(script_text, encoding="ascii")
    argv = build_console_command(installation, input_file, script_path)
    env = _minimal_driver_env(stage_dir, installation)
    base_exec = _get_base_exec()

    with _hold_installation_binaries(installation):
        outcome = base_exec._run_process(
            argv,
            cwd=stage_dir,
            env=env,
            timeout_seconds=timeout_seconds,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
        )

    if outcome.timed_out:
        return False, f"{installation.product_name} timed out after {timeout_seconds}s", stdout_path, stderr_path
    if outcome.return_code != 0:
        return (
            False,
            f"{installation.product_name} exited with non-zero code {outcome.return_code}",
            stdout_path,
            stderr_path,
        )
    try:
        base_exec._validate_process_logs(stdout_path, stderr_path, required_sentinel=required_sentinel)
    except Exception as exc:
        return False, str(exc), stdout_path, stderr_path

    combined = "\n".join(
        p.read_text(encoding="utf-8", errors="replace") for p in (stdout_path, stderr_path) if p.is_file()
    )
    audit_bad = _AUDIT_NONZERO_ERRORS_RE.search(combined)
    if audit_bad is not None:
        return (
            False,
            f"native CAD AUDIT reported {audit_bad.group(1)} error(s) during verification",
            stdout_path,
            stderr_path,
        )
    return True, "ok", stdout_path, stderr_path


def _plot_layouts_via_console(
    installation: NativeCADInstallation,
    *,
    source_cad_file: Path,
    layouts: Sequence[str],
    stage_dir: Path,
    merged_pdf_dest: Path,
    sentinel: str,
    timeout_seconds: float,
) -> tuple[bool, str]:
    staged_in = stage_dir / f"plot_input{source_cad_file.suffix.lower()}"
    shutil.copyfile(source_cad_file, staged_in)

    plot_blocks: list[str] = []
    page_files: list[Path] = []
    for idx, layout_name in enumerate(layouts):
        safe_scr_layout = format_scr_plot_layout(layout_name)
        page_name = f"page_{idx:03d}.pdf"
        page_files.append(stage_dir / page_name)
        plot_blocks.append(
            f"_.-PLOT\n_No\n{safe_scr_layout}\n\nDWG To PDF.pc3\n_Yes\n{page_name}\n_No\n_Yes\n"
        )

    scr = (
        "_.AUDIT\n_Yes\n"
        + "".join(plot_blocks)
        + f'(princ "\\n{sentinel}\\n")\n'
        + "_.QUIT\n_No\n"
    )
    ok, msg, _, _ = _run_console_script(
        installation,
        stage_dir=stage_dir,
        input_file=staged_in,
        script_text=scr,
        required_sentinel=sentinel,
        timeout_seconds=timeout_seconds,
    )
    if not ok:
        return False, msg

    base_exec = _get_base_exec()
    for p in page_files:
        try:
            base_exec._validate_pdf(p)
        except Exception as exc:
            return False, f"plotted page invalid ({p.name}): {exc}"

    _merge_single_page_pdfs(page_files, merged_pdf_dest)
    base_exec._validate_pdf(merged_pdf_dest)
    return True, "ok"


def run_formal_delivery_verification(
    source_dxf: Path | str,
    *,
    output_dir: Path | str,
    task_work_dir: Path | str | None = None,
    delivered_dwg: Path | str | None = None,
    delivered_pdf: Path | str | None = None,
    output_stem: str | None = None,
    evidence_filename: str = "delivery-evidence.json",
    plot_layouts: Sequence[str] | Literal["auto", "all"] | None = "auto",
    driver_preference: Literal["auto", "autocad", "zwcad", "gstarcad", "opensource"] = "autocad",
    ctb_path: Path | str | None = None,
    allowed_versions: Sequence[str] | None = None,
    configured_path: Path | None = None,
    bbox_tolerance_mm: float = 0.5,
    timeout_seconds: float = 120.0,
) -> dict[str, Any]:
    """Execute or validate the 4-part formal DWG/PDF delivery evidence chain and bind to file SHA-256s."""
    started = time.monotonic()
    src_dxf = Path(source_dxf).expanduser().resolve(strict=True)
    _validate_dxf_file(src_dxf)
    src_dxf_sha = sha256_file(src_dxf)

    out_root = Path(output_dir).expanduser().resolve()
    _reject_reparse_components(out_root, "output_dir")
    out_root.mkdir(parents=True, exist_ok=True)

    work_root = (
        Path(task_work_dir).expanduser().resolve()
        if task_work_dir is not None
        else out_root / ".delivery-work"
    )
    _reject_reparse_components(work_root, "task_work_dir")
    work_root.mkdir(parents=True, exist_ok=True)

    stem = output_stem or src_dxf.stem
    safe_ev_name = Path(evidence_filename).name or "delivery-evidence.json"
    if str(driver_preference or "").strip().lower() == "opensource":
        from .vector_pdf_delivery import run_opensource_vector_delivery_verification

        return run_opensource_vector_delivery_verification(
            src_dxf,
            out_root,
            output_stem=stem,
            evidence_filename=safe_ev_name,
            plot_layouts=plot_layouts,
            ctb_source=ctb_path or "gb-standard.ctb",
        )

    layouts = resolve_plot_layouts(src_dxf, plot_layouts)
    rep_summary = _summarize_representative_entities(src_dxf)

    installation, skip_reason, err_code = select_preferred_installation(
        driver_preference=driver_preference,
        allowed_versions=tuple(allowed_versions) if allowed_versions is not None else None,
        configured_path=configured_path,
        require_3dsolid=False,
        allow_oda=False,
    )
    # Fallback to `auto` if `autocad` specifically wasn't found yet another trusted console CAD is installed
    if installation is None and driver_preference == "autocad":
        installation, _, _ = select_preferred_installation(
            driver_preference="auto",
            allowed_versions=tuple(allowed_versions) if allowed_versions is not None else None,
            configured_path=configured_path,
            require_3dsolid=False,
            allow_oda=False,
        )

    if installation is None or installation.console_exe is None:
        pending_checks = {
            cid: {
                "id": cid,
                "status": "pending_confirmation",
                "summary": skip_reason or "No trusted native CAD console (e.g. AutoCAD 2023 accoreconsole.exe) detected.",
                "missing_evidence": [cid],
            }
            for cid in ALL_FORMAL_DELIVERY_CHECKS
        }
        dwg_p = Path(delivered_dwg).expanduser().resolve() if delivered_dwg else None
        pdf_p = Path(delivered_pdf).expanduser().resolve() if delivered_pdf else None
        report = {
            "schema": DELIVERY_EVIDENCE_SCHEMA,
            "status": "pending_confirmation",
            "source_dxf_sha256": src_dxf_sha,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "duration_seconds": round(time.monotonic() - started, 4),
            "driver": {
                "requested": driver_preference,
                "driver_id": None,
                "product_name": None,
                "version": None,
                "status": err_code or "not-installed",
                "reason": skip_reason,
            },
            "plot_layouts": layouts,
            "bound_files": {
                "source_dxf": {
                    "path": str(src_dxf),
                    "sha256": src_dxf_sha,
                    "size": src_dxf.stat().st_size,
                },
                "delivered_dwg": (
                    {
                        "path": str(dwg_p),
                        "sha256": sha256_file(dwg_p),
                        "size": dwg_p.stat().st_size,
                    }
                    if dwg_p and dwg_p.is_file()
                    else None
                ),
                "delivered_pdf": (
                    {
                        "path": str(pdf_p),
                        "sha256": sha256_file(pdf_p),
                        "size": pdf_p.stat().st_size,
                    }
                    if pdf_p and pdf_p.is_file()
                    else None
                ),
            },
            "representative_entities": rep_summary,
            "checks": pending_checks,
            "missing_evidence": list(ALL_FORMAL_DELIVERY_CHECKS),
        }
        ev_path = out_root / safe_ev_name
        ev_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        report["evidence_path"] = str(ev_path)
        return report

    with tempfile.TemporaryDirectory(prefix="delivery-", dir=work_root) as tmp_root_str:
        tmp_root = Path(tmp_root_str)

        # Step 0: Produce or validate initial delivered DWG + delivered PDF
        pub_dwg: Path
        pub_pdf: Path
        if delivered_dwg is not None and Path(delivered_dwg).is_file():
            pub_dwg = Path(delivered_dwg).expanduser().resolve(strict=True)
        else:
            s_conv = tmp_root / "00_convert_dwg"
            s_conv.mkdir()
            in_dxf = s_conv / "input.dxf"
            shutil.copyfile(src_dxf, in_dxf)
            conv_scr = (
                "_.AUDIT\n_Yes\n_.QSAVE\n"
                "_.SAVEAS\n2018\ndrawing.dwg\n"
                f'(princ "\\n{PLOT_CONVERT_SENTINEL}\\n")\n'
                "_.QUIT\n"
            )
            ok, msg, _, _ = _run_console_script(
                installation,
                stage_dir=s_conv,
                input_file=in_dxf,
                script_text=conv_scr,
                required_sentinel=PLOT_CONVERT_SENTINEL,
                timeout_seconds=timeout_seconds,
            )
            if not ok:
                return _failed_delivery_report(
                    out_root,
                    src_dxf,
                    src_dxf_sha,
                    installation,
                    layouts,
                    rep_summary,
                    started,
                    failed_stage="initial_dwg_save",
                    reason=msg,
                    evidence_filename=safe_ev_name,
                )
            dwg_cand = s_conv / "drawing.dwg"
            _validate_dwg_header(dwg_cand)
            pub_dwg = _publish_output_safe(dwg_cand, out_root / f"{stem}.dwg")

        dwg_header = _validate_dwg_header(pub_dwg)
        pub_dwg_sha_initial = sha256_file(pub_dwg)

        if delivered_pdf is not None and Path(delivered_pdf).is_file():
            pub_pdf = Path(delivered_pdf).expanduser().resolve(strict=True)
            _get_base_exec()._validate_pdf(pub_pdf)
        else:
            s_plot1 = tmp_root / "00_plot_primary"
            s_plot1.mkdir()
            staged_pdf1 = s_plot1 / "delivered.pdf"
            ok_plot1, msg_plot1 = _plot_layouts_via_console(
                installation,
                source_cad_file=pub_dwg,
                layouts=layouts,
                stage_dir=s_plot1,
                merged_pdf_dest=staged_pdf1,
                sentinel=PLOT_CONVERT_SENTINEL,
                timeout_seconds=timeout_seconds,
            )
            if not ok_plot1:
                return _failed_delivery_report(
                    out_root,
                    src_dxf,
                    src_dxf_sha,
                    installation,
                    layouts,
                    rep_summary,
                    started,
                    failed_stage="primary_pdf_plot",
                    reason=msg_plot1,
                    evidence_filename=safe_ev_name,
                )
            pub_pdf = _publish_output_safe(staged_pdf1, out_root / f"{stem}.pdf")

        pub_pdf_sha = sha256_file(pub_pdf)
        checks_out: dict[str, dict[str, Any]] = {}

        # Check 1: Save-then-Reopen + Native AUDIT (`dwg_reopen_audit`)
        s_reopen = tmp_root / "01_reopen_audit"
        s_reopen.mkdir()
        reopen_dwg = s_reopen / "reopen.dwg"
        shutil.copyfile(pub_dwg, reopen_dwg)
        reopen_scr = (
            "_.AUDIT\n_Yes\n"
            f'(princ "\\n{REOPEN_AUDIT_SENTINEL}\\n")\n'
            "_.QUIT\n_No\n"
        )
        ok_reopen, msg_reopen, _, _ = _run_console_script(
            installation,
            stage_dir=s_reopen,
            input_file=reopen_dwg,
            script_text=reopen_scr,
            required_sentinel=REOPEN_AUDIT_SENTINEL,
            timeout_seconds=timeout_seconds,
        )
        checks_out["dwg_reopen_audit"] = {
            "id": "dwg_reopen_audit",
            "status": "passed" if ok_reopen else "failed",
            "summary": (
                f"Saved DWG ({dwg_header}) reopened cleanly in {installation.product_name} with 0 AUDIT errors."
                if ok_reopen
                else f"Reopen audit failed: {msg_reopen}"
            ),
            "dwg_sha256": pub_dwg_sha_initial,
            "missing_evidence": [] if ok_reopen else ["dwg_reopen_audit"],
        }

        # Check 2: Representative Object Editability on a disposable copy (`representative_object_editability`)
        s_edit = tmp_root / "02_editability_probe"
        s_edit.mkdir()
        probe_dwg = s_edit / "probe_copy.dwg"
        shutil.copyfile(pub_dwg, probe_dwg)
        edit_scr = (
            "_.AUDIT\n_Yes\n"
            "_.MOVE\n_All\n\n0,0,0\n10,0,0\n"
            "_.REGENALL\n"
            "_.AUDIT\n_Yes\n"
            "_.SAVEAS\n2018\nprobed_edited.dwg\n"
            "_.DXFOUT\nprobed_edited.dxf\n_Version\n2018\n16\n"
            f'(princ "\\n{EDITABILITY_PROBE_SENTINEL}\\n")\n'
            "_.QUIT\n_Yes\n"
        )
        ok_edit_proc, msg_edit_proc, _, _ = _run_console_script(
            installation,
            stage_dir=s_edit,
            input_file=probe_dwg,
            script_text=edit_scr,
            required_sentinel=EDITABILITY_PROBE_SENTINEL,
            timeout_seconds=timeout_seconds,
        )
        published_dwg_untouched = sha256_file(pub_dwg) == pub_dwg_sha_initial
        edit_metrics: dict[str, Any] = {
            "published_dwg_untouched": published_dwg_untouched,
            "exploded_dimension_count": len(rep_summary["exploded_dimension_issues"]),
            "tampered_dimension_count": len(rep_summary["tampered_dimension_issues"]),
        }
        edit_ok = False
        edit_summary = msg_edit_proc
        if ok_edit_proc and published_dwg_untouched:
            probed_dxf = s_edit / "probed_edited.dxf"
            probed_dwg = s_edit / "probed_edited.dwg"
            try:
                _validate_dwg_header(probed_dwg)
                _validate_dxf_file(probed_dxf)
                shift_info = _detect_coordinate_shift_after_probe(src_dxf, probed_dxf, shift_dx=10.0)
                edit_metrics.update(shift_info)
                has_exploded = len(rep_summary["exploded_dimension_issues"]) > 0
                has_tampered = len(rep_summary["tampered_dimension_issues"]) > 0
                edit_ok = (
                    bool(shift_info["shifted"])
                    and bool(shift_info["entity_counts_preserved"])
                    and not has_exploded
                    and not has_tampered
                )
                if edit_ok:
                    edit_summary = (
                        "Disposable DWG copy edited (`MOVE` + `REGENALL` + `SAVEAS` + `DXFOUT`), "
                        "native entity types preserved without explosion, and published DWG SHA-256 remained untouched."
                    )
                else:
                    reasons: list[str] = []
                    if not shift_info["shifted"]:
                        reasons.append("representative entities did not respond to native MOVE")
                    if not shift_info["entity_counts_preserved"]:
                        reasons.append("entity counts changed unexpectedly after native edit")
                    if has_exploded:
                        reasons.append("exploded fake dimension fragments detected")
                    if has_tampered:
                        reasons.append("tampered dimension text override detected")
                    edit_summary = "Representative editability check failed: " + "; ".join(reasons)
            except Exception as exc:
                edit_ok = False
                edit_summary = f"Post-edit DWG/DXF validation failed: {exc}"
        elif not published_dwg_untouched:
            edit_summary = "CRITICAL: published DWG SHA-256 changed during disposable editability probe!"

        checks_out["representative_object_editability"] = {
            "id": "representative_object_editability",
            "status": "passed" if edit_ok else "failed",
            "summary": edit_summary,
            "metrics": edit_metrics,
            "missing_evidence": [] if edit_ok else ["representative_object_editability"],
        }

        # Check 3: Native DXF Readback & Structural Equivalence (`dxf_readback_equivalence`)
        s_dxfout = tmp_root / "03_dxf_readback"
        s_dxfout.mkdir()
        dxfout_in = s_dxfout / "saved.dwg"
        shutil.copyfile(pub_dwg, dxfout_in)
        dxfout_scr = (
            "_.AUDIT\n_Yes\n"
            "_.DXFOUT\nreadback.dxf\n_Version\n2018\n16\n"
            f'(princ "\\n{_DXFOUT_SENTINEL}\\n")\n'
            "_.QUIT\n_No\n"
        )
        ok_dxfout, msg_dxfout, _, _ = _run_console_script(
            installation,
            stage_dir=s_dxfout,
            input_file=dxfout_in,
            script_text=dxfout_scr,
            required_sentinel=_DXFOUT_SENTINEL,
            timeout_seconds=timeout_seconds,
        )
        rt_ok = False
        rt_payload: dict[str, Any] = {}
        rt_summary = msg_dxfout
        if ok_dxfout:
            readback_dxf = s_dxfout / "readback.dxf"
            try:
                _validate_dxf_file(readback_dxf)
                rt_report = verify_dxf_structural_equivalence(
                    src_dxf,
                    readback_dxf,
                    bbox_tolerance_mm=bbox_tolerance_mm,
                )
                rt_payload = rt_report.to_dict()
                rt_ok = rt_report.status == "passed"
                rt_summary = (
                    "Native DXFOUT readback matches source DXF layers, blocks, layouts, styles, entity counts, and extents."
                    if rt_ok
                    else f"DXF readback structural mismatch ({len(rt_report.issues)} issue(s))."
                )
            except Exception as exc:
                rt_ok = False
                rt_summary = f"DXF readback verification error: {exc}"

        checks_out["dxf_readback_equivalence"] = {
            "id": "dxf_readback_equivalence",
            "status": "passed" if rt_ok else "failed",
            "summary": rt_summary,
            "roundtrip_report": rt_payload,
            "missing_evidence": [] if rt_ok else ["dxf_readback_equivalence"],
        }

        # Check 4: Independent Multi-Page PDF Re-Plot & Page-by-Page Comparison (`pdf_independent_replot_compare`)
        s_replot = tmp_root / "04_independent_replot"
        s_replot.mkdir()
        replot_pdf = s_replot / "independent_replot.pdf"
        ok_replot, msg_replot = _plot_layouts_via_console(
            installation,
            source_cad_file=pub_dwg,
            layouts=layouts,
            stage_dir=s_replot,
            merged_pdf_dest=replot_pdf,
            sentinel=REPLOT_VERIFY_SENTINEL,
            timeout_seconds=timeout_seconds,
        )
        pdf_cmp_ok = False
        pdf_cmp_payload: dict[str, Any] = {}
        pdf_cmp_summary = msg_replot
        if ok_replot:
            pdf_cmp_payload = compare_pdf_pages_independent(
                pub_pdf,
                replot_pdf,
                expected_page_count=len(layouts),
            )
            pdf_cmp_ok = pdf_cmp_payload["status"] == "passed"
            pdf_cmp_summary = (
                f"Independent re-plot matched delivered PDF across all {pdf_cmp_payload['page_count']} page(s)."
                if pdf_cmp_ok
                else f"Independent PDF page comparison failed ({len(pdf_cmp_payload.get('issues', []))} issue(s))."
            )

        checks_out["pdf_independent_replot_compare"] = {
            "id": "pdf_independent_replot_compare",
            "status": "passed" if pdf_cmp_ok else "failed",
            "summary": pdf_cmp_summary,
            "comparison": pdf_cmp_payload,
            "missing_evidence": [] if pdf_cmp_ok else ["pdf_independent_replot_compare"],
        }

        # Final SHA-256 immutability assertion across all bound deliverables
        final_dwg_sha = sha256_file(pub_dwg)
        final_pdf_sha = sha256_file(pub_pdf)
        final_dxf_sha = sha256_file(src_dxf)
        hashes_intact = (
            final_dwg_sha == pub_dwg_sha_initial
            and final_pdf_sha == pub_pdf_sha
            and final_dxf_sha == src_dxf_sha
        )

        all_passed = hashes_intact and all(
            checks_out[cid]["status"] == "passed" for cid in ALL_FORMAL_DELIVERY_CHECKS
        )
        missing_ev = [
            cid for cid in ALL_FORMAL_DELIVERY_CHECKS if checks_out[cid]["status"] != "passed"
        ]

        pub_pdf_digest = compute_pdf_stream_digest(pub_pdf)
        report = {
            "schema": DELIVERY_EVIDENCE_SCHEMA,
            "status": "passed" if all_passed else "failed",
            "source_dxf_sha256": final_dxf_sha,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "duration_seconds": round(time.monotonic() - started, 4),
            "driver": {
                "requested": driver_preference,
                "driver_id": installation.driver_id,
                "product_name": installation.product_name,
                "version": installation.version,
                "release_code": installation.release_code,
                "console_exe": str(installation.console_exe),
                "status": "executed",
            },
            "plot_layouts": layouts,
            "pdf_stream_digest": pub_pdf_digest,
            "bound_files": {
                "source_dxf": {
                    "path": str(src_dxf),
                    "sha256": final_dxf_sha,
                    "size": src_dxf.stat().st_size,
                },
                "delivered_dwg": {
                    "path": str(pub_dwg),
                    "sha256": final_dwg_sha,
                    "size": pub_dwg.stat().st_size,
                    "dwg_header": dwg_header,
                },
                "delivered_pdf": {
                    "path": str(pub_pdf),
                    "sha256": final_pdf_sha,
                    "size": pub_pdf.stat().st_size,
                    "page_count": pub_pdf_digest["page_count"],
                    "pdf_stream_digest": pub_pdf_digest,
                },
            },
            "representative_entities": rep_summary,
            "checks": checks_out,
            "missing_evidence": missing_ev,
        }
        ev_path = out_root / safe_ev_name
        ev_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        report["evidence_path"] = str(ev_path)
        return report


def _failed_delivery_report(
    out_root: Path,
    src_dxf: Path,
    src_dxf_sha: str,
    installation: NativeCADInstallation,
    layouts: list[str],
    rep_summary: dict[str, Any],
    started: float,
    *,
    failed_stage: str,
    reason: str,
    evidence_filename: str = "delivery-evidence.json",
) -> dict[str, Any]:
    checks_out = {
        cid: {
            "id": cid,
            "status": "failed",
            "summary": f"Aborted at {failed_stage}: {reason}",
            "missing_evidence": [cid],
        }
        for cid in ALL_FORMAL_DELIVERY_CHECKS
    }
    report: dict[str, Any] = {
        "schema": DELIVERY_EVIDENCE_SCHEMA,
        "status": "failed",
        "source_dxf_sha256": src_dxf_sha,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "duration_seconds": round(time.monotonic() - started, 4),
        "failed_stage": failed_stage,
        "error": reason,
        "driver": {
            "driver_id": installation.driver_id,
            "product_name": installation.product_name,
            "version": installation.version,
            "release_code": installation.release_code,
            "console_exe": str(installation.console_exe),
            "status": "failed",
        },
        "plot_layouts": layouts,
        "bound_files": {
            "source_dxf": {
                "path": str(src_dxf),
                "sha256": src_dxf_sha,
                "size": src_dxf.stat().st_size,
            },
            "delivered_dwg": None,
            "delivered_pdf": None,
        },
        "representative_entities": rep_summary,
        "checks": checks_out,
        "missing_evidence": list(ALL_FORMAL_DELIVERY_CHECKS),
    }
    ev_path = out_root / (Path(evidence_filename).name or "delivery-evidence.json")
    ev_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    report["evidence_path"] = str(ev_path)
    return report


def _is_safe_contained_evidence_file(raw_path: str | Path, allowed_roots: Sequence[Path]) -> Path | None:
    s_raw = str(raw_path or "").strip()
    if not s_raw:
        return None
    cand = Path(s_raw).expanduser()
    if ".." in cand.parts:
        return None
    if not cand.is_absolute():
        return None
    try:
        if cand.is_symlink():
            return None
        resolved = cand.resolve(strict=False)
    except OSError:
        return None
    for root in allowed_roots:
        try:
            root_res = root.resolve(strict=False)
            rel = resolved.relative_to(root_res)
        except (OSError, ValueError):
            continue
        cur = root_res
        has_link = False
        try:
            if cur.is_symlink():
                continue
            for part in rel.parts:
                cur = cur / part
                if cur.is_symlink():
                    has_link = True
                    break
        except OSError:
            continue
        if not has_link:
            return resolved
    return None


_VALID_DWG_RELEASES = frozenset(
    {"AC1012", "AC1014", "AC1015", "AC1018", "AC1021", "AC1024", "AC1027", "AC1032"}
)
_PDF_PAINT_OPS_RE = re.compile(rb"(?:^|[\s\])>}])(?:S|s|f\*?|F|B\*?|b\*?|Tj|TJ|'|\x22|Do|BI)(?=[\s\[(<{/]|$)")


def _extract_page_raw_stream_bytes(page: Any) -> bytes:
    contents = page.get_contents()
    if contents is None:
        return b""
    try:
        raw = contents.get_data()
        if isinstance(raw, bytes):
            return raw
    except Exception:
        pass
    parts: list[bytes] = []
    for item in contents:
        obj = item.get_object() if hasattr(item, "get_object") else item
        if hasattr(obj, "get_data"):
            parts.append(obj.get_data())
    return b"\n".join(parts)


def compute_pdf_stream_digest(pdf_path: Path | str) -> dict[str, Any]:
    """Parse `pdf_path` with `PdfReader` and return a deterministic structural painted-stream digest."""
    resolved = Path(pdf_path).expanduser().resolve(strict=True)
    reader = PdfReader(str(resolved))
    if len(reader.pages) < 1:
        raise ValueError(f"PDF has 0 pages: {resolved.name}")
    pages_summary: list[dict[str, Any]] = []
    total_stream_bytes = 0
    total_paint_ops = 0
    leaf_tokens: list[str] = []
    for idx, pg in enumerate(reader.pages, start=1):
        stream_bytes = _extract_page_raw_stream_bytes(pg)
        stream_len = len(stream_bytes)
        paint_ops = len(_PDF_PAINT_OPS_RE.findall(stream_bytes)) if stream_bytes else 0
        page_sha = hashlib.sha256(stream_bytes).hexdigest()
        mb = pg.mediabox
        w_pt = round(float(mb.right) - float(mb.left), 2)
        h_pt = round(float(mb.top) - float(mb.bottom), 2)
        total_stream_bytes += stream_len
        total_paint_ops += paint_ops
        pages_summary.append(
            {
                "page": idx,
                "size_pt": [w_pt, h_pt],
                "stream_bytes": stream_len,
                "paint_ops": paint_ops,
                "stream_sha256": page_sha,
            }
        )
        leaf_tokens.append(f"{idx}:{w_pt}:{h_pt}:{stream_len}:{paint_ops}:{page_sha}")
    if total_stream_bytes <= 0 or total_paint_ops <= 0:
        raise ValueError(f"PDF contains no painted content stream operators: {resolved.name}")
    merkle_root = hashlib.sha256("|".join(leaf_tokens).encode("utf-8")).hexdigest()
    return {
        "schema": "cad-pdf-stream-digest/v1",
        "page_count": len(pages_summary),
        "total_stream_bytes": total_stream_bytes,
        "total_paint_ops": total_paint_ops,
        "digest_sha256": merkle_root,
        "pages": pages_summary,
    }


def _verify_dwg_structural_integrity(path: Path) -> str:
    """Validate DWG magic version, minimum structural length (>=128 B), and non-zero section/header table."""
    magic_str = _validate_dwg_header(path)
    if magic_str not in _VALID_DWG_RELEASES:
        raise ValueError(f"unsupported DWG version {magic_str!r}")
    fsize = path.stat().st_size
    if fsize < 128:
        raise ValueError(f"DWG file truncated below minimum section header size ({fsize} < 128 bytes)")
    with path.open("rb") as fh:
        probe = fh.read(min(fsize, 512))
    if not any(b != 0 for b in probe[6:]):
        raise ValueError("DWG file contains zero-filled forged header/section table")
    return magic_str


def verify_delivery_evidence_freshness(
    evidence_or_path: dict[str, Any] | Path | str,
    *,
    expected_dxf_sha256: str | None = None,
    allowed_roots: Sequence[Path | str] | None = None,
) -> dict[str, Any]:
    """Validate that a `delivery-evidence.json` record still matches current on-disk file SHA-256 digests."""
    ev_path: Path | None = None
    if isinstance(evidence_or_path, (Path, str)):
        ev_path = Path(evidence_or_path).expanduser().resolve(strict=True)
        payload = json.loads(ev_path.read_text(encoding="utf-8"))
    else:
        payload = dict(evidence_or_path)

    if payload.get("schema") != DELIVERY_EVIDENCE_SCHEMA:
        return {
            "fresh": False,
            "status": "failed",
            "reason": f"unsupported delivery evidence schema: {payload.get('schema')!r}",
            "mismatches": ["invalid_schema"],
        }

    eff_roots: list[Path] = []
    if allowed_roots is not None:
        eff_roots.extend(Path(r).expanduser().resolve(strict=False) for r in allowed_roots)
    if ev_path is not None:
        eff_roots.append(ev_path.parent)
        if ev_path.parent.name.endswith("_delivery"):
            eff_roots.append(ev_path.parent.parent)

    bound = payload.get("bound_files") or {}
    mismatches: list[str] = []
    status = payload.get("status")
    if status not in ("passed", "failed", "pending_confirmation"):
        mismatches.append("invalid_delivery_status")
    if status == "passed":
        checks = payload.get("checks") or {}
        for key in ALL_FORMAL_DELIVERY_CHECKS:
            check = checks.get(key) if isinstance(checks, dict) else None
            if not isinstance(check, dict) or check.get("status") != "passed" or check.get("missing_evidence"):
                mismatches.append(f"{key}:missing_passing_result")
        if payload.get("missing_evidence"):
            mismatches.append("passed_with_missing_evidence")

    source_dxf_resolved: Path | None = None
    for key in ("source_dxf", "delivered_dwg", "delivered_pdf"):
        entry = bound.get(key)
        if entry is None:
            if payload.get("status") == "passed":
                mismatches.append(f"{key}:missing_binding")
            continue
        if not isinstance(entry, dict) or not entry.get("path"):
            mismatches.append(f"{key}:invalid_binding")
            continue
        raw_entry_path = str(entry["path"])
        if not eff_roots:
            # Refuse to act as an arbitrary filesystem / SHA-256 oracle on unanchored dict payloads
            mismatches.append(f"{key}:path_outside_allowed_roots")
            continue
        key_roots = eff_roots if key == "source_dxf" else [
            r for r in eff_roots if not (ev_path is not None and ev_path.parent.name.endswith("_delivery") and r == ev_path.parent.parent and allowed_roots is None)
        ] or eff_roots
        safe_fpath = _is_safe_contained_evidence_file(raw_entry_path, key_roots)
        if safe_fpath is None:
            mismatches.append(f"{key}:path_outside_allowed_roots")
            continue
        fpath = safe_fpath
        if not fpath.is_file():
            mismatches.append(f"{key}:file_missing:{fpath.name}")
            continue

        suffix_l = fpath.suffix.lower()
        if key == "source_dxf":
            if suffix_l != ".dxf":
                mismatches.append("source_dxf:invalid_extension")
                continue
            source_dxf_resolved = fpath.resolve(strict=False)
        elif key == "delivered_dwg":
            if suffix_l != ".dwg":
                mismatches.append("delivered_dwg:invalid_extension")
                continue
            if source_dxf_resolved is not None and fpath.resolve(strict=False) == source_dxf_resolved:
                mismatches.append("delivered_dwg:aliasing_source_dxf")
                continue
            try:
                _verify_dwg_structural_integrity(fpath)
            except Exception:
                mismatches.append("delivered_dwg:invalid_dwg_header")
                continue
        elif key == "delivered_pdf":
            if suffix_l != ".pdf":
                mismatches.append("delivered_pdf:invalid_extension")
                continue
            if source_dxf_resolved is not None and fpath.resolve(strict=False) == source_dxf_resolved:
                mismatches.append("delivered_pdf:aliasing_source_dxf")
                continue
            try:
                with fpath.open("rb") as pdf_fh:
                    pdf_head = pdf_fh.read(1024)
            except OSError:
                pdf_head = b""
            if b"%PDF-" not in pdf_head:
                mismatches.append("delivered_pdf:invalid_pdf_header")
                continue
            try:
                live_pdf_digest = compute_pdf_stream_digest(fpath)
            except Exception:
                mismatches.append("delivered_pdf:invalid_pdf_structure")
                continue
            rec_pages = entry.get("page_count")
            if isinstance(rec_pages, int) and rec_pages > 0 and live_pdf_digest["page_count"] != rec_pages:
                mismatches.append("delivered_pdf:page_count_mismatch")
            rec_digest = entry.get("pdf_stream_digest") or payload.get("pdf_stream_digest")
            if isinstance(rec_digest, dict) and rec_digest.get("digest_sha256"):
                if str(rec_digest["digest_sha256"]).lower() != live_pdf_digest["digest_sha256"].lower():
                    mismatches.append("delivered_pdf:stream_digest_mismatch")

        actual_sha = sha256_file(fpath)
        if actual_sha.lower() != str(entry.get("sha256", "")).lower():
            mismatches.append(f"{key}:sha256_mismatch")
        if key == "source_dxf":
            top_src_sha = payload.get("source_dxf_sha256")
            if isinstance(top_src_sha, str) and top_src_sha and actual_sha.lower() != top_src_sha.lower():
                mismatches.append("source_dxf:top_level_sha256_mismatch")
            if expected_dxf_sha256 is not None and actual_sha.lower() != expected_dxf_sha256.lower():
                mismatches.append("source_dxf:target_mismatch")

    if mismatches:
        return {
            "fresh": False,
            "status": "failed",
            "reason": "delivery evidence invalidated by file hash mismatch or missing artifact",
            "mismatches": mismatches,
        }

    return {
        "fresh": True,
        "status": payload.get("status", "pending_confirmation"),
        "mismatches": [],
        "missing_evidence": list(payload.get("missing_evidence") or []),
    }
