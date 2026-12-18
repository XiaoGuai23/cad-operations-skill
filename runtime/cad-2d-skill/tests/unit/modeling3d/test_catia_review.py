"""Check the printed and editable dimensions independently of conversion."""
from __future__ import annotations

from hashlib import sha256
import json

import ezdxf
import pytest

from cad_skill_core.modeling3d.catia_review import _archive, _verify_sheet
from cad_skill_core.revision.common import sha256_file


def _frame(folder, defect):
    doc = ezdxf.new()
    doc.layers.add("DIM")
    doc.layers.add("TEXT")
    if defect == "nonprinting":
        doc.layers.get("TEXT").dxf.plot = 0
    if defect == "frozen":
        doc.layers.get("DIM").freeze()
    model = doc.modelspace()
    for i, text in enumerate(("主视图", "俯视图", "左视图", "仅画实体，另存2张独立平面片。仅供审图，禁止用于加工。")):
        if not (i == 3 and defect == "missing_note"):
            label = model.add_text(text, dxfattribs={"insert": (10, 10 + 5 * i), "layer": "TEXT"})
            if i == 3:
                if defect == "hidden_note":
                    label.dxf.invisible = 1
                if defect == "off_sheet":
                    label.dxf.insert = (450., 20.)
                if defect == "contradictory_note":
                    label.dxf.text += "已放行"
                if defect == "duplicate_note":
                    model.add_text(text, dxfattribs={"insert": (10, 30), "layer": "TEXT"})
    for i, (angle, p2) in enumerate([(0, (90., 0.)), (90, (0., 40.)), (0, (60., 0.))]):
        dim = model.add_linear_dim(base=(5, 10), angle=angle, p1=(0., 0.), p2=p2, text="<>",
                                   dxfattribs={"layer": "DIM"})
        dim["dimdec"] = 2
        dim["dimzin"] = 8
        dim.render()
        if i == 1 and defect == "value":
            dim.dimension.dxf.text = "400"
        if i == 1 and defect == "display":
            block = doc.blocks[dim.dimension.dxf.geometry]
            block.query("MTEXT")[0].dxf.text = "400"
        if i == 1 and defect == "hidden_reading":
            doc.blocks[dim.dimension.dxf.geometry].query("MTEXT")[0].dxf.invisible = 1
        if i == 1 and defect == "override":
            dim["dimlfac"] = 0.1
            dim.commit()
        if i == 1 and defect == "rotation":
            dim.dimension.dxf.angle = 0.
    path = folder / "solid-only.dxf"
    doc.saveas(path)
    audit_path = folder / "hlr_task" / "output" / "audit.json"
    audit_path.parent.mkdir(parents=True)
    audit = {"status": "partial", "summary": {"errors": int(defect == "audit_error")},
             "artifacts": [{"type": "dxf", "sha256": "x" if defect == "audit_drift" else sha256_file(path),
                            "size": path.stat().st_size, "path": "output/drawing.dxf"}]}
    audit_path.write_text(json.dumps(audit), encoding="utf8")
    bounds = [0., 0., 0., 90., 60., 40.]
    sheet = {"source_import": {"source_sha256": "a" * 64}, "status": "partial",
             "audit_path": str(audit_path), "scale": "1:2" if defect == "wrong_ratio" else "1:1", "sheet_size": "A3",
             "dxf_path": str(path), "section_mode": "none", "views": ["front", "top", "left"],
             "dimension_metadata": {"status": "solid_envelope_only", "dimension_count": 3,
                                    "envelope": {"step_bounds_status": "corroborated", "step_bounds_mm": bounds}}}
    if defect == "scale":
        bounds = [0., 0., 0., 180., 120., 80.]
    if defect == "source":
        sheet["source_import"]["source_sha256"] = "b" * 64
    if defect == "envelope":
        sheet["dimension_metadata"]["envelope"]["step_bounds_status"] = "mesh_mismatch"
    return path, sheet, bounds


@pytest.mark.parametrize("defect", [None, "missing_note", "value", "display", "rotation", "scale", "source", "envelope",
                                     "hidden_note", "off_sheet", "contradictory_note", "nonprinting", "frozen",
                                     "duplicate_note", "override", "hidden_reading", "audit_drift", "audit_error",
                                     "wrong_ratio"])
def test_mixed_review_checks_the_actual_sheet(tmp_path, defect):
    path, sheet, bounds = _frame(tmp_path, defect)
    if defect is None:
        target, digest = _verify_sheet(sheet, tmp_path, "a" * 64, 2, bounds)
        assert target == path and digest == sha256_file(path)
    else:
        with pytest.raises(ValueError):
            _verify_sheet(sheet, tmp_path, "a" * 64, 2, bounds)


def test_mutation_after_sheet_verification_prevents_publication(tmp_path):
    dxf = tmp_path / "solid-only.dxf"
    dxf.write_bytes(b"different DXF")
    report = {"files": {dxf.name: {"sha256": sha256(b"original").hexdigest(), "bytes": 8}}}
    with pytest.raises(ValueError, match="发生变化"):
        _archive(tmp_path / "staging.zip", {dxf.name: dxf}, report)
    assert dxf.read_bytes() == b"different DXF"
