"""Opt-in CATIA recovery tests for 40 historical refusals and seven assemblies.

Set CAD_SKILL_TEST_CATIA_RECOVERY to a local fixture directory containing the
exact subpaths below. The tests use the pinned standalone reader and OCP. They
do not download fixtures, follow product links, or copy an input tree.
"""

from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path

import pytest

from cad_skill_core.modeling3d.catia_assembly import convert_catia_assembly_to_step
from cad_skill_core.modeling3d.catia_input import _region_topology, convert_catia_part_to_step
from cad_skill_core.modeling3d.step_brep import read_step
from cad_skill_core.revision.common import sha256_file


_ROOT = os.environ.get("CAD_SKILL_TEST_CATIA_RECOVERY")
pytestmark = pytest.mark.skipif(not _ROOT, reason="Optional CATIA recovery fixtures are not configured")

# Original case number, relative filename, then [faces, non-degenerate edges,
# vertices] for each native solid region. A missing count means strict refusal.
_PARTS = {
    1: ("nist2023/nist_stc_06_asme1_V56R2023.CATPart", [[187, 476, 310]]),
    2: ("nist2023/nist_stc_07_asme1_V56R2023.CATPart", [[304, 865, 582]]),
    3: ("nist2023/nist_stc_08_asme1_V56R2023.CATPart", [[270, 705, 442]]),
    5: ("nist2023/nist_stc_10_asme1_V56R2023.CATPart", [[264, 799, 560]]),
    6: ("nist-native/nist_ctc_01_asme1_rd_ct5290_ra.CATPart", [[117, 318, 206]]),
    7: ("nist-native/nist_ctc_02_asme1_rc_ct5290_ra.CATPart", [[635, 1410, 870]]),
    9: ("nist-native/nist_ctc_04_asme1_rd_ct5290_ra.CATPart", [[483, 1108, 662]]),
    10: ("nist-native/nist_ctc_05_asme1_rd_ct5290_ra.CATPart", [[170, 403, 258]]),
    11: ("nist-native/nist_ftc_06_asme1_ct5315_rd.CATPart", [[187, 476, 310]]),
    12: ("nist-native/nist_ftc_06_asme1_rd_ct5290_ra.CATPart", [[187, 476, 310]]),
    13: ("nist-native/nist_ftc_07_asme1_rd_ct5290_ra.CATPart", None),
    14: ("nist-native/nist_ftc_08_asme1_rc_ct5290_ra.CATPart", [[270, 705, 442]]),
    16: ("nist-native/nist_ftc_10_asme1_ct5315_rb.CATPart", [[310, 923, 640]]),
    17: ("nist-native/nist_ftc_10_asme1_rb_ct5290_ra.CATPart", [[264, 799, 560]]),
    18: ("nist-native/nist_ftc_11_asme1_ct5315_rb.CATPart", [[48, 128, 84]]),
    19: ("nist-native/nist_ftc_11_asme1_rb_ct5290_ra.CATPart", [[10, 24, 16]]),
    21: ("screw-jack-mit/cup.CATPart", [[18, 44, 28]]),
    22: ("screw-jack-mit/nut.CATPart", [[14, 28, 18]]),
    23: ("screw-jack-mit/screw.CATPart", [[191, 425, 236]]),
    24: ("screw-jack-mit/screwSpindle.CATPart", [[330, 706, 380]]),
    27: ("mit-products/joint/collar.CATPart", [[12, 28, 18]]),
    29: ("mit-products/joint/fork end.CATPart", [[35, 94, 62]]),
    30: ("mit-products/joint/pin.CATPart", [[13, 32, 20]]),
    35: ("mit-products/vice/movable jaw.CATPart", [[42, 112, 73]]),
    36: ("mit-products/vice/screw.CATPart", [[21, 42, 27]]),
    42: ("mit-products/plummer/brasses.CATPart", [[6, 14, 10], [22, 60, 40]]),
    43: ("mit-products/plummer/cap.CATPart", [[31, 86, 58]]),
    44: ("mit-products/plummer/casting.CATPart", [[47, 128, 86]]),
    45: ("mit-products/plummer/lock nut.CATPart", [[22, 48, 28]]),
    46: ("mit-products/plummer/nut.CATPart", [[22, 48, 28]]),
    48: ("mit-products/blower/cover.CATPart", [[88, 298, 192]]),
    52: ("mit-products/blower/upper housing.CATPart", [[82, 218, 137]]),
    53: ("mit-products/tool-head/back plate.CATPart", [[27, 69, 47]]),
    55: ("mit-products/tool-head/clamping screw.CATPart", [[24, 50, 30]]),
    57: ("mit-products/tool-head/handle br.CATPart", [[15, 30, 18]]),
    58: ("mit-products/tool-head/handle.CATPart", [[16, 30, 17]]),
    59: ("mit-products/tool-head/nut.CATPart", [[18, 48, 32]]),
    65: ("mit-products/tool-head/tool fixing screw.CATPart", [[28, 56, 34]]),
    66: ("mit-products/tool-head/tool holder.CATPart", [[17, 38, 24]]),
    67: ("mit-products/tool-head/vertical slide.CATPart", [[26, 71, 47]]),
}
_PARTS_SHA256 = "2b5c057b4188099848cc41546c74475b72a4586eaa9b39e5b8f84a8cf1b88c35"

