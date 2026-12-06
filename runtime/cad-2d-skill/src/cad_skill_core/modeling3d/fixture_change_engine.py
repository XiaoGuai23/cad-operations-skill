"""Parametric Dependency DAG, Mate Constraint Solver, and Coupled 3D/2D/BOM Change Engine (`cad-fixture-change/v1`).

Addresses multi-round coupled engineering changes on mechanical fixture assemblies
(e.g., Drilling Jig `导向支架钻孔夹具总装 JZ-03-00`):
1. **Explicit Feature Dependency DAG (`FEATURE_DEPENDENCY_DAG`)**:
   Tracks upstream -> downstream parameter/feature dependencies so each engineering change
   identifies exact dirty nodes (`rebuilt_steps`) vs reusable nodes (`reused_steps`).
2. **Planar Face-Contact & Coaxial Mate Constraint Solver**:
   Automatically repositions locating bushings (`face_contact` on boss top), spring washers
   (`face_contact` on counterbore seat), and socket-head cap screws (`coaxial` + `face_contact`),
   recomputing required clamping grip + thread engagement and snapping to standard `GB/T 70.1` screw lengths.
3. **Transparent `auto_updated_items` vs `engineer_confirmation_required` Split**:
   Updates 3D watertight solids (`.step/.glb/.stl`), 2D `A-A` sectioned assembly `.dxf` (`ANSI31` hatch),
   native `DIMENSION`s, and bottom-up GB/T BOM (`parts_list`) while surfacing non-deterministic
   engineering decisions (counterbore depth strategy, machine-table blind thread depth, wrench clearance)
   for explicit engineer sign-off.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from math import hypot, isclose, pi
from pathlib import Path
import re
from typing import Any, Literal

import ezdxf
from pydantic import BaseModel, ConfigDict, Field, model_validator

from cad_skill_core.geometry.entities import (
    CircularEntity,
    DrawingEntity,
    HatchEntity,
    LineEntity,
    PolylineEntity,
)
from cad_skill_core.modeling3d.models import (
    CompoundSolid3D,
    CounterboreHole3D,
    CylinderBoss3D,
    Model3DSpec,
)
from cad_skill_core.modeling3d.pipeline3d import run_3d_task
from cad_skill_core.pipeline import PipelineOptions, run_task
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.schema.io import save_spec
from cad_skill_core.schema.models import DrawingSpec

FastenerNominal = Literal["M6", "M8", "M10", "M12"]

# GB/T 70.1 Hexagon Socket Head Cap Screw + GB/T 93/859 Spring Washer + GB/T 5277 Clearance Hole Table (mm)
_GBT70_FASTENER_TABLE: dict[str, dict[str, Any]] = {
    "M6": {
        "nominal_d": 6.0,
        "pitch": 1.0,
        "through_d": 6.6,
        "head_d": 10.0,
        "washer_od": 9.8,
        "cbore_d": 11.0,
        "head_h": 6.0,
        "default_cbore_depth": 6.5,
        "washer_t": 1.6,
        "hex_socket_s": 5.0,
        "thread_b": 24.0,
        "full_thread_max_len": 25,
        "standard_lengths": (12, 16, 20, 25, 30, 35, 40, 45, 50, 55, 60),
    },
    "M8": {
        "nominal_d": 8.0,
        "pitch": 1.25,
        "through_d": 9.0,
        "head_d": 13.0,
        "washer_od": 12.8,
        "cbore_d": 14.5,
        "head_h": 8.0,
        "default_cbore_depth": 8.5,
        "washer_t": 2.0,
        "hex_socket_s": 6.0,
        "thread_b": 28.0,
        "full_thread_max_len": 30,
        "standard_lengths": (16, 20, 25, 30, 35, 40, 45, 50, 55, 60, 65, 70),
    },
    "M10": {
        "nominal_d": 10.0,
        "pitch": 1.5,
        "through_d": 11.0,
        "head_d": 16.0,
        "washer_od": 15.8,
        "cbore_d": 17.5,
        "head_h": 10.0,
        "default_cbore_depth": 10.5,
        "washer_t": 2.5,
        "hex_socket_s": 8.0,
        "thread_b": 32.0,
        "full_thread_max_len": 35,
        "standard_lengths": (20, 25, 30, 35, 40, 45, 50, 55, 60, 65, 70, 80),
    },
    "M12": {
        "nominal_d": 12.0,
        "pitch": 1.75,
        "through_d": 13.5,
        "head_d": 18.0,
        "washer_od": 18.0,
        "cbore_d": 20.0,
        "head_h": 12.0,
        "default_cbore_depth": 12.5,
        "washer_t": 3.0,
        "hex_socket_s": 10.0,
        "thread_b": 36.0,
        "full_thread_max_len": 40,
        "standard_lengths": (25, 30, 35, 40, 45, 50, 55, 60, 65, 70, 80, 90),
    },
}

FEATURE_DEPENDENCY_DAG: tuple[dict[str, Any], ...] = (
    {
        "step_id": "base_plate_solid",
        "title_zh": "夹具体底板基体",
        "param_inputs": ("base_width", "base_depth", "base_thickness", "corner_radius"),
        "depends_on_steps": (),
    },
    {
        "step_id": "locating_boss_and_bushing_mate",
        "title_zh": "中央定位凸台与快换钻套贴合配合",
        "param_inputs": ("boss_diameter", "boss_height", "bushing_bore_diameter", "bushing_flange_diameter", "bushing_flange_thickness"),
        "depends_on_steps": ("base_plate_solid",),
    },
    {
        "step_id": "mounting_hole_pattern",
        "title_zh": "四角对称安装孔位坐标网",
        "param_inputs": ("hole_pitch_x", "hole_pitch_y"),
        "depends_on_steps": (),
    },
    {
        "step_id": "counterbore_seats",
        "title_zh": "沉头座孔与夹紧余厚几何",
        "param_inputs": ("fastener_size", "cbore_depth_override_mm"),
        "depends_on_steps": ("base_plate_solid", "mounting_hole_pattern"),
    },
    {
        "step_id": "fastener_mates_and_selection",
        "title_zh": "弹垫/内六角螺钉贴合重定位与国标选长",
        "param_inputs": ("washer_thickness_override_mm", "subplate_engagement_factor_d"),
        "depends_on_steps": ("counterbore_seats",),
    },
    {
        "step_id": "bom_schedule",
        "title_zh": "装配图明细表 (BOM) 与序号球标映射",
        "param_inputs": (),
        "depends_on_steps": ("base_plate_solid", "locating_boss_and_bushing_mate", "fastener_mates_and_selection"),
    },
    {
        "step_id": "deliverables_3d_and_2d_section",
        "title_zh": "三维 STEP/GLB 实体与二维全剖总装图重建",
        "param_inputs": (),
        "depends_on_steps": (
            "base_plate_solid",
            "locating_boss_and_bushing_mate",
            "counterbore_seats",
            "fastener_mates_and_selection",
            "bom_schedule",
        ),
    },
)


class DrillingJigConfig(BaseModel):
    """Parametric & mate-constrained configuration for the JZ-03 Drilling Jig Assembly."""

    model_config = ConfigDict(extra="forbid")

    project_name: str = "导向支架钻孔夹具总装"
    drawing_number: str = "JZ-03-00"
    base_width: float = Field(default=156.0, gt=60.0)
    base_depth: float = Field(default=100.0, gt=40.0)
    base_thickness: float = Field(default=18.0, gt=8.0)
    corner_radius: float = Field(default=6.0, ge=0.0)
    boss_diameter: float = Field(default=52.0, gt=20.0)
    boss_height: float = Field(default=16.0, gt=4.0)
    bushing_bore_diameter: float = Field(default=22.0, gt=6.0)
    bushing_flange_diameter: float = Field(default=36.0, gt=12.0)
    bushing_flange_thickness: float = Field(default=6.0, gt=2.0)
    hole_pitch_x: float = Field(default=104.0, gt=30.0)
    hole_pitch_y: float = Field(default=60.0, gt=20.0)
    fastener_size: FastenerNominal = "M8"
    cbore_depth_override_mm: float | None = Field(default=None, gt=1.0)
    washer_thickness_override_mm: float | None = Field(default=None, gt=0.5)
    subplate_engagement_factor_d: float = Field(default=1.75, gt=0.8)

    @model_validator(mode="after")
    def validate_fixture_envelope(self) -> DrillingJigConfig:
        ft = _GBT70_FASTENER_TABLE[self.fastener_size]
        nom_d = float(ft["nominal_d"])
        th_d = float(ft["through_d"])
        head_d = float(ft["head_d"])
        head_h = float(ft["head_h"])
        washer_od = float(ft["washer_od"])
        cb_d = float(ft["cbore_d"])
        washer_t = float(
            self.washer_thickness_override_mm if self.washer_thickness_override_mm is not None else ft["washer_t"]
        )
        cb_depth = float(
            self.cbore_depth_override_mm if self.cbore_depth_override_mm is not None else ft["default_cbore_depth"]
        )
        if th_d <= nom_d + 0.3:
            raise ValueError(f"{self.fastener_size} through_d={th_d} mm lacks clearance fit over nominal_d={nom_d} mm")
        if cb_d <= max(head_d, washer_od) + 0.4:
            raise ValueError(f"{self.fastener_size} cbore_d={cb_d} mm lacks radial clearance over head/washer")
        if cb_depth < washer_t + 1.0:
            raise ValueError(
                f"counterbore depth ({cb_depth} mm) is too shallow to seat spring washer ({washer_t} mm) and screw head"
            )
        if cb_depth >= self.base_thickness - 3.0:
            raise ValueError(
                f"counterbore depth ({cb_depth} mm) leaves insufficient clamping web (<3.0 mm) in base_thickness={self.base_thickness} mm"
            )
        if self.boss_diameter <= self.bushing_bore_diameter + 6.0:
            raise ValueError(
                f"boss_diameter ({self.boss_diameter} mm) must exceed bushing_bore_diameter ({self.bushing_bore_diameter} mm) by > 6.0 mm"
            )
        if self.bushing_flange_diameter <= self.bushing_bore_diameter + 4.0:
            raise ValueError(
                f"bushing_flange_diameter ({self.bushing_flange_diameter} mm) must exceed bushing_bore_diameter ({self.bushing_bore_diameter} mm) by > 4.0 mm"
            )
        if self.boss_diameter >= min(self.base_width, self.base_depth) - 6.0:
            raise ValueError("boss_diameter overhangs base_plate envelope")
        screw_head_top_z = (self.base_thickness - cb_depth) + washer_t + head_h
        boss_top_z = self.base_thickness + self.boss_height
        if screw_head_top_z >= boss_top_z - 0.5:
            raise ValueError(
                f"screw head top (Z={screw_head_top_z:.2f} mm) interferes with locating boss datum plane (Z={boss_top_z:.2f} mm)"
            )
        if self.corner_radius > 0.45 * min(self.base_width, self.base_depth):
            raise ValueError("corner_radius exceeds 45% of base plate span")

        hx = self.hole_pitch_x / 2.0
        hy = self.hole_pitch_y / 2.0
        if hx + cb_d / 2.0 >= self.base_width / 2.0 - 3.0:
            raise ValueError(f"hole_pitch_x={self.hole_pitch_x} mm + {self.fastener_size} counterbore breaks base_width={self.base_width} mm edge")
        if hy + cb_d / 2.0 >= self.base_depth / 2.0 - 3.0:
            raise ValueError(f"hole_pitch_y={self.hole_pitch_y} mm + {self.fastener_size} counterbore breaks base_depth={self.base_depth} mm edge")
        if self.corner_radius > 1e-6:
            cx_arc = self.base_width / 2.0 - self.corner_radius
            cy_arc = self.base_depth / 2.0 - self.corner_radius
            if hx > cx_arc and hy > cy_arc and hypot(hx - cx_arc, hy - cy_arc) + cb_d / 2.0 > self.corner_radius - 3.0:
                raise ValueError(
                    f"mounting counterbore collides with rounded corner fillet (R={self.corner_radius} mm)"
                )
        if self.hole_pitch_x <= cb_d + 3.0 or self.hole_pitch_y <= cb_d + 3.0:
            raise ValueError(
                f"adjacent {self.fastener_size} counterbores (⌀{cb_d} mm) overlap or violate 3.0 mm minimum ligament"
            )
        center_obs_d = max(self.boss_diameter, self.bushing_flange_diameter)
        if hypot(hx, hy) <= (center_obs_d + cb_d) / 2.0 + 2.0:
            raise ValueError("mounting counterbores collide with central locating boss / bushing flange")
        return self


def compute_dirty_and_reused_steps(
    changed_params: Sequence[str],
    *,
    dag_nodes: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, list[str]]:
    """Compute exact topological dirty closure (`rebuilt_steps`) vs unaffected (`reused_steps`)."""
    from .assembly_mates import compute_dag_dirty_closure

    return compute_dag_dirty_closure(dag_nodes if dag_nodes is not None else FEATURE_DEPENDENCY_DAG, changed_params)


def solve_fixture_mates_and_derived_state(cfg: DrillingJigConfig) -> dict[str, Any]:
    """Solve axial/planar assembly mates, counterbore geometry, GB/T 70.1 screw length, and BOM rows."""
    ft = _GBT70_FASTENER_TABLE[cfg.fastener_size]
    nom_d = float(ft["nominal_d"])
    through_d = float(ft["through_d"])
    head_d = float(ft["head_d"])
    washer_od = float(ft["washer_od"])
    cbore_d = float(ft["cbore_d"])
    head_h = float(ft["head_h"])
    cbore_depth = float(
        cfg.cbore_depth_override_mm if cfg.cbore_depth_override_mm is not None else ft["default_cbore_depth"]
    )
    washer_t = float(
        cfg.washer_thickness_override_mm if cfg.washer_thickness_override_mm is not None else ft["washer_t"]
    )

    clamped_web_mm = round(cfg.base_thickness - cbore_depth, 4)
    grip_stack_mm = round(clamped_web_mm + washer_t, 4)
    cbore_seat_z_mm = clamped_web_mm
    washer_bottom_z_mm = cbore_seat_z_mm
    washer_top_z_mm = round(washer_bottom_z_mm + washer_t, 4)
    screw_underhead_z_mm = washer_top_z_mm
    screw_head_top_z_mm = round(screw_underhead_z_mm + head_h, 4)
    head_recess_margin_mm = round(cfg.base_thickness - screw_head_top_z_mm, 4)

    min_engagement_mm = round(cfg.subplate_engagement_factor_d * nom_d, 4)
    raw_required_shank_mm = grip_stack_mm + min_engagement_mm
    std_lengths: tuple[int, ...] = ft["standard_lengths"]
    full_thread_max = int(ft["full_thread_max_len"])
    ref_thread_b = float(ft["thread_b"])
    max_table_len = int(std_lengths[-1])

    def _eval_screw_candidate(length_mm: int) -> tuple[float, float, float, bool]:
        prot_mm = round(float(length_mm) - grip_stack_mm, 4)
        t_b_mm = float(length_mm) if length_mm <= full_thread_max else ref_thread_b
        unthr_mm = round(max(0.0, float(length_mm) - t_b_mm), 4)
        jam = unthr_mm > grip_stack_mm + 1e-6
        eff_eng_mm = 0.0 if jam else (round(min(prot_mm, t_b_mm), 4) if prot_mm > 0.0 else prot_mm)
        return eff_eng_mm, t_b_mm, unthr_mm, jam

    selected_len: int | None = None
    shank_jam_interference = False
    first_jam_len: int | None = None
    for cand_L in std_lengths:
        if float(cand_L) < raw_required_shank_mm - 1e-6:
            continue
        eff_eng_c, _, _, jam_c = _eval_screw_candidate(int(cand_L))
        if jam_c:
            shank_jam_interference = True
            if first_jam_len is None:
                first_jam_len = int(cand_L)
            continue
        if eff_eng_c >= min_engagement_mm - 1e-6:
            selected_len = int(cand_L)
            break

    fastener_available = selected_len is not None
    if selected_len is not None:
        shank_jam_interference = False
        eff_len_for_tip = float(selected_len)
        actual_subplate_engagement_mm, active_thread_b_mm, unthreaded_shank_mm, _ = _eval_screw_candidate(selected_len)
    else:
        ref_L = first_jam_len if first_jam_len is not None else max_table_len
        eff_len_for_tip = float(ref_L)
        actual_subplate_engagement_mm, active_thread_b_mm, unthreaded_shank_mm, _ = _eval_screw_candidate(ref_L)
    screw_tip_z_mm = round(screw_underhead_z_mm - eff_len_for_tip, 4)

    boss_top_z_mm = round(cfg.base_thickness + cfg.boss_height, 4)
    bushing_bottom_z_mm = boss_top_z_mm
    total_assembled_height_mm = round(bushing_bottom_z_mm + cfg.bushing_flange_thickness, 4)

    hx = round(cfg.hole_pitch_x / 2.0, 4)
    hy = round(cfg.hole_pitch_y / 2.0, 4)
    hole_centers = [(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)]
    edge_ligament_x_mm = round((cfg.base_width / 2.0) - hx - (cbore_d / 2.0), 4)
    edge_ligament_y_mm = round((cfg.base_depth / 2.0) - hy - (cbore_d / 2.0), 4)
    boss_to_cbore_clearance_mm = round(
        hypot(hx, hy) - (max(cfg.boss_diameter, cfg.bushing_flange_diameter) / 2.0) - (cbore_d / 2.0),
        4,
    )

    fastener_spec_str = f"GB/T 70.1 {cfg.fastener_size}×{selected_len}" if fastener_available else "无可用规格"
    if fastener_available:
        selection_error_zh = None
    elif shank_jam_interference:
        selection_error_zh = (
            f"GB/T 70.1 {cfg.fastener_size} 部分螺纹螺钉有效螺纹长度 b={ref_thread_b:g} mm，候选螺钉光杆段长度 "
            f"{unthreaded_shank_mm:.2f} mm > 夹紧余厚与弹垫总厚 {grip_stack_mm:.2f} mm（螺杆光杆段顶死配装螺孔，无法满足有效旋合要求 {min_engagement_mm:.2f} mm）"
        )
    else:
        selection_error_zh = (
            f"GB/T 70.1 {cfg.fastener_size} 标准长度上限为 {max_table_len} mm，无法满足所需螺钉长度 "
            f"{raw_required_shank_mm:.2f} mm（表上限时旋合量 {actual_subplate_engagement_mm:.2f} mm < 最小要求 {min_engagement_mm:.2f} mm）"
        )
    washer_spec_str = f"GB/T 93 {int(nom_d)}"
    cbore_callout_str = f"4×⌀{through_d:g} 沉孔⌀{cbore_d:g}×{cbore_depth:g}"

    bom_rows = [
        {
            "item_no": 1,
            "item": f"夹具体底板 {cfg.base_width:g}×{cfg.base_depth:g}×{cfg.base_thickness:g}",
            "quantity": 1,
            "material": "45钢",
        },
        {
            "item_no": 2,
            "item": f"定位凸台套 ⌀{cfg.boss_diameter:g}×{cfg.boss_height:g}",
            "quantity": 1,
            "material": "40Cr",
        },
        {
            "item_no": 3,
            "item": f"快换钻套 ⌀{cfg.bushing_bore_diameter:g}×{cfg.bushing_flange_thickness:g}",
            "quantity": 1,
            "material": "T10A",
        },
        {
            "item_no": 4,
            "item": f"螺钉 {fastener_spec_str}",
            "quantity": 4,
            "material": "35CrMo",
        },
        {
            "item_no": 5,
            "item": f"弹簧垫圈 {washer_spec_str}",
            "quantity": 4,
            "material": "65Mn",
        },
    ]

    mates = [
        {
            "mate_id": "mate_bushing_on_boss_face",
            "kind": "face_contact_and_coaxial",
            "parent": "locating_boss.top_face",
            "child": "drill_bushing.flange_bottom",
            "target_z_mm": boss_top_z_mm,
            "solved_z_mm": bushing_bottom_z_mm,
            "residual_mm": round(abs(bushing_bottom_z_mm - boss_top_z_mm), 6),
        },
        {
            "mate_id": "mate_washer_on_cbore_seat",
            "kind": "face_contact_and_coaxial",
            "parent": "base_plate.counterbore_seat",
            "child": "spring_washer.bottom_face",
            "target_z_mm": cbore_seat_z_mm,
            "solved_z_mm": washer_bottom_z_mm,
            "residual_mm": round(abs(washer_bottom_z_mm - cbore_seat_z_mm), 6),
        },
        {
            "mate_id": "mate_screw_on_washer_top",
            "kind": "face_contact_and_coaxial",
            "parent": "spring_washer.top_face",
            "child": "socket_cap_screw.underhead_face",
            "target_z_mm": washer_top_z_mm,
            "solved_z_mm": screw_underhead_z_mm,
            "residual_mm": round(abs(screw_underhead_z_mm - washer_top_z_mm), 6),
        },
    ]

    return {
        "fastener_available": fastener_available,
        "selection_error_zh": selection_error_zh,
        "max_table_length_mm": max_table_len,
        "min_subplate_engagement_mm": min_engagement_mm,
        "fastener_nominal_d_mm": nom_d,
        "through_diameter_mm": through_d,
        "through_hole_clearance_mm": round(through_d - nom_d, 4),
        "screw_head_diameter_mm": head_d,
        "washer_outer_diameter_mm": washer_od,
        "cbore_diameter_mm": cbore_d,
        "cbore_head_clearance_mm": round(cbore_d - head_d, 4),
        "cbore_washer_clearance_mm": round(cbore_d - washer_od, 4),
        "cbore_depth_mm": cbore_depth,
        "clamped_web_mm": clamped_web_mm,
        "washer_thickness_mm": washer_t,
        "screw_head_height_mm": head_h,
        "head_recess_margin_mm": head_recess_margin_mm,
        "screw_length_mm": selected_len,
        "thread_length_b_mm": active_thread_b_mm,
        "unthreaded_shank_mm": unthreaded_shank_mm,
        "shank_jam_interference": shank_jam_interference,
        "raw_required_shank_mm": round(raw_required_shank_mm, 3),
        "actual_subplate_engagement_mm": actual_subplate_engagement_mm,
        "cbore_seat_z_mm": cbore_seat_z_mm,
        "screw_underhead_z_mm": screw_underhead_z_mm,
        "screw_head_top_z_mm": screw_head_top_z_mm,
        "screw_tip_z_mm": screw_tip_z_mm,
        "boss_top_z_mm": boss_top_z_mm,
        "total_assembled_height_mm": total_assembled_height_mm,
        "hole_centers_mm": hole_centers,
        "edge_ligament_x_mm": edge_ligament_x_mm,
        "edge_ligament_y_mm": edge_ligament_y_mm,
        "boss_to_cbore_clearance_mm": boss_to_cbore_clearance_mm,
        "fastener_spec_str": fastener_spec_str,
        "washer_spec_str": washer_spec_str,
        "cbore_callout_str": cbore_callout_str,
        "bom_rows": bom_rows,
        "mates": mates,
    }


def parse_fixture_change_request(
    base_cfg: DrillingJigConfig,
    *,
    change_prompt: str = "",
    parameter_updates: Mapping[str, Any] | None = None,
) -> tuple[DrillingJigConfig, dict[str, tuple[Any, Any]]]:
    """Parse NL engineering change orders + explicit parameter updates into a validated new `DrillingJigConfig`."""
    data = base_cfg.model_dump()
    txt = (change_prompt or "").strip()

    if txt:
        from .assembly_mates import _iter_bound_change_ops

        def _classify_jig_subject(subj: str, verb: str = "") -> str | None:
            s = subj.strip()
            if "钻套" in s:
                if any(k in s for k in ("内径", "引导孔", "孔径")):
                    return "bushing_bore_diameter"
                if "外径" in s:
                    return "bushing_flange_diameter"
                return "bushing_flange_thickness"
            if "凸台" in s:
                if any(k in s for k in ("高", "高度")) or any(k in verb for k in ("高", "长")):
                    return "boss_height"
                return "boss_diameter"
            if "纵向孔距" in s:
                return "hole_pitch_y"
            if "孔距" in s:
                return "hole_pitch_x"
            if any(k in s for k in ("底板宽", "总宽", "宽度")):
                return "base_width"
            if any(k in s for k in ("底板深", "纵向宽", "深度")):
                return "base_depth"
            if any(k in s for k in ("底板", "基座", "夹具体", "板厚")):
                return "base_thickness"
            return None

        last_key: str | None = None
        ops_list = list(_iter_bound_change_ops(txt))
        if not ops_list and not parameter_updates:
            raise ValueError(f"未能从「{change_prompt}」解析出钻模夹具变更参数")
        for item in ops_list:
            op = item["op"]
            subj = item["subject"]
            val = item["value"]
            if op == "fastener":
                if val not in _GBT70_FASTENER_TABLE:
                    raise ValueError(f"钻模夹具不支持螺钉规格 {val}")
                data["fastener_size"] = val
                last_key = "fastener_size"
                continue
            if op == "pair":
                px, py = val
                data["hole_pitch_x"] = px
                data["hole_pitch_y"] = py
                last_key = "hole_pitch_x"
                continue
            if op in {"count", "count_add", "count_sub"} or item.get("has_count_suffix"):
                if op == "count" and int(round(float(val))) == 4:
                    continue
                raise ValueError("钻模夹具安装孔固定为四角对称 4 孔")

            tkey = _classify_jig_subject(subj, str(item.get("verb", "")))
            if tkey is None and not subj and last_key is not None:
                tkey = last_key
            if tkey is None:
                raise ValueError(f"未能识别钻模夹具变更目标「{subj or change_prompt}」")
            last_key = tkey

            if op == "add":
                data[tkey] = round(float(data[tkey]) + float(val), 4)
            elif op == "sub":
                data[tkey] = round(float(data[tkey]) - float(val), 4)
            else:
                data[tkey] = float(val)

    has_valid_param_updates = False
    if parameter_updates:
        unknown_keys = sorted(str(k) for k in parameter_updates if k not in data)
        if unknown_keys:
            raise ValueError(f"不支持的钻模夹具变更参数字段: {', '.join(unknown_keys)}")
        for k, v in parameter_updates.items():
            if k in data and v is not None:
                data[k] = v
                has_valid_param_updates = True
    if not txt and parameter_updates is not None and not has_valid_param_updates:
        raise ValueError("未提供有效的钻模夹具变更参数")

    # When fastener nominal specification changes, reset stale fastener-specific overrides unless explicitly updated in this request
    if data["fastener_size"] != base_cfg.fastener_size:
        explicit_keys = set(parameter_updates.keys()) if parameter_updates else set()
        if "cbore_depth_override_mm" not in explicit_keys:
            data["cbore_depth_override_mm"] = None
        if "washer_thickness_override_mm" not in explicit_keys:
            data["washer_thickness_override_mm"] = None

    new_cfg = DrillingJigConfig.model_validate(data)
    old_dump = base_cfg.model_dump()
    new_dump = new_cfg.model_dump()
    deltas: dict[str, tuple[Any, Any]] = {}
    for k, old_v in old_dump.items():
        new_v = new_dump[k]
        if isinstance(old_v, float) and isinstance(new_v, float):
            if not isclose(old_v, new_v, abs_tol=1e-6):
                deltas[k] = (old_v, new_v)
        elif old_v != new_v:
            deltas[k] = (old_v, new_v)
    return new_cfg, deltas


def _build_fixture_3d_parts(
    cfg: DrillingJigConfig,
    solved: Mapping[str, Any],
    *,
    circle_segments: int = 48,
) -> list[tuple[str, Any, tuple[float, float, float, float]]]:
    """Build 5 independent 3D part solids (`base_plate`, `locating_boss`, `drill_bushing`, `spring_washer`, `socket_cap_screw`)."""
    from cad_skill_core.modeling3d.exporters import combine_solid_meshes, transform_solid_mesh
    from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
    from cad_skill_core.modeling3d.models import Cylinder3D, SteppedShaft3D

    sid = "src-fixture-3d"
    counterbores = [
        CounterboreHole3D(
            x=hx,
            y=hy,
            through_diameter=float(solved["through_diameter_mm"]),
            cbore_diameter=float(solved["cbore_diameter_mm"]),
            cbore_depth=float(solved["cbore_depth_mm"]),
        )
        for hx, hy in solved["hole_centers_mm"]
    ]
    base_plate = build_solid_mesh(
        CompoundSolid3D(
            kind="compound_3d",
            base_shape="box",
            width=cfg.base_width,
            depth=cfg.base_depth,
            base_height=cfg.base_thickness,
            corner_radius=cfg.corner_radius,
            bosses=[],
            through_holes=[(0.0, 0.0, cfg.bushing_bore_diameter)],
            counterbores=counterbores,
            source_id=sid,
        ),
        circle_segments=circle_segments,
    )
    locating_boss = transform_solid_mesh(
        build_solid_mesh(
            Cylinder3D(
                kind="cylinder",
                outer_diameter=cfg.boss_diameter,
                bore_diameter=cfg.bushing_bore_diameter,
                height=cfg.boss_height,
                source_id=sid,
            ),
            circle_segments=circle_segments,
        ),
        translate=(0.0, 0.0, cfg.base_thickness),
    )
    drill_bushing = transform_solid_mesh(
        build_solid_mesh(
            Cylinder3D(
                kind="cylinder",
                outer_diameter=cfg.bushing_flange_diameter,
                bore_diameter=cfg.bushing_bore_diameter,
                height=cfg.bushing_flange_thickness,
                source_id=sid,
            ),
            circle_segments=circle_segments,
        ),
        translate=(0.0, 0.0, float(solved["boss_top_z_mm"])),
    )

    nom_d = float(solved["fastener_nominal_d_mm"])
    cbore_d = float(solved["cbore_diameter_mm"])
    head_d = float(solved["screw_head_diameter_mm"])
    washer_od = float(solved["washer_outer_diameter_mm"])
    washer_t = float(solved["washer_thickness_mm"])
    head_h = float(solved["screw_head_height_mm"])
    z_seat = float(solved["cbore_seat_z_mm"])
    z_underhead = float(solved["screw_underhead_z_mm"])
    eff_shank = float(solved["screw_length_mm"] or solved["max_table_length_mm"])

    mesh_washer_od = round(cbore_d - 1.2, 3) if cbore_d - 1.2 >= nom_d + 0.8 else round(washer_od, 3)
    mesh_head_od = round(cbore_d - 1.5, 3) if cbore_d - 1.5 >= nom_d + 0.6 else round(head_d, 3)

    washer_proto = build_solid_mesh(
        Cylinder3D(
            kind="cylinder",
            outer_diameter=mesh_washer_od,
            bore_diameter=round(nom_d + 0.4, 3),
            height=washer_t,
            source_id=sid,
        ),
        circle_segments=max(24, circle_segments // 2),
    )
    spring_washer = combine_solid_meshes(
        [transform_solid_mesh(washer_proto, translate=(hx, hy, z_seat)) for hx, hy in solved["hole_centers_mm"]]
    )

    screw_proto = build_solid_mesh(
        SteppedShaft3D(
            kind="stepped_shaft_3d",
            bore_diameter=0.0,
            steps=[(eff_shank, nom_d), (head_h, mesh_head_od)],
            source_id=sid,
        ),
        circle_segments=max(24, circle_segments // 2),
    )
    socket_cap_screw = combine_solid_meshes(
        [
            transform_solid_mesh(screw_proto, translate=(hx, hy, round(z_underhead - eff_shank, 6)))
            for hx, hy in solved["hole_centers_mm"]
        ]
    )

    return [
        ("base_plate", base_plate, (0.64, 0.70, 0.78, 1.0)),
        ("locating_boss", locating_boss, (0.52, 0.62, 0.74, 1.0)),
        ("drill_bushing", drill_bushing, (0.80, 0.66, 0.34, 1.0)),
        ("spring_washer", spring_washer, (0.30, 0.70, 0.56, 1.0)),
        ("socket_cap_screw", socket_cap_screw, (0.38, 0.43, 0.50, 1.0)),
    ]


def _build_fixture_2d_assembly_spec(cfg: DrillingJigConfig, solved: Mapping[str, Any]) -> DrawingSpec:
    """Build A2 GB/T sectioned assembly `DrawingSpec` (`front` full section + `top` plan + native dims + BOM)."""
    sid = "src-fixture-2d"
    half_w = cfg.base_width / 2.0
    half_d = cfg.base_depth / 2.0
    t_base = cfg.base_thickness
    r_boss = cfg.boss_diameter / 2.0
    r_bore = cfg.bushing_bore_diameter / 2.0
    r_bflange = cfg.bushing_flange_diameter / 2.0
    z_boss_top = float(solved["boss_top_z_mm"])
    z_total = float(solved["total_assembled_height_mm"])

    hx = cfg.hole_pitch_x / 2.0
    hy = cfg.hole_pitch_y / 2.0
    r_th = float(solved["through_diameter_mm"]) / 2.0
    r_cb = float(solved["cbore_diameter_mm"]) / 2.0
    z_seat = float(solved["cbore_seat_z_mm"])
    z_washer_top = float(solved["screw_underhead_z_mm"])
    z_head_top = float(solved["screw_head_top_z_mm"])

    entities: list[DrawingEntity] = []
    front_indices: list[int] = []
    top_indices: list[int] = []
    left_indices: list[int] = []

    def _add_f(ent: DrawingEntity) -> int:
        idx = len(entities)
        entities.append(ent)
        front_indices.append(idx)
        return idx

    def _add_t(ent: DrawingEntity) -> int:
        idx = len(entities)
        entities.append(ent)
        top_indices.append(idx)
        return idx

    def _add_l(ent: DrawingEntity) -> int:
        idx = len(entities)
        entities.append(ent)
        left_indices.append(idx)
        return idx

    # 1. `front` view (Full A-A Section through X-Z bolt & central bore plane)
    _add_f(
        PolylineEntity(
            kind="polyline",
            layer="OUTLINE",
            vertices=[(-half_w, 0.0), (half_w, 0.0), (half_w, t_base), (-half_w, t_base)],
            closed=True,
            source_id=sid,
        )
    )
    # Central boss & mated drill bushing flange
    _add_f(
        PolylineEntity(
            kind="polyline",
            layer="OUTLINE",
            vertices=[(-r_boss, t_base), (r_boss, t_base), (r_boss, z_boss_top), (-r_boss, z_boss_top)],
            closed=True,
            source_id=sid,
        )
    )
    _add_f(
        PolylineEntity(
            kind="polyline",
            layer="OUTLINE",
            vertices=[(-r_bflange, z_boss_top), (r_bflange, z_boss_top), (r_bflange, z_total), (-r_bflange, z_total)],
            closed=True,
            source_id=sid,
        )
    )
    # Central bore cut walls + axis + horizontal envelope axis (`长对正` with top view)
    total_env_idx = _add_f(
        LineEntity(kind="line", layer="OUTLINE", start=(-r_bore, 0.0), end=(-r_bore, z_total), source_id=sid)
    )
    _add_f(LineEntity(kind="line", layer="OUTLINE", start=(r_bore, 0.0), end=(r_bore, z_total), source_id=sid))
    _add_f(LineEntity(kind="line", layer="CENTER", start=(0.0, -4.0), end=(0.0, z_total + 4.0), source_id=sid))
    _add_f(LineEntity(kind="line", layer="CENTER", start=(-half_w * 1.04, t_base / 2.0), end=(half_w * 1.04, t_base / 2.0), source_id=sid))
    pitch_front_idx = _add_f(LineEntity(kind="line", layer="CENTER", start=(-hx, 0.0), end=(hx, 0.0), source_id=sid))

    # Left & Right sectioned counterbores + mated washer + socket cap screw head & shank
    for sx in (-hx, hx):
        _add_f(
            PolylineEntity(
                kind="polyline",
                layer="OUTLINE",
                vertices=[(sx - r_cb, t_base), (sx - r_cb, z_seat), (sx + r_cb, z_seat), (sx + r_cb, t_base)],
                closed=False,
                source_id=sid,
            )
        )
        for x_th in (sx - r_th, sx + r_th):
            _add_f(LineEntity(kind="line", layer="OUTLINE", start=(x_th, 0.0), end=(x_th, z_seat), source_id=sid))
        r_head = r_cb * 0.86
        _add_f(
            PolylineEntity(
                kind="polyline",
                layer="OUTLINE",
                vertices=[(sx - r_head, z_seat), (sx + r_head, z_seat), (sx + r_head, z_washer_top), (sx - r_head, z_washer_top)],
                closed=True,
                source_id=sid,
            )
        )
        _add_f(
            PolylineEntity(
                kind="polyline",
                layer="OUTLINE",
                vertices=[(sx - r_head, z_washer_top), (sx + r_head, z_washer_top), (sx + r_head, z_head_top), (sx - r_head, z_head_top)],
                closed=True,
                source_id=sid,
            )
        )
        _add_f(LineEntity(kind="line", layer="CENTER", start=(sx, -4.0), end=(sx, min(z_total + 3.0, max(t_base, z_head_top) + 2.5)), source_id=sid))

    # `ANSI31` section hatch regions on ALL sliced solid metal webs (base_plate, locating_boss, drill_bushing)
    # Base plate outer webs & counterbore shoulders + inner webs up to central bore
    _add_f(
        HatchEntity(
            kind="hatch",
            layer="HATCH",
            boundary=[
                (-half_w, 0.0),
                (-hx - r_th, 0.0),
                (-hx - r_th, z_seat),
                (-hx - r_cb, z_seat),
                (-hx - r_cb, t_base),
                (-half_w, t_base),
            ],
            pattern="ANSI31",
            source_id=sid,
        )
    )
    _add_f(
        HatchEntity(
            kind="hatch",
            layer="HATCH",
            boundary=[
                (-hx + r_th, 0.0),
                (-r_bore, 0.0),
                (-r_bore, t_base),
                (-hx + r_cb, t_base),
                (-hx + r_cb, z_seat),
                (-hx + r_th, z_seat),
            ],
            pattern="ANSI31",
            source_id=sid,
        )
    )
    _add_f(
        HatchEntity(
            kind="hatch",
            layer="HATCH",
            boundary=[
                (r_bore, 0.0),
                (hx - r_th, 0.0),
                (hx - r_th, z_seat),
                (hx - r_cb, z_seat),
                (hx - r_cb, t_base),
                (r_bore, t_base),
            ],
            pattern="ANSI31",
            source_id=sid,
        )
    )
    _add_f(
        HatchEntity(
            kind="hatch",
            layer="HATCH",
            boundary=[
                (hx + r_th, 0.0),
                (half_w, 0.0),
                (half_w, t_base),
                (hx + r_cb, t_base),
                (hx + r_cb, z_seat),
                (hx + r_th, z_seat),
            ],
            pattern="ANSI31",
            source_id=sid,
        )
    )
    # Locating boss sliced webs `[t_base, z_boss_top]`
    _add_f(
        HatchEntity(
            kind="hatch",
            layer="HATCH",
            boundary=[(-r_boss, t_base), (-r_bore, t_base), (-r_bore, z_boss_top), (-r_boss, z_boss_top)],
            pattern="ANSI31",
            source_id=sid,
        )
    )
    _add_f(
        HatchEntity(
            kind="hatch",
            layer="HATCH",
            boundary=[(r_bore, t_base), (r_boss, t_base), (r_boss, z_boss_top), (r_bore, z_boss_top)],
            pattern="ANSI31",
            source_id=sid,
        )
    )
    # Drill bushing sliced webs `[z_boss_top, z_total]`
    _add_f(
        HatchEntity(
            kind="hatch",
            layer="HATCH",
            boundary=[(-r_bflange, z_boss_top), (-r_bore, z_boss_top), (-r_bore, z_total), (-r_bflange, z_total)],
            pattern="ANSI31",
            source_id=sid,
        )
    )
    _add_f(
        HatchEntity(
            kind="hatch",
            layer="HATCH",
            boundary=[(r_bore, z_boss_top), (r_bflange, z_boss_top), (r_bflange, z_total), (r_bore, z_total)],
            pattern="ANSI31",
            source_id=sid,
        )
    )

    # 2. `top` view (X-Y Plan View, exact X width == `front` -> `长对正`)
    top_base_idx = _add_t(
        PolylineEntity(
            kind="polyline",
            layer="OUTLINE",
            vertices=[(-half_w, -half_d), (half_w, -half_d), (half_w, half_d), (-half_w, half_d)],
            closed=True,
            source_id=sid,
        )
    )
    _add_t(CircularEntity(kind="circular", layer="OUTLINE", center=(0.0, 0.0), radius=r_boss, source_id=sid))
    _add_t(CircularEntity(kind="circular", layer="OUTLINE", center=(0.0, 0.0), radius=r_bflange, source_id=sid))
    bore_top_idx = _add_t(CircularEntity(kind="circular", layer="OUTLINE", center=(0.0, 0.0), radius=r_bore, source_id=sid))
    _add_t(LineEntity(kind="line", layer="CENTER", start=(-half_w * 1.04, 0.0), end=(half_w * 1.04, 0.0), source_id=sid))
    _add_t(LineEntity(kind="line", layer="CENTER", start=(0.0, -half_d * 1.04), end=(0.0, half_d * 1.04), source_id=sid))

    pitch_y_span_idx = _add_t(LineEntity(kind="line", layer="CENTER", start=(hx, -hy), end=(hx, hy), source_id=sid))
    top_left_cb_idx: int | None = None
    for cx_h, cy_h in solved["hole_centers_mm"]:
        cb_idx = _add_t(CircularEntity(kind="circular", layer="OUTLINE", center=(cx_h, cy_h), radius=r_cb, source_id=sid))
        _add_t(CircularEntity(kind="circular", layer="OUTLINE", center=(cx_h, cy_h), radius=r_th, source_id=sid))
        if cx_h < 0.0 and cy_h > 0.0:
            top_left_cb_idx = cb_idx
        elif top_left_cb_idx is None:
            top_left_cb_idx = cb_idx

    # 3. `left` view (Y-Z Side Elevation, exact Z span == `front` `高平齐`, exact Y width == `top` `宽相等`)
    base_left_idx = _add_l(
        PolylineEntity(
            kind="polyline",
            layer="OUTLINE",
            vertices=[(-half_d, 0.0), (half_d, 0.0), (half_d, t_base), (-half_d, t_base)],
            closed=True,
            source_id=sid,
        )
    )
    _add_l(
        PolylineEntity(
            kind="polyline",
            layer="OUTLINE",
            vertices=[(-r_boss, t_base), (r_boss, t_base), (r_boss, z_boss_top), (-r_boss, z_boss_top)],
            closed=True,
            source_id=sid,
        )
    )
    _add_l(
        PolylineEntity(
            kind="polyline",
            layer="OUTLINE",
            vertices=[(-r_bflange, z_boss_top), (r_bflange, z_boss_top), (r_bflange, z_total), (-r_bflange, z_total)],
            closed=True,
            source_id=sid,
        )
    )
    _add_l(LineEntity(kind="line", layer="CENTER", start=(0.0, -4.0), end=(0.0, z_total + 4.0), source_id=sid))
    _add_l(LineEntity(kind="line", layer="CENTER", start=(-half_d * 1.04, t_base / 2.0), end=(half_d * 1.04, t_base / 2.0), source_id=sid))
    for xb in (-r_bore, r_bore):
        _add_l(LineEntity(kind="line", layer="HIDDEN", start=(xb, 0.0), end=(xb, z_total), source_id=sid))
    for sy in (-hy, hy):
        _add_l(LineEntity(kind="line", layer="HIDDEN", start=(sy - r_cb, z_seat), end=(sy - r_cb, t_base), source_id=sid))
        _add_l(LineEntity(kind="line", layer="HIDDEN", start=(sy + r_cb, z_seat), end=(sy + r_cb, t_base), source_id=sid))
        _add_l(LineEntity(kind="line", layer="HIDDEN", start=(sy - r_th, 0.0), end=(sy - r_th, z_seat), source_id=sid))
        _add_l(LineEntity(kind="line", layer="HIDDEN", start=(sy + r_th, 0.0), end=(sy + r_th, z_seat), source_id=sid))

    assert top_left_cb_idx is not None
    # Distribute 1 vertical + 1 horizontal linear dimension per view so zero extension-line collisions occur
    dims = [
        {
            "kind": "linear",
            "value": z_total,
            "source_id": sid,
            "owner_view": "front",
            "target_entity_index": total_env_idx,
            "orientation": "vertical",
            "param_key": "total_assembled_height",
            "origin": "derived",
        },
        {
            "kind": "linear",
            "value": cfg.hole_pitch_x,
            "source_id": sid,
            "owner_view": "front",
            "target_entity_index": pitch_front_idx,
            "orientation": "horizontal",
            "param_key": "hole_pitch_x",
            "origin": "user_specified",
        },
        {
            "kind": "linear",
            "value": cfg.base_width,
            "source_id": sid,
            "owner_view": "top",
            "target_entity_index": top_base_idx,
            "orientation": "horizontal",
            "param_key": "base_width",
            "origin": "user_specified",
        },
        {
            "kind": "linear",
            "value": cfg.hole_pitch_y,
            "source_id": sid,
            "owner_view": "top",
            "target_entity_index": pitch_y_span_idx,
            "orientation": "vertical",
            "param_key": "hole_pitch_y",
            "origin": "user_specified",
        },
        {
            "kind": "diameter",
            "value": cfg.bushing_bore_diameter,
            "source_id": sid,
            "owner_view": "top",
            "target_entity_index": bore_top_idx,
            "orientation": "diameter",
            "tolerance_upper": 0.021,
            "tolerance_lower": 0.0,
            "param_key": "bushing_bore_diameter",
            "origin": "user_specified",
        },
        {
            "kind": "diameter",
            "value": float(solved["cbore_diameter_mm"]),
            "source_id": sid,
            "owner_view": "top",
            "target_entity_index": top_left_cb_idx,
            "orientation": "diameter",
            "prefix": f"4×⌀{solved['through_diameter_mm']:g}/沉孔⌀",
            "suffix": f"×{solved['cbore_depth_mm']:g}",
            "param_key": "counterbore_seat",
            "origin": "derived",
        },
        {
            "kind": "linear",
            "value": cfg.base_thickness,
            "source_id": sid,
            "owner_view": "left",
            "target_entity_index": base_left_idx,
            "orientation": "vertical",
            "param_key": "base_thickness",
            "origin": "user_specified",
        },
        {
            "kind": "linear",
            "value": cfg.base_depth,
            "source_id": sid,
            "owner_view": "left",
            "target_entity_index": base_left_idx,
            "orientation": "horizontal",
            "param_key": "base_depth",
            "origin": "user_specified",
        },
    ]

    chosen_scale = (
        "1:2"
        if (cfg.base_width + cfg.base_depth > 480.0 or cfg.base_width > 300.0 or cfg.base_depth > 210.0)
        else "1:1"
    )
    spec_dict = {
        "schema_version": "1.0",
        "project": {
            "name": cfg.project_name,
            "drawing_number": cfg.drawing_number,
            "drawing_type": "assembly",
        },
        "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
        "sheet": {
            "size": "A2",
            "orientation": "landscape",
            "scale": chosen_scale,
            "title_block_language": "zh",
        },
        "requirements": {
            "views": ["front", "top", "left"],
            "technical_notes": [
                {"text": f"1. 紧固件装配规格：{solved['fastener_spec_str']} 配 {solved['washer_spec_str']}。", "source_id": sid},
                {"text": f"2. 安装孔沉孔规格：{solved['cbore_callout_str']}，夹紧余厚 {solved['clamped_web_mm']:g} mm。", "source_id": sid},
            ],
        },
        "geometry": {
            "parameters": {
                "part_family": "drilling_jig_assembly",
                "base_width": cfg.base_width,
                "base_depth": cfg.base_depth,
                "base_thickness": cfg.base_thickness,
                "hole_pitch_x": cfg.hole_pitch_x,
                "hole_pitch_y": cfg.hole_pitch_y,
                "fastener_size": cfg.fastener_size,
                "screw_length_mm": solved["screw_length_mm"],
                "cbore_depth_mm": solved["cbore_depth_mm"],
                "total_assembled_height_mm": z_total,
            },
            "sections": [{"name": "A-A", "owner_view": "front", "plane": "XZ_bolt_and_axis"}],
            "entities": [e.model_dump(mode="json") for e in entities],
            "view_entity_indices": {"front": front_indices, "top": top_indices, "left": left_indices},
        },
        "dimensions": dims,
        "parts_list": [
            {
                "item": row["item"],
                "quantity": row["quantity"],
                "material": row["material"],
                "source_id": sid,
            }
            for row in solved["bom_rows"]
        ],
        "provenance": [
            {"id": sid, "file": "fixture-change-engine", "locator": cfg.drawing_number, "confidence": 1.0}
        ],
        "validation": {"missing": [], "conflicts": [], "assumptions": []},
    }
    return DrawingSpec.model_validate(spec_dict)


def _verify_reopened_fixture_deliverables(
    cfg: DrillingJigConfig,
    solved: dict[str, Any],
    bundle_3d: Mapping[str, Any],
    dxf_2d_path: Path,
) -> dict[str, Any]:
    """Reopen 3D multi-part `.glb`/`.step` + 2D `.dxf` on disk to verify mates, fastener engagement, dims, and BOM."""
    from .assembly_mates import verify_fastener_stack_independently, verify_mates_from_exported_3d

    audit_3d = bundle_3d["audit_3d"]
    parts_by_name = {p["part_name"]: p for p in audit_3d.get("parts", [])}
    jig_stack_span_ok = (
        "base_plate" in parts_by_name
        and "drill_bushing" in parts_by_name
        and isclose(
            float(parts_by_name["drill_bushing"]["bbox_mm"][5]) - float(parts_by_name["base_plate"]["bbox_mm"][2]),
            float(solved["total_assembled_height_mm"]),
            abs_tol=0.05,
        )
    )
    solid_3d_ok = (
        bundle_3d["status"] == "passed"
        and audit_3d["watertight"] is True
        and int(audit_3d["open_boundary_edges"]) == 0
        and float(audit_3d["volume_rel_error"]) < 0.025
        and jig_stack_span_ok
    )

    mate_specs = [
        {"mate_id": m["mate_id"], "kind": m["kind"], "parent": m["parent"], "child": m["child"]}
        for m in solved["mates"]
    ]
    mate_check = verify_mates_from_exported_3d(
        Path(bundle_3d["glb_path"]),
        mate_specs,
        step_path=Path(bundle_3d["step_path"]),
    )
    solved["mates"] = mate_check["mates"]
    solved["mate_verification"] = {
        "verified": mate_check["verified"],
        "status": mate_check["status"],
        "summary_zh": mate_check["summary_zh"],
        "format_verifications": mate_check["format_verifications"],
        "exported_glb_parts": mate_check["exported_glb_parts"],
        "exported_step_parts": mate_check["exported_step_parts"],
    }

    fastener_check = verify_fastener_stack_independently(
        standard_kind="blind_socket_cap_gbt70",
        fastener_spec_str=str(solved["fastener_spec_str"]),
        selected_length_mm=solved["screw_length_mm"],
        grip_thickness_mm=float(solved["clamped_web_mm"]),
        washer_stack_mm=float(solved["washer_thickness_mm"]),
        min_required_engagement_or_protrusion_mm=float(solved["min_subplate_engagement_mm"]),
    )

    from .assembly_mates import verify_2d_coupled_parameters_from_dxf

    doc = ezdxf.readfile(dxf_2d_path)
    msp = doc.modelspace()
    hatches = list(msp.query("HATCH"))
    dims = list(msp.query("DIMENSION"))
    texts = [str(e.dxf.get("text", "")).strip() for e in msp if e.dxftype() == "TEXT"]
    balloons = [e for e in msp if e.dxftype() == "LEADER"]

    dim_texts = [str(d.dxf.get("text", "")).strip() for d in dims]
    jig_expected_2d = [
        {"param_name": "base_width", "kind": "linear_and_dim", "expected": cfg.base_width},
        {"param_name": "base_depth", "kind": "linear_and_dim", "expected": cfg.base_depth},
        {"param_name": "base_thickness", "kind": "linear_and_dim", "expected": cfg.base_thickness},
        {"param_name": "boss_diameter", "kind": "linear_and_callout", "expected": cfg.boss_diameter, "text_token": f"⌀{cfg.boss_diameter:g}"},
        {"param_name": "boss_height", "kind": "linear_and_callout", "expected": cfg.boss_height, "text_token": f"×{cfg.boss_height:g}"},
        {"param_name": "bushing_bore_diameter", "kind": "circle_and_dim", "expected": cfg.bushing_bore_diameter},
        {"param_name": "bushing_flange_thickness", "kind": "linear_and_callout", "expected": cfg.bushing_flange_thickness, "text_token": f"×{cfg.bushing_flange_thickness:g}"},
        {"param_name": "hole_pitch_x", "kind": "linear_and_dim", "expected": cfg.hole_pitch_x},
        {"param_name": "hole_pitch_y", "kind": "linear_and_dim", "expected": cfg.hole_pitch_y},
        {
            "param_name": "mounting_holes",
            "kind": "rect_counterbore_pattern",
            "expected": 4,
            "through_diameter_mm": float(solved["through_diameter_mm"]),
            "cbore_diameter_mm": float(solved["cbore_diameter_mm"]),
            "central_bore_diameter_mm": cfg.bushing_bore_diameter,
            "hole_pitch_x_mm": cfg.hole_pitch_x,
            "hole_pitch_y_mm": cfg.hole_pitch_y,
            "base_width_mm": cfg.base_width,
            "base_depth_mm": cfg.base_depth,
        },
        {"param_name": "total_assembled_height", "kind": "linear_and_dim", "expected": float(solved["total_assembled_height_mm"])},
    ]
    from cad_skill_core.inspection.tolerance_and_dfm import _detect_dxf_view_scale

    detected_scale = _detect_dxf_view_scale(doc)
    inv_sheet_scale = (1.0 / detected_scale) if detected_scale > 1e-6 else 1.0
    coupled_2d_readback = verify_2d_coupled_parameters_from_dxf(
        dxf_2d_path,
        inv_sheet_scale=inv_sheet_scale,
        expected_checks=jig_expected_2d,
    )

    section_hatch_ok = len(hatches) >= 4
    dims_synced_ok = bool(
        coupled_2d_readback["passed"]
        and any(f"×{solved['cbore_depth_mm']:g}" in dt for dt in dim_texts)
    )
    bom_synced_ok = (
        fastener_check["passed"]
        and any(str(solved["fastener_spec_str"]) in t for t in texts)
        and any(str(solved["washer_spec_str"]) in t for t in texts)
        and any(f"{cfg.base_width:g}×{cfg.base_depth:g}×{cfg.base_thickness:g}" in t for t in texts)
        and len(balloons) >= 5
    )
    mates_exact = bool(mate_check["verified"] and mate_check["passed"])

    return {
        "solid_3d_watertight_and_volume_ok": solid_3d_ok,
        "mates_verified_from_exported_parts": mate_check["verified"],
        "mates_verification_status": mate_check["status"],
        "mates_zero_residual_ok": mates_exact,
        "deliverable_format_checks": {
            fmt: {
                "file_exists": fv["file_exists"],
                "parts_complete": fv["parts_complete"],
                "geometry_measured": fv["geometry_measured"],
                "mates_passed": fv["mates_passed"],
                "status": fv["status"],
            }
            for fmt, fv in mate_check["format_verifications"].items()
        },
        "fastener_spec_available_ok": fastener_check["fastener_spec_available"],
        "fastener_engagement_or_protrusion_ok": fastener_check["passed"],
        "fastener_independent_check": fastener_check,
        "section_2d_hatch_ok": section_hatch_ok,
        "dimensions_2d_synced_ok": dims_synced_ok,
        "coupled_2d_readback": coupled_2d_readback,
        "bom_and_balloons_synced_ok": bom_synced_ok,
        "hatch_count": len(hatches),
        "dimension_count": len(dims),
        "leader_balloon_count": len(balloons),
        "passed": bool(
            solid_3d_ok
            and mates_exact
            and fastener_check["passed"]
            and section_hatch_ok
            and dims_synced_ok
            and bom_synced_ok
        ),
    }


def _build_impact_explanations(
    before_cfg: DrillingJigConfig | None,
    before_solved: Mapping[str, Any] | None,
    after_cfg: DrillingJigConfig,
    after_solved: Mapping[str, Any],
    deltas: Mapping[str, tuple[Any, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Produce itemized `auto_updated_items`, `engineer_confirmation_required`, and uncoupled missed-item count."""
    if before_cfg is None or before_solved is None or not deltas:
        return [], [], 0

    auto_updated: list[dict[str, Any]] = []
    confirm_needed: list[dict[str, Any]] = []
    uncoupled_missed = 0

    if "base_thickness" in deltas:
        old_t, new_t = deltas["base_thickness"]
        dt = float(new_t) - float(old_t)
        auto_updated.extend(
            [
                {
                    "category": "3d_and_section_base_thickness",
                    "before": f"{old_t:g} mm",
                    "after": f"{new_t:g} mm",
                    "detail_zh": f"夹具体底板厚度更新（{old_t:g} → {new_t:g} mm），三维 STEP/GLB 基体与二维 A-A 剖视图剖面高度同步重算。",
                },
                {
                    "category": "mated_components_z_reposition",
                    "before": f"总高 {before_solved['total_assembled_height_mm']:g} mm",
                    "after": f"总高 {after_solved['total_assembled_height_mm']:g} mm",
                    "detail_zh": (
                        f"按顶面贴合约束（face_contact），中央定位凸台顶面与快换钻套沿 +Z 平移 {dt:+g} mm "
                        f"（装配总高标注同步更新为 {after_solved['total_assembled_height_mm']:g} mm）。"
                    ),
                },
                {
                    "category": "counterbore_seat_and_clamping_web",
                    "before": f"沉孔深 {before_solved['cbore_depth_mm']:g} mm / 夹紧余厚 {before_solved['clamped_web_mm']:g} mm",
                    "after": f"沉孔深 {after_solved['cbore_depth_mm']:g} mm / 夹紧余厚 {after_solved['clamped_web_mm']:g} mm",
                    "detail_zh": (
                        f"保持国标螺钉头沉入深度 {after_solved['cbore_depth_mm']:g} mm，沉孔台阶面 Z 坐标移至 "
                        f"{after_solved['cbore_seat_z_mm']:g} mm，孔底夹紧余厚增至 {after_solved['clamped_web_mm']:g} mm。"
                    ),
                },
                {
                    "category": "fastener_length_and_bom",
                    "before": before_solved["fastener_spec_str"],
                    "after": after_solved["fastener_spec_str"],
                    "detail_zh": (
                        f"因夹紧厚度变化 {dt:+g} mm，螺钉按 GB/T 70.1 标准长度系列自动由 "
                        f"{before_solved['fastener_spec_str']} 更新为 {after_solved['fastener_spec_str']}，并同步写入二维明细表第 4 项。"
                    ),
                },
            ]
        )
        uncoupled_missed += 5  # 3D solid, 2D section hatch, total-height dim, screw length, BOM row #1 & #4
        deep_cb = round(float(before_solved["cbore_depth_mm"]) + max(0.0, dt), 4)
        std_cb = round(float(_GBT70_FASTENER_TABLE[after_cfg.fastener_size]["default_cbore_depth"]), 4)
        confirm_needed.extend(
            [
                {
                    "item_id": "confirm_counterbore_depth_policy",
                    "affected_feature": "沉孔深度策略 (cbore_depth)",
                    "current_handling_zh": f"已按标准螺钉头高保持沉孔深 {after_solved['cbore_depth_mm']:g} mm 并加长螺钉至 {after_solved['fastener_spec_str']}",
                    "engineer_question_zh": (
                        f"是否维持沉孔深 {after_solved['cbore_depth_mm']:g} mm（换用 {after_solved['fastener_spec_str']}），"
                        f"还是将沉孔同步加深至 {deep_cb:g} mm 以继续沿用库存 {before_solved['fastener_spec_str']}？"
                    ),
                    "decision_options": [
                        {
                            "option_id": "keep_std_cbore_upgrade_screw",
                            "label_zh": f"保持标准沉孔深 {std_cb:g} mm（换用 {after_solved['fastener_spec_str']}）",
                            "parameter_updates": {"cbore_depth_override_mm": std_cb},
                        },
                        {
                            "option_id": "deepen_cbore_keep_stock_screw",
                            "label_zh": f"加深沉孔至 {deep_cb:g} mm（沿用库存 {before_solved['fastener_spec_str']}）",
                            "parameter_updates": {"cbore_depth_override_mm": deep_cb},
                        },
                    ],
                },
                {
                    "item_id": "confirm_subplate_blind_tap_depth",
                    "affected_feature": "下置机床台面螺孔有效旋合与盲孔深度",
                    "current_handling_zh": f"所选 {after_solved['fastener_spec_str']} 伸出底板下表面 {after_solved['actual_subplate_engagement_mm']:g} mm",
                    "engineer_question_zh": (
                        f"请核对配装底座/工作台螺孔有效螺纹深度是否 ≥ {after_solved['actual_subplate_engagement_mm'] + 2.0:g} mm，防止拧紧顶底。"
                    ),
                    "decision_options": [],
                },
            ]
        )

    if "hole_pitch_x" in deltas or "hole_pitch_y" in deltas:
        auto_updated.append(
            {
                "category": "mounting_hole_pitch_and_mates",
                "before": f"{before_cfg.hole_pitch_x:g}×{before_cfg.hole_pitch_y:g} mm",
                "after": f"{after_cfg.hole_pitch_x:g}×{after_cfg.hole_pitch_y:g} mm",
                "detail_zh": (
                    f"四角沉头安装孔、弹簧垫圈与内六角螺钉同轴坐标同步移至 ±{after_cfg.hole_pitch_x/2:g}×±{after_cfg.hole_pitch_y/2:g} mm，"
                    "三维实体、A-A 剖视孔位与俯视图孔距标注已同步更新。"
                ),
            }
        )
        uncoupled_missed += 4  # 3D counterbores, 2D section pockets, 2D top holes, pitch dimension
        confirm_needed.append(
            {
                "item_id": "confirm_subplate_t_slot_and_edge_wall",
                "affected_feature": "机床台面配装孔距对正与底板边距余量",
                "current_handling_zh": f"横向最小沉孔边距壁厚实测为 {after_solved['edge_ligament_x_mm']:g} mm",
                "engineer_question_zh": (
                    f"孔距改为 {after_cfg.hole_pitch_x:g}×{after_cfg.hole_pitch_y:g} mm 后，请确认下置工作台螺孔/T型槽中心距已同步匹配。"
                ),
            }
        )

    if "fastener_size" in deltas:
        auto_updated.extend(
            [
                {
                    "category": "counterbore_standard_upgrade",
                    "before": before_solved["cbore_callout_str"],
                    "after": after_solved["cbore_callout_str"],
                    "detail_zh": (
                        f"按 GB/T 70.1 将通孔与沉孔由 {before_solved['cbore_callout_str']} 同步升级为 "
                        f"{after_solved['cbore_callout_str']}，重算沉孔台阶与俯视沉孔标注。"
                    ),
                },
                {
                    "category": "fastener_and_washer_bom_upgrade",
                    "before": f"{before_solved['fastener_spec_str']} + {before_solved['washer_spec_str']}",
                    "after": f"{after_solved['fastener_spec_str']} + {after_solved['washer_spec_str']}",
                    "detail_zh": "自动重选螺钉长度与弹簧垫圈规格，并同步更新明细表第 4、5 项及技术要求。",
                },
            ]
        )
        uncoupled_missed += 4  # 3D counterbore dia/depth, 2D section/top holes, cbore callout dim, BOM rows #4 & #5
        confirm_needed.append(
            {
                "item_id": "confirm_wrench_clearance_and_preload_torque",
                "affected_feature": "内六角扳手空间、中央凸台净距与拧紧力矩",
                "current_handling_zh": f"沉孔外缘距中央定位凸台实测净距 {after_solved['boss_to_cbore_clearance_mm']:g} mm",
                "engineer_question_zh": (
                    f"紧固件升至 {after_cfg.fastener_size}（8.8级）后，请确认配装件螺纹规格同步改为 {after_cfg.fastener_size} 并校核装配拧紧力矩。"
                ),
            }
        )

    return auto_updated, confirm_needed, uncoupled_missed


