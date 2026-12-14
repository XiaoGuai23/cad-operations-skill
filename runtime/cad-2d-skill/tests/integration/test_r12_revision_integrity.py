"""Round-trip scope and label integrity for editable R12 files."""
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.dxf_safety import read_dxf_private, readonly_dxf_parse_scope, safe_readfile
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
from cad_skill_core.revision.common import (
    RevisionError, compare_untouched, save_revision_candidate, sha256_file, snapshot_modelspace,
)
from cad_skill_core.revision.grip_edit import apply_annotation_grip_drag
from cad_skill_core.revision.ir_engine import execute_revision_ir
from cad_skill_core.revision.local_review import analyze_documents
from cad_skill_core.revision.nl_revise import execute_nl_region_revision
from cad_skill_core.revision.post_verify import verify_revision_post_conditions
from cad_skill_core.revision.workflow import apply_revision, inventory_drawing


def _source(tmp_path, *, version="R12", handles=True):
    doc = ezdxf.new(version)
    if version == "R12":
        doc.encoding = "gbk"
        doc.header["$HANDLING"] = int(handles)
    model = doc.modelspace()
    for i in range(4):
        model.add_line((0, i * 14), (60, i * 14))
    model.add_text(r"总管 \U+00D8\U+2205\U+2300 ±2°", height=2.5).set_placement((3, 75))
    model.add_text(r"文字 \\U+00D8 \xD8", height=2.5).set_placement((100, 85))
    path = tmp_path / "原稿.dxf"
    doc.saveas(path)
    src = read_dxf_private(path)
    assert [e.dxf.text for e in src.modelspace().query("TEXT")][0] == (
        "总管 Ø∅⌀ ±2°" if version == "R12" else r"总管 \U+00D8\U+2205\U+2300 ±2°"
    )
    return path, [e.dxf.handle for e in src.modelspace()]


def _changes(a, b):
    return set(compare_untouched(snapshot_modelspace(a), snapshot_modelspace(b), set(), 1e-8))


@pytest.mark.parametrize("action", ["noop", "edit", "add", "delete"])
def test_scope_ignores_only_generated_model_owner_after_reopen(tmp_path, action):
    path, handles = _source(tmp_path)
    doc = ezdxf.readfile(path)
    model = doc.modelspace()
    expected = set()
    if action == "edit":
        doc.entitydb[handles[2]].dxf.end = (62, 28, 0)
        expected.add(handles[2])
    if action == "add":
        expected.add(model.add_line((0, 148), (20, 148)).dxf.handle)
    if action == "delete":
        model.delete_entity(doc.entitydb[handles[2]])
        expected.add(handles[2])
    result = tmp_path / "重新保存.dxf"
    doc.saveas(result)
    start, saved = read_dxf_private(path), read_dxf_private(result)
    assert _changes(start, saved) == expected
    assert set(analyze_documents(start, saved)["changed_handles"]) == expected
    rep = run_unified_acceptance(result, baseline_dxf=path, authorized_handles=sorted(expected) or None)
    assert rep["checks_by_id"]["modification_scope_untouched"]["status"] == "passed"
    assert verify_revision_post_conditions(path, result, [
        {"check": "untouched_entities", "allowed_handles": sorted(expected)}
    ])["passed"]


@pytest.mark.parametrize("field", ["text", "layer", "coordinate", "xdata", "delete", "add"])
def test_scope_still_rejects_unauthorized_edits(tmp_path, field):
    path, handles = _source(tmp_path)
    doc = ezdxf.readfile(path)
    first, second = [doc.entitydb[h] for h in handles[:2]]
    first.dxf.end = (62, 0, 0)
    extra = handles[1]
    if field == "text":
        extra = handles[-1]
        doc.entitydb[extra].dxf.text = "实质改动"
    elif field == "layer":
        doc.layers.add("SPARE")
        second.dxf.layer = "SPARE"
    elif field == "coordinate":
        second.dxf.start = (1, 14, 0)
    elif field == "xdata":
        doc.appids.add("REVIEW")
        second.set_xdata("REVIEW", [(1000, "other")])
    elif field == "delete":
        doc.modelspace().delete_entity(second)
    else:
        extra = doc.modelspace().add_circle((20, 50), 2).dxf.handle
    result = tmp_path / "超范围.dxf"
    doc.saveas(result)
    assert _changes(read_dxf_private(path), read_dxf_private(result)) == {handles[0], extra}
    rep = run_unified_acceptance(result, baseline_dxf=path, authorized_handles=[handles[0]])
    assert rep["checks_by_id"]["modification_scope_untouched"]["status"] == "failed"


