"""Wave 4A-Part2 integration suite:
1. ISO 286-1 / ISO 286-2 rigorous lookup (`N9..N18` `ES=0`, odd `JS7..JS11` rounding,
   small-diameter / ultra-precise forbidden zones, and `(500, 3150]` mm heavy-machinery steps);
2. `audit_fit_and_gdt_on_dxf` civil/site false-positive elimination & vector form-tolerance frames;
3. `audit_mechanical_dfm` polygon/circle wall-breach checks, `ELLIPSE` & non-uniform `INSERT` scaling,
   and concentric bolt counterbore exemption vs eccentric thin-wall detection;
4. `linear_dimension_decimals` end-to-end wiring to `DIMSTYLE.dxf.dimdec` & dimension labels;
5. AutoCAD CJK BigFont (`gbcbig.shx`, `hztxt.shx`, `chineset.shx`) pairing to `STYLE.dxf.bigfont`.
"""

from __future__ import annotations

from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.fonts.models import FontFace, FontInventory, FontPolicy, ResolvedFont, ResolvedFontRun
from cad_skill_core.fonts.resolve import resolve_font
from cad_skill_core.fonts.style_map import (
    build_auto_style_font_map_for_doc,
    is_cjk_bigfont_shx,
    normalize_shx_font_pair,
)
from cad_skill_core.geometry.dxf_writer import write_dxf
from cad_skill_core.inspection.tolerance_and_dfm import (
    audit_fit_and_gdt_on_dxf,
    audit_mechanical_dfm,
    solve_iso_fit,
    solve_single_zone_um,
)
from cad_skill_core.layout import apply_annotations, plan_layout
from cad_skill_core.schema.models import DrawingSpec
from cad_skill_core.standards.profile import load_standard
from cad_skill_core.web_assets import resolve_knowledge_dir


def _gb_standard():
    return load_standard(resolve_knowledge_dir() / "standards" / "gb-mechanical.yaml")


def _arial_font_map() -> dict[str, ResolvedFont]:
    return {
        role: ResolvedFont(
            primary="Arial",
            fallbacks=(),
            missing_characters=(),
            requires_render_verification=False,
            resolved_runs=(ResolvedFontRun(0, 1, "A", "latin", "Arial"),),
        )
        for role in ("TEXT", "DIM")
    }


def _simple_part_spec(*, linear_decimals: int | None = None) -> DrawingSpec:
    params: dict[str, object] = {}
    if linear_decimals is not None:
        params["linear_dimension_decimals"] = linear_decimals
    return DrawingSpec.model_validate(
        {
            "schema_version": "1.0",
            "project": {
                "name": "精密垫板",
                "drawing_number": "W4A-P2-01",
                "drawing_type": "part",
            },
            "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
            "sheet": {"size": "A3", "orientation": "landscape", "scale": "1:1", "title_block_language": "zh"},
            "requirements": {
                "material": {"text": "45钢", "source_id": "src"},
                "views": ["front"],
                "technical_notes": [{"text": "材料：45钢", "source_id": "src"}],
            },
            "geometry": {
                "parameters": params,
                "entities": [
                    {
                        "kind": "polyline",
                        "layer": "OUTLINE",
                        "vertices": [[0.0, 0.0], [50.0, 0.0], [50.0, 30.0], [0.0, 30.0]],
                        "closed": True,
                        "source_id": "src",
                    },
                    {
                        "kind": "circle",
                        "layer": "OUTLINE",
                        "center": [25.0, 15.0],
                        "radius": 6.0,
                        "source_id": "src",
                    },
                ],
                "view_entity_indices": {"front": [0, 1]},
            },
            "dimensions": [
                {
                    "kind": "linear",
                    "value": 50.0,
                    "source_id": "src",
                    "owner_view": "front",
                    "target_entity_index": 0,
                    "orientation": "horizontal",
                },
                {
                    "kind": "diameter",
                    "value": 12.0,
                    "source_id": "src",
                    "owner_view": "front",
                    "target_entity_index": 1,
                    "orientation": "diameter",
                },
            ],
            "provenance": [{"id": "src", "file": "brief.md", "locator": "line 1", "confidence": 1.0}],
        }
    )


# ===========================================================================
# 1. 【Round 3-#1】 ISO 286-1 / ISO 286-2 Rigorous Lookup & (500, 3150] mm
# ===========================================================================


