"""A successful conversion is only a candidate until all required checks pass."""
from contextlib import nullcontext
import copy
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import ezdxf
import pytest

from cad_skill_core.autocad import executor
from cad_skill_core.cad_drivers import delivery_evidence as native
from cad_skill_core.inspection import unified_acceptance as acceptance
from cad_skill_core.revision.common import sha256_file


def _sheet(directory):
    target = directory / "plate.dxf"
    doc = ezdxf.new("R2018", units=4)
    doc.modelspace().add_line((0, 0), (40, 0))
    doc.saveas(target)
    return target


@pytest.mark.parametrize("opensource", [False, True])
def test_both_style_inspections_must_match_in_the_backend_evidence_location(opensource):
    from cad_skill_core.inspection.engineering_style import inspect_engineering_style

    doc = ezdxf.new("R2018")
    doc.modelspace().add_circle((5, 5), 4)
    expected = inspect_engineering_style(doc)
    assert expected["status"] == "passed"
    check = acceptance._delivery_style_problem
    pair = {"source": expected.copy(), "readback": expected.copy()}
    nested = {}
    record = {"checks": {"dxf_readback_equivalence": nested}}
    if opensource:
        record["verification_backend"] = "opensource_vector_closed_loop"
    location, other = (record, nested) if opensource else (nested, record)
    other["engineering_style"] = copy.deepcopy(pair)
    assert check(record, expected) == "engineering_style"
    location["engineering_style"] = pair
    assert check(record, expected) is None
    for side in ("source", "readback"):
        del pair[side]
        assert check(record, expected) == "engineering_style"
        for field in ("schema", "mode", "presentation", "status", "issues"):
            pair[side] = {k: v for k, v in expected.items() if k != field}
            assert check(record, expected) == "engineering_style"
        for change in ({"status": "failed"}, {"status": True}, {"issues": [{"code": "LOCKED_CONTENT"}]}):
            pair[side] = {**expected, **change}
            assert check(record, expected) == f"engineering_style:{side}_failed"
        for change in ({"mode": "presentation"}, {"presentation": "景观效果图"}):
            pair[side] = {**expected, **change}
            assert check(record, expected) == "engineering_style:request_mismatch"
        pair[side] = expected.copy()


@pytest.mark.parametrize("state", ["incomplete", "blocked", "failed", "pending_confirmation", "schematic_only"])
def test_unready_spec_stops_before_reusing_or_exporting(tmp_path, monkeypatch, state):
    target = _sheet(tmp_path)
    (tmp_path / "drawing-spec.json").write_text(json.dumps({"validation": {"readiness": state}}), encoding="utf-8")
    (tmp_path / "delivery-evidence.json").write_text("{}", encoding="utf-8")

    def forbidden(*args, **kwargs):
        pytest.fail("A rejected source cannot reuse a converter receipt or start conversion")

    monkeypatch.setattr(acceptance, "run_formal_delivery_verification", forbidden)
    monkeypatch.setattr(acceptance, "verify_delivery_evidence_freshness", forbidden)
    for force in (False, True):
        report = acceptance.run_unified_acceptance(
            target, tier="delivery", run_native_delivery=force, delivery_output_dir=tmp_path / "delivery",
            output_report_path=tmp_path / "review.json",
        )
        persisted = json.loads((tmp_path / "review.json").read_text(encoding="utf-8"))
        assert persisted["workflow"] == report["workflow"]
        assert report["workflow"]["origin"] == "external"
        assert report["workflow"]["readiness"] == state
        assert report["status"] == ("pending_confirmation" if state in ("pending_confirmation", "schematic_only")
                                     else "failed")
        assert report["delivery_allowed"] is report["workflow"]["acceptance"]["delivery_allowed"] is False
        assert report["checks_by_id"]["formal_dwg_pdf_delivery"]["evidence"]["blocked_before_export"]
        assert not (tmp_path / "delivery").exists()


def test_light_does_not_grant_permission_and_forged_provenance_is_stale(tmp_path):
    target = _sheet(tmp_path)
    report = acceptance.run_unified_acceptance(target, tier="light")
    assert report["status"] == "passed" and report["delivery_allowed"] is False
    assert report["workflow"]["origin"] == "external"
    assert acceptance.verify_acceptance_report_freshness(report, expected_target_dxf=target)["fresh"]
    forged = copy.deepcopy(report)
    forged["workflow"]["origin"] = "controlled_pipeline"
    for check in forged["checks"]:
        if check["id"] == "geometry_and_dimension_truth":
            check["evidence"]["workflow"].update(origin="controlled_pipeline",
                                                   review_sha256=acceptance._review_digest(forged["workflow"]))
    state = acceptance.verify_acceptance_report_freshness(forged, expected_target_dxf=target)
    assert not state["fresh"] and "workflow:changed_review" in state["mismatches"]
    report["delivery_allowed"] = True
    assert not acceptance.verify_acceptance_report_freshness(report, expected_target_dxf=target)["fresh"]