@pytest.mark.parametrize("version", ["R12", "R2018"])
@pytest.mark.parametrize("field", ["reactor", "owner", "xdata"])
def test_real_metadata_changes_remain_visible(tmp_path, version, field):
    path, handles = _source(tmp_path, version=version)
    initial, altered = read_dxf_private(path), read_dxf_private(path)
    entity = altered.entitydb[handles[0]]
    if field == "reactor":
        entity.set_reactors([altered.modelspace().block_record_handle])
    elif field == "xdata":
        entity.set_xdata("ACAD", [(1000, "revision")])
    else:
        entity.dxf.owner = "FFFF"
    assert _changes(initial, altered) == {handles[0]}


@pytest.mark.parametrize("handles", [False, True])
def test_real_incremental_plan_preserves_unrelated_text_and_handles(tmp_path, handles):
    path, ids = _source(tmp_path, handles=handles)
    digest = sha256_file(path)
    plan = {
        "schema": "cad-revision/v1", "baseline_sha256": digest, "units": "unitless", "tolerance": 1e-7,
        "operations": [{"id": "A", "type": "set_length", "target": {"handle": ids[0]},
                        "length": 63, "fixed": "start"}],
    }
    result = apply_revision(path, plan, tmp_path / "candidate")
    assert result["status"] == "passed"
    saved = read_dxf_private(Path(result["output_path"]))
    assert tuple(saved.entitydb[ids[0]].dxf.end) == (63, 0, 0)
    assert _changes(saved, read_dxf_private(path)) == {ids[0]}
    assert sha256_file(path) == digest


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("api", ["ir", "nl"])
def test_legacy_text_edit_can_match_actual_symbols_and_reopen(tmp_path, api, dry_run):
    path, ids = _source(tmp_path)
    before = sha256_file(path)
    target = tmp_path / "updated"
    key = ids[-2]
    with readonly_dxf_parse_scope():
        cache = safe_readfile(path)
        original = snapshot_modelspace(cache)
        if api == "ir":
            result = execute_revision_ir(path, target, {
                "schema_version": "cad-revision-ir/v2",
                "operations": [{"op": "update_text", "handles": [key], "old_text": "Ø∅⌀", "new_text": "Ø50 ⌀60 ∅70"}],
            }, dry_run=dry_run)
        else:
            result = execute_nl_region_revision(path, target, "把Ø∅⌀改为Ø50 ⌀60 ∅70",
                                                candidate_handles=[key], dry_run=dry_run)
        assert snapshot_modelspace(cache) == original
        assert safe_readfile(path) is cache
    preview_status = "simulated" if api == "ir" else "verified"
    assert result["status"] == (preview_status if dry_run else "applied")
    assert sha256_file(path) == before
    if dry_run:
        assert not list(target.glob("*.dxf"))
        return
    output = Path(result["output_path"])
    raw = ezdxf.readfile(output)
    assert raw.dxfversion == "AC1009"
    assert r"\xd8" not in raw.entitydb[key].dxf.text.lower()
    saved = read_dxf_private(output)
    assert saved.entitydb[key].dxf.text == "总管 Ø50 ⌀60 ∅70 ±2°"
    assert saved.entitydb[ids[-1]].dxf.text == r"文字 \\U+00D8 \xD8"
    assert _changes(read_dxf_private(path), saved) == {key}


