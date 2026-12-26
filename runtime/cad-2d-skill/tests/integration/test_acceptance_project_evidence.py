"""Acceptance output isolation, exact project binding, and a real LibreDWG round trip."""
import copy
import json
import os
from pathlib import Path
import shutil

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core.cad_drivers.native_ops import probe_dwg_converter_status
from cad_skill_core.cad_drivers.delivery_evidence import resolve_plot_layouts, verify_delivery_evidence_freshness
from cad_skill_core.inspection import unified_acceptance as ua
from cad_skill_core.native_regression import FIXTURE
from cad_skill_core.mcp import create_mcp_http_app
from cad_skill_core.mcp.registry import call_mcp_tool
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.web_assets import resolve_public_doc_or_example_file


def _drawing_and_rules(tmp_path):
    root = tmp_path / "drawings"
    root.mkdir()
    src = root / "plate.dxf"
    shutil.copyfile(resolve_public_doc_or_example_file("examples", FIXTURE), src)
    rules = tmp_path / "project.json"
    rules.write_text(json.dumps({
        "schema": "cad-project-editability/v1",
        "layers": [{"layer": "DIM", "minimum_counts": {"dimension": 2}, "locked": False,
                    "visible": True, "plottable": True, "color_aci": 3, "lineweight": 35}],
        "forbidden_objects": ["image", "proxy", "xref", "underlay"],
    }), encoding="utf-8-sig")
    return src, rules


@pytest.mark.parametrize("status", ["not-installed", "untrusted"])
def test_pending_driver_summary_distinguishes_live_and_saved_checks(tmp_path, monkeypatch, status):
    src, _ = _drawing_and_rules(tmp_path)
    pending = {"status": "pending_confirmation", "missing_evidence": ["dwg_reopen_audit"],
               "driver": {"status": status, "reason": "fixture"}}
    monkeypatch.setattr(ua, "run_formal_delivery_verification", lambda *a, **kw: pending)
    report = ua.run_unified_acceptance(src, tier="delivery", driver_preference="autocad")
    formal = report["checks_by_id"]["formal_dwg_pdf_delivery"]
    assert formal["status"] == "pending_confirmation"
    assert ("身份校验未通过" in formal["summary_zh"]) == (status == "untrusted")
    assert "签名" not in formal["summary_zh"]
    saved = src.with_name("delivery-evidence.json")
    saved.write_text(json.dumps(pending), encoding="utf-8")
    monkeypatch.setattr(ua, "verify_delivery_evidence_freshness", lambda *a, **kw: {
        "fresh": True, "status": pending["status"], "missing_evidence": pending["missing_evidence"]})
    monkeypatch.setattr(ua, "run_formal_delivery_verification", lambda *a, **kw: pytest.fail("live check"))
    report = ua.run_unified_acceptance(src, tier="light")
    formal = report["checks_by_id"]["formal_dwg_pdf_delivery"]
    assert formal["status"] == "pending_confirmation"
    assert formal["evidence"]["driver"] == pending["driver"]
    assert "已保存" in formal["summary_zh"] and "未重新探测" in formal["summary_zh"]


@pytest.mark.parametrize("explicit_main", [False, True])
def test_libredwg_preserves_first_floating_view_and_source_bytes(tmp_path, explicit_main):
    from ezdxf.lldxf.const import VSF_VIEWPORT_ZOOM_LOCKING
    from cad_skill_core.cad_drivers.native_ops import convert_dxf_to_dwg_verified, convert_dwg_to_dxf_verified
    from cad_skill_core.dxf_safety import read_dxf_readonly_cached, readonly_dxf_parse_scope

    probe = probe_dwg_converter_status(libredwg_only=True)
    if not probe["ready"] or probe["active_driver"] != "libredwg":
        pytest.skip("Requires a LibreDWG writer and reader")
    doc = ezdxf.new("R2018")
    doc.modelspace().add_line((0, 0), (30, 40))
    doc.layers.add("窗口边框", color=4, lineweight=13)
    page = doc.layouts.new("底板详图")
    if explicit_main:
        page.page_setup(size=(297, 210), units="mm")
    page.add_viewport(center=(55, 50), size=(40, 30), view_center_point=(15, 20), view_height=60,
                      dxfattribs={"layer": "窗口边框", "flags": VSF_VIEWPORT_ZOOM_LOCKING})
    drawing = tmp_path / "plate.dxf"
    doc.saveas(drawing)
    before = sha256_file(drawing)
    with readonly_dxf_parse_scope():
        parsed = read_dxf_readonly_cached(drawing)
        view_count = len(parsed.layouts.get("底板详图").viewports())
        result = convert_dxf_to_dwg_verified(drawing, tmp_path / "files")
        assert result["status"] == "succeeded", result
        assert len(parsed.layouts.get("底板详图").viewports()) == view_count
        assert sha256_file(drawing) == before

    reopened = convert_dwg_to_dxf_verified(Path(result["dwg_path"]), tmp_path / "readback")
    assert reopened["status"] == "succeeded", reopened
    read = ezdxf.readfile(reopened["dxf_path"])
    viewports = read.layouts.get("底板详图").viewports()
    vp, = [item for item in viewports if item.dxf.id > 1]
    assert vp.dxf.layer == "窗口边框" and vp.get_scale() == pytest.approx(0.5)
    assert vp.dxf.flags & VSF_VIEWPORT_ZOOM_LOCKING
    assert tuple(vp.dxf.view_center_point)[:2] == pytest.approx((15, 20))
    assert all(v.dxf.layer in read.layers for v in viewports)


