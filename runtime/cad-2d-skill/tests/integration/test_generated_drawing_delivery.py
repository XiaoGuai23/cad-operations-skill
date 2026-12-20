"""Read back CAD deliverables and challenge the generated metadata with real edits."""

from pathlib import Path
import runpy

import ezdxf
import pytest

from cad_skill_core.civil.pavement import make_pavement_dxf
from cad_skill_core.documents.spec_compiler import compile_spec_from_files
from cad_skill_core.inspection.unified_acceptance import _cross_check_geometry_associations
from cad_skill_core.inspection.visual_gate import run_visual_containment_gate
from cad_skill_core.pipeline import PipelineOptions, run_task
from cad_skill_core.revision.post_verify import resolve_effective_dimlfac
from cad_skill_core.schema.io import save_spec

ROOT = Path(__file__).resolve().parents[4]


def test_mechanical_grid_fields_have_specific_roles_and_foreign_content_still_fails(tmp_path: Path):
    source = ROOT / "examples/project_brief.md"
    spec = compile_spec_from_files([source])
    (tmp_path / "input").mkdir()
    save_spec(spec, tmp_path / "input/drawing-spec.json")
    result = run_task(tmp_path, PipelineOptions(run_autocad=False))
    assert result.status in {"partial", "complete"}
    drawing = next(path for path in result.outputs if path.suffix.lower() == ".dxf")
    report = run_visual_containment_gate(drawing)
    assert report["passed"], report["violations"]
    doc = ezdxf.readfile(drawing)
    space = doc.modelspace()
    tags = {e.get_xdata("CAD_TITLEBLOCK")[0].value for e in space if e.has_xdata("CAD_TITLEBLOCK")}
    assert tags == {"TITLEBLOCK_GRID", "TITLEBLOCK_FIELD"}
    assert not any(e.has_xdata("CAD_TITLEBLOCK") for e in space.query("DIMENSION HATCH CIRCLE"))
    x, y, _, top = report["titleblock_zone_mm"]
    clash = space.add_line((x - 8, y + 6), (x + 20, y + 6), dxfattribs={"layer": "THIN"})
    note = space.add_text("图号", dxfattribs={"height": 3.5, "layer": "TEXT"})
    note.set_placement((x + 10, top - 1))
    edited = tmp_path / "intrusion.dxf"
    doc.saveas(edited)
    violations = run_visual_containment_gate(edited)["violations"]
    found = {h for item in violations if item["code"] == "TITLEBLOCK_INTRUSION" for h in item["handles"]}
    assert {clash.dxf.handle, note.dxf.handle} <= found


def _pavement(model: bool, spec: dict, tmp_path: Path) -> Path:
    if model:
        builder = runpy.run_path(str(ROOT / "scripts/generate_pavement_cad.py"))["make_drawing"]
        return builder(spec, tmp_path)
    return make_pavement_dxf(spec, tmp_path)


@pytest.mark.parametrize("model", [False, True], ids=["sheet", "model"])
@pytest.mark.parametrize("font", [None, "hztxt.shx"])
def test_pavement_exports_use_the_current_drawing_time(tmp_path, model, font):
    from cad_skill_core.drawing_time import drawing_time
    from cad_skill_core.drawing_time_io import read_times

    spec = {"layers": [{"name": "基层", "thickness": 150}]}
    if font:
        spec["font"] = font
    with drawing_time(created_at="2024-05-21 14:22:18+08:00", drawing_duration="00:23:45") as chosen:
        path = _pavement(model, spec, tmp_path)
    content = path.read_bytes()
    assert b"CREATED_BY_EZDXF" not in content and b"WRITTEN_BY_EZDXF" not in content
    assert read_times(path) == chosen
    assert not ezdxf.readfile(path).audit().has_errors


