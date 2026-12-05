"""Unified topological data model for multi-story building hot-water heating systems.

Serves as the single source of truth across floor plans, oblique axonometric system
diagrams, and equipment/material schedules so riser IDs, radiator counts, pipe
diameters, elevations, slopes, and valve counts never drift between sheets.
"""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
import json
import math
from pathlib import Path
import re
from statistics import median
from typing import Any, Literal

_FLOOR_ZH_MAP: dict[int, str] = {
    1: "首层",
    2: "二层",
    3: "三层",
    4: "四层",
    5: "五层",
    6: "六层",
    7: "七层",
    8: "八层",
    9: "九层",
    10: "十层",
}


def floor_number_zh(floor_num: int) -> str:
    return _FLOOR_ZH_MAP.get(int(floor_num), f"{int(floor_num)}层")


@dataclass(frozen=True, slots=True)
class RadiatorGroupNode:
    """One physical radiator assembly (or paired series assemblies) served by a riser on a floor."""

    node_id: str
    floor: int
    room_id: str
    room_name: str
    riser_id: str
    model: str
    total_sections: int
    group_sections: tuple[int, ...]
    x_mm: float  # relative to building_origin_mm[0]
    y_mm: float  # relative to building_origin_mm[1]
    z_floor_m: float
    orientation: Literal["horizontal", "vertical"] = "horizontal"
    is_corridor: bool = False
    branch_dn: str = "DN15"
    has_trv: bool = True
    has_lockshield: bool = True
    has_manual_air_vent: bool = True


@dataclass(frozen=True, slots=True)
class RiserGroupNode:
    """One vertical supply + return double-pipe riser pair (`L1`..`Ln`)."""

    riser_id: str
    position_label: str
    room_range: str
    side: Literal["north", "south", "west_end", "east_end"]
    bay_index: int  # 0..N-1 along X
    x_mm: float  # midpoint relative to building_origin_mm[0]
    y_mm: float  # midpoint relative to building_origin_mm[1]
    supply_offset_dx_mm: float
    return_offset_dx_mm: float
    floors_served: tuple[int, ...]
    heat_load_w: int
    flow_kg_h: int
    total_room_sections: int
    sections_by_floor: dict[str, int]
    diameters_by_segment: dict[str, str]  # e.g. "5F_to_4F": "DN20"
    loop_dp_kpa: float
    balancing_dp_pa: int
    balancing_valve_dn: str = "DN20"
    has_top_air_vent: bool = True
    has_bottom_drain: bool = True


@dataclass(frozen=True, slots=True)
class PipeSegmentEdge:
    """Directed 3D pipe segment in the unified heating network."""

    segment_id: str
    role: Literal[
        "entrance_supply_riser",
        "supply_main",
        "return_main",
        "total_return_main",
        "riser_supply",
        "riser_return",
        "branch_supply",
        "branch_return",
        "expansion_pipe",
    ]
    dn: str
    start_xyz_mm: tuple[float, float, float]
    end_xyz_mm: tuple[float, float, float]
    nominal_length_m: float
    flow_kg_h: int
    slope: float = 0.003
    slope_direction: str = "east"
    from_node: str = ""
    to_node: str = ""
    floor_visibility: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class SpecialtyDeviceNode:
    """Valves, compensators, anchors, air vents, drains, pumps, expansion tank, or entrance unit."""

    device_id: str
    kind: Literal[
        "thermal_entrance",
        "circulating_pump",
        "expansion_tank",
        "square_compensator",
        "fixed_anchor",
        "air_vent",
        "drain_valve",
        "balancing_valve",
        "gate_valve",
    ]
    name_zh: str
    spec: str
    quantity: int
    floor: int
    xyz_mm: tuple[float, float, float]
    host_segment_id: str = ""


@dataclass(frozen=True, slots=True)
class ScheduleEntry:
    seq: int
    category: str
    name: str
    spec: str
    unit: str
    quantity: str
    remark: str


