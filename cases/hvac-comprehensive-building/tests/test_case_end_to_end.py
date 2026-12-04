"""End-to-end engineering, geometric, and deliverable verification tests for `hvac-comprehensive-building`."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import ezdxf
from pypdf import PdfReader
import pytest

from cad_skill_core.hvac import (
    HeatingNetworkModel,
    audit_hvac_drawing_set,
    audit_single_hvac_dxf,
    generate_hvac_axonometric_sheet,
    generate_hvac_notes_and_schedule_sheet,
    validate_heating_network_model,
)

CASE_DIR = Path(__file__).resolve().parents[1]

EXPECTED_INPUT_SHA256 = {
    "2某综合楼.dwg": "9be50d3f13ab46661437a8b218353b0131258b3b06938cf1453d7266bea9f17e",
    "1 任务书2026-2024级.doc": "ab09b5c32fad7a553b6a1d6965b9cdea9487b50e8db536410e9d6875dd252c6d",
    "供热工程课程设计计算说明书-某综合楼供暖工程.docx": "c5d164d9ba4e65e65868e519a07497d642ef24d0b96d8310a44f92dcd22f40ef",
}

EXPECTED_SHEETS = [
    ("plan_1f", "暖施-01_首层供暖平面图"),
    ("plan_2_4f", "暖施-02_二至四层供暖平面图"),
    ("plan_5f", "暖施-03_五层供暖平面图"),
    ("axonometric", "暖施-04_供暖系统轴测图"),
    ("notes_schedule", "暖施-05_设计说明及设备材料表"),
]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_original_input_files_untouched_and_hash_verified() -> None:
    input_dir = CASE_DIR / "input"
    if not input_dir.is_dir():
        pytest.skip("cases/*/input is gitignored; original local input files are not present in clean clones")
    for fname, expected_hash in EXPECTED_INPUT_SHA256.items():
        fpath = input_dir / fname
        assert fpath.is_file(), f"Missing input file: {fpath}"
        assert _sha256(fpath) == expected_hash, f"Input file {fname} was modified!"


def test_structured_intermediate_models_and_discrepancies() -> None:
    b_model = json.loads((CASE_DIR / "intermediate/building_model/building_model.json").read_text(encoding="utf-8"))
    c_book = json.loads((CASE_DIR / "intermediate/extracted_data/calculation_book_structured.json").read_text(encoding="utf-8"))
    disc = json.loads((CASE_DIR / "validation/data_consistency_report.json").read_text(encoding="utf-8"))

    assert b_model["tianzheng_proxy_analysis"]["decoded_walls"] == 411
    assert b_model["tianzheng_proxy_analysis"]["decoded_openings"] == 263
    assert b_model["tianzheng_proxy_analysis"]["decoded_columns"] == 125
    assert b_model["tianzheng_proxy_analysis"]["decoded_stairs"] == 10
    assert set(b_model["floors"].keys()) == {"1F", "2F", "3F", "4F", "5F", "roof"}

    assert c_book["project_overview"]["outdoor_heating_temp_c"] == -3.4
    assert c_book["system_scheme"]["supply_temp_c"] == 75
    assert c_book["system_scheme"]["return_temp_c"] == 50
    assert c_book["radiator_selection"]["building_total_sections"] == 2049
    assert c_book["radiator_selection"]["building_total_groups"] == 155
    assert len(c_book["risers"]) == 16
    assert len(disc["discrepancies"]) == 5


def test_unified_heating_network_topology_and_conservation() -> None:
    model_path = CASE_DIR / "intermediate/network_model/heating_network_model.json"
    model = HeatingNetworkModel.load_json(model_path)
    topo = validate_heating_network_model(model)
    assert topo["valid"] is True, f"Topology errors: {topo['issues']}"
    assert topo["riser_count"] == 16
    assert topo["radiator_node_count"] == 95
    assert topo["total_radiator_groups"] == 155
    assert topo["total_radiator_sections"] == 2049

    # Verify floor-by-floor conservation: 441 + 389 + 389 + 389 + 441 == 2049
    by_floor = {fl: sum(r.total_sections for r in model.radiators if r.floor == fl) for fl in range(1, 6)}
    assert by_floor == {1: 441, 2: 389, 3: 389, 4: 389, 5: 441}


def test_all_five_sheets_dxf_dwg_pdf_png_and_zero_overlaps(tmp_path: Path) -> None:
    model = HeatingNetworkModel.load_json(CASE_DIR / "intermediate/network_model/heating_network_model.json")
    out_dxf_dir = CASE_DIR / "output/dxf"
    if not out_dxf_dir.is_dir():
        # Clean clone / CI without gitignored output/: synthesize standalone 16-riser axonometric & schedule sheets from model
        axon_dxf = tmp_path / "暖施-04_供暖系统轴测图.dxf"
        sched_dxf = tmp_path / "暖施-05_设计说明及设备材料表.dxf"
        axon_meta = generate_hvac_axonometric_sheet(model, axon_dxf)
        sched_meta = generate_hvac_notes_and_schedule_sheet(model, sched_dxf)
        assert axon_meta["risers_drawn"] == 16
        assert axon_meta["radiator_sections_drawn"] == 2049
        assert sched_meta["schedule_rows"] >= 10
        riser_ids = [r.riser_id for r in model.risers]
        rep_axon = audit_single_hvac_dxf(axon_dxf, expected_riser_ids=riser_ids)
        rep_sched = audit_single_hvac_dxf(sched_dxf, expected_riser_ids=riser_ids)
        assert rep_axon["passed"] is True and rep_axon["text_overlap_count"] == 0 and rep_axon["editable_text_count"] >= 90
        assert rep_sched["passed"] is True and rep_sched["text_overlap_count"] == 0 and rep_sched["editable_text_count"] >= 90
        return

    sheet_dxf_map: dict[str, Path] = {}

    for key, stem in EXPECTED_SHEETS:
        dxf_p = CASE_DIR / "output/dxf" / f"{stem}.dxf"
        dwg_p = CASE_DIR / "output/dwg" / f"{stem}.dwg"
        pdf_p = CASE_DIR / "output/pdf" / f"{stem}.pdf"
        png_col = CASE_DIR / "output/previews" / f"{stem}_color.png"
        png_bw = CASE_DIR / "output/previews" / f"{stem}_bw_print.png"

        assert dxf_p.is_file() and dxf_p.stat().st_size > 10_000
        assert dwg_p.is_file() and dwg_p.stat().st_size > 10_000
        assert dwg_p.read_bytes()[:6] in {b"AC1032", b"AC1027", b"AC1024", b"AC1018"}
        assert pdf_p.is_file() and len(PdfReader(str(pdf_p)).pages) == 1
        assert png_col.is_file() and png_col.stat().st_size > 20_000
        assert png_bw.is_file() and png_bw.stat().st_size > 20_000

        # Ensure DXF parses cleanly via ezdxf with editable TEXT entities and zero ACAD_PROXY_ENTITY
        doc = ezdxf.readfile(dxf_p)
        msp = doc.modelspace()
        assert sum(1 for e in msp if e.dxftype() == "ACAD_PROXY_ENTITY") == 0
        assert sum(1 for e in msp if e.dxftype() in {"TEXT", "MTEXT"}) >= 60
        sheet_dxf_map[key] = dxf_p

    merged_pdf = CASE_DIR / "output/pdf/某综合楼供暖工程施工图册_全套合并.pdf"
    assert merged_pdf.is_file()
    assert len(PdfReader(str(merged_pdf)).pages) == 5

    orig_dwg = CASE_DIR / "input/2某综合楼.dwg"
    audit_rep = audit_hvac_drawing_set(
        model,
        sheet_dxf_map,
        original_dwg_path=orig_dwg if orig_dwg.is_file() else None,
        expected_original_dwg_sha256=EXPECTED_INPUT_SHA256["2某综合楼.dwg"] if orig_dwg.is_file() else None,
    )
    assert audit_rep["overall_passed"] is True
    assert audit_rep["error_count"] == 0
    assert audit_rep["warning_count"] == 0
    for key, _ in EXPECTED_SHEETS:
        assert audit_rep["sheets"][key]["text_overlap_count"] == 0
        assert audit_rep["sheets"][key]["editable_text_count"] >= 90