@pytest.mark.parametrize("model", [False, True], ids=["sheet", "model"])
@pytest.mark.parametrize("exaggeration", [1, 5, 12.5])
def test_pavement_dimension_scale_survives_reopen_and_wrong_cache_fails(
    tmp_path: Path, model: bool, exaggeration: float,
):
    spec = {
        "vertical_exaggeration": exaggeration,
        "width": 10.5, "units": "m",
        "layers": [
            {"name": "面层", "thickness": 4, "unit": "cm"},
            {"name": "基层", "thickness": 0.065},
            {"name": "垫层", "thickness": 21.5, "unit": "mm"},
        ],
    }
    path = _pavement(model, spec, tmp_path)
    doc = ezdxf.readfile(path)
    assert not doc.audit().has_errors and doc.units == ezdxf.units.MM
    space = doc.modelspace()
    dims = list(space.query("DIMENSION"))
    assert len(dims) == 4 and len(space.query("HATCH")) == 3
    assert len(space.query('LWPOLYLINE[layer=="PAVEMENT" | layer=="STRUCT"]')) == 3
    for dim, (thickness, displayed, suffix) in zip(
        dims[:-1], [(40, 4, "cm"), (65, 65, "mm"), (21.5, 21.5, "mm")], strict=True,
    ):
        assert dim.dxf.text == "<>" + suffix
        assert dim.get_measurement() == pytest.approx(thickness * exaggeration * (1 if model else 0.01))
        assert dim.get_measurement() * resolve_effective_dimlfac(doc, dim) == pytest.approx(displayed)
        labels = [e.plain_text() for e in dim.get_geometry_block().query("TEXT MTEXT")]
        assert labels == [f"{displayed:g}{suffix}"]
    width = dims[-1]
    assert "<>" in width.dxf.text
    assert width.get_measurement() * resolve_effective_dimlfac(doc, width) == pytest.approx(10500 if model else 10.5)
    # Check the regenerated numbers, not only the first cached anonymous blocks.
    for dim in dims:
        dim.render()
    assert [dim.get_geometry_block().query("MTEXT").first.plain_text() for dim in dims] == [
        "4cm", "65mm", "21.5mm", "路面宽度 10500mm" if model else "10.5m（示意）",
    ]
    assert not _cross_check_geometry_associations(doc, verify_mm_display=True)
    visual = run_visual_containment_gate(path)
    assert visual["passed"], visual["violations"]
    if model:
        outline = space.query('LWPOLYLINE[layer=="OUTLINE"]').first
        title = space.query('TEXT[layer=="TITLE"]').first
        assert title.dxf.insert.y + title.dxf.height < max(y for _, y in outline.get_points("xy"))
    bad_text = dims[0].get_geometry_block().query("MTEXT").first
    bad_text.text = "99cm"
    issues = _cross_check_geometry_associations(doc, verify_mm_display=True)
    assert any(i["code"] == "DIMENSION_TEXT_GEOMETRY_MISMATCH" and i["handle"] == dims[0].dxf.handle
               for i in issues)
    # Regenerate after an edit. A static string or transient DIMPOST would
    # leave the wrong number or lose the unit after the first save.
    dim = dims[0]
    dim.dxf.defpoint3 = dim.dxf.defpoint2 + (dim.dxf.defpoint3 - dim.dxf.defpoint2) * 2
    dim.render()
    assert [e.plain_text() for e in dim.get_geometry_block().query("MTEXT")] == ["8cm"]


@pytest.mark.parametrize("model", [False, True])
@pytest.mark.parametrize("invalid", [{"width_m": 0}, {"vertical_exaggeration": float("inf")},
                                     {"units": "inches"}, {"width": float("nan")}])
def test_bad_pavement_units_and_scales_are_rejected_before_save(tmp_path: Path, model: bool, invalid: dict):
    with pytest.raises(ValueError):
        _pavement(model, {"layers": [{"thickness": 40}], **invalid}, tmp_path)
    assert not list(tmp_path.glob("*.dxf"))
