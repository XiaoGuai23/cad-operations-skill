"""Offline CATPart import checks using generated records and a simulated reader."""

from hashlib import sha256
import json
from pathlib import Path
import struct
import subprocess
from unittest.mock import Mock

import pytest

from cad_skill_core.modeling3d import catia_input as ci


_MARKER = b"\x34\x07CATPart\x9f"
_STEP = b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"


def _container(payload=_MARKER):
    return (b"V5_CFV2\0" + struct.pack(">II", 16 + len(payload), 12) + payload
            + struct.pack(">I", 12) + b"CB__END\0")


@pytest.fixture
def part(tmp_path):
    source = tmp_path / "plate.CaTPaRt"
    source.write_bytes(_container())
    return source


@pytest.fixture(autouse=True)
def no_reader(monkeypatch):
    def unexpected():
        pytest.fail("unexpected native reader lookup")

    monkeypatch.setattr(ci, "_cadmpeg_executable", unexpected)


@pytest.mark.parametrize("bad", [
    b"", b"V5_CFV2\0", b"INVALID!" + _container()[8:], _container()[:-1],
    _container()[:-1] + b"!", _container(b"\x34\x0aCATProduct\x9f"),
    _container()[:8] + struct.pack(">II", 15, 12) + _container()[16:],
])
def test_invalid_part_container_is_rejected_before_import(part, bad):
    part.write_bytes(bad)
    with pytest.raises(ValueError), ci.resolve_catia_source(part):
        pytest.fail("invalid CATPart reached the caller")


def test_part_marker_can_cross_read_boundary_but_size_limit_is_strict(part, monkeypatch):
    part.write_bytes(_container(b"\0" * (1024 * 1024 - 4) + _MARKER))
    monkeypatch.setattr(ci, "_MAX_PART_BYTES", part.stat().st_size)
    ci._validate_part(part)
    monkeypatch.setattr(ci, "_MAX_PART_BYTES", part.stat().st_size - 1)
    with pytest.raises(ValueError, match="oversized"):
        ci._validate_part(part)


def test_conflicting_product_tag_even_after_a_valid_marker_is_not_a_part(part):
    product = b"\x34\x0aCATProduct\x9f"
    prefix = _MARKER.ljust(1024 * 1024 - 5, b"\0")
    for contents in (product + _MARKER, prefix + product, _MARKER + product):
        part.write_bytes(_container(contents))
        with pytest.raises(ValueError, match="CATPart.*CATProduct"):
            ci._validate_part(part)


def test_matching_sibling_is_never_selected_for_part_or_product(part, tmp_path, monkeypatch):
    sibling = part.with_suffix(".step")
    sibling.write_bytes(_STEP)
    product = part.with_suffix(".CATProduct")
    product.write_bytes(_container(b"\x34\x0aCATProduct\x9f"))
    original = Path.open

    def tracked_open(path, *args, **kwargs):
        assert path != sibling
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", tracked_open)
    monkeypatch.setattr(ci, "_cadmpeg_executable", Mock(side_effect=RuntimeError("reader unavailable")))
    with pytest.raises(RuntimeError, match="reader unavailable"), ci.resolve_catia_source(part, stage_parent=tmp_path):
        pytest.fail("implicit companion selected")
    with pytest.raises(ValueError, match="companion-step"), ci.resolve_catia_source(product):
        pytest.fail("implicit assembly selected")
    assert not list(tmp_path.glob(".cad-v5-*"))


def test_explicit_companion_keeps_distinct_evidence_and_cleans_on_consumer_error(part, tmp_path):
    companion = tmp_path / "different.StP"
    companion.write_bytes(b"\xef\xbb\xbf\n" + _STEP)
    with pytest.raises(RuntimeError, match="drawing failed"):
        with ci.resolve_catia_source(part, companion_step_path=companion, stage_parent=tmp_path) as (step, info):
            assert step != companion and step.read_bytes() == companion.read_bytes()
            assert step.parent.parent == tmp_path
            assert info["source_sha256"] == sha256(part.read_bytes()).hexdigest()
            assert info["step_sha256"] == sha256(companion.read_bytes()).hexdigest()
            assert info["method"] == "explicit_companion_step" and not info["native_geometry_read"]
            assert info["review_required"] and not info["pmi_verified"] and info["warnings"]
            raise RuntimeError("drawing failed")
    assert not step.parent.exists() and part.is_file() and companion.is_file()