@dataclass(slots=True)
class HeatingNetworkModel:
    """Complete single-source-of-truth HVAC heating model."""

    schema: str
    project_name: str
    organization: str
    advisors: str
    design_standard: str
    parameters: dict[str, Any]
    building_grid: dict[str, Any]
    risers: list[RiserGroupNode] = field(default_factory=list)
    radiators: list[RadiatorGroupNode] = field(default_factory=list)
    pipe_segments: list[PipeSegmentEdge] = field(default_factory=list)
    devices: list[SpecialtyDeviceNode] = field(default_factory=list)
    schedule_entries: list[ScheduleEntry] = field(default_factory=list)
    design_notes: list[str] = field(default_factory=list)
    discrepancy_notes: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def save_json(self, path: Path) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        return out

    # ------------------------------------------------------------------
    # Dynamic model-derived metadata helpers (zero project hardcoding)
    # ------------------------------------------------------------------
    def inferred_floors(self) -> list[int]:
        """Return sorted building floor numbers derived from radiators, risers, or building_grid."""
        flrs = {int(rad.floor) for rad in self.radiators} | {
            int(f) for r in self.risers for f in r.floors_served
        }
        if not flrs:
            for k in (self.building_grid.get("floors") or {}):
                m = re.fullmatch(r"(\d+)F", str(k).strip(), flags=re.IGNORECASE)
                if m:
                    flrs.add(int(m.group(1)))
        return sorted(flrs) if flrs else [1]

    def inferred_floor_elevations_m(self) -> tuple[list[tuple[int, float]], float, float]:
        """Return `(sorted [(floor_int, z_m), ...], story_height_m, roof_elevation_m)` from model data."""
        floors = self.inferred_floors()
        known_z: dict[int, float] = {}
        for fl in floors:
            zs = [float(rad.z_floor_m) for rad in self.radiators if rad.floor == fl]
            if zs:
                known_z[fl] = round(min(zs), 3)

        explicit_sh = self.parameters.get("story_height_m")
        if explicit_sh is not None and float(explicit_sh) > 0:
            story_h = float(explicit_sh)
        elif len(known_z) >= 2:
            k_sorted = sorted(known_z)
            diffs = [
                (known_z[k_sorted[i + 1]] - known_z[k_sorted[i]]) / max(1, k_sorted[i + 1] - k_sorted[i])
                for i in range(len(k_sorted) - 1)
                if known_z[k_sorted[i + 1]] > known_z[k_sorted[i]]
            ]
            story_h = round(float(median(diffs)), 3) if diffs else 3.3
        else:
            story_h = 3.3

        base_fl = floors[0]
        base_z = known_z.get(base_fl, 0.0)
        elev_list: list[tuple[int, float]] = []
        for fl in floors:
            z_val = known_z.get(fl, round(base_z + (fl - base_fl) * story_h, 3))
            elev_list.append((fl, z_val))

        max_fl_z = elev_list[-1][1] if elev_list else 0.0
        explicit_roof = self.parameters.get("roof_elevation_m")
        roof_z = round(float(explicit_roof) if explicit_roof is not None else (max_fl_z + story_h), 3)
        return elev_list, story_h, roof_z

    def riser_span_label(self) -> str:
        """Return concise riser range label such as `L1～L16` or `L1～L2`."""
        if not self.risers:
            return ""
        if len(self.risers) == 1:
            return self.risers[0].riser_id
        return f"{self.risers[0].riser_id}～{self.risers[-1].riser_id}"

    def inferred_entrance_supply_dn(self) -> str:
        """Infer main entrance supply riser nominal diameter from `parameters` or `pipe_segments`."""
        explicit = str(self.parameters.get("entrance_supply_dn") or "").strip()
        if explicit:
            return explicit
        for seg in self.pipe_segments:
            if seg.role == "entrance_supply_riser" and seg.dn:
                return seg.dn
        for seg in self.pipe_segments:
            if seg.role == "supply_main" and seg.from_node == "THERMAL_ENTRANCE" and seg.dn:
                return seg.dn
        for seg in self.pipe_segments:
            if seg.role == "supply_main" and seg.dn:
                return seg.dn
        return "DN50"

    def inferred_pipe_dns_by_role(self, *roles: str) -> list[str]:
        """Return sorted unique `DN*` values across matching `pipe_segments`."""
        role_set = set(roles)
        return sorted({seg.dn for seg in self.pipe_segments if seg.role in role_set and seg.dn})

    def inferred_branch_dns(self) -> list[str]:
        """Return sorted unique radiator branch nominal diameters from `pipe_segments` or `radiators`."""
        seg_dns = self.inferred_pipe_dns_by_role("branch_supply", "branch_return")
        if seg_dns:
            return seg_dns
        rad_dns = sorted({rad.branch_dn for rad in self.radiators if rad.branch_dn})
        return rad_dns or ["DN15"]

    def inferred_riser_dns(self) -> list[str]:
        """Return sorted unique vertical riser nominal diameters from `pipe_segments` or `risers`."""
        seg_dns = self.inferred_pipe_dns_by_role("riser_supply", "riser_return")
        if seg_dns:
            return seg_dns
        r_dns = sorted({dn for r in self.risers for dn in r.diameters_by_segment.values() if dn})
        return r_dns

    def find_device(self, kind: str) -> SpecialtyDeviceNode | None:
        for dev in self.devices:
            if dev.kind == kind:
                return dev
        return None

    def find_main_air_vent(self) -> SpecialtyDeviceNode | None:
        for dev in self.devices:
            if dev.kind == "air_vent" and not dev.host_segment_id.endswith("-SUPP"):
                return dev
        return self.find_device("air_vent")

    def format_expansion_tank_labels(self) -> tuple[str, str, float | None]:
        """Return `(title_label, detail_label, z_bottom_m)` derived from `expansion_tank` device or parameters."""
        dev = self.find_device("expansion_tank")
        if dev is not None:
            z_m = round(float(dev.xyz_mm[2]) / 1000.0, 3)
            spec_s = dev.spec.strip()
            if "(" in spec_s and spec_s.endswith(")"):
                head, tail = spec_s.split("(", 1)
                head_clean = head.replace("有效容积", "").strip()
                title = f"{dev.name_zh} {head_clean}".strip() if head_clean else dev.name_zh
                detail = f"({tail}"
            else:
                title = f"{dev.name_zh} {spec_s}".strip()
                detail = f"(底标高{z_m:+.3f}m)"
            return title, detail, z_m
        lbl = str(self.parameters.get("expansion_tank_label") or "系统高位定压装置")
        dtl = str(self.parameters.get("expansion_tank_detail") or "(详系统设计说明)")
        return lbl, dtl, None

    def effective_heat_load_kw(self) -> float:
        """Return total system heat load $Q$ in kW from `parameters` or summed riser loads."""
        raw_q = self.parameters.get("total_heat_load_kw")
        if raw_q is not None:
            try:
                q_val = float(raw_q)
                if math.isfinite(q_val) and q_val > 0.0:
                    return q_val
            except (TypeError, ValueError):
                pass
        sum_w = sum(float(r.heat_load_w) for r in self.risers if r.heat_load_w > 0)
        return round(sum_w / 1000.0, 3) if sum_w > 0.0 else 0.0

    def computed_thermal_flow_kg_h(self) -> float:
        """Compute canonical thermal balance mass flow $G = \\frac{3600 \\cdot Q_{\\text{kW}}}{4.187 \\cdot (t_g - t_h)}$ (kg/h)."""
        try:
            tg = float(self.parameters.get("supply_temp_c", 75.0))
            th = float(self.parameters.get("return_temp_c", 50.0))
        except (TypeError, ValueError):
            return 0.0
        dt = tg - th
        q_kw = self.effective_heat_load_kw()
        if math.isfinite(dt) and dt > 0.0 and q_kw > 0.0:
            return (3600.0 * q_kw) / (4.187 * dt)
        return 0.0

    def effective_design_flow_kg_h(self) -> int:
        """Return thermally balanced design flow $G$ (kg/h), preferring $G = \\frac{3600 Q}{4.187 \\Delta t}$ when $Q, \\Delta t > 0$."""
        g_calc = self.computed_thermal_flow_kg_h()
        if g_calc > 0.0:
            return int(round(g_calc))
        raw_g = self.parameters.get("design_flow_kg_h")
        if raw_g is not None:
            try:
                gv = float(raw_g)
                if math.isfinite(gv) and gv > 0.0:
                    return int(round(gv))
            except (TypeError, ValueError):
                pass
        sum_r_flow = sum(int(r.flow_kg_h) for r in self.risers if r.flow_kg_h > 0)
        return sum_r_flow if sum_r_flow > 0 else 0

    def format_pump_dynamic_spec(self) -> str:
        """Format pump flow/head dynamically from `circulating_pump` device or $G = \\frac{3600 Q}{4.187 \\Delta t}$."""
        pump_dev = self.find_device("circulating_pump")
        if pump_dev is not None and pump_dev.spec.strip():
            return pump_dev.spec.strip()
        g_kgh = self.effective_design_flow_kg_h()
        dp_kpa = 0.0
        try:
            dp_kpa = float(self.parameters.get("most_unfavorable_dp_kpa") or 0.0)
        except (TypeError, ValueError):
            dp_kpa = 0.0
        if g_kgh > 0:
            q_m3h = g_kgh / 1000.0
            head_part = f", H={round((dp_kpa / 9.81) * 1.15, 1):g}m" if dp_kpa > 0 else ""
            return f"G={g_kgh}kg/h (Q={q_m3h:.2f}m³/h{head_part})"
        return "循环动力装置"

    def format_thermal_entrance_labels(self) -> tuple[str, str]:
        """Return `(entrance_label, pump_label)` for floor-plan callouts derived from `devices` & $G = \\frac{3600 Q}{4.187 \\Delta t}$."""
        tg = float(self.parameters.get("supply_temp_c", 75.0))
        th = float(self.parameters.get("return_temp_c", 50.0))
        g_kgh = self.effective_design_flow_kg_h()
        ent_dev = self.find_device("thermal_entrance")
        if ent_dev is not None:
            ent_lbl = f"{ent_dev.name_zh}({ent_dev.spec})" if ent_dev.spec else f"{ent_dev.name_zh}({tg:g}/{th:g}℃)"
        else:
            ent_lbl = str(
                self.parameters.get("thermal_entrance_label")
                or (f"热力入口装置({tg:g}/{th:g}℃, G={g_kgh}kg/h)" if g_kgh > 0 else f"热力入口装置({tg:g}/{th:g}℃)")
            )

        pump_dev = self.find_device("circulating_pump")
        if pump_dev is not None:
            qty_s = f"{pump_dev.quantity}台" if pump_dev.quantity > 0 else ""
            p_spec = self.format_pump_dynamic_spec()
            pump_lbl = f"{pump_dev.name_zh}{qty_s}({p_spec})" if p_spec else f"{pump_dev.name_zh}{qty_s}"
        elif self.parameters.get("pump_label"):
            pump_lbl = str(self.parameters["pump_label"])
        else:
            pump_lbl = f"设计循环流量 G={g_kgh}kg/h (Q={g_kgh / 1000.0:.2f}m³/h)" if g_kgh > 0 else "热力入口接外网供回水干管"
        return ent_lbl, pump_lbl

    def format_total_return_main_callout(self, *, for_axonometric: bool = False) -> str:
        """Format reverse-return total main callout dynamically from `total_return_main` & `return_main` edges."""
        tot_segs = [s for s in self.pipe_segments if s.role == "total_return_main"]
        retn_segs = [s for s in self.pipe_segments if s.role == "return_main"]
        th = self.parameters.get("return_temp_c", 50)
        if tot_segs:
            z_seg = tot_segs[0]
            z_id = z_seg.segment_id
            z_dn = z_seg.dn
            z_len = z_seg.nominal_length_m
            z_slp = z_seg.slope
            z_elev = z_seg.start_xyz_mm[2] / 1000.0
        else:
            z_id = "Z1"
            z_dn = retn_segs[-1].dn if retn_segs else self.inferred_entrance_supply_dn()
            b_len = float(self.building_grid.get("building_length_mm", 0.0))
            z_len = round(b_len / 1000.0, 1) if b_len > 0 else 0.0
            z_slp = retn_segs[0].slope if retn_segs else 0.003
            z_elev = (retn_segs[0].start_xyz_mm[2] / 1000.0) if retn_segs else -0.65

        len_part = f"L={z_len:g}m, " if z_len > 0 else ""
        if not for_axonometric:
            return f"总回水管 {z_id}: {z_dn} ({len_part}i={z_slp:g} 同程折返, 标高{z_elev:+.3f})"

        retn_span = (
            f"{retn_segs[0].segment_id}～{retn_segs[-1].segment_id}"
            if len(retn_segs) >= 2
            else (retn_segs[0].segment_id if retn_segs else "回水干管")
        )
        retn_elev = (retn_segs[0].start_xyz_mm[2] / 1000.0) if retn_segs else z_elev
        return (
            f"同程折返总回水管 {z_id}: {z_dn}, {len_part}{th:g}℃ "
            f"(标高{z_elev:+.3f}, i={z_slp:g} 坡向入口；回水干管{retn_span}标高{retn_elev:+.3f})"
        )

    @classmethod
    def load_json(cls, path: Path) -> "HeatingNetworkModel":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "HeatingNetworkModel":
        return cls(
            schema=str(raw["schema"]),
            project_name=str(raw["project_name"]),
            organization=str(raw["organization"]),
            advisors=str(raw.get("advisors", "")),
            design_standard=str(raw.get("design_standard", "GB/T 50114-2010")),
            parameters=dict(raw["parameters"]),
            building_grid=dict(raw["building_grid"]),
            risers=[
                RiserGroupNode(
                    riser_id=r["riser_id"],
                    position_label=r["position_label"],
                    room_range=r["room_range"],
                    side=r["side"],
                    bay_index=int(r["bay_index"]),
                    x_mm=float(r["x_mm"]),
                    y_mm=float(r["y_mm"]),
                    supply_offset_dx_mm=float(r["supply_offset_dx_mm"]),
                    return_offset_dx_mm=float(r["return_offset_dx_mm"]),
                    floors_served=tuple(int(v) for v in r["floors_served"]),
                    heat_load_w=int(r["heat_load_w"]),
                    flow_kg_h=int(r["flow_kg_h"]),
                    total_room_sections=int(r["total_room_sections"]),
                    sections_by_floor={str(k): int(v) for k, v in r["sections_by_floor"].items()},
                    diameters_by_segment={str(k): str(v) for k, v in r["diameters_by_segment"].items()},
                    loop_dp_kpa=float(r["loop_dp_kpa"]),
                    balancing_dp_pa=int(r["balancing_dp_pa"]),
                    balancing_valve_dn=str(r.get("balancing_valve_dn", "DN20")),
                    has_top_air_vent=bool(r.get("has_top_air_vent", True)),
                    has_bottom_drain=bool(r.get("has_bottom_drain", True)),
                )
                for r in raw.get("risers", [])
            ],
            radiators=[
                RadiatorGroupNode(
                    node_id=rad["node_id"],
                    floor=int(rad["floor"]),
                    room_id=str(rad["room_id"]),
                    room_name=str(rad["room_name"]),
                    riser_id=str(rad["riser_id"]),
                    model=str(rad["model"]),
                    total_sections=int(rad["total_sections"]),
                    group_sections=tuple(int(g) for g in rad["group_sections"]),
                    x_mm=float(rad["x_mm"]),
                    y_mm=float(rad["y_mm"]),
                    z_floor_m=float(rad["z_floor_m"]),
                    orientation=rad.get("orientation", "horizontal"),
                    is_corridor=bool(rad.get("is_corridor", False)),
                    branch_dn=str(rad.get("branch_dn", "DN15")),
                    has_trv=bool(rad.get("has_trv", True)),
                    has_lockshield=bool(rad.get("has_lockshield", True)),
                    has_manual_air_vent=bool(rad.get("has_manual_air_vent", True)),
                )
                for rad in raw.get("radiators", [])
            ],
            pipe_segments=[
                PipeSegmentEdge(
                    segment_id=seg["segment_id"],
                    role=seg["role"],
                    dn=str(seg["dn"]),
                    start_xyz_mm=tuple(float(v) for v in seg["start_xyz_mm"]),
                    end_xyz_mm=tuple(float(v) for v in seg["end_xyz_mm"]),
                    nominal_length_m=float(seg["nominal_length_m"]),
                    flow_kg_h=int(seg["flow_kg_h"]),
                    slope=float(seg.get("slope", 0.003)),
                    slope_direction=str(seg.get("slope_direction", "east")),
                    from_node=str(seg.get("from_node", "")),
                    to_node=str(seg.get("to_node", "")),
                    floor_visibility=tuple(int(v) for v in seg.get("floor_visibility", ())),
                )
                for seg in raw.get("pipe_segments", [])
            ],
            devices=[
                SpecialtyDeviceNode(
                    device_id=dev["device_id"],
                    kind=dev["kind"],
                    name_zh=str(dev["name_zh"]),
                    spec=str(dev["spec"]),
                    quantity=int(dev["quantity"]),
                    floor=int(dev["floor"]),
                    xyz_mm=tuple(float(v) for v in dev["xyz_mm"]),
                    host_segment_id=str(dev.get("host_segment_id", "")),
                )
                for dev in raw.get("devices", [])
            ],
            schedule_entries=[ScheduleEntry(**entry) for entry in raw.get("schedule_entries", [])],
            design_notes=list(raw.get("design_notes", [])),
            discrepancy_notes=list(raw.get("discrepancy_notes", [])),
        )


