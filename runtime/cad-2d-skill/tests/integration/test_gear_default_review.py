"""Draw, reopen, inspect and gate actual part and assembly views. No commercial CAD."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import ezdxf
import pytest

from cad_skill_core import cad_cn
from cad_skill_core.cad_drivers import native_ops
from cad_skill_core.cli import main
from cad_skill_core.delivery_copy import check_gear_file, delivery_copy
from cad_skill_core.geometry.gear_section import SpurGearParameters, draw_gear_section
from cad_skill_core.inspection.gear_review import review_gears, verify_gear_readback
from cad_skill_core.inspection.legacy_audit import audit_legacy_dxf
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance


@pytest.fixture(autouse=True)
def no_desktop(monkeypatch):
    monkeypatch.setenv("CAD_ALLOW_NATIVE", "0")
    monkeypatch.setenv("CAD_DISABLE_USER_TOOLS", "1")
    monkeypatch.setattr(native_ops, "execute_native_cad_job", lambda *a, **k: pytest.fail("desktop requested"))


def sheet(tmp_path: Path, *, assembly=False, fault="", count=1, hub=68):
    # No informative file name, metadata, or bespoke sidecar is available to the inspector.
    doc = ezdxf.new("R2018")
    p = SpurGearParameters(
        module_mm=4, teeth=41, face_width=60, bore_diameter=40, hub_diameter=68,
        hub_width=hub, rim_inner_diameter=128, web_thickness=16,
        web_hole_count=6, web_hole_diameter=14, web_hole_pcd=98,
    )
    msp = doc.modelspace()
    for i in range(count):
        x = 150 + 230 * i
        entities = draw_gear_section(msp, p, origin=(x, 120),
                                     axis="vertical" if assembly else "horizontal",
                                     shaft_span=(-56, 58) if assembly else None)
    if fault == "cross":
        assert assembly
        msp.add_line((x - 20, 120 + hub/2), (x + 20, 120 + hub/2),
                     dxfattribs={"layer": "粗实线"})
    if fault in {"rim", "bore", "dim"}:
        a, b = ((x + 34, 150), (x + 64, 150)) if assembly else ((x + 30, 154), (x + 30, 184))
        if fault == "bore":
            assert not assembly
            a, b = (x + hub/2, 100), (x + hub/2, 140)
        seg = next(item for item in entities if item.dxftype() == "LINE"
                   and {tuple(item.dxf.start)[:2], tuple(item.dxf.end)[:2]} == {a, b})
        msp.delete_entity(seg)
        if fault == "dim":
            msp.add_line(a, b, dxfattribs={"layer": "标注线"})
    out = tmp_path / "Z-17.dxf"
    doc.saveas(out)
    return out


def perform(capsys, *argv):
    code = main([str(arg) for arg in argv] + ["--json"])
    captured = capsys.readouterr()
    return code, json.loads(captured.out or captured.err)


@pytest.mark.parametrize("assembly, fault, expected_code", [
    (False, "rim", "GEAR_RIM_CONTOUR_MISSING"),
    (False, "bore", "GEAR_BORE_CONTOUR_MISSING"),
    (True, "dim", "GEAR_RIM_CONTOUR_MISSING"),
    (True, "cross", "GEAR_SHAFT_CROSSING"),
])
def test_anonymous_dxf_failure_reaches_default_publication_and_acceptance(
        assembly, fault, expected_code, tmp_path, capsys):
    path = sheet(tmp_path, assembly=assembly, fault=fault)
    before = path.read_bytes()
    audit = audit_legacy_dxf(path)
    assert audit.status == "critical"
    assert any(i.code == expected_code and i.location_box for i in audit.issues)
    assert audit.to_dict()["gear_contours"]["status"] == "failed"
    light = run_unified_acceptance(path, tier="light", run_native_delivery=False)
    assert light["status"] == "failed"
    assert light["checks_by_id"]["gear_contours"]["status"] == "failed"
    assert "gear_contours" in light["checks_by_id"]["formal_dwg_pdf_delivery"]["missing_evidence"]
    for cmd in (("clean-copy", path, "--check-only"), ("check-gears", path),
                ("clean-copy", path, "--out", tmp_path / "publish")):
        code, report = perform(capsys, *cmd)
        assert code == 1 and report["status"] == "failed" and not report["verified"]
        assert expected_code in {v["code"] for v in report["gear_contours"]["issues"]}
        assert report["source_sha256"] == hashlib.sha256(before).hexdigest()
        assert not (tmp_path / "publish").exists()
    assert path.read_bytes() == before


@pytest.mark.parametrize("assembly", [False, True])
def test_visible_profiles_pass_and_readback_keeps_each_section(assembly, tmp_path, capsys):
    source = sheet(tmp_path, assembly=assembly, count=2)
    code, data = perform(capsys, "check-gears", source, "--expect-sections", 2)
    assert code == 0 and data["verified"]
    assert data["gear_contours"]["detected"] == 2
    clean = delivery_copy(source, tmp_path / "copies")
    assert clean["status"] == clean["gear_contours"]["status"] == "passed"
    assert check_gear_file(Path(clean["output_path"]))["gear_contours"]["detected"] == 2
    assert run_unified_acceptance(source, tier="light", run_native_delivery=False)[
        "checks_by_id"]["gear_contours"]["status"] == "passed"
    code, data = perform(capsys, "clean-copy", source, "--expect-sections", 3, "--out", tmp_path / "less")
    assert code == 2 and data["status"] == "pending_confirmation"
    assert not (tmp_path / "less").exists()


def test_missing_second_gear_is_localized_to_that_gear(tmp_path):
    result = check_gear_file(sheet(tmp_path, assembly=True, fault="rim", count=2))
    assert result["status"] == "failed"
    assert result["gear_contours"]["detected"] == 2
    assert all(i["start"][0] > 300 for i in result["gear_contours"]["issues"])


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_pipeline_inspects_the_real_saved_section_on_both_platforms(tmp_path, newline):
    from cad_skill_core.pipeline import _open_generated_dxf

    raw = sheet(tmp_path, assembly=True).read_bytes().replace(b"\r\n", b"\n")
    saved = _open_generated_dxf(raw.replace(b"\n", newline))
    review = review_gears(saved, required=True)
    assert review["status"] == "passed" and review["detected"] == 1
    assert review["sections"][0]["view"] == "assembly"


def test_non_gears_are_unaffected_and_unrecognized_request_never_passes(tmp_path, capsys):
    doc = ezdxf.new("R2018")
    doc.modelspace().add_circle((20, 20), 10)
    p = tmp_path / "法兰盘.dxf"
    doc.saveas(p)
    code, report = perform(capsys, "clean-copy", p, "--check-only")
    assert code == 0 and report["gear_contours"]["status"] == "not_applicable"
    code, report = perform(capsys, "check-gears", p)
    assert code == 2 and report["status"] == "pending_confirmation"
    assert not report["verified"]
    code, _ = perform(capsys, "check-gears", p, "--expect-sections", 0)
    assert code == 2
    q = p.with_name("C01-G04-低速大齿轮.dxf")
    p.rename(q)
    assert delivery_copy(q)["status"] == "pending_confirmation"


def test_name_hints_do_not_transfer_between_identical_files_or_unrelated_parts(tmp_path):
    from cad_skill_core.inspection.gear_review import needs_gear_review

    doc = ezdxf.new("R2018")
    doc.modelspace().add_circle((23, 14), 8)
    names = ("法兰.dxf", "减速器总装图.dxf", "减速器透盖装配.dxf", "Z2.01 低速齿轮.dxf")
    for title in ("gear-shaft", "gear housing", "gear_housing_01", "gear_shaft_01", "齿轮轴", "齿轮箱体",
                  "齿轮泵盖", "减速器轴承座总装", "齿轮箱体装配图", "齿轮端盖", "齿轮箱传动轴装配图", "齿轮端视图"):
        assert not needs_gear_review(title)
    for title in ("齿轮箱总成图", "减速器总成", "齿轮端视图与主剖", "gearbox-assembly", "低速大齿轮"):
        assert needs_gear_review(title)
    doc.saveas(tmp_path / names[0])
    initial = (tmp_path / names[0]).read_bytes()
    for i, name in enumerate(names):
        path = tmp_path / name
        path.write_bytes(initial)
        checks = run_unified_acceptance(path, tier="light", run_native_delivery=False)["checks_by_id"]
        if i % 2:
            assert checks["gear_contours"]["status"] == "pending_confirmation"
        else:
            assert "gear_contours" not in checks
            checks = run_unified_acceptance(path, tier="light", run_native_delivery=False,
                                            expected_gear_sections=1)["checks_by_id"]
            assert checks["gear_contours"]["status"] == "pending_confirmation"


def test_mutating_results_does_not_lose_missing_edges_in_a_second_check(tmp_path):
    p = sheet(tmp_path, count=2, fault="rim")
    def get_check():
        return run_unified_acceptance(p, tier="light", run_native_delivery=False)["checks_by_id"]["gear_contours"]

    check = get_check()
    check["evidence"]["issues"].clear()
    check["evidence"]["status"] = "passed"
    assert get_check()["evidence"]["issues"][0]["code"] == "GEAR_RIM_CONTOUR_MISSING"


def test_direct_vector_delivery_never_publishes_defective_geometry(tmp_path):
    from cad_skill_core.cad_drivers.vector_pdf_delivery import run_opensource_vector_delivery_verification

    p = sheet(tmp_path, assembly=True, fault="cross")
    with pytest.raises(ValueError, match="贯穿轴身"):
        run_opensource_vector_delivery_verification(p, tmp_path / "delivery")
    assert not (tmp_path / "delivery").exists()


def test_lost_gear_or_wrong_shaft_context_after_reopen_never_passes(tmp_path):
    actual = review_gears(ezdxf.readfile(sheet(tmp_path, count=2)))
    one = ezdxf.readfile(sheet(tmp_path))
    other = ezdxf.readfile(sheet(tmp_path, count=2, assembly=True))
    assert verify_gear_readback(one, actual)["status"] != "passed"
    assert verify_gear_readback(other, actual)["status"] == "failed"
    moved = ezdxf.readfile(sheet(tmp_path, count=2))
    for entity in moved.modelspace():
        entity.translate(7, 0, 0)
    assert verify_gear_readback(moved, actual)["status"] == "failed"


def test_cn_and_dwg_gate_stop_before_writing_a_defective_copy(tmp_path, monkeypatch):
    src = sheet(tmp_path, assembly=True, fault="rim")
    dest = tmp_path / "out"
    before = src.read_bytes()
    def never(*args, **kwargs):
        pytest.fail("conversion attempted after gear failure")
    monkeypatch.setattr(cad_cn, "convert_dxf_to_dwg_verified", never)
    monkeypatch.setattr(native_ops, "_write_dwg_candidate", never)
    report = cad_cn.run(SimpleNamespace(
        input=src, generated=True, out=dest, dwg=True, minimum=None, frame=None, require=[],
    ))
    assert report["status"] == "blocked"
    assert report["gear_contours"]["status"] == "failed"
    assert not any(p.suffix.lower() in (".dxf", ".dwg") for p in dest.iterdir())
    result = native_ops.convert_dxf_to_dwg_verified(src, tmp_path / "export", libredwg_only=True)
    assert result["status"] == "failed" and result["error_code"] == "gear-contour-review"
    assert src.read_bytes() == before


@pytest.mark.parametrize("dry_run", [True, False])
def test_shortening_a_rim_must_not_publish_or_appear_verified(tmp_path, capsys, dry_run):
    src = sheet(tmp_path)
    doc = ezdxf.readfile(src)
    doc.units = 4
    doc.saveas(src)
    before = src.read_bytes()
    edge = next(e for e in doc.modelspace().query("LINE")
                if {tuple(e.dxf.start)[:2], tuple(e.dxf.end)[:2]} == {(180, 154), (180, 184)})
    plan = {"schema": "cad-revision/v1", "baseline_sha256": hashlib.sha256(before).hexdigest(),
            "units": "mm", "tolerance": 1e-7,
            "operations": [{"id": "truncate", "type": "set_length", "target": {"handle": edge.dxf.handle},
                            "length": 22.5, "fixed": "start"}]}
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    dest = tmp_path / "revision"
    argv = ["revise", str(src), str(plan_path), "--out", str(dest)] + (["--dry-run"] if dry_run else [])
    code, result = perform(capsys, *argv)
    assert code == 1 and result["status"] == "failed"
    assert result["blocked_before_export"] and not result["checks_passed"]
    assert result["gear_contours"]["issues"][0]["code"] == "GEAR_RIM_CONTOUR_MISSING"
    assert not result["output_path"] and not dest.exists()
    assert main(argv) == 1
    output = capsys.readouterr().out
    assert "轮缘端部" in output and "未交付" in output
    assert src.read_bytes() == before and not dest.exists()


def test_gear_section_in_the_last_saved_snapshot_is_required_by_pipeline(tmp_path, monkeypatch):
    from cad_skill_core import pipeline
    from cad_skill_core.documents.spec_compiler import compile_spec_from_files

    job = tmp_path / "web"
    (job / "input").mkdir(parents=True)
    (job / "work").mkdir()
    brief = job / "input/project.md"
    brief.write_text("直齿圆柱齿轮，模数4，齿数41，齿宽60，轴孔Φ40H7，轮毂外径Φ68，轮毂宽68，"
                     "轮缘内径Φ128，腹板厚16，减重孔6×Φ10，分布圆直径Φ98，首孔角0°", encoding="utf-8")
    compile_spec_from_files([brief], enable_preferences=False, output_path=job / "work/drawing-spec.json")
    real_snapshot = pipeline._snapshot_artifact
    broken = sheet(tmp_path, fault="bore")

    def incomplete_export(path, artifact_type, logical_name):
        # Substitute another valid DXF missing only the visible bore edge.
        if logical_name == "drawing.dxf" and artifact_type == "dxf":
            return real_snapshot(broken, artifact_type, logical_name)
        return real_snapshot(path, artifact_type, logical_name)

    monkeypatch.setattr(pipeline, "_snapshot_artifact", incomplete_export)
    result = pipeline.run_task(job, pipeline.PipelineOptions(run_autocad=False))
    assert result.status == "failed" and result.gear_contours["status"] == "failed"
    assert result.gear_contours["issues"][0]["code"] == "GEAR_BORE_CONTOUR_MISSING"
    assert not any(f.suffix in (".dxf", ".png", ".svg", ".dwg") for f in (job / "output").iterdir())