def test_round3_1_iso286_n9_es0_js7_rounding_forbidden_zones_and_large_diameters() -> None:
    # 1. Hole N9..N18: ES = 0 when 3 < nominal_mm <= 500 mm; ES = -ei when nominal_mm <= 3 mm
    n9_40 = solve_single_zone_um(40.0, "N9")
    assert (n9_40["upper_um"], n9_40["lower_um"]) == (0.0, -62.0)
    assert (n9_40["upper_mm"], n9_40["lower_mm"]) == (0.0, -0.062)

    n10_100 = solve_single_zone_um(100.0, "N10")
    assert (n10_100["upper_um"], n10_100["lower_um"]) == (0.0, -140.0)

    # For D <= 3 mm, N9 uses standard ES = -ei = -4 um (NOT 0!)
    n9_small = solve_single_zone_um(2.5, "N9")
    assert (n9_small["upper_um"], n9_small["lower_um"]) == (-4.0, -29.0)

    # N7 (grade <= 8) at 40 mm uses ES = -17 + Delta(25-16=9) = -8 um
    n7_40 = solve_single_zone_um(40.0, "N7")
    assert (n7_40["upper_um"], n7_40["lower_um"]) == (-8.0, -33.0)

    # 2. Symmetric JS / js in IT7..IT11 rounds odd IT micrometres down to floor((IT - 1) / 2)
    js7_hole_40 = solve_single_zone_um(40.0, "JS7")  # IT7 = 25 um -> ±12 um
    js7_shaft_40 = solve_single_zone_um(40.0, "js7")
    assert (js7_hole_40["upper_um"], js7_hole_40["lower_um"]) == (12.0, -12.0)
    assert (js7_hole_40["upper_mm"], js7_hole_40["lower_mm"]) == (0.012, -0.012)
    assert (js7_shaft_40["upper_um"], js7_shaft_40["lower_um"]) == (12.0, -12.0)

    js8_40 = solve_single_zone_um(40.0, "JS8")  # IT8 = 39 um -> ±19 um
    assert (js8_40["upper_um"], js8_40["lower_um"]) == (19.0, -19.0)

    # Even IT in IT7..IT11 and IT <= 6 keep exact 0.5 * IT
    js7_60 = solve_single_zone_um(60.0, "JS7")  # IT7 = 30 um -> ±15 um
    assert (js7_60["upper_um"], js7_60["lower_um"]) == (15.0, -15.0)
    js5_10 = solve_single_zone_um(10.0, "js5")  # IT5 = 6 um -> ±3 um
    assert (js5_10["upper_um"], js5_10["lower_um"]) == (3.0, -3.0)
    js6_30 = solve_single_zone_um(30.0, "JS6")  # IT6 = 13 um -> ±6.5 um
    assert (js6_30["upper_um"], js6_30["lower_um"]) == (6.5, -6.5)
    js3_6 = solve_single_zone_um(6.0, "js3")  # IT3 = 2.5 um -> ±1.25 um
    assert (js3_6["upper_um"], js3_6["lower_um"]) == (1.25, -1.25)

    # 3. Undefined ISO 286-2 small-diameter & ultra-precise interference zones raise ValueError
    for bad_nom, bad_zone in (
        (10.0, "t6"),
        (24.0, "T7"),
        (14.0, "v6"),
        (12.0, "V7"),
        (18.0, "y6"),
        (15.0, "Y7"),
        (40.0, "P01"),
        (40.0, "P5"),
        (40.0, "p01"),
        (40.0, "p5"),
        (40.0, "r2"),
        (40.0, "T4"),
    ):
        with pytest.raises(ValueError):
            solve_single_zone_um(bad_nom, bad_zone)

    # 4. Large nominal diameters (500, 3150] mm (heavy machinery / wind turbine / hydro flange)
    h7_630 = solve_single_zone_um(630.0, "H7")
    assert (h7_630["upper_um"], h7_630["lower_um"]) == (70.0, 0.0)
    assert (h7_630["upper_mm"], h7_630["lower_mm"]) == (0.07, 0.0)

    fit_800 = solve_iso_fit(callout="⌀800 H7/g6")
    assert fit_800["fit_type"] == "clearance"
    assert (fit_800["hole"]["upper_um"], fit_800["hole"]["lower_um"]) == (80.0, 0.0)
    assert (fit_800["shaft"]["upper_um"], fit_800["shaft"]["lower_um"]) == (-24.0, -74.0)
    assert fit_800["max_clearance_mm"] == pytest.approx(0.154)
    assert fit_800["min_clearance_mm"] == pytest.approx(0.024)

    # Verify K, M, N rules above 500 mm (Delta = 0, K -> ES = 0, M -> ES = -ei, N -> ES = -ei)
    assert (solve_single_zone_um(600.0, "K7")["upper_um"], solve_single_zone_um(600.0, "K7")["lower_um"]) == (0.0, -70.0)
    assert (solve_single_zone_um(600.0, "k6")["upper_um"], solve_single_zone_um(600.0, "k6")["lower_um"]) == (44.0, 0.0)
    assert (solve_single_zone_um(600.0, "M7")["upper_um"], solve_single_zone_um(600.0, "M7")["lower_um"]) == (-26.0, -96.0)
    assert (solve_single_zone_um(600.0, "N9")["upper_um"], solve_single_zone_um(600.0, "N9")["lower_um"]) == (-44.0, -219.0)

    # Fine steps above 500 mm for r, s, t, u and upper bound 3150 mm
    assert solve_single_zone_um(550.0, "r6")["lower_um"] == pytest.approx(150.0)
    assert solve_single_zone_um(600.0, "r6")["lower_um"] == pytest.approx(155.0)
    assert (solve_single_zone_um(3150.0, "H8")["upper_um"], solve_single_zone_um(3150.0, "H8")["lower_um"]) == (330.0, 0.0)

    # Reject IT < 6 or > 3150 mm
    with pytest.raises(ValueError):
        solve_single_zone_um(630.0, "H5")
    with pytest.raises(ValueError):
        solve_single_zone_um(3200.0, "H7")


