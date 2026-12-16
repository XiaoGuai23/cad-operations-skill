"""Explicit, synthetic CATProduct observations and independent STEP readback."""

from contextlib import contextmanager
import json
from pathlib import Path

import pytest

from cad_skill_core.modeling3d import catia_assembly as assembly
from cad_skill_core.revision.common import sha256_file
from tests.unit.modeling3d.test_catia_product import _fixture, _linked_fixture
from tests.unit.modeling3d.test_catia_stl import _LOCAL, _binary


_ID = bytes(range(16))


def _part(name="Plate", identity=_ID):
    marker = b"\x34\x0bCATProdCont\x9f\x3b\x10" + identity + b"\x9f\x36\x08"
    return _fixture(kind=b"CATPart", extra=marker, root_name=name)


def _inputs(folder, label="Plate"):
    product = folder / "总装.CATProduct"
    product.write_bytes(_linked_fixture(_ID, second_position=10))
    part = folder / f"{label}.CATPart"
    part.write_bytes(_part())
    local = folder / "component.stl"
    local.write_bytes(_binary(label, _LOCAL))
    total = folder / "all.stl"
    # Neither the STL order nor the numerical suffix identifies an occurrence.
    total.write_bytes(_binary(label, _LOCAL + [10, -1, 0]) + _binary(f"{label}_1", _LOCAL + [50, -1, 0]))
    return product, {"component_paths": [part], "part_stl_mm_paths": [local], "assembly_stl_mm_path": total}


def test_match_reordered_instances_and_independent_ids(tmp_path):
    product, options = _inputs(tmp_path)
    report = assembly.inspect_catia_assembly(product, **options)
    json.dumps(report, allow_nan=False)
    assert report["review_required"] and not report["assembly_ready"] and report["status"] == "partial"
    assert report["resolved_reference_count"] == 1 and report["corroborated_position_count"] == 2
    assert report["resolved_transform_count"] == 0
    check = report["component_check"]
    assert not check["revision_verified"] and check["components"][0]["instance_count"] == 2
    rows = assembly._checked_occurrences(report)
    assert [(r["instance_name"], r["world_transform_4x4"][0][3]) for r in rows] == [
        ("Plate.2", 10), ("Plate.1", 50),
    ]
    assert all(r["reference_document_id"] == _ID.hex() for r in rows)


@pytest.mark.parametrize("fault", ["wrong_id", "name", "unreferenced", "missing_id", "positions_only"])
def test_incomplete_or_contradictory_documents_cannot_produce_step(tmp_path, fault):
    product, options = _inputs(tmp_path)
    [part] = options["component_paths"]
    if fault == "wrong_id":
        part.write_bytes(_part(identity=b"Y" * 16))
    elif fault == "name":
        part.write_bytes(_part(name="Other"))
    elif fault == "unreferenced":
        extra = tmp_path / "extra.CATPart"
        extra.write_bytes(_part("Other", b"Z" * 16))
        options["component_paths"].append(extra)
    elif fault == "missing_id":
        part.write_bytes(_part(identity=bytes(16)))
    else:
        options["component_paths"] = []
    report = assembly.inspect_catia_assembly(product, **options)
    if fault != "positions_only":
        assert report["component_check"]["status"] == "incomplete"
    assert report["corroborated_position_count"] == 2
    with pytest.raises(ValueError, match="CATPart"):
        assembly.convert_catia_assembly_to_step(product, tmp_path / "out", **options)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("reuse", ["path", "copy", "hardlink"])
def test_single_unplaced_component_cannot_corroborate_itself(tmp_path, reuse):
    product, options = _inputs(tmp_path)
    product.write_bytes(_linked_fixture(_ID, single_unplaced=True))
    local, = options["part_stl_mm_paths"]
    total = tmp_path / "single.stl"
    if reuse == "path":
        total = local
    elif reuse == "copy":
        total.write_bytes(local.read_bytes())
    else:
        try:
            total.hardlink_to(local)
        except PermissionError:
            pytest.skip("The filesystem does not permit creating an STL hard link")
    options["assembly_stl_mm_path"] = total
    report = assembly.inspect_catia_assembly(product, **options)
    assert report["component_check"]["matched_instance_count"] == 1
    assert report["instances"][0]["link_status"] == "no_position_attribute"
    assert report["placement_check"]["status"] == "failed"
    assert "独立" in report["placement_check"]["reason"]
    with pytest.raises(ValueError, match="独立"):
        assembly.convert_catia_assembly_to_step(product, tmp_path / "result", **options)
    assert not list((tmp_path / "result").glob("*.step"))


def test_failed_assembly_identifies_the_component_without_publishing(tmp_path, monkeypatch):
    product, options = _inputs(tmp_path)

    def refused(*args, **kwargs):
        raise ValueError("native boundary conflict")

    monkeypatch.setattr(assembly, "resolve_catia_source", refused)
    with pytest.raises(ValueError, match=r"Plate\.CATPart.*native boundary conflict") as error:
        assembly.convert_catia_assembly_to_step(product, tmp_path / "result", **options)
    assert str(tmp_path) not in str(error.value)
    assert not list((tmp_path / "result").iterdir())


