"""The Fill inventory is independent of the reader's emitted body count."""

from hashlib import sha256
import json
from pathlib import Path

import pytest

from cad_skill_core.modeling3d import catia_input as entry
from cad_skill_core.modeling3d import catia_mixed as mixed
from cad_skill_core.modeling3d import catia_recovery as recovery
from tests.unit.modeling3d.test_catia_mixed import _fill


def _fixture(declarations=(10,), sheets=()):
    records = [{"byte_offset": offset, "compact_class": {"name": "GSMFill", "entry": "cls"},
                "definition_schema_selections": [{"name": "Boundary"}, {"name": "Boundary"}]}
               for offset in declarations]
    bodies = [{"id": "part", "kind": "solid"}]
    bodies.extend({"kind": "sheet", "id": f"catia:outer-sheet:body#{tag}"} for tag in sheets)
    native = {"entity_records": records, "catalog_entries": [{"id": "cls", "value": "GSMFill"}]}
    counts = {"bodies": len(bodies), "faces": 6 + len(sheets), "native.catia.entity_records": len(records)}
    return ({"native": {"catia": native}, "geometry": {"bodies": bodies}},
            {"check_report": {"entity_counts": counts, "findings": []}})


@pytest.mark.parametrize("encoding", ["ascii", "utf-16le", "utf-16be"])
def test_catalogue_scan_handles_block_boundary(tmp_path, encoding):
    source = tmp_path / "part.CATPart"
    source.write_bytes(b"x" * (1024 * 1024 - 2) + "GSMFill".encode(encoding))
    assert recovery._has_fill_marker(source)


def test_catalogue_entry_does_not_prove_a_standalone_face():
    model, report = _fixture(declarations=())
    assert mixed.native_fill_inventory(model, report, mixed=False) is None


def test_all_fill_declarations_count_even_without_any_recovered_sheet():
    model, report = _fixture(declarations=(40, 10))
    result = mixed.native_fill_inventory(model, report, mixed=False)
    assert result == {"status": "unresolved", "declared_feature_count": 2, "declared_boundary_count": 4,
                      "unresolved_feature_offsets": [10, 40], "sheet_body_count": 0,
                      "geometry_equivalence_verified": False}


def test_retained_requires_exact_coverage_regardless_of_reader_order():
    model, report = _fixture((10, 30), ("30:1", "10:0", "30:0", "10:1"))
    result = mixed.native_fill_inventory(model, report, mixed=True)
    assert result["status"] == "retained" and result["unresolved_feature_offsets"] == []
    assert result["sheet_body_count"] == result["declared_boundary_count"] == 4


@pytest.mark.parametrize("sheets", [
    (), ("10:0",), ("10:1", "10:0"), ("10:0", "10:0", "30:0", "30:1"),
    ("10:0", "10:1", "20:0", "20:1"), ("10:0", "10:1", "30:0", "30:2"),
    ("10:0", "10:1", "30:0", "30:01"), ("10:0", "10:1", "30:0", "30:1", "30:2"),
])
def test_missing_entire_fill_or_single_boundary_cannot_pass_mixed_review(sheets):
    with pytest.raises(ValueError):
        mixed.native_fill_inventory(*_fixture((10, 30), sheets), mixed=True)


def test_original_triangle_checks_cannot_hide_another_unemitted_feature():
    model, geo, report = _fill()
    records = model["native"]["catia"]["entity_records"]
    records.append(dict(records[0], byte_offset=100))
    report["check_report"]["entity_counts"]["native.catia.entity_records"] += 1
    with pytest.raises(ValueError):
        mixed._sheets(model, geo, report)


@pytest.mark.parametrize("fault", ["duplicate", "body-count", "symbol", "class", "selector", "active", "extra"])
def test_reject_inconsistent_counts_links_and_unclaimed_sheets(fault):
    model, report = _fixture(sheets=("10:0", "10:1"))
    records = model["native"]["catia"]["entity_records"]
    counts = report["check_report"]["entity_counts"]
    if fault == "duplicate":
        records.append(dict(records[0]))
        counts["native.catia.entity_records"] += 1
    if fault == "body-count":
        counts["bodies"] -= 1
    if fault == "symbol":
        records[0]["compact_class"]["entry"] = "unrelated"
    if fault == "class":
        records[0]["compact_class"]["name"] = "unrelated"
    if fault == "selector":
        records[0]["definition_schema_selections"][1]["name"] = "unrelated"
    if fault == "extra":
        counts["native.catia.entity_records"] += 1
    with pytest.raises(ValueError):
        mixed.native_fill_inventory(model, report, mixed=fault != "active")