def test_pending_rule_binding_is_not_interchangeable_with_a_neighbour(tmp_path):
    src, rules = _drawing_and_rules(tmp_path)
    report_path = src.parent / "report.json"
    rep = ua.run_unified_acceptance(src, tier="delivery", run_native_delivery=False,
                                    output_report_path=report_path, editability_rules=rules)
    assert rep["checks_by_id"]["project_editability"]["status"] == "pending_confirmation"

    def verify(payload, expected=rules):
        return ua.verify_acceptance_report_freshness(payload, expected_target_dxf=src,
                                                      expected_editability_rules=expected)

    assert verify(report_path)["fresh"]
    assert not ua.verify_acceptance_report_freshness(report_path)["fresh"]  # external JSON needs explicit trust
    other = src.parent / "other.json"
    shutil.copyfile(rules, other)
    assert not verify(report_path, other)["fresh"]
    for bad in (None, {"path": str(other)}, {"path": str(other), "sha256": sha256_file(other)}):
        invalid = copy.deepcopy(rep)
        if bad:
            invalid["bound_artifacts"]["editability_rules"] = bad
        else:
            invalid["bound_artifacts"].pop("editability_rules")
        assert not verify(invalid)["fresh"]
    invalid = copy.deepcopy(rep)
    invalid["checks_by_id"]["project_editability"]["evidence"]["rules_sha256"] = "a" * 64
    assert not verify(invalid)["fresh"]
    rules.write_text("{}", encoding="utf-8")
    assert "editability_rules:sha256_changed" in verify(report_path)["mismatches"]


@pytest.mark.parametrize("request_layouts", [[], [" "], ["Model\n"], ["missing"]])
def test_invalid_layout_requests_cannot_disappear_when_no_driver_runs(tmp_path, request_layouts):
    src, _ = _drawing_and_rules(tmp_path)
    with pytest.raises(ValueError, match="layout"):
        ua.run_unified_acceptance(src, tier="delivery", run_native_delivery=False, plot_layouts=request_layouts)


def test_console_cannot_omit_populated_chinese_layout_or_repeat_case_aliases(tmp_path):
    doc = ezdxf.new()
    doc.layouts.new("工程图").add_text("材料明细")
    doc.layouts.new("Sheet A").add_circle((10, 10), 5)
    src = tmp_path / "demo.dxf"
    doc.saveas(src)
    for mode in ("auto", "all"):
        with pytest.raises(ValueError, match="ASCII"):
            resolve_plot_layouts(src, mode)
    assert resolve_plot_layouts(src, ["model", "MODEL", "sheet a"]) == ["Model", "Sheet A"]
    with pytest.raises(ValueError, match="layout"):
        resolve_plot_layouts(src, ["Sheet B"])


