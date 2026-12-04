"""Unified topological data model for multi-story building hot-water heating systems.

Serves as the single source of truth across floor plans, oblique axonometric system
diagrams, and equipment/material schedules so riser IDs, radiator counts, pipe
diameters, elevations, slopes, and valve counts never drift between sheets.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
from typing import Any, Literal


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
    bay_index: int  # 0..7 along X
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
    riser_ids = {r.riser_id for r in model.risers}

    if not riser_ids:
        issues.append({"code": "EMPTY_RISERS", "severity": "error", "message": "管网模型未包含任何立管组"})

    # 1. Check every radiator references a valid riser and has supply + return branch edges
    supp_branch_targets = {s.to_node for s in model.pipe_segments if s.role == "branch_supply"}
    retn_branch_sources = {s.from_node for s in model.pipe_segments if s.role == "branch_return"}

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

    # 2. Check no direct short-circuit edge between supply_main and return_main without a radiator
    supply_nodes = {s.from_node for s in model.pipe_segments if "supply" in s.role} | {
        s.to_node for s in model.pipe_segments if s.role in {"supply_main", "riser_supply"}
    }
    return_nodes = {s.to_node for s in model.pipe_segments if "return" in s.role} | {
        s.from_node for s in model.pipe_segments if s.role in {"return_main", "total_return_main", "riser_return"}
    }
    short_nodes = (supply_nodes & return_nodes) - {"THERMAL_ENTRANCE"}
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
