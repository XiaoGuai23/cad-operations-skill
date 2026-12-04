"""Electrical substation main single-line diagram (SLD) generation & audit runtime."""

from __future__ import annotations

from collections import Counter
import json
from math import hypot
from pathlib import Path
import re
from typing import Any, Sequence

import ezdxf

from cad_skill_core.fonts.style_map import build_auto_style_font_map
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.revision.preview import preview_file

from .diagram_engine import (
    SUPPORTED_BUS_TOPOLOGIES,
    BusTopology,
    Diagram,
    default_output_name,
    draw_diagram,
    entity_primitive,
    export_dxf,
    export_pdf,
    export_svg,
    normalize_bus_topology,
    stage_records_with_handles,
    validate_electrical_sld_spec,
)

_SAFE_STEM_RE = re.compile(r"^[A-Za-z0-9._\-\u4e00-\u9fff]+$")


def _validate_safe_stem(stem: str) -> str:
    cleaned = str(stem or "").strip()
    if not cleaned or cleaned in {".", ".."} or "/" in cleaned or "\\" in cleaned or not _SAFE_STEM_RE.match(cleaned):
        raise ValueError(f"invalid SLD output stem: {stem!r}")
    return cleaned


def _safe_child(parent: Path, filename: str) -> Path:
    base = parent.resolve()
    cand = (base / filename).resolve()
    cand.relative_to(base)
    return cand


def _text_value(entity: Any) -> str:
    if entity.dxftype() in {"TEXT", "ATTRIB", "ATTDEF"}:
        return str(entity.dxf.text)
    if entity.dxftype() == "MTEXT":
        return str(entity.text)
    return ""


def _line_segment(entity: Any) -> tuple[float, float, float, float] | None:
    if entity.dxftype() != "LINE":
        return None
    start = entity.dxf.start
    end = entity.dxf.end
    return float(start.x), float(start.y), float(end.x), float(end.y)


def _point_to_segment_distance(px: float, py: float, seg: tuple[float, float, float, float]) -> float:
    x1, y1, x2, y2 = seg
    dx = x2 - x1
    dy = y2 - y1
    len2 = dx * dx + dy * dy
    if len2 <= 1e-12:
        return hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / len2))
    return hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def find_axis_crossings(segments: list[tuple[float, float, float, float]]) -> list[tuple[float, float]]:
    crossings: list[tuple[float, float]] = []
    for i, (x1, y1, x2, y2) in enumerate(segments):
        h1 = abs(y1 - y2) < 1e-6
        v1 = abs(x1 - x2) < 1e-6
        if not (h1 or v1):
            continue
        for x3, y3, x4, y4 in segments[i + 1 :]:
            h2 = abs(y3 - y4) < 1e-6
            v2 = abs(x3 - x4) < 1e-6
            if not (h2 or v2) or h1 == h2:
                continue
            if h1:
                hx1, hx2 = sorted([x1, x2])
                vy1, vy2 = sorted([y3, y4])
                vx = x3
                hy = y1
            else:
                hx1, hx2 = sorted([x3, x4])
                vy1, vy2 = sorted([y1, y2])
                vx = x1
                hy = y3
            if hx1 < vx < hx2 and vy1 < hy < vy2:
                crossings.append((round(vx, 3), round(hy, 3)))
    return crossings


def parse_sld_expectation(raw: str) -> tuple[str, int]:
    if "=" not in raw:
        raise ValueError(f"expectation must be PATTERN=COUNT, got {raw!r}")
    pattern, count = raw.rsplit("=", 1)
    pattern = pattern.strip()
    if not pattern:
        raise ValueError("empty text pattern in expectation")
    try:
        expected = int(count)
    except ValueError as exc:
        raise ValueError(f"COUNT must be an integer in {raw!r}") from exc
    return pattern, expected


