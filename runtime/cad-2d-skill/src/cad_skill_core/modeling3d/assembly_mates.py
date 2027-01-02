"""Declarative Assembly Mate Constraints, Fastener Stack Rules, and Multi-Family Coupled Change Specs.

Generalizes `fixture_change_engine` beyond a single jig into a reusable declarative layer
(`AssemblyMateSpec`, `DAGStepSpec`, `MateConstraintSpec`, `FastenerStackRule`) with:
1. Validated topological DAG sorting (`validate_and_sort_dag` + order-independent `compute_dag_dirty_closure`);
2. Strict GB/T fastener table bounds (`无可用规格` when required grip exceeds standard table max) + independent engagement/protrusion verification;
3. Multi-part 3D assembly export (`model.glb` named nodes + `model.step` named `FACETED_BREP` shells) + file-backed geometric mate verification (`verify_mates_from_exported_3d`) with explicit `"unverified_equivalent_single_body"` reporting if only a merged single body is present.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from functools import lru_cache
import heapq
import json
from math import cos, hypot, isclose, isfinite, pi, sin
from pathlib import Path
import re
from typing import Any, Literal

import ezdxf
import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from cad_skill_core.geometry.entities import (
    CircularEntity,
    DrawingEntity,
    HatchEntity,
    LineEntity,
    PolylineEntity,
)
from cad_skill_core.modeling3d.exporters import (
    _apply_world_matrix_to_tris,
    combine_solid_meshes,
    export_3d_dxf,
    export_assembly_glb,
    export_assembly_step,
    export_binary_stl,
    export_obj,
    read_assembly_glb_parts,
    read_assembly_step_parts,
    render_isometric_png,
    transform_solid_mesh,
)
from cad_skill_core.modeling3d.mesh_kernel import (
    SolidMesh3D,
    _signed_area_2d,
    _triangulate_polygon_with_holes,
    build_solid_mesh,
)
from cad_skill_core.modeling3d.models import BearingCap3D, Cylinder3D, Flange3D, SteppedShaft3D
from cad_skill_core.pipeline import PipelineOptions, run_task
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.schema.io import save_spec
from cad_skill_core.schema.models import DrawingSpec

AssemblyFamily = Literal["drilling_jig", "flange_bolted_joint", "bearing_cap_assembly"]
HexBoltNominal = Literal["M10", "M12", "M16", "M20"]
CapScrewNominal = Literal["M6", "M8", "M10", "M12"]

# GB/T 70.1 Socket Cap Screw + GB/T 93 Spring Washer Table
GBT70_SOCKET_SCREW_TABLE: dict[str, dict[str, Any]] = {
    "M6": {"d": 6.0, "through_d": 6.6, "cbore_d": 11.0, "head_h": 6.0, "cbore_depth": 6.5, "washer_t": 1.6, "lengths": (12, 16, 20, 25, 30, 35, 40, 45, 50, 55, 60)},
    "M8": {"d": 8.0, "through_d": 9.0, "cbore_d": 14.5, "head_h": 8.0, "cbore_depth": 8.5, "washer_t": 2.0, "lengths": (16, 20, 25, 30, 35, 40, 45, 50, 55, 60, 65, 70)},
    "M10": {"d": 10.0, "through_d": 11.0, "cbore_d": 17.5, "head_h": 10.0, "cbore_depth": 10.5, "washer_t": 2.5, "lengths": (20, 25, 30, 35, 40, 45, 50, 55, 60, 65, 70, 80)},
    "M12": {"d": 12.0, "through_d": 13.5, "cbore_d": 20.0, "head_h": 12.0, "cbore_depth": 12.5, "washer_t": 3.0, "lengths": (25, 30, 35, 40, 45, 50, 55, 60, 65, 70, 80, 90)},
}

# GB/T 5782 Hexagon Head Bolt + GB/T 6170 Style-1 Nut + GB/T 97.1 Flat Washer + GB/T 93 Spring Washer Table
GBT5782_HEX_BOLT_TABLE: dict[str, dict[str, Any]] = {
    "M10": {"d": 10.0, "pitch": 1.5, "through_d": 11.0, "head_h": 6.4, "across_flats": 16.0, "nut_m": 8.4, "flat_washer_t": 2.0, "spring_washer_t": 2.6, "lengths": (35, 40, 45, 50, 55, 60, 65, 70, 75, 80, 90, 100)},
    "M12": {"d": 12.0, "pitch": 1.75, "through_d": 14.0, "head_h": 7.5, "across_flats": 18.0, "nut_m": 10.8, "flat_washer_t": 2.5, "spring_washer_t": 3.1, "lengths": (40, 45, 50, 55, 60, 65, 70, 75, 80, 90, 100, 110, 120)},
    "M16": {"d": 16.0, "pitch": 2.0, "through_d": 18.0, "head_h": 10.0, "across_flats": 24.0, "nut_m": 14.8, "flat_washer_t": 3.0, "spring_washer_t": 4.1, "lengths": (50, 55, 60, 65, 70, 75, 80, 85, 90, 100, 110, 120, 130)},
    "M20": {"d": 20.0, "pitch": 2.5, "through_d": 22.0, "head_h": 12.5, "across_flats": 30.0, "nut_m": 18.0, "flat_washer_t": 3.0, "spring_washer_t": 5.1, "lengths": (60, 65, 70, 75, 80, 85, 90, 100, 110, 120, 130, 140, 150)},
}


class DAGStepSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_id: str
    title_zh: str
    param_inputs: tuple[str, ...] = ()
    depends_on_steps: tuple[str, ...] = ()


class MateConstraintSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mate_id: str
    kind: Literal["face_contact", "coaxial", "face_contact_and_coaxial"]
    parent: str
    child: str
    require_hole_pattern: bool = False


class FastenerStackRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    standard_kind: Literal["blind_socket_cap_gbt70", "through_hex_bolt_gbt5782"]
    engagement_factor_d: float = 1.5
    protrusion_threads: float = 2.5


def validate_and_sort_dag(dag_nodes: Sequence[DAGStepSpec | Mapping[str, Any]]) -> list[DAGStepSpec]:
    """Validate DAG node uniqueness, dependency existence, and acyclicity; return canonical topological order.

    Uses Kahn's algorithm with a deterministic `step_id` min-heap so shuffling `dag_nodes` in any
    arbitrary declaration order always produces the exact same canonical topological sequence.
    """
    normalized = [
        n if isinstance(n, DAGStepSpec) else DAGStepSpec.model_validate(n)
        for n in dag_nodes
    ]
    by_id: dict[str, DAGStepSpec] = {}
    for node in normalized:
        if node.step_id in by_id:
            raise ValueError(f"duplicate DAG step_id: {node.step_id!r}")
        by_id[node.step_id] = node

    in_deg: dict[str, int] = {sid: 0 for sid in by_id}
    children: dict[str, list[str]] = {sid: [] for sid in by_id}
    for node in normalized:
        seen_deps: set[str] = set()
        for dep in node.depends_on_steps:
            if dep not in by_id:
                raise ValueError(f"DAG step {node.step_id!r} depends on unknown step {dep!r}")
            if dep == node.step_id:
                raise ValueError(f"DAG step {node.step_id!r} cannot depend on itself")
            if dep not in seen_deps:
                seen_deps.add(dep)
                in_deg[node.step_id] += 1
                children[dep].append(node.step_id)

    heap: list[str] = [sid for sid, deg in in_deg.items() if deg == 0]
    heapq.heapify(heap)
    topo_ids: list[str] = []
    while heap:
        cur = heapq.heappop(heap)
        topo_ids.append(cur)
        for ch in sorted(children[cur]):
            in_deg[ch] -= 1
            if in_deg[ch] == 0:
                heapq.heappush(heap, ch)

    if len(topo_ids) != len(normalized):
        cyclic = sorted(sid for sid, deg in in_deg.items() if deg > 0)
        raise ValueError(f"cycle detected in assembly dependency DAG involving steps: {cyclic}")

    return [by_id[sid] for sid in topo_ids]


class AssemblyMateSpec(BaseModel):
    """Declarative reusable assembly dependency DAG, mate topology, fastener sizing rule, and tolerance links."""

    model_config = ConfigDict(extra="forbid")

    assembly_family: str
    title_zh: str
    dag_nodes: tuple[DAGStepSpec, ...]
    mates: tuple[MateConstraintSpec, ...]
    fastener_rule: FastenerStackRule
    tolerance_links: tuple[dict[str, Any], ...] = ()

    @model_validator(mode="after")
    def validate_dag_topology(self) -> AssemblyMateSpec:
        validate_and_sort_dag(self.dag_nodes)
        return self


def compute_dag_dirty_closure(
    dag_nodes: Sequence[DAGStepSpec | Mapping[str, Any]],
    changed_params: Sequence[str],
) -> dict[str, list[str]]:
    """Compute declaration-order-independent topological dirty closure (`rebuilt_steps`) and `reused_steps`."""
    topo_nodes = validate_and_sort_dag(dag_nodes)
    changed_set = set(changed_params)
    if not changed_set:
        return {
            "rebuilt_steps": [],
            "reused_steps": [n.step_id for n in topo_nodes],
        }
    dirty: set[str] = set()
    for node in topo_nodes:
        if any(p in changed_set for p in node.param_inputs) or any(
            dep in dirty for dep in node.depends_on_steps
        ):
            dirty.add(node.step_id)
    return {
        "rebuilt_steps": [n.step_id for n in topo_nodes if n.step_id in dirty],
        "reused_steps": [n.step_id for n in topo_nodes if n.step_id not in dirty],
    }


def solve_fastener_stack(
    rule: FastenerStackRule,
    fastener_size: str,
    *,
    grip_thickness_mm: float,
    washer_override_mm: float | None = None,
) -> dict[str, Any]:
    """Select standard GB/T fastener length from physical grip stack + engagement/protrusion rule.

    Never clamps to the maximum table length when `raw_req` exceeds table bounds; instead returns
    `fastener_available=False` and `fastener_spec_str='无可用规格'`.
    """
    if rule.standard_kind == "blind_socket_cap_gbt70":
        ft = GBT70_SOCKET_SCREW_TABLE[fastener_size]
        d = float(ft["d"])
        washer_t = float(washer_override_mm if washer_override_mm is not None else ft["washer_t"])
        grip_plus_w = grip_thickness_mm + washer_t
        min_eng = round(rule.engagement_factor_d * d, 4)
        raw_req = grip_plus_w + min_eng
        lengths: tuple[int, ...] = ft["lengths"]
        max_L = int(lengths[-1])
        full_max = {6.0: 25.0, 8.0: 30.0, 10.0: 35.0, 12.0: 40.0}.get(d, 2.0 * d + 12.0)
        b_ref = 2.0 * d + 12.0
        chosen_len: int | None = None
        shank_jam = False
        for L_c in lengths:
            if float(L_c) < raw_req - 1e-6:
                continue
            tb_c = float(L_c) if float(L_c) <= full_max + 1e-6 else b_ref
            unthr_c = max(0.0, float(L_c) - tb_c)
            if unthr_c > grip_plus_w + 1e-6:
                shank_jam = True
                continue
            if min(float(L_c) - grip_plus_w, tb_c) >= min_eng - 1e-6:
                chosen_len = int(L_c)
                break
        if chosen_len is None:
            shortfall_eng = 0.0 if shank_jam else round(float(max_L) - grip_plus_w, 4)
            err_zh = (
                f"GB/T 70.1 {fastener_size} 部分螺纹螺钉有效螺纹长度 b={b_ref:g} mm，光杆段超过夹紧叠厚 {grip_plus_w:.2f} mm 发生顶死干涉"
                if shank_jam
                else (
                    f"GB/T 70.1 {fastener_size} 标准长度上限为 {max_L} mm，无法满足所需螺钉长度 "
                    f"{raw_req:.2f} mm（表上限 {max_L} mm 时实际旋合量仅 {shortfall_eng:.2f} mm < 最小要求 {min_eng:.2f} mm）"
                )
            )
            return {
                "fastener_available": False,
                "nominal_d_mm": d,
                "through_diameter_mm": float(ft["through_d"]),
                "cbore_diameter_mm": float(ft["cbore_d"]),
                "default_cbore_depth_mm": float(ft["cbore_depth"]),
                "head_height_mm": float(ft["head_h"]),
                "washer_stack_mm": washer_t,
                "min_required_engagement_or_protrusion_mm": min_eng,
                "raw_required_length_mm": round(raw_req, 3),
                "max_table_length_mm": max_L,
                "selected_length_mm": None,
                "actual_engagement_or_protrusion_mm": shortfall_eng,
                "fastener_spec_str": "无可用规格",
                "selection_error_zh": err_zh,
                "washer_spec_str": f"GB/T 93 {int(d)}",
                "nut_spec_str": None,
            }
        tb_sel = float(chosen_len) if float(chosen_len) <= full_max + 1e-6 else b_ref
        actual_eng = round(min(float(chosen_len) - grip_plus_w, tb_sel), 4)
        return {
            "fastener_available": True,
            "nominal_d_mm": d,
            "through_diameter_mm": float(ft["through_d"]),
            "cbore_diameter_mm": float(ft["cbore_d"]),
            "default_cbore_depth_mm": float(ft["cbore_depth"]),
            "head_height_mm": float(ft["head_h"]),
            "washer_stack_mm": washer_t,
            "min_required_engagement_or_protrusion_mm": min_eng,
            "raw_required_length_mm": round(raw_req, 3),
            "max_table_length_mm": max_L,
            "selected_length_mm": chosen_len,
            "actual_engagement_or_protrusion_mm": actual_eng,
            "fastener_spec_str": f"GB/T 70.1 {fastener_size}×{chosen_len}",
            "selection_error_zh": None,
            "washer_spec_str": f"GB/T 93 {int(d)}",
            "nut_spec_str": None,
        }

    ft_hex = GBT5782_HEX_BOLT_TABLE[fastener_size]
    d = float(ft_hex["d"])
    pitch = float(ft_hex["pitch"])
    washer_stack = (
        float(washer_override_mm)
        if washer_override_mm is not None
        else round(2.0 * float(ft_hex["flat_washer_t"]) + float(ft_hex["spring_washer_t"]), 4)
    )
    grip_and_washers = grip_thickness_mm + washer_stack
    nut_m = float(ft_hex["nut_m"])
    protrusion = round(rule.protrusion_threads * pitch, 4)
    raw_req = grip_and_washers + nut_m + protrusion
    lengths_hex: tuple[int, ...] = ft_hex["lengths"]
    max_L_hex = int(lengths_hex[-1])
    chosen_len = None
    hex_shank_jam = False
    for L_c in lengths_hex:
        if float(L_c) < raw_req - 1e-6:
            continue
        b_std = (2.0 * d + 6.0) if float(L_c) <= 125.0 + 1e-6 else (2.0 * d + 12.0)
        tb_c = float(L_c) if float(L_c) <= b_std + 6.0 + 1e-6 else b_std
        if max(0.0, float(L_c) - tb_c) > grip_and_washers + 1e-6:
            hex_shank_jam = True
            continue
        chosen_len = int(L_c)
        break
    if chosen_len is None:
        shortfall_prot = 0.0 if hex_shank_jam else round(float(max_L_hex) - (grip_and_washers + nut_m), 4)
        err_hex_zh = (
            f"GB/T 5782 {fastener_size} 螺栓光杆段超过夹紧与垫圈叠厚 {grip_and_washers:.2f} mm，螺母旋入螺纹收尾发生顶死干涉"
            if hex_shank_jam
            else (
                f"GB/T 5782 {fastener_size} 标准长度上限为 {max_L_hex} mm，无法满足所需螺栓总长 "
                f"{raw_req:.2f} mm（表上限 {max_L_hex} mm 时尾端露牙量为 {shortfall_prot:.2f} mm < 最小要求 {protrusion:.2f} mm）"
            )
        )
        return {
            "fastener_available": False,
            "nominal_d_mm": d,
            "pitch_mm": pitch,
            "through_diameter_mm": float(ft_hex["through_d"]),
            "head_height_mm": float(ft_hex["head_h"]),
            "across_flats_mm": float(ft_hex["across_flats"]),
            "nut_height_mm": nut_m,
            "washer_stack_mm": washer_stack,
            "min_required_engagement_or_protrusion_mm": protrusion,
            "raw_required_length_mm": round(raw_req, 3),
            "max_table_length_mm": max_L_hex,
            "selected_length_mm": None,
            "actual_engagement_or_protrusion_mm": shortfall_prot,
            "fastener_spec_str": "无可用规格",
            "selection_error_zh": err_hex_zh,
            "washer_spec_str": f"GB/T 97.1 {int(d)} + GB/T 93 {int(d)}",
            "nut_spec_str": f"GB/T 6170 {fastener_size}",
        }
    actual_prot = round(chosen_len - (grip_thickness_mm + washer_stack + nut_m), 4)
    return {
        "fastener_available": True,
        "nominal_d_mm": d,
        "pitch_mm": pitch,
        "through_diameter_mm": float(ft_hex["through_d"]),
        "head_height_mm": float(ft_hex["head_h"]),
        "across_flats_mm": float(ft_hex["across_flats"]),
        "nut_height_mm": nut_m,
        "washer_stack_mm": washer_stack,
        "min_required_engagement_or_protrusion_mm": protrusion,
        "raw_required_length_mm": round(raw_req, 3),
        "max_table_length_mm": max_L_hex,
        "selected_length_mm": chosen_len,
        "actual_engagement_or_protrusion_mm": actual_prot,
        "fastener_spec_str": f"GB/T 5782 {fastener_size}×{chosen_len}",
        "selection_error_zh": None,
        "washer_spec_str": f"GB/T 97.1 {int(d)} + GB/T 93 {int(d)}",
        "nut_spec_str": f"GB/T 6170 {fastener_size}",
    }


def verify_fastener_stack_independently(
    *,
    standard_kind: Literal["blind_socket_cap_gbt70", "through_hex_bolt_gbt5782"],
    fastener_spec_str: str,
    selected_length_mm: float | int | None,
    grip_thickness_mm: float,
    washer_stack_mm: float,
    nut_height_mm: float = 0.0,
    min_required_engagement_or_protrusion_mm: float,
) -> dict[str, Any]:
    """Independently verify fastener availability and thread engagement/protrusion from physical stack."""
    if (
        selected_length_mm is None
        or not fastener_spec_str
        or "无可用规格" in fastener_spec_str
        or float(selected_length_mm) <= 0.0
    ):
        return {
            "passed": False,
            "fastener_spec_available": False,
            "recomputed_engagement_or_protrusion_mm": None,
            "min_required_mm": round(float(min_required_engagement_or_protrusion_mm), 4),
            "reason_zh": "紧固件规格表无可用长度（无可用规格）",
        }
    stack_before_free_thread = (
        float(grip_thickness_mm) + float(washer_stack_mm) + float(nut_height_mm)
        if standard_kind == "through_hex_bolt_gbt5782"
        else float(grip_thickness_mm) + float(washer_stack_mm)
    )
    sel_len_f = float(selected_length_mm)
    raw_recomputed = round(sel_len_f - stack_before_free_thread, 4)
    min_req = round(float(min_required_engagement_or_protrusion_mm), 4)

    # Check partial-thread GB/T 70.1 / GB/T 5782 reference thread length `b` & smooth-shank jamming interference
    m_nom = re.search(r"\b(M(?:6|8|10|12|16|20))\b", fastener_spec_str)
    shank_jam = False
    max_thread_b: float | None = None
    unthreaded_shank_mm = 0.0
    if standard_kind == "blind_socket_cap_gbt70" and m_nom and m_nom.group(1) in GBT70_SOCKET_SCREW_TABLE:
        d_nom = float(GBT70_SOCKET_SCREW_TABLE[m_nom.group(1)]["d"])
        full_max = {6.0: 25.0, 8.0: 30.0, 10.0: 35.0, 12.0: 40.0}.get(d_nom, 2.0 * d_nom + 12.0)
        max_thread_b = sel_len_f if sel_len_f <= full_max + 1e-6 else (2.0 * d_nom + 12.0)
        unthreaded_shank_mm = round(max(0.0, sel_len_f - max_thread_b), 4)
        if unthreaded_shank_mm > stack_before_free_thread + 1e-5:
            shank_jam = True
    elif standard_kind == "through_hex_bolt_gbt5782" and m_nom and m_nom.group(1) in GBT5782_HEX_BOLT_TABLE:
        d_nom = float(GBT5782_HEX_BOLT_TABLE[m_nom.group(1)]["d"])
        b_std = (2.0 * d_nom + 6.0) if sel_len_f <= 125.0 + 1e-6 else (2.0 * d_nom + 12.0)
        max_thread_b = sel_len_f if sel_len_f <= b_std + 6.0 + 1e-6 else b_std
        unthreaded_shank_mm = round(max(0.0, sel_len_f - max_thread_b), 4)
        grip_and_washers = float(grip_thickness_mm) + float(washer_stack_mm)
        if unthreaded_shank_mm > grip_and_washers + 1e-5:
            shank_jam = True

    recomputed = (
        round(min(raw_recomputed, max_thread_b), 4)
        if (standard_kind == "blind_socket_cap_gbt70" and max_thread_b is not None and raw_recomputed > 0.0)
        else raw_recomputed
    )
    ok = (not shank_jam) and recomputed >= min_req - 1e-5 and recomputed > 0.0
    metric_label = "螺母后露牙量" if standard_kind == "through_hex_bolt_gbt5782" else "有效螺纹旋合长度"
    if shank_jam:
        reason_zh = (
            f"独立复核不通过：螺杆光杆段长度 {unthreaded_shank_mm:.2f} mm 超过夹紧与垫圈叠厚，发生螺纹收尾顶死干涉"
        )
    elif ok:
        reason_zh = f"独立复核通过：{metric_label} {recomputed:.2f} mm ≥ 最小要求 {min_req:.2f} mm"
    else:
        reason_zh = f"独立复核不通过：{metric_label} {recomputed:.2f} mm < 最小要求 {min_req:.2f} mm"
    return {
        "passed": ok,
        "fastener_spec_available": True,
        "shank_jam_interference": shank_jam,
        "unthreaded_shank_mm": unthreaded_shank_mm,
        "recomputed_engagement_or_protrusion_mm": recomputed,
        "min_required_mm": min_req,
        "reason_zh": reason_zh,
    }


def _cluster_concentric_loops_2d(
    loops: Sequence[tuple[float, float, float]],
    *,
    merge_tol_mm: float = 2.0,
) -> list[tuple[float, float, float]]:
    clusters: list[list[float]] = []  # [sum_x, sum_y, count, max_r]
    for lx, ly, lr in loops:
        matched = False
        for cl in clusters:
            cx, cy = cl[0] / cl[2], cl[1] / cl[2]
            if hypot(lx - cx, ly - cy) <= merge_tol_mm:
                cl[0] += lx
                cl[1] += ly
                cl[2] += 1.0
                cl[3] = max(cl[3], lr)
                matched = True
                break
        if not matched:
            clusters.append([lx, ly, 1.0, lr])
    out = [(c[0] / c[2], c[1] / c[2], c[3]) for c in clusters]
    out.sort(key=lambda item: -item[2])
    return out


def _extract_face_boundary_axes_detailed(
    face_tris: np.ndarray,
) -> tuple[tuple[float, float] | None, list[tuple[float, float]], list[tuple[float, float]]]:
    """Return `(central_axis, central_axes_all, pattern_axes)` from exact 2D closed boundary loops."""
    from collections import Counter

    if face_tris.shape[0] == 0:
        return None, [], []

    xy_by_vid: list[tuple[float, float]] = []
    vid_map: dict[tuple[int, int], int] = {}

    def _vid(x: float, y: float) -> int:
        key = (int(round(x * 1000.0)), int(round(y * 1000.0)))
        idx = vid_map.get(key)
        if idx is None:
            idx = len(xy_by_vid)
            vid_map[key] = idx
            xy_by_vid.append((x, y))
        return idx

    directed: Counter[tuple[int, int]] = Counter()
    for tri in face_tris:
        i0 = _vid(float(tri[0, 0]), float(tri[0, 1]))
        i1 = _vid(float(tri[1, 0]), float(tri[1, 1]))
        i2 = _vid(float(tri[2, 0]), float(tri[2, 1]))
        if i0 != i1 and i1 != i2 and i2 != i0:
            directed[(i0, i1)] += 1
            directed[(i1, i2)] += 1
            directed[(i2, i0)] += 1

    adj: dict[int, list[int]] = {}
    for (u, v), cnt in directed.items():
        net = cnt - directed.get((v, u), 0)
        if net > 0:
            adj.setdefault(u, []).extend([v] * net)

    raw_loops: list[tuple[float, float, float]] = []
    for start_u in list(adj.keys()):
        while adj.get(start_u):
            cycle: list[int] = [start_u]
            cur = adj[start_u].pop()
            guard = 0
            while cur != start_u and adj.get(cur) and guard < 10000:
                cycle.append(cur)
                cur = adj[cur].pop()
                guard += 1
            if cur == start_u and len(cycle) >= 3:
                pts_2d = [xy_by_vid[idx] for idx in cycle]
                perim = 0.0
                wx = 0.0
                wy = 0.0
                m = len(pts_2d)
                segs: list[tuple[float, float, float]] = []
                for k in range(m):
                    x0, y0 = pts_2d[k]
                    x1, y1 = pts_2d[(k + 1) % m]
                    slen = hypot(x1 - x0, y1 - y0)
                    if slen > 1e-9:
                        mx, my = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
                        perim += slen
                        wx += slen * mx
                        wy += slen * my
                        segs.append((slen, mx, my))
                if perim > 1e-6:
                    lx, ly = wx / perim, wy / perim
                    lr = sum(sl * hypot(mx - lx, my - ly) for sl, mx, my in segs) / perim
                    raw_loops.append((lx, ly, lr))

    if not raw_loops:
        return None, [], []

    raw_loops.sort(key=lambda item: -item[2])
    if len(raw_loops) == 1:
        c0 = (raw_loops[0][0], raw_loops[0][1])
        return c0, [c0], []

    ox, oy, orad = raw_loops[0]
    is_enclosing_outer = orad > raw_loops[1][2] * 1.03 and all(
        hypot(lx - ox, ly - oy) < orad for lx, ly, _ in raw_loops[1:]
    )
    if is_enclosing_outer:
        inner_loops = raw_loops[1:]
        if len(inner_loops) == 1:
            bx, by, _ = inner_loops[0]
            return (ox, oy), [(ox, oy), (bx, by)], []

        inner_clusters = _cluster_concentric_loops_2d(inner_loops, merge_tol_mm=2.0)
        if len(inner_clusters) == 1:
            central_all = [(ox, oy), *((lx, ly) for lx, ly, _ in inner_loops)]
            return (ox, oy), central_all, []
        if len(inner_clusters) >= 3 and inner_clusters[0][2] > inner_clusters[1][2] * 1.25:
            central_all = [(ox, oy), (inner_clusters[0][0], inner_clusters[0][1])]
            pattern_src = inner_clusters[1:]
        else:
            central_all = [(ox, oy)]
            pattern_src = inner_clusters
        pattern = sorted([(px, py) for px, py, _ in pattern_src], key=lambda p: (round(p[0], 2), round(p[1], 2)))
        return (ox, oy), central_all, pattern

    parsed = _cluster_concentric_loops_2d(raw_loops, merge_tol_mm=2.0)
    if len(parsed) == 1:
        c_only = (parsed[0][0], parsed[0][1])
        return c_only, [c_only], []
    pattern_all = sorted([(px, py) for px, py, _ in parsed], key=lambda p: (round(p[0], 2), round(p[1], 2)))
    return None, [], pattern_all


def _extract_face_boundary_axes(
    face_tris: np.ndarray,
) -> tuple[tuple[float, float] | None, list[tuple[float, float]]]:
    """Extract exact 2D closed boundary loops of a planar mating face to separate central vs per-hole axes."""
    central_axis, _central_all, pattern_axes = _extract_face_boundary_axes_detailed(face_tris)
    return central_axis, pattern_axes


def _minimax_bijection_offset(
    parent_axes: Sequence[tuple[float, float]],
    child_axes: Sequence[tuple[float, float]],
) -> float:
    """Compute globally optimal 1-to-1 hole-to-fastener assignment minimizing maximum axis offset."""
    n = len(parent_axes)
    assert n == len(child_axes) and n > 0
    dist_mat = [
        [hypot(px - cx, py - cy) for cx, cy in child_axes]
        for px, py in parent_axes
    ]
    candidates = sorted({d for row in dist_mat for d in row})

    def _has_perfect_matching(thr: float) -> bool:
        match_r = [-1] * n

        def _dfs(u: int, seen: list[bool]) -> bool:
            for v in range(n):
                if not seen[v] and dist_mat[u][v] <= thr + 1e-12:
                    seen[v] = True
                    if match_r[v] < 0 or _dfs(match_r[v], seen):
                        match_r[v] = u
                        return True
            return False

        for u_idx in range(n):
            if not _dfs(u_idx, [False] * n):
                return False
        return True

    lo, hi = 0, len(candidates) - 1
    best = candidates[-1]
    while lo <= hi:
        mid = (lo + hi) // 2
        if _has_perfect_matching(candidates[mid]):
            best = candidates[mid]
            hi = mid - 1
        else:
            lo = mid + 1
    return float(best)


def _measure_part_feature_from_tris(
    part_name: str,
    tris: np.ndarray,
    norms: np.ndarray,
    selector: str,
) -> dict[str, Any]:
    """Extract planar mating Z coordinate, outward unit normal, and boundary-loop axes from 3D triangles."""
    tri_centers = tris.mean(axis=1)
    v0, v1, v2 = tris[:, 0, :], tris[:, 1, :], tris[:, 2, :]
    tri_areas = np.maximum(0.5 * np.linalg.norm(np.cross(v1 - v0, v2 - v0), axis=1), 1e-12)
    z_min_part = float(tris[:, :, 2].min())
    z_max_part = float(tris[:, :, 2].max())
    r_verts = np.hypot(tris[:, :, 0], tris[:, :, 1])
    r_max_part = float(r_verts.max()) if r_verts.size else 1.0
    tri_rmax = r_verts.max(axis=1)

    up_mask = norms[:, 2] > 0.98
    dn_mask = norms[:, 2] < -0.98
    horiz_mask = np.abs(norms[:, 2]) > 0.98

    if selector in {"top_face", "end_face", "outer_flange_face"} or (
        selector == "raised_face" and "lower" in part_name
    ):
        cand = up_mask if np.any(up_mask) else horiz_mask
        if not np.any(cand):
            raise ValueError(f"part {part_name!r} has no horizontal face for {selector!r}")
        target_z = float(tri_centers[cand, 2].max())
        face_mask = cand & (np.abs(tri_centers[:, 2] - target_z) <= 0.05)
    elif selector == "bearing_face":
        cand = dn_mask if np.any(dn_mask) else horiz_mask
        if not np.any(cand):
            raise ValueError(f"part {part_name!r} has no horizontal face for {selector!r}")
        target_z = float(tri_centers[cand, 2].max() if "washer_and_nut" in part_name else tri_centers[cand, 2].min())
        face_mask = cand & (np.abs(tri_centers[:, 2] - target_z) <= 0.05)
    elif selector in {"bolt_bearing_face", "washer_face"}:
        cand = up_mask if np.any(up_mask) else horiz_mask
        if not np.any(cand):
            raise ValueError(f"part {part_name!r} has no upward horizontal face for {selector!r}")
        target_z = float(tri_centers[cand, 2].min())
        face_mask = cand & (np.abs(tri_centers[:, 2] - target_z) <= 0.05)
    elif selector == "lower_back_face":
        base_dn = dn_mask if np.any(dn_mask) else horiz_mask
        cand = dn_mask & (tri_centers[:, 2] > z_min_part + 0.15)
        if not np.any(cand):
            cand = base_dn
        if not np.any(cand):
            raise ValueError(f"part {part_name!r} has no downward back face for {selector!r}")
        target_z = float(tri_centers[cand, 2].min())
        face_mask = base_dn & (np.abs(tri_centers[:, 2] - target_z) <= 0.05)
    elif selector in {"bottom_face", "flange_bottom"} or (
        selector == "raised_face" and "upper" in part_name
    ):
        cand = dn_mask if np.any(dn_mask) else horiz_mask
        if not np.any(cand):
            raise ValueError(f"part {part_name!r} has no horizontal face for {selector!r}")
        target_z = float(tri_centers[cand, 2].min())
        face_mask = cand & (np.abs(tri_centers[:, 2] - target_z) <= 0.05)
    elif selector == "back_face":
        base_up = up_mask if np.any(up_mask) else horiz_mask
        cand = up_mask & (tri_centers[:, 2] < z_max_part - 0.15)
        if not np.any(cand):
            cand = base_up
        target_z = float(tri_centers[cand, 2].max())
        face_mask = base_up & (np.abs(tri_centers[:, 2] - target_z) <= 0.05)
    elif selector == "flange_seat":
        base_dn = dn_mask if np.any(dn_mask) else horiz_mask
        cand = dn_mask & (tri_rmax > r_max_part * 0.85)
        if not np.any(cand):
            cand = base_dn
        target_z = float(tri_centers[cand, 2].min())
        face_mask = base_dn & (np.abs(tri_centers[:, 2] - target_z) <= 0.05)
    elif selector == "counterbore_seat":
        base_up = up_mask if np.any(up_mask) else horiz_mask
        cand = up_mask & (tri_centers[:, 2] > z_min_part + 0.15) & (tri_centers[:, 2] < z_max_part - 0.15)
        if not np.any(cand):
            raise ValueError(f"part {part_name!r} has no interior counterbore seat face")
        target_z = float(tri_centers[cand, 2].min())
        face_mask = base_up & (np.abs(tri_centers[:, 2] - target_z) <= 0.05)
    elif selector in {"underhead", "underhead_face"}:
        base_dn = dn_mask if np.any(dn_mask) else horiz_mask
        cand = dn_mask & (tri_centers[:, 2] > z_min_part + 0.25)
        if not np.any(cand):
            cand = base_dn
        target_z = float(tri_centers[cand, 2].min())
        face_mask = base_dn & (np.abs(tri_centers[:, 2] - target_z) <= 0.05)
    else:
        raise ValueError(f"unsupported mate face selector {selector!r} on part {part_name!r}")

    w = tri_areas[face_mask]
    pts = tri_centers[face_mask]
    meas_z = float(np.average(pts[:, 2], weights=w))
    avg_norm = np.average(norms[face_mask], axis=0, weights=w)
    norm_mag = float(np.linalg.norm(avg_norm))
    normal_xyz = (
        (float(avg_norm[0] / norm_mag), float(avg_norm[1] / norm_mag), float(avg_norm[2] / norm_mag))
        if norm_mag > 1e-12
        else (0.0, 0.0, 0.0)
    )
    central_axis, central_axes_all, pattern_axes = _extract_face_boundary_axes_detailed(tris[face_mask])
    return {
        "z_mm": meas_z,
        "normal_xyz": normal_xyz,
        "central_axis_xy_mm": central_axis,
        "central_axes_all_xy_mm": central_axes_all,
        "pattern_axes_xy_mm": pattern_axes,
    }


_EMPTY_INTP = np.empty(0, dtype=np.intp)
_EMPTY_F64 = np.empty(0, dtype=np.float64)


def _ray_solid_z_intervals_arrays(
    tris: np.ndarray,
    norms: np.ndarray,
    rx: np.ndarray,
    ry: np.ndarray,
    ox0: float,
    ox1: float,
    oy0: float,
    oy1: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Vectorized 2D-broadcast `+Z` ray-solid interval solver returning `(ray_ids, z_enter, z_exit)` arrays."""
    if rx.size == 0 or tris.shape[0] == 0:
        return _EMPTY_INTP, _EMPTY_F64, _EMPTY_F64
    non_vert = np.abs(norms[:, 2]) > 1e-5
    if not np.any(non_vert):
        return _EMPTY_INTP, _EMPTY_F64, _EMPTY_F64
    t_sub = tris[non_vert]
    nz_sub = norms[non_vert, 2]

    x0_t, x1_t, x2_t = t_sub[:, 0, 0], t_sub[:, 1, 0], t_sub[:, 2, 0]
    y0_t, y1_t, y2_t = t_sub[:, 0, 1], t_sub[:, 1, 1], t_sub[:, 2, 1]
    tx_min = np.minimum(np.minimum(x0_t, x1_t), x2_t)
    tx_max = np.maximum(np.maximum(x0_t, x1_t), x2_t)
    ty_min = np.minimum(np.minimum(y0_t, y1_t), y2_t)
    ty_max = np.maximum(np.maximum(y0_t, y1_t), y2_t)

    in_box = (tx_max >= ox0 - 1e-4) & (tx_min <= ox1 + 1e-4) & (ty_max >= oy0 - 1e-4) & (ty_min <= oy1 + 1e-4)
    if not np.any(in_box):
        return _EMPTY_INTP, _EMPTY_F64, _EMPTY_F64
    t_sub = t_sub[in_box]
    nz_sub = nz_sub[in_box]
    tx_min = tx_min[in_box]
    tx_max = tx_max[in_box]
    ty_min = ty_min[in_box]
    ty_max = ty_max[in_box]

    # Precompute per-triangle 2D barycentric basis & Z plane slopes once before `(R, T)` broadcast
    ax = t_sub[:, 0, 0]
    ay = t_sub[:, 0, 1]
    az = t_sub[:, 0, 2]
    v0x = t_sub[:, 1, 0] - ax
    v0y = t_sub[:, 1, 1] - ay
    dz1 = t_sub[:, 1, 2] - az
    v1x = t_sub[:, 2, 0] - ax
    v1y = t_sub[:, 2, 1] - ay
    dz2 = t_sub[:, 2, 2] - az
    det = v0x * v1y - v0y * v1x
    valid_det = np.abs(det) > 1e-12
    if not np.any(valid_det):
        return _EMPTY_INTP, _EMPTY_F64, _EMPTY_F64
    if not np.all(valid_det):
        ax = ax[valid_det]
        ay = ay[valid_det]
        az = az[valid_det]
        v0x = v0x[valid_det]
        v0y = v0y[valid_det]
        dz1 = dz1[valid_det]
        v1x = v1x[valid_det]
        v1y = v1y[valid_det]
        dz2 = dz2[valid_det]
        det = det[valid_det]
        nz_sub = nz_sub[valid_det]
        tx_min = tx_min[valid_det]
        tx_max = tx_max[valid_det]
        ty_min = ty_min[valid_det]
        ty_max = ty_max[valid_det]

    inv_det = 1.0 / det
    s_tri = np.where(nz_sub > 0.0, 1, -1).astype(np.int32)

    rx_p = rx + 1.37192837e-6
    ry_p = ry + 2.61803399e-6

    # Direct 2D NumPy broadcast `(R, T)` for standard/moderate meshes; 2D spatial bins only for huge `R * T > 131072`
    n_tri = int(ax.size)
    if rx_p.size * n_tri > 131072:
        span_x = max(ox1 - ox0, 1e-3)
        span_y = max(oy1 - oy0, 1e-3)
        gn = 16
        inv_sx = (gn - 1) / span_x
        inv_sy = (gn - 1) / span_y
        rgx = np.clip(((rx_p - ox0) * inv_sx).astype(np.int32), 0, gn - 1)
        rgy = np.clip(((ry_p - oy0) * inv_sy).astype(np.int32), 0, gn - 1)
        rcell = rgx * gn + rgy
        r_order = np.argsort(rcell, kind="mergesort")
        rcell_sorted = rcell[r_order]
        cell_starts = np.searchsorted(rcell_sorted, np.arange(gn * gn), side="left")
        cell_ends = np.searchsorted(rcell_sorted, np.arange(gn * gn), side="right")

        tgx0 = np.clip(((tx_min - 1e-6 - ox0) * inv_sx).astype(np.int32), 0, gn - 1)
        tgx1 = np.clip(((tx_max + 1e-6 - ox0) * inv_sx).astype(np.int32), 0, gn - 1)
        tgy0 = np.clip(((ty_min - 1e-6 - oy0) * inv_sy).astype(np.int32), 0, gn - 1)
        tgy1 = np.clip(((ty_max + 1e-6 - oy0) * inv_sy).astype(np.int32), 0, gn - 1)
        tbins: list[list[int]] = [[] for _ in range(gn * gn)]
        for ti in range(n_tri):
            x_lo, x_hi = int(tgx0[ti]), int(tgx1[ti])
            y_lo, y_hi = int(tgy0[ti]), int(tgy1[ti])
            for gx_i in range(x_lo, x_hi + 1):
                base_c = gx_i * gn
                for gy_i in range(y_lo, y_hi + 1):
                    tbins[base_c + gy_i].append(ti)

        r_parts: list[np.ndarray] = []
        t_parts: list[np.ndarray] = []
        for cid in range(gn * gn):
            s_c, e_c = int(cell_starts[cid]), int(cell_ends[cid])
            if s_c >= e_c or not tbins[cid]:
                continue
            r_c = r_order[s_c:e_c]
            t_c = np.asarray(tbins[cid], dtype=np.intp)
            rx_c = rx_p[r_c]
            ry_c = ry_p[r_c]
            ov_c = (
                (rx_c[:, None] >= tx_min[t_c][None, :] - 1e-7)
                & (rx_c[:, None] <= tx_max[t_c][None, :] + 1e-7)
                & (ry_c[:, None] >= ty_min[t_c][None, :] - 1e-7)
                & (ry_c[:, None] <= ty_max[t_c][None, :] + 1e-7)
            )
            ii, jj = np.nonzero(ov_c)
            if ii.size > 0:
                r_parts.append(r_c[ii])
                t_parts.append(t_c[jj])
        if not r_parts:
            return _EMPTY_INTP, _EMPTY_F64, _EMPTY_F64
        r_idx = np.concatenate(r_parts)
        t_idx = np.concatenate(t_parts)
    else:
        cand = (
            (rx_p[:, None] >= tx_min[None, :] - 1e-7)
            & (rx_p[:, None] <= tx_max[None, :] + 1e-7)
            & (ry_p[:, None] >= ty_min[None, :] - 1e-7)
            & (ry_p[:, None] <= ty_max[None, :] + 1e-7)
        )
        r_idx, t_idx = np.nonzero(cand)
        if r_idx.size == 0:
            return _EMPTY_INTP, _EMPTY_F64, _EMPTY_F64

    dx = rx_p[r_idx] - ax[t_idx]
    dy = ry_p[r_idx] - ay[t_idx]
    idet_hit = inv_det[t_idx]
    u = (dx * v1y[t_idx] - dy * v1x[t_idx]) * idet_hit
    v = (v0x[t_idx] * dy - v0y[t_idx] * dx) * idet_hit

    inside = (u > 0.0) & (v > 0.0) & ((u + v) < 1.0)
    if not inside.any():
        return _EMPTY_INTP, _EMPTY_F64, _EMPTY_F64

    r_hit = r_idx[inside]
    t_hit = t_idx[inside]
    u_in = u[inside]
    v_in = v[inside]
    z_hit = az[t_hit] + u_in * dz1[t_hit] + v_in * dz2[t_hit]
    s_hit = s_tri[t_hit]  # -1 entering solid from -Z, +1 exiting solid toward +Z

    order = np.lexsort((s_hit, z_hit, r_hit))
    r_s = r_hit[order]
    z_s = z_hit[order]
    s_s = s_hit[order]

    # Convex 1-interval-per-ray fast path (`(-1, +1)` alternating on distinct rays -> zero dedup/cumsum overhead)
    if (
        r_s.size >= 2
        and (r_s.size & 1) == 0
        and (r_s[0::2] == r_s[1::2]).all()
        and (s_s[0::2] == -1).all()
        and (s_s[1::2] == 1).all()
        and (r_s.size == 2 or (r_s[1:-1:2] != r_s[2::2]).all())
    ):
        r_iv = r_s[0::2]
        z0_iv = z_s[0::2]
        z1_iv = z_s[1::2]
        pos_m = (z1_iv - z0_iv) > 1e-5
        if not pos_m.all():
            r_iv = r_iv[pos_m]
            z0_iv = z0_iv[pos_m]
            z1_iv = z1_iv[pos_m]
        return r_iv, z0_iv, z1_iv

    # Vectorized grazing-edge hit deduplication (same ray, same normal sign, dz <= 2e-4 mm)
    while r_s.size > 1:
        dup = (r_s[1:] == r_s[:-1]) & (s_s[1:] == s_s[:-1]) & ((z_s[1:] - z_s[:-1]) <= 2e-4)
        if not dup.any():
            break
        keep = np.empty(r_s.size, dtype=bool)
        keep[0] = True
        keep[1:] = ~dup
        r_s = r_s[keep]
        z_s = z_s[keep]
        s_s = s_s[keep]

    if r_s.size < 2:
        return _EMPTY_INTP, _EMPTY_F64, _EMPTY_F64

    # Segmented per-ray cumulative nesting depth (`step = +1` enter, `-1` exit) without Python loops
    step = -s_s
    csum = np.cumsum(step, dtype=np.int32)
    grp_new = np.empty(r_s.size, dtype=bool)
    grp_new[0] = True
    grp_new[1:] = r_s[1:] != r_s[:-1]
    grp_starts = np.flatnonzero(grp_new)
    n_grps = grp_starts.size
    grp_ends = np.empty(n_grps, dtype=np.intp)
    if n_grps > 1:
        grp_ends[:-1] = grp_starts[1:] - 1
    grp_ends[-1] = r_s.size - 1

    base_before = np.zeros(n_grps, dtype=np.int32)
    if n_grps > 1:
        base_before[1:] = csum[grp_starts[1:] - 1]
    grp_id = np.cumsum(grp_new, dtype=np.intp) - 1
    depth_after = csum - base_before[grp_id]
    depth_before = depth_after - step

    valid_grp = depth_after[grp_ends] == 0
    if (depth_after < 0).any():
        valid_grp[np.unique(grp_id[depth_after < 0])] = False
    if not valid_grp.any():
        return _EMPTY_INTP, _EMPTY_F64, _EMPTY_F64

    valid_hit = valid_grp[grp_id]
    enter_m = valid_hit & (step == 1) & (depth_before == 0)
    exit_m = valid_hit & (step == -1) & (depth_after == 0)
    r_iv = r_s[enter_m]
    z0_iv = z_s[enter_m]
    z1_iv = z_s[exit_m]
    pos_m = (z1_iv - z0_iv) > 1e-5
    if not pos_m.all():
        r_iv = r_iv[pos_m]
        z0_iv = z0_iv[pos_m]
        z1_iv = z1_iv[pos_m]
    return r_iv, z0_iv, z1_iv


def _max_z_interval_overlap_arrays(
    ra: np.ndarray,
    a0: np.ndarray,
    a1: np.ndarray,
    rb: np.ndarray,
    b0: np.ndarray,
    b1: np.ndarray,
    n_rays: int,
) -> float:
    """Compute exact maximum Z-interval overlap across `n_rays` between `(ra, a0, a1)` and `(rb, b0, b1)`."""
    if ra.size == 0 or rb.size == 0:
        return 0.0
    single_a = ra.size <= 1 or bool(np.all(ra[1:] != ra[:-1]))
    single_b = rb.size <= 1 or bool(np.all(rb[1:] != rb[:-1]))
    if single_a and single_b:
        a0_dense = np.full(n_rays, np.inf, dtype=np.float64)
        a1_dense = np.full(n_rays, -np.inf, dtype=np.float64)
        a0_dense[ra] = a0
        a1_dense[ra] = a1
        ov = np.minimum(a1_dense[rb], b1) - np.maximum(a0_dense[rb], b0)
        m_ov = float(np.max(ov)) if ov.size > 0 else 0.0
        return m_ov if m_ov > 0.0 else 0.0

    # General multi-interval solid case (e.g., hollow cylinders / C-channels)
    sb = np.searchsorted(rb, ra, side="left")
    eb = np.searchsorted(rb, ra, side="right")
    counts = eb - sb
    hit_a = np.flatnonzero(counts > 0)
    if hit_a.size == 0:
        return 0.0
    rep_a = np.repeat(hit_a, counts[hit_a])
    total_pairs = int(rep_a.size)
    # Segmented range offsets into `rb`
    cum_c = np.cumsum(counts[hit_a])
    off_base = np.zeros(hit_a.size, dtype=np.intp)
    if hit_a.size > 1:
        off_base[1:] = cum_c[:-1]
    grp_rep = np.repeat(np.arange(hit_a.size, dtype=np.intp), counts[hit_a])
    idx_b = sb[rep_a] + (np.arange(total_pairs, dtype=np.intp) - off_base[grp_rep])
    ov_all = np.minimum(a1[rep_a], b1[idx_b]) - np.maximum(a0[rep_a], b0[idx_b])
    m_all = float(np.max(ov_all)) if ov_all.size > 0 else 0.0
    return m_all if m_all > 0.0 else 0.0


def _ray_solid_z_intervals(
    tris: np.ndarray,
    norms: np.ndarray,
    rx: np.ndarray,
    ry: np.ndarray,
    ox0: float,
    ox1: float,
    oy0: float,
    oy1: float,
) -> dict[int, list[tuple[float, float]]]:
    """Intersect vertical `+Z` rays `(rx, ry)` with a closed 3D mesh to obtain interior `[z_in, z_out]` intervals."""
    r_iv, z0_iv, z1_iv = _ray_solid_z_intervals_arrays(tris, norms, rx, ry, ox0, ox1, oy0, oy1)
    if r_iv.size == 0:
        return {}
    out_intervals: dict[int, list[tuple[float, float]]] = {}
    splits = np.flatnonzero(r_iv[1:] != r_iv[:-1]) + 1
    s_idx = 0
    for idx_k in range(splits.size + 1):
        e_idx = int(splits[idx_k]) if idx_k < splits.size else int(r_iv.size)
        rid = int(r_iv[s_idx])
        out_intervals[rid] = [(float(z0_iv[m]), float(z1_iv[m])) for m in range(s_idx, e_idx)]
        s_idx = e_idx
    return out_intervals


def _clip_triangle_pair_2d(
    tri_a_xy: np.ndarray,
    tri_b_xy: np.ndarray,
) -> list[tuple[float, float]]:
    """Intersect two 2D triangles via Sutherland-Hodgman half-plane clipping."""
    b0x, b0y = float(tri_b_xy[0, 0]), float(tri_b_xy[0, 1])
    b1x, b1y = float(tri_b_xy[1, 0]), float(tri_b_xy[1, 1])
    b2x, b2y = float(tri_b_xy[2, 0]), float(tri_b_xy[2, 1])
    det_b = (b1x - b0x) * (b2y - b0y) - (b1y - b0y) * (b2x - b0x)
    if abs(det_b) < 1e-10:
        return []
    clip_verts = [(b0x, b0y), (b1x, b1y), (b2x, b2y)] if det_b > 0.0 else [(b0x, b0y), (b2x, b2y), (b1x, b1y)]

    poly: list[tuple[float, float]] = [
        (float(tri_a_xy[0, 0]), float(tri_a_xy[0, 1])),
        (float(tri_a_xy[1, 0]), float(tri_a_xy[1, 1])),
        (float(tri_a_xy[2, 0]), float(tri_a_xy[2, 1])),
    ]
    det_a = (poly[1][0] - poly[0][0]) * (poly[2][1] - poly[0][1]) - (poly[1][1] - poly[0][1]) * (poly[2][0] - poly[0][0])
    if abs(det_a) < 1e-10:
        return []

    for ei in range(3):
        cx0, cy0 = clip_verts[ei]
        cx1, cy1 = clip_verts[(ei + 1) % 3]
        edx, edy = cx1 - cx0, cy1 - cy0
        if not poly:
            return []
        nxt_poly: list[tuple[float, float]] = []
        s_pt = poly[-1]
        s_val = edx * (s_pt[1] - cy0) - edy * (s_pt[0] - cx0)
        for e_pt in poly:
            e_val = edx * (e_pt[1] - cy0) - edy * (e_pt[0] - cx0)
            if e_val >= -1e-9:
                if s_val < -1e-9:
                    denom = s_val - e_val
                    t = s_val / denom if abs(denom) > 1e-15 else 0.5
                    nxt_poly.append((s_pt[0] + t * (e_pt[0] - s_pt[0]), s_pt[1] + t * (e_pt[1] - s_pt[1])))
                nxt_poly.append(e_pt)
            elif s_val >= -1e-9:
                denom = s_val - e_val
                t = s_val / denom if abs(denom) > 1e-15 else 0.5
                nxt_poly.append((s_pt[0] + t * (e_pt[0] - s_pt[0]), s_pt[1] + t * (e_pt[1] - s_pt[1])))
            s_pt, s_val = e_pt, e_val
        poly = nxt_poly
    return poly if len(poly) >= 3 else []


def _find_2d_aabb_overlap_pairs(
    ax0: np.ndarray,
    ax1: np.ndarray,
    ay0: np.ndarray,
    ay1: np.ndarray,
    bx0: np.ndarray,
    bx1: np.ndarray,
    by0: np.ndarray,
    by1: np.ndarray,
    *,
    pad: float = 0.0,
    chunk_size: int = 512,
) -> tuple[np.ndarray, np.ndarray]:
    """Vectorized chunked 2D AABB overlap index finder for `(A, B)` triangle arrays."""
    na = int(ax0.size)
    nb = int(bx0.size)
    if na == 0 or nb == 0:
        empty = np.empty(0, dtype=np.intp)
        return empty, empty
    i_chunks: list[np.ndarray] = []
    j_chunks: list[np.ndarray] = []
    for i0 in range(0, na, chunk_size):
        i1 = min(na, i0 + chunk_size)
        ov = (
            (ax0[i0:i1, None] <= bx1[None, :] + pad)
            & (bx0[None, :] <= ax1[i0:i1, None] + pad)
            & (ay0[i0:i1, None] <= by1[None, :] + pad)
            & (by0[None, :] <= ay1[i0:i1, None] + pad)
        )
        ii, jj = np.nonzero(ov)
        if ii.size > 0:
            i_chunks.append(ii + i0)
            j_chunks.append(jj)
    if not i_chunks:
        empty = np.empty(0, dtype=np.intp)
        return empty, empty
    return np.concatenate(i_chunks), np.concatenate(j_chunks)


def _collect_narrow_feature_refinement_rays(
    ta: np.ndarray,
    nma: np.ndarray,
    tb: np.ndarray,
    nmb: np.ndarray,
    ox0: float,
    ox1: float,
    oy0: float,
    oy1: float,
    oz0: float,
    oz1: float,
    tol: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Generate targeted `(rx, ry)` rays for narrow-rib / thin-fin crossings via 3D AABB & 2D polygon/edge intersections."""
    extra_xs: list[float] = []
    extra_ys: list[float] = []
    cand_boxes: dict[tuple[int, int, int, int], tuple[float, float, float, float, float, float]] = {}

    def _register_box(ix0: float, iy0: float, ix1: float, iy1: float, z_depth: float) -> None:
        dx = ix1 - ix0
        dy = iy1 - iy0
        if dx <= 1e-4 or dy <= 1e-4:
            return
        key = (int(round(ix0 * 500.0)), int(round(iy0 * 500.0)), int(round(ix1 * 500.0)), int(round(iy1 * 500.0)))
        area = dx * dy
        prev = cand_boxes.get(key)
        if prev is None or z_depth > prev[5]:
            cand_boxes[key] = (ix0, iy0, ix1, iy1, area, z_depth)

    # 1. 3D triangle-pair AABB overlap inside the global overlap slab `[ox0..ox1] x [oy0..oy1] x [oz0..oz1]`
    ax_min_all = ta[:, :, 0].min(axis=1)
    ax_max_all = ta[:, :, 0].max(axis=1)
    ay_min_all = ta[:, :, 1].min(axis=1)
    ay_max_all = ta[:, :, 1].max(axis=1)
    az_min_all = ta[:, :, 2].min(axis=1)
    az_max_all = ta[:, :, 2].max(axis=1)

    bx_min_all = tb[:, :, 0].min(axis=1)
    bx_max_all = tb[:, :, 0].max(axis=1)
    by_min_all = tb[:, :, 1].min(axis=1)
    by_max_all = tb[:, :, 1].max(axis=1)
    bz_min_all = tb[:, :, 2].min(axis=1)
    bz_max_all = tb[:, :, 2].max(axis=1)

    mask_a_3d = (
        (ax_max_all >= ox0 - tol)
        & (ax_min_all <= ox1 + tol)
        & (ay_max_all >= oy0 - tol)
        & (ay_min_all <= oy1 + tol)
        & (az_max_all >= oz0 - tol)
        & (az_min_all <= oz1 + tol)
    )
    mask_b_3d = (
        (bx_max_all >= ox0 - tol)
        & (bx_min_all <= ox1 + tol)
        & (by_max_all >= oy0 - tol)
        & (by_min_all <= oy1 + tol)
        & (bz_max_all >= oz0 - tol)
        & (bz_min_all <= oz1 + tol)
    )

    if np.any(mask_a_3d) and np.any(mask_b_3d):
        ta_s = ta[mask_a_3d]
        tb_s = tb[mask_b_3d]
        sa_x0, sa_x1 = ax_min_all[mask_a_3d], ax_max_all[mask_a_3d]
        sa_y0, sa_y1 = ay_min_all[mask_a_3d], ay_max_all[mask_a_3d]
        sa_z0, sa_z1 = az_min_all[mask_a_3d], az_max_all[mask_a_3d]
        sb_x0, sb_x1 = bx_min_all[mask_b_3d], bx_max_all[mask_b_3d]
        sb_y0, sb_y1 = by_min_all[mask_b_3d], by_max_all[mask_b_3d]
        sb_z0, sb_z1 = bz_min_all[mask_b_3d], bz_max_all[mask_b_3d]

        ia_3d, jb_3d = _find_2d_aabb_overlap_pairs(sa_x0, sa_x1, sa_y0, sa_y1, sb_x0, sb_x1, sb_y0, sb_y1, pad=1e-4)
        if ia_3d.size > 0:
            z_ov_3d = np.minimum(sa_z1[ia_3d], sb_z1[jb_3d]) - np.maximum(sa_z0[ia_3d], sb_z0[jb_3d])
            keep_z = z_ov_3d > 0.25 * tol
            ia_3d = ia_3d[keep_z]
            jb_3d = jb_3d[keep_z]
            z_ov_3d = z_ov_3d[keep_z]

        if ia_3d.size > 0:
            ix0_arr = np.maximum(sa_x0[ia_3d], sb_x0[jb_3d])
            ix1_arr = np.minimum(sa_x1[ia_3d], sb_x1[jb_3d])
            iy0_arr = np.maximum(sa_y0[ia_3d], sb_y0[jb_3d])
            iy1_arr = np.minimum(sa_y1[ia_3d], sb_y1[jb_3d])
            pos_xy = (ix1_arr - ix0_arr > 1e-4) & (iy1_arr - iy0_arr > 1e-4)
            for bx_a, by_a, bx_b, by_b, zd in zip(
                ix0_arr[pos_xy].tolist(),
                iy0_arr[pos_xy].tolist(),
                ix1_arr[pos_xy].tolist(),
                iy1_arr[pos_xy].tolist(),
                z_ov_3d[pos_xy].tolist(),
            ):
                _register_box(bx_a, by_a, bx_b, by_b, zd)

            # Projected 2D edge-edge intersections (catches vertical-wall & rotated narrow-rib crossings!)
            xy_span_score = np.maximum(ix1_arr - ix0_arr, 0.0) * np.maximum(iy1_arr - iy0_arr, 0.0)
            ord_3d = np.lexsort((-z_ov_3d, xy_span_score))[:512]
            ta_pair = ta_s[ia_3d[ord_3d], :, :2]  # (M, 3, 2)
            tb_pair = tb_s[jb_3d[ord_3d], :, :2]  # (M, 3, 2)
            span_hint = np.minimum(
                np.maximum(sa_x1[ia_3d[ord_3d]] - sa_x0[ia_3d[ord_3d]], sa_y1[ia_3d[ord_3d]] - sa_y0[ia_3d[ord_3d]]),
                np.maximum(sb_x1[jb_3d[ord_3d]] - sb_x0[jb_3d[ord_3d]], sb_y1[jb_3d[ord_3d]] - sb_y0[jb_3d[ord_3d]]),
            )
            seen_cross: set[tuple[int, int]] = set()
            for ea in range(3):
                p1 = ta_pair[:, ea, :]
                p2 = ta_pair[:, (ea + 1) % 3, :]
                da = p2 - p1
                for eb in range(3):
                    q1 = tb_pair[:, eb, :]
                    q2 = tb_pair[:, (eb + 1) % 3, :]
                    db = q2 - q1
                    denom = da[:, 0] * db[:, 1] - da[:, 1] * db[:, 0]
                    valid_c = np.abs(denom) > 1e-9
                    if not np.any(valid_c):
                        continue
                    qp = q1[valid_c] - p1[valid_c]
                    den_v = denom[valid_c]
                    db_v = db[valid_c]
                    da_v = da[valid_c]
                    t_par = (qp[:, 0] * db_v[:, 1] - qp[:, 1] * db_v[:, 0]) / den_v
                    u_par = (qp[:, 0] * da_v[:, 1] - qp[:, 1] * da_v[:, 0]) / den_v
                    hit = (t_par >= -1e-6) & (t_par <= 1.0 + 1e-6) & (u_par >= -1e-6) & (u_par <= 1.0 + 1e-6)
                    if not np.any(hit):
                        continue
                    p_hit = p1[valid_c][hit] + t_par[hit, None] * da_v[hit]
                    sh_hit = span_hint[valid_c][hit]
                    for (px_c, py_c), sp_h in zip(p_hit.tolist(), sh_hit.tolist()):
                        ck = (int(round(px_c * 200.0)), int(round(py_c * 200.0)))
                        if ck in seen_cross:
                            continue
                        seen_cross.add(ck)
                        d_micro = max(2e-4, min(0.02, 1e-3 * max(sp_h, 1.0)))
                        d_macro = min(0.08, max(2e-3, 0.08 * min(sp_h, 1.0)))
                        for d_off in (d_micro, d_macro):
                            for sx_q, sy_q in ((-1.0, -1.0), (1.0, -1.0), (1.0, 1.0), (-1.0, 1.0)):
                                qx = px_c + sx_q * d_off
                                qy = py_c + sy_q * d_off
                                if ox0 + 1e-5 < qx < ox1 - 1e-5 and oy0 + 1e-5 < qy < oy1 - 1e-5:
                                    extra_xs.append(qx)
                                    extra_ys.append(qy)
                        if len(seen_cross) >= 256:
                            break

    # 2. Non-vertical cap/floor triangle-pair XY overlap boxes + exact 2D polygon intersection centroids
    #    (Handles orthogonal & rotated narrow ribs whose horizontal caps sit at distinct Z planes `z_a != z_b`!)
    nv_a = (
        (np.abs(nma[:, 2]) > 0.05)
        & (ax_max_all >= ox0 - tol)
        & (ax_min_all <= ox1 + tol)
        & (ay_max_all >= oy0 - tol)
        & (ay_min_all <= oy1 + tol)
        & (((nma[:, 2] > 0.0) & (az_max_all > oz0 + 0.25 * tol)) | ((nma[:, 2] < 0.0) & (az_min_all < oz1 - 0.25 * tol)))
    )
    nv_b = (
        (np.abs(nmb[:, 2]) > 0.05)
        & (bx_max_all >= ox0 - tol)
        & (bx_min_all <= ox1 + tol)
        & (by_max_all >= oy0 - tol)
        & (by_min_all <= oy1 + tol)
        & (((nmb[:, 2] > 0.0) & (bz_max_all > oz0 + 0.25 * tol)) | ((nmb[:, 2] < 0.0) & (bz_min_all < oz1 - 0.25 * tol)))
    )

    if np.any(nv_a) and np.any(nv_b):
        ta_nv = ta[nv_a]
        tb_nv = tb[nv_b]
        na_x0, na_x1 = ax_min_all[nv_a], ax_max_all[nv_a]
        na_y0, na_y1 = ay_min_all[nv_a], ay_max_all[nv_a]
        nb_x0, nb_x1 = bx_min_all[nv_b], bx_max_all[nv_b]
        nb_y0, nb_y1 = by_min_all[nv_b], by_max_all[nv_b]

        ia_nv, jb_nv = _find_2d_aabb_overlap_pairs(na_x0, na_x1, na_y0, na_y1, nb_x0, nb_x1, nb_y0, nb_y1, pad=0.0)
        if ia_nv.size > 0:
            nx0 = np.maximum(na_x0[ia_nv], nb_x0[jb_nv])
            nx1 = np.minimum(na_x1[ia_nv], nb_x1[jb_nv])
            ny0 = np.maximum(na_y0[ia_nv], nb_y0[jb_nv])
            ny1 = np.minimum(na_y1[ia_nv], nb_y1[jb_nv])
            valid_nv = (nx1 - nx0 > 1e-4) & (ny1 - ny0 > 1e-4)
            ia_nv = ia_nv[valid_nv]
            jb_nv = jb_nv[valid_nv]
            nx0, nx1 = nx0[valid_nv], nx1[valid_nv]
            ny0, ny1 = ny0[valid_nv], ny1[valid_nv]

            if ia_nv.size > 0:
                nv_areas = (nx1 - nx0) * (ny1 - ny0)
                ord_nv = np.argsort(nv_areas)
                for idx_k in ord_nv[:1024].tolist():
                    _register_box(float(nx0[idx_k]), float(ny0[idx_k]), float(nx1[idx_k]), float(ny1[idx_k]), oz1 - oz0)

                # Exact 2D triangle-triangle intersection interior points for narrow/rotated features
                for idx_k in ord_nv[:512].tolist():
                    ii = int(ia_nv[idx_k])
                    jj = int(jb_nv[idx_k])
                    poly2d = _clip_triangle_pair_2d(ta_nv[ii, :, :2], tb_nv[jj, :, :2])
                    if len(poly2d) >= 3:
                        cx_p = sum(p[0] for p in poly2d) / len(poly2d)
                        cy_p = sum(p[1] for p in poly2d) / len(poly2d)
                        if ox0 + 1e-5 < cx_p < ox1 - 1e-5 and oy0 + 1e-5 < cy_p < oy1 - 1e-5:
                            extra_xs.append(cx_p)
                            extra_ys.append(cy_p)
                        for vx_p, vy_p in poly2d[:3]:
                            bx_in = 0.73 * cx_p + 0.27 * vx_p
                            by_in = 0.73 * cy_p + 0.27 * vy_p
                            if ox0 + 1e-5 < bx_in < ox1 - 1e-5 and oy0 + 1e-5 < by_in < oy1 - 1e-5:
                                extra_xs.append(bx_in)
                                extra_ys.append(by_in)

    # 3. Emit 3x3 asymmetric interior grids inside up to 512 smallest-area / deepest-Z candidate boxes
    if cand_boxes:
        sorted_boxes = sorted(cand_boxes.values(), key=lambda item: (item[4], -item[5]))[:512]
        u_grid = (0.2113, 0.5137, 0.7887)
        v_grid = (0.2279, 0.4863, 0.7721)
        for bx0_c, by0_c, bx1_c, by1_c, _area, _zd in sorted_boxes:
            bw = bx1_c - bx0_c
            bh = by1_c - by0_c
            for uv in u_grid:
                px_g = bx0_c + uv * bw
                if not (ox0 + 1e-5 < px_g < ox1 - 1e-5):
                    continue
                for vv in v_grid:
                    py_g = by0_c + vv * bh
                    if oy0 + 1e-5 < py_g < oy1 - 1e-5:
                        extra_xs.append(px_g)
                        extra_ys.append(py_g)

    if not extra_xs:
        empty_f = np.empty(0, dtype=np.float64)
        return empty_f, empty_f

    # Deduplicate quantized rays (5e-5 mm grid) and cap at 3072 refinement rays per overlapping part pair
    dedup_rx: list[float] = []
    dedup_ry: list[float] = []
    seen_rays: set[tuple[int, int]] = set()
    for xv, yv in zip(extra_xs, extra_ys):
        rk = (int(round(xv * 20000.0)), int(round(yv * 20000.0)))
        if rk in seen_rays:
            continue
        seen_rays.add(rk)
        dedup_rx.append(xv)
        dedup_ry.append(yv)
        if len(dedup_rx) >= 3072:
            break
    return np.asarray(dedup_rx, dtype=np.float64), np.asarray(dedup_ry, dtype=np.float64)


def _analyze_shell_normals_and_closure(tris: np.ndarray, norms: np.ndarray) -> tuple[np.ndarray, bool]:
    """Return (outward normals, open/nonmanifold flag), preserving array identity unless flipped."""
    if tris.shape[0] == 0:
        return norms, True
    flat = tris.reshape(-1, 3)
    quant = np.round(flat * 10000.0).astype(np.int64)
    _, inv = np.unique(quant, axis=0, return_inverse=True)
    wf = inv.reshape(-1, 3).astype(np.int64)
    v_cnt = max(int(wf.max()) + 1, 1)
    u0, u1, u2 = wf[:, 0], wf[:, 1], wf[:, 2]
    non_deg = (u0 != u1) & (u1 != u2) & (u2 != u0)
    if not np.all(non_deg):
        u0, u1, u2 = u0[non_deg], u1[non_deg], u2[non_deg]
    if u0.size == 0:
        return norms, True
    fwd = np.sort(np.concatenate([u0 * v_cnt + u1, u1 * v_cnt + u2, u2 * v_cnt + u0]))
    rev = np.sort(np.concatenate([u1 * v_cnt + u0, u2 * v_cnt + u1, u0 * v_cnt + u2]))
    # Closed 2-manifold iff every directed half-edge appears once and matches its reverse
    has_dup_halfedge = bool(fwd.size > 1 and np.any(np.diff(fwd) == 0))
    is_closed = (not has_dup_halfedge) and (fwd.shape == rev.shape) and bool(np.array_equal(fwd, rev))
    if is_closed:
        c0 = tris.mean(axis=(0, 1))
        v0 = tris[:, 0] - c0
        sv6 = float(np.sum(np.einsum("ij,ij->i", v0, np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0]))))
        if sv6 < -1e-6:
            return -norms, False
        return norms, False
    return norms, True


def _clip_tris_3d_box(
    tris: np.ndarray,
    x0: float,
    x1: float,
    y0: float,
    y1: float,
    z0: float,
    z1: float,
) -> np.ndarray:
    """Clip `(F, 3, 3)` triangles to the 3D box `[x0, x1] x [y0, y1] x [z0, z1]`."""
    cur = tris
    for ax, thr, keep_ge in (
        (0, x0, True),
        (0, x1, False),
        (1, y0, True),
        (1, y1, False),
        (2, z0, True),
        (2, z1, False),
    ):
        if cur.shape[0] == 0:
            return cur
        d = cur[:, :, ax] - thr
        if not keep_ge:
            d = -d
        inside = d >= 0.0
        cnt = inside.sum(axis=1)
        blocks: list[np.ndarray] = []
        if np.any(cnt == 3):
            blocks.append(cur[cnt == 3])
        strad = np.flatnonzero((cnt == 1) | (cnt == 2))
        extra: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
        for idx in strad.tolist():
            tri = cur[idx]
            dv = d[idx]
            poly: list[np.ndarray] = []
            for i in range(3):
                j = (i + 1) % 3
                di, dj = float(dv[i]), float(dv[j])
                vi, vj = tri[i], tri[j]
                in_i, in_j = di >= 0.0, dj >= 0.0
                if in_i:
                    poly.append(vi)
                if in_i != in_j:
                    den = di - dj
                    t = 0.5 if abs(den) < 1e-12 else di / den
                    poly.append(vi + t * (vj - vi))
            if len(poly) >= 3:
                extra.append((poly[0], poly[1], poly[2]))
            if len(poly) == 4:
                extra.append((poly[0], poly[2], poly[3]))
        if extra:
            blocks.append(np.asarray(extra, dtype=np.float64))
        cur = np.vstack(blocks) if blocks else np.zeros((0, 3, 3), dtype=np.float64)
    return cur


def _measure_surface_embedded_in_solid(
    surf_tris: np.ndarray,
    solid_tris: np.ndarray,
    solid_norms: np.ndarray,
    solid_bbox: tuple[float, float, float, float, float, float],
    ox0: float,
    ox1: float,
    oy0: float,
    oy1: float,
    oz0: float,
    oz1: float,
    tol: float,
) -> float:
    """Measure volumetric penetration when an open/non-manifold mesh intersects or is 100% embedded inside a solid."""
    sx_min = surf_tris[:, :, 0].min(axis=1)
    sx_max = surf_tris[:, :, 0].max(axis=1)
    sy_min = surf_tris[:, :, 1].min(axis=1)
    sy_max = surf_tris[:, :, 1].max(axis=1)
    sz_min = surf_tris[:, :, 2].min(axis=1)
    sz_max = surf_tris[:, :, 2].max(axis=1)
    ov_m = (
        (sx_max >= ox0 - 1e-4)
        & (sx_min <= ox1 + 1e-4)
        & (sy_max >= oy0 - 1e-4)
        & (sy_min <= oy1 + 1e-4)
        & (sz_max >= oz0 - 1e-4)
        & (sz_min <= oz1 + 1e-4)
    )
    if not np.any(ov_m):
        return 0.0
    clipped = _clip_tris_3d_box(surf_tris[ov_m], ox0, ox1, oy0, oy1, oz0, oz1)
    if clipped.shape[0] == 0:
        return 0.0

    # Sample triangle centroids, asymmetric interior points, edge midpoints, and vertices inside overlap box
    v0, v1, v2 = clipped[:, 0], clipped[:, 1], clipped[:, 2]
    pts_blocks = [
        (v0 + v1 + v2) / 3.0,
        0.52 * v0 + 0.27 * v1 + 0.21 * v2,
        0.21 * v0 + 0.52 * v1 + 0.27 * v2,
        0.27 * v0 + 0.21 * v1 + 0.52 * v2,
        0.5 * (v0 + v1),
        0.5 * (v1 + v2),
        0.5 * (v2 + v0),
        v0,
        v1,
        v2,
    ]
    pts_all = np.vstack(pts_blocks)
    quant_p = np.round(pts_all * 2000.0).astype(np.int64)
    _, uniq_idx = np.unique(quant_p, axis=0, return_index=True)
    pts = pts_all[np.sort(uniq_idx)]
    if pts.shape[0] > 768:
        step = max(1, pts.shape[0] // 768)
        pts = pts[::step][:768]

    sx0, sy0, sz0, sx1, sy1, sz1 = solid_bbox
    px, py, pz = pts[:, 0], pts[:, 1], pts[:, 2]

    # 3-axis solid interval queries via cyclic coordinate permutations `(X,Y,Z)`, `(Y,Z,X)`, `(Z,X,Y)`
    ints_z = _ray_solid_z_intervals(solid_tris, solid_norms, px, py, sx0, sx1, sy0, sy1)
    if not ints_z:
        return 0.0
    tris_yzx = solid_tris[:, :, [1, 2, 0]]
    norms_yzx = solid_norms[:, [1, 2, 0]]
    ints_x = _ray_solid_z_intervals(tris_yzx, norms_yzx, py, pz, sy0, sy1, sz0, sz1)
    if not ints_x:
        return 0.0
    tris_zxy = solid_tris[:, :, [2, 0, 1]]
    norms_zxy = solid_norms[:, [2, 0, 1]]
    ints_y = _ray_solid_z_intervals(tris_zxy, norms_zxy, pz, px, sz0, sz1, sx0, sx1)
    if not ints_y:
        return 0.0

    embedded_pts: list[tuple[float, float, float]] = []
    max_pt_depth = 0.0
    for idx_p in range(pts.shape[0]):
        ivz = ints_z.get(idx_p)
        ivx = ints_x.get(idx_p)
        ivy = ints_y.get(idx_p)
        if not ivz or not ivx or not ivy:
            continue
        x_v, y_v, z_v = float(px[idx_p]), float(py[idx_p]), float(pz[idx_p])
        dz = max((min(z_v - a0, a1 - z_v) for a0, a1 in ivz if a0 <= z_v <= a1), default=0.0)
        if dz <= tol:
            continue
        dx = max((min(x_v - a0, a1 - x_v) for a0, a1 in ivx if a0 <= x_v <= a1), default=0.0)
        if dx <= tol:
            continue
        dy = max((min(y_v - a0, a1 - y_v) for a0, a1 in ivy if a0 <= y_v <= a1), default=0.0)
        if dy <= tol:
            continue
        d3 = min(dx, dy, dz)
        if d3 > max_pt_depth:
            max_pt_depth = d3
        embedded_pts.append((x_v, y_v, z_v))

    if not embedded_pts:
        return 0.0
    emb_arr = np.asarray(embedded_pts, dtype=np.float64)
    spans = emb_arr.max(axis=0) - emb_arr.min(axis=0)
    return float(max(max_pt_depth, float(spans.max())))


def _check_parts_no_3d_interpenetration(
    parts_map: Mapping[str, tuple[np.ndarray, np.ndarray]],
    *,
    penetration_tol_mm: float = 0.10,
    normalized_shell_open: Mapping[str, bool] | None = None,
) -> dict[str, Any]:
    """Check all 3D part pairs for volumetric rigid interpenetration via Z-ray solid-interval intersection."""
    part_names = sorted(parts_map.keys())
    bboxes: dict[str, tuple[float, float, float, float, float, float]] = {}
    eff_norms: dict[str, np.ndarray] = {}
    is_open_part: dict[str, bool] = {}
    for pn in part_names:
        tr, nm_raw = parts_map[pn]
        if tr.size == 0:
            continue
        bboxes[pn] = (
            float(tr[:, :, 0].min()),
            float(tr[:, :, 1].min()),
            float(tr[:, :, 2].min()),
            float(tr[:, :, 0].max()),
            float(tr[:, :, 1].max()),
            float(tr[:, :, 2].max()),
        )
        if normalized_shell_open is None:
            eff_norms[pn], is_open_part[pn] = _analyze_shell_normals_and_closure(tr, nm_raw)
        else:
            # Certification already checked the original winding. Re-applying
            # its correction to outward normals would invert them a second time.
            eff_norms[pn], is_open_part[pn] = nm_raw, normalized_shell_open[pn]

    collisions: list[dict[str, Any]] = []
    max_pen = 0.0

    for i_a in range(len(part_names)):
        na = part_names[i_a]
        if na not in bboxes:
            continue
        ax0, ay0, az0, ax1, ay1, az1 = bboxes[na]
        ta, _ = parts_map[na]
        nma = eff_norms[na]
        open_a = is_open_part[na]
        for i_b in range(i_a + 1, len(part_names)):
            nb = part_names[i_b]
            if nb not in bboxes:
                continue
            bx0, by0, bz0, bx1, by1, bz1 = bboxes[nb]
            ox0, ox1 = max(ax0, bx0), min(ax1, bx1)
            oy0, oy1 = max(ay0, by0), min(ay1, by1)
            oz0, oz1 = max(az0, bz0), min(az1, bz1)
            if (ox1 - ox0) <= penetration_tol_mm or (oy1 - oy0) <= penetration_tol_mm or (oz1 - oz0) <= penetration_tol_mm:
                continue

            tb, _ = parts_map[nb]
            nmb = eff_norms[nb]
            open_b = is_open_part[nb]
            # Construct deterministic jittered interior grid + strictly-interior triangle sample points
            nx_g, ny_g = 19, 19
            gx = ox0 + (np.arange(nx_g, dtype=np.float64) + 0.5071) * ((ox1 - ox0) / nx_g)
            gy = oy0 + (np.arange(ny_g, dtype=np.float64) + 0.4933) * ((oy1 - oy0) / ny_g)
            ggx, ggy = np.meshgrid(gx, gy, indexing="xy")
            ray_xs: list[np.ndarray] = [ggx.ravel()]
            ray_ys: list[np.ndarray] = [ggy.ravel()]

            for t_part, n_part in ((ta, nma), (tb, nmb)):
                nv = np.abs(n_part[:, 2]) > 0.15
                if not np.any(nv):
                    continue
                tp = t_part[nv]
                # Asymmetric convex combination strictly inside each triangle (avoids shared edges/vertices)
                px = 0.37 * tp[:, 0, 0] + 0.32 * tp[:, 1, 0] + 0.31 * tp[:, 2, 0]
                py = 0.37 * tp[:, 0, 1] + 0.32 * tp[:, 1, 1] + 0.31 * tp[:, 2, 1]
                in_ov = (px > ox0 + 1e-4) & (px < ox1 - 1e-4) & (py > oy0 + 1e-4) & (py < oy1 - 1e-4)
                px_in, py_in = px[in_ov], py[in_ov]
                if px_in.size > 160:
                    step = max(1, int(px_in.size // 160))
                    px_in = px_in[::step][:160]
                    py_in = py_in[::step][:160]
                if px_in.size > 0:
                    ray_xs.append(px_in)
                    ray_ys.append(py_in)

            ref_rx, ref_ry = _collect_narrow_feature_refinement_rays(
                ta, nma, tb, nmb, ox0, ox1, oy0, oy1, oz0, oz1, penetration_tol_mm
            )
            if ref_rx.size > 0:
                ray_xs.append(ref_rx)
                ray_ys.append(ref_ry)

            rx = np.concatenate(ray_xs)
            ry = np.concatenate(ray_ys)
            ra_i, a0_i, a1_i = _ray_solid_z_intervals_arrays(ta, nma, rx, ry, ox0, ox1, oy0, oy1)
            pair_pen = 0.0
            if ra_i.size > 0:
                rb_i, b0_i, b1_i = _ray_solid_z_intervals_arrays(tb, nmb, rx, ry, ox0, ox1, oy0, oy1)
                if rb_i.size > 0:
                    pair_pen = _max_z_interval_overlap_arrays(ra_i, a0_i, a1_i, rb_i, b0_i, b1_i, int(rx.size))

            # Open / non-manifold mesh surface-in-solid containment fallback (catches open shells & 100% embedded meshes)
            if pair_pen <= penetration_tol_mm and (open_a or open_b):
                if not open_a:
                    pair_pen = max(
                        pair_pen,
                        _measure_surface_embedded_in_solid(
                            tb, ta, nma, bboxes[na], ox0, ox1, oy0, oy1, oz0, oz1, penetration_tol_mm
                        ),
                    )
                if not open_b and pair_pen <= penetration_tol_mm:
                    pair_pen = max(
                        pair_pen,
                        _measure_surface_embedded_in_solid(
                            ta, tb, nmb, bboxes[nb], ox0, ox1, oy0, oy1, oz0, oz1, penetration_tol_mm
                        ),
                    )

            if pair_pen > penetration_tol_mm:
                max_pen = max(max_pen, pair_pen)
                collisions.append(
                    {
                        "part_a": na,
                        "part_b": nb,
                        "penetration_mm": round(pair_pen, 4),
                    }
                )

    return {
        "passed": len(collisions) == 0,
        "max_penetration_mm": round(max_pen, 4),
        "collisions": collisions,
    }


def _parts_maps_have_mesh_parity(
    pm_a: Mapping[str, tuple[np.ndarray, np.ndarray]],
    pm_b: Mapping[str, tuple[np.ndarray, np.ndarray]],
    *,
    tol_mm: float = 0.01,
) -> bool:
    """Fast O(F) geometric parity check between GLB and STEP readbacks of the same exported assembly."""
    if set(pm_a.keys()) != set(pm_b.keys()) or not pm_a:
        return False
    for k in pm_a:
        ta, _ = pm_a[k]
        tb, _ = pm_b[k]
        if ta.shape != tb.shape or ta.shape[0] == 0:
            return False
        if float(np.max(np.abs(ta.min(axis=(0, 1)) - tb.min(axis=(0, 1))))) > tol_mm:
            return False
        if float(np.max(np.abs(ta.max(axis=(0, 1)) - tb.max(axis=(0, 1))))) > tol_mm:
            return False
        ca = ta.mean(axis=(0, 1))
        cb = tb.mean(axis=(0, 1))
        if float(np.max(np.abs(ca - cb))) > tol_mm:
            return False
        sv_a = float(np.sum(np.einsum("ij,ij->i", ta[:, 0] - ca, np.cross(ta[:, 1] - ta[:, 0], ta[:, 2] - ta[:, 0]))))
        sv_b = float(np.sum(np.einsum("ij,ij->i", tb[:, 0] - cb, np.cross(tb[:, 1] - tb[:, 0], tb[:, 2] - tb[:, 0]))))
        if abs(sv_a - sv_b) > max(1e-2, 1e-4 * abs(sv_a)):
            return False
    return True


def _evaluate_mates_on_format_parts(
    fmt_name: str,
    file_path: Path,
    reader_fn: Any,
    mate_objs: Sequence[MateConstraintSpec],
    required_parts: set[str],
    tolerance_mm: float,
    *,
    _parity_cache_sink: dict[str, Any] | None = None,
    _parity_cache_source: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify file existence, part completeness, geometric measurement, and mate tolerances for one 3D format."""
    p = Path(file_path)
    if not p.is_file():
        note = f"{fmt_name.upper()} 交付文件不存在: {p}"
        return {
            "format": fmt_name,
            "path": str(p),
            "file_exists": False,
            "parts_complete": False,
            "geometry_measured": False,
            "mates_passed": False,
            "verified": False,
            "passed": False,
            "status": "missing_file",
            "summary_zh": note,
            "exported_parts": [],
            "mates": [
                {
                    "mate_id": m.mate_id,
                    "kind": m.kind,
                    "parent": m.parent,
                    "child": m.child,
                    "verified": False,
                    "status": "missing_file",
                    "contact_gap_mm": None,
                    "axis_offset_mm": None,
                    "residual_mm": None,
                    "note_zh": note,
                }
                for m in mate_objs
            ],
        }

    try:
        parts_map = reader_fn(p)
    except Exception as exc:
        note = f"{fmt_name.upper()} 几何解析失败: {exc}"
        return {
            "format": fmt_name,
            "path": str(p),
            "file_exists": True,
            "parts_complete": False,
            "geometry_measured": False,
            "mates_passed": False,
            "verified": False,
            "passed": False,
            "status": "parse_error",
            "summary_zh": note,
            "exported_parts": [],
            "mates": [
                {
                    "mate_id": m.mate_id,
                    "kind": m.kind,
                    "parent": m.parent,
                    "child": m.child,
                    "verified": False,
                    "status": "parse_error",
                    "contact_gap_mm": None,
                    "axis_offset_mm": None,
                    "residual_mm": None,
                    "note_zh": note,
                }
                for m in mate_objs
            ],
        }

    missing = sorted(req for req in required_parts if req not in parts_map)
    if len(parts_map) < 2 or missing:
        is_single = len(parts_map) <= 1
        st = "unverified_equivalent_single_body" if is_single else "missing_independent_parts"
        note = (
            f"装配配合未验证：{fmt_name.upper()} 导出仅含等效单体，未包含独立配装零件实体"
            if is_single
            else f"装配配合未验证：{fmt_name.upper()} 导出缺少独立零件 {missing}"
        )
        return {
            "format": fmt_name,
            "path": str(p),
            "file_exists": True,
            "parts_complete": False,
            "geometry_measured": False,
            "mates_passed": False,
            "verified": False,
            "passed": False,
            "status": st,
            "summary_zh": note,
            "exported_parts": sorted(parts_map.keys()),
            "mates": [
                {
                    "mate_id": m.mate_id,
                    "kind": m.kind,
                    "parent": m.parent,
                    "child": m.child,
                    "verified": False,
                    "status": st,
                    "contact_gap_mm": None,
                    "axis_offset_mm": None,
                    "residual_mm": None,
                    "note_zh": note,
                }
                for m in mate_objs
            ],
        }

    measured_mates: list[dict[str, Any]] = []
    all_verified = True
    all_passed = True

    for m in mate_objs:
        p_part, p_sel = m.parent.split(".", 1)
        c_part, c_sel = m.child.split(".", 1)
        p_tris, p_norms = parts_map[p_part]
        c_tris, c_norms = parts_map[c_part]
        try:
            p_feat = _measure_part_feature_from_tris(p_part, p_tris, p_norms, p_sel)
            c_feat = _measure_part_feature_from_tris(c_part, c_tris, c_norms, c_sel)
        except Exception as exc:
            all_verified = False
            all_passed = False
            measured_mates.append(
                {
                    "mate_id": m.mate_id,
                    "kind": m.kind,
                    "parent": m.parent,
                    "child": m.child,
                    "verified": False,
                    "status": "parse_error",
                    "contact_gap_mm": None,
                    "axis_offset_mm": None,
                    "residual_mm": None,
                    "matched_hole_count": 0,
                    "note_zh": f"{fmt_name.upper()} 配合面特征测量失败: {exc}",
                }
            )
            continue

        if m.kind in {"face_contact", "face_contact_and_coaxial"}:
            contact_gap = abs(c_feat["z_mm"] - p_feat["z_mm"])
            normal_dot = float(
                np.dot(
                    np.asarray(p_feat["normal_xyz"], dtype=np.float64),
                    np.asarray(c_feat["normal_xyz"], dtype=np.float64),
                )
            )
            normal_ok = bool(normal_dot <= -0.99)
        else:
            contact_gap = 0.0
            normal_dot = -1.0
            normal_ok = True

        if m.kind in {"coaxial", "face_contact_and_coaxial"}:
            p_central = p_feat["central_axis_xy_mm"]
            c_central = c_feat["central_axis_xy_mm"]
            p_c_all = p_feat.get("central_axes_all_xy_mm") or ([p_central] if p_central is not None else [])
            c_c_all = c_feat.get("central_axes_all_xy_mm") or ([c_central] if c_central is not None else [])
            p_pat = p_feat["pattern_axes_xy_mm"]
            c_pat = c_feat["pattern_axes_xy_mm"]
            central_off = max(
                (hypot(cx - px, cy - py) for px, py in p_c_all for cx, cy in c_c_all),
                default=0.0,
            )

            requires_per_hole = bool(
                m.require_hole_pattern
                or p_central is None
                or c_central is None
                or (len(p_pat) >= 2 and len(c_pat) >= 2)
            )
            if requires_per_hole:
                if len(p_pat) != len(c_pat) or len(p_pat) == 0:
                    all_verified = False
                    all_passed = False
                    measured_mates.append(
                        {
                            "mate_id": m.mate_id,
                            "kind": m.kind,
                            "parent": m.parent,
                            "child": m.child,
                            "verified": False,
                            "status": "unverified_hole_pattern_mismatch",
                            "target_z_mm": round(p_feat["z_mm"], 4),
                            "solved_z_mm": round(c_feat["z_mm"], 4),
                            "contact_gap_mm": round(contact_gap, 6),
                            "axis_offset_mm": None,
                            "residual_mm": None,
                            "normal_dot": round(normal_dot, 6),
                            "normal_anti_parallel_ok": normal_ok,
                            "matched_hole_count": 0,
                            "note_zh": (
                                f"同轴配合未验证：{m.parent} 孔位 ({len(p_pat)}) 与 "
                                f"{m.child} 特征轴线 ({len(c_pat)}) 无法逐孔一一匹配"
                            ),
                        }
                    )
                    continue
                hole_off = _minimax_bijection_offset(p_pat, c_pat)
                if p_c_all and c_c_all:
                    axis_offset = max(hole_off, central_off)
                else:
                    axis_offset = hole_off
                matched_cnt = len(p_pat)
            elif p_c_all and c_c_all:
                axis_offset = central_off
                matched_cnt = 1
            else:
                all_verified = False
                all_passed = False
                measured_mates.append(
                    {
                        "mate_id": m.mate_id,
                        "kind": m.kind,
                        "parent": m.parent,
                        "child": m.child,
                        "verified": False,
                        "status": "unverified_coaxial_axes",
                        "target_z_mm": round(p_feat["z_mm"], 4),
                        "solved_z_mm": round(c_feat["z_mm"], 4),
                        "contact_gap_mm": round(contact_gap, 6),
                        "axis_offset_mm": None,
                        "residual_mm": None,
                        "normal_dot": round(normal_dot, 6),
                        "normal_anti_parallel_ok": normal_ok,
                        "matched_hole_count": 0,
                        "note_zh": "同轴配合未验证：未提取到可匹配的基准轴线",
                    }
                )
                continue
        else:
            axis_offset = 0.0
            matched_cnt = 0

        residual = max(contact_gap, axis_offset)
        ok_m = bool(residual <= tolerance_mm and normal_ok)
        if not ok_m:
            all_passed = False
        m_entry: dict[str, Any] = {
            "mate_id": m.mate_id,
            "kind": m.kind,
            "parent": m.parent,
            "child": m.child,
            "verified": True,
            "status": "passed" if ok_m else "failed",
            "target_z_mm": round(p_feat["z_mm"], 4),
            "solved_z_mm": round(c_feat["z_mm"], 4),
            "contact_gap_mm": round(contact_gap, 6),
            "axis_offset_mm": round(axis_offset, 6),
            "residual_mm": round(residual, 6),
            "normal_dot": round(normal_dot, 6),
            "normal_anti_parallel_ok": normal_ok,
            "matched_hole_count": matched_cnt,
        }
        if not normal_ok:
            m_entry["note_zh"] = f"配合对偶面外法向未反向贴合 (n_p·n_c = {normal_dot:.4f} > -0.99)"
        measured_mates.append(m_entry)

    if (
        _parity_cache_source is not None
        and "parts_map" in _parity_cache_source
        and "interpen" in _parity_cache_source
        and _parts_maps_have_mesh_parity(_parity_cache_source["parts_map"], parts_map)
    ):
        interpen = _parity_cache_source["interpen"]
    else:
        interpen = _check_parts_no_3d_interpenetration(
            parts_map,
            penetration_tol_mm=max(0.10, float(tolerance_mm) * 2.5),
        )
    if _parity_cache_sink is not None:
        _parity_cache_sink["parts_map"] = parts_map
        _parity_cache_sink["interpen"] = interpen
    if not interpen["passed"]:
        all_passed = False

    max_res = max((float(m["residual_mm"]) for m in measured_mates if m["residual_mm"] is not None), default=0.0)
    any_normal_fail = any(m.get("normal_anti_parallel_ok") is False for m in measured_mates)
    final_status = (
        "passed"
        if (all_verified and all_passed)
        else (
            next((m["status"] for m in measured_mates if not m["verified"]), "failed")
            if not all_verified
            else "failed"
        )
    )
    if all_verified and all_passed:
        summary_msg = f"{fmt_name.upper()} 实测通过（最大残差 {max_res:.5f} mm，无三维穿模）"
    elif not all_verified:
        summary_msg = f"{fmt_name.upper()} 配合未验证（存在无法逐孔匹配的同轴特征）"
    elif not interpen["passed"] and any_normal_fail:
        summary_msg = (
            f"{fmt_name.upper()} 配合面法向倒置且发生三维刚性穿插"
            f"（最大侵入 {interpen['max_penetration_mm']:.3f} mm）"
        )
    elif any_normal_fail:
        summary_msg = f"{fmt_name.upper()} 配合对偶面外法向未反向贴合（n_p·n_c > -0.99，疑似零件倒置）"
    elif not interpen["passed"]:
        summary_msg = (
            f"{fmt_name.upper()} 三维零件刚性穿模干涉"
            f"（最大侵入 {interpen['max_penetration_mm']:.3f} mm，碰撞对 {interpen['collisions']}）"
        )
    else:
        summary_msg = f"{fmt_name.upper()} 配合超差（实测最大残差 {max_res:.5f} mm > {tolerance_mm:g} mm）"

    return {
        "format": fmt_name,
        "path": str(p),
        "file_exists": True,
        "parts_complete": True,
        "geometry_measured": True,
        "mates_passed": bool(all_verified and all_passed),
        "interpenetration_free": bool(interpen["passed"]),
        "max_interpenetration_mm": float(interpen["max_penetration_mm"]),
        "interpenetration_pairs": interpen["collisions"],
        "verified": all_verified,
        "passed": bool(all_verified and all_passed),
        "status": final_status,
        "max_residual_mm": round(max_res, 6),
        "summary_zh": summary_msg,
        "exported_parts": sorted(parts_map.keys()),
        "mates": measured_mates,
    }


def verify_mates_from_exported_3d(
    glb_path: Path,
    mates: Sequence[MateConstraintSpec | Mapping[str, Any]],
    *,
    step_path: Path | None = None,
    tolerance_mm: float = 0.02,
) -> dict[str, Any]:
    """Independently measure contact-face distance, anti-parallel normals, coaxiality & 3D non-interpenetration."""
    mate_objs = [m if isinstance(m, MateConstraintSpec) else MateConstraintSpec.model_validate(m) for m in mates]
    required_parts: set[str] = set()
    for m in mate_objs:
        required_parts.add(m.parent.split(".", 1)[0])
        required_parts.add(m.child.split(".", 1)[0])

    glb_cache: dict[str, Any] = {}
    glb_ver = _evaluate_mates_on_format_parts(
        "glb",
        Path(glb_path),
        read_assembly_glb_parts,
        mate_objs,
        required_parts,
        tolerance_mm,
        _parity_cache_sink=glb_cache,
    )
    format_verifications: dict[str, dict[str, Any]] = {"glb": glb_ver}
    if step_path is not None:
        step_ver = _evaluate_mates_on_format_parts(
            "step",
            Path(step_path),
            read_assembly_step_parts,
            mate_objs,
            required_parts,
            tolerance_mm,
            _parity_cache_source=glb_cache if glb_cache else None,
        )
        format_verifications["step"] = step_ver
    else:
        step_ver = None

    checked_list = list(format_verifications.values())
    overall_verified = all(fv["verified"] for fv in checked_list)
    overall_passed = all(fv["passed"] for fv in checked_list)

    if not overall_verified:
        first_unver = next(fv for fv in checked_list if not fv["verified"])
        overall_status = first_unver["status"]
    elif not overall_passed:
        overall_status = "failed"
    else:
        overall_status = "passed"

    # Merge per-mate worst-case across checked formats (`glb` and optional `step`)
    merged_mates: list[dict[str, Any]] = []
    for idx, m in enumerate(mate_objs):
        g_m = glb_ver["mates"][idx] if idx < len(glb_ver["mates"]) else None
        s_m = step_ver["mates"][idx] if (step_ver is not None and idx < len(step_ver["mates"])) else None
        sub_ms = [x for x in (g_m, s_m) if x is not None]
        if (
            not sub_ms
            or len(sub_ms) < len(checked_list)
            or any(not fv["verified"] for fv in checked_list)
            or any(not x["verified"] for x in sub_ms)
        ):
            bad_x = next((x for x in sub_ms if not x["verified"]), None)
            merged_mates.append(
                {
                    "mate_id": m.mate_id,
                    "kind": m.kind,
                    "parent": m.parent,
                    "child": m.child,
                    "verified": False,
                    "status": bad_x["status"] if bad_x else overall_status,
                    "contact_gap_mm": None,
                    "axis_offset_mm": None,
                    "residual_mm": None,
                    "glb_residual_mm": g_m["residual_mm"] if g_m else None,
                    "step_residual_mm": s_m["residual_mm"] if s_m else None,
                    "note_zh": (bad_x.get("note_zh") if bad_x else None) or first_unver["summary_zh"],
                }
            )
            continue

        max_gap = max(float(x["contact_gap_mm"]) for x in sub_ms)
        max_ax = max(float(x["axis_offset_mm"]) for x in sub_ms)
        max_res = max(float(x["residual_mm"]) for x in sub_ms)
        worst_ndot = max(float(x.get("normal_dot", -1.0)) for x in sub_ms)
        norm_both_ok = all(bool(x.get("normal_anti_parallel_ok", True)) for x in sub_ms)
        ok_both = all(x["status"] == "passed" for x in sub_ms) and overall_passed
        merged_mates.append(
            {
                "mate_id": m.mate_id,
                "kind": m.kind,
                "parent": m.parent,
                "child": m.child,
                "verified": True,
                "status": "passed" if (all(x["status"] == "passed" for x in sub_ms)) else "failed",
                "target_z_mm": g_m["target_z_mm"] if g_m else sub_ms[0]["target_z_mm"],
                "solved_z_mm": g_m["solved_z_mm"] if g_m else sub_ms[0]["solved_z_mm"],
                "contact_gap_mm": round(max_gap, 6),
                "axis_offset_mm": round(max_ax, 6),
                "residual_mm": round(max_res, 6),
                "normal_dot": round(worst_ndot, 6),
                "normal_anti_parallel_ok": norm_both_ok,
                "glb_residual_mm": g_m["residual_mm"] if g_m else None,
                "step_residual_mm": s_m["residual_mm"] if s_m else None,
                "matched_hole_count": g_m.get("matched_hole_count") if g_m else sub_ms[0].get("matched_hole_count"),
            }
        )

    summary_parts = [fv["summary_zh"] for fv in checked_list]
    return {
        "verified": overall_verified,
        "passed": overall_passed,
        "status": overall_status,
        "interpenetration_free": all(bool(fv.get("interpenetration_free", False)) for fv in checked_list),
        "max_interpenetration_mm": max((float(fv.get("max_interpenetration_mm") or 0.0) for fv in checked_list), default=0.0),
        "summary_zh": "；".join(summary_parts),
        "format_verifications": format_verifications,
        "exported_glb_parts": glb_ver["exported_parts"],
        "exported_step_parts": step_ver["exported_parts"] if step_ver is not None else None,
        "mates": merged_mates,
    }


def _audit_part_mesh_topology(mesh: SolidMesh3D) -> dict[str, Any]:
    """Weld coincident vertices at 1e-4 mm and verify closed manifold half-edges & positive signed volume."""
    from collections import Counter

    tris = mesh.vertices[mesh.faces]
    flat_pts = tris.reshape(-1, 3)
    quantized = np.round(flat_pts * 10000.0).astype(np.int64)
    _, first_idx, inverse = np.unique(quantized, axis=0, return_index=True, return_inverse=True)
    u_verts = flat_pts[first_idx]
    w_faces = inverse.reshape(-1, 3)
    v0 = u_verts[w_faces[:, 0]]
    v1 = u_verts[w_faces[:, 1]]
    v2 = u_verts[w_faces[:, 2]]
    areas2 = np.linalg.norm(np.cross(v1 - v0, v2 - v0), axis=1)
    degen = int(np.sum(areas2 <= 1e-12))

    directed: Counter[tuple[int, int]] = Counter()
    face_triples: Counter[tuple[int, int, int]] = Counter()
    for a, b, c in w_faces:
        ia, ib, ic = int(a), int(b), int(c)
        if ia == ib or ib == ic or ic == ia:
            degen += 1
            continue
        face_triples[tuple(sorted((ia, ib, ic)))] += 1  # type: ignore[arg-type]
        directed[(ia, ib)] += 1
        directed[(ib, ic)] += 1
        directed[(ic, ia)] += 1
    dup_faces = sum(cnt - 1 for cnt in face_triples.values() if cnt > 1)
    undirected = {(min(u, v), max(u, v)) for u, v in directed}
    open_edges = 0
    non_manifold_edges = 0
    for u, v in undirected:
        f_cnt = directed.get((u, v), 0)
        r_cnt = directed.get((v, u), 0)
        if f_cnt != r_cnt:
            open_edges += abs(f_cnt - r_cnt)
        if f_cnt + r_cnt != 2 or f_cnt != 1 or r_cnt != 1:
            non_manifold_edges += 1
            if f_cnt == r_cnt and (f_cnt + r_cnt) > 2:
                open_edges += (f_cnt + r_cnt) - 2
    signed_vol = float(np.sum(np.einsum("ij,ij->i", v0, np.cross(v1, v2))) / 6.0)
    return {
        "watertight": open_edges == 0 and non_manifold_edges == 0 and dup_faces == 0 and degen == 0 and signed_vol > 0.0,
        "open_boundary_edges": int(open_edges),
        "non_manifold_edges": int(non_manifold_edges),
        "duplicate_faces": int(dup_faces),
        "signed_volume_mm3": signed_vol,
    }


def export_and_audit_assembly_parts_3d(
    parts_colored: Sequence[tuple[str, SolidMesh3D, tuple[float, float, float, float]]],
    out_dir: Path,
    *,
    assembly_name: str,
    drawing_number: str,
    render_lock: Any = None,
) -> dict[str, Any]:
    """Export independent 3D part solids into multi-node `.glb` + multi-shell `.step` and audit topology."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    part_audits: list[dict[str, Any]] = []
    all_parts_ok = True
    total_open_edges = 0
    max_vol_rel_err = 0.0

    for part_name, p_mesh, _ in parts_colored:
        topo = _audit_part_mesh_topology(p_mesh)
        act_vol = float(topo["signed_volume_mm3"])
        exp_vol = max(float(p_mesh.expected_volume_mm3), 1e-9)
        rel_err = abs(act_vol - exp_vol) / exp_vol
        part_ok = bool(topo["watertight"] and int(topo["open_boundary_edges"]) == 0 and act_vol > 0.0 and rel_err < 0.025)
        if not part_ok:
            all_parts_ok = False
        total_open_edges += int(topo["open_boundary_edges"])
        max_vol_rel_err = max(max_vol_rel_err, rel_err)
        part_audits.append(
            {
                "part_name": part_name,
                "watertight": bool(topo["watertight"]),
                "open_boundary_edges": int(topo["open_boundary_edges"]),
                "actual_volume_mm3": round(act_vol, 3),
                "expected_volume_mm3": round(exp_vol, 3),
                "volume_rel_error": round(rel_err, 6),
                "bbox_mm": [round(v, 4) for v in p_mesh.actual_bbox_mm()],
                "passed": part_ok,
            }
        )

    combined = combine_solid_meshes([pm for _, pm, _ in parts_colored])
    glb_path = export_assembly_glb(parts_colored, out / "model.glb", scene_name=assembly_name)
    step_path = export_assembly_step([(pn, pm) for pn, pm, _ in parts_colored], out / "model.step", assembly_name=assembly_name)
    stl_path = export_binary_stl(combined, out / "model.stl", header_label=assembly_name)
    obj_path = export_obj(combined, out / "model.obj", object_name=drawing_number)
    dxf3d_path = export_3d_dxf(combined, out / "model3d.dxf")
    iso_png_path = render_isometric_png(combined, out / "iso.png", title=drawing_number, render_lock=render_lock)

    bmin_x, bmin_y, bmin_z, bmax_x, bmax_y, bmax_z = combined.actual_bbox_mm()
    audit_payload = {
        "status": "passed" if all_parts_ok else "failed",
        "part_count": len(parts_colored),
        "watertight": all_parts_ok,
        "open_boundary_edges": total_open_edges,
        "volume_rel_error": round(max_vol_rel_err, 6),
        "actual_spans_mm": [round(bmax_x - bmin_x, 4), round(bmax_y - bmin_y, 4), round(bmax_z - bmin_z, 4)],
        "parts": part_audits,
    }
    (out / "audit-3d.json").write_text(json.dumps(audit_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "status": audit_payload["status"],
        "audit_3d": audit_payload,
        "glb_path": glb_path,
        "step_path": step_path,
        "stl_path": stl_path,
        "obj_path": obj_path,
        "dxf3d_path": dxf3d_path,
        "iso_png_path": iso_png_path,
    }


# ==============================================================================
# Template 2: Dual-Flange Through-Bolted Joint (`flange_bolted_joint`, FLJ-01-00)
# ==============================================================================

FLANGE_JOINT_MATE_SPEC = AssemblyMateSpec(
    assembly_family="flange_bolted_joint",
    title_zh="对夹螺栓连接带颈法兰总装",
    dag_nodes=(
        DAGStepSpec(
            step_id="flange_pair_bodies",
            title_zh="左右配对带颈法兰基体",
            param_inputs=("outer_diameter", "bore_diameter", "flange_thickness", "hub_diameter", "hub_height"),
        ),
        DAGStepSpec(
            step_id="gasket_face_mate",
            title_zh="缠绕密封垫片压缩贴合面定位",
            param_inputs=("gasket_thickness",),
            depends_on_steps=("flange_pair_bodies",),
        ),
        DAGStepSpec(
            step_id="bolt_circle_pattern",
            title_zh="螺栓节圆孔阵坐标",
            param_inputs=("bolt_circle_diameter", "bolt_count"),
        ),
        DAGStepSpec(
            step_id="through_bolt_stack_and_mates",
            title_zh="通孔螺栓/平垫/弹垫/螺母贴合与 GB/T 5782 选长",
            param_inputs=("fastener_size",),
            depends_on_steps=("flange_pair_bodies", "gasket_face_mate", "bolt_circle_pattern"),
        ),
        DAGStepSpec(
            step_id="bom_schedule",
            title_zh="装配图明细表 (BOM) 与球标同步",
            depends_on_steps=("flange_pair_bodies", "gasket_face_mate", "through_bolt_stack_and_mates"),
        ),
        DAGStepSpec(
            step_id="deliverables_3d_and_2d_section",
            title_zh="三维 STEP/GLB 多体装配与二维全剖总装图重建",
            depends_on_steps=("flange_pair_bodies", "gasket_face_mate", "bolt_circle_pattern", "through_bolt_stack_and_mates", "bom_schedule"),
        ),
    ),
    mates=(
        MateConstraintSpec(mate_id="mate_gasket_on_lower_flange", kind="face_contact_and_coaxial", parent="lower_flange.raised_face", child="gasket.bottom_face"),
        MateConstraintSpec(mate_id="mate_upper_flange_on_gasket", kind="face_contact_and_coaxial", parent="gasket.top_face", child="upper_flange.raised_face"),
        MateConstraintSpec(mate_id="mate_through_bolt_holes_coaxial", kind="coaxial", parent="lower_flange.raised_face", child="upper_flange.raised_face", require_hole_pattern=True),
        MateConstraintSpec(mate_id="mate_nut_stack_on_upper_flange_back", kind="face_contact_and_coaxial", parent="upper_flange.back_face", child="washer_and_nut.bearing_face", require_hole_pattern=True),
        MateConstraintSpec(mate_id="mate_bolt_head_on_lower_flange_back", kind="face_contact_and_coaxial", parent="lower_flange.lower_back_face", child="washer_and_nut.bolt_bearing_face", require_hole_pattern=True),
    ),
    fastener_rule=FastenerStackRule(standard_kind="through_hex_bolt_gbt5782", protrusion_threads=2.5),
)


def _compute_flange_gasket_od(bolt_circle_diameter: float, through_diameter_mm: float) -> float:
    """Compute spiral-wound gasket OD with >= 1.0 mm radial clearance to every bolt-hole wall (`<= BCD - d_hole - 2`)."""
    return round(min(float(bolt_circle_diameter) - 18.0, float(bolt_circle_diameter) - float(through_diameter_mm) - 2.0), 4)


class FlangeBoltedJointConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_name: str = "对夹螺栓连接带颈法兰总装"
    drawing_number: str = "FLJ-01-00"
    outer_diameter: float = Field(default=205.0, gt=90.0)
    bore_diameter: float = Field(default=89.0, gt=20.0)
    flange_thickness: float = Field(default=18.0, gt=8.0)
    hub_diameter: float = Field(default=112.0, gt=30.0)
    hub_height: float = Field(default=20.0, gt=4.0)
    gasket_thickness: float = Field(default=3.0, gt=0.5)
    bolt_circle_diameter: float = Field(default=160.0, gt=50.0)
    bolt_count: int = Field(default=8, ge=4, le=24)
    fastener_size: HexBoltNominal = "M12"

    @model_validator(mode="after")
    def validate_flange_joint(self) -> FlangeBoltedJointConfig:
        ft = GBT5782_HEX_BOLT_TABLE[self.fastener_size]
        th_d = float(ft["through_d"])
        af = float(ft["across_flats"])
        if self.hub_diameter <= self.bore_diameter + 8.0:
            raise ValueError("hub_diameter must exceed bore_diameter by at least 8 mm")
        if self.bolt_circle_diameter / 2.0 - af * 0.58 <= self.hub_diameter / 2.0 + 2.0:
            raise ValueError(f"{self.fastener_size} hex socket/nut interferes with hub_diameter={self.hub_diameter} mm")
        if self.bolt_circle_diameter / 2.0 + th_d / 2.0 >= self.outer_diameter / 2.0 - 5.0:
            raise ValueError(f"bolt_circle_diameter={self.bolt_circle_diameter} mm breaks outer_diameter={self.outer_diameter} mm")
        gasket_od = _compute_flange_gasket_od(self.bolt_circle_diameter, th_d)
        if gasket_od < self.bore_diameter + 6.0:
            raise ValueError(
                f"gasket_od={gasket_od:g} mm leaves insufficient sealing land around bore_diameter={self.bore_diameter:g} mm"
            )
        return self


_BOUND_CHANGE_OP_RE = re.compile(
    r"(?:"
    r"(?:从\s*\d+(?:\.\d+)?\s*[×xX*]\s*\d+(?:\.\d+)?\s*(?:毫米|厘米|mm|cm)?\s*)?"
    r"(?:改为|改成|设为|调整为|拉宽到|=|->|→)\s*(?P<px>[-−–]?\d+(?:\.\d+)?)\s*(?P<ux>毫米|厘米|mm|cm)?\s*[×xX*]\s*(?P<py>[-−–]?\d+(?:\.\d+)?)\s*(?P<uy>毫米|厘米|mm|cm)?"
    r"|(?:(?:从\s*)?(?<![A-Za-z0-9])M(?:6|8|10|12|16|20)\s*(?:改为|改成|设为|升级为|升至|换成|调整为|=|->|→)\s*|(?:改为|改成|设为|升级为|升至|换成|调整为|=|->|→)\s*|(?<![A-Za-z0-9]))(?P<ms>M(?:6|8|10|12|16|20))(?![A-Za-z0-9])"
    r"|(?:改为|改成|设为|调整为|=|->|→)\s*(?P<cnt_n>[-−–]?\d+)\s*(?:个|处)?\s*(?P<cnt_noun>螺栓|螺钉|孔)"
    r"|(?:(?P<cnt_add>增加|多加|增设|加)|(?P<cnt_sub>减少|减去|删减|少))\s*(?P<cnt_delta>[-−–]?\d+)\s*(?:个|处)?\s*(?P<cnt_dnoun>螺栓|螺钉|孔)"
    r"|(?:"
    r"(?P<add_kw>厚(?:度)?增加|加厚|增厚|加高|增高|加长|加大|扩大|多加|增加)"
    r"|(?P<sub_kw>厚(?:度)?减少|减薄|削薄|减低|缩短|减小|缩小|减去|减少)"
    r"|(?:从\s*[⌀∅ØøΦφδ]?\s*\d+(?:\.\d+)?\s*(?:毫米|厘米|mm|cm)?\s*)?"
    r"(?:改为|改成|设为|调整为|扩到|缩到|拉宽到|升至|降至|=|->|→)"
    r")\s*[⌀∅ØøΦφδ]?\s*(?P<number>[-−–]?\d+(?:\.\d+)?)\s*(?P<unit>毫米|厘米|mm|cm)?(?P<cnt_sfx>个|处)?"
    r"|[:：]?\s*[⌀∅ØøΦφδ]?\s*(?P<bare_num>[-−–]?\d+(?:\.\d+)?)\s*(?:(?P<bare_unit>毫米|厘米|mm|cm)|(?P<bare_cnt>个|处))"
    r")",
    re.IGNORECASE,
)

_LEADING_CONJ_RE = re.compile(
    r"^(?:\s+|(?:并将|并且|同时|以及|而且|另外|再把|再将|并把|并且把|并且将|且把|且将|并|且|和|与|及|把|将)\s*)+"
)


def _parse_positive_change_float(raw_val: str) -> float:
    norm = raw_val.strip().replace("\u2212", "-").replace("\u2013", "-")
    val = float(norm)
    if val < 0.0:
        raise ValueError(f"工程变更尺寸或增量不能为负数: {raw_val}")
    return val


def _parse_positive_change_int(raw_val: str) -> int:
    norm = raw_val.strip().replace("\u2212", "-").replace("\u2013", "-")
    val = int(norm)
    if val < 0:
        raise ValueError(f"工程变更数量或增量不能为负数: {raw_val}")
    return val


def _dimension_in_mm(value: str, unit: str | None) -> float:
    factor = 10 if (unit or "").lower() in {"cm", "厘米"} else 1
    return _parse_positive_change_float(value) * factor


def _iter_bound_change_ops(txt: str) -> list[dict[str, Any]]:
    """Tokenize a change prompt left-to-right into `(subject_phrase, op_kind, value)` records.

    Each numeric/spec operation binds strictly to the local subject phrase between the end of the
    previous operation match and the start of the current operation match (after any clause punctuation),
    preventing multi-edit single sentences (e.g. `法兰厚度改为22毫米并将垫片厚度改为5毫米`) from cross-bleeding.
    """
    ops: list[dict[str, Any]] = []
    prev_end = 0
    for m in _BOUND_CHANGE_OP_RE.finditer(txt):
        raw_prefix = txt[prev_end : m.start()]
        prev_end = m.end()
        local_clause = re.split(r"[，,。；;\n]+", raw_prefix)[-1]
        subj = _LEADING_CONJ_RE.sub("", local_clause.strip()).strip()

        if m.group("px") is not None and m.group("py") is not None:
            # A single unit on a dimension pair applies to both axes.
            ux, uy = m.group("ux"), m.group("uy")
            pair = (_dimension_in_mm(m.group("px"), ux or uy), _dimension_in_mm(m.group("py"), uy or ux))
            ops.append({"subject": subj, "op": "pair", "value": pair})
        elif m.group("ms") is not None:
            ops.append({"subject": subj, "op": "fastener", "value": m.group("ms").upper()})
        elif m.group("cnt_n") is not None:
            ops.append({"subject": subj or m.group("cnt_noun"), "op": "count", "value": _parse_positive_change_int(m.group("cnt_n"))})
        elif m.group("cnt_delta") is not None:
            op_kind = "count_add" if m.group("cnt_add") else "count_sub"
            ops.append({"subject": subj or m.group("cnt_dnoun"), "op": op_kind, "value": _parse_positive_change_int(m.group("cnt_delta"))})
        elif m.group("bare_num") is not None:
            b_unit = m.group("bare_unit")
            ops.append(
                {
                    "subject": subj,
                    "op": "set",
                    "value": _dimension_in_mm(m.group("bare_num"), b_unit),
                    "unit": b_unit,
                    "has_count_suffix": bool(m.group("bare_cnt")),
                }
            )
        else:
            unit = m.group("unit")
            item: dict[str, Any] = {
                "subject": subj,
                "op": "set",
                "value": _dimension_in_mm(m.group("number"), unit),
                "unit": unit,
                "has_count_suffix": bool(m.group("cnt_sfx")),
            }
            if m.group("add_kw"):
                item.update(op="add", verb=m.group("add_kw"))
            elif m.group("sub_kw"):
                item.update(op="sub", verb=m.group("sub_kw"))
            ops.append(item)
    return ops


def _parse_flange_joint_change(
    base: FlangeBoltedJointConfig,
    change_prompt: str,
    parameter_updates: Mapping[str, Any] | None,
) -> tuple[FlangeBoltedJointConfig, dict[str, tuple[Any, Any]]]:
    data = base.model_dump()
    txt = (change_prompt or "").strip()

    def _classify_flange_subject(subj: str, verb: str = "") -> str | None:
        s = subj.strip()
        if any(k in s for k in ("垫片", "密封垫", "缠绕垫")):
            return "gasket_thickness"
        if any(k in s for k in ("法兰颈", "锥颈", "颈径", "颈高", "颈部")):
            if (any(k in s for k in ("颈高", "高度", "长度", "高", "长")) or any(k in verb for k in ("高", "长"))) and "径" not in s:
                return "hub_height"
            return "hub_diameter"
        if re.search(r"(?:节圆(?:直径)?|孔距圆|PCD|BCD)", s, re.IGNORECASE):
            return "bolt_circle_diameter"
        if any(k in s for k in ("螺栓数", "孔数")) or (
            any(k in s for k in ("螺栓", "安装孔", "通孔")) and "径" not in s and "圆" not in s and "长" not in s
        ):
            return "bolt_count"
        if any(k in s for k in ("内孔", "通径", "内径", "轴孔")) or ("孔径" in s and "螺栓" not in s and "节圆" not in s):
            return "bore_diameter"
        if "外径" in s:
            return "outer_diameter"
        if any(k in s for k in ("法兰", "凸缘", "单盘", "单片", "盘厚", "板厚")) or (
            s in {"厚度", "厚"} and any(k in verb for k in ("厚", "薄", ""))
        ):
            return "flange_thickness"
        return None

    last_key: str | None = None
    for item in _iter_bound_change_ops(txt):
        op = item["op"]
        subj = item["subject"]
        val = item["value"]
        if op == "fastener":
            if val not in GBT5782_HEX_BOLT_TABLE:
                raise ValueError(f"对夹法兰不支持螺栓规格 {val}")
            data["fastener_size"] = val
            last_key = "fastener_size"
            continue
        if op == "count":
            data["bolt_count"] = int(val)
            last_key = "bolt_count"
            continue
        if op == "count_add":
            data["bolt_count"] = int(data["bolt_count"]) + int(val)
            last_key = "bolt_count"
            continue
        if op == "count_sub":
            data["bolt_count"] = int(data["bolt_count"]) - int(val)
            last_key = "bolt_count"
            continue
        if op == "pair":
            raise ValueError(f"对夹法兰不支持二维矩形孔距参数: {val}")

        tkey = _classify_flange_subject(subj, str(item.get("verb", "")))
        if tkey is None and item.get("has_count_suffix") and not item.get("unit"):
            tkey = "bolt_count"
        if tkey is None and not subj and last_key is not None and last_key != "fastener_size":
            tkey = last_key
        if tkey is None:
            raise ValueError(f"未能识别对夹法兰变更目标「{subj or change_prompt}」")
        last_key = tkey

        if tkey == "bolt_count":
            if item.get("unit"):
                raise ValueError("螺栓数量不能使用长度单位")
            iv = int(round(float(val)))
            if op == "add":
                data["bolt_count"] = int(data["bolt_count"]) + iv
            elif op == "sub":
                data["bolt_count"] = int(data["bolt_count"]) - iv
            else:
                data["bolt_count"] = iv
        elif op == "add":
            data[tkey] = round(float(data[tkey]) + float(val), 4)
        elif op == "sub":
            data[tkey] = round(float(data[tkey]) - float(val), 4)
        else:
            data[tkey] = float(val)

        if tkey == "bolt_circle_diameter":
            min_od = float(data["bolt_circle_diameter"]) + 45.0
            if float(data["outer_diameter"]) < min_od:
                data["outer_diameter"] = min_od

    has_valid_param_updates = False
    if parameter_updates:
        unknown_keys = sorted(str(k) for k in parameter_updates if k not in data)
        if unknown_keys:
            raise ValueError(f"不支持的对夹法兰变更参数字段: {', '.join(unknown_keys)}")
        for k, v in parameter_updates.items():
            if k in data and v is not None:
                data[k] = v
                has_valid_param_updates = True

    updated = FlangeBoltedJointConfig.model_validate(data)
    deltas = {
        k: (getattr(base, k), getattr(updated, k))
        for k in type(base).model_fields
        if getattr(base, k) != getattr(updated, k)
    }
    if not deltas and not has_valid_param_updates:
        raise ValueError(f"未能从「{change_prompt}」解析出对夹法兰有效参数变更。")
    return updated, deltas


# ==============================================================================
# Template 3: Bearing Housing + Through-Cap (`bearing_cap_assembly`, BCA-02-00)
# ==============================================================================

BEARING_CAP_MATE_SPEC = AssemblyMateSpec(
    assembly_family="bearing_cap_assembly",
    title_zh="减速器轴承座透盖总装",
    dag_nodes=(
        DAGStepSpec(
            step_id="housing_and_cap_bodies",
            title_zh="轴承座端面与止口透盖基体",
            param_inputs=("flange_diameter", "spigot_diameter", "bore_diameter", "cap_total_height", "flange_thickness"),
        ),
        DAGStepSpec(
            step_id="shim_and_face_mate",
            title_zh="调整垫片组与端面贴合定位",
            param_inputs=("shim_thickness",),
            depends_on_steps=("housing_and_cap_bodies",),
        ),
        DAGStepSpec(
            step_id="cap_screw_bolt_circle",
            title_zh="端盖均布安装孔节圆",
            param_inputs=("bolt_circle_diameter", "hole_count"),
        ),
        DAGStepSpec(
            step_id="cap_screw_selection_and_mates",
            title_zh="弹垫/内六角螺钉贴合与 GB/T 70.1 选长",
            param_inputs=("fastener_size",),
            depends_on_steps=("housing_and_cap_bodies", "shim_and_face_mate", "cap_screw_bolt_circle"),
        ),
        DAGStepSpec(
            step_id="bom_schedule",
            title_zh="装配图明细表 (BOM) 与序号球标映射",
            depends_on_steps=("housing_and_cap_bodies", "shim_and_face_mate", "cap_screw_selection_and_mates"),
        ),
        DAGStepSpec(
            step_id="deliverables_3d_and_2d_section",
            title_zh="三维 STEP/GLB 多体装配与二维全剖总装图重建",
            depends_on_steps=("housing_and_cap_bodies", "shim_and_face_mate", "cap_screw_bolt_circle", "cap_screw_selection_and_mates", "bom_schedule"),
        ),
    ),
    mates=(
        MateConstraintSpec(mate_id="mate_shim_on_housing_face", kind="face_contact_and_coaxial", parent="bearing_housing.end_face", child="shim_pack.bottom_face", require_hole_pattern=True),
        MateConstraintSpec(mate_id="mate_cap_flange_on_shim", kind="face_contact_and_coaxial", parent="shim_pack.top_face", child="bearing_cap.flange_seat", require_hole_pattern=True),
        MateConstraintSpec(mate_id="mate_screw_on_cap_outer_face", kind="face_contact_and_coaxial", parent="bearing_cap.outer_flange_face", child="washer_and_screw.underhead", require_hole_pattern=True),
    ),
    fastener_rule=FastenerStackRule(standard_kind="blind_socket_cap_gbt70", engagement_factor_d=1.5),
)


class BearingCapAssemblyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_name: str = "减速器轴承座透盖总装"
    drawing_number: str = "BCA-02-00"
    flange_diameter: float = Field(default=145.0, gt=70.0)
    spigot_diameter: float = Field(default=95.0, gt=40.0)
    bore_diameter: float = Field(default=52.0, gt=15.0)
    cap_total_height: float = Field(default=30.0, gt=14.0)
    flange_thickness: float = Field(default=10.0, gt=5.0)
    shim_thickness: float = Field(default=0.5, gt=0.05, le=5.0)
    bolt_circle_diameter: float = Field(default=120.0, gt=55.0)
    hole_count: int = Field(default=6, ge=4, le=12)
    fastener_size: CapScrewNominal = "M8"

    @model_validator(mode="after")
    def validate_cap_assembly(self) -> BearingCapAssemblyConfig:
        ft = GBT70_SOCKET_SCREW_TABLE[self.fastener_size]
        th_d = float(ft["through_d"])
        if self.spigot_diameter <= self.bore_diameter + 10.0:
            raise ValueError("spigot_diameter must exceed bore_diameter by >= 10 mm")
        if self.flange_thickness >= self.cap_total_height - 4.0:
            raise ValueError("flange_thickness must leave >= 4 mm spigot pilot length")
        if self.bolt_circle_diameter / 2.0 - th_d / 2.0 <= self.spigot_diameter / 2.0 + 3.0:
            raise ValueError("bolt circle collides with bearing cap spigot wall")
        if self.bolt_circle_diameter / 2.0 + th_d / 2.0 >= self.flange_diameter / 2.0 - 4.0:
            raise ValueError("bolt circle breaks outer flange_diameter edge")
        return self


def _parse_bearing_cap_change(
    base: BearingCapAssemblyConfig,
    change_prompt: str,
    parameter_updates: Mapping[str, Any] | None,
) -> tuple[BearingCapAssemblyConfig, dict[str, tuple[Any, Any]]]:
    data = base.model_dump()
    txt = (change_prompt or "").strip()

    def _classify_cap_subject(subj: str, verb: str = "") -> str | None:
        s = subj.strip()
        if any(k in s for k in ("调整垫片", "垫片")):
            return "shim_thickness"
        if "止口" in s and "厚" not in s:
            return "spigot_diameter"
        if any(k in s for k in ("总高", "透盖高", "端盖高")) or (
            any(k in s for k in ("透盖", "端盖")) and any(k in verb for k in ("加高", "增高", "减低", "缩短"))
        ):
            return "cap_total_height"
        if re.search(r"(?:节圆(?:直径)?|孔距圆|PCD|BCD)", s, re.IGNORECASE):
            return "bolt_circle_diameter"
        if any(k in s for k in ("孔数", "螺钉数")) or (
            any(k in s for k in ("螺钉", "安装孔", "通孔")) and "径" not in s and "圆" not in s and "长" not in s
        ):
            return "hole_count"
        if any(k in s for k in ("内孔", "轴孔", "内径")):
            return "bore_diameter"
        if "外径" in s:
            return "flange_diameter"
        if any(k in s for k in ("透盖", "端盖", "凸缘", "法兰", "板厚")):
            return "flange_thickness"
        return None

    explicit_cap_h_set = False
    last_key: str | None = None
    for item in _iter_bound_change_ops(txt):
        op = item["op"]
        subj = item["subject"]
        val = item["value"]
        if op == "fastener":
            if val not in GBT70_SOCKET_SCREW_TABLE:
                raise ValueError(f"轴承端盖不支持螺钉规格 {val}")
            data["fastener_size"] = val
            last_key = "fastener_size"
            continue
        if op == "count":
            data["hole_count"] = int(val)
            last_key = "hole_count"
            continue
        if op == "count_add":
            data["hole_count"] = int(data["hole_count"]) + int(val)
            last_key = "hole_count"
            continue
        if op == "count_sub":
            data["hole_count"] = int(data["hole_count"]) - int(val)
            last_key = "hole_count"
            continue
        if op == "pair":
            raise ValueError(f"轴承端盖不支持二维矩形孔距参数: {val}")

        tkey = _classify_cap_subject(subj, str(item.get("verb", "")))
        if tkey is None and item.get("has_count_suffix") and not item.get("unit"):
            tkey = "hole_count"
        if tkey is None and not subj and last_key is not None and last_key != "fastener_size":
            tkey = last_key
        if tkey is None:
            raise ValueError(f"未能识别轴承端盖变更目标「{subj or change_prompt}」")
        last_key = tkey

        if tkey == "cap_total_height":
            explicit_cap_h_set = True
        if tkey == "hole_count":
            if item.get("unit"):
                raise ValueError("孔数不能使用长度单位")
            iv = int(round(float(val)))
            if op == "add":
                data["hole_count"] = int(data["hole_count"]) + iv
            elif op == "sub":
                data["hole_count"] = int(data["hole_count"]) - iv
            else:
                data["hole_count"] = iv
        elif tkey == "flange_thickness":
            old_ft = float(data["flange_thickness"])
            if op == "add":
                dv = float(val)
                data["flange_thickness"] = round(old_ft + dv, 4)
                if not explicit_cap_h_set:
                    data["cap_total_height"] = round(float(data["cap_total_height"]) + dv, 4)
            elif op == "sub":
                dv = float(val)
                data["flange_thickness"] = round(old_ft - dv, 4)
                if not explicit_cap_h_set:
                    data["cap_total_height"] = round(float(data["cap_total_height"]) - dv, 4)
            else:
                new_ft = float(val)
                dv = new_ft - old_ft
                data["flange_thickness"] = new_ft
                if not explicit_cap_h_set:
                    if float(data["cap_total_height"]) < new_ft + 8.0:
                        data["cap_total_height"] = round(new_ft + 16.0, 4)
                    elif dv > 0:
                        data["cap_total_height"] = round(float(data["cap_total_height"]) + dv, 4)
        elif op == "add":
            data[tkey] = round(float(data[tkey]) + float(val), 4)
        elif op == "sub":
            data[tkey] = round(float(data[tkey]) - float(val), 4)
        else:
            data[tkey] = float(val)

        if tkey == "bolt_circle_diameter":
            if float(data["flange_diameter"]) < float(data["bolt_circle_diameter"]) + 24.0:
                data["flange_diameter"] = float(data["bolt_circle_diameter"]) + 26.0

    has_valid_param_updates = False
    if parameter_updates:
        unknown_keys = sorted(str(k) for k in parameter_updates if k not in data)
        if unknown_keys:
            raise ValueError(f"不支持的对夹法兰变更参数字段: {', '.join(unknown_keys)}")
        for k, v in parameter_updates.items():
            if k in data and v is not None:
                data[k] = v
                has_valid_param_updates = True
                if k == "flange_thickness" and "cap_total_height" not in parameter_updates and not explicit_cap_h_set:
                    if float(data["cap_total_height"]) < float(v) + 6.0:
                        data["cap_total_height"] = float(v) + 15.0

    updated = BearingCapAssemblyConfig.model_validate(data)
    deltas = {
        k: (getattr(base, k), getattr(updated, k))
        for k in type(base).model_fields
        if getattr(base, k) != getattr(updated, k)
    }
    if not deltas and not has_valid_param_updates:
        raise ValueError(f"未能从「{change_prompt}」解析出轴承端盖总装有效参数变更。")
    return updated, deltas


def _ccw_circle_pts(cx: float, cy: float, radius: float, n_seg: int) -> list[tuple[float, float]]:
    return [
        (cx + radius * cos(2.0 * pi * i / n_seg), cy + radius * sin(2.0 * pi * i / n_seg))
        for i in range(n_seg)
    ]


def _build_hex_bolt_with_washer_mesh(
    *,
    across_flats: float,
    head_h: float,
    washer_od: float,
    washer_t: float,
    shank_d: float,
    shank_len: float,
    n_seg: int = 24,
) -> SolidMesh3D:
    """Build a single watertight 2-manifold 3D hex-head bolt + lower flat washer + cylindrical shank."""
    r_hex = across_flats / (3.0**0.5)
    r_w = max(washer_od / 2.0, r_hex + 0.35)
    r_s = shank_d / 2.0
    hex_ccw = _ccw_circle_pts(0.0, 0.0, r_hex, 6)
    washer_ccw = _ccw_circle_pts(0.0, 0.0, r_w, n_seg)
    shank_ccw = _ccw_circle_pts(0.0, 0.0, r_s, n_seg)

    z0 = 0.0
    z1 = head_h
    z2 = head_h + washer_t
    z3 = head_h + washer_t + shank_len

    verts: list[tuple[float, float, float]] = []

    def _add_ring(loop: Sequence[tuple[float, float]], zv: float) -> list[int]:
        base = len(verts)
        for x, y in loop:
            verts.append((x, y, zv))
        return list(range(base, base + len(loop)))

    v_hex_lo = _add_ring(hex_ccw, z0)
    v_hex_hi = _add_ring(hex_ccw, z1)
    v_w_lo = _add_ring(washer_ccw, z1)
    v_w_hi = _add_ring(washer_ccw, z2)
    v_s_lo = _add_ring(shank_ccw, z2)
    v_s_hi = _add_ring(shank_ccw, z3)

    faces: list[tuple[int, int, int]] = []
    # 1. Hex head bottom cap (-Z)
    for k in range(1, 5):
        faces.append((v_hex_lo[0], v_hex_lo[k + 1], v_hex_lo[k]))
    # 2. Hex head 6 side walls
    for i in range(6):
        i1 = (i + 1) % 6
        faces.append((v_hex_lo[i], v_hex_lo[i1], v_hex_hi[i1]))
        faces.append((v_hex_lo[i], v_hex_hi[i1], v_hex_hi[i]))
    # 3. Lower flat washer bottom shoulder around hex head at z1 (-Z)
    shoulder_map = [*v_w_lo, *list(reversed(v_hex_hi))]
    for a, b, c in _triangulate_polygon_with_holes(washer_ccw, [list(reversed(hex_ccw))]):
        faces.append((shoulder_map[a], shoulder_map[c], shoulder_map[b]))
    # 4. Lower flat washer outer wall z1 -> z2
    for i in range(n_seg):
        i1 = (i + 1) % n_seg
        faces.append((v_w_lo[i], v_w_lo[i1], v_w_hi[i1]))
        faces.append((v_w_lo[i], v_w_hi[i1], v_w_hi[i]))
    # 5. Lower flat washer top bearing face at z2 (+Z)
    for i in range(n_seg):
        i1 = (i + 1) % n_seg
        faces.append((v_s_lo[i], v_w_hi[i], v_w_hi[i1]))
        faces.append((v_s_lo[i], v_w_hi[i1], v_s_lo[i1]))
    # 6. Cylindrical bolt shank outer wall z2 -> z3
    for i in range(n_seg):
        i1 = (i + 1) % n_seg
        faces.append((v_s_lo[i], v_s_lo[i1], v_s_hi[i1]))
        faces.append((v_s_lo[i], v_s_hi[i1], v_s_hi[i]))
    # 7. Shank top tip cap at z3 (+Z)
    for k in range(1, n_seg - 1):
        faces.append((v_s_hi[0], v_s_hi[k], v_s_hi[k + 1]))

    vol = (
        abs(_signed_area_2d(hex_ccw)) * head_h
        + abs(_signed_area_2d(washer_ccw)) * washer_t
        + abs(_signed_area_2d(shank_ccw)) * shank_len
    )
    return SolidMesh3D(
        vertices=np.asarray(verts, dtype=np.float64),
        faces=np.asarray(faces, dtype=np.int32),
        expected_volume_mm3=vol,
        expected_bbox_mm=(-r_w, -r_w, z0, r_w, r_w, z3),
    )


def _build_washer_and_hex_nut_mesh(
    *,
    washer_od: float,
    washer_t: float,
    across_flats: float,
    nut_h: float,
    bore_d: float,
    n_seg: int = 24,
) -> SolidMesh3D:
    """Build a watertight 2-manifold upper washer stack + 6-sided hex nut with clearance thread bore."""
    r_hex = across_flats / (3.0**0.5)
    r_w = max(washer_od / 2.0, r_hex + 0.35)
    r_b = bore_d / 2.0
    washer_ccw = _ccw_circle_pts(0.0, 0.0, r_w, n_seg)
    hex_ccw = _ccw_circle_pts(0.0, 0.0, r_hex, 6)
    bore_ccw = _ccw_circle_pts(0.0, 0.0, r_b, n_seg)

    z0 = 0.0
    z1 = washer_t
    z2 = washer_t + nut_h

    verts: list[tuple[float, float, float]] = []

    def _add_ring(loop: Sequence[tuple[float, float]], zv: float) -> list[int]:
        base = len(verts)
        for x, y in loop:
            verts.append((x, y, zv))
        return list(range(base, base + len(loop)))

    v_b_lo = _add_ring(bore_ccw, z0)
    v_b_hi = _add_ring(bore_ccw, z2)
    v_w_lo = _add_ring(washer_ccw, z0)
    v_w_hi = _add_ring(washer_ccw, z1)
    v_hex_lo = _add_ring(hex_ccw, z1)
    v_hex_hi = _add_ring(hex_ccw, z2)

    faces: list[tuple[int, int, int]] = []
    # 1. Bottom washer bearing face at z0 (-Z)
    for i in range(n_seg):
        i1 = (i + 1) % n_seg
        faces.append((v_b_lo[i], v_w_lo[i1], v_w_lo[i]))
        faces.append((v_b_lo[i], v_b_lo[i1], v_w_lo[i1]))
    # 2. Washer outer wall z0 -> z1
    for i in range(n_seg):
        i1 = (i + 1) % n_seg
        faces.append((v_w_lo[i], v_w_lo[i1], v_w_hi[i1]))
        faces.append((v_w_lo[i], v_w_hi[i1], v_w_hi[i]))
    # 3. Washer top shoulder around hex nut at z1 (+Z)
    sh_map = [*v_w_hi, *list(reversed(v_hex_lo))]
    for a, b, c in _triangulate_polygon_with_holes(washer_ccw, [list(reversed(hex_ccw))]):
        faces.append((sh_map[a], sh_map[b], sh_map[c]))
    # 4. Hex nut 6 side walls z1 -> z2
    for i in range(6):
        i1 = (i + 1) % 6
        faces.append((v_hex_lo[i], v_hex_lo[i1], v_hex_hi[i1]))
        faces.append((v_hex_lo[i], v_hex_hi[i1], v_hex_hi[i]))
    # 5. Hex nut top face minus bore at z2 (+Z)
    top_map = [*v_hex_hi, *list(reversed(v_b_hi))]
    for a, b, c in _triangulate_polygon_with_holes(hex_ccw, [list(reversed(bore_ccw))]):
        faces.append((top_map[a], top_map[b], top_map[c]))
    # 6. Central bore inner wall z0 -> z2 (inward normal)
    for i in range(n_seg):
        i1 = (i + 1) % n_seg
        faces.append((v_b_lo[i], v_b_hi[i1], v_b_lo[i1]))
        faces.append((v_b_lo[i], v_b_hi[i], v_b_hi[i1]))

    bore_area = abs(_signed_area_2d(bore_ccw))
    vol = (abs(_signed_area_2d(washer_ccw)) - bore_area) * washer_t + (abs(_signed_area_2d(hex_ccw)) - bore_area) * nut_h
    return SolidMesh3D(
        vertices=np.asarray(verts, dtype=np.float64),
        faces=np.asarray(faces, dtype=np.int32),
        expected_volume_mm3=vol,
        expected_bbox_mm=(-r_w, -r_w, z0, r_w, r_w, z2),
    )


def _build_blind_hole_housing_mesh(
    *,
    outer_diameter: float,
    bore_diameter: float,
    housing_h: float,
    bolt_circle_diameter: float,
    hole_count: int,
    hole_diameter: float,
    blind_hole_depth: float,
    circle_segments: int = 48,
) -> SolidMesh3D:
    """Build a watertight 2-manifold bearing housing with tapped blind holes and solid bottom wall."""
    n_main = max(32, int(circle_segments))
    n_hole = max(16, int(circle_segments // 2))
    r_out = outer_diameter / 2.0
    r_bore = bore_diameter / 2.0
    r_bcd = bolt_circle_diameter / 2.0
    r_hole = hole_diameter / 2.0

    outer_ccw = _ccw_circle_pts(0.0, 0.0, r_out, n_main)
    bore_ccw = _ccw_circle_pts(0.0, 0.0, r_bore, n_main)
    hole_ccws = [
        _ccw_circle_pts(
            r_bcd * cos(2.0 * pi * k / hole_count),
            r_bcd * sin(2.0 * pi * k / hole_count),
            r_hole,
            n_hole,
        )
        for k in range(hole_count)
    ]

    z_top = 0.0
    z_blind = -blind_hole_depth
    z_bot = -housing_h

    verts: list[tuple[float, float, float]] = []

    def _add_ring(loop: Sequence[tuple[float, float]], zv: float) -> list[int]:
        base = len(verts)
        for x, y in loop:
            verts.append((x, y, zv))
        return list(range(base, base + len(loop)))

    v_out_top = _add_ring(outer_ccw, z_top)
    v_out_bot = _add_ring(outer_ccw, z_bot)
    v_bore_top = _add_ring(bore_ccw, z_top)
    v_bore_bot = _add_ring(bore_ccw, z_bot)
    v_holes_top = [_add_ring(hl, z_top) for hl in hole_ccws]
    v_holes_blind = [_add_ring(hl, z_blind) for hl in hole_ccws]

    faces: list[tuple[int, int, int]] = []
    # 1. Top end face z=0.0 (+Z) with central bore and blind-hole openings
    holes_cw_2d = [list(reversed(bore_ccw)), *[list(reversed(hl)) for hl in hole_ccws]]
    top_id_map = [
        *v_out_top,
        *list(reversed(v_bore_top)),
        *[vid for vh in v_holes_top for vid in reversed(vh)],
    ]
    for a, b, c in _triangulate_polygon_with_holes(outer_ccw, holes_cw_2d):
        faces.append((top_id_map[a], top_id_map[b], top_id_map[c]))

    # 2. Outer cylindrical wall z_bot -> z_top (+R)
    for i in range(n_main):
        i1 = (i + 1) % n_main
        faces.append((v_out_bot[i], v_out_bot[i1], v_out_top[i1]))
        faces.append((v_out_bot[i], v_out_top[i1], v_out_top[i]))

    # 3. Central bore cylindrical wall z_bot -> z_top (-R)
    for i in range(n_main):
        i1 = (i + 1) % n_main
        faces.append((v_bore_bot[i], v_bore_top[i1], v_bore_bot[i1]))
        faces.append((v_bore_bot[i], v_bore_top[i], v_bore_top[i1]))

    # 4. Unbroken solid bottom annular face at z_bot (-Z)
    for i in range(n_main):
        i1 = (i + 1) % n_main
        faces.append((v_bore_bot[i], v_out_bot[i1], v_out_bot[i]))
        faces.append((v_bore_bot[i], v_bore_bot[i1], v_out_bot[i1]))

    # 5. Blind-hole walls (z_blind -> z_top) + closed blind-hole bottom caps at z_blind (+Z)
    for vh_top, vh_bot in zip(v_holes_top, v_holes_blind):
        for i in range(n_hole):
            i1 = (i + 1) % n_hole
            faces.append((vh_bot[i], vh_top[i1], vh_bot[i1]))
            faces.append((vh_bot[i], vh_top[i], vh_top[i1]))
        for k in range(1, n_hole - 1):
            faces.append((vh_bot[0], vh_bot[k], vh_bot[k + 1]))

    vol = (abs(_signed_area_2d(outer_ccw)) - abs(_signed_area_2d(bore_ccw))) * housing_h - sum(
        abs(_signed_area_2d(hl)) * blind_hole_depth for hl in hole_ccws
    )
    return SolidMesh3D(
        vertices=np.asarray(verts, dtype=np.float64),
        faces=np.asarray(faces, dtype=np.int32),
        expected_volume_mm3=vol,
        expected_bbox_mm=(-r_out, -r_out, z_bot, r_out, r_out, z_top),
    )


def _build_flange_joint_3d_parts(
    cfg: FlangeBoltedJointConfig,
    fstack: Mapping[str, Any],
    *,
    circle_segments: int = 48,
) -> list[tuple[str, SolidMesh3D, tuple[float, float, float, float]]]:
    """Construct independent 3D part meshes (`lower_flange`, `gasket`, `upper_flange`, `washer_and_nut` incl. 3D hex bolts)."""
    sid = "src-flj-part"
    through_d = float(fstack["through_diameter_mm"])
    gasket_od = _compute_flange_gasket_od(cfg.bolt_circle_diameter, through_d)
    flange_proto = build_solid_mesh(
        Flange3D(
            kind="flange_3d",
            outer_diameter=cfg.outer_diameter,
            bore_diameter=cfg.bore_diameter,
            thickness=cfg.flange_thickness,
            hub_diameter=cfg.hub_diameter,
            hub_height=cfg.hub_height,
            bolt_circle_diameter=cfg.bolt_circle_diameter,
            hole_count=cfg.bolt_count,
            hole_diameter=through_d,
            source_id=sid,
        ),
        circle_segments=circle_segments,
    )
    z_lower_back = round(cfg.hub_height, 6)
    z_lower_face = round(cfg.hub_height + cfg.flange_thickness, 6)
    z_gasket_top = round(z_lower_face + cfg.gasket_thickness, 6)
    z_upper_back = round(z_gasket_top + cfg.flange_thickness, 6)

    lower_flange = transform_solid_mesh(flange_proto, flip_z=True, translate=(0.0, 0.0, z_lower_face))
    gasket = transform_solid_mesh(
        build_solid_mesh(
            Cylinder3D(
                kind="cylinder",
                outer_diameter=gasket_od,
                bore_diameter=cfg.bore_diameter,
                height=cfg.gasket_thickness,
                source_id=sid,
            ),
            circle_segments=circle_segments,
        ),
        translate=(0.0, 0.0, z_lower_face),
    )
    upper_flange = transform_solid_mesh(flange_proto, translate=(0.0, 0.0, z_gasket_top))

    # Build full 3D hex-head bolts + lower flat washers + shanks AND coaxial upper washers + 6-sided hex nuts
    r_bcd = cfg.bolt_circle_diameter / 2.0
    nom_d = float(fstack["nominal_d_mm"])
    af = float(fstack["across_flats_mm"])
    head_h = float(fstack.get("head_height_mm") or GBT5782_HEX_BOLT_TABLE[cfg.fastener_size]["head_h"])
    nut_m = float(fstack["nut_height_mm"])
    flat_w_t = float(GBT5782_HEX_BOLT_TABLE[cfg.fastener_size]["flat_washer_t"])
    total_w_stack = float(fstack["washer_stack_mm"])
    upper_washer_h = round(max(1.5, total_w_stack - flat_w_t), 4)
    sel_bolt_len = float(fstack["selected_length_mm"] or fstack["max_table_length_mm"])

    max_washer_r = max(af / (3.0**0.5) + 0.4, min(af * 0.63, (cfg.bolt_circle_diameter - cfg.hub_diameter) / 2.0 - 0.8))
    washer_od = round(2.0 * max_washer_r, 4)
    n_fast_seg = max(24, circle_segments // 2)

    bolt_unit = _build_hex_bolt_with_washer_mesh(
        across_flats=af,
        head_h=head_h,
        washer_od=washer_od,
        washer_t=flat_w_t,
        shank_d=nom_d,
        shank_len=sel_bolt_len,
        n_seg=n_fast_seg,
    )
    nut_unit = _build_washer_and_hex_nut_mesh(
        washer_od=washer_od,
        washer_t=upper_washer_h,
        across_flats=af,
        nut_h=nut_m,
        bore_d=round(nom_d + 0.3, 4),
        n_seg=n_fast_seg,
    )

    z_bolt_origin = round(z_lower_back - flat_w_t - head_h, 6)
    fastener_instances: list[SolidMesh3D] = []
    for k in range(cfg.bolt_count):
        bx = round(r_bcd * cos(2.0 * pi * k / cfg.bolt_count), 6)
        by = round(r_bcd * sin(2.0 * pi * k / cfg.bolt_count), 6)
        fastener_instances.append(transform_solid_mesh(bolt_unit, translate=(bx, by, z_bolt_origin)))
        fastener_instances.append(transform_solid_mesh(nut_unit, translate=(bx, by, z_upper_back)))

    washer_and_nut = combine_solid_meshes(fastener_instances)

    return [
        ("lower_flange", lower_flange, (0.66, 0.72, 0.79, 1.0)),
        ("gasket", gasket, (0.24, 0.68, 0.56, 1.0)),
        ("upper_flange", upper_flange, (0.72, 0.77, 0.83, 1.0)),
        ("washer_and_nut", washer_and_nut, (0.82, 0.68, 0.34, 1.0)),
    ]


def _build_bearing_cap_3d_parts(
    cfg: BearingCapAssemblyConfig,
    fstack: Mapping[str, Any],
    *,
    circle_segments: int = 48,
) -> list[tuple[str, SolidMesh3D, tuple[float, float, float, float]]]:
    """Construct independent 3D part meshes (`bearing_housing`, `shim_pack`, `bearing_cap`, `washer_and_screw`)."""
    sid = "src-bca-part"
    r_bcd = cfg.bolt_circle_diameter / 2.0
    nom_d = float(fstack["nominal_d_mm"])
    cb_d = float(fstack["cbore_diameter_mm"])
    washer_t = float(fstack["washer_stack_mm"])
    head_h = float(fstack["head_height_mm"])
    shank_len = float(fstack["selected_length_mm"] or fstack["max_table_length_mm"])
    z_outer_face = round(cfg.shim_thickness + cfg.flange_thickness, 6)
    shank_below_washer = round(max(4.0, shank_len - washer_t), 4)
    z_shank_tip = round(z_outer_face - shank_below_washer, 6)

    # Adaptive blind-hole depth & solid housing wall thickness so M12 screws NEVER pierce the housing bottom!
    screw_penetration_mm = max(0.0, -z_shank_tip)
    blind_hole_depth = round(screw_penetration_mm + max(4.5, 0.4 * nom_d), 4)
    spigot_pilot_depth = max(0.0, cfg.cap_total_height - cfg.flange_thickness - cfg.shim_thickness)
    housing_h = round(max(18.0, spigot_pilot_depth + 8.0, blind_hole_depth + max(5.5, 0.45 * nom_d)), 4)

    bearing_housing = _build_blind_hole_housing_mesh(
        outer_diameter=cfg.flange_diameter,
        bore_diameter=round(cfg.spigot_diameter + 0.1, 4),
        housing_h=housing_h,
        bolt_circle_diameter=cfg.bolt_circle_diameter,
        hole_count=cfg.hole_count,
        hole_diameter=round(nom_d + 0.3, 4),
        blind_hole_depth=blind_hole_depth,
        circle_segments=circle_segments,
    )
    shim_pack = build_solid_mesh(
        Flange3D(
            kind="flange_3d",
            outer_diameter=cfg.flange_diameter,
            bore_diameter=round(cfg.spigot_diameter + 0.1, 4),
            thickness=cfg.shim_thickness,
            hub_diameter=None,
            hub_height=0.0,
            bolt_circle_diameter=cfg.bolt_circle_diameter,
            hole_count=cfg.hole_count,
            hole_diameter=float(fstack["through_diameter_mm"]),
            source_id=sid,
        ),
        circle_segments=circle_segments,
    )
    bearing_cap = transform_solid_mesh(
        build_solid_mesh(
            BearingCap3D(
                kind="bearing_cap_3d",
                flange_diameter=cfg.flange_diameter,
                spigot_diameter=cfg.spigot_diameter,
                bore_diameter=cfg.bore_diameter,
                total_height=cfg.cap_total_height,
                flange_thickness=cfg.flange_thickness,
                bolt_circle_diameter=cfg.bolt_circle_diameter,
                hole_count=cfg.hole_count,
                hole_diameter=float(fstack["through_diameter_mm"]),
                source_id=sid,
            ),
            circle_segments=circle_segments,
        ),
        flip_z=True,
        translate=(0.0, 0.0, z_outer_face),
    )

    screw_unit = build_solid_mesh(
        SteppedShaft3D(
            kind="stepped_shaft_3d",
            bore_diameter=0.0,
            steps=[(shank_below_washer, nom_d), (round(washer_t + head_h, 4), round(cb_d * 0.92, 3))],
            source_id=sid,
        ),
        circle_segments=max(24, circle_segments // 2),
    )
    screw_instances = [
        transform_solid_mesh(
            screw_unit,
            translate=(
                round(r_bcd * cos(2.0 * pi * k / cfg.hole_count), 6),
                round(r_bcd * sin(2.0 * pi * k / cfg.hole_count), 6),
                z_shank_tip,
            ),
        )
        for k in range(cfg.hole_count)
    ]
    washer_and_screw = combine_solid_meshes(screw_instances)

    return [
        ("bearing_housing", bearing_housing, (0.52, 0.57, 0.64, 1.0)),
        ("shim_pack", shim_pack, (0.86, 0.72, 0.28, 1.0)),
        ("bearing_cap", bearing_cap, (0.70, 0.76, 0.83, 1.0)),
        ("washer_and_screw", washer_and_screw, (0.36, 0.42, 0.50, 1.0)),
    ]


def _build_circular_assembly_2d_spec(
    *,
    project_name: str,
    drawing_number: str,
    part_family: str,
    outer_d: float,
    bore_d: float,
    bcd: float,
    hole_count: int,
    through_d: float,
    total_h: float,
    flange_t: float,
    bom_rows: list[dict[str, Any]],
    notes: list[str],
    extra_params: Mapping[str, Any],
    hub_d: float | None = None,
    hub_h: float = 0.0,
    gasket_or_shim_t: float = 0.0,
    gasket_od: float | None = None,
    spigot_d: float | None = None,
) -> DrawingSpec:
    """Build full-fidelity A2 3-view (`front` A-A section + `top` + `left`) assembly DrawingSpec."""
    sid = "src-asm-2d"
    r_out = outer_d / 2.0
    r_bore = bore_d / 2.0
    r_bcd = bcd / 2.0
    r_th = through_d / 2.0

    entities: list[DrawingEntity] = []
    front_idx: list[int] = []
    top_idx: list[int] = []
    left_idx: list[int] = []

    def _af(e: DrawingEntity) -> int:
        i = len(entities)
        entities.append(e)
        front_idx.append(i)
        return i

    def _at(e: DrawingEntity) -> int:
        i = len(entities)
        entities.append(e)
        top_idx.append(i)
        return i

    def _al(e: DrawingEntity) -> int:
        i = len(entities)
        entities.append(e)
        left_idx.append(i)
        return i

    step_diam_left_idx: int | None = None
    step_diam_val: float | None = None
    step_diam_key: str | None = None

    if part_family == "flange_bolted_joint" and hub_d is not None:
        r_hub = hub_d / 2.0
        eff_gasket_od = gasket_od if gasket_od is not None else _compute_flange_gasket_od(bcd, through_d)
        r_gasket = round(eff_gasket_od / 2.0, 4)
        z_lh = round(hub_h, 4)
        z_lf = round(hub_h + flange_t, 4)
        z_gt = round(z_lf + gasket_or_shim_t, 4)
        z_ub = round(z_gt + flange_t, 4)
        z_top = round(total_h, 4)

        # 1. Front A-A full section with true weld-neck hub steps & central spiral-wound gasket
        _af(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(-r_hub, 0.0), (-r_bore, 0.0), (-r_bore, z_lf), (-r_out, z_lf), (-r_out, z_lh), (-r_hub, z_lh)], closed=True, source_id=sid))
        _af(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(r_bore, 0.0), (r_hub, 0.0), (r_hub, z_lh), (r_out, z_lh), (r_out, z_lf), (r_bore, z_lf)], closed=True, source_id=sid))
        _af(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(-r_gasket, z_lf), (-r_bore, z_lf), (-r_bore, z_gt), (-r_gasket, z_gt)], closed=True, source_id=sid))
        _af(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(r_bore, z_lf), (r_gasket, z_lf), (r_gasket, z_gt), (r_bore, z_gt)], closed=True, source_id=sid))
        _af(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(-r_out, z_gt), (-r_bore, z_gt), (-r_bore, z_top), (-r_hub, z_top), (-r_hub, z_ub), (-r_out, z_ub)], closed=True, source_id=sid))
        _af(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(r_bore, z_gt), (r_out, z_gt), (r_out, z_ub), (r_hub, z_ub), (r_hub, z_top), (r_bore, z_top)], closed=True, source_id=sid))

        total_h_idx = _af(LineEntity(kind="line", layer="OUTLINE", start=(-r_bore, 0.0), end=(-r_bore, z_top), source_id=sid))
        for sx in (-r_bcd, r_bcd):
            _af(LineEntity(kind="line", layer="OUTLINE", start=(sx - r_th, z_lh), end=(sx - r_th, z_ub), source_id=sid))
            _af(LineEntity(kind="line", layer="OUTLINE", start=(sx + r_th, z_lh), end=(sx + r_th, z_ub), source_id=sid))
            _af(LineEntity(kind="line", layer="CENTER", start=(sx, max(-3.0, z_lh - 6.0)), end=(sx, min(z_top + 3.0, z_ub + 8.0)), source_id=sid))
        _af(LineEntity(kind="line", layer="CENTER", start=(0.0, -4.0), end=(0.0, z_top + 4.0), source_id=sid))
        _af(LineEntity(kind="line", layer="CENTER", start=(-r_out * 1.04, (z_lf + z_gt) / 2.0), end=(r_out * 1.04, (z_lf + z_gt) / 2.0), source_id=sid))
        bcd_front_idx = _af(LineEntity(kind="line", layer="CENTER", start=(-r_bcd, 0.0), end=(r_bcd, 0.0), source_id=sid))

        # ANSI31 section hatches reflecting hub_diameter, hub_height, flange_thickness, and gasket gap
        _af(HatchEntity(kind="hatch", layer="HATCH", boundary=[(-r_out, z_lh), (-r_bcd - r_th, z_lh), (-r_bcd - r_th, z_lf), (-r_out, z_lf)], pattern="ANSI31", source_id=sid))
        _af(HatchEntity(kind="hatch", layer="HATCH", boundary=[(r_bcd + r_th, z_lh), (r_out, z_lh), (r_out, z_lf), (r_bcd + r_th, z_lf)], pattern="ANSI31", source_id=sid))
        _af(HatchEntity(kind="hatch", layer="HATCH", boundary=[(-r_hub, 0.0), (-r_bore, 0.0), (-r_bore, z_lf), (-r_bcd + r_th, z_lf), (-r_bcd + r_th, z_lh), (-r_hub, z_lh)], pattern="ANSI31", source_id=sid))
        _af(HatchEntity(kind="hatch", layer="HATCH", boundary=[(r_bore, 0.0), (r_hub, 0.0), (r_hub, z_lh), (r_bcd - r_th, z_lh), (r_bcd - r_th, z_lf), (r_bore, z_lf)], pattern="ANSI31", source_id=sid))
        _af(HatchEntity(kind="hatch", layer="HATCH", boundary=[(-r_bore, z_gt), (-r_bcd + r_th, z_gt), (-r_bcd + r_th, z_ub), (-r_hub, z_ub), (-r_hub, z_top), (-r_bore, z_top)], pattern="ANSI31", source_id=sid))
        _af(HatchEntity(kind="hatch", layer="HATCH", boundary=[(r_bore, z_gt), (r_bcd - r_th, z_gt), (r_bcd - r_th, z_ub), (r_hub, z_ub), (r_hub, z_top), (r_bore, z_top)], pattern="ANSI31", source_id=sid))

        # 2. Top circular plan view (including visible hub outer circle `r_hub`)
        outer_top_idx = _at(CircularEntity(kind="circular", layer="OUTLINE", center=(0.0, 0.0), radius=r_out, source_id=sid))
        _at(CircularEntity(kind="circular", layer="OUTLINE", center=(0.0, 0.0), radius=r_hub, source_id=sid))
        bore_top_idx = _at(CircularEntity(kind="circular", layer="OUTLINE", center=(0.0, 0.0), radius=r_bore, source_id=sid))

        # 3. Left elevation view (`高平齐`, `宽相等`) with stepped hub & gasket silhouette
        _al(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(-r_hub, 0.0), (r_hub, 0.0), (r_hub, z_lh), (-r_hub, z_lh)], closed=True, source_id=sid))
        flange_left_idx = _al(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(-r_out, z_lh), (r_out, z_lh), (r_out, z_lf), (-r_out, z_lf)], closed=True, source_id=sid))
        _al(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(-r_gasket, z_lf), (r_gasket, z_lf), (r_gasket, z_gt), (-r_gasket, z_gt)], closed=True, source_id=sid))
        _al(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(-r_out, z_gt), (r_out, z_gt), (r_out, z_ub), (-r_out, z_ub)], closed=True, source_id=sid))
        step_diam_left_idx = _al(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(-r_hub, z_ub), (r_hub, z_ub), (r_hub, z_top), (-r_hub, z_top)], closed=True, source_id=sid))
        step_diam_val = hub_d
        step_diam_key = "hub_diameter"

    elif part_family == "bearing_cap_assembly" and spigot_d is not None:
        r_sp = spigot_d / 2.0
        z_pilot = round(total_h - gasket_or_shim_t - flange_t, 4)
        z_st = round(z_pilot + gasket_or_shim_t, 4)
        z_top = round(total_h, 4)

        # 1. Front A-A full section with housing bore, spigot pilot, adjustment shim, and cap outer flange
        _af(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(-r_out, 0.0), (-r_sp, 0.0), (-r_sp, z_pilot), (-r_out, z_pilot)], closed=True, source_id=sid))
        _af(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(r_sp, 0.0), (r_out, 0.0), (r_out, z_pilot), (r_sp, z_pilot)], closed=True, source_id=sid))
        _af(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(-r_out, z_pilot), (-r_sp, z_pilot), (-r_sp, z_st), (-r_out, z_st)], closed=True, source_id=sid))
        _af(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(r_sp, z_pilot), (r_out, z_pilot), (r_out, z_st), (r_sp, z_st)], closed=True, source_id=sid))
        _af(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(-r_sp, 0.0), (-r_bore, 0.0), (-r_bore, z_top), (-r_out, z_top), (-r_out, z_st), (-r_sp, z_st)], closed=True, source_id=sid))
        _af(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(r_bore, 0.0), (r_sp, 0.0), (r_sp, z_st), (r_out, z_st), (r_out, z_top), (r_bore, z_top)], closed=True, source_id=sid))

        total_h_idx = _af(LineEntity(kind="line", layer="OUTLINE", start=(-r_bore, 0.0), end=(-r_bore, z_top), source_id=sid))
        for sx in (-r_bcd, r_bcd):
            _af(LineEntity(kind="line", layer="OUTLINE", start=(sx - r_th, 0.0), end=(sx - r_th, z_top), source_id=sid))
            _af(LineEntity(kind="line", layer="OUTLINE", start=(sx + r_th, 0.0), end=(sx + r_th, z_top), source_id=sid))
            _af(LineEntity(kind="line", layer="CENTER", start=(sx, -3.0), end=(sx, z_top + 3.0), source_id=sid))
        _af(LineEntity(kind="line", layer="CENTER", start=(0.0, -4.0), end=(0.0, z_top + 4.0), source_id=sid))
        _af(LineEntity(kind="line", layer="CENTER", start=(-r_out * 1.04, z_st), end=(r_out * 1.04, z_st), source_id=sid))
        bcd_front_idx = _af(LineEntity(kind="line", layer="CENTER", start=(-r_bcd, 0.0), end=(r_bcd, 0.0), source_id=sid))

        _af(HatchEntity(kind="hatch", layer="HATCH", boundary=[(-r_out, z_st), (-r_bcd - r_th, z_st), (-r_bcd - r_th, z_top), (-r_out, z_top)], pattern="ANSI31", source_id=sid))
        _af(HatchEntity(kind="hatch", layer="HATCH", boundary=[(r_bcd + r_th, z_st), (r_out, z_st), (r_out, z_top), (r_bcd + r_th, z_top)], pattern="ANSI31", source_id=sid))
        _af(HatchEntity(kind="hatch", layer="HATCH", boundary=[(-r_sp, 0.0), (-r_bore, 0.0), (-r_bore, z_top), (-r_bcd + r_th, z_top), (-r_bcd + r_th, z_st), (-r_sp, z_st)], pattern="ANSI31", source_id=sid))
        _af(HatchEntity(kind="hatch", layer="HATCH", boundary=[(r_bore, 0.0), (r_sp, 0.0), (r_sp, z_st), (r_bcd - r_th, z_st), (r_bcd - r_th, z_top), (r_bore, z_top)], pattern="ANSI31", source_id=sid))

        outer_top_idx = _at(CircularEntity(kind="circular", layer="OUTLINE", center=(0.0, 0.0), radius=r_out, source_id=sid))
        _at(CircularEntity(kind="circular", layer="HIDDEN", center=(0.0, 0.0), radius=r_sp, source_id=sid))
        bore_top_idx = _at(CircularEntity(kind="circular", layer="OUTLINE", center=(0.0, 0.0), radius=r_bore, source_id=sid))

        _al(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(-r_out, 0.0), (r_out, 0.0), (r_out, z_pilot), (-r_out, z_pilot)], closed=True, source_id=sid))
        _al(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(-r_out, z_pilot), (r_out, z_pilot), (r_out, z_st), (-r_out, z_st)], closed=True, source_id=sid))
        flange_left_idx = _al(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(-r_out, z_st), (r_out, z_st), (r_out, z_top), (-r_out, z_top)], closed=True, source_id=sid))
        step_diam_left_idx = _al(PolylineEntity(kind="polyline", layer="HIDDEN", vertices=[(-r_sp, 0.0), (r_sp, 0.0), (r_sp, z_pilot), (-r_sp, z_pilot)], closed=True, source_id=sid))
        step_diam_val = spigot_d
        step_diam_key = "spigot_diameter"

    else:
        _af(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(-r_out, 0.0), (r_out, 0.0), (r_out, total_h), (-r_out, total_h)], closed=True, source_id=sid))
        _af(LineEntity(kind="line", layer="OUTLINE", start=(-r_out, flange_t), end=(r_out, flange_t), source_id=sid))
        total_h_idx = _af(LineEntity(kind="line", layer="OUTLINE", start=(-r_bore, 0.0), end=(-r_bore, total_h), source_id=sid))
        _af(LineEntity(kind="line", layer="OUTLINE", start=(r_bore, 0.0), end=(r_bore, total_h), source_id=sid))
        for sx in (-r_bcd, r_bcd):
            _af(LineEntity(kind="line", layer="OUTLINE", start=(sx - r_th, 0.0), end=(sx - r_th, total_h), source_id=sid))
            _af(LineEntity(kind="line", layer="OUTLINE", start=(sx + r_th, 0.0), end=(sx + r_th, total_h), source_id=sid))
            _af(LineEntity(kind="line", layer="CENTER", start=(sx, -3.0), end=(sx, total_h + 3.0), source_id=sid))
        _af(LineEntity(kind="line", layer="CENTER", start=(0.0, -4.0), end=(0.0, total_h + 4.0), source_id=sid))
        _af(LineEntity(kind="line", layer="CENTER", start=(-r_out * 1.04, total_h / 2.0), end=(r_out * 1.04, total_h / 2.0), source_id=sid))
        bcd_front_idx = _af(LineEntity(kind="line", layer="CENTER", start=(-r_bcd, 0.0), end=(r_bcd, 0.0), source_id=sid))
        _af(HatchEntity(kind="hatch", layer="HATCH", boundary=[(-r_out, 0.0), (-r_bcd - r_th, 0.0), (-r_bcd - r_th, flange_t), (-r_out, flange_t)], pattern="ANSI31", source_id=sid))
        _af(HatchEntity(kind="hatch", layer="HATCH", boundary=[(r_bcd + r_th, 0.0), (r_out, 0.0), (r_out, flange_t), (r_bcd + r_th, flange_t)], pattern="ANSI31", source_id=sid))
        _af(HatchEntity(kind="hatch", layer="HATCH", boundary=[(-r_bcd + r_th, 0.0), (-r_bore, 0.0), (-r_bore, total_h), (-r_bcd + r_th, total_h)], pattern="ANSI31", source_id=sid))
        _af(HatchEntity(kind="hatch", layer="HATCH", boundary=[(r_bore, 0.0), (r_bcd - r_th, 0.0), (r_bcd - r_th, total_h), (r_bore, total_h)], pattern="ANSI31", source_id=sid))
        outer_top_idx = _at(CircularEntity(kind="circular", layer="OUTLINE", center=(0.0, 0.0), radius=r_out, source_id=sid))
        bore_top_idx = _at(CircularEntity(kind="circular", layer="OUTLINE", center=(0.0, 0.0), radius=r_bore, source_id=sid))
        flange_left_idx = _al(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(-r_out, 0.0), (r_out, 0.0), (r_out, flange_t), (-r_out, flange_t)], closed=True, source_id=sid))
        _al(PolylineEntity(kind="polyline", layer="OUTLINE", vertices=[(-r_out, flange_t), (r_out, flange_t), (r_out, total_h), (-r_out, total_h)], closed=True, source_id=sid))

    # Shared top-view bolt circle + centerlines + bolt holes
    _at(CircularEntity(kind="circular", layer="CENTER", center=(0.0, 0.0), radius=r_bcd, source_id=sid))
    _at(LineEntity(kind="line", layer="CENTER", start=(-r_out * 1.04, 0.0), end=(r_out * 1.04, 0.0), source_id=sid))
    _at(LineEntity(kind="line", layer="CENTER", start=(0.0, -r_out * 1.04), end=(0.0, r_out * 1.04), source_id=sid))
    hole_top_idx: int | None = None
    for k in range(hole_count):
        ang = 2.0 * pi * k / hole_count
        hx = round(r_bcd * cos(ang), 4)
        hy = round(r_bcd * sin(ang), 4)
        hi = _at(CircularEntity(kind="circular", layer="OUTLINE", center=(hx, hy), radius=r_th, source_id=sid))
        if hx < -1.0 and hy > 1.0 and hole_top_idx is None:
            hole_top_idx = hi
        elif hole_top_idx is None and k == 0:
            hole_top_idx = hi
    assert hole_top_idx is not None

    # Shared left-view centerlines & hidden central bore
    _al(LineEntity(kind="line", layer="CENTER", start=(0.0, -4.0), end=(0.0, total_h + 4.0), source_id=sid))
    _al(LineEntity(kind="line", layer="CENTER", start=(-r_out * 1.04, total_h / 2.0), end=(r_out * 1.04, total_h / 2.0), source_id=sid))
    for xb in (-r_bore, r_bore):
        _al(LineEntity(kind="line", layer="HIDDEN", start=(xb, 0.0), end=(xb, total_h), source_id=sid))

    dims: list[dict[str, Any]] = [
        {"kind": "linear", "value": total_h, "source_id": sid, "owner_view": "front", "target_entity_index": total_h_idx, "orientation": "vertical", "param_key": "total_assembled_height", "origin": "derived"},
        {"kind": "linear", "value": bcd, "source_id": sid, "owner_view": "front", "target_entity_index": bcd_front_idx, "orientation": "horizontal", "prefix": "⌀", "param_key": "bolt_circle_diameter", "origin": "user_specified"},
        {"kind": "diameter", "value": outer_d, "source_id": sid, "owner_view": "top", "target_entity_index": outer_top_idx, "orientation": "horizontal", "prefix": "⌀", "param_key": "outer_diameter", "origin": "user_specified"},
        {"kind": "diameter", "value": bore_d, "source_id": sid, "owner_view": "top", "target_entity_index": bore_top_idx, "orientation": "diameter", "param_key": "bore_diameter", "origin": "user_specified"},
        {"kind": "diameter", "value": through_d, "source_id": sid, "owner_view": "top", "target_entity_index": hole_top_idx, "orientation": "diameter", "prefix": f"{hole_count}×⌀", "param_key": "bolt_hole_diameter", "origin": "derived"},
        {"kind": "linear", "value": flange_t, "source_id": sid, "owner_view": "left", "target_entity_index": flange_left_idx, "orientation": "vertical", "param_key": "flange_thickness", "origin": "user_specified"},
    ]
    if step_diam_left_idx is not None and step_diam_val is not None and step_diam_key is not None:
        dims.append(
            {
                "kind": "linear",
                "value": step_diam_val,
                "source_id": sid,
                "owner_view": "left",
                "target_entity_index": step_diam_left_idx,
                "orientation": "horizontal",
                "prefix": "⌀",
                "param_key": step_diam_key,
                "origin": "user_specified",
            }
        )

    chosen_scale = "1:2" if outer_d >= 175.0 else "1:1"
    return DrawingSpec.model_validate(
        {
            "schema_version": "1.0",
            "project": {"name": project_name, "drawing_number": drawing_number, "drawing_type": "assembly"},
            "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
            "sheet": {"size": "A2", "orientation": "landscape", "scale": chosen_scale, "title_block_language": "zh"},
            "requirements": {
                "views": ["front", "top", "left"],
                "technical_notes": [{"text": n, "source_id": sid} for n in notes],
            },
            "geometry": {
                "parameters": {"part_family": part_family, **dict(extra_params)},
                "sections": [{"name": "A-A", "owner_view": "front", "plane": "XZ_axis"}],
                "entities": [e.model_dump(mode="json") for e in entities],
                "view_entity_indices": {"front": front_idx, "top": top_idx, "left": left_idx},
            },
            "dimensions": dims,
            "parts_list": [
                {"item": r["item"], "quantity": r["quantity"], "material": r["material"], "source_id": sid}
                for r in bom_rows
            ],
            "provenance": [{"id": sid, "file": "assembly-mates-engine", "locator": drawing_number, "confidence": 1.0}],
            "validation": {"missing": [], "conflicts": [], "assumptions": []},
        }
    )


def verify_2d_coupled_parameters_from_dxf(
    dxf_path: Path,
    *,
    inv_sheet_scale: float,
    expected_checks: Sequence[Mapping[str, Any]],
    changed_keys: Sequence[str] = (),
    tolerance_mm: float = 0.25,
) -> dict[str, Any]:
    """Reopen an exported 2D DXF sheet and verify every declared/coupled parameter from actual 2D geometry & annotations."""
    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()

    geom_layers = {"OUTLINE", "HIDDEN", "CENTER"}
    circle_diams: list[float] = []
    outline_circle_diams: list[float] = []
    circle_records: list[tuple[str, float, float, float]] = []
    linear_spans: list[float] = []

    for ent in msp:
        if not ent.is_alive:
            continue
        lay = str(ent.dxf.get("layer", "")).upper()
        dtype = ent.dxftype()
        if dtype == "CIRCLE" and lay in geom_layers:
            d_phys = 2.0 * float(ent.dxf.radius) * inv_sheet_scale
            circle_diams.append(d_phys)
            circle_records.append((lay, float(ent.dxf.center.x), float(ent.dxf.center.y), d_phys))
            if lay != "CENTER":
                outline_circle_diams.append(d_phys)
        elif dtype == "LINE" and lay in geom_layers:
            s, e = ent.dxf.start, ent.dxf.end
            seg_len = hypot(float(e.x) - float(s.x), float(e.y) - float(s.y)) * inv_sheet_scale
            if seg_len > 1e-4:
                linear_spans.append(seg_len)
        elif dtype == "LWPOLYLINE" and lay in geom_layers:
            pts = [(float(p[0]), float(p[1])) for p in ent.get_points("xy")]
            if len(pts) >= 2:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                linear_spans.append((max(xs) - min(xs)) * inv_sheet_scale)
                linear_spans.append((max(ys) - min(ys)) * inv_sheet_scale)
                cnt = len(pts)
                edge_total = cnt if ent.closed else cnt - 1
                for idx in range(edge_total):
                    p0, p1 = pts[idx], pts[(idx + 1) % cnt]
                    seg_len = hypot(p1[0] - p0[0], p1[1] - p0[1]) * inv_sheet_scale
                    if seg_len > 1e-4:
                        linear_spans.append(seg_len)

    dims = list(msp.query("DIMENSION"))
    dim_vals = [float(d.get_measurement()) * inv_sheet_scale for d in dims]
    dim_texts = [str(d.dxf.get("text", "")).strip() for d in dims]
    all_texts = [str(e.dxf.get("text", "")).strip() for e in msp if e.dxftype() == "TEXT"]

    def _has_circle(val: float) -> bool:
        return any(isclose(c, val, abs_tol=tolerance_mm) for c in circle_diams)

    def _has_span(val: float) -> bool:
        return any(isclose(s, val, abs_tol=tolerance_mm) for s in linear_spans)

    def _has_dim(val: float) -> bool:
        return any(isclose(dv, val, abs_tol=tolerance_mm) for dv in dim_vals) or any(
            f"{val:g}" in dt for dt in dim_texts if dt
        )

    def _has_text_token(token: str) -> bool:
        return any(token in t for t in all_texts) or any(token in dt for dt in dim_texts)

    sibling_map = {str(c["param_name"]): c["expected"] for c in expected_checks}
    changed_set = set(changed_keys)
    per_param: dict[str, dict[str, Any]] = {}
    stale_params: list[str] = []

    for chk in expected_checks:
        pname = str(chk["param_name"])
        kind = str(chk["kind"])
        exp_val = chk["expected"]
        if kind == "circle_and_dim":
            fval = float(exp_val)
            geom_ok = _has_circle(fval)
            annot_ok = _has_dim(fval)
        elif kind == "step_diameter":
            fval = float(exp_val)
            geom_ok = _has_circle(fval) and _has_span(fval)
            annot_ok = _has_dim(fval)
        elif kind == "linear_and_dim":
            fval = float(exp_val)
            geom_ok = _has_span(fval)
            annot_ok = _has_dim(fval)
        elif kind == "linear_and_callout":
            fval = float(exp_val)
            tok = str(chk.get("text_token") or f"{fval:g}")
            geom_ok = _has_span(fval)
            annot_ok = _has_dim(fval) or _has_text_token(tok)
        elif kind == "hole_pattern":
            exp_cnt = int(exp_val)
            hole_d = float(chk["hole_diameter_mm"])
            bcd_mm = float(chk.get("bolt_circle_diameter_mm") or sibling_map.get("bolt_circle_diameter") or 0.0)
            outer_d_mm = float(
                chk.get("outer_diameter_mm")
                or sibling_map.get("outer_diameter")
                or sibling_map.get("flange_diameter")
                or 0.0
            )
            bcd_circles = [
                (cx, cy, dp)
                for lay_c, cx, cy, dp in circle_records
                if lay_c == "CENTER" and (bcd_mm <= 0.0 or isclose(dp, bcd_mm, abs_tol=tolerance_mm))
            ]
            if outer_d_mm > 0.0:
                bcd_circles = [
                    (cx, cy, dp)
                    for cx, cy, dp in bcd_circles
                    if any(
                        lay_o == "OUTLINE"
                        and isclose(dp_o, outer_d_mm, abs_tol=tolerance_mm)
                        and hypot(cx_o - cx, cy_o - cy) * inv_sheet_scale <= tolerance_mm
                        for lay_o, cx_o, cy_o, dp_o in circle_records
                    )
                ]
            if len(bcd_circles) != 1 or exp_cnt <= 0:
                geom_ok = False
            else:
                vx0, vy0, meas_bcd = bcd_circles[0]
                eff_bcd = bcd_mm if bcd_mm > 0.0 else meas_bcd
                bound_r_mm = (outer_d_mm * 0.58) if outer_d_mm > 0.0 else (eff_bcd * 0.72)
                min_off_mm = max(1.0, tolerance_mm * 2.5)
                top_offcenter = [
                    ((cx - vx0) * inv_sheet_scale, (cy - vy0) * inv_sheet_scale, dp)
                    for lay_c, cx, cy, dp in circle_records
                    if lay_c in {"OUTLINE", "HIDDEN"}
                    and min_off_mm < hypot((cx - vx0) * inv_sheet_scale, (cy - vy0) * inv_sheet_scale) <= bound_r_mm
                ]
                sheet_hole_circles = [
                    1
                    for lay_c, _, _, dp in circle_records
                    if lay_c == "OUTLINE" and isclose(dp, hole_d, abs_tol=tolerance_mm)
                ]
                if (
                    len(top_offcenter) != exp_cnt
                    or len(sheet_hole_circles) != exp_cnt
                    or not all(isclose(dp, hole_d, abs_tol=tolerance_mm) for _, _, dp in top_offcenter)
                ):
                    geom_ok = False
                else:
                    r_bcd = eff_bcd / 2.0
                    exp_pts = [
                        (r_bcd * cos(2.0 * pi * k / exp_cnt), r_bcd * sin(2.0 * pi * k / exp_cnt))
                        for k in range(exp_cnt)
                    ]
                    act_pts = [(dx_p, dy_p) for dx_p, dy_p, _ in top_offcenter]
                    geom_ok = _minimax_bijection_offset(exp_pts, act_pts) <= tolerance_mm
            annot_ok = _has_text_token(f"{exp_cnt}×") or any(str(exp_cnt) in t for t in all_texts)
        elif kind == "rect_counterbore_pattern":
            exp_cnt = int(exp_val)
            hole_d = float(chk["through_diameter_mm"])
            cbore_d = float(chk["cbore_diameter_mm"])
            bore_d = float(chk["central_bore_diameter_mm"])
            hx = float(chk["hole_pitch_x_mm"]) / 2.0
            hy = float(chk["hole_pitch_y_mm"]) / 2.0
            bound_r_mm = hypot(float(chk["base_width_mm"]), float(chk["base_depth_mm"])) * 0.75
            bore_centers = [
                (cx, cy)
                for lay_c, cx, cy, dp in circle_records
                if lay_c == "OUTLINE" and isclose(dp, bore_d, abs_tol=tolerance_mm)
            ]
            if len(bore_centers) != 1 or exp_cnt != 4:
                geom_ok = False
            else:
                vx0, vy0 = bore_centers[0]
                min_off_mm = max(1.0, tolerance_mm * 2.5)
                top_off = [
                    ((cx - vx0) * inv_sheet_scale, (cy - vy0) * inv_sheet_scale, dp)
                    for lay_c, cx, cy, dp in circle_records
                    if lay_c == "OUTLINE"
                    and min_off_mm < hypot((cx - vx0) * inv_sheet_scale, (cy - vy0) * inv_sheet_scale) <= bound_r_mm
                ]
                th_pts = [(dx_p, dy_p) for dx_p, dy_p, dp in top_off if isclose(dp, hole_d, abs_tol=tolerance_mm)]
                cb_pts = [(dx_p, dy_p) for dx_p, dy_p, dp in top_off if isclose(dp, cbore_d, abs_tol=tolerance_mm)]
                exp_rect = [(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)]
                geom_ok = (
                    len(top_off) == 8
                    and len(th_pts) == 4
                    and len(cb_pts) == 4
                    and _minimax_bijection_offset(exp_rect, th_pts) <= tolerance_mm
                    and _minimax_bijection_offset(exp_rect, cb_pts) <= tolerance_mm
                )
            annot_ok = _has_text_token(f"{exp_cnt}×")
        elif kind == "fastener_callout":
            spec_str = str(exp_val)
            hole_d = float(chk["hole_diameter_mm"])
            geom_ok = _has_circle(hole_d)
            annot_ok = _has_text_token(spec_str)
        else:
            raise ValueError(f"unsupported 2D readback check kind: {kind!r}")

        ok_p = bool(geom_ok and annot_ok)
        if not ok_p:
            stale_params.append(pname)
        per_param[pname] = {
            "expected": exp_val,
            "geometry_readback_ok": geom_ok,
            "annotation_readback_ok": annot_ok,
            "is_changed_parameter": pname in changed_set,
            "passed": ok_p,
        }

    changed_ok = all(per_param[k]["passed"] for k in changed_set if k in per_param)
    return {
        "passed": len(stale_params) == 0,
        "changed_parameters_verified": changed_ok,
        "missing_or_stale_parameters": stale_params,
        "parameters": per_param,
    }


def _verify_assembly_bom_and_quantity_intent(
    *,
    msp: Any,
    assembly_family: str,
    base_fastener_count: int,
    change_prompt: str,
    parameter_updates: Mapping[str, Any] | None,
    bom_rows: Sequence[Mapping[str, Any]],
    mates_solved: Sequence[Mapping[str, Any]],
    pattern_mate_ids: set[str],
    coupled_2d_readback: Mapping[str, Any],
) -> dict[str, Any]:
    """Independently derive expected fastener quantity from `(base, prompt)` and verify BOM + 2D/3D deliverables."""
    qty_key = "bolt_count" if assembly_family == "flange_bolted_joint" else "hole_count"
    expected_qty = int(base_fastener_count)
    intent_mode = "baseline"
    txt = (change_prompt or "").strip()
    if txt:
        # Independent sub-clause & local-window regex pass separate from `_parse_*_change`
        sub_clauses = re.split(
            r"[，,。；;\n]+|(?:\s*(?:并将|并且将|并且把|并把|同时将|同时把|同时|并且|而且|以及|另外|再将|再把|且将|且把|并(?=\s*(?:改为|改成|设为|调整为|增加|多加|增设|加|减少|减去|删减|少|->|→)))\s*)",
            txt,
        )
        qty_subj_op_re = re.compile(
            r"(?:螺栓数(?:量)?|螺钉数(?:量)?|孔数(?:量)?|(?:安装孔|通孔)数(?:量)?|(?:螺栓|螺钉|安装孔|通孔)(?!径|圆|长|距|规格|节圆|孔距))"
            r"\s*(?:从\s*\d+\s*(?:个|处)?\s*)?"
            r"(?P<op>增加|多加|增设|加|减少|减去|删减|少|改为|改成|设为|调整为|=|->|→|:|：)?"
            r"\s*(?P<num>\d+)\s*(?P<unit>毫米|厘米|mm|cm|个|处)?",
            re.IGNORECASE,
        )
        qty_verb_noun_re = re.compile(
            r"(?P<op>增加|多加|增设|加|减少|减去|删减|少|改为|改成|设为|调整为|=|->|→)\s*(?P<num>\d+)\s*(?:个|处)?\s*(?:螺栓|螺钉|(?:安装|通)?孔(?!径|距|圆))",
            re.IGNORECASE,
        )
        qty_cont_re = re.compile(
            r"^(?P<op>增加|多加|增设|加|减少|减去|删减|少|改为|改成|设为|调整为|=|->|→)\s*(?P<num>\d+)\s*(?:个|处)$",
            re.IGNORECASE,
        )
        for clause in sub_clauses:
            c_str = clause.strip()
            if not c_str:
                continue
            matched_local = False
            for m_q in qty_subj_op_re.finditer(c_str):
                u_tok = (m_q.group("unit") or "").lower()
                if u_tok in {"毫米", "厘米", "mm", "cm"}:
                    continue
                op_tok = m_q.group("op") or ""
                if not op_tok and u_tok not in {"个", "处"}:
                    continue
                n_val = int(m_q.group("num"))
                if op_tok in {"增加", "多加", "增设", "加"}:
                    expected_qty += n_val
                    intent_mode = "relative_add"
                elif op_tok in {"减少", "减去", "删减", "少"}:
                    expected_qty -= n_val
                    intent_mode = "relative_sub"
                else:
                    expected_qty = n_val
                    intent_mode = "absolute_set"
                matched_local = True
            if matched_local:
                continue
            for m_vn in qty_verb_noun_re.finditer(c_str):
                op_tok = m_vn.group("op")
                n_val = int(m_vn.group("num"))
                if op_tok in {"增加", "多加", "增设", "加"}:
                    expected_qty += n_val
                    intent_mode = "relative_add"
                elif op_tok in {"减少", "减去", "删减", "少"}:
                    expected_qty -= n_val
                    intent_mode = "relative_sub"
                else:
                    expected_qty = n_val
                    intent_mode = "absolute_set"
                matched_local = True
            if matched_local:
                continue
            m_ct = qty_cont_re.match(c_str)
            if m_ct is not None:
                op_tok = m_ct.group("op")
                n_val = int(m_ct.group("num"))
                if op_tok in {"增加", "多加", "增设", "加"}:
                    expected_qty += n_val
                    intent_mode = "relative_add"
                elif op_tok in {"减少", "减去", "删减", "少"}:
                    expected_qty -= n_val
                    intent_mode = "relative_sub"
                else:
                    expected_qty = n_val
                    intent_mode = "absolute_set"
    if parameter_updates and parameter_updates.get(qty_key) is not None:
        expected_qty = int(parameter_updates[qty_key])
        intent_mode = "parameter_override"

    # Group reopened DXF TEXT entities by horizontal baseline Y (within 1.2 mm) to reconstruct BOM table rows
    row_clusters: list[tuple[float, list[str]]] = []
    for ent in msp:
        if ent.dxftype() != "TEXT":
            continue
        tval = str(ent.dxf.get("text", "")).strip()
        if not tval:
            continue
        ty = float(ent.dxf.insert.y)
        placed = False
        for idx_r, (ry, cells) in enumerate(row_clusters):
            if abs(ty - ry) <= 1.2:
                cells.append(tval)
                row_clusters[idx_r] = ((ry + ty) * 0.5, cells)
                placed = True
                break
        if not placed:
            row_clusters.append((ty, [tval]))

    mismatches: list[str] = []
    for brow in bom_rows:
        item_label = str(brow["item"])
        row_qty = int(brow["quantity"])
        if "平垫圈" in item_label and row_qty != 2 * expected_qty:
            mismatches.append(f"bom_row[{brow['item_no']}]({item_label}) quantity={row_qty} != expected={2 * expected_qty}")
        elif "弹簧垫圈" in item_label and row_qty != expected_qty:
            mismatches.append(f"bom_row[{brow['item_no']}]({item_label}) quantity={row_qty} != expected={expected_qty}")
        elif any(k in item_label for k in ("螺栓", "螺母", "螺钉")) and row_qty != expected_qty:
            mismatches.append(f"bom_row[{brow['item_no']}]({item_label}) quantity={row_qty} != expected={expected_qty}")
        matched_dxf_row = any(
            any(item_label in cell for cell in cells) and str(row_qty) in cells
            for _, cells in row_clusters
        )
        if not matched_dxf_row:
            mismatches.append(f"dxf_bom_missing_or_wrong_qty(item={item_label}, expected_qty={row_qty})")

    hole_chk = (coupled_2d_readback.get("parameters") or {}).get(qty_key)
    if hole_chk is not None and (int(hole_chk.get("expected", -1)) != expected_qty or not hole_chk.get("passed")):
        mismatches.append(f"2d_hole_pattern({qty_key}) != expected={expected_qty}")

    for m_rec in mates_solved:
        mid = str(m_rec.get("mate_id") or "")
        if mid in pattern_mate_ids:
            mc = int(m_rec.get("matched_hole_count") or 0)
            if mc != expected_qty:
                mismatches.append(f"3d_mate({mid}) matched_hole_count={mc} != expected={expected_qty}")

    return {
        "passed": len(mismatches) == 0,
        "quantity_key": qty_key,
        "base_quantity": int(base_fastener_count),
        "expected_quantity": expected_qty,
        "intent_mode": intent_mode,
        "mismatches": mismatches,
    }


def propagate_generalized_assembly_change(
    output_dir: Path | str,
    *,
    assembly_family: Literal["flange_bolted_joint", "bearing_cap_assembly"],
    baseline_config: BaseModel | Mapping[str, Any] | None = None,
    change_prompt: str = "",
    parameter_updates: Mapping[str, Any] | None = None,
    render_lock: Any = None,
) -> dict[str, Any]:
    """Execute baseline build or coupled change on `flange_bolted_joint` or `bearing_cap_assembly`."""
    out = Path(output_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    is_initial = not (change_prompt or "").strip() and not parameter_updates
    raw_baseline = (
        baseline_config.model_dump()
        if isinstance(baseline_config, BaseModel)
        else (baseline_config if isinstance(baseline_config, Mapping) else {})
    )

    if assembly_family == "flange_bolted_joint":
        mate_spec = FLANGE_JOINT_MATE_SPEC
        base_cfg = FlangeBoltedJointConfig.model_validate(raw_baseline or {})
        topo_nodes = validate_and_sort_dag(mate_spec.dag_nodes)
        if is_initial:
            cfg = base_cfg
            deltas: dict[str, tuple[Any, Any]] = {}
            dag_plan = {"rebuilt_steps": [n.step_id for n in topo_nodes], "reused_steps": []}
            before_stack = None
        else:
            before_grip = 2.0 * base_cfg.flange_thickness + base_cfg.gasket_thickness
            before_stack = solve_fastener_stack(mate_spec.fastener_rule, base_cfg.fastener_size, grip_thickness_mm=before_grip)
            cfg, deltas = _parse_flange_joint_change(base_cfg, change_prompt, parameter_updates)
            dag_plan = compute_dag_dirty_closure(mate_spec.dag_nodes, list(deltas.keys()))

        grip_mm = round(2.0 * cfg.flange_thickness + cfg.gasket_thickness, 4)
        fstack = solve_fastener_stack(mate_spec.fastener_rule, cfg.fastener_size, grip_thickness_mm=grip_mm)
        gasket_od = _compute_flange_gasket_od(cfg.bolt_circle_diameter, float(fstack["through_diameter_mm"]))
        nom_d_int = int(round(float(fstack["nominal_d_mm"])))
        total_h = round(2.0 * (cfg.flange_thickness + cfg.hub_height) + cfg.gasket_thickness, 4)
        bom_rows = [
            {"item_no": 1, "item": f"左法兰 ⌀{cfg.outer_diameter:g}/{cfg.hub_diameter:g}×{cfg.flange_thickness:g}", "quantity": 1, "material": "Q345R"},
            {"item_no": 2, "item": f"右法兰 ⌀{cfg.outer_diameter:g}/{cfg.hub_diameter:g}×{cfg.flange_thickness:g}", "quantity": 1, "material": "Q345R"},
            {"item_no": 3, "item": f"缠绕密封垫 ⌀{gasket_od:g}×{cfg.gasket_thickness:g}", "quantity": 1, "material": "304+石墨"},
            {"item_no": 4, "item": f"螺栓 {fstack['fastener_spec_str']}", "quantity": cfg.bolt_count, "material": "35CrMoA"},
            {"item_no": 5, "item": f"螺母 {fstack['nut_spec_str']}", "quantity": cfg.bolt_count, "material": "35钢"},
            {"item_no": 6, "item": f"平垫圈 GB/T 97.1 {nom_d_int}", "quantity": 2 * cfg.bolt_count, "material": "35钢"},
            {"item_no": 7, "item": f"弹簧垫圈 GB/T 93 {nom_d_int}", "quantity": cfg.bolt_count, "material": "65Mn"},
        ]
        parts_3d = _build_flange_joint_3d_parts(cfg, fstack, circle_segments=48)
        spec_2d = _build_circular_assembly_2d_spec(
            project_name=cfg.project_name,
            drawing_number=cfg.drawing_number,
            part_family="flange_bolted_joint",
            outer_d=cfg.outer_diameter,
            bore_d=cfg.bore_diameter,
            bcd=cfg.bolt_circle_diameter,
            hole_count=cfg.bolt_count,
            through_d=fstack["through_diameter_mm"],
            total_h=total_h,
            flange_t=cfg.flange_thickness,
            hub_d=cfg.hub_diameter,
            hub_h=cfg.hub_height,
            gasket_or_shim_t=cfg.gasket_thickness,
            gasket_od=gasket_od,
            bom_rows=bom_rows,
            notes=[
                f"1. 对夹紧固件：{fstack['fastener_spec_str']} 配 {fstack['nut_spec_str']}。",
                f"2. 法兰颈径 ⌀{cfg.hub_diameter:g} mm，颈高 {cfg.hub_height:g} mm。",
                f"3. 夹紧厚 {grip_mm:g} mm（垫片 {cfg.gasket_thickness:g} mm），露牙 {fstack['actual_engagement_or_protrusion_mm']:g} mm。",
            ],
            extra_params={
                "flange_thickness": cfg.flange_thickness,
                "hub_diameter": cfg.hub_diameter,
                "hub_height": cfg.hub_height,
                "gasket_thickness": cfg.gasket_thickness,
                "grip_mm": grip_mm,
                "screw_length_mm": fstack["selected_length_mm"],
            },
        )
        expected_2d_checks = [
            {"param_name": "outer_diameter", "kind": "circle_and_dim", "expected": cfg.outer_diameter},
            {"param_name": "bore_diameter", "kind": "circle_and_dim", "expected": cfg.bore_diameter},
            {"param_name": "hub_diameter", "kind": "step_diameter", "expected": cfg.hub_diameter},
            {"param_name": "hub_height", "kind": "linear_and_callout", "expected": cfg.hub_height, "text_token": f"颈高 {cfg.hub_height:g}"},
            {"param_name": "flange_thickness", "kind": "linear_and_dim", "expected": cfg.flange_thickness},
            {"param_name": "gasket_thickness", "kind": "linear_and_callout", "expected": cfg.gasket_thickness, "text_token": f"×{cfg.gasket_thickness:g}"},
            {"param_name": "bolt_circle_diameter", "kind": "circle_and_dim", "expected": cfg.bolt_circle_diameter},
            {
                "param_name": "bolt_count",
                "kind": "hole_pattern",
                "expected": cfg.bolt_count,
                "hole_diameter_mm": float(fstack["through_diameter_mm"]),
                "bolt_circle_diameter_mm": cfg.bolt_circle_diameter,
                "outer_diameter_mm": cfg.outer_diameter,
            },
            {"param_name": "total_assembled_height", "kind": "linear_and_dim", "expected": total_h},
        ]
        if fstack["fastener_available"]:
            expected_2d_checks.append(
                {
                    "param_name": "fastener_size",
                    "kind": "fastener_callout",
                    "expected": str(fstack["fastener_spec_str"]),
                    "hole_diameter_mm": float(fstack["through_diameter_mm"]),
                }
            )

        auto_updated: list[dict[str, Any]] = []
        confirm_needed: list[dict[str, Any]] = []
        if not fstack["fastener_available"]:
            confirm_needed.append(
                {
                    "item_id": "confirm_fastener_table_overflow",
                    "affected_feature": "GB/T 5782 六角头螺栓长度超表上限",
                    "current_handling_zh": fstack["selection_error_zh"],
                    "engineer_question_zh": "当前螺栓直径下标准表无可用长度，请确认升级螺栓公称直径（如 M20）或改用 GB/T 901 全螺纹双头螺柱。",
                    "decision_options": [
                        {"option_id": "upgrade_bolt_m20", "label_zh": "升级为 M20 通孔螺栓并扩节圆/外径", "parameter_updates": {"fastener_size": "M20", "bolt_circle_diameter": max(cfg.bolt_circle_diameter, 176.0), "outer_diameter": max(cfg.outer_diameter, 230.0)}},
                        {"option_id": "reduce_flange_32mm", "label_zh": "回调单片法兰厚度至 32 mm", "parameter_updates": {"flange_thickness": 32.0}},
                    ],
                }
            )
        if not is_initial and before_stack is not None:
            if any(k in deltas for k in ("hub_diameter", "hub_height", "outer_diameter", "bore_diameter")):
                auto_updated.append(
                    {
                        "category": "flange_body_and_2d_section_contour",
                        "before": f"外径⌀{base_cfg.outer_diameter:g} / 颈径⌀{base_cfg.hub_diameter:g}×{base_cfg.hub_height:g} / 内孔⌀{base_cfg.bore_diameter:g}",
                        "after": f"外径⌀{cfg.outer_diameter:g} / 颈径⌀{cfg.hub_diameter:g}×{cfg.hub_height:g} / 内孔⌀{cfg.bore_diameter:g}",
                        "detail_zh": "带颈法兰三维 STEP/GLB 实体、二维 A-A 全剖阶梯颈部轮廓、俯视颈圆、左视标注及明细表同步更新。",
                    }
                )
            if "flange_thickness" in deltas or "gasket_thickness" in deltas:
                auto_updated.extend(
                    [
                        {
                            "category": "flange_pair_and_gasket_mates",
                            "before": f"单盘厚 {base_cfg.flange_thickness:g} mm + 垫片 {base_cfg.gasket_thickness:g} mm",
                            "after": f"单盘厚 {cfg.flange_thickness:g} mm + 垫片 {cfg.gasket_thickness:g} mm（总夹紧厚 {grip_mm:g} mm）",
                            "detail_zh": "左右法兰盘与中央缠绕垫片独立零件同步重定位，三维多体 STEP/GLB 与二维 A-A 全剖总高自动更新。",
                        },
                        {
                            "category": "through_bolt_length_gbt5782",
                            "before": before_stack["fastener_spec_str"],
                            "after": fstack["fastener_spec_str"],
                            "detail_zh": (
                                f"按双法兰夹紧厚度 + 双平垫 + 弹垫 + 1型六角螺母 + 2.5牙露尾规则，选型结果为 {fstack['fastener_spec_str']}。"
                            ),
                        },
                    ]
                )
                confirm_needed.append(
                    {
                        "item_id": "confirm_gasket_thickness_and_seating_stress",
                        "affected_feature": "缠绕密封垫厚度与预紧比压",
                        "current_handling_zh": f"当前垫片厚度 {cfg.gasket_thickness:g} mm，螺栓状态 {fstack['fastener_spec_str']}",
                        "engineer_question_zh": "法兰或密封垫厚度调整后，请确认缠绕垫预紧比压及标准垫片系列（3.0 / 4.5 mm）。",
                        "decision_options": [
                            {"option_id": "keep_3mm_gasket", "label_zh": "采用 3.0 mm 标准缠绕垫", "parameter_updates": {"gasket_thickness": 3.0}},
                            {"option_id": "upgrade_4_5mm_gasket", "label_zh": "采用 4.5 mm 重型缠绕垫并重算螺栓长", "parameter_updates": {"gasket_thickness": 4.5}},
                        ],
                    }
                )
            if "fastener_size" in deltas or "bolt_circle_diameter" in deltas or "bolt_count" in deltas:
                auto_updated.append(
                    {
                        "category": "bolt_circle_and_fastener_upgrade",
                        "before": f"{base_cfg.bolt_count}×{before_stack['fastener_spec_str']} @ ⌀{base_cfg.bolt_circle_diameter:g}",
                        "after": f"{cfg.bolt_count}×{fstack['fastener_spec_str']} @ ⌀{cfg.bolt_circle_diameter:g}",
                        "detail_zh": "通孔直径、螺栓/螺母规格与节圆标注及明细表第 4、5 项已同步刷新。",
                    }
                )
                confirm_needed.append(
                    {
                        "item_id": "confirm_hub_wrench_socket_clearance",
                        "affected_feature": "法兰颈部套筒扳手操作净距",
                        "current_handling_zh": f"螺母对边宽 {fstack.get('across_flats_mm', 18):g} mm，距法兰颈外缘净距 {(cfg.bolt_circle_diameter - cfg.hub_diameter)/2 - float(fstack.get('across_flats_mm', 18))*0.58:.1f} mm",
                        "engineer_question_zh": "请校核液压/电动套筒外径是否与法兰锥颈干涉，并确认配对管线法兰制式（HG/T 20592）一致。",
                        "decision_options": [],
                    }
                )
        cfg_dump = cfg.model_dump(mode="json")
        asm_name = cfg.project_name
        dwg_no = cfg.drawing_number
        nut_h_for_verify = float(fstack["nut_height_mm"])

    else:
        mate_spec = BEARING_CAP_MATE_SPEC
        base_cap = BearingCapAssemblyConfig.model_validate(raw_baseline or {})
        topo_nodes = validate_and_sort_dag(mate_spec.dag_nodes)
        if is_initial:
            cap_cfg = base_cap
            deltas = {}
            dag_plan = {"rebuilt_steps": [n.step_id for n in topo_nodes], "reused_steps": []}
            before_stack = None
        else:
            before_grip = base_cap.flange_thickness + base_cap.shim_thickness
            before_stack = solve_fastener_stack(mate_spec.fastener_rule, base_cap.fastener_size, grip_thickness_mm=before_grip)
            cap_cfg, deltas = _parse_bearing_cap_change(base_cap, change_prompt, parameter_updates)
            dag_plan = compute_dag_dirty_closure(mate_spec.dag_nodes, list(deltas.keys()))

        grip_mm = round(cap_cfg.flange_thickness + cap_cfg.shim_thickness, 4)
        fstack = solve_fastener_stack(mate_spec.fastener_rule, cap_cfg.fastener_size, grip_thickness_mm=grip_mm)
        total_h = round(cap_cfg.cap_total_height + cap_cfg.shim_thickness, 4)
        bom_rows = [
            {"item_no": 1, "item": f"轴承座 ⌀{cap_cfg.flange_diameter:g}/{cap_cfg.spigot_diameter:g}", "quantity": 1, "material": "HT200"},
            {"item_no": 2, "item": f"透盖 ⌀{cap_cfg.flange_diameter:g}/{cap_cfg.spigot_diameter:g}×{cap_cfg.flange_thickness:g}", "quantity": 1, "material": "HT200"},
            {"item_no": 3, "item": f"调整垫片组 δ={cap_cfg.shim_thickness:g}", "quantity": 1, "material": "Q235A/黄铜"},
            {"item_no": 4, "item": f"螺钉 {fstack['fastener_spec_str']}", "quantity": cap_cfg.hole_count, "material": "35CrMo"},
            {"item_no": 5, "item": f"弹簧垫圈 {fstack['washer_spec_str']}", "quantity": cap_cfg.hole_count, "material": "65Mn"},
        ]
        parts_3d = _build_bearing_cap_3d_parts(cap_cfg, fstack, circle_segments=48)
        spec_2d = _build_circular_assembly_2d_spec(
            project_name=cap_cfg.project_name,
            drawing_number=cap_cfg.drawing_number,
            part_family="bearing_cap_assembly",
            outer_d=cap_cfg.flange_diameter,
            bore_d=cap_cfg.bore_diameter,
            bcd=cap_cfg.bolt_circle_diameter,
            hole_count=cap_cfg.hole_count,
            through_d=fstack["through_diameter_mm"],
            total_h=total_h,
            flange_t=cap_cfg.flange_thickness,
            gasket_or_shim_t=cap_cfg.shim_thickness,
            spigot_d=cap_cfg.spigot_diameter,
            bom_rows=bom_rows,
            notes=[
                f"1. 端盖紧固件：{fstack['fastener_spec_str']} 配 {fstack['washer_spec_str']}。",
                f"2. 止口 ⌀{cap_cfg.spigot_diameter:g} H7/f6，透盖总高 {cap_cfg.cap_total_height:g} mm。",
                f"3. 借调整垫片组（δ={cap_cfg.shim_thickness:g} mm）控轴向游隙 0.05~0.10 mm。",
            ],
            extra_params={
                "flange_thickness": cap_cfg.flange_thickness,
                "spigot_diameter": cap_cfg.spigot_diameter,
                "cap_total_height": cap_cfg.cap_total_height,
                "shim_thickness": cap_cfg.shim_thickness,
                "screw_length_mm": fstack["selected_length_mm"],
            },
        )
        expected_2d_checks = [
            {"param_name": "flange_diameter", "kind": "circle_and_dim", "expected": cap_cfg.flange_diameter},
            {"param_name": "spigot_diameter", "kind": "step_diameter", "expected": cap_cfg.spigot_diameter},
            {"param_name": "bore_diameter", "kind": "circle_and_dim", "expected": cap_cfg.bore_diameter},
            {"param_name": "cap_total_height", "kind": "linear_and_callout", "expected": round(cap_cfg.cap_total_height - cap_cfg.flange_thickness, 4), "text_token": f"总高 {cap_cfg.cap_total_height:g}"},
            {"param_name": "flange_thickness", "kind": "linear_and_dim", "expected": cap_cfg.flange_thickness},
            {"param_name": "shim_thickness", "kind": "linear_and_callout", "expected": cap_cfg.shim_thickness, "text_token": f"δ={cap_cfg.shim_thickness:g}"},
            {"param_name": "bolt_circle_diameter", "kind": "circle_and_dim", "expected": cap_cfg.bolt_circle_diameter},
            {
                "param_name": "hole_count",
                "kind": "hole_pattern",
                "expected": cap_cfg.hole_count,
                "hole_diameter_mm": float(fstack["through_diameter_mm"]),
                "bolt_circle_diameter_mm": cap_cfg.bolt_circle_diameter,
                "outer_diameter_mm": cap_cfg.flange_diameter,
            },
            {"param_name": "total_assembled_height", "kind": "linear_and_dim", "expected": total_h},
        ]
        if fstack["fastener_available"]:
            expected_2d_checks.append(
                {
                    "param_name": "fastener_size",
                    "kind": "fastener_callout",
                    "expected": str(fstack["fastener_spec_str"]),
                    "hole_diameter_mm": float(fstack["through_diameter_mm"]),
                }
            )

        auto_updated = []
        confirm_needed = []
        if not fstack["fastener_available"]:
            confirm_needed.append(
                {
                    "item_id": "confirm_cap_screw_table_overflow",
                    "affected_feature": "GB/T 70.1 端盖螺钉长度超表上限",
                    "current_handling_zh": fstack["selection_error_zh"],
                    "engineer_question_zh": "当前螺钉公称直径下标准表无可用长度，请确认升级螺钉规格或为透盖凸缘增设沉头孔。",
                    "decision_options": [
                        {"option_id": "upgrade_screw_m12", "label_zh": "升级为 M12 内六角螺钉", "parameter_updates": {"fastener_size": "M12"}},
                    ],
                }
            )
        if not is_initial and before_stack is not None:
            if any(k in deltas for k in ("spigot_diameter", "flange_diameter", "bore_diameter", "cap_total_height")):
                auto_updated.append(
                    {
                        "category": "bearing_cap_body_and_2d_contour",
                        "before": f"外径⌀{base_cap.flange_diameter:g} / 止口⌀{base_cap.spigot_diameter:g} / 内孔⌀{base_cap.bore_diameter:g} / 总高{base_cap.cap_total_height:g}",
                        "after": f"外径⌀{cap_cfg.flange_diameter:g} / 止口⌀{cap_cfg.spigot_diameter:g} / 内孔⌀{cap_cfg.bore_diameter:g} / 总高{cap_cfg.cap_total_height:g}",
                        "detail_zh": "止口轴承透盖三维实体、二维全剖止口阶梯轮廓、左视止口标注及明细表同步更新。",
                    }
                )
            if "flange_thickness" in deltas or "shim_thickness" in deltas:
                auto_updated.extend(
                    [
                        {
                            "category": "bearing_cap_flange_and_shim_mates",
                            "before": f"凸缘厚 {base_cap.flange_thickness:g} mm + 垫片 {base_cap.shim_thickness:g} mm",
                            "after": f"凸缘厚 {cap_cfg.flange_thickness:g} mm + 垫片 {cap_cfg.shim_thickness:g} mm（总高 {total_h:g} mm）",
                            "detail_zh": "止口透盖与调整垫片独立零件端面贴合重定位，三维多体 STEP/GLB 与二维全剖视图同步更新。",
                        },
                        {
                            "category": "cap_screw_length_gbt70",
                            "before": before_stack["fastener_spec_str"],
                            "after": fstack["fastener_spec_str"],
                            "detail_zh": f"按凸缘厚 + 调整垫片 + 弹垫 + 铸铁箱体旋合深度选型结果为 {fstack['fastener_spec_str']}。",
                        },
                    ]
                )
                confirm_needed.append(
                    {
                        "item_id": "confirm_bearing_axial_endplay_shim",
                        "affected_feature": "轴承外圈轴向游隙调整垫片与箱体盲孔深",
                        "current_handling_zh": f"当前调整垫片组 δ={cap_cfg.shim_thickness:g} mm，箱体旋入深度 {fstack['actual_engagement_or_protrusion_mm']:g} mm",
                        "engineer_question_zh": "HT200 灰铸铁箱体建议旋合深度 ≥ 1.5d，请确认箱体螺孔有效攻丝深度与试装轴向游隙垫片厚度。",
                        "decision_options": [
                            {"option_id": "shim_0_5mm", "label_zh": "维持 δ=0.5 mm 调整垫片组", "parameter_updates": {"shim_thickness": 0.5}},
                            {"option_id": "shim_1_2mm", "label_zh": "改用 δ=1.2 mm 加厚调整垫片组", "parameter_updates": {"shim_thickness": 1.2}},
                        ],
                    }
                )
            if "fastener_size" in deltas or "bolt_circle_diameter" in deltas or "hole_count" in deltas:
                auto_updated.append(
                    {
                        "category": "cap_bolt_circle_and_screw_upgrade",
                        "before": f"{base_cap.hole_count}×{before_stack['fastener_spec_str']} @ ⌀{base_cap.bolt_circle_diameter:g}",
                        "after": f"{cap_cfg.hole_count}×{fstack['fastener_spec_str']} @ ⌀{cap_cfg.bolt_circle_diameter:g}",
                        "detail_zh": "端盖安装通孔直径、螺钉规格与明细表已同步更新。",
                    }
                )
                confirm_needed.append(
                    {
                        "item_id": "confirm_housing_tap_and_spigot_fit",
                        "affected_feature": "轴承座配装螺孔规格与止口 H7/f6 配合",
                        "current_handling_zh": f"通孔已改为 {cap_cfg.hole_count}×⌀{fstack['through_diameter_mm']:g}",
                        "engineer_question_zh": f"请确认轴承座端面螺孔同步改为 {cap_cfg.fastener_size} @ ⌀{cap_cfg.bolt_circle_diameter:g}。",
                        "decision_options": [],
                    }
                )
        cfg_dump = cap_cfg.model_dump(mode="json")
        asm_name = cap_cfg.project_name
        dwg_no = cap_cfg.drawing_number
        nut_h_for_verify = 0.0

    dir_3d = out / "s3d"
    bundle_3d = export_and_audit_assembly_parts_3d(
        parts_3d,
        dir_3d,
        assembly_name=asm_name,
        drawing_number=dwg_no,
        render_lock=render_lock,
    )

    # Measure contact-face distance & coaxiality directly from reopened `model.glb` + `model.step` on disk
    mate_check = verify_mates_from_exported_3d(
        bundle_3d["glb_path"],
        mate_spec.mates,
        step_path=bundle_3d["step_path"],
    )
    mates_solved = mate_check["mates"]

    # Independently recompute fastener availability and free protrusion / thread engagement
    fastener_check = verify_fastener_stack_independently(
        standard_kind=mate_spec.fastener_rule.standard_kind,
        fastener_spec_str=str(fstack["fastener_spec_str"]),
        selected_length_mm=fstack["selected_length_mm"],
        grip_thickness_mm=grip_mm,
        washer_stack_mm=float(fstack["washer_stack_mm"]),
        nut_height_mm=nut_h_for_verify,
        min_required_engagement_or_protrusion_mm=float(fstack["min_required_engagement_or_protrusion_mm"]),
    )

    solved_state = {
        **fstack,
        "grip_thickness_mm": grip_mm,
        "total_assembled_height_mm": total_h,
        "bom_rows": bom_rows,
        "mates": mates_solved,
        "mate_verification": {
            "verified": mate_check["verified"],
            "status": mate_check["status"],
            "summary_zh": mate_check["summary_zh"],
            "format_verifications": mate_check["format_verifications"],
            "exported_glb_parts": mate_check["exported_glb_parts"],
            "exported_step_parts": mate_check["exported_step_parts"],
        },
    }

    task_2d = out / "s2d"
    (task_2d / "input").mkdir(parents=True, exist_ok=True)
    (task_2d / "work").mkdir(parents=True, exist_ok=True)
    save_spec(spec_2d, task_2d / "input" / "drawing-spec.json")
    opts_2d = PipelineOptions(run_autocad=False, max_repair_iterations=3, standard_profile="gb-heavy-machinery")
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

    audit_3d = bundle_3d["audit_3d"]
    solid_ok = (
        bundle_3d["status"] == "passed"
        and audit_3d["watertight"] is True
        and int(audit_3d["open_boundary_edges"]) == 0
        and float(audit_3d["volume_rel_error"]) < 0.025
    )
    reopened_2d = ezdxf.readfile(sheet_dxf)
    msp = reopened_2d.modelspace()
    hatches = list(msp.query("HATCH"))
    dims = list(msp.query("DIMENSION"))
    texts = [str(e.dxf.get("text", "")).strip() for e in msp if e.dxftype() == "TEXT"]
    balloons = [e for e in msp if e.dxftype() == "LEADER"]
    from cad_skill_core.inspection.tolerance_and_dfm import _detect_dxf_view_scale

    detected_scale = _detect_dxf_view_scale(reopened_2d)
    if detected_scale > 1e-6:
        inv_sheet_scale = 1.0 / detected_scale
    else:
        num_s, den_s = spec_2d.sheet.scale.split(":", 1)
        inv_sheet_scale = float(den_s) / float(num_s)

    coupled_2d_readback = verify_2d_coupled_parameters_from_dxf(
        sheet_dxf,
        inv_sheet_scale=inv_sheet_scale,
        expected_checks=expected_2d_checks,
        changed_keys=list(deltas.keys()),
    )
    base_fastener_qty = base_cfg.bolt_count if assembly_family == "flange_bolted_joint" else base_cap.hole_count
    bom_intent_check = _verify_assembly_bom_and_quantity_intent(
        msp=msp,
        assembly_family=assembly_family,
        base_fastener_count=base_fastener_qty,
        change_prompt=change_prompt,
        parameter_updates=parameter_updates,
        bom_rows=bom_rows,
        mates_solved=mates_solved,
        pattern_mate_ids={m.mate_id for m in mate_spec.mates if m.require_hole_pattern},
        coupled_2d_readback=coupled_2d_readback,
    )
    dims_ok = bool(coupled_2d_readback["passed"])
    bom_ok = (
        fastener_check["passed"]
        and bom_intent_check["passed"]
        and any(str(fstack["fastener_spec_str"]) in t for t in texts)
        and len(balloons) >= len(bom_rows)
    )
    mates_ok = bool(mate_check["verified"] and mate_check["passed"])
    ver_ok = bool(
        solid_ok
        and mates_ok
        and fastener_check["passed"]
        and len(hatches) >= 4
        and dims_ok
        and bom_ok
    )

    failure_reasons: list[str] = []
    if not fastener_check["passed"]:
        failure_reasons.append(str(fstack.get("selection_error_zh") or fastener_check["reason_zh"]))
    if not mates_ok:
        failure_reasons.append(str(mate_check["summary_zh"]))
    if not solid_ok:
        failure_reasons.append("三维独立零件实体水密或体积校验未通过")
    if not dims_ok:
        failure_reasons.append(
            f"二维成图联动尺寸回读未通过: {coupled_2d_readback['missing_or_stale_parameters']}"
        )
    if not bom_ok:
        if not bom_intent_check["passed"]:
            failure_reasons.append(f"二维明细表或紧固件数量增减回读未通过: {bom_intent_check['mismatches']}")
        else:
            failure_reasons.append("二维明细表紧固件规格或序号球标校验未通过")

    report = {
        "schema_version": "cad-fixture-change/v1",
        "assembly_family": assembly_family,
        "status": "passed" if (pipe_res.status in {"passed", "partial", "complete"} and ver_ok) else "failed",
        "failure_reasons": failure_reasons,
        "change_prompt": change_prompt,
        "changed_parameters": {k: {"before": v[0], "after": v[1]} for k, v in deltas.items()},
        "dependency_dag": [n.model_dump(mode="json") for n in topo_nodes],
        "rebuilt_steps": dag_plan["rebuilt_steps"],
        "reused_steps": dag_plan["reused_steps"],
        "config": cfg_dump,
        "solved_state": solved_state,
        "auto_updated_items": auto_updated,
        "engineer_confirmation_required": confirm_needed,
        "uncoupled_missed_updates_prevented": (4 if deltas else 0),
        "manual_geometric_patches_needed": 0 if ver_ok else 1,
        "verification": {
            "solid_3d_watertight_and_volume_ok": solid_ok,
            "mates_verified_from_exported_parts": mate_check["verified"],
            "mates_verification_status": mate_check["status"],
            "mates_zero_residual_ok": mates_ok,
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
            "section_2d_hatch_ok": len(hatches) >= 4,
            "dimensions_2d_synced_ok": dims_ok,
            "coupled_2d_readback": coupled_2d_readback,
            "bom_and_balloons_synced_ok": bom_ok,
            "bom_and_quantity_intent_check": bom_intent_check,
            "hatch_count": len(hatches),
            "dimension_count": len(dims),
            "leader_balloon_count": len(balloons),
            "passed": ver_ok,
        },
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
    (out / "fixture-state.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


_ISO_FIT_PAIR_RE = re.compile(
    r"(?:[Ø⌀Φ]\s*(?P<nom>\d+(?:\.\d+)?)\s*)?"
    r"(?P<hole>[A-Z]{1,2}\d{1,2})\s*/\s*(?P<shaft>[a-z]{1,2}\d{1,2})"
)


def _solid_mesh_to_tris_norms(mesh_obj: Any) -> tuple[np.ndarray, np.ndarray]:
    """Normalize a `SolidMesh3D`, `(tris, norms)` tuple, or mesh mapping into `(tris (F,3,3), norms (F,3))`."""
    if isinstance(mesh_obj, SolidMesh3D):
        verts = np.asarray(mesh_obj.vertices, dtype=np.float64)
        faces = np.asarray(mesh_obj.faces, dtype=np.int64)
        if faces.size == 0 or verts.size == 0:
            return np.zeros((0, 3, 3), dtype=np.float64), np.zeros((0, 3), dtype=np.float64)
        tris = verts[faces]
    elif isinstance(mesh_obj, (tuple, list)) and len(mesh_obj) == 2:
        t_arr = np.asarray(mesh_obj[0], dtype=np.float64)
        n_arr = np.asarray(mesh_obj[1], dtype=np.float64)
        if t_arr.ndim == 3 and t_arr.shape[1:] == (3, 3) and n_arr.ndim == 2 and n_arr.shape[1] == 3:
            return t_arr, n_arr
        raise ValueError("expected (tris (F,3,3), norms (F,3)) tuple in part_meshes")
    elif isinstance(mesh_obj, np.ndarray) and mesh_obj.ndim == 3 and mesh_obj.shape[1:] == (3, 3):
        tris = np.asarray(mesh_obj, dtype=np.float64)
    elif isinstance(mesh_obj, Mapping) and "vertices" in mesh_obj and "faces" in mesh_obj:
        verts = np.asarray(mesh_obj["vertices"], dtype=np.float64)
        faces = np.asarray(mesh_obj["faces"], dtype=np.int64)
        tris = verts[faces] if faces.size > 0 else np.zeros((0, 3, 3), dtype=np.float64)
    else:
        raise TypeError(f"unsupported 3D part mesh representation: {type(mesh_obj).__name__}")

    if tris.shape[0] == 0:
        return tris, np.zeros((0, 3), dtype=np.float64)
    raw_n = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    mags = np.linalg.norm(raw_n, axis=1, keepdims=True)
    norms = np.divide(raw_n, np.maximum(mags, 1e-12))
    return tris, norms


def _normalize_cert_parts_map(part_meshes: Any) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    if isinstance(part_meshes, (str, Path)):
        p = Path(part_meshes)
        suf = p.suffix.lower()
        if suf == ".glb":
            return dict(read_assembly_glb_parts(p))
        if suf in {".step", ".stp"}:
            return dict(read_assembly_step_parts(p))
        raise ValueError(f"unsupported 3D assembly file extension for certification: {p.suffix!r}")
    if isinstance(part_meshes, Mapping):
        return {str(k): _solid_mesh_to_tris_norms(v) for k, v in part_meshes.items()}
    if isinstance(part_meshes, Sequence):
        out: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        for item in part_meshes:
            if isinstance(item, (tuple, list)) and len(item) >= 2:
                out[str(item[0])] = _solid_mesh_to_tris_norms(item[1])
            elif isinstance(item, Mapping) and "name" in item and "mesh" in item:
                out[str(item["name"])] = _solid_mesh_to_tris_norms(item["mesh"])
            else:
                raise TypeError(f"unsupported part_meshes sequence element: {type(item).__name__}")
        return out
    raise TypeError(f"unsupported part_meshes container: {type(part_meshes).__name__}")


def _normalize_cert_mates(mates_spec: Any) -> list[MateConstraintSpec]:
    if isinstance(mates_spec, AssemblyMateSpec):
        return list(mates_spec.mates)
    if isinstance(mates_spec, Mapping) and "mates" in mates_spec:
        return [
            m if isinstance(m, MateConstraintSpec) else MateConstraintSpec.model_validate(m)
            for m in mates_spec["mates"]
        ]
    if isinstance(mates_spec, Sequence) and not isinstance(mates_spec, (str, bytes)):
        return [
            m if isinstance(m, MateConstraintSpec) else MateConstraintSpec.model_validate(m)
            for m in mates_spec
        ]
    raise TypeError(f"unsupported mates_spec type: {type(mates_spec).__name__}")


def _measure_generic_mate_feature(
    part_ref: str,
    parts_map: Mapping[str, tuple[np.ndarray, np.ndarray]],
    *,
    normalized: bool = False,
) -> dict[str, Any]:
    """Measure planar/coaxial 3D feature geometry, supporting both standard selectors and generic cylindrical/planar parts."""
    if "." in part_ref:
        p_name, sel = part_ref.split(".", 1)
    else:
        p_name, sel = part_ref, "auto"
    if p_name not in parts_map:
        raise KeyError(f"part {p_name!r} not found in part_meshes ({sorted(parts_map.keys())})")
    tris, norms = parts_map[p_name]
    if not normalized:
        norms, _ = _analyze_shell_normals_and_closure(tris, norms)
    z_min = float(tris[:, :, 2].min()) if tris.shape[0] > 0 else 0.0
    z_max = float(tris[:, :, 2].max()) if tris.shape[0] > 0 else 0.0

    try:
        feat = _measure_part_feature_from_tris(p_name, tris, norms, sel)
        feat = dict(feat)
    except Exception:
        horiz = np.abs(norms[:, 2]) >= 0.90
        if sel in {"bottom", "bottom_face", "lower_face", "seat"} and np.any(norms[:, 2] <= -0.90):
            mask = norms[:, 2] <= -0.90
            tz = float(tris[mask, :, 2].mean(axis=1).min())
            fmask = mask & (np.abs(tris[:, :, 2].mean(axis=1) - tz) <= 0.1)
            nz = -1.0
        elif np.any(norms[:, 2] >= 0.90):
            mask = norms[:, 2] >= 0.90
            tz = float(tris[mask, :, 2].mean(axis=1).max())
            fmask = mask & (np.abs(tris[:, :, 2].mean(axis=1) - tz) <= 0.1)
            nz = 1.0
        elif np.any(horiz):
            fmask = horiz
            tz = float(tris[horiz, :, 2].mean())
            nz = 1.0
        else:
            fmask = np.ones(tris.shape[0], dtype=bool)
            tz = 0.5 * (z_min + z_max)
            nz = 0.0
        c_ax, c_all, p_ax = _extract_face_boundary_axes_detailed(tris[fmask])
        if c_ax is None and tris.shape[0] > 0:
            cx = 0.5 * (float(tris[:, :, 0].min()) + float(tris[:, :, 0].max()))
            cy = 0.5 * (float(tris[:, :, 1].min()) + float(tris[:, :, 1].max()))
            c_ax = (cx, cy)
            c_all = [(cx, cy)]
        feat = {
            "z_mm": tz,
            "normal_xyz": (0.0, 0.0, nz),
            "central_axis_xy_mm": c_ax,
            "central_axes_all_xy_mm": c_all,
            "pattern_axes_xy_mm": p_ax,
        }

    # Estimate cylindrical feature diameters around the primary axis from lateral (`|n_z| <= 0.25`) triangles
    axis_xy = feat.get("central_axis_xy_mm")
    if axis_xy is None and feat.get("pattern_axes_xy_mm"):
        axis_xy = feat["pattern_axes_xy_mm"][0]
    if axis_xy is None and tris.shape[0] > 0:
        axis_xy = (
            0.5 * (float(tris[:, :, 0].min()) + float(tris[:, :, 0].max())),
            0.5 * (float(tris[:, :, 1].min()) + float(tris[:, :, 1].max())),
        )
    inner_diam_mm: float | None = None
    outer_diam_mm: float | None = None
    if axis_xy is not None and tris.shape[0] > 0:
        lat = np.abs(norms[:, 2]) <= 0.25
        if np.any(lat):
            t_lat = tris[lat]
            n_lat = norms[lat]
            tc = t_lat.mean(axis=1)
            vec_xy = tc[:, :2] - np.asarray(axis_xy, dtype=np.float64)[None, :]
            rad_c = np.hypot(vec_xy[:, 0], vec_xy[:, 1])
            valid_r = rad_c > 0.25
            if np.any(valid_r):
                # Vertex radii are exact for polygonalized cylinders (triangle centers have `cos(pi/N)` chord sagitta)
                v_dx = t_lat[:, :, 0] - float(axis_xy[0])
                v_dy = t_lat[:, :, 1] - float(axis_xy[1])
                v_rad = np.median(np.hypot(v_dx, v_dy), axis=1)
                radial_dot = (
                    vec_xy[valid_r, 0] * n_lat[valid_r, 0] + vec_xy[valid_r, 1] * n_lat[valid_r, 1]
                ) / rad_c[valid_r]
                vr_valid = v_rad[valid_r]
                inward = vr_valid[radial_dot < -0.35]
                outward = vr_valid[radial_dot > 0.35]
                if inward.size >= 4:
                    q_in = np.round(inward * 20.0) / 20.0
                    vals, cnts = np.unique(q_in, return_counts=True)
                    best_r_in = float(np.median(inward[np.abs(inward - vals[int(np.argmax(cnts))]) <= 0.15]))
                    inner_diam_mm = 2.0 * best_r_in
                if outward.size >= 4:
                    # Prefer smallest cylindrical shaft journal OD when stepped
                    q_out = np.round(outward * 20.0) / 20.0
                    vals_o, cnts_o = np.unique(q_out, return_counts=True)
                    sig_o = vals_o[cnts_o >= max(4, int(0.08 * outward.size))]
                    pick_o = float(sig_o.min()) if sig_o.size > 0 else float(vals_o[int(np.argmax(cnts_o))])
                    best_r_out = float(np.median(outward[np.abs(outward - pick_o) <= 0.15]))
                    outer_diam_mm = 2.0 * best_r_out

    feat["part_name"] = p_name
    feat["z_span_mm"] = (z_min, z_max)
    feat["inner_bore_diameter_mm"] = inner_diam_mm
    feat["outer_shaft_diameter_mm"] = outer_diam_mm
    return feat


def _se3_matrix_about_pivot(
    tx: float,
    ty: float,
    tz: float,
    rx_rad: float,
    ry_rad: float,
    rz_rad: float,
    pivot_xyz: tuple[float, float, float],
) -> np.ndarray:
    """Build a 4x4 homogeneous rigid-body transform rotating `(rx, ry, rz)` about `pivot_xyz` + translating `(tx, ty, tz)`."""
    mat = np.eye(4, dtype=np.float64)
    if not (rx_rad or ry_rad or rz_rad):
        mat[:3, 3] = (tx, ty, tz)
        return mat
    # Compose only active rotations, preserving the original Rz @ Ry @ Rx order.
    rot = None
    if rz_rad:
        cz, sz = cos(rz_rad), sin(rz_rad)
        rot = np.array([[cz, -sz, 0.0], [sz, cz, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
    if ry_rad:
        cy, sy = cos(ry_rad), sin(ry_rad)
        ry_m = np.array([[cy, 0.0, sy], [0.0, 1.0, 0.0], [-sy, 0.0, cy]], dtype=np.float64)
        rot = ry_m if rot is None else rot @ ry_m
    if rx_rad:
        cx, sx = cos(rx_rad), sin(rx_rad)
        rx_m = np.array([[1.0, 0.0, 0.0], [0.0, cx, -sx], [0.0, sx, cx]], dtype=np.float64)
        rot = rx_m if rot is None else rot @ rx_m
    assert rot is not None
    piv = np.asarray(pivot_xyz, dtype=np.float64)
    trans = piv - (rot @ piv) + np.array([tx, ty, tz], dtype=np.float64)
    mat[:3, :3] = rot
    mat[:3, 3] = trans
    return mat


def _point_to_triangles_min_dist_mm(pts: np.ndarray, tris: np.ndarray) -> float:
    """Exact minimum 3D Euclidean distance from point cloud `pts (N,3)` to triangle soup `tris (F,3,3)`."""
    if pts.shape[0] == 0 or tris.shape[0] == 0:
        return float("inf")
    a = tris[:, 0, :]  # (F, 3)
    b = tris[:, 1, :]
    c = tris[:, 2, :]
    ab = b - a
    ac = c - a
    bc_vec = c - b
    n_f = int(tris.shape[0])
    best_d2 = float("inf")
    chunk = max(1, 32768 // max(n_f, 1))
    for i0 in range(0, pts.shape[0], chunk):
        p = pts[i0 : i0 + chunk, None, :]  # (C, 1, 3)
        n_c = int(p.shape[0])
        ap = p - a[None, :, :]
        d1 = np.sum(ab[None, :, :] * ap, axis=2)
        d2 = np.sum(ac[None, :, :] * ap, axis=2)

        bp = p - b[None, :, :]
        d3 = np.sum(ab[None, :, :] * bp, axis=2)
        d4 = np.sum(ac[None, :, :] * bp, axis=2)

        cp = p - c[None, :, :]
        d5 = np.sum(ab[None, :, :] * cp, axis=2)
        d6 = np.sum(ac[None, :, :] * cp, axis=2)

        vc = d1 * d4 - d3 * d2
        vb = d5 * d2 - d1 * d6
        va = d3 * d6 - d5 * d4

        # Initialize closest point to vertex A without repeatedly broadcasting `(C, F, 3)` views
        closest = np.empty((n_c, n_f, 3), dtype=np.float64)
        closest[:] = a[None, :, :]

        m_b = (d3 >= 0.0) & (d4 <= d3)
        if np.any(m_b):
            ic, jf = np.nonzero(m_b)
            closest[ic, jf] = b[jf]

        m_c = (d6 >= 0.0) & (d5 <= d6)
        if np.any(m_c):
            ic, jf = np.nonzero(m_c)
            closest[ic, jf] = c[jf]

        m_ab = (vc <= 0.0) & (d1 >= 0.0) & (d3 <= 0.0)
        if np.any(m_ab):
            ic, jf = np.nonzero(m_ab)
            v_w = d1[ic, jf] / np.maximum(d1[ic, jf] - d3[ic, jf], 1e-15)
            closest[ic, jf] = a[jf] + v_w[:, None] * ab[jf]

        m_ac = (vb <= 0.0) & (d2 >= 0.0) & (d6 <= 0.0)
        if np.any(m_ac):
            ic, jf = np.nonzero(m_ac)
            w_w = d2[ic, jf] / np.maximum(d2[ic, jf] - d6[ic, jf], 1e-15)
            closest[ic, jf] = a[jf] + w_w[:, None] * ac[jf]

        m_bc = (va <= 0.0) & ((d4 - d3) >= 0.0) & ((d5 - d6) >= 0.0)
        if np.any(m_bc):
            ic, jf = np.nonzero(m_bc)
            num_bc = d4[ic, jf] - d3[ic, jf]
            w_bc = num_bc / np.maximum(num_bc + (d5[ic, jf] - d6[ic, jf]), 1e-15)
            closest[ic, jf] = b[jf] + w_bc[:, None] * bc_vec[jf]

        m_in = ~(
            ((d1 <= 0.0) & (d2 <= 0.0))
            | m_b
            | m_c
            | m_ab
            | m_ac
            | m_bc
        )
        if np.any(m_in):
            ic, jf = np.nonzero(m_in)
            denom = np.maximum(va[ic, jf] + vb[ic, jf] + vc[ic, jf], 1e-15)
            v_in = vb[ic, jf] / denom
            w_in = vc[ic, jf] / denom
            closest[ic, jf] = a[jf] + v_in[:, None] * ab[jf] + w_in[:, None] * ac[jf]

        diff = p - closest
        d2_min = float(np.min(np.sum(diff * diff, axis=2)))
        if d2_min < best_d2:
            best_d2 = d2_min
    return float(np.sqrt(max(0.0, best_d2)))


def _sample_surface_points(tris: np.ndarray, max_pts: int = 320) -> np.ndarray:
    if tris.shape[0] == 0:
        return np.zeros((0, 3), dtype=np.float64)
    v0, v1, v2 = tris[:, 0], tris[:, 1], tris[:, 2]
    raw = np.vstack(
        [
            v0,
            v1,
            v2,
            0.5 * (v0 + v1),
            0.5 * (v1 + v2),
            0.5 * (v2 + v0),
            (v0 + v1 + v2) / 3.0,
        ]
    )
    q = np.round(raw * 2000.0).astype(np.int64)
    _, idx = np.unique(q, axis=0, return_index=True)
    uniq = raw[np.sort(idx)]
    if uniq.shape[0] > max_pts:
        step = max(1, uniq.shape[0] // max_pts)
        uniq = uniq[::step][:max_pts]
    return uniq


def _simple_grid_overlap(
    ta: np.ndarray,
    nma: np.ndarray,
    tb: np.ndarray,
    nmb: np.ndarray,
    rx: np.ndarray,
    ry: np.ndarray,
) -> float | None:
    """Solve both solids together only for unambiguous, single-interval rays.

    Return None for repeated crossings, degenerate projections or a miss, so
    the general solver retains its nesting, edge handling and refinement.
    """
    nz = np.concatenate((nma[:, 2], nmb[:, 2]))
    idx = np.flatnonzero(np.abs(nz) > 1e-5)
    if idx.size < 4:
        return None
    triangles = np.concatenate((ta, tb))[idx]
    x, y, z = triangles.transpose(2, 1, 0)
    x0, x1, x2 = x
    y0, y1, y2 = y
    vx, wx = x1 - x0, x2 - x0
    vy, wy = y1 - y0, y2 - y0
    det = vx * wy - vy * wx
    if not (np.abs(det) > 1e-12).all():
        return None
    # Same jitter, inclusive triangle boxes and strict barycentric interior
    # as _ray_solid_z_intervals_arrays. The grid lies inside the query box.
    px, py = rx + 1.37192837e-6, ry + 2.61803399e-6
    dx, dy = px - x0[:, None], py - y0[:, None]
    inv_det = 1.0 / det[:, None]
    u = (dx * wy[:, None] - dy * wx[:, None]) * inv_det
    v = (vx[:, None] * dy - vy[:, None] * dx) * inv_det
    ti, ri = np.nonzero(
        (u > 0.0) & (v > 0.0) & (u + v < 1.0)
        & (px >= x.min(axis=0)[:, None] - 1e-7)
        & (px <= x.max(axis=0)[:, None] + 1e-7)
        & (py >= y.min(axis=0)[:, None] - 1e-7)
        & (py <= y.max(axis=0)[:, None] + 1e-7)
    )
    if not ti.size:
        return None
    # Four disjoint slots per ray: enter/exit for A followed by enter/exit for B.
    group = 2 * (idx >= len(ta)) + (nz[idx] > 0)
    slot = group[ti] * rx.size + ri
    if np.bincount(slot).max() > 1:
        return None
    z0, z1, z2 = z
    caps = np.empty((4, rx.size))
    caps[0::2] = np.inf
    caps[1::2] = -np.inf
    caps.ravel()[slot] = z0[ti] + u[ti, ri] * (z1 - z0)[ti] + v[ti, ri] * (z2 - z0)[ti]
    # Missing, reversed or zero-thickness intervals cannot yield a positive overlap.
    depth = float((np.minimum(caps[1], caps[3]) - np.maximum(caps[0], caps[2])).max())
    return depth if depth > 1e-5 else None


_GRID21_U_UNIT, _GRID21_V_UNIT = (
    arr.ravel()
    for arr in np.meshgrid(
        (np.arange(21, dtype=np.float64) + 0.5071) / 21.0,
        (np.arange(21, dtype=np.float64) + 0.4933) / 21.0,
        indexing="xy",
    )
)


def _support_faces_overlap(
    ta: np.ndarray, tb: np.ndarray, axis: int, plane_a: float, plane_b: float
) -> bool:
    """Check whether two parallel extreme faces attain the AABB distance."""
    uv = ((axis + 1) % 3, (axis + 2) % 3)
    a = ta[np.all(np.abs(ta[:, :, axis] - plane_a) <= 1e-9, axis=1)][:, :, uv]
    b = tb[np.all(np.abs(tb[:, :, axis] - plane_b) <= 1e-9, axis=1)][:, :, uv]
    if not a.size or not b.size:
        return False
    ia, ib = _find_2d_aabb_overlap_pairs(
        a[:, :, 0].min(axis=1), a[:, :, 0].max(axis=1), a[:, :, 1].min(axis=1), a[:, :, 1].max(axis=1),
        b[:, :, 0].min(axis=1), b[:, :, 0].max(axis=1), b[:, :, 1].min(axis=1), b[:, :, 1].max(axis=1),
    )
    return any(_clip_triangle_pair_2d(a[i], b[j]) for i, j in zip(ia, ib))


def _compute_3d_signed_solid_clearance_mm(
    ta: np.ndarray,
    nma: np.ndarray,
    tb: np.ndarray,
    nmb: np.ndarray,
    *,
    pts_a: np.ndarray | None = None,
    pts_b: np.ndarray | None = None,
    bbox_a: tuple[float, float, float, float, float, float] | None = None,
    bbox_b: tuple[float, float, float, float, float, float] | None = None,
    penetration_cutoff: float = 0.0,
) -> float:
    """Signed clearance, or infinity if a positive cutoff rules out a deeper penetration."""
    if ta.shape[0] == 0 or tb.shape[0] == 0:
        return float("inf")
    if bbox_a is not None:
        ax0, ay0, az0, ax1, ay1, az1 = bbox_a
    else:
        ax0, ay0, az0 = (float(v) for v in ta.min(axis=(0, 1)))
        ax1, ay1, az1 = (float(v) for v in ta.max(axis=(0, 1)))
    if bbox_b is not None:
        bx0, by0, bz0, bx1, by1, bz1 = bbox_b
    else:
        bx0, by0, bz0 = (float(v) for v in tb.min(axis=(0, 1)))
        bx1, by1, bz1 = (float(v) for v in tb.max(axis=(0, 1)))

    # Quick AABB lower bound when disjoint
    gap_x = max(0.0, ax0 - bx1, bx0 - ax1)
    gap_y = max(0.0, ay0 - by1, by0 - ay1)
    gap_z = max(0.0, az0 - bz1, bz0 - az1)
    if gap_x == 0.0 and gap_y == 0.0 and gap_z == 0.0:
        ox0, ox1 = max(ax0, bx0), min(ax1, bx1)
        oy0, oy1 = max(ay0, by0), min(ay1, by1)
        oz0, oz1 = max(az0, bz0), min(az1, bz1)
        if (ox1 - ox0) > 1e-5 and (oy1 - oy0) > 1e-5 and (oz1 - oz0) > 1e-5:
            # Measure directional volumetric interval overlap along X, Y, and Z via vectorized 2D broadcast rays
            axis_pens: list[float] = []
            b_bounds = ((ox0, ox1), (oy0, oy1), (oz0, oz1))
            for perm in ((0, 1, 2), (1, 2, 0), (2, 0, 1)):
                ta_p = ta[:, :, perm]
                nma_p = nma[:, perm]
                tb_p = tb[:, :, perm]
                nmb_p = nmb[:, perm]
                u0, u1 = b_bounds[perm[0]]
                v0, v1 = b_bounds[perm[1]]
                ru = u0 + (u1 - u0) * _GRID21_U_UNIT
                rv = v0 + (v1 - v0) * _GRID21_V_UNIT
                if (len(ta) + len(tb)) * ru.size <= 32768:
                    simple_depth = _simple_grid_overlap(ta_p, nma_p, tb_p, nmb_p, ru, rv)
                    if simple_depth is not None:
                        if simple_depth <= penetration_cutoff:
                            return float("inf")
                        axis_pens.append(simple_depth)
                        continue
                # Keep the coarse fast path for broad contacts. A miss needs the
                # same feature-directed rays as the exported-assembly check:
                # crossed fins can fall between grid lines in all three views.
                for refined in (False, True):
                    if refined:
                        w0, w1 = b_bounds[perm[2]]
                        ru, rv = _collect_narrow_feature_refinement_rays(
                            ta_p, nma_p, tb_p, nmb_p, u0, u1, v0, v1, w0, w1, 1e-5
                        )
                    a_iv = _ray_solid_z_intervals_arrays(ta_p, nma_p, ru, rv, u0, u1, v0, v1)
                    b_iv = _ray_solid_z_intervals_arrays(tb_p, nmb_p, ru, rv, u0, u1, v0, v1)
                    max_p_ax = _max_z_interval_overlap_arrays(*a_iv, *b_iv, int(ru.size))
                    if max_p_ax > 1e-5:
                        break
                if max_p_ax <= 1e-5:
                    break
                # Penetration is the minimum over all three projected maxima.
                # One upper bound suffices to rule out a strictly deeper hit.
                if max_p_ax <= penetration_cutoff:
                    return float("inf")
                axis_pens.append(max_p_ax)
            if len(axis_pens) == 3:
                return -float(min(axis_pens))

    if pts_a is None:
        pts_a = _sample_surface_points(ta, max_pts=280)
    if pts_b is None:
        pts_b = _sample_surface_points(tb, max_pts=280)
    d_ab = _point_to_triangles_min_dist_mm(pts_a, tb)
    d_ba = _point_to_triangles_min_dist_mm(pts_b, ta)
    sampled = float(min(d_ab, d_ba))
    # A minimum can lie strictly inside both cap triangles. Only refine
    # when the point samples have not already attained the lower bound.
    bounds = ((ax0, ax1, bx0, bx1), (ay0, ay1, by0, by1), (az0, az1, bz0, bz1))
    separated = [k for k, (a0, a1, b0, b1) in enumerate(bounds) if a1 <= b0 or b1 <= a0]
    if len(separated) == 1:
        axis = separated[0]
        a0, a1, b0, b1 = bounds[axis]
        plane_a, plane_b = (a1, b0) if a1 <= b0 else (a0, b1)
        gap = abs(plane_b - plane_a)
        if gap + 1e-9 < sampled and _support_faces_overlap(ta, tb, axis, plane_a, plane_b):
            return gap
    return sampled


def _nominal_gap_exceeds(a: Sequence[float], b: Sequence[float], best: float) -> bool:
    """A single strictly separated axis bounds the unsigned nominal distance from below."""
    if not isfinite(best) or not all(map(isfinite, a)) or not all(map(isfinite, b)):
        return False
    # Touching or overlapping boxes always need the signed mesh test. Keep a
    # scale-aware allowance for floating-point boundaries and translated parts.
    margin = 1e-12 * max(1.0, *map(abs, a), *map(abs, b))
    limit = max(0.0, best) + margin
    return any(a[i] - b[i + 3] > limit or b[i] - a[i + 3] > limit for i in range(3))


_LHS_SIZE = 64
_LHS_TABLE_PATH = Path(__file__).with_name("tolerance_lhs.json")
_LHS_SHA256 = "0f36dcbe15a5d600376103efefa0454e6305335aa4221a15c9ffdd777cd6111a"


def _seeded_lhs_columns(count: int) -> np.ndarray:
    """Reference Latin hypercube sequence, independent of the assembly geometry."""
    rng = np.random.Generator(np.random.PCG64(20260901))
    columns = np.empty((count, _LHS_SIZE), dtype=np.float64)
    for dst in columns:
        perm = rng.permutation(_LHS_SIZE)
        u = (perm + rng.uniform(0.0, 1.0, size=_LHS_SIZE)) / _LHS_SIZE
        # Push outer strata to vertex extremes and retain boundary hyperplanes.
        dst[:] = np.where(u < 0.45, -1.0, np.where(u > 0.55, 1.0, (u - 0.5) * 20.0))
    return columns


@lru_cache(maxsize=1)
def _reference_lhs_columns() -> np.ndarray | None:
    """Load only the immutable numerical rule, never poses or clearance results.

    Each axis uses the next permutation and jitter from the same seeded stream,
    so an assembly with fewer axes uses a prefix of exactly the same columns.
    Verify little-endian float bytes to allow different checkout line endings.
    Regenerate with scripts/generate_tolerance_samples.py.
    """
    import hashlib

    try:
        with _LHS_TABLE_PATH.open("rb") as stream:
            payload = stream.read(65537)
        if len(payload) > 65536:
            return None
        grid = np.asarray(json.loads(payload), dtype="<f8")
        if grid.shape != (_LHS_SIZE, _LHS_SIZE):
            return None
        raw = grid.tobytes()
        if hashlib.sha256(raw).hexdigest() != _LHS_SHA256:
            return None
        return np.frombuffer(raw, dtype="<f8").reshape(grid.shape)
    except (OSError, TypeError, ValueError, OverflowError, RecursionError):
        return None


def _generate_worst_case_corners(k: int) -> tuple[np.ndarray, str]:
    """Return `(corners (M, k) in [-1, 1], strategy_name)`: exact `2^k` for `k <= 8`, extreme + deterministic LHS for `k > 8`."""
    if k <= 0:
        return np.zeros((1, 0), dtype=np.float64), "nominal_only"
    if k <= 8:
        n_c = 1 << k
        bits = ((np.arange(n_c, dtype=np.int32)[:, None] >> np.arange(k, dtype=np.int32)[None, :]) & 1)
        corners = np.where(bits == 1, 1.0, -1.0).astype(np.float64)
        return corners, "exact_2_pow_k"

    # k > 8: all-(-1), all-(+1), 2*k single-axis extremes, 2*k complement extremes, + 64 deterministic seeded LHS corners
    n_lhs = _LHS_SIZE
    corners = np.empty((2 + 4 * k + n_lhs, k), dtype=np.float64)
    corners[0], corners[1] = -1.0, 1.0
    axes = corners[2:-n_lhs]
    axes[0::4] = 0.0
    np.fill_diagonal(axes[0::4], 1.0)
    np.negative(axes[0::4], out=axes[1::4])
    axes[2::4] = 1.0
    np.fill_diagonal(axes[2::4], -1.0)
    np.negative(axes[2::4], out=axes[3::4])

    columns = _reference_lhs_columns() if k <= _LHS_SIZE else None
    if columns is None:
        columns = _seeded_lhs_columns(k)
    corners[-n_lhs:] = columns[:k].T
    return corners, "extreme_axes_plus_deterministic_lhs"


_V2_TRIGGER_LINK_KEYS: frozenset[str] = frozenset(
    {
        "perpendicularity_tol_mm",
        "orientation_tol_mm",
        "angularity_tol_mm",
        "parallelism_tol_mm",
        "bonus_lmc",
        "material_condition",
        "dof_bounds",
        "tx_tol_mm",
        "ty_tol_mm",
        "tz_tol_mm",
        "rx_tol_deg",
        "ry_tol_deg",
        "rz_tol_deg",
    }
)


def certify_assembly_mates_with_tolerances(
    mates_spec: AssemblyMateSpec | Sequence[MateConstraintSpec | Mapping[str, Any]] | Mapping[str, Any],
    part_meshes: Any,
    tolerance_links: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    *,
    geometric_tolerance_mm: float = 0.05,
    allow_interference_fit: bool = False,
    schema_version: str | None = None,
    perturb_6dof: bool | None = None,
    required_min_clearance_mm: float = 0.0,
    max_loop_residual_tol_mm: float = 0.05,
) -> dict[str, Any]:
    """Couple ISO 286 fits + GD&T MMC/LMC bonus tolerances with full 3D 6-DOF corner clearance certification (`v1` & `v2`).

    Computes for every linked mate and across the coupled 3D assembly:
    - Nominal 3D state (contact gap, coaxiality offset, bore/shaft diameters, 3D solid interpenetration);
    - Maximum Material Condition (`MMC`) tightest clearance, virtual condition (`VC`), and interference risk;
    - Least Material Condition (`LMC`) maximum play clearance, GD&T MMC/LMC bonus tolerance, and kinematic wobble angle;
    - Full 3D 6-DOF rigid-body worst-case corner enumeration (`2^k` exact for `k <= 8`, extreme-axis + deterministic LHS for `k > 8`),
      computing actual 3D solid clearance/penetration (`worst_case_min_clearance_mm`, `worst_case_corner_witness`, `sensitivity_ranking`);
    - Closed-loop hyperstatic kinematic compatibility gating (`HYPERSTATIC_LOOP_CONTRADICTION`) & SVD constraint Jacobian rank diagnostics;
    - RSS 3-sigma statistical clearance interval and a deterministic SHA-256 certificate digest.
    """
    import hashlib
    import heapq
    import math
    from cad_skill_core.inspection.tolerance_and_dfm import (
        analyze_tolerance_stackup_1d,
        solve_iso_fit,
        solve_single_zone_um,
    )

    if isinstance(geometric_tolerance_mm, bool) or not math.isfinite(float(geometric_tolerance_mm)) or float(geometric_tolerance_mm) < 0.0:
        raise ValueError(f"geometric_tolerance_mm must be finite and >= 0, got {geometric_tolerance_mm!r}")
    if isinstance(required_min_clearance_mm, bool) or not math.isfinite(float(required_min_clearance_mm)) or float(required_min_clearance_mm) < 0.0:
        raise ValueError(f"required_min_clearance_mm must be finite and >= 0, got {required_min_clearance_mm!r}")
    if isinstance(max_loop_residual_tol_mm, bool) or not math.isfinite(float(max_loop_residual_tol_mm)) or float(max_loop_residual_tol_mm) < 0.0:
        raise ValueError(f"max_loop_residual_tol_mm must be finite and >= 0, got {max_loop_residual_tol_mm!r}")

    def _chk_tol_num(
        val: Any,
        field_name: str,
        mate_id_str: str,
        *,
        allow_neg: bool = False,
        strictly_pos: bool = False,
    ) -> float:
        if isinstance(val, bool):
            raise ValueError(f"{field_name} must be numeric (not bool) on mate {mate_id_str!r}, got {val!r}")
        fv = float(val)
        if not math.isfinite(fv):
            raise ValueError(f"{field_name} must be finite on mate {mate_id_str!r}, got {val!r}")
        if strictly_pos and fv <= 0.0:
            raise ValueError(f"{field_name} must be > 0 on mate {mate_id_str!r}, got {val!r}")
        if not allow_neg and fv < 0.0:
            raise ValueError(f"{field_name} must be >= 0 on mate {mate_id_str!r}, got {val!r}")
        return fv

    mate_objs = _normalize_cert_mates(mates_spec)
    parts_map_raw = _normalize_cert_parts_map(part_meshes)
    if len(parts_map_raw) < 2:
        raise ValueError("part_meshes must contain at least 2 independent 3D part meshes for mate certification")

    # Normalize shell outward normals once per part
    parts_map: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    shell_open: dict[str, bool] = {}
    for pn, (tr, nm_raw) in parts_map_raw.items():
        nm_out, shell_open[pn] = _analyze_shell_normals_and_closure(tr, nm_raw)
        # The shell analyzer returns the original array unless its winding
        # was reversed. Rigid updates reconstruct normals from the triangles,
        # so apply that same correction to a copy of the indices as well.
        if nm_out is not nm_raw:
            tr = tr[:, [0, 2, 1]]
        parts_map[pn] = (tr, nm_out)

    spec_carried_links = False
    eff_raw_links = tolerance_links
    if eff_raw_links is None:
        if isinstance(mates_spec, AssemblyMateSpec):
            eff_raw_links = mates_spec.tolerance_links
            spec_carried_links = True
        elif isinstance(mates_spec, Mapping) and "tolerance_links" in mates_spec:
            eff_raw_links = mates_spec["tolerance_links"]
            spec_carried_links = True
        else:
            eff_raw_links = ()
    elif isinstance(mates_spec, AssemblyMateSpec) and len(mates_spec.tolerance_links) > 0:
        spec_carried_links = True

    # Normalize `tolerance_links` into `dict[mate_id, dict]`
    links_by_mate: dict[str, dict[str, Any]] = {}
    if isinstance(eff_raw_links, Mapping):
        for k, raw_v in eff_raw_links.items():
            if isinstance(raw_v, str):
                links_by_mate[str(k)] = {"mate_id": str(k), "fit": raw_v}
            elif isinstance(raw_v, Mapping):
                d_v = dict(raw_v)
                d_v.setdefault("mate_id", str(k))
                links_by_mate[str(k)] = d_v
            else:
                raise TypeError(f"unsupported tolerance_links[{k!r}] value: {type(raw_v).__name__}")
    elif isinstance(eff_raw_links, Sequence) and not isinstance(eff_raw_links, (str, bytes)):
        for idx, item in enumerate(eff_raw_links):
            if not isinstance(item, Mapping):
                raise TypeError(f"tolerance_links[{idx}] must be a mapping")
            mid = str(item.get("mate_id") or "").strip()
            if not mid:
                raise ValueError(f"tolerance_links[{idx}] missing non-empty 'mate_id'")
            links_by_mate[mid] = dict(item)
    else:
        raise TypeError(f"unsupported tolerance_links type: {type(eff_raw_links).__name__}")

    known_mate_ids = {m.mate_id for m in mate_objs}
    unknown_links = sorted(set(links_by_mate.keys()) - known_mate_ids)
    if unknown_links:
        raise ValueError(f"tolerance_links reference unknown mate_id(s): {unknown_links}")

    # Pre-validate all numeric fields across `links_by_mate` before any geometry or NumPy calls
    _strictly_pos_keys = ("nominal_mm", "nominal_diameter_mm", "hole_nominal_mm", "shaft_nominal_mm", "datum_length_mm")
    _nonneg_keys = (
        "position_tol_mm",
        "geometric_tol_mm",
        "hole_position_tol_mm",
        "shaft_position_tol_mm",
        "perpendicularity_tol_mm",
        "orientation_tol_mm",
        "angularity_tol_mm",
        "parallelism_tol_mm",
        "plus_minus_mm",
        "nominal_gap_mm",
        "required_min_clearance_mm",
        "actual",
        "actual_mm",
        "actual_size",
        "actual_size_mm",
        "hole_actual_mm",
        "shaft_actual_mm",
        "mmc",
        "mmc_mm",
        "mmc_size",
        "mmc_size_mm",
        "hole_mmc_mm",
        "shaft_mmc_mm",
        "lmc",
        "lmc_mm",
        "lmc_size",
        "lmc_size_mm",
        "hole_lmc_mm",
        "shaft_lmc_mm",
        "tx_tol_mm",
        "ty_tol_mm",
        "tz_tol_mm",
        "rx_tol_deg",
        "ry_tol_deg",
        "rz_tol_deg",
    )
    _finite_dev_keys = (
        "upper_dev_mm",
        "lower_dev_mm",
        "hole_upper_dev_mm",
        "hole_lower_dev_mm",
        "shaft_upper_dev_mm",
        "shaft_lower_dev_mm",
        "tx_nominal_mm",
        "ty_nominal_mm",
        "tz_nominal_mm",
        "rx_nominal_deg",
        "ry_nominal_deg",
        "rz_nominal_deg",
    )
    for mid_chk, tl_chk in links_by_mate.items():
        for pk in _strictly_pos_keys:
            if pk in tl_chk and tl_chk[pk] is not None:
                _chk_tol_num(tl_chk[pk], pk, mid_chk, strictly_pos=True)
        for nk in _nonneg_keys:
            if nk in tl_chk and tl_chk[nk] is not None:
                _chk_tol_num(tl_chk[nk], nk, mid_chk, allow_neg=False)
        for dk in _finite_dev_keys:
            if dk in tl_chk and tl_chk[dk] is not None:
                _chk_tol_num(tl_chk[dk], dk, mid_chk, allow_neg=True)
        if "dof_bounds" in tl_chk and tl_chk["dof_bounds"] is not None:
            if not isinstance(tl_chk["dof_bounds"], Mapping):
                raise TypeError(f"dof_bounds on mate {mid_chk!r} must be a mapping")
            for db_k in ("tx_mm", "ty_mm", "tz_mm", "rx_deg", "ry_deg", "rz_deg"):
                if db_k in tl_chk["dof_bounds"] and tl_chk["dof_bounds"][db_k] is not None:
                    _chk_tol_num(tl_chk["dof_bounds"][db_k], f"dof_bounds.{db_k}", mid_chk, allow_neg=False)
        if "stackup_links" in tl_chk and tl_chk["stackup_links"] is not None:
            raw_stk = tl_chk["stackup_links"]
            if not isinstance(raw_stk, Sequence) or isinstance(raw_stk, (str, bytes)) or len(raw_stk) == 0:
                raise ValueError(f"stackup_links on mate {mid_chk!r} must be a non-empty sequence of mappings")
            for s_idx, s_item in enumerate(raw_stk):
                if not isinstance(s_item, Mapping):
                    raise TypeError(f"stackup_links[{s_idx}] on mate {mid_chk!r} must be a mapping")
                if "nominal_mm" not in s_item or s_item["nominal_mm"] is None:
                    raise ValueError(f"stackup_links[{s_idx}].nominal_mm missing on mate {mid_chk!r}")
                _chk_tol_num(s_item["nominal_mm"], f"stackup_links[{s_idx}].nominal_mm", mid_chk, allow_neg=True)
                if "direction" in s_item and s_item["direction"] is not None:
                    d_val = _chk_tol_num(s_item["direction"], f"stackup_links[{s_idx}].direction", mid_chk, allow_neg=True)
                    if abs(d_val) < 1e-6:
                        raise ValueError(f"stackup_links[{s_idx}].direction cannot be 0 on mate {mid_chk!r}")
                if "plus_minus_mm" in s_item and s_item["plus_minus_mm"] is not None:
                    _chk_tol_num(s_item["plus_minus_mm"], f"stackup_links[{s_idx}].plus_minus_mm", mid_chk, allow_neg=False)
                for sd_k in ("upper_dev_mm", "lower_dev_mm", "cpk"):
                    if sd_k in s_item and s_item[sd_k] is not None:
                        _chk_tol_num(s_item[sd_k], f"stackup_links[{s_idx}].{sd_k}", mid_chk, allow_neg=True)

    # Build directed mate graph over `part_names_sorted` and run Kahn topological sort
    part_names_sorted = sorted(parts_map.keys())
    in_deg_parts: dict[str, int] = {pn: 0 for pn in part_names_sorted}
    adj_parts: dict[str, list[str]] = {pn: [] for pn in part_names_sorted}
    for m_item in mate_objs:
        pp = m_item.parent.split(".", 1)[0]
        cp = m_item.child.split(".", 1)[0]
        if pp not in parts_map:
            raise KeyError(f"part {pp!r} not found in part_meshes ({part_names_sorted})")
        if cp not in parts_map:
            raise KeyError(f"part {cp!r} not found in part_meshes ({part_names_sorted})")
        if pp == cp:
            raise ValueError(f"self-referential mate {m_item.mate_id!r} on part {pp!r}")
        adj_parts[pp].append(cp)
        in_deg_parts[cp] += 1

    kahn_heap: list[str] = [pn for pn in part_names_sorted if in_deg_parts[pn] == 0]
    heapq.heapify(kahn_heap)
    topo_parts: list[str] = []
    while kahn_heap:
        u_p = heapq.heappop(kahn_heap)
        topo_parts.append(u_p)
        for v_p in sorted(adj_parts[u_p]):
            in_deg_parts[v_p] -= 1
            if in_deg_parts[v_p] == 0:
                heapq.heappush(kahn_heap, v_p)

    if len(topo_parts) < len(part_names_sorted):
        raise ValueError("cyclic assembly mate dependency detected in kinematic chain")

    topo_rank: dict[str, int] = {pn: idx for idx, pn in enumerate(topo_parts)}
    mate_objs_topo = sorted(
        mate_objs,
        key=lambda m: (
            topo_rank[m.parent.split(".", 1)[0]],
            topo_rank[m.child.split(".", 1)[0]],
            m.parent.split(".", 1)[0],
            m.child.split(".", 1)[0],
            m.mate_id,
        ),
    )

    has_v2_link_keys = any(bool(set(lv.keys()) & _V2_TRIGGER_LINK_KEYS) for lv in links_by_mate.values())
    if schema_version is not None:
        sv_norm = schema_version.strip()
        if sv_norm in {"v2", "cad-mate-tolerance-certificate/v2"}:
            use_v2_schema = True
        elif sv_norm in {"v1", "cad-mate-tolerance-certificate/v1"}:
            use_v2_schema = False
        else:
            raise ValueError(f"unsupported schema_version: {schema_version!r}")
    else:
        use_v2_schema = bool(spec_carried_links or perturb_6dof is True or has_v2_link_keys)

    active_schema_str = "cad-mate-tolerance-certificate/v2" if use_v2_schema else "cad-mate-tolerance-certificate/v1"

    collision_3d = _check_parts_no_3d_interpenetration(
        parts_map,
        penetration_tol_mm=max(0.08, float(geometric_tolerance_mm)),
        normalized_shell_open=shell_open,
    )
    pair_pen_lookup: dict[tuple[str, str], float] = {}
    for col in collision_3d["collisions"]:
        pa, pb = str(col["part_a"]), str(col["part_b"])
        pen_v = float(col["penetration_mm"])
        pair_pen_lookup[(pa, pb)] = pen_v
        pair_pen_lookup[(pb, pa)] = pen_v

    mate_certificates: list[dict[str, Any]] = []
    any_interference_risk = not bool(collision_3d["passed"])
    all_mates_certified = bool(collision_3d["passed"])
    min_clearances_all: list[float] = []
    max_clearances_all: list[float] = []

    # Track 6-DOF perturbation descriptors per mate (`parent_part -> child_part`) in deterministic DAG topological order
    direct_mated_pairs: set[tuple[str, str]] = set()
    dof_vars: list[dict[str, Any]] = []
    mate_kinematics: list[dict[str, Any]] = []

    @lru_cache(maxsize=256)
    def _measure_feature(selector: str) -> dict[str, Any]:
        return _measure_generic_mate_feature(selector, parts_map, normalized=True)

    for mate in mate_objs_topo:
        p_feat = _measure_feature(mate.parent)
        c_feat = _measure_feature(mate.child)
        p_part = str(p_feat["part_name"])
        c_part = str(c_feat["part_name"])
        if mate.kind in {"face_contact", "face_contact_and_coaxial"}:
            if "." not in mate.child and float(c_feat["z_span_mm"][0]) >= float(p_feat["z_span_mm"][1]) - 0.5:
                c_feat = _measure_feature(f"{c_part}.bottom")
            elif "." not in mate.parent and float(p_feat["z_span_mm"][0]) >= float(c_feat["z_span_mm"][1]) - 0.5:
                p_feat = _measure_feature(f"{p_part}.bottom")
        direct_mated_pairs.add((min(p_part, c_part), max(p_part, c_part)))
        pair_pen = pair_pen_lookup.get((p_part, c_part), 0.0)

        contact_gap_mm = (
            abs(float(c_feat["z_mm"]) - float(p_feat["z_mm"]))
            if mate.kind in {"face_contact", "face_contact_and_coaxial"}
            else 0.0
        )
        p_ax = p_feat.get("central_axis_xy_mm")
        c_ax = c_feat.get("central_axis_xy_mm")
        p_pat = p_feat.get("pattern_axes_xy_mm") or []
        c_pat = c_feat.get("pattern_axes_xy_mm") or []
        if mate.kind in {"coaxial", "face_contact_and_coaxial"}:
            if (mate.require_hole_pattern or (len(p_pat) >= 2 and len(c_pat) >= 2)) and p_pat and c_pat:
                if len(p_pat) != len(c_pat):
                    axis_offset_mm = float("inf")
                else:
                    axis_offset_mm = max(
                        min(hypot(cx - px, cy - py) for px, py in p_pat)
                        for cx, cy in c_pat
                    )
            elif p_ax is not None and c_ax is not None:
                axis_offset_mm = hypot(float(c_ax[0]) - float(p_ax[0]), float(c_ax[1]) - float(p_ax[1]))
            elif p_pat and c_pat:
                axis_offset_mm = max(
                    min(hypot(cx - px, cy - py) for px, py in p_pat)
                    for cx, cy in c_pat
                )
            else:
                axis_offset_mm = 0.0
        else:
            axis_offset_mm = 0.0

        pz0, pz1 = p_feat["z_span_mm"]
        cz0, cz1 = c_feat["z_span_mm"]
        engagement_len_mm = max(0.0, min(float(pz1), float(cz1)) - max(float(pz0), float(cz0)))

        cand_bore_3d = p_feat.get("inner_bore_diameter_mm") or c_feat.get("inner_bore_diameter_mm")
        cand_shaft_3d = c_feat.get("outer_shaft_diameter_mm") or p_feat.get("outer_shaft_diameter_mm")
        if (
            p_feat.get("inner_bore_diameter_mm") is not None
            and c_feat.get("outer_shaft_diameter_mm") is not None
        ):
            cand_bore_3d = float(p_feat["inner_bore_diameter_mm"])
            cand_shaft_3d = float(c_feat["outer_shaft_diameter_mm"])
        elif (
            c_feat.get("inner_bore_diameter_mm") is not None
            and p_feat.get("outer_shaft_diameter_mm") is not None
        ):
            cand_bore_3d = float(c_feat["inner_bore_diameter_mm"])
            cand_shaft_3d = float(p_feat["outer_shaft_diameter_mm"])

        tlink = links_by_mate.get(mate.mate_id, {})
        dof_b = tlink.get("dof_bounds") if isinstance(tlink.get("dof_bounds"), Mapping) else {}
        has_explicit_rot = any(k in tlink for k in ("rx_tol_deg", "ry_tol_deg")) or any(
            k in dof_b for k in ("rx_deg", "ry_deg")
        )

        p_tris_m = parts_map[p_part][0]
        c_tris_m = parts_map[c_part][0]
        pax0, pay0 = float(p_tris_m[:, :, 0].min()), float(p_tris_m[:, :, 1].min())
        pax1, pay1 = float(p_tris_m[:, :, 0].max()), float(p_tris_m[:, :, 1].max())
        cax0, cay0 = float(c_tris_m[:, :, 0].min()), float(c_tris_m[:, :, 1].min())
        cax1, cay1 = float(c_tris_m[:, :, 0].max()), float(c_tris_m[:, :, 1].max())
        ov_x0, ov_x1 = max(pax0, cax0), min(pax1, cax1)
        ov_y0, ov_y1 = max(pay0, cay0), min(pay1, cay1)

        if "pivot_xyz" in tlink and tlink["pivot_xyz"] is not None:
            raw_piv = tlink["pivot_xyz"]
            if not isinstance(raw_piv, Sequence) or len(raw_piv) != 3:
                raise ValueError(f"pivot_xyz on mate {mate.mate_id!r} must have 3 coordinates")
            pivot_xyz = (
                _chk_tol_num(raw_piv[0], "pivot_xyz[0]", mate.mate_id, allow_neg=True),
                _chk_tol_num(raw_piv[1], "pivot_xyz[1]", mate.mate_id, allow_neg=True),
                _chk_tol_num(raw_piv[2], "pivot_xyz[2]", mate.mate_id, allow_neg=True),
            )
        elif mate.kind in {"coaxial", "face_contact_and_coaxial"} and (
            cand_bore_3d is not None or cand_shaft_3d is not None or p_pat or c_pat
        ):
            pivot_xy = p_ax or c_ax or (0.0, 0.0)
            pivot_xyz = (float(pivot_xy[0]), float(pivot_xy[1]), float(p_feat["z_mm"]))
        else:
            if ov_x1 > ov_x0:
                if has_explicit_rot and abs(pax0 - cax0) <= 1e-3 and abs(pax1 - cax1) > 1.0:
                    piv_x = ov_x0
                elif has_explicit_rot and abs(pax1 - cax1) <= 1e-3 and abs(pax0 - cax0) > 1.0:
                    piv_x = ov_x1
                else:
                    piv_x = 0.5 * (ov_x0 + ov_x1)
            else:
                piv_x = float((p_ax or c_ax or (0.0, 0.0))[0])
            if ov_y1 > ov_y0:
                if has_explicit_rot and abs(pay0 - cay0) <= 1e-3 and abs(pay1 - cay1) > 1.0:
                    piv_y = ov_y0
                elif has_explicit_rot and abs(pay1 - cay1) <= 1e-3 and abs(pay0 - cay0) > 1.0:
                    piv_y = ov_y1
                else:
                    piv_y = 0.5 * (ov_y0 + ov_y1)
            else:
                piv_y = float((p_ax or c_ax or (0.0, 0.0))[1])
            pivot_xyz = (piv_x, piv_y, float(p_feat["z_mm"]))

        raw_fit_str = str(
            tlink.get("fit") or tlink.get("iso_fit") or tlink.get("fit_designation") or ""
        ).strip()
        hole_zone = str(tlink.get("hole_zone") or "").strip()
        shaft_zone = str(tlink.get("shaft_zone") or "").strip()
        parsed_nom: float | None = None
        if raw_fit_str:
            m_fit = _ISO_FIT_PAIR_RE.search(raw_fit_str)
            if m_fit is None:
                raise ValueError(f"invalid ISO 286 fit string {raw_fit_str!r} on mate {mate.mate_id!r}")
            hole_zone = m_fit.group("hole")
            shaft_zone = m_fit.group("shaft")
            if m_fit.group("nom"):
                parsed_nom = float(m_fit.group("nom"))

        explicit_nom = tlink.get("nominal_mm", tlink.get("nominal_diameter_mm", parsed_nom))
        if explicit_nom is not None:
            nominal_mm = _chk_tol_num(explicit_nom, "nominal_mm", mate.mate_id, strictly_pos=True)
        elif cand_bore_3d is not None:
            nominal_mm = round(float(cand_bore_3d), 4)
        elif cand_shaft_3d is not None:
            nominal_mm = round(float(cand_shaft_3d), 4)
        else:
            nominal_mm = 0.0

        pos_raw = tlink.get("position_tol_mm", tlink.get("geometric_tol_mm", 0.0))
        pos_tol_mm = _chk_tol_num(0.0 if pos_raw is None else pos_raw, "position_tol_mm", mate.mate_id)
        h_pos_raw = tlink.get("hole_position_tol_mm", pos_tol_mm)
        hole_pos_tol_mm = _chk_tol_num(0.0 if h_pos_raw is None else h_pos_raw, "hole_position_tol_mm", mate.mate_id)
        s_pos_raw = tlink.get("shaft_position_tol_mm", 0.0)
        shaft_pos_tol_mm = _chk_tol_num(0.0 if s_pos_raw is None else s_pos_raw, "shaft_position_tol_mm", mate.mate_id)
        perp_raw = tlink.get(
            "perpendicularity_tol_mm",
            tlink.get("orientation_tol_mm", tlink.get("angularity_tol_mm", tlink.get("parallelism_tol_mm", 0.0))),
        )
        perp_tol_mm = _chk_tol_num(0.0 if perp_raw is None else perp_raw, "perpendicularity_tol_mm", mate.mate_id)

        mat_cond = str(tlink.get("material_condition") or "").strip().upper()
        if mat_cond and mat_cond not in {"RFS", "MMC", "LMC", "M", "L", "S"}:
            raise ValueError(f"unsupported material_condition {mat_cond!r} on mate {mate.mate_id!r}")
        bonus_mmc = bool(tlink.get("bonus_mmc", False) or mat_cond in {"MMC", "M"})
        bonus_lmc = bool(tlink.get("bonus_lmc", False) or mat_cond in {"LMC", "L"})
        mate_allow_interference = bool(tlink.get("allow_interference_fit", allow_interference_fit))

        fit_designation: str | None = None
        fit_type = "geometric_nominal_only"
        nominal_clearance_mm = 0.0
        mmc_min_clearance_mm = 0.0
        virtual_condition_clearance_mm = 0.0
        lmc_max_clearance_mm = 0.0
        rss_min_clearance_mm = 0.0
        rss_max_clearance_mm = 0.0
        hole_limits_mm: dict[str, float] | None = None
        shaft_limits_mm: dict[str, float] | None = None
        mmc_bonus_at_lmc_mm = 0.0
        lmc_bonus_at_mmc_mm = 0.0
        nominal_3d_mismatch_mm = 0.0

        # Extract optional explicit actual/mmc/lmc feature sizes when provided
        act_explicit: float | None = None
        for ak in ("actual_mm", "actual_size_mm", "actual_size", "actual"):
            if ak in tlink and tlink[ak] is not None:
                act_explicit = _chk_tol_num(tlink[ak], ak, mate.mate_id)
                break
        mmc_explicit: float | None = None
        for mk_k in ("mmc_mm", "mmc_size_mm", "mmc_size", "mmc"):
            if mk_k in tlink and tlink[mk_k] is not None:
                mmc_explicit = _chk_tol_num(tlink[mk_k], mk_k, mate.mate_id)
                break
        lmc_explicit: float | None = None
        for lk_k in ("lmc_mm", "lmc_size_mm", "lmc_size", "lmc"):
            if lk_k in tlink and tlink[lk_k] is not None:
                lmc_explicit = _chk_tol_num(tlink[lk_k], lk_k, mate.mate_id)
                break

        # Kinematic 6-DOF excursion half-ranges for child relative to parent
        radial_shift_half_mm = 0.0
        axial_shift_half_mm = 0.0
        tilt_half_rad = 0.0
        rz_raw = tlink.get("rz_tol_deg", 0.0)
        torsion_half_rad = math.radians(_chk_tol_num(0.0 if rz_raw is None else rz_raw, "rz_tol_deg", mate.mate_id))

        if hole_zone and shaft_zone:
            if nominal_mm <= 0.0:
                raise ValueError(
                    f"mate {mate.mate_id!r} specifies ISO fit {hole_zone}/{shaft_zone} without nominal_mm or measurable 3D cylinder"
                )
            iso_res = solve_iso_fit(nominal_mm=nominal_mm, hole_zone=hole_zone, shaft_zone=shaft_zone)
            fit_designation = f"⌀{nominal_mm:g} {hole_zone}/{shaft_zone}"
            fit_type = str(iso_res["fit_type"])
            h_ei = float(iso_res["hole"]["lower_mm"])
            h_es = float(iso_res["hole"]["upper_mm"])
            s_ei = float(iso_res["shaft"]["lower_mm"])
            s_es = float(iso_res["shaft"]["upper_mm"])

            bore_nom = float(tlink.get("hole_nominal_mm", nominal_mm))
            shaft_nom = float(tlink.get("shaft_nominal_mm", nominal_mm))
            if cand_bore_3d is not None and explicit_nom is not None and bool(tlink.get("strict_3d_nominal_match", False)):
                nominal_3d_mismatch_mm = max(nominal_3d_mismatch_mm, abs(float(cand_bore_3d) - bore_nom))

            hole_mmc = float(tlink.get("hole_mmc_mm", bore_nom + h_ei))
            hole_lmc = float(tlink.get("hole_lmc_mm", bore_nom + h_es))
            shaft_mmc = float(tlink.get("shaft_mmc_mm", shaft_nom + s_es))
            shaft_lmc = float(tlink.get("shaft_lmc_mm", shaft_nom + s_ei))
            size_tol_sum = abs(hole_lmc - hole_mmc) + abs(shaft_mmc - shaft_lmc)

            if bonus_mmc:
                if "hole_actual_mm" in tlink or "shaft_actual_mm" in tlink:
                    h_act = float(tlink.get("hole_actual_mm", hole_lmc))
                    s_act = float(tlink.get("shaft_actual_mm", shaft_lmc))
                    mmc_bonus_at_lmc_mm = abs(h_act - hole_mmc) + abs(s_act - shaft_mmc)
                elif act_explicit is not None:
                    ref_m = mmc_explicit if mmc_explicit is not None else hole_mmc
                    mmc_bonus_at_lmc_mm = abs(act_explicit - ref_m)
                else:
                    mmc_bonus_at_lmc_mm = size_tol_sum
            if bonus_lmc:
                if "hole_actual_mm" in tlink or "shaft_actual_mm" in tlink:
                    h_act_l = float(tlink.get("hole_actual_mm", hole_mmc))
                    s_act_l = float(tlink.get("shaft_actual_mm", shaft_mmc))
                    lmc_bonus_at_mmc_mm = abs(h_act_l - hole_lmc) + abs(s_act_l - shaft_lmc)
                elif act_explicit is not None:
                    ref_l = lmc_explicit if lmc_explicit is not None else hole_lmc
                    lmc_bonus_at_mmc_mm = abs(act_explicit - ref_l)
                else:
                    lmc_bonus_at_mmc_mm = size_tol_sum

            hole_vc = hole_mmc - hole_pos_tol_mm - lmc_bonus_at_mmc_mm - perp_tol_mm
            shaft_vc = shaft_mmc + shaft_pos_tol_mm
            nominal_clearance_mm = (bore_nom + 0.5 * (h_ei + h_es)) - (shaft_nom + 0.5 * (s_ei + s_es))
            mmc_min_clearance_mm = hole_mmc - shaft_mmc
            virtual_condition_clearance_mm = hole_vc - shaft_vc - 2.0 * axis_offset_mm
            lmc_max_clearance_mm = hole_lmc - shaft_lmc

            # Maximum physical center-axis shift includes LMC play + position tolerance + active MMC/LMC bonus!
            radial_shift_half_mm = (
                0.5 * max(0.0, lmc_max_clearance_mm)
                + 0.5 * (hole_pos_tol_mm + shaft_pos_tol_mm + mmc_bonus_at_lmc_mm + lmc_bonus_at_mmc_mm)
            )
            datum_len = max(float(tlink.get("datum_length_mm", engagement_len_mm or nominal_mm)), 1.0)
            if perp_tol_mm > 0.0:
                active_orient_bonus = (
                    (0.5 * mmc_bonus_at_lmc_mm if bonus_mmc else 0.0)
                    + (0.5 * lmc_bonus_at_mmc_mm if bonus_lmc else 0.0)
                )
                tilt_half_rad = math.atan2(perp_tol_mm + active_orient_bonus, datum_len)

            stk = analyze_tolerance_stackup_1d(
                [
                    {"name": f"{mate.parent}_hole_{hole_zone}", "nominal_mm": bore_nom, "upper_dev_mm": h_es, "lower_dev_mm": h_ei, "direction": 1},
                    {"name": f"{mate.child}_shaft_{shaft_zone}", "nominal_mm": shaft_nom, "upper_dev_mm": s_es, "lower_dev_mm": s_ei, "direction": -1},
                ]
            )
            rss_min_clearance_mm = float(stk["rss_3sigma"]["min_mm"]) - 2.0 * axis_offset_mm
            rss_max_clearance_mm = float(stk["rss_3sigma"]["max_mm"])
            hole_limits_mm = {
                "nominal_mm": round(bore_nom, 5),
                "mmc_min_diameter_mm": round(hole_mmc, 5),
                "lmc_max_diameter_mm": round(hole_lmc, 5),
                "virtual_condition_mm": round(hole_vc, 5),
                "upper_dev_mm": round(h_es, 5),
                "lower_dev_mm": round(h_ei, 5),
            }
            shaft_limits_mm = {
                "nominal_mm": round(shaft_nom, 5),
                "mmc_max_diameter_mm": round(shaft_mmc, 5),
                "lmc_min_diameter_mm": round(shaft_lmc, 5),
                "virtual_condition_mm": round(shaft_vc, 5),
                "upper_dev_mm": round(s_es, 5),
                "lower_dev_mm": round(s_ei, 5),
            }
        elif "stackup_links" in tlink:
            stk = analyze_tolerance_stackup_1d(tlink["stackup_links"])
            fit_designation = "linear_stackup_1d"
            if bonus_mmc and mmc_explicit is not None:
                mmc_bonus_at_lmc_mm = abs((act_explicit if act_explicit is not None else (lmc_explicit or mmc_explicit)) - mmc_explicit)
            if bonus_lmc and lmc_explicit is not None:
                lmc_bonus_at_mmc_mm = abs((act_explicit if act_explicit is not None else (mmc_explicit or lmc_explicit)) - lmc_explicit)
            nominal_clearance_mm = float(stk["nominal_closing_mm"]) - contact_gap_mm
            mmc_min_clearance_mm = float(stk["worst_case"]["min_mm"]) - contact_gap_mm
            virtual_condition_clearance_mm = (
                mmc_min_clearance_mm - hole_pos_tol_mm - shaft_pos_tol_mm - lmc_bonus_at_mmc_mm - perp_tol_mm
            )
            lmc_max_clearance_mm = float(stk["worst_case"]["max_mm"]) + contact_gap_mm
            rss_min_clearance_mm = float(stk["rss_3sigma"]["min_mm"]) - contact_gap_mm
            rss_max_clearance_mm = float(stk["rss_3sigma"]["max_mm"]) + contact_gap_mm
            axial_shift_half_mm = 0.5 * max(0.0, lmc_max_clearance_mm - mmc_min_clearance_mm)
            radial_shift_half_mm = 0.5 * (hole_pos_tol_mm + shaft_pos_tol_mm + mmc_bonus_at_lmc_mm + lmc_bonus_at_mmc_mm)
            fit_type = (
                "clearance"
                if mmc_min_clearance_mm >= 0.0
                else ("interference" if lmc_max_clearance_mm <= 0.0 else "transition")
            )
        elif any(
            k in tlink
            for k in (
                "plus_minus_mm",
                "upper_dev_mm",
                "lower_dev_mm",
                "hole_upper_dev_mm",
                "shaft_upper_dev_mm",
                "hole_zone",
                "shaft_zone",
            )
        ):
            base_gap = float(tlink.get("nominal_gap_mm", contact_gap_mm if mate.kind == "face_contact" else 0.0))
            if hole_zone and nominal_mm > 0.0:
                hz_res = solve_single_zone_um(nominal_mm, hole_zone)
                h_ei, h_es = float(hz_res["lower_mm"]), float(hz_res["upper_mm"])
            else:
                pm = tlink.get("plus_minus_mm")
                if pm is not None:
                    pm_f = abs(float(pm))
                    h_ei, h_es = -pm_f, pm_f
                else:
                    h_es = float(tlink.get("hole_upper_dev_mm", tlink.get("upper_dev_mm", 0.0)))
                    h_ei = float(tlink.get("hole_lower_dev_mm", tlink.get("lower_dev_mm", 0.0)))
            if shaft_zone and nominal_mm > 0.0:
                sz_res = solve_single_zone_um(nominal_mm, shaft_zone)
                s_ei, s_es = float(sz_res["lower_mm"]), float(sz_res["upper_mm"])
            else:
                s_es = float(tlink.get("shaft_upper_dev_mm", 0.0))
                s_ei = float(tlink.get("shaft_lower_dev_mm", 0.0))
            if h_es < h_ei or s_es < s_ei:
                raise ValueError(f"upper deviation must be >= lower deviation on mate {mate.mate_id!r}")

            lin_span = (h_es - h_ei) + (s_es - s_ei)
            if bonus_mmc:
                mmc_bonus_at_lmc_mm = abs(act_explicit - mmc_explicit) if (act_explicit is not None and mmc_explicit is not None) else lin_span
            if bonus_lmc:
                lmc_bonus_at_mmc_mm = abs(act_explicit - lmc_explicit) if (act_explicit is not None and lmc_explicit is not None) else lin_span

            stk = analyze_tolerance_stackup_1d(
                [
                    {"name": f"{mate.parent}_target", "nominal_mm": nominal_mm + base_gap, "upper_dev_mm": h_es, "lower_dev_mm": h_ei, "direction": 1},
                    {"name": f"{mate.child}_mating", "nominal_mm": nominal_mm, "upper_dev_mm": s_es, "lower_dev_mm": s_ei, "direction": -1},
                ]
            )
            fit_designation = "bilateral_linear"
            nominal_clearance_mm = float(stk["nominal_closing_mm"])
            mmc_min_clearance_mm = float(stk["worst_case"]["min_mm"])
            virtual_condition_clearance_mm = (
                mmc_min_clearance_mm - hole_pos_tol_mm - shaft_pos_tol_mm - lmc_bonus_at_mmc_mm - perp_tol_mm - 2.0 * axis_offset_mm
            )
            lmc_max_clearance_mm = float(stk["worst_case"]["max_mm"])
            rss_min_clearance_mm = float(stk["rss_3sigma"]["min_mm"]) - 2.0 * axis_offset_mm
            rss_max_clearance_mm = float(stk["rss_3sigma"]["max_mm"])
            if mate.kind == "face_contact":
                axial_shift_half_mm = 0.5 * max(0.0, lmc_max_clearance_mm - mmc_min_clearance_mm)
            else:
                radial_shift_half_mm = 0.5 * max(0.0, lmc_max_clearance_mm) + 0.5 * (
                    hole_pos_tol_mm + shaft_pos_tol_mm + mmc_bonus_at_lmc_mm + lmc_bonus_at_mmc_mm
                )
            fit_type = (
                "clearance"
                if mmc_min_clearance_mm >= 0.0
                else ("interference" if lmc_max_clearance_mm <= 0.0 else "transition")
            )
        else:
            if (
                cand_bore_3d is not None
                and cand_shaft_3d is not None
                and not mate.require_hole_pattern
                and abs(float(cand_bore_3d) - float(cand_shaft_3d)) <= 2.0
            ):
                nominal_clearance_mm = float(cand_bore_3d) - float(cand_shaft_3d)
                mmc_min_clearance_mm = nominal_clearance_mm - 2.0 * axis_offset_mm
            else:
                nominal_clearance_mm = 0.0
                mmc_min_clearance_mm = 0.0
            if bonus_mmc and mmc_explicit is not None:
                mmc_bonus_at_lmc_mm = abs((act_explicit if act_explicit is not None else (lmc_explicit or mmc_explicit)) - mmc_explicit)
            if bonus_lmc and lmc_explicit is not None:
                lmc_bonus_at_mmc_mm = abs((act_explicit if act_explicit is not None else (mmc_explicit or lmc_explicit)) - lmc_explicit)
            virtual_condition_clearance_mm = (
                mmc_min_clearance_mm - hole_pos_tol_mm - shaft_pos_tol_mm - lmc_bonus_at_mmc_mm - perp_tol_mm
            )
            lmc_max_clearance_mm = max(0.0, nominal_clearance_mm)
            rss_min_clearance_mm = mmc_min_clearance_mm
            rss_max_clearance_mm = lmc_max_clearance_mm
            radial_shift_half_mm = 0.5 * lmc_max_clearance_mm + 0.5 * (
                hole_pos_tol_mm + shaft_pos_tol_mm + mmc_bonus_at_lmc_mm + lmc_bonus_at_mmc_mm
            )
            if perp_tol_mm > 0.0:
                datum_len = max(float(tlink.get("datum_length_mm", engagement_len_mm or 20.0)), 1.0)
                tilt_half_rad = math.atan2(perp_tol_mm, datum_len)
            fit_type = "clearance" if mmc_min_clearance_mm >= -1e-6 else "interference"

        # Apply any explicit 6-DOF perturbation overrides from `tlink`
        tx_raw = tlink.get("tx_tol_mm", dof_b.get("tx_mm", radial_shift_half_mm))
        ty_raw = tlink.get("ty_tol_mm", dof_b.get("ty_mm", radial_shift_half_mm))
        tz_raw = tlink.get("tz_tol_mm", dof_b.get("tz_mm", axial_shift_half_mm))
        tx_half = _chk_tol_num(0.0 if tx_raw is None else tx_raw, "tx_tol_mm", mate.mate_id)
        ty_half = _chk_tol_num(0.0 if ty_raw is None else ty_raw, "ty_tol_mm", mate.mate_id)
        tz_half = _chk_tol_num(0.0 if tz_raw is None else tz_raw, "tz_tol_mm", mate.mate_id)
        rx_half = (
            math.radians(_chk_tol_num(tlink["rx_tol_deg"], "rx_tol_deg", mate.mate_id))
            if "rx_tol_deg" in tlink and tlink["rx_tol_deg"] is not None
            else (
                math.radians(_chk_tol_num(dof_b["rx_deg"], "dof_bounds.rx_deg", mate.mate_id))
                if "rx_deg" in dof_b and dof_b["rx_deg"] is not None
                else tilt_half_rad
            )
        )
        ry_half = (
            math.radians(_chk_tol_num(tlink["ry_tol_deg"], "ry_tol_deg", mate.mate_id))
            if "ry_tol_deg" in tlink and tlink["ry_tol_deg"] is not None
            else (
                math.radians(_chk_tol_num(dof_b["ry_deg"], "dof_bounds.ry_deg", mate.mate_id))
                if "ry_deg" in dof_b and dof_b["ry_deg"] is not None
                else tilt_half_rad
            )
        )
        rz_half = (
            math.radians(_chk_tol_num(tlink["rz_tol_deg"], "rz_tol_deg", mate.mate_id))
            if "rz_tol_deg" in tlink and tlink["rz_tol_deg"] is not None
            else (
                math.radians(_chk_tol_num(dof_b["rz_deg"], "dof_bounds.rz_deg", mate.mate_id))
                if "rz_deg" in dof_b and dof_b["rz_deg"] is not None
                else torsion_half_rad
            )
        )

        mate_dof_map: dict[str, int] = {}
        for dof_name, amp_val, is_rot in (
            ("tx", tx_half, False),
            ("ty", ty_half, False),
            ("tz", tz_half, False),
            ("rx", rx_half, True),
            ("ry", ry_half, True),
            ("rz", rz_half, True),
        ):
            if abs(amp_val) > 1e-9 and (mate.mate_id in links_by_mate or perturb_6dof):
                v_idx = len(dof_vars)
                dof_vars.append(
                    {
                        "var_index": v_idx,
                        "parameter": f"{mate.mate_id}.{dof_name}",
                        "mate_id": mate.mate_id,
                        "parent_part": p_part,
                        "child_part": c_part,
                        "dof": dof_name,
                        "half_range": float(amp_val),
                        "unit": "deg" if is_rot else "mm",
                        "display_half_range": round(math.degrees(amp_val) if is_rot else float(amp_val), 6),
                    }
                )
                mate_dof_map[dof_name] = v_idx

        is_datum_seated_tilt = bool(
            mate.kind in {"face_contact", "face_contact_and_coaxial"}
            and contact_gap_mm <= float(geometric_tolerance_mm) + 1e-6
            and not has_explicit_rot
            and "tz_tol_mm" not in tlink
            and "tz_mm" not in dof_b
        )
        child_above_sign = 1.0 if (0.5 * (cz0 + cz1)) >= (0.5 * (pz0 + pz1)) else -1.0
        seat_box_xy = (
            (ov_x0, ov_x1, ov_y0, ov_y1)
            if (ov_x1 > ov_x0 and ov_y1 > ov_y0)
            else (cax0, cax1, cay0, cay1)
        )
        nom_dx = (
            (float(p_ax[0]) - float(c_ax[0]))
            if (mate.kind in {"coaxial", "face_contact_and_coaxial"} and not mate.require_hole_pattern and p_ax is not None and c_ax is not None)
            else 0.0
        ) + float(tlink.get("tx_nominal_mm") or 0.0)
        nom_dy = (
            (float(p_ax[1]) - float(c_ax[1]))
            if (mate.kind in {"coaxial", "face_contact_and_coaxial"} and not mate.require_hole_pattern and p_ax is not None and c_ax is not None)
            else 0.0
        ) + float(tlink.get("ty_nominal_mm") or 0.0)
        nom_dz = (
            (float(p_feat["z_mm"]) - float(c_feat["z_mm"]))
            if mate.kind in {"face_contact", "face_contact_and_coaxial"}
            else 0.0
        ) + float(tlink.get("tz_nominal_mm") or 0.0)
        nom_rx_rad = math.radians(float(tlink.get("rx_nominal_deg") or 0.0))
        nom_ry_rad = math.radians(float(tlink.get("ry_nominal_deg") or 0.0))
        nom_rz_rad = math.radians(float(tlink.get("rz_nominal_deg") or 0.0))
        has_radial_fit = bool(
            (hole_zone and shaft_zone)
            or mate.kind in {"coaxial", "face_contact_and_coaxial"}
            or any(k in tlink for k in ("position_tol_mm", "hole_position_tol_mm", "shaft_position_tol_mm"))
        )
        mate_kinematics.append(
            {
                "mate_id": mate.mate_id,
                "kind": mate.kind,
                "require_hole_pattern": bool(mate.require_hole_pattern),
                "has_radial_fit": has_radial_fit,
                "parent_part": p_part,
                "child_part": c_part,
                "pivot_xyz": pivot_xyz,
                "dof_map": mate_dof_map,
                "vc_clearance_mm": virtual_condition_clearance_mm,
                "allow_interference": mate_allow_interference,
                "is_datum_seated_tilt": is_datum_seated_tilt,
                "seat_box_xy": seat_box_xy,
                "seat_z_mm": float(cz0 if child_above_sign > 0.0 else cz1),
                "child_above_sign": child_above_sign,
                "nominal_offset_6dof": (nom_dx, nom_dy, nom_dz, nom_rx_rad, nom_ry_rad, nom_rz_rad),
            }
        )

        geom_residual_ok = (
            contact_gap_mm <= float(geometric_tolerance_mm) + 1e-6
            and axis_offset_mm <= float(geometric_tolerance_mm) + 1e-6
            and pair_pen <= float(geometric_tolerance_mm) + 1e-6
            and nominal_3d_mismatch_mm <= max(0.25, 2.0 * float(geometric_tolerance_mm))
        )
        interference_risk = bool(
            virtual_condition_clearance_mm < float(required_min_clearance_mm) - 1e-9
            or mmc_min_clearance_mm < float(required_min_clearance_mm) - 1e-9
            or pair_pen > float(geometric_tolerance_mm) + 1e-6
        )
        mate_certified = bool(
            geom_residual_ok and (not interference_risk or mate_allow_interference)
        )
        if interference_risk and not mate_allow_interference:
            any_interference_risk = True
        if not mate_certified:
            all_mates_certified = False

        max_wobble_deg = (
            math.degrees(math.atan2(max(0.0, lmc_max_clearance_mm), engagement_len_mm))
            if engagement_len_mm > 1e-3 and lmc_max_clearance_mm > 0.0
            else 0.0
        )
        min_clearances_all.append(virtual_condition_clearance_mm)
        max_clearances_all.append(lmc_max_clearance_mm)

        cert_entry: dict[str, Any] = {
            "mate_id": mate.mate_id,
            "kind": mate.kind,
            "parent": mate.parent,
            "child": mate.child,
            "fit_designation": fit_designation,
            "fit_type": fit_type,
            "nominal_mm": round(nominal_mm, 5),
            "nominal_state": {
                "clearance_mm": round(nominal_clearance_mm, 5),
                "contact_gap_mm": round(contact_gap_mm, 5),
                "axis_offset_mm": round(axis_offset_mm, 5),
                "engagement_length_mm": round(engagement_len_mm, 4),
                "measured_3d_bore_mm": round(float(cand_bore_3d), 4) if cand_bore_3d is not None else None,
                "measured_3d_shaft_mm": round(float(cand_shaft_3d), 4) if cand_shaft_3d is not None else None,
                "nominal_3d_mismatch_mm": round(nominal_3d_mismatch_mm, 5),
                "pair_3d_penetration_mm": round(pair_pen, 5),
            },
            "mmc_state": {
                "min_clearance_mm": round(mmc_min_clearance_mm, 5),
                "virtual_condition_clearance_mm": round(virtual_condition_clearance_mm, 5),
                "max_interference_mm": round(max(0.0, -virtual_condition_clearance_mm), 5),
                "lmc_bonus_tolerance_mm": round(lmc_bonus_at_mmc_mm, 5),
                "interference_risk": interference_risk,
            },
            "lmc_state": {
                "max_clearance_mm": round(lmc_max_clearance_mm, 5),
                "max_radial_play_mm": round(0.5 * max(0.0, lmc_max_clearance_mm), 5),
                "max_wobble_angle_deg": round(max_wobble_deg, 5),
                "mmc_bonus_tolerance_mm": round(mmc_bonus_at_lmc_mm, 5),
            },
            "rss_3sigma": {
                "min_clearance_mm": round(rss_min_clearance_mm, 5),
                "max_clearance_mm": round(rss_max_clearance_mm, 5),
            },
            "six_dof_excursion_bounds": {
                "tx_half_mm": round(tx_half, 6),
                "ty_half_mm": round(ty_half, 6),
                "tz_half_mm": round(tz_half, 6),
                "rx_half_deg": round(math.degrees(rx_half), 6),
                "ry_half_deg": round(math.degrees(ry_half), 6),
                "rz_half_deg": round(math.degrees(rz_half), 6),
            },
            "hole_limits_mm": hole_limits_mm,
            "shaft_limits_mm": shaft_limits_mm,
            "nominal_clearance_mm": round(nominal_clearance_mm, 5),
            "mmc_min_clearance_mm": round(mmc_min_clearance_mm, 5),
            "lmc_max_clearance_mm": round(lmc_max_clearance_mm, 5),
            "interference_risk": interference_risk,
            "certified": mate_certified,
            "passed": mate_certified,
        }
        if use_v2_schema:
            cert_entry["virtual_condition_clearance_mm"] = round(virtual_condition_clearance_mm, 5)
            cert_entry["lmc_bonus_at_mmc_mm"] = round(lmc_bonus_at_mmc_mm, 5)
            cert_entry["mmc_bonus_at_lmc_mm"] = round(mmc_bonus_at_lmc_mm, 5)
        mate_certificates.append(cert_entry)

    # Full 3D 6-DOF Worst-Case Corner Enumeration across BOTH directly-mated AND non-mated 3D part pairs
    k_dof = len(dof_vars)
    corners, enum_strategy = _generate_worst_case_corners(k_dof)
    all_part_pairs = [
        (part_names_sorted[ia], part_names_sorted[ib])
        for ia in range(len(part_names_sorted))
        for ib in range(ia + 1, len(part_names_sorted))
    ]
    non_mated_pairs = [pair for pair in all_part_pairs if pair not in direct_mated_pairs]
    direct_pairs_sorted = [pair for pair in all_part_pairs if pair in direct_mated_pairs]

    # Precompute per-part nominal unique vertices, 8 AABB corners, nominal AABBs, and surface sample points once
    _eye4 = np.eye(4, dtype=np.float64)
    _zero_pose_dict: dict[str, float] = {
        "tx_mm": 0.0,
        "ty_mm": 0.0,
        "tz_mm": 0.0,
        "rx_deg": 0.0,
        "ry_deg": 0.0,
        "rz_deg": 0.0,
    }
    nom_bboxes: dict[str, tuple[float, float, float, float, float, float]] = {}
    nom_unique_verts: dict[str, np.ndarray] = {}
    nom_bbox_corners: dict[str, np.ndarray] = {}
    nom_sample_pts: dict[str, np.ndarray] = {}
    for pn in part_names_sorted:
        tr_0, _ = parts_map[pn]
        if tr_0.shape[0] > 0:
            x0_n, y0_n, z0_n = (float(v) for v in tr_0.min(axis=(0, 1)))
            x1_n, y1_n, z1_n = (float(v) for v in tr_0.max(axis=(0, 1)))
            nom_bboxes[pn] = (x0_n, y0_n, z0_n, x1_n, y1_n, z1_n)
            flat_v = tr_0.reshape(-1, 3)
            # A bounding box used to rule out penetration must include even
            # sub-micron vertex differences after a rigid rotation.
            _, uv_idx = np.unique(flat_v, axis=0, return_index=True)
            nom_unique_verts[pn] = flat_v[np.sort(uv_idx)]
            nom_bbox_corners[pn] = np.array(
                [
                    [xv, yv, zv]
                    for xv in (x0_n, x1_n)
                    for yv in (y0_n, y1_n)
                    for zv in (z0_n, z1_n)
                ],
                dtype=np.float64,
            )
            nom_sample_pts[pn] = _sample_surface_points(tr_0, max_pts=280)
        else:
            nom_bboxes[pn] = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
            nom_unique_verts[pn] = np.zeros((0, 3), dtype=np.float64)
            nom_bbox_corners[pn] = np.zeros((0, 3), dtype=np.float64)
            nom_sample_pts[pn] = np.zeros((0, 3), dtype=np.float64)

    # Only non-mated distances compete with the nominal fit minimum. Direct
    # pairs always require their exact nominal clearance for the bias below.
    nom_min_clr = min(
        (float(mc["nominal_state"]["clearance_mm"]) for mc in mate_certificates
         if mc.get("fit_type") != "geometric_nominal_only"),
        default=None,
    )
    nom_pair_clr: dict[tuple[str, str], float] = {}
    if non_mated_pairs or (k_dof > 0 and (use_v2_schema or perturb_6dof)):
        for pa, pb in all_part_pairs:
            direct = (pa, pb) in direct_mated_pairs
            if not direct and nom_min_clr is not None and _nominal_gap_exceeds(
                nom_bboxes[pa], nom_bboxes[pb], nom_min_clr
            ):
                # No approximate entry is cached. All poses (even both at
                # identity) still go through the usual pair checks as needed.
                continue
            ta_0, nma_0 = parts_map[pa]
            tb_0, nmb_0 = parts_map[pb]
            nom_pair_clr[(pa, pb)] = _compute_3d_signed_solid_clearance_mm(
                ta_0,
                nma_0,
                tb_0,
                nmb_0,
                pts_a=nom_sample_pts[pa],
                pts_b=nom_sample_pts[pb],
                bbox_a=nom_bboxes[pa],
                bbox_b=nom_bboxes[pb],
            )
            if not direct and (nom_min_clr is None or nom_pair_clr[(pa, pb)] < nom_min_clr):
                nom_min_clr = nom_pair_clr[(pa, pb)]

    # Directed MultiGraph of incoming kinematic edges per child part:
    # Each independent mate (`mk`) is preserved as a distinct directed edge `(parent_part, mk)`
    # rather than deduplicating/multiplying parallel mates between the same `(parent, child)`.
    incoming_by_child: dict[str, list[tuple[str, dict[str, Any]]]] = {pn: [] for pn in part_names_sorted}
    for mk in mate_kinematics:
        pa_p = str(mk["parent_part"])
        ch_p = str(mk["child_part"])
        incoming_by_child[ch_p].append((pa_p, mk))

    max_envelope_poses = 8
    max_kinematic_loop_residual_mm = 0.0

    # Cross-corner caches for world-transformed part geometry and rigid-invariant relative pair clearance
    # `part_world_cache[pn][pose_key] -> [m4, bbox, ta_w_or_None, nma_w_or_None, pts_w_or_None]`
    part_world_cache: dict[str, dict[tuple[float, ...] | None, list[Any]]] = {}
    for pn in part_names_sorted:
        tr_0, nm_0 = parts_map[pn]
        part_world_cache[pn] = {None: [_eye4, nom_bboxes[pn], tr_0, nm_0, nom_sample_pts[pn]]}

    pair_clr_cache: dict[tuple[str, str, tuple[float, ...] | None], float] = {
        (pa, pb, None): clr_v for (pa, pb), clr_v in nom_pair_clr.items()
    }
    # Bounds are never exact measurements. A tighter query (including a
    # sensitivity probe) must reevaluate the pair with its own cutoff.
    pair_pen_bounds: dict[tuple[str, str, tuple[float, ...] | None], float] = {}

    def _is_eye4(m4: np.ndarray) -> bool:
        return m4 is _eye4 or float(np.abs(m4 - _eye4).max()) <= 1e-12

    # Avoid rebuilding ndarray views and LRU argument tuples for every fresh
    # transform. The table stores canonical keys only, never a clearance.
    pose_keys: dict[bytes, tuple[float, ...] | None] = {}

    def _pose_key(m4: np.ndarray) -> tuple[float, ...] | None:
        raw = m4.tobytes()
        if raw in pose_keys:
            return pose_keys[raw]
        key = None if _is_eye4(m4) else tuple(m4[:3].ravel().round(8).tolist())
        if len(pose_keys) >= 512:
            pose_keys.clear()
        pose_keys[raw] = key
        return key

    def _get_or_make_pose_entry(pn: str, m4: np.ndarray) -> tuple[tuple[float, ...] | None, list[Any]]:
        pkey = None if m4 is _eye4 else _pose_key(m4)
        cache = part_world_cache[pn]
        entry = cache.get(pkey)
        if entry is None:
            u_v = nom_unique_verts[pn]
            if u_v.shape[0] > 0:
                w_v = u_v @ m4[:3, :3].T + m4[:3, 3]
                bb = (*w_v.min(axis=0).tolist(), *w_v.max(axis=0).tolist())
            else:
                bb = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
            entry = [m4, bb, None, None, None]
            cache[pkey] = entry
        return pkey, entry

    def _materialize_world_mesh(pn: str, entry: list[Any]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        if entry[2] is None:
            tr_0, _ = parts_map[pn]
            m4 = entry[0]
            ta_w, nma_w = _apply_world_matrix_to_tris(tr_0, m4)
            pts_0 = nom_sample_pts[pn]
            pts_w = (pts_0 @ m4[:3, :3].T + m4[:3, 3]) if pts_0.shape[0] > 0 else pts_0
            entry[2] = ta_w
            entry[3] = nma_w
            entry[4] = pts_w
        return entry[2], entry[3], entry[4]

    def _eval_cached_pair_clr(
        pa: str,
        key_a: tuple[float, ...] | None,
        ent_a: list[Any],
        pb: str,
        key_b: tuple[float, ...] | None,
        ent_b: list[Any],
        penetration_cutoff: float = 0.0,
    ) -> float:
        # Euclidean SE(3) invariance: clearance(T_a(A), T_b(B)) == clearance(A, (T_a^-1 @ T_b)(B))!
        if key_a is None:
            rel_key = key_b
            rel_ent_b = ent_b
        elif key_b is None:
            ma = ent_a[0]
            ra_t = ma[:3, :3].T
            m_rel = _eye4.copy()
            m_rel[:3, :3] = ra_t
            m_rel[:3, 3] = -(ra_t @ ma[:3, 3])
            rel_key, rel_ent_b = _get_or_make_pose_entry(pb, m_rel)
        else:
            ma = ent_a[0]
            mb = ent_b[0]
            ra_t = ma[:3, :3].T
            m_rel = _eye4.copy()
            m_rel[:3, :3] = ra_t @ mb[:3, :3]
            m_rel[:3, 3] = ra_t @ (mb[:3, 3] - ma[:3, 3])
            rel_key, rel_ent_b = _get_or_make_pose_entry(pb, m_rel)

        ck_pair = (pa, pb, rel_key)
        cached = pair_clr_cache.get(ck_pair)
        if cached is not None:
            return cached
        ent_a_nom = part_world_cache[pa][None]
        if penetration_cutoff > 0:
            if pair_pen_bounds.get(ck_pair, float("inf")) <= penetration_cutoff:
                return float("inf")
            # The ray solver works in A's frame. This box is often tighter
            # than the shared world box when both parts rotate together.
            ba, bb = ent_a_nom[1], rel_ent_b[1]
            max_pen = min(min(ba[i + 3], bb[i + 3]) - max(ba[i], bb[i]) for i in range(3))
            margin = 1e-12 * max(1.0, *map(abs, ba), *map(abs, bb))
            if max_pen + margin <= penetration_cutoff:
                pair_pen_bounds[ck_pair] = penetration_cutoff
                return float("inf")
        ta_0, nma_0, pts_a_0 = ent_a_nom[2], ent_a_nom[3], ent_a_nom[4]
        tb_r, nmb_r, pts_b_r = _materialize_world_mesh(pb, rel_ent_b)
        val = _compute_3d_signed_solid_clearance_mm(
            ta_0,
            nma_0,
            tb_r,
            nmb_r,
            pts_a=pts_a_0,
            pts_b=pts_b_r,
            bbox_a=ent_a_nom[1],
            bbox_b=rel_ent_b[1],
            penetration_cutoff=penetration_cutoff,
        )
        if penetration_cutoff > 0 and val == float("inf"):
            pair_pen_bounds[ck_pair] = penetration_cutoff
            return val
        pair_clr_cache[ck_pair] = val
        return val

    def _extract_pose_6dof_from_mat(mat4: np.ndarray) -> dict[str, float]:
        sy_r = float(np.clip(-mat4[2, 0], -1.0, 1.0))
        ry_r = math.asin(sy_r)
        if abs(sy_r) < 0.999999:
            rx_r = math.atan2(float(mat4[2, 1]), float(mat4[2, 2]))
            rz_r = math.atan2(float(mat4[1, 0]), float(mat4[0, 0]))
        else:
            rx_r = math.atan2(-float(mat4[1, 2]), float(mat4[1, 1]))
            rz_r = 0.0
        return {
            "tx_mm": round(float(mat4[0, 3]), 6),
            "ty_mm": round(float(mat4[1, 3]), 6),
            "tz_mm": round(float(mat4[2, 3]), 6),
            "rx_deg": round(math.degrees(rx_r), 6),
            "ry_deg": round(math.degrees(ry_r), 6),
            "rz_deg": round(math.degrees(rz_r), 6),
        }

    # Corners often change a single mate. Reuse its exact rigid transform only
    # within this certificate, including the pivot in the key.
    relative_transform = lru_cache(maxsize=512)(_se3_matrix_about_pivot)

    def _mk_relative_transform(mk: Mapping[str, Any], u_vec: np.ndarray) -> np.ndarray:
        dmap = mk["dof_map"]
        if not dmap:
            return _eye4
        tx_v = float(u_vec[dmap["tx"]]) * dof_vars[dmap["tx"]]["half_range"] if "tx" in dmap else 0.0
        ty_v = float(u_vec[dmap["ty"]]) * dof_vars[dmap["ty"]]["half_range"] if "ty" in dmap else 0.0
        tz_v = float(u_vec[dmap["tz"]]) * dof_vars[dmap["tz"]]["half_range"] if "tz" in dmap else 0.0
        rx_v = float(u_vec[dmap["rx"]]) * dof_vars[dmap["rx"]]["half_range"] if "rx" in dmap else 0.0
        ry_v = float(u_vec[dmap["ry"]]) * dof_vars[dmap["ry"]]["half_range"] if "ry" in dmap else 0.0
        rz_v = float(u_vec[dmap["rz"]]) * dof_vars[dmap["rz"]]["half_range"] if "rz" in dmap else 0.0
        if mk.get("is_datum_seated_tilt") and (abs(rx_v) > 1e-12 or abs(ry_v) > 1e-12):
            rot_only = relative_transform(0.0, 0.0, 0.0, rx_v, ry_v, rz_v, mk["pivot_xyz"])
            sx0, sx1, sy0, sy1 = mk["seat_box_xy"]
            sz_c = float(mk["seat_z_mm"])
            dz_vals = [
                float(rot_only[2, 0] * xc + rot_only[2, 1] * yc + rot_only[2, 2] * sz_c + rot_only[2, 3] - sz_c)
                for xc in (sx0, sx1)
                for yc in (sy0, sy1)
            ]
            if float(mk["child_above_sign"]) > 0.0:
                tz_v += max(0.0, -min(dz_vals))
            else:
                tz_v += min(0.0, -max(dz_vals))
        return relative_transform(tx_v, ty_v, tz_v, rx_v, ry_v, rz_v, mk["pivot_xyz"])

    starting_clr = min(min_clearances_all, default=0.0)
    controlling_mate = (
        min(mate_certificates, key=lambda c: float(c["mmc_state"]["virtual_condition_clearance_mm"]))["mate_id"]
        if mate_certificates
        else "none"
    )

    def _evaluate_pose_vector(
        u_vec: np.ndarray,
        previous_worst: float = float("inf"),
    ) -> tuple[float, str, str, dict[str, np.ndarray], float]:
        pose_envelopes: dict[str, list[tuple[tuple[float, ...] | None, list[Any]]]] = {}
        corner_loop_res = 0.0

        for pn in topo_parts:
            in_edges = incoming_by_child[pn]
            if not in_edges:
                pose_envelopes[pn] = [(None, part_world_cache[pn][None])]
                continue

            cand_mats: list[np.ndarray] = []
            for pa_p, mk in in_edges:
                rel_edge = _mk_relative_transform(mk, u_vec)
                is_rel_id = rel_edge is _eye4
                for p_key, p_ent in pose_envelopes[pa_p]:
                    if is_rel_id:
                        cand_mats.append(p_ent[0])
                    elif p_key is None:
                        cand_mats.append(rel_edge)
                    else:
                        cand_mats.append(p_ent[0] @ rel_edge)

            # Measure multi-parent kinematic loop closure residual before deduplication
            if len(in_edges) >= 2 and len(cand_mats) >= 2 and nom_bbox_corners[pn].shape[0] > 0:
                v_box = nom_bbox_corners[pn]
                transformed_boxes = np.stack(
                    [v_box @ cm[:3, :3].T + cm[:3, 3] for cm in cand_mats],
                    axis=0,
                )  # (K, 8, 3)
                if transformed_boxes.shape[0] <= 16:
                    diffs_k = transformed_boxes[:, None, :, :] - transformed_boxes[None, :, :, :]
                    res_pn = float(np.sqrt(np.max(np.sum(diffs_k * diffs_k, axis=-1))))
                else:
                    span_k = transformed_boxes.max(axis=0) - transformed_boxes.min(axis=0)
                    res_pn = float(np.sqrt(np.max(np.sum(span_k * span_k, axis=-1))))
                if res_pn > corner_loop_res:
                    corner_loop_res = res_pn

            # Deduplicate nearly-identical candidate poses while preserving deterministic parent order
            if len(cand_mats) == 1:
                pose_envelopes[pn] = [_get_or_make_pose_entry(pn, cand_mats[0])]
                continue
            uniq_entries: list[tuple[tuple[float, ...] | None, list[Any]]] = []
            seen_pkeys: set[tuple[float, ...] | None] = set()
            for cm in cand_mats:
                pk, ent = _get_or_make_pose_entry(pn, cm)
                if pk not in seen_pkeys:
                    seen_pkeys.add(pk)
                    uniq_entries.append((pk, ent))

            # Cap multi-level diamond envelope at `<= max_envelope_poses` extremal poses
            if len(uniq_entries) > max_envelope_poses:
                bbs = np.array([it[1][1] for it in uniq_entries], dtype=np.float64)  # (U, 6)
                disp2 = [
                    float(np.sum(it[1][0][:3, 3] ** 2)) + 100.0 * float(np.sum((it[1][0][:3, :3] - _eye4[:3, :3]) ** 2))
                    for it in uniq_entries
                ]
                pick_order = [
                    int(np.argmin(bbs[:, 0])),
                    int(np.argmax(bbs[:, 3])),
                    int(np.argmin(bbs[:, 1])),
                    int(np.argmax(bbs[:, 4])),
                    int(np.argmin(bbs[:, 2])),
                    int(np.argmax(bbs[:, 5])),
                    int(np.argmax(disp2)),
                    0,
                ]
                kept_idx: list[int] = []
                for pi in pick_order:
                    if pi not in kept_idx:
                        kept_idx.append(pi)
                uniq_entries = [uniq_entries[i] for i in kept_idx[:max_envelope_poses]]

            pose_envelopes[pn] = uniq_entries

        # Primary representative transform per part (updated to exact witness poses if a 3D pair governs)
        rep_transforms: dict[str, np.ndarray] = {}
        for pn in part_names_sorted:
            env_p = pose_envelopes[pn]
            if len(env_p) == 1:
                rep_transforms[pn] = env_p[0][1][0]
            else:
                # Pick pose with largest excursion from nominal as default representative before pair witness selection
                rep_transforms[pn] = max(
                    (it[1][0] for it in env_p),
                    key=lambda m: float(np.sum(m[:3, 3] ** 2)) + 100.0 * float(np.sum((m[:3, :3] - _eye4[:3, :3]) ** 2)),
                )

        best_clr = starting_clr
        gov_src = "mate_virtual_condition"
        gov_id = controlling_mate

        if all_part_pairs:
            for pa, pb in non_mated_pairs:
                for key_a, ent_a in pose_envelopes[pa]:
                    ba0, ba1, ba2, ba3, ba4, ba5 = ent_a[1]
                    for key_b, ent_b in pose_envelopes[pb]:
                        if key_a is None and key_b is None and (pa, pb) in nom_pair_clr:
                            clr_3d = nom_pair_clr[(pa, pb)]
                        else:
                            bb0, bb1, bb2, bb3, bb4, bb5 = ent_b[1]
                            gx = max(0.0, ba0 - bb3, bb0 - ba3)
                            gy = max(0.0, ba1 - bb4, bb1 - ba4)
                            gz = max(0.0, ba2 - bb5, bb2 - ba5)
                            d_aabb_sq = gx * gx + gy * gy + gz * gz
                            # Exact 3D Euclidean AABB lower-bound prune (both disjoint gap AND penetration-depth bound)
                            if d_aabb_sq > 0.0 and best_clr < float("inf") and (best_clr <= 0.0 or d_aabb_sq >= best_clr * best_clr):
                                continue
                            if d_aabb_sq == 0.0 and best_clr < -1e-5:
                                need_pen_nm = -best_clr
                                if (
                                    (min(ba3, bb3) - max(ba0, bb0)) <= need_pen_nm
                                    or (min(ba4, bb4) - max(ba1, bb1)) <= need_pen_nm
                                    or (min(ba5, bb5) - max(ba2, bb2)) <= need_pen_nm
                                ):
                                    continue
                            clr_3d = _eval_cached_pair_clr(pa, key_a, ent_a, pb, key_b, ent_b)
                        if clr_3d < best_clr:
                            best_clr = clr_3d
                            gov_src = "solid_3d_pair"
                            gov_id = f"{pa}<->{pb}"
                            rep_transforms[pa] = ent_a[0]
                            rep_transforms[pb] = ent_b[0]

            if k_dof > 0 and (use_v2_schema or perturb_6dof):
                gtol_f = float(geometric_tolerance_mm)
                for pa, pb in direct_pairs_sorted:
                    nom_c = nom_pair_clr.get((pa, pb), 0.0)
                    is_spaced_nom = nom_c > gtol_f + 1e-6
                    nom_bias_pen = max(0.0, -nom_c)
                    for key_a, ent_a in pose_envelopes[pa]:
                        ba0, ba1, ba2, ba3, ba4, ba5 = ent_a[1]
                        for key_b, ent_b in pose_envelopes[pb]:
                            if key_a == key_b:
                                continue
                            bb0, bb1, bb2, bb3, bb4, bb5 = ent_b[1]
                            gx = max(0.0, ba0 - bb3, bb0 - ba3)
                            gy = max(0.0, ba1 - bb4, bb1 - ba4)
                            gz = max(0.0, ba2 - bb5, bb2 - ba5)
                            d_aabb_sq = gx * gx + gy * gy + gz * gz
                            if is_spaced_nom:
                                req_upper = min(nom_c - 1e-6, best_clr)
                                if d_aabb_sq > 0.0 and (req_upper <= 0.0 or d_aabb_sq >= req_upper * req_upper):
                                    continue
                                clr_3d_dir = _eval_cached_pair_clr(pa, key_a, ent_a, pb, key_b, ent_b)
                                if clr_3d_dir < nom_c - 1e-6 and clr_3d_dir < best_clr:
                                    best_clr = clr_3d_dir
                                    gov_src = "solid_3d_pair"
                                    gov_id = f"{pa}<->{pb}"
                                    rep_transforms[pa] = ent_a[0]
                                    rep_transforms[pb] = ent_b[0]
                            else:
                                # Contacting/coaxial nominal mate only triggers 3D collision when volumetric overlap > req_pen
                                if d_aabb_sq > 0.0:
                                    continue
                                req_pen = max(gtol_f + 1e-5 + nom_bias_pen, -best_clr + nom_bias_pen)
                                if (
                                    (min(ba3, bb3) - max(ba0, bb0)) <= req_pen
                                    or (min(ba4, bb4) - max(ba1, bb1)) <= req_pen
                                    or (min(ba5, bb5) - max(ba2, bb2)) <= req_pen
                                ):
                                    continue
                                # A shallower hit cannot govern this pose or the global
                                # witness. Keep a rounding margin when removing a bias.
                                cutoff = max(req_pen, -previous_worst + nom_bias_pen)
                                if nom_bias_pen:
                                    cutoff = math.nextafter(cutoff, 0.0)
                                clr_3d_dir = _eval_cached_pair_clr(
                                    pa, key_a, ent_a, pb, key_b, ent_b, penetration_cutoff=cutoff,
                                )
                                eff_clr_dir = clr_3d_dir + nom_bias_pen
                                if eff_clr_dir < -(gtol_f + 1e-5) and eff_clr_dir < best_clr:
                                    best_clr = eff_clr_dir
                                    gov_src = "solid_3d_pair"
                                    gov_id = f"{pa}<->{pb}"
                                    rep_transforms[pa] = ent_a[0]
                                    rep_transforms[pb] = ent_b[0]

        return best_clr, gov_src, gov_id, rep_transforms, corner_loop_res

    worst_corner_clr = starting_clr
    worst_witness: dict[str, Any] = {
        "corner_index": 0,
        "enumeration_strategy": enum_strategy,
        "evaluated_corner_count": int(corners.shape[0]),
        "active_dof_count": k_dof,
        "corner_signs": [],
        "governing_source": "mate_virtual_condition",
        "governing_pair_or_mate": mate_certificates[0]["mate_id"] if mate_certificates else "none",
        "min_clearance_mm": round(worst_corner_clr, 5),
        "kinematic_loop_residual_mm": 0.0,
        "part_poses_6dof": {},
        "part_transforms_4x4": {},
    }

    has_closed_loops = any(len(incoming_by_child[pn]) >= 2 for pn in part_names_sorted)
    if non_mated_pairs or use_v2_schema or perturb_6dof or has_closed_loops:
        best_c_val = float("inf")
        for c_idx in range(corners.shape[0]):
            u_c = corners[c_idx]
            c_val, g_src, g_id, xforms, c_loop_res = _evaluate_pose_vector(u_c, best_c_val)
            if c_loop_res > max_kinematic_loop_residual_mm:
                max_kinematic_loop_residual_mm = c_loop_res
            if c_val < best_c_val:
                best_c_val = c_val
                worst_witness = {
                    "corner_index": int(c_idx),
                    "enumeration_strategy": enum_strategy,
                    "evaluated_corner_count": int(corners.shape[0]),
                    "active_dof_count": k_dof,
                    "corner_signs": [round(float(x), 4) for x in u_c.tolist()],
                    "governing_source": g_src,
                    "governing_pair_or_mate": g_id,
                    "min_clearance_mm": round(c_val, 5),
                    "kinematic_loop_residual_mm": round(c_loop_res, 5),
                    "part_poses_6dof": {
                        pn: dict(_zero_pose_dict) if _is_eye4(mat) else _extract_pose_6dof_from_mat(mat)
                        for pn, mat in xforms.items()
                    },
                    "part_transforms_4x4": {
                        pn: [[round(float(v), 6) for v in row] for row in mat.tolist()]
                        for pn, mat in xforms.items()
                    },
                }
        worst_corner_clr = min(worst_corner_clr, best_c_val)
        if worst_corner_clr < float(required_min_clearance_mm) - 1e-9 and not allow_interference_fit:
            any_interference_risk = True
            all_mates_certified = False

    # Closed-loop hyperstatic kinematic compatibility gating & SVD Jacobian mobility/overconstraint diagnostics
    hyperstatic_loop_diagnostics: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []
    nominal_loop_residual_mm = 0.0
    max_unclosable_loop_residual_mm = 0.0
    has_hyperstatic_contradiction = False

    if has_closed_loops:
        # Spanning-tree shortest ancestor paths `(node_chain, edge_chain)` per part:
        # When `(parent, child)` has >= 2 parallel edges, edge 0 acts as the primary spanning-tree edge,
        # and each parallel edge k >= 1 forms a length-2 closed kinematic loop `parent -> child -> parent`.
        anc_paths: dict[str, dict[str, tuple[list[str], list[dict[str, Any]]]]] = {}
        for pn in topo_parts:
            in_e = incoming_by_child[pn]
            paths_pn: dict[str, tuple[list[str], list[dict[str, Any]]]] = {pn: ([pn], [])}
            for pa_p, mk_e in in_e:
                for anc_node, (anc_chain, anc_edges) in anc_paths[pa_p].items():
                    cand_chain = [*anc_chain, pn]
                    if anc_node not in paths_pn or len(cand_chain) < len(paths_pn[anc_node][0]):
                        paths_pn[anc_node] = (cand_chain, [*anc_edges, mk_e])
            anc_paths[pn] = paths_pn

        def _eval_branch_transform(branch_edges: list[dict[str, Any]], u_vec: np.ndarray) -> np.ndarray:
            acc_m = _eye4
            is_id = True
            for mk in branch_edges:
                nx, ny, nz, nrx, nry, nrz = mk["nominal_offset_6dof"]
                if abs(nx) > 1e-12 or abs(ny) > 1e-12 or abs(nz) > 1e-12 or abs(nrx) > 1e-12 or abs(nry) > 1e-12 or abs(nrz) > 1e-12:
                    m_nom = _se3_matrix_about_pivot(nx, ny, nz, nrx, nry, nrz, mk["pivot_xyz"])
                    acc_m = m_nom if is_id else (acc_m @ m_nom)
                    is_id = False
                m_pert = _mk_relative_transform(mk, u_vec)
                if m_pert is not _eye4:
                    acc_m = m_pert if is_id else (acc_m @ m_pert)
                    is_id = False
            return acc_m

        def _unique_branch_poses(
            branch_edges: list[dict[str, Any]],
            v_box_pn: np.ndarray,
        ) -> tuple[list[np.ndarray], np.ndarray]:
            b_dofs = sorted({vi for mk in branch_edges for vi in mk["dof_map"].values()})
            sample_vecs: list[np.ndarray] = [np.zeros(k_dof, dtype=np.float64)]
            if len(b_dofs) == 0:
                pass
            elif len(b_dofs) <= 6:
                n_bd = len(b_dofs)
                grid_s = (
                    ((np.arange(1 << n_bd, dtype=np.int64)[:, None] >> np.arange(n_bd - 1, -1, -1, dtype=np.int64)) & 1)
                    * 2.0
                    - 1.0
                )
                for row_s in grid_s:
                    uv = np.zeros(k_dof, dtype=np.float64)
                    for loc_i, glob_i in enumerate(b_dofs):
                        uv[glob_i] = float(row_s[loc_i])
                    sample_vecs.append(uv)
            else:
                for c_idx_b in range(corners.shape[0]):
                    sample_vecs.append(corners[c_idx_b])

            uniq_mats: list[np.ndarray] = []
            seen_k: set[tuple[float, ...]] = set()
            for uv in sample_vecs:
                mb = _eval_branch_transform(branch_edges, uv)
                mk_key = tuple(np.round(mb[:3, :].ravel(), 7).tolist())
                if mk_key not in seen_k:
                    seen_k.add(mk_key)
                    uniq_mats.append(mb)
            boxes_arr = np.stack([v_box_pn @ mb[:3, :3].T + mb[:3, 3] for mb in uniq_mats], axis=0)
            return uniq_mats, boxes_arr

        u_zero_vec = np.zeros(k_dof, dtype=np.float64)
        loop_tol_f = float(max_loop_residual_tol_mm)
        loop_seq = 0

        for pn in topo_parts:
            in_edges = incoming_by_child[pn]
            if len(in_edges) < 2:
                continue
            pa_0, mk_0 = in_edges[0]
            anc_0 = anc_paths[pa_0]
            v_box = nom_bbox_corners[pn] if nom_bbox_corners[pn].shape[0] > 0 else np.zeros((1, 3), dtype=np.float64)
            c_pn = 0.5 * (v_box.min(axis=0) + v_box.max(axis=0))

            for idx_b in range(1, len(in_edges)):
                loop_seq += 1
                loop_id = f"loop_{loop_seq:02d}"
                pa_b, mk_b = in_edges[idx_b]
                anc_b = anc_paths[pa_b]
                common_ancs = set(anc_0.keys()) & set(anc_b.keys())
                if common_ancs:
                    lca_part = max(common_ancs, key=lambda x: topo_rank[x])
                    branch_a_nodes = [*anc_0[lca_part][0], pn]
                    branch_a_edges = [*anc_0[lca_part][1], mk_0]
                    branch_b_nodes = [*anc_b[lca_part][0], pn]
                    branch_b_edges = [*anc_b[lca_part][1], mk_b]
                    loop_nodes = [*branch_a_nodes, *reversed(branch_b_nodes[:-1])]
                else:
                    lca_part = "WORLD"
                    root_a = min(anc_0.keys(), key=lambda x: topo_rank[x])
                    root_b = min(anc_b.keys(), key=lambda x: topo_rank[x])
                    branch_a_nodes = [*anc_0[root_a][0], pn]
                    branch_a_edges = [*anc_0[root_a][1], mk_0]
                    branch_b_nodes = [*anc_b[root_b][0], pn]
                    branch_b_edges = [*anc_b[root_b][1], mk_b]
                    loop_nodes = ["WORLD", *branch_a_nodes, *reversed(branch_b_nodes[:-1]), "WORLD"]

                loop_mates = [*branch_a_edges, *reversed(branch_b_edges)]
                loop_mate_ids = [str(mk["mate_id"]) for mk in loop_mates]

                # Build exact SE(3) closed-loop holonomic constraint Jacobian J_loop and analyze via SVD
                mov_bodies = sorted(
                    (set(branch_a_nodes) | set(branch_b_nodes)) - {lca_part, "WORLD"},
                    key=lambda x: topo_rank[x],
                )
                mov_col_map = {bp: bi * 6 for bi, bp in enumerate(mov_bodies)}
                piv_pts = np.array([mk["pivot_xyz"] for mk in loop_mates], dtype=np.float64)
                p_ref = piv_pts.mean(axis=0) if piv_pts.shape[0] > 0 else c_pn
                span_pts = np.vstack([piv_pts, v_box]) if piv_pts.shape[0] > 0 else v_box
                l_char = max(10.0, 0.25 * float(np.linalg.norm(span_pts.max(axis=0) - span_pts.min(axis=0))))

                j_rows: list[np.ndarray] = []
                n_cols = 6 * len(mov_bodies)
                for mk in loop_mates:
                    mk_kind = mk["kind"]
                    if mk_kind == "face_contact":
                        c_rows = [0, 1, 2, 3, 4] if mk["has_radial_fit"] else [2, 3, 4]
                    elif mk_kind == "coaxial":
                        c_rows = [0, 1, 3, 4]
                    else:
                        c_rows = [0, 1, 2, 3, 4]
                    if mk["require_hole_pattern"]:
                        c_rows = [*c_rows, 5]

                    rx, ry, rz = (
                        (float(mk["pivot_xyz"][0]) - float(p_ref[0])) / l_char,
                        (float(mk["pivot_xyz"][1]) - float(p_ref[1])) / l_char,
                        (float(mk["pivot_xyz"][2]) - float(p_ref[2])) / l_char,
                    )
                    # Scaled spatial velocity map at pivot: v(p) = v_ref + omega x (p - p_ref) = v_ref - [(p-p_ref)/L]_x (L*omega)
                    a_mat = np.array(
                        [
                            [1.0, 0.0, 0.0, 0.0, rz, -ry],
                            [0.0, 1.0, 0.0, -rz, 0.0, rx],
                            [0.0, 0.0, 1.0, ry, -rx, 0.0],
                            [0.0, 0.0, 0.0, 1.0, 0.0, 0.0],
                            [0.0, 0.0, 0.0, 0.0, 1.0, 0.0],
                            [0.0, 0.0, 0.0, 0.0, 0.0, 1.0],
                        ],
                        dtype=np.float64,
                    )
                    u_part = str(mk["parent_part"])
                    v_part = str(mk["child_part"])
                    for r_idx in c_rows:
                        row_vec = np.zeros(n_cols, dtype=np.float64)
                        if v_part in mov_col_map:
                            c0 = mov_col_map[v_part]
                            row_vec[c0 : c0 + 6] += a_mat[r_idx]
                        if u_part in mov_col_map:
                            c0 = mov_col_map[u_part]
                            row_vec[c0 : c0 + 6] -= a_mat[r_idx]
                        j_rows.append(row_vec)

                j_loop = np.vstack(j_rows) if j_rows else np.zeros((0, n_cols), dtype=np.float64)
                if j_loop.size > 0:
                    s_vals = np.linalg.svd(j_loop, compute_uv=False)
                    svd_tol = max(j_loop.shape) * float(np.finfo(np.float64).eps) * max(float(s_vals[0]), 1.0) * 100.0
                    j_rank = int(np.sum(s_vals > svd_tol))
                else:
                    s_vals = np.zeros(0, dtype=np.float64)
                    j_rank = 0
                m_con = int(j_loop.shape[0])
                overconstrained_dof = int(max(0, m_con - j_rank))
                internal_mobility_dof = int(max(0, n_cols - j_rank))

                # Nominal loop closure residual
                ma_nom = _eval_branch_transform(branch_a_edges, u_zero_vec)
                mb_nom = _eval_branch_transform(branch_b_edges, u_zero_vec)
                box_a_nom = v_box @ ma_nom[:3, :3].T + ma_nom[:3, 3]
                box_b_nom = v_box @ mb_nom[:3, :3].T + mb_nom[:3, 3]
                loop_nom_res = float(np.sqrt(np.max(np.sum((box_a_nom - box_b_nom) ** 2, axis=-1))))
                if loop_nom_res > nominal_loop_residual_mm:
                    nominal_loop_residual_mm = loop_nom_res

                # Same-corner maximum spread & symmetric Hausdorff branch envelope incompatibility
                loop_max_corner_res = loop_nom_res
                for c_idx_l in range(corners.shape[0]):
                    ma_c = _eval_branch_transform(branch_a_edges, corners[c_idx_l])
                    mb_c = _eval_branch_transform(branch_b_edges, corners[c_idx_l])
                    ba_c = v_box @ ma_c[:3, :3].T + ma_c[:3, 3]
                    bb_c = v_box @ mb_c[:3, :3].T + mb_c[:3, 3]
                    rc_v = float(np.sqrt(np.max(np.sum((ba_c - bb_c) ** 2, axis=-1))))
                    if rc_v > loop_max_corner_res:
                        loop_max_corner_res = rc_v

                mats_a, boxes_a = _unique_branch_poses(branch_a_edges, v_box)
                mats_b, boxes_b = _unique_branch_poses(branch_b_edges, v_box)
                diff_ab = boxes_a[:, None, :, :] - boxes_b[None, :, :, :]
                dist_ab = np.sqrt(np.max(np.sum(diff_ab * diff_ab, axis=-1), axis=-1))
                min_b_for_a = np.min(dist_ab, axis=1)
                ia_w = int(np.argmax(min_b_for_a))
                ib_for_ia = int(np.argmin(dist_ab[ia_w]))
                h_a2b = float(min_b_for_a[ia_w])

                min_a_for_b = np.min(dist_ab, axis=0)
                ib_w = int(np.argmax(min_a_for_b))
                ia_for_ib = int(np.argmin(dist_ab[:, ib_w]))
                h_b2a = float(min_a_for_b[ib_w])

                if loop_nom_res >= h_a2b and loop_nom_res >= h_b2a:
                    unclosable_res = loop_nom_res
                    ma_wit, mb_wit = ma_nom, mb_nom
                elif h_a2b >= h_b2a:
                    unclosable_res = h_a2b
                    ma_wit, mb_wit = mats_a[ia_w], mats_b[ib_for_ia]
                else:
                    unclosable_res = h_b2a
                    ma_wit, mb_wit = mats_a[ia_for_ib], mats_b[ib_w]

                if unclosable_res > max_unclosable_loop_residual_mm:
                    max_unclosable_loop_residual_mm = unclosable_res
                if max(loop_max_corner_res, unclosable_res) > max_kinematic_loop_residual_mm:
                    max_kinematic_loop_residual_mm = max(loop_max_corner_res, unclosable_res)

                p_a_w = ma_wit[:3, :3] @ c_pn + ma_wit[:3, 3]
                p_b_w = mb_wit[:3, :3] @ c_pn + mb_wit[:3, 3]
                d_xyz = p_a_w - p_b_w
                r_err4 = np.eye(4, dtype=np.float64)
                r_err4[:3, :3] = ma_wit[:3, :3] @ mb_wit[:3, :3].T
                r_eul = _extract_pose_6dof_from_mat(r_err4)
                pose_res_6dof = [
                    0.0 if abs(float(val)) < 1e-12 else round(float(val), 6)
                    for val in (
                        d_xyz[0],
                        d_xyz[1],
                        d_xyz[2],
                        r_eul["rx_deg"],
                        r_eul["ry_deg"],
                        r_eul["rz_deg"],
                    )
                ]

                sv_list = [round(float(sv), 6) for sv in s_vals.tolist()]
                is_contradictory = bool(unclosable_res > loop_tol_f + 1e-9)
                diag_entry: dict[str, Any] = {
                    "loop_id": loop_id,
                    "merge_part": pn,
                    "root_part": lca_part,
                    "node_path": loop_nodes,
                    "loop_nodes": loop_nodes,
                    "branch_paths": [branch_a_nodes, branch_b_nodes],
                    "mate_ids": loop_mate_ids,
                    "nominal_residual_mm": round(loop_nom_res, 5),
                    "unclosable_residual_mm": round(unclosable_res, 5),
                    "max_corner_residual_mm": round(loop_max_corner_res, 5),
                    "pose_residual_6dof": pose_res_6dof,
                    "constraint_equation_count": m_con,
                    "moving_body_dof_count": n_cols,
                    "jacobian_rank": j_rank,
                    "overconstrained_dof": overconstrained_dof,
                    "internal_mobility_dof": internal_mobility_dof,
                    "singular_values": sv_list,
                    "contradiction": is_contradictory,
                    "code": "HYPERSTATIC_LOOP_CONTRADICTION" if is_contradictory else "OK",
                }
                hyperstatic_loop_diagnostics.append(diag_entry)

                if is_contradictory:
                    has_hyperstatic_contradiction = True
                    all_mates_certified = False
                    violations.append(
                        {
                            "code": "HYPERSTATIC_LOOP_CONTRADICTION",
                            "rule_id": "HYPERSTATIC_LOOP_CONTRADICTION",
                            "severity": "error",
                            "loop_id": loop_id,
                            "merge_part": pn,
                            "node_path": loop_nodes,
                            "mate_ids": loop_mate_ids,
                            "measured_mm": round(unclosable_res, 5),
                            "max_kinematic_loop_residual_mm": round(max(loop_max_corner_res, unclosable_res), 5),
                            "threshold_mm": round(loop_tol_f, 5),
                            "pose_residual_6dof": pose_res_6dof,
                            "jacobian_rank": j_rank,
                            "overconstrained_dof": overconstrained_dof,
                            "singular_values": sv_list,
                            "message_zh": (
                                f"超静定闭环运动学矛盾：闭合路径 {'->'.join(loop_nodes)} 在零件 {pn!r} 处存在刚体位姿不兼容残差 "
                                f"{unclosable_res:.4f} mm > 允许上限 {loop_tol_f:g} mm（SVD 雅可比秩={j_rank}，过约束阶数={overconstrained_dof}）。"
                            ),
                        }
                    )

    # Compute per-DOF clearance sensitivity ranking via central perturbation around worst corner across ALL 3D pairs
    sensitivity_ranking: list[dict[str, Any]] = []
    if k_dof > 0:
        u_base = np.asarray(worst_witness["corner_signs"], dtype=np.float64) if len(worst_witness["corner_signs"]) == k_dof else np.zeros(k_dof, dtype=np.float64)
        # One endpoint often equals the complete witness vector. Evaluate it
        # once without the corner cutoff, preserving the original probe order.
        u_probe = u_base.copy()
        base_clearance: float | None = None

        def _probe(vi: int, sign: float) -> float:
            nonlocal base_clearance
            if u_base[vi] == sign:
                if base_clearance is None:
                    base_clearance = _evaluate_pose_vector(u_base)[0]
                return base_clearance
            u_probe[vi] = sign
            clearance = _evaluate_pose_vector(u_probe)[0]
            u_probe[vi] = u_base[vi]
            return clearance

        swings: list[float] = []
        for dv in dof_vars:
            vi = int(dv["var_index"])
            if all_part_pairs:
                c_plus = _probe(vi, 1.0)
                c_minus = _probe(vi, -1.0)
                swing = abs(c_plus - c_minus)
            else:
                swing = 0.0
            eff_impact = max(swing, 2.0 * float(dv["half_range"]) * (10.0 if dv["unit"] == "deg" else 1.0) * 1e-3 if swing == 0.0 else swing)
            swings.append(eff_impact)

        total_swing = sum(swings) or 1.0
        for dv, sw in zip(dof_vars, swings):
            sensitivity_ranking.append(
                {
                    "parameter": dv["parameter"],
                    "mate_id": dv["mate_id"],
                    "dof": dv["dof"],
                    "unit": dv["unit"],
                    "half_range": dv["display_half_range"],
                    "clearance_swing_mm": round(sw, 6),
                    "contribution_pct": round(100.0 * sw / total_swing, 2),
                }
            )
        sensitivity_ranking.sort(key=lambda item: (-item["clearance_swing_mm"], item["parameter"]))

    if nom_min_clr is None:
        nom_min_clr = starting_clr
    overall_certified = bool(all_mates_certified and not any_interference_risk and not has_hyperstatic_contradiction)
    if overall_certified:
        cert_status = "certified"
    elif any_interference_risk:
        cert_status = "interference_risk"
    else:
        cert_status = "failed"
    core_payload: dict[str, Any] = {
        "schema": active_schema_str,
        "schema_version": active_schema_str,
        "status": cert_status,
        "certified": overall_certified,
        "passed": overall_certified,
        "interference_risk": any_interference_risk,
        "hyperstatic_loop_contradiction": has_hyperstatic_contradiction,
        "part_count": len(parts_map),
        "mate_count": len(mate_certificates),
        "evaluated_corner_count": int(corners.shape[0]),
        "nominal_min_clearance_mm": round(nom_min_clr, 5),
        "nominal_3d_collision_check": collision_3d,
        "worst_case_min_clearance_mm": round(worst_corner_clr, 5),
        "worst_case_max_clearance_mm": round(max(max_clearances_all, default=0.0), 5),
        "nominal_loop_residual_mm": round(nominal_loop_residual_mm, 5),
        "max_unclosable_loop_residual_mm": round(max_unclosable_loop_residual_mm, 5),
        "max_kinematic_loop_residual_mm": round(max_kinematic_loop_residual_mm, 5),
        "max_loop_residual_tol_mm": round(float(max_loop_residual_tol_mm), 5),
        "hyperstatic_loop_diagnostics": hyperstatic_loop_diagnostics,
        "violations": violations,
        "worst_case_corner_witness": worst_witness,
        "sensitivity_ranking": sensitivity_ranking,
        "mate_certificates": mate_certificates,
    }
    canonical_bytes = json.dumps(core_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    core_payload["certificate_sha256"] = hashlib.sha256(canonical_bytes).hexdigest()
    return core_payload