# Component folder, product path, assembly mesh filename, component basenames,
# group digest, (occurrences, solid count, native placements). The extra loose
# small washer in tool-head is not a referenced component.
_ASSEMBLIES = (
    (
        "screw-jack-mit", "screw-jack-mit/@screw jack assmbled.CATProduct", "screw jack assmbled.stl",
        ("body", "cup", "nut", "screw", "screwSpindle", "tommyBar", "washer"),
        "cc1596d22ec9e2a9d6436c33588933acea55368fe7bde4f99fd3d4d1302bec73", (7, 7, 6),
    ),
    (
        "mit-products/joint", "mit-products/@knuckle joint assembled.CATProduct", "knuckle joint assembled.stl",
        ("collar", "eye end", "fork end", "pin", "taper pin"),
        "6bccdcf31d7be151e13b33911a1e651ee8ef7dd7832687cf75d0c2291eb3d938", (5, 5, 5),
    ),
    (
        "mit-products/vice", "mit-products/@pipe vice assembled.CATProduct", "pipe vice assembled.stl",
        ("base", "handle", "handle screw", "movable jaw", "screw"),
        "5925d56159be574bff4572dc78e7604c910ff534d7054fcf2bb941c6d750749a", (6, 6, 5),
    ),
    (
        "mit-products/press", "mit-products/@press tool assembled.CATProduct", "@press tool assembled.stl",
        ("bottom plate", "guide bush", "guide pillar", "top Plate"),
        "c7b2802f259589ed66d26d3c99221e4074cdfba202e3469fd698d2fa851dfd30", (10, 10, 9),
    ),
    (
        "mit-products/plummer", "mit-products/@plummer block assembled.CATProduct", "@plummer block assembled.stl",
        ("bolt", "brasses", "cap", "casting", "lock nut", "nut"),
        "429bbd07ae344bf7a03980b06b81dd0766c906ca2ee59911c65dd082cc065b4c", (9, 10, 8),
    ),
    (
        "mit-products/blower", "mit-products/@motor blower assemled.CATProduct", "@motor blower assemled.stl",
        ("blower", "cover", "lower housing", "motor", "shaft", "upper housing"),
        "f4dc9f41a7a5482dc530a8baffb6ccde8222ed00fb694d8d507e2094efa84315", (6, 6, 5),
    ),
    (
        "mit-products/tool-head", "mit-products/@tool head of shaper assembled.CATProduct", "@tool head of shaper assembled.stl",
        ("back plate", "bush washer", "clamping screw", "drag plate", "handle", "handle br", "nut",
         "pivot pin", "space bush", "swivel plate", "swivel screw pin", "tool fixing screw", "tool holder",
         "vertical slide", "washer"),
        "9ceebde6628b9a68572ac3593a75fdb0a29817c6d3872019dc4b89746f3729b0", (15, 15, 15),
    ),
)