# ===========================================================================
# 2. 【Round 3-#2】 Civil/Architectural False-Positive Guard & Vector Form GD&T
# ===========================================================================


def test_round3_2_civil_text_zero_false_positives_and_vector_form_gdt_frames(tmp_path: Path) -> None:
    civil_dxf = tmp_path / "civil_and_form_gdt.dxf"
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 4
    for lay in ("OUTLINE", "DIM", "TEXT"):
        doc.layers.add(lay)
    msp = doc.modelspace()

    # Civil / WWTP / architectural texts that MUST NOT be misidentified as ISO 286 tolerance zones
    for idx, txt in enumerate(
        (
            "建筑面积 650m2",
            "池容 800m3",
            "比例 1:1000 A0",
            "图幅 A1",
            "C30",
            "池壁厚 300 C30 抗渗等级 P8",
            "设计规模 1200m³/d，占地面积 450m²",
        )
    ):
        msp.add_text(txt, dxfattribs={"layer": "TEXT", "insert": (20.0, 220.0 - idx * 10.0), "height": 3.5})

    # Unicode form & profile GD&T frames (legally require NO datum per GB/T 1182 / ISO 1101)
    for idx, ftxt in enumerate(
        (
            "[▱|0.02]",
            "[⏥|0.015]",
            "[○|0.01]",
            "[◯|0.008]",
            "[⌭|0.012]",
            "[—|0.02]",
            "[⏤|0.015]",
            "[⌒|0.05]",
            "[⌓|0.05]",
        )
    ):
        msp.add_text(ftxt, dxfattribs={"layer": "DIM", "insert": (160.0, 220.0 - idx * 10.0), "height": 3.5})

    doc.saveas(civil_dxf)
    res = audit_fit_and_gdt_on_dxf(civil_dxf)
    assert res["status"] == "passed", res
    assert res["issues"] == []
    assert res["fit_callouts"] == []
    assert len(res["gdt_frames"]) == 9

    # Also test vector-drawn GD&T feature-control frames emitted by `apply_annotations` (`_emit_gdt_frame`)
    spec_dict = _simple_part_spec().model_dump(mode="python")
    spec_dict["gdt_frames"] = [
        {
            "symbol": "flatness",
            "tolerance": "0.02",
            "datum_refs": [],
            "source_id": "src",
            "owner_view": "front",
            "placement": "above-label",
        }
    ]
    spec = DrawingSpec.model_validate(spec_dict)
    std = _gb_standard()
    vec_src = write_dxf(spec, std, _arial_font_map(), tmp_path / "vector_form_src.dxf").path
    vec_doc = ezdxf.readfile(vec_src)
    apply_annotations(vec_doc, plan_layout(spec, std), spec, std, _arial_font_map())

    # Add manual vector roundness (`CIRCLE` in cell 0) & straightness (`LINE` in cell 0) frames without datum
    msp_v = vec_doc.modelspace()
    msp_v.add_lwpolyline([(30.0, 250.0), (50.0, 250.0), (50.0, 256.0), (30.0, 256.0)], close=True, dxfattribs={"layer": "DIM"})
    msp_v.add_line((36.0, 250.0), (36.0, 256.0), dxfattribs={"layer": "DIM"})
    msp_v.add_circle((33.0, 253.0), 1.6, dxfattribs={"layer": "DIM"})
    msp_v.add_text("0.01", dxfattribs={"layer": "TEXT", "insert": (39.0, 252.0), "height": 2.8})

    msp_v.add_lwpolyline([(60.0, 250.0), (80.0, 250.0), (80.0, 256.0), (60.0, 256.0)], close=True, dxfattribs={"layer": "DIM"})
    msp_v.add_line((66.0, 250.0), (66.0, 256.0), dxfattribs={"layer": "DIM"})
    msp_v.add_line((61.2, 253.0), (64.8, 253.0), dxfattribs={"layer": "DIM"})
    msp_v.add_text("0.015", dxfattribs={"layer": "TEXT", "insert": (68.5, 252.0), "height": 2.8})

    vec_dxf = tmp_path / "vector_form_gdt.dxf"
    vec_doc.saveas(vec_dxf)

    vec_audit = audit_fit_and_gdt_on_dxf(vec_dxf)
    assert vec_audit["status"] == "passed", vec_audit
    assert vec_audit["issues"] == []
    chars = {f["characteristic"] for f in vec_audit["gdt_frames"]}
    assert {"flatness", "roundness", "straightness"} <= chars


