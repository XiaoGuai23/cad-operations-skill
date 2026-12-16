"""Keep CATIA leaf ownership, instance poses and individual shell directions observable."""

from copy import deepcopy

import numpy as np
import pytest

from cad_skill_core.modeling3d import catia_assembly, catia_placement, catia_stl, projected_assembly, step_xcaf
from cad_skill_core.modeling3d.catia_step_writer import write_verified_step_assembly
from cad_skill_core.revision.common import sha256_file
from tests.unit.modeling3d.test_catia_assembly import _ID, _inputs
from tests.unit.modeling3d.test_catia_mesh_shells import _box
from tests.unit.modeling3d.test_catia_product import _linked_fixture
from tests.unit.modeling3d.test_catia_stl import _LOCAL, _binary


def _native_step(path, *, pair=False, hollow=False, size=10.):
    pytest.importorskip("OCP.STEPCAFControl")
    from OCP.BRep import BRep_Builder
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from OCP.TopoDS import TopoDS_Compound

    body = BRepPrimAPI_MakeBox(size, size, size).Shape()
    if hollow:
        cavity = BRepPrimAPI_MakeBox(gp_Pnt(3., 3., 3.), 1., 1., 1.).Shape()
        body = BRepAlgoAPI_Cut(body, cavity).Shape()
    if pair:
        second = BRepPrimAPI_MakeBox(gp_Pnt(20., 0., 0.), 1., 1., 1.).Shape()
        builder = BRep_Builder()
        compound = TopoDS_Compound()
        builder.MakeCompound(compound)
        builder.Add(compound, body)
        builder.Add(compound, second)
        body = compound
    writer = STEPControl_Writer()
    assert writer.Transfer(body, STEPControl_AsIs) == IFSelect_RetDone
    assert writer.Write(str(path)) == IFSelect_RetDone
    return path


def _occurrence(name, occurrence, offset):
    pose = np.eye(4)
    pose[0, 3] = offset
    return {"reference_document_id": name.lower(), "reference_name": name, "instance_name": occurrence,
            "world_transform_4x4": pose.tolist()}


@pytest.fixture(scope="module")
def assemblies(tmp_path_factory):
    folder = tmp_path_factory.mktemp("assembly_inventory")
    parts = {
        "pair": _native_step(folder / "pair.step", pair=True),
        "single": _native_step(folder / "single.step"),
    }
    alternative = _native_step(folder / "shorter.step", size=7.)
    result = {}
    for multi in (True, False):
        rows = [_occurrence("Pair", "Left", 0.), _occurrence("Single", "Center", 40.),
                _occurrence("Pair", "Right", 80.)]
        steps = parts if multi else {**parts, "pair": alternative}
        path = folder / ("multi.step" if multi else "single_region.step")
        check = write_verified_step_assembly(path, root_name="Fixture", part_steps=steps, occurrences=rows)
        assert check["occurrence_count"] == 3 and check["solid_count"] == (5 if multi else 3)
        report = step_xcaf.read_step_xcaf_assembly(path)
        assert report["engine"] == "ocp_xcaf"
        result[multi] = path, report
    return result


def test_shared_multibody_definition_retains_every_solid_and_each_placement(assemblies, monkeypatch):
    path, reader = assemblies[True]
    rows = {o["instance_name"]: (o["part_name"], o["solid_count"], o["world_transform_4x4"][0][3])
            for o in reader["occurrences"]}
    assert rows == {"Left": ("Pair", 2, 0.), "Right": ("Pair", 2, 80.), "Center": ("Single", 1, 40.)}
    # A change in traversal order alone does not alter occurrence identity.
    reversed_reader = {**reader, "occurrences": reader["occurrences"][::-1]}
    monkeypatch.setattr(step_xcaf, "read_step_xcaf_assembly", lambda _: reversed_reader)
    report = projected_assembly.inspect_projected_assembly(path)
    assert report["structure_complete"] and report["verified_instance_solid_count"] == 5
    assert report["total_leaf_instances"] == 3 and report["unique_part_count"] == 2
    assert {r["part_name"]: (r["quantity"], r["solids_per_instance"]) for r in report["bom_rows"]} == {
        "Pair": (2, 2), "Single": (1, 1),
    }
    mesh = projected_assembly.load_projected_assembly_mesh(path, report)
    assert report["solid_count"] == 5
    assert mesh.actual_bbox_mm() == pytest.approx((0., 0., 0., 101., 10., 10.), abs=1e-6)


@pytest.mark.parametrize("fault", [
    "shifted_count", "two_regions_lost", "missing_inventory", "pose_swap", "single_pose_swap", "part_swap",
])
def test_native_inventory_mismatch_cannot_hide_in_assembly_totals(assemblies, monkeypatch, fault):
    path, original = assemblies[fault != "single_pose_swap"]
    reader = deepcopy(original)
    items = {o["instance_name"]: o for o in reader["occurrences"]}
    first, second = items["Left"], items["Center"]
    if fault == "two_regions_lost":
        first["solid_count"] = items["Right"]["solid_count"] = 1
    elif fault == "missing_inventory":
        for row in items.values():
            del row["solid_count"]
    else:
        field = {"shifted_count": "solid_count", "part_swap": "part_name"}.get(fault, "world_transform_4x4")
        first[field], second[field] = second[field], first[field]
    monkeypatch.setattr(step_xcaf, "read_step_xcaf_assembly", lambda _: reader)
    report = projected_assembly.inspect_projected_assembly(path)
    assert not report["structure_complete"]
    assert not projected_assembly.build_assembly_table(report)
    with pytest.raises(ValueError):
        projected_assembly.load_projected_assembly_mesh(path, report)


