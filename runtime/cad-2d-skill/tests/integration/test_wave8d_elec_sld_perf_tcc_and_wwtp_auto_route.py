"""Wave 8D (WP-8D) Integration, Performance & Flagship Innovation Test Suite.

Covers:
1. R9-P0-12: Electrical secondary schematic DXF netlist proof (`TWJ` isolated below `TBJ2(NC)`,
   zero parasitic `+KM -> HG -> TWJ -> TBJ1 -> TBJ-U -> -KM` anti-pumping latch-up on trip).
2. R9-P0-13 + R9-P0-14 + R9-P1-33: SLD layout collision/containment fixes across `单母分段->单母分段`
   (A4 3/4-tx & A3 3-level 3-tx), `3/2` paired outgoing transformers (`0F/2T`, `1F/3T`), 4-string
   `500/220/110kV` zero unbridged wire crossings, and A4 compact balance/dogleg/title-block/inner-frame.
3. R9-P1-31 + R9-P2-7 + Pillar 5b: `expected_topology='sectionalized'` missing-HV-breaker gate,
   `>=3`-segment stepped on-bus `LWPOLYLINE` piercing detection, and `containment_checks` gate.
4. Opt-O3: 10mm 2D spatial-hash `audit_electrical_sld` runtime `< 80 ms` on 30-feeder SLD (~50x speedup).
5. R9-P1-32 + R9-P2-9 + Innovation Pillar 4b: IEC 60909-0 §3.3.1 Eq. (4) rated LV winding voltage,
   governing max-duty breaker check under `fault_mode='min'`, non-integer `parallel_transformers` rejection,
   and `evaluate_iec60255_relay_coordination` (`SI`/`VI`/`EI`/`LTI` TCC curves, `CTI >= 0.30s`, auto-tuning).
6. R9-P1-34..36 + R9-P2-8,10 + Opt-O10b + Innovation Pillar 4d: Negated/gravity sewer classification,
   vertical riser mid-barrel `PIPE_3D_CLASH`, GB 50289 skew & reclaimed-water hierarchy, TR-BDF2 storm
   routing backflow/area/tide/Villemonte/overtopping invariants, sequential `"一次提升"`/`"二次提升"` & shallow
   suction floor clearance, and `auto_resolve_wwtp_yard_clashes` deterministic A* + vertical auto-routing.
7. R9-P2-1b + Opt-O10a: `cad_electrical_analysis` (`fault_mode`, `relay_coordination`), `cad_generate_wwtp`
   (`auto_route_yard`), `dxf_path`/`spec_path` aliases, and slimmed 42-tool MCP schema footprint.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import statistics
import time

import ezdxf
import pytest

from cad_skill_core.electrical.diagram_engine import draw_diagram, export_dxf
from cad_skill_core.electrical.short_circuit_and_secondary import (
    compute_short_circuit_and_breaker_check,
    evaluate_iec60255_relay_coordination,
    generate_secondary_control_dxf,
)
from cad_skill_core.electrical.sld import audit_electrical_sld, find_axis_crossings
from cad_skill_core.environmental.wwtp_drawings import generate_wwtp_hydraulic_bundle
from cad_skill_core.environmental.wwtp_yard_and_storm import (
    _bidirectional_weir_flow,
    audit_wwtp_yard_piping_3d,
    audit_yard_piping_clashes,
    auto_resolve_wwtp_yard_clashes,
    simulate_wwtp_dynamic_storm_routing,
)
from cad_skill_core.mcp.registry import call_mcp_tool, list_mcp_tools
from cad_skill_core.mcp.sandbox import MCPSandboxError, MCPWorkspaceSandbox


def _build_dxf_wire_netlist(dxf_path: Path):
    """Extract geometric Union-Find netlist directly from `WIRE`-layer LINE entities in DXF."""
    doc = ezdxf.readfile(dxf_path)
    wires = [
        ((round(e.dxf.start.x, 2), round(e.dxf.start.y, 2)), (round(e.dxf.end.x, 2), round(e.dxf.end.y, 2)))
        for e in doc.modelspace().query("LINE")
        if e.dxf.layer == "WIRE"
    ]
    pts: list[tuple[float, float]] = []

    def pt_id(pt: tuple[float, float]) -> int:
        for idx, q in enumerate(pts):
            if math.hypot(pt[0] - q[0], pt[1] - q[1]) < 0.05:
                return idx
        pts.append(pt)
        return len(pts) - 1

    parent: dict[int, int] = {}

    def find(x: int) -> int:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for p1, p2 in wires:
        ra, rb = find(pt_id(p1)), find(pt_id(p2))
        if ra != rb:
            parent[rb] = ra

    def net_of(pt: tuple[float, float]) -> int:
        return find(pt_id(pt))

    return net_of


def test_r9_p0_12_secondary_schematic_twj_isolated_from_tbj_holding_node(tmp_path: Path) -> None:
    """R9-P0-12: Prove via DXF geometric WIRE netlist that TWJ connects below TBJ2(NC) onto HQ/QF2
    and has ZERO copper path to TBJ1->TBJ-U holding node when SA(1-3) is open."""
    dxf_path = tmp_path / "secondary_anti_pumping.dxf"
    res = generate_secondary_control_dxf(dxf_path)
    assert res["status"] == "passed"
    assert "TBJ2(常闭)" not in res["anti_pumping_topology"]["twj_supervision_branch"]
    assert res["anti_pumping_topology"]["twj_supervision_branch"] == [
        "HG(绿灯)",
        "TWJ(跳位)",
        "DL/QF2(常闭)",
        "HQ(合闸线圈)",
    ]

    net_of = _build_dxf_wire_netlist(dxf_path)
    net_twj_bot = net_of((46.0, 188.0))
    net_tbj2_bot = net_of((75.0, 174.0))
    net_qf2_top = net_of((75.0, 152.0))
    net_sa13_bot = net_of((75.0, 210.0))
    net_tbj2_top = net_of((75.0, 184.0))
    net_tbj1_top = net_of((135.0, 176.0))

    # TWJ bottom must join the closing loop strictly BELOW TBJ2(NC) and ABOVE QF2/DL(NC):
    assert net_twj_bot == net_tbj2_bot == net_qf2_top
    # Anti-pumping voltage holding node (SA(1-3) bottom <-> TBJ2 top <-> TBJ1 top) stays intact:
    assert net_sa13_bot == net_tbj2_top == net_tbj1_top
    # CRITICAL ISOLATION: TWJ supervision node is completely disconnected from TBJ1/SA(1-3) holding node!
    assert net_twj_bot != net_tbj1_top


def test_r9_p0_13_and_p0_14_sld_multi_transformer_and_3_2_topologies(tmp_path: Path) -> None:
    """R9-P0-13 & R9-P0-14: Verify zero superimposed/colliding transformers and zero 4-string crossings."""
    # 1) A4 2-level 单母分段 -> 单母分段 with 3 and 4 transformers
    for nt in (3, 4):
        spec_a4 = {
            "title": f"A4 110/10kV {nt}主变单母分段",
            "sheet": {"width_mm": 297, "height_mm": 210},
            "voltage_levels": [
                {"name": "110kV", "bus": "单母分段", "feeders": 4, "transformers": nt},
                {"name": "10kV", "bus": "单母分段", "feeders": 6},
            ],
        }
        d_a4 = draw_diagram(spec_a4)
        p_a4 = tmp_path / f"sec2sec_{nt}tx_a4.dxf"
        export_dxf(d_a4, p_a4)
        tx_xs = sorted(
            round(
                next(e.data["x"] for e in d_a4.entities[st["start"] : st["end"]] if e.kind == "circle" and e.data["r"] >= 2.0),
                2,
            )
            for st in d_a4.stages
            if "tx" in st["key"]
        )
        assert len(tx_xs) == nt
        assert min(tx_xs[i + 1] - tx_xs[i] for i in range(len(tx_xs) - 1)) >= 13.0
        aud_a4 = audit_electrical_sld(p_a4, expected_transformers=nt, expected_topology=["sectionalized", "sectionalized"])
        assert aud_a4["status"] == "passed", aud_a4["connectivity_checks"]["issues"]
        assert aud_a4["equipment_checks"]["detected_transformer_count"] == nt
        assert aud_a4["connectivity_checks"]["cross_voltage_short_count"] == 0

    # 2) Standard A3 3-level 单母分段 -> 单母分段 -> 单母分段 with 3 transformers per inter-bus stage
    spec_a3 = {
        "title": "A3 110/35/10kV 3主变单母分段",
        "voltage_levels": [
            {"name": "110kV", "bus": "单母分段", "feeders": 3, "transformers": 3},
            {"name": "35kV", "bus": "单母分段", "feeders": 5, "transformers": 3},
            {"name": "10kV", "bus": "单母分段", "feeders": 7},
        ],
    }
    d_a3 = draw_diagram(spec_a3)
    p_a3 = tmp_path / "sec2sec_3lvl_3tx_a3.dxf"
    export_dxf(d_a3, p_a3)
    aud_a3 = audit_electrical_sld(
        p_a3, expected_transformers=6, expected_topology=["sectionalized", "sectionalized", "sectionalized"]
    )
    assert aud_a3["status"] == "passed", aud_a3["connectivity_checks"]["issues"]
    assert aud_a3["equipment_checks"]["detected_transformer_count"] == 6
    assert aud_a3["connectivity_checks"]["cross_voltage_short_count"] == 0

    # 3) 3/2 breaker outgoing transformers (`0F/2T` and `1F/3T`)
    for tag, nf, nt in (("0f_2tx", 0, 2), ("1f_3tx", 1, 3)):
        d_32 = draw_diagram(
            {
                "title": f"500/110kV 3/2 {tag}",
                "voltage_levels": [
                    {"name": "500kV", "bus": "3/2", "pt": 2, "feeders": nf, "transformers": nt},
                    {"name": "110kV", "bus": "单母分段", "feeders": 4},
                ],
            }
        )
        p_32 = tmp_path / f"sld_32_{tag}.dxf"
        export_dxf(d_32, p_32)
        aud_32 = audit_electrical_sld(p_32, expected_transformers=nt, expected_topology=["3/2", "sectionalized"])
        assert aud_32["status"] == "passed", aud_32["connectivity_checks"]["issues"]
        assert aud_32["equipment_checks"]["detected_transformer_count"] == nt
        assert aud_32["connectivity_checks"]["cross_voltage_short_count"] == 0

    # 4) 3-level 500/220/110kV 3-transformer 4-string: zero unbridged WIRE-WIRE crossings
    d_4s = draw_diagram(
        {
            "title": "500/220/110kV 3主变4串",
            "voltage_levels": [
                {"name": "500kV", "bus": "3/2", "pt": 2, "feeders": 4, "transformers": 3},
                {"name": "220kV", "bus": "3/2", "pt": 2, "feeders": 4, "transformers": 3},
                {"name": "110kV", "bus": "单母分段", "feeders": 6},
            ],
        }
    )
    p_4s = tmp_path / "sld_500_220_110_4s.dxf"
    export_dxf(d_4s, p_4s)
    wlines = [
        (e.data["x1"], e.data["y1"], e.data["x2"], e.data["y2"])
        for e in d_4s.entities
        if e.kind == "line" and e.data.get("layer") == "WIRE"
    ]
    assert find_axis_crossings(wlines) == []
    aud_4s = audit_electrical_sld(p_4s, expected_transformers=6, expected_topology=["3/2", "3/2", "sectionalized"])
    assert aud_4s["status"] == "passed", aud_4s["connectivity_checks"]["issues"]


def test_r9_p1_33_and_pillar_5b_a4_compact_and_containment_gate(tmp_path: Path) -> None:
    """R9-P1-33 & Pillar 5b: Verify A4 compact layouts pass balance/pierce/containment & audit catches intrusions."""
    for bm in ("sectionalized", "inner_bridge", "outer_bridge"):
        d = draw_diagram(
            {
                "title": f"A4 {bm}->single",
                "sheet": {"width_mm": 297, "height_mm": 210},
                "voltage_levels": [
                    {"name": "110kV", "bus": bm, "feeders": 2, "transformers": 2},
                    {"name": "10kV", "bus": "单母线", "feeders": 4},
                ],
            }
        )
        p = tmp_path / f"a4_{bm}_single.dxf"
        export_dxf(d, p)
        aud = audit_electrical_sld(p, expected_transformers=2, expected_topology=[bm, "single"])
        assert aud["status"] == "passed", aud["connectivity_checks"]["issues"]

    for tag, spec in (
        (
            "a4_right_2lvl",
            {
                "title": "A4 right sec2sec",
                "sheet": {"width_mm": 297, "height_mm": 210},
                "voltage_levels": [
                    {"name": "110kV", "bus": "单母分段", "orientation": "right", "feeders": 4, "transformers": 2},
                    {"name": "10kV", "bus": "单母分段", "orientation": "right", "feeders": 4},
                ],
            },
        ),
        (
            "a4_right_3lvl",
            {
                "title": "A4 3lvl right",
                "sheet": {"width_mm": 297, "height_mm": 210},
                "voltage_levels": [
                    {"name": "110kV", "bus": "单母分段", "orientation": "right", "feeders": 4, "transformers": 2},
                    {"name": "35kV", "bus": "单母分段", "orientation": "right", "feeders": 4, "transformers": 2},
                    {"name": "10kV", "bus": "单母分段", "orientation": "right", "feeders": 4},
                ],
            },
        ),
        (
            "a4_32_3lvl",
            {
                "title": "A4 500/220/110",
                "sheet": {"width_mm": 297, "height_mm": 210},
                "voltage_levels": [
                    {"name": "500kV", "bus": "3/2", "feeders": 2, "transformers": 2},
                    {"name": "220kV", "bus": "3/2", "feeders": 2, "transformers": 2},
                    {"name": "110kV", "bus": "单母分段", "feeders": 4},
                ],
            },
        ),
    ):
        d = draw_diagram(spec)
        p = tmp_path / f"{tag}.dxf"
        export_dxf(d, p)
        aud = audit_electrical_sld(p)
        assert aud["status"] == "passed", aud["connectivity_checks"]["issues"]
        assert aud["containment_checks"]["out_of_frame_entity_count"] == 0
        assert aud["containment_checks"]["title_block_intrusion_count"] == 0

    # Negative containment gate proof: inject an out-of-frame wire & a title-block wire -> must FAIL!
    tampered = tmp_path / "tampered_containment.dxf"
    doc = ezdxf.readfile(tmp_path / "a4_right_2lvl.dxf")
    doc.modelspace().add_line((120.0, 195.0), (120.0, 208.0), dxfattribs={"layer": "WIRE"})  # crosses y=192 inner frame
    doc.modelspace().add_line((140.0, 40.0), (185.0, 40.0), dxfattribs={"layer": "WIRE"})  # enters [149..279, 18..70] TB
    doc.saveas(tampered)
    aud_bad = audit_electrical_sld(tampered)
    assert aud_bad["status"] == "failed"
    assert aud_bad["containment_checks"]["out_of_frame_entity_count"] >= 1
    assert aud_bad["containment_checks"]["title_block_intrusion_count"] >= 1
    issue_blob = " | ".join(aud_bad["connectivity_checks"]["issues"])
    assert "entity_outside_inner_frame" in issue_blob
    assert "title_block_zone_intrusion" in issue_blob


def test_r9_p1_31_and_p2_7_sld_topology_bypass_and_stepped_bus_pierce(tmp_path: Path) -> None:
    """R9-P1-31 & R9-P2-7: Reject missing HV breakers under sectionalized & catch >=3-segment stepped piercing."""
    # R9-P1-31: inner_bridge with '内桥' renamed must NOT pass expected_topology='sectionalized'
    d_ib = draw_diagram(
        {
            "title": "110kV 主接线",
            "voltage_levels": [
                {"name": "110kV", "bus": "inner_bridge", "feeders": 2, "transformers": 2},
                {"name": "10kV", "bus": "单母分段", "feeders": 2},
            ],
        }
    )
    p_ib = tmp_path / "ib_disguised_as_sec.dxf"
    export_dxf(d_ib, p_ib)
    doc = ezdxf.readfile(p_ib)
    for t in doc.modelspace().query("TEXT"):
        if "内桥" in t.dxf.text or "inner" in t.dxf.text.lower():
            t.dxf.text = "分段QF"
    doc.saveas(p_ib)
    aud_ib = audit_electrical_sld(p_ib, expected_topology=["sectionalized", "sectionalized"])
    assert aud_ib["status"] == "failed"
    assert any("TOPOLOGY_MISMATCH" in s for s in aud_ib["connectivity_checks"]["issues"])

    # R9-P2-7: 5-segment stepped LWPOLYLINE walking 3 hops along BUS without junction dots must fail
    d_jog = draw_diagram(
        {
            "title": "Stepped Jog Probe",
            "voltage_levels": [
                {"name": "110kV", "bus": "单母分段", "feeders": 2, "transformers": 2},
                {"name": "10kV", "bus": "单母分段", "feeders": 2},
            ],
        }
    )
    p_jog = tmp_path / "stepped_jog.dxf"
    export_dxf(d_jog, p_jog)
    doc_j = ezdxf.readfile(p_jog)
    y_top = max(float(e.dxf.start.y) for e in doc_j.modelspace().query("LINE") if e.dxf.layer == "BUS")
    doc_j.modelspace().add_lwpolyline(
        [(110.0, y_top + 10.0), (110.0, y_top), (112.0, y_top), (114.0, y_top), (116.0, y_top), (116.0, y_top - 10.0)],
        dxfattribs={"layer": "WIRE"},
    )
    doc_j.saveas(p_jog)
    aud_jog = audit_electrical_sld(p_jog)
    assert aud_jog["status"] == "failed"
    assert aud_jog["connectivity_checks"]["wire_bus_crossing_count"] >= 1


def test_opt_o3_audit_electrical_sld_30_feeder_spatial_hash_speedup(tmp_path: Path) -> None:
    """Opt-O3: 30-feeder 220/110kV SLD audit completes in < 80 ms (down from 2,365 ms baseline)."""
    spec = {
        "title": "Bench 30F 220/110kV",
        "sheet": {"width_mm": 594, "height_mm": 420},
        "voltage_levels": [
            {"name": "220kV", "bus": "双母线", "feeders": 15, "transformers": 3, "pt": 2},
            {"name": "110kV", "bus": "单母分段", "feeders": 30},
        ],
    }
    d = draw_diagram(spec)
    dxf_path = tmp_path / "bench_30f.dxf"
    export_dxf(d, dxf_path)

    # Warm-up + 3 timed runs; assert median < 80 ms (baseline was 2,365.7 ms)
    first_aud = audit_electrical_sld(dxf_path)
    assert first_aud["status"] == "passed"
    samples_ms: list[float] = []
    for _ in range(3):
        t0 = time.perf_counter()
        res = audit_electrical_sld(dxf_path)
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
        assert res["status"] == "passed"
    ci_mult = 5.0 if os.environ.get("GITHUB_ACTIONS") else 1.0
    assert statistics.median(samples_ms) < 80.0 * ci_mult, f"Expected < 80 ms, got {samples_ms}"


def test_r9_p1_32_p2_9_and_pillar_4b_iec60909_and_iec60255_tcc() -> None:
    """R9-P1-32, R9-P2-9 & Innovation Pillar 4b: IEC 60909 Eq. (4), governing breaker check & IEC 60255 TCC."""
    # 1) IEC 60909-0 §3.3.1 Eq. (4): explicit transformer_lv_kv=10.5 on 10.0kV busbar
    r110 = compute_short_circuit_and_breaker_check(
        {
            "hv_voltage_kv": 110.0,
            "lv_voltage_kv": 10.0,
            "transformer_hv_kv": 110.0,
            "transformer_lv_kv": 10.5,
            "system_short_circuit_mva": 3500.0,
            "system_x_over_r": 12.0,
            "transformer_mva": 50.0,
            "transformer_uk_pct": 10.5,
            "transformer_load_loss_kw": 195.0,
        }
    )
    z_eq4 = r110["lv_fault_k2"]["kt_factor"] * (10.5 / 100.0) * (10.5**2 / 50.0)
    assert abs(r110["lv_fault_k2"]["transformer_impedance_lv_ohm"] - z_eq4) < 1e-4

    # Auto-detect 0.40 kV rated LV winding when system nominal lv_voltage_kv=0.38, while explicit 0.4 stays 0.4
    r038 = compute_short_circuit_and_breaker_check(
        {
            "hv_voltage_kv": 10.0,
            "lv_voltage_kv": 0.38,
            "system_short_circuit_mva": 500.0,
            "transformer_mva": 1.0,
            "uk_pct": 6.0,
        }
    )
    assert r038["lv_fault_k2"]["transformer_lv_rated_kv"] == pytest.approx(0.40)
    z038_eq4 = r038["lv_fault_k2"]["kt_factor"] * 0.06 * (0.40**2 / 1.0)
    assert abs(r038["lv_fault_k2"]["transformer_impedance_lv_ohm"] - z038_eq4) < 1e-5

    r040 = compute_short_circuit_and_breaker_check(
        {
            "hv_voltage_kv": 10.0,
            "lv_voltage_kv": 0.40,
            "system_short_circuit_mva": 500.0,
            "transformer_mva": 1.0,
            "uk_pct": 6.0,
        }
    )
    assert r040["lv_fault_k2"]["transformer_lv_rated_kv"] == pytest.approx(0.40)

    # 2) R9-P2-9: fault_mode="min" still rejects undersized 25kA breaker on max duty; float parallel rejected
    sp_brk = {
        "hv_voltage_kv": 110.0,
        "lv_voltage_kv": 10.5,
        "system_short_circuit_mva": 3500.0,
        "transformer_mva": 50.0,
        "uk_pct": 10.5,
        "lv_breaker": {"model": "ZN63A-25kA", "rated_breaking_ka": 25.0},
    }
    rmin = compute_short_circuit_and_breaker_check(sp_brk, fault_mode="min")
    assert rmin["status"] == "failed"
    assert rmin["breaker_checks"]["lv"]["breaking_ok"] is False

    with pytest.raises(ValueError, match="parallel_transformers"):
        compute_short_circuit_and_breaker_check({**sp_brk, "parallel_transformers": 2.7})

    # 3) Innovation Pillar 4b: IEC 60255-151 Time-Current Coordination (SI, VI, EI, LTI)
    for curve_code in ("SI", "VI", "EI", "LTI"):
        tcc_ok = evaluate_iec60255_relay_coordination(
            {
                "cti_s": 0.30,
                "short_circuit": {
                    "hv_voltage_kv": 110.0,
                    "lv_voltage_kv": 10.5,
                    "system_short_circuit_mva": 3500.0,
                    "transformer_mva": 50.0,
                    "uk_pct": 10.5,
                },
                "relays": [
                    {"id": "R_FEEDER", "name": "10kV出线51P", "curve": curve_code, "pickup_current_a": 600.0, "tms": 0.10},
                    {"id": "R_INCOMER", "name": "10kV进线51P", "curve": curve_code, "pickup_current_a": 2800.0, "tms": 0.45},
                ],
            }
        )
        assert tcc_ok["standard"] == "IEC 60255-151"
        assert tcc_ok["status"] == "passed"
        assert tcc_ok["coordinated"] is True
        assert tcc_ok["min_margin_s"] >= 0.30

    # Uncoordinated upstream TMS -> fails & outputs exact analytical `recommended_upstream_tms` that restores coordination
    tcc_bad = evaluate_iec60255_relay_coordination(
        {
            "cti_s": 0.30,
            "max_fault_current_ka": 20.0,
            "min_fault_current_ka": 6.0,
            "relays": [
                {"id": "R1", "name": "10kV出线保护", "curve": "SI", "pickup_current_a": 600.0, "tms": 0.20},
                {"id": "R2", "name": "10kV主变低后备", "curve": "SI", "pickup_current_a": 1200.0, "tms": 0.12},
            ],
        }
    )
    assert tcc_bad["status"] == "failed"
    assert tcc_bad["coordinated"] is False
    rec_tms = tcc_bad["recommendations"][0]["recommended_upstream_tms"]
    assert rec_tms > 0.12

    tcc_healed = evaluate_iec60255_relay_coordination(
        {
            "cti_s": 0.30,
            "max_fault_current_ka": 20.0,
            "min_fault_current_ka": 6.0,
            "relays": [
                {"id": "R1", "name": "10kV出线保护", "curve": "SI", "pickup_current_a": 600.0, "tms": 0.20},
                {"id": "R2", "name": "10kV主变低后备", "curve": "SI", "pickup_current_a": 1200.0, "tms": rec_tms},
            ],
        }
    )
    assert tcc_healed["status"] == "passed"
    assert tcc_healed["coordinated"] is True


def test_r9_p1_34_to_36_p2_8_10_and_opt_o10b_wwtp_yard_storm_and_drawings(tmp_path: Path) -> None:
    """R9-P1-34..36, R9-P2-8, R9-P2-10 & Opt-O10b: Verify WWTP yard clashes, storm solver, and lift labels."""
    # 1) R9-P1-34: Negated/gravity sewer phrases classified as pressure_pipe=False & reverse slope caught
    for sys_name in ("无压力污水管", "非压力自流管", "提升泵房前重力进水管", "non-pressurized sewer", "unpressurized drain"):
        r_neg = audit_yard_piping_clashes(
            [
                {
                    "id": "P-REV",
                    "system": sys_name,
                    "dn_mm": 400,
                    "x1_m": 0.0,
                    "y1_m": 0.0,
                    "z1_invert_m": -2.0,
                    "x2_m": 10.0,
                    "y2_m": 0.0,
                    "z2_invert_m": -1.5,
                }
            ],
            tanks=[],
        )
        assert r_neg["pipes"][0]["pressure_pipe"] is False
        assert r_neg["status"] == "failed"
        assert any(i["code"] == "PIPE_SLOPE_INSUFFICIENT" and i.get("reverse_flow") is True for i in r_neg["issues"])

    # 2) R9-P1-35: Mid-barrel horizontal pipe piercing vertical riser caught as PIPE_3D_CLASH
    r_riser = audit_yard_piping_clashes(
        [
            {"id": "P-DROP", "system": "污水主干管", "dn_mm": 300, "pressure_pipe": False, "x1_m": 10.0, "y1_m": 10.0, "z1_invert_m": -1.0, "x2_m": 10.0, "y2_m": 10.0, "z2_invert_m": -5.0},
            {"id": "P-PIERCE", "system": "污水主干管", "dn_mm": 300, "pressure_pipe": False, "x1_m": 10.04, "y1_m": 10.0, "z1_invert_m": -3.0, "x2_m": 0.0, "y2_m": 10.0, "z2_invert_m": -3.10},
        ],
        tanks=[],
    )
    assert r_riser["status"] == "failed"
    assert any(i["code"] == "PIPE_3D_CLASH" for i in r_riser["issues"])

    # 3) R9-P1-36: Skew potable-below-sewer & crossing potable-below-reclaimed trigger POTABLE_BELOW_SEWER_GB50289
    r_skew = audit_yard_piping_clashes(
        [
            {"id": "P-SEWER", "system": "污水主干管", "dn_mm": 600, "x1_m": 0.0, "y1_m": 10.0, "z1_invert_m": -1.50, "x2_m": 20.0, "y2_m": 10.0, "z2_invert_m": -1.55},
            {"id": "P-POTABLE", "system": "生活给水管", "dn_mm": 300, "pressure_pipe": True, "x1_m": 0.0, "y1_m": 10.02, "z1_invert_m": -2.50, "x2_m": 20.0, "y2_m": 10.40, "z2_invert_m": -2.50},
        ],
        tanks=[],
    )
    codes_skew = [i["code"] for i in r_skew["issues"]]
    assert "POTABLE_BELOW_SEWER_GB50289" in codes_skew
    assert "PIPE_HORIZONTAL_CLEARANCE_LOW" in codes_skew
    assert "PIPE_VERTICAL_CLEARANCE_LOW" not in codes_skew

    r_recl = audit_yard_piping_clashes(
        [
            {"id": "P-RECLAIM", "system": "中水回用管", "dn_mm": 400, "pressure_pipe": True, "x1_m": 0.0, "y1_m": 10.0, "z1_invert_m": -1.20, "x2_m": 20.0, "y2_m": 10.0, "z2_invert_m": -1.20},
            {"id": "P-POTABLE", "system": "生活给水管", "dn_mm": 300, "pressure_pipe": True, "x1_m": 10.0, "y1_m": 0.0, "z1_invert_m": -2.20, "x2_m": 10.0, "y2_m": 20.0, "z2_invert_m": -2.20},
        ],
        tanks=[],
    )
    assert r_recl["status"] == "failed"
    assert any(i["code"] == "POTABLE_BELOW_SEWER_GB50289" for i in r_recl["issues"])

    # 4) R9-P2-8 + Opt-O10b: Storm backflow, un-clamped small basin, tide parity, C1 Villemonte, implicit overtopping
    r_rev = simulate_wwtp_dynamic_storm_routing(
        {
            "inflow_m3_s": [0.0] * 12,
            "time_step_min": 5.0,
            "receiving_stage_m": 4.80,
            "basins": [
                {"id": "B1", "name": "池1", "area_m2": 200.0, "weir_crest_m": 3.5, "top_wall_m": 5.5, "weir_width_m": 3.0, "initial_level_m": 3.0},
                {"id": "B2", "name": "池2", "area_m2": 200.0, "weir_crest_m": 2.5, "top_wall_m": 5.5, "weir_width_m": 3.0, "initial_level_m": 2.0},
            ],
        }
    )
    assert r_rev["total_backflow_volume_m3"] == pytest.approx(r_rev["basins"][1]["backflow_volume_m3"], rel=1e-3)
    assert r_rev["internal_backflow_volume_m3"] > 300.0

    r_tiny = simulate_wwtp_dynamic_storm_routing(
        {
            "inflow_m3_s": [0.001] * 4,
            "time_step_min": 1.0,
            "receiving_stage_m": 0.0,
            "basins": [{"id": "T1", "name": "井", "area_m2": 0.05, "weir_crest_m": 5.0, "top_wall_m": 10.0, "weir_width_m": 0.05, "initial_level_m": 0.0}],
        }
    )
    assert r_tiny["basins"][0]["level_series_m"][-1] == pytest.approx(4.80, abs=0.02)

    r_eq = simulate_wwtp_dynamic_storm_routing({"inflow_m3_s": [0.3] * 4, "time_step_min": 15.0, "receiving_stage_m": [1.0, 2.0, 3.0, 2.0]})
    r_ne = simulate_wwtp_dynamic_storm_routing({"inflow_m3_s": [0.3] * 12, "time_step_min": 5.0, "receiving_stage_m": [1.0, 2.0, 3.0, 2.0]})
    assert abs(r_eq["total_backflow_volume_m3"] / r_ne["total_backflow_volume_m3"] - 1.0) < 0.02

    h1 = 1.0 + 1.5e-4
    dq = (_bidirectional_weir_flow(h1, h1 - 1e-8 + 1e-9, 1.0, 3.0) - _bidirectional_weir_flow(h1, h1 - 1e-8, 1.0, 3.0)) / 1e-9
    assert abs(dq) < 1.0

    r_ovf = simulate_wwtp_dynamic_storm_routing(
        {
            "inflow_m3_s": [3.5] * 12,
            "time_step_min": 5.0,
            "receiving_stage_m": 1.0,
            "basins": [{"id": "B1", "name": "进水池", "area_m2": 100.0, "weir_crest_m": 4.0, "top_wall_m": 4.5, "weir_width_m": 2.0, "initial_level_m": 4.2}],
        }
    )
    assert r_ovf["basins"][0]["min_freeboard_m"] < -0.10
    assert r_ovf["mass_balance_error_m3"] < 0.05

    # 5) R9-P2-10: Sequential lift pump labels ("一次提升", "二次提升") & shallow suction above inner floor
    b = generate_wwtp_hydraulic_bundle(
        {
            "ground_elevation_m": 0.0,
            "units": [
                {"id": "U01", "name": "浅进水泵房", "water_level_m": -3.0, "bottom_level_m": -3.10, "lift_pump": True},
                {"id": "U02", "name": "生化池", "water_level_m": 3.0, "bottom_level_m": -1.0, "lift_pump": False},
                {"id": "U03", "name": "中间提升泵房", "water_level_m": 2.0, "bottom_level_m": 0.0, "lift_pump": True},
                {"id": "U04", "name": "深度滤池", "water_level_m": 4.5, "bottom_level_m": 2.0, "lift_pump": False},
            ],
        },
        tmp_path / "wwtp_2lift",
        stem="wwtp_2lift",
    )
    doc = ezdxf.readfile(b["dxf_path"])
    texts = {e.dxf.text for e in doc.modelspace().query("TEXT")}
    assert "一次提升" in texts and "二次提升" in texts
    u01_poly = next(e for e in doc.modelspace().query("LWPOLYLINE") if e.dxf.layer == "TANK_OUTLINE" and len(list(e.get_points("xy"))) >= 6)
    u01_inner_floor_y = min(pt[1] for pt in u01_poly.get_points("xy")) + 2.2
    pump_poly = next(e for e in doc.modelspace().query("LWPOLYLINE") if e.dxf.layer == "WATER_LINE")
    assert min(pt[1] for pt in pump_poly.get_points("xy")) > u01_inner_floor_y + 0.25


def test_pillar_4d_wwtp_deterministic_astar_and_vertical_auto_router() -> None:
    """Innovation Pillar 4d: Deterministically resolve multi-hazard 3D yard clashes to 0 clashes."""
    clash_spec = {
        "ground_elevation_m": 0.0,
        "min_cover_depth_m": 0.70,
        "tanks": [
            {"id": "TK-BIO", "name": "A2/O生化池", "x_m": 25.0, "y_m": 15.0, "width_m": 24.0, "height_m": 16.0},
        ],
        "pipes": [
            # 1) Gravity sewer slicing directly through TK-BIO with reverse slope & shallow cover
            {"id": "P-SEW-01", "system": "污水主干管", "dn_mm": 600, "x1_m": 10.0, "y1_m": 22.0, "z1_invert_m": -1.80, "x2_m": 60.0, "y2_m": 22.0, "z2_invert_m": -0.90},
            # 2) Potable water pipe buried BELOW the sewer + shallow cover violation
            {"id": "P-WAT-01", "system": "生活给水管", "dn_mm": 300, "pressure_pipe": True, "x1_m": 18.0, "y1_m": 5.0, "z1_invert_m": -2.40, "x2_m": 18.0, "y2_m": 40.0, "z2_invert_m": -0.45},
            # 3) Two parallel sludge pressure pipes spaced only 0.25m apart (< 0.50m horizontal clearance)
            {"id": "P-SL-01", "system": "回流污泥压力管", "dn_mm": 250, "pressure_pipe": True, "x1_m": 8.0, "y1_m": 8.0, "z1_invert_m": -1.60, "x2_m": 58.0, "y2_m": 8.0, "z2_invert_m": -1.60},
            {"id": "P-SL-02", "system": "剩余污泥压力管", "dn_mm": 250, "pressure_pipe": True, "x1_m": 8.0, "y1_m": 8.25, "z1_invert_m": -1.60, "x2_m": 58.0, "y2_m": 8.25, "z2_invert_m": -1.60},
        ],
    }
    before = audit_wwtp_yard_piping_3d(clash_spec)
    assert before["status"] == "failed"
    assert before["clash_count"] >= 5

    resolved = auto_resolve_wwtp_yard_clashes(clash_spec)
    assert resolved["status"] == "passed", resolved["after_issues"]
    assert resolved["passed"] is True
    assert resolved["before_clash_count"] == before["clash_count"]
    assert resolved["after_clash_count"] == 0
    assert "P-SEW-01" in resolved["rerouted_pipe_ids"]

    # Independent re-verification via `audit_wwtp_yard_piping_3d`
    recheck = audit_wwtp_yard_piping_3d(resolved["resolved_spec"])
    assert recheck["status"] == "passed"
    assert recheck["clash_count"] == 0


def test_r9_p2_1b_and_opt_o10a_mcp_schema_slimming_aliases_and_modes(tmp_path: Path) -> None:
    """R9-P2-1b & Opt-O10a: Verify slimmed MCP schema, `fault_mode`/`relay_coordination`/`auto_route_yard`, and path aliases."""
    sb_full = MCPWorkspaceSandbox(tmp_path / "ws_full", tool_discovery_mode="full")
    sb_comp = MCPWorkspaceSandbox(tmp_path / "ws_comp", tool_discovery_mode="compact")
    full_tools = list_mcp_tools(sandbox=sb_full)
    comp_tools = list_mcp_tools(sandbox=sb_comp)
    assert len(full_tools) == 42
    assert len(comp_tools) == 6
    for t in full_tools:
        assert t["inputSchema"].get("additionalProperties") is False

    # Baseline was 78,735 chars (~19,683 tokens); slimmed full mode must stay < 57,000 chars (~28%+ reduction)
    full_json = json.dumps(full_tools, ensure_ascii=False)
    comp_json = json.dumps(comp_tools, ensure_ascii=False)
    assert len(full_json) < 57000, f"Full MCP schema too large: {len(full_json)} chars"
    assert len(comp_json) < 11500, f"Compact MCP schema too large: {len(comp_json)} chars"

    tool_map = {t["name"]: t["inputSchema"]["properties"] for t in full_tools}
    assert "fault_mode" in tool_map["cad_electrical_analysis"]
    assert "relay_coordination" in tool_map["cad_electrical_analysis"]["mode"]["enum"]
    assert "auto_route_yard" in tool_map["cad_generate_wwtp"]["mode"]["enum"]

    # Dispatch `cad_electrical_analysis` in both `fault_mode="min"` and `mode="relay_coordination"`
    sc_min = call_mcp_tool(
        sb_full,
        "cad_electrical_analysis",
        {
            "mode": "short_circuit",
            "fault_mode": "min",
            "spec": {"hv_voltage_kv": 110.0, "lv_voltage_kv": 10.5, "transformer_mva": 50.0, "uk_pct": 10.5},
        },
    )
    assert sc_min["structuredContent"]["result"]["fault_mode"] == "min"

    tcc_mcp = call_mcp_tool(
        sb_full,
        "cad_electrical_analysis",
        {
            "mode": "relay_coordination",
            "spec": {
                "cti_s": 0.30,
                "max_fault_current_ka": 18.0,
                "min_fault_current_ka": 5.0,
                "relays": [
                    {"id": "R1", "name": "出线", "curve": "SI", "pickup_current_a": 600.0, "tms": 0.10},
                    {"id": "R2", "name": "进线", "curve": "SI", "pickup_current_a": 1800.0, "tms": 0.35},
                ],
            },
        },
    )
    assert tcc_mcp["structuredContent"]["result"]["status"] == "passed"

    # Dispatch `cad_generate_wwtp` with `mode="auto_route_yard"` AND canonical `spec_path` alias!
    spec_file = sb_full.workspace_root / "yard_clash_spec.json"
    spec_file.write_text(
        json.dumps(
            {
                "tanks": [{"id": "TK1", "name": "生化池", "x_m": 20.0, "y_m": 15.0, "width_m": 16.0, "height_m": 12.0}],
                "pipes": [
                    {"id": "P1", "system": "污水主干管", "dn_mm": 500, "x1_m": 10.0, "y1_m": 20.0, "z1_invert_m": -1.8, "x2_m": 45.0, "y2_m": 20.0, "z2_invert_m": -2.1}
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    wwtp_mcp = call_mcp_tool(
        sb_full,
        "cad_generate_wwtp",
        {"mode": "auto_route_yard", "spec_path": "yard_clash_spec.json", "include_image_base64": False},
    )
    assert wwtp_mcp["structuredContent"]["status"] == "passed"
    assert wwtp_mcp["structuredContent"]["after_clash_count"] == 0
    assert wwtp_mcp["structuredContent"]["before_clash_count"] >= 1

    # Sandbox escape via `spec_path` alias MUST be rejected as MCPSandboxError
    esc_res = call_mcp_tool(sb_full, "cad_generate_wwtp", {"mode": "auto_route_yard", "spec_path": "/etc/passwd"})
    assert esc_res["isError"] is True
    assert esc_res["structuredContent"]["error_type"] == "MCPSandboxError"

    # Canonical `dxf_path` alias on a tool whose native parameter is `source_path` (`cad_reconstruct_tianzheng`)
    sample_dxf = sb_full.workspace_root / "alias_probe.dxf"
    export_dxf(
        draw_diagram({"title": "Alias", "voltage_levels": [{"name": "10kV", "bus": "单母线", "feeders": 2}]}),
        sample_dxf,
    )
    tz_res = call_mcp_tool(
        sb_full,
        "cad_reconstruct_tianzheng",
        {"dxf_path": "alias_probe.dxf", "inspect_only": True},
    )
    assert tz_res["isError"] is False
    assert tz_res["structuredContent"]["status"] == "inspected"