# ===========================================================================
# 3. 【Round 3-#3】 DFM Breaches, ELLIPSE / Non-Uniform INSERT, & Counterbores
# ===========================================================================


def test_round3_3_dfm_wall_breach_ellipse_nonuniform_insert_and_counterbore_exemption(
    tmp_path: Path,
) -> None:
    # 1. Polygon boundary breach (`d_pt <= ri`) where a hole crosses straight plate edge
    poly_breach_dxf = tmp_path / "poly_breach.dxf"
    doc_pb = ezdxf.new("R2018")
    doc_pb.header["$INSUNITS"] = 4
    msp_pb = doc_pb.modelspace()
    msp_pb.add_lwpolyline([(0, 0), (100, 0), (100, 60), (0, 60)], close=True, dxfattribs={"layer": "OUTLINE"})
    msp_pb.add_circle((50.0, 4.0), 6.0, dxfattribs={"layer": "OUTLINE"})  # d_pt=4.0 < r=6.0 -> breach = -2.0 mm!
    doc_pb.saveas(poly_breach_dxf)

    res_pb = audit_mechanical_dfm(dxf_path=poly_breach_dxf, min_wall_thickness_mm=2.0)
    assert res_pb["status"] == "failed"
    assert any(i["code"] == "DFM_THIN_WALL_RISK" and i["wall_mm"] <= 0.0 for i in res_pb["issues"])

    # 2. Native ELLIPSE & non-uniformly scaled INSERT (`xscale != yscale`) thin-wall detection
    ell_dxf = tmp_path / "ellipse_and_nonuniform_insert.dxf"
    doc_el = ezdxf.new("R2018")
    doc_el.header["$INSUNITS"] = 4
    blk = doc_el.blocks.new("HOLE_UNIT")
    blk.add_circle((0.0, 0.0), 5.0, dxfattribs={"layer": "OUTLINE"})
    msp_el = doc_el.modelspace()
    msp_el.add_lwpolyline([(0, 0), (140, 0), (140, 80), (0, 80)], close=True, dxfattribs={"layer": "OUTLINE"})
    # Native ELLIPSE centered at (50, 40) with major_axis=(12, 0), ratio=0.5 (a=12, b=6)
    msp_el.add_ellipse(center=(50.0, 40.0, 0.0), major_axis=(12.0, 0.0, 0.0), ratio=0.5, dxfattribs={"layer": "OUTLINE"})
    # Non-uniform INSERT (`xscale=2.0, yscale=1.0`) turning r=5 circle into (a=10, b=5) ellipse at (73.2, 40):
    # net ligament along X between (50 + 12 = 62) and (73.2 - 10 = 63.2) is 1.2 mm < 2.0 mm!
    ins_el = msp_el.add_blockref("HOLE_UNIT", (73.2, 40.0), dxfattribs={"layer": "OUTLINE", "xscale": 2.0, "yscale": 1.0})
    doc_el.saveas(ell_dxf)

    res_el = audit_mechanical_dfm(dxf_path=ell_dxf, min_wall_thickness_mm=2.0)
    assert res_el["status"] == "failed"
    thin_el = [i for i in res_el["issues"] if i["code"] == "DFM_THIN_WALL_RISK"]
    assert thin_el
    assert any(abs(i["wall_mm"] - 1.2) < 0.15 and str(ins_el.dxf.handle).upper() in i["handles"] for i in thin_el)

    # 3. Concentric M10 counterbore (⌀11 r=5.5 + ⌀18 r=9.0, cdist=0 < 0.05 mm, radial step=3.5 mm)
    #    inside a cast plate with min_wall_thickness_mm=4.5 mm -> MUST NOT false-positive!
    cbore_ok_dxf = tmp_path / "m10_counterbore_ok.dxf"
    doc_cb = ezdxf.new("R2018")
    doc_cb.header["$INSUNITS"] = 4
    msp_cb = doc_cb.modelspace()
    msp_cb.add_lwpolyline([(0, 0), (120, 0), (120, 90), (0, 90)], close=True, dxfattribs={"layer": "OUTLINE"})
    msp_cb.add_circle((60.0, 45.0), 5.5, dxfattribs={"layer": "OUTLINE"})  # M10 through-hole ⌀11
    msp_cb.add_circle((60.0, 45.0), 9.0, dxfattribs={"layer": "OUTLINE"})  # M10 socket counterbore ⌀18
    doc_cb.saveas(cbore_ok_dxf)

    res_cb_ok = audit_mechanical_dfm(dxf_path=cbore_ok_dxf, min_wall_thickness_mm=4.5)
    assert res_cb_ok["status"] == "passed", res_cb_ok
    assert res_cb_ok["issues"] == []

    # 4. Eccentric thin wall (`cdist > 0.1 mm`) MUST 100% trigger DFM_THIN_WALL_RISK!
    ecc_bad_dxf = tmp_path / "eccentric_thin.dxf"
    doc_ec = ezdxf.new("R2018")
    doc_ec.header["$INSUNITS"] = 4
    msp_ec = doc_ec.modelspace()
    msp_ec.add_lwpolyline([(0, 0), (120, 0), (120, 90), (0, 90)], close=True, dxfattribs={"layer": "OUTLINE"})
    # Center offset = 2.2 mm (> 0.1 mm!), outer_r=9.0, inner_r=5.5 -> minimum wall = 9.0 - 2.2 - 5.5 = 1.3 mm < 2.0 mm!
    msp_ec.add_circle((60.0, 45.0), 9.0, dxfattribs={"layer": "OUTLINE"})
    msp_ec.add_circle((62.2, 45.0), 5.5, dxfattribs={"layer": "OUTLINE"})
    doc_ec.saveas(ecc_bad_dxf)

    res_ec = audit_mechanical_dfm(dxf_path=ecc_bad_dxf, min_wall_thickness_mm=2.0)
    assert res_ec["status"] == "failed"
    assert any(i["code"] == "DFM_THIN_WALL_RISK" and abs(i["wall_mm"] - 1.3) < 0.02 for i in res_ec["issues"])

    # 5. Outer circular flange breach (`cdist + inner_r >= outer_r`) & standalone hollow thin tube
    circ_breach_dxf = tmp_path / "circ_breach.dxf"
    doc_cbr = ezdxf.new("R2018")
    doc_cbr.header["$INSUNITS"] = 4
    msp_cbr = doc_cbr.modelspace()
    msp_cbr.add_circle((0.0, 0.0), 50.0, dxfattribs={"layer": "OUTLINE"})
    msp_cbr.add_circle((46.0, 0.0), 6.0, dxfattribs={"layer": "OUTLINE"})  # 46 + 6 = 52 > 50 -> breach = -2.0 mm!
    doc_cbr.saveas(circ_breach_dxf)
    res_cbr = audit_mechanical_dfm(dxf_path=circ_breach_dxf, min_wall_thickness_mm=2.0)
    assert res_cbr["status"] == "failed"
    assert any(i["code"] == "DFM_THIN_WALL_RISK" and i["wall_mm"] <= 0.0 for i in res_cbr["issues"])

    tube_dxf = tmp_path / "standalone_thin_tube.dxf"
    doc_tb = ezdxf.new("R2018")
    doc_tb.header["$INSUNITS"] = 4
    msp_tb = doc_tb.modelspace()
    msp_tb.add_circle((0.0, 0.0), 20.0, dxfattribs={"layer": "OUTLINE"})
    msp_tb.add_circle((0.0, 0.0), 19.0, dxfattribs={"layer": "OUTLINE"})
    doc_tb.saveas(tube_dxf)
    assert audit_mechanical_dfm(dxf_path=tube_dxf, min_wall_thickness_mm=2.0)["status"] == "failed"
    assert audit_mechanical_dfm(dxf_path=tube_dxf, min_wall_thickness_mm=2.0, ignore_concentric_steps=True)["status"] == "passed"