def validate_heating_network_model(model: HeatingNetworkModel) -> dict[str, Any]:
    """Verify topological completeness, conservation of radiator sections/groups, and loop integrity."""
    issues: list[dict[str, Any]] = []
    riser_ids = {r.riser_id for r in model.risers if r.riser_id}
    radiator_ids = {rad.node_id for rad in model.radiators if rad.node_id}

    if not riser_ids:
        issues.append({"code": "EMPTY_RISERS", "severity": "error", "message": "管网模型未包含任何立管组"})

    # 0. Enforce strict thermodynamic temperature gradient (`supply_temp_c > return_temp_c`)
    try:
        tg_val = float(model.parameters.get("supply_temp_c", 75.0))
        th_val = float(model.parameters.get("return_temp_c", 50.0))
    except (TypeError, ValueError):
        tg_val, th_val = float("nan"), float("nan")
    if not (math.isfinite(tg_val) and math.isfinite(th_val)) or tg_val <= th_val:
        issues.append(
            {
                "code": "INVALID_SUPPLY_RETURN_TEMP",
                "severity": "error",
                "supply_temp_c": tg_val,
                "return_temp_c": th_val,
                "message": f"供回水温度倒置或温差为零（供水 {tg_val}℃ <= 回水 {th_val}℃），违反热力学传热守恒",
            }
        )

    # 1. Check every radiator references a valid riser and has supply + return branch edges
    supp_branch_targets = {s.to_node for s in model.pipe_segments if s.role == "branch_supply" and s.to_node}
    retn_branch_sources = {s.from_node for s in model.pipe_segments if s.role == "branch_return" and s.from_node}

    for rad in model.radiators:
        if rad.riser_id not in riser_ids:
            issues.append(
                {
                    "code": "ORPHAN_RADIATOR_RISER",
                    "severity": "error",
                    "message": f"散热器 {rad.node_id} 引用了不存在的立管 {rad.riser_id}",
                }
            )
        if sum(rad.group_sections) != rad.total_sections:
            issues.append(
                {
                    "code": "RADIATOR_GROUP_SUM_MISMATCH",
                    "severity": "error",
                    "message": f"散热器 {rad.node_id} 分组片数之和 {sum(rad.group_sections)} != 总片数 {rad.total_sections}",
                }
            )
        if rad.node_id not in supp_branch_targets or rad.node_id not in retn_branch_sources:
            issues.append(
                {
                    "code": "RADIATOR_MISSING_BRANCH_PIPE",
                    "severity": "error",
                    "message": f"散热器 {rad.node_id} 缺少供水或回水连接支管",
                }
            )

    # 2. Check no direct short-circuit edge between supply and return networks without a radiator
    #    (ignore empty "" node names; include non-radiator branch_supply.to_node / branch_return.from_node!)
    supply_nodes = (
        {s.from_node for s in model.pipe_segments if "supply" in s.role and s.from_node}
        | {
            s.to_node
            for s in model.pipe_segments
            if s.role in {"supply_main", "riser_supply", "entrance_supply_riser"} and s.to_node
        }
        | {
            s.to_node
            for s in model.pipe_segments
            if s.role == "branch_supply" and s.to_node and s.to_node not in radiator_ids
        }
    )
    return_nodes = (
        {s.to_node for s in model.pipe_segments if "return" in s.role and s.to_node}
        | {
            s.from_node
            for s in model.pipe_segments
            if s.role in {"return_main", "total_return_main", "riser_return"} and s.from_node
        }
        | {
            s.from_node
            for s in model.pipe_segments
            if s.role == "branch_return" and s.from_node and s.from_node not in radiator_ids
        }
    )
    short_nodes = (supply_nodes & return_nodes) - {"THERMAL_ENTRANCE", ""}
    if short_nodes:
        issues.append(
            {
                "code": "SUPPLY_RETURN_SHORT_CIRCUIT",
                "severity": "error",
                "message": f"检测到供回水管网在非末端节点直接短接：{sorted(short_nodes)}",
            }
        )

    # 3. Check section & group totals against declared parameters
    calc_total_sections = sum(rad.total_sections for rad in model.radiators)
    calc_total_groups = sum(len(rad.group_sections) for rad in model.radiators)
    expected_sections = int(model.parameters.get("total_radiator_sections", calc_total_sections))
    expected_groups = int(model.parameters.get("total_radiator_groups", calc_total_groups))
    if calc_total_sections != expected_sections:
        issues.append(
            {
                "code": "TOTAL_SECTIONS_MISMATCH",
                "severity": "error",
                "message": f"模型散热器总片数 ({calc_total_sections}) 与设计目标 ({expected_sections}) 不一致",
            }
        )
    if calc_total_groups != expected_groups:
        issues.append(
            {
                "code": "TOTAL_GROUPS_MISMATCH",
                "severity": "error",
                "message": f"模型散热器总组数 ({calc_total_groups}) 与设计目标 ({expected_groups}) 不一致",
            }
        )

    # 4. Check supply main, return main, and reverse-return total main existence
    roles_present = {s.role for s in model.pipe_segments}
    for req_role in ("supply_main", "return_main", "total_return_main", "riser_supply", "riser_return"):
        if req_role not in roles_present:
            issues.append(
                {
                    "code": "MISSING_PIPE_ROLE",
                    "severity": "error",
                    "message": f"管网缺少关键管段类别：{req_role}",
                }
            )

    # 5. Directed graph reachability from heat source (`THERMAL_ENTRANCE`) to every riser on BOTH supply and return paths
    if riser_ids and model.pipe_segments:
        supp_roles = {"entrance_supply_riser", "supply_main", "riser_supply", "branch_supply"}
        retn_roles = {"branch_return", "riser_return", "return_main", "total_return_main"}
        supp_adj: dict[str, set[str]] = {}
        supp_in_deg: dict[str, int] = {}
        retn_rev_adj: dict[str, set[str]] = {}
        retn_out_deg: dict[str, int] = {}
        all_named_nodes: set[str] = set()

        for seg in model.pipe_segments:
            u = (seg.from_node or "").strip()
            v = (seg.to_node or "").strip()
            if not u or not v:
                continue
            all_named_nodes.add(u)
            all_named_nodes.add(v)
            if seg.role in supp_roles:
                supp_adj.setdefault(u, set()).add(v)
                supp_in_deg.setdefault(u, 0)
                supp_in_deg[v] = supp_in_deg.get(v, 0) + 1
            if seg.role in retn_roles:
                retn_rev_adj.setdefault(v, set()).add(u)
                retn_out_deg.setdefault(v, 0)
                retn_out_deg[u] = retn_out_deg.get(u, 0) + 1

        if all_named_nodes:
            if "THERMAL_ENTRANCE" in all_named_nodes:
                supp_roots = ["THERMAL_ENTRANCE"]
                retn_sinks = ["THERMAL_ENTRANCE"]
            else:
                main_supp_nodes = {
                    (s.from_node or "").strip()
                    for s in model.pipe_segments
                    if s.role in {"entrance_supply_riser", "supply_main"} and (s.from_node or "").strip()
                }
                supp_roots = sorted(n for n in main_supp_nodes if supp_in_deg.get(n, 0) == 0)
                main_retn_nodes = {
                    (s.to_node or "").strip()
                    for s in model.pipe_segments
                    if s.role in {"total_return_main", "return_main"} and (s.to_node or "").strip()
                }
                retn_sinks = sorted(n for n in main_retn_nodes if retn_out_deg.get(n, 0) == 0)

            supp_reached: set[str] = set(supp_roots)
            q_s: deque[str] = deque(supp_roots)
            while q_s:
                cur_n = q_s.popleft()
                for nxt_n in supp_adj.get(cur_n, ()):
                    if nxt_n not in supp_reached:
                        supp_reached.add(nxt_n)
                        q_s.append(nxt_n)

            retn_reached: set[str] = set(retn_sinks)
            q_r: deque[str] = deque(retn_sinks)
            while q_r:
                cur_n = q_r.popleft()
                for prev_n in retn_rev_adj.get(cur_n, ()):
                    if prev_n not in retn_reached:
                        retn_reached.add(prev_n)
                        q_r.append(prev_n)

            island_risers: list[str] = []
            for r_node in model.risers:
                rid = r_node.riser_id
                r_pat = re.compile(rf"^{re.escape(rid)}(?:$|[_-].*)", re.IGNORECASE)
                r_cands = {n for n in all_named_nodes if r_pat.match(n)} | {
                    rad.node_id for rad in model.radiators if rad.riser_id == rid and rad.node_id
                }
                s_ok = bool(r_cands & supp_reached)
                r_ok = bool(r_cands & retn_reached)
                if not (s_ok and r_ok):
                    missing_dir = "供水与回水" if (not s_ok and not r_ok) else ("供水" if not s_ok else "回水")
                    island_risers.append(f"{rid}({missing_dir}不可达)")
            if island_risers:
                issues.append(
                    {
                        "code": "UNREACHABLE_ISLAND_RISER",
                        "severity": "error",
                        "unreachable_risers": island_risers,
                        "message": f"检测到从热源出发有向拓扑不可达的孤岛立管：{', '.join(island_risers)}",
                    }
                )

    errors = [i for i in issues if i["severity"] == "error"]
    return {
        "valid": len(errors) == 0,
        "riser_count": len(model.risers),
        "radiator_node_count": len(model.radiators),
        "total_radiator_groups": calc_total_groups,
        "total_radiator_sections": calc_total_sections,
        "pipe_segment_count": len(model.pipe_segments),
        "device_count": len(model.devices),
        "issues": issues,
    }