def _verify(root, paths, expected):
    """Bind both relative names and bytes. Check paths before reading any model."""
    entries = []
    for path in paths:
        resolved = path.resolve(strict=True)
        assert resolved == path and resolved.is_relative_to(root) and path.is_file()
        entries.append(f"{path.relative_to(root).as_posix()} {sha256_file(path)}\n")
    assert len(entries) == len(set(entries))
    digest = hashlib.sha256("".join(sorted(entries)).encode("utf-8")).hexdigest()
    assert digest == expected, "Unexpected revision of the public CATIA fixtures"


@pytest.fixture(scope="module")
def part_root():
    root = Path(_ROOT).resolve(strict=True)
    files = [root / name for name, _ in _PARTS.values()]
    _verify(root, files, _PARTS_SHA256)
    yield root
    _verify(root, files, _PARTS_SHA256)


def _reserved_output(tmp_path, name):
    reserved = tmp_path / name
    with reserved.open("xb") as stream:
        stream.write(b"existing user file")
    return reserved


def _published(result, source, reserved):
    step = Path(result["output_step_path"]).resolve(strict=True)
    assert reserved.read_bytes() == b"existing user file"
    assert step.parent == reserved.parent and step != reserved and step.suffix == ".step"
    assert set(reserved.parent.iterdir()) == {step, reserved}
    info = result["source_import"]
    assert result["status"] == "partial" and info["review_required"] is True
    assert info["native_geometry_read"] is True
    assert info["source_sha256"] == sha256_file(source)
    assert info["step_sha256"] == sha256_file(step)
    return info, step


def _topology(step):
    """Reopen the published file, including cases with no recovery count in the report."""
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_SHAPE, TopAbs_SOLID, TopAbs_VERTEX
    from OCP.TopExp import TopExp, TopExp_Explorer
    from OCP.TopTools import TopTools_IndexedMapOfShape

    shape = read_step(step)

    def walk(kind, avoid=TopAbs_SHAPE):
        it = TopExp_Explorer(shape, kind, avoid)
        while it.More():
            yield it.Current()
            it.Next()

    def count(face, kind):
        table = TopTools_IndexedMapOfShape()
        TopExp.MapShapes_s(face, kind, table)
        return table.Extent()

    solids = sorted(_region_topology(s) for s in walk(TopAbs_SOLID))
    loose = sorted([1, count(f, TopAbs_EDGE), count(f, TopAbs_VERTEX)] for f in walk(TopAbs_FACE, TopAbs_SOLID))
    return solids, loose