# ===========================================================================
# 4. 【Round 4 P1-#1】 `linear_dimension_decimals` -> `DIMSTYLE.dxf.dimdec`
# ===========================================================================


def test_round4_p1_1_linear_dimension_decimals_sets_dimstyle_dimdec_and_trailing_zeros(
    tmp_path: Path,
) -> None:
    std = _gb_standard()

    # 1. With `linear_dimension_decimals = 2`: `DIM.dxf.dimdec == 2`, `dimzin == 0`, label == "50.00"
    spec_dec2 = _simple_part_spec(linear_decimals=2)
    plan_dec2 = plan_layout(spec_dec2, std)
    assert plan_dec2.linear_dimension_decimals == 2

    src_dxf = write_dxf(spec_dec2, std, _arial_font_map(), tmp_path / "dec2_src.dxf").path
    doc_dec2 = ezdxf.readfile(src_dxf)
    final_dec2 = apply_annotations(doc_dec2, plan_dec2, spec_dec2, std, _arial_font_map())

    dimstyle_dec2 = doc_dec2.dimstyles.get("DIM")
    assert dimstyle_dec2.dxf.dimdec == 2
    assert dimstyle_dec2.dxf.dimzin == 0
    lin_ann = next(a for a in final_dec2.annotations if a.kind == "dimension" and a.dim_kind == "aligned")
    dia_ann = next(a for a in final_dec2.annotations if a.kind == "dimension" and a.dim_kind == "diameter")
    assert lin_ann.text == "50.00"
    assert dia_ann.text == "⌀12"

    # 2. Unset (`None`): preserves original compact label `"50"` and untouched default dimstyle behavior
    spec_default = _simple_part_spec(linear_decimals=None)
    plan_default = plan_layout(spec_default, std)
    assert plan_default.linear_dimension_decimals is None
    def_src = write_dxf(spec_default, std, _arial_font_map(), tmp_path / "def_src.dxf").path
    doc_default = ezdxf.readfile(def_src)
    final_default = apply_annotations(doc_default, plan_default, spec_default, std, _arial_font_map())
    lin_def = next(a for a in final_default.annotations if a.kind == "dimension" and a.dim_kind == "aligned")
    assert lin_def.text == "50"