def audit_electrical_sld(
    path: Path | str,
    expectations: Sequence[tuple[str, int]] = (),
    crossing_limit: int = 40,
    *,
    labels_only: bool = False,
) -> dict[str, Any]:
    """Audit an electrical SLD DXF, reporting label counts, equipment geometry, and bus connectivity separately."""
    dxf_path = Path(path).expanduser().resolve(strict=True)
    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()
    entities = list(msp)
    type_counts = Counter(e.dxftype() for e in entities)
    layer_counts = Counter(str(getattr(e.dxf, "layer", "0")) for e in entities)
    texts = [_text_value(e) for e in entities if _text_value(e)]
    segments = [seg for e in entities if (seg := _line_segment(e)) is not None]
    crossings = find_axis_crossings(segments)

    label_checks = {
        pattern: {
            "expected": expected,
            "actual": sum(pattern in text for text in texts),
            "ok": sum(pattern in text for text in texts) == expected,
        }
        for pattern, expected in expectations
    }
    failed_labels = [k for k, v in label_checks.items() if not v["ok"]]
    labels_ok = len(failed_labels) == 0

    equip_entities = [e for e in entities if str(getattr(e.dxf, "layer", "")).upper() == "EQUIP"]
    bus_entities = [e for e in entities if str(getattr(e.dxf, "layer", "")).upper() == "BUS"]
    wire_entities = [e for e in entities if str(getattr(e.dxf, "layer", "")).upper() == "WIRE"]

    equip_entity_count = len(equip_entities)
    bus_entity_count = len(bus_entities)
    wire_entity_count = len(wire_entities)
    equip_circle_count = sum(1 for e in equip_entities if e.dxftype() == "CIRCLE")
    equip_line_count = sum(1 for e in equip_entities if e.dxftype() in {"LINE", "LWPOLYLINE", "ARC"})

    expected_xfmr_count = sum(
        exp_n for pat, exp_n in expectations if ("主变" in pat or "transformer" in pat.lower())
    )
    # Each main transformer symbol draws >= 2 overlapping winding circles on EQUIP
    min_expected_equip_circles = max(1 if expected_xfmr_count == 0 else 2 * expected_xfmr_count, 0)

    bus_segs = [seg for e in bus_entities if (seg := _line_segment(e)) is not None]
    wire_segs = [seg for e in wire_entities if (seg := _line_segment(e)) is not None]
    bus_tap_count = 0
    for wx1, wy1, wx2, wy2 in wire_segs:
        if any(_point_to_segment_distance(wx1, wy1, bseg) <= 1.0 for bseg in bus_segs) or any(
            _point_to_segment_distance(wx2, wy2, bseg) <= 1.0 for bseg in bus_segs
        ):
            bus_tap_count += 1
    direct_bus_crossings = find_axis_crossings(bus_segs)

    if labels_only:
        equipment_checks: dict[str, Any] = {
            "verified": False,
            "passed": None,
            "equip_entity_count": equip_entity_count,
            "equip_circle_count": equip_circle_count,
            "equip_line_count": equip_line_count,
            "bus_entity_count": bus_entity_count,
            "wire_entity_count": wire_entity_count,
            "note_zh": "仅请求文字标签计数，未核验 EQUIP 设备图元。",
        }
        connectivity_checks: dict[str, Any] = {
            "verified": False,
            "passed": None,
            "bus_segment_count": len(bus_segs),
            "wire_segment_count": len(wire_segs),
            "bus_tap_count": bus_tap_count,
            "direct_bus_crossings_count": len(direct_bus_crossings),
            "covered_checks": [],
            "note_zh": "仅请求文字标签计数，未核验母线与间隔连接。",
        }
        verification_scope = "labels_only"
        if labels_ok:
            status = "labels_passed_equipment_unverified"
            summary_zh = "标签通过、设备未核验"
        else:
            status = "failed"
            summary_zh = f"标签计数未通过：{', '.join(failed_labels)}"
    else:
        equip_issues: list[str] = []
        if equip_entity_count == 0:
            equip_issues.append("missing_equip_entities")
        if bus_entity_count == 0:
            equip_issues.append("missing_bus_entities")
        if wire_entity_count == 0:
            equip_issues.append("missing_wire_entities")
        if expected_xfmr_count > 0 and equip_circle_count < min_expected_equip_circles:
            equip_issues.append(
                f"insufficient_transformer_winding_circles({equip_circle_count}<{min_expected_equip_circles})"
            )
        equip_ok = len(equip_issues) == 0

        conn_issues: list[str] = []
        if len(bus_segs) == 0:
            conn_issues.append("no_busbar_segments")
        if bus_tap_count == 0:
            conn_issues.append("no_wire_taps_on_busbar")
        if len(direct_bus_crossings) > 0:
            conn_issues.append(f"direct_bus_to_bus_crossings({len(direct_bus_crossings)})")
        conn_ok = len(conn_issues) == 0

        equipment_checks = {
            "verified": True,
            "passed": equip_ok,
            "equip_entity_count": equip_entity_count,
            "equip_circle_count": equip_circle_count,
            "equip_line_count": equip_line_count,
            "bus_entity_count": bus_entity_count,
            "wire_entity_count": wire_entity_count,
            "issues": equip_issues,
        }
        connectivity_checks = {
            "verified": True,
            "passed": conn_ok,
            "bus_segment_count": len(bus_segs),
            "wire_segment_count": len(wire_segs),
            "bus_tap_count": bus_tap_count,
            "direct_bus_crossings_count": len(direct_bus_crossings),
            "covered_checks": [
                "busbar_segments_present",
                "bay_wire_to_busbar_tap_landing",
                "no_direct_bus_to_bus_cross_short",
            ],
            "issues": conn_issues,
        }
        verification_scope = "labels_equipment_and_connectivity"
        if labels_ok and equip_ok and conn_ok:
            status = "passed"
            summary_zh = (
                f"标签计数通过，设备图元核验通过（EQUIP={equip_entity_count}），"
                f"母线连接检查通过（母线={len(bus_segs)}，间隔接入点={bus_tap_count}）。"
            )
        else:
            status = "failed"
            fail_parts: list[str] = []
            if not labels_ok:
                fail_parts.append(f"标签不匹配({', '.join(failed_labels)})")
            if not equip_ok:
                fail_parts.append(f"设备图元缺失或不足({', '.join(equip_issues)})")
            if not conn_ok:
                fail_parts.append(f"母线连接异常({', '.join(conn_issues)})")
            summary_zh = "电气主接线审计未通过：" + "；".join(fail_parts)

    return {
        "path": str(dxf_path),
        "status": status,
        "verification_scope": verification_scope,
        "summary_zh": summary_zh,
        "entity_count": len(entities),
        "type_counts": dict(sorted(type_counts.items())),
        "layer_counts": dict(sorted(layer_counts.items())),
        "text_count": len(texts),
        "label_checks": label_checks,
        "text_checks": label_checks,
        "failed_expectations": failed_labels,
        "equipment_checks": equipment_checks,
        "connectivity_checks": connectivity_checks,
        "axis_crossings_count": len(crossings),
        "axis_crossings_sample": crossings[:crossing_limit],
    }


