"""Integration checks for ambiguous redline labels and declared source diameters."""

from pathlib import Path

import ezdxf
from pypdf import PdfWriter
from pypdf.generic import NameObject, TextStringObject
import pytest

from cad_skill_core.revision.redline_pdf import (
    create_redline_pdf_from_dxf,
    extract_redline_markups_from_pdf,
    run_redline_pdf_to_closeout,
)


def _sheet(tmp_path: Path, *, dimlfac: float = 1.0) -> Path:
    doc = ezdxf.new("R2018")
    doc.units = 4
    doc.header["$DIMLFAC"] = dimlfac
    doc.layers.add("FRAME")
    msp = doc.modelspace()
    msp.add_lwpolyline(
        [(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "FRAME"}
    )
    for x in (60, 160):
        msp.add_circle((x, 150), 4)
    src = tmp_path / "source.dxf"
    doc.saveas(src)
    return src


def _diameters(path: str | Path) -> list[float]:
    return [2 * e.dxf.radius for e in ezdxf.readfile(path).modelspace().query("CIRCLE")]


@pytest.mark.parametrize("visual", ["不要改为 Ø18", "改为 Ø18.5", "改为 Ø20"])
def test_conflicting_visual_and_native_labels_hold_only_that_edit(tmp_path: Path, visual: str) -> None:
    src = _sheet(tmp_path)
    pdf = tmp_path / "review.pdf"
    create_redline_pdf_from_dxf(src, pdf, [
        {"bounds_cad": [50, 140, 70, 160], "text": visual},
        {"bounds_cad": [150, 140, 170, 160], "text": "改为 Ø12"},
    ])
    # A reviewer edited only the annotation, leaving the previous text in the page stream.
    writer = PdfWriter(clone_from=str(pdf))
    writer.pages[0]["/Annots"][1].get_object()[NameObject("/Contents")] = TextStringObject("改为 Ø18")
    hybrid = tmp_path / "hybrid.pdf"
    writer.write(hybrid)

    markups = extract_redline_markups_from_pdf(hybrid)["markups"]
    assert len(markups) == 3
    assert sum(bool(m.get("conflicting_markup")) for m in markups) == 2
    result = run_redline_pdf_to_closeout(src, hybrid, tmp_path / "out")
    assert result["status"] == "pending_confirmation"
    assert result["executed_count"] == 1
    reasons = [r["reason"] for r in result["execution_records"] if not r["executed"]]
    assert reasons == ["conflicting_markup_text"] * 2
    assert _diameters(result["revised_dxf"]) == [8, 12]
    assert _diameters(src) == [8, 8]


@pytest.mark.parametrize("first", ["不要改为 Ø12", "改为 Ø18"])
def test_two_native_instructions_on_one_box_hold_both_edits(tmp_path: Path, first: str) -> None:
    src = _sheet(tmp_path)
    pdf = tmp_path / "review.pdf"
    create_redline_pdf_from_dxf(src, pdf, [
        {"bounds_cad": [50, 140, 70, 160], "text": first},
        {"bounds_cad": [50, 140, 70, 160], "text": "改为 Ø12"},
        {"bounds_cad": [150, 140, 170, 160], "text": "改为 Ø14"},
    ])
    result = run_redline_pdf_to_closeout(src, pdf, tmp_path / "out")
    assert result["status"] == "pending_confirmation"
    assert result["executed_count"] == 1
    assert [r.get("reason") for r in result["execution_records"][:2]] == ["conflicting_markup_text"] * 2
    assert _diameters(result["revised_dxf"]) == [8, 14]


def test_equivalent_native_and_visual_labels_execute_once(tmp_path: Path) -> None:
    src = _sheet(tmp_path)
    pdf = tmp_path / "review.pdf"
    create_redline_pdf_from_dxf(src, pdf, [
        {"bounds_cad": [50, 140, 70, 160], "text": "改为 Ø12"},
        {"bounds_cad": [50, 140, 70, 160], "text": "改成 Φ12"},
    ])
    result = run_redline_pdf_to_closeout(src, pdf, tmp_path / "out")
    assert result["status"] == "checks_passed"
    assert result["total_pdf_markup_count"] == result["executed_count"] == 1
    assert _diameters(result["revised_dxf"]) == [12, 8]


@pytest.mark.parametrize("text", [
    "将Ø12孔改为Ø18", "原孔径12改为18", "Ø12通孔扩至Ø18", "Ø18孔统一改为Ø12", "Ø18孔请务必改为Ø12",
])
def test_old_diameter_mismatch_never_selects_a_smaller_hole(tmp_path: Path, text: str) -> None:
    src = _sheet(tmp_path)
    pdf = tmp_path / "review.pdf"
    create_redline_pdf_from_dxf(src, pdf, [{"bounds_cad": [50, 140, 70, 160], "text": text}])
    result = run_redline_pdf_to_closeout(src, pdf, tmp_path / "out")
    assert result["status"] == "pending_confirmation"
    assert result["execution_records"][0]["reason"] == "target_entity_source_spec_mismatch"
    assert result["executed_count"] == 0
    assert _diameters(result["revised_dxf"]) == [8, 8]


@pytest.mark.parametrize("text", ["Ø16改为Ø18", "Ø16孔统一改为Ø18"])
def test_matching_old_diameter_respects_drawing_scale(tmp_path: Path, text: str) -> None:
    src = _sheet(tmp_path, dimlfac=2.0)
    pdf = tmp_path / "review.pdf"
    create_redline_pdf_from_dxf(src, pdf, [{"bounds_cad": [50, 140, 70, 160], "text": text}])
    result = run_redline_pdf_to_closeout(src, pdf, tmp_path / "out")
    assert result["status"] == "checks_passed"
    assert _diameters(result["revised_dxf"]) == [9, 8]


def test_second_page_cannot_reuse_a_stale_source_diameter(tmp_path: Path) -> None:
    src = _sheet(tmp_path)
    writer = PdfWriter()
    for index, text in enumerate(("Ø8改为Ø12", "将Ø8孔改为Ø18")):
        page = tmp_path / f"page-{index}.pdf"
        create_redline_pdf_from_dxf(src, page, [{"bounds_cad": [50, 140, 70, 160], "text": text}])
        writer.append(page)
    pdf = tmp_path / "review.pdf"
    writer.write(pdf)
    result = run_redline_pdf_to_closeout(src, pdf, tmp_path / "out")
    assert result["status"] == "pending_confirmation"
    assert result["executed_count"] == 1
    assert result["execution_records"][1]["reason"] == "target_changed_since_registration"
    assert _diameters(result["revised_dxf"]) == [12, 8]


@pytest.mark.parametrize("name", ["drawing.dxf", "working_baseline.dxf"])
def test_output_collision_is_refused_before_writing_the_baseline(tmp_path: Path, name: str) -> None:
    src = _sheet(tmp_path).rename(tmp_path / name)
    original = src.read_bytes()
    pdf = tmp_path / "review.pdf"
    create_redline_pdf_from_dxf(src, pdf, [{"bounds_cad": [50, 140, 70, 160], "text": "改为 Ø12"}])
    with pytest.raises(ValueError, match="overwrite an input file"):
        run_redline_pdf_to_closeout(src, pdf, tmp_path)
    assert src.read_bytes() == original
    assert not (tmp_path / "initial-comment-ledger.json").exists()


def test_reusing_an_intermediate_drawing_cannot_overwrite_it(tmp_path: Path) -> None:
    step_dir = tmp_path / "out" / "step_02_RL-02"
    step_dir.mkdir(parents=True)
    src = _sheet(tmp_path).rename(step_dir / "revised.dxf")
    original = src.read_bytes()
    pdf = tmp_path / "review.pdf"
    create_redline_pdf_from_dxf(src, pdf, [
        {"bounds_cad": [50, 140, 70, 160], "text": "改为 Ø12"},
        {"bounds_cad": [150, 140, 170, 160], "text": "改为 Ø14"},
    ])
    with pytest.raises(ValueError, match="contains an input file"):
        run_redline_pdf_to_closeout(src, pdf, tmp_path / "out")
    assert src.read_bytes() == original
    assert not (tmp_path / "out" / "step_01_RL-01").exists()
    assert not (tmp_path / "out" / "initial-comment-ledger.json").exists()