def _reader(monkeypatch, part, *, mode, declarations=(10,), stale=False):
    """A valid six-face report with no sheet omission warning, as in a lost Fill."""
    model, original = _fixture(declarations)
    data = json.dumps(model).encode()
    digest = sha256(data).hexdigest()
    step = b"ISO-10303-21;\nDATA;\nENDSEC;\nEND-ISO-10303-21;"
    original.update({"command": "convert", "generator": recovery._READER, "ir_version": "11", "status": "ok",
                     "written_outputs": [{"kind": "cad", "path": "converted.step",
                                          "sha256": sha256(step).hexdigest()}],
                     "decode_report": {"transfer": {"geometry_transferred": True}, "losses": []},
                     "export": {"census": {"counts": {"ADVANCED_FACE": 6, "MANIFOLD_SOLID_BREP": 1}},
                                "losses": []}})
    calls = []

    def convert(exe, stage, args):
        calls.append("convert")
        (stage / "map.json").write_text(json.dumps(original), encoding="utf8")
        if mode == "refused":
            raise entry._StrictExportRefused("refusal")
        (stage / "converted.step").write_bytes(step)
        if mode == "recovered":
            raise entry._UnresolvedTopology(original, {"geometry.unresolved-carriers"})

    def dump(exe, stage, args):
        assert args[0] == "dump"
        calls.append("dump")
        (stage / "model.cadir.json").write_bytes(data)
        raw = {"command": "dump", "status": "ok", "refusal": None, "generator": recovery._READER,
               "ir_version": "11", "decode_report": original["decode_report"],
               "written_outputs": [{"kind": "cad", "path": "model.cadir.json", "sha256": digest},
                                   {"kind": "decode_sidecar", "path": "model.cadir.fidelity.json"}]}
        (stage / "raw.json").write_text(json.dumps(raw), encoding="utf8")

    def recover(exe, path, *args):
        calls.append("recover")
        stage = path.parent
        (stage / "model.cadir.json").write_bytes(data + (b" " if stale else b""))
        (stage / "solved.cadir.json").write_bytes(json.dumps(_fixture(())[0]).encode())
        result = stage / "solved.step"
        result.write_bytes(step)
        return result, {"native_cadir_sha256": digest, "reported_body_count": 1, "reported_face_count": 6}

    monkeypatch.setattr(entry, "_cadmpeg_executable", lambda: Path("reader"))
    monkeypatch.setattr(entry, "_run_reader", convert)
    monkeypatch.setattr(recovery, "_run_reader", dump)
    monkeypatch.setattr(recovery, "recover_carriers", recover)
    monkeypatch.setattr(recovery, "recover_refused_offsets", recover)
    monkeypatch.setattr(entry, "_solid_evidence", lambda *a: {"solid_count": 1, "face_count": 6})
    part.write_bytes(b"\x08GSMFill\x09Boundary")
    return calls


@pytest.mark.parametrize("mode", ["normal", "recovered", "refused"])
@pytest.mark.parametrize("include", [True, False])
def test_missing_fill_is_disclosed_for_solids_and_rejected_for_explicit_review(tmp_path, monkeypatch, mode, include):
    part = tmp_path / "part.CATPart"
    calls = _reader(monkeypatch, part, mode=mode)
    if include:
        with pytest.raises(ValueError, match="Fill"):
            entry._convert_part(part, tmp_path, include_planar_fills=True)
    else:
        _, report = entry._convert_part(part, tmp_path)
        result = json.loads(json.dumps(report))
        assert result["geometry_scope"] == "solid_only_unresolved_native_fills"
        assert result["solid_only"] and result["unresolved_native_fills"] and result["review_required"]
        assert result["geometry_equivalence_verified"] is False
        assert result["conversion"]["native_fill_inventory"]["unresolved_feature_offsets"] == [10]
        assert any("Fill" in s for s in result["warnings"])
    assert calls == ["convert", "dump" if mode == "normal" else "recover"]


def test_previous_cadir_requires_the_original_digest(tmp_path, monkeypatch):
    part = tmp_path / "part.CATPart"
    _reader(monkeypatch, part, mode="recovered", stale=True)
    with pytest.raises(ValueError, match="Fill"):
        entry._convert_part(part, tmp_path)


@pytest.mark.parametrize("catalog", [True, False])
def test_unused_symbol_is_distinct_from_an_unreported_feature(tmp_path, monkeypatch, catalog):
    part = tmp_path / "part.CATPart"
    calls = _reader(monkeypatch, part, mode="normal", declarations=())
    if not catalog:
        part.write_bytes(b"part")
    _, result = entry._convert_part(part, tmp_path)
    assert "native_fill_inventory" not in result["conversion"]
    assert "unresolved_native_fills" not in result
    assert calls == (["convert", "dump"] if catalog else ["convert"])


def test_cli_and_local_mcp_both_expose_solid_only_scope(tmp_path, monkeypatch, capsys):
    from cad_skill_core.cli import main
    from cad_skill_core.mcp.registry import call_mcp_tool
    from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox

    part = tmp_path / "part.CATPart"
    calls = _reader(monkeypatch, part, mode="normal")
    # The fake reader isolates the report and publication paths from V5 decoding.
    monkeypatch.setattr(entry, "_validate_part", lambda path: None)
    assert main(["project-3d", str(part), "--action", "convert-step",
                 "--out", str(tmp_path / "cli"), "--json"]) == 0
    cli = json.loads(capsys.readouterr().out)
    response = call_mcp_tool(MCPWorkspaceSandbox(tmp_path), "cad_project_external_3d",
                             {"action": "convert_step", "model_path": part.name})
    assert not response["isError"], response
    mcp = response["structuredContent"]
    assert mcp["source_import"] == cli["source_import"]
    for result in (cli, mcp):
        source = result["source_import"]
        assert result["status"] == "partial" and source["review_required"]
        assert source["geometry_scope"] == "solid_only_unresolved_native_fills"
        assert source["solid_only"] and source["unresolved_native_fills"]
        assert source["conversion"]["native_fill_inventory"]["status"] == "unresolved"
        assert any("Fill" in s for s in result["warnings"])
    assert calls == ["convert", "dump"] * 2
