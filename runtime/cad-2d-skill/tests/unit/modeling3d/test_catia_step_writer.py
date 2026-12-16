"""Synthetic STEP assembly roundtrips, without external model fixtures."""

from io import BytesIO
import json

import numpy as np
import pytest

from cad_skill_core.modeling3d import catia_step_writer as writer


def _row(index=1):
    return {
        "reference_document_id": "a", "reference_name": "Plate", "instance_name": f"Plate.{index}",
        "world_transform_4x4": np.eye(4).tolist(),
    }


def _box(path, size):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.Message import Message_Fail, Message_Messenger, Message_PrinterOStream
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    exporter = STEPControl_Writer()
    process = exporter.WS().TransferWriter().FinderProcess()
    process.SetMessenger(Message_Messenger(Message_PrinterOStream(Message_Fail)))
    assert exporter.Transfer(BRepPrimAPI_MakeBox(*size).Shape(), STEPControl_AsIs) == IFSelect_RetDone
    with path.open("xb") as stream:
        assert exporter.WriteStream(stream) == IFSelect_RetDone
    return path


def test_preserve_shared_definitions_names_and_world_poses(tmp_path, capfd):
    plate = _box(tmp_path / "plate.stp", (10, 2, 3))
    shim = _box(tmp_path / "shim.step", (1, 2, 6))
    output = tmp_path / "assembly.step"
    rows = [_row(), _row(2), _row()]
    rows[1]["world_transform_4x4"] = [[0, -1, 0, 30], [1, 0, 0, -12], [0, 0, 1, 1.5], [0, 0, 0, 1]]
    rows[2].update(reference_document_id="b", reference_name="垫片", instance_name="垫片.1")
    rows[2]["world_transform_4x4"][2][3] = 10
    capfd.readouterr()
    summary = writer.write_verified_step_assembly(
        output, root_name="夹具", part_steps={"a": plate, "b": shim}, occurrences=rows,
    )
    assert not capfd.readouterr().out
    json.dumps(summary, allow_nan=False)
    assert summary["status"] == "passed" and summary["reference_count"] == 2
    assert summary["occurrence_count"] == summary["solid_count"] == 3
    assert summary["volume_mm3"] == pytest.approx(132)
    assert summary["readback_volume_mm3"] == pytest.approx(132)
    assert summary["max_transform_error"] < 1e-8
    payload = output.read_bytes()
    assert payload.count(b"NEXT_ASSEMBLY_USAGE_OCCURRENCE") == 3
    assert payload.count(b"MANIFOLD_SOLID_BREP") == 2
    assert b"Plate.1" in payload and b"Plate.2" in payload
    definitions, placements = writer._inputs({"a": plate, "b": shim}, rows)
    placements["Plate.2"][1][0, 3] += 1
    with pytest.raises(ValueError, match="placement"):
        writer._readback(BytesIO(payload), "夹具", definitions, placements, {"a": [60], "b": [12]})
    placements["Plate.2"][1][0, 3] -= 1
    with pytest.raises(ValueError, match="volume"):
        writer._readback(BytesIO(payload), "夹具", definitions, placements, {"a": [61], "b": [12]})


@pytest.mark.parametrize("fault", [
    "missing_id", "missing_matrix", "reflection", "scale", "bottom_row", "nan",
    "duplicate_instance", "different_name", "unused_part", "invalid_label",
])
def test_invalid_input_is_rejected_before_creating_output(tmp_path, fault):
    output = tmp_path / "new.step"
    rows = [_row(), _row(2)]
    parts = {"a": tmp_path / "never-read.step"}
    pose = rows[0]["world_transform_4x4"]
    if fault == "missing_id":
        rows[0]["reference_document_id"] = None
    elif fault == "missing_matrix":
        del rows[0]["world_transform_4x4"]
    elif fault == "reflection":
        pose[0][0] = -1
    elif fault == "scale":
        pose[1][1] = 1.01
    elif fault == "bottom_row":
        pose[3][2] = 1
    elif fault == "nan":
        pose[2][3] = float("nan")
    elif fault == "duplicate_instance":
        rows[1]["instance_name"] = rows[0]["instance_name"]
    elif fault == "different_name":
        rows[1]["reference_name"] = "Other"
    elif fault == "unused_part":
        parts["b"] = parts["a"]
    elif fault == "invalid_label":
        rows[0]["instance_name"] = "X\0Y"
    with pytest.raises(ValueError, match="STEP"):
        writer.write_verified_step_assembly(output, root_name="Root", part_steps=parts, occurrences=rows)
    assert not output.exists()


def test_never_overwrite_existing_output(tmp_path):
    path = tmp_path / "existing.stp"
    path.write_bytes(b"keep me")
    with pytest.raises(FileExistsError):
        writer.write_verified_step_assembly(path, root_name="Root", part_steps={"a": path}, occurrences=[_row()])
    assert path.read_bytes() == b"keep me"


def test_failed_readback_does_not_publish_step(tmp_path, monkeypatch):
    part = _box(tmp_path / "source.step", (2, 3, 4))
    path = tmp_path / "failed.step"

    def fail(*args):
        raise ValueError("injected mismatch")

    monkeypatch.setattr(writer, "_readback", fail)
    with pytest.raises(ValueError, match="injected mismatch"):
        writer.write_verified_step_assembly(path, root_name="Root", part_steps={"a": part}, occurrences=[_row()])
    assert not path.exists()


def test_all_chinese_instances_require_unambiguous_native_entity_labels(tmp_path, monkeypatch):
    from cad_skill_core.modeling3d import step_xcaf

    part = _box(tmp_path / "part.step", (2, 3, 4))
    rows = [_row(), _row(2)]
    rows[0].update(instance_name="前端轴承", reference_name="轴承")
    rows[1].update(instance_name="后端轴承", reference_name="轴承")
    rows[1]["world_transform_4x4"][2][3] = 37
    options = dict(root_name="轴系", part_steps={"a": part}, occurrences=rows)
    output = tmp_path / "bearing.step"
    writer.write_verified_step_assembly(output, **options)
    report = step_xcaf.read_step_xcaf_assembly(output)
    assert {o["instance_name"]: o["world_transform_4x4"][2][3]
            for o in report["occurrences"]} == {"前端轴承": 0, "后端轴承": 37}
    monkeypatch.setattr(step_xcaf, "_ocp_instance_names", lambda *_: {})
    rejected = tmp_path / "unknown.step"
    with pytest.raises(ValueError, match="uniquely identify"):
        writer.write_verified_step_assembly(rejected, **options)
    assert not rejected.exists()
