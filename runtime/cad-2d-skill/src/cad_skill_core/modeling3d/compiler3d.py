"""Conversational natural-language & document compiler for 3D Model3DSpec."""

from __future__ import annotations

from collections.abc import Sequence
import hashlib
from pathlib import Path
import re
from typing import Any, Literal

from cad_skill_core.documents.extract import extract_sources
from cad_skill_core.documents.models import SourceFragment
from cad_skill_core.documents.spec_compiler import (
    _BOLT_PATTERN_RE,
    _CONV_HOLES_RE,
    _CONV_SHAFT_STEP_RE,
    _CONV_SLOT_PAIR_RE,
    _HOLE_KV_PATTERN_RE,
    _INLINE_MATERIAL_RE,
    _MOUNTING_HOLE_MENTION_RE,
    _NUMBER_TOL_RE,
    _PARAM_PATTERNS,
    _REV_BCD_RE,
    _SHAFT_STEP_RE,
    _build_preflight_summary,
)

from .models import Model3DSpec

Part3DFamily = Literal[
    "auto",
    "flange_3d",
    "stepped_shaft_3d",
    "slotted_bracket_3d",
    "spur_gear_3d",
    "bearing_cap_3d",
    "ribbed_bracket_3d",
    "cylinder",
    "box",
]


def compile_model3d_from_text(
    text: str,
    *,
    part_family: Part3DFamily = "auto",
) -> Model3DSpec:
    """Compile a conversational Chinese/English brief or Markdown text into a Model3DSpec."""

    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise ValueError("cannot compile Model3DSpec from empty text")
    fragments = [
        SourceFragment(
            id=hashlib.sha256(f"inline:{idx}:{ln}".encode("utf-8")).hexdigest()[:16],
            file="inline-brief.md",
            media_type="text/markdown",
            locator=f"line {idx}",
            text=ln,
            confidence=1.0,
        )
        for idx, ln in enumerate(lines, start=1)
    ]
    return compile_model3d_from_fragments(fragments, part_family=part_family)


def compile_model3d_from_files(
    paths: Sequence[Path],
    *,
    part_family: Part3DFamily = "auto",
) -> Model3DSpec:
    """Extract fragments from .md/.txt/.csv/.docx/.pdf files and compile into a Model3DSpec."""

    fragments = extract_sources(paths)
    return compile_model3d_from_fragments(fragments, part_family=part_family)


