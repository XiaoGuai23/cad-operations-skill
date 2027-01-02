"""Formal DWG/PDF delivery evidence chain (`cad-delivery-evidence/v1`).

The default open-source path uses verified offline readback and two independent PDF
renderers. File evidence does not establish interactive desktop behavior.
An explicit native acceptance driver performs the following checks on copies
and binds the results to the exact SHA-256 digests of the artifacts.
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

Optional desktop checks support AutoCAD (2021-2026), ZWCAD, and GstarCAD console drivers.
When no native CAD console is installed, returns `status="pending_confirmation"` with explicit
`missing_evidence` rather than falsely claiming a native pass.
"""

from __future__ import annotations

from collections import Counter, OrderedDict
from collections.abc import Iterator, Mapping, Sequence
import copy
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import hmac
from io import BytesIO
import json
from math import hypot, isfinite
import os
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
import re
import shutil
import stat
import subprocess
import tempfile
from threading import Lock
import time
from typing import Any, Literal, NamedTuple
import unicodedata

import ezdxf
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ContentStream

from cad_skill_core.autocad.models import _reject_reparse_components
from cad_skill_core.revision.common import atomic_write_text, sha256_file
from cad_skill_core.revision.dwg_ecosystem import (
    compute_dwg_structure_digest,
    compute_dxf_entity_graph_digest,
)

from .models import (
    NativeCADInstallation,
    format_scr_plot_layout,
    validate_safe_plot_layout_name,
)
from .native_ops import (
    _DXFOUT_SENTINEL,
    _checked_output_stem,
    _get_base_exec,
    _hold_installation_binaries,
    _minimal_driver_env,
    _publish_output_safe,
    _validate_dwg_header,
    _validate_dxf_file,
)
from .offline_engines import ALTERNATE, PRIMARY, SHARP
from .registry import select_preferred_installation
from .roundtrip import EDIT_GEOMETRY_SCHEMA, _edit_geometry_check, _layer_state_check, verify_dxf_structural_equivalence
from .vendors import build_console_command

DELIVERY_EVIDENCE_SCHEMA = "cad-delivery-evidence/v1"
OFFLINE_ENGINE_DRIVERS = {PRIMARY: PRIMARY, ALTERNATE: PRIMARY, SHARP: SHARP}


def _matched_offline_engines(driver: dict, reopened: dict) -> bool:
    """The command that wrote the file and the one that read it may differ."""
    keys = ("engine_id", "readback_driver_id", "readback_engine_id")
    if (driver.get("version") != "1.2" and not any(k in driver or k in reopened for k in keys)
            and driver.get("driver_id") != "acadsharp"):
        return True  # Older receipts did not record the individual CLIs.
    writer, reader = driver.get("engine_id"), driver.get("readback_engine_id")
    return (
        isinstance(writer, str) and writer in OFFLINE_ENGINE_DRIVERS
        and isinstance(reader, str) and reader in OFFLINE_ENGINE_DRIVERS
        and driver.get("requested") == "opensource"
        and driver.get("driver_id") == OFFLINE_ENGINE_DRIVERS[writer]
        and driver.get("readback_driver_id") == OFFLINE_ENGINE_DRIVERS[reader]
        and driver.get("fallback_used") is (writer != PRIMARY or reader != PRIMARY)
        and all(reopened.get(key) == driver[key] for key in keys)
        and (reopened.get("conversion_reused") is not True or writer == reader == "libredwg")
        and ("dimdec_evidence_sha256" not in reopened or OFFLINE_ENGINE_DRIVERS[reader] == "libredwg")
    )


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

_AUDIT_ERRORS_RE = re.compile(
    r"(?:total\s+errors\s+found|(?:共)?(?:找到|发现)的错误总数|错误总数)\s*[:：=]?\s*(\d{1,12})"
    r"|(?:共)?(?:找到|发现)\s*(\d{1,12})\s*(?:个|处)?错误",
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


def _delivery_json_path(root: Path, name: str) -> Path:
    dest = root / name
    if (not name or Path(name).name != name or dest.suffix.casefold() != ".json"
            or any(c in name for c in ("/", "\\", ":"))):
        raise ValueError("Delivery evidence must use a separate JSON filename")
    _reject_reparse_components(dest, "delivery_evidence")
    return dest


def publish_companion_evidence(source: Path, destination: Path, digest: str) -> None:
    """Copy only the checked evidence bytes, never write through a link to a drawing."""
    data = source.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Delivery evidence changed before publication")
    if source.resolve() == destination:
        return
    dest = _delivery_json_path(destination.parent, destination.name)
    # Preserve bytes (including BOM and line endings) and replace the directory entry.
    with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".delivery-", delete=False) as stream:
        tmp = Path(stream.name)
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def resolve_plot_layouts(
    source_dxf: Path,
    plot_layouts: Sequence[str] | Literal["auto", "all"] | None = None,
    *,
    dxf_doc: Any | None = None,
) -> list[str]:
    """Resolve ordered plot layout names from `source_dxf` without duplicating layouts or permitting injection."""
    doc = dxf_doc if dxf_doc is not None else ezdxf.readfile(source_dxf)
    available = {layout.name.casefold(): layout.name for layout in doc.layouts}
    if plot_layouts is None or plot_layouts in ("auto", "all"):
        non_model: list[str] = []
        for layout in doc.layouts:
            if layout.name.casefold() == "model":
                continue
            # Never discard a Unicode sheet just because a console script is ASCII-only.
            name = _safe_layout_token(layout.name)
            if plot_layouts == "all" or any(
                ent.dxftype() != "VIEWPORT" or ent.dxf.id != 1 for ent in layout
            ):
                non_model.append(name)
        if plot_layouts == "all":
            return ["Model", *non_model]
        return non_model or ["Model"]
    if isinstance(plot_layouts, str):
        plot_layouts = [plot_layouts]
    resolved: list[str] = []
    seen: set[str] = set()
    for raw in plot_layouts:
        name = _safe_layout_token(raw)
        tok = available.get(name.casefold())
        if tok is None:
            raise ValueError(f"Requested layout {name!r} does not exist in {source_dxf.name}")
        tok = _safe_layout_token(tok)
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


_FAST_VEC_COMMENT_RE = re.compile(rb"%[^\r\n]*")
_FAST_SIMPLE_PAREN_STR_RE = re.compile(rb"\((?:\\.|[^\\()])*\)")
_FAST_HEX_STR_RE = re.compile(rb"<[^>]*>")
_ENGINEERING_TEXT = re.compile(r"[\u3400-\u9fff⌀∅ØøΦφ±°]")
_SYMBOL_VALUE = re.compile(r"[⌀∅ØøΦφ±][ \t]*[+-]?\d+(?:\.\d+)?|\d+(?:\.\d+)?[ \t]*°")
_CJK_PAIRS = re.compile(r"(?=([\u3400-\u9fff]{2}))")
_NUMBERED_LABEL = re.compile(r"[A-Za-z]*[+-]?\d+(?:\.\d+)?")


def _matches_source_labels(expected: Sequence[str], printed: str) -> bool:
    """Check source glyphs as well as paired values, independently of PDF text run order."""
    original = "\n".join(expected)
    compact = "".join(original.split())
    actual = "".join(printed.split())
    if compact != actual:
        # ReportLab is searchable even when the independent layout uses outlines.
        # Equal bags of glyphs alone cannot distinguish DN105 from DN150.
        if Counter(compact) != Counter(actual):
            return False
        if Counter(_NUMBERED_LABEL.findall(original)) != Counter(_NUMBERED_LABEL.findall(printed)):
            return False
    if not _ENGINEERING_TEXT.search(original):
        return True
    # Keep Chinese word order within a label while allowing layout-dependent run order.
    pairs = Counter(_CJK_PAIRS.findall(original))
    if pairs and pairs - Counter(_CJK_PAIRS.findall(actual)):
        return False
    # A page may contain both Ø and ⌀. Swapping their associated sizes must still fail.
    def measurements(text: str) -> Counter:
        return Counter("".join(val.split()) for val in _SYMBOL_VALUE.findall(text))

    values = measurements(original)
    return not values or not (values - measurements(printed))


def _resolve_inherited_pdf_attr(page_obj: Any, attr_name: str, *, max_depth: int = 16) -> Any:
    """Walk `page_obj` and ancestor `/Parent` `/Pages` nodes per ISO 32000-1 §7.7.3.4."""
    cur = page_obj.get_object() if hasattr(page_obj, "get_object") else page_obj
    visited: set[int] = set()
    for _ in range(max_depth):
        if not isinstance(cur, Mapping):
            break
        obj_key = id(cur)
        if obj_key in visited:
            break
        visited.add(obj_key)
        if attr_name in cur:
            val = cur[attr_name]
            return val.get_object() if hasattr(val, "get_object") else val
        parent_ref = cur.get("/Parent")
        if parent_ref is None:
            break
        try:
            cur = parent_ref.get_object() if hasattr(parent_ref, "get_object") else parent_ref
        except Exception:
            break
    return None


def _resolve_effective_page_rotate(page_obj: Any) -> int:
    """Resolve effective page `/Rotate` (degrees mod 360), inheriting from parent `/Pages` nodes."""
    raw_rot = _resolve_inherited_pdf_attr(page_obj, "/Rotate")
    if raw_rot is None:
        return 0
    try:
        return int(raw_rot) % 360
    except (TypeError, ValueError):
        return 0


def _resolve_effective_page_resources(page_obj: Any, *, max_depth: int = 16) -> dict[str, Any]:
    """Resolve effective page `/Resources` dict, merging inherited `/Pages` resources (child overrides parent)."""
    chain: list[Mapping[str, Any]] = []
    cur = page_obj.get_object() if hasattr(page_obj, "get_object") else page_obj
    visited: set[int] = set()
    for _ in range(max_depth):
        if not isinstance(cur, Mapping):
            break
        obj_key = id(cur)
        if obj_key in visited:
            break
        visited.add(obj_key)
        if "/Resources" in cur:
            try:
                res_raw = cur["/Resources"]
                res_d = res_raw.get_object() if hasattr(res_raw, "get_object") else res_raw
                if isinstance(res_d, Mapping):
                    chain.append(res_d)
            except Exception:
                pass
        parent_ref = cur.get("/Parent")
        if parent_ref is None:
            break
        try:
            cur = parent_ref.get_object() if hasattr(parent_ref, "get_object") else parent_ref
        except Exception:
            break
    if not chain:
        return {}
    if len(chain) == 1:
        return dict(chain[0])
    merged: dict[str, Any] = {}
    for res_d in reversed(chain):
        for rk, rv in res_d.items():
            ks = str(rk)
            rv_obj = rv.get_object() if hasattr(rv, "get_object") else rv
            if ks in merged and isinstance(merged[ks], Mapping) and isinstance(rv_obj, Mapping):
                sub_m = dict(merged[ks])
                sub_m.update(rv_obj)
                merged[ks] = sub_m
            else:
                merged[ks] = dict(rv_obj) if isinstance(rv_obj, Mapping) else rv
    return merged


_FAST_STATE_OP_FIND_RE = re.compile(
    rb"(?<![A-Za-z0-9_.*+-])(?:cm|CS|cs|gs|ri|RG|rg|Tf|TL|Tc|Tw|Tz|Ts|Tr|[dKkwJjMGgi])(?![A-Za-z0-9_*])"
)
_STATE_INITIALS = bytes(int(ch in b"cCgrRTdKkwJjMGi") for ch in range(256))
_INLINE_INITIALS = bytes(int(ch in b"qQcT") for ch in range(256))
_FAST_WHITE_BG_RECT_RE = re.compile(
    rb"(?<![A-Za-z0-9_.*+-])(?:1(?:\.0+)?\s+1(?:\.0+)?\s+1(?:\.0+)?\s+(rg)|1(?:\.0+)?\s+(g))\s+"
    rb"[+-]?(?:\d+\.?\d*|\.\d+)\s+[+-]?(?:\d+\.?\d*|\.\d+)\s+[+-]?(?:\d+\.?\d*|\.\d+)\s+[+-]?(?:\d+\.?\d*|\.\d+)\s+"
    rb"re\s+(f\*?)(?![A-Za-z0-9_*])"
)
_FAST_CLIP_RECT_RE = re.compile(
    rb"(?<![A-Za-z0-9_.*+-])[+-]?(?:\d+\.?\d*|\.\d+)\s+[+-]?(?:\d+\.?\d*|\.\d+)\s+"
    rb"[+-]?(?:\d+\.?\d*|\.\d+)\s+[+-]?(?:\d+\.?\d*|\.\d+)\s+re\s+(W\*?)\s+n(?![A-Za-z0-9_*])"
)
_FAST_ALPHA_OP_RE = re.compile(rb"[A-Za-z*]+")
_PURE_XY_PAIR_OPS = frozenset(
    {b"m", b"l", b"c", b"v", b"y", b"h", b"S", b"s", b"B", b"B*", b"b", b"b*", b"f", b"F", b"f*", b"q", b"Q"}
)
_STROKE_COMMIT_OPS = frozenset({b"S", b"s", b"B", b"B*", b"b", b"b*", b"f", b"F", b"f*"})
_HARMLESS_BEGINPATH_N_RE = re.compile(rb"(?:^|(?<=[SsbBfF*]))(?P<mid>(?:\s+|[qQ](?![A-Za-z*]))*)\bn(?![A-Za-z*])")
_DIGIT_TO_SPACE_TRANS = bytes.maketrans(b"0123456789.+-", b" " * 13)
_ALPHA_TO_SPACE_TRANS = bytes.maketrans(
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz*",
    b" " * 53,
)


def _strip_rects_around_re_occurrences(cleaned: bytes, extra_ops: Counter[bytes] | None = None) -> bytes | None:
    """Strip white canvas background rects and clip rects in O(count('re')) without scanning numeric streams."""
    pos_search = 0
    out_parts: list[bytes] = []
    last_emit = 0
    n_len = len(cleaned)
    while True:
        idx_re = cleaned.find(b"re", pos_search)
        if idx_re < 0:
            break
        # Check word boundaries around `re`
        prev_ok = idx_re == 0 or cleaned[idx_re - 1] in b" \t\r\n\x0c\x00"
        next_ok = idx_re + 2 >= n_len or cleaned[idx_re + 2] in b" \t\r\n\x0c\x00"
        if not (prev_ok and next_ok):
            pos_search = idx_re + 2
            continue
        win_s = max(last_emit, idx_re - 192)
        win_e = min(n_len, idx_re + 32)
        window = cleaned[win_s:win_e]
        m_w = _FAST_WHITE_BG_RECT_RE.search(window)
        if m_w is not None and (win_s + m_w.start()) <= idx_re < (win_s + m_w.end()):
            if extra_ops is not None:
                extra_ops[m_w.group(1) or m_w.group(2)] += 1
                extra_ops[b"re"] += 1
                extra_ops[m_w.group(3)] += 1
            out_parts.append(cleaned[last_emit : win_s + m_w.start()])
            out_parts.append(b" ")
            last_emit = win_s + m_w.end()
            pos_search = last_emit
            continue
        m_c = _FAST_CLIP_RECT_RE.search(window)
        if m_c is not None and (win_s + m_c.start()) <= idx_re < (win_s + m_c.end()):
            if extra_ops is not None:
                extra_ops[b"re"] += 1
                extra_ops[m_c.group(1)] += 1
                extra_ops[b"n"] += 1
            out_parts.append(cleaned[last_emit : win_s + m_c.start()])
            out_parts.append(b" ")
            last_emit = win_s + m_c.end()
            pos_search = last_emit
            continue
        return None
    if last_emit == 0:
        return cleaned
    out_parts.append(cleaned[last_emit:])
    return b"".join(out_parts)


def _state_matches(data: bytes, pattern: re.Pattern[bytes], initials: bytes) -> Iterator[re.Match[bytes]]:
    """Skip long coordinate runs before applying the full PDF token-boundary checks."""
    if len(data) < 16384:
        yield from pattern.finditer(data)
        return
    candidates = data.translate(initials)
    pos = candidates.find(b"\x01")
    while pos >= 0:
        match = pattern.match(data, pos)
        if match is not None:
            yield match
            pos = match.end()
        else:
            pos += 1
        pos = candidates.find(b"\x01", pos)


def _strip_stroke_state_ops_for_numpy(cleaned: bytes, extra_ops: Counter[bytes] | None = None) -> bytes | None:
    """Strip graphics-state operators and operands in O(state_ops) without digit regex backtracking."""
    if b"re" in cleaned:
        stripped_re = _strip_rects_around_re_occurrences(cleaned, extra_ops)
        if stripped_re is None:
            return None
        cleaned = stripped_re

    out_chunks: list[bytes] = []
    prev_cut = 0
    ws = b" \t\r\n\x0c\x00"
    for m in _state_matches(cleaned, _FAST_STATE_OP_FIND_RE, _STATE_INITIALS):
        op = m.group(0)
        pos = m.start()
        if pos < prev_cut:
            return None
        if op == b"d":
            while pos > prev_cut and cleaned[pos - 1] in ws:
                pos -= 1
            ph_end = pos
            while pos > prev_cut and cleaned[pos - 1] not in ws and cleaned[pos - 1] != 93:
                pos -= 1
            if pos == ph_end:
                return None
            try:
                float(cleaned[pos:ph_end])
            except ValueError:
                return None
            while pos > prev_cut and cleaned[pos - 1] in ws:
                pos -= 1
            if pos <= prev_cut or cleaned[pos - 1] != 93:
                return None
            br_open = cleaned.rfind(b"[", prev_cut, pos)
            if br_open < 0:
                return None
            span_s = br_open
        else:
            n_args = (
                6
                if op == b"cm"
                else (
                    4
                    if op in (b"K", b"k")
                    else (3 if op in (b"RG", b"rg") else (2 if op == b"Tf" else 1))
                )
            )
            args_rev: list[bytes] = []
            cur = pos
            for _ in range(n_args):
                while cur > prev_cut and cleaned[cur - 1] in ws:
                    cur -= 1
                t_end = cur
                while cur > prev_cut and cleaned[cur - 1] not in ws:
                    cur -= 1
                if cur == t_end:
                    return None
                args_rev.append(cleaned[cur:t_end])
            span_s = cur
            if op in (b"CS", b"cs", b"gs", b"ri"):
                if not args_rev[0].startswith(b"/"):
                    return None
            elif op == b"Tf":
                if not args_rev[1].startswith(b"/"):
                    return None
                try:
                    float(args_rev[0])
                except ValueError:
                    return None
            elif op == b"cm":
                try:
                    vals = [float(x) for x in reversed(args_rev)]
                except ValueError:
                    return None
                if (
                    vals[0] != 1.0
                    or vals[1] != 0.0
                    or vals[2] != 0.0
                    or vals[3] != 1.0
                    or vals[4] != 0.0
                    or vals[5] != 0.0
                ):
                    return None
            else:
                try:
                    fvals = [float(x) for x in reversed(args_rev)]
                except ValueError:
                    return None
                if op == b"rg" and fvals[0] >= 0.99 and fvals[1] >= 0.99 and fvals[2] >= 0.99:
                    return None
                if op == b"g" and fvals[0] >= 0.99:
                    return None
                if op == b"k" and fvals[0] <= 0.01 and fvals[1] <= 0.01 and fvals[2] <= 0.01 and fvals[3] <= 0.01:
                    return None
        if extra_ops is not None:
            extra_ops[op] += 1
        out_chunks.append(cleaned[prev_cut:span_s])
        out_chunks.append(b" ")
        prev_cut = m.end()
    if prev_cut == 0:
        return cleaned
    out_chunks.append(cleaned[prev_cut:])
    return b"".join(out_chunks)


def _repeat_axes(tokens: list[bytes]) -> tuple[Any, Any] | None:
    """Keep ordered samples and reduce only redundant numeric conversions for bounds.

    The tail contributes to min/max and finiteness, never to sample order.
    A byte-exact duplicate contributes the same value. Mixed signs of zero
    can affect a NumPy reduction, so retain the original order in that case.
    """
    if not 8192 <= len(tokens) <= 512 * 1024 or len(tokens) % 2 or len(set(tokens[2048:4096])) > 1024:
        return None
    import numpy as np

    axes = []
    for start in (0, 1):
        unique = dict.fromkeys(tokens[start + 2048::2])
        if len(unique) > len(tokens) // 4:
            return None
        axis = np.asarray(tokens[start:2048:2] + list(unique), dtype=np.float64)
        if (np.signbit(axis) & (axis == 0)).any():
            return None
        axes.append(axis)
    return axes[0], axes[1]


def _fast_scan_pure_vector_stream(
    raw_data: bytes,
    *,
    compute_exact_fingerprint: bool = False,
) -> dict[str, Any] | None:
    """Fast C-tokenized scanner for pure vector PDF content streams (no Tj/TJ/Do/BI/string literals)."""
    if (
        b"Tj" in raw_data
        or b"TJ" in raw_data
        or b"Do" in raw_data
        or b"BI" in raw_data
        or b"(" in raw_data
        or b"<" in raw_data
    ):
        return None
    cleaned = _FAST_VEC_COMMENT_RE.sub(b" ", raw_data) if b"%" in raw_data else raw_data

    # Ultra-fast NumPy C coordinate scan for large identity-CTM vector streams (`fast_cross_engine=True`)
    if not compute_exact_fingerprint and len(cleaned) > 16384:
        try:
            import numpy as _np_vec

            extra_state_ops: Counter[bytes] = Counter()
            stripped_st = _strip_stroke_state_ops_for_numpy(cleaned, extra_state_ops)
            if stripped_st is not None and b"/" not in stripped_st:
                first_n = stripped_st.find(b"n")
                if first_n >= 0:
                    # No possible matches before the first begin-path prefix.
                    pos = first_n
                    while pos and stripped_st[pos - 1] in b" \t\n\r\v\fqQ":
                        pos -= 1
                    chunks = []
                    cut = 0
                    for match in _HARMLESS_BEGINPATH_N_RE.finditer(stripped_st, pos):
                        chunks.append(stripped_st[cut : match.end() - 1])
                        chunks.append(b" ")
                        cut = match.end()
                        extra_state_ops[b"n"] += 1
                    if cut:
                        chunks.append(stripped_st[cut:])
                        stripped_st = b"".join(chunks)
                op_tokens_list = stripped_st.translate(_DIGIT_TO_SPACE_TRANS).split()
                operators = Counter(op_tokens_list)
                if operators and operators.keys() <= _PURE_XY_PAIR_OPS:
                    last_path_op = next((op for op in reversed(op_tokens_list) if op not in (b"q", b"Q")), None)
                    if last_path_op in _STROKE_COMMIT_OPS:
                        op_cnt_np = operators + extra_state_ops
                        vec_ops_np = sum(v for k, v in op_cnt_np.items() if k in _VECTOR_PATH_OPS)
                        num_only = stripped_st.translate(_ALPHA_TO_SPACE_TRANS)
                        repeat = None
                        if len(num_only) <= 8 * 1024 * 1024:
                            numbers = num_only.split()
                            repeat = _repeat_axes(numbers)
                            if repeat is None:
                                arr_xy = _np_vec.asarray(numbers, dtype=_np_vec.float64)
                            del numbers
                        else:
                            # Avoid a large transient list of coordinate tokens.
                            arr_xy = _np_vec.fromstring(num_only.decode("ascii"), dtype=_np_vec.float64, sep=" ")
                        if repeat is not None:
                            xs_np, ys_np = repeat
                            finite = _np_vec.isfinite(xs_np).all() and _np_vec.isfinite(ys_np).all()
                        else:
                            xs_np = arr_xy[0::2]
                            ys_np = arr_xy[1::2]
                            finite = arr_xy.size >= 2 and arr_xy.size % 2 == 0 and _np_vec.isfinite(arr_xy).all()
                        if finite:
                            bb_np = [
                                round(float(xs_np.min()), 2),
                                round(float(ys_np.min()), 2),
                                round(float(xs_np.max()), 2),
                                round(float(ys_np.max()), 2),
                            ]
                            n_samp = min(1024, xs_np.size)
                            samp_pts = [
                                (round(float(xs_np[k]), 2), round(float(ys_np[k]), 2))
                                for k in range(n_samp)
                            ]
                            return {
                                "vector_op_count": vec_ops_np,
                                "sample_path_pts": samp_pts,
                                "path_bbox_pt": bb_np,
                                "content_bbox_pt": bb_np,
                                "operator_counts": {k.decode("ascii"): v for k, v in sorted(op_cnt_np.items())},
                                "content_signature_sha256": hashlib.sha256(cleaned).hexdigest(),
                            }
        except Exception:
            pass
    tokens = cleaned.replace(b"[", b" [ ").replace(b"]", b" ] ").replace(b"/", b" /").split()
    op_counter_b: Counter[bytes] = Counter()
    vector_op_count = 0
    path_min_x = float("inf")
    path_min_y = float("inf")
    path_max_x = float("-inf")
    path_max_y = float("-inf")
    has_pts = False
    sample_cap = 2048 if (not compute_exact_fingerprint and len(raw_data) > 32768) else 16384
    sample_path_pts: list[tuple[float, float]] = []

    ident = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    ctm = ident
    is_ident_ctm = True
    fill_rgb = (0.0, 0.0, 0.0)
    gstack: list[tuple[tuple[float, float, float, float, float, float], bool, tuple[float, float, float]]] = []
    nums: list[float] = []
    pend_min_x = float("inf")
    pend_min_y = float("inf")
    pend_max_x = float("-inf")
    pend_max_y = float("-inf")
    has_pend = False
    pending_sample: list[tuple[float, float]] = []
    fp = hashlib.sha256()
    if not compute_exact_fingerprint:
        fp.update(cleaned)

    def _stage_pt(lx: float, ly: float) -> None:
        nonlocal pend_min_x, pend_min_y, pend_max_x, pend_max_y, has_pend
        if is_ident_ctm:
            gx, gy = lx, ly
        else:
            gx = ctm[0] * lx + ctm[2] * ly + ctm[4]
            gy = ctm[1] * lx + ctm[3] * ly + ctm[5]
        if isfinite(gx) and isfinite(gy):
            if gx < pend_min_x:
                pend_min_x = gx
            if gx > pend_max_x:
                pend_max_x = gx
            if gy < pend_min_y:
                pend_min_y = gy
            if gy > pend_max_y:
                pend_max_y = gy
            has_pend = True
            if len(sample_path_pts) + len(pending_sample) < sample_cap:
                pending_sample.append((gx, gy))

    def _commit_pending(*, is_fill_only: bool = False) -> None:
        nonlocal path_min_x, path_min_y, path_max_x, path_max_y, has_pts
        nonlocal pend_min_x, pend_min_y, pend_max_x, pend_max_y, has_pend
        if not has_pend:
            return
        if not (is_fill_only and fill_rgb[0] >= 0.99 and fill_rgb[1] >= 0.99 and fill_rgb[2] >= 0.99):
            if pend_min_x < path_min_x:
                path_min_x = pend_min_x
            if pend_max_x > path_max_x:
                path_max_x = pend_max_x
            if pend_min_y < path_min_y:
                path_min_y = pend_min_y
            if pend_max_y > path_max_y:
                path_max_y = pend_max_y
            has_pts = True
            if pending_sample and len(sample_path_pts) < sample_cap:
                rem = sample_cap - len(sample_path_pts)
                for gx, gy in pending_sample[:rem]:
                    sample_path_pts.append((round(gx, 2), round(gy, 2)))
        pend_min_x = pend_min_y = float("inf")
        pend_max_x = pend_max_y = float("-inf")
        has_pend = False
        pending_sample.clear()

    for tok in tokens:
        c0 = tok[0]
        if (48 <= c0 <= 57) or c0 in (43, 45, 46):
            try:
                nums.append(float(tok))
                continue
            except ValueError:
                pass
        if c0 in (91, 93, 47):
            continue
        op_counter_b[tok] += 1
        if tok in _VECTOR_PATH_OPS:
            vector_op_count += 1
        if tok == b"q":
            gstack.append((ctm, is_ident_ctm, fill_rgb))
        elif tok == b"Q":
            if gstack:
                ctm, is_ident_ctm, fill_rgb = gstack.pop()
        elif tok == b"cm" and len(nums) >= 6:
            m6 = (nums[-6], nums[-5], nums[-4], nums[-3], nums[-2], nums[-1])
            if all(isfinite(v) for v in m6):
                ctm = _mat_mul_2d(ctm, m6)
                is_ident_ctm = ctm == ident
        elif tok == b"rg" and len(nums) >= 3:
            fill_rgb = (nums[-3], nums[-2], nums[-1])
        elif tok == b"g" and len(nums) >= 1:
            fill_rgb = (nums[-1], nums[-1], nums[-1])
        elif tok == b"k" and len(nums) >= 4:
            inv_k = max(0.0, 1.0 - nums[-1])
            fill_rgb = ((1.0 - nums[-4]) * inv_k, (1.0 - nums[-3]) * inv_k, (1.0 - nums[-2]) * inv_k)
        elif tok in (b"m", b"l") and len(nums) >= 2:
            _stage_pt(nums[-2], nums[-1])
        elif tok == b"re" and len(nums) >= 4:
            rx, ry, rw, rh = nums[-4], nums[-3], nums[-2], nums[-1]
            _stage_pt(rx, ry)
            _stage_pt(rx + rw, ry)
            _stage_pt(rx + rw, ry + rh)
            _stage_pt(rx, ry + rh)
        elif tok in (b"v", b"y") and len(nums) >= 4:
            _stage_pt(nums[-4], nums[-3])
            _stage_pt(nums[-2], nums[-1])
        elif tok == b"c" and len(nums) >= 6:
            _stage_pt(nums[-6], nums[-5])
            _stage_pt(nums[-4], nums[-3])
            _stage_pt(nums[-2], nums[-1])
        elif tok in (b"S", b"s", b"B", b"B*", b"b", b"b*"):
            _commit_pending(is_fill_only=False)
        elif tok in (b"f", b"F", b"f*"):
            _commit_pending(is_fill_only=True)
        elif tok == b"n":
            pend_min_x = pend_min_y = float("inf")
            pend_max_x = pend_max_y = float("-inf")
            has_pend = False
            pending_sample.clear()
        if compute_exact_fingerprint:
            op_s = tok.decode("latin1", "replace")
            norm_ops = [f"{round(v, 2):.2f}" for v in nums if isfinite(v)]
            fp.update(f"{op_s}:{'|'.join(norm_ops)}\n".encode("utf-8"))
        nums.clear()

    bbox_pt = (
        [round(path_min_x, 2), round(path_min_y, 2), round(path_max_x, 2), round(path_max_y, 2)]
        if has_pts
        else None
    )
    return {
        "vector_op_count": vector_op_count,
        "sample_path_pts": sample_path_pts,
        "path_bbox_pt": bbox_pt,
        "content_bbox_pt": bbox_pt,
        "operator_counts": {k.decode("latin1", "replace"): v for k, v in sorted(op_counter_b.items())},
        "content_signature_sha256": fp.hexdigest(),
    }


