"""Conversational natural-language & document compiler for 3D Model3DSpec."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
from pathlib import Path
import re
from typing import Any, Literal

from cad_skill_core.documents.extract import extract_sources
from cad_skill_core.documents.models import SourceFragment
from cad_skill_core.documents.semantic_parser import normalize_fragments_for_semantic_compilation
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
    "loft_3d",
    "sweep_3d",
    "shell_3d",
    "boolean_csg_3d",
    "cylinder",
    "box",
]


def compile_model3d_from_text(
    text: str,
    *,
    part_family: Part3DFamily = "auto",
    supplemental_text: str | None = None,
    confirmed_parameters: Mapping[str, float | int] | None = None,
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
    return compile_model3d_from_fragments(
        fragments,
        part_family=part_family,
        supplemental_text=supplemental_text,
        confirmed_parameters=confirmed_parameters,
    )


def compile_model3d_from_files(
    paths: Sequence[Path],
    *,
    part_family: Part3DFamily = "auto",
    supplemental_text: str | None = None,
    confirmed_parameters: Mapping[str, float | int] | None = None,
) -> Model3DSpec:
    """Extract fragments from .md/.txt/.csv/.docx/.pdf files and compile into a Model3DSpec."""

    fragments = extract_sources(paths)
    return compile_model3d_from_fragments(
        fragments,
        part_family=part_family,
        supplemental_text=supplemental_text,
        confirmed_parameters=confirmed_parameters,
    )


def compile_model3d_from_fragments(
    fragments: Sequence[SourceFragment],
    *,
    part_family: Part3DFamily = "auto",
    supplemental_text: str | None = None,
    confirmed_parameters: Mapping[str, float | int] | None = None,
) -> Model3DSpec:
    if not fragments:
        raise ValueError("cannot compile Model3DSpec from empty fragments")

    fragments = normalize_fragments_for_semantic_compilation(fragments)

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
    param_sources: dict[str, tuple[str, str, str]] = {}
    shaft_steps: list[tuple[float, float]] = []
    missing: list[str] = []
    conflicts: list[str] = []
    assumptions: list[str] = []

    def _set_param(key: str, val: float, sid_v: str, file_v: str, loc_v: str, *, overwrite: bool = False) -> None:
        if overwrite or key not in params:
            params[key] = val
            param_sources[key] = (sid_v, file_v, loc_v)

    for frag in fragments:
        sid = frag.id[:16]
        fname = Path(frag.file).name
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
            _set_param("hole_count", float(m_b.group("count")), sid, fname, frag.locator)
            _set_param("hole_diameter", float(m_b.group("dia")), sid, fname, frag.locator)

        for m_hkv in _HOLE_KV_PATTERN_RE.finditer(line):
            _set_param("hole_count", float(m_hkv.group("count")), sid, fname, frag.locator)
            _set_param("hole_diameter", float(m_hkv.group("dia")), sid, fname, frag.locator)

        for m_ch in _CONV_HOLES_RE.finditer(line):
            _set_param("hole_count", float(m_ch.group("count")), sid, fname, frag.locator)
            _set_param("hole_diameter", float(m_ch.group("dia")), sid, fname, frag.locator)

        for m_rbcd in _REV_BCD_RE.finditer(line):
            _set_param("bolt_circle_diameter", float(m_rbcd.group("val")), sid, fname, frag.locator)

        for m_slp in _CONV_SLOT_PAIR_RE.finditer(line):
            _set_param("slot_length", float(m_slp.group("slen")), sid, fname, frag.locator)
            _set_param("slot_width", float(m_slp.group("swid")), sid, fname, frag.locator)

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
                    eff_pname = pname
                    if (
                        pname == "width"
                        and "width" in params
                        and "depth" not in params
                        and "宽" in match.group(0)
                    ):
                        eff_pname = "depth"
                    if eff_pname in params and abs(params[eff_pname] - val) > 1e-6:
                        conflicts.append(f"3D parameter '{eff_pname}' conflict: {params[eff_pname]:g} vs {val:g}")
                    else:
                        _set_param(eff_pname, val, sid, fname, frag.locator, overwrite=True)

    if supplemental_text and supplemental_text.strip():
        for s_idx, s_line in enumerate([ln.strip() for ln in supplemental_text.splitlines() if ln.strip()], start=1):
            s_loc = f"supplement line {s_idx}"
            s_id = hashlib.sha256(f"user-supplement-3d:{s_idx}:{s_line}".encode("utf-8")).hexdigest()[:16]
            if s_id not in seen_ids:
                seen_ids.add(s_id)
                provenance.append({"id": s_id, "file": "user-supplement.md", "locator": s_loc, "confidence": 1.0})
            all_text = f"{all_text}\n{s_line}"
            for m_b in _BOLT_PATTERN_RE.finditer(s_line):
                _set_param("hole_count", float(m_b.group("count")), s_id, "user-supplement.md", s_loc, overwrite=True)
                _set_param("hole_diameter", float(m_b.group("dia")), s_id, "user-supplement.md", s_loc, overwrite=True)
            for m_hkv in _HOLE_KV_PATTERN_RE.finditer(s_line):
                _set_param("hole_count", float(m_hkv.group("count")), s_id, "user-supplement.md", s_loc, overwrite=True)
                _set_param("hole_diameter", float(m_hkv.group("dia")), s_id, "user-supplement.md", s_loc, overwrite=True)
            for m_ch in _CONV_HOLES_RE.finditer(s_line):
                _set_param("hole_count", float(m_ch.group("count")), s_id, "user-supplement.md", s_loc, overwrite=True)
                _set_param("hole_diameter", float(m_ch.group("dia")), s_id, "user-supplement.md", s_loc, overwrite=True)
            for m_rbcd in _REV_BCD_RE.finditer(s_line):
                _set_param("bolt_circle_diameter", float(m_rbcd.group("val")), s_id, "user-supplement.md", s_loc, overwrite=True)
            for m_slp in _CONV_SLOT_PAIR_RE.finditer(s_line):
                _set_param("slot_length", float(m_slp.group("slen")), s_id, "user-supplement.md", s_loc, overwrite=True)
                _set_param("slot_width", float(m_slp.group("swid")), s_id, "user-supplement.md", s_loc, overwrite=True)
            s_claimed: list[tuple[int, int]] = []
            for pname, pat in _PARAM_PATTERNS:
                for match in pat.finditer(s_line):
                    nm = _NUMBER_TOL_RE.match(s_line[match.end() :])
                    if nm:
                        abs_sp = (match.end() + nm.start(), match.end() + nm.end())
                        if any(not (abs_sp[1] <= a or abs_sp[0] >= b) for a, b in s_claimed):
                            continue
                        s_claimed.append(abs_sp)
                        _set_param(pname, float(nm.group("val")), s_id, "user-supplement.md", s_loc, overwrite=True)
                        conflicts = [c for c in conflicts if f"3D parameter '{pname}' conflict:" not in c]

    if confirmed_parameters:
        for k, raw_v in confirmed_parameters.items():
            if raw_v is None:
                continue
            fv = float(raw_v)
            c_loc = f"confirmed_parameters.{k}"
            c_id = hashlib.sha256(f"confirmed-param-3d:{k}:{fv:g}".encode("utf-8")).hexdigest()[:16]
            if c_id not in seen_ids:
                seen_ids.add(c_id)
                provenance.append({"id": c_id, "file": "confirmed-parameters", "locator": c_loc, "confidence": 1.0})
            _set_param(str(k), fv, c_id, "confirmed-parameters", c_loc, overwrite=True)
            conflicts = [c for c in conflicts if f"3D parameter '{k}' conflict:" not in c]

    # Infer 3D body kind
    fam = part_family
    if fam == "auto":
        if re.search(r"放样|天圆地方|异形过渡|loft", all_text, re.IGNORECASE):
            fam = "loft_3d"
        elif re.search(r"扫掠|空间弯管|90度弯管|sweep", all_text, re.IGNORECASE):
            fam = "sweep_3d"
        elif re.search(r"薄壁抽壳|抽壳壳体|抽壳|shell\s*solid", all_text, re.IGNORECASE):
            fam = "shell_3d"
        elif re.search(r"相贯三通|正交相贯|布尔相贯|相贯圆角|boolean\s*csg", all_text, re.IGNORECASE):
            fam = "boolean_csg_3d"
        elif "module_mm" in params or "teeth" in params or re.search(r"齿轮|spur\s*gear|圆柱齿轮", all_text, re.IGNORECASE):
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
        "loft_3d": "三维天圆地方放样过渡件",
        "sweep_3d": "三维空间扫掠弯管",
        "shell_3d": "三维薄壁抽壳壳体",
        "boolean_csg_3d": "三维相贯圆角三通阀体",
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
    elif fam == "loft_3d":
        w_bot = params.get("width", 110.0)
        d_bot = params.get("depth", 76.0)
        od_top = params.get("outer_diameter", 56.0)
        h_loft = params.get("height") or params.get("thickness") or 65.0
        bore_l = params.get("bore_diameter", 0.0)
        wt_loft = params.get("wall_thickness") or (round(max(3.0, (od_top - bore_l) * 0.5), 2) if 0 < bore_l < od_top - 4.0 else 0.0)
        body_dict = {
            "kind": "loft_3d",
            "sections": [
                {"z": 0.0, "shape": "rect", "width": w_bot, "depth": d_bot, "corner_radius": min(params.get("corner_radius", 8.0), min(w_bot, d_bot) * 0.4)},
                {"z": h_loft, "shape": "circle", "diameter": od_top},
            ],
            "wall_thickness": wt_loft,
            "source_id": primary_sid,
        }
    elif fam == "sweep_3d":
        od_sw = params.get("outer_diameter", 36.0)
        id_sw = params.get("bore_diameter", max(0.0, od_sw - 10.0))
        r_bend = params.get("corner_radius", 42.0)
        arm = max(r_bend * 2.1, params.get("width", 88.0))
        body_dict = {
            "kind": "sweep_3d",
            "profile_shape": "circle",
            "outer_diameter": od_sw,
            "bore_diameter": id_sw if id_sw < od_sw - 2.0 else 0.0,
            "path_points": [[0.0, 0.0, 0.0], [0.0, 0.0, arm], [arm, 0.0, arm]],
            "bend_radius": min(r_bend, arm * 0.45),
            "source_id": primary_sid,
        }
    elif fam == "shell_3d":
        w_sh = params.get("width", 120.0)
        d_sh = params.get("depth", 80.0)
        h_sh = params.get("height", 48.0)
        wt_sh = min(params.get("wall_thickness") or params.get("thickness") or 4.0, min(w_sh, d_sh) * 0.2, h_sh * 0.3)
        cr_sh = min(params.get("corner_radius", 6.0), min(w_sh, d_sh) * 0.4)
        body_dict = {
            "kind": "shell_3d",
            "outer_width": w_sh,
            "outer_depth": d_sh,
            "outer_height": h_sh,
            "wall_thickness": wt_sh,
            "corner_radius": cr_sh,
            "bottom_fillet_radius": min(2.0, wt_sh * 0.6),
            "open_face": "top",
            "source_id": primary_sid,
        }
    elif fam == "boolean_csg_3d":
        main_od = params.get("outer_diameter", 56.0)
        branch_od = params.get("spigot_diameter") or round(main_od * 0.72, 1)
        min_wall = 2.0
        max_bore = min(main_od, branch_od) - 2.0 * min_wall
        if "bore_diameter" in params:
            bore_csg = params["bore_diameter"]
        else:
            bore_csg = min(round(branch_od * 0.58, 1), max(0.0, round(max_bore - 0.5, 1)))
        if bore_csg >= max_bore:
            conflicts.append(
                f"3D boolean_csg_3d bore_diameter ({bore_csg:g} mm) leaves insufficient wall thickness "
                f"against main/branch OD ({main_od:g}/{branch_od:g} mm, min wall {min_wall:g} mm)"
            )
        eff_bore = bore_csg if bore_csg < max_bore else 0.0
        span_l = params.get("width") or params.get("height") or 110.0
        fillet_r = params.get("corner_radius", 5.5)
        body_dict = {
            "kind": "boolean_csg_3d",
            "fillet_radius": fillet_r,
            "grid_resolution": 46,
            "primitives": [
                {"mode": "add", "shape": "cylinder", "axis": "x", "diameter": main_od, "height": span_l, "center": [0.0, 0.0, 0.0]},
                {"mode": "add", "shape": "cylinder", "axis": "z", "diameter": branch_od, "height": span_l * 0.6, "center": [0.0, 0.0, span_l * 0.3]},
                *(
                    [
                        {"mode": "subtract", "shape": "cylinder", "axis": "x", "diameter": eff_bore, "height": span_l + 10.0, "center": [0.0, 0.0, 0.0]},
                        {"mode": "subtract", "shape": "cylinder", "axis": "z", "diameter": eff_bore * 0.85, "height": span_l * 0.68, "center": [0.0, 0.0, span_l * 0.32]},
                    ]
                    if eff_bore > 2.0
                    else []
                ),
            ],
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

    def _p3_user(name: str, label_zh: str, label_en: str, val: float | int | str, src_key: str, *, unit: str = "mm", affects_mating: bool = True) -> None:
        psid, pfile, ploc = param_sources.get(src_key, (primary_sid, p0_file, p0_loc))
        clean_v: float | int | str = int(round(val)) if unit in {"", "个"} and isinstance(val, (int, float)) and float(val).is_integer() else (round(val, 4) if isinstance(val, float) else val)
        prov3d_items.append(
            {
                "name": name,
                "label_zh": label_zh,
                "label_en": label_en,
                "value": clean_v,
                "unit": unit,
                "origin": "user_specified",
                "affects_mating": affects_mating,
                "source_id": psid,
                "source_file": pfile,
                "source_locator": ploc,
            }
        )

    def _p3_derived(name: str, label_zh: str, label_en: str, val: float | int | str, formula: str, *, unit: str = "mm", affects_mating: bool = True) -> None:
        clean_v: float | int | str = round(val, 4) if isinstance(val, float) else val
        prov3d_items.append(
            {
                "name": name,
                "label_zh": label_zh,
                "label_en": label_en,
                "value": clean_v,
                "unit": unit,
                "origin": "derived",
                "affects_mating": affects_mating,
                "formula": formula,
                "source_id": primary_sid,
                "source_file": p0_file,
                "source_locator": p0_loc,
            }
        )

    def _p3_assumed(name: str, label_zh: str, label_en: str, val: float | int | str, formula: str, *, unit: str = "mm", affects_mating: bool = True) -> None:
        clean_v: float | int | str = int(round(val)) if unit in {"", "个"} and isinstance(val, (int, float)) and float(val).is_integer() else (round(val, 4) if isinstance(val, float) else val)
        prov3d_items.append(
            {
                "name": name,
                "label_zh": label_zh,
                "label_en": label_en,
                "value": clean_v,
                "unit": unit,
                "origin": "system_assumed",
                "affects_mating": affects_mating,
                "formula": formula,
            }
        )
        note_s = f"{name} ({label_zh}) unconfirmed; defaulted to {clean_v} {unit} ({formula})".strip()
        if note_s not in assumptions:
            assumptions.append(note_s)

    if not missing:
        if fam == "spur_gear_3d":
            mv = params["module_mm"]
            zv = int(round(params["teeth"]))
            _p3_user("module_mm", "模数", "Module", mv, "module_mm", unit="mm", affects_mating=True)
            _p3_user("teeth", "齿数", "Teeth", zv, "teeth", unit="", affects_mating=True)
            _p3_derived("pitch_diameter", "分度圆", "Pitch Diameter", round(mv * zv, 4), f"d = m×z = {mv:g}×{zv}", unit="mm", affects_mating=True)
            if "face_width" in params:
                _p3_user("face_width", "齿宽", "Face Width", body_dict["face_width"], "face_width")
            elif "thickness" in params:
                _p3_user("face_width", "齿宽", "Face Width", body_dict["face_width"], "thickness")
            else:
                _p3_assumed("face_width", "齿宽", "Face Width", body_dict["face_width"], "9×m 经验示意值")
            if "bore_diameter" in params:
                _p3_user("bore_diameter", "轴孔", "Bore Diameter", body_dict["bore_diameter"], "bore_diameter")
            else:
                _p3_assumed("bore_diameter", "轴孔", "Bore Diameter", body_dict["bore_diameter"], "max(12, 0.28×m×z) 经验示意值")
        elif fam == "flange_3d":
            _p3_user("outer_diameter", "外径", "Outer Diameter", body_dict["outer_diameter"], "outer_diameter")
            is_blind = bool(re.search(r"盲板|盲法兰|无内孔|实心|blind\s*flange", all_text, re.IGNORECASE))
            if "bore_diameter" in params:
                _p3_user("bore_diameter", "内孔", "Bore Diameter", body_dict["bore_diameter"], "bore_diameter")
            elif is_blind:
                _p3_derived("bore_diameter", "内孔", "Bore Diameter", 0.0, "盲法兰无中心通孔")
            else:
                _p3_assumed("bore_diameter", "内孔", "Bore Diameter", 0.0, "未指定内孔，暂按盲盘 0 mm")
            if "thickness" in params:
                _p3_user("thickness", "厚度", "Thickness", body_dict["thickness"], "thickness")
            else:
                _p3_assumed("thickness", "厚度", "Thickness", body_dict["thickness"], "经验示意厚度 20 mm")
        elif fam == "stepped_shaft_3d":
            for s_i, (s_l, s_d) in enumerate(shaft_steps, start=1):
                _p3_user(f"step_{s_i}", f"轴段{s_i}", f"Step {s_i}", f"Φ{s_d:g}×{s_l:g}", "step", unit="mm")
        elif fam == "slotted_bracket_3d":
            for rk, zlbl, elbl in (("width", "板宽", "Width"), ("height", "板高", "Height"), ("slot_length", "槽长", "Slot Length"), ("slot_width", "槽宽", "Slot Width")):
                _p3_user(rk, zlbl, elbl, body_dict[rk], rk)
            if "thickness" in params:
                _p3_user("thickness", "板厚", "Thickness", body_dict["thickness"], "thickness")
            else:
                _p3_assumed("thickness", "板厚", "Thickness", body_dict["thickness"], "经验示意板厚 12 mm")
        elif fam == "bearing_cap_3d":
            _p3_user("outer_diameter", "凸缘外径", "Flange Diameter", body_dict["flange_diameter"], "outer_diameter")
            _p3_user("bore_diameter", "轴通孔径", "Bore Diameter", body_dict["bore_diameter"], "bore_diameter")
            for pk, bkey, zlbl, elbl, unit_s, aff_m, form_s in (
                ("spigot_diameter", "spigot_diameter", "止口直径", "Spigot Diameter", "mm", True, "0.52×(外径+内孔) 经验示意值"),
                ("bolt_circle_diameter", "bolt_circle_diameter", "螺钉节圆直径", "Bolt Circle Diameter", "mm", True, "(外径+止口)/2 经验示意值"),
                ("hole_count", "hole_count", "螺钉孔数", "Bolt Hole Count", "个", True, "经验示意 6 孔"),
                ("hole_diameter", "hole_diameter", "螺钉孔径", "Bolt Hole Diameter", "mm", True, "经验示意 Φ9 mm"),
                ("height", "total_height", "总高度", "Total Height", "mm", False, "经验示意 32 mm"),
                ("thickness", "flange_thickness", "凸缘厚度", "Flange Thickness", "mm", False, "经验示意 12 mm"),
            ):
                if pk in params:
                    _p3_user(pk, zlbl, elbl, body_dict[bkey], pk, unit=unit_s, affects_mating=aff_m)
                else:
                    _p3_assumed(pk, zlbl, elbl, body_dict[bkey], form_s, unit=unit_s, affects_mating=aff_m)
        elif fam == "ribbed_bracket_3d":
            _p3_user("width", "底板长", "Base Length", body_dict["base_length"], "width")
            _p3_user("height", "总高", "Total Height", body_dict["total_height"], "height")
            if "depth" in params:
                _p3_user("depth", "底板宽", "Base Width", body_dict["base_width"], "depth")
            else:
                _p3_assumed("depth", "底板宽", "Base Width", body_dict["base_width"], "0.65×底板长 经验示意值")
            if "boss_hole_diameter" in params or "bore_diameter" in params:
                sk = "boss_hole_diameter" if "boss_hole_diameter" in params else "bore_diameter"
                _p3_user("boss_hole_diameter", "立板轴承孔", "Boss Hole Diameter", body_dict["boss_hole_diameter"], sk)
            else:
                _p3_assumed("boss_hole_diameter", "立板轴承孔", "Boss Hole Diameter", body_dict["boss_hole_diameter"], "经验示意 Φ28 mm")
            if "hole_diameter" in params:
                _p3_user("hole_diameter", "底板安装孔径", "Mount Hole Diameter", body_dict["mount_hole_diameter"], "hole_diameter")
            else:
                _p3_assumed("hole_diameter", "底板安装孔径", "Mount Hole Diameter", body_dict["mount_hole_diameter"], "经验示意 Φ12 mm")
        elif fam in {"loft_3d", "sweep_3d", "shell_3d", "boolean_csg_3d"}:
            for pk, zlbl, elbl in (
                ("width", "跨度/底长", "Span/Width"),
                ("depth", "底宽", "Depth"),
                ("outer_diameter", "管径/顶圆直径", "Outer Diameter"),
                ("bore_diameter", "通孔内径", "Bore Diameter"),
                ("height", "高度", "Height"),
                ("wall_thickness", "壁厚", "Wall Thickness"),
                ("corner_radius", "过渡圆角", "Fillet/Bend Radius"),
            ):
                if pk in params:
                    _p3_user(pk, zlbl, elbl, params[pk], pk)
            if not prov3d_items:
                _p3_derived("brep_solid", "B-Rep实体", "B-Rep Solid", fam, "参数化自由曲面/布尔体")
        elif fam == "cylinder":
            _p3_user("outer_diameter", "外径", "Outer Diameter", body_dict["outer_diameter"], "outer_diameter")
            if "height" in params or "thickness" in params:
                sk = "height" if "height" in params else "thickness"
                _p3_user("height", "高度", "Height", body_dict["height"], sk)
            else:
                _p3_assumed("height", "高度", "Height", body_dict["height"], "经验示意高 40 mm")
        else:
            _p3_user("width", "长度", "Width", body_dict["width"], "width")
            if "depth" in params:
                _p3_user("depth", "宽度", "Depth", body_dict["depth"], "depth")
            else:
                _p3_assumed("depth", "宽度", "Depth", body_dict["depth"], "经验示意宽 60 mm")
            if "thickness" in params or "height" in params:
                sk = "thickness" if "thickness" in params else "height"
                _p3_user("height", "高度", "Height", body_dict["height"], sk)
            else:
                _p3_assumed("height", "高度", "Height", body_dict["height"], "经验示意高 20 mm")

    readiness3d, msg3d_zh, msg3d_en, unconf3d = _build_preflight_summary(
        param_prov_items=prov3d_items,
        missing=missing,
        conflicts=conflicts,
    )
    if unconf3d:
        mating_items = [p for p in prov3d_items if p["origin"] == "system_assumed" and p.get("affects_mating")]
        short_zh = "、".join(f"{p['label_zh']}{p['value']:g}" if isinstance(p["value"], (int, float)) else f"{p['label_zh']}{p['value']}" for p in mating_items[:3])
        schem_note = f"示意图：{short_zh}待确认"
        if not any(schem_note in n["text"] for n in notes):
            notes.append({"text": schem_note, "source_id": primary_sid})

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