@pytest.mark.parametrize("name,contents", [("bad.step", b"invalid"), ("empty.stp", b""), ("other.bin", _STEP)])
def test_reject_bad_companion_even_when_primary_is_valid(part, tmp_path, name, contents):
    companion = tmp_path / name
    companion.write_bytes(contents)
    with pytest.raises(ValueError), ci.resolve_catia_source(part, companion_step_path=companion, stage_parent=tmp_path):
        pytest.fail("invalid companion accepted")
    assert not list(tmp_path.glob(".cad-v5-*"))


def test_companion_digest_detects_change_while_staging(part, tmp_path, monkeypatch):
    companion = tmp_path / "assembly.stp"
    companion.write_bytes(_STEP)
    monkeypatch.setattr(ci.shutil, "copyfile", lambda src, dst: dst.write_bytes(src.read_bytes() + b"changed"))
    with pytest.raises(ValueError, match="changed"), ci.resolve_catia_source(
        part, companion_step_path=companion, stage_parent=tmp_path,
    ):
        pytest.fail("altered geometry accepted")
    assert not list(tmp_path.glob(".cad-v5-*"))


def _loss(code, severity="blocking", namespace="catia"):
    return {"code": {"value": {"code": code, "namespace": namespace}}, "severity": severity}


def _report():
    return {
        "command": "convert", "status": "ok", "generator": "cadmpeg 0.7.8+fixture",
        "decode_report": {"transfer": {"geometry_transferred": True},
                          "losses": [_loss("history.object-records-unresolved")]},
        "export": {"losses": [_loss("note", "warning")],
                   "census": {"counts": {"ADVANCED_FACE": 6, "MANIFOLD_SOLID_BREP": 1}}},
        "check_report": {"findings": [{"severity": "warning"}], "entity_counts": {"faces": 6, "bodies": 1}},
        "written_outputs": [{"path": "converted.step", "kind": "cad", "sha256": sha256(_STEP).hexdigest()}],
    }


@pytest.fixture
def reader(tmp_path, monkeypatch):
    from cad_skill_core.cad_drivers import native_ops

    monkeypatch.setattr(ci, "_cadmpeg_executable", lambda: tmp_path / "unused.exe")
    monkeypatch.setattr(native_ops, "_minimal_cli_tool_env", lambda *args: {})
    run = Mock()
    monkeypatch.setattr(ci.subprocess, "run", run)
    return run


@pytest.mark.parametrize("error", [OSError("unavailable"), subprocess.TimeoutExpired("reader", 90), None])
def test_reader_errors_leave_no_staging_or_published_step(part, tmp_path, reader, error):
    reader.side_effect = error
    reader.return_value = subprocess.CompletedProcess([], returncode=1)
    out = tmp_path / "out"
    with pytest.raises(RuntimeError if error else ValueError):
        ci.convert_catia_part_to_step(part, out)
    command, = reader.call_args.args
    opts = reader.call_args.kwargs
    assert opts["shell"] is False and 0 < opts["timeout"] <= 90
    assert {"--reject-errors", "--reject-empty", "--no-salvage", "--geometry-findings"} <= set(command)
    assert not opts["cwd"].exists() and not list(out.iterdir())


def _simulate_output(report):
    def run(command, *, cwd, **kwargs):
        assert (cwd / "part.CATPart").read_bytes() == _container()
        (cwd / "converted.step").write_bytes(_STEP)
        (cwd / "map.json").write_text(json.dumps(report), encoding="utf-8")
        return subprocess.CompletedProcess(command, returncode=0)
    return run


@pytest.mark.parametrize("change", [
    lambda r: r["written_outputs"][0].update(sha256="0" * 64),
    lambda r: r["written_outputs"][0].update(path="../other.step"),
    lambda r: r["decode_report"]["transfer"].update(geometry_transferred=False),
    lambda r: r["decode_report"]["losses"].append(_loss("unknown.blocking")),
    lambda r: r["export"]["losses"].append(_loss("history.modeling-scope-unresolved", namespace="other")),
    lambda r: r["check_report"]["findings"].append({"severity": "error"}),
    lambda r: r["check_report"]["entity_counts"].update(bodies=False),
    lambda r: r["export"]["census"]["counts"].update(ADVANCED_FACE=5),
    lambda r: r["export"]["census"]["counts"].update(ADVANCED_FACE=6.0),
    lambda r: r["export"]["census"]["counts"].update(MANIFOLD_SOLID_BREP=True),
    lambda r: r.update(generator="cadmpeg 0.0"),
    lambda r: r.pop("written_outputs"),
])
def test_untrusted_report_stops_before_shape_validation(part, tmp_path, reader, monkeypatch, change):
    report = _report()
    change(report)
    reader.side_effect = _simulate_output(report)
    monkeypatch.setattr(ci, "_solid_evidence", lambda *args: pytest.fail("untrusted STEP reached geometry check"))
    out = tmp_path / "out"
    with pytest.raises(ValueError):
        ci.convert_catia_part_to_step(part, out)
    assert not list(out.iterdir())