def test_grip_drag_does_not_mutate_cached_input_or_damage_other_labels(tmp_path):
    path, ids = _source(tmp_path, handles=False)
    target = tmp_path / "dragged.dxf"
    digest = sha256_file(path)
    with readonly_dxf_parse_scope():
        shared = safe_readfile(path)
        original = snapshot_modelspace(shared)
        result = apply_annotation_grip_drag(path, target, handle=ids[-1], target_xy=(40, 87))
        assert snapshot_modelspace(shared) == original
    assert result["status"] == "applied" and sha256_file(path) == digest
    saved = read_dxf_private(target)
    assert set(saved.entitydb[h].dxf.handle for h in ids) == set(ids)
    assert saved.entitydb[ids[-2]].dxf.text == "总管 Ø∅⌀ ±2°"
    assert saved.entitydb[ids[-1]].dxf.insert.xy == (40, 87)
    assert _changes(read_dxf_private(path), saved) == {ids[-1]}


@pytest.mark.parametrize("version", ["R12", "R2018"])
def test_inventory_audits_an_isolated_copy_of_shared_parse(tmp_path, version, monkeypatch):
    path, ids = _source(tmp_path, version=version)
    with readonly_dxf_parse_scope():
        shared = safe_readfile(path)
        original = snapshot_modelspace(shared)

        # Change the class method so an audit of the *copy* remains possible.
        cls = type(shared)
        actual = cls.audit

        def check_private(doc, *args, **kwargs):
            assert doc is not shared, "inventory tried to audit the read-only drawing"
            return actual(doc, *args, **kwargs)

        monkeypatch.setattr(cls, "audit", check_private)
        inventory = inventory_drawing(path)
        assert [row["handle"] for row in inventory["entities"]] == ids
        assert inventory["entities"][-2]["geometry"]["text"] == shared.entitydb[ids[-2]].dxf.text
        assert safe_readfile(path) is shared
        assert snapshot_modelspace(shared) == original
        raw = read_dxf_private(path, preserve_escapes=True, copy_from_scope=True)
        assert raw.entitydb[ids[-2]].dxf.text == r"总管 \U+00D8\U+2205\U+2300 ±2°"


@pytest.mark.parametrize("version", ["R12", "R2018"])
def test_direct_edit_preserves_unicode_outside_read_only_scope(tmp_path, version):
    path, ids = _source(tmp_path, version=version)
    before = read_dxf_private(path)
    edit = "支管 𠀀 Ø∅⌀ ±2°"
    changed = execute_revision_ir(path, tmp_path / "revised", {
        "schema_version": "cad-revision-ir/v2",
        "operations": [{"op": "update_text", "handles": [ids[-2]], "old_text": "总管", "new_text": edit}],
    })
    output = Path(changed["output_path"])
    raw = ezdxf.readfile(output)
    if version == "R12":
        assert r"\U+D840\U+DC00" in raw.entitydb[ids[-2]].dxf.text
    else:
        assert raw.entitydb[ids[-2]].dxf.text == edit + r" \U+00D8\U+2205\U+2300 ±2°"
    reopened = read_dxf_private(output)
    assert reopened.entitydb[ids[-2]].dxf.text == before.entitydb[ids[-2]].dxf.text.replace("总管", edit)
    assert _changes(before, reopened) == {ids[-2]}


