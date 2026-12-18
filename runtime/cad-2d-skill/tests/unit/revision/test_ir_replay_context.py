"""A preview must not need the UI's transient selection to replay safely."""

from copy import deepcopy
import json

import ezdxf
import pytest

from cad_skill_core.revision.common import RevisionError, sha256_file
from cad_skill_core.revision.ir_engine import StructuredRevisionIR, execute_revision_ir


@pytest.fixture
def plate(tmp_path):
    doc = ezdxf.new("R2018", units=4)
    model = doc.modelspace()
    a, b = [model.add_circle((x, 200), 8).dxf.handle for x in (320, 650)]
    path = tmp_path / "source.dxf"
    doc.saveas(path)
    return path, a, b


BOX = [280, 160, 360, 240]
BOLTS = dict(op="add_bolt_circle", count=4, hole_diameter=6, bolt_circle_diameter=60)
HOLE = dict(op="add_circle_hole", diameter=6, offset=[2, 1], offset_unit="cm")
DELETE = dict(op="modify_where", where={"dxftype": "CIRCLE"}, delete=True)


@pytest.mark.parametrize("op,layer,expected", [(BOLTS, "CENTER", (320, 200)), (HOLE, "OUTLINE", (340, 210))])
def test_marquee_holes_replay_with_pinned_center(plate, tmp_path, op, layer, expected):
    src, _, _ = plate
    request = {"operations": [op]}
    original = deepcopy(request)
    preview = execute_revision_ir(src, tmp_path, request, region_box=BOX, dry_run=True)
    replay = StructuredRevisionIR.model_validate_json(json.dumps(preview["ir"]))
    applied = execute_revision_ir(src, tmp_path, replay, authorized_handles=preview["authorized_handles"])
    assert request == original
    assert sha256_file(src) == preview["baseline_sha256"] == applied["baseline_sha256"]
    assert preview["planned_additions"] == applied["planned_additions"]
    drawing = ezdxf.readfile(applied["output_path"])
    (circle,) = drawing.modelspace().query(f'CIRCLE[layer=="{layer}"]')
    assert tuple(circle.dxf.center)[:2] == expected


@pytest.mark.parametrize("scope", ["box", "candidate"])
def test_replayed_delete_cannot_expand_to_other_holes(plate, tmp_path, scope):
    src, a, b = plate
    selection = {"region_box": BOX} if scope == "box" else {"candidate_handles": [a.lower()]}
    preview = execute_revision_ir(src, tmp_path, {"operations": [DELETE]}, dry_run=True, **selection)
    applied = execute_revision_ir(src, tmp_path, preview["ir"])
    assert applied["deleted_handles"] == preview["deleted_handles"] == [a]
    assert ezdxf.readfile(applied["output_path"]).entitydb[b].dxf.radius == 8


@pytest.mark.parametrize("op", [HOLE, BOLTS])
@pytest.mark.parametrize("dry", [True, False])
def test_deleted_reference_cannot_fall_back_to_marquee_or_origin(plate, tmp_path, op, dry):
    src, a, _ = plate
    request = {"operations": [{"op": "delete_entities", "handles": [a]}, dict(op, reference_handle=a)]}
    with pytest.raises(RevisionError, match=a):
        execute_revision_ir(src, tmp_path, request, region_box=BOX if op == HOLE else None, dry_run=dry)
    assert not (tmp_path / "revised.dxf").exists()


def test_implicit_reference_keeps_preview_order_and_model_coordinates(plate, tmp_path):
    src, a, b = plate
    doc = ezdxf.readfile(src)
    doc.header["$DIMLFAC"] = 2.0
    doc.saveas(src)
    preview = execute_revision_ir(src, tmp_path, {"operations": [HOLE]}, candidate_handles=[b, a], dry_run=True)
    result = execute_revision_ir(src, tmp_path, preview["ir"], candidate_handles=[a, b])
    actual = ezdxf.readfile(result["output_path"]).entitydb[result["added_handles"][0]]
    assert tuple(actual.dxf.center)[:2] == (660.0, 205.0)
    assert result["ir"] == preview["ir"]


@pytest.mark.parametrize("change", ["center", "selection", "baseline", "region", "candidate", "permission"])
def test_replay_mismatch_does_not_publish(plate, tmp_path, change):
    src, a, b = plate
    request = {"operations": [DELETE, BOLTS]}
    preview = execute_revision_ir(src, tmp_path, request, region_box=BOX, candidate_handles=[a], dry_run=True)
    ir = preview["ir"]
    options = {}
    if change == "center":
        ir["replay_context"]["hole_centers"][0][0] += 1
    elif change == "selection":
        ir["replay_context"]["candidate_handles"] = [a, b]
        ir["replay_context"]["region_box"] = None
    elif change == "baseline":
        del ir["baseline_sha256"]
    elif change == "region":
        options["region_box"] = [0, 0, 900, 600]
    elif change == "candidate":
        options["candidate_handles"] = [b]
    else:
        options["authorized_handles"] = []
    with pytest.raises(RevisionError):
        execute_revision_ir(src, tmp_path, ir, **options)
    assert not (tmp_path / "revised.dxf").exists()
    assert sha256_file(src) == preview["baseline_sha256"]
