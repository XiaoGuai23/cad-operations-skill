"""Fallback conversions must provide the same evidence as the primary offline converter."""
import copy
from functools import wraps
import json
from pathlib import Path
import shutil
import subprocess

import ezdxf
import pytest

from cad_skill_core import delivery_copy, drawing_time_io
from cad_skill_core.cad_drivers import native_ops, offline_engines, vector_pdf_delivery
from cad_skill_core.cad_drivers.delivery_evidence import verify_delivery_evidence_freshness
from cad_skill_core.inspection import project_editability, unified_acceptance
from cad_skill_core.native_regression import FIXTURE
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.web_assets import resolve_public_doc_or_example_file
from cad_skill_core.writer_copy import clean_dxf_bytes


def _simulated_dwg():
    # Simulate an R2018 section header for isolated converter tests only.
    sample = bytearray(512)
    sample[:6] = b"AC1032"
    sample[13:17] = (128).to_bytes(4, "little")
    sample[19:21] = (30).to_bytes(2, "little")
    return bytes(sample)


@pytest.fixture
def offline_sheet(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib")
    source = tmp_path / "plate.dxf"
    shutil.copyfile(resolve_public_doc_or_example_file("examples", FIXTURE), source)
    rules = tmp_path / "project.json"
    rules.write_text(json.dumps({
        "schema": "cad-project-editability/v1",
        "layers": [{"layer": "DIM", "minimum_counts": {"dimension": 2}, "color_aci": 3}],
    }), encoding="utf-8")
    root = tmp_path / "bundle"
    calls = []
    sample = _simulated_dwg()

    def forbidden(*args, **kwargs):
        pytest.fail("Offline acceptance must never execute or discover desktop CAD")

    def simulate_converter(path, folder, stem, *, reading, timeout):
        calls.append("read" if reading else "write")
        ext = "dxf" if reading else "dwg"
        target = folder / (stem + "." + ext)
        if reading:
            assert path.read_bytes() == sample
            target.write_bytes(clean_dxf_bytes(source.read_bytes())[0])
        else:
            assert sha256_file(path) == sha256_file(source)
            target.write_bytes(sample)
        return {"driver_id": "acadsharp", "status": "succeeded", f"{ext}_path": str(target)}

    monkeypatch.setattr(native_ops, "execute_native_cad_job", forbidden)
    monkeypatch.setattr(native_ops, "select_preferred_installation", forbidden)
    monkeypatch.setattr(offline_engines, "bundle_root", lambda: root)
    monkeypatch.setattr(offline_engines, "sharp_worker", lambda: root / "converter")
    monkeypatch.setattr(offline_engines, "sharp_convert", simulate_converter)
    return source, rules, calls


@pytest.fixture
def with_primary(offline_sheet, monkeypatch):
    source, _, calls = offline_sheet
    primary = {tool: source.parent / (tool + ".exe") for tool in ("dwg2dxf", "dxf2dwg")}
    for path in primary.values():
        path.write_bytes(b"simulated")
    monkeypatch.setattr(native_ops, "_find_libredwg_cli", primary.get)
    monkeypatch.setattr(native_ops, "probe_dwg_converter_status",
                        lambda **kw: {"active_driver": "libredwg", "export_ready": True})
    return source, calls


@pytest.mark.parametrize(("error", "error_code"), [
    (subprocess.TimeoutExpired("private-filename", 120), "timeout"),
    (subprocess.CalledProcessError(0xC0000005, ["private-filename"]), "engine-crashed"),
])
def test_delivery_writer_failure_advances_without_relaunching_the_failed_writer(
    with_primary, monkeypatch, error, error_code,
):
    from cad_skill_core.cad_drivers import libredwg

    source, calls = with_primary

    def fail_once(*args, **kwargs):
        calls.append("failed-writer")
        raise error

    monkeypatch.setattr(libredwg, "encode_dwg", fail_once)
    report = vector_pdf_delivery.run_opensource_vector_delivery_verification(source, source.parent / "results")
    assert report["status"] == "passed", report["checks"]
    assert calls == ["failed-writer", "write", "read"]
    driver = report["driver"]
    assert driver["fallback_used"] and driver["engine_id"] == driver["readback_engine_id"] == "acadsharp"
    first = driver["engine_attempts"][0]
    assert first["operation"] == "write" and first["status"] == "failed" and first["error_code"] == error_code
    if error_code == "engine-crashed":
        assert first["exit_code"] == 0xC0000005
    assert "private-filename" not in str(report)


def test_delivery_timeout_in_reader_keeps_the_good_writer_and_tries_an_independent_reader(with_primary, monkeypatch):
    from cad_skill_core.cad_drivers import libredwg

    source, calls = with_primary

    def write(exe, src, dst, **kwargs):
        calls.append("primary-write")
        dst.write_bytes(_simulated_dwg())

    def fail(*args, **kwargs):
        calls.append("primary-read")
        raise subprocess.TimeoutExpired("private-filename", 120)

    monkeypatch.setattr(libredwg, "encode_dwg", write)
    monkeypatch.setattr(libredwg, "read_dwg", fail)
    report = vector_pdf_delivery.run_opensource_vector_delivery_verification(source, source.parent / "results")
    assert report["status"] == "passed", report["checks"]
    assert calls.count("primary-read") == 1 and calls[-1] == "read"
    driver = report["driver"]
    assert driver["fallback_used"] and driver["engine_id"] == "libredwg"
    assert driver["readback_engine_id"] == "acadsharp"
    first = driver["engine_attempts"][0]
    assert first["operation"] == "readback" and first["error_code"] == "timeout"
    assert "private-filename" not in str(report)


def test_cli_pending_diagnostic_is_private_to_checks_and_does_not_block_a_retry(offline_sheet, monkeypatch):
    from cad_skill_core.cli import main

    source, _, calls = offline_sheet
    destination = source.parent / "delivery-evidence.json"
    convert = unified_acceptance.run_formal_delivery_verification

    @wraps(convert)
    def pending(*args, **kwargs):
        result = convert(*args, **kwargs)
        assert result["status"] == "passed"
        check = "representative_object_editability"
        result["checks"][check].update(status="pending_confirmation", missing_evidence=[check])
        result.update(status="pending_confirmation", missing_evidence=[check])
        return result

    options = ["acceptance", str(source), "--tier", "delivery", "--driver", "opensource", "--fail-on-pending", "--json"]
    with monkeypatch.context() as patch:
        patch.setattr(unified_acceptance, "run_formal_delivery_verification", pending)
        assert main([*options, "--run-native"]) == 1
    diagnostic = json.loads(destination.read_text(encoding="utf-8"))
    assert diagnostic["artifact_role"] == "diagnostic" and not diagnostic["delivery_allowed"]
    assert diagnostic["status"] == "pending_confirmation"
    assert diagnostic["checks"]["pdf_independent_replot_compare"]["status"] == "passed"
    assert diagnostic["checks"]["representative_object_editability"]["status"] == "pending_confirmation"
    assert "bound_files" not in diagnostic and "local_delivery_receipt" not in diagnostic
    assert not verify_delivery_evidence_freshness(destination)["fresh"]
    assert not list(source.parent.rglob("*.dwg")) and not list(source.parent.rglob("*.pdf"))
    assert calls == ["write", "read"]
    assert main(options) == 0
    approved = source.parent / f"{source.stem}_delivery" / "delivery-evidence.json"
    assert verify_delivery_evidence_freshness(approved)["status"] == "passed"
    assert calls == ["write", "read", "write", "read"]


def test_independent_reader_is_pinned_across_checks_and_saved_evidence(offline_sheet):
    source, rules, calls = offline_sheet
    target = source.parent / "verified"
    original = sha256_file(source)
    for new in (True, False):
        options = ({"delivery_output_dir": target} if new
                   else {"delivery_evidence_path": target / "delivery-evidence.json"})
        report = unified_acceptance.run_unified_acceptance(
            source, tier="delivery", driver_preference="opensource",
            editability_rules=rules, run_native_delivery=new, **options,
        )
        checks = report["checks_by_id"]
        assert report["status"] == "passed", checks["formal_dwg_pdf_delivery"]
        delivery = checks["formal_dwg_pdf_delivery"]["evidence"]
        assert report["delivery_allowed"] is delivery["delivery_allowed"] is True
        assert report["workflow"]["origin"] == delivery["origin"] == "external"
        assert delivery["artifact_role"] == "formal_delivery"
        assert delivery["driver"]["fallback_used"]
        assert delivery["driver"]["engine_id"] == delivery["driver"]["readback_engine_id"] == "acadsharp"
        assert not delivery["checks"]["dwg_reopen_audit"]["conversion_reused"]
        project = checks["project_editability"]["evidence"]
        assert project["required_readback_engine"] == project["readback_engine"] == "acadsharp"
        assert project["observations"]["layers"][0]["counts"]["DIMENSION"] == 2
        state = unified_acceptance.verify_acceptance_report_freshness(
            report, expected_target_dxf=source, expected_editability_rules=rules,
        )
        assert state["fresh"], state
    assert calls == ["write", "read", "read", "read"]
    assert sha256_file(source) == original
    inflated = dict(delivery, artifact_role="verification_copy")
    state = verify_delivery_evidence_freshness(inflated, allowed_roots=[source.parent])
    assert "delivery:invalid_approval_scope" in state["mismatches"]
    false_origin = target / "false-origin.json"
    false_origin.write_text(json.dumps(dict(delivery, origin="controlled_pipeline")), encoding="utf-8")
    rejected = unified_acceptance.run_unified_acceptance(
        source, tier="delivery", delivery_evidence_path=false_origin, run_native_delivery=False, editability_rules=rules,
    )
    assert not rejected["delivery_allowed"]
    failures = rejected["checks_by_id"]["formal_dwg_pdf_delivery"]["evidence"]["freshness"]["mismatches"]
    assert "delivery:unverified_origin" in failures
    dwg = Path(delivery["bound_files"]["delivered_dwg"]["path"])
    with pytest.raises(ValueError):
        delivery_copy._read_dwg(dwg)
    with pytest.raises(ValueError):
        drawing_time_io._read_dwg(dwg)

    for key, value in (("readback_engine_id", "libredwg"), ("engine_id", []), ("fallback_used", False)):
        changed = copy.deepcopy(delivery)
        changed["driver"][key] = value
        state = verify_delivery_evidence_freshness(changed, allowed_roots=[source.parent])
        assert "dwg_reopen_audit:engine_mismatch" in state["mismatches"]
    for row in [*report["checks"], checks["project_editability"]]:
        if row["id"] == "project_editability":
            row["evidence"]["readback_engine"] = "libredwg"
    state = unified_acceptance.verify_acceptance_report_freshness(
        report, expected_target_dxf=source, expected_editability_rules=rules,
    )
    assert "project_editability:invalid_readback_result" in state["mismatches"]


def test_signed_receipt_allows_exact_split_workspace_paths_only(offline_sheet):
    source, _, _ = offline_sheet
    separate = source.parent.parent / (source.parent.name + "-proofs")
    separate.mkdir()
    spec = separate / "approved.json"
    spec.write_text(json.dumps({"validation": {"readiness": "fit_ready"}}), encoding="utf-8")
    approval = source.parent / "approval.json"
    report = unified_acceptance.run_unified_acceptance(
        source, tier="delivery", drawing_spec_path=spec, delivery_output_dir=separate, output_report_path=approval,
    )
    assert report["delivery_allowed"]
    for item in (report, approval):
        state = unified_acceptance.verify_acceptance_report_freshness(item, expected_target_dxf=source)
        assert state["fresh"], state
    assert not unified_acceptance.verify_acceptance_report_freshness(report)["fresh"]
    other = separate / "different.json"
    shutil.copyfile(spec, other)
    report["bound_artifacts"]["drawing_spec"]["path"] = str(other)
    state = unified_acceptance.verify_acceptance_report_freshness(report, expected_target_dxf=source)
    assert not state["fresh"] and "drawing_spec:unsafe_path" in state["mismatches"]


def test_a_complete_receipt_cannot_mix_dwg_and_checks_or_hide_its_approval(offline_sheet):
    source, rules, _ = offline_sheet
    folder = source.parent / "local"
    report = unified_acceptance.run_unified_acceptance(
        source, tier="delivery", delivery_output_dir=folder, editability_rules=rules,
    )
    assert report["delivery_allowed"]
    receipt = folder / "delivery-evidence.json"
    original = json.loads(receipt.read_text(encoding="utf-8"))
    assert original["local_delivery_receipt"]["schema"] == "cad-local-delivery/v1"
    assert report["local_acceptance_receipt"]["schema"] == "cad-local-acceptance/v1"
    # Single-file SHA validation is insufficient. Simulate another valid binary
    # paired with its own matching DWG readback hash but the first drawing's PDF.
    mixed = copy.deepcopy(original)
    binding = mixed["bound_files"]["delivered_dwg"]
    other = folder / "other.dwg"
    other.write_bytes(Path(binding["path"]).read_bytes()[:-1] + b"x")
    binding.update(path=str(other), sha256=sha256_file(other))
    mixed["checks"]["dwg_reopen_audit"]["readback_dwg_sha256"] = binding["sha256"]
    invalid = folder / "mixed.json"
    invalid.write_text(json.dumps(mixed), encoding="utf-8")
    check = verify_delivery_evidence_freshness(invalid, allowed_roots=[source.parent])
    assert not check["fresh"] and "delivery:receipt_mismatch" in check["mismatches"]
    result = unified_acceptance.run_unified_acceptance(
        source, tier="delivery", delivery_evidence_path=invalid, run_native_delivery=False, editability_rules=rules,
    )
    assert not result["delivery_allowed"] and result["status"] == "failed"
    for field, value in (("delivery_requirements", {}), ("driver", dict(original["driver"], engine_attempts=[]))):
        altered = dict(original, **{field: value})
        assert not verify_delivery_evidence_freshness(altered, allowed_roots=[source.parent])["fresh"]
    forged = copy.deepcopy(report)
    forged["checks_by_id"]["project_editability"]["summary_zh"] = "Unverified assertion"
    state = unified_acceptance.verify_acceptance_report_freshness(forged, expected_target_dxf=source)
    assert "workflow:unverified_acceptance_receipt" in state["mismatches"]


def test_saved_verification_copy_is_bound_to_requested_drawing_style(offline_sheet, monkeypatch):
    source, _, calls = offline_sheet
    result = vector_pdf_delivery.run_opensource_vector_delivery_verification(
        source, source.parent / "verified", presentation="彩平图",
    )
    assert result["artifact_role"] == "verification_copy" and not result["delivery_allowed"]
    receipt = Path(result["evidence_path"])
    assert verify_delivery_evidence_freshness(receipt, allowed_roots=[source.parent])["status"] == "passed"
    original = receipt.read_bytes()
    attempts = list(calls)
    for request in (None, "汇报展板", "彩平图"):
        report = unified_acceptance.run_unified_acceptance(
            source, tier="delivery", run_native_delivery=False, delivery_evidence_path=receipt,
            presentation=request,
        )
        formal = report["checks_by_id"]["formal_dwg_pdf_delivery"]
        if request == "彩平图":
            assert report["delivery_allowed"] and formal["status"] == "passed"
            assert unified_acceptance.verify_acceptance_report_freshness(report, expected_target_dxf=source)["fresh"]
            # The report remains byte-for-byte intact. A proof the active policy
            # no longer recognises must also block a replay of this approval.
            with monkeypatch.context() as patch:
                patch.setattr(unified_acceptance, "_delivery_style_problem", lambda *args: "engineering_style")
                state = unified_acceptance.verify_acceptance_report_freshness(report, expected_target_dxf=source)
                assert not state["fresh"] and "delivery_evidence:engineering_style" in state["mismatches"]
        else:
            assert not report["delivery_allowed"] and formal["status"] == "failed"
            assert "engineering_style:request_mismatch" in formal["evidence"]["freshness"]["mismatches"]
    assert receipt.read_bytes() == original and calls == attempts


def test_incomplete_saved_style_is_diagnostic_until_rechecked(offline_sheet, monkeypatch):
    from cad_skill_core.inspection import engineering_style

    source, _, calls = offline_sheet
    inspect = engineering_style.inspect_engineering_style

    def legacy_inspection(*args, **kwargs):
        actual = inspect(*args, **kwargs)
        return {"status": actual["status"], "issues": actual["issues"]}

    # Simulate an older exporter. Keep the local receipt and all file checks intact.
    with monkeypatch.context() as patch:
        patch.setattr(engineering_style, "inspect_engineering_style", legacy_inspection)
        result = vector_pdf_delivery.run_opensource_vector_delivery_verification(
            source, source.parent / f"{source.stem}_delivery",
        )
    receipt = Path(result["evidence_path"])
    assert verify_delivery_evidence_freshness(receipt, allowed_roots=[source.parent])["status"] == "passed"
    original = receipt.read_bytes()
    attempts = list(calls)
    report = unified_acceptance.run_unified_acceptance(
        source, tier="delivery", run_native_delivery=False, delivery_evidence_path=receipt,
    )
    formal = report["checks_by_id"]["formal_dwg_pdf_delivery"]
    assert not report["delivery_allowed"] and report["status"] == formal["status"] == "pending_confirmation"
    assert "engineering_style" in formal["missing_evidence"] and "制图" in formal["summary_zh"]
    assert receipt.read_bytes() == original and calls == attempts
    renewed = unified_acceptance.run_unified_acceptance(
        source, tier="delivery", supersede_stale_acceptance=True, delivery_output_dir=source.parent / "renewed",
    )
    assert renewed["delivery_allowed"] and calls == [*attempts, "write", "read"]
    assert receipt.read_bytes() == original


def test_replacing_drawing_does_not_authorize_edits_to_previous_receipt(offline_sheet):
    source, rules, calls = offline_sheet
    folder = source.parent / "approved"
    report = unified_acceptance.run_unified_acceptance(
        source, tier="delivery", delivery_output_dir=folder, editability_rules=rules,
    )
    assert report["delivery_allowed"]
    receipt = folder / "delivery-evidence.json"
    edited = json.loads(receipt.read_text(encoding="utf-8"))
    edited["delivery_requirements"] = {}
    receipt.write_text(json.dumps(edited), encoding="utf-8")
    attempts = list(calls)
    retry = unified_acceptance.run_unified_acceptance(
        source, tier="delivery", run_native_delivery=True, delivery_output_dir=folder,
        supersede_stale_acceptance=True,
    )
    assert not retry["delivery_allowed"] and calls == attempts
    assert "intact_prior_requirements" in retry["summary"]["missing_evidence"]


def test_old_and_foreign_receipts_are_diagnostics_until_rechecked(offline_sheet, monkeypatch):
    from cad_skill_core.inspection import workflow_records

    source, _, calls = offline_sheet
    folder = source.parent / "local"
    report = unified_acceptance.run_unified_acceptance(source, tier="delivery", delivery_output_dir=folder)
    assert report["delivery_allowed"]
    original = folder / "delivery-evidence.json"
    unsigned = json.loads(original.read_text(encoding="utf-8"))
    del unsigned["local_delivery_receipt"]
    old = folder / "legacy.json"
    old.write_text(json.dumps(unsigned), encoding="utf-8")
    attempts = list(calls)
    for receipt in (old, original):
        if receipt == original:
            monkeypatch.setattr(workflow_records, "_local_key", lambda create: b"x" * 32)
            state = unified_acceptance.verify_acceptance_report_freshness(report, expected_target_dxf=source)
            assert not state["fresh"] and "workflow:unverified_acceptance_receipt" in state["mismatches"]
        state = verify_delivery_evidence_freshness(receipt, allowed_roots=[source.parent])
        assert state["fresh"] and state["status"] == "pending_confirmation"
        assert "local_delivery_receipt" in state["missing_evidence"]
        reviewed = unified_acceptance.run_unified_acceptance(
            source, tier="delivery", run_native_delivery=False, delivery_evidence_path=receipt,
        )
        assert not reviewed["delivery_allowed"] and reviewed["status"] == "pending_confirmation"
        assert calls == attempts
    rerun = unified_acceptance.run_unified_acceptance(
        source, tier="delivery", delivery_output_dir=source.parent / "rechecked", run_native_delivery=True,
    )
    assert rerun["delivery_allowed"] and len(calls) > len(attempts)


def test_superseding_a_drawing_cannot_drop_or_weaken_its_existing_rules(offline_sheet):
    source, rules, calls = offline_sheet
    output = source.parent / "reviewed"
    quality = source.parent / "quality.json"
    quality.write_text(json.dumps({"schema": "cad-drawing-quality/v1", "pdf_page_count": 1}), encoding="utf-8")
    passed = unified_acceptance.run_unified_acceptance(
        source, tier="delivery", delivery_output_dir=output, quality_rules=quality, editability_rules=rules,
    )
    assert passed["delivery_allowed"]
    first = list(calls)
    receipt = output / "delivery-evidence.json"
    saved = receipt.read_bytes()
    constraints = json.loads(saved)["delivery_requirements"]["editability_rules"]
    assert constraints["sha256"] == sha256_file(rules)
    assert not any(label in json.dumps(constraints) for label in ('"DIM"', '"DIMENSION"', rules.name))
    assert not (output / ".rules").exists()
    changed = source.parent / "renamed.json"
    raw = json.loads(rules.read_text(encoding="utf-8"))
    raw["layers"][0]["minimum_counts"]["dimension"] = 1
    changed.write_text(json.dumps(raw), encoding="utf-8")
    for selected, kind in ((None, "omitted"), (changed, "weakened_or_unverified")):
        blocked = unified_acceptance.run_unified_acceptance(
            source, tier="delivery", delivery_output_dir=output, editability_rules=selected, quality_rules=quality,
            supersede_stale_acceptance=True, run_native_delivery=True,
        )
        assert not blocked["delivery_allowed"] and blocked["status"] == "failed"
        evidence = blocked["checks_by_id"]["artifact_hash_freshness"]["evidence"]
        change = evidence["requirement_changes"][0]
        assert change["role"] == "editability_rules" and change["change"] == kind
        assert change["prior_sha256"] == sha256_file(rules) and not change["allowed"]
        assert receipt.read_bytes() == saved and calls == first
    raw["layers"][0]["minimum_counts"]["dimension"] = 2
    raw["layers"][0]["visible"] = True
    changed.write_text(json.dumps(raw), encoding="utf-8")
    stronger = unified_acceptance.run_unified_acceptance(
        source, tier="delivery", delivery_output_dir=output, editability_rules=changed, quality_rules=quality,
        supersede_stale_acceptance=True, run_native_delivery=True,
    )
    assert stronger["delivery_allowed"]
    assert stronger["checks_by_id"]["artifact_hash_freshness"]["evidence"]["requirement_changes"][0]["allowed"]
    assert receipt.read_bytes() == saved
    # The earlier receipt is still available for audit, but a new publication
    # must respect the most recently approved constraints on this same drawing.
    downgrade = unified_acceptance.run_unified_acceptance(
        source, tier="delivery", delivery_output_dir=output, editability_rules=rules, quality_rules=quality,
        supersede_stale_acceptance=True, run_native_delivery=True,
    )
    assert not downgrade["delivery_allowed"]
    assert downgrade["checks_by_id"]["artifact_hash_freshness"]["evidence"]["requirement_changes"][0][
        "prior_sha256"] == sha256_file(changed)


def test_read_only_rule_reuse_requires_exact_original_bytes(offline_sheet):
    source, rules, calls = offline_sheet
    output = source.parent / "checked"
    report = unified_acceptance.run_unified_acceptance(
        source, tier="delivery", delivery_output_dir=output, editability_rules=rules,
    )
    assert report["delivery_allowed"]
    receipt = output / "delivery-evidence.json"
    saved = unified_acceptance.run_unified_acceptance(
        source, tier="delivery", run_native_delivery=False, delivery_evidence_path=receipt,
    )
    assert saved["delivery_allowed"] and saved["checks_by_id"]["project_editability"]["status"] == "passed"
    checked_calls = list(calls)
    rules.write_bytes(rules.read_bytes() + b"\n")
    stale = unified_acceptance.run_unified_acceptance(
        source, tier="delivery", run_native_delivery=False, delivery_evidence_path=receipt,
    )
    assert not stale["delivery_allowed"] and calls == checked_calls
    assert "retained_requirement:editability_rules" in stale["summary"]["missing_evidence"]


@pytest.mark.parametrize("fault", ["project", "pdf", "receipt"])
def test_post_conversion_failure_does_not_publish_a_partial_pair(offline_sheet, monkeypatch, fault):
    from cad_skill_core.inspection import _delivery_release

    source, rules, calls = offline_sheet
    target = source.parent / "published"
    target.mkdir()
    previous = target / source.with_suffix(".dwg").name
    previous.write_bytes(b"previous approved drawing")
    options = {}
    if fault == "project":
        raw = json.loads(rules.read_text(encoding="utf-8"))
        raw["layers"][0]["minimum_counts"]["dimension"] = 3
        rules.write_text(json.dumps(raw), encoding="utf-8")
    if fault == "pdf":
        pdf = source.parent / "quality.json"
        pdf.write_text(json.dumps({"schema": "cad-drawing-quality/v1", "pdf_page_count": 9}), encoding="utf-8")
        options["quality_rules"] = pdf
    if fault == "receipt":
        publish = _delivery_release._publish_output_safe

        def fail_final_receipt(path, out, **kwargs):
            if out.suffix == ".json":
                raise OSError("receipt unavailable")
            return publish(path, out, **kwargs)

        monkeypatch.setattr(_delivery_release, "_publish_output_safe", fail_final_receipt)

    report = unified_acceptance.run_unified_acceptance(
        source, tier="delivery", delivery_output_dir=target, editability_rules=rules, **options,
    )
    assert calls == ["write", "read", "read"]
    failed = {"project": "project_editability", "pdf": "drawing_quality", "receipt": "formal_dwg_pdf_delivery"}
    assert report["checks_by_id"][failed[fault]]["status"] == "failed"
    assert report["status"] == "failed" and report["delivery_allowed"] is False
    assert not report["checks_by_id"]["formal_dwg_pdf_delivery"]["evidence"]["delivery_allowed"]
    assert previous.read_bytes() == b"previous approved drawing"
    assert list(target.iterdir()) == [previous]


@pytest.mark.parametrize("defect", ["reader", "dwg", "truncated", "dxf", "geometry", "dimension"])
def test_rejected_secondary_cannot_replace_the_original_dwg(offline_sheet, monkeypatch, defect):
    source, _, calls = offline_sheet
    original = native_ops.convert_dxf_to_dwg_verified

    @wraps(original)
    def changed_candidate(*args, **kwargs):
        result = original(*args, **kwargs)
        assert result.get("roundtrip_verified") and kwargs["libredwg_only"]
        readback = Path(result["_verified_readback_path"])
        if defect == "reader":
            result["readback_engine_id"] = "untrusted"
        elif defect in ("dwg", "truncated"):
            Path(result["dwg_path"]).write_bytes(b"AC1032" + bytes(150))
            if defect == "truncated":
                result["_verified_dwg_sha256"] = sha256_file(Path(result["dwg_path"]))
        elif defect == "dxf":
            readback.write_bytes(readback.read_bytes() + b"\r\n")
        else:
            doc = ezdxf.readfile(readback)
            if defect == "geometry":
                doc.modelspace().add_circle((1, 3), radius=1)
            else:
                dim = doc.modelspace().query("DIMENSION").first
                dim.dxf.defpoint3 = dim.dxf.defpoint3 + (2, 2, 0)
            doc.saveas(readback)
            readback.write_bytes(clean_dxf_bytes(readback.read_bytes())[0])
            result["_verified_readback_sha256"] = sha256_file(readback)
        return result

    monkeypatch.setattr(native_ops, "convert_dxf_to_dwg_verified", changed_candidate)
    out = source.parent / "results"
    out.mkdir()
    existing = out / "plate.dwg"
    existing.write_bytes(b"untouched")
    report = vector_pdf_delivery.run_opensource_vector_delivery_verification(source, out)
    assert calls == ["write", "read"]
    assert report["status"] == report["checks"]["dwg_reopen_audit"]["status"] == "failed"
    assert report["driver"]["engine_attempts"][-1]["status"] == "failed"
    assert existing.read_bytes() == b"untouched"


def test_pinned_reader_rejects_another_cli_of_the_same_family(offline_sheet, monkeypatch):
    source, rules, _ = offline_sheet
    dwg = source.with_suffix(".dwg")
    dwg.write_bytes(b"AC1032" + bytes(128))

    def wrong_reader(*args, **kwargs):
        assert kwargs["_required_reader"] == "libredwg-alt" and kwargs["libredwg_only"]
        return {"status": "succeeded", "driver_id": "libredwg", "engine_id": "libredwg"}

    monkeypatch.setattr(project_editability, "convert_dwg_to_dxf_verified", wrong_reader)
    check = project_editability.project_editability_check(
        *project_editability.load_project_rules(rules), {"path": str(dwg), "sha256": sha256_file(dwg)},
        libredwg_only=True, _required_reader="libredwg-alt",
    )
    assert check["status"] == "failed" and "driver" in check["evidence"]["error"]