def test_equal_volume_cavity_and_solid_cannot_exchange_winding(tmp_path):
    step = _native_step(tmp_path / "cavity.step", pair=True, hollow=True)
    outer = _box(size=(10., 10., 10.))
    cavity = _box((3., 3., 3.), (1., 1., 1.))
    island = _box((20., 0., 0.), (1., 1., 1.))
    info = {"geometry": {"bbox_mm": [0., 0., 0., 21., 10., 10.], "volume_mm3": 1000., "solid_count": 2}}

    def screen(filename, inner, separate):
        triangles = np.stack((outer, inner, separate), axis=1).reshape(-1, 3, 3)
        path = tmp_path / filename
        path.write_bytes(_binary("Part", triangles))
        return catia_assembly._check_part_mesh(info, {"path": str(path), "sha256": sha256_file(path)}, step=step)

    good = screen("valid.stl", cavity[:, ::-1], island)
    assert good["shell_check"]["inward_shell_count"] == 1
    assert good["shell_check"]["mesh_shell_count"] == 3
    assert good["shell_check"]["max_shell_bbox_delta_mm"] < 1e-6
    assert good["surface_check"]["status"] == "sampled_match"
    # Same vertices, triangle coverage, aggregate signed volume and histogram of signs.
    with pytest.raises(ValueError, match="winding"):
        screen("inverted.stl", cavity, island[:, ::-1])
    with pytest.raises(ValueError, match="shell location"):
        catia_stl.check_mesh_shells(step, np.vstack([outer, cavity[:, ::-1], island + [2., 0., 0.]]))


@pytest.mark.parametrize("fault", [
    "same_document", "suffix", "casefold_suffix", "casefold_duplicate", "native_collision", "missing_link",
])
def test_alias_must_belong_to_one_independent_definition(fault):
    first, second = "a" * 32, "b" * 32
    evidence = {"name_record_evidence": "instance", "link_evidence": "document"}
    groups = {"Arm": [{**evidence, "reference_document_id": first}],
              "Hub": [{**evidence, "reference_document_id": second}]}
    labels = {first: "Bracket", second: "Spindle"}
    if fault == "same_document":
        groups["Hub"][0]["reference_document_id"] = first
    elif fault == "suffix":
        labels[second] = "Bracket_1"
    elif fault == "casefold_suffix":
        labels[second] = "bracket_1"
    elif fault == "casefold_duplicate":
        labels[second] = "BRACKET"
    elif fault == "native_collision":
        labels[second] = "arm_1"
    else:
        groups["Hub"][0]["link_evidence"] = None
    segments = [(name, None) for name in labels.values()]
    with pytest.raises(ValueError):
        catia_placement._document_aliases(groups, segments, labels)


@pytest.mark.parametrize("fault", [
    "offset_swap", "instance_swap", "undercount", "self_check", "mesh_path", "missing_shell", "wrong_shell_count",
])
def test_valid_alias_does_not_authorize_swapping_occurrence_evidence(tmp_path, fault):
    product, options = _inputs(tmp_path, "Bracket")
    path = tmp_path / "Bracket.stl"
    path.write_bytes(options["part_stl_mm_paths"][0].read_bytes())
    options["part_stl_mm_paths"] = [path]
    report = catia_assembly.inspect_catia_assembly(product, **options)
    component, = report["component_check"]["components"]
    component["source_import"] = {"source_sha256": component["source_sha256"], "native_geometry_read": True,
                                  "geometry": {"self_intersection_check": "passed"}}
    component["stl_check"] = {"stl_sha256": sha256_file(path), "surface_check": {"status": "sampled_match"},
                              "shell_check": {"native_shell_count": 1, "mesh_shell_count": 1}}
    assert len(catia_assembly._checked_occurrences(report)) == 2
    poses = report["placement_check"]
    a, b = poses["placements"]
    if fault in {"offset_swap", "instance_swap"}:
        field = "native_offset" if fault == "offset_swap" else "instance_name"
        a[field], b[field] = b[field], a[field]
    elif fault == "undercount":
        component["instance_count"] -= 1
    elif fault == "self_check":
        component["source_import"]["geometry"]["self_intersection_check"] = "failed"
    elif fault == "missing_shell":
        del component["stl_check"]["shell_check"]
    elif fault == "wrong_shell_count":
        component["stl_check"]["shell_check"]["mesh_shell_count"] = 2
    else:
        poses["sources"]["part_stls"]["Plate"]["path"] = str(tmp_path / "Other.stl")
    with pytest.raises(ValueError):
        catia_assembly._checked_occurrences(report)


@pytest.mark.parametrize("field", ["native_max_error_mm", "max_error_mm", "identity_error_mm", "tolerance_mm"])
@pytest.mark.parametrize("value", [np.nan, np.inf, -1e-12, 1.00001e-4, None, False])
def test_every_placement_requires_bounded_finite_residuals(tmp_path, field, value):
    product, options = _inputs(tmp_path)
    if field == "identity_error_mm":
        product = tmp_path / "single.CATProduct"
        product.write_bytes(_linked_fixture(_ID, single_unplaced=True))
        total = tmp_path / "single.stl"
        total.write_bytes(_binary("Plate", _LOCAL + [1e-5, 0., 0.]))
        options["assembly_stl_mm_path"] = total
    report = catia_assembly.inspect_catia_assembly(product, **options)
    assert catia_assembly._checked_occurrences(report)
    poses = report["placement_check"]
    target = poses if field == "tolerance_mm" else poses["placements"][0]
    target[field] = value
    with pytest.raises(ValueError):
        catia_assembly._checked_occurrences(report)