def test_cached_delivery_has_to_match_explicit_sheet_order_and_count(tmp_path):
    if not probe_dwg_converter_status(libredwg_only=True)["ready"]:
        pytest.skip("Requires a DWG writer and reader")
    src, rules = _drawing_and_rules(tmp_path)
    doc = ezdxf.readfile(src)
    for name in ("装配图", "剖面图"):
        page = doc.layouts.new(name)
        page.page_setup(size=(297, 210), margins=(0, 0, 0, 0), units="mm")
        page.add_viewport(center=(148, 105), size=(130, 90), view_center_point=(50, 25), view_height=90)
    doc.saveas(src)
    report = ua.run_unified_acceptance(
        src, tier="delivery", run_native_delivery=True, driver_preference="opensource",
        delivery_output_dir=src.parent / "deliv", editability_rules=rules, plot_layouts=["装配图", "剖面图"],
    )
    delivery = report["checks_by_id"]["formal_dwg_pdf_delivery"]
    assert delivery["status"] == "passed", delivery["summary_zh"]
    ev_file = Path(delivery["evidence"]["evidence_path"])
    raw = json.loads(ev_file.read_text(encoding="utf-8"))
    assert raw["plot_layouts"] == ["装配图", "剖面图"]
    assert raw["bound_files"]["delivered_pdf"]["page_count"] == 2
    # The PDF and its filesystem digest are untouched. The recorded page checks
    # must still agree with the overall verdict, sheet order and PDF identity.
    def check_path(*keys):
        return ("checks", "pdf_independent_replot_compare", *keys)

    for fields, value in (
        (("plot_layouts",), list(reversed(raw["plot_layouts"]))),
        (("driver", "status"), "pdf-only"),
        (("bound_files", "delivered_pdf", "page_count"), "2"),
        (("pdf_stream_digest", "digest_sha256"), "a" * 64),
        (("checks", "dwg_reopen_audit", "conversion_reused"), 1),
        (("checks", "dxf_readback_equivalence", "layer_state_check"), None),
        (("checks", "dxf_readback_equivalence", "layer_state_check", "source_layers"), True),
        (("checks", "dxf_readback_equivalence", "layer_state_check", "compared_layers"), 0),
        (("checks", "dxf_readback_equivalence", "layer_state_check", "changes"), [{"layer": "DIM"}]),
        (("checks", "dxf_readback_equivalence", "edit_geometry_check"), None),
        (("checks", "dxf_readback_equivalence", "edit_geometry_check", "schema"), "unknown"),
        (("checks", "dxf_readback_equivalence", "edit_geometry_check", "source_units"), True),
        (("checks", "dxf_readback_equivalence", "edit_geometry_check", "readback_units"), 998),
        (("checks", "dxf_readback_equivalence", "edit_geometry_check", "source_digest"), ""),
        (("checks", "dxf_readback_equivalence", "edit_geometry_check", "readback_digest"), "f" * 64),
        (("checks", "dxf_readback_equivalence", "edit_geometry_check", "text_styles"), None),
        (("checks", "dxf_readback_equivalence", "edit_geometry_check", "text_styles", "source_styles"), True),
        (("checks", "dxf_readback_equivalence", "edit_geometry_check", "text_styles", "readback_styles"), -1),
        (("checks", "dxf_readback_equivalence", "edit_geometry_check", "text_styles", "changes"), ["font"]),
        (("checks", "representative_object_editability", "probe", "entity_type"), "INSERT"),
        (check_path("id"), "dwg_reopen_audit"),
        (check_path("pdf_compare"), None),
        (check_path("pdf_compare", "pages", 0, "status"), "failed"),
        (check_path("pdf_compare", "pages", 1, "page_number"), 1),
        (check_path("pdf_compare", "replot_page_count"), 3),
        (check_path("pdf_compare", "engines_distinct"), False),
        (check_path("pdf_compare", "delivered_pdf_sha256"), "a" * 64),
        (check_path("ctb_stream_verification", "status"), "failed"),
        (check_path("ctb_stream_verification", "pages", 0, "layout_name"), "Model"),
    ):
        trial = copy.deepcopy(raw)
        target = trial
        for key in fields[:-1]:
            target = target[key]
        target[fields[-1]] = value
        assert not verify_delivery_evidence_freshness(trial, allowed_roots=[src.parent])["fresh"], fields
    for key in ("verification_backend", "plot_layouts", "driver"):
        trial = copy.deepcopy(raw)
        del trial[key]
        assert not verify_delivery_evidence_freshness(trial, allowed_roots=[src.parent])["fresh"]
    for bad in (["装配图"], ["装配图", "装配图"], [None, []], [], "Model"):
        forged = {**raw, "plot_layouts": bad}
        assert not verify_delivery_evidence_freshness(forged, allowed_roots=[src.parent])["fresh"]
    for proposed in (["剖面图", "装配图"], ["Model"], "all", ["装配图", "剖面图"]):
        checked = ua.run_unified_acceptance(
            src, tier="delivery", run_native_delivery=False, delivery_evidence_path=ev_file,
            plot_layouts=proposed,
        )
        item = checked["checks_by_id"]["formal_dwg_pdf_delivery"]
        if proposed == raw["plot_layouts"]:
            assert item["status"] == "passed"
            assert "开源" in item["summary_zh"] and "原生" not in item["title_zh"]
        else:
            assert item["status"] == "failed"
            assert "plot_layouts:request_mismatch" in item["evidence"]["freshness"]["mismatches"]


