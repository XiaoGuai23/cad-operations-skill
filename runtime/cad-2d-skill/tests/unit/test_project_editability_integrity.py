"""Rule validation and refusal to certify missing or altered delivery evidence."""
from __future__ import annotations

import json
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.inspection import project_editability as pe
from cad_skill_core.revision.common import sha256_file


SCHEMA = "cad-project-editability/v1"
POLICY = {"schema": SCHEMA, "layers": [{"layer": "尺寸", "minimum_counts": {"DIMENSION": 1}}]}


def _policy(tmp_path):
    path = tmp_path / "项目.json"
    path.write_text(json.dumps(POLICY, ensure_ascii=False), encoding="utf-8")
    return pe.load_project_rules(path)


@pytest.mark.parametrize("outcome", ["missing", "conversion_error", "wrong_driver"])
def test_explicit_libredwg_readback_never_switches_drivers(tmp_path, monkeypatch, outcome):
    from cad_skill_core.cad_drivers import native_ops

    rules, binding = _policy(tmp_path)
    dwg = tmp_path / "sealed.dwg"
    dwg.write_bytes(b"AC1032" + bytes(128))
    entry = {"path": str(dwg), "sha256": sha256_file(dwg)}

    def reject_native(*args, **kwargs):
        pytest.fail("Unexpected native driver fallback")

    monkeypatch.setattr(native_ops, "execute_native_cad_job", reject_native)
    if outcome == "wrong_driver":
        def unexpected_driver(*args, **kwargs):
            return {"status": "succeeded", "driver_id": "other", "dxf_path": "ignored.dxf"}

        monkeypatch.setattr(pe, "convert_dwg_to_dxf_verified", unexpected_driver)
    else:
        monkeypatch.setattr(native_ops, "_find_libredwg_cli", lambda _: None if outcome == "missing" else tmp_path / "reader")

        def reject_conversion(*args, **kwargs):
            raise OSError("readback not available")

        monkeypatch.setattr(native_ops.subprocess, "run", reject_conversion)
    check = pe.project_editability_check(rules, binding, entry, libredwg_only=True)
    if outcome == "missing":
        assert check["status"] == "pending_confirmation"
        assert "LibreDWG" in check["evidence"]["error"]
    else:
        assert check["status"] == "failed"
        assert ("driver" if outcome == "wrong_driver" else "readback not available") in check["evidence"]["error"]
    assert sha256_file(dwg) == entry["sha256"]


def test_many_layer_rules_scan_each_layout_once(monkeypatch):
    doc = ezdxf.new("R2018")
    model = doc.modelspace()
    sheet = doc.layouts.new("图纸A")
    rules = []
    for i in range(32):
        layer = f"支管-{i:02d}"
        doc.layers.add(layer)
        for j in range(24):
            model.add_line((i, j), (i + 1, j), dxfattribs={"layer": layer})
        rules.append({"layer": layer, "minimum_counts": {"LINE": 24}, "allowed_types": ["LINE"]})
    sheet.add_circle((1, 2), 3, dxfattribs={"layer": "支管-02"})
    rules.append({"layout": "图纸a", "layer": "支管-02", "minimum_counts": {"CIRCLE": 1}})
    rules.append({"layout": "MODEL", "layer": "支管-02", "locked": False})
    hits = 0
    get_layer = pe._layer

    def observe(entity):
        nonlocal hits
        hits += 1
        return get_layer(entity)

    monkeypatch.setattr(pe, "_layer", observe)
    observations = {}
    policy = pe.EditabilityRules.model_validate({"schema": SCHEMA, "layers": rules})
    assert pe.inspect_editability(doc, policy, observations=observations) == []
    assert hits == len(model) + len(sheet)
    assert observations["layers"][-2]["counts"] == {"CIRCLE": 1}
    assert observations["layers"][-1]["counts"] == {"LINE": 24}
    assert len(observations["layers"][-1]["sample_handles"]) == 20


def test_bom_and_case_with_original_digest(tmp_path):
    p = tmp_path / "规则.JSON"
    p.write_text(json.dumps(POLICY, ensure_ascii=False), encoding="utf-8-sig")
    rules, binding = pe.load_project_rules(p)
    assert rules.layers[0].layer == "尺寸"
    assert binding == {"path": str(p.resolve()), "sha256": sha256_file(p), "size": p.stat().st_size}


