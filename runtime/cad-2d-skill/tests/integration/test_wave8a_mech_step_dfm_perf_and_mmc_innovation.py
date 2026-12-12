r"""Wave 8A integration regression, performance benchmark, and innovation suite:
- R9-P0-7: `FACETED_BREP_SHAPE_REPRESENTATION` unshadowed in `read_assembly_step_parts`;
- R9-P0-8 + R9-P1-1: Curved `ARC`/`ELLIPSE` wall breach detection and all 5 surviving `G4-B5`
  thin-wall topologies (concave L-plate, loose `LINE` T-junction crease, `0.05mm` jitter,
  `close=False` coincident `LWPOLYLINE`, and open `LWPOLYLINE`);
- R9-P1-2: Case-insensitive/stacked `_MTEXT_FGDT_RE`, `%%v` datum split, Unicode minus `\u2212`,
  section/auxiliary view scale anti-hijack, and `NaN`/`Inf` rejection in `analyze_tolerance_stackup_1d`;
- R9-P1-3: UTF-8 & `\X2\...\X0\` Chinese STEP part names, AP214 `SRRWT (child, parent)` order,
  per-instance `Bolt_1`/`Bolt_2` retention, multi-level `MAPPED_ITEM`, and mixed faceted+analytic STEP;
- R9-P1-4 + R9-P2-2: Inverted-normal / open / 100%-embedded 3D collision detection, negative NL
  dimension rejection, and `bom_and_balloons_synced_ok` diagnostic key fix;
- R9-P1-5: `"底板 160×100×20"` triple parsing, hyphenated `counter-bore` guard, and `"内径 50x8"`
  non-ISO zone rejection;
- R9-P1-6: Single-token & alias AutoCAD `.scr` plot layout injection blocking and position-aware
  script validation;
- R9-P1-7: Enterprise Pack circular font audit guard, OFF layer / deleted countersign / tampered TB
  detection, `5mm` narrow-margin `apply` vs `audit` parity, and `normalize_shx_font_pair` + `shx_only`;
- Opt-O2 / Opt-O6 / Opt-O8 / Opt-O9a: Quantified upper-bound latency and call-count assertions;
- Innovation Pillar 2: Executable DFM `remediation_patches` closed-loop healing and
  `certify_assembly_mates_with_tolerances` (`schema="cad-mate-tolerance-certificate/v1"`).
"""

from __future__ import annotations

import contextlib
import io
import json
import math
import os
from pathlib import Path
import time

import ezdxf
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
import numpy as np
import pytest

from cad_skill_core.autocad.executor import (
    _render_script,
    _validate_rendered_core_console_script,
)
from cad_skill_core.autocad.models import AutoCADExecutionError, AutoCADRequest
from cad_skill_core.documents.models import SourceFragment
from cad_skill_core.documents.spec_compiler import compile_spec_from_fragments
from cad_skill_core.fonts.inventory import (
    _FONT_CMAP_CACHE,
    _FONT_FACE_CACHE,
    _LazyFontFace,
    discover_fonts,
)
from cad_skill_core.fonts.models import FontFace, FontPolicy
from cad_skill_core.fonts.resolve import resolve_font
from cad_skill_core.fonts.style_map import (
    build_auto_style_font_map_for_doc,
    normalize_shx_font_pair,
)
from cad_skill_core.inspection.tolerance_and_dfm import (
    analyze_tolerance_stackup_1d,
    audit_fit_and_gdt_on_dxf,
    audit_mechanical_dfm,
)
import cad_skill_core.modeling3d.assembly_mates as asm_mod
from cad_skill_core.modeling3d.assembly_mates import (
    BEARING_CAP_MATE_SPEC,
    FLANGE_JOINT_MATE_SPEC,
    MateConstraintSpec,
    _check_parts_no_3d_interpenetration,
    certify_assembly_mates_with_tolerances,
    propagate_generalized_assembly_change,
    verify_mates_from_exported_3d,
)
from cad_skill_core.modeling3d.exporters import (
    export_assembly_glb,
    export_assembly_step,
    read_assembly_step_parts,
    transform_solid_mesh,
)
import cad_skill_core.modeling3d.fixture_change_engine as fce
from cad_skill_core.modeling3d.hlr_projector import (
    project_mesh_view_hlr,
    slice_mesh_section_front,
)
from cad_skill_core.modeling3d.mesh_kernel import SolidMesh3D, build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D, Cylinder3D
from cad_skill_core.standards.enterprise_pack import (
    _collect_frameless_zone_overlaps,
    apply_enterprise_pack_to_dxf,
    audit_against_enterprise_pack,
    create_enterprise_pack,
)


def _compile_prompt(text: str):
    frag = SourceFragment(
        id="w8a-src",
        file="prompt.md",
        locator="L1",
        media_type="text/plain",
        text=text,
        confidence=1.0,
    )
    return compile_spec_from_fragments([frag])


def _write_test_ttf(path: Path, family: str, characters: set[str]) -> None:
    glyph_names = [".notdef", *[f"uni{ord(ch):04X}" for ch in sorted(characters)]]
    fb = FontBuilder(1000, isTTF=True)
    fb.setupGlyphOrder(glyph_names)
    fb.setupCharacterMap({ord(ch): f"uni{ord(ch):04X}" for ch in characters})
    glyphs = {gname: TTGlyphPen(None).glyph() for gname in glyph_names}
    fb.setupGlyf(glyphs)
    fb.setupHorizontalMetrics({gname: (600, 0) for gname in glyph_names})
    fb.setupHorizontalHeader(ascent=800, descent=-200)
    fb.setupNameTable({"familyName": family, "styleName": "Regular"})
    fb.setupOS2(sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200)
    fb.setupPost()
    fb.setupMaxp()
    fb.save(path)