@pytest.mark.parametrize("handles", [False, True])
def test_r12_block_attributes_and_polyline_children_survive_edit(tmp_path, handles):
    doc = ezdxf.new("R12")
    doc.encoding = "gbk"
    doc.header["$HANDLING"] = int(handles)
    block = doc.blocks.new("VALVE")
    block.add_attdef("DN", insert=(0, 3), text=r"通径 \U+00D8")
    block.add_line((0, 0), (2, 0))
    model = doc.modelspace()
    insert = model.add_blockref("VALVE", (11, 15))
    insert.add_attrib("DN", r"通径 \U+00D8 100", insert=(11, 18))
    model.add_polyline2d([(0, 0), (3, 1), (6, 0)])
    model.add_line((16, 0), (25, 0))
    source = tmp_path / "source.dxf"
    doc.saveas(source)
    before, doc = read_dxf_private(source), read_dxf_private(source)
    line = doc.modelspace().query("LINE").first
    line.dxf.end = (28, 0)
    output = tmp_path / "edited.dxf"
    save_revision_candidate(doc, output)
    after = read_dxf_private(output)
    for drawing in (doc, after):
        assert drawing.modelspace().query("INSERT").first.get_attrib_text("DN") == "通径 Ø 100"
        assert drawing.blocks["VALVE"].query("ATTDEF").first.dxf.text == "通径 Ø"
    assert _changes(before, after) == {line.dxf.handle}
    # Child edits must remain visible to scope checks on their parents.
    for entity in after.modelspace().query("INSERT POLYLINE"):
        end = entity.seqend
        previous = end.dxf.owner
        end.dxf.owner = "FFFF"
        assert entity.dxf.handle in _changes(doc, after)
        end.dxf.owner = previous
        assert entity.dxf.handle not in _changes(doc, after)
        child = entity.attribs[0] if entity.dxftype() == "INSERT" else entity.vertices[1]
        child.dxf.owner = after.modelspace().block_record_handle
        assert entity.dxf.handle in _changes(doc, after)
        child.dxf.owner = entity.dxf.handle
        assert entity.dxf.handle not in _changes(doc, after)
        if entity.dxftype() == "INSERT":
            entity.attribs[0].dxf.text = "通径 Ø 120"
        else:
            entity.vertices[1].dxf.location = (3, 2, 0)
        assert entity.dxf.handle in _changes(doc, after)


def test_failed_r12_writer_restores_legacy_labels(tmp_path, monkeypatch):
    path, ids = _source(tmp_path)
    doc = read_dxf_private(path)
    original = snapshot_modelspace(doc)

    def failed_write(dest):
        assert doc.entitydb[ids[-2]].dxf.text.startswith(r"总管 \U+00D8")
        raise OSError("write interrupted")

    monkeypatch.setattr(doc, "saveas", failed_write)
    with pytest.raises(OSError, match="interrupted"):
        save_revision_candidate(doc, tmp_path / "revised.dxf")
    assert snapshot_modelspace(doc) == original


@pytest.mark.parametrize("bad", [r"通径 \Ø", "数量 \ud800"])
def test_unrepresentable_r12_label_aborts_before_publication(tmp_path, bad):
    path, ids = _source(tmp_path)
    doc = read_dxf_private(path)
    doc.entitydb[ids[-1]].dxf.text = bad
    original = snapshot_modelspace(doc)
    output = tmp_path / "revised.dxf"
    with pytest.raises(RevisionError, match="cannot safely encode"):
        save_revision_candidate(doc, output)
    assert not output.exists()
    assert snapshot_modelspace(doc) == original


@pytest.mark.parametrize("handles", [False, True])
def test_r12_converter_input_keeps_single_linetype_handles_and_pattern(tmp_path, handles):
    from ezdxf.lldxf.tagwriter import TagCollector
    from cad_skill_core.cad_drivers.libredwg import prepare_converter_input

    doc = ezdxf.new("R12")
    doc.header["$HANDLING"] = int(handles)
    doc.linetypes.add("PIPE", pattern=[3.0, 2.0, -1.0], description="Pipe")
    doc.modelspace().add_line((1, 2), (3, 4), dxfattribs={"linetype": "PIPE"})
    path = tmp_path / "legacy.dxf"
    doc.saveas(path)
    digest = sha256_file(path)
    candidate = read_dxf_private(path)
    assert prepare_converter_input(candidate)
    assert not prepare_converter_input(candidate)
    for item in candidate.linetypes:
        tags = TagCollector.dxftags(item, dxfversion=candidate.dxfversion)
        assert [t.value for t in tags if t.code == 5] == [item.dxf.handle]
        if item.dxf.name == "PIPE":
            assert [t.value for t in tags if t.code == 49] == [2, -1]
    output = tmp_path / "converted.dxf"
    candidate.saveas(output)
    converted = read_dxf_private(output)
    assert converted.modelspace().query("LINE").first.dxf.linetype == "PIPE"
    assert converted.dxfversion == ezdxf.DXF2010
    assert sha256_file(path) == digest


