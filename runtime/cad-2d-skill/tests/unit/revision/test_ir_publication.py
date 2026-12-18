"""T09 regression cases. All revisions use disposable drawings."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import ezdxf
import pytest

from cad_skill_core.revision import ir_engine
from cad_skill_core.revision.common import RevisionError, sha256_file
from cad_skill_core.revision.ir_engine import execute_revision_ir


@pytest.fixture
def drawing(tmp_path):
    doc = ezdxf.new("R2018")
    doc.units = 4
    doc.blocks.new("TAG").add_circle((0, 0), 2)
    a, b = [doc.modelspace().add_blockref("TAG", (x, 20)).dxf.handle for x in (20, 80)]
    doc.layout().add_line((0, 0), (100, 0))
    src = tmp_path / "source.dxf"
    doc.saveas(src)
    return src, a, b


def _move(handle, **kwargs):
    return {"operations": [{"op": "move_entities", "handles": [handle], "dx": 4, "dy": 3}], **kwargs}


def test_local_edit_preserves_and_reports_preexisting_undefined_linetypes(drawing, tmp_path):
    src, a, _ = drawing
    doc = ezdxf.readfile(src)
    doc.layers.add("AXIS", linetype="CENTER")
    doc.layers.add("HIDDEN", linetype="HIDDEN")
    doc.modelspace().add_line((0, 0), (5, 5), dxfattribs={"layer": "AXIS"})
    doc.saveas(src)
    original = sha256_file(src)
    expected = {"AXIS": "CENTER", "HIDDEN": "HIDDEN"}
    result = execute_revision_ir(src, tmp_path / "out", _move(a))
    assert result["unresolved_layer_linetypes"] == expected
    revised = ezdxf.readfile(result["output_path"])
    for name, linetype in expected.items():
        assert revised.layers.get(name).dxf.linetype == linetype
        assert linetype not in revised.linetypes
    assert sha256_file(src) == original


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("stale", ["0" * 64, ""])
def test_outer_version_never_overrides_conflicting_ir(drawing, tmp_path, dry_run, stale):
    src, a, _ = drawing
    before = sha256_file(src)
    with pytest.raises(RevisionError, match="baseline_sha256"):
        execute_revision_ir(
            src, tmp_path / "out", _move(a, baseline_sha256=stale), expected_sha256=before, dry_run=dry_run
        )
    assert sha256_file(src) == before
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("selection", ["candidate", "empty", "region", "authorization"])
def test_explicit_handles_cannot_escape_selection_or_permission(drawing, tmp_path, dry_run, selection):
    src, a, b = drawing
    scope = {
        "candidate": {"candidate_handles": [b]},
        "empty": {"candidate_handles": []},
        "region": {"region_box": [70, 10, 90, 30]},
        "authorization": {"candidate_handles": [a, b], "authorized_handles": [b]},
    }[selection]
    with pytest.raises(RevisionError, match=a):
        execute_revision_ir(src, tmp_path / "out", _move(a), dry_run=dry_run, **scope)
    assert not (tmp_path / "out" / "revised.dxf").exists()


def test_legacy_preview_binds_version_and_narrows_candidate_pool(drawing, tmp_path):
    src, a, b = drawing
    before = sha256_file(src)
    original_ir = _move(a)
    out = tmp_path / "out"
    preview = execute_revision_ir(src, out, original_ir, dry_run=True, candidate_handles=[a, b])
    assert preview["baseline_source"] == "snapshot"
    assert preview["ir"]["baseline_sha256"] == before
    assert "baseline_sha256" not in original_ir
    assert preview["authorized_handles"] == [a]
    assert preview["planned_additions"] == []
    assert not out.exists()
    result = execute_revision_ir(
        src, out, preview["ir"], authorized_handles=[a.lower()], expected_sha256=before.upper()
    )
    assert result["authorized_handles"] == [a]
    assert result["baseline_source"] == "provided"
    assert result["new_sha256"] == sha256_file(Path(result["output_path"]))
    revised = ezdxf.readfile(result["output_path"])
    assert revised.entitydb[a].dxf.insert == (24, 23, 0)
    assert revised.entitydb[b].dxf.insert == (80, 20, 0)
    assert list(revised.layout().query("LINE"))[0].dxf.end == (100, 0, 0)
    assert sha256_file(src) == before


@pytest.mark.parametrize("target", ["directory", "explicit_file", "source"])
def test_never_overwrite_existing_destination(drawing, tmp_path, target):
    src, a, _ = drawing
    before = sha256_file(src)
    directory = tmp_path / "out"
    directory.mkdir()
    old = directory / "revised.dxf"
    old.write_bytes(b"prior deliverable")
    destination = {"directory": directory, "explicit_file": old, "source": src}[target]
    with pytest.raises(RevisionError):
        execute_revision_ir(src, destination, _move(a))
    assert sha256_file(src) == before
    assert old.read_bytes() == b"prior deliverable"
    assert list(directory.iterdir()) == [old]


def test_failed_second_operation_does_not_publish(drawing, tmp_path):
    src, a, _ = drawing
    before = sha256_file(src)
    ir = _move(a)
    # The second operation names a valid INSERT, then fails at runtime after the move.
    ir["operations"].append({"op": "resize_hole", "handles": [a], "new_diameter": 12})
    with pytest.raises(RevisionError, match="圆/圆弧"):
        execute_revision_ir(src, tmp_path / "out", ir)
    assert sha256_file(src) == before
    assert not list((tmp_path / "out").iterdir())


def test_source_changes_after_readback_are_detected(drawing, tmp_path, monkeypatch):
    src, a, _ = drawing
    verify = ir_engine.verify_revision_post_conditions
    replacement = src.read_bytes() + b"\n"

    def replace_source(*args, **kwargs):
        report = verify(*args, **kwargs)
        src.write_bytes(replacement)
        return report

    monkeypatch.setattr(ir_engine, "verify_revision_post_conditions", replace_source)
    out = tmp_path / "out"
    with pytest.raises(RevisionError, match="baseline_sha256"):
        execute_revision_ir(src, out, _move(a))
    assert src.read_bytes() == replacement
    assert not out.exists() or not list(out.iterdir())


def test_concurrent_publishers_do_not_clobber_winner(drawing, tmp_path, monkeypatch):
    src, a, b = drawing
    before = sha256_file(src)
    verify = ir_engine.verify_revision_post_conditions
    gate = Barrier(2, timeout=20)
    out = tmp_path / "out"

    def wait_for_both(*args, **kwargs):
        report = verify(*args, **kwargs)
        gate.wait()
        return report

    def run(handle):
        try:
            return execute_revision_ir(src, out, _move(handle))
        except RevisionError as exc:
            return str(exc)

    monkeypatch.setattr(ir_engine, "verify_revision_post_conditions", wait_for_both)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, [a, b]))
    winners = [result for result in results if isinstance(result, dict)]
    assert len(winners) == 1, results
    assert any(isinstance(result, str) and "revised.dxf" in result for result in results)
    assert list(out.iterdir()) == [out / "revised.dxf"]
    assert winners[0]["new_sha256"] == sha256_file(out / "revised.dxf")
    assert sha256_file(src) == before


def test_planned_additions_are_independent_of_mutated_entities(drawing, tmp_path):
    src, a, _ = drawing
    add = {"op": "add_circle_hole", "diameter": 5, "reference_handle": a}
    result = execute_revision_ir(src, tmp_path / "out", {"operations": [add]}, authorized_handles=[])
    assert result["authorized_handles"] == []
    assert result["planned_additions"] == [
        {"dxftype": "CIRCLE", "layer": "OUTLINE", "count": 1},
        {"dxftype": "LINE", "layer": "CENTER", "count": 2},
    ]


def test_modify_where_cannot_broaden_explicit_authorization(drawing, tmp_path):
    src, a, b = drawing
    op = {"op": "modify_where", "where": {"dxftype": "INSERT"}, "set_color": 2}
    with pytest.raises(RevisionError, match=b):
        execute_revision_ir(src, tmp_path / "out", {"operations": [op]}, authorized_handles=[a])
    assert not (tmp_path / "out" / "revised.dxf").exists()


@pytest.mark.parametrize("change", ["paperspace", "layer", "units", "unselected"])
def test_reopen_rejects_collateral_writer_changes(drawing, tmp_path, monkeypatch, change):
    src, a, b = drawing
    before = sha256_file(src)
    save = ir_engine.save_revision_candidate
    out = tmp_path / "out"

    def corrupt(doc, path):
        if change == "paperspace":
            doc.layout().query("LINE")[0].dxf.end = (250, 0)
        elif change == "layer":
            doc.layers.get("0").dxf.color = 5
        elif change == "units":
            doc.units = 1
        else:
            doc.entitydb[b].translate(10, 0, 0)
        save(doc, path)

    monkeypatch.setattr(ir_engine, "save_revision_candidate", corrupt)
    with pytest.raises(RevisionError):
        execute_revision_ir(src, out, _move(a), candidate_handles=[a, b])
    assert sha256_file(src) == before
    assert not list(out.iterdir())


def test_scope_allows_a_planned_layer_and_move_out_of_marquee(drawing, tmp_path):
    src, a, b = drawing
    ir = _move(a)
    ir["operations"].insert(0, {"op": "modify_where", "where": {"dxftype": "INSERT"}, "set_layer": "REVISED"})
    result = execute_revision_ir(src, tmp_path / "out", ir, region_box=(18, 18, 22, 22))
    doc = ezdxf.readfile(result["output_path"])
    assert result["authorized_handles"] == [a]
    assert doc.entitydb[a].dxf.layer == "REVISED"
    assert doc.entitydb[b].dxf.layer == "0"
    assert doc.entitydb[a].dxf.insert == (24, 23, 0)


def test_explicit_authorization_must_include_synced_dimensions(tmp_path):
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    circle = doc.modelspace().add_circle((0, 0), 5).dxf.handle
    dim = doc.modelspace().add_diameter_dim(center=(0, 0), radius=5, angle=0)
    dim.render()
    annotation = dim.dimension.dxf.handle
    src = tmp_path / "source.dxf"
    doc.saveas(src)
    ir = {"operations": [{"op": "resize_hole", "handles": [circle], "new_diameter": 20}]}
    before = sha256_file(src)
    with pytest.raises(RevisionError, match=annotation):
        execute_revision_ir(src, tmp_path / "out", ir, authorized_handles=[circle])
    assert sha256_file(src) == before
    permitted = [circle, annotation]
    result = execute_revision_ir(
        src, tmp_path / "out", ir, candidate_handles=[circle], authorized_handles=permitted
    )
    assert sorted(permitted) == result["authorized_handles"]


def test_stale_preview_plan_and_empty_explicit_version_never_write(drawing, tmp_path):
    src, a, _ = drawing
    preview = execute_revision_ir(src, tmp_path / "out", _move(a), dry_run=True)
    src.write_bytes(src.read_bytes() + b"\n")
    with pytest.raises(RevisionError, match="baseline_sha256"):
        execute_revision_ir(src, tmp_path / "out", preview["ir"])
    with pytest.raises(RevisionError, match="expected_sha256"):
        execute_revision_ir(src, tmp_path / "out", _move(a), expected_sha256="")
    assert not (tmp_path / "out").exists()


def test_duplicate_baseline_table_handle_is_not_silently_repaired(tmp_path):
    doc = ezdxf.new("R2018")
    line = doc.modelspace().add_line((0, 0), (15, 30))
    ltype = doc.linetypes.new("PIPE1")
    doc.linetypes.new("PIPE2").dxf.handle = ltype.dxf.handle
    src = tmp_path / "duplicate.dxf"
    doc.saveas(src)
    before = sha256_file(src)
    with pytest.raises(RevisionError, match="DXF_DUPLICATE_HANDLE"):
        execute_revision_ir(src, tmp_path / "out", _move(line.dxf.handle))
    assert sha256_file(src) == before
    assert not list((tmp_path / "out").iterdir())


def test_wrong_layer_on_new_centerline_blocks_publication(drawing, tmp_path, monkeypatch):
    src, a, _ = drawing
    save = ir_engine.save_revision_candidate

    def change_layer(doc, path):
        doc.modelspace().query('LINE[layer=="CENTER"]')[0].dxf.layer = "0"
        save(doc, path)

    monkeypatch.setattr(ir_engine, "save_revision_candidate", change_layer)
    add = {"op": "add_circle_hole", "diameter": 5, "reference_handle": a}
    with pytest.raises(RevisionError, match="unexpected_addition_count"):
        execute_revision_ir(src, tmp_path / "out", {"operations": [add]})
    assert not list((tmp_path / "out").iterdir())


@pytest.mark.parametrize("failure", ["interrupt", "tamper", "race"])
def test_faults_in_staging_leave_no_partial_files(drawing, tmp_path, monkeypatch, failure):
    src, a, _ = drawing
    before = sha256_file(src)
    target = tmp_path / "out" / "named.dxf"
    verify = ir_engine.verify_revision_post_conditions

    def fault(baseline, staged, checks):
        assert baseline.parent == staged.parent
        assert staged.parent != target.parent
        assert sha256_file(baseline) == before
        assert not target.exists()
        if failure == "interrupt":
            raise OSError("verification interrupted")
        report = verify(baseline, staged, checks)
        if failure == "tamper":
            staged.write_bytes(staged.read_bytes() + b"\n")
        else:
            target.write_bytes(b"another writer")
        return report

    monkeypatch.setattr(ir_engine, "verify_revision_post_conditions", fault)
    with pytest.raises(RevisionError):
        execute_revision_ir(src, target, _move(a))
    assert sha256_file(src) == before
    if failure == "race":
        assert target.read_bytes() == b"another writer"
        assert list(target.parent.iterdir()) == [target]
    else:
        assert not list(target.parent.iterdir())


@pytest.mark.parametrize("shape", ["lines", "polyline"])
def test_corner_extent_is_limited_by_target_point_not_whole_edges(tmp_path, shape):
    doc = ezdxf.new("R2018")
    doc.units = 4
    msp = doc.modelspace()
    if shape == "lines":
        edges = [msp.add_line((0, 0), end) for end in [(0, 50), (80, 0)]]
    else:
        edges = [msp.add_lwpolyline([(0, 0), (80, 0), (80, 50), (0, 50)], close=True)]
    src = tmp_path / "source.dxf"
    doc.saveas(src)
    handles = [e.dxf.handle for e in edges]
    ir = {"operations": [{"op": "chamfer_corner", "distance1": 4, "handles": handles}]}
    with pytest.raises(RevisionError):
        execute_revision_ir(src, tmp_path / "out", ir, region_box=(10, 10, 20, 20))
    assert not list((tmp_path / "out").iterdir())
    result = execute_revision_ir(src, tmp_path / "out", ir, region_box=(-5, -5, 5, 5))
    assert result["authorized_handles"] == sorted(handles)
    expected = [{"dxftype": "LINE", "layer": "0", "count": 1}] if shape == "lines" else []
    assert result["planned_additions"] == expected