@pytest.mark.parametrize("case", _PARTS, ids=[f"{i}-{Path(name).stem}" for i, (name, _) in _PARTS.items()])
def test_native_part_recovery(case, part_root, tmp_path):
    name, expected = _PARTS[case]
    source = part_root / name
    if expected is None:
        assert case == 13
        with pytest.raises(ValueError, match=r"geometry\.unresolved-carriers"):
            convert_catia_part_to_step(source, tmp_path)
        assert not list(tmp_path.iterdir())
        reserved = _reserved_output(tmp_path, "review-with-fills.step")
        result = convert_catia_part_to_step(source, tmp_path, include_planar_fills=True)
        info, step = _published(result, source, reserved)
        assert info["solid_only"] is False and info["geometry_scope"] == "solid_and_planar_fills"
        assert _topology(step) == ([[304, 865, 582]], [[1, 3, 3], [1, 3, 3]])
        geo = info["geometry"]
        assert geo["solid_count"] == 1 and geo["solid_face_count"] == 304
        assert geo["sheet_count"] == geo["sheet_face_count"] == len(geo["sheets"]) == 2
        assert geo["total_face_count"] == geo["face_count"] == info["conversion"]["reported_face_count"] == 306
        assert geo["auxiliary_curve_count"] == 17 and geo["mass_properties_scope"] == "solid_only"
        assert geo["sheet_min_distance_mm"] == min(s["distance_to_solid_mm"] for s in geo["sheets"])
        assert geo["sheet_within_solid_tolerance"] is False
        assert geo["sheet_intersection_classified"] is False
        assert all(s["self_intersection_check"] == "passed" and s["distance_to_solid_mm"] > 0
                   for s in geo["sheets"])
    else:
        reserved = _reserved_output(tmp_path, "converted.step")
        info, step = _published(convert_catia_part_to_step(source, tmp_path), source, reserved)
        assert _topology(step) == (expected, [])
        geo = info["geometry"]
        assert geo["solid_count"] == info["conversion"]["reported_body_count"] == len(expected)
        assert geo["face_count"] == info["conversion"]["reported_face_count"] == sum(row[0] for row in expected)
        if "expected_region_topology" in info["conversion"]:
            assert geo["region_topology"] == info["conversion"]["expected_region_topology"] == expected
    assert info["method"] == "cadmpeg_catpart" and info["pmi_verified"] is False
    assert info["conversion"]["repairs"]
    assert json.loads(json.dumps(info["conversion"], allow_nan=False)) == info["conversion"]
    if case in (2, 3, 7, 9, 14):
        assert info["solid_only"] and info["unresolved_native_fills"]
        assert info["geometry_scope"] == "solid_only_unresolved_native_fills"
        assert info["conversion"]["native_fill_inventory"]["status"] == "unresolved"
    if case == 13:
        assert info["conversion"]["native_fill_inventory"]["status"] == "retained"
        assert info["conversion"]["repairs"][0]["sketch_readback"] == "passed"
    assert geo["self_intersection_check"] == "passed" and geo["volume_mm3"] > 0
    if case == 7:
        repair, = info["conversion"]["repairs"]
        assert repair["method"] == "native_cgm_cgr_boundary_graph"
        assert repair["source_sha256"] == sha256_file(source)
        assert repair["resolved_surfaces"] == 34 and repair["bound_loops"] == 750
        assert repair["analytic_edges"]["resolved_edges"] + repair["freeform_edge_count"] == 1410
        assert repair["display_metrics"]["status"] == "metrics_match"
        check = repair["display_check"]
        assert check["geometry_equivalence_verified"] is False and check["reference_kind"] == "native_cgr"
        assert check["step_to_cgr"]["sample_count"] == check["cgr_to_step"]["sample_count"] == 4096
        assert check["jet_pole_count"] == 4 and check["max_distance_mm"] < .04
    if case == 52:
        assert len(info["conversion"]["original_endpoint_errors"]) == 4
        assert info["conversion"]["original_export_refusal"]["code"] == "strict_export_rejected"
        trim = info["conversion"]["repairs"][0]
        assert trim["native_curve_endpoints_snapped"] is False and trim["approximate"] is True
        assert trim["trim_warning"] in info["warnings"]
        assert len(trim["rolling_ball"]["paired_by_edge"]) == 4


@pytest.mark.parametrize("case,faces,aux,area,contact", [
    (2, [[1, 3, 3], [1, 3, 3]], 17, 15.59232229, False),
    (3, [[1, 4, 4]], 91, 3406.4448, False),
    (7, [[1, 4, 4]], 153, 4417.86466911, True),
    (9, [[1, 2, 2]], 67, 962.11275016, True),
    (14, [[1, 4, 4]], 84, 3406.4448, False),
])
def test_native_fill_review_preserves_solid_and_curves(case, faces, aux, area, contact, part_root, tmp_path):
    name, solids = _PARTS[case]
    source = part_root / name
    before = sha256_file(source)
    reserved = _reserved_output(tmp_path, "review-with-fills.step")
    result = convert_catia_part_to_step(source, tmp_path, include_planar_fills=True)
    info, step = _published(result, source, reserved)
    assert info["geometry_scope"] == "solid_and_planar_fills" and info["solid_only"] is False
    assert info["visibility_verified"] is False and info["geometry_equivalence_verified"] is False
    assert _topology(step) == (solids, faces)
    assert info["conversion"]["native_fill_inventory"]["status"] == "reconstructed_for_review"
    assert info["conversion"]["repairs"][-1]["restored_sheet_count"] == len(faces)
    assert json.loads(json.dumps(info["conversion"], allow_nan=False)) == info["conversion"]
    geo = info["geometry"]
    assert geo["solid_count"] == 1 and geo["mass_properties_scope"] == "solid_only"
    assert geo["solid_region_topology"] == solids[0]
    assert geo["sheet_count"] == len(faces)
    assert geo["face_count"] == info["conversion"]["reported_face_count"] == solids[0][0] + len(faces)
    assert geo["auxiliary_curve_count"] == aux
    assert geo["sheet_area_mm2"] == pytest.approx(area, abs=1e-6)
    assert geo["sheet_within_solid_tolerance"] is contact
    assert geo["sheet_intersection_classified"] is False
    assert any("未区分" in s for s in info["warnings"]) == contact
    assert all(s["self_intersection_check"] == "passed" for s in geo["sheets"])
    assert any("显隐" in s for s in info["warnings"])
    assert sha256_file(source) == before