def test_duplicate_document_versions_and_incomplete_evidence(tmp_path):
    product, options = _inputs(tmp_path)
    with pytest.raises(ValueError, match="同时提供"):
        assembly.inspect_catia_assembly(product, part_stl_mm_paths=options["part_stl_mm_paths"])
    copy = tmp_path / "new.CATPart"
    copy.write_bytes(_part(name="New"))
    with pytest.raises(ValueError, match="共用"):
        assembly.inspect_catia_assembly(product, component_paths=[copy, *options["component_paths"]])


@pytest.mark.parametrize("fault", ["malformed", "wrong_offset", "alias", "no_stl"])
def test_preflight_keeps_valid_document_links_when_placement_cannot_be_used(tmp_path, fault):
    product, options = _inputs(tmp_path, "Bracket" if fault == "alias" else "Plate")
    total = options["assembly_stl_mm_path"]
    if fault == "malformed":
        total.write_bytes(b"invalid")
    elif fault == "wrong_offset":
        total.write_bytes(_binary("Plate", _LOCAL + [2, -1, 0]) + _binary("Plate", _LOCAL + [50, -1, 0]))
    elif fault == "no_stl":
        options = {"component_paths": options["component_paths"]}
    report = assembly.inspect_catia_assembly(product, **options)
    assert report["component_check"]["matched_instance_count"] == 2
    assert not report["assembly_ready"]
    if fault == "malformed":
        assert report["placement_check"]["status"] == "failed" and report["warnings"]
        assert report["corroborated_position_count"] == 0
    if fault == "alias":
        assert report["placement_check"]["label_aliases"][0]["reference_name"] == "Plate"
    with pytest.raises(ValueError):
        assembly._checked_occurrences(report)


def test_part_mesh_guards_against_changed_or_wrong_revision(tmp_path):
    product, options = _inputs(tmp_path)
    report = assembly.inspect_catia_assembly(product, **options)
    evidence = report["placement_check"]["sources"]["part_stls"]["Plate"]
    geometry = {"volume_mm3": 4, "bbox_mm": [0, 0, 0, 2, 3, 4]}
    assert assembly._check_part_mesh({"geometry": geometry}, evidence)["volume_relative"] < 1e-10
    for change in ({"volume_mm3": 4.04}, {"bbox_mm": [0, 0, 0, 2.2, 3, 4]}):
        with pytest.raises(ValueError, match="体积"):
            assembly._check_part_mesh({"geometry": {**geometry, **change}}, evidence)
    options["part_stl_mm_paths"][0].write_bytes(b"stale")
    with pytest.raises(ValueError, match="changed"):
        assembly._check_part_mesh({"geometry": geometry}, evidence)


@pytest.mark.parametrize("changed", ["product", "part", "local", "assembly"])
def test_all_assembly_inputs_must_remain_current_at_publication(tmp_path, changed):
    product, options = _inputs(tmp_path)
    report = assembly.inspect_catia_assembly(product, **options)
    parts = options["component_paths"]
    assembly._verify_assembly_sources(product, parts, report)
    candidates = {"product": product, "part": parts[0], "local": options["part_stl_mm_paths"][0],
                  "assembly": options["assembly_stl_mm_path"]}
    candidates[changed].write_bytes(b"replacement")
    with pytest.raises(ValueError, match="changed"):
        assembly._verify_assembly_sources(product, parts, report)


@pytest.mark.parametrize("unresolved_fills", [False, True])
def test_conversion_stages_and_verifies_every_occurrence_without_replacing_output(tmp_path, monkeypatch, unresolved_fills):
    pytest.importorskip("OCP")
    from cad_skill_core.modeling3d.exporters import export_step
    from cad_skill_core.modeling3d.hlr_projector import _weld_triangles_to_mesh

    product, options = _inputs(tmp_path)
    snapshot = {p: sha256_file(p) for p in tmp_path.iterdir()}

    @contextmanager
    def synthetic_part(path, *, stage_parent):
        step = export_step(_weld_triangles_to_mesh(_LOCAL), stage_parent / "part.step")
        yield step, {"source_sha256": sha256_file(path),
                     "unresolved_native_fills": unresolved_fills,
                     "geometry": {"volume_mm3": 4, "bbox_mm": [0, 0, 0, 2, 3, 4]}}

    monkeypatch.setattr(assembly, "resolve_catia_source", synthetic_part)
    output = tmp_path / "result"
    output.mkdir()
    existing = output / "assembly.step"
    existing.write_bytes(b"user drawing")
    result = assembly.convert_catia_assembly_to_step(product, output, **options)
    assert result["status"] == "partial" and result["source_import"]["review_required"]
    assert result["source_import"].get("unresolved_fill_components", []) == (["Plate.CATPart"] if unresolved_fills else [])
    assert any("Fill" in w for w in result["warnings"]) == unresolved_fills
    saved = Path(result["output_step_path"])
    assert saved != existing and existing.read_bytes() == b"user drawing"
    assert sha256_file(saved) == result["source_import"]["step_sha256"]
    surface = result["source_import"]["components"][0]["stl_check"]["surface_check"]
    assert surface["status"] == "sampled_match" and not surface["geometry_equivalence_verified"]
    checked = result["source_import"]["readback"]
    assert checked["status"] == "passed" and checked["reference_count"] == 1
    assert checked["occurrence_count"] == 2 and checked["readback_volume_mm3"] == pytest.approx(8)
    assert {p: sha256_file(p) for p in snapshot} == snapshot
    assert set(output.iterdir()) == {existing, saved}


