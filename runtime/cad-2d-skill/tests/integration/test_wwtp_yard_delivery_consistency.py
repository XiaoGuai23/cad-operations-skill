"""The DXF, clash report and routed result must honor the same yard constraints."""

import json
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.environmental.wwtp_yard_and_storm import (
    audit_wwtp_yard_piping_3d,
    auto_resolve_wwtp_yard_clashes,
    generate_wwtp_yard_piping_bundle,
    solve_wwtp_gravity_inverts_lp,
)


def _pipe(name, system, x1, x2, z1, z2):
    return {
        "id": name, "system": system, "dn_mm": 300,
        "x1_m": x1, "y1_m": 0, "z1_invert_m": z1,
        "x2_m": x2, "y2_m": 0, "z2_invert_m": z2,
    }


def test_cover_limit_reaches_dxf_and_clash_json(tmp_path: Path) -> None:
    spec = {
        "ground_elevation_m": 100, "min_cover_depth_m": 0.7, "tanks": [],
        "pipes": [_pipe("P", "污水", 0, 10, 99.3, 99.2)],
    }
    report = audit_wwtp_yard_piping_3d(spec)
    assert report["issues"][0]["code"] == "PIPE_COVER_DEPTH_INSUFFICIENT"
    assert report["issues"][0]["cover_depth_m"] == pytest.approx(0.376)
    bundle = generate_wwtp_yard_piping_bundle(spec, tmp_path)
    assert bundle["status"] == "failed"
    assert json.loads(Path(bundle["clash_audit_path"]).read_text(encoding="utf-8")) == report
    texts = ezdxf.readfile(bundle["dxf_path"]).modelspace().query("TEXT")
    assert any("核验: failed" in e.dxf.text for e in texts)

    corrected = auto_resolve_wwtp_yard_clashes(spec)
    assert corrected["passed"]
    assert generate_wwtp_yard_piping_bundle(corrected["resolved_spec"], tmp_path, stem="fixed")["passed"]


@pytest.mark.parametrize("missing", [False, True])
def test_lost_joint_blocks_drawing_and_route_acceptance(tmp_path: Path, missing: bool) -> None:
    a = _pipe("A", "给水", 0, 10, -2, -2)
    b = _pipe("B", "给水", 10, 20, -2, -2)
    spec = {"tanks": [], "original_pipes": [a, b], "pipes": [a] if missing else [a, {**b, "x1_m": 11}]}
    bundle = generate_wwtp_yard_piping_bundle(spec, tmp_path)
    assert not bundle["passed"]
    issue = bundle["clash_audit"]["issues"][0]
    assert issue["code"] == "DISCONNECTED_PIPE_JOINT"
    assert issue["gap_3d_m"] == (None if missing else 1.0)
    json.dumps(bundle, allow_nan=False)
    routed = auto_resolve_wwtp_yard_clashes(spec)
    assert not routed["passed"]
    assert routed["final_audit"]["disconnected_joint_count"] == 1


def test_stacked_risers_preserve_order_span_and_casing_metadata() -> None:
    water = {
        "pipe_id": "W", "medium": "给水", "dn_mm": 300, "steel_casing": "false",
        "x1_m": 0, "y1_m": 0, "z1_invert_m": -6,
        "x2_m": 0, "y2_m": 0, "z2_invert_m": -4,
    }
    sewer = _pipe("S", "污水", 0, 0, -1, -2)
    for pipes in ([water, sewer], [sewer, water]):
        audit = audit_wwtp_yard_piping_3d(pipes)
        assert [i["code"] for i in audit["issues"]] == ["POTABLE_BELOW_SEWER_GB50289"]
        assert audit["issues"][0]["vertical_clear_m"] == 2
        assert audit["issues"][0]["water_pipe_id"] == "W"
    assert audit_wwtp_yard_piping_3d([{**water, "steel_casing": "true"}, sewer])["passed"]
    assert audit_wwtp_yard_piping_3d([{**water, "x1_m": 5, "x2_m": 5}, sewer])["passed"]

    routed = auto_resolve_wwtp_yard_clashes({"tanks": [], "pipes": [water, sewer]})
    assert routed["passed"]
    pipes = {p["id"]: p for p in routed["resolved_pipes"]}
    assert pipes["W"]["system"] == "给水"
    assert not pipes["W"].get("steel_casing")
    assert pipes["W"]["z2_invert_m"] - pipes["W"]["z1_invert_m"] == pytest.approx(2.0)
    assert pipes["W"]["z1_invert_m"] > pipes["S"]["z1_invert_m"]
    assert audit_wwtp_yard_piping_3d(routed["resolved_spec"])["passed"]


def test_embedded_and_aliased_connection_refs_survive_routing() -> None:
    a = _pipe("A", "给水", 0, 10, -2, -2)
    b = _pipe("B", "给水", 11, 20, -2, -2)
    attached = {**a, "connected_joints": [{"self_ep": 2, "peer_id": "B", "peer_ep": 1}]}
    route = auto_resolve_wwtp_yard_clashes({"pipes": [attached, b], "tanks": []})
    assert not route["passed"]
    assert audit_wwtp_yard_piping_3d(route["resolved_spec"])["disconnected_joint_count"] == 1
    lp = solve_wwtp_gravity_inverts_lp({"pipes": [a, b], "pre_solve_pipes": [a, {**b, "x1_m": 10}]})
    assert not lp["passed"]
    assert lp["clash_audit"]["disconnected_joint_count"] == 1