def test_crashing_converter_cannot_leave_a_public_file(tmp_path, monkeypatch):
    target = _sheet(tmp_path)
    doc = ezdxf.readfile(target)
    doc.modelspace().add_circle((20, 12), 5)
    doc.saveas(target)
    output = tmp_path / "publish"

    def crash(*args, output_dir, **kwargs):
        assert output_dir != output
        (output_dir / "drawing.dwg").write_bytes(b"partial")
        raise subprocess.CalledProcessError(-1073741819, ["converter"])

    monkeypatch.setattr(acceptance, "run_formal_delivery_verification", crash)
    report = acceptance.run_unified_acceptance(target, tier="delivery", delivery_output_dir=output)
    assert report["status"] == "failed" and not report["delivery_allowed"]
    evidence = report["checks_by_id"]["formal_dwg_pdf_delivery"]["evidence"]
    assert evidence["error_type"] == "CalledProcessError" and evidence["failed_stage"] == "conversion"
    assert not output.exists()


@pytest.mark.parametrize("message,success", [
    ("共发现 0 个错误", True), ("Total errors found: 0", True),
    ("共找到 1 处错误", False), ("Total errors found 2", False), ("", False), ("crash", False),
])
def test_native_console_requires_complete_zero_error_audit(tmp_path, monkeypatch, message, success):
    def fake_process(*args, stdout_path, stderr_path, **kwargs):
        if message == "crash":
            raise OSError("process launch failed")
        stdout_path.write_text(message + "\nTEST_DONE\n", encoding="utf-16")
        stderr_path.write_bytes(b"")
        return executor._ProcessOutcome(0, False)

    monkeypatch.setattr(native, "build_console_command", lambda *a: ["mock"])
    monkeypatch.setattr(native, "_minimal_driver_env", lambda *a: {})
    monkeypatch.setattr(native, "_hold_installation_binaries", lambda *a: nullcontext())
    monkeypatch.setattr(executor, "_run_process", fake_process)
    ok, _, _, _ = native._run_console_script(
        SimpleNamespace(product_name="mock"), stage_dir=tmp_path, input_file=tmp_path / "mock.dwg",
        script_text="_.AUDIT\n_Yes\n", required_sentinel="TEST_DONE", timeout_seconds=5,
    )
    assert ok is success


def test_reopen_only_with_the_same_trusted_console(tmp_path, monkeypatch):
    sample = bytearray(512)
    sample[:6] = b"AC1032"
    sample[13:17] = (128).to_bytes(4, "little")
    sample[19:21] = (30).to_bytes(2, "little")
    source = tmp_path / "part.dwg"
    source.write_bytes(sample)
    expected = sha256_file(source)
    installation = SimpleNamespace(trusted=True, console_exe=tmp_path / "console.exe", driver_id="zwcad",
                                   version="test", release_code="2026")
    driver = {"driver_id": "zwcad", "console_exe": str(installation.console_exe), "version": "test",
              "release_code": "2026", "status": "executed"}
    visited = []

    def select(**kwargs):
        assert kwargs["driver_preference"] == "zwcad" and not kwargs["allow_oda"]
        return installation, "", None

    def fake_script(candidate, *, stage_dir, input_file, script_text, **kwargs):
        visited.append(candidate.driver_id)
        assert candidate is installation and "_.DXFOUT" in script_text
        assert input_file != source and sha256_file(input_file) == expected
        _sheet(stage_dir).rename(stage_dir / "readback.dxf")
        return True, "", None, None

    monkeypatch.setattr(native, "select_preferred_installation", select)
    monkeypatch.setattr(native, "_run_console_script", fake_script)
    mismatch = native.readback_via_selected_console(source, tmp_path / "wrong", dict(driver, version="other"))
    assert mismatch["status"] == "unavailable" and not visited
    result = native.readback_via_selected_console(source, tmp_path / "live", driver)
    assert sha256_file(Path(result["dxf_path"])) == result["readback_dxf_sha256"]
    assert expected == result["readback_dwg_sha256"] == sha256_file(source)
    assert visited == ["zwcad"]