@pytest.mark.parametrize("scope", [{"solid_only": False}, {"geometry_scope": "solid_and_planar_fills"},
                                   {"geometry": {"sheet_count": 1}}])
def test_mixed_review_component_cannot_be_used_for_solid_assembly(tmp_path, monkeypatch, scope):
    product, options = _inputs(tmp_path)

    @contextmanager
    def independent_sheet(path, *, stage_parent):
        yield stage_parent / "mixed.step", {"source_sha256": sha256_file(path), **scope}

    monkeypatch.setattr(assembly, "resolve_catia_source", independent_sheet)
    with pytest.raises(ValueError, match="独立片面"):
        assembly.convert_catia_assembly_to_step(product, tmp_path / "out", **options)
    assert not list((tmp_path / "out").glob("*.step"))


def test_alias_requires_bound_native_part_geometry_and_all_native_locations(tmp_path):
    from copy import deepcopy

    product, options = _inputs(tmp_path, "Bracket")
    new_mesh = tmp_path / "Bracket.stl"
    new_mesh.write_bytes(options["part_stl_mm_paths"][0].read_bytes())
    options["part_stl_mm_paths"] = [new_mesh]
    report = assembly.inspect_catia_assembly(product, **options)
    item, = report["component_check"]["components"]
    item["source_import"] = {"source_sha256": item["source_sha256"], "native_geometry_read": True,
                             "geometry": {"self_intersection_check": "passed"}}
    item["stl_check"] = {"stl_sha256": sha256_file(new_mesh), "surface_check": {"status": "sampled_match"},
                         "shell_check": {"native_shell_count": 1, "mesh_shell_count": 1}}
    assert len(assembly._checked_occurrences(report)) == 2
    for mutate in (
        lambda c, p: c["source_import"].update(source_sha256="0" * 64),
        lambda c, p: c["source_import"].update(native_geometry_read=False),
        lambda c, p: c["stl_check"].update(stl_sha256="0" * 64),
        lambda c, p: c["stl_check"]["surface_check"].update(status="failed"),
        lambda c, p: c.update(file="other.CATPart"),
        lambda c, p: p["placements"][0].update(evidence="stl_identity_only"),
        lambda c, p: p["placements"][1].update(reference_document_id="c" * 32),
    ):
        wrong = deepcopy(report)
        mutate(wrong["component_check"]["components"][0], wrong["placement_check"])
        with pytest.raises(ValueError, match="STL"):
            assembly._checked_occurrences(wrong)


def test_matching_native_labels_do_not_depend_on_user_file_case(tmp_path):
    product, options = _inputs(tmp_path)
    renamed = tmp_path / "subfolder" / "plate.CATPart"
    renamed.parent.mkdir()
    renamed.write_bytes(options["component_paths"][0].read_bytes())
    options["component_paths"] = [renamed]
    report = assembly.inspect_catia_assembly(product, **options)
    assert not report["placement_check"].get("label_aliases")
    assert len(assembly._checked_occurrences(report)) == 2


def test_preflight_flags_possible_split_trims_without_asserting_conversion_success(tmp_path, monkeypatch):
    from cad_skill_core.modeling3d import catia_placement

    product, options = _inputs(tmp_path)

    def unpaired(*args, **kwargs):
        assert "_native_step_for" not in kwargs
        raise assembly.UnpairedSTLEdges("unpaired segments")

    monkeypatch.setattr(catia_placement, "crosscheck_catia_placements", unpaired)
    report = assembly.inspect_catia_assembly(product, **options)
    check = report["placement_check"]
    assert check["status"] == "failed" and check["requires_native_trim_check"] is True
    assert not check["native_trim_check_attempted"] and not check["assembly_ready"]
    assert check["reason"] == "unpaired segments"
    assert report["corroborated_position_count"] == 0 and "convert-step" in report["warnings"][0]
    with pytest.raises(ValueError, match="unpaired segments"):
        assembly._checked_occurrences(report)
    options["component_paths"] = []
    incomplete = assembly.inspect_catia_assembly(product, **options)
    assert not incomplete["placement_check"].get("requires_native_trim_check")
    assert "convert-step" not in incomplete["warnings"][0]