@pytest.mark.parametrize("solver", ["heuristic", "lp"])
def test_cover_repair_keeps_end_to_end_joint_in_place(solver: str) -> None:
    pipes = [_pipe("A", "污水", 0, 10, -0.5, -0.6), _pipe("B", "污水", 10, 20, -0.7, -0.8)]
    route = auto_resolve_wwtp_yard_clashes({"pipes": pipes, "tanks": []}, elevation_solver=solver)
    assert route["passed"]
    a, b = route["resolved_pipes"]
    assert (a["x2_m"], a["y2_m"]) == (b["x1_m"], b["y1_m"]) == (10, 0)
    assert audit_wwtp_yard_piping_3d(route["resolved_pipes"], original_pipes=pipes, min_cover_depth_m=0.7)["passed"]


def test_infeasible_lp_cannot_certify_heuristic_fallback(tmp_path: Path) -> None:
    pipe = {**_pipe("S", "污水", 0, 10, -2, -2.5), "fixed_z1_m": -2, "fixed_z2_m": -1}
    route = auto_resolve_wwtp_yard_clashes({"tanks": [], "pipes": [pipe]}, elevation_solver="lp")
    assert route["lp_optimization"]["status"] == "infeasible"
    assert route["final_audit"]["passed"]  # Geometry alone passes.
    assert not route["passed"]
    assert "invert_profile_table" not in route["resolved_spec"]["lp_invert_solution"]
    retry_spec = route["resolved_spec"]
    assert retry_spec["pipes"][0]["fixed_z1_m"] == -2
    assert retry_spec["pipes"][0]["fixed_z2_m"] == -1
    assert not auto_resolve_wwtp_yard_clashes(retry_spec, elevation_solver="heuristic")["passed"]
    retry = auto_resolve_wwtp_yard_clashes(retry_spec)
    assert not retry["passed"]
    assert retry["lp_optimization"]["status"] == "infeasible"
    corrected = {**retry_spec, "pipes": [{**retry_spec["pipes"][0], "fixed_z2_m": -2.5}]}
    assert auto_resolve_wwtp_yard_clashes(corrected)["passed"]
    bundle = generate_wwtp_yard_piping_bundle(route["resolved_spec"], tmp_path)
    assert not bundle["passed"]
    audit = json.loads(Path(bundle["clash_audit_path"]).read_text(encoding="utf-8"))
    assert audit["bundle_status"] == "failed" and audit["invert_optimization_status"] == "infeasible"
    texts = ezdxf.readfile(bundle["dxf_path"]).modelspace().query("TEXT")
    assert any("核验: failed" in e.dxf.text for e in texts)


@pytest.mark.parametrize("solver", ["heuristic", "lp"])
@pytest.mark.parametrize("issue", ["ZERO_LENGTH_PIPE", "INVALID_PIPE_DIAMETER"])
def test_invalid_segment_is_preserved_for_review(solver: str, issue: str) -> None:
    pipe = _pipe("A", "给水", 0, 0, -2, -2)
    if issue == "INVALID_PIPE_DIAMETER":
        pipe.update(x2_m=10, dn_mm=0)
    routed = auto_resolve_wwtp_yard_clashes({"tanks": [], "pipes": [pipe]}, elevation_solver=solver)
    assert not routed["passed"]
    assert routed["resolved_pipes"] == [pipe]
    assert routed["final_audit"]["pipe_count"] == 1
    assert routed["after_issues"] == routed["before_issues"]
    assert any(i["code"] == issue and i["pipe_id"] == "A" for i in routed["after_issues"])


def test_split_pipe_pins_apply_to_original_endpoints_only() -> None:
    tank = {"id": "T", "x_m": 20, "y_m": -12, "width_m": 10, "height_m": 24}
    pipe = {**_pipe("S", "污水", 0, 50, -2, -4), "fixed_z1_m": -2, "fixed_z2_m": -4}
    routed = auto_resolve_wwtp_yard_clashes({"tanks": [tank], "pipes": [pipe]}, elevation_solver="lp")
    assert routed["passed"]
    legs = routed["resolved_pipes"]
    assert len(legs) >= 3
    assert legs[0]["fixed_z1_m"] == legs[0]["z1_invert_m"] == -2
    assert legs[-1]["fixed_z2_m"] == legs[-1]["z2_invert_m"] == -4
    assert all("fixed_z1_m" not in leg for leg in legs[1:])
    assert all("fixed_z2_m" not in leg for leg in legs[:-1])


def test_detour_keeps_fixed_xy_at_input_precision() -> None:
    pipe = _pipe("P", "污水", 0.0003, 40.0002, -1.8, -2.1)
    pipe.update(y1_m=10.0004, y2_m=10.0004)
    tank = dict(x_m=15, y_m=5, w_m=10, h_m=10)
    route = auto_resolve_wwtp_yard_clashes({"tanks": [tank], "pipes": [pipe], "preserve_endpoint_xy": True})
    assert route["passed"] and route["before_clash_count"] == 1
    first, *_, last = route["resolved_pipes"]
    assert (first["x1_m"], first["y1_m"]) == (pipe["x1_m"], pipe["y1_m"])
    assert (last["x2_m"], last["y2_m"]) == (pipe["x2_m"], pipe["y2_m"])
