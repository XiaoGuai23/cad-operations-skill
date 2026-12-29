"""Replay applicable engineering audits on the reviewed drawing, never a sidecar verdict."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import re
import unicodedata

from ..reference_review import plot_filter
from .workflow import issue, verdict


def _selected(doc, raw, params):
    # Require a specific type or a recognizable drawing vocabulary. A discipline
    # such as "electrical" on its own includes other drawings (e.g. secondary).
    project = raw.get("project") or {}
    kinds = {str(x).lower().strip() for data in (project, raw, params)
             for x in (data.get("discipline"), data.get("drawing_type"))}
    layers = {e.dxf.layer.upper() for e in doc.modelspace()}
    selected = []
    if (kinds & {"pid", "p&id", "process_pid"} or params.get("verify_pid_netlist") is True
            or raw.get("verify_pid_netlist") is True):
        selected.append("pid")
    elif "EQUIP" in layers or "PIPE" in layers:
        # A valve-vault detail also has pipes. Recognize a process drawing
        # from a title and equipment or from its tagged equipment network.
        tagged = sum(any(a.dxf.tag.upper() == "TAG" and a.dxf.text.strip() for a in e.attribs)
                     for e in doc.modelspace().query("INSERT") if e.dxf.layer.upper() == "EQUIP")
        has_title = any(e.dxf.layer.upper() in {"TEXT", "TITLE", "图名", "文字"}
                        and re.search(r"(?:工艺流程图|管道及仪表流程图|P&ID)$", e.plain_text().strip(), re.I)
                        for e in doc.modelspace().query("TEXT MTEXT"))
        if (has_title and (tagged or "PIPE" in layers)) or (tagged >= 2 and "PIPE" in layers):
            selected.append("pid")
    if (kinds & {"sld", "electrical_sld", "电气主接线图"} or {"BUS", "WIRE", "EQUIP"} <= layers
            or any(d.get("voltage_levels") or d.get("expected_topology") for d in (raw, params))):
        selected.append("electrical_sld")
    if (kinds & {"hvac_heating", "heating_plan"} or
            ("HVAC-TEXT" in layers and layers & {"HVAC-PIPE-SUPP", "HVAC-PIPE-RETN", "HVAC-RADIATOR"})):
        selected.append("hvac")
    if kinds & {"wwtp_hydraulic", "wwtp_hydraulics"} or {"TANK_OUTLINE", "ELEV_MARK", "WATER_LINE"} <= layers:
        selected.append("wwtp_hydraulics")
    return selected


def _print_copy(doc, *, copy_required):
    # Hidden conductors must not complete a circuit. The HVAC auditor also
    # calls ezdxf.audit(), which can repair its argument. Keep the original
    # intact for independent checks and the read-only inspection cache.
    printable = plot_filter(doc)
    remove = [e.dxf.handle for e in doc.modelspace() if not printable(e)]
    if copy_required or remove:
        doc = deepcopy(doc)
        model = doc.modelspace()
        for handle in remove:
            model.delete_entity(doc.entitydb[handle])
    return doc


def _issues(report):
    result = {}
    for row in report["issues"]:
        code = row["code"]
        severity = row.get("severity", "error")
        if severity == "warning":
            continue
        message = row.get("message_zh") or row.get("message") or code
        result.setdefault(code, issue(code, message, "error" if severity == "error" else "pending"))
    return list(result.values())


def _pid(doc):
    from ..process.netlist import verify_pid_netlist

    report = verify_pid_netlist(doc)
    counts = report.get("recognized_counts") or {}
    errors = _issues(report) if report.get("issues") else []
    if not errors and (report.get("status") != "passed" or report.get("verified") is not True
                       or not counts.get("pipe_line_count") or not counts.get("network_count")):
        errors.append(issue("PID_NETWORK_UNVERIFIED", "未核实工艺管线及连通管网，须确认设备连接和位号", "pending"))
    return {"recognized_counts": counts}, errors


def _hvac(target, doc):
    from ..hvac.auditor import audit_single_hvac_dxf, extract_dxf_claimed_floors

    titles = [{"text": e.plain_text()} for e in doc.modelspace().query('TEXT MTEXT[layer=="HVAC-TEXT"]')
              if "平面图" in e.plain_text()]
    floors = extract_dxf_claimed_floors(titles)["title_floors"]
    role = "plan_1f" if floors == [1] else "auto"
    report = audit_single_hvac_dxf(target, doc=doc, sheet_role=role)
    errors = _issues(report)
    if report["passed"] is not True and not errors:
        errors.append(issue("HVAC_UNVERIFIED", "供暖图专业检查尚未完成", "pending"))
    return {"sheet_role": report["sheet_role"], "geometry_counts": report["geometry_counts"]}, errors


def _split_labels(doc):
    """Locate paired section captions in the SLD exporter's horizontal bus bands."""
    sections = {}
    for text in doc.modelspace().query("TEXT MTEXT"):
        value = unicodedata.normalize("NFKC", text.plain_text()).strip()
        match = re.fullmatch(r"(.+?)\s*\((II?)段\)", value)
        if match:
            key = (match[1], round(text.dxf.insert.y, 3))
            sections.setdefault(key, set()).add(match[2])
    return [y for (_, y), tags in sections.items() if tags == {"I", "II"}]