def propagate_fixture_engineering_change(
    output_dir: Path | str,
    *,
    assembly_family: str = "drilling_jig",
    baseline_config: BaseModel | Mapping[str, Any] | None = None,
    change_prompt: str = "",
    parameter_updates: Mapping[str, Any] | None = None,
    render_lock: Any = None,
) -> dict[str, Any]:
    """Execute one baseline build or coupled engineering change on an assembly family and verify all outputs."""
    if assembly_family in {"flange_bolted_joint", "bearing_cap_assembly"}:
        from .assembly_mates import propagate_generalized_assembly_change

        normalized_baseline = (
            baseline_config.model_dump()
            if isinstance(baseline_config, BaseModel)
            else (baseline_config if isinstance(baseline_config, Mapping) else None)
        )
        return propagate_generalized_assembly_change(
            output_dir,
            assembly_family=assembly_family,  # type: ignore[arg-type]
            baseline_config=normalized_baseline,
            change_prompt=change_prompt,
            parameter_updates=parameter_updates,
            render_lock=render_lock,
        )

    out = Path(output_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)

    base_cfg = (
        baseline_config
        if isinstance(baseline_config, DrillingJigConfig)
        else DrillingJigConfig.model_validate(
            baseline_config.model_dump()
            if isinstance(baseline_config, BaseModel)
            else (baseline_config or {})
        )
    )
    is_initial = not (change_prompt or "").strip() and not parameter_updates
    if is_initial:
        active_cfg = base_cfg
        deltas: dict[str, tuple[Any, Any]] = {}
        dag_plan = {
            "rebuilt_steps": [n["step_id"] for n in FEATURE_DEPENDENCY_DAG],
            "reused_steps": [],
        }
        before_solved = None
    else:
        before_solved = solve_fixture_mates_and_derived_state(base_cfg)
        active_cfg, deltas = parse_fixture_change_request(
            base_cfg,
            change_prompt=change_prompt,
            parameter_updates=parameter_updates,
        )
        dag_plan = compute_dirty_and_reused_steps(list(deltas.keys()))

    solved = solve_fixture_mates_and_derived_state(active_cfg)

    # 1. Build & verify multi-part 3D STEP/GLB/STL assembly solids
    from .assembly_mates import export_and_audit_assembly_parts_3d

    parts_3d = _build_fixture_3d_parts(active_cfg, solved, circle_segments=48)
    dir_3d = out / "solid3d"
    bundle_3d = export_and_audit_assembly_parts_3d(
        parts_3d,
        dir_3d,
        assembly_name=active_cfg.project_name,
        drawing_number=active_cfg.drawing_number,
        render_lock=render_lock,
    )

    # 2. Build & verify 2D A-A Sectioned Assembly Sheet + BOM (`sheet2d.dxf`)
    spec_2d = _build_fixture_2d_assembly_spec(active_cfg, solved)
    task_2d = out / "s2d"
    (task_2d / "input").mkdir(parents=True, exist_ok=True)
    (task_2d / "work").mkdir(parents=True, exist_ok=True)
    save_spec(spec_2d, task_2d / "input" / "drawing-spec.json")
    opts_2d = PipelineOptions(
        run_autocad=False,
        max_repair_iterations=3,
        standard_profile="gb-heavy-machinery",
    )
    if render_lock is not None:
        with render_lock:
            pipe_res = run_task(task_2d, options=opts_2d)
    else:
        pipe_res = run_task(task_2d, options=opts_2d)
    sheet_dxf = out / "sheet2d.dxf"
    sheet_png = out / "sheet2d.png"
    sheet_svg = out / "sheet2d.svg"
    sheet_dxf.write_bytes((task_2d / "output" / "drawing.dxf").read_bytes())
    sheet_png.write_bytes((task_2d / "output" / "drawing.png").read_bytes())
    sheet_svg.write_bytes((task_2d / "output" / "drawing.svg").read_bytes())

    # 3. Reopen artifacts on disk to verify cross-representation consistency
    verification = _verify_reopened_fixture_deliverables(active_cfg, solved, bundle_3d, sheet_dxf)
    auto_updated, confirm_needed, uncoupled_missed = _build_impact_explanations(
        None if is_initial else base_cfg,
        before_solved,
        active_cfg,
        solved,
        deltas,
    )

    state_file = out / "fixture-state.json"
    failure_reasons: list[str] = []
    if not solved["fastener_available"]:
        err_msg = str(solved.get("selection_error_zh") or "紧固件无可用国标规格")
        failure_reasons.append(err_msg)
        if not any(item.get("item_id") == "confirm_fastener_length_unavailable" for item in confirm_needed):
            confirm_needed.insert(
                0,
                {
                    "item_id": "confirm_fastener_length_unavailable",
                    "affected_feature": "内六角螺钉标准长度与有效旋合边界",
                    "current_handling_zh": err_msg,
                    "engineer_question_zh": "请调整沉孔深度、升级紧固件直径规格或改用全螺纹定制双头螺柱以满足有效螺纹旋合长度。",
                    "decision_options": [],
                },
            )
    elif not verification["passed"]:
        if not verification["fastener_independent_check"].get("passed", True):
            failure_reasons.append(str(verification["fastener_independent_check"].get("reason_zh") or "紧固件旋合长度复核未通过"))
        missing_2d = verification.get("coupled_2d_readback", {}).get("missing_or_stale_parameters") or []
        if missing_2d:
            failure_reasons.append(f"二维图纸尺寸/标注回读不一致: {', '.join(str(x) for x in missing_2d)}")
        if not verification.get("solid_3d_watertight_and_volume_ok", True):
            failure_reasons.append("三维实体水密性或体积校验未通过")
        if not verification.get("mates_zero_residual_ok", True):
            failure_reasons.append("三维装配约束零残差校验未通过")
        if not verification.get("bom_and_balloons_synced_ok", True):
            failure_reasons.append("二维明细表 (BOM) 或序号球标同步校验未通过")
        if not failure_reasons:
            failure_reasons.append("三维/二维装配耦合复核未通过")

    report = {
        "schema_version": "cad-fixture-change/v1",
        "assembly_family": "drilling_jig",
        "status": "passed" if (pipe_res.status in {"passed", "partial", "complete"} and verification["passed"]) else "failed",
        "failure_reasons": failure_reasons,
        "change_prompt": change_prompt,
        "changed_parameters": {k: {"before": v[0], "after": v[1]} for k, v in deltas.items()},
        "dependency_dag": list(FEATURE_DEPENDENCY_DAG),
        "rebuilt_steps": dag_plan["rebuilt_steps"],
        "reused_steps": dag_plan["reused_steps"],
        "config": active_cfg.model_dump(mode="json"),
        "solved_state": solved,
        "auto_updated_items": auto_updated,
        "engineer_confirmation_required": confirm_needed,
        "uncoupled_missed_updates_prevented": uncoupled_missed,
        "manual_geometric_patches_needed": 0 if verification["passed"] else 1,
        "verification": verification,
        "deliverables": {
            "step_3d_path": str((dir_3d / "model.step").resolve()),
            "glb_3d_path": str((dir_3d / "model.glb").resolve()),
            "iso_png_path": str((dir_3d / "iso.png").resolve()),
            "sheet_2d_dxf_path": str(sheet_dxf.resolve()),
            "sheet_2d_png_path": str(sheet_png.resolve()),
            "sheet_2d_svg_path": str(sheet_svg.resolve()),
            "sheet_2d_sha256": sha256_file(sheet_dxf),
        },
    }
    state_file.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def run_three_round_fixture_change_acceptance(
    workspace_dir: Path | str,
    *,
    render_lock: Any = None,
) -> dict[str, Any]:
    """Run the 3-round Drilling Jig continuous change benchmark:
    v0 Baseline -> Round 1 (+5 mm baseplate) -> Round 2 (112×64 mm hole pitch) -> Round 3 (M10 fasteners).
    """
    ws = Path(workspace_dir).expanduser().resolve()
    ws.mkdir(parents=True, exist_ok=True)

    r0 = propagate_fixture_engineering_change(ws / "r0", render_lock=render_lock)
    cfg0 = DrillingJigConfig.model_validate(r0["config"])

    r1 = propagate_fixture_engineering_change(
        ws / "r1",
        baseline_config=cfg0,
        change_prompt="把这套夹具的底板加厚 5 mm",
        render_lock=render_lock,
    )
    cfg1 = DrillingJigConfig.model_validate(r1["config"])

    r2 = propagate_fixture_engineering_change(
        ws / "r2",
        baseline_config=cfg1,
        change_prompt="把安装孔孔距改为 112×64 mm",
        render_lock=render_lock,
    )
    cfg2 = DrillingJigConfig.model_validate(r2["config"])

    r3 = propagate_fixture_engineering_change(
        ws / "r3",
        baseline_config=cfg2,
        change_prompt="把紧固件规格升级为 M10",
        render_lock=render_lock,
    )

    rounds = [r1, r2, r3]
    summary = {
        "schema_version": "cad-fixture-3round-eval/v1",
        "baseline": {
            "base_thickness_mm": r0["config"]["base_thickness"],
            "hole_pitch_mm": [r0["config"]["hole_pitch_x"], r0["config"]["hole_pitch_y"]],
            "fastener_spec": r0["solved_state"]["fastener_spec_str"],
            "passed": r0["status"] == "passed",
        },
        "rounds": [
            {
                "round": idx,
                "change_prompt": r["change_prompt"],
                "changed_parameters": r["changed_parameters"],
                "rebuilt_steps": r["rebuilt_steps"],
                "reused_steps": r["reused_steps"],
                "fastener_spec_after": r["solved_state"]["fastener_spec_str"],
                "cbore_callout_after": r["solved_state"]["cbore_callout_str"],
                "total_height_mm_after": r["solved_state"]["total_assembled_height_mm"],
                "auto_updated_count": len(r["auto_updated_items"]),
                "engineer_confirmation_count": len(r["engineer_confirmation_required"]),
                "uncoupled_missed_updates_prevented": r["uncoupled_missed_updates_prevented"],
                "manual_geometric_patches_needed": r["manual_geometric_patches_needed"],
                "verification": r["verification"],
                "deliverables": r["deliverables"],
                "passed": r["status"] == "passed",
            }
            for idx, r in enumerate(rounds, start=1)
        ],
        "total_uncoupled_missed_updates_prevented": sum(r["uncoupled_missed_updates_prevented"] for r in rounds),
        "total_manual_geometric_patches_needed": sum(r["manual_geometric_patches_needed"] for r in rounds),
        "passed": bool(r0["status"] == "passed" and all(r["status"] == "passed" for r in rounds)),
    }
    (ws / "three-round-fixture-report.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return summary


def apply_fixture_dfm_remediation_patches(
    target_cfg: DrillingJigConfig | Mapping[str, Any],
    patches: Sequence[Mapping[str, Any]],
    *,
    output_dir: Path | str | None = None,
    min_wall_mm: float = 4.0,
    min_floor_mm: float = 4.0,
    max_hole_ld: float = 6.0,
) -> dict[str, Any]:
    """Apply 3D/2D DFM remediation patches onto `DrillingJigConfig` and verify closed-loop DFM compliance."""
    from cad_skill_core.inspection.brep_dfm import analyze_brep_dfm
    from cad_skill_core.modeling3d.exporters import export_step

    data = (
        target_cfg.model_dump()
        if isinstance(target_cfg, DrillingJigConfig)
        else {k: v for k, v in dict(target_cfg).items() if k in DrillingJigConfig.model_fields}
    )
    base_defaults = DrillingJigConfig().model_dump()
    base_defaults.update(data)
    data = base_defaults

    applied: list[dict[str, Any]] = []
    ft = _GBT70_FASTENER_TABLE[str(data.get("fastener_size", "M8"))]
    cb_d = float(ft["cbore_d"])
    cb_depth = float(
        data["cbore_depth_override_mm"]
        if data.get("cbore_depth_override_mm") is not None
        else ft["default_cbore_depth"]
    )

    for p in patches:
        rule = str(p.get("expected_resolved_rule") or p.get("issue_code") or "")
        delta = abs(float(p.get("param_delta_mm") or p.get("required_wall_gain_mm") or 0.0))
        for uk, uv in (p.get("suggested_parameter_updates") or {}).items():
            if uk in data:
                data[uk] = uv
                applied.append({"parameter": uk, "new_value": uv, "rule": rule or "explicit"})

        if rule in {"THIN_WALL_3D", "DFM_THIN_WALL_RISK", "DFM_HOLE_EDGE_MARGIN_LOW"}:
            req_w = float(data["hole_pitch_x"]) + cb_d + 2.0 * (min_wall_mm + 0.5)
            req_d = float(data["hole_pitch_y"]) + cb_d + 2.0 * (min_wall_mm + 0.5)
            if float(data["base_width"]) < req_w:
                data["base_width"] = round(max(req_w, float(data["base_width"]) + 2.0 * max(delta, 0.5)), 3)
                applied.append({"parameter": "base_width", "new_value": data["base_width"], "rule": rule})
            if float(data["base_depth"]) < req_d:
                data["base_depth"] = round(max(req_d, float(data["base_depth"]) + 2.0 * max(delta, 0.5)), 3)
                applied.append({"parameter": "base_depth", "new_value": data["base_depth"], "rule": rule})
            req_boss = float(data["bushing_bore_diameter"]) + 2.0 * max(min_wall_mm + 0.5, 3.5)
            if float(data["boss_diameter"]) < req_boss:
                data["boss_diameter"] = round(req_boss, 3)
                applied.append({"parameter": "boss_diameter", "new_value": data["boss_diameter"], "rule": rule})

        elif rule == "BLIND_HOLE_THIN_FLOOR":
            req_t = cb_depth + max(min_floor_mm + 0.5, 3.5)
            if float(data["base_thickness"]) < req_t:
                data["base_thickness"] = round(max(req_t, float(data["base_thickness"]) + max(delta, 0.5)), 3)
                applied.append({"parameter": "base_thickness", "new_value": data["base_thickness"], "rule": rule})

        elif rule in {"DEEP_HOLE_LD_RATIO", "DFM_DEEP_HOLE_RATIO_HIGH"}:
            bore = float(data["bushing_bore_diameter"])
            if float(data["base_thickness"]) / max(bore, 0.1) > max_hole_ld:
                new_bore = round(float(data["base_thickness"]) / (0.88 * max_hole_ld), 3)
                data["bushing_bore_diameter"] = new_bore
                data["boss_diameter"] = max(float(data["boss_diameter"]), round(new_bore + 2.0 * max(min_wall_mm, 4.0), 3))
                data["bushing_flange_diameter"] = max(float(data["bushing_flange_diameter"]), round(new_bore + 8.0, 3))
                applied.append({"parameter": "bushing_bore_diameter", "new_value": new_bore, "rule": rule})

        elif rule == "INTERNAL_CORNER_RADIUS":
            data["corner_radius"] = round(float(data["corner_radius"]) + max(delta, 0.5), 3)
            applied.append({"parameter": "corner_radius", "new_value": data["corner_radius"], "rule": rule})

    healed_cfg = DrillingJigConfig.model_validate(data)
    solved = solve_fixture_mates_and_derived_state(healed_cfg)
    parts_3d = _build_fixture_3d_parts(healed_cfg, solved, circle_segments=48)
    base_plate_mesh = parts_3d[0][1]

    prop_report: dict[str, Any] | None = None
    out_step_path: str | None = None
    if output_dir is not None:
        out_p = Path(output_dir).expanduser().resolve()
        if out_p.suffix.lower() in {".step", ".stp"}:
            export_step(base_plate_mesh, out_p, part_name="healed_base_plate")
            out_step_path = str(out_p)
        else:
            prop_report = propagate_fixture_engineering_change(out_p, baseline_config=healed_cfg)
            bp_step = out_p / "healed_base_plate.step"
            export_step(base_plate_mesh, bp_step, part_name="healed_base_plate")
            out_step_path = str(bp_step)

    reaudit = analyze_brep_dfm(
        base_plate_mesh,
        min_wall_mm=min_wall_mm,
        min_floor_mm=min_floor_mm,
        max_hole_ld=max_hole_ld,
        min_internal_radius_mm=0.0,
    )
    passed = reaudit["violation_count"] == 0 and (prop_report is None or prop_report["status"] == "passed")
    return {
        "schema": "cad-dfm-remediation-result/v1",
        "target_kind": "fixture_parametric_3d",
        "status": "passed" if passed else "failed",
        "passed": passed,
        "healed_config": healed_cfg.model_dump(mode="json"),
        "applied_patch_count": len(applied),
        "applied_patches": applied,
        "before_violation_count": len(patches),
        "after_violation_count": int(reaudit["violation_count"]),
        "remaining_violations": reaudit["violations"],
        "output_path": out_step_path,
        "fixture_change_report": prop_report,
        "reaudit_report": reaudit,
    }


def apply_dfm_remediation_patches(
    target: Any,
    patches: Sequence[Mapping[str, Any]],
    *,
    mode: str = "auto",
    output_path: Path | str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Unified closed-loop DFM remediation entry point re-exported on `fixture_change_engine`."""
    from cad_skill_core.inspection.brep_dfm import (
        apply_dfm_remediation_patches as _apply_patches,
    )

    return _apply_patches(target, patches, mode=mode, output_path=output_path, **kwargs)