def _assembly_files(root, sample):
    group, product, assembly_mesh, stems, _, _ = sample
    directory = root / group
    parts = [directory / f"{name}.CATPart" for name in stems]
    meshes = [directory / "stl" / f"{name}.stl" for name in stems]
    return root / product, directory / "stl" / assembly_mesh, parts, meshes


def test_identity_display_by_document():
    from cad_skill_core.modeling3d.catia_assembly import inspect_catia_assembly

    root, sample = Path(_ROOT).resolve(strict=True), _ASSEMBLIES[3]
    product, total, parts, meshes = _assembly_files(root, sample)
    _verify(root, [product, total, *parts, *meshes], sample[-2])
    options = dict(assembly_stl_mm_path=total, part_stl_mm_paths=meshes)
    without = inspect_catia_assembly(product, **options)
    report = inspect_catia_assembly(product, component_paths=parts[::-1], **options)
    assert report["status"] == "partial" and report["review_required"] and not report["assembly_ready"]
    assert report["corroborated_position_count"] == without["corroborated_position_count"] == 9
    poses = report["placement_check"]
    assert poses["native_link_match_count"] == 9 and poses["identity_only_count"] == 1
    row, = [r for r in poses["placements"] if r["evidence"] == "stl_identity_only"]
    assert row["native_offset"] is row["native_world_transform_4x4"] is None
    detail = row.pop("display_mesh_check")
    assert detail["scope"] == "cached_display_only"
    assert detail["reference_document_id"] == row["reference_document_id"]
    assert detail["link_evidence"] == row["link_evidence"]
    assert detail["segment_index"] == row["segment_index"]
    assert poses == without["placement_check"]


@pytest.mark.parametrize("sample", _ASSEMBLIES, ids=[Path(row[0]).name for row in _ASSEMBLIES])
def test_native_assembly_recovery(sample, tmp_path):
    root = Path(_ROOT).resolve(strict=True)
    product, total, parts, meshes = _assembly_files(root, sample)
    digest, expected = sample[-2:]
    files = [product, total, *parts, *meshes]
    _verify(root, files, digest)
    options = dict(component_paths=parts, assembly_stl_mm_path=total, part_stl_mm_paths=meshes)
    try:
        reserved = _reserved_output(tmp_path, "assembly.step")
        result = convert_catia_assembly_to_step(product, tmp_path, **options)
        info, _ = _published(result, product, reserved)
        assert info["method"] == "native_components_checked_placements"
        assert info["assembly_stl_sha256"] == sha256_file(total)
        occurrences, solids, native = expected
        readback = info["readback"]
        assert readback["status"] == "passed" and readback["solid_count"] == solids
        assert readback["reference_count"] == len(info["components"]) == len(parts)
        assert readback["occurrence_count"] == len(info["occurrences"]) == occurrences
        assert info["native_position_count"] == native and info["stl_identity_count"] == occurrences - native
        expected = {0: (6744, "checked"), 2: (3544, "unverified"), 3: (1456, "checked"),
                    4: (3182, "unverified"), 5: (1336, "unverified")}
        for row in info["occurrences"]:
            if row["evidence"] != "stl_identity_only":
                assert "display_mesh_check" not in row
                continue
            assert row["position_offset"] is None
            detail = row["display_mesh_check"]
            assert detail["scope"] == "cached_display_only" and detail["status"] == "exact_ordered_match"
            assert not detail["native_position_verified"] and not detail["analytic_geometry_verified"]
            assert detail["review_required"] and detail["shared_tessellation_possible"]
            assert detail["reference_document_id"] == row["reference_document_id"]
            assert (detail["triangles"], detail["cgr_topology"]) == expected[_ASSEMBLIES.index(sample)]
            source, = [c for c in info["components"] if c["document_id"] == row["reference_document_id"]]
            assert source["source_sha256"] == detail["catpart_sha256"]
            assert source["stl_check"]["stl_sha256"] == detail["local_stl_sha256"]
            assert info["assembly_stl_sha256"] == detail["assembly_stl_sha256"]
            json.dumps(detail, allow_nan=False)
        assert all(0 <= p["max_placement_error_mm"] <= 1e-4 for p in info["occurrences"])
        uses = Counter(p["reference_document_id"] for p in info["occurrences"])
        assert uses == {c["document_id"]: c["instance_count"] for c in info["components"]}
        by_file = {c["file"]: c for c in info["components"]}
        for part, mesh in zip(parts, meshes, strict=True):
            component = by_file[part.name]
            assert component["source_import"]["native_geometry_read"] is True
            assert component["source_sha256"] == component["source_import"]["source_sha256"] == sha256_file(part)
            assert component["stl_check"]["stl_sha256"] == sha256_file(mesh)
            check = component["stl_check"]["shell_check"]
            assert check["native_shell_count"] == check["mesh_shell_count"] > 0
            assert check["geometry_equivalence_verified"] is False
    finally:
        _verify(root, files, digest)