def test_legacy_readback_proof_and_unruled_delivery_freshness(tmp_path):
    if not probe_dwg_converter_status(libredwg_only=True)["export_ready"]:
        pytest.skip("Requires a DWG writer and reader")
    src, _ = _drawing_and_rules(tmp_path)
    saved = src.parent / "accepted.json"
    rep = ua.run_unified_acceptance(
        src, tier="delivery", run_native_delivery=True, driver_preference="opensource",
        output_report_path=saved,
    )
    assert "project_editability" not in rep["checks_by_id"]
    assert rep["status"] == "passed"
    assert ua.verify_acceptance_report_freshness(saved)["fresh"]
    formal = rep["checks_by_id"]["formal_dwg_pdf_delivery"]
    raw = json.loads(Path(formal["evidence"]["evidence_path"]).read_text(encoding="utf8"))
    prior = copy.deepcopy(raw)
    prior["checks"]["dxf_readback_equivalence"].pop("layer_state_check")
    state = verify_delivery_evidence_freshness(prior, allowed_roots=[src.parent])
    assert state["fresh"] and state["status"] == "pending_confirmation"
    assert state["missing_evidence"] == ["layer_state_check"]
    prior = copy.deepcopy(raw)
    style_check = prior["checks"]["dxf_readback_equivalence"]["edit_geometry_check"].pop("text_styles")
    assert style_check["changes"] == []
    assert style_check["source_styles"] == style_check["readback_styles"]
    state = verify_delivery_evidence_freshness(prior, allowed_roots=[src.parent])
    assert state["fresh"] and state["status"] == "pending_confirmation"
    assert state["missing_evidence"] == ["text_style_check"]
    previous = src.parent / "before-style-check.json"
    previous.write_text(json.dumps(prior), encoding="utf8")
    old_report = ua.run_unified_acceptance(
        src, tier="delivery", run_native_delivery=False, delivery_evidence_path=previous,
    )
    old_formal = old_report["checks_by_id"]["formal_dwg_pdf_delivery"]
    assert old_formal["status"] == "pending_confirmation"
    assert "文字样式" in old_formal["summary_zh"]
    prior = copy.deepcopy(raw)
    geometry = prior["checks"]["dxf_readback_equivalence"].pop("edit_geometry_check")
    assert geometry["source_digest"] == geometry["readback_digest"]
    assert geometry["source_units"] == geometry["readback_units"]
    state = verify_delivery_evidence_freshness(prior, allowed_roots=[src.parent])
    assert state["fresh"] and state["status"] == "pending_confirmation"
    assert state["missing_evidence"] == ["edit_geometry_check"]
    prior = copy.deepcopy(raw)
    assert prior["checks"]["dxf_readback_equivalence"]["edit_geometry_check"].pop("schema") == "cad-edit-geometry/v1"
    state = verify_delivery_evidence_freshness(prior, allowed_roots=[src.parent])
    assert state["fresh"] and state["status"] == "pending_confirmation"
    assert state["missing_evidence"] == ["edit_geometry_check"]
    prior = copy.deepcopy(raw)
    prior["checks"]["dwg_reopen_audit"].pop("conversion_reused")
    state = verify_delivery_evidence_freshness(prior, allowed_roots=[src.parent])
    assert state["fresh"] and state["status"] == "pending_confirmation"
    prior["checks"]["representative_object_editability"].pop("probe")
    prior["checks"]["dwg_reopen_audit"].pop("readback_dxf_sha256")
    old = src.parent / "previous-delivery.json"
    old.write_text(json.dumps(prior), encoding="utf8")
    status = verify_delivery_evidence_freshness(old)
    assert status["fresh"] and status["status"] == "pending_confirmation"
    no_backend = copy.deepcopy(prior)
    del no_backend["verification_backend"]
    assert not verify_delivery_evidence_freshness(no_backend, allowed_roots=[src.parent])["fresh"]
    cached = ua.run_unified_acceptance(
        src, tier="delivery", run_native_delivery=False, delivery_evidence_path=old,
    )
    assert cached["status"] == "pending_confirmation"
    assert "readback_entity_copy" in cached["checks_by_id"]["formal_dwg_pdf_delivery"]["missing_evidence"]
    assert "回读对象" in saved.with_suffix(".md").read_text(encoding="utf8")
    for asserted in (False, 1, "true"):
        invalid = copy.deepcopy(raw)
        invalid["checks"]["representative_object_editability"]["probe"]["translated"] = asserted
        assert not verify_delivery_evidence_freshness(invalid, allowed_roots=[src.parent])["fresh"]
    missing = copy.deepcopy(rep)
    del missing["bound_artifacts"]["delivery_evidence"]
    assert not ua.verify_acceptance_report_freshness(missing, expected_target_dxf=src)["fresh"]
    altered = copy.deepcopy(rep)
    altered["checks_by_id"]["formal_dwg_pdf_delivery"]["evidence"]["plot_layouts"] = ["other"]
    assert not ua.verify_acceptance_report_freshness(altered, expected_target_dxf=src)["fresh"]
    # Even if both embedded check indexes agree, the signed-off object must
    # still be the one that the separate delivery file actually tested.
    forged = json.loads(saved.read_text(encoding="utf8"))
    entry = forged["checks_by_id"]["formal_dwg_pdf_delivery"]
    row = next(c for c in forged["checks"] if c["id"] == "formal_dwg_pdf_delivery")
    for value in (False, 1):
        for check in (entry, row):
            check["evidence"]["checks"]["representative_object_editability"]["probe"]["translated"] = value
        state = ua.verify_acceptance_report_freshness(forged, expected_target_dxf=src)
        assert not state["fresh"] and "formal_dwg_pdf_delivery:evidence_mismatch" in state["mismatches"]
    # The report and evidence JSON stay byte-identical throughout these edits.
    for role in ("delivered_pdf", "delivered_dwg"):
        path = Path(raw["bound_files"][role]["path"])
        data = path.read_bytes()
        path.write_bytes(data + b"\n")
        state = ua.verify_acceptance_report_freshness(saved)
        assert not state["fresh"] and any(role in m for m in state["mismatches"])
        path.write_bytes(data)
    assert ua.verify_acceptance_report_freshness(saved)["fresh"]