def generate_electrical_sld_bundle(
    spec: dict[str, Any],
    output_dir: Path,
    *,
    stem: str = "electrical_sld",
    expect_text: list[tuple[str, int]] | None = None,
    render_lock=None,
) -> dict[str, Any]:
    """Generate electrical SLD DXF/SVG/PDF + PNG preview + SLD audit report."""
    from cad_skill_core.process import (
        CHECKS_SUFFIX,
        JOURNAL_SUFFIX,
        build_check_markers,
        build_process_journal,
        emit_progress,
        emit_stage_event,
        write_json_atomic,
    )
    from cad_skill_core.process.progress import has_stage_sink

    validate_electrical_sld_spec(spec)
    clean_stem = _validate_safe_stem(stem)
    out_root = Path(output_dir).expanduser().resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    stream_primitives = has_stage_sink()
    layer_names = ["BORDER", "BUS", "WIRE", "EQUIP", "TEXT", "TITLE"]

    def _on_stage(diag: Diagram, rec: dict[str, Any]) -> None:
        emit_progress(rec["index"] + 1, None, f"第 {rec['index'] + 1} 步：{rec['title']}")
        if not stream_primitives:
            return
        event: dict[str, Any] = {
            "type": "stage",
            "live": True,
            "index": rec["index"],
            "id": f"s{rec['index'] + 1:02d}",
            "key": rec["key"],
            "title": rec["title"],
            "group": rec["group"],
            "basis": rec["basis"],
            "elapsed_ms": rec["elapsed_ms"],
            "entity_count": rec["end"] - rec["start"],
            "sheet_bounds": [0.0, 0.0, diag.width, diag.height],
            "layers": layer_names,
            "primitives": [
                entity_primitive(diag.entities[i], f"~{i}")
                for i in range(rec["start"], rec["end"])
            ],
        }
        emit_stage_event(event)

    diagram = draw_diagram(spec, stage_listener=_on_stage)
    dxf_path = _safe_child(out_root, f"{clean_stem}.dxf")
    svg_path = _safe_child(out_root, f"{clean_stem}.svg")
    pdf_path = _safe_child(out_root, f"{clean_stem}.pdf")

    handles = export_dxf(diagram, dxf_path)
    export_svg(diagram, svg_path)
    export_pdf(diagram, pdf_path)

    journal = build_process_journal(
        dxf_path,
        stage_records_with_handles(diagram, handles),
        domain="electrical_sld",
        generator="cad_skill_core.electrical.sld",
        meta={"sheet_bounds": [0.0, 0.0, diagram.width, diagram.height]},
    )
    journal_path = _safe_child(out_root, f"{clean_stem}{JOURNAL_SUFFIX}")
    write_json_atomic(journal, journal_path)

    preview_dir = out_root / "preview"
    font_map = build_auto_style_font_map(dxf_path)
    if render_lock is not None:
        with render_lock:
            prev = preview_file(dxf_path, preview_dir, font_map=font_map)
    else:
        prev = preview_file(dxf_path, preview_dir, font_map=font_map)
    png_src = preview_dir / prev["images"][0]
    png_path = _safe_child(out_root, f"{clean_stem}.png")
    png_path.write_bytes(png_src.read_bytes())

    audit_report = audit_electrical_sld(dxf_path, expect_text or [], 40, labels_only=False)
    reopened = ezdxf.readfile(dxf_path)
    ez_audit = reopened.audit()
    failed_expectations = list(audit_report["failed_expectations"])
    status = "passed" if (not ez_audit.has_errors and audit_report["status"] == "passed") else "failed"

    audit_json_path = out_root / "audit.json"
    audit_payload = {
        "domain": "electrical_sld",
        "status": status,
        "ezdxf_audit_errors": len(ez_audit.errors),
        "failed_text_expectations": failed_expectations,
        "sld_audit": audit_report,
    }
    audit_json_path.write_text(json.dumps(audit_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    checks = build_check_markers(
        dxf_path,
        journal,
        text_checks=audit_report.get("label_checks"),
        extra_not_checked=[
            {
                "item": "主接线拓扑方案选型合理性与短路动热稳定校验",
                "reason": "本模块核验受控拓扑枚举（单母线/单母分段/双母线）、标签数量、EQUIP 设备图元及母线接入点；接线方案选型与继保短路整定需设计人复核。",
            }
        ],
    )
    checks_path = _safe_child(out_root, f"{clean_stem}{CHECKS_SUFFIX}")
    write_json_atomic(checks, checks_path)

    artifacts = [
        {
            "name": p.name,
            "path": str(p.resolve()),
            "size": p.stat().st_size,
            "sha256": sha256_file(p),
        }
        for p in (dxf_path, svg_path, pdf_path, png_path, audit_json_path, journal_path, checks_path)
    ]
    error_cnt = (
        len(ez_audit.errors)
        + len(failed_expectations)
        + len(audit_report["equipment_checks"].get("issues", []))
        + len(audit_report["connectivity_checks"].get("issues", []))
    )
    return {
        "status": status,
        "artifacts": artifacts,
        "preview_png_path": png_path,
        "sld_audit": audit_report,
        "audit_summary": {
            "errors": error_cnt,
            "entity_count": audit_report["entity_count"],
            "equip_entity_count": audit_report["equipment_checks"]["equip_entity_count"],
            "bus_tap_count": audit_report["connectivity_checks"]["bus_tap_count"],
            "axis_crossings_count": audit_report["axis_crossings_count"],
        },
        "process": {
            "journal_artifact": journal_path.name,
            "checks_artifact": checks_path.name,
            "stage_count": journal["stage_count"],
            "coverage": journal["coverage"],
            "inferred": False,
            "checks_summary": checks["summary"],
            "stage_titles": [st["title"] for st in journal["stages"]],
        },
    }


__all__ = [
    "BusTopology",
    "Diagram",
    "SUPPORTED_BUS_TOPOLOGIES",
    "audit_electrical_sld",
    "default_output_name",
    "draw_diagram",
    "entity_primitive",
    "export_dxf",
    "export_pdf",
    "export_svg",
    "find_axis_crossings",
    "generate_electrical_sld_bundle",
    "normalize_bus_topology",
    "parse_sld_expectation",
    "stage_records_with_handles",
    "validate_electrical_sld_spec",
]
