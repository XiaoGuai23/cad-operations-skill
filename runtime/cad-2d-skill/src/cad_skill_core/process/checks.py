"""Check results pinned to drawing coordinates (``cad-process-checks/v1``).

Every finding carries a box in drawing millimetres, the involved handles and the
journal stage that produced it, so a UI can draw it on the canvas and a replay can
reveal it when its stage appears. The report also states what was checked and passed
and, explicitly, what was *not* checked, so a clean canvas is never mistaken for an
engineering approval.
"""

from __future__ import annotations

from datetime import datetime, timezone
from math import hypot
from pathlib import Path
import re
from typing import Any

import ezdxf

from cad_skill_core.revision.common import sha256_file

CHECKS_SCHEMA = "cad-process-checks/v1"

DEFAULT_CROSSING_IGNORE_LAYERS = frozenset(
    {"BORDER", "FRAME", "TITLE", "TITLEBLOCK", "TABLE", "BOM", "HATCH", "GRID", "DIM", "DIMS", "CENTER", "AXIS", "HIDDEN"}
)
ELECTRICAL_CROSSING_LAYERS = frozenset(
    {"WIRE", "WIRES", "BUS", "BUSBAR", "DC_BUS", "CONDUCTOR", "FEEDER", "SLD_WIRE", "SLD_BUS"}
)
ELECTRICAL_SLD_DOMAINS = frozenset({"electrical", "electrical_sld", "sld"})
_JUNCTION_MAX_RADIUS = 1.6
_JUNCTION_TOL = 0.8
_MAX_MARKERS_PER_KIND = 60

