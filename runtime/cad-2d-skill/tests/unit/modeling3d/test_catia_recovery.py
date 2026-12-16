"""The native second pass may replace only individually proved losses."""

from copy import deepcopy
import hashlib
import json

import pytest

from cad_skill_core.modeling3d import catia_recovery as recovery
from cad_skill_core.modeling3d.catia_topology import STEP_COUNTS

from tests.unit.modeling3d.test_catia_intersections import _native


_HEADER = b"ISO-10303-21;\n"


def _identity(path):
    return {"kind": "cad", "path": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _loss(name, severity="error", namespace="step", kind="topology_not_transferred"):
    return {"code": {"value": {"namespace": namespace, "code": name, "kind": kind}},
            "severity": severity, "message": "fixture"}


def _setup(tmp_path, monkeypatch, fault=None):
    model = _native()
    part = tmp_path / "part.CATPart"
    part.write_bytes(b"temporary native fixture")
    source = tmp_path / "converted.step"
    source.write_bytes(_HEADER + b"original")
    counts = {k: len(v) for k, v in model["geometry"].items()}
    counts["surfaces_unknown_geometry"] = 0
    native = {
        "status": "ok", "refusal": None, "ir_version": "11", "generator": recovery._READER,
        "command": "convert", "written_outputs": [_identity(source)],
        "decode_report": {"transfer": {"geometry_transferred": True},
                          "losses": [_loss("history.object-records-unresolved", "blocking", "catia", "history")]},
        "check_report": {"findings": [], "entity_counts": counts},
        "export": {"identity": {"kind": "native", "target": "step:ap214"},
                   "losses": [], "census": {"counts": {"ADVANCED_FACE": 1, "EDGE_CURVE": 4}}},
    }
    for face in ("left", "right", "top"):
        native["export"]["losses"].extend([
            {**_loss("topology.shell-omitted-outer-face"),
             "message": f"shell shell omitted face {face} because the face has no writable topology"},
            {**_loss("topology.face-omitted-outer-loop"),
             "message": f"face {face} omitted loop {face} because the loop has no writable topology"},
        ])
    calls = []

    def reader(exe, stage, args):
        command = args[0]
        calls.append(command)
        assert stage == tmp_path and "--no-salvage" in args and "--limits" in args
        output = stage / args[args.index("-o") + 1]
        assert not output.exists()
        report = deepcopy(native)
        report["command"] = command
        if command == "dump":
            output.write_text(json.dumps(model), encoding="utf8")
            report["written_outputs"] = [_identity(output), {"kind": "decode_sidecar", "path": "model.cadir.fidelity.json"}]
        else:
            assert args[1:4] == ["solved.cadir.json", "--input-format", "cadir"]
            assert {"--reject-errors", "--geometry-findings", "--reject-empty"} <= set(args)
            solved = json.loads((stage / args[1]).read_text(encoding="utf8"))
            assert solved["geometry"]["edges"] == model["geometry"]["edges"]
            assert all(c["geometry"]["value"]["kind"] != "unknown" for c in solved["geometry"]["curves"])
            output.write_bytes(_HEADER + b"recovered")
            report["decode_report"] = None
            report["written_outputs"] = [_identity(output)]
            report["export"]["losses"] = []
            report["export"]["census"]["counts"] = {name: counts[k] for k, name in STEP_COUNTS.items()}
        if fault:
            fault(command, report)
        (stage / args[args.index("--report") + 1]).write_text(json.dumps(report), encoding="utf8")

    monkeypatch.setattr(recovery, "_run_reader", reader)
    return part, source, native, calls


def test_reexport_keeps_native_loss_and_records_both_stages(tmp_path, monkeypatch):
    part, source, native, calls = _setup(tmp_path, monkeypatch)
    candidate, report = recovery.recover_carriers(None, part, source, native)
    assert calls == ["dump", "convert"]
    assert source.read_bytes() == _HEADER + b"original"
    assert candidate.read_bytes() == _HEADER + b"recovered"
    assert report["reported_face_count"] == 4 and report["reported_body_count"] == 1
    assert report["repairs"][0]["resolved_carriers"] == 2
    assert report["loss_counts"] == {"history.object-records-unresolved": 1}
    assert report["original_export_omissions"] == {
        "topology.face-omitted-outer-loop": 3, "topology.shell-omitted-outer-face": 3,
    }
    assert report["native_cadir_sha256"] == _identity(tmp_path / "model.cadir.json")["sha256"]
    assert report["original_step_sha256"] == _identity(source)["sha256"]


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(generator="cadmpeg 0.7.8+different"),
    lambda d: d.update(status="refused"),
    lambda d: d["written_outputs"][0].update(sha256="0" * 64),
    lambda d: d["decode_report"]["transfer"].update(geometry_transferred=False),
    lambda d: d["decode_report"]["losses"].append(_loss("unrecognized", "blocking", "catia")),
    lambda d: d["export"]["losses"].append(_loss("topology.region-deleted")),
    lambda d: d["export"]["losses"].append(_loss("topology.face-incomplete-bounds", namespace="elsewhere")),
    lambda d: d["check_report"]["findings"].append({"severity": "error"}),
    lambda d: d["check_report"]["entity_counts"].update(faces=0),
    lambda d: d["check_report"]["entity_counts"].update(bodies=True),
    lambda d: d["check_report"]["entity_counts"].update(shells=2),
])
def test_unrelated_loss_or_bad_envelope_never_invokes_second_pass(tmp_path, monkeypatch, mutate):
    part, source, report, calls = _setup(tmp_path, monkeypatch)
    mutate(report)
    assert recovery.recover_carriers(None, part, source, report) is None
    assert not calls


