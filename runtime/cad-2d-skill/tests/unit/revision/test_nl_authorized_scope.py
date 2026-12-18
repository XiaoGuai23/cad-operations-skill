"""NL revision authority is frozen before the mutator or DXF writer runs."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.revision import nl_revise as nl
from cad_skill_core.revision.common import RevisionError, sha256_file


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("CAD_SKILL_LLM_API_KEY", raising=False)


def _drawing(root):
    doc = ezdxf.new("R2010", units=4)
    model = doc.modelspace()
    a, b = [model.add_circle((x, 20), 4).dxf.handle for x in (20, 80)]
    path = root / "input.dxf"
    doc.saveas(path)
    return path, a, b


def _move(source, out, handle, **kwargs):
    return nl.execute_nl_region_revision(source, out, "向右平移 5 mm", confirmed_handles=[handle], **kwargs)


@pytest.mark.parametrize("dry", [False, True])
@pytest.mark.parametrize("extra", ["original", "new"])
def test_mutator_cannot_expand_its_own_authority(tmp_path, dry, extra):
    src, a, b = _drawing(tmp_path)
    target = tmp_path / "revised.dxf"
    handles = [a]

    def rogue(doc, log):
        if extra == "original":
            doc.entitydb[b].dxf.radius = 20
            log.append(b)
        else:
            log.append(doc.modelspace().add_line((0, 0), (5, 5)).dxf.handle)

    with pytest.raises(RevisionError, match="未授权|新增"):
        nl._atomic_doc_mutation(
            src_path=src, doc=ezdxf.readfile(src), out_dxf=target, dry_run=dry,
            baseline_sha=sha256_file(src), prompt="移动", action="move", handles=handles,
            mutator=rogue, summary_zh="移动",
        )
    assert not target.exists() and handles == [a]


@pytest.mark.parametrize("dry", [False, True])
@pytest.mark.parametrize("extra", ["neighbor", "paper", "addition"])
def test_writer_changes_outside_prepared_scope_are_rejected(tmp_path, monkeypatch, dry, extra):
    src, a, b = _drawing(tmp_path)
    original = src.read_bytes()
    writer = nl.save_revision_candidate

    def corrupt(doc, path):
        writer(doc, path)
        copy = ezdxf.readfile(path)
        if extra == "neighbor":
            copy.entitydb[b].dxf.radius = 9
        elif extra == "paper":
            copy.paperspace().add_line((0, 0), (20, 5))
        else:
            copy.modelspace().add_circle((10, 20), 8)
        copy.saveas(path)

    monkeypatch.setattr(nl, "save_revision_candidate", corrupt)
    with pytest.raises(RevisionError, match="重读后"):
        _move(src, tmp_path / "out", a, dry_run=dry)
    assert not (tmp_path / "out" / "revised.dxf").exists()
    assert src.read_bytes() == original


def test_prepared_scope_and_hashes_match_in_preview_and_publication(tmp_path):
    src, a, b = _drawing(tmp_path)
    out = tmp_path / "new"
    original = sha256_file(src)
    preview = _move(src, out, a, dry_run=True)
    assert preview["new_sha256"] == original and preview["output_path"] is None
    assert not out.exists()
    result = _move(src, out, a, expected_sha256=original)
    revised = Path(result["output_path"])
    for item in (preview, result):
        assert item["baseline_sha256"] == original
        assert item["authorized_handles"] == [a] and item["planned_additions"] == []
    assert sha256_file(revised) == result["new_sha256"] != original == sha256_file(src)
    doc = ezdxf.readfile(revised)
    assert doc.entitydb[a].dxf.center.x == 25 and doc.entitydb[b].dxf.center.x == 80
    with pytest.raises(RevisionError, match="已存在"):
        _move(src, out, b)
    assert sha256_file(revised) == result["new_sha256"]


@pytest.mark.parametrize("race", ["source", "target"])
def test_replacement_during_verification_never_overwrites_another_result(tmp_path, monkeypatch, race):
    src, a, _ = _drawing(tmp_path)
    out = tmp_path / "out"
    target = out / "revised.dxf"
    verify = nl.verify_revision_post_conditions

    def change_file(*args, **kwargs):
        evidence = verify(*args, **kwargs)
        if race == "source":
            src.write_bytes(src.read_bytes() + b"\n")
        else:
            target.write_bytes(b"peer result")
        return evidence

    monkeypatch.setattr(nl, "verify_revision_post_conditions", change_file)
    with pytest.raises(RevisionError, match="baseline_sha256|已存在"):
        _move(src, out, a)
    if race == "target":
        assert target.read_bytes() == b"peer result"
    else:
        assert not target.exists()


def test_concurrent_publications_only_one_wins(tmp_path):
    src, a, b = _drawing(tmp_path)
    out = tmp_path / "new"

    def submit(handle):
        try:
            return _move(src, out, handle)
        except RevisionError as exc:
            assert "已存在" in str(exc)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [r for r in pool.map(submit, [a, b]) if r is not None]
    assert len(results) == 1
    assert sha256_file(out / "revised.dxf") == results[0]["new_sha256"]


def test_structured_ir_pins_the_same_file_as_nl_selection(tmp_path, monkeypatch):
    src, a, _ = _drawing(tmp_path)
    execute = nl.execute_revision_ir

    def swap(*args, **kwargs):
        changed = ezdxf.readfile(src)
        changed.entitydb[a].dxf.radius = 12
        changed.saveas(src)
        return execute(*args, **kwargs)

    monkeypatch.setattr(nl, "execute_revision_ir", swap)
    ir = {"operations": [{"op": "move_entities", "handles": [a], "dx": 5, "dy": 0}]}
    with pytest.raises(RevisionError, match="baseline_sha256"):
        _move(src, tmp_path / "new", a, structured_ir=ir)
    assert not (tmp_path / "new" / "revised.dxf").exists()


def test_hatch_dependency_is_known_before_resize_and_an_unrelated_island_stays_protected(tmp_path):
    src, a, _ = _drawing(tmp_path)
    doc = ezdxf.readfile(src)
    hatches = []
    for x in (20, 80):
        hatch = doc.modelspace().add_hatch()
        hatch.paths.add_edge_path().add_arc((x, 20), 4, 0, 360)
        hatches.append(hatch.dxf.handle)
    doc.saveas(src)
    result = nl.execute_nl_region_revision(src, tmp_path / "out", "把这个孔直径改为 Φ12", confirmed_handles=[a])
    assert set(result["authorized_handles"]) == {a, hatches[0]}
    assert result["planned_additions"] == []
    revised = ezdxf.readfile(result["output_path"])
    assert [revised.entitydb[h].paths[0].edges[0].radius for h in hatches] == [6, 4]


def test_single_insert_plan_excludes_the_other_instance_and_accounts_for_new_primitives(tmp_path):
    doc = ezdxf.new("R2010", units=4)
    doc.blocks.new("PIN").add_circle((0, 0), 5)
    a, b = [doc.modelspace().add_blockref("PIN", (x, 0)).dxf.handle for x in (0, 100)]
    path = tmp_path / "block.dxf"
    doc.saveas(path)
    result = nl.execute_nl_region_revision(
        path, tmp_path / "out", "把这个孔直径改为 Φ12", confirmed_handles=[a], block_edit_mode="single_instance",
    )
    assert result["authorized_handles"] == [a]
    assert result["planned_additions"] == [{"dxftype": "CIRCLE", "layer": "0", "count": 1}]
    revised = ezdxf.readfile(result["output_path"])
    assert revised.entitydb[b].dxftype() == "INSERT"
    assert [e.dxf.radius for e in revised.modelspace().query("CIRCLE")] == [6]


@pytest.mark.parametrize("dry", [False, True])
def test_staged_file_is_bound_to_verification_and_never_leaks(tmp_path, monkeypatch, dry):
    src, a, _ = _drawing(tmp_path)
    original = sha256_file(src)
    out = tmp_path / "out"
    verify = nl.verify_revision_post_conditions

    def tamper(baseline, staged, checks):
        assert baseline.parent == staged.parent and baseline != src
        assert sha256_file(baseline) == original
        report = verify(baseline, staged, checks)
        staged.write_bytes(staged.read_bytes() + b"\n")
        return report

    monkeypatch.setattr(nl, "verify_revision_post_conditions", tamper)
    with pytest.raises(RevisionError, match="候选副本"):
        _move(src, out, a, dry_run=dry)
    assert sha256_file(src) == original
    if dry:
        assert not out.exists()
    else:
        assert not list(out.iterdir())


def test_in_memory_document_cannot_substitute_for_pinned_baseline(tmp_path):
    src, a, b = _drawing(tmp_path)
    target = tmp_path / "unpublished.dxf"
    changed = ezdxf.readfile(src)
    changed.entitydb[b].dxf.radius = 9
    with pytest.raises(RevisionError, match="重读后"):
        nl._atomic_doc_mutation(
            src_path=src, doc=changed, out_dxf=target, dry_run=False,
            baseline_sha=sha256_file(src), prompt="移动", action="move", handles=[a],
            mutator=lambda doc, log: doc.entitydb[a].translate(5, 0, 0), summary_zh="移动",
        )
    assert not target.exists()


@pytest.mark.parametrize("version", ["", "0" * 64, 123])
def test_invalid_explicit_sha_is_never_replaced_by_current_source(tmp_path, version):
    src, a, _ = _drawing(tmp_path)
    with pytest.raises(RevisionError, match="baseline SHA-256"):
        _move(src, tmp_path / "out", a, expected_sha256=version)
    assert not (tmp_path / "out").exists()


def test_pcd_split_and_merge_distinguish_added_dimensions_from_existing_authority(tmp_path):
    src, _, _ = _drawing(tmp_path)
    doc = ezdxf.readfile(src)
    doc.layers.add("CENTER")
    model = doc.modelspace()
    model.add_circle((50, 20), 30, dxfattribs={"layer": "CENTER"})
    label = model.add_text("2×⌀8 均布于⌀60").dxf.handle
    doc.saveas(src)
    split = nl.execute_nl_region_revision(src, tmp_path / "split", "单独标注节圆")
    assert split["authorized_handles"] == [label]
    assert split["planned_additions"] == [{"dxftype": "DIMENSION", "layer": "DIM", "count": 1}]
    split_path = Path(split["output_path"])
    [dim] = ezdxf.readfile(split_path).modelspace().query("DIMENSION")
    assert set(split["modified_handles"]) == {label, dim.dxf.handle}
    merged = nl.execute_nl_region_revision(split_path, tmp_path / "merged", "把孔组改成合并标注")
    assert set(merged["authorized_handles"]) == {label, dim.dxf.handle}
    assert merged["planned_additions"] == []
    assert not ezdxf.readfile(merged["output_path"]).modelspace().query("DIMENSION")