@pytest.mark.parametrize("fmt", ["asc", "bin"])
def test_roundtrip_rejects_duplicate_table_handles_before_they_are_collapsed(tmp_path, fmt):
    from cad_skill_core.cad_drivers.roundtrip import verify_dxf_structural_equivalence

    doc = ezdxf.new("R2018")
    doc.modelspace().add_line((0, 0), (20, 30))
    first = doc.linetypes.new("PIPE1")
    other = doc.linetypes.new("PIPE2")
    src = tmp_path / "first.dxf"
    duplicate = tmp_path / "duplicate.dxf"
    doc.saveas(src, fmt=fmt)
    assert verify_dxf_structural_equivalence(src, src).status == "passed"
    other.dxf.handle = first.dxf.handle
    doc.saveas(duplicate, fmt=fmt)
    for before, after in [(src, duplicate), (duplicate, src)]:
        rep = verify_dxf_structural_equivalence(before, after, compare_edit_geometry=True)
        assert rep.status == "failed"
        issue, = [x for x in rep.issues if x.code == "DXF_DUPLICATE_HANDLE"]
        assert issue.severity == "error" and issue.details["handle"] == first.dxf.handle
        assert issue.details["record"] == "LTYPE"


def test_roundtrip_rejects_a_second_handle_in_a_single_linetype_record(tmp_path):
    from cad_skill_core.cad_drivers.roundtrip import verify_dxf_structural_equivalence

    base = ezdxf.new("R2018")
    base.modelspace().add_line((1, 2), (20, 30))
    src = tmp_path / "first.dxf"
    base.saveas(src)
    raw = src.read_text(encoding="utf-8")
    h = base.linetypes.get("ByLayer").dxf.handle
    literal = f"  0\nLTYPE\n  5\n{h}\n"
    assert raw.count(literal) == 1
    bad = tmp_path / "repeated.dxf"
    bad.write_text(raw.replace(literal, literal + f"  5\n{h}\n"), encoding="utf-8")
    report = verify_dxf_structural_equivalence(src, bad)
    assert report.status == "failed"
    assert any(i.code == "DXF_DUPLICATE_HANDLE" for i in report.issues)


def test_converter_does_not_discard_an_ambiguous_pattern_handle(tmp_path):
    from ezdxf.lldxf.types import DXFTag
    from cad_skill_core.cad_drivers.libredwg import prepare_converter_input

    path, _ = _source(tmp_path)
    drawing = read_dxf_private(path)
    entry = drawing.linetypes.get("ByLayer")
    entry.pattern_tags.tags.append(DXFTag(5, "BAD"))
    with pytest.raises(ValueError, match="ambiguous R12 linetype handle"):
        prepare_converter_input(drawing)


def test_handle_scan_skips_header_arrow_name_and_application_references(tmp_path):
    from cad_skill_core.cad_drivers.roundtrip import _duplicate_handle_issue

    # The value A5 can occur in multiple fields. Only a record identity
    # (5, or 105 for DIMSTYLE) should register as a reused handle.
    path = tmp_path / "fields.dxf"
    tags = [
        (0, "SECTION"), (2, "HEADER"), (9, "$HANDSEED"), (5, "A5"), (0, "ENDSEC"),
        (0, "SECTION"), (2, "TABLES"), (0, "DIMSTYLE"), (105, "A5"), (5, "A5"), (0, "ENDSEC"),
        (0, "SECTION"), (2, "OBJECTS"), (0, "XRECORD"), (5, "A6"), (100, "AcDbXrecord"),
        (5, "A5"), (330, "A5"), (1005, "A5"), (0, "ENDSEC"), (0, "EOF"),
    ]
    path.write_text("".join(f"{k}\n{v}\n" for k, v in tags), encoding="ascii")
    assert _duplicate_handle_issue(path) is None
    tags[14] = (5, "00a5")
    path.write_text("".join(f"{k}\n{v}\n" for k, v in tags), encoding="ascii")
    issue = _duplicate_handle_issue(path)
    assert issue is not None and issue.details == {"handle": "A5", "record": "XRECORD"}
