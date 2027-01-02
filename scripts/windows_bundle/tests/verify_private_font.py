"""Exercise the actual packaged font using both PDF renderers and DWG readback.

Run only on a disposable installation/test profile. No Windows font is
installed or modified by this check.
"""
from __future__ import annotations

import argparse
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory


def exercise(folder: Path, *, require_dwg: bool) -> None:
    import ezdxf
    from pypdf import PdfReader

    from cad_skill_core.cad_drivers import vector_pdf_delivery as plots
    from cad_skill_core.cad_drivers.delivery_evidence import compare_pdf_pages_independent
    from cad_skill_core.fonts import bundled_font, style_map
    from cad_skill_core.fonts.models import FontInventory, load_font_policy
    from cad_skill_core.fonts.resolve import resolve_font

    path = bundled_font.bundled_font_path()
    assert path is not None, "Missing or altered packaged font"
    inventory = bundled_font.with_bundled_fallback(FontInventory(()))
    assert resolve_font("中文⌀20", inventory, load_font_policy()).primary_path == path

    # This dedicated process simulates a fresh OS with no usable system fonts.
    # Keep all actual rendering, geometry and comparison logic active.
    style_map.trusted_font_roots = lambda: ()
    plots._SYSTEM_CJK_TTF_CANDIDATES = ((str(folder / "not-installed.ttf"), None),)
    plots._scan_system_cjk_font_candidates = lambda: ([], [])
    _, selected, ft = plots._resolve_cjk_mpl_font_and_ft2()
    assert Path(selected) == path
    assert all(ft.get_char_index(ord(c)) for c in "中文⌀Ø∅Φ")

    doc = ezdxf.new("R2018")
    doc.units = 4
    doc.styles.new("DIM", dxfattribs={"font": path.name})
    doc.dimstyles.new("ENG", dxfattribs={"dimtxsty": "DIM", "dimtxt": 3})
    model = doc.modelspace()
    model.add_lwpolyline([(0, 0), (100, 0), (100, 60), (0, 60)], close=True)
    model.add_circle((50, 30), 10)
    model.add_diameter_dim(center=(50, 30), radius=10, angle=45,
                           dimstyle="ENG", text="⌀20").render()
    model.add_text("中文 ⌀20 Ø ∅ Φ", dxfattribs={"insert": (10, 50), "height": 3, "style": "DIM"})
    source = folder / "plate.dxf"
    doc.saveas(source)
    original = sha256(source.read_bytes()).hexdigest()
    primary, independent = folder / "primary.pdf", folder / "independent.pdf"
    report = plots.export_dxf_vector_pdf_with_ctb(source, primary)
    replot = plots._export_dxf_matplotlib_pdf(source, independent, layout_names=["Model"])
    assert report["page_count"] == replot["page_count"] == 1
    assert "⌀20" in PdfReader(primary).pages[0].extract_text()
    assert any(row["style"] == "DIM" and row["selected"] == path.name
               for row in replot["outline_font_replacements"])
    compared = compare_pdf_pages_independent(primary, independent,
                                              expected_page_count=1, cross_engine=True)
    assert compared["status"] == "passed", compared
    raster = compared.get("raster_engine_used") is True
    if require_dwg:
        # The complete Windows payload ships PDFium. A structure-only
        # comparison is insufficient for this installation check.
        assert raster, compared
    print("PASS private font: actual native diameter, searchable primary PDF, independent outlines",
          "and raster comparison" if raster else "(raster engine unavailable)")
    if require_dwg:
        evidence = plots.run_opensource_vector_delivery_verification(source, folder / "delivery")
        assert evidence["status"] == "passed", {
            "status": evidence["status"],
            "checks": evidence["checks"],
        }
        assert all(check["status"] == "passed" for check in evidence["checks"].values())
        print("PASS private font: real offline DWG conversion, reopen and all verification checks")
    assert sha256(source.read_bytes()).hexdigest() == original, "Source DXF changed"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-dwg", action="store_true")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="cad-font-check-") as temporary:
        exercise(Path(temporary), require_dwg=args.require_dwg)