_PDF_SPLIT_DELIMS = frozenset(b" \t\r\n\x0c\x00()<>[]{}/%")
_PDF_NUM_PAT_BYTES = rb"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?"
_PDF_NAME_PAT_BYTES = rb"/[^\s\x00()<>[\]{}/%]+"
_VEC_INLINE_GSTATE_OP_RE = re.compile(
    rb"(?<![A-Za-z0-9_.*+-/])(?:q|Q|cm|Tf|TL|Tc|Tw|Tz|Ts|Tr)(?=$|[\s\[/%])"
)
_VEC_DO_OR_BI_RE = re.compile(rb"(?:(?<=^)|(?<=[\s\]]))(?:Do|BI)(?=$|[\s\[/%])")


def _extract_inline_gstate_tokens(clean_chunk: bytes) -> list[bytes]:
    """Extract `q`, `Q`, `<6 nums> cm`, `/Name <sz> Tf`, and `<num> TL|Tc|Tw|Tz|Ts|Tr` in O(state_ops)."""
    ws = b" \t\r\n\x0c\x00"
    out: list[bytes] = []
    for m_gs in _state_matches(clean_chunk, _VEC_INLINE_GSTATE_OP_RE, _INLINE_INITIALS):
        op = m_gs.group(0)
        if op == b"q" or op == b"Q":
            out.append(op)
            continue
        n_need = 6 if op == b"cm" else (2 if op == b"Tf" else 1)
        cur = m_gs.start()
        toks_rev: list[bytes] = []
        ok = True
        for idx_a in range(n_need):
            while cur > 0 and clean_chunk[cur - 1] in ws:
                cur -= 1
            te = cur
            while cur > 0 and clean_chunk[cur - 1] not in _PDF_SPLIT_DELIMS:
                cur -= 1
            if op == b"Tf" and idx_a == 1 and cur > 0 and clean_chunk[cur - 1] == 47:
                cur -= 1
            if cur == te:
                ok = False
                break
            tok_a = clean_chunk[cur:te]
            if op == b"Tf" and idx_a == 1:
                if not tok_a.startswith(b"/"):
                    ok = False
                    break
            else:
                try:
                    float(tok_a)
                except ValueError:
                    ok = False
                    break
            toks_rev.append(tok_a)
        if ok:
            toks_rev.reverse()
            toks_rev.append(op)
            out.append(b" ".join(toks_rev))
    return out


def _find_next_top_level_bt(data: bytes, start: int) -> int:
    """Find next genuine `BT` operator outside `%` comments, `(...)` strings, `<...>` hex, and `/Names`."""
    n = len(data)
    cand = data.find(b"BT", start)
    if cand == -1:
        return -1
    pre = data[start:cand]
    if b"%" not in pre and b"(" not in pre and b"<" not in pre:
        while cand != -1:
            before_ok = cand == 0 or (data[cand - 1] in _PDF_SPLIT_DELIMS and data[cand - 1] != 47)
            after_ok = cand + 2 >= n or data[cand + 2] in _PDF_SPLIT_DELIMS
            if before_ok and after_ok:
                return cand
            nxt = data.find(b"BT", cand + 2)
            if nxt == -1:
                return -1
            mid = data[cand + 2 : nxt]
            if b"%" in mid or b"(" in mid or b"<" in mid:
                start = cand + 2
                break
            cand = nxt
        else:
            return -1

    i = start
    while i < n:
        ch = data[i]
        if ch in (0, 9, 10, 12, 13, 32, 91, 93, 123, 125):
            i += 1
            continue
        if ch == 37:  # '%' comment
            while i < n and data[i] not in (10, 13):
                i += 1
            continue
        if ch == 40:  # '(' string literal outside BT..ET -> bail via -2
            return -2
        if ch == 60:  # '<' hex or '<<' outside BT..ET -> bail via -2
            return -2
        if ch == 47:  # '/Name'
            i += 1
            while i < n and data[i] not in _PDF_SPLIT_DELIMS:
                i += 1
            continue
        t0 = i
        while i < n and data[i] not in _PDF_SPLIT_DELIMS:
            i += 1
        tok = data[t0:i]
        if tok == b"BT":
            return t0
        if tok in (b"Do", b"BI"):
            return -2
    return -1


_FAST_BT_ET_SCAN_RE = re.compile(
    rb"%[^\r\n]*|\((?:\\.|[^\\()])*\)|<<|>>|<[^>]*>|/[^\s()<>\[\]{}/%]+|[()<>]|[^\s()<>\[\]{}/%]+"
)


_SIMPLE_TEXT_BODY = re.compile(rb"(?:[^%<>()]++|\((?:[^\\()]++|\\.)*+\))*+")


def _find_matching_top_level_et(data: bytes, start_after_bt: int) -> int:
    """Scan inside `BT ... ET` tracking `(...)` paren depth (with `\\` escapes), `<...>`, `%`, and `/Name`."""
    n = len(data)
    pos = start_after_bt
    # A delimited first ET is unambiguous if the entire prefix consists
    # of plain operators and balanced, non-nested literal strings. Leave
    # comments, hex, nested strings and unsupported operators to the lexer.
    end = data.find(b"ET", pos)
    if (end > pos >= 0 and data[end-1] in b" \t\r\n\f\v"
            and (end + 2 == n or data[end+2] in b" \t\r\n\f\v")
            and data.find(b"Do", pos, end) < 0 and data.find(b"BI", pos, end) < 0
            and _SIMPLE_TEXT_BODY.fullmatch(data, pos, end)):
        return end
    while pos < n:
        it = _FAST_BT_ET_SCAN_RE.finditer(data, pos)
        resumed = False
        for m in it:
            tok = m.group(0)
            c0 = tok[0]
            if c0 == 37 or c0 == 47:  # '%...' or '/Name'
                continue
            if c0 == 40:  # '('
                if len(tok) >= 2 and tok[-1] == 41:
                    continue
                j = m.start() + 1
                depth = 1
                while j < n and depth > 0:
                    b = data[j]
                    if b == 92:
                        j += 2
                        continue
                    if b == 40:
                        depth += 1
                    elif b == 41:
                        depth -= 1
                    j += 1
                pos = j
                resumed = True
                break
            if c0 == 60:  # '<'
                if tok == b"<":
                    return -1
                continue
            if c0 == 62 or c0 == 41:
                continue
            if tok == b"ET":
                return m.start()
            if tok in (b"Do", b"BI"):
                return -1
        if not resumed:
            break
    return -1


def _split_vector_and_text_streams_with_segments(
    raw_data: bytes,
) -> tuple[bytes, bytes, list[tuple[bool, bytes]]] | None:
    """Split a mixed vector+text PDF stream into `(pure_vector_bytes, gstate_and_bt_et_bytes, ordered_segments)`."""
    if b"BT" not in raw_data:
        return None
    vec_parts: list[bytes] = []
    txt_parts: list[bytes] = []
    segments: list[tuple[bool, bytes]] = []
    pos = 0
    saw_bt = False
    unclosed_before_bt = 0
    while True:
        idx_bt = _find_next_top_level_bt(raw_data, pos)
        if idx_bt == -2:
            return None

        chunk = raw_data[pos:] if idx_bt == -1 else raw_data[pos:idx_bt]
        if chunk:
            clean_chunk = _FAST_VEC_COMMENT_RE.sub(b" ", chunk) if b"%" in chunk else chunk
            if b"(" in clean_chunk or b"<" in clean_chunk:
                return None
            if (b"Do" in clean_chunk or b"BI" in clean_chunk) and _VEC_DO_OR_BI_RE.search(clean_chunk):
                return None
            vec_parts.append(chunk)
            segments.append((False, clean_chunk))
            if (
                b"cm" in clean_chunk
                or b"q" in clean_chunk
                or b"Q" in clean_chunk
                or b"T" in clean_chunk
            ):
                # Cancel matched `q ... Q` frames completely contained within this vector chunk
                # while preserving active `q`/`Q`/`cm` and pre-`BT` text state (`Tf`/`TL`/`Tc`/`Tw`/`Tz`/`Ts`/`Tr`).
                local_emitted: list[bytes] = []
                open_frames: list[list[bytes]] = []
                for tok_gs in _extract_inline_gstate_tokens(clean_chunk):
                    if tok_gs == b"q":
                        open_frames.append([b"q"])
                    elif tok_gs == b"Q":
                        if open_frames:
                            open_frames.pop()
                        elif unclosed_before_bt > 0:
                            unclosed_before_bt -= 1
                            local_emitted.append(b"Q")
                    else:
                        if open_frames:
                            open_frames[-1].append(tok_gs)
                        elif idx_bt != -1:
                            local_emitted.append(tok_gs)
                if local_emitted:
                    txt_parts.extend(local_emitted)
                if idx_bt != -1 and open_frames:
                    for fr in open_frames:
                        txt_parts.extend(fr)
                    unclosed_before_bt += len(open_frames)
        if idx_bt == -1:
            break
        saw_bt = True
        idx_et = _find_matching_top_level_et(raw_data, idx_bt + 2)
        if idx_et == -1:
            return None
        bt_seg = raw_data[idx_bt : idx_et + 2]
        txt_parts.append(bt_seg)
        segments.append((True, bt_seg))
        pos = idx_et + 2

    if not saw_bt:
        return None
    vec_joined = b"\n".join(vec_parts)
    vec_check = _FAST_VEC_COMMENT_RE.sub(b" ", vec_joined) if b"%" in vec_joined else vec_joined
    if b"(" in vec_check or b"<" in vec_check:
        return None
    return vec_joined, b"\n".join(txt_parts), segments


def _split_vector_and_text_streams_for_fast_cross_engine(raw_data: bytes) -> tuple[bytes, bytes] | None:
    """Split a large mixed vector+text PDF stream into `(pure_vector_bytes, gstate_and_bt_et_bytes)`."""
    res = _split_vector_and_text_streams_with_segments(raw_data)
    if res is None:
        return None
    return res[0], res[1]


def _compute_fast_hybrid_stream_fingerprint(
    segments: Sequence[tuple[bool, bytes]],
    reader: PdfReader,
) -> str:
    """Compute exact `ContentStream`-equivalent `content_signature_sha256` over `(is_bt_et, bytes)` segments."""
    from pypdf.generic import DecodedStreamObject

    fp = hashlib.sha256()
    for is_bt, seg in segments:
        if not seg:
            continue
        if not is_bt:
            toks = seg.replace(b"[", b" [ ").replace(b"]", b" ] ").replace(b"/", b" /").split()
            in_arr = False
            arr: list[str] = []
            ops: list[str] = []
            for tk in toks:
                if tk == b"[":
                    in_arr = True
                    arr = []
                    continue
                if tk == b"]":
                    in_arr = False
                    ops.append("[" + ", ".join(arr) + "]")
                    continue
                c0 = tk[0]
                if c0 == 47:
                    s_nm = tk.decode("latin1", "replace")
                    if in_arr:
                        arr.append(repr(s_nm))
                    else:
                        ops.append(s_nm)
                    continue
                if (48 <= c0 <= 57) or c0 in (43, 45, 46):
                    try:
                        fv = float(tk)
                        if in_arr:
                            s_tk = tk.lstrip(b"+")
                            is_int_tok = s_tk.lstrip(b"-").isdigit()
                            arr.append(str(int(tk)) if is_int_tok else str(fv))
                        elif isfinite(fv):
                            ops.append(f"{round(fv, 2):.2f}")
                        else:
                            ops.append(str(fv))
                        continue
                    except ValueError:
                        pass
                op_name = tk.decode("latin1", "replace")
                fp.update(f"{op_name}:{'|'.join(ops)}\n".encode("utf-8", "replace"))
                ops.clear()
        else:
            st_b = DecodedStreamObject()
            st_b.set_data(seg)
            cs_b = ContentStream(st_b, reader)
            for operands, operator in cs_b.operations:
                op_b = operator if isinstance(operator, bytes) else str(operator).encode("latin1", "replace")
                op_name = op_b.decode("latin1", "replace")
                norm_ops = [
                    f"{round(float(o), 2):.2f}"
                    if isinstance(o, (int, float)) and isfinite(float(o))
                    else str(o)
                    for o in operands
                ]
                fp.update(f"{op_name}:{'|'.join(norm_ops)}\n".encode("utf-8", "replace"))
    return fp.hexdigest()


def _unescape_pdf_paren_raw(raw_inner: bytes) -> bytes:
    """Unescape PDF `(...)` literal string bytes into raw byte values."""
    if b"\\" not in raw_inner:
        return raw_inner
    out = bytearray()
    i = 0
    n = len(raw_inner)
    while i < n:
        b = raw_inner[i]
        if b != 92:  # '\\'
            out.append(b)
            i += 1
            continue
        i += 1
        if i >= n:
            break
        esc = raw_inner[i]
        if esc == 110:
            out.append(10)
            i += 1
        elif esc == 114:
            out.append(13)
            i += 1
        elif esc == 116:
            out.append(9)
            i += 1
        elif esc == 98:
            out.append(8)
            i += 1
        elif esc == 102:
            out.append(12)
            i += 1
        elif esc == 13:
            i += 2 if (i + 1 < n and raw_inner[i + 1] == 10) else 1
        elif esc == 10:
            i += 1
        elif 48 <= esc <= 55:
            oct_v = esc - 48
            i += 1
            for _ in range(2):
                if i < n and 48 <= raw_inner[i] <= 55:
                    oct_v = (oct_v << 3) | (raw_inner[i] - 48)
                    i += 1
                else:
                    break
            out.append(oct_v & 0xFF)
        else:
            out.append(esc)
            i += 1
    return bytes(out)