def test_native_publication_preserves_existing_exports_and_reports_review(part, tmp_path, reader, monkeypatch):
    reader.side_effect = _simulate_output(_report())
    monkeypatch.setattr(ci, "_solid_evidence", lambda step, report: {"solid_count": 1})
    out = tmp_path / "out"
    out.mkdir()
    existing = out / "converted.step"
    existing.write_bytes(b"original")
    results = [ci.convert_catia_part_to_step(part, out) for _ in range(2)]
    paths = {Path(res["output_step_path"]) for res in results}
    assert len(paths) == 2 and all(p.read_bytes() == _STEP for p in paths)
    assert existing.read_bytes() == b"original" and set(out.iterdir()) == paths | {existing}
    info = results[0]["source_import"]
    assert results[0]["status"] == "partial" and info["review_required"] and info["native_geometry_read"]
    assert info["conversion"]["loss_counts"] == {"history.object-records-unresolved": 1, "note": 1}
    assert info["conversion"]["finding_counts"] == {"warning": 1}
    assert part.read_bytes() == _container()


_GEOMETRY = {
    "bbox_mm": [0., 0., 0., 10., 10., 10.], "centroid_mm": [5., 5., 5.],
    "volume_mm3": 1000., "surface_mm2": 600., "solid_count": 1,
}


@pytest.mark.parametrize("change,metric", [
    ({"bbox_mm": [0., 0., 0., 10.03, 10., 10.]}, "bbox_delta_mm"),
    ({"centroid_mm": [5., 5., 5.03]}, "centroid_delta_mm"),
    ({"volume_mm3": 1001.}, "volume_relative"),
    ({"surface_mm2": 601.}, "surface_relative"),
    ({"solid_count": 2}, "solid_count"),
])
def test_each_reference_mismatch_prevents_publication(part, tmp_path, reader, monkeypatch, change, metric):
    from cad_skill_core.modeling3d import projected_assembly

    reader.side_effect = _simulate_output(_report())
    monkeypatch.setattr(projected_assembly, "inspect_projected_assembly", lambda path: None)
    monkeypatch.setattr(ci, "_solid_evidence", lambda step, report=None: _GEOMETRY if report else {**_GEOMETRY, **change})
    reference = tmp_path / "reference.stp"
    reference.write_bytes(_STEP)
    out = tmp_path / "out"
    with pytest.raises(ValueError, match=metric):
        ci.convert_catia_part_to_step(part, out, reference_step_path=reference)
    assert not list(out.iterdir())
    assert ci._compare_reference(_GEOMETRY, _GEOMETRY)["geometry_equivalence_verified"] is False


def test_invalid_cavity_crossing_the_outer_shell_is_rejected(tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeSolid
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    def hollow_cube(x):
        # Both shells are individually closed. At x=7 the 4 mm cavity
        # crosses the outer wall by 1 mm despite a positive signed volume.
        outer = BRepPrimAPI_MakeBox(10, 10, 10).Shell()
        inner = BRepPrimAPI_MakeBox(gp_Pnt(x, 3, 3), 4, 4, 4).Shell()
        inner.Reverse()
        shape = BRepBuilderAPI_MakeSolid(outer, inner).Solid()
        step = tmp_path / f"cube-{x}.step"
        writer = STEPControl_Writer()
        writer.Transfer(shape, STEPControl_AsIs)
        writer.Write(str(step))
        return step

    valid = hollow_cube(3)
    report = {"reported_face_count": 12, "reported_body_count": 1}
    metrics = ci._solid_evidence(valid, report)
    assert metrics["self_intersection_check"] == "passed"
    assert metrics["volume_mm3"] == pytest.approx(936)
    with pytest.raises(ValueError):
        ci._solid_evidence(valid, {**report, "reported_face_count": 11})
    with pytest.raises(ValueError, match="BOPAlgo_SelfIntersect|自相交"):
        ci._solid_evidence(hollow_cube(7), report)