@pytest.mark.parametrize("case, diameter, axis, interval, scale", [
    (30, 24., "Z", (12., 79.5), "1:1"), (55, 16., "Z", (.5, 24.), "1:2"),
    (65, 15., "Z", (10., 55.), "1:2"), (66, 33., "Y", (11., 28.), "1:1"),
])
def test_native_shaft_section_review(case, diameter, axis, interval, scale, part_root, tmp_path):
    import ezdxf

    from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
    from cad_skill_core.modeling3d.hlr_projector import project_external_3d_file_to_2d

    source = part_root / _PARTS[case][0]
    before = sha256_file(source)
    result = project_external_3d_file_to_2d(
        source, tmp_path / "sheet", drawing_number=f"TEST-P{case}", scale=scale, review_shaft_diameter=True,
    )
    assert result["status"] == "partial" and result["scale"] == scale
    info = result["source_import"]
    assert info["native_geometry_read"] and not info["pmi_verified"]
    assert sha256_file(source) == info["source_sha256"] == before
    meta = result["dimension_metadata"]
    proof = meta["shaft_review"]
    assert meta["dimension_count"] == 3 and proof["review_required"]
    assert proof["status"] == "measured_for_review" and proof["step_sha256"] == info["step_sha256"]
    assert proof["axis"] == axis and proof["diameter_mm"] == pytest.approx(diameter)
    assert proof["interval_mm"] == pytest.approx(interval, abs=1e-5)
    stations = [s["station_mm"] for s in proof["sections"]]
    assert len(stations) == 3 and interval[0] < stations[0] < stations[1] < stations[2] < interval[1]
    assert len(proof["side_views"]) == 2
    assert all(side["span_mm"] == pytest.approx(diameter) for side in proof["side_views"])
    doc = ezdxf.readfile(result["dxf_path"])
    labels = doc.modelspace().query('DIMENSION[layer=="DIM"]')
    added, = [e for e in labels if e.dxf.text == "⌀<>"]
    assert len(labels) == 3 and added.dimtype == 0
    assert added.get_measurement() * added.get_dim_style().dxf.dimlfac == pytest.approx(diameter)
    assert [e.dxf.text for e in added.virtual_entities() if e.dxftype() in {"TEXT", "MTEXT"}] == [f"⌀{diameter:g}"]
    # P65's smaller end is 14 mm. Its square head is 16 mm across flats. Point directly at the measured middle instead.
    if case == 65:
        assert added.override().get("dimse1") and added.override().get("dimse2")
        assert proof["side_views"][0]["inside_at_mm"] == pytest.approx(32.5)
        assert added.dxf.defpoint.y - added.dxf.defpoint2.y == pytest.approx(11.25)
    else:
        assert added.override().get("dimexo") >= .75
    rules = {"schema": "cad-drawing-quality/v1", "visual_gate": True,
             "dimensions": {"minimum_count": 3, "relative": 0, "absolute_mm": 0.01}}
    order = tmp_path / "quality.json"
    order.write_text(json.dumps(rules), encoding="utf-8")
    report = run_unified_acceptance(result["dxf_path"], tier="light", quality_rules=order)
    assert report["status"] == "passed"