_CMAP_BFCHAR_BLOCK_RE = re.compile(rb"beginbfchar\s+(.*?)\s*endbfchar", re.DOTALL)
_CMAP_BFRANGE_BLOCK_RE = re.compile(rb"beginbfrange\s+(.*?)\s*endbfrange", re.DOTALL)
_CMAP_HEX_PAIR_RE = re.compile(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>")
_CMAP_RANGE_ITEM_RE = re.compile(
    rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(?:<([0-9A-Fa-f]+)>|\[(.*?)\])",
    re.DOTALL,
)
_CMAP_HEX_TOKEN_RE = re.compile(rb"<([0-9A-Fa-f]+)>")


_SINGLE_BYTE_WINANSI_CMAP: dict[int, str] = {
    b: bytes([b]).decode("cp1252", errors="ignore") for b in range(32, 256)
}


def _parse_font_tounicode_cmaps(res_dict: Mapping[str, Any]) -> dict[bytes, tuple[int, dict[int, str]]]:
    """Parse `/ToUnicode` CMaps (and standard 1-byte `/Type1`/`/TrueType` encodings) from `res_dict['/Font']`."""
    out: dict[bytes, tuple[int, dict[int, str]]] = {}
    if not isinstance(res_dict, Mapping) or "/Font" not in res_dict:
        return out
    fonts_raw = res_dict["/Font"]
    fonts_d = fonts_raw.get_object() if hasattr(fonts_raw, "get_object") else fonts_raw
    if not isinstance(fonts_d, Mapping):
        return out
    for fk, fv in fonts_d.items():
        try:
            fk_b = str(fk).encode("latin-1", errors="ignore")
            if not fk_b.startswith(b"/"):
                fk_b = b"/" + fk_b
            f_obj = fv.get_object() if hasattr(fv, "get_object") else fv
            if not isinstance(f_obj, Mapping):
                continue
            if "/ToUnicode" not in f_obj:
                sub_t = str(f_obj.get("/Subtype") or "")
                enc_raw = f_obj.get("/Encoding")
                enc_obj = enc_raw.get_object() if hasattr(enc_raw, "get_object") else enc_raw
                if sub_t in ("/Type1", "/TrueType", "/MMType1") and (
                    enc_obj is None
                    or str(enc_obj) in ("/WinAnsiEncoding", "/StandardEncoding")
                ):
                    out[fk_b] = (1, _SINGLE_BYTE_WINANSI_CMAP)
                continue
            tu_raw = f_obj["/ToUnicode"]
            tu_obj = tu_raw.get_object() if hasattr(tu_raw, "get_object") else tu_raw
            if not hasattr(tu_obj, "get_data"):
                continue
            cmap_data = tu_obj.get_data()
            if not isinstance(cmap_data, bytes) or not cmap_data:
                continue
            cmap_map: dict[int, str] = {}
            code_w = 0
            for m_bfc in _CMAP_BFCHAR_BLOCK_RE.finditer(cmap_data):
                for m_p in _CMAP_HEX_PAIR_RE.finditer(m_bfc.group(1)):
                    shx, dhx = m_p.group(1), m_p.group(2)
                    if not code_w:
                        code_w = max(1, len(shx) // 2)
                    c_idx = int(shx, 16)
                    if len(dhx) % 4 != 0:
                        dhx = dhx.zfill((len(dhx) + 3) // 4 * 4)
                    cmap_map[c_idx] = bytes.fromhex(dhx.decode("ascii")).decode("utf-16-be", errors="ignore")
            for m_bfr in _CMAP_BFRANGE_BLOCK_RE.finditer(cmap_data):
                for m_r in _CMAP_RANGE_ITEM_RE.finditer(m_bfr.group(1)):
                    s_hx, e_hx, d_single, d_arr = m_r.groups()
                    if not code_w:
                        code_w = max(1, len(s_hx) // 2)
                    c_start = int(s_hx, 16)
                    c_end = int(e_hx, 16)
                    if c_end < c_start or c_end - c_start > 65536:
                        continue
                    if d_single is not None:
                        dh = d_single
                        if len(dh) % 4 != 0:
                            dh = dh.zfill((len(dh) + 3) // 4 * 4)
                        base_s = bytes.fromhex(dh.decode("ascii")).decode("utf-16-be", errors="ignore")
                        if len(base_s) == 1:
                            base_cp = ord(base_s)
                            for off in range(c_end - c_start + 1):
                                cmap_map[c_start + off] = chr(base_cp + off)
                    elif d_arr is not None:
                        items_hx = _CMAP_HEX_TOKEN_RE.findall(d_arr)
                        for off, ihx in enumerate(items_hx):
                            if c_start + off > c_end:
                                break
                            if len(ihx) % 4 != 0:
                                ihx = ihx.zfill((len(ihx) + 3) // 4 * 4)
                            cmap_map[c_start + off] = bytes.fromhex(ihx.decode("ascii")).decode(
                                "utf-16-be", errors="ignore"
                            )
            if cmap_map:
                out[fk_b] = (code_w or 1, cmap_map)
        except Exception:
            continue
    return out


def _decode_bytes_with_cmap(raw_b: bytes, cmap_entry: tuple[int, dict[int, str]] | None, *, is_hex: bool) -> tuple[str, int, bool]:
    """Decode raw glyph bytes via `/ToUnicode` CMap if available, returning `(text, glyph_len, cmap_decoded)`."""
    if not raw_b:
        return "", 0, True
    if cmap_entry is not None:
        cw, cmap_d = cmap_entry
        if cw == 2 and len(raw_b) % 2 == 0:
            chars = [cmap_d.get((raw_b[k] << 8) | raw_b[k + 1], "") for k in range(0, len(raw_b), 2)]
            joined = "".join(chars)
            return joined, max(1, len(joined) or (len(raw_b) // 2)), bool(joined)
        if cw == 1:
            chars = [cmap_d.get(b, "") for b in raw_b]
            joined = "".join(chars)
            return joined, max(1, len(joined) or len(raw_b)), bool(joined)
    if is_hex:
        if len(raw_b) % 2 == 0 and (0 in raw_b or any(b >= 128 for b in raw_b)):
            g_cnt = max(1, len(raw_b) // 2)
            return f"<{g_cnt}g>", g_cnt, False
        s = raw_b.decode("latin-1", errors="ignore")
        nws = "".join(s.split())
        return s, (len(nws) if nws else len(raw_b)), False
    if any(ch < 32 and ch not in (9, 10, 13) for ch in raw_b):
        return f"<{len(raw_b)}g>", len(raw_b), False
    s = raw_b.decode("latin-1", errors="ignore")
    nws = "".join(s.split())
    return s, len(nws), False


_PDF_WS_BYTES = frozenset(b" \t\r\n\x0c\x00")
_PDF_DELIM_OR_WS_BYTES = _PDF_SPLIT_DELIMS


def _fast_scan_text_stream_runs(
    txt_bytes: bytes,
    base_op_counts: Mapping[str, int],
    font_cmaps: Mapping[bytes, tuple[int, dict[int, str]]] | None = None,
) -> tuple[list[dict[str, Any]], int, dict[str, int], str | None]:
    """Fast single-pass byte scanner for `gstate + BT...ET` streams (`0.000 pt` bbox parity + optional `/ToUnicode` text)."""
    op_counts: Counter[str] = Counter(base_op_counts)
    text_op_count = 0
    showing_op_count = 0
    text_runs: list[dict[str, Any]] = []

    ident = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    ctm = ident
    cur_fs = 10.0
    cur_lead = 12.0
    cur_tc = 0.0
    cur_tw = 0.0
    cur_tz = 100.0
    cur_ts = 0.0
    cur_tr = 0
    cur_cmap: tuple[int, dict[int, str]] | None = None
    # Short labels repeat within a sheet. Reuse glyph decoding only, never their
    # positions or text state. Token syntax distinguishes hex and literal strings.
    strings: dict[bytes, tuple[str, int, bool]] = {}
    strings_cmap = None
    gs_stack: list[
        tuple[
            tuple[float, float, float, float, float, float],
            float,
            float,
            float,
            float,
            float,
            float,
            int,
            tuple[int, dict[int, str]] | None,
        ]
    ] = []
    tm = ident
    tlm = ident
    in_bt = False

    nums: list[float] = []
    last_name: bytes = b""
    last_str: tuple[str, int, bool] | None = None
    in_tj_arr = False
    arr_texts: list[str] = []
    arr_glyphs = 0
    arr_all_cmap = True

    all_runs_cmap_decoded = bool(font_cmaps)
    decoded_pieces: list[str] = []
    need_space_before_next = False

    _TEXT_TOK_RE = re.compile(
        # The two vector writers often emit a pure translation before each
        # string. Consume the six numeric operands and Tm as one token. Bound
        # both numbers and require a real delimiter after the operator.
        rb"1 0 0 1 [-+]?\d{1,18}(?:\.\d{1,18})? [-+]?\d{1,18}(?:\.\d{1,18})? Tm(?=$|[\s()<>\[\]{}/%])|"
        rb"%[^\r\n]*|\((?:\\.|[^\\()])*\)|<<[^>]*>>|<[^>]*>|/[^\s()<>\[\]{}/%]+|[\[\]()<>]|[^\s()<>\[\]{}/%]+"
    )
    n = len(txt_bytes)

    def _iter_pdf_txt_tokens():
        pos_c = 0
        while pos_c < n:
            resumed_c = False
            for m_c in _TEXT_TOK_RE.finditer(txt_bytes, pos_c):
                tk_c = m_c.group(0)
                c0_c = tk_c[0]
                if c0_c == 40 and not (len(tk_c) >= 2 and tk_c[-1] == 41):
                    depth_c = 1
                    j_c = m_c.start() + 1
                    while j_c < n and depth_c > 0:
                        bj_c = txt_bytes[j_c]
                        if bj_c == 92:
                            j_c += 2
                            continue
                        if bj_c == 40:
                            depth_c += 1
                        elif bj_c == 41:
                            depth_c -= 1
                        j_c += 1
                    yield txt_bytes[m_c.start() : j_c]
                    pos_c = j_c
                    resumed_c = True
                    break
                if c0_c == 60 and tk_c.startswith(b"<<") and not tk_c.endswith(b">>"):
                    end_dc = txt_bytes.find(b">>", m_c.start() + 2)
                    pos_c = (end_dc + 2) if end_dc != -1 else n
                    resumed_c = True
                    break
                yield tk_c
            if not resumed_c:
                break

    for tok in _iter_pdf_txt_tokens():
        ch = tok[0]
        if ch == 37:  # '%...'
            continue
        if ch == 47:  # '/Name'
            if not in_tj_arr:
                last_name = tok
            continue
        if ch == 91:  # '['
            in_tj_arr = True
            arr_texts.clear()
            arr_glyphs = 0
            arr_all_cmap = True
            continue
        if ch == 93:  # ']'
            in_tj_arr = False
            last_str = ("".join(arr_texts), arr_glyphs, arr_all_cmap)
            continue
        if ch in (40, 60):  # '(' or '<'
            if tok.startswith(b"<<"):
                continue
            if cur_cmap is not strings_cmap:
                strings.clear()
                strings_cmap = cur_cmap
            decoded = strings.get(tok) if len(tok) <= 256 else None
            if decoded is None:
                if ch == 40:
                    inner_p = tok[1:-1] if (len(tok) >= 2 and tok[-1] == 41) else tok[1:]
                    raw = _unescape_pdf_paren_raw(inner_p)
                else:
                    inner_h = tok[1:-1] if (len(tok) >= 2 and tok[-1] == 62) else b""
                    has_spaces = b" " in inner_h or b"\n" in inner_h or b"\t" in inner_h or b"\r" in inner_h
                    hx = b"".join(inner_h.split()) if has_spaces else inner_h
                    if len(hx) % 2 == 1:
                        hx = hx + b"0"
                    try:
                        raw = bytes.fromhex(hx.decode("ascii")) if hx else b""
                    except Exception:
                        raw = b""
                decoded = _decode_bytes_with_cmap(raw, cur_cmap, is_hex=ch == 60)
                if len(tok) <= 256 and len(strings) < 512:
                    strings[tok] = decoded
            if in_tj_arr:
                s_dec, g_len, ok_cm = decoded
                arr_texts.append(s_dec)
                arr_glyphs += g_len
                arr_all_cmap = arr_all_cmap and ok_cm
            else:
                last_str = decoded
            continue
        if ch in (41, 62):
            continue

        if in_tj_arr:
            continue

        if ch == 49 and tok.endswith(b" Tm"):
            x, y = tok[8:-3].split()
            tm = tlm = (1.0, 0.0, 0.0, 1.0, float(x), float(y))
            if in_bt:
                op_counts["Tm"] += 1
            need_space_before_next = True
            nums.clear()
            continue

        c0 = ch
        if (48 <= c0 <= 57) or c0 in (43, 45, 46):
            try:
                nums.append(float(tok))
                continue
            except ValueError:
                pass

        if tok == b"BT":
            in_bt = True
            text_op_count += 1
            op_counts["BT"] += 1
            tm = ident
            tlm = ident
            need_space_before_next = True
            nums.clear()
            continue
        if tok == b"ET":
            in_bt = False
            text_op_count += 1
            op_counts["ET"] += 1
            nums.clear()
            continue

        if in_bt:
            op_counts[tok.decode("latin1", "replace")] += 1

        if tok == b"q":
            gs_stack.append((ctm, cur_fs, cur_lead, cur_tc, cur_tw, cur_tz, cur_ts, cur_tr, cur_cmap))
        elif tok == b"Q":
            if gs_stack:
                ctm, cur_fs, cur_lead, cur_tc, cur_tw, cur_tz, cur_ts, cur_tr, cur_cmap = gs_stack.pop()
        elif tok == b"cm":
            if len(nums) >= 6:
                m6 = (nums[-6], nums[-5], nums[-4], nums[-3], nums[-2], nums[-1])
                if all(isfinite(v) for v in m6):
                    ctm = _mat_mul_2d(ctm, m6)
        elif tok == b"Tf":
            if font_cmaps is not None and last_name:
                cur_cmap = font_cmaps.get(last_name)
            if nums:
                fsv = abs(nums[-1])
                if isfinite(fsv) and fsv > 0.0:
                    cur_fs = fsv
        elif tok == b"TL":
            if nums and isfinite(nums[-1]):
                cur_lead = nums[-1]
        elif tok == b"Tc":
            if nums and isfinite(nums[-1]):
                cur_tc = nums[-1]
        elif tok == b"Tw":
            if nums and isfinite(nums[-1]):
                cur_tw = nums[-1]
        elif tok == b"Tz":
            if nums and isfinite(nums[-1]) and nums[-1] != 0.0:
                cur_tz = nums[-1]
        elif tok == b"Ts":
            if nums and isfinite(nums[-1]):
                cur_ts = nums[-1]
        elif tok == b"Tr":
            if nums and isfinite(nums[-1]):
                cur_tr = int(nums[-1])
        elif tok == b"Tm":
            need_space_before_next = True
            if len(nums) >= 6:
                tm6 = (nums[-6], nums[-5], nums[-4], nums[-3], nums[-2], nums[-1])
                if all(isfinite(v) for v in tm6):
                    tm = tm6
                    tlm = tm6
        elif tok in (b"Td", b"TD"):
            need_space_before_next = True
            if len(nums) >= 2:
                tx_v, ty_v = nums[-2], nums[-1]
                if isfinite(tx_v) and isfinite(ty_v):
                    if tok == b"TD":
                        cur_lead = -ty_v
                    tlm = _mat_mul_2d(tlm, (1.0, 0.0, 0.0, 1.0, tx_v, ty_v))
                    tm = tlm
        elif tok == b"T*":
            need_space_before_next = True
            tlm = _mat_mul_2d(tlm, (1.0, 0.0, 0.0, 1.0, 0.0, -cur_lead))
            tm = tlm
        elif tok in (b"Tj", b"TJ", b"'", b'"'):
            text_op_count += 1
            showing_op_count += 1
            if not in_bt:
                op_counts[tok.decode("latin1")] += 1
            if tok in (b"'", b'"'):
                if tok == b'"' and len(nums) >= 2 and isfinite(nums[-2]) and isfinite(nums[-1]):
                    cur_tw = nums[-2]
                    cur_tc = nums[-1]
                need_space_before_next = True
                tlm = _mat_mul_2d(tlm, (1.0, 0.0, 0.0, 1.0, 0.0, -cur_lead))
                tm = tlm
            if last_str is not None and last_str[1] > 0:
                s_disp, g_cnt, ok_cm = last_str
                if not ok_cm:
                    all_runs_cmap_decoded = False
                elif all_runs_cmap_decoded and s_disp:
                    if need_space_before_next and decoded_pieces:
                        decoded_pieces.append(" ")
                    decoded_pieces.append(s_disp)
                    need_space_before_next = False
                non_ws_f = "".join(s_disp.split())
                eff_cnt = len(non_ws_f) if ok_cm else g_cnt
                if eff_cnt > 0:
                    full_tm = tm if ctm == ident else _mat_mul_2d(ctm, tm)
                    fs_c = cur_fs if cur_fs >= 1.0 else 1.0
                    sp_cnt = s_disp.count(" ") if ok_cm else 0
                    tz_sc = abs(cur_tz) / 100.0 if cur_tz != 0.0 else 1.0
                    base_w = (eff_cnt * 0.52 if eff_cnt * 0.52 >= 0.6 else 0.6) * fs_c
                    spacing_w = (eff_cnt + sp_cnt) * cur_tc + sp_cnt * cur_tw
                    w_loc = max(0.6 * fs_c, (base_w + spacing_w) * tz_sc)
                    h_bot = -0.25 * fs_c + cur_ts
                    h_top = 0.9 * fs_c + cur_ts
                    if full_tm[1] == 0.0 and full_tm[2] == 0.0:
                        ta_f, td_f, te_f, tf_f = full_tm[0], full_tm[3], full_tm[4], full_tm[5]
                        s_xy = abs(ta_f) if abs(ta_f) >= 1e-3 else 1e-3
                        eff_fs = s_xy * fs_c
                        if eff_fs < 3.0:
                            eff_fs = 3.0
                        xe_f = te_f + ta_f * w_loc
                        yb_f = tf_f + td_f * h_bot
                        yt_f = tf_f + td_f * h_top
                        if isfinite(te_f) and isfinite(xe_f) and isfinite(yb_f) and isfinite(yt_f):
                            bx0_f = te_f if te_f <= xe_f else xe_f
                            bx1_f = xe_f if xe_f >= te_f else te_f
                            by0_f = yb_f if yb_f <= yt_f else yt_f
                            by1_f = yt_f if yt_f >= yb_f else yb_f
                            text_runs.append(
                                {
                                    "text": s_disp.strip(),
                                    "bbox_pt": [round(bx0_f, 2), round(by0_f, 2), round(bx1_f, 2), round(by1_f, 2)],
                                    "font_size_pt": round(eff_fs, 2),
                                }
                            )
                    else:
                        s_xy = max(1e-3, (full_tm[0] ** 2 + full_tm[1] ** 2) ** 0.5)
                        eff_fs = max(3.0, s_xy * fs_c)
                        c_pts = (
                            _apply_mat_2d(full_tm, 0.0, h_bot),
                            _apply_mat_2d(full_tm, w_loc, h_bot),
                            _apply_mat_2d(full_tm, w_loc, h_top),
                            _apply_mat_2d(full_tm, 0.0, h_top),
                        )
                        cxs = [pt[0] for pt in c_pts if isfinite(pt[0])]
                        cys = [pt[1] for pt in c_pts if isfinite(pt[1])]
                        if cxs and cys:
                            text_runs.append(
                                {
                                    "text": s_disp.strip(),
                                    "bbox_pt": [
                                        round(min(cxs), 2),
                                        round(min(cys), 2),
                                        round(max(cxs), 2),
                                        round(max(cys), 2),
                                    ],
                                    "font_size_pt": round(eff_fs, 2),
                                }
                            )
            last_str = None
        nums.clear()

    if showing_op_count == 0:
        fast_decoded_text: str | None = ""
    elif all_runs_cmap_decoded:
        fast_decoded_text = " ".join("".join(decoded_pieces).split())
    else:
        fast_decoded_text = None
    return text_runs, text_op_count, dict(sorted(op_counts.items())), fast_decoded_text


def _build_pypdf_resources_dict(res_dict: Mapping[str, Any]) -> Any:
    from pypdf.generic import DictionaryObject, NameObject

    out = DictionaryObject()
    for rk, rv in res_dict.items():
        k_obj = rk if isinstance(rk, NameObject) else NameObject(str(rk))
        if isinstance(rv, DictionaryObject) or hasattr(rv, "indirect_reference") or not isinstance(rv, Mapping):
            out[k_obj] = rv
        else:
            sub = DictionaryObject()
            for sk, sv in rv.items():
                sk_obj = sk if isinstance(sk, NameObject) else NameObject(str(sk))
                sub[sk_obj] = sv
            out[k_obj] = sub
    return out


def _extract_page_signature(
    reader: PdfReader,
    page_index: int,
    *,
    fast_cross_engine: bool = False,
    _skip_exact_signature: bool = False,
) -> dict[str, Any]:
    page = reader.pages[page_index]
    mb = page.mediabox
    cb = page.cropbox
    width_pt = round(float(mb.width), 3)
    height_pt = round(float(mb.height), 3)
    crop_w_pt = round(float(cb.width), 3)
    crop_h_pt = round(float(cb.height), 3)
    rotation = _resolve_effective_page_rotate(page)
    res_dict = _resolve_effective_page_resources(page)

    contents = page.get_contents()
    raw_data = b""
    if contents is not None:
        try:
            rd = contents.get_data()
            if isinstance(rd, bytes):
                raw_data = rd
        except Exception:
            raw_data = b""
    has_xobj = False
    if isinstance(res_dict, Mapping) and "/XObject" in res_dict:
        xobj_raw = res_dict["/XObject"]
        xobj_dict = xobj_raw.get_object() if hasattr(xobj_raw, "get_object") else xobj_raw
        has_xobj = isinstance(xobj_dict, Mapping) and len(xobj_dict) > 0
    if raw_data and not has_xobj:
        fast_res = _fast_scan_pure_vector_stream(
            raw_data, compute_exact_fingerprint=(not _skip_exact_signature)
        )
        if fast_res is not None:
            return {
                "page_index": page_index,
                "page_number": page_index + 1,
                "width_pt": width_pt,
                "height_pt": height_pt,
                "crop_width_pt": crop_w_pt,
                "crop_height_pt": crop_h_pt,
                "rotation": rotation,
                "stream_bytes": len(raw_data),
                "vector_op_count": fast_res["vector_op_count"],
                "text_op_count": 0,
                "xobject_op_count": 0,
                "total_draw_ops": fast_res["vector_op_count"],
                "extracted_text": "",
                "text_runs": [],
                "sample_path_pts": fast_res["sample_path_pts"],
                "path_bbox_pt": fast_res["path_bbox_pt"],
                "content_bbox_pt": fast_res["content_bbox_pt"],
                "operator_counts": fast_res["operator_counts"],
                "content_signature_sha256": fast_res["content_signature_sha256"],
            }
        if fast_cross_engine and len(raw_data) > 16384:
            split_full = _split_vector_and_text_streams_with_segments(raw_data)
            if split_full is not None:
                vec_bytes, txt_bytes, split_segments = split_full
                fast_vec = _fast_scan_pure_vector_stream(vec_bytes, compute_exact_fingerprint=False)
                if fast_vec is not None:
                    font_cmaps_f = _parse_font_tounicode_cmaps(res_dict)
                    text_runs_f, text_op_count_f, txt_op_map, fast_cmap_txt = _fast_scan_text_stream_runs(
                        txt_bytes, fast_vec["operator_counts"], font_cmaps=font_cmaps_f
                    )
                    if fast_cmap_txt is not None:
                        ext_txt_f = fast_cmap_txt
                    else:
                        from pypdf import PageObject
                        from pypdf.generic import DecodedStreamObject, NameObject

                        mini_pg = PageObject.create_blank_page(width=width_pt, height=height_pt)
                        if res_dict:
                            mini_pg[NameObject("/Resources")] = _build_pypdf_resources_dict(res_dict)
                        elif "/Resources" in page:
                            mini_pg[NameObject("/Resources")] = page["/Resources"]
                        st_txt = DecodedStreamObject()
                        st_txt.set_data(txt_bytes)
                        mini_pg[NameObject("/Contents")] = st_txt
                        try:
                            ext_txt_f = " ".join((mini_pg.extract_text() or "").split())
                        except Exception:
                            ext_txt_f = ""

                    p_bb = fast_vec["path_bbox_pt"]
                    all_xs_f: list[float] = [p_bb[0], p_bb[2]] if p_bb is not None else []
                    all_ys_f: list[float] = [p_bb[1], p_bb[3]] if p_bb is not None else []
                    for tr_f in text_runs_f:
                        tb_f = tr_f["bbox_pt"]
                        all_xs_f.extend((tb_f[0], tb_f[2]))
                        all_ys_f.extend((tb_f[1], tb_f[3]))
                    c_bb = (
                        [round(min(all_xs_f), 2), round(min(all_ys_f), 2), round(max(all_xs_f), 2), round(max(all_ys_f), 2)]
                        if all_xs_f and all_ys_f
                        else p_bb
                    )
                    vec_cnt = fast_vec["vector_op_count"]
                    if _skip_exact_signature:
                        sig_sha = hashlib.sha256(raw_data).hexdigest()
                    else:
                        try:
                            sig_sha = _compute_fast_hybrid_stream_fingerprint(split_segments, reader)
                        except Exception:
                            sig_sha = hashlib.sha256(raw_data).hexdigest()
                    return {
                        "page_index": page_index,
                        "page_number": page_index + 1,
                        "width_pt": width_pt,
                        "height_pt": height_pt,
                        "crop_width_pt": crop_w_pt,
                        "crop_height_pt": crop_h_pt,
                        "rotation": rotation,
                        "stream_bytes": len(raw_data),
                        "vector_op_count": vec_cnt,
                        "text_op_count": text_op_count_f,
                        "xobject_op_count": 0,
                        "total_draw_ops": vec_cnt + text_op_count_f,
                        "extracted_text": ext_txt_f,
                        "text_runs": text_runs_f,
                        "sample_path_pts": fast_vec["sample_path_pts"],
                        "path_bbox_pt": p_bb,
                        "content_bbox_pt": c_bb,
                        "operator_counts": txt_op_map,
                        "content_signature_sha256": sig_sha,
                    }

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
    fill_rgb_slow = (0.0, 0.0, 0.0)
    cur_font_size = 10.0
    cur_leading = 12.0
    cur_tc_s = 0.0
    cur_tw_s = 0.0
    cur_tz_s = 100.0
    cur_ts_s = 0.0
    gstate_stack: list[tuple[Any, ...]] = []
    tm = ident
    tlm = ident
    pending_slow_pts: list[tuple[float, float]] = []

    def _stage_slow_pt(lx: float, ly: float) -> None:
        gx, gy = _apply_mat_2d(ctm, lx, ly)
        if isfinite(gx) and isfinite(gy):
            pending_slow_pts.append((gx, gy))

    def _commit_slow_pts(*, is_fill_only: bool = False) -> None:
        if not pending_slow_pts:
            return
        if is_fill_only and fill_rgb_slow[0] >= 0.99 and fill_rgb_slow[1] >= 0.99 and fill_rgb_slow[2] >= 0.99:
            pending_slow_pts.clear()
            return
        for gx, gy in pending_slow_pts:
            path_xs.append(gx)
            path_ys.append(gy)
            if len(sample_path_pts) < 100_000:
                sample_path_pts.append((round(gx, 2), round(gy, 2)))
        pending_slow_pts.clear()

    if contents is not None:
        raw_stream_len = len(raw_data)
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
                    gstate_stack.append(
                        (ctm, fill_rgb_slow, cur_font_size, cur_leading, cur_tc_s, cur_tw_s, cur_tz_s, cur_ts_s)
                    )
                elif op_bytes == b"Q" and gstate_stack:
                    ctm, fill_rgb_slow, cur_font_size, cur_leading, cur_tc_s, cur_tw_s, cur_tz_s, cur_ts_s = (
                        gstate_stack.pop()
                    )
                elif op_bytes == b"cm" and len(operands) >= 6:
                    try:
                        m6 = tuple(float(operands[i]) for i in range(6))
                        if all(isfinite(v) for v in m6):
                            ctm = _mat_mul_2d(ctm, m6)  # type: ignore[arg-type]
                    except (TypeError, ValueError):
                        pass
                elif op_bytes == b"rg" and len(operands) >= 3:
                    try:
                        fill_rgb_slow = (float(operands[0]), float(operands[1]), float(operands[2]))
                    except (TypeError, ValueError):
                        pass
                elif op_bytes == b"g" and len(operands) >= 1:
                    try:
                        gv = float(operands[0])
                        fill_rgb_slow = (gv, gv, gv)
                    except (TypeError, ValueError):
                        pass
                elif op_bytes == b"k" and len(operands) >= 4:
                    try:
                        c_v, m_v, y_v, k_v = (float(operands[i]) for i in range(4))
                        inv_k_s = max(0.0, 1.0 - k_v)
                        fill_rgb_slow = ((1.0 - c_v) * inv_k_s, (1.0 - m_v) * inv_k_s, (1.0 - y_v) * inv_k_s)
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
                elif op_bytes == b"Tc" and len(operands) >= 1:
                    try:
                        tc_val = float(operands[0])
                        if isfinite(tc_val):
                            cur_tc_s = tc_val
                    except (TypeError, ValueError):
                        pass
                elif op_bytes == b"Tw" and len(operands) >= 1:
                    try:
                        tw_val = float(operands[0])
                        if isfinite(tw_val):
                            cur_tw_s = tw_val
                    except (TypeError, ValueError):
                        pass
                elif op_bytes == b"Tz" and len(operands) >= 1:
                    try:
                        tz_val = float(operands[0])
                        if isfinite(tz_val) and tz_val != 0.0:
                            cur_tz_s = tz_val
                    except (TypeError, ValueError):
                        pass
                elif op_bytes == b"Ts" and len(operands) >= 1:
                    try:
                        ts_val = float(operands[0])
                        if isfinite(ts_val):
                            cur_ts_s = ts_val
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
                        if op_bytes == b'"' and len(operands) >= 2:
                            try:
                                tw_q, tc_q = float(operands[0]), float(operands[1])
                                if isfinite(tw_q) and isfinite(tc_q):
                                    cur_tw_s = tw_q
                                    cur_tc_s = tc_q
                            except (TypeError, ValueError):
                                pass
                        tlm = _mat_mul_2d(tlm, (1.0, 0.0, 0.0, 1.0, 0.0, -cur_leading))
                        tm = tlm
                    txt_piece = _extract_tj_text(op_bytes, operands)
                    non_ws = "".join(txt_piece.split())
                    if non_ws:
                        full_tm = _mat_mul_2d(ctm, tm)
                        fs_c_s = max(cur_font_size, 1.0)
                        scale_xy = max(1e-3, (full_tm[0] ** 2 + full_tm[1] ** 2) ** 0.5)
                        eff_fs = max(3.0, scale_xy * fs_c_s)
                        sp_cnt_s = txt_piece.count(" ")
                        tz_sc_s = abs(cur_tz_s) / 100.0 if cur_tz_s != 0.0 else 1.0
                        base_w_s = max(0.6, len(non_ws) * 0.52) * fs_c_s
                        spacing_w_s = (len(non_ws) + sp_cnt_s) * cur_tc_s + sp_cnt_s * cur_tw_s
                        w_local = max(0.6 * fs_c_s, (base_w_s + spacing_w_s) * tz_sc_s)
                        h_top = 0.9 * fs_c_s + cur_ts_s
                        h_bot = -0.25 * fs_c_s + cur_ts_s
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
                        _stage_slow_pt(float(operands[0]), float(operands[1]))
                    except (TypeError, ValueError):
                        pass
                elif op_bytes == b"re" and len(operands) >= 4:
                    try:
                        rx_s, ry_s, rw_s, rh_s = (float(operands[i]) for i in range(4))
                        if all(isfinite(v) for v in (rx_s, ry_s, rw_s, rh_s)):
                            _stage_slow_pt(rx_s, ry_s)
                            _stage_slow_pt(rx_s + rw_s, ry_s)
                            _stage_slow_pt(rx_s + rw_s, ry_s + rh_s)
                            _stage_slow_pt(rx_s, ry_s + rh_s)
                    except (TypeError, ValueError):
                        pass
                elif op_bytes in {b"v", b"y"} and len(operands) >= 4:
                    try:
                        coords = [float(operands[i]) for i in range(4)]
                        if all(isfinite(v) for v in coords):
                            _stage_slow_pt(coords[0], coords[1])
                            _stage_slow_pt(coords[2], coords[3])
                    except (TypeError, ValueError):
                        pass
                elif op_bytes == b"c" and len(operands) >= 6:
                    try:
                        coords = [float(operands[i]) for i in range(6)]
                        if all(isfinite(v) for v in coords):
                            _stage_slow_pt(coords[0], coords[1])
                            _stage_slow_pt(coords[2], coords[3])
                            _stage_slow_pt(coords[4], coords[5])
                    except (TypeError, ValueError):
                        pass
                elif op_bytes in {b"S", b"s", b"B", b"B*", b"b", b"b*"}:
                    _commit_slow_pts(is_fill_only=False)
                elif op_bytes in {b"f", b"F", b"f*"}:
                    _commit_slow_pts(is_fill_only=True)
                elif op_bytes == b"n":
                    pending_slow_pts.clear()
                norm_ops: list[str] = []
                for operand in operands:
                    if isinstance(operand, (int, float)) and isfinite(float(operand)):
                        norm_ops.append(f"{round(float(operand), 2):.2f}")
                    else:
                        norm_ops.append(str(operand))
                coord_fingerprint.update(f"{op_name}:{'|'.join(norm_ops)}\n".encode("utf-8", "replace"))
        except Exception:
            if raw_stream_len > 0:
                coord_fingerprint.update(raw_data)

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


class _PdfSnapshot(NamedTuple):
    data: bytes
    sha256: str

    @classmethod
    def read(cls, path: Path) -> _PdfSnapshot:
        data = path.read_bytes()
        return cls(data, hashlib.sha256(data).hexdigest())


class _PagePixels(NamedTuple):
    width: float
    height: float
    scale: float
    shape: tuple[int, ...]
    pixels: bytes


# Cache individual immutable page features only. A report, a pass/fail decision,
# and even a pixel difference all depend on the other input and the caller's
# current verification settings and must be recomputed on every call.
_PAGE_FEATURE_LIMIT = 16
_PAGE_FEATURE_BYTES = 2 * 1024 * 1024
_PAGE_FEATURES: OrderedDict[tuple[Any, ...], bytes | _PagePixels] = OrderedDict()
_PAGE_FEATURE_LOCK = Lock()


def _page_feature(key: tuple[Any, ...]) -> bytes | _PagePixels | None:
    with _PAGE_FEATURE_LOCK:
        entry = _PAGE_FEATURES.get(key)
        if entry is not None:
            _PAGE_FEATURES.move_to_end(key)
        return entry


def _remember_page_feature(key: tuple[Any, ...], entry: bytes | _PagePixels) -> None:
    if len(entry if isinstance(entry, bytes) else entry.pixels) > _PAGE_FEATURE_BYTES:
        return
    with _PAGE_FEATURE_LOCK:
        _PAGE_FEATURES[key] = entry
        _PAGE_FEATURES.move_to_end(key)
        while len(_PAGE_FEATURES) > _PAGE_FEATURE_LIMIT:
            _PAGE_FEATURES.popitem(last=False)


def _comparison_page_features(reader: PdfReader, digest: str, idx: int, cross_engine: bool) -> dict[str, Any]:
    key = ("page", digest, idx, cross_engine)
    entry = _page_feature(key)
    if isinstance(entry, bytes):
        # Never share the report's nested lists (including bboxes) with callers.
        return json.loads(entry)
    features = _extract_page_signature(
        reader, idx, fast_cross_engine=cross_engine, _skip_exact_signature=cross_engine
    )
    if len(features["sample_path_pts"]) <= 16384 and len(features["text_runs"]) <= 8192:
        _remember_page_feature(key, json.dumps(features, separators=(",", ":")).encode("ascii"))
    return features


def _page_pixels(source: _PdfSnapshot, idx: int, scale: float | None, *,
                 docs: dict[str, Any], is_heavy_pdf: bool) -> _PagePixels:
    # The delivered page determines the scale; a replot used with a
    # differently sized delivery must be rasterized at the new scale.
    key = ("pixels", source.sha256, idx, is_heavy_pdf, scale)
    entry = _page_feature(key)
    if isinstance(entry, _PagePixels):
        return entry
    if source.sha256 not in docs:
        import pypdfium2 as pdfium
        docs[source.sha256] = pdfium.PdfDocument(source.data)
    page = docs[source.sha256][idx]
    try:
        width, height = float(page.get_width()), float(page.get_height())
        if scale is None:
            max_dim_pt = max(width, height, 1.0)
            scale = (
                min(1.0, max(0.15, 220.0 / max_dim_pt))
                if is_heavy_pdf
                else min(1.5, max(0.5, 649.5 / max_dim_pt))
            )
        bitmap = page.render(scale=scale)
        try:
            array = bitmap.to_numpy()
            entry = _PagePixels(width, height, scale, array.shape, array.tobytes())
        finally:
            bitmap.close()
    finally:
        page.close()
    _remember_page_feature(key, entry)
    return entry


def _prepare_plot_page(path: Path, expected_digest: str, expected_size: int) -> None:
    """Index only the first primary page while the independent DWG reader runs.

    This saves no decision. The final comparison reads both actual files, checks
    the current page set, sizes and text, and performs its own raster comparison.
    """
    if not 0 < expected_size <= 8 * 1024 * 1024:
        return
    if _page_feature(("page", expected_digest, 0, True)) is not None:
        return
    try:
        with path.open("rb") as stream:
            data = stream.read(expected_size + 1)
        if (len(data) != expected_size or not data.startswith(b"%PDF-")
                or hashlib.sha256(data).hexdigest() != expected_digest):
            return
        from concurrent.futures import ThreadPoolExecutor

        snapshot = _PdfSnapshot(data, expected_digest)
        docs: dict[str, Any] = {}
        # Only the independent vector reader runs on a worker. Keep all
        # PDFium calls serial and close its document before the final check.
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="cad-primary-vectors") as worker:
            page = worker.submit(_comparison_page_features, PdfReader(BytesIO(data)), expected_digest, 0, True)
            try:
                _page_pixels(snapshot, 0, None, docs=docs, is_heavy_pdf=len(data) > 400_000)
            finally:
                for document in docs.values():
                    document.close()
            page.result()
    except Exception:
        # Speculative work cannot establish a pass or replace the required
        # parse and error handling for the published PDF.
        return


def _optional_raster_page_diff(
    pdf_a: Path | _PdfSnapshot, pdf_b: Path | _PdfSnapshot, page_count: int
) -> list[dict[str, Any]] | None:
    """Compute optional per-page raster pixel difference if `pypdfium2` is installed."""
    try:
        import numpy as np
        import pypdfium2 as pdfium  # type: ignore[import-not-found]
    except Exception:
        return None

    diffs: list[dict[str, Any]] = []
    left = pdf_a if isinstance(pdf_a, _PdfSnapshot) else _PdfSnapshot.read(pdf_a)
    right = pdf_b if isinstance(pdf_b, _PdfSnapshot) else _PdfSnapshot.read(pdf_b)
    is_heavy_pdf = max(len(left.data), len(right.data)) > 400_000
    docs: dict[str, Any] = {}

    try:
        for idx in range(page_count):
            a = _page_pixels(left, idx, None, docs=docs, is_heavy_pdf=is_heavy_pdf)
            b = _page_pixels(right, idx, a.scale, docs=docs, is_heavy_pdf=is_heavy_pdf)
            w_a_pt, h_a_pt = a.width, a.height
            w_b_pt, h_b_pt = b.width, b.height
            bmp_a = np.frombuffer(a.pixels, dtype=np.uint8).reshape(a.shape)
            bmp_b = np.frombuffer(b.pixels, dtype=np.uint8).reshape(b.shape)
            if bmp_a.shape != bmp_b.shape:
                if (
                    abs(w_a_pt - w_b_pt) <= 0.5
                    and abs(h_a_pt - h_b_pt) <= 0.5
                    and abs(bmp_a.shape[0] - bmp_b.shape[0]) <= 1
                    and abs(bmp_a.shape[1] - bmp_b.shape[1]) <= 1
                    and bmp_a.shape[2:] == bmp_b.shape[2:]
                ):
                    mh = min(bmp_a.shape[0], bmp_b.shape[0])
                    mw = min(bmp_a.shape[1], bmp_b.shape[1])
                    bmp_a = bmp_a[:mh, :mw]
                    bmp_b = bmp_b[:mh, :mw]
                else:
                    diffs.append(
                        {
                            "page_number": idx + 1,
                            "shape_match": False,
                            "mean_abs_diff_ratio": 1.0,
                        }
                    )
                    continue
            diff_ratio = float(np.abs(bmp_a.astype(np.int16) - bmp_b.astype(np.int16)).mean() / 255.0)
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
        for document in docs.values():
            document.close()
    return diffs


def compare_pdf_pages_independent(
    delivered_pdf: Path | str,
    replot_pdf: Path | str,
    *,
    expected_page_count: int | None = None,
    expected_page_sizes_mm: Sequence[tuple[float, float] | None] | None = None,
    expected_page_size_tol_mm: float = 1.0,
    forbidden_texts_per_page: Sequence[Sequence[str]] | None = None,
    expected_plotted_texts_per_page: Sequence[Sequence[str]] | None = None,
    page_size_tol_pt: float = 0.5,
    op_count_rel_tol: float = 0.02,
    raster_diff_tol: float = 0.015,
    cross_engine: bool = False,
) -> dict[str, Any]:
    """Compare a delivered single/multi-page PDF against an independent re-plot PDF page-by-page."""
    path_a = Path(delivered_pdf).expanduser().resolve(strict=True)
    path_b = Path(replot_pdf).expanduser().resolve(strict=True)

    snapshots: list[_PdfSnapshot] = []
    for label, path in (("delivered_pdf", path_a), ("replot_pdf", path_b)):
        try:
            with path.open("rb") as _hdr_fh:
                _head5 = _hdr_fh.read(5)
            # Cheap rejection for large non-PDF files, followed by validation
            # against the very bytes used by the parser and rasterizer.
            snapshot = _PdfSnapshot.read(path) if _head5 == b"%PDF-" else None
        except OSError:
            snapshot = None
        if snapshot is None or not snapshot.data.startswith(b"%PDF-"):
            return {
                "status": "failed",
                "code": "INVALID_PDF_HEADER",
                "message": f"{label} is empty or lacks %PDF- header: {path}",
                "delivered_pdf_sha256": sha256_file(path_a) if path_a.is_file() else None,
                "replot_pdf_sha256": sha256_file(path_b) if path_b.is_file() else None,
                "pages": [],
            }
        snapshots.append(snapshot)

    # Parse and render exactly the bytes hashed for the feature key. Recheck
    # live paths after comparison so a concurrent replacement cannot be bound
    # to evidence obtained for an earlier version.
    snapshot_a, snapshot_b = snapshots
    reader_a = PdfReader(BytesIO(snapshot_a.data))
    reader_b = PdfReader(BytesIO(snapshot_b.data))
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

    def signatures(index: int) -> tuple[dict[str, Any], dict[str, Any]]:
        return (
            _comparison_page_features(reader_a, snapshot_a.sha256, index, cross_engine),
            _comparison_page_features(reader_b, snapshot_b.sha256, index, cross_engine),
        )

    # PDFium releases the GIL during rasterization. Only the independent pypdf
    # readers move to the worker. Both PDFium calls stay serial on this thread.
    # Bound prefetch to one large sheet to preserve page-wise memory use.
    first = None
    if common_pages and max(len(snapshot_a.data), len(snapshot_b.data)) >= 64 * 1024:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="cad-pdf-vectors") as worker:
            try:
                pending = worker.submit(signatures, 0)
            except (OSError, RuntimeError):
                # Constrained hosts may reject a new thread. Use the same
                # signature checks synchronously, without swallowing errors
                # from an actual parse or rasterization.
                pending = None
            raster_diffs = _optional_raster_page_diff(snapshot_a, snapshot_b, common_pages)
            if pending is not None:
                first = pending.result()
    else:
        raster_diffs = _optional_raster_page_diff(snapshot_a, snapshot_b, common_pages) if common_pages else None
    page_reports: list[dict[str, Any]] = []

    for idx in range(common_pages):
        sig_a, sig_b = first if idx == 0 and first is not None else signatures(idx)
        first = None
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
            exp_texts_page: list[str] | None = None
            if expected_plotted_texts_per_page is not None and idx < len(expected_plotted_texts_per_page):
                exp_texts_page = [str(t) for t in expected_plotted_texts_per_page[idx] if str(t).strip()]

            norm_txt_a = "".join(sig_a["extracted_text"].split())
            norm_txt_b = "".join(sig_b["extracted_text"].split())
            if exp_texts_page:
                # Both engines can substitute the same unsupported character. Compare each
                # searchable output with the source too. The replot may only contain outlines.
                if (not _matches_source_labels(exp_texts_page, sig_a["extracted_text"])
                        or (runs_b and not _matches_source_labels(exp_texts_page, sig_b["extracted_text"]))):
                    page_issues.append("PDF_PAGE_SOURCE_TEXT_MISMATCH")

            if runs_a and runs_b:
                if Counter(norm_txt_a) != Counter(norm_txt_b):
                    # Detect extra unauthorized text annotation on either side vs modified text
                    cnt_a = Counter(norm_txt_a)
                    cnt_b = Counter(norm_txt_b)
                    extra_on_a = bool(cnt_a - cnt_b) and not bool(cnt_b - cnt_a)
                    extra_on_b = bool(cnt_b - cnt_a) and not bool(cnt_a - cnt_b)
                    if extra_on_a or extra_on_b:
                        page_issues.append("PDF_PAGE_UNMATCHED_TEXT_ANNOTATION")
                    else:
                        page_issues.append("PDF_PAGE_TEXT_MISMATCH")
                elif norm_txt_a != norm_txt_b:
                    toks_a = Counter(sig_a["extracted_text"].split())
                    toks_b = Counter(sig_b["extracted_text"].split())
                    if toks_a != toks_b:
                        page_issues.append("PDF_PAGE_TEXT_MISMATCH")
            elif runs_a and sig_b["text_op_count"] == 0:
                if exp_texts_page is not None:
                    if not exp_texts_page:
                        page_issues.append("PDF_PAGE_UNMATCHED_TEXT_ANNOTATION")
                    else:
                        exp_joined = "".join("".join(exp_texts_page).split())
                        if not norm_txt_a or bool(Counter(norm_txt_a) - Counter(exp_joined)):
                            page_issues.append("PDF_PAGE_UNMATCHED_TEXT_ANNOTATION")
                else:
                    pts_b = sig_b.get("sample_path_pts", [])
                    bb_b_all = sig_b.get("path_bbox_pt") or sig_b.get("content_bbox_pt")
                    pts_truncated = sig_b.get("vector_op_count", 0) > 4096
                    for tr in runs_a:
                        non_ws = "".join(str(tr.get("text", "")).split())
                        if len(non_ws) < 2:
                            continue
                        bx0, by0, bx1, by1 = tr["bbox_pt"]
                        fs = float(tr.get("font_size_pt", 8.0))
                        pad = max(10.0, 1.5 * fs)
                        if pts_truncated and bb_b_all is not None and "PDF_PAGE_GEOMETRY_BBOX_DRIFT" not in page_issues:
                            if (
                                bx0 < bb_b_all[0] - pad
                                or by0 < bb_b_all[1] - pad
                                or bx1 > bb_b_all[2] + pad
                                or by1 > bb_b_all[3] + pad
                            ):
                                page_issues.append("PDF_PAGE_UNMATCHED_TEXT_ANNOTATION")
                                break
                        else:
                            near_cnt = sum(
                                1
                                for px, py in pts_b
                                if (bx0 - pad) <= px <= (bx1 + pad) and (by0 - pad) <= py <= (by1 + pad)
                            )
                            if near_cnt < (2 if len(non_ws) <= 2 else 3):
                                page_issues.append("PDF_PAGE_UNMATCHED_TEXT_ANNOTATION")
                                break
            elif runs_b and sig_a["text_op_count"] == 0:
                if exp_texts_page is not None:
                    if exp_texts_page:
                        # Expected text existed in DXF and replot emitted text, while delivered outlined or dropped it:
                        # verify delivered has vector ink covering bbox without geometry drift
                        if "PDF_PAGE_GEOMETRY_BBOX_DRIFT" in page_issues or sig_a.get("vector_op_count", 0) == 0:
                            page_issues.append("PDF_PAGE_UNMATCHED_TEXT_ANNOTATION")
                    else:
                        page_issues.append("PDF_PAGE_UNMATCHED_TEXT_ANNOTATION")
                else:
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
            elif exp_texts_page is not None and exp_texts_page and sig_a["text_op_count"] == 0 and sig_b["text_op_count"] == 0:
                if sig_a.get("vector_op_count", 0) == 0:
                    page_issues.append("PDF_PAGE_UNMATCHED_TEXT_ANNOTATION")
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
    if sha_a != snapshot_a.sha256 or sha_b != snapshot_b.sha256:
        raise ValueError("PDF changed during independent page comparison")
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


def _summarize_representative_entities(dxf_path: Path, *, dxf_doc: Any | None = None) -> dict[str, Any]:
    from cad_skill_core.inspection.legacy_audit import audit_legacy_dxf

    doc = dxf_doc if dxf_doc is not None else ezdxf.readfile(dxf_path)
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

    legacy = audit_legacy_dxf(dxf_path, dxf_doc=doc)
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

    try:
        with _hold_installation_binaries(installation):
            outcome = base_exec._run_process(
                argv,
                cwd=stage_dir,
                env=env,
                timeout_seconds=timeout_seconds,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
            )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        return False, f"CAD console process failed ({type(exc).__name__})", stdout_path, stderr_path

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
        combined = "\n".join(base_exec._decoded_log(p) for p in (stdout_path, stderr_path))
    except Exception as exc:
        return False, str(exc), stdout_path, stderr_path

    errors = [int(first or second) for first, second in _AUDIT_ERRORS_RE.findall(combined)]
    if "_.AUDIT" in script_text and not errors:
        return False, "CAD AUDIT result was not available in the console log", stdout_path, stderr_path
    if any(errors):
        return (
            False,
            f"native CAD AUDIT reported {max(errors)} error(s) during verification",
            stdout_path,
            stderr_path,
        )
    return True, "ok", stdout_path, stderr_path


_NATIVE_DXFOUT = (
    "_.AUDIT\n_Yes\n"
    "_.DXFOUT\nreadback.dxf\n_Version\n2018\n16\n"
    f'(princ "\\n{_DXFOUT_SENTINEL}\\n")\n'
    "_.QUIT\n_No\n"
)


def readback_via_selected_console(
    source: Path, output: Path, driver: dict[str, Any], *, timeout_seconds: float = 120.0,
) -> dict[str, Any]:
    """Reopen a fresh copy with the exact trusted console selected in this live run."""
    requested = driver.get("driver_id")
    if requested not in ("autocad", "zwcad", "gstarcad") or driver.get("status") != "executed":
        raise ValueError("A verified live native driver is required for DWG readback")
    # Re-probe the vendor. Never execute an executable path read from a receipt.
    installation, _, _ = select_preferred_installation(
        driver_preference=requested, require_3dsolid=False, allow_oda=False,
    )
    if (installation is None or not installation.trusted or installation.console_exe is None
            or installation.driver_id != requested or str(installation.console_exe) != driver.get("console_exe")
            or installation.version != driver.get("version") or installation.release_code != driver.get("release_code")):
        return {"status": "unavailable", "driver_id": requested, "message_zh": "原生回读程序身份已变或无法核验。"}
    _reject_reparse_components(source, "native_readback_source")
    _reject_reparse_components(output, "native_readback_dir")
    _validate_dwg_header(source)
    original = sha256_file(source)
    output.mkdir(parents=True, exist_ok=False)
    staged = output / "saved.dwg"
    shutil.copyfile(source, staged)
    if sha256_file(staged) != original:
        raise ValueError("DWG changed before the native readback")
    ok, message, _, _ = _run_console_script(
        installation, stage_dir=output, input_file=staged, script_text=_NATIVE_DXFOUT,
        required_sentinel=_DXFOUT_SENTINEL, timeout_seconds=timeout_seconds,
    )
    if not ok:
        return {"status": "failed", "driver_id": requested, "message_zh": message}
    readback = output / "readback.dxf"
    _reject_reparse_components(readback, "native_readback_output")
    _validate_dxf_file(readback)
    if sha256_file(source) != original or sha256_file(staged) != original:
        raise ValueError("DWG changed during the native readback")
    return {"status": "succeeded", "driver_id": requested, "dxf_path": str(readback),
            "readback_dwg_sha256": original, "readback_dxf_sha256": sha256_file(readback)}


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
    presentation: str | None = None,
    task_work_dir: Path | str | None = None,
    delivered_dwg: Path | str | None = None,
    delivered_pdf: Path | str | None = None,
    output_stem: str | None = None,
    evidence_filename: str = "delivery-evidence.json",
    plot_layouts: Sequence[str] | Literal["auto", "all"] | None = "auto",
    driver_preference: Literal["auto", "autocad", "zwcad", "gstarcad", "opensource"] = "opensource",
    ctb_path: Path | str | None = None,
    allowed_versions: Sequence[str] | None = None,
    configured_path: Path | None = None,
    bbox_tolerance_mm: float = 0.5,
    timeout_seconds: float = 120.0,
    dxf_doc: Any | None = None,
) -> dict[str, Any]:
    """Execute or validate the 4-part formal DWG/PDF delivery evidence chain and bind to file SHA-256s."""
    started = time.monotonic()
    src_dxf = Path(source_dxf).expanduser().resolve(strict=True)
    if dxf_doc is not None:
        if not src_dxf.is_file() or src_dxf.stat().st_size == 0:
            raise ValueError(f"DXF file is missing or empty: {src_dxf}")
    else:
        _validate_dxf_file(src_dxf)
    src_dxf_sha = sha256_file(src_dxf)

    stem = _checked_output_stem(output_stem if output_stem is not None else src_dxf.stem)
    raw_output = Path(output_dir).expanduser()
    _reject_reparse_components(raw_output, "output_dir")
    out_root = raw_output.resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    work_root = (
        Path(task_work_dir).expanduser()
        if task_work_dir is not None
        else out_root / ".delivery-work"
    )
    _reject_reparse_components(work_root, "task_work_dir")
    work_root = work_root.resolve()
    work_root.mkdir(parents=True, exist_ok=True)

    safe_ev_name = _delivery_json_path(out_root, evidence_filename).name
    if str(driver_preference or "").strip().lower() == "opensource":
        from .vector_pdf_delivery import run_opensource_vector_delivery_verification

        return run_opensource_vector_delivery_verification(
            src_dxf,
            out_root,
            output_stem=stem,
            evidence_filename=safe_ev_name,
            plot_layouts=plot_layouts,
            ctb_source=ctb_path or "gb-standard.ctb",
            dxf_doc=dxf_doc,
            presentation=presentation,
        )

    from ..dxf_safety import read_dxf_private
    from ..inspection.engineering_style import inspect_engineering_style
    source_style = inspect_engineering_style(read_dxf_private(src_dxf), presentation=presentation)
    if source_style["status"] != "passed":
        raise ValueError(source_style["issues"][0]["message"])
    layouts = resolve_plot_layouts(src_dxf, plot_layouts, dxf_doc=dxf_doc)
    rep_summary = _summarize_representative_entities(src_dxf, dxf_doc=dxf_doc)

    installation, skip_reason, err_code = select_preferred_installation(
        driver_preference=driver_preference,
        allowed_versions=tuple(allowed_versions) if allowed_versions is not None else None,
        configured_path=configured_path,
        require_3dsolid=False,
        allow_oda=False,
    )
    if installation is not None and (
        installation.driver_id not in ("autocad", "zwcad", "gstarcad")
        or driver_preference not in ("auto", installation.driver_id)
    ):
        installation, skip_reason, err_code = None, "Requested trusted console does not match.", "untrusted"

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
            "delivery_allowed": False, "artifact_role": "verification_copy",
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
        atomic_write_text(ev_path, json.dumps(report, ensure_ascii=False, indent=2))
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
        ok_dxfout, msg_dxfout, _, _ = _run_console_script(
            installation,
            stage_dir=s_dxfout,
            input_file=dxfout_in,
            script_text=_NATIVE_DXFOUT,
            required_sentinel=_DXFOUT_SENTINEL,
            timeout_seconds=timeout_seconds,
        )
        rt_ok = False
        layer_state_check = None
        edit_geometry_check = None
        rt_payload: dict[str, Any] = {}
        rt_summary = msg_dxfout
        readback_digest = None
        readback_style = None
        if ok_dxfout:
            readback_dxf = s_dxfout / "readback.dxf"
            try:
                _reject_reparse_components(readback_dxf, "native_delivery_readback")
                _validate_dxf_file(readback_dxf)
                readback_digest = sha256_file(readback_dxf)
                readback_style = inspect_engineering_style(read_dxf_private(readback_dxf), presentation=presentation)
                if readback_style["status"] != "passed":
                    raise ValueError(readback_style["issues"][0]["message"])
                rt_report = verify_dxf_structural_equivalence(
                    src_dxf,
                    readback_dxf,
                    bbox_tolerance_mm=bbox_tolerance_mm,
                    compare_edit_geometry=True,
                )
                if sha256_file(dxfout_in) != pub_dwg_sha_initial or sha256_file(readback_dxf) != readback_digest:
                    raise ValueError("Native readback snapshot changed")
                rt_payload = rt_report.to_dict()
                layer_state_check = _layer_state_check(rt_report)
                edit_geometry_check = _edit_geometry_check(rt_report)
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
            "readback_dwg_sha256": pub_dwg_sha_initial,
            "readback_dxf_sha256": readback_digest,
            "engineering_style": {"source": source_style, "readback": readback_style},
            "readback_driver_id": installation.driver_id,
            "roundtrip_report": rt_payload,
            "layer_state_check": layer_state_check,
            "edit_geometry_check": edit_geometry_check,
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
            "delivery_allowed": False, "artifact_role": "verification_copy",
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
        _seal_delivery_evidence(report)
        ev_path = out_root / safe_ev_name
        atomic_write_text(ev_path, json.dumps(report, ensure_ascii=False, indent=2))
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
        "delivery_allowed": False, "artifact_role": "verification_copy",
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
    ev_path = _delivery_json_path(out_root, evidence_filename)
    atomic_write_text(ev_path, json.dumps(report, ensure_ascii=False, indent=2))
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
_PDF_DIRECT_PAINT_OPS = frozenset(
    {"S", "s", "f", "F", "f*", "B", "B*", "b", "b*", "Tj", "TJ", "'", '"', "BI", "sh"}
)
_PDF_LEX_DELIMS = frozenset(b" \t\r\n\x0c\x00()<>[]{}/%")


_PDF_DIRECT_PAINT_OPS_BYTES = frozenset(
    {b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*", b"Tj", b"TJ", b"'", b'"', b"sh"}
)
_FAST_PDF_LEX_STRIP_RE = re.compile(rb"\((?:\\.|[^\\()])*\)|<(?!<)[^>]*>|%[^\r\n]*")
_PDF_STREAM_DIGEST_SHA_CACHE: dict[str, dict[str, Any]] = {}


def _lex_pdf_content_stream_operators(data: bytes) -> tuple[int, list[str]]:
    """Lex a PDF content stream stripping `%...\\n` comments, `(...)`/`<...>` literals, and `/Names`.

    Returns `(direct_paint_ops_count, invoked_xobject_names)`.
    """
    if not data:
        return 0, []
    if b"BI" not in data and b"<<" not in data:
        if b"(" in data or b"<" in data or b"%" in data:
            cleaned_lex = _FAST_PDF_LEX_STRIP_RE.sub(b" ", data)
        else:
            cleaned_lex = data
        if (
            b"(" not in cleaned_lex
            and b")" not in cleaned_lex
            and b"<" not in cleaned_lex
            and b">" not in cleaned_lex
        ):
            if b"Do" not in cleaned_lex:
                tok_stream = cleaned_lex.replace(b"/", b" /").replace(b"[", b" ").replace(b"]", b" ")
                direct_ops_fast = sum(1 for tok in tok_stream.split() if tok in _PDF_DIRECT_PAINT_OPS_BYTES)
                return direct_ops_fast, []
            direct_ops_fast = 0
            do_names_fast: list[str] = []
            last_nm_b: bytes | None = None
            for tok in cleaned_lex.replace(b"/", b" /").replace(b"[", b" ").replace(b"]", b" ").split():
                if tok.startswith(b"/"):
                    last_nm_b = tok
                elif tok == b"Do":
                    if last_nm_b:
                        do_names_fast.append(last_nm_b.decode("latin1", errors="replace"))
                    last_nm_b = None
                else:
                    if tok in _PDF_DIRECT_PAINT_OPS_BYTES:
                        direct_ops_fast += 1
                    last_nm_b = None
            return direct_ops_fast, do_names_fast
    direct_ops = 0
    do_names: list[str] = []
    last_name: str | None = None
    n = len(data)
    i = 0
    while i < n:
        ch = data[i]
        if ch in (0, 9, 10, 12, 13, 32):
            i += 1
            continue
        if ch == 37:  # '%' comment until EOL
            while i < n and data[i] not in (10, 13):
                i += 1
            continue
        if ch == 40:  # '(' literal string with escapes & nested parens
            i += 1
            depth = 1
            while i < n and depth > 0:
                b = data[i]
                if b == 92:  # '\\'
                    i += 2
                    continue
                if b == 40:
                    depth += 1
                elif b == 41:
                    depth -= 1
                i += 1
            last_name = None
            continue
        if ch == 60:  # '<' hex string or '<<' dict start
            if i + 1 < n and data[i + 1] == 60:
                i += 2
            else:
                end_hex = data.find(b">", i + 1)
                i = (end_hex + 1) if end_hex != -1 else n
            last_name = None
            continue
        if ch == 62:  # '>' or '>>'
            if i + 1 < n and data[i + 1] == 62:
                i += 2
            else:
                i += 1
            last_name = None
            continue
        if ch in (91, 93, 123, 125):  # [ ] { }
            i += 1
            last_name = None
            continue
        if ch == 47:  # '/Name'
            start_nm = i
            i += 1
            while i < n and data[i] not in _PDF_LEX_DELIMS:
                i += 1
            last_name = data[start_nm:i].decode("latin1", errors="replace")
            continue

        start_tok = i
        while i < n and data[i] not in _PDF_LEX_DELIMS:
            i += 1
        word = data[start_tok:i].decode("latin1", errors="replace")
        if word == "BI":
            direct_ops += 1
            m_ei = re.search(rb"(?:^|[\s])EI(?=[\s<(/%\[]|$)", data[i:])
            i = (i + m_ei.end()) if m_ei else n
            last_name = None
            continue
        if word == "Do":
            if last_name:
                do_names.append(last_name)
            last_name = None
            continue
        if word in _PDF_DIRECT_PAINT_OPS:
            direct_ops += 1
        last_name = None
    return direct_ops, do_names


def _digest_pdf_xobjects_recursive(
    resources_obj: Any,
    invoked_names: Sequence[str],
    visited_ids: set[int],
    depth: int = 0,
) -> tuple[int, str]:
    """Recursively hash `/Resources/XObject` Form & Image streams and count genuine painted ops."""
    if depth > 16 or resources_obj is None:
        return 0, ""
    try:
        res_dict = resources_obj.get_object() if hasattr(resources_obj, "get_object") else resources_obj
    except Exception:
        return 0, ""
    if not isinstance(res_dict, Mapping) or "/XObject" not in res_dict:
        return 0, ""
    try:
        xobj_raw = res_dict["/XObject"]
        xobj_map = xobj_raw.get_object() if hasattr(xobj_raw, "get_object") else xobj_raw
    except Exception:
        return 0, ""
    if not isinstance(xobj_map, Mapping):
        return 0, ""

    extra_ops = 0
    x_tokens: list[str] = []
    invoked_counter = Counter(invoked_names)
    for xk in sorted(str(k) for k in xobj_map.keys()):
        try:
            ref_or_obj = xobj_map[xk]
            obj_id = getattr(ref_or_obj, "idnum", None)
            x_stream = ref_or_obj.get_object() if hasattr(ref_or_obj, "get_object") else ref_or_obj
        except Exception:
            continue
        if obj_id is not None and obj_id in visited_ids:
            continue
        next_visited = set(visited_ids)
        if obj_id is not None:
            next_visited.add(obj_id)

        subtype = str(x_stream.get("/Subtype", "") if isinstance(x_stream, Mapping) else "")
        try:
            x_bytes = x_stream.get_data() if hasattr(x_stream, "get_data") else b""
        except Exception:
            x_bytes = b""
        x_sha = hashlib.sha256(x_bytes or b"").hexdigest()
        call_mult = max(1, invoked_counter.get(xk, 0)) if xk in invoked_counter else 0

        if subtype == "/Image":
            w_im = int(x_stream.get("/Width", 0) or 0) if isinstance(x_stream, Mapping) else 0
            h_im = int(x_stream.get("/Height", 0) or 0) if isinstance(x_stream, Mapping) else 0
            if call_mult > 0 and len(x_bytes) > 0:
                extra_ops += call_mult
            x_tokens.append(f"IMG:{xk}:{w_im}x{h_im}:{len(x_bytes)}:{x_sha}")
        elif subtype == "/Form":
            mat_v = list(x_stream.get("/Matrix", [1, 0, 0, 1, 0, 0])) if isinstance(x_stream, Mapping) else []
            bbox_v = list(x_stream.get("/BBox", [])) if isinstance(x_stream, Mapping) else []
            mat_s = ",".join(f"{round(float(v), 4)}" for v in mat_v)
            bbox_s = ",".join(f"{round(float(v), 3)}" for v in bbox_v)
            f_ops, f_do = _lex_pdf_content_stream_operators(x_bytes)
            sub_ops, sub_tok = _digest_pdf_xobjects_recursive(
                x_stream.get("/Resources") if isinstance(x_stream, Mapping) else None,
                f_do,
                next_visited,
                depth + 1,
            )
            if call_mult > 0:
                extra_ops += call_mult * (f_ops + sub_ops)
            x_tokens.append(f"FORM:{xk}:m=[{mat_s}]:b=[{bbox_s}]:ops={f_ops + sub_ops}:{x_sha}:{sub_tok}")
        else:
            x_tokens.append(f"XOBJ:{xk}:{subtype}:{len(x_bytes)}:{x_sha}")
    return extra_ops, ";".join(x_tokens)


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


def compute_pdf_stream_digest(
    pdf_path: Path | str,
    *,
    require_painted: bool = False,
) -> dict[str, Any]:
    """Parse `pdf_path` with `PdfReader` and return a deterministic structural painted-stream digest.

    Uses a real PDF lexical scanner (stripping `%...\\n` comments, `(...)`/`<...>` string literals,
    and `/Name` tokens) and recursively commits `/Resources/XObject` Form/Image streams, `/Rotate`,
    and `/CropBox`. When `require_painted=True`, raises `ValueError` if `total_paint_ops <= 0`.
    """
    raw = pdf_path if isinstance(pdf_path, Path) and pdf_path.is_absolute() else Path(pdf_path).expanduser()
    # Cached streams are keyed by freshly read bytes, never a name or timestamp.
    live_pdf_sha = sha256_file(raw)
    cached_pdf_dig = _PDF_STREAM_DIGEST_SHA_CACHE.get(live_pdf_sha)
    if cached_pdf_dig is not None:
        if require_painted and (
            cached_pdf_dig["total_stream_bytes"] <= 0 or cached_pdf_dig["total_paint_ops"] <= 0
        ):
            raise ValueError(f"PDF contains no painted content stream operators: {raw.name}")
        return {**cached_pdf_dig, "pages": [
            {**page, "size_pt": page["size_pt"].copy(), "crop_box_pt": page["crop_box_pt"].copy()}
            for page in cached_pdf_dig["pages"]
        ]}
    resolved = raw.resolve(strict=True)
    snapshot = _PdfSnapshot.read(resolved)
    if snapshot.sha256 != live_pdf_sha:
        raise ValueError("PDF changed before computing its stream digest")
    reader = PdfReader(BytesIO(snapshot.data))
    if len(reader.pages) < 1:
        raise ValueError(f"PDF has 0 pages: {resolved.name}")
    pages_summary: list[dict[str, Any]] = []
    total_stream_bytes = 0
    total_paint_ops = 0
    leaf_tokens: list[str] = []
    for idx, pg in enumerate(reader.pages, start=1):
        stream_bytes = _extract_page_raw_stream_bytes(pg)
        stream_len = len(stream_bytes)
        direct_ops, do_names = _lex_pdf_content_stream_operators(stream_bytes)
        eff_res_dict = _resolve_effective_page_resources(pg)
        xobj_ops, xobj_sig = _digest_pdf_xobjects_recursive(eff_res_dict, do_names, set())
        paint_ops = direct_ops + xobj_ops
        mb = pg.mediabox
        cb = pg.cropbox
        w_pt = round(float(mb.right) - float(mb.left), 2)
        h_pt = round(float(mb.top) - float(mb.bottom), 2)
        crop_box_pt = [
            round(float(cb.left), 2),
            round(float(cb.bottom), 2),
            round(float(cb.right), 2),
            round(float(cb.top), 2),
        ]
        rotate_deg = _resolve_effective_page_rotate(pg)
        page_sha = hashlib.sha256(
            stream_bytes + f"|rot={rotate_deg}|crop={crop_box_pt}|xobj={xobj_sig}".encode("utf-8")
        ).hexdigest()
        total_stream_bytes += stream_len
        total_paint_ops += paint_ops
        pages_summary.append(
            {
                "page": idx,
                "size_pt": [w_pt, h_pt],
                "crop_box_pt": crop_box_pt,
                "rotate_deg": rotate_deg,
                "stream_bytes": stream_len,
                "paint_ops": paint_ops,
                "stream_sha256": page_sha,
            }
        )
        leaf_tokens.append(
            f"{idx}:{w_pt}:{h_pt}:{crop_box_pt}:{rotate_deg}:{stream_len}:{paint_ops}:{page_sha}"
        )
    if require_painted and (total_stream_bytes <= 0 or total_paint_ops <= 0):
        raise ValueError(f"PDF contains no painted content stream operators: {resolved.name}")
    merkle_root = hashlib.sha256("|".join(leaf_tokens).encode("utf-8")).hexdigest()
    status_str = "verified" if (total_stream_bytes > 0 and total_paint_ops > 0) else "empty_or_unpainted"
    out_pdf_dig = {
        "schema": "cad-pdf-stream-digest/v1",
        "status": status_str,
        "page_count": len(pages_summary),
        "total_stream_bytes": total_stream_bytes,
        "total_paint_ops": total_paint_ops,
        "paint_ops": total_paint_ops,
        "digest_sha256": merkle_root,
        "pages": pages_summary,
    }
    if sha256_file(resolved) != live_pdf_sha:
        raise ValueError("PDF changed while computing its stream digest")
    _PDF_STREAM_DIGEST_SHA_CACHE[live_pdf_sha] = copy.deepcopy(out_pdf_dig)
    if len(_PDF_STREAM_DIGEST_SHA_CACHE) > 64:
        _PDF_STREAM_DIGEST_SHA_CACHE.pop(next(iter(_PDF_STREAM_DIGEST_SHA_CACHE)))
    return out_pdf_dig


def _verify_dwg_structural_integrity(path: Path) -> str:
    """Validate DWG magic version, structural header offsets, preview seeker bounds, and section table."""
    magic_str = _validate_dwg_header(path)
    if magic_str not in _VALID_DWG_RELEASES:
        raise ValueError(f"unsupported DWG version {magic_str!r}")
    compute_dwg_structure_digest(path)
    return magic_str


def _passing_plot_records(
    check: dict[str, Any], layouts: list[str], pdf: dict[str, Any], *, opensource: bool,
) -> bool:
    """Match each page of a claimed pass to the delivery, without opening paths in nested reports."""
    def pages_match(record: Any, *, check_layout: bool = False) -> bool:
        if not isinstance(record, dict) or record.get("status") != "passed" or record.get("issues"):
            return False
        pages = record.get("pages")
        if not isinstance(pages, list) or len(pages) != len(layouts):
            return False
        for number, (page, layout) in enumerate(zip(pages, layouts), 1):
            if (not isinstance(page, dict) or type(page.get("page_number")) is not int
                    or page["page_number"] != number or page.get("status") != "passed" or page.get("issues")):
                return False
            if check_layout and (page.get("layout_name") != layout or page.get("missing_strokes")
                                 or page.get("missing_fills") or page.get("entity_style_mismatch_count")):
                return False
        return True

    comparison = check.get("pdf_compare" if opensource else "comparison")
    if not pages_match(comparison):
        return False
    if any(type(v) is not int or v != len(layouts) for v in (
        pdf.get("page_count"), comparison.get("page_count"), comparison.get("replot_page_count"),
    )):
        return False
    if comparison.get("delivered_pdf_sha256") != pdf.get("sha256"):
        return False
    replot_sha = comparison.get("replot_pdf_sha256")
    if not isinstance(replot_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", replot_sha):
        return False
    if not opensource:
        # Native re-plots can legitimately produce byte-identical files.
        return comparison.get("comparison_mode") == "same_engine_strict"
    ctb = check.get("ctb_stream_verification")
    return (comparison.get("comparison_mode") == "cross_engine_independent"
            and comparison.get("engines_distinct") is True and replot_sha != pdf.get("sha256")
            and pages_match(ctb, check_layout=True) and ctb.get("passed") is True)


def _local_record(data: dict, *, domain: str, create: bool) -> dict | None:
    """Authenticate the complete record under a purpose separate from the drawing run."""
    from cad_skill_core.inspection.workflow_records import _local_key

    try:
        key = _local_key(create)
        if not key:
            return None
        body = json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        signature = hmac.digest(key, (domain + "\0" + digest).encode("ascii"), hashlib.sha256).hex()
        return {"schema": domain, "payload_sha256": digest, "stamp": signature}
    except (OSError, ValueError, TypeError, RuntimeError, RecursionError):
        return None


def _record_status(data: dict, claim: Any, *, domain: str) -> str:
    if claim is None:
        return "missing"
    if (not isinstance(claim, dict) or set(claim) != {"schema", "payload_sha256", "stamp"}
            or claim["schema"] != domain or not all(
                isinstance(claim[k], str) and re.fullmatch("[0-9a-f]{64}", claim[k])
                for k in ("payload_sha256", "stamp"))):
        return "invalid"
    local = _local_record(data, domain=domain, create=False)
    if not local:
        return "unavailable"
    if local["payload_sha256"] != claim["payload_sha256"]:
        return "changed"
    return "valid" if hmac.compare_digest(local["stamp"], claim["stamp"]) else "unavailable"


_DELIVERY_DOMAIN = "cad-local-delivery/v1"


def _receipt_body(data: dict) -> dict:
    # The on-disk receipt has no self-reference. Its path is attached only to
    # the in-memory response, never used to select a bound drawing or backend.
    return {k: v for k, v in data.items() if k not in ("local_delivery_receipt", "evidence_path")}


def _seal_delivery_evidence(data: dict) -> bool:
    """Called only at a verified conversion or publication boundary, never on input JSON."""
    data.pop("local_delivery_receipt", None)
    if data.get("status") != "passed":
        return False
    proof = _local_record(_receipt_body(data), domain=_DELIVERY_DOMAIN, create=True)
    if proof is None:
        return False
    data["local_delivery_receipt"] = proof
    return True


def _delivery_record_status(data: dict) -> str:
    return _record_status(_receipt_body(data), data.get("local_delivery_receipt"), domain=_DELIVERY_DOMAIN)


def verify_delivery_evidence_freshness(
    evidence_or_path: dict[str, Any] | Path | str,
    *,
    expected_dxf_sha256: str | None = None,
    allowed_roots: Sequence[Path | str] | None = None,
    require_local_receipt: bool = True,
) -> dict[str, Any]:
    """Validate that a `delivery-evidence.json` record still matches current on-disk file SHA-256 digests."""
    ev_path: Path | None = None
    if isinstance(evidence_or_path, (Path, str)):
        try:
            ev_path = Path(evidence_or_path).expanduser().resolve(strict=True)
            payload = json.loads(ev_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return {"fresh": False, "status": "failed", "reason": "unreadable delivery evidence",
                    "mismatches": ["invalid_delivery_evidence"]}
    else:
        payload = evidence_or_path

    if not isinstance(payload, dict) or not isinstance(payload.get("bound_files", {}), dict):
        return {"fresh": False, "status": "failed", "reason": "invalid delivery evidence",
                "mismatches": ["invalid_binding"]}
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
    missing_proof: list[str] = []
    status = payload.get("status")
    if status not in ("passed", "failed", "pending_confirmation"):
        mismatches.append("invalid_delivery_status")
    if "delivery_allowed" in payload or "artifact_role" in payload:
        role = payload.get("artifact_role")
        approved = role == "formal_delivery"
        if (role not in ("formal_delivery", "verification_copy", "preview")
                or payload.get("delivery_allowed") is not approved
                or approved and (status != "passed" or payload.get("origin") not in ("controlled_pipeline", "external")
                                 or not isinstance(payload.get("delivery_requirements"), dict))):
            mismatches.append("delivery:invalid_approval_scope")
    layouts = payload.get("plot_layouts")
    if ("plot_layouts" in payload or status == "passed") and (
        not isinstance(layouts, list) or not layouts
        or any(not isinstance(item, str) or not item.strip() for item in layouts)
        or len({item.strip().casefold() for item in layouts}) != len(layouts)
    ):
        mismatches.append("plot_layouts:invalid")
    if "missing_evidence" in payload and (
        not isinstance(payload["missing_evidence"], list)
        or any(not isinstance(item, str) for item in payload["missing_evidence"])
    ):
        mismatches.append("invalid_missing_evidence")
    if status == "passed":
        checks = payload.get("checks") or {}
        for key in ALL_FORMAL_DELIVERY_CHECKS:
            check = checks.get(key) if isinstance(checks, dict) else None
            if (not isinstance(check, dict) or check.get("id") != key
                    or check.get("status") != "passed" or check.get("missing_evidence") != []):
                mismatches.append(f"{key}:missing_passing_result")
        if payload.get("missing_evidence"):
            mismatches.append("passed_with_missing_evidence")
        backend = payload.get("verification_backend")
        opensource = backend == "opensource_vector_closed_loop"
        driver = payload.get("driver")
        if (not isinstance(driver, dict) or not driver.get("driver_id")
                or driver.get("status") != ("ready" if opensource else "executed")
                or (not opensource and (backend is not None
                                         or driver.get("driver_id") not in ("autocad", "zwcad", "gstarcad")
                                         or driver.get("requested") not in ("auto", driver.get("driver_id"))))):
            mismatches.append("driver:invalid_verification_backend")
        if not mismatches and not opensource:
            proof = checks["dxf_readback_equivalence"]
            dwg = bound.get("delivered_dwg")
            if "readback_dxf_sha256" not in proof:
                missing_proof.append("native_dxf_readback")
            elif (not isinstance(dwg, dict) or proof.get("readback_dwg_sha256") != dwg.get("sha256")
                    or checks["dwg_reopen_audit"].get("dwg_sha256") != dwg.get("sha256")
                    or proof.get("readback_driver_id") != driver["driver_id"]
                    or not re.fullmatch(r"[0-9a-f]{64}", str(proof["readback_dxf_sha256"]))):
                mismatches.append("dxf_readback_equivalence:invalid_native_binding")
        if not mismatches:
            pdf = bound.get("delivered_pdf")
            if not isinstance(pdf, dict) or not _passing_plot_records(
                checks["pdf_independent_replot_compare"], layouts, pdf, opensource=opensource,
            ):
                mismatches.append("pdf_independent_replot_compare:inconsistent_records")
        if not mismatches:
            equivalence = checks["dxf_readback_equivalence"]
            layers = equivalence.get("layer_state_check")
            if "layer_state_check" not in equivalence:
                missing_proof.append("layer_state_check")
            elif (not isinstance(layers, dict)
                  or type(layers.get("source_layers")) is not int or layers["source_layers"] < 1
                  or type(layers.get("compared_layers")) is not int
                  or layers["compared_layers"] != layers["source_layers"]
                  or layers.get("changes") != []):
                mismatches.append("dxf_readback_equivalence:invalid_layer_state_check")
            geometry = equivalence.get("edit_geometry_check")
            if "edit_geometry_check" not in equivalence:
                missing_proof.append("edit_geometry_check")
            elif (not isinstance(geometry, dict)
                  or type(geometry.get("source_units")) is not int
                  or type(geometry.get("readback_units")) is not int
                  or geometry["source_units"] != geometry["readback_units"]
                  or not isinstance(geometry.get("source_digest"), str)
                  or not re.fullmatch(r"[0-9a-f]{64}", geometry["source_digest"])
                  or geometry["source_digest"] != geometry.get("readback_digest")):
                mismatches.append("dxf_readback_equivalence:invalid_edit_geometry_check")
            elif "schema" not in geometry:
                # Unversioned digests did not bind populated paper settings.
                missing_proof.append("edit_geometry_check")
            elif geometry["schema"] != EDIT_GEOMETRY_SCHEMA:
                mismatches.append("dxf_readback_equivalence:unsupported_edit_geometry_check")
            elif "text_styles" not in geometry:
                # Earlier v1 receipts compared style names, not their definitions.
                missing_proof.append("text_style_check")
            else:
                styles = geometry["text_styles"]
                if (not isinstance(styles, dict)
                        or type(styles.get("source_styles")) is not int or styles["source_styles"] < 0
                        or type(styles.get("readback_styles")) is not int
                        or styles["readback_styles"] != styles["source_styles"] or styles.get("changes") != []):
                    mismatches.append("dxf_readback_equivalence:invalid_text_style_check")
            reopened = checks["dwg_reopen_audit"]
            precision = geometry.get("dimension_precision", {}) if isinstance(geometry, dict) else {}
            if isinstance(geometry, dict) and "dimension_precision" in geometry and (
                not isinstance(precision, dict) or precision.get("changes") != []
            ):
                mismatches.append("dxf_readback_equivalence:invalid_dimension_precision")
            elif "dimdec_evidence_sha256" in reopened or "dwg_evidence" in precision:
                from ._libredwg_dimdec import valid_saved_evidence

                if not opensource or not valid_saved_evidence(precision, reopened, bound.get("delivered_dwg")):
                    mismatches.append("dxf_readback_equivalence:invalid_dimdec_evidence")
        if opensource and not mismatches:
            # Earlier reports could use the source document in place of the
            # readback and only tested a newly added line. Keep valid file
            # bindings but require a new probe before accepting those claims.
            reopened = checks["dwg_reopen_audit"]
            if not _matched_offline_engines(driver, reopened):
                mismatches.append("dwg_reopen_audit:engine_mismatch")
            dwg = bound.get("delivered_dwg")
            if "writer_fields_remaining" not in reopened:
                missing_proof.append("writer_fields_remaining")
            elif reopened["writer_fields_remaining"] != []:
                mismatches.append("dwg_reopen_audit:writer_fields_remaining")
            if "readback_dwg_sha256" in reopened and (
                not isinstance(dwg, dict) or reopened["readback_dwg_sha256"] != dwg.get("sha256")
            ):
                mismatches.append("dwg_reopen_audit:dwg_sha256_mismatch")
            if "conversion_reused" not in reopened:
                missing_proof.append("conversion_reused")
            elif type(reopened["conversion_reused"]) is not bool:
                mismatches.append("dwg_reopen_audit:invalid_conversion_reuse")
            digest = reopened.get("readback_dxf_sha256")
            if digest is None:
                missing_proof.append("readback_dxf_sha256")
            elif not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
                mismatches.append("dwg_reopen_audit:invalid_readback_sha256")
            probe = checks["representative_object_editability"].get("probe")
            if probe is None:
                missing_proof.append("readback_entity_copy")
            elif (not isinstance(probe, dict) or probe.get("mode") != "readback_entity_copy"
                  or probe.get("entity_type") not in ("LINE", "CIRCLE", "ARC", "LWPOLYLINE", "TEXT", "MTEXT")
                  or not all(probe.get(k) is True for k in ("translated", "removed", "original_unchanged"))
                  or not all(isinstance(probe.get(k), str) and probe[k].strip()
                             for k in ("handle", "layout", "layer", "entity_type"))):
                mismatches.append("representative_object_editability:invalid_probe")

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
                live_pdf_digest = compute_pdf_stream_digest(fpath, require_painted=True)
            except Exception:
                mismatches.append("delivered_pdf:invalid_pdf_structure")
                continue
            rec_pages = entry.get("page_count")
            if isinstance(layouts, list) and live_pdf_digest["page_count"] != len(layouts):
                mismatches.append("plot_layouts:page_count_mismatch")
            if isinstance(rec_pages, int) and rec_pages > 0 and live_pdf_digest["page_count"] != rec_pages:
                mismatches.append("delivered_pdf:page_count_mismatch")
            for record in (entry, payload):
                if "pdf_stream_digest" not in record:
                    continue
                rec_digest = record["pdf_stream_digest"]
                if (not isinstance(rec_digest, dict)
                        or str(rec_digest.get("digest_sha256", "")).lower() != live_pdf_digest["digest_sha256"].lower()):
                    mismatches.append("delivered_pdf:stream_digest_mismatch")
                    break

        actual_sha = sha256_file(fpath)
        if actual_sha.lower() != str(entry.get("sha256", "")).lower():
            mismatches.append(f"{key}:sha256_mismatch")
        if key == "source_dxf":
            top_src_sha = payload.get("source_dxf_sha256")
            if isinstance(top_src_sha, str) and top_src_sha and actual_sha.lower() != top_src_sha.lower():
                mismatches.append("source_dxf:top_level_sha256_mismatch")
            if expected_dxf_sha256 is not None and actual_sha.lower() != expected_dxf_sha256.lower():
                mismatches.append("source_dxf:target_mismatch")

    # Keep precise diagnostics for incomplete legacy records. Missing proof
    # never authorizes a release, including when all file hashes still agree.
    if status == "passed" and not missing_proof:
        receipt = _delivery_record_status(payload)
        if receipt in ("changed", "invalid"):
            mismatches.append("delivery:receipt_mismatch")
        elif receipt != "valid" and (require_local_receipt or payload.get("delivery_allowed") is True):
            missing_proof.append("local_delivery_receipt")
    if mismatches:
        return {
            "fresh": False,
            "status": "failed",
            "reason": "delivery evidence invalidated by file hash mismatch or missing artifact",
            "mismatches": mismatches,
        }

    return {
        "fresh": True,
        "status": "pending_confirmation" if missing_proof else status,
        "mismatches": [],
        "missing_evidence": list(payload.get("missing_evidence") or []) + missing_proof,
    }


MERKLE_DELIVERY_MANIFEST_V1_SCHEMA = "cad-merkle-delivery-manifest/v1"
MERKLE_DELIVERY_MANIFEST_V2_SCHEMA = "cad-merkle-delivery-manifest/v2"
MERKLE_DELIVERY_MANIFEST_V3_SCHEMA = "cad-merkle-delivery-manifest/v3"
MERKLE_DELIVERY_MANIFEST_V4_SCHEMA = "cad-merkle-delivery-manifest/v4"
MERKLE_DELIVERY_MANIFEST_SCHEMA = MERKLE_DELIVERY_MANIFEST_V2_SCHEMA
VALID_MERKLE_WITNESS_ROLES: tuple[str, ...] = ("drafter", "checker", "approver", "reviewer")
MERKLE_LEAF_ORDER: tuple[str, str, str, str] = (
    "dxf_entity_graph_leaf",
    "pdf_painted_stream_leaf",
    "dwg_structure_leaf",
    "audit_evidence_leaf",
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX64_ANYCASE_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SYSTEM_ROOT_DIRS = frozenset(
    {"/", "/tmp", "/private", "/private/tmp", "/var", "/private/var", "/etc", "/Users", "/home", "/Volumes"}
)
_ZERO_WIDTH_EXTRA_CHARS = frozenset("\u00ad\u034f\u180e\u200b\u200c\u200d\u200e\u200f\u2060\ufeff")

try:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey as _CryptoEd25519PrivateKey,
        Ed25519PublicKey as _CryptoEd25519PublicKey,
    )
except Exception:
    _CryptoEd25519PrivateKey = None  # type: ignore[assignment,misc]
    _CryptoEd25519PublicKey = None  # type: ignore[assignment,misc]


_CANONICAL_JSON = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _merkle_leaf_hash_v1(leaf_name: str, status: str, payload_sha256: str) -> str:
    token = f"cad-merkle-leaf/v1:{leaf_name}:{status}:{payload_sha256.lower()}"
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _merkle_leaf_hash_v2(
    *,
    leaf_name: str,
    leaf_index: int,
    status: str,
    artifact_relpath: str | None,
    payload_sha256: str,
    summary: Mapping[str, Any] | None,
) -> str:
    # The in-process leaf summaries are flat JSON records. Avoid a second encode
    # and a decode on each leaf; retain JSON coercion for other mappings.
    canon_summary = None
    if isinstance(summary, Mapping):
        canon_summary = dict(summary)
        if not all(type(k) is str and type(v) in (str, int, bool, float, type(None))
                   for k, v in canon_summary.items()):
            canon_summary = json.loads(json.dumps(canon_summary, ensure_ascii=False))
    preimage = {
        "v": "cad-merkle-leaf/v2",
        "leaf_name": str(leaf_name),
        "leaf_index": int(leaf_index),
        "status": str(status),
        "artifact_relpath": artifact_relpath,
        "payload_sha256": str(payload_sha256).lower(),
        "summary": canon_summary,
    }
    canon_bytes = _CANONICAL_JSON.encode(preimage).encode("utf-8")
    return hashlib.sha256(canon_bytes).hexdigest()


def _merkle_leaf_hash(
    leaf_name: str,
    status: str,
    payload_sha256: str,
    *,
    schema_version: str = MERKLE_DELIVERY_MANIFEST_V2_SCHEMA,
    leaf_index: int = 0,
    artifact_relpath: str | None = None,
    summary: Mapping[str, Any] | None = None,
) -> str:
    if schema_version == MERKLE_DELIVERY_MANIFEST_V1_SCHEMA:
        return _merkle_leaf_hash_v1(leaf_name, status, payload_sha256)
    return _merkle_leaf_hash_v2(
        leaf_name=leaf_name,
        leaf_index=leaf_index,
        status=status,
        artifact_relpath=artifact_relpath,
        payload_sha256=payload_sha256,
        summary=summary,
    )


_ED25519_P = (1 << 255) - 19
_ED25519_L = (1 << 252) + 27742317777372353535851937790883648493
_ED25519_D = (-121665 * pow(121666, _ED25519_P - 2, _ED25519_P)) % _ED25519_P
_ED25519_D2 = (2 * _ED25519_D) % _ED25519_P
_ED25519_I = pow(2, (_ED25519_P - 1) // 4, _ED25519_P)
_ED25519_BY = (4 * pow(5, _ED25519_P - 2, _ED25519_P)) % _ED25519_P


def _ed25519_xrecover(y: int) -> int:
    xx = ((y * y - 1) * pow(_ED25519_D * y * y + 1, _ED25519_P - 2, _ED25519_P)) % _ED25519_P
    x = pow(xx, (_ED25519_P + 3) // 8, _ED25519_P)
    if (x * x - xx) % _ED25519_P != 0:
        x = (x * _ED25519_I) % _ED25519_P
    if (x * x - xx) % _ED25519_P != 0:
        raise ValueError("Invalid Ed25519 curve point")
    if x & 1:
        x = _ED25519_P - x
    return x


_ED25519_BX = _ed25519_xrecover(_ED25519_BY)
_ED25519_BASE = (_ED25519_BX, _ED25519_BY, 1, (_ED25519_BX * _ED25519_BY) % _ED25519_P)


def _ed25519_point_add(
    p1: tuple[int, int, int, int], p2: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _ED25519_P
    b = ((y1 + x1) * (y2 + x2)) % _ED25519_P
    c = (t1 * _ED25519_D2 * t2) % _ED25519_P
    d = (z1 * 2 * z2) % _ED25519_P
    e = (b - a) % _ED25519_P
    f = (d - c) % _ED25519_P
    g = (d + c) % _ED25519_P
    h = (b + a) % _ED25519_P
    return ((e * f) % _ED25519_P, (g * h) % _ED25519_P, (f * g) % _ED25519_P, (e * h) % _ED25519_P)


def _ed25519_point_dbl(p1: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x1, y1, z1, _t1 = p1
    a = (x1 * x1) % _ED25519_P
    b = (y1 * y1) % _ED25519_P
    c = (2 * z1 * z1) % _ED25519_P
    h = (a + b) % _ED25519_P
    xys = x1 + y1
    e = (h - xys * xys) % _ED25519_P
    g = (a - b) % _ED25519_P
    f = (c + g) % _ED25519_P
    return ((e * f) % _ED25519_P, (g * h) % _ED25519_P, (f * g) % _ED25519_P, (e * h) % _ED25519_P)


def _ed25519_add_niels(
    p1: tuple[int, int, int, int], n2: tuple[int, int, int]
) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p1
    yp_x, ym_x, t2d = n2
    a = ((y1 - x1) * ym_x) % _ED25519_P
    b = ((y1 + x1) * yp_x) % _ED25519_P
    c = (t1 * t2d) % _ED25519_P
    d = (z1 + z1) % _ED25519_P
    e = (b - a) % _ED25519_P
    f = (d - c) % _ED25519_P
    g = (d + c) % _ED25519_P
    h = (b + a) % _ED25519_P
    return ((e * f) % _ED25519_P, (g * h) % _ED25519_P, (f * g) % _ED25519_P, (e * h) % _ED25519_P)


def _ed25519_batch_to_niels_rows(
    rows_ext: list[list[tuple[int, int, int, int] | None]],
) -> list[list[tuple[int, int, int] | None]]:
    """Convert extended projective rows to affine Niels `(y+x, y-x, 2dxy)` with ONE Montgomery inversion."""
    flat: list[tuple[int, int, int, int]] = []
    for r in rows_ext:
        for pt in r[1:]:
            if pt is not None:
                flat.append(pt)
    m = len(flat)
    if m == 0:
        return [[None] * len(r) for r in rows_ext]
    prefs = [1] * m
    acc = 1
    for idx in range(m):
        acc = (acc * flat[idx][2]) % _ED25519_P
        prefs[idx] = acc
    inv_all = pow(acc, -1, _ED25519_P)
    niels_flat: list[tuple[int, int, int]] = [(1, 1, 0)] * m
    for idx in range(m - 1, -1, -1):
        x, y, z, _t = flat[idx]
        prev_p = prefs[idx - 1] if idx > 0 else 1
        zi = (inv_all * prev_p) % _ED25519_P
        inv_all = (inv_all * z) % _ED25519_P
        ax = (x * zi) % _ED25519_P
        ay = (y * zi) % _ED25519_P
        niels_flat[idx] = ((ay + ax) % _ED25519_P, (ay - ax) % _ED25519_P, (_ED25519_D2 * ax * ay) % _ED25519_P)
    out_rows: list[list[tuple[int, int, int] | None]] = []
    pos = 0
    w_len = len(rows_ext[0]) - 1
    for _ in rows_ext:
        out_rows.append([None, *niels_flat[pos : pos + w_len]])
        pos += w_len
    return out_rows


_ED25519_BASE_COMB8_TABLE: list[tuple[int, int, int] | None] | None = None
_ED25519_BASE_RADIX256_TABLE: list[list[tuple[int, int, int] | None]] | None = None
_ED25519_SEED_DERIVED_CACHE: dict[bytes, tuple[int, bytes, bytes]] = {}
_ED25519_PUB_NEG_R16_CACHE: dict[bytes, tuple[tuple[int, int, int, int], list[list[tuple[int, int, int] | None]]]] = {}
_CRYPTO_PRIV_CACHE: dict[bytes, tuple[Any, bytes]] = {}
_CRYPTO_PUB_CACHE: dict[bytes, Any] = {}


def _ed25519_get_base_comb8_table() -> list[tuple[int, int, int] | None]:
    """Build and cache 256-entry 8-bit Comb Niels table for `_ED25519_BASE` (`< 2.5 ms` one-time init)."""
    global _ED25519_BASE_COMB8_TABLE
    if _ED25519_BASE_COMB8_TABLE is not None:
        return _ED25519_BASE_COMB8_TABLE
    basis = [_ED25519_BASE]
    cur = _ED25519_BASE
    for _ in range(7):
        for _ in range(32):
            cur = _ed25519_point_dbl(cur)
        basis.append(cur)
    ext: list[tuple[int, int, int, int] | None] = [None] * 256
    for bit in range(8):
        step = 1 << bit
        b_pt = basis[bit]
        ext[step] = b_pt
        for prev in range(1, step):
            prev_pt = ext[prev]
            if prev_pt is not None:
                ext[step | prev] = _ed25519_point_add(prev_pt, b_pt)
    _ED25519_BASE_COMB8_TABLE = _ed25519_batch_to_niels_rows([ext])[0]
    return _ED25519_BASE_COMB8_TABLE


def _ed25519_get_base_radix256_table() -> list[list[tuple[int, int, int] | None]]:
    """Build and cache 32-window 8-bit Radix-256 Niels table for zero-doubling `s * B` (`<= 31` point adds)."""
    global _ED25519_BASE_RADIX256_TABLE
    if _ED25519_BASE_RADIX256_TABLE is not None:
        return _ED25519_BASE_RADIX256_TABLE
    rows: list[list[tuple[int, int, int, int] | None]] = []
    cb = _ED25519_BASE
    for _ in range(32):
        row: list[tuple[int, int, int, int] | None] = [None] * 256
        acc = cb
        for d_i in range(1, 256):
            row[d_i] = acc
            if d_i < 255:
                acc = _ed25519_point_add(acc, cb)
        rows.append(row)
        cb = _ed25519_point_add(acc, cb)
    _ED25519_BASE_RADIX256_TABLE = _ed25519_batch_to_niels_rows(rows)
    return _ED25519_BASE_RADIX256_TABLE


def _ed25519_base_scalar_mult(s: int) -> tuple[int, int, int, int]:
    s_mod = s % _ED25519_L if s >= (1 << 256) else s
    if s_mod == 0:
        return (0, 1, 1, 0)
    tbl = _ed25519_get_base_radix256_table()
    bs = s_mod.to_bytes(32, "little")
    res: tuple[int, int, int, int] | None = None
    for idx, bv in enumerate(bs):
        if bv:
            n_pt = tbl[idx][bv]
            if n_pt is not None:
                res = _ed25519_add_niels((0, 1, 1, 0), n_pt) if res is None else _ed25519_add_niels(res, n_pt)
    return res if res is not None else (0, 1, 1, 0)


def _ed25519_build_radix16_niels(pt: tuple[int, int, int, int]) -> list[list[tuple[int, int, int] | None]]:
    rows: list[list[tuple[int, int, int, int] | None]] = []
    cb = pt
    for _ in range(64):
        row: list[tuple[int, int, int, int] | None] = [None] * 16
        acc = cb
        for d_i in range(1, 16):
            row[d_i] = acc
            if d_i < 15:
                acc = _ed25519_point_add(acc, cb)
        rows.append(row)
        cb = _ed25519_point_add(acc, cb)
    return _ed25519_batch_to_niels_rows(rows)


def _ed25519_build_radix256_niels_for_point(
    pt: tuple[int, int, int, int],
) -> list[list[tuple[int, int, int] | None]]:
    rows: list[list[tuple[int, int, int, int] | None]] = []
    cb = pt
    for _ in range(32):
        row: list[tuple[int, int, int, int] | None] = [None] * 256
        acc = cb
        for d_i in range(1, 256):
            row[d_i] = acc
            if d_i < 255:
                acc = _ed25519_point_add(acc, cb)
        rows.append(row)
        cb = _ed25519_point_add(acc, cb)
    return _ed25519_batch_to_niels_rows(rows)


def _ed25519_scalar_mult(s: int, pt: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    if pt == _ED25519_BASE and s >= 0:
        return _ed25519_base_scalar_mult(s)
    res = (0, 1, 1, 0)
    addend = pt
    k = s
    while k > 0:
        if k & 1:
            res = _ed25519_point_add(res, addend)
        addend = _ed25519_point_dbl(addend)
        k >>= 1
    return res


def _ed25519_point_encode(pt: tuple[int, int, int, int]) -> bytes:
    x, y, z, _t = pt
    zi = pow(z, -1, _ED25519_P)
    xp = (x * zi) % _ED25519_P
    yp = (y * zi) % _ED25519_P
    return (yp | ((xp & 1) << 255)).to_bytes(32, "little")


def _ed25519_point_decode(enc: bytes) -> tuple[int, int, int, int]:
    if len(enc) != 32:
        raise ValueError("Ed25519 public key / R must be 32 bytes")
    v = int.from_bytes(enc, "little")
    y = v & ((1 << 255) - 1)
    x_sign = (v >> 255) & 1
    if y >= _ED25519_P:
        raise ValueError("Ed25519 y out of range")
    x = _ed25519_xrecover(y)
    if (x & 1) != x_sign:
        if x == 0:
            raise ValueError("Invalid Ed25519 negative zero")
        x = _ED25519_P - x
    return (x, y, 1, (x * y) % _ED25519_P)


_ED25519_SMALL_ORDER_CANONICAL_BYTES: frozenset[bytes] = frozenset(
    bytes.fromhex(hx)
    for hx in (
        "0000000000000000000000000000000000000000000000000000000000000000",
        "0000000000000000000000000000000000000000000000000000000000000080",
        "0100000000000000000000000000000000000000000000000000000000000000",
        "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05",
        "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc85",
        "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a",
        "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac03fa",
        "ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
    )
)


def _ed25519_is_canonical_non_torsion_encoding(enc: bytes) -> bool:
    """Verify canonical RFC 8032 point encoding (`y < p`, no negative zero) and reject all 8 small-order torsion points."""
    if len(enc) != 32 or enc in _ED25519_SMALL_ORDER_CANONICAL_BYTES:
        return False
    v = int.from_bytes(enc, "little")
    y = v & ((1 << 255) - 1)
    if y >= _ED25519_P:
        return False
    x_sign = (v >> 255) & 1
    if x_sign == 1 and y in (1, _ED25519_P - 1):
        return False
    return True


def _ed25519_derive_seed(seed_b: bytes) -> tuple[int, bytes, bytes]:
    hit = _ED25519_SEED_DERIVED_CACHE.get(seed_b)
    if hit is not None:
        return hit
    h = hashlib.sha512(seed_b).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    prefix = h[32:]
    pub = _ed25519_point_encode(_ed25519_base_scalar_mult(a))
    res = (a, prefix, pub)
    if len(_ED25519_SEED_DERIVED_CACHE) >= 256:
        _ED25519_SEED_DERIVED_CACHE.pop(next(iter(_ED25519_SEED_DERIVED_CACHE)))
    _ED25519_SEED_DERIVED_CACHE[seed_b] = res
    return res


def _ed25519_rfc8032_pubkey(seed32: bytes) -> bytes:
    if len(seed32) != 32:
        raise ValueError("Ed25519 private seed must be 32 bytes")
    seed_b = bytes(seed32)
    if _CryptoEd25519PrivateKey is not None:
        hit_c = _CRYPTO_PRIV_CACHE.get(seed_b)
        if hit_c is not None:
            return hit_c[1]
        sk = _CryptoEd25519PrivateKey.from_private_bytes(seed_b)
        pub_raw = sk.public_key().public_bytes_raw()
        if len(_CRYPTO_PRIV_CACHE) >= 256:
            _CRYPTO_PRIV_CACHE.pop(next(iter(_CRYPTO_PRIV_CACHE)))
        _CRYPTO_PRIV_CACHE[seed_b] = (sk, pub_raw)
        return pub_raw
    return _ed25519_derive_seed(seed_b)[2]


def _ed25519_rfc8032_sign(seed32: bytes, msg: bytes) -> tuple[bytes, bytes]:
    if len(seed32) != 32:
        raise ValueError("Ed25519 private seed must be 32 bytes")
    seed_b = bytes(seed32)
    if _CryptoEd25519PrivateKey is not None:
        hit_c = _CRYPTO_PRIV_CACHE.get(seed_b)
        if hit_c is None:
            sk = _CryptoEd25519PrivateKey.from_private_bytes(seed_b)
            pub_raw = sk.public_key().public_bytes_raw()
            if len(_CRYPTO_PRIV_CACHE) >= 256:
                _CRYPTO_PRIV_CACHE.pop(next(iter(_CRYPTO_PRIV_CACHE)))
            _CRYPTO_PRIV_CACHE[seed_b] = (sk, pub_raw)
        else:
            sk, pub_raw = hit_c
        return pub_raw, sk.sign(msg)
    a, prefix, pub = _ed25519_derive_seed(seed_b)
    r = int.from_bytes(hashlib.sha512(prefix + msg).digest(), "little") % _ED25519_L
    r_enc = _ed25519_point_encode(_ed25519_base_scalar_mult(r))
    k_hram = int.from_bytes(hashlib.sha512(r_enc + pub + msg).digest(), "little") % _ED25519_L
    s_val = (r + k_hram * a) % _ED25519_L
    return pub, r_enc + s_val.to_bytes(32, "little")


_ed25519_point_mul = _ed25519_scalar_mult


def _ed25519_is_identity_point(pt: tuple[int, int, int, int]) -> bool:
    x, y, z, _t = pt
    return (x % _ED25519_P == 0) and ((y - z) % _ED25519_P == 0)


_ED25519_PUB_NEG_R256_CACHE: dict[bytes, list[list[tuple[int, int, int] | None]]] = {}
_ED25519_PUB_VERIFY_HITS: dict[bytes, int] = {}


def _ed25519_rfc8032_verify(pub32: bytes, sig64: bytes, msg: bytes) -> bool:
    if len(pub32) != 32 or len(sig64) != 64:
        return False
    s_val = int.from_bytes(sig64[32:], "little")
    if not (0 <= s_val < _ED25519_L):
        return False
    pub_b = bytes(pub32)
    r_enc = bytes(sig64[:32])
    if not _ed25519_is_canonical_non_torsion_encoding(pub_b) or not _ed25519_is_canonical_non_torsion_encoding(r_enc):
        return False
    if _CryptoEd25519PublicKey is not None:
        try:
            pk_obj = _CRYPTO_PUB_CACHE.get(pub_b)
            if pk_obj is None:
                pk_obj = _CryptoEd25519PublicKey.from_public_bytes(pub_b)
                if len(_CRYPTO_PUB_CACHE) >= 256:
                    _CRYPTO_PUB_CACHE.pop(next(iter(_CRYPTO_PUB_CACHE)))
                _CRYPTO_PUB_CACHE[pub_b] = pk_obj
            pk_obj.verify(bytes(sig64), msg)
            return True
        except Exception:
            return False

    r256_tbl = _ED25519_PUB_NEG_R256_CACHE.get(pub_b)
    neg_a_tbl: list[list[tuple[int, int, int] | None]] | None = None
    if r256_tbl is None:
        cached_pub = _ED25519_PUB_NEG_R16_CACHE.get(pub_b)
        if cached_pub is None:
            try:
                a_pt = _ed25519_point_decode(pub_b)
            except ValueError:
                return False
            a8 = _ed25519_point_dbl(_ed25519_point_dbl(_ed25519_point_dbl(a_pt)))
            if _ed25519_is_identity_point(a8):
                return False
            neg_a = ((-a_pt[0]) % _ED25519_P, a_pt[1], a_pt[2], (-a_pt[3]) % _ED25519_P)
            neg_a_tbl = _ed25519_build_radix16_niels(neg_a)
            if len(_ED25519_PUB_NEG_R16_CACHE) >= 256:
                _ED25519_PUB_NEG_R16_CACHE.pop(next(iter(_ED25519_PUB_NEG_R16_CACHE)))
            _ED25519_PUB_NEG_R16_CACHE[pub_b] = (neg_a, neg_a_tbl)
            _ED25519_PUB_VERIFY_HITS[pub_b] = 1
        else:
            neg_a, neg_a_tbl = cached_pub
            hits = _ED25519_PUB_VERIFY_HITS.get(pub_b, 1) + 1
            _ED25519_PUB_VERIFY_HITS[pub_b] = hits
            if hits >= 3:
                r256_tbl = _ed25519_build_radix256_niels_for_point(neg_a)
                if len(_ED25519_PUB_NEG_R256_CACHE) >= 64:
                    _ED25519_PUB_NEG_R256_CACHE.pop(next(iter(_ED25519_PUB_NEG_R256_CACHE)))
                _ED25519_PUB_NEG_R256_CACHE[pub_b] = r256_tbl

    k_hram = int.from_bytes(hashlib.sha512(r_enc + pub_b + msg).digest(), "little") % _ED25519_L
    # Fast cofactorless check `Q = [S]B + [k](-A)`
    q_pt = _ed25519_base_scalar_mult(s_val)
    if r256_tbl is not None:
        for idx_b, bv in enumerate(k_hram.to_bytes(32, "little")):
            if bv:
                n_pt = r256_tbl[idx_b][bv]
                if n_pt is not None:
                    q_pt = _ed25519_add_niels(q_pt, n_pt)
    elif neg_a_tbl is not None:
        kk = k_hram
        w_idx = 0
        while kk:
            nib = kk & 0xF
            if nib:
                n_pt = neg_a_tbl[w_idx][nib]
                if n_pt is not None:
                    q_pt = _ed25519_add_niels(q_pt, n_pt)
            kk >>= 4
            w_idx += 1
    if _ed25519_point_encode(q_pt) == r_enc:
        return True

    # Fallback cofactored check `[8S]B == [8]R + [8k]A` for non-clamped mixed-order public keys
    try:
        r_pt = _ed25519_point_decode(r_enc)
    except ValueError:
        return False
    r8 = _ed25519_point_dbl(_ed25519_point_dbl(_ed25519_point_dbl(r_pt)))
    if _ed25519_is_identity_point(r8):
        return False
    q8 = _ed25519_point_dbl(_ed25519_point_dbl(_ed25519_point_dbl(q_pt)))
    return _ed25519_point_encode(q8) == _ed25519_point_encode(r8)


_UTR39_INVISIBLE_FILLER_CHARS: frozenset[str] = frozenset(
    "\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5"
    "\u180b\u180c\u180d\u180e\u180f"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u200b\u200c\u200d\u200e\u200f"
    "\u2028\u2029\u202a\u202b\u202c\u202d\u202e\u202f"
    "\u205f\u2060\u2061\u2062\u2063\u2064\u2065\u2066\u2067\u2068\u2069\u206a\u206b\u206c\u206d\u206e\u206f"
    "\u2800\u3000\u3164\ufeff\uffa0\ufff9\ufffa\ufffb"
)
_UTR39_CONFUSABLE_SKELETON_MAP: dict[int, str] = str.maketrans(
    {
        # Cyrillic lowercase confusables (after casefold)
        "\u0430": "a",  # а
        "\u0432": "b",  # в
        "\u0435": "e",  # е
        "\u0451": "e",  # ё
        "\u0454": "e",  # є
        "\u0456": "i",  # і
        "\u0457": "i",  # ї
        "\u0458": "j",  # ј
        "\u043a": "k",  # к
        "\u043c": "m",  # м
        "\u043d": "h",  # н
        "\u043e": "o",  # о
        "\u0440": "p",  # р
        "\u0441": "c",  # с
        "\u0442": "t",  # т
        "\u0443": "y",  # у
        "\u0445": "x",  # х
        "\u0455": "s",  # ѕ
        "\u04bb": "h",  # һ
        "\u0501": "d",  # ԁ
        "\u051b": "q",  # ԛ
        "\u051d": "w",  # ԝ
        "\u04ae": "y",
        "\u04af": "y",
        "\u04cf": "l",  # ӏ
        # Greek lowercase confusables (after casefold)
        "\u03b1": "a",  # α
        "\u03b2": "b",  # β
        "\u03b5": "e",  # ε
        "\u03b6": "z",  # ζ
        "\u03b7": "n",  # η
        "\u03b9": "i",  # ι
        "\u03ba": "k",  # κ
        "\u03bc": "u",  # μ
        "\u00b5": "u",  # µ
        "\u03bd": "v",  # ν
        "\u03bf": "o",  # ο
        "\u03c1": "p",  # ρ
        "\u03c4": "t",  # τ
        "\u03c5": "u",  # υ
        "\u03c7": "x",  # χ
        # Latin dotless / script lookalikes
        "\u0131": "i",  # ı
    }
)


def _is_variation_selector_or_invisible_cp(cp: int) -> bool:
    return (
        0xFE00 <= cp <= 0xFE0F
        or 0xE0000 <= cp <= 0xE01EF
        or 0x1BCA0 <= cp <= 0x1BCA3
        or 0x1D173 <= cp <= 0x1D17A
    )


def _strip_zero_width_and_normalize_signer(raw_val: Any) -> tuple[str, str]:
    """Strip zero-width/format/filler chars and return `(display_str, canonical_casefolded_str)`.

    Returns `("", "")` if `raw_val` is empty or contains control/surrogate characters.
    """
    if isinstance(raw_val, str) and raw_val.isascii():
        if not raw_val.isprintable():
            return "", ""
        s_st = raw_val.strip()
        if not s_st:
            return "", ""
        return s_st, s_st.lower()
    s_raw = raw_val if isinstance(raw_val, str) else str(raw_val or "")
    if any(
        ord(ch) < 32
        or ord(ch) == 127
        or unicodedata.category(ch) in ("Cc", "Cs")
        for ch in s_raw
    ):
        return "", ""
    filtered = "".join(
        ch
        for ch in s_raw
        if ch not in _ZERO_WIDTH_EXTRA_CHARS
        and ch not in _UTR39_INVISIBLE_FILLER_CHARS
        and not _is_variation_selector_or_invisible_cp(ord(ch))
        and unicodedata.category(ch) != "Cf"
    ).strip()
    if not filtered:
        return "", ""
    canon = unicodedata.normalize("NFKC", filtered).strip().casefold()
    return filtered, canon


def _canonicalize_signer_id_for_sod(raw_val: Any) -> str:
    """UTR#39 confusable skeleton + invisible/filler/variation-selector/whitespace stripper for SoD enforcement."""
    if isinstance(raw_val, str) and raw_val.isascii():
        if not raw_val.isprintable():
            return ""
        return "".join(raw_val.lower().split())
    _disp, base_cf = _strip_zero_width_and_normalize_signer(raw_val)
    if not base_cf:
        return ""
    # Decompose to NFD, strip combining marks / variation selectors / whitespace / invisible fillers,
    # re-normalize NFKC + casefold, and map Cyrillic/Greek homoglyphs onto ASCII Latin skeleton.
    nfd = unicodedata.normalize("NFD", base_cf)
    stripped_chars: list[str] = []
    for ch in nfd:
        cp = ord(ch)
        if ch in _UTR39_INVISIBLE_FILLER_CHARS or _is_variation_selector_or_invisible_cp(cp):
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cf", "Cc", "Cs", "Mn", "Me", "Zs", "Zl", "Zp") or ch.isspace():
            continue
        stripped_chars.append(ch)
    if not stripped_chars:
        return ""
    recomposed = unicodedata.normalize("NFKC", "".join(stripped_chars)).casefold()
    skeleton = "".join(
        ch
        for ch in recomposed.translate(_UTR39_CONFUSABLE_SKELETON_MAP)
        if not ch.isspace()
        and ch not in _UTR39_INVISIBLE_FILLER_CHARS
        and not _is_variation_selector_or_invisible_cp(ord(ch))
        and unicodedata.category(ch) not in ("Cf", "Cc", "Cs", "Mn", "Me", "Zs", "Zl", "Zp")
    )
    return skeleton


def _looks_like_untyped_32b_pubkey(raw_key: Any) -> bool:
    """Return True if `raw_key` is 32 raw bytes or hex+whitespace decoding to 32 bytes (blocks HMAC confusion)."""
    if isinstance(raw_key, (bytes, bytearray, memoryview)):
        return len(raw_key) == 32
    if isinstance(raw_key, str):
        collapsed = "".join(raw_key.split())
        if bool(_HEX64_ANYCASE_RE.fullmatch(collapsed)):
            return True
        try:
            return len(bytes.fromhex(raw_key)) == 32
        except ValueError:
            return False
    return False


def _extract_ed25519_pubkey_bytes(key_obj: Any) -> bytes | None:
    """Extract canonical 32-byte raw Ed25519 public key from `bytes`, hex `str`, `Mapping`, `Ed25519PublicKey`, or duck object."""
    if key_obj is None:
        return None
    cur = key_obj
    if isinstance(cur, Mapping):
        alg_m = _normalize_sig_alg_name(cur.get("algorithm"))
        if alg_m is not None and alg_m != "ed25519":
            return None
        cur = cur.get("key") if "key" in cur else cur.get("public_key")
        if cur is None:
            return None
    if isinstance(cur, str):
        s = cur.strip()
        low = s.lower()
        if low.startswith("hmac:") or low.startswith("hmac-sha256:"):
            return None
        if low.startswith("ed25519:"):
            s = s.split(":", 1)[1].strip()
        try:
            dec = bytes.fromhex(s)
            return dec if len(dec) == 32 else None
        except ValueError:
            return None
    if isinstance(cur, (bytes, bytearray, memoryview)):
        b = bytes(cur)
        return b if len(b) == 32 else None
    if hasattr(cur, "public_bytes_raw") and callable(cur.public_bytes_raw):
        try:
            b = bytes(cur.public_bytes_raw())
            if len(b) == 32:
                return b
        except Exception:
            pass
    if hasattr(cur, "public_bytes") and callable(cur.public_bytes):
        try:
            from cryptography.hazmat.primitives import serialization

            b = bytes(
                cur.public_bytes(
                    encoding=serialization.Encoding.Raw,
                    format=serialization.PublicFormat.Raw,
                )
            )
            if len(b) == 32:
                return b
        except Exception:
            pass
    for attr_nm in ("_pub", "public_key_bytes", "_key", "key_bytes", "_pb", "_hsm_raw", "raw_pub"):
        cand_attr = getattr(cur, attr_nm, None)
        if isinstance(cand_attr, (bytes, bytearray, memoryview)) and len(cand_attr) == 32:
            return bytes(cand_attr)
    if hasattr(cur, "verify"):
        inst_d = getattr(cur, "__dict__", None)
        if isinstance(inst_d, Mapping):
            raw32_vals = [
                bytes(v)
                for v in inst_d.values()
                if isinstance(v, (bytes, bytearray, memoryview)) and len(v) == 32
            ]
            if len(raw32_vals) == 1:
                return raw32_vals[0]
    try:
        b_cast = bytes(cur)
        if len(b_cast) == 32:
            return b_cast
    except Exception:
        pass
    return None


def _extract_ed25519_signing_pubkey_bytes(signing_key: Any, signature_alg: str | None) -> bytes | None:
    """Extract 32-byte Ed25519 public key from a private signing key prior to signing (for v4 preimage commitment)."""
    alg = _normalize_sig_alg_name(signature_alg)
    eff_key = signing_key
    if isinstance(eff_key, Mapping) and ("key" in eff_key or "private_key" in eff_key):
        alg = _normalize_sig_alg_name(eff_key.get("algorithm")) or alg
        eff_key = eff_key.get("key") if "key" in eff_key else eff_key.get("private_key")
    elif isinstance(eff_key, str):
        low_s = eff_key.lower()
        if low_s.startswith("ed25519:"):
            alg = "ed25519"
            eff_key = eff_key.split(":", 1)[1].strip()
        elif low_s.startswith("hmac:") or low_s.startswith("hmac-sha256:"):
            return None
    if alg is None:
        alg = "ed25519" if hasattr(eff_key, "sign") else "hmac-sha256"
    if alg != "ed25519":
        return None
    if hasattr(eff_key, "sign") and hasattr(eff_key, "public_key"):
        pub_obj = eff_key.public_key()
        return _extract_ed25519_pubkey_bytes(pub_obj)
    raw_priv = bytes.fromhex(eff_key) if isinstance(eff_key, str) else bytes(eff_key)
    return _ed25519_rfc8032_pubkey(raw_priv)


def _compute_merkle_header_commitment(
    schema_ver: str,
    merkle_root: str,
    base_dir_relpath: str | None = None,
) -> str:
    norm_rel = None if base_dir_relpath is None or base_dir_relpath == "" else str(base_dir_relpath)
    preimage = {
        "v": "cad-merkle-header-commitment/v1",
        "schema_version": str(schema_ver),
        "merkle_root": str(merkle_root).lower(),
        "base_dir_relpath": norm_rel,
    }
    canon = _CANONICAL_JSON.encode(preimage).encode("utf-8")
    return hashlib.sha256(canon).hexdigest()


def _merkle_signature_message(
    schema_ver: str,
    merkle_root: str,
    left_n: str,
    right_n: str,
    base_dir_relpath: str | None = None,
) -> bytes:
    base_tok = f"cad-merkle-sig/v2:{schema_ver}:{merkle_root.lower()}:{left_n.lower()}:{right_n.lower()}"
    if base_dir_relpath is not None and str(base_dir_relpath) != "":
        base_tok = f"{base_tok}|base_dir_relpath={base_dir_relpath}"
    return base_tok.encode("utf-8")


def _merkle_witness_signature_message(
    *,
    schema_ver: str,
    role: str,
    signer_id: str,
    header_commitment_sha256: str,
    merkle_root: str,
    key_id: str | None = None,
    signature_alg: str | None = None,
    public_key_bytes: bytes | None = None,
) -> bytes:
    if schema_ver == MERKLE_DELIVERY_MANIFEST_V4_SCHEMA:
        disp_signer, canon_signer = _strip_zero_width_and_normalize_signer(signer_id)
        norm_alg = _normalize_sig_alg_name(signature_alg) or "ed25519"
        pk_fp = hashlib.sha256(public_key_bytes).hexdigest() if (public_key_bytes is not None and len(public_key_bytes) == 32) else None
        preimage_v4 = {
            "v": "cad-merkle-witness-sig/v4",
            "schema_version": str(schema_ver),
            "role": str(role).strip().lower(),
            "signer_id": disp_signer or str(signer_id).strip(),
            "canonical_signer_id": canon_signer or str(signer_id).strip().casefold(),
            "key_id": str(key_id).strip() if key_id else None,
            "algorithm": norm_alg,
            "public_key_hex": public_key_bytes.hex() if (public_key_bytes is not None and len(public_key_bytes) == 32) else None,
            "public_key_fingerprint_sha256": pk_fp,
            "header_commitment_sha256": str(header_commitment_sha256).strip().lower(),
            "merkle_root": str(merkle_root).strip().lower(),
        }
        return _CANONICAL_JSON.encode(preimage_v4).encode("utf-8")
    preimage = {
        "v": "cad-merkle-witness-sig/v3",
        "schema_version": str(schema_ver),
        "role": str(role).strip().lower(),
        "signer_id": str(signer_id).strip(),
        "header_commitment_sha256": str(header_commitment_sha256).strip().lower(),
        "merkle_root": str(merkle_root).strip().lower(),
    }
    return _CANONICAL_JSON.encode(preimage).encode("utf-8")


def _normalize_sig_alg_name(raw_alg: str | None) -> str | None:
    if raw_alg is None:
        return None
    s = str(raw_alg).strip().lower()
    if s == "hmac":
        return "hmac-sha256"
    return s


def _sign_merkle_manifest(
    msg: bytes,
    *,
    signing_key: Any,
    signature_alg: Literal["hmac-sha256", "ed25519"] | None = None,
    key_id: str | None = None,
) -> dict[str, Any]:
    alg = _normalize_sig_alg_name(signature_alg)
    eff_key = signing_key
    if isinstance(eff_key, Mapping) and ("key" in eff_key or "private_key" in eff_key):
        map_alg = _normalize_sig_alg_name(eff_key.get("algorithm"))
        if alg is not None and map_alg is not None and alg != map_alg:
            raise ValueError(f"Signing key algorithm {map_alg!r} conflicts with signature_alg={alg!r}")
        alg = map_alg or alg
        eff_key = eff_key.get("key") if "key" in eff_key else eff_key.get("private_key")
    elif isinstance(eff_key, str):
        low_s = eff_key.lower()
        if low_s.startswith("ed25519:"):
            if alg not in (None, "ed25519"):
                raise ValueError(f"ed25519: key prefix conflicts with signature_alg={alg!r}")
            alg = "ed25519"
            eff_key = eff_key.split(":", 1)[1].strip()
        elif low_s.startswith("hmac:") or low_s.startswith("hmac-sha256:"):
            if alg not in (None, "hmac-sha256"):
                raise ValueError(f"hmac: key prefix conflicts with signature_alg={alg!r}")
            alg = "hmac-sha256"
            eff_key = eff_key.split(":", 1)[1]

    if alg is None:
        alg = "ed25519" if hasattr(eff_key, "sign") else "hmac-sha256"
    if alg == "hmac-sha256":
        key_bytes = eff_key.encode("utf-8") if isinstance(eff_key, str) else bytes(eff_key)
        if not key_bytes:
            raise ValueError("HMAC signing_key must not be empty")
        sig_hex = hmac.new(key_bytes, msg, hashlib.sha256).hexdigest()
        out_sig: dict[str, Any] = {"algorithm": "hmac-sha256", "value": sig_hex}
        if key_id:
            out_sig["key_id"] = str(key_id)
        return out_sig
    if alg == "ed25519":
        if hasattr(eff_key, "sign") and hasattr(eff_key, "public_key"):
            sig_bytes = eff_key.sign(msg)
            pub_obj = eff_key.public_key()
            ext_pub = _extract_ed25519_pubkey_bytes(pub_obj)
            pub_bytes = ext_pub if ext_pub is not None else bytes(pub_obj)
        else:
            raw_priv = bytes.fromhex(eff_key) if isinstance(eff_key, str) else bytes(eff_key)
            pub_bytes, sig_bytes = _ed25519_rfc8032_sign(raw_priv, msg)
        out_sig = {
            "algorithm": "ed25519",
            "public_key_hex": pub_bytes.hex(),
            "value": sig_bytes.hex(),
        }
        if key_id:
            out_sig["key_id"] = str(key_id)
        return out_sig
    raise ValueError(f"Unsupported Merkle signature algorithm: {alg!r}")


def _verify_merkle_signature(
    sig_obj: Any,
    msg: bytes,
    *,
    verification_key: Any | None = None,
    expected_algorithm: Literal["ed25519", "hmac-sha256"] | None = None,
) -> tuple[bool, str | None]:
    if not isinstance(sig_obj, Mapping):
        return False, "signature:invalid_format"
    alg = str(sig_obj.get("algorithm") or "").strip().lower()
    if alg not in ("hmac-sha256", "ed25519"):
        return False, "signature:unsupported_algorithm"

    eff_exp_alg = _normalize_sig_alg_name(expected_algorithm)
    if eff_exp_alg is not None:
        if eff_exp_alg not in ("hmac-sha256", "ed25519"):
            return False, "signature:unsupported_expected_algorithm"
        if alg != eff_exp_alg:
            return False, "signature:algorithm_mismatch"

    unwrapped_key = verification_key
    explicit_hmac_typed = eff_exp_alg == "hmac-sha256"
    if isinstance(verification_key, Mapping):
        k_alg = _normalize_sig_alg_name(verification_key.get("algorithm"))
        if k_alg not in ("hmac-sha256", "ed25519"):
            return False, "signature:invalid_verification_key"
        if eff_exp_alg is not None and eff_exp_alg != k_alg:
            return False, "signature:algorithm_mismatch"
        if alg != k_alg:
            return False, "signature:algorithm_mismatch"
        eff_exp_alg = k_alg
        explicit_hmac_typed = k_alg == "hmac-sha256"
        if "key" in verification_key:
            unwrapped_key = verification_key["key"]
        elif "public_key" in verification_key:
            unwrapped_key = verification_key["public_key"]
        else:
            return False, "signature:invalid_verification_key"
    elif isinstance(verification_key, str):
        low_vk = verification_key.lower()
        if low_vk.startswith("ed25519:"):
            if eff_exp_alg is not None and eff_exp_alg != "ed25519":
                return False, "signature:algorithm_mismatch"
            if alg != "ed25519":
                return False, "signature:algorithm_mismatch"
            eff_exp_alg = "ed25519"
            unwrapped_key = verification_key.split(":", 1)[1].strip()
        elif low_vk.startswith("hmac:") or low_vk.startswith("hmac-sha256:"):
            if eff_exp_alg is not None and eff_exp_alg != "hmac-sha256":
                return False, "signature:algorithm_mismatch"
            if alg != "hmac-sha256":
                return False, "signature:algorithm_mismatch"
            eff_exp_alg = "hmac-sha256"
            explicit_hmac_typed = True
            unwrapped_key = verification_key.split(":", 1)[1]

    val_hex = str(sig_obj.get("value") or "").strip().lower()
    if not val_hex:
        return False, "signature:missing_value"
    try:
        sig_bytes = bytes.fromhex(val_hex)
    except ValueError:
        return False, "signature:invalid_hex"

    if alg == "hmac-sha256":
        if "public_key_hex" in sig_obj:
            return False, "signature:hmac_forbids_public_key_field"
        if len(sig_bytes) != 32:
            return False, "signature:invalid_length"
        if unwrapped_key is None:
            return False, "signature:missing_verification_key"
        if (
            hasattr(unwrapped_key, "verify")
            or hasattr(unwrapped_key, "public_bytes")
            or hasattr(unwrapped_key, "public_bytes_raw")
        ):
            return False, "signature:algorithm_mismatch"
        if not explicit_hmac_typed and _looks_like_untyped_32b_pubkey(unwrapped_key):
            return False, "signature:key_algorithm_confusion_32b_key_requires_expected_algorithm"
        key_bytes = (
            unwrapped_key.encode("utf-8") if isinstance(unwrapped_key, str) else bytes(unwrapped_key)
        )
        if not key_bytes:
            return False, "signature:missing_verification_key"
        expected_hex = hmac.new(key_bytes, msg, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(val_hex, expected_hex):
            return False, "signature:verification_failed"
        return True, None

    if alg == "ed25519":
        if len(sig_bytes) != 64:
            return False, "signature:invalid_length"
        emb_hex = str(sig_obj.get("public_key_hex") or "").strip()
        emb_bytes: bytes | None = None
        if emb_hex:
            try:
                emb_bytes = bytes.fromhex(emb_hex)
            except Exception:
                return False, "signature:invalid_public_key"
            if len(emb_bytes) != 32:
                return False, "signature:invalid_public_key"

        if unwrapped_key is not None and hasattr(unwrapped_key, "verify"):
            s_chk = int.from_bytes(sig_bytes[32:], "little")
            if not (0 <= s_chk < _ED25519_L) or not _ed25519_is_canonical_non_torsion_encoding(sig_bytes[:32]):
                return False, "signature:verification_failed"
            trusted_pub = _extract_ed25519_pubkey_bytes(unwrapped_key)
            if trusted_pub is not None:
                if not _ed25519_is_canonical_non_torsion_encoding(trusted_pub):
                    return False, "signature:invalid_public_key"
                if emb_bytes is not None and emb_bytes != trusted_pub:
                    return False, "signature:public_key_mismatch"
            try:
                unwrapped_key.verify(sig_bytes, msg)
            except Exception:
                return False, "signature:verification_failed"
            if trusted_pub is None and emb_bytes is not None:
                if not _ed25519_rfc8032_verify(emb_bytes, sig_bytes, msg):
                    return False, "signature:public_key_mismatch"
            return True, None

        if unwrapped_key is not None:
            try:
                pub_bytes = (
                    bytes.fromhex(unwrapped_key)
                    if isinstance(unwrapped_key, str)
                    else bytes(unwrapped_key)
                )
            except Exception:
                return False, "signature:invalid_public_key"
            if len(pub_bytes) != 32:
                return False, "signature:invalid_public_key"
            if emb_bytes is not None and emb_bytes != pub_bytes:
                return False, "signature:public_key_mismatch"
        else:
            if emb_bytes is None:
                return False, "signature:missing_public_key"
            pub_bytes = emb_bytes
        if not _ed25519_rfc8032_verify(pub_bytes, sig_bytes, msg):
            return False, "signature:verification_failed"
        return True, None

    return False, "signature:unsupported_algorithm"


def _merkle_node_hash(left_sha256: str, right_sha256: str) -> str:
    token = f"cad-merkle-node/v1:{left_sha256.lower()}:{right_sha256.lower()}"
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _verify_merkle_proof_chain(
    leaf_hash: str,
    proof: Any,
    expected_root: str,
) -> bool:
    if not isinstance(proof, Sequence) or isinstance(proof, (str, bytes)) or len(proof) != 2:
        return False
    if not _SHA256_HEX_RE.match(leaf_hash.lower()) or not _SHA256_HEX_RE.match(expected_root.lower()):
        return False
    acc = leaf_hash.lower()
    for step in proof:
        if not isinstance(step, Mapping):
            return False
        pos = step.get("position")
        sib = str(step.get("sha256") or "").lower()
        if pos not in ("left", "right") or not _SHA256_HEX_RE.match(sib):
            return False
        acc = _merkle_node_hash(sib, acc) if pos == "left" else _merkle_node_hash(acc, sib)
    return acc == expected_root.lower()


def _canonical_audit_digest(audit_report: Mapping[str, Any] | None) -> tuple[str, str, dict[str, Any] | None]:
    if audit_report is None:
        return (
            "not_provided",
            hashlib.sha256(b"cad-audit-evidence-digest/v1:not_provided").hexdigest(),
            None,
        )
    if not isinstance(audit_report, Mapping):
        raise ValueError("audit_report must be a mapping or None")
    clean_obj = dict(audit_report)
    if not all(type(k) is str and type(v) in (str, int, bool, float, type(None))
               for k, v in clean_obj.items()):
        clean_obj = json.loads(json.dumps(clean_obj, ensure_ascii=False))
    canon_bytes = _CANONICAL_JSON.encode(clean_obj).encode("utf-8")
    digest = hashlib.sha256(b"cad-audit-evidence-digest/v1:verified:" + canon_bytes).hexdigest()
    return ("verified", digest, clean_obj)


# Share only lexical path construction across manifests. Use exact spelling,
# not Path identity/equality, because Windows can have case-sensitive folders.
# No stat, resolution, containment check or file access is cached.
_LOCAL_PATH = type(Path())


@lru_cache(maxsize=128)
def _manifest_parent_text(text: str) -> Path:
    return Path(text).parent


def _manifest_parent(path: Path) -> Path:
    if type(path) is _LOCAL_PATH:
        return _manifest_parent_text(str(path))
    return path.parent


@lru_cache(maxsize=128)
def _manifest_sibling(base: str, name: str) -> Path:
    return Path(base) / name


@lru_cache(maxsize=128)
def _manifest_directory_parts(path: str) -> tuple[str, ...]:
    """Cache lexical prefixes only. Never cache a filesystem decision."""
    directory = Path(path)
    if not directory.is_absolute() or ".." in directory.parts:
        return ()
    if os.name == "nt" and (len(directory.drive) != 2 or any(
        "~" in part or ":" in part or part.endswith((" ", ".")) or not part
        for part in directory.parts[1:]
    )):
        return ()
    return tuple(str(p) for p in (*reversed(directory.parents), directory))


def _ordinary_manifest_directory(directory: Path) -> bool:
    # Checking a sibling's entire prefix per leaf is especially expensive on Windows.
    # Recheck every component on *each* build and verify, including junctions.
    parts = _manifest_directory_parts(str(directory))
    if not parts:
        return False
    try:
        for name in parts:
            meta = os.lstat(name)
            if (not stat.S_ISDIR(meta.st_mode)
                    or getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return False
    except OSError:
        return False
    return True


@lru_cache(maxsize=128)
def _ordinary_manifest_name(name: str) -> bool:
    return bool(name and name not in (".", "..") and not name.endswith((" ", "."))
                and not any(c in name for c in ("/", "\\", ":", "\x00", "~")))


def _ordinary_manifest_file(path: Path) -> bool:
    try:
        meta = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(meta.st_mode) and not (
        getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _resolve_contained_merkle_artifact(
    raw_path: Any,
    base_resolved: Path,
    *,
    expected_suffix: str,
    _checked_base: Path | None = None,
) -> tuple[Path | None, str | None]:
    """Validate and resolve a manifest artifact path strictly inside `base_resolved`.

    Performs pure lexical validation BEFORE touching the filesystem so outside-`base_dir`
    paths (whether `..`, POSIX `/etc/passwd`, Windows `C:\\...`, root-relative `\\...`, or
    sibling directories like `/ws_other/x`) return `"path_outside_base_dir"` uniformly across
    Windows, Linux, and macOS with zero existence/timing/hash side-channel leakage.
    """
    if not isinstance(raw_path, str):
        return None, "invalid_artifact_path"
    cleaned = raw_path.strip()
    if not cleaned or "\x00" in cleaned:
        return None, "invalid_artifact_path"
    if _ordinary_manifest_name(cleaned):
        child = (_manifest_sibling(str(base_resolved), cleaned)
                 if type(base_resolved) is _LOCAL_PATH and type(cleaned) is str
                 else base_resolved / cleaned)
        if (child.suffix.lower() == expected_suffix.lower()
                and (base_resolved is _checked_base or _ordinary_manifest_directory(base_resolved))
                and _ordinary_manifest_file(child)):
            return child, None

    pure_host = PurePath(cleaned)
    pure_base = PurePath(base_resolved)
    if pure_host.is_absolute():
        if any(part in ("", ".", "..") for part in pure_host.parts if part != pure_host.anchor):
            return None, "path_outside_base_dir"
        try:
            rel_parts = pure_host.relative_to(pure_base).parts
        except ValueError:
            return None, "path_outside_base_dir"
    else:
        if (
            cleaned.startswith(("/", "\\"))
            or PurePosixPath(cleaned).is_absolute()
            or PureWindowsPath(cleaned).is_absolute()
            or "\\" in cleaned
        ):
            return None, "path_outside_base_dir"
        rel_parts = PurePosixPath(cleaned).parts

    if not rel_parts or any(part in ("", ".", "..") for part in rel_parts):
        return None, "path_outside_base_dir"

    cur = base_resolved
    try:
        if cur.is_symlink():
            return None, "symlink_forbidden"
        for part in rel_parts:
            cur = cur / part
            if cur.is_symlink():
                return None, "symlink_forbidden"
        resolved = cur.resolve(strict=False)
        resolved.relative_to(base_resolved)
    except (OSError, ValueError):
        return None, "path_outside_base_dir"

    if resolved.suffix.lower() != expected_suffix.lower():
        return None, f"invalid_extension:{expected_suffix}"
    if not resolved.is_file():
        return None, "artifact_missing"
    return resolved, None


def _resolve_manifest_offline_base_dir(
    manifest_file_dir: Path,
    payload: Mapping[str, Any],
) -> tuple[Path | None, str | None]:
    """Resolve `base_dir` for an on-disk manifest when `base_dir=None` (supporting safe relative `base_dir_relpath`)."""
    raw_rel = payload.get("base_dir_relpath")
    if raw_rel is None or raw_rel in ("", "."):
        return manifest_file_dir, None
    if not isinstance(raw_rel, str):
        return None, "unsafe_base_dir"
    cleaned = raw_rel.strip()
    if (
        not cleaned
        or "\x00" in cleaned
        or "\\" in cleaned
        or cleaned.startswith("/")
        or PurePosixPath(cleaned).is_absolute()
        or PureWindowsPath(cleaned).is_absolute()
    ):
        return None, "unsafe_base_dir"
    parts = PurePosixPath(cleaned).parts
    if not parts or any(p in ("", ".") for p in parts):
        return None, "unsafe_base_dir"
    up_count = 0
    while up_count < len(parts) and parts[up_count] == "..":
        up_count += 1
    if up_count > 3 or ".." in parts[up_count:]:
        return None, "unsafe_base_dir"

    cur = manifest_file_dir
    try:
        if cur.is_symlink():
            return None, "unsafe_base_dir"
        for _ in range(up_count):
            cur = cur.parent
            if cur.is_symlink() or cur == Path(cur.anchor) or str(cur) in _SYSTEM_ROOT_DIRS:
                return None, "unsafe_base_dir"
        for seg in parts[up_count:]:
            cur = cur / seg
            if cur.is_symlink():
                return None, "unsafe_base_dir"
        resolved = cur.resolve(strict=True)
    except OSError:
        return None, "missing_base_dir"
    if not resolved.is_dir():
        return None, "missing_base_dir"
    return resolved, None


def _manifest_source(value: Path | str, suffix: str, label: str, checked: set[str]) -> Path:
    raw = value if isinstance(value, Path) and value.is_absolute() else Path(value).expanduser()
    parent = _manifest_parent(raw)
    if raw.suffix.lower() == suffix and _ordinary_manifest_name(raw.name):
        if str(parent) in checked or _ordinary_manifest_directory(parent):
            checked.add(str(parent))
            if _ordinary_manifest_file(raw):
                return raw
    _reject_reparse_components(raw, label)
    resolved = raw.resolve(strict=True)
    if not resolved.is_file() or resolved.suffix.lower() != suffix:
        raise ValueError(f"{label} must be an existing {suffix} file")
    return resolved


def build_merkle_delivery_manifest(
    dxf_path: Path | str,
    *,
    pdf_path: Path | str | None = None,
    dwg_path: Path | str | None = None,
    audit_report: Mapping[str, Any] | None = None,
    base_dir: Path | str | None = None,
    output_manifest_path: Path | str | None = None,
    schema_version: Literal[
        "cad-merkle-delivery-manifest/v4",
        "cad-merkle-delivery-manifest/v3",
        "cad-merkle-delivery-manifest/v2",
        "cad-merkle-delivery-manifest/v1",
    ] = MERKLE_DELIVERY_MANIFEST_V2_SCHEMA,
    signing_key: Any | None = None,
    signature_alg: Literal["hmac-sha256", "ed25519"] | None = None,
    key_id: str | None = None,
    dxf_doc: Any | None = None,
) -> dict[str, Any]:
    """Build a 4-leaf `cad-merkle-delivery-manifest/v4` (or `v3` / `v2` / `v1`) structural SHA-256 Merkle tree."""
    if schema_version not in (
        MERKLE_DELIVERY_MANIFEST_V4_SCHEMA,
        MERKLE_DELIVERY_MANIFEST_V3_SCHEMA,
        MERKLE_DELIVERY_MANIFEST_V2_SCHEMA,
        MERKLE_DELIVERY_MANIFEST_V1_SCHEMA,
    ):
        raise ValueError(f"Unsupported Merkle manifest schema_version: {schema_version!r}")
    checked_dirs: set[str] = set()
    src_dxf = _manifest_source(dxf_path, ".dxf", "dxf_path", checked_dirs)

    src_pdf: Path | None = None
    if pdf_path is not None:
        src_pdf = _manifest_source(pdf_path, ".pdf", "pdf_path", checked_dirs)
        if src_pdf == src_dxf:
            raise ValueError("pdf_path cannot alias dxf_path")

    src_dwg: Path | None = None
    if dwg_path is not None:
        src_dwg = _manifest_source(dwg_path, ".dwg", "dwg_path", checked_dirs)
        if src_dwg in {src_dxf, src_pdf}:
            raise ValueError("dwg_path cannot alias dxf_path or pdf_path")

    out_manifest: Path | None = None
    if output_manifest_path is not None:
        out_manifest = Path(output_manifest_path).expanduser()
        _reject_reparse_components(out_manifest, "output_manifest_path")
        if out_manifest.suffix.casefold() != ".json":
            raise ValueError("Merkle delivery manifest requires a separate JSON filename")

    if base_dir is not None:
        raw_base = Path(base_dir).expanduser()
        _reject_reparse_components(raw_base, "base_dir")
        eff_base = raw_base.resolve(strict=True)
    elif out_manifest is not None:
        eff_base = out_manifest.resolve(strict=False).parent
    else:
        parents = [_manifest_parent(p) for p in (src_dxf, src_pdf, src_dwg) if p is not None]
        eff_base = (parents[0] if all(p == parents[0] for p in parents)
                    else Path(os.path.commonpath([str(p) for p in parents])).resolve(strict=True))

    artifact_paths: dict[Path, str] = {}
    for label, art in (("dxf_path", src_dxf), ("pdf_path", src_pdf), ("dwg_path", src_dwg)):
        if art is None:
            continue
        if _manifest_parent(art) == eff_base and _ordinary_manifest_name(art.name):
            artifact_paths[art] = art.name
            continue
        try:
            rel_p = art.relative_to(eff_base)
        except ValueError as exc:
            raise ValueError(f"{label} escapes base_dir") from exc
        if any(part in ("..", "") for part in rel_p.parts):
            raise ValueError(f"{label} contains unsafe relative segments")
        artifact_paths[art] = rel_p.as_posix()

    # Leaf 0: DXF entity graph
    dxf_digest = compute_dxf_entity_graph_digest(src_dxf, allowed_xref_roots=[eff_base], dxf_doc=dxf_doc)
    l0_status = "verified"
    l0_payload_sha = str(dxf_digest["digest_sha256"])
    l0_relpath = artifact_paths[src_dxf]
    l0_summary: dict[str, Any] = {
        "entity_count": dxf_digest["entity_count"],
        "layer_count": dxf_digest["layer_count"],
        "layout_count": dxf_digest["layout_count"],
        "block_count": dxf_digest["block_count"],
        "dynamic_block_count": dxf_digest["dynamic_block_count"],
        "xref_count": dxf_digest["xref_count"],
        "proxy_entity_count": dxf_digest["proxy_entity_count"],
    }
    l0_hash = _merkle_leaf_hash(
        "dxf_entity_graph_leaf",
        l0_status,
        l0_payload_sha,
        schema_version=schema_version,
        leaf_index=0,
        artifact_relpath=l0_relpath,
        summary=l0_summary,
    )

    # Leaf 1: PDF painted stream
    if src_pdf is not None:
        pdf_digest = compute_pdf_stream_digest(src_pdf, require_painted=True)
        l1_status = "verified"
        l1_payload_sha = str(pdf_digest["digest_sha256"])
        l1_relpath: str | None = artifact_paths[src_pdf]
        l1_summary: dict[str, Any] = {
            "page_count": pdf_digest["page_count"],
            "total_stream_bytes": pdf_digest["total_stream_bytes"],
            "total_paint_ops": pdf_digest["total_paint_ops"],
        }
    else:
        l1_status = "not_provided"
        l1_payload_sha = hashlib.sha256(b"cad-pdf-stream-digest/v1:not_provided").hexdigest()
        l1_relpath = None
        l1_summary = {"page_count": 0, "total_stream_bytes": 0, "total_paint_ops": 0}
    l1_hash = _merkle_leaf_hash(
        "pdf_painted_stream_leaf",
        l1_status,
        l1_payload_sha,
        schema_version=schema_version,
        leaf_index=1,
        artifact_relpath=l1_relpath,
        summary=l1_summary,
    )

    # Leaf 2: DWG structure
    if src_dwg is None:
        from .native_ops import manifest_export_ready
        # No driver name is committed for an omitted artifact. Obtain only
        # the live availability bit for this request. Execution always
        # revalidates the selected converter independently.
        dwg_digest = compute_dwg_structure_digest(None, converter_status={"export_ready": manifest_export_ready()})
    else:
        dwg_digest = compute_dwg_structure_digest(src_dwg)
    l2_status = str(dwg_digest["status"])
    l2_payload_sha = str(dwg_digest["digest_sha256"])
    l2_relpath: str | None = artifact_paths[src_dwg] if src_dwg is not None else None
    l2_summary: dict[str, Any] = {
        "dwg_present": bool(dwg_digest["dwg_present"]),
        "acad_magic": dwg_digest.get("acad_magic"),
        "release_label": dwg_digest.get("release_label"),
        "file_size": dwg_digest.get("file_size", 0),
        "header_crc32": dwg_digest.get("header_crc32"),
        "section_window_crc32": dwg_digest.get("section_window_crc32"),
    }
    l2_hash = _merkle_leaf_hash(
        "dwg_structure_leaf",
        l2_status,
        l2_payload_sha,
        schema_version=schema_version,
        leaf_index=2,
        artifact_relpath=l2_relpath,
        summary=l2_summary,
    )

    # Leaf 3: Audit evidence
    l3_status, l3_payload_sha, clean_audit = _canonical_audit_digest(audit_report)
    l3_summary: dict[str, Any] = {
        "audit_present": clean_audit is not None,
        "audit_status": str(clean_audit.get("status")) if isinstance(clean_audit, Mapping) and "status" in clean_audit else None,
    }
    l3_hash = _merkle_leaf_hash(
        "audit_evidence_leaf",
        l3_status,
        l3_payload_sha,
        schema_version=schema_version,
        leaf_index=3,
        artifact_relpath=None,
        summary=l3_summary,
    )

    n01 = _merkle_node_hash(l0_hash, l1_hash)
    n23 = _merkle_node_hash(l2_hash, l3_hash)
    merkle_root = _merkle_node_hash(n01, n23)

    rel_base_str: str | None = None
    if out_manifest is not None:
        out_parent = out_manifest.resolve(strict=False).parent
        out_parent.mkdir(parents=True, exist_ok=True)
        try:
            rel_base_str = Path(os.path.relpath(eff_base, out_parent.resolve(strict=True))).as_posix()
        except Exception:
            rel_base_str = "."

    if schema_version == MERKLE_DELIVERY_MANIFEST_V4_SCHEMA:
        tree_alg = "sha256-binary-merkle/v4"
    elif schema_version == MERKLE_DELIVERY_MANIFEST_V3_SCHEMA:
        tree_alg = "sha256-binary-merkle/v3"
    elif schema_version == MERKLE_DELIVERY_MANIFEST_V2_SCHEMA:
        tree_alg = "sha256-binary-merkle/v2"
    else:
        tree_alg = "sha256-binary-merkle/v1"

    manifest: dict[str, Any] = {
        "schema_version": schema_version,
        "schema": schema_version,
        "tree_algorithm": tree_alg,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "merkle_root": merkle_root,
        "leaf_order": list(MERKLE_LEAF_ORDER),
        "internal_nodes": {
            "left_branch_sha256": n01,
            "right_branch_sha256": n23,
        },
        "leaves": {
            "dxf_entity_graph_leaf": {
                "leaf_name": "dxf_entity_graph_leaf",
                "leaf_index": 0,
                "status": l0_status,
                "artifact_relpath": l0_relpath,
                "payload_sha256": l0_payload_sha,
                "leaf_hash": l0_hash,
                "summary": l0_summary,
                "merkle_proof": [
                    {"position": "right", "sha256": l1_hash},
                    {"position": "right", "sha256": n23},
                ],
            },
            "pdf_painted_stream_leaf": {
                "leaf_name": "pdf_painted_stream_leaf",
                "leaf_index": 1,
                "status": l1_status,
                "artifact_relpath": l1_relpath,
                "payload_sha256": l1_payload_sha,
                "leaf_hash": l1_hash,
                "summary": l1_summary,
                "merkle_proof": [
                    {"position": "left", "sha256": l0_hash},
                    {"position": "right", "sha256": n23},
                ],
            },
            "dwg_structure_leaf": {
                "leaf_name": "dwg_structure_leaf",
                "leaf_index": 2,
                "status": l2_status,
                "artifact_relpath": l2_relpath,
                "payload_sha256": l2_payload_sha,
                "leaf_hash": l2_hash,
                "summary": l2_summary,
                "merkle_proof": [
                    {"position": "right", "sha256": l3_hash},
                    {"position": "left", "sha256": n01},
                ],
            },
            "audit_evidence_leaf": {
                "leaf_name": "audit_evidence_leaf",
                "leaf_index": 3,
                "status": l3_status,
                "artifact_relpath": None,
                "payload_sha256": l3_payload_sha,
                "leaf_hash": l3_hash,
                "summary": l3_summary,
                "audit_report": clean_audit,
                "merkle_proof": [
                    {"position": "left", "sha256": l2_hash},
                    {"position": "left", "sha256": n01},
                ],
            },
        },
    }

    if rel_base_str is not None:
        manifest["base_dir_relpath"] = rel_base_str

    if schema_version != MERKLE_DELIVERY_MANIFEST_V1_SCHEMA:
        manifest["header_commitment_sha256"] = _compute_merkle_header_commitment(
            schema_version, merkle_root, rel_base_str
        )

    if schema_version in (MERKLE_DELIVERY_MANIFEST_V3_SCHEMA, MERKLE_DELIVERY_MANIFEST_V4_SCHEMA):
        manifest["witness_signatures"] = []

    if signing_key is not None:
        sig_msg = _merkle_signature_message(
            schema_version, merkle_root, n01, n23, base_dir_relpath=rel_base_str
        )
        manifest["signature"] = _sign_merkle_manifest(
            sig_msg, signing_key=signing_key, signature_alg=signature_alg, key_id=key_id
        )

    if out_manifest is not None:
        atomic_write_text(out_manifest, json.dumps(manifest, ensure_ascii=False, indent=2))
    return manifest


def append_merkle_witness_signature(
    manifest: dict[str, Any] | Mapping[str, Any],
    *,
    role: Literal["drafter", "checker", "approver", "reviewer"],
    signer_id: str,
    signing_key: bytes | str | Any,
    signature_alg: Literal["ed25519", "hmac-sha256"] = "ed25519",
    key_id: str | None = None,
) -> dict[str, Any]:
    """Append an institute multi-party witness signature (`drafter`/`checker`/`approver`/`reviewer`) to `manifest`."""
    norm_role = str(role or "").strip().lower()
    if norm_role not in VALID_MERKLE_WITNESS_ROLES:
        raise ValueError(f"Unsupported witness role: {role!r} (expected one of {VALID_MERKLE_WITNESS_ROLES})")
    norm_signer, canon_signer = _strip_zero_width_and_normalize_signer(signer_id)
    if not norm_signer or not canon_signer:
        raise ValueError("Witness signer_id must be a non-empty printable string")
    clean_key_id = str(key_id).strip() if key_id is not None and str(key_id).strip() else None

    target: dict[str, Any] = manifest if isinstance(manifest, dict) else dict(manifest)
    schema_ver = str(target.get("schema_version") or target.get("schema") or MERKLE_DELIVERY_MANIFEST_V4_SCHEMA)
    root_sha = str(target.get("merkle_root") or "").strip().lower()
    if not _SHA256_HEX_RE.match(root_sha):
        raise ValueError("Manifest lacks a valid merkle_root")

    raw_bdr = target.get("base_dir_relpath")
    bdr_s = raw_bdr if isinstance(raw_bdr, str) and raw_bdr != "" else None
    expected_hc = _compute_merkle_header_commitment(schema_ver, root_sha, bdr_s)
    rec_hc = target.get("header_commitment_sha256")
    if rec_hc is not None and str(rec_hc).strip().lower() != expected_hc:
        raise ValueError("Manifest header_commitment_sha256 does not match current header fields")
    target["header_commitment_sha256"] = expected_hc

    pre_pub_bytes: bytes | None = None
    if schema_ver == MERKLE_DELIVERY_MANIFEST_V4_SCHEMA:
        pre_pub_bytes = _extract_ed25519_signing_pubkey_bytes(signing_key, signature_alg)

    w_msg = _merkle_witness_signature_message(
        schema_ver=schema_ver,
        role=norm_role,
        signer_id=norm_signer,
        header_commitment_sha256=expected_hc,
        merkle_root=root_sha,
        key_id=clean_key_id,
        signature_alg=signature_alg,
        public_key_bytes=pre_pub_bytes,
    )
    sig_fields = _sign_merkle_manifest(
        w_msg,
        signing_key=signing_key,
        signature_alg=signature_alg,
        key_id=clean_key_id,
    )
    entry: dict[str, Any] = {
        "role": norm_role,
        "signer_id": norm_signer,
        "signed_at": datetime.now(timezone.utc).isoformat(),
        "header_commitment_sha256": expected_hc,
        "merkle_root": root_sha,
        **sig_fields,
    }
    if schema_ver == MERKLE_DELIVERY_MANIFEST_V4_SCHEMA:
        entry["canonical_signer_id"] = canon_signer
        if pre_pub_bytes is not None and len(pre_pub_bytes) == 32:
            entry["public_key_fingerprint_sha256"] = hashlib.sha256(pre_pub_bytes).hexdigest()
    w_list = target.get("witness_signatures")
    if not isinstance(w_list, list):
        w_list = list(w_list) if isinstance(w_list, Sequence) and not isinstance(w_list, (str, bytes)) else []
        target["witness_signatures"] = w_list
    w_list.append(entry)
    return target


def _is_key_spec_mapping(obj: Any) -> bool:
    return isinstance(obj, Mapping) and (
        "key" in obj
        or "public_key" in obj
        or "algorithm" in obj
        or "allowed_roles" in obj
        or "roles" in obj
        or "role" in obj
    )


def _has_explicit_role_policy(spec: Any) -> bool:
    return isinstance(spec, Mapping) and (
        ("allowed_roles" in spec and spec["allowed_roles"] is not None)
        or ("roles" in spec and spec["roles"] is not None)
        or ("role" in spec and spec["role"] is not None)
    )


def _normalize_allowed_role_set(raw_roles: Any) -> set[str]:
    """Normalize `allowed_roles` / `roles` fail-closed (never iterating characters of a bare string!)."""
    if raw_roles is None or isinstance(raw_roles, (bytes, bytearray, memoryview, bool, int, float)):
        return set()
    if isinstance(raw_roles, str):
        tok = raw_roles.strip().lower()
        return {tok} if tok else set()
    if isinstance(raw_roles, Mapping):
        return set()
    try:
        return {str(x).strip().lower() for x in raw_roles if x is not None and str(x).strip()}
    except TypeError:
        return set()


def _compute_witness_key_fingerprint(
    w_vk: Any | None,
    w_sig_dict: Mapping[str, Any],
) -> str | None:
    """Compute canonical key fingerprint from trusted `w_vk` (or `public_key_hex` if unanchored) for SoD enforcement."""
    alg = str(w_sig_dict.get("algorithm") or "").strip().lower()
    if alg == "ed25519":
        if w_vk is not None:
            pub_b = _extract_ed25519_pubkey_bytes(w_vk)
            if pub_b is not None and len(pub_b) == 32:
                return f"ed25519:{pub_b.hex()}"
            unwrapped = w_vk
            if isinstance(w_vk, Mapping):
                unwrapped = w_vk.get("key") if "key" in w_vk else w_vk.get("public_key")
            return f"ed25519_obj:{id(unwrapped)}"
        emb_hex = str(w_sig_dict.get("public_key_hex") or "").strip()
        if emb_hex:
            try:
                emb_b = bytes.fromhex(emb_hex)
                if len(emb_b) == 32:
                    return f"ed25519:{emb_b.hex()}"
            except ValueError:
                pass
        return None
    if alg == "hmac-sha256" and w_vk is not None:
        raw_h = w_vk
        if isinstance(raw_h, Mapping):
            raw_h = raw_h.get("key") if "key" in raw_h else raw_h.get("public_key")
        if isinstance(raw_h, str):
            low_h = raw_h.lower()
            if low_h.startswith("hmac:") or low_h.startswith("hmac-sha256:"):
                raw_h = raw_h.split(":", 1)[1]
            kb = raw_h.encode("utf-8")
        elif isinstance(raw_h, (bytes, bytearray, memoryview)):
            kb = bytes(raw_h)
        else:
            return f"hmac_obj:{id(raw_h)}"
        return f"hmac:{hashlib.sha256(kb).hexdigest()}"
    return None


def _compile_witness_trust_store(
    witness_verification_keys: Mapping[Any, Any],
) -> tuple[
    dict[tuple[str, str, str], Any],
    dict[tuple[str, str], Any],
    dict[str, Any],
    dict[str, Any],
    set[str],
    bool,
]:
    """Pre-parse `witness_verification_keys` once per verification and detect whether any role-domain policy exists."""
    triplet_map: dict[tuple[str, str, str], Any] = {}
    pair_map: dict[tuple[str, str], Any] = {}
    role_map: dict[str, Any] = {}
    signer_map: dict[str, Any] = {}
    known_signers_cf: set[str] = set()
    has_any_role_policy = False

    for raw_k, raw_v in witness_verification_keys.items():
        if _has_explicit_role_policy(raw_v):
            has_any_role_policy = True
        if isinstance(raw_k, tuple):
            if len(raw_k) == 3:
                rk0 = str(raw_k[0] or "").strip().lower()
                _, rk1 = _strip_zero_width_and_normalize_signer(raw_k[1])
                _, rk2 = _strip_zero_width_and_normalize_signer(raw_k[2])
                if rk0 and rk1 and rk2:
                    triplet_map[(rk0, rk1, rk2)] = raw_v
                    known_signers_cf.add(rk1)
                    has_any_role_policy = True
            elif len(raw_k) == 2:
                rk0 = str(raw_k[0] or "").strip().lower()
                _, rk1 = _strip_zero_width_and_normalize_signer(raw_k[1])
                if rk0 and rk1:
                    pair_map[(rk0, rk1)] = raw_v
                    known_signers_cf.add(rk1)
                    has_any_role_policy = True
            continue

        k_str = str(raw_k or "").strip()
        if not k_str:
            continue
        if ":" in k_str:
            r_prefix, rest_id = k_str.split(":", 1)
            r_cand = r_prefix.strip().lower()
            if r_cand in VALID_MERKLE_WITNESS_ROLES:
                has_any_role_policy = True
                _, full_s_cand = _strip_zero_width_and_normalize_signer(rest_id)
                if full_s_cand:
                    pair_map[(r_cand, full_s_cand)] = raw_v
                    known_signers_cf.add(full_s_cand)
                if ":" in rest_id:
                    s_part, kid_part = rest_id.split(":", 1)
                    _, s_cand = _strip_zero_width_and_normalize_signer(s_part)
                    _, kid_cand = _strip_zero_width_and_normalize_signer(kid_part)
                    if s_cand and kid_cand:
                        triplet_map[(r_cand, s_cand, kid_cand)] = raw_v
                        known_signers_cf.add(s_cand)
                continue

        _, k_cf = _strip_zero_width_and_normalize_signer(k_str)
        if not k_cf:
            continue
        if k_cf in VALID_MERKLE_WITNESS_ROLES:
            has_any_role_policy = True
            role_map[k_cf] = raw_v
            if isinstance(raw_v, Mapping) and not _is_key_spec_mapping(raw_v):
                for sub_sk in raw_v.keys():
                    _, sub_scf = _strip_zero_width_and_normalize_signer(sub_sk)
                    if sub_scf:
                        known_signers_cf.add(sub_scf)
            elif isinstance(raw_v, Mapping) and raw_v.get("signer_id"):
                _, sub_scf = _strip_zero_width_and_normalize_signer(raw_v["signer_id"])
                if sub_scf:
                    known_signers_cf.add(sub_scf)
        else:
            signer_map[k_cf] = raw_v
            known_signers_cf.add(k_cf)

    return triplet_map, pair_map, role_map, signer_map, known_signers_cf, has_any_role_policy


def _resolve_witness_verification_key(
    witness_verification_keys: Mapping[Any, Any],
    *,
    role: str,
    signer_id: str,
    key_id: str | None,
    schema_ver: str | None = None,
    strict_witness_rbac: bool = False,
    _compiled_store: tuple[
        dict[tuple[str, str, str], Any],
        dict[tuple[str, str], Any],
        dict[str, Any],
        dict[str, Any],
        set[str],
        bool,
    ]
    | None = None,
) -> tuple[Any | None, str | None]:
    """Resolve `(verification_key_for_verify, error_code)` from `witness_verification_keys` without cross-identity/flat-store escalation."""
    role_cf = str(role or "").strip().lower()
    _disp_s, signer_cf = _strip_zero_width_and_normalize_signer(signer_id)
    _disp_k, key_id_cf = _strip_zero_width_and_normalize_signer(key_id) if key_id else ("", "")
    if not signer_cf:
        return None, f"witness_signature:{role_cf}:missing_signer_id"

    triplet_map, pair_map, role_map, signer_map, known_signers_cf, has_any_role_policy = (
        _compiled_store if _compiled_store is not None else _compile_witness_trust_store(witness_verification_keys)
    )

    cand_spec: Any = None
    matched = False
    explicit_triplet_bound = False
    matched_via_unscoped_flat = False

    if key_id_cf and (role_cf, signer_cf, key_id_cf) in triplet_map:
        cand_spec = triplet_map[(role_cf, signer_cf, key_id_cf)]
        matched = True
        explicit_triplet_bound = True
    elif (role_cf, signer_cf) in pair_map:
        cand_spec = pair_map[(role_cf, signer_cf)]
        matched = True
    elif role_cf in role_map:
        role_val = role_map[role_cf]
        if isinstance(role_val, Mapping) and not _is_key_spec_mapping(role_val):
            for sub_raw_s, sub_val in role_val.items():
                _, sub_s_cf = _strip_zero_width_and_normalize_signer(sub_raw_s)
                if sub_s_cf == signer_cf:
                    cand_spec = sub_val
                    matched = True
                    break
            if not matched:
                return None, f"witness_signature:{role_cf}:untrusted_signer:{signer_id}"
        else:
            cand_spec = role_val
            matched = True
    elif signer_cf in signer_map:
        cand_spec = signer_map[signer_cf]
        matched = True
        matched_via_unscoped_flat = not _has_explicit_role_policy(cand_spec)
    # NOTE: Bare `key_id` fallback is strictly prohibited to prevent cross-identity impersonation!

    if not matched or cand_spec is None:
        return None, f"witness_signature:{role_cf}:untrusted_signer:{signer_id}"

    # Reject unscoped flat-key escalation whenever any RBAC policy/role-scoped entry exists or strict_witness_rbac=True
    if matched_via_unscoped_flat and (has_any_role_policy or strict_witness_rbac):
        return None, f"witness_signature:{role_cf}:unauthorized_role:{signer_id}"

    # Block cross-person `key_id` spoofing when `key_id` names a different known signer without an explicit triplet binding
    self_role_prefixed_kid = f"{role_cf}:{signer_cf}"
    if (
        not explicit_triplet_bound
        and key_id_cf
        and key_id_cf != signer_cf
        and key_id_cf != self_role_prefixed_kid
        and key_id_cf in known_signers_cf
    ):
        return None, f"witness_signature:{role_cf}:key_id_impersonation:{signer_id}"

    if isinstance(cand_spec, Mapping):
        has_allowed_roles = "allowed_roles" in cand_spec and cand_spec["allowed_roles"] is not None
        has_roles = "roles" in cand_spec and cand_spec["roles"] is not None
        if has_allowed_roles:
            norm_allowed = _normalize_allowed_role_set(cand_spec["allowed_roles"])
            if role_cf not in norm_allowed:
                return None, f"witness_signature:{role_cf}:unauthorized_role:{signer_id}"
        if has_roles:
            norm_roles = _normalize_allowed_role_set(cand_spec["roles"])
            if role_cf not in norm_roles:
                return None, f"witness_signature:{role_cf}:unauthorized_role:{signer_id}"
        if "role" in cand_spec and cand_spec["role"] is not None:
            if str(cand_spec["role"]).strip().lower() != role_cf:
                return None, f"witness_signature:{role_cf}:unauthorized_role:{signer_id}"
        exp_sid = cand_spec.get("signer_id")
        if exp_sid is not None:
            _, exp_sid_cf = _strip_zero_width_and_normalize_signer(exp_sid)
            if exp_sid_cf != signer_cf:
                return None, f"witness_signature:{role_cf}:signer_id_mismatch"
        exp_kid = cand_spec.get("key_id")
        if exp_kid is not None:
            _, exp_kid_cf = _strip_zero_width_and_normalize_signer(exp_kid)
            if exp_kid_cf != key_id_cf:
                return None, f"witness_signature:{role_cf}:key_id_mismatch"
        if "algorithm" in cand_spec and ("key" in cand_spec or "public_key" in cand_spec):
            return {
                "algorithm": cand_spec["algorithm"],
                "key": cand_spec.get("key") if "key" in cand_spec else cand_spec.get("public_key"),
            }, None
        if "key" in cand_spec:
            return cand_spec["key"], None
        if "public_key" in cand_spec:
            return cand_spec["public_key"], None
    return cand_spec, None


def verify_merkle_delivery_manifest(
    manifest: Mapping[str, Any] | Path | str,
    *,
    base_dir: Path | str | None = None,
    audit_report: Mapping[str, Any] | None = None,
    expected_merkle_root: str | None = None,
    verification_key: Any | None = None,
    require_signature: bool = False,
    expected_algorithm: Literal["ed25519", "hmac-sha256"] | None = None,
    witness_verification_keys: Mapping[str, Any] | None = None,
    required_witness_roles: Sequence[str] | None = None,
    strict_witness_rbac: bool = False,
) -> dict[str, Any]:
    """Offline structural verifier & multi-sig witness verifier for `cad-merkle-delivery-manifest/v4`, `v3`, `v2`, and `v1`."""
    manifest_file_dir: Path | None = None
    if isinstance(manifest, (Path, str)):
        raw_mpath = Path(manifest).expanduser()
        try:
            _reject_reparse_components(raw_mpath, "manifest")
            resolved_mpath = raw_mpath.resolve(strict=True)
            manifest_file_dir = resolved_mpath.parent
            payload = json.loads(resolved_mpath.read_text(encoding="utf-8"))
        except Exception:
            return {
                "schema_version": MERKLE_DELIVERY_MANIFEST_SCHEMA,
                "verified": False,
                "signature_verified": False,
                "merkle_root": None,
                "recomputed_merkle_root": None,
                "tampered_leaves": list(MERKLE_LEAF_ORDER),
                "leaf_results": {},
                "errors": ["invalid_manifest_file"],
            }
    elif isinstance(manifest, Mapping):
        payload = dict(manifest)
    else:
        return {
            "schema_version": MERKLE_DELIVERY_MANIFEST_SCHEMA,
            "verified": False,
            "signature_verified": False,
            "merkle_root": None,
            "recomputed_merkle_root": None,
            "tampered_leaves": list(MERKLE_LEAF_ORDER),
            "leaf_results": {},
            "errors": ["invalid_manifest_type"],
        }

    schema_ver = payload.get("schema_version") or payload.get("schema")
    if schema_ver not in (
        MERKLE_DELIVERY_MANIFEST_V4_SCHEMA,
        MERKLE_DELIVERY_MANIFEST_V3_SCHEMA,
        MERKLE_DELIVERY_MANIFEST_V2_SCHEMA,
        MERKLE_DELIVERY_MANIFEST_V1_SCHEMA,
    ):
        return {
            "schema_version": MERKLE_DELIVERY_MANIFEST_SCHEMA,
            "verified": False,
            "signature_verified": False,
            "merkle_root": payload.get("merkle_root"),
            "recomputed_merkle_root": None,
            "tampered_leaves": list(MERKLE_LEAF_ORDER),
            "leaf_results": {},
            "errors": ["unsupported_schema_version"],
        }

    checked_base = None
    if base_dir is not None:
        raw_base = base_dir if isinstance(base_dir, Path) and base_dir.is_absolute() else Path(base_dir).expanduser()
        ordinary = _ordinary_manifest_directory(raw_base)
        if ".." in raw_base.parts or (not ordinary and raw_base.is_symlink()):
            return {
                "schema_version": schema_ver,
                "verified": False,
                "signature_verified": False,
                "merkle_root": payload.get("merkle_root"),
                "recomputed_merkle_root": None,
                "tampered_leaves": list(MERKLE_LEAF_ORDER),
                "leaf_results": {},
                "errors": ["unsafe_base_dir"],
            }
        try:
            if ordinary:
                eff_base = checked_base = raw_base
            else:
                eff_base = raw_base.resolve(strict=True)
        except OSError:
            return {
                "schema_version": schema_ver,
                "verified": False,
                "signature_verified": False,
                "merkle_root": payload.get("merkle_root"),
                "recomputed_merkle_root": None,
                "tampered_leaves": list(MERKLE_LEAF_ORDER),
                "leaf_results": {},
                "errors": ["missing_base_dir"],
            }
    elif manifest_file_dir is not None:
        resolved_off_base, off_err = _resolve_manifest_offline_base_dir(manifest_file_dir, payload)
        if off_err or resolved_off_base is None:
            return {
                "schema_version": schema_ver,
                "verified": False,
                "signature_verified": False,
                "merkle_root": payload.get("merkle_root"),
                "recomputed_merkle_root": None,
                "tampered_leaves": list(MERKLE_LEAF_ORDER),
                "leaf_results": {},
                "errors": [off_err or "unsafe_base_dir"],
            }
        eff_base = resolved_off_base
    else:
        return {
            "schema_version": schema_ver,
            "verified": False,
            "signature_verified": False,
            "merkle_root": payload.get("merkle_root"),
            "recomputed_merkle_root": None,
            "tampered_leaves": list(MERKLE_LEAF_ORDER),
            "leaf_results": {},
            "errors": ["base_dir_required_for_in_memory_manifest"],
        }

    expected_root = str(payload.get("merkle_root") or "").lower()
    errors: list[str] = []
    if not _SHA256_HEX_RE.match(expected_root):
        errors.append("invalid_merkle_root_format")
    if expected_merkle_root is not None and expected_root != str(expected_merkle_root).strip().lower():
        errors.append("expected_merkle_root_mismatch")

    if list(payload.get("leaf_order") or []) != list(MERKLE_LEAF_ORDER):
        errors.append("invalid_leaf_order")

    leaves_map = payload.get("leaves")
    if not isinstance(leaves_map, Mapping):
        return {
            "schema_version": schema_ver,
            "verified": False,
            "signature_verified": False,
            "merkle_root": expected_root or None,
            "recomputed_merkle_root": None,
            "tampered_leaves": list(MERKLE_LEAF_ORDER),
            "leaf_results": {},
            "errors": [*errors, "missing_leaves_map"],
        }

    tampered_leaves: list[str] = []
    leaf_results: dict[str, dict[str, Any]] = {}
    recomputed_leaf_hashes: list[str] = []
    resolved_dxf_for_alias: Path | None = None
    is_v2_plus = schema_ver in (
        MERKLE_DELIVERY_MANIFEST_V2_SCHEMA,
        MERKLE_DELIVERY_MANIFEST_V3_SCHEMA,
        MERKLE_DELIVERY_MANIFEST_V4_SCHEMA,
    )

    for idx, leaf_name in enumerate(MERKLE_LEAF_ORDER):
        entry = leaves_map.get(leaf_name)
        if not isinstance(entry, Mapping):
            tampered_leaves.append(leaf_name)
            errors.append(f"{leaf_name}:missing_leaf_entry")
            recomputed_leaf_hashes.append("0" * 64)
            leaf_results[leaf_name] = {"verified": False, "reason": "missing_leaf_entry"}
            continue

        rec_status = str(entry.get("status") or "")
        rec_payload_sha = str(entry.get("payload_sha256") or "").lower()
        rec_leaf_hash = str(entry.get("leaf_hash") or "").lower()
        rec_proof = entry.get("merkle_proof")
        rec_summary = entry.get("summary")
        rec_leaf_idx = entry.get("leaf_index")
        rec_leaf_nm = entry.get("leaf_name")
        # Reject any injected `artifact_path` bypass or unsafe `artifact_relpath`
        raw_rel = entry.get("artifact_relpath")
        raw_alt_path = entry.get("artifact_path")

        leaf_errors: list[str] = []
        if not _SHA256_HEX_RE.match(rec_payload_sha) or not _SHA256_HEX_RE.match(rec_leaf_hash):
            leaf_errors.append("invalid_hash_format")
        if rec_leaf_nm is not None and str(rec_leaf_nm) != leaf_name:
            leaf_errors.append("leaf_name_mismatch")
        if rec_leaf_idx is not None and int(rec_leaf_idx) != idx:
            leaf_errors.append("leaf_index_mismatch")

        if raw_alt_path is not None and raw_alt_path != raw_rel:
            _, alt_err = _resolve_contained_merkle_artifact(
                raw_alt_path,
                eff_base,
                expected_suffix={
                    "dxf_entity_graph_leaf": ".dxf",
                    "pdf_painted_stream_leaf": ".pdf",
                    "dwg_structure_leaf": ".dwg",
                }.get(leaf_name, ".json"),
            )
            if alt_err:
                leaf_errors.append(alt_err)
            elif raw_rel is None:
                raw_rel = raw_alt_path

        live_payload_sha: str | None = None
        live_summary: dict[str, Any] | None = None
        if leaf_name == "dxf_entity_graph_leaf":
            if rec_status != "verified":
                leaf_errors.append("invalid_dxf_leaf_status")
            safe_dxf, p_err = _resolve_contained_merkle_artifact(
                raw_rel, eff_base, expected_suffix=".dxf", _checked_base=checked_base
            )
            if p_err or safe_dxf is None:
                leaf_errors.append(p_err or "invalid_artifact_path")
            else:
                resolved_dxf_for_alias = safe_dxf
                try:
                    live_dxf_dig = compute_dxf_entity_graph_digest(safe_dxf, allowed_xref_roots=[eff_base])
                    live_payload_sha = str(live_dxf_dig["digest_sha256"]).lower()
                    live_summary = {
                        "entity_count": live_dxf_dig["entity_count"],
                        "layer_count": live_dxf_dig["layer_count"],
                        "layout_count": live_dxf_dig["layout_count"],
                        "block_count": live_dxf_dig["block_count"],
                        "dynamic_block_count": live_dxf_dig["dynamic_block_count"],
                        "xref_count": live_dxf_dig["xref_count"],
                        "proxy_entity_count": live_dxf_dig["proxy_entity_count"],
                    }
                except Exception:
                    leaf_errors.append("dxf_parse_or_graph_error")

        elif leaf_name == "pdf_painted_stream_leaf":
            if rec_status == "not_provided":
                if raw_rel is not None:
                    leaf_errors.append("unexpected_artifact_for_not_provided")
                else:
                    live_payload_sha = hashlib.sha256(b"cad-pdf-stream-digest/v1:not_provided").hexdigest()
                    live_summary = {"page_count": 0, "total_stream_bytes": 0, "total_paint_ops": 0}
            elif rec_status == "verified":
                safe_pdf, p_err = _resolve_contained_merkle_artifact(
                    raw_rel, eff_base, expected_suffix=".pdf", _checked_base=checked_base
                )
                if p_err or safe_pdf is None:
                    leaf_errors.append(p_err or "invalid_artifact_path")
                elif resolved_dxf_for_alias is not None and safe_pdf == resolved_dxf_for_alias:
                    leaf_errors.append("aliasing_dxf_artifact")
                else:
                    try:
                        live_pdf_dig = compute_pdf_stream_digest(safe_pdf, require_painted=True)
                        live_payload_sha = str(live_pdf_dig["digest_sha256"]).lower()
                        live_summary = {
                            "page_count": live_pdf_dig["page_count"],
                            "total_stream_bytes": live_pdf_dig["total_stream_bytes"],
                            "total_paint_ops": live_pdf_dig["total_paint_ops"],
                        }
                    except Exception:
                        leaf_errors.append("pdf_stream_corrupted_or_empty")
            else:
                leaf_errors.append("invalid_pdf_leaf_status")

        elif leaf_name == "dwg_structure_leaf":
            if rec_status in ("converter_unavailable", "not_provided"):
                if raw_rel is not None or bool((entry.get("summary") or {}).get("dwg_present")):
                    leaf_errors.append("unexpected_dwg_for_absent_status")
                else:
                    live_payload_sha = hashlib.sha256(
                        f"cad-dwg-structure-digest/v1:{rec_status}".encode("utf-8")
                    ).hexdigest()
                    live_summary = {
                        "dwg_present": False,
                        "acad_magic": None,
                        "release_label": None,
                        "file_size": 0,
                        "header_crc32": None,
                        "section_window_crc32": None,
                    }
            elif rec_status == "verified":
                safe_dwg, p_err = _resolve_contained_merkle_artifact(
                    raw_rel, eff_base, expected_suffix=".dwg", _checked_base=checked_base
                )
                if p_err or safe_dwg is None:
                    leaf_errors.append(p_err or "invalid_artifact_path")
                elif resolved_dxf_for_alias is not None and safe_dwg == resolved_dxf_for_alias:
                    leaf_errors.append("aliasing_dxf_artifact")
                else:
                    try:
                        live_dwg_dig = compute_dwg_structure_digest(safe_dwg)
                        live_payload_sha = str(live_dwg_dig["digest_sha256"]).lower()
                        live_summary = {
                            "dwg_present": bool(live_dwg_dig["dwg_present"]),
                            "acad_magic": live_dwg_dig.get("acad_magic"),
                            "release_label": live_dwg_dig.get("release_label"),
                            "file_size": live_dwg_dig.get("file_size", 0),
                            "header_crc32": live_dwg_dig.get("header_crc32"),
                            "section_window_crc32": live_dwg_dig.get("section_window_crc32"),
                        }
                    except Exception:
                        leaf_errors.append("dwg_header_or_structure_invalid")
            else:
                leaf_errors.append("invalid_dwg_leaf_status")

        elif leaf_name == "audit_evidence_leaf":
            if raw_rel is not None:
                leaf_errors.append("unexpected_artifact_path_on_audit_leaf")
            effective_audit = audit_report if audit_report is not None else entry.get("audit_report")
            if rec_status == "not_provided":
                if effective_audit is not None:
                    leaf_errors.append("audit_report_presence_mismatch")
                else:
                    live_payload_sha = hashlib.sha256(b"cad-audit-evidence-digest/v1:not_provided").hexdigest()
                    live_summary = {"audit_present": False, "audit_status": None}
            elif rec_status == "verified":
                if not isinstance(effective_audit, Mapping):
                    leaf_errors.append("missing_audit_report_payload")
                else:
                    try:
                        _, live_payload_sha, clean_live_aud = _canonical_audit_digest(effective_audit)
                        live_summary = {
                            "audit_present": clean_live_aud is not None,
                            "audit_status": (
                                str(clean_live_aud.get("status"))
                                if isinstance(clean_live_aud, Mapping) and "status" in clean_live_aud
                                else None
                            ),
                        }
                    except Exception:
                        leaf_errors.append("invalid_audit_report_payload")
            else:
                leaf_errors.append("invalid_audit_leaf_status")

        if live_summary is not None and (is_v2_plus or rec_summary is not None):
            if not isinstance(rec_summary, Mapping) or dict(rec_summary) != live_summary:
                leaf_errors.append("summary_mismatch")

        proof_valid = False
        if live_payload_sha is not None:
            live_leaf_hash = _merkle_leaf_hash(
                leaf_name,
                rec_status,
                live_payload_sha,
                schema_version=schema_ver,
                leaf_index=idx,
                artifact_relpath=raw_rel if isinstance(raw_rel, str) else None,
                summary=live_summary,
            )
            if live_payload_sha != rec_payload_sha:
                leaf_errors.append("payload_digest_mismatch")
            if live_leaf_hash != rec_leaf_hash:
                leaf_errors.append("leaf_hash_mismatch")
            if expected_root and _SHA256_HEX_RE.match(expected_root):
                proof_valid = _verify_merkle_proof_chain(live_leaf_hash, rec_proof, expected_root)
                if not proof_valid:
                    leaf_errors.append("merkle_proof_mismatch")
        else:
            live_leaf_hash = "0" * 64

        recomputed_leaf_hashes.append(live_leaf_hash)
        leaf_ok = len(leaf_errors) == 0
        if not leaf_ok:
            tampered_leaves.append(leaf_name)
            errors.extend(f"{leaf_name}:{code}" for code in leaf_errors)
        leaf_results[leaf_name] = {
            "verified": leaf_ok,
            "status": rec_status,
            "errors": leaf_errors,
            "proof_valid": proof_valid,
        }

    recomputed_n01 = _merkle_node_hash(recomputed_leaf_hashes[0], recomputed_leaf_hashes[1])
    recomputed_n23 = _merkle_node_hash(recomputed_leaf_hashes[2], recomputed_leaf_hashes[3])
    recomputed_root = _merkle_node_hash(recomputed_n01, recomputed_n23)

    rec_internal = payload.get("internal_nodes")
    if not isinstance(rec_internal, Mapping):
        errors.append("internal_nodes:missing_or_invalid")
    else:
        if str(rec_internal.get("left_branch_sha256") or "").lower() != recomputed_n01:
            errors.append("internal_nodes:left_branch_mismatch")
        if str(rec_internal.get("right_branch_sha256") or "").lower() != recomputed_n23:
            errors.append("internal_nodes:right_branch_mismatch")

    if recomputed_root != expected_root:
        errors.append("merkle_root_mismatch")

    has_bdr_key = "base_dir_relpath" in payload and payload.get("base_dir_relpath") is not None
    raw_bdr = payload.get("base_dir_relpath")
    bdr_for_commit: str | None = None
    if has_bdr_key:
        if not isinstance(raw_bdr, str) or raw_bdr == "":
            errors.append("invalid_base_dir_relpath")
        else:
            bdr_for_commit = raw_bdr

    expected_hc = _compute_merkle_header_commitment(schema_ver, recomputed_root, bdr_for_commit)
    if (
        schema_ver in (MERKLE_DELIVERY_MANIFEST_V3_SCHEMA, MERKLE_DELIVERY_MANIFEST_V4_SCHEMA)
        or "header_commitment_sha256" in payload
    ):
        rec_hc = str(payload.get("header_commitment_sha256") or "").strip().lower()
        if not rec_hc or rec_hc != expected_hc:
            errors.append("header_commitment_mismatch")

    sig_obj = payload.get("signature")
    signature_verified: bool | None = None
    if (require_signature or expected_algorithm is not None) and sig_obj is None:
        errors.append("signature:missing")
        signature_verified = False
    elif sig_obj is not None:
        sig_msg = _merkle_signature_message(
            schema_ver, recomputed_root, recomputed_n01, recomputed_n23, base_dir_relpath=bdr_for_commit
        )
        sig_ok, sig_err = _verify_merkle_signature(
            sig_obj,
            sig_msg,
            verification_key=verification_key,
            expected_algorithm=expected_algorithm,
        )
        signature_verified = sig_ok
        if not sig_ok and sig_err:
            if require_signature or expected_algorithm is not None or sig_err != "signature:missing_verification_key":
                errors.append(sig_err)

    raw_witnesses = payload.get("witness_signatures")
    has_witness_ctx = (
        raw_witnesses is not None
        or witness_verification_keys is not None
        or required_witness_roles is not None
    )
    witness_verified: bool | None = None
    witness_results: list[dict[str, Any]] = []
    if has_witness_ctx:
        req_roles_norm: list[str] = []
        if required_witness_roles is not None:
            for rr in required_witness_roles:
                r_norm = str(rr or "").strip().lower()
                if r_norm not in VALID_MERKLE_WITNESS_ROLES:
                    errors.append(f"witness_signature:unsupported_required_role:{r_norm}")
                elif r_norm not in req_roles_norm:
                    req_roles_norm.append(r_norm)

        if raw_witnesses is None:
            w_seq: list[Any] = []
        elif isinstance(raw_witnesses, Sequence) and not isinstance(raw_witnesses, (str, bytes)):
            w_seq = list(raw_witnesses)
        else:
            errors.append("witness_signature:invalid_list_format")
            w_seq = []

        verified_roles: set[str] = set()
        signer_to_role: dict[str, str] = {}
        pubkey_to_role: dict[str, str] = {}
        opaque_ed25519_verifiers: list[tuple[str, Any]] = []
        compiled_wstore = (
            _compile_witness_trust_store(witness_verification_keys)
            if witness_verification_keys is not None
            else None
        )
        all_witness_ok = True

        for w_idx, w_item in enumerate(w_seq):
            if not isinstance(w_item, Mapping):
                errors.append(f"witness_signature:{w_idx}:invalid_entry")
                witness_results.append({"index": w_idx, "verified": False, "error": "invalid_entry"})
                all_witness_ok = False
                continue
            w_role = str(w_item.get("role") or "").strip().lower()
            raw_w_signer = w_item.get("signer_id")
            w_signer, w_signer_cf = _strip_zero_width_and_normalize_signer(raw_w_signer)
            w_sod_id = _canonicalize_signer_id_for_sod(raw_w_signer)
            w_hc = str(w_item.get("header_commitment_sha256") or "").strip().lower()
            w_root = str(w_item.get("merkle_root") or "").strip().lower()
            w_sig_dict = w_item.get("signature") if isinstance(w_item.get("signature"), Mapping) else w_item
            w_key_id = str(w_sig_dict.get("key_id") or w_item.get("key_id") or "").strip() or None
            w_alg = str(w_sig_dict.get("algorithm") or "").strip().lower()

            w_err: str | None = None
            if w_role not in VALID_MERKLE_WITNESS_ROLES:
                w_err = f"witness_signature:{w_idx}:invalid_role:{w_role}"
            elif not w_signer or not w_signer_cf or not w_sod_id:
                w_err = f"witness_signature:{w_role}:missing_signer_id"
            elif (
                "canonical_signer_id" in w_item
                and w_item.get("canonical_signer_id") is not None
                and str(w_item.get("canonical_signer_id")).strip().casefold() != w_signer_cf
            ):
                w_err = f"witness_signature:{w_role}:canonical_signer_id_mismatch"
            elif w_root != recomputed_root:
                w_err = f"witness_signature:{w_role}:merkle_root_mismatch"
            elif w_hc != expected_hc:
                w_err = f"witness_signature:{w_role}:header_commitment_mismatch"
            elif w_sod_id in signer_to_role and signer_to_role[w_sod_id] != w_role:
                w_err = f"witness_signature:{w_role}:separation_of_duties_violation:{w_signer}"

            w_vk: Any | None = None
            if w_err is None and witness_verification_keys is not None:
                w_vk, w_err = _resolve_witness_verification_key(
                    witness_verification_keys,
                    role=w_role,
                    signer_id=w_signer,
                    key_id=w_key_id,
                    schema_ver=schema_ver,
                    strict_witness_rbac=strict_witness_rbac,
                    _compiled_store=compiled_wstore,
                )

            emb_pk = str(w_sig_dict.get("public_key_hex") or "").strip()
            key_fp = _compute_witness_key_fingerprint(w_vk, w_sig_dict) if w_err is None else None
            if w_err is None and emb_pk and w_alg == "ed25519":
                try:
                    emb_pk_bytes = bytes.fromhex(emb_pk)
                except ValueError:
                    emb_pk_bytes = b""
                if len(emb_pk_bytes) != 32:
                    w_err = f"witness_signature:{w_role}:signature:invalid_public_key"
                elif w_vk is not None:
                    trusted_vk_bytes = _extract_ed25519_pubkey_bytes(w_vk)
                    if trusted_vk_bytes is not None and emb_pk_bytes != trusted_vk_bytes:
                        w_err = f"witness_signature:{w_role}:signature:public_key_mismatch"

            if w_err is None and key_fp is not None:
                if key_fp in pubkey_to_role and pubkey_to_role[key_fp] != w_role:
                    w_err = f"witness_signature:{w_role}:separation_of_duties_key_reuse"

            if w_err is None:
                v4_pub_b: bytes | None = None
                if schema_ver == MERKLE_DELIVERY_MANIFEST_V4_SCHEMA and w_alg == "ed25519":
                    v4_pub_b = (
                        _extract_ed25519_pubkey_bytes(w_vk)
                        if w_vk is not None
                        else _extract_ed25519_pubkey_bytes(emb_pk)
                    )
                    rec_pk_fp = w_item.get("public_key_fingerprint_sha256")
                    if (
                        rec_pk_fp is not None
                        and v4_pub_b is not None
                        and str(rec_pk_fp).strip().lower() != hashlib.sha256(v4_pub_b).hexdigest()
                    ):
                        w_err = f"witness_signature:{w_role}:public_key_fingerprint_mismatch"

            if w_err is None:
                w_msg = _merkle_witness_signature_message(
                    schema_ver=schema_ver,
                    role=w_role,
                    signer_id=w_signer,
                    header_commitment_sha256=expected_hc,
                    merkle_root=recomputed_root,
                    key_id=w_key_id,
                    signature_alg=w_alg,
                    public_key_bytes=v4_pub_b,
                )
                w_sig_ok, raw_sig_err = _verify_merkle_signature(
                    w_sig_dict,
                    w_msg,
                    verification_key=w_vk,
                    expected_algorithm=expected_algorithm,
                )
                if not w_sig_ok:
                    all_witness_ok = False
                    w_err = f"witness_signature:{w_role}:{raw_sig_err or 'verification_failed'}"
                    if (
                        require_signature
                        or req_roles_norm
                        or witness_verification_keys is not None
                        or raw_sig_err != "signature:missing_verification_key"
                    ):
                        errors.append(w_err)
                    witness_results.append(
                        {"index": w_idx, "role": w_role, "signer_id": w_signer, "verified": False, "error": w_err}
                    )
                    continue

                # Cryptographic cross-role key-equivalence check for opaque HSM `.verify()` proxies
                if key_fp is not None and key_fp.startswith("ed25519_obj:") and w_vk is not None:
                    unw_vk = (
                        w_vk.get("key") if (isinstance(w_vk, Mapping) and "key" in w_vk)
                        else (w_vk.get("public_key") if isinstance(w_vk, Mapping) else w_vk)
                    )
                    if hasattr(unw_vk, "verify"):
                        raw_sig_b = bytes.fromhex(str(w_sig_dict.get("value") or "").strip())
                        reused_opaque = False
                        for prev_r, prev_vk_obj in opaque_ed25519_verifiers:
                            if prev_r != w_role:
                                try:
                                    prev_vk_obj.verify(raw_sig_b, w_msg)
                                    reused_opaque = True
                                    break
                                except Exception:
                                    pass
                        if reused_opaque:
                            all_witness_ok = False
                            w_err = f"witness_signature:{w_role}:separation_of_duties_key_reuse"
                            errors.append(w_err)
                            witness_results.append(
                                {"index": w_idx, "role": w_role, "signer_id": w_signer, "verified": False, "error": w_err}
                            )
                            continue
                        opaque_ed25519_verifiers.append((w_role, unw_vk))

                signer_to_role[w_sod_id] = w_role
                if key_fp is not None:
                    pubkey_to_role[key_fp] = w_role
                verified_roles.add(w_role)
                witness_results.append({"index": w_idx, "role": w_role, "signer_id": w_signer, "verified": True})
            else:
                all_witness_ok = False
                errors.append(w_err)
                witness_results.append(
                    {"index": w_idx, "role": w_role, "signer_id": w_signer, "verified": False, "error": w_err}
                )

        for req_r in req_roles_norm:
            if req_r not in verified_roles:
                all_witness_ok = False
                errors.append(f"witness_signature:missing_required_role:{req_r}")

        witness_verified = all_witness_ok and (bool(w_seq) or not req_roles_norm)

    verified = len(tampered_leaves) == 0 and len(errors) == 0 and recomputed_root == expected_root
    out_ver: dict[str, Any] = {
        "schema_version": schema_ver,
        "schema": schema_ver,
        "verified": verified,
        "merkle_root": expected_root or None,
        "recomputed_merkle_root": recomputed_root,
        "tampered_leaves": tampered_leaves,
        "leaf_results": leaf_results,
        "errors": errors,
    }
    if signature_verified is not None:
        out_ver["signature_verified"] = signature_verified
    if witness_verified is not None:
        out_ver["witness_verified"] = witness_verified
        out_ver["witness_results"] = witness_results
        out_ver["verified_witness_roles"] = sorted(verified_roles)
    return out_ver