# ===========================================================================
# 5. 【Round 4 P1-#10.2】 AutoCAD CJK SHX BigFont -> `STYLE.dxf.bigfont`
# ===========================================================================


def test_round4_p1_10_2_cjk_shx_bigfont_pairs_single_byte_shx_and_sets_bigfont(
    tmp_path: Path,
) -> None:
    assert is_cjk_bigfont_shx("gbcbig") is True
    assert is_cjk_bigfont_shx("hztxt.shx") is True
    assert is_cjk_bigfont_shx("chineset") is True
    assert is_cjk_bigfont_shx("gbenor.shx") is False
    assert normalize_shx_font_pair("gbcbig") == ("simplex.shx", "gbcbig.shx")
    assert normalize_shx_font_pair("gbcbig", candidate_fonts=("gbenor",)) == ("gbenor.shx", "gbcbig.shx")
    assert normalize_shx_font_pair("hztxt") == ("simplex.shx", "hztxt.shx")

    std = _gb_standard()
    spec = _simple_part_spec()
    view_only_dict = spec.model_dump(mode="python")
    view_only_dict["geometry"] = {"parameters": {"view_sizes_mm": {"front": [50.0, 30.0]}}, "entities": []}
    view_only_dict["dimensions"] = [{"kind": "linear", "value": 50.0, "source_id": "src"}]
    view_only_spec = DrawingSpec.model_validate(view_only_dict)

    # Case A: `gbcbig` alone on fresh doc -> `font == "simplex.shx"` + `bigfont == "gbcbig.shx"`
    gbcbig_only_map = {
        role: ResolvedFont(
            primary="gbcbig",
            fallbacks=(),
            missing_characters=(),
            requires_render_verification=True,
            resolved_runs=(ResolvedFontRun(0, 4, "精密垫板", "cjk", "gbcbig"),),
        )
        for role in ("TEXT", "DIM")
    }
    doc_a = ezdxf.new("R2018")
    apply_annotations(doc_a, plan_layout(view_only_spec, std), view_only_spec, std, gbcbig_only_map)
    for sname in ("normal", "title", "DIM"):
        st = doc_a.styles.get(sname)
        assert st.dxf.font == "simplex.shx"
        assert st.dxf.bigfont == "gbcbig.shx"

    # Case B: `resolve_font` with SHX `gbenor.shx` + `gbcbig.shx` through `write_dxf` -> `apply_annotations`
    inventory = FontInventory(
        (
            FontFace("gbenor", tmp_path / "gbenor.shx", "shx"),
            FontFace("gbcbig", tmp_path / "gbcbig.shx", "shx"),
        )
    )
    policy = FontPolicy.from_mapping({"cjk": ["gbcbig"], "latin": ["gbenor"], "engineering": ["gbenor"]})
    resolved_cjk_first = resolve_font("技术要求 M10 ⌀12", inventory, policy)
    resolved_latin_first = resolve_font("PRJ-01 技术要求", inventory, policy)
    paired_map = {"TEXT": resolved_cjk_first, "DIM": resolved_latin_first}

    src_shx = write_dxf(spec, std, paired_map, tmp_path / "shx_src.dxf").path
    doc_b = ezdxf.readfile(src_shx)
    apply_annotations(doc_b, plan_layout(spec, std), spec, std, paired_map)
    for sname in ("normal", "title", "DIM"):
        st_b = doc_b.styles.get(sname)
        assert st_b.dxf.font == "gbenor.shx"
        assert st_b.dxf.bigfont == "gbcbig.shx"

    # Re-applying / validating on a doc that already has the normalized `(gbenor.shx, gbcbig.shx)` style succeeds
    doc_pre = ezdxf.new("R2018")
    doc_pre.styles.add("normal", font="gbenor.shx", dxfattribs={"bigfont": "gbcbig.shx", "height": 3.5, "width": 1.0})
    apply_annotations(doc_pre, plan_layout(view_only_spec, std), view_only_spec, std, paired_map)
    assert doc_pre.styles.get("normal").dxf.font == "gbenor.shx"
    assert doc_pre.styles.get("normal").dxf.bigfont == "gbcbig.shx"

    # `build_auto_style_font_map_for_doc` maps `bigfont="gbcbig.shx"` styles cleanly
    auto_map = build_auto_style_font_map_for_doc(doc_b, shx_only=True)
    assert "normal" in auto_map

    # Conflicting pre-existing `STYLE` font or `DIMSTYLE.dimdec` is rejected atomically
    doc_conflict = ezdxf.new("R2018")
    doc_conflict.styles.add("normal", font="Courier New", dxfattribs={"height": 3.5, "width": 1.0})
    with pytest.raises(ValueError, match="normal"):
        apply_annotations(doc_conflict, plan_layout(view_only_spec, std), view_only_spec, std, paired_map)

    spec_dec3 = _simple_part_spec(linear_decimals=3)
    v3_dict = spec_dec3.model_dump(mode="python")
    v3_dict["geometry"] = {"parameters": {"view_sizes_mm": {"front": [50.0, 30.0]}, "linear_dimension_decimals": 3}, "entities": []}
    v3_dict["dimensions"] = [{"kind": "linear", "value": 50.0, "source_id": "src"}]
    v3_spec = DrawingSpec.model_validate(v3_dict)
    doc_dim_conflict = ezdxf.new("R2018")
    doc_dim_conflict.dimstyles.add(
        "DIM",
        dxfattribs={"dimtxsty": "DIM", "dimtxt": 3.5, "dimgap": 5.0, "dimasz": 3.5, "dimtad": 0, "dimdec": 0},
    )
    with pytest.raises(ValueError, match="dimdec"):
        apply_annotations(doc_dim_conflict, plan_layout(v3_spec, std), v3_spec, std, _arial_font_map())