def _sld(doc, raw, params):
    from ..electrical.sld import audit_electrical_sld

    topology = params.get("expected_topology", raw.get("expected_topology"))
    count = params.get("expected_transformer_count", raw.get("expected_transformer_count"))
    levels = params.get("voltage_levels", raw.get("voltage_levels"))
    if levels:
        if topology is None:
            topology = [lvl.get("bus_topology") or lvl.get("bus") for lvl in levels]
        if count is None and all(isinstance(lvl.get("transformers"), list) for lvl in levels):
            count = sum(len(lvl["transformers"]) for lvl in levels)
    report = audit_electrical_sld(doc, expected_topology=topology, expected_transformer_count=count)
    bands = report["connectivity_checks"]["bus_band_counts"]
    errors = []
    if report["status"] != "passed":
        for code in dict.fromkeys(str(e).partition("(")[0] for e in report["errors"]):
            errors.append(issue(code, report["summary_zh"]))
        if not errors:
            errors.append(issue("SLD_UNVERIFIED", "主接线图专业检查未通过"))
    # Inner/outer bridge sheets use these paired captions too. Both bridges
    # and sectionalized buses need a real breaker path, without inferring
    # which bridge arrangement or transformer count the designer specified.
    for y in _split_labels(doc):
        matching = [band for band in bands if abs(y - band["band_y_mm"] - 4.2) < 0.01]
        if len(matching) == 1:
            band = matching[0]
            if (band["parallel_bar_count"] == 1 and
                    (band["section_count"] < 2 or not band["bridge_tie_breaker_count"])):
                if not any(i["code"] == "TOPOLOGY_MISMATCH" for i in errors):
                    errors.append(issue("TOPOLOGY_MISMATCH", "已标明 I、II 段的母线未检出完整的分段或桥联断路器通路"))
    return {"bus_band_count": len(bands), "declared_topology": topology}, errors


def _one(items):
    result, = items
    return result