@pytest.mark.parametrize("condition", [
    '"minimum_counts":{"dimension":1,"DIMENSION ":2}',
    '"minimum_counts":{"DIMENSION":2,"DIMENSION":1}',
    '"minimum_counts":{"DIMENSION":1},"allowed_types":["line"]',
    '"associative_hatches":true,"allowed_types":["line"]',
    '"minimum_counts":{"DIMENSION":false}',
    '"minimum_counts":{"DIMENSION":0}',
    '"locked":"false"',
    '"lineweight":73',
    '"color_aci":256',
    '"visible":false,"visible":true',
])
def test_ambiguous_or_invalid_rule_is_rejected(tmp_path, condition):
    p = tmp_path / "rules.json"
    p.write_text('{"schema":"' + SCHEMA + '","layers":[{"layer":"DIM",' + condition + '}]}', encoding="utf-8")
    with pytest.raises(ValueError):
        pe.load_project_rules(p)


def test_layer_controls_handle_evidence_and_nested_reference():
    doc = ezdxf.new()
    layer = doc.layers.add("尺寸", color=3, lineweight=35)
    model = doc.modelspace()
    dim = model.add_linear_dim(base=(0, 15), p1=(0, 0), p2=(5, 0), dxfattribs={"layer": "尺寸"})
    dim.render()
    rules = pe.EditabilityRules.model_validate({
        "schema": SCHEMA, "layers": [{**POLICY["layers"][0], "locked": False, "visible": True,
                                       "plottable": True, "color_aci": 3, "lineweight": 35}],
        "forbidden_objects": ["xref"],
    })
    observations = {}
    assert pe.inspect_editability(doc, rules, observations=observations) == []
    observed = observations["layers"][0]
    assert observed["counts"] == {"DIMENSION": 1}
    assert observed["sample_handles"] == [dim.dimension.dxf.handle]
    layer.lock()
    layer.off()
    layer.dxf.plot = 0
    layer.dxf.lineweight = 50
    layer.color = 1
    model.add_blockref("missing_definition", (0, 0))
    issues = pe.inspect_editability(doc, rules)
    assert {f["code"] for f in issues} == {
        "layer_locked", "layer_visible", "layer_plottable", "layer_color_aci",
        "layer_lineweight", "unresolved_insert",
    }


def test_missing_scale_and_nan_cannot_produce_passing_or_non_json_report():
    doc = ezdxf.new("R2018")
    layout = doc.layouts.new("图纸一")
    vp = layout.add_viewport(center=(5, 5), size=(10, 5), view_center_point=(0, 0), view_height=10)
    rules = pe.EditabilityRules.model_validate({"schema": SCHEMA, "viewports": [{"layout": "图纸一", "scale": 0.5}]})
    obs = {}
    assert not pe.inspect_editability(doc, rules, observations=obs)
    assert obs["viewports"][0]["scale"] == 0.5
    vp.dxf.view_height = float("nan")
    findings = pe.inspect_editability(doc, rules, observations=obs)
    assert any(f["code"] == "viewport_scale" and f["actual"] is None for f in findings)
    json.dumps([findings, obs], allow_nan=False)


@pytest.mark.parametrize("failure", [
    "rules", "source", "snapshot", "malformed", "missing_driver", "passthrough", "outside",
    "unavailable", "no_binding", "valid",
])
def test_readback_must_match_rules_snapshot_and_original(tmp_path, monkeypatch, failure):
    rules, binding = _policy(tmp_path)
    dwg = tmp_path / "x.dwg"
    dwg.write_bytes(b"AC1032" + bytes(128))
    entry = {"path": str(dwg), "sha256": sha256_file(dwg).upper()}
    if failure == "no_binding":
        entry.pop("path")

    def convert(source, output):
        if failure == "unavailable":
            return {"status": "unavailable", "error_code": "no-reader"}
        if failure == "malformed":
            return {}
        if failure == "snapshot":
            source.write_bytes(b"modified")
        if failure == "source":
            dwg.write_bytes(b"replaced")
        if failure == "rules":
            Path(binding["path"]).write_text("{}", encoding="utf-8")
        output.mkdir()
        path = (tmp_path if failure == "outside" else output) / "out.dxf"
        doc = ezdxf.new()
        doc.layers.add("尺寸")
        doc.modelspace().add_linear_dim(base=(0, 15), p1=(0, 0), p2=(5, 0),
                                         dxfattribs={"layer": "尺寸"}).render()
        doc.saveas(path)
        driver = {"passthrough": "dxf-passthrough", "missing_driver": ""}.get(failure, "test-reader")
        return {"driver_id": driver, "status": "succeeded", "dxf_path": str(path)}

    monkeypatch.setattr(pe, "convert_dwg_to_dxf_verified", convert)
    check = pe.project_editability_check(rules, binding, entry)
    if failure == "valid":
        assert check["status"] == "passed", check
        assert check["evidence"]["observations"]["layers"][0]["counts"] == {"DIMENSION": 1}
    elif failure == "unavailable":
        assert check["status"] == "pending_confirmation"
        assert check["evidence"]["error"] == "no-reader"
    else:
        assert check["status"] == "failed" and check["evidence"]["error"], check
