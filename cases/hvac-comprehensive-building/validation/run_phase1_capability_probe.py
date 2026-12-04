"""Empirical Phase 1 capability verification script for cad-operations-skill.

Executes real API calls against cad_skill_core to verify each of the 15 capability
areas required by the HVAC Comprehensive Building benchmark, rather than relying on
README claims or function names.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any

import docx
import ezdxf
from PIL import Image

from cad_skill_core.cad_drivers.native_ops import (
    convert_dwg_to_dxf_verified,
    convert_dxf_to_dwg_verified,
    probe_dwg_converter_status,
)
from cad_skill_core.civil.symbols import (
    ViewBox,
    add_arch_dim,
    add_civil_text,
    draw_axis_bubble,
    draw_elevation_marker,
    draw_slope_arrow,
    export_civil_a3_print_pdf_png,
    setup_civil_dxf_document,
)
from cad_skill_core.documents.extract import UnsupportedSourceError, extract_sources
from cad_skill_core.fonts import build_auto_style_font_map_for_doc, discover_fonts
from cad_skill_core.inspection.legacy_audit import audit_legacy_dxf, clean_legacy_dxf
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
from cad_skill_core.rendering.preview import render_preview


def run_probes(out_json: Path) -> dict[str, Any]:
    results: dict[str, Any] = {}

    with tempfile.TemporaryDirectory(prefix="hvac-phase1-probe-") as tmp:
        tmp_dir = Path(tmp)

        # 1 & 2. DOC / DOCX parsing, complex tables (merged cells), formulas, embedded images
        docx_path = tmp_dir / "sample_calc.docx"
        doc = docx.Document()
        doc.add_heading("供暖工程计算测试", level=1)
        doc.add_paragraph("供水温度 75℃，回水温度 50℃，管径 DN32，坡度 i=0.003。")
        tbl = doc.add_table(rows=3, cols=3)
        tbl.cell(0, 0).text = "楼层"
        tbl.cell(0, 1).text = "房间编号"
        tbl.cell(0, 2).text = "热负荷(W)"
        # Vertical merge row 1..2 col 0
        tbl.cell(1, 0).merge(tbl.cell(2, 0))
        tbl.cell(1, 0).text = "首层"
        tbl.cell(1, 1).text = "101"
        tbl.cell(1, 2).text = "1420"
        tbl.cell(2, 1).text = "102"
        tbl.cell(2, 2).text = "1680"
        img_path = tmp_dir / "schematic.png"
        Image.new("RGB", (64, 48), (240, 240, 255)).save(img_path)
        doc.add_picture(str(img_path))
        doc.save(docx_path)

        frags = extract_sources([docx_path])
        extracted_images_in_frags = [f for f in frags if "image" in f.media_type]

        # Test .doc handling in extract_sources and macOS textutil fallback
        fake_doc_path = tmp_dir / "sample_task.doc"
        textutil_bin = shutil.which("textutil")
        doc_direct_supported = False
        textutil_doc_roundtrip_ok = False
        if textutil_bin:
            txt_src = tmp_dir / "task_src.txt"
            txt_src.write_text("课程设计任务书：首层供暖平面图 1:100\n", encoding="utf-8")
            subprocess.run([textutil_bin, "-convert", "doc", str(txt_src), "-output", str(fake_doc_path)], check=True)
            try:
                extract_sources([fake_doc_path])
                doc_direct_supported = True
            except UnsupportedSourceError:
                doc_direct_supported = False
            conv_docx = tmp_dir / "task_converted.docx"
            rc = subprocess.run([textutil_bin, "-convert", "docx", str(fake_doc_path), "-output", str(conv_docx)], check=False).returncode
            if rc == 0 and conv_docx.is_file():
                conv_frags = extract_sources([conv_docx])
                textutil_doc_roundtrip_ok = any("1:100" in f.text for f in conv_frags)

        results["doc_docx_and_tables"] = {
            "docx_supported": len(frags) > 0,
            "docx_fragment_count": len(frags),
            "docx_table_rows_extracted": [f.text for f in frags if f.locator.startswith("table")],
            "docx_embedded_images_extracted_by_default": len(extracted_images_in_frags) > 0,
            "doc_direct_supported_in_extract_sources": doc_direct_supported,
            "macos_textutil_available": bool(textutil_bin),
            "macos_textutil_doc_to_docx_verified": textutil_doc_roundtrip_ok,
        }

        # 6, 7, 11, 13, 14, 15. Layers, blocks, linetypes, CJK & HVAC symbols, annotations, preview, PDF, QA
        dxf_doc, msp, meta = setup_civil_dxf_document(
            sheet_size="A3",
            title="首层供暖平面图（能力验证）",
            project="某综合楼供暖工程",
            drawing_no="暖施-01",
            organization="暖通工程测试组",
            scale_label="1:100",
        )
        # Add HVAC specific layers & linetypes check
        if "DASHED" not in dxf_doc.linetypes:
            dxf_doc.linetypes.add("DASHED", pattern=[0.6, 0.4, -0.2])
        dxf_doc.layers.add("HVAC-PIPE-SUPP", color=1, linetype="CONTINUOUS", lineweight=50)
        dxf_doc.layers.add("HVAC-PIPE-RETN", color=5, linetype="DASHED", lineweight=50)
        dxf_doc.layers.add("HVAC-RADIATOR", color=3, linetype="CONTINUOUS", lineweight=30)

        vb = ViewBox("plan", origin_x=40.0, origin_y=60.0, scale_denom=100.0, real_unit="mm")
        vb.register(dxf_doc, msp)
        # Set dimlfac=100 on CIVIL_ARCH for 1:100 ViewBox so native dimensions measure true mm
        dxf_doc.dimstyles.get("CIVIL_ARCH").dxf.dimlfac = 100.0
        draw_axis_bubble(msp, 60.0, 45.0, "1", stem_to_y=220.0)
        draw_axis_bubble(msp, 120.0, 45.0, "2", stem_to_y=220.0)
        add_arch_dim(msp, (60.0, 52.0), (120.0, 52.0), (60.0, 58.0), "6000")
        msp.add_line((65.0, 140.0), (180.0, 140.0), dxfattribs={"layer": "HVAC-PIPE-SUPP"})
        msp.add_line((65.0, 134.0), (180.0, 134.0), dxfattribs={"layer": "HVAC-PIPE-RETN"})
        draw_slope_arrow(msp, 110.0, 144.0, slope_text="i=0.003", direction="right")
        draw_elevation_marker(msp, 165.0, 140.0, 3.100)
        # Test Chinese + engineering special chars: ⌀, Φ, ℃, ±, ², ³, DN, L1~L16
        special_text = "供水75℃/回水50℃ 管径DN32(⌀38×3.5) 散热器M132-18片 标高±0.000 面积3927.6m² 流量5.2m³/h 立管L1～L16"
        add_civil_text(msp, special_text, 60.0, 240.0, height=2.8, align="LEFT")

        test_dxf = tmp_dir / "hvac_probe.dxf"
        dxf_doc.saveas(test_dxf)

        mac_font_roots = [
            p for p in (Path("/System/Library/Fonts"), Path("/System/Library/Fonts/Supplemental"), Path("/Library/Fonts"))
            if p.is_dir()
        ]
        font_inv = discover_fonts(mac_font_roots)
        ttc_faces = [f.name for f in font_inv.fonts if f.format == "ttc"]
        ttf_faces = [f.name for f in font_inv.fonts if f.format in {"ttf", "otf"}]
        auto_font_map = build_auto_style_font_map_for_doc(ezdxf.readfile(test_dxf))
        pdf_out = tmp_dir / "hvac_probe.pdf"
        png_out = tmp_dir / "hvac_probe.png"
        export_info = export_civil_a3_print_pdf_png(
            test_dxf,
            pdf_out,
            png_out,
            font_map=auto_font_map,
            dpi=150,
        )

        legacy_rep = audit_legacy_dxf(test_dxf)
        acc_rep = run_unified_acceptance(test_dxf, tier="light")

        # Test DWG converter status & roundtrip if ready
        dwg_status = probe_dwg_converter_status()
        dwg_roundtrip_res: dict[str, Any] = {"tested": False}
        if dwg_status.get("ready"):
            dwg_roundtrip_res = dict(
                convert_dxf_to_dwg_verified(test_dxf, tmp_dir / "dwg_out", output_stem="hvac_probe")
            )
            dwg_roundtrip_res["tested"] = True

        # Check architectural & HVAC domain modules existence
        core_root = Path(ezdxf.__file__).resolve()  # dummy anchor
        skill_src = Path(__file__).resolve().parents[3] / "runtime" / "cad-2d-skill" / "src" / "cad_skill_core"
        existing_subpackages = sorted(
            p.name for p in skill_src.iterdir() if p.is_dir() and not p.name.startswith("__")
        )

        results["fonts_and_rendering"] = {
            "discovered_font_faces": len(font_inv.fonts),
            "sample_ttc_faces": ttc_faces[:8],
            "sample_ttf_faces": ttf_faces[:8],
            "auto_style_font_map": auto_font_map,
            "pdf_generated": pdf_out.is_file() and pdf_out.stat().st_size > 1000,
            "pdf_size_bytes": pdf_out.stat().st_size if pdf_out.is_file() else 0,
            "png_generated": png_out.is_file() and png_out.stat().st_size > 1000,
            "png_size_bytes": png_out.stat().st_size if png_out.is_file() else 0,
            "font_glyph_evidence": export_info.get("font_evidence"),
        }
        results["dwg_driver"] = {
            "probe_status": dwg_status,
            "roundtrip": dwg_roundtrip_res,
        }
        results["audit_and_acceptance"] = {
            "legacy_audit_status": legacy_rep.status,
            "legacy_audit_score": legacy_rep.health_score,
            "legacy_audit_issue_count": len(legacy_rep.issues),
            "unified_acceptance_status": acc_rep.get("overall_status"),
        }
        results["core_subpackages"] = existing_subpackages
        results["has_hvac_module"] = "hvac" in existing_subpackages
        results["has_arch_recognition_module"] = "architecture" in existing_subpackages or "building" in existing_subpackages

    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    return results


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("phase1_probe_results.json")
    res = run_probes(target)
    print(json.dumps(res, ensure_ascii=False, indent=2))