def _hydraulic(doc):
    """Read the WWTP export's basin, water mark and pipe geometry in drawing order."""
    from ..environmental.wwtp_drawings import audit_wwtp_hydraulics

    model = doc.modelspace()
    tanks = sorted((min(e.vertices()), max(e.vertices())) for e in
                   model.query('LWPOLYLINE[layer=="TANK_OUTLINE"]') if e.closed and len(e) == 8)
    labels = [(e.dxf.insert.x, e.dxf.insert.y, e.plain_text().strip()) for e in model.query("TEXT MTEXT")]
    marks = [e[0][:2] for e in model.query('LWPOLYLINE[layer=="ELEV_MARK"]') if e.closed]
    lines = list(model.query('LINE[layer=="WATER_LINE"]'))
    lifts = list(model.query('LWPOLYLINE[layer=="WATER_LINE"]'))
    symbols = list(model.query('CIRCLE[layer=="WATER_LINE"]'))
    if not tanks:
        raise ValueError("No basin sections")

    def level(x1, x2, y=None):
        mx, my = _one((x, h) for x, h in marks if x1 < x < x2 and (y is None or abs(h-y) < 0.01))
        text = _one(v for x, h, v in labels if abs(x-mx-1.9) < 0.01 and abs(h-my-3.3) < 0.01)
        return float(text.replace("±", ""))

    units, surfaces = [], []
    for idx, ((left, _), (right, top)) in enumerate(tanks):
        height = _one(e.dxf.start.y for e in lines if left < e.dxf.start.x < e.dxf.end.x < right
                      and abs(e.dxf.start.y - e.dxf.end.y) < 0.01)
        surfaces.append(height)
        title = _one(v for x, y, v in labels if abs(x-left) < 0.01 and abs(y-top-7.2) < 0.01)
        bottom = _one(v for x, _, v in labels if left < x < right and v.startswith("池底 "))
        units.append({"id": str(idx+1), "name": title, "water_level_m": level(left, right, height),
                      "bottom_level_m": float(bottom[3:].removesuffix("m"))})

    errors = []
    for i in range(len(tanks)-1):
        left, right = tanks[i][1][0], tanks[i+1][0][0]
        start, end = surfaces[i:i+2]
        direct = any(abs(e.dxf.start.x-left) < 0.01 and abs(e.dxf.end.x-right) < 0.01 and
                     abs(e.dxf.start.y-start) < 0.01 and abs(e.dxf.end.y-end) < 0.01 for e in lines)
        pump = any(abs(e[0][0]-left) < 0.01 and abs(e[-1][0]-right) < 0.01 and abs(e[-1][1]-end) < 0.01
                   for e in lifts if len(e) == 4) and any(left < e.dxf.center.x < right for e in symbols)
        if direct == pump:
            raise ValueError("Ambiguous hydraulic connection")
        units[i]["lift_pump"] = pump
        if direct and end >= start:
            errors.append(issue("HYDRAULIC_BACKFLOW_ERROR", "图中重力流段的实际水位线未向下游下降"))
        if pump and end <= start:
            errors.append(issue("INVALID_PUMP_LIFT_HEAD", "图中泵站出水位未升高"))
    report = audit_wwtp_hydraulics({"units": units, "ground_elevation_m": level(-float("inf"), tanks[0][0][0]),
                                    "receiving_flood_level_m": level(tanks[-1][1][0], float("inf"))})
    # Keep the auditor's detailed unit names where the printed levels and
    # independently measured water lines identify the same fault.
    details = _issues(report)
    errors = details + [e for e in errors if not any(row["code"] == e["code"] for row in details)]
    if any("动态工况待建模复核" in v or "管底优化未通过" in v or
           ("稳态校核" in v and "FAILED" in v) for _, _, v in labels):
        errors.append(issue("HYDRAULIC_REVIEW_PENDING", "水力图上有未完成或未通过的复核项", "pending"))
    return {"unit_count": len(units), "gravity_head_loss_m": report["total_gravity_head_loss_m"]}, errors


def review_disciplines(target: Path, doc, raw: dict) -> tuple[dict, list[dict]]:
    """Run all applicable checks on the same in-memory drawing. Never open generator.json."""
    params = (raw.get("geometry") or {}).get("parameters") or {}
    selected = _selected(doc, raw, params)
    if not selected:
        return {}, []
    checks = {"pid": _pid, "hvac": lambda d: _hvac(target, d),
              "electrical_sld": lambda d: _sld(d, raw, params), "wwtp_hydraulics": _hydraulic}
    results, issues = {}, []
    for name in selected:
        try:
            summary, errors = checks[name](_print_copy(doc, copy_required=name == "hvac"))
        except Exception as exc:
            summary = {}
            errors = [issue("DISCIPLINE_UNVERIFIED", f"专业检查 {name} 无法核实图中数据 ({type(exc).__name__})", "pending")]
        results[name] = {**summary, "status": verdict(errors), "codes": list(dict.fromkeys(e["code"] for e in errors))}
        issues.extend(errors)
    return results, issues