_DEFAULT_NOT_CHECKED: tuple[dict[str, str], ...] = (
    {
        "item": "电气/结构语义正确性",
        "reason": "只做了几何启发式检查（交叉、文字重叠、阶段完整性），没有做拓扑连通或工程计算复核。",
    },
    {
        "item": "原生 CAD 重开与可编辑性",
        "reason": "过程检查只读 DXF；原生 DWG 重开、夹点行为需运行 delivery 分级验收。",
    },
    {
        "item": "制图标准逐条符合性",
        "reason": "线宽、字体、图幅等标准条款请看评分 (rubric) 与分级验收报告。",
    },
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _is_cjk(ch: str) -> bool:
    o = ord(ch)
    return o >= 0x2E80


def _normalize_dxf_special_codes(text: str) -> str:
    """Collapse AutoCAD single-line TEXT control sequences (%%c/%%p/%%d/%%u/%%o) to displayed glyphs."""
    s = re.sub(r"%%c", "⌀", text, flags=re.IGNORECASE)
    s = re.sub(r"%%p", "±", s, flags=re.IGNORECASE)
    s = re.sub(r"%%d", "°", s, flags=re.IGNORECASE)
    s = re.sub(r"%%[ou]", "", s, flags=re.IGNORECASE)
    return s


def _text_box(ent: Any) -> list[float] | None:
    """Approximate an axis-aligned box for a single-line TEXT (rotation 0 only)."""

    if ent.dxftype() != "TEXT":
        return None
    raw_txt = str(ent.dxf.get("text", "")).strip()
    if not raw_txt:
        return None
    txt = _normalize_dxf_special_codes(raw_txt)
    if not txt:
        return None
    rot = float(ent.dxf.get("rotation", 0.0)) % 360.0
    if min(rot, 360.0 - rot) > 0.5:
        return None
    h = float(ent.dxf.get("height", 2.5) or 2.5)
    width_factor = float(ent.dxf.get("width", 1.0) or 1.0)
    w = sum((1.0 if _is_cjk(c) else 0.6) * h for c in txt) * width_factor
    halign = int(ent.dxf.get("halign", 0))
    valign = int(ent.dxf.get("valign", 0))
    try:
        _align_enum, p1, p2 = ent.get_placement()
        if halign in (3, 5) and p1 is not None and p2 is not None:
            span_w = hypot(float(p2.x) - float(p1.x), float(p2.y) - float(p1.y))
            if span_w > 1e-6:
                w = span_w
            x = 0.5 * (float(p1.x) + float(p2.x))
            y = 0.5 * (float(p1.y) + float(p2.y))
            return [x - w / 2.0, y - 0.15 * h, x + w / 2.0, y + 0.85 * h]
        anchor = p1 if p1 is not None else ent.dxf.insert
        x, y = float(anchor.x), float(anchor.y)
    except Exception:
        anchor = ent.dxf.get("align_point") if (halign != 0 or valign != 0) and ent.dxf.hasattr("align_point") else ent.dxf.insert
        x, y = float(anchor.x), float(anchor.y)
    if halign in (1, 4):
        x0 = x - w / 2.0
    elif halign == 2:
        x0 = x - w
    else:
        x0 = x
    if valign == 2 or halign == 4:
        y0 = y - h / 2.0
    elif valign == 3:
        y0 = y - h
    elif valign == 1:
        y0 = y - 0.2 * h
    else:
        y0 = y - 0.15 * h
    return [x0, y0, x0 + w, y0 + h]


def _overlap_ratio(a: list[float], b: list[float]) -> float:
    ix = min(a[2], b[2]) - max(a[0], b[0])
    iy = min(a[3], b[3]) - max(a[1], b[1])
    if ix <= 0 or iy <= 0:
        return 0.0
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    smaller = max(min(area_a, area_b), 1e-9)
    return (ix * iy) / smaller


def _axis_segments(
    msp: Any,
    ignore_layers: frozenset[str],
    *,
    only_layers: frozenset[str] | None = None,
) -> list[tuple[str, str, float, float, float, float]]:
    out: list[tuple[str, str, float, float, float, float]] = []
    for ent in msp:
        if ent.dxftype() != "LINE":
            continue
        layer = str(ent.dxf.get("layer", "0") or "0")
        lyr_up = layer.upper()
        if lyr_up in ignore_layers:
            continue
        if only_layers is not None and lyr_up not in only_layers:
            continue
        s, e = ent.dxf.start, ent.dxf.end
        out.append((str(ent.dxf.handle).upper(), layer, float(s.x), float(s.y), float(e.x), float(e.y)))
    return out


def _find_crossings(
    segments: list[tuple[str, str, float, float, float, float]],
) -> list[tuple[float, float, str, str]]:
    horiz = [s for s in segments if abs(s[3] - s[5]) < 1e-6 and abs(s[2] - s[4]) > 1e-6]
    vert = [s for s in segments if abs(s[2] - s[4]) < 1e-6 and abs(s[3] - s[5]) > 1e-6]
    found: list[tuple[float, float, str, str]] = []
    eps = 1e-6
    for hh, _hl, hx1, hy, hx2, _ in horiz:
        lo_x, hi_x = sorted((hx1, hx2))
        for vh, _vl, vx, vy1, _, vy2 in vert:
            lo_y, hi_y = sorted((vy1, vy2))
            if lo_x + eps < vx < hi_x - eps and lo_y + eps < hy < hi_y - eps:
                found.append((round(vx, 3), round(hy, 3), hh, vh))
    return found


def build_check_markers(
    dxf_path: Path | str,
    journal: dict[str, Any] | None = None,
    *,
    text_checks: dict[str, dict[str, Any]] | None = None,
    crossing_ignore_layers: frozenset[str] = DEFAULT_CROSSING_IGNORE_LAYERS,
    extra_not_checked: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Return check markers (with stage ids), passed checks and explicit not-checked items."""

    resolved = Path(dxf_path).resolve(strict=True)
    doc = ezdxf.readfile(resolved)
    msp = doc.modelspace()

    handle_stage: dict[str, str] = {}
    stage_titles: dict[str, str] = {}
    if journal:
        for st in journal.get("stages", []):
            stage_titles[st["id"]] = st.get("title", st["id"])
            for h in st.get("handles", []):
                handle_stage[str(h).upper()] = st["id"]

    def stage_of(handles: list[str]) -> str | None:
        ids = [handle_stage[h] for h in handles if h in handle_stage]
        if not ids:
            return None
        # The finding becomes visible once its latest contributing stage is drawn.
        order = {sid: i for i, sid in enumerate(stage_titles)}
        return max(ids, key=lambda sid: order.get(sid, -1))

    markers: list[dict[str, Any]] = []
    passed: list[dict[str, Any]] = []

    # 1. Structural audit
    auditor = doc.audit()
    if auditor.has_errors:
        markers.append(
            {
                "kind": "dxf_audit",
                "severity": "error",
                "message_zh": f"DXF 结构审计发现 {len(auditor.errors)} 个错误",
                "box": None,
                "handles": [],
                "stage_id": None,
            }
        )
    else:
        passed.append({"item": "DXF 结构审计", "detail": "ezdxf audit 0 错误"})

    # 2. Wire crossings without a junction dot (restricted to electrical SLD domain or electrical wire/bus layers)
    domain_norm = str((journal or {}).get("domain", "") or "").strip().lower()
    is_elec_domain = domain_norm in ELECTRICAL_SLD_DOMAINS
    cand_segments = _axis_segments(
        msp,
        crossing_ignore_layers,
        only_layers=None if is_elec_domain else ELECTRICAL_CROSSING_LAYERS,
    )
    unmarked: list[tuple[float, float, str, str]] = []
    if is_elec_domain or cand_segments:
        junctions = [
            (float(e.dxf.center.x), float(e.dxf.center.y))
            for e in msp
            if e.dxftype() == "CIRCLE" and float(e.dxf.radius) <= _JUNCTION_MAX_RADIUS
        ]
        crossings = _find_crossings(cand_segments)
        unmarked = [
            c
            for c in crossings
            if not any(abs(c[0] - jx) <= _JUNCTION_TOL and abs(c[1] - jy) <= _JUNCTION_TOL for jx, jy in junctions)
        ]
        for x, y, h1, h2 in unmarked[:_MAX_MARKERS_PER_KIND]:
            markers.append(
                {
                    "kind": "crossing_without_junction",
                    "severity": "warn",
                    "message_zh": "线路交叉处没有接点：确认是跨越还是漏画连接",
                    "box": [x - 1.5, y - 1.5, x + 1.5, y + 1.5],
                    "point": [x, y],
                    "handles": [h1, h2],
                    "stage_id": stage_of([h1, h2]),
                }
            )
        if crossings and not unmarked:
            passed.append({"item": "线路交叉", "detail": f"{len(crossings)} 处交叉均有接点"})
        elif not crossings:
            passed.append({"item": "线路交叉", "detail": "未发现无接点的正交交叉"})

    # 3. Text overlaps
    boxes: list[tuple[str, list[float], str]] = []
    for ent in msp:
        b = _text_box(ent)
        if b is not None:
            boxes.append((str(ent.dxf.handle).upper(), b, str(ent.dxf.get("text", ""))))
    overlaps = 0
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            hi, bi, ti = boxes[i]
            hj, bj, tj = boxes[j]
            if _overlap_ratio(bi, bj) > 0.15:
                overlaps += 1
                if overlaps > _MAX_MARKERS_PER_KIND:
                    continue
                markers.append(
                    {
                        "kind": "text_overlap",
                        "severity": "warn",
                        "message_zh": f"文字重叠：「{ti[:12]}」与「{tj[:12]}」",
                        "box": [
                            round(min(bi[0], bj[0]), 3),
                            round(min(bi[1], bj[1]), 3),
                            round(max(bi[2], bj[2]), 3),
                            round(max(bi[3], bj[3]), 3),
                        ],
                        "handles": [hi, hj],
                        "stage_id": stage_of([hi, hj]),
                    }
                )
    if boxes and overlaps == 0:
        passed.append({"item": "文字重叠", "detail": f"{len(boxes)} 条单行文字无重叠（按字高估算字宽）"})

    # 4. Text expectations from domain audits (no position: listed, not pinned)
    for pattern, res in (text_checks or {}).items():
        ok = bool(res.get("ok"))
        item = f"文字「{pattern}」出现 {res.get('actual')} 次（期望 {res.get('expected')}）"
        if ok:
            passed.append({"item": "数量核对", "detail": item})
        else:
            markers.append(
                {
                    "kind": "text_expectation",
                    "severity": "error",
                    "message_zh": item,
                    "box": None,
                    "handles": [],
                    "stage_id": None,
                }
            )

    # 5. Journal completeness
    if journal:
        cov = journal.get("coverage", {})
        if journal.get("inferred"):
            passed.append({"item": "步骤日志", "detail": "无生成时日志，阶段为按图层推断"})
        elif cov.get("uncovered", 0) == 0 and cov.get("dropped_handles", 0) == 0:
            passed.append(
                {"item": "步骤日志完整性", "detail": f"{cov.get('total', 0)} 个图元全部归入 {journal.get('stage_count')} 个阶段"}
            )
        else:
            markers.append(
                {
                    "kind": "journal_coverage",
                    "severity": "info",
                    "message_zh": f"步骤日志有 {cov.get('uncovered', 0)} 个图元未归入阶段",
                    "box": None,
                    "handles": [],
                    "stage_id": None,
                }
            )

    for i, m in enumerate(markers):
        m["id"] = f"m{i + 1:02d}"
        if m.get("stage_id"):
            m["stage_title"] = stage_titles.get(m["stage_id"])

    sev_counts = {"error": 0, "warn": 0, "info": 0}
    for m in markers:
        sev_counts[m["severity"]] = sev_counts.get(m["severity"], 0) + 1
    return {
        "schema": CHECKS_SCHEMA,
        "created_at": _utc_now(),
        "dxf_name": resolved.name,
        "dxf_sha256": sha256_file(resolved),
        "summary": {
            "markers": len(markers),
            "pinned": sum(1 for m in markers if m.get("box")),
            **sev_counts,
            "passed": len(passed),
            "truncated": {
                "crossing_without_junction": max(0, len(unmarked) - _MAX_MARKERS_PER_KIND),
                "text_overlap": max(0, overlaps - _MAX_MARKERS_PER_KIND),
            },
        },
        "markers": markers,
        "passed": passed,
        "not_checked": [*_DEFAULT_NOT_CHECKED, *(extra_not_checked or [])],
    }