@pytest.mark.parametrize("phase,mutate", [
    ("dump", lambda d: d["written_outputs"][0].update(path="../model.cadir.json")),
    ("dump", lambda d: d["written_outputs"][0].update(sha256="f" * 64)),
    ("dump", lambda d: d["decode_report"]["losses"].clear()),
    ("dump", lambda d: d["written_outputs"][1].update(kind="cad")),
    ("convert", lambda d: d["written_outputs"][0].update(sha256="e" * 64)),
    ("convert", lambda d: d["export"]["losses"].append(_loss("topology.face-incomplete-bounds"))),
    ("convert", lambda d: d["check_report"]["findings"].append({"severity": "error"})),
    ("convert", lambda d: d["check_report"]["entity_counts"].update(vertices=3)),
    ("convert", lambda d: d["export"]["census"]["counts"].update(ORIENTED_EDGE=2)),
    ("convert", lambda d: d["export"]["census"]["counts"].update(OPEN_SHELL=1)),
    ("convert", lambda d: d["export"]["census"]["counts"].update(MANIFOLD_SOLID_BREP=True)),
    ("convert", lambda d: d.update(decode_report={"losses": []})),
])
def test_different_source_or_incomplete_second_pass_stays_rejected(tmp_path, monkeypatch, phase, mutate):
    def fault(command, report):
        if phase == command:
            mutate(report)

    part, source, native, calls = _setup(tmp_path, monkeypatch, fault)
    assert recovery.recover_carriers(None, part, source, native) is None
    assert calls[-1] == phase
    assert source.read_bytes() == _HEADER + b"original"


def test_recovered_regions_may_touch_but_must_not_overlap_or_contain_one_another():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cad_skill_core.modeling3d.catia_input import _check_disjoint_regions

    def cube(x, size=2.):
        return BRepPrimAPI_MakeBox(gp_Pnt(x, 0, 0), size, size, size).Solid()

    assert _check_disjoint_regions([cube(0), cube(2), cube(6)]) == 3
    for other in (cube(1), cube(0), cube(0.3, 0.5)):
        with pytest.raises(ValueError):
            _check_disjoint_regions([cube(0), other])
    with pytest.raises(ValueError):
        _check_disjoint_regions([cube(0)] * 17)
