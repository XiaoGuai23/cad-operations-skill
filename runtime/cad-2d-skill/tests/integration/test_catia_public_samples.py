"""Opt-in native regression. No downloads, desktop CAD or bundled vendor files.

Use the fixture layout in references/catia-v5-and-step.md. The two checksums
bind the filenames and contents of just the explicitly listed public files.
"""
from __future__ import annotations

import hashlib
import json
from math import cos, radians, sin
import os
from pathlib import Path

import pytest

from cad_skill_core.modeling3d.catia_assembly import convert_catia_assembly_to_step, inspect_catia_assembly
from cad_skill_core.modeling3d.catia_input import convert_catia_part_to_step
from cad_skill_core.modeling3d.catia_part_probe import inspect_catia_part
from cad_skill_core.modeling3d.hlr_projector import project_external_3d_file_to_2d
from cad_skill_core.revision.common import sha256_file


_ROOT = os.environ.get("CAD_SKILL_TEST_CATIA_SAMPLES")
pytestmark = pytest.mark.skipif(not _ROOT, reason="Optional public CATIA test files are not configured")
_NIST = ("nist_ftc_09_asme1_rd_ct5290_ra.CATPart", "nist_ftc_09_asme1_rd.stp",
         "nist_ftc_07_asme1_rd_ct5290_ra.CATPart", "nist_htc_V56R2023_20240530.CATPart")
_PRESS = ("bottom plate", "guide bush", "guide pillar", "top Plate")


def _verify(root, paths, expected):
    entries = sorted(f"{p.relative_to(root).as_posix()} {sha256_file(p)}\n" for p in paths)
    assert hashlib.sha256("".join(entries).encode()).hexdigest() == expected, "Public sample revision changed"


@pytest.fixture
def nist():
    root = Path(_ROOT)
    files = [root / "nist" / name for name in _NIST]
    expected = "8b16a71e64046bfc04bb2f0c987a0dd48cfbb771ee95e4a98689df13e7f1bb7b"
    _verify(root, files, expected)
    yield files
    _verify(root, files, expected)


@pytest.fixture
def press():
    root = Path(_ROOT)
    directory = root / "press"
    product = directory / "@press tool assembled.CATProduct"
    parts = [directory / f"{name}.CATPart" for name in reversed(_PRESS)]
    total = directory / "stl" / "@press tool assembled.stl"
    meshes = [directory / "stl" / f"{name}.stl" for name in _PRESS]
    files = [product, total, *parts, *meshes]
    expected = "9958562d6f75e4c54bf25e5b5f559fc19d6a37eafc997e500e6ed21261b17635"
    _verify(root, files, expected)
    yield product, dict(component_paths=parts, assembly_stl_mm_path=total, part_stl_mm_paths=meshes)
    _verify(root, files, expected)


def _check_projected_witnesses(tmp_path, sheet, expected):
    from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance

    rules = tmp_path / "quality.json"
    rules.write_text(json.dumps({
        "schema": "cad-drawing-quality/v1",
        "dimensions": {"minimum_count": len(expected), "absolute_mm": 0.01, "relative": 0},
    }), encoding="utf8")
    report = run_unified_acceptance(sheet["dxf_path"], quality_rules=rules, run_native_delivery=False)
    quality = report["checks_by_id"]["drawing_quality"]
    assert quality["status"] == "passed", quality["evidence"]
    rows = [r for r in quality["evidence"]["observations"]["dimensions"] if r["dimtype"] in (0, 1)]
    assert [r["rendered_value"] for r in rows] == pytest.approx(expected)
    assert [r["measured_geometry_value"] for r in rows] == pytest.approx(expected, abs=0.005)
    assert all(r["local_feature_support"] == [True, True] and r["raw_text"] == "<>" for r in rows)


def test_public_ftc09_native_step_with_independent_reference(nist, tmp_path):
    part, reference = nist[:2]
    probe = inspect_catia_part(part, stage_parent=tmp_path)
    assert probe["reader_status"] == "checked" and probe["entity_counts"]["faces"] == 158
    result = convert_catia_part_to_step(part, tmp_path, reference_step_path=reference)
    src = result["source_import"]
    assert result["status"] == "partial" and src["native_geometry_read"] and src["review_required"]
    assert src["geometry"]["solid_count"] == 1 and src["geometry"]["face_count"] == 158
    assert sha256_file(Path(result["output_step_path"])) == src["step_sha256"]
    check = src["reference_check"]
    assert check["reference_sha256"] == sha256_file(reference) and not check["geometry_equivalence_verified"]
    assert check["surface_check"]["max_distance_mm"] < 0.02
    sheet = project_external_3d_file_to_2d(part, tmp_path / "sheet", reference_step_path=reference)
    assert sheet["status"] == "partial" and sheet["source_import"]["native_geometry_read"]
    _check_projected_witnesses(tmp_path, sheet, [190.5, 279.4, 3.04])


def test_public_ftc07_blocked_before_publication(nist, tmp_path):
    probe = inspect_catia_part(nist[2], stage_parent=tmp_path)
    assert probe["conversion_status"] == "blocked"
    assert "geometry.unresolved-carriers" in probe["blocking_reasons"]
    with pytest.raises(ValueError, match="geometry.unresolved-carriers"):
        convert_catia_part_to_step(nist[2], tmp_path)
    assert not list(tmp_path.iterdir())