def test_invalid_file_evidence_is_a_failed_freshness_check(tmp_path):
    target = tmp_path / "delivery-evidence.json"
    target.write_bytes(b"{")
    assert not verify_delivery_evidence_freshness(target)["fresh"]


def test_companion_evidence_cannot_truncate_a_drawing_via_a_hardlink(tmp_path, capsys):
    from cad_skill_core.cli import main

    src, _ = _drawing_and_rules(tmp_path)
    user = src.with_suffix(".dwg")
    user.write_bytes(b"Existing drawing, do not change")
    alias = src.with_suffix(".delivery-evidence.json")
    os.link(user, alias)
    before = user.read_bytes()
    main(["acceptance", str(src), "--tier", "delivery", "--run-native", "--driver", "opensource", "--json"])
    capsys.readouterr()
    assert user.read_bytes() == before


def test_acceptance_rechecks_same_size_same_timestamp_text_edit(tmp_path):
    from cad_skill_core.dxf_safety import readonly_dxf_parse_scope

    src, _ = _drawing_and_rules(tmp_path)
    stat = src.stat()
    original = src.read_bytes()
    updated = original.replace("⌀20".encode(), "⌀55".encode())
    assert original != updated and len(original) == len(updated)
    with readonly_dxf_parse_scope():
        first = ua.run_unified_acceptance(src, tier="delivery", run_native_delivery=False)
        assert first["checks_by_id"]["geometry_and_dimension_truth"]["status"] == "passed"
        src.write_bytes(updated)
        os.utime(src, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        assert src.stat().st_mtime_ns == stat.st_mtime_ns
        changed = ua.run_unified_acceptance(src, tier="delivery", run_native_delivery=False)
        assert changed["target_dxf"]["sha256"] != first["target_dxf"]["sha256"]
        assert changed["checks_by_id"]["geometry_and_dimension_truth"]["status"] == "failed"
        assert changed["status"] == "failed"


def test_unified_audit_does_not_repair_the_shared_read_only_drawing(tmp_path):
    from cad_skill_core.dxf_safety import read_dxf_readonly_cached

    src = tmp_path / "invalid-linetype.dxf"
    doc = ezdxf.new()
    line = doc.modelspace().add_line((0, 0), (5, 1))
    line.dxf.linetype = "MISSING-LTYPE"
    doc.saveas(src)
    cached = read_dxf_readonly_cached(src)
    assert cached.modelspace()[0].dxf.linetype == "MISSING-LTYPE"
    for _ in range(2):
        report = ua.run_unified_acceptance(src)
        assert report["checks_by_id"]["geometry_and_dimension_truth"]["evidence"]["dxf_audit_fixes"] > 0
        assert cached.modelspace()[0].dxf.linetype == "MISSING-LTYPE"


@pytest.mark.parametrize("change", ["target_dxf", "editability_rules"])
def test_acceptance_does_not_publish_a_report_on_midflight_edit(tmp_path, monkeypatch, change):
    from cad_skill_core.inspection import visual_gate

    src, rules = _drawing_and_rules(tmp_path)
    out = tmp_path / "report.json"
    original = visual_gate.run_visual_containment_gate

    def inspect_then_edit(*args, **kwargs):
        result = original(*args, **kwargs)
        edited = rules if change == "editability_rules" else src
        with edited.open("ab") as stream:
            stream.write(b" ")
        return result

    monkeypatch.setattr(visual_gate, "run_visual_containment_gate", inspect_then_edit)
    with pytest.raises(ValueError, match=f"{change} changed during acceptance"):
        ua.run_unified_acceptance(src, tier="delivery", run_native_delivery=False, editability_rules=rules,
                                  output_report_path=out, visual_gate=True, merkle_manifest=True)
    assert not out.exists() and not out.with_suffix(".md").exists()
    assert not (tmp_path / "merkle-delivery-manifest.json").exists()


@pytest.mark.parametrize("output", ["source", "rules", "dwg", "redline", "png", "manifest", "evidence"])
def test_unsafe_report_or_redline_destinations_are_blocked_before_work(tmp_path, output, monkeypatch):
    src, rules = _drawing_and_rules(tmp_path)
    original = {p: p.read_bytes() for p in [src, rules]}
    original[tmp_path / "existing.dwg"] = b"original"
    (tmp_path / "existing.dwg").write_bytes(b"original")
    opts = {
        "source": {"output_report_path": src}, "rules": {"output_report_path": rules},
        "dwg": {"output_report_path": tmp_path / "existing.dwg"},
        "redline": {"emit_redline_dxf_path": src}, "png": {"emit_redline_png_path": src},
        "manifest": {"output_report_path": tmp_path / "merkle-delivery-manifest.json", "merkle_manifest": True},
        "evidence": {"output_report_path": tmp_path / "delivery-evidence.json"},
    }[output]
    monkeypatch.setattr(ua, "run_formal_delivery_verification", lambda *a, **kw: pytest.fail("started delivery"))
    with pytest.raises(ValueError):
        ua.run_unified_acceptance(src, tier="delivery", editability_rules=rules, **opts)
    assert all(p.read_bytes() == b for p, b in original.items())


def test_stale_delivery_bindings_are_not_read_as_trusted_paths(tmp_path):
    src, rules = _drawing_and_rules(tmp_path)
    for malformed in ([], {"schema": "cad-delivery-evidence/v1", "bound_files": ["bad"]}):
        ev = src.parent / "stale.json"
        ev.write_text(json.dumps(malformed), encoding="utf-8")
        rep = ua.run_unified_acceptance(src, tier="delivery", editability_rules=rules, delivery_evidence_path=ev)
        assert rep["status"] == "failed"
        assert rep["checks_by_id"]["project_editability"]["status"] == "pending_confirmation"


def test_delivery_checks_cached_placeholder_values_before_passing(tmp_path):
    source = resolve_public_doc_or_example_file("examples", FIXTURE.replace("fixed-mm.dxf", "fixed.dxf"))
    src = tmp_path / "old.dxf"
    shutil.copyfile(source, src)
    report = ua.run_unified_acceptance(src, tier="delivery", run_native_delivery=False)
    truth = report["checks_by_id"]["geometry_and_dimension_truth"]
    assert report["status"] == truth["status"] == "failed"
    assert {m["displayed_value"] for m in truth["evidence"]["dimension_geometry_mismatches"]} == {10000, 2000}


@pytest.mark.parametrize("persistent", [False, True])
def test_libredwg_project_readback_stays_on_the_selected_driver(tmp_path, monkeypatch, persistent):
    import tempfile

    from cad_skill_core.cad_drivers import native_ops
    from cad_skill_core.inspection import project_editability

    if not native_ops._libredwg_converter_status()["ready"]:
        pytest.skip("Requires LibreDWG writer and reader")
    pytest.importorskip("matplotlib")
    src, rules = _drawing_and_rules(tmp_path)
    original = sha256_file(src)

    def reject_native(*args, **kwargs):
        pytest.fail("An explicit LibreDWG delivery attempted unrelated CAD discovery")

    snapshots = []
    convert = project_editability.convert_dwg_to_dxf_verified

    def observe(snapshot, output, **kwargs):
        assert kwargs.get("libredwg_only") is True
        snapshots.append((snapshot.resolve(), sha256_file(snapshot)))
        return convert(snapshot, output, **kwargs)

    monkeypatch.setattr(project_editability, "convert_dwg_to_dxf_verified", observe)
    monkeypatch.setattr(native_ops, "execute_native_cad_job", reject_native)
    monkeypatch.setattr(native_ops, "select_preferred_installation", reject_native)
    # Keep the implicit delivery in the same ordinary, isolated test directory.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    dest = src.parent / "output" if persistent else None
    report = ua.run_unified_acceptance(
        src, tier="delivery", run_native_delivery=True, driver_preference="opensource",
        delivery_output_dir=dest, editability_rules=rules,
    )
    formal = report["checks_by_id"]["formal_dwg_pdf_delivery"]
    assert formal["status"] == "passed", formal["summary_zh"]
    assert formal["evidence"]["driver"]["driver_id"] == "libredwg"
    project = report["checks_by_id"]["project_editability"]
    assert project["status"] == "passed", project
    assert project["evidence"]["readback_driver"] == "libredwg"
    assert project["evidence"]["required_readback_driver"] == "libredwg"
    assert project["evidence"]["observations"]["layers"][0]["counts"]["DIMENSION"] == 2
    assert sha256_file(src) == original
    assert len(snapshots) == 1
    assert snapshots[0][1] == project["evidence"]["delivered_dwg_sha256"]
    assert not snapshots[0][0].exists()
    if persistent:
        dwg = Path(formal["evidence"]["bound_files"]["delivered_dwg"]["path"]).resolve()
        assert snapshots[0][0] != dwg and snapshots[0][1] == sha256_file(dwg)
        repeated = ua.run_unified_acceptance(
            src, tier="delivery", run_native_delivery=False, driver_preference="opensource",
            delivery_evidence_path=dest / "delivery-evidence.json", editability_rules=rules,
        )
        checked = repeated["checks_by_id"]["project_editability"]
        assert checked["status"] == "passed" and checked["evidence"]["readback_driver"] == "libredwg"
        assert len(snapshots) == 2 and snapshots[1][0] != dwg and not snapshots[1][0].exists()
        assert snapshots[1][1] == sha256_file(dwg)
        original_state = ua.verify_acceptance_report_freshness(
            repeated, expected_target_dxf=src, expected_editability_rules=rules,
        )
        assert original_state["fresh"], original_state["mismatches"]
        for key in ("readback_driver", "required_readback_driver", None):
            altered = copy.deepcopy(repeated)
            for row in [*altered["checks"], altered["checks_by_id"]["project_editability"]]:
                if row["id"] != "project_editability":
                    continue
                if key is None:
                    row["evidence"].pop("required_readback_driver", None)  # legacy report
                else:
                    row["evidence"][key] = "unrelated"
            state = ua.verify_acceptance_report_freshness(
                altered, expected_target_dxf=src, expected_editability_rules=rules,
            )
            if key is None:
                assert state["fresh"], state
            else:
                assert "project_editability:invalid_readback_result" in state["mismatches"]


def test_real_layer_properties_bound_after_delivery_and_tamper(tmp_path):
    if not probe_dwg_converter_status(libredwg_only=True)["ready"]:
        pytest.skip("Requires a DWG writer and reader")
    pytest.importorskip("matplotlib")
    src, rules = _drawing_and_rules(tmp_path)
    report_path = src.parent / "report.json"
    other = src.with_suffix(".dwg")
    other.write_bytes(b"original user drawing")
    rep = ua.run_unified_acceptance(
        src, tier="delivery", run_native_delivery=True, driver_preference="opensource",
        output_report_path=report_path, editability_rules=rules, merkle_manifest=True,
    )
    assert other.read_bytes() == b"original user drawing"
    project = rep["checks_by_id"]["project_editability"]
    assert project["status"] == "passed", project
    ev = project["evidence"]
    assert ev["observations"]["layers"][0]["counts"]["DIMENSION"] == 2
    assert ev["rules_sha256"] == sha256_file(rules)
    assert ev["readback_driver"] != "dxf-passthrough"
    assert rep["merkle_manifest"]["leaves"]["audit_evidence_leaf"]["audit_report"]["editability_rules_sha256"] == sha256_file(rules)
    info = rep["checks_by_id"]["formal_dwg_pdf_delivery"]["evidence"]["bound_files"]["delivered_dwg"]
    delivered = Path(info["path"])
    assert delivered != other and sha256_file(delivered) == ev["delivered_dwg_sha256"]

    def verify():
        return ua.verify_acceptance_report_freshness(report_path, expected_target_dxf=src,
                                                      expected_editability_rules=rules)

    assert verify()["fresh"], verify()
    for key, value in (("readback_driver", "dxf-passthrough"), ("readback_dxf_sha256", "bad"),
                       ("findings", [{"code": "layer_locked"}]), ("observations", None)):
        trial = copy.deepcopy(rep)
        row = trial["checks_by_id"]["project_editability"]
        row["evidence"][key] = value
        trial["checks"] = [row if c["id"] == "project_editability" else c for c in trial["checks"]]
        state = ua.verify_acceptance_report_freshness(
            trial, expected_target_dxf=src, expected_editability_rules=rules,
        )
        assert "project_editability:invalid_readback_result" in state["mismatches"]
    incomplete = copy.deepcopy(rep)
    del incomplete["checks_by_id"]["project_editability"]
    del incomplete["bound_artifacts"]["editability_rules"]
    assert not ua.verify_acceptance_report_freshness(incomplete, expected_target_dxf=src)["fresh"]
    # Only this test's disposable copy is changed.
    with delivered.open("ab") as stream:
        stream.write(b"altered")
    stale = verify()
    assert not stale["fresh"] and any("delivered_dwg" in m for m in stale["mismatches"])


@pytest.mark.parametrize("route,flags", [
    ("acceptance", {"tier": "delivery"}),
    ("acceptance", {"tier": "delivery", "visual_gate": True, "merkle_manifest": True}),
    ("score", {"include_unified_acceptance": True, "acceptance_tier": "delivery"}),
])
def test_http_acceptance_and_score_bind_the_same_project_rules(tmp_path, route, flags):
    src, rules = _drawing_and_rules(tmp_path)
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        response = client.post(f"/api/v1/tasks/{route}", json={
            "dxf_path": str(src), "editability_rules_path": str(rules),
            "run_native_delivery": False, **flags,
        })
        assert response.status_code == 200, response.text[:500]
        result = response.json()
        rep = result.get("unified_acceptance", result)
        project = rep["checks_by_id"]["project_editability"]
        assert project["status"] == "pending_confirmation"
        assert project["evidence"]["rules_sha256"] == sha256_file(rules)
        assert rep["bound_artifacts"]["editability_rules"]["path"] == str(rules.resolve())


@pytest.mark.parametrize("tool", ["cad_run_acceptance", "cad_score_drawing"])
def test_mcp_rejects_external_blank_or_ignored_project_rules(tmp_path, tool):
    src, rules = _drawing_and_rules(tmp_path)
    sandbox = MCPWorkspaceSandbox(src.parent)
    args = {"dxf_path": str(src), "run_native_delivery": False}
    tier_key = "tier" if tool == "cad_run_acceptance" else "acceptance_tier"
    if tool == "cad_score_drawing":
        args["include_unified_acceptance"] = True
    for name in (str(rules), "  "):
        result = call_mcp_tool(sandbox, tool, {**args, tier_key: "delivery", "editability_rules_path": name})
        assert result["isError"] and result["structuredContent"]["status"] == "error"
    local = src.with_suffix(".json")
    shutil.copyfile(rules, local)
    result = call_mcp_tool(sandbox, tool, {**args, tier_key: "light", "editability_rules_path": str(local)})
    assert result["isError"] and result["structuredContent"]["status"] == "error"
    if tool == "cad_score_drawing":
        args["include_unified_acceptance"] = False
        result = call_mcp_tool(sandbox, tool, {**args, tier_key: "delivery", "editability_rules_path": str(local)})
        assert result["isError"] and result["structuredContent"]["status"] == "error"


@pytest.mark.parametrize("visual", [False, True])
def test_http_real_delivery_exposes_only_published_task_files(tmp_path, visual):
    if not probe_dwg_converter_status(libredwg_only=True).get("export_ready"):
        pytest.skip("DWG conversion tools unavailable")
    pytest.importorskip("matplotlib")
    src, rules = _drawing_and_rules(tmp_path)
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        rsp = client.post("/api/v1/tasks/acceptance", json={
            "dxf_path": str(src), "tier": "delivery", "driver_preference": "opensource",
            "visual_gate": visual, "editability_rules_path": str(rules), "plot_layouts": ["Model"],
        })
        assert rsp.status_code == 200, rsp.text[:300]
        rep = rsp.json()
        assert rep["checks_by_id"]["project_editability"]["status"] == "passed", rep["summary"]
        arts = {a["name"]: a for a in rep["artifacts"]}
        assert {"plate.dwg", "plate.pdf", "delivery-evidence.json"} <= arts.keys()
        assert any(name.endswith(".md") for name in arts)
        assert "project.json" not in arts and "plate.dxf" not in arts and "readback.dxf" not in arts
        for item in arts.values():
            data = client.get(item["download_url"])
            assert data.status_code == 200, item
            assert data.content == Path(item["path"]).read_bytes()
            assert item["sha256"] == sha256_file(Path(item["path"]))


@pytest.mark.parametrize(
    "scenario, expected_status, counts, note",
    [
        ("clean", "healthy", {}, ""),
        ("unitless", "warning", {"UNITLESS_DRAWING": 1}, "未声明单位"),
        ("gap", "critical", {"OPEN_CONTOUR_GAP": 1}, "端点间隙"),
        ("empty", "healthy", {"ZERO_LENGTH_DEGENERATE": 1}, "旧图审计"),
    ],
)
def test_acceptance_exposes_legacy_findings_without_relaxing_checks(tmp_path, scenario, expected_status, counts, note):
    doc = ezdxf.new("R2018")
    doc.units = 0 if scenario == "unitless" else 4
    msp = doc.modelspace()
    msp.add_line((0, 0), (10, 0))
    if scenario == "gap":
        msp.add_line((11, 0), (22, 0))
    if scenario == "empty":
        msp.add_text("", dxfattribs={"insert": (50, 50)})
    src = tmp_path / "gap.dxf"
    doc.saveas(src)
    original = src.read_bytes()
    for _ in range(2):
        report = ua.run_unified_acceptance(src, tier="light", run_native_delivery=False)
        check = report["checks_by_id"]["geometry_and_dimension_truth"]
        assert check["status"] == "passed"
        evidence = check["evidence"]
        assert evidence["dxf_audit_errors"] == 0
        assert evidence["legacy_audit_status"] == expected_status
        assert evidence["legacy_issue_counts"] == counts
        if note:
            assert note in check["summary_zh"] and note in report["markdown_summary"]
            assert next(iter(counts)) in report["markdown_summary"]
        else:
            assert "旧图审计" not in check["summary_zh"]
        evidence["legacy_issue_counts"]["caller"] = 99
    assert src.read_bytes() == original