def test_r9_p0_7_and_p1_3_step_faceted_brep_utf8_srrwt_multi_instance_nested_and_mixed(
    tmp_path: Path,
) -> None:
    # 1. R9-P0-7: FACETED_BREP_SHAPE_REPRESENTATION must not be shadowed by FACETED_BREP
    step_fbr = tmp_path / "faceted_rep.step"
    mesh_box = build_solid_mesh(Box3D(kind="box", width=20.0, depth=15.0, height=10.0, source_id="b1"))
    export_assembly_step([(" Housing_A ", mesh_box)], step_fbr)
    raw_txt = step_fbr.read_text(encoding="utf-8").replace(
        "ADVANCED_BREP_SHAPE_REPRESENTATION(",
        "FACETED_BREP_SHAPE_REPRESENTATION(",
    )
    step_fbr.write_text(raw_txt, encoding="utf-8")
    parts_fbr = read_assembly_step_parts(step_fbr)
    assert len(parts_fbr) == 1
    tris_fbr = next(iter(parts_fbr.values()))[0]
    assert tris_fbr.shape[0] >= 12
    assert float(tris_fbr[:, :, 0].max() - tris_fbr[:, :, 0].min()) == pytest.approx(20.0, abs=1e-3)

    # 2. R9-P1-3a: UTF-8 literal Chinese + \X2\...\X0\ hex UCS-2 part names
    step_zh = tmp_path / "chinese_parts.step"
    export_assembly_step([("PLACEHOLDER_PART", mesh_box)], step_zh)
    zh_txt = step_zh.read_text(encoding="utf-8").replace("PLACEHOLDER_PART", "法兰底座_\\X2\\76D6677F\\X0\\")
    step_zh.write_text(zh_txt, encoding="utf-8")
    parts_zh = read_assembly_step_parts(step_zh)
    assert "法兰底座_盖板" in parts_zh

    # 3. R9-P1-3b & c & d: AP214 SRRWT (child, parent) order, multi-instance Bolt_1/Bolt_2, and 2-level nested MAPPED_ITEM
    step_nested = tmp_path / "ap214_nested_multi.step"
    step_nested.write_text(
        """ISO-10303-21;
HEADER;
FILE_DESCRIPTION(('AP214 nested assembly'),'2;1');
FILE_NAME('nested.step','2026-12-06T00:00:00',(''),(''),'','','');
FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));
ENDSEC;
DATA;
#1=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));
#2=(GEOMETRIC_REPRESENTATION_CONTEXT(3)GLOBAL_UNIT_ASSIGNED_CONTEXT((#1))REPRESENTATION_CONTEXT('3D','3D'));
#10=CARTESIAN_POINT('',(0.,0.,0.));
#11=CARTESIAN_POINT('',(10.,0.,0.));
#12=CARTESIAN_POINT('',(10.,10.,0.));
#13=CARTESIAN_POINT('',(0.,10.,0.));
#14=CARTESIAN_POINT('',(0.,0.,20.));
#15=CARTESIAN_POINT('',(10.,0.,20.));
#16=CARTESIAN_POINT('',(10.,10.,20.));
#17=CARTESIAN_POINT('',(0.,10.,20.));
#20=VERTEX_POINT('',#10);
#21=VERTEX_POINT('',#11);
#22=VERTEX_POINT('',#12);
#23=VERTEX_POINT('',#13);
#24=VERTEX_POINT('',#14);
#25=VERTEX_POINT('',#15);
#26=VERTEX_POINT('',#16);
#27=VERTEX_POINT('',#17);
#30=POLY_LOOP('',(#20,#23,#22,#21));
#31=POLY_LOOP('',(#24,#25,#26,#27));
#32=POLY_LOOP('',(#20,#21,#25,#24));
#33=POLY_LOOP('',(#21,#22,#26,#25));
#34=POLY_LOOP('',(#22,#23,#27,#26));
#35=POLY_LOOP('',(#23,#20,#24,#27));
#40=FACE_OUTER_BOUND('',#30,.T.);
#41=FACE_OUTER_BOUND('',#31,.T.);
#42=FACE_OUTER_BOUND('',#32,.T.);
#43=FACE_OUTER_BOUND('',#33,.T.);
#44=FACE_OUTER_BOUND('',#34,.T.);
#45=FACE_OUTER_BOUND('',#35,.T.);
#50=FACE_SURFACE('',(#40),#999,.T.);
#51=FACE_SURFACE('',(#41),#999,.T.);
#52=FACE_SURFACE('',(#42),#999,.T.);
#53=FACE_SURFACE('',(#43),#999,.T.);
#54=FACE_SURFACE('',(#44),#999,.T.);
#55=FACE_SURFACE('',(#45),#999,.T.);
#60=CLOSED_SHELL('Bolt',(#50,#51,#52,#53,#54,#55));
#61=FACETED_BREP('Bolt',#60);
#70=DIRECTION('',(0.,0.,1.));
#71=DIRECTION('',(1.,0.,0.));
#72=AXIS2_PLACEMENT_3D('',#10,#70,#71);
#73=CARTESIAN_POINT('',(50.,0.,0.));
#74=AXIS2_PLACEMENT_3D('',#73,#70,#71);
#75=CARTESIAN_POINT('',(120.,0.,0.));
#76=AXIS2_PLACEMENT_3D('',#75,#70,#71);
#77=CARTESIAN_POINT('',(0.,30.,0.));
#78=AXIS2_PLACEMENT_3D('',#77,#70,#71);
#80=ADVANCED_BREP_SHAPE_REPRESENTATION('Bolt_Leaf',(#61,#72),#2);
#81=REPRESENTATION_MAP(#72,#80);
#82=MAPPED_ITEM('SubBolt',#81,#78);
#83=SHAPE_REPRESENTATION('SubAsm_Rep',(#82,#72),#2);
#84=REPRESENTATION_MAP(#72,#83);
#85=MAPPED_ITEM('Bolt_1',#84,#74);
#90=ITEM_DEFINED_TRANSFORMATION('','',#72,#76);
#91=SHAPE_REPRESENTATION('Root_Asm',(#85,#72),#2);
#92=(REPRESENTATION_RELATIONSHIP('','',#80,#91)REPRESENTATION_RELATIONSHIP_WITH_TRANSFORMATION(#90)SHAPE_REPRESENTATION_RELATIONSHIP());
#100=PRODUCT('Bolt','Bolt','',());
#101=PRODUCT_DEFINITION_FORMATION('','',#100);
#102=PRODUCT_DEFINITION('design','',#101,#103);
#103=PRODUCT_DEFINITION_CONTEXT('part definition',#104,'design');
#104=APPLICATION_CONTEXT('automotive design');
#105=PRODUCT_DEFINITION_SHAPE('','',#102);
#106=SHAPE_DEFINITION_REPRESENTATION(#105,#80);
#110=PRODUCT('Root','Root','',());
#111=PRODUCT_DEFINITION_FORMATION('','',#110);
#112=PRODUCT_DEFINITION('design','',#111,#103);
#113=PRODUCT_DEFINITION_SHAPE('','',#112);
#114=SHAPE_DEFINITION_REPRESENTATION(#113,#91);
#120=NEXT_ASSEMBLY_USAGE_OCCURRENCE('NAUO2','Bolt_2','Bolt_2',#112,#102,$);
#121=PRODUCT_DEFINITION_SHAPE('','',#120);
#122=CONTEXT_DEPENDENT_SHAPE_REPRESENTATION(#92,#121);
ENDSEC;
END-ISO-10303-21;
""",
        encoding="utf-8",
    )
    parts_nested = read_assembly_step_parts(step_nested)
    assert len(parts_nested) == 2
    x_mins = sorted(float(tr[:, :, 0].min()) for tr, _ in parts_nested.values())
    y_mins = sorted(float(tr[:, :, 1].min()) for tr, _ in parts_nested.values())
    assert x_mins == pytest.approx([50.0, 120.0], abs=1e-3)
    assert y_mins == pytest.approx([0.0, 30.0], abs=1e-3)

    # 4. R9-P1-3e: Mixed faceted + analytic cylindrical STEP keeps BOTH parts, while empty analytic BREP raises ValueError
    step_mixed = tmp_path / "mixed_faceted_analytic.step"
    step_mixed.write_text(
        """ISO-10303-21;
HEADER;
FILE_DESCRIPTION(('Mixed STEP'),'2;1');
FILE_NAME('mixed.step','2026-12-06T00:00:00',(''),(''),'','','');
FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));
ENDSEC;
DATA;
#1=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));
#2=(GEOMETRIC_REPRESENTATION_CONTEXT(3)GLOBAL_UNIT_ASSIGNED_CONTEXT((#1))REPRESENTATION_CONTEXT('3D','3D'));
#10=CARTESIAN_POINT('',(0.,0.,0.));
#11=CARTESIAN_POINT('',(10.,0.,0.));
#12=CARTESIAN_POINT('',(10.,10.,0.));
#13=CARTESIAN_POINT('',(0.,10.,0.));
#14=CARTESIAN_POINT('',(0.,0.,10.));
#15=CARTESIAN_POINT('',(10.,0.,10.));
#16=CARTESIAN_POINT('',(10.,10.,10.));
#17=CARTESIAN_POINT('',(0.,10.,10.));
#20=VERTEX_POINT('',#10);
#21=VERTEX_POINT('',#11);
#22=VERTEX_POINT('',#12);
#23=VERTEX_POINT('',#13);
#24=VERTEX_POINT('',#14);
#25=VERTEX_POINT('',#15);
#26=VERTEX_POINT('',#16);
#27=VERTEX_POINT('',#17);
#30=POLY_LOOP('',(#20,#23,#22,#21));
#31=POLY_LOOP('',(#24,#25,#26,#27));
#32=POLY_LOOP('',(#20,#21,#25,#24));
#33=POLY_LOOP('',(#21,#22,#26,#25));
#34=POLY_LOOP('',(#22,#23,#27,#26));
#35=POLY_LOOP('',(#23,#20,#24,#27));
#40=FACE_OUTER_BOUND('',#30,.T.);
#41=FACE_OUTER_BOUND('',#31,.T.);
#42=FACE_OUTER_BOUND('',#32,.T.);
#43=FACE_OUTER_BOUND('',#33,.T.);
#44=FACE_OUTER_BOUND('',#34,.T.);
#45=FACE_OUTER_BOUND('',#35,.T.);
#50=FACE_SURFACE('',(#40),#900,.T.);
#51=FACE_SURFACE('',(#41),#900,.T.);
#52=FACE_SURFACE('',(#42),#900,.T.);
#53=FACE_SURFACE('',(#43),#900,.T.);
#54=FACE_SURFACE('',(#44),#900,.T.);
#55=FACE_SURFACE('',(#45),#900,.T.);
#60=CLOSED_SHELL('FacetedCube',(#50,#51,#52,#53,#54,#55));
#61=FACETED_BREP('FacetedCube',#60);
#200=CARTESIAN_POINT('',(40.,0.,0.));
#201=CARTESIAN_POINT('',(40.,0.,25.));
#202=DIRECTION('',(0.,0.,1.));
#203=DIRECTION('',(1.,0.,0.));
#204=AXIS2_PLACEMENT_3D('',#200,#202,#203);
#205=AXIS2_PLACEMENT_3D('',#201,#202,#203);
#206=CYLINDRICAL_SURFACE('',#204,8.0);
#207=PLANE('',#204);
#208=PLANE('',#205);
#210=CARTESIAN_POINT('',(48.,0.,0.));
#211=CARTESIAN_POINT('',(48.,0.,25.));
#212=VERTEX_POINT('',#210);
#213=VERTEX_POINT('',#211);
#214=CIRCLE('',#204,8.0);
#215=CIRCLE('',#205,8.0);
#216=LINE('',#210,#217);
#217=VECTOR('',#202,1.0);
#220=EDGE_CURVE('',#212,#212,#214,.T.);
#221=EDGE_CURVE('',#213,#213,#215,.T.);
#222=EDGE_CURVE('',#212,#213,#216,.T.);
#230=ORIENTED_EDGE('',*,*,#220,.F.);
#231=ORIENTED_EDGE('',*,*,#221,.T.);
#232=ORIENTED_EDGE('',*,*,#220,.T.);
#233=ORIENTED_EDGE('',*,*,#222,.T.);
#234=ORIENTED_EDGE('',*,*,#221,.F.);
#235=ORIENTED_EDGE('',*,*,#222,.F.);
#240=EDGE_LOOP('',(#230));
#241=EDGE_LOOP('',(#231));
#242=EDGE_LOOP('',(#232,#233,#234,#235));
#250=FACE_OUTER_BOUND('',#240,.T.);
#251=FACE_OUTER_BOUND('',#241,.T.);
#252=FACE_OUTER_BOUND('',#242,.T.);
#260=ADVANCED_FACE('',(#250),#207,.F.);
#261=ADVANCED_FACE('',(#251),#208,.T.);
#262=ADVANCED_FACE('',(#252),#206,.T.);
#270=CLOSED_SHELL('AnalyticPin',(#260,#261,#262));
#271=MANIFOLD_SOLID_BREP('AnalyticPin',#270);
#300=ADVANCED_BREP_SHAPE_REPRESENTATION('MixedAsm',(#61,#271),#2);
ENDSEC;
END-ISO-10303-21;
""",
        encoding="utf-8",
    )
    parts_mixed = read_assembly_step_parts(step_mixed)
    assert {"FacetedCube", "AnalyticPin"} <= set(parts_mixed.keys())
    pin_tris = parts_mixed["AnalyticPin"][0]
    assert float(pin_tris[:, :, 2].max() - pin_tris[:, :, 2].min()) == pytest.approx(25.0, abs=0.2)

    step_empty_brep = tmp_path / "empty_analytic.step"
    step_empty_brep.write_text(
        """ISO-10303-21;
HEADER;
FILE_DESCRIPTION(('Empty analytic'),'2;1');
FILE_NAME('e.step','2026-12-06T00:00:00',(''),(''),'','','');
FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));
ENDSEC;
DATA;
#1=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));
#2=(GEOMETRIC_REPRESENTATION_CONTEXT(3)GLOBAL_UNIT_ASSIGNED_CONTEXT((#1))REPRESENTATION_CONTEXT('3D','3D'));
#10=CLOSED_SHELL('Ghost',());
#11=MANIFOLD_SOLID_BREP('Ghost',#10);
#12=ADVANCED_BREP_SHAPE_REPRESENTATION('GhostRep',(#11),#2);
ENDSEC;
END-ISO-10303-21;
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        read_assembly_step_parts(step_empty_brep)


def test_r9_p0_8_and_p1_1_dfm_curved_breach_and_all_five_g4_b5_thin_wall_paths(
    tmp_path: Path,
) -> None:
    # B2 (R9-P0-8): Ø12 hole (r=6 at (27, 25)) breaching R15 arc pocket centered at (45, 25) by -3.0 mm
    p_arc = tmp_path / "arc_breach.dxf"
    d_arc = ezdxf.new("R2010", units=ezdxf.units.MM)
    m_arc = d_arc.modelspace()
    m_arc.add_lwpolyline([(0, 0), (45, 0), (45, 10)], close=False, dxfattribs={"layer": "OUTLINE"})
    m_arc.add_arc((45, 25), radius=15.0, start_angle=90.0, end_angle=270.0, dxfattribs={"layer": "OUTLINE"})
    m_arc.add_lwpolyline([(45, 40), (45, 50), (0, 50), (0, 0)], close=False, dxfattribs={"layer": "OUTLINE"})
    m_arc.add_circle((27.0, 25.0), radius=6.0, dxfattribs={"layer": "OUTLINE"})
    d_arc.saveas(p_arc)
    rep_arc = audit_mechanical_dfm(dxf_path=p_arc, min_wall_thickness_mm=2.0)
    assert rep_arc["status"] == "failed"
    assert any(i["code"] == "DFM_THIN_WALL_RISK" and i["wall_mm"] < 0.0 for i in rep_arc["issues"])

    # B3a..e (R9-P1-1): All 5 surviving G4-B5 0.5 mm step/counterbore wall paths must fail with DFM_THIN_WALL_RISK
    # (a) Concave notched L-plate where circle center sits in notch concavity (`in_closed_poly=False`)
    p_a = tmp_path / "g4b5_a_concave.dxf"
    da = ezdxf.new("R2010", units=ezdxf.units.MM)
    ma = da.modelspace()
    ma.add_lwpolyline(
        [(0, 0), (80, 0), (80, 60), (50, 60), (50, 20), (30, 20), (30, 60), (0, 60)],
        close=True,
        dxfattribs={"layer": "OUTLINE"},
    )
    ma.add_circle((20.5, 40.0), radius=9.0, dxfattribs={"layer": "OUTLINE"})
    ma.add_circle((20.5, 40.0), radius=5.5, dxfattribs={"layer": "OUTLINE"})
    da.saveas(p_a)

    # (b) Loose LINE outer box + internal step crease line creating T-junctions
    p_b = tmp_path / "g4b5_b_tjunction.dxf"
    db = ezdxf.new("R2010", units=ezdxf.units.MM)
    mb = db.modelspace()
    for s_pt, e_pt in (
        ((0, 0), (60, 0)),
        ((60, 0), (60, 40)),
        ((60, 40), (0, 40)),
        ((0, 40), (0, 0)),
        ((30, 0), (30, 40)),
    ):
        mb.add_line(s_pt, e_pt, dxfattribs={"layer": "OUTLINE"})
    mb.add_circle((20.5, 20.0), radius=9.0, dxfattribs={"layer": "OUTLINE"})
    mb.add_circle((20.5, 20.0), radius=5.5, dxfattribs={"layer": "OUTLINE"})
    db.saveas(p_b)

    # (c) Loose LINEs with 0.04 mm CAD endpoint snap jitter
    p_c = tmp_path / "g4b5_c_jitter.dxf"
    dc = ezdxf.new("R2010", units=ezdxf.units.MM)
    mc = dc.modelspace()
    mc.add_line((0.0, 0.0), (50.0, 0.0), dxfattribs={"layer": "OUTLINE"})
    mc.add_line((50.03, 0.02), (50.0, 40.0), dxfattribs={"layer": "OUTLINE"})
    mc.add_line((50.0, 40.03), (0.0, 40.0), dxfattribs={"layer": "OUTLINE"})
    mc.add_line((0.02, 39.97), (0.0, 0.0), dxfattribs={"layer": "OUTLINE"})
    mc.add_circle((9.5, 20.0), radius=9.0, dxfattribs={"layer": "OUTLINE"})
    mc.add_circle((9.5, 20.0), radius=5.5, dxfattribs={"layer": "OUTLINE"})
    dc.saveas(p_c)

    # (d) LWPOLYLINE with `close=False` but coincident start/end vertices
    p_d = tmp_path / "g4b5_d_unclosed_flag.dxf"
    dd = ezdxf.new("R2010", units=ezdxf.units.MM)
    md = dd.modelspace()
    md.add_lwpolyline([(0, 0), (50, 0), (50, 40), (0, 40), (0, 0)], close=False, dxfattribs={"layer": "OUTLINE"})
    md.add_circle((9.5, 20.0), radius=9.0, dxfattribs={"layer": "OUTLINE"})
    md.add_circle((9.5, 20.0), radius=5.5, dxfattribs={"layer": "OUTLINE"})
    dd.saveas(p_d)

    # (e) Open U-channel LWPOLYLINE + separate closing segment
    p_e = tmp_path / "g4b5_e_open_poly.dxf"
    de = ezdxf.new("R2010", units=ezdxf.units.MM)
    me = de.modelspace()
    me.add_lwpolyline([(50, 0), (0, 0), (0, 40), (50, 40)], close=False, dxfattribs={"layer": "OUTLINE"})
    me.add_circle((9.5, 20.0), radius=9.0, dxfattribs={"layer": "OUTLINE"})
    me.add_circle((9.5, 20.0), radius=5.5, dxfattribs={"layer": "OUTLINE"})
    de.saveas(p_e)

    for path_case in (p_a, p_b, p_c, p_d, p_e):
        rep = audit_mechanical_dfm(dxf_path=path_case, min_wall_thickness_mm=2.0)
        assert rep["status"] == "failed", f"{path_case.name} got {rep}"
        assert any(
            i["code"] == "DFM_THIN_WALL_RISK" and abs(float(i["wall_mm"]) - 0.5) <= 0.05
            for i in rep["issues"]
        ), f"{path_case.name} missing 0.5mm thin-wall issue: {rep['issues']}"


def test_r9_p1_2_gdt_fgdt_case_percent_v_unicode_minus_scale_and_stackup_nan(
    tmp_path: Path,
) -> None:
    # 1. Case-insensitive/stacked {\FGDT;...}, {\fgdt|...;j}, %%v datum split, and Unicode minus U+2212
    p_gdt = tmp_path / "gdt_unicode.dxf"
    doc = ezdxf.new("R2010", units=ezdxf.units.MM)
    msp = doc.modelspace()
    msp.add_circle((0, 0), radius=20.0, dxfattribs={"layer": "OUTLINE"})
    # Missing datum B referenced via %%v separator + stacked \Fgdt font code
    msp.add_mtext(r"{\C7;\fgdt|b0|i0;j}%%v0.02%%vA%%vB", dxfattribs={"layer": "DIM", "insert": (10, 10)})
    # Unicode minus U+2212 (-0.099 wrong vs g6 -0.009/-0.025)
    msp.add_text("⌀40 g6(\u22120.009/\u22120.099)", dxfattribs={"layer": "DIM", "insert": (10, 20)})
    msp.add_text("-A-", dxfattribs={"layer": "DIM", "insert": (0, -25)})
    doc.saveas(p_gdt)
    rep_gdt = audit_fit_and_gdt_on_dxf(p_gdt)
    assert rep_gdt["status"] == "failed"
    codes = {i["code"] for i in rep_gdt["issues"]}
    assert "GDT_UNDEFINED_DATUM_REF" in codes
    assert "FIT_DEVIATION_MISMATCH" in codes

    # 2. Section / auxiliary view scale notes must NOT hijack global 1:1 DFM scale
    p_sc = tmp_path / "scale_antihijack.dxf"
    d_sc = ezdxf.new("R2010", units=ezdxf.units.MM)
    m_sc = d_sc.modelspace()
    m_sc.add_lwpolyline([(0, 0), (60, 0), (60, 40), (0, 40)], close=True, dxfattribs={"layer": "OUTLINE"})
    m_sc.add_circle((10.0, 20.0), radius=8.5, dxfattribs={"layer": "OUTLINE"})  # real 1.5 mm < 2.0 mm!
    m_sc.add_text("比例 1:1", dxfattribs={"layer": "TITLE", "insert": (300, 20)})
    m_sc.add_text("剖视图 比例 1:2", dxfattribs={"layer": "TEXT", "insert": (20, 50)})
    m_sc.add_text("A向 比例 1:2", dxfattribs={"layer": "TEXT", "insert": (20, 58)})
    d_sc.saveas(p_sc)
    rep_sc = audit_mechanical_dfm(dxf_path=p_sc, min_wall_thickness_mm=2.0)
    assert rep_sc["view_scale"] == pytest.approx(1.0)
    assert rep_sc["status"] == "failed"

    # 3. NaN / Inf cpk or deviations rejected; cpk <= 0 never leaks raw "var_term"
    with pytest.raises(ValueError, match="cpk"):
        analyze_tolerance_stackup_1d(
            [{"name": "L1", "nominal_mm": 10.0, "upper_dev_mm": 0.1, "lower_dev_mm": -0.1, "direction": 1, "cpk": float("nan")}]
        )
    res_zero_cpk = analyze_tolerance_stackup_1d(
        [{"name": "L1", "nominal_mm": 10.0, "upper_dev_mm": 0.1, "lower_dev_mm": -0.1, "direction": 1, "cpk": 0.0}]
    )
    assert res_zero_cpk["status"] == "failed"
    assert all("var_term" not in item for item in res_zero_cpk["sensitivity_ranking"])
    json.dumps(res_zero_cpk, allow_nan=False)


def test_r9_p1_4_and_p2_2_3d_embedded_open_inverted_collision_negative_nl_and_bom_key(
    tmp_path: Path,
) -> None:
    outer = build_solid_mesh(Box3D(kind="box", width=40.0, depth=40.0, height=40.0, source_id="outer"))
    inner = build_solid_mesh(Box3D(kind="box", width=10.0, depth=10.0, height=10.0, source_id="inner"))
    inner_verts = np.asarray(inner.vertices, dtype=np.float64) + np.array([0.0, 0.0, 15.0])
    inner_faces = np.asarray(inner.faces, dtype=np.int64)

    # (a) Inverted-normal closed mesh 100% inside outer box
    inv_tris = inner_verts[inner_faces[:, ::-1]]
    inv_norms = np.cross(inv_tris[:, 1] - inv_tris[:, 0], inv_tris[:, 2] - inv_tris[:, 0])
    inv_norms /= np.maximum(np.linalg.norm(inv_norms, axis=1, keepdims=True), 1e-12)
    outer_tris = np.asarray(outer.vertices, dtype=np.float64)[np.asarray(outer.faces, dtype=np.int64)]
    outer_norms = np.cross(outer_tris[:, 1] - outer_tris[:, 0], outer_tris[:, 2] - outer_tris[:, 0])
    outer_norms /= np.maximum(np.linalg.norm(outer_norms, axis=1, keepdims=True), 1e-12)

    col_inv = _check_parts_no_3d_interpenetration({"outer": (outer_tris, outer_norms), "inner_inv": (inv_tris, inv_norms)})
    assert col_inv["passed"] is False
    assert col_inv["max_penetration_mm"] >= 4.9

    # (b) Open 5-face shell (missing 2 triangles) 100% embedded inside outer box
    open_tris = outer_tris.copy()
    open_inner = inner_verts[inner_faces[:-2]]
    open_inner_norms = np.cross(open_inner[:, 1] - open_inner[:, 0], open_inner[:, 2] - open_inner[:, 0])
    open_inner_norms /= np.maximum(np.linalg.norm(open_inner_norms, axis=1, keepdims=True), 1e-12)
    col_open = _check_parts_no_3d_interpenetration({"outer": (open_tris, outer_norms), "inner_open": (open_inner, open_inner_norms)})
    assert col_open["passed"] is False
    assert col_open["max_penetration_mm"] >= 4.9

    # (c) Negative NL dimension / count must raise ValueError instead of stripping '-'
    with pytest.raises(ValueError, match="负数|negative"):
        propagate_generalized_assembly_change(
            tmp_path / "neg_flange",
            assembly_family="flange_bolted_joint",
            change_prompt="法兰厚度改为 -20mm",
        )
    with pytest.raises(ValueError, match="负数|negative"):
        propagate_generalized_assembly_change(
            tmp_path / "neg_bolts",
            assembly_family="flange_bolted_joint",
            change_prompt="螺栓数量改为 -6",
        )

    # (d) R9-P2-2: fixture_change_engine checks exact key `bom_and_balloons_synced_ok`
    import inspect

    src_fce = inspect.getsource(fce)
    assert 'verification.get("bom_and_balloons_synced_ok"' in src_fce
    assert 'verification.get("bom_and_balloons_synced"' not in src_fce


def test_r9_p1_5_spec_compiler_base_triple_hyphen_counterbore_and_bore_50x8() -> None:
    spec_base = _compile_prompt("支架零件图：底板 160×100×20，中心孔 Ø32 H7，材料 Q235")
    params_b = spec_base.geometry.parameters
    assert params_b["width"] == pytest.approx(160.0)
    assert params_b["depth"] == pytest.approx(100.0)
    assert params_b["thickness"] == pytest.approx(20.0)

    spec_cb = _compile_prompt("Flange part: outer diameter 140, bore diameter 50, 4x counter-bore diameter 18 depth 8 on PCD 105")
    params_cb = spec_cb.geometry.parameters
    assert params_cb["bore_diameter"] == pytest.approx(50.0)
    assert params_cb["counterbore_diameter"] == pytest.approx(18.0)

    spec_50x8 = _compile_prompt("套筒零件图：外径 Ø80，内径 50x8，总长 60，材料 45钢")
    assert spec_50x8.geometry.parameters.get("bore_tolerance") is None


def test_r9_p1_6_autocad_plot_layout_injection_and_position_aware_scr_validator(
    tmp_path: Path,
) -> None:
    dxf_p = tmp_path / "in.dxf"
    dxf_p.write_text("0\nEOF\n", encoding="utf-8")

    for bad_layout in (
        "SCRIPT",
        "scr",
        "SHELL",
        "APPLOAD",
        "ap",
        "SECURELOAD",
        "VBALOAD",
        "AI_STARTAPP",
        "-3D",
        "Layout 1 SCR",
        "Sheet  1",
    ):
        with pytest.raises(ValueError):
            AutoCADRequest(input_dxf=dxf_p, output_dir=tmp_path / "out_bad", plot_layout=bad_layout)
        bypassed = AutoCADRequest(input_dxf=dxf_p, output_dir=tmp_path / "out_bad2", plot_layout="Layout1")
        object.__setattr__(bypassed, "plot_layout", bad_layout)
        with pytest.raises(AutoCADExecutionError):
            _render_script(bypassed)

    req_ok = AutoCADRequest(
        input_dxf=dxf_p,
        output_dir=tmp_path / "out",
        plot_layout="A3 Sheet 1",
    )
    rendered = _render_script(req_ok)
    assert '"A3 Sheet 1"' in rendered.splitlines()

    # Position-aware validator rejects trailing commands after _QUIT or mismatched layout slot
    with pytest.raises(AutoCADExecutionError):
        _validate_rendered_core_console_script(rendered + "_.AUDIT\n_Yes\n")
    with pytest.raises(AutoCADExecutionError):
        _validate_rendered_core_console_script(
            "_.QUIT\n_Yes\n_.AUDIT\n_Yes\n"
        )


def test_r9_p1_7_enterprise_pack_circular_font_tampering_narrow_margin_and_shx_only(
    tmp_path: Path,
) -> None:
    pack_zip = tmp_path / "corp.cad-pack.zip"
    create_enterprise_pack(pack_zip, pack_id="corp-v1", organization_name="华东设计院", org_code="ECDI")

    d_src = ezdxf.new("R2010")
    d_src.modelspace().add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    d_src.modelspace().add_lwpolyline([(25, 10), (410, 10), (410, 287), (25, 287)], close=True)
    p_src = tmp_path / "src.dxf"
    d_src.saveas(p_src)
    p_app = tmp_path / "applied.dxf"
    res_app = apply_enterprise_pack_to_dxf(p_src, pack_zip, p_app)
    assert res_app["passed"] is True
    assert audit_against_enterprise_pack(p_app, pack_zip)["passed"] is True

    # (a) Circular font bypass: normal + ENT_STD_TEXT both set to ComicSansMS.ttf must FAIL
    d_cir = ezdxf.readfile(p_app)
    d_cir.styles.add("normal", font="ComicSansMS.ttf")
    d_cir.styles.get("ENT_STD_TEXT").dxf.font = "ComicSansMS.ttf"
    d_cir.styles.get("ENT_STD_TEXT").dxf.bigfont = ""
    p_cir = tmp_path / "cir.dxf"
    d_cir.saveas(p_cir)
    rep_cir = audit_against_enterprise_pack(p_cir, pack_zip)
    assert rep_cir["passed"] is False
    assert any(i["code"] == "ENTERPRISE_TEXT_STYLE_FONT_MISMATCH" for i in rep_cir["issues"])

    # (b) Layer OFF (-7) + deleted countersign + moved/shrunk/emptied TB must FAIL with all codes
    d_tamper = ezdxf.readfile(p_app)
    d_tamper.layers.get("OUTLINE").dxf.color = -7
    for e in list(d_tamper.modelspace()):
        if e.dxftype() == "INSERT":
            e.dxf.insert = (-9999.0, -9999.0)
            e.dxf.xscale = 0.01
            for att in list(e.attribs):
                att.dxf.text = ""
        elif e.dxftype() in {"TEXT", "LINE", "LWPOLYLINE"} and e.dxf.layer in {"THIN", "TEXT"}:
            d_tamper.modelspace().delete_entity(e)
    p_tamper = tmp_path / "tamper.dxf"
    d_tamper.saveas(p_tamper)
    rep_tamper = audit_against_enterprise_pack(p_tamper, pack_zip)
    assert rep_tamper["passed"] is False
    t_codes = {i["code"] for i in rep_tamper["issues"]}
    assert {
        "ENTERPRISE_LAYER_DISABLED",
        "ENTERPRISE_TITLE_BLOCK_TAMPERED",
        "ENTERPRISE_TITLE_BLOCK_EMPTY_ATTRIBS",
        "MISSING_ENTERPRISE_COUNTERSIGN_BAR",
    } <= t_codes

    # (c) Narrow 5mm left margin framed overlap: apply and audit agree (`passed=False`)
    d_nar = ezdxf.new("R2010")
    d_nar.modelspace().add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "FRAME"})
    d_nar.modelspace().add_lwpolyline([(5, 10), (410, 10), (410, 287), (5, 287)], close=True, dxfattribs={"layer": "FRAME"})
    d_nar.modelspace().add_lwpolyline([(6, 220), (20, 220), (20, 270), (6, 270)], close=True, dxfattribs={"layer": "OUTLINE"})
    p_nar = tmp_path / "nar.dxf"
    d_nar.saveas(p_nar)
    p_nar_app = tmp_path / "nar_app.dxf"
    res_nar_apply = apply_enterprise_pack_to_dxf(p_nar, pack_zip, p_nar_app)
    res_nar_audit = audit_against_enterprise_pack(p_nar_app, pack_zip)
    assert res_nar_apply["passed"] is False
    assert res_nar_audit["passed"] is False

    # (d) Illegal TTF + SHX bigfont pair & shx_only guard
    assert normalize_shx_font_pair("SimHei.ttf", candidate_fonts=("gbcbig.shx",)) == ("SimHei.ttf", "")
    doc_f = ezdxf.new("R2010")
    doc_f.styles.add("BAD_TTF", font="NonExistentCustomFont.ttf", dxfattribs={"bigfont": "gbcbig.shx"})
    fmap_shx = build_auto_style_font_map_for_doc(doc_f, shx_only=True)
    assert "BAD_TTF" not in fmap_shx


def test_wave8a_quantified_perf_opt_o2_o6_o8_and_o9a(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Opt-O2: 25 non-overlapping ellipses DFM wall check (< 60 ms vs 3,157 ms baseline)
    p_ell = tmp_path / "ellipses_25.dxf"
    d_ell = ezdxf.new("R2010", units=ezdxf.units.MM)
    m_ell = d_ell.modelspace()
    m_ell.add_lwpolyline([(0, 0), (500, 0), (500, 500), (0, 500)], close=True, dxfattribs={"layer": "OUTLINE"})
    for k in range(25):
        m_ell.add_ellipse(
            center=(40.0 + (k % 5) * 90.0, 40.0 + (k // 5) * 90.0, 0.0),
            major_axis=(10.0, 0.0, 0.0),
            ratio=0.7,
            dxfattribs={"layer": "OUTLINE"},
        )
    d_ell.saveas(p_ell)
    ci_mult = 5.0 if os.environ.get("GITHUB_ACTIONS") else 1.0
    t0 = time.perf_counter()
    rep_ell = audit_mechanical_dfm(dxf_path=p_ell)
    dt_ell_ms = (time.perf_counter() - t0) * 1000.0
    assert rep_ell["status"] == "passed"
    assert dt_ell_ms < 60.0 * ci_mult, f"Opt-O2 regression: took {dt_ell_ms:.2f} ms"

    # 2. Opt-O6: Two-stage lazy font inventory scan (mocking load_font_policy for Linux/Windows CI Unifont parity)
    fdir = tmp_path / "lazy_fonts"
    fdir.mkdir()
    base_chars = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.-±⌀ ")
    for idx in range(40):
        _write_test_ttf(fdir / f"extra_{idx:02d}.ttf", f"Extra CAD Font {idx:02d}", base_chars)
    _write_test_ttf(fdir / "unifont_ci.ttf", "Unifont", base_chars | set("技术要求法兰底座"))

    _FONT_FACE_CACHE.clear()
    _FONT_CMAP_CACHE.clear()
    stderr_buf = io.StringIO()
    with contextlib.redirect_stderr(stderr_buf):
        t0 = time.perf_counter()
        inv = discover_fonts((fdir,))
        dt_font_ms = (time.perf_counter() - t0) * 1000.0
    assert dt_font_ms < 60.0 * ci_mult, f"Opt-O6 regression: cold scan took {dt_font_ms:.2f} ms"
    assert stderr_buf.getvalue().strip() == ""
    assert len(_FONT_CMAP_CACHE) == 0  # zero cmap tables decompiled during stage-1 discovery!

    mock_policy = FontPolicy(cjk=("Unifont",), latin=("Unifont",), engineering=("Unifont",))
    monkeypatch.setattr("cad_skill_core.fonts.models.load_font_policy", lambda *_a, **_kw: mock_policy)
    resolved = resolve_font("技术要求 ⌀20 ±0.1", inv, mock_policy)
    assert resolved.primary == "Unifont"
    assert len(_FONT_CMAP_CACHE) == 1  # ONLY the single matched policy font decompiled its cmap!
    uni_face = inv.find("Unifont")
    assert isinstance(uni_face, _LazyFontFace)
    assert isinstance(uni_face, FontFace)
    assert uni_face == FontFace("Unifont", fdir / "unifont_ci.ttf", "ttf", uni_face.cmap)

    # 3. Opt-O8: Fast primitive bbox in enterprise_pack (< 15 ms on 1,000 lines)
    d_lines = ezdxf.new("R2010")
    ml = d_lines.modelspace()
    for k in range(1000):
        ml.add_line(
            (30.0 + (k % 100), 100.0 + (k // 100) * 1.5),
            (30.8 + (k % 100), 100.0 + (k // 100) * 1.5),
            dxfattribs={"layer": "OUTLINE"},
        )
    t0 = time.perf_counter()
    ov_lines = _collect_frameless_zone_overlaps(
        ml, tb_rect=(230.0, 10.0, 410.0, 66.0), cs_rect=(13.0, 177.0, 25.0, 257.0), ignored_handles=set()
    )
    dt_pack_ms = (time.perf_counter() - t0) * 1000.0
    assert ov_lines == []
    assert dt_pack_ms < 15.0 * ci_mult, f"Opt-O8 pack overlap regression: {dt_pack_ms:.2f} ms"

    # 4. Opt-O9a: Mesh-parity 3D collision deduplication between GLB & STEP + vectorized HLR
    box_a = build_solid_mesh(Box3D(kind="box", width=60.0, depth=60.0, height=15.0, source_id="ba"))
    box_b_raw = build_solid_mesh(Box3D(kind="box", width=40.0, depth=40.0, height=15.0, source_id="bb"))
    box_b = transform_solid_mesh(box_b_raw, translate=(0.0, 0.0, 15.0))
    glb_p = tmp_path / "pair.glb"
    step_p = tmp_path / "pair.step"
    export_assembly_glb(
        [("lower_plate", box_a, (0.6, 0.6, 0.6, 1.0)), ("upper_block", box_b, (0.4, 0.6, 0.8, 1.0))],
        glb_p,
    )
    export_assembly_step([("lower_plate", box_a), ("upper_block", box_b)], step_p)

    orig_col_fn = asm_mod._check_parts_no_3d_interpenetration
    col_calls = [0]

    def _counted_col(*args, **kwargs):
        col_calls[0] += 1
        return orig_col_fn(*args, **kwargs)

    monkeypatch.setattr(asm_mod, "_check_parts_no_3d_interpenetration", _counted_col)
    mates_pair = [
        MateConstraintSpec(
            mate_id="m_contact",
            kind="face_contact",
            parent="lower_plate.top_face",
            child="upper_block.bottom_face",
        )
    ]
    ver_res = verify_mates_from_exported_3d(glb_p, mates_pair, step_path=step_p)
    assert ver_res["passed"] is True
    assert col_calls[0] == 1  # STEP reused GLB's collision result via O(F) mesh parity!

    hlr_front = project_mesh_view_hlr(box_a, "front", source_id="h")
    hlr_sec = slice_mesh_section_front(box_a, source_id="h")
    assert len(hlr_front) >= 4
    assert len(hlr_sec) >= 4


def test_innovation_dfm_remediation_patches_and_mmc_lmc_mate_tolerance_certificate(
    tmp_path: Path,
) -> None:
    # 1. Executable DFM `remediation_patches`: detect thin wall, apply suggested patch, re-audit -> passed!
    p_thin = tmp_path / "thin_plate.dxf"
    doc = ezdxf.new("R2010", units=ezdxf.units.MM)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (80, 0), (80, 50), (0, 50)], close=True, dxfattribs={"layer": "OUTLINE"})
    hole = msp.add_circle((7.0, 25.0), radius=6.0, dxfattribs={"layer": "OUTLINE"})  # 1.0 mm edge wall < 2.0 mm
    hole_hnd = str(hole.dxf.handle)
    doc.saveas(p_thin)

    rep_before = audit_mechanical_dfm(dxf_path=p_thin, min_wall_thickness_mm=2.0)
    assert rep_before["status"] == "failed"
    patches = rep_before["remediation_patches"]
    assert isinstance(patches, list) and len(patches) >= 1
    patch = next(
        p for p in patches if p["target_handle"] == hole_hnd and p["issue_code"] == "DFM_THIN_WALL_RISK"
    )
    assert hole_hnd in patch["handles"]
    assert patch["current_wall_mm"] == pytest.approx(1.0, abs=0.05)
    assert patch["target_wall_mm"] == pytest.approx(2.0, abs=1e-6)
    assert patch["required_wall_gain_mm"] >= 1.0
    assert patch["suggested_center_shift_mm"] is not None

    # Apply the governing machine-actionable center shift across `remediation_patches` and verify healing
    hole_patches = [p for p in patches if p["target_handle"] == hole_hnd and p.get("suggested_center_shift_mm")]
    best_patch = max(hole_patches, key=lambda p: float(p["required_wall_gain_mm"]))
    dx, dy = best_patch["suggested_center_shift_mm"]
    hole.dxf.center = (float(hole.dxf.center.x) + float(dx) + 0.1, float(hole.dxf.center.y) + float(dy), 0.0)
    p_healed = tmp_path / "healed_plate.dxf"
    doc.saveas(p_healed)
    rep_after = audit_mechanical_dfm(dxf_path=p_healed, min_wall_thickness_mm=2.0)
    assert rep_after["status"] == "passed"
    assert rep_after["remediation_patches"] == []

    # 2. Flagship `certify_assembly_mates_with_tolerances`: ISO 286 H7/g6, H8/f7, H7/p6 + linear stackup
    res_bc = propagate_generalized_assembly_change(tmp_path / "bc_cert", assembly_family="bearing_cap_assembly")
    glb_bc = Path(res_bc["deliverables"]["glb_3d_path"])
    m0 = BEARING_CAP_MATE_SPEC.mates[0].mate_id
    m1 = BEARING_CAP_MATE_SPEC.mates[1].mate_id

    # A single H7/g6 link allows 0.0345 mm along each transverse axis.
    # Its diagonal excursion stays inside the 0.05 mm radial pilot clearance.
    cert_pass = certify_assembly_mates_with_tolerances(BEARING_CAP_MATE_SPEC, glb_bc, {m0: {"fit": "Ø95 H7/g6"}})
    cert_pass_repeat = certify_assembly_mates_with_tolerances(BEARING_CAP_MATE_SPEC, glb_bc, {m0: {"fit": "Ø95 H7/g6"}})
    assert cert_pass["schema"] == "cad-mate-tolerance-certificate/v1"
    assert cert_pass["certified"] is True
    assert cert_pass["passed"] is True
    assert cert_pass["interference_risk"] is False
    assert cert_pass["certificate_sha256"] == cert_pass_repeat["certificate_sha256"]

    # Both ISO fits individually have positive clearance. At a stacked corner
    # the cap shifts 0.0655 + 0.0625 mm per axis relative to the housing.
    cert_stack = certify_assembly_mates_with_tolerances(
        BEARING_CAP_MATE_SPEC,
        glb_bc,
        [
            {"mate_id": m0, "fit": "Ø95 H7/g6", "position_tol_mm": 0.005, "bonus_mmc": True},
            {"mate_id": m1, "fit": "Ø95 H8/f7"},
        ],
    )
    assert cert_stack["nominal_3d_collision_check"]["passed"] is True
    assert cert_stack["certified"] is False
    assert cert_stack["status"] == "interference_risk"
    assert cert_stack["worst_case_min_clearance_mm"] < 0
    witness = cert_stack["worst_case_corner_witness"]
    assert witness["governing_pair_or_mate"] == "bearing_cap<->bearing_housing"
    assert abs(witness["part_poses_6dof"]["bearing_cap"]["tx_mm"]) == pytest.approx(0.128)
    mc0 = next(c for c in cert_stack["mate_certificates"] if c["mate_id"] == m0)
    # ISO 286 Ø95 H7 (+0.035/0) / g6 (-0.012/-0.034): MMC min = +0.012, VC = 0.012 - 0.005 = +0.007, LMC max = +0.069
    assert mc0["fit_type"] == "clearance"
    assert mc0["mmc_state"]["min_clearance_mm"] == pytest.approx(0.012, abs=1e-4)
    assert mc0["mmc_state"]["virtual_condition_clearance_mm"] == pytest.approx(0.007, abs=1e-4)
    assert mc0["lmc_state"]["max_clearance_mm"] == pytest.approx(0.069, abs=1e-4)
    assert mc0["lmc_state"]["mmc_bonus_tolerance_mm"] == pytest.approx(0.057, abs=1e-4)

    mc1 = next(c for c in cert_stack["mate_certificates"] if c["mate_id"] == m1)
    assert mc1["fit_type"] == "clearance"
    assert mc1["lmc_state"]["max_wobble_angle_deg"] > 0.0

    # Interference fit Ø95 H7/p6 (+0.035/0 vs +0.059/+0.037 -> MMC = -0.059 mm) flags interference_risk!
    cert_int = certify_assembly_mates_with_tolerances(
        BEARING_CAP_MATE_SPEC,
        glb_bc,
        {m0: {"fit": "Ø95 H7/p6"}},
    )
    assert cert_int["schema"] == "cad-mate-tolerance-certificate/v1"
    assert cert_int["certified"] is False
    assert cert_int["interference_risk"] is True
    assert cert_int["status"] == "interference_risk"
    assert cert_int["worst_case_min_clearance_mm"] == pytest.approx(-0.059, abs=1e-4)

    # Custom 3D axial contact + bilateral linear tolerance
    bush_outer = build_solid_mesh(Box3D(kind="box", width=50.0, depth=50.0, height=30.0, source_id="b"))
    pin = build_solid_mesh(Cylinder3D(kind="cylinder", outer_diameter=20.0, height=30.0, source_id="p"))
    pin_top = transform_solid_mesh(pin, translate=(0.0, 0.0, 30.0))
    cert_lin = certify_assembly_mates_with_tolerances(
        [MateConstraintSpec(mate_id="axial_seat", kind="face_contact", parent="base.top_face", child="cap.bottom_face")],
        {"base": bush_outer, "cap": pin_top},
        {"axial_seat": {"nominal_mm": 30.0, "nominal_gap_mm": 0.15, "plus_minus_mm": 0.05}},
    )
    assert cert_lin["certified"] is True
    assert cert_lin["mate_certificates"][0]["mmc_min_clearance_mm"] == pytest.approx(0.10, abs=1e-4)
    assert cert_lin["mate_certificates"][0]["lmc_max_clearance_mm"] == pytest.approx(0.20, abs=1e-4)