def _htc_nominal_outlines_inches():
    """NIST HTC v2, Explanation of Modeling Features and Annotations, by slide.

    Values are independent of the STEP reader. Coordinates refer to the
    centered 4 x 6 inch plate (slides 2-5), not the lower corner of the sheet.
    These are outlines, not an interpretation of the PMI or a hole count.
    """
    for i in range(4):
        yield "9-10", "top", -1.75, -2.75 + 1.83 * i, .203
    yield "11", "top", 1.75, -2.75, .2188
    yield "12", "top", 1.75, 2.75, .234
    yield "13", "top", 0, 2.75, .25
    for d in (.313, .5):
        yield "14", "top", 1.25, -2, d
    for d in (.1875, .3125):
        yield "15", "top", .5, -1.75, d
    for i in range(5):
        angle = radians(90 + i * 72)
        for d in (.125, .25):
            yield "16-18", "top", .5 * cos(angle), 1.75 + .5 * sin(angle), d
    # Ramp between (x,z)=(.2,1.25) and (2,0), at a height of .65.
    yield "4,20", "top", .2 + (1.25 - .65) * 1.8 / 1.25, 0, .265
    yield "7,25", "front", -1, 1.25 + .125, .125


def test_public_htc_retains_shallow_planar_folds_on_both_sides_of_the_hole(nist, tmp_path):
    sheet = project_external_3d_file_to_2d(nist[3], tmp_path)
    assert sheet["status"] == "partial" and sheet["source_import"]["geometry"]["face_count"] == 159
    audit = json.loads(Path(sheet["audit_path"]).read_bytes())
    assert audit["dfm_audit"]["basis"] == "projected_2d_screening"
    assert not audit["dfm_audit"]["geometry_3d_verified"]
    warnings = [i for i in audit["issues"] if i["category"] == "dfm"]
    assert {i["code"] for i in warnings} >= {"DFM_HOLE_EDGE_MARGIN_LOW", "DFM_THIN_WALL_RISK"}
    assert all("二维投影待复核" in i["message"] for i in warnings)
    circles = sheet["dimension_metadata"]["circle_edge_check"]
    assert circles["status"] == "matched" and circles["matched_count"] == 23
    unmatched = list(circles["rows"])
    for slides, view, u, v, diameter in _htc_nominal_outlines_inches():
        expected = tuple(x * 25.4 for x in (u, v, diameter))
        matches = [r for r in unmatched if r["view"] == view and
                   (*r["center_uv_mm"], r["diameter_mm"]) == pytest.approx(expected, abs=0.0003)]
        assert len(matches) == 1, (slides, view, expected)
        unmatched.remove(matches[0])
    assert not unmatched
    spec = Path(sheet["task_dir"]) / "work" / "drawing-spec.json"
    geometry = json.loads(spec.read_bytes())["geometry"]
    lengths = []
    for index in geometry["view_entity_indices"]["top"]:
        line = geometry["entities"][index]
        if line["layer"] != "OUTLINE" or not line.get("start") or not line.get("end"):
            continue
        (x1, y1), (x2, y2) = line["start"], line["end"]
        if abs(x1 - x2) < 1e-4 and min(abs(x1 - x) for x in (52.705, 58.48785)) < 0.001:
            lengths.append(abs(y2 - y1))
    assert sorted(lengths) == pytest.approx([21.04047, 21.04047, 21.43443, 21.43443], abs=0.001)


def test_public_press_links_and_step_round_trip(press, tmp_path):
    product, inputs = press
    preflight = inspect_catia_assembly(product, **inputs)
    assert preflight["reference_document_id_count"] == 10 and preflight["corroborated_position_count"] == 9
    assert preflight["placement_check"]["identity_only_count"] == 1
    result = convert_catia_assembly_to_step(product, tmp_path / "export", **inputs)
    source = result["source_import"]
    assert result["status"] == "partial" and source["review_required"]
    checked = source["readback"]
    assert checked["status"] == "passed" and checked["occurrence_count"] == checked["solid_count"] == 10
    assert checked["reference_count"] == 4 and checked["max_transform_error"] < 1e-8
    assert all(c["stl_check"]["surface_check"]["status"] == "sampled_match" for c in source["components"])
    sheet = project_external_3d_file_to_2d(product, tmp_path / "sheet", companion_step_path=result["output_step_path"])
    metadata = sheet["source_import"]
    assert sheet["status"] == "partial" and not metadata["native_geometry_read"]
    assert metadata["structure_check"]["matched_document_groups"] == 4
    comparison = metadata["structure_check"]["translation_comparison"]
    assert comparison["compared_count"] == 9 and comparison["uncompared_count"] == 1
    assert comparison["max_component_delta_assuming_mm"] < 0.000001
    assert not comparison["placement_verified"] and not comparison["differing_occurrence_indices"]
    circles = sheet["dimension_metadata"]["circle_edge_check"]
    assert circles["status"] == "matched" and circles["matched_count"] == 16
    bom = json.loads(Path(sheet["bom_json_path"]).read_bytes())
    assert sorted(row["quantity"] for row in bom["bom_rows"]) == [1, 1, 4, 4]
    _check_projected_witnesses(tmp_path, sheet, [250, 200, 150])