def compile_model3d_from_fragments(
    fragments: Sequence[SourceFragment],
    *,
    part_family: Part3DFamily = "auto",
) -> Model3DSpec:
    if not fragments:
        raise ValueError("cannot compile Model3DSpec from empty fragments")

    provenance: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for frag in fragments:
        fid = frag.id[:16]
        if fid not in seen_ids:
            seen_ids.add(fid)
            provenance.append(
                {
                    "id": fid,
                    "file": Path(frag.file).name,
                    "locator": frag.locator,
                    "confidence": frag.confidence,
                }
            )

    primary_sid = provenance[0]["id"]
    all_text = "\n".join(f.text for f in fragments)

    project_name: str | None = None
    drawing_no: str | None = None
    material_text: str | None = None
    material_sid: str = primary_sid
    notes: list[dict[str, str]] = []
    params: dict[str, float] = {}
    shaft_steps: list[tuple[float, float]] = []
    missing: list[str] = []
    conflicts: list[str] = []
    assumptions: list[str] = []

    for frag in fragments:
        sid = frag.id[:16]
        line = frag.text.strip()
        if not line:
            continue

        if line.startswith("#") and project_name is None:
            project_name = line.lstrip("#").strip() or None
        m_title = re.search(r"^(?:项目名称|图名|零件名称|名称|title)\s*[:：|]\s*(.+)$", line, re.IGNORECASE)
        if m_title and project_name is None:
            project_name = m_title.group(1).split("|")[0].strip() or None

        m_dno = re.search(r"(?:图号|drawing\s*(?:no|number))\s*[:：|]\s*([A-Za-z0-9_.-]+)", line, re.IGNORECASE)
        if m_dno and drawing_no is None:
            drawing_no = m_dno.group(1).strip()

        m_mat = re.search(r"^(?:材料|材质|material)\s*[:：|]\s*(.+)$", line, re.IGNORECASE)
        if m_mat and material_text is None:
            material_text = m_mat.group(1).split("|")[0].strip().rstrip("。；;")
            material_sid = sid
        elif material_text is None:
            m_inl = _INLINE_MATERIAL_RE.search(line)
            if m_inl:
                material_text = m_inl.group(1)
                material_sid = sid

        if re.search(r"^(?:技术要求|注\s*[:：]|note\s*[:：])", line, re.IGNORECASE):
            cleaned = re.sub(r"^(?:技术要求\s*[:：]?\s*)", "", line).strip()
            if cleaned:
                notes.append({"text": cleaned, "source_id": sid})

        for m_b in _BOLT_PATTERN_RE.finditer(line):
            params.setdefault("hole_count", float(m_b.group("count")))
            params.setdefault("hole_diameter", float(m_b.group("dia")))

        for m_hkv in _HOLE_KV_PATTERN_RE.finditer(line):
            params.setdefault("hole_count", float(m_hkv.group("count")))
            params.setdefault("hole_diameter", float(m_hkv.group("dia")))

        for m_ch in _CONV_HOLES_RE.finditer(line):
            params.setdefault("hole_count", float(m_ch.group("count")))
            params.setdefault("hole_diameter", float(m_ch.group("dia")))

        for m_rbcd in _REV_BCD_RE.finditer(line):
            params.setdefault("bolt_circle_diameter", float(m_rbcd.group("val")))

        for m_slp in _CONV_SLOT_PAIR_RE.finditer(line):
            params.setdefault("slot_length", float(m_slp.group("slen")))
            params.setdefault("slot_width", float(m_slp.group("swid")))

        step_spans: list[tuple[int, int]] = []
        for m_s in _SHAFT_STEP_RE.finditer(line):
            shaft_steps.append((float(m_s.group("len")), float(m_s.group("dia"))))
            step_spans.append(m_s.span())
        for m_cs in _CONV_SHAFT_STEP_RE.finditer(line):
            sp = m_cs.span()
            if not any(not (sp[1] <= a or sp[0] >= b) for a, b in step_spans):
                shaft_steps.append((float(m_cs.group("len")), float(m_cs.group("dia"))))
                step_spans.append(sp)

        claimed_spans: list[tuple[int, int]] = []
        for pname, pat in _PARAM_PATTERNS:
            for match in pat.finditer(line):
                if step_spans and pname in {"width", "height"}:
                    continue
                nm = _NUMBER_TOL_RE.match(line[match.end() :])
                if nm:
                    abs_sp = (match.end() + nm.start(), match.end() + nm.end())
                    if any(not (abs_sp[1] <= a or abs_sp[0] >= b) for a, b in claimed_spans):
                        continue
                    claimed_spans.append(abs_sp)
                    val = float(nm.group("val"))
                    if pname in params and abs(params[pname] - val) > 1e-6:
                        conflicts.append(f"3D parameter '{pname}' conflict: {params[pname]:g} vs {val:g}")
                    else:
                        params[pname] = val

    # Infer 3D body kind
    fam = part_family
    if fam == "auto":
        if "module_mm" in params or "teeth" in params or re.search(r"齿轮|spur\s*gear|圆柱齿轮", all_text, re.IGNORECASE):
            fam = "spur_gear_3d"
        elif "spigot_diameter" in params or re.search(r"轴承(?:透|闷|端)?盖|端盖|bearing\s*cap", all_text, re.IGNORECASE):
            fam = "bearing_cap_3d"
        elif "rib_thickness" in params or re.search(r"加强筋|肋板|直角支座|L型支座|ribbed\s*bracket", all_text, re.IGNORECASE):
            fam = "ribbed_bracket_3d"
        elif shaft_steps or re.search(r"阶梯轴|传动轴|stepped\s*shaft", all_text, re.IGNORECASE):
            fam = "stepped_shaft_3d"
        elif any(k in params for k in ("slot_length", "slot_width")) or re.search(r"腰形槽|支架", all_text):
            fam = "slotted_bracket_3d"
        elif (
            any(k in params for k in ("bolt_circle_diameter", "hub_diameter", "hub_height"))
            or re.search(r"法兰|flange", all_text, re.IGNORECASE)
        ):
            fam = "flange_3d"
        elif "outer_diameter" in params:
            fam = "cylinder"
        else:
            fam = "box"

    default_titles = {
        "flange_3d": "三维连接法兰",
        "stepped_shaft_3d": "三维阶梯传动轴",
        "slotted_bracket_3d": "三维腰形槽安装板",
        "spur_gear_3d": "三维直齿圆柱齿轮",
        "bearing_cap_3d": "三维减速器轴承透盖",
        "ribbed_bracket_3d": "三维带加强筋L型支座",
        "cylinder": "三维轴套零件",
        "box": "三维矩形基座",
    }
    if project_name is None:
        project_name = default_titles[fam]
    if drawing_no is None:
        drawing_no = "CAD3D-AUTO-01"

    body_dict: dict[str, Any]
    if fam == "flange_3d":
        if "outer_diameter" not in params:
            missing.append("missing outer_diameter for flange_3d")
        od = params.get("outer_diameter", 140.0)
        bore = params.get("bore_diameter", 0.0)
        th = params.get("thickness", 20.0)
        if "thickness" not in params:
            assumptions.append("flange thickness defaulted to 20 mm")
        hc = int(round(params.get("hole_count", 0.0)))
        bcd = params.get("bolt_circle_diameter")
        hd = params.get("hole_diameter")
        mentions_holes = bool(_MOUNTING_HOLE_MENTION_RE.search(all_text)) or bcd is not None or hd is not None
        if mentions_holes and hc <= 0:
            missing.append("missing or unparsed mounting hole_count despite bolt/mounting hole description")
        if (hc > 0 or mentions_holes) and (bcd is None or hd is None):
            missing.append("missing bolt_circle_diameter or hole_diameter for flange bolt holes")
            hc = 0
        hub_h = params.get("hub_height", 0.0)
        hub_d = params.get("hub_diameter")
        if hub_h > 0 and hub_d is None:
            missing.append("missing hub_diameter when hub_height > 0")
            hub_h = 0.0
        body_dict = {
            "kind": "flange_3d",
            "outer_diameter": od,
            "bore_diameter": bore,
            "thickness": th,
            "hub_diameter": hub_d,
            "hub_height": hub_h,
            "bolt_circle_diameter": bcd,
            "hole_diameter": hd,
            "hole_count": hc,
            "source_id": primary_sid,
        }
    elif fam == "stepped_shaft_3d":
        if not shaft_steps:
            missing.append("missing shaft steps (e.g. 第一段直径25长30，第二段40长50)")
            shaft_steps = [(30.0, 24.0), (45.0, 38.0)]
        body_dict = {
            "kind": "stepped_shaft_3d",
            "steps": [list(s) for s in shaft_steps],
            "bore_diameter": params.get("bore_diameter", 0.0),
            "source_id": primary_sid,
        }
    elif fam == "slotted_bracket_3d":
        for req_k in ("width", "height", "slot_length", "slot_width"):
            if req_k not in params:
                missing.append(f"missing {req_k} for slotted_bracket_3d")
        hc_val = int(round(params.get("hole_count", 0.0)))
        hd_val = params.get("hole_diameter") if ("hole_diameter" in params and hc_val in {0, 4}) else None
        body_dict = {
            "kind": "slotted_bracket_3d",
            "width": params.get("width", 140.0),
            "height": params.get("height", 80.0),
            "thickness": params.get("thickness", 12.0),
            "corner_radius": params.get("corner_radius", 8.0),
            "slot_length": params.get("slot_length", 44.0),
            "slot_width": params.get("slot_width", 14.0),
            "hole_diameter": hd_val,
            "hole_inset": params.get("hole_inset", 15.0),
            "source_id": primary_sid,
        }
    elif fam == "spur_gear_3d":
        for req_k in ("module_mm", "teeth"):
            if req_k not in params:
                missing.append(f"missing {req_k} for spur_gear_3d")
        m_val = params.get("module_mm", 3.0)
        z_val = int(round(params.get("teeth", 24.0)))
        fw_val = params.get("face_width") or params.get("thickness") or round(m_val * 9.0, 1)
        bore_val = params.get("bore_diameter", round(max(12.0, m_val * z_val * 0.28), 1))
        if "face_width" not in params and "thickness" not in params:
            assumptions.append(f"face_width (齿宽) unconfirmed; defaulted to {fw_val:g} mm (9×m)")
        if "bore_diameter" not in params:
            assumptions.append(f"bore_diameter (轴孔) unconfirmed; defaulted to {bore_val:g} mm")
        body_dict = {
            "kind": "spur_gear_3d",
            "module_mm": m_val,
            "teeth": z_val,
            "face_width": fw_val,
            "bore_diameter": bore_val,
            "source_id": primary_sid,
        }
    elif fam == "bearing_cap_3d":
        for req_k in ("outer_diameter", "bore_diameter"):
            if req_k not in params:
                missing.append(f"missing {req_k} for bearing_cap_3d")
        flg_d = params.get("outer_diameter", 130.0)
        bore_d = params.get("bore_diameter", 42.0)
        sp_d = params.get("spigot_diameter", round((flg_d + bore_d) * 0.52, 1))
        h_tot = params.get("height", 32.0)
        t_flg = params.get("thickness", 12.0)
        bcd_v = params.get("bolt_circle_diameter", round((flg_d + sp_d) * 0.5, 1))
        hd_v = params.get("hole_diameter", 9.0)
        hc_v = int(round(params.get("hole_count", 6.0)))
        body_dict = {
            "kind": "bearing_cap_3d",
            "flange_diameter": flg_d,
            "spigot_diameter": sp_d,
            "bore_diameter": bore_d,
            "total_height": h_tot,
            "flange_thickness": t_flg,
            "bolt_circle_diameter": bcd_v,
            "hole_diameter": hd_v,
            "hole_count": hc_v,
            "source_id": primary_sid,
        }
    elif fam == "ribbed_bracket_3d":
        for req_k in ("width", "height"):
            if req_k not in params:
                missing.append(f"missing {req_k} for ribbed_bracket_3d")
        b_len = params.get("width", 130.0)
        b_wid = params.get("depth", round(b_len * 0.65, 1))
        t_h = params.get("height", 92.0)
        b_th = params.get("thickness", 14.0)
        w_th = params.get("wall_thickness", b_th)
        r_th = params.get("rib_thickness", round(max(8.0, b_th * 0.72), 1))
        boss_d = params.get("boss_hole_diameter") or params.get("bore_diameter") or 28.0
        mnt_d = params.get("hole_diameter", 12.0)
        body_dict = {
            "kind": "ribbed_bracket_3d",
            "base_length": b_len,
            "base_width": b_wid,
            "total_height": t_h,
            "base_thickness": b_th,
            "wall_thickness": w_th,
            "rib_thickness": r_th,
            "boss_hole_diameter": boss_d,
            "mount_hole_diameter": mnt_d,
            "source_id": primary_sid,
        }
    elif fam == "cylinder":
        if "outer_diameter" not in params:
            missing.append("missing outer_diameter for cylinder")
        h_cyl = params.get("height") or params.get("thickness") or 40.0
        body_dict = {
            "kind": "cylinder",
            "outer_diameter": params.get("outer_diameter", 60.0),
            "bore_diameter": params.get("bore_diameter", 0.0),
            "height": h_cyl,
            "source_id": primary_sid,
        }
    else:
        for req_k in ("width",):
            if req_k not in params:
                missing.append(f"missing {req_k} for box")
        body_dict = {
            "kind": "box",
            "width": params.get("width", 100.0),
            "depth": params.get("depth") or params.get("height") or 60.0,
            "height": params.get("thickness") or params.get("height") or 20.0,
            "through_holes": [],
            "source_id": primary_sid,
        }

    prov3d_items: list[dict[str, Any]] = []
    p0_file = str(provenance[0]["file"])
    p0_loc = str(provenance[0]["locator"])
    if fam == "spur_gear_3d" and "module_mm" in params and "teeth" in params:
        mv = params["module_mm"]
        zv = int(round(params["teeth"]))
        prov3d_items.extend(
            [
                {"name": "module_mm", "label_zh": "模数", "label_en": "Module", "value": mv, "unit": "mm", "origin": "user_specified", "affects_mating": True, "source_id": primary_sid, "source_file": p0_file, "source_locator": p0_loc},
                {"name": "teeth", "label_zh": "齿数", "label_en": "Teeth", "value": zv, "unit": "", "origin": "user_specified", "affects_mating": True, "source_id": primary_sid, "source_file": p0_file, "source_locator": p0_loc},
                {"name": "pitch_diameter", "label_zh": "分度圆", "label_en": "Pitch Diameter", "value": round(mv * zv, 4), "unit": "mm", "origin": "derived", "affects_mating": True, "formula": f"d = m×z = {mv:g}×{zv}", "source_id": primary_sid, "source_file": p0_file, "source_locator": p0_loc},
                (
                    {"name": "face_width", "label_zh": "齿宽", "label_en": "Face Width", "value": body_dict["face_width"], "unit": "mm", "origin": "user_specified", "affects_mating": True, "source_id": primary_sid, "source_file": p0_file, "source_locator": p0_loc}
                    if ("face_width" in params or "thickness" in params)
                    else {"name": "face_width", "label_zh": "齿宽", "label_en": "Face Width", "value": body_dict["face_width"], "unit": "mm", "origin": "system_assumed", "affects_mating": True, "formula": "9×m 经验示意值"}
                ),
                (
                    {"name": "bore_diameter", "label_zh": "轴孔", "label_en": "Bore Diameter", "value": body_dict["bore_diameter"], "unit": "mm", "origin": "user_specified", "affects_mating": True, "source_id": primary_sid, "source_file": p0_file, "source_locator": p0_loc}
                    if "bore_diameter" in params
                    else {"name": "bore_diameter", "label_zh": "轴孔", "label_en": "Bore Diameter", "value": body_dict["bore_diameter"], "unit": "mm", "origin": "system_assumed", "affects_mating": True, "formula": "max(12, 0.28×m×z) 经验示意值"}
                ),
            ]
        )
    readiness3d, msg3d_zh, msg3d_en, unconf3d = _build_preflight_summary(
        param_prov_items=prov3d_items,
        missing=missing,
        conflicts=conflicts,
    )

    try:
        return Model3DSpec.model_validate(
            {
                "schema_version": "1.0",
                "project": {"name": project_name, "drawing_number": drawing_no},
                "material": ({"text": material_text, "source_id": material_sid} if material_text else None),
                "technical_notes": notes,
                "body": body_dict,
                "provenance": provenance,
                "validation": {
                    "missing": missing,
                    "conflicts": conflicts,
                    "assumptions": assumptions,
                    "readiness": readiness3d,
                    "preflight_message_zh": msg3d_zh,
                    "preflight_message_en": msg3d_en,
                    "unconfirmed_mating_params": unconf3d,
                    "parameter_provenance": prov3d_items,
                },
            }
        )
    except ValueError as exc:
        conflicts.append(f"3D geometric constraint violation: {exc}")
        r_err, zh_err, en_err, unc_err = _build_preflight_summary(
            param_prov_items=prov3d_items,
            missing=missing,
            conflicts=conflicts,
        )
        return Model3DSpec.model_validate(
            {
                "schema_version": "1.0",
                "project": {"name": project_name, "drawing_number": drawing_no},
                "material": ({"text": material_text, "source_id": material_sid} if material_text else None),
                "technical_notes": notes,
                "body": {
                    "kind": "box",
                    "width": 100.0,
                    "depth": 60.0,
                    "height": 20.0,
                    "through_holes": [],
                    "source_id": primary_sid,
                },
                "provenance": provenance,
                "validation": {
                    "missing": missing,
                    "conflicts": conflicts,
                    "assumptions": assumptions,
                    "readiness": r_err,
                    "preflight_message_zh": zh_err,
                    "preflight_message_en": en_err,
                    "unconfirmed_mating_params": unc_err,
                    "parameter_provenance": prov3d_items,
                },
            }
        )