@pytest.mark.parametrize("case, sheet_count, curves", [
    (13, 2, 17), (2, 2, 17), (3, 1, 91), (7, 1, 153), (9, 1, 67), (14, 1, 84),
])
def test_split_review_keeps_mixed_and_solid_provenance(case, sheet_count, curves, part_root, tmp_path):
    from hashlib import sha256
    from zipfile import ZipFile
    import ezdxf
    from cad_skill_core.modeling3d.catia_review import review_solid_and_fills
    from cad_skill_core.modeling3d.step_integrity import StepIntegrityError, validate_step_shape, validate_step_source

    name, expected = _PARTS[case]
    source = part_root / name
    before = sha256_file(source)
    reserved = _reserved_output(tmp_path, "review-solid-and-fills.zip")
    result = review_solid_and_fills(source, tmp_path, drawing_number=f"TEST-S{case:02d}")
    assert result["status"] == "partial" and result["review_required"]
    bundle = Path(result["output_bundle_path"])
    assert result["bundle_sha256"] == sha256_file(bundle)
    assert bundle != reserved and reserved.read_bytes() == b"existing user file"
    assert set(tmp_path.iterdir()) == {bundle, reserved}
    with ZipFile(bundle) as archive:
        names = {"solid-only.step", "with-fills.step", "solid-only.dxf", "review.json"}
        assert len(archive.namelist()) == len(names) and set(archive.namelist()) == names
        assert archive.testzip() is None
        data = archive.read("review.json")
        assert str(tmp_path).encode("utf-8") not in data and b":\\\\" not in data
        report = json.loads(data)
        assert report["source_sha256"] == sha256_file(source) == before
        assert report["review_required"] and report["status"] == "partial"
        assert not any(report[k] for k in ["pmi_verified", "geometry_equivalence_verified", "visibility_verified"])
        assert report["summary"] == result["summary"]
        assert report["summary"]["excluded_planar_face_count"] == sheet_count
        assert report["summary"]["excluded_auxiliary_curve_count"] == curves
        assert len(report["excluded_sheets"]) == sheet_count
        assert report["summary"]["dimensions"] == 3
        assert set(report["files"]) == names - {"review.json"}
        for member, meta in report["files"].items():
            content = archive.read(member)
            assert meta["sha256"] == sha256(content).hexdigest() and meta["bytes"] == len(content)
            with (tmp_path / member).open("xb") as f:
                f.write(content)
    solid = tmp_path / "solid-only.step"
    mixed = tmp_path / "with-fills.step"
    assert sha256_file(solid) != sha256_file(mixed)
    validate_step_source(solid)
    validate_step_shape(read_step(solid))
    expected = expected or [[304, 865, 582]]
    assert _topology(solid) == (expected, [])
    assert _topology(mixed)[0] == expected and len(_topology(mixed)[1]) == sheet_count
    with pytest.raises(StepIntegrityError):
        validate_step_source(mixed)
    with pytest.raises(StepIntegrityError):
        validate_step_shape(read_step(mixed))
    doc = ezdxf.readfile(tmp_path / "solid-only.dxf")
    text = [e.dxf.text for e in doc.modelspace().query("TEXT")]
    assert all(t in text for t in ("主视图", "俯视图", "左视图"))
    assert any(f"另存{sheet_count}张独立平面片" in t and "仅供审图" in t for t in text)
    dims = doc.modelspace().query("DIMENSION")
    assert len(dims) == 3 and all(d.dimtype in (0, 1) for d in dims)
    mm = sorted(d.get_measurement() * d.get_dim_style().dxf.dimlfac for d in dims)
    bbox = report["solid"]["bbox_mm"]
    assert mm == pytest.approx(sorted(bbox[i+3] - bbox[i] for i in range(3)), abs=.005)
    if case == 13:
        assert mm == pytest.approx([135.89, 222.71, 311.61], abs=.005)
    audit = doc.audit()
    assert not audit.errors and not audit.fixes


def test_split_review_requires_verified_separate_sheets(part_root, tmp_path):
    from cad_skill_core.modeling3d.catia_review import review_solid_and_fills

    source = part_root / _PARTS[30][0]
    with pytest.raises(ValueError, match="Fill|平面片"):
        review_solid_and_fills(source, tmp_path)
    assert not list(tmp_path.iterdir())
