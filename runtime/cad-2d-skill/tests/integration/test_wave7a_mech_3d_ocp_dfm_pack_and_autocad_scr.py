"""Wave 7A integration regression suite (Round 8 red-team remediations):
- R8-P0-3: AutoCAD `.scr` `plot_layout` safe quoting and per-line multi-token command allowlist;
- R8-P1-14: Explicit non-default font preservation in `dxf_writer`, `(txt.shx, hztxt.shx)` & unlisted
  BigFont preservation in `enterprise_pack`, and mixed TTF + SHX BigFont pair preservation in `style_map`;
- R8-P1-15 + UX-Opt-1: `OCP` analytic STEP B-Rep tessellation fallback, ISO 10303-21 comments/case/spaces,
  chained `CONVERSION_BASED_UNIT` (`FOOT = 12 * INCH`), `MICRO` SI unit, and scoped `GLOBAL_UNIT_ASSIGNED_CONTEXT`;
- R8-P1-16 + R8-P2-4a: Compound NL assembly prompts (`法兰外径220mm，螺栓数->12个`, `加4个螺栓`, `升级为M16并改为12个`),
  `fixture_change_engine` hole-count hijack guard, and unknown `parameter_updates` rejection;
- R8-P1-17: Counterbore `supplemental_text`, reversed clauses (`沉孔 Φ18，4×Φ12`), slash/symbol/`C-BORE Φ18x6` variants;
- R8-P1-18 + R8-P1-19 + R8-P2-3: Titleblock scale anti-hijack & layer priority, 4-`LINE` plates / `r>25mm` bores /
  concave L-plates / wrapped elliptical arcs / single 1.5mm hollow boss DFM, AutoCAD `TOLERANCE` `{\\Fgdt;n/m/l}`,
  ISO 286 `b`/`B` at `D<=1mm`, and 1D stackup RSS failure & negative/zero `cpk` preservation;
- R8-P1-20: Large flange (`OD=420, BCD=320, 12 bolts`) grazing ray parity, auto-scaled fixture `inv_sheet_scale`
  2D readback, and HLR `depth_eps` cap against thin-shield occlusion leaks;
- R8-P1-21 + R8-P2-2: Enterprise pack `CENTER` 4-segment linetype, full compliance gate (missing layers, lw, lt,
  fonts, interior countersign overlap), custom title-block scaling, and `block_name` quote sanitization;
- R8-P2-1 + R8-P2-4b: Blind hubbed flange (`bore=0, hub>0`) section hatches, heterogeneous `Box3D` hole callouts,
  and `repair` `max_y`/`min_x` overflow auto-flip.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import zipfile

import ezdxf
import numpy as np
import pytest

from cad_skill_core.autocad.executor import _render_script
from cad_skill_core.autocad.models import AutoCADExecutionError, AutoCADRequest
from cad_skill_core.documents.models import SourceFragment
from cad_skill_core.documents.spec_compiler import compile_spec_from_fragments
from cad_skill_core.fonts.models import FontFace, FontInventory, FontPolicy, ResolvedFont, ResolvedFontRun
from cad_skill_core.fonts.style_map import resolved_font_style_pair
from cad_skill_core.geometry.dxf_writer import write_dxf
from cad_skill_core.inspection.checks import inspect_drawing
from cad_skill_core.inspection.repair import _apply_dimension_adjustment
from cad_skill_core.inspection.tolerance_and_dfm import (
    _detect_dxf_view_scale,
    analyze_tolerance_stackup_1d,
    audit_fit_and_gdt_on_dxf,
    audit_mechanical_dfm,
    lookup_iso286_limit_deviations,
)
from cad_skill_core.layout.annotations import apply_annotations
from cad_skill_core.layout.models import AnnotationLayout, Bounds, LayoutPlan, PartsListLayout, ViewLayout
from cad_skill_core.layout.plan import plan_layout
from cad_skill_core.modeling3d.assembly_mates import propagate_generalized_assembly_change
from cad_skill_core.modeling3d.exporters import read_assembly_step_parts
from cad_skill_core.modeling3d.fixture_change_engine import (
    DrillingJigConfig,
    parse_fixture_change_request,
    propagate_fixture_engineering_change,
)
from cad_skill_core.modeling3d.hlr_projector import load_3d_mesh_from_file, project_mesh_view_hlr
from cad_skill_core.modeling3d.mesh_kernel import SolidMesh3D, build_solid_mesh
from cad_skill_core.modeling3d.models import (
    Box3D,
    Flange3D,
    Model3DSpec,
    Project3D,
    Provenance3D,
    SourcedMaterial3D,
    Validation3D,
)
from cad_skill_core.modeling3d.projection import project_model3d_to_drawing_spec
from cad_skill_core.pipeline import PipelineOptions, _resolve_fonts
from cad_skill_core.schema.models import DrawingSpec
from cad_skill_core.standards.enterprise_pack import (
    _resolve_enterprise_pack_style_font,
    apply_enterprise_pack_to_dxf,
    audit_against_enterprise_pack,
    create_enterprise_pack,
)
from cad_skill_core.standards.profile import load_standard, resolve_standard_profile_path


def _frag(text: str, fid: str = "frag-1") -> SourceFragment:
    return SourceFragment(
        id=fid,
        file="prompt.txt",
        locator="line-1",
        media_type="text/plain",
        text=text,
        confidence=1.0,
    )


def _make_faceted_cube_step(
    unit_section: str,
    *,
    face_sense: str = ".T.",
    extra_prefix: str = "",
    lowercase: bool = False,
    space_before_paren: bool = False,
) -> str:
    pts = [
        (0.0, 0.0, 0.0),
        (1.0, 0.0, 0.0),
        (1.0, 1.0, 0.0),
        (0.0, 1.0, 0.0),
        (0.0, 0.0, 1.0),
        (1.0, 0.0, 1.0),
        (1.0, 1.0, 1.0),
        (0.0, 1.0, 1.0),
    ]
    faces = [
        (1, 4, 3, 2),
        (5, 6, 7, 8),
        (1, 2, 6, 5),
        (3, 4, 8, 7),
        (1, 5, 8, 4),
        (2, 3, 7, 6),
    ]
    sp = " " if space_before_paren else ""
    lines = [
        "ISO-10303-21;",
        "HEADER;",
        "FILE_DESCRIPTION(('test'),'2;1');",
        "FILE_NAME('cube.step','2026-01-01',('a'),('b'),'p','p','');",
        "FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));",
        "ENDSEC;",
        "DATA;",
        unit_section,
    ]
    for i, (x, y, z) in enumerate(pts, start=10):
        lines.append(f"#{i}={extra_prefix}CARTESIAN_POINT{sp}('',({x},{y},{z}));")
    f_ids = []
    nid = 30
    for a, b, c, d in faces:
        l_id, b_id, f_id = nid, nid + 1, nid + 2
        nid += 3
        lines.append(f"#{l_id}=POLY_LOOP{sp}('',(#{a+9},#{b+9},#{c+9},#{d+9}));")
        lines.append(f"#{b_id}=FACE_OUTER_BOUND{sp}('',#{l_id},.T.);")
        lines.append(f"#{f_id}=FACE_SURFACE{sp}('',(#{b_id}),#90,{face_sense});")
        f_ids.append(f"#{f_id}")
    lines.append(f"#80=CLOSED_SHELL{sp}('',({','.join(f_ids)}));")
    lines.append(f"#81=FACETED_BREP{sp}('cube',#80);")
    lines.append("ENDSEC;")
    lines.append("END-ISO-10303-21;")
    txt = "\n".join(lines)
    return txt.lower() if lowercase else txt


def test_r8_p0_3_autocad_scr_plot_layout_quoting_and_inline_injection_defense(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dxf_in = tmp_path / "src.dxf"
    doc = ezdxf.new("R2018")
    doc.modelspace().add_line((0, 0), (10, 0))
    doc.saveas(dxf_in)

    # 1. Spaced layout names are safely double-quoted in .scr; unspaced names remain unquoted
    req_spaced = AutoCADRequest(input_dxf=dxf_in, output_dir=tmp_path / "out1", plot_layout="A3 Sheet 1")
    scr_spaced = _render_script(req_spaced)
    assert '"A3 Sheet 1"' in scr_spaced.splitlines()

    req_plain = AutoCADRequest(input_dxf=dxf_in, output_dir=tmp_path / "out2", plot_layout="Layout1")
    scr_plain = _render_script(req_plain)
    assert "Layout1" in scr_plain.splitlines()

    # 2. Inline commands, quotes, control chars, and script extensions rejected in both AutoCADRequest & _render_script
    malicious_layouts = [
        "Layout1 _No _No _No _No _SCRIPT evil.scr",
        "Layout1 No No No No SCRIPT evil.scr",
        'Layout1" _.SCRIPT evil.scr',
        "Layout1\n_.ERASE",
        "Layout1;_.QUIT",
        "Layout1 (command)",
        "Layout1 -PLOT",
        "Layout1 payload.vlx",
    ]
    for bad_layout in malicious_layouts:
        with pytest.raises(ValueError, match="plot_layout"):
            AutoCADRequest(input_dxf=dxf_in, output_dir=tmp_path / "out_bad", plot_layout=bad_layout)

        bypassed = AutoCADRequest(input_dxf=dxf_in, output_dir=tmp_path / "out_bad2", plot_layout="Layout1")
        object.__setattr__(bypassed, "plot_layout", bad_layout)
        with pytest.raises(AutoCADExecutionError):
            _render_script(bypassed)

    # 3. Multi-token inline injection in template is rejected even when line starts with allowlisted `_.AUDIT`
    bad_tpl = tmp_path / "bad.scr.j2"
    bad_tpl.write_text("_.AUDIT _.SCRIPT evil.scr\n{{SAVE_DWG_BLOCK}}{{PLOT_PDF_BLOCK}}_.QUIT\n", encoding="ascii")
    monkeypatch.setattr("cad_skill_core.autocad.executor._TEMPLATE_PATH", bad_tpl)
    with pytest.raises(AutoCADExecutionError, match="allowlist"):
        _render_script(req_plain)


def test_r8_p1_14_dxf_writer_explicit_font_enterprise_pack_shx_and_mixed_ttf_shx(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    std_base = load_standard(resolve_standard_profile_path("gb-mechanical"))
    custom_styles = dict(std_base.text_styles)
    custom_styles["title"] = custom_styles["title"].model_copy(update={"font": "Arial"})
    std_custom = std_base.model_copy(update={"text_styles": custom_styles}, deep=True)

    spec = DrawingSpec.model_validate(
        {
            "schema_version": "1.0",
            "project": {"name": "Font Override Test", "drawing_number": "FNT-001", "drawing_type": "part"},
            "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
            "sheet": {"size": "A3", "orientation": "landscape", "scale": "1:1", "title_block_language": "zh"},
            "requirements": {"views": ["front"], "technical_notes": []},
            "geometry": {
                "parameters": {},
                "entities": [
                    {
                        "kind": "polyline",
                        "layer": "OUTLINE",
                        "vertices": [(0.0, 0.0), (80.0, 0.0), (80.0, 40.0), (0.0, 40.0)],
                        "closed": True,
                        "source_id": "s1",
                    }
                ],
                "view_entity_indices": {"front": [0]},
            },
            "dimensions": [
                {
                    "kind": "linear",
                    "value": 80.0,
                    "source_id": "s1",
                    "owner_view": "front",
                    "target_entity_index": 0,
                    "orientation": "horizontal",
                }
            ],
            "parts_list": [],
            "provenance": [{"id": "s1", "file": "test", "locator": "L1", "confidence": 1.0}],
            "validation": {"missing": [], "conflicts": [], "assumptions": []},
        }
    )

    rf_shx = ResolvedFont(
        primary="gbcbig.shx",
        fallbacks=("gbenor.shx",),
        missing_characters=(),
        requires_render_verification=False,
        resolved_runs=(ResolvedFontRun(0, 1, "A", "latin", "gbenor.shx"),),
    )
    fonts_shx = {"TEXT": rf_shx, "DIM": rf_shx}
    out_dxf = tmp_path / "custom_font.dxf"
    write_dxf(spec, std_custom, fonts_shx, out_dxf)
    doc_chk = ezdxf.readfile(out_dxf)
    assert (doc_chk.styles.get("title").dxf.font, doc_chk.styles.get("title").dxf.bigfont) == ("Arial", "")
    assert (doc_chk.styles.get("normal").dxf.font, doc_chk.styles.get("normal").dxf.bigfont) == (
        "gbenor.shx",
        "gbcbig.shx",
    )
    plan = plan_layout(spec, std_custom)
    plan = apply_annotations(doc_chk, plan, spec, std_custom, fonts_shx)
    ann_dxf = tmp_path / "custom_font_ann.dxf"
    doc_chk.saveas(ann_dxf)
    rep = inspect_drawing(spec, ann_dxf, plan, std_custom, fonts_shx)
    assert rep.passed is True, rep.issues

    # Enterprise pack preserves (txt.shx, hztxt.shx) and unlisted BigFont (simplex.shx, hzfs.shx)
    d_hz = ezdxf.new("R2010")
    st_hz = d_hz.styles.new("normal")
    st_hz.dxf.font = "txt.shx"
    st_hz.dxf.bigfont = "hztxt.shx"
    assert _resolve_enterprise_pack_style_font(d_hz, "project-default") == ("txt.shx", "hztxt.shx")

    d_fs = ezdxf.new("R2010")
    st_fs = d_fs.styles.new("normal")
    st_fs.dxf.font = "simplex.shx"
    st_fs.dxf.bigfont = "hzfs.shx"
    assert _resolve_enterprise_pack_style_font(d_fs, "project-default") == ("simplex.shx", "hzfs.shx")

    # Mixed TTF primary + SHX BigFont fallback retains both TTF and BigFont
    rf_mixed = ResolvedFont(
        primary="SimSun",
        fallbacks=("gbcbig.shx",),
        missing_characters=(),
        requires_render_verification=False,
        resolved_runs=(
            ResolvedFontRun(0, 2, "技术", "cjk", "SimSun"),
            ResolvedFontRun(2, 3, "⌀", "engineering", "gbcbig.shx"),
        ),
    )
    assert resolved_font_style_pair(rf_mixed) == ("SimSun", "gbcbig.shx", "SimSun")

    # Mock both discover_fonts and load_font_policy for CI parity (e.g. Unifont policy in Linux CI)
    sim_face = FontFace(
        "SimSun",
        Path("/mock/SimSun.ttc"),
        "ttc",
        frozenset(
            "Font Override Test技术要求图名号比例投影第一角明细栏序称数量主视俯仰左右剖"
            "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz.-:/() "
        ),
    )
    shx_face = FontFace("gbcbig.shx", None, "shx")
    monkeypatch.setattr(
        "cad_skill_core.pipeline.discover_fonts",
        lambda *_a, **_kw: FontInventory(fonts=(sim_face, shx_face)),
    )
    monkeypatch.setattr(
        "cad_skill_core.pipeline.load_font_policy",
        lambda *_a, **_kw: FontPolicy(cjk=("SimSun",), latin=("SimSun",), engineering=("gbcbig.shx",)),
    )
    res_pipe_fonts = _resolve_fonts(spec, PipelineOptions())
    assert res_pipe_fonts["TEXT"].primary == "SimSun"


def test_r8_p1_15_step_parser_comments_case_chained_units_context_scope_and_ocp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Chained CONVERSION_BASED_UNIT: FOOT = 12 * INCH = 304.8 mm
    foot_units = "\n".join(
        [
            "#1=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));",
            "#2=LENGTH_MEASURE_WITH_UNIT(LENGTH_MEASURE(25.4),#1);",
            "#3=(CONVERSION_BASED_UNIT('INCH',#2)LENGTH_UNIT()NAMED_UNIT(#4));",
            "#4=DIMENSIONAL_EXPONENTS(1.0,0.0,0.0,0.0,0.0,0.0,0.0);",
            "#5=LENGTH_MEASURE_WITH_UNIT(LENGTH_MEASURE(12.0),#3);",
            "#6=(CONVERSION_BASED_UNIT('FOOT',#5)LENGTH_UNIT()NAMED_UNIT(#4));",
        ]
    )
    p_foot = tmp_path / "foot.step"
    p_foot.write_text(_make_faceted_cube_step(foot_units), encoding="utf-8")
    tris_foot = read_assembly_step_parts(p_foot)["cube"][0]
    assert float(tris_foot[:, :, 0].max() - tris_foot[:, :, 0].min()) == pytest.approx(304.8, abs=1e-4)

    # 2. SI_UNIT(.MICRO., .METRE.) -> 0.001 mm
    p_micro = tmp_path / "micro.step"
    p_micro.write_text(
        _make_faceted_cube_step("#1=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MICRO.,.METRE.));"),
        encoding="utf-8",
    )
    tris_micro = read_assembly_step_parts(p_micro)["cube"][0]
    assert float(tris_micro[:, :, 0].max() - tris_micro[:, :, 0].min()) == pytest.approx(0.001, abs=1e-7)

    # 3. Orphan #1=MILLI must not hijack GLOBAL_UNIT_ASSIGNED_CONTEXT((#2=METRE))
    mixed_ctx = "\n".join(
        [
            "#1=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));",
            "#2=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT($,.METRE.));",
            "#3=(GEOMETRIC_REPRESENTATION_CONTEXT(3)GLOBAL_UNIT_ASSIGNED_CONTEXT((#2))REPRESENTATION_CONTEXT('part_m',''));",
        ]
    )
    p_ctx = tmp_path / "ctx_metre.step"
    p_ctx.write_text(_make_faceted_cube_step(mixed_ctx), encoding="utf-8")
    tris_ctx = read_assembly_step_parts(p_ctx)["cube"][0]
    assert float(tris_ctx[:, :, 0].max() - tris_ctx[:, :, 0].min()) == pytest.approx(1000.0, abs=1e-3)

    # 4. ISO 10303-21 /* ... */ comments, lowercase keywords, and space before '('
    for idx, kw in enumerate(
        [
            dict(
                unit_section="/* CAD export; author='O''Brien' */\n#1=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));",
                extra_prefix="/* pt */ ",
            ),
            dict(unit_section="#1=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));", lowercase=True),
            dict(unit_section="#1=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));", space_before_paren=True),
        ]
    ):
        sp = tmp_path / f"lex_{idx}.step"
        sp.write_text(_make_faceted_cube_step(**kw), encoding="utf-8")
        parts = read_assembly_step_parts(sp)
        assert len(parts) == 1
        assert parts["cube"][0].shape == (12, 3, 3)

    # 5. Analytic MANIFOLD_SOLID_BREP fallback via _tessellate_step_parts_via_ocp (deterministic stub + live OCP if installed)
    analytic_stub_step = tmp_path / "analytic_stub.step"
    analytic_stub_step.write_text(
        "\n".join(
            [
                "ISO-10303-21;",
                "HEADER;",
                "FILE_DESCRIPTION(('analytic'),'2;1');",
                "FILE_NAME('stub.step','2026-01-01',('a'),('b'),'p','p','');",
                "FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));",
                "ENDSEC;",
                "DATA;",
                "#1=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));",
                "#10=CLOSED_SHELL('',(#11));",
                "#11=ADVANCED_FACE('',(#12),#13,.T.);",
                "#20=MANIFOLD_SOLID_BREP('analytic_box',#10);",
                "ENDSEC;",
                "END-ISO-10303-21;",
            ]
        ),
        encoding="utf-8",
    )
    box_mesh = build_solid_mesh(Box3D(kind="box", width=40.0, depth=30.0, height=20.0, source_id="b"))
    box_tris = box_mesh.vertices[box_mesh.faces]
    v0, v1, v2 = box_tris[:, 0], box_tris[:, 1], box_tris[:, 2]
    n_raw = np.cross(v1 - v0, v2 - v0)
    n_unit = n_raw / np.maximum(np.linalg.norm(n_raw, axis=1, keepdims=True), 1e-12)

    try:
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
        from OCP.Interface import Interface_Static
        from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

        has_ocp = True
    except ImportError:
        has_ocp = False

    if has_ocp:
        ocp_step = tmp_path / "ocp_box_100x50x20.step"
        Interface_Static.SetCVal_s("write.step.unit", "MM")
        writer = STEPControl_Writer()
        writer.Transfer(BRepPrimAPI_MakeBox(100.0, 50.0, 20.0).Shape(), STEPControl_AsIs)
        writer.Write(str(ocp_step))
        aparts = read_assembly_step_parts(ocp_step)
        assert len(aparts) == 1
        first_tris = next(iter(aparts.values()))[0]
        assert first_tris.shape[0] == 12
        assert float(first_tris[:, :, 0].max() - first_tris[:, :, 0].min()) == pytest.approx(100.0, abs=1e-3)
        loaded_m = load_3d_mesh_from_file(ocp_step)
        assert len(loaded_m.faces) == 12
    else:
        monkeypatch.setattr(
            "cad_skill_core.modeling3d.exporters._tessellate_step_parts_via_ocp",
            lambda _path, fallback_names=(): {(fallback_names[0] if fallback_names else "part_1"): (box_tris, n_unit)},
        )
        aparts = read_assembly_step_parts(analytic_stub_step)
        assert "analytic_box" in aparts
        assert aparts["analytic_box"][0].shape[0] == 12
        loaded_m = load_3d_mesh_from_file(analytic_stub_step)
        assert len(loaded_m.faces) == 12


def test_r8_p1_16_and_p2_4a_assembly_compound_prompts_and_fixture_guardrails(tmp_path: Path) -> None:
    r1 = propagate_generalized_assembly_change(
        tmp_path / "asm_1",
        assembly_family="flange_bolted_joint",
        change_prompt="法兰外径220mm，螺栓数->12个",
    )
    assert r1["status"] == "passed", r1["failure_reasons"]
    assert r1["config"]["outer_diameter"] == pytest.approx(220.0)
    assert r1["config"]["bolt_count"] == 12

    r2 = propagate_generalized_assembly_change(
        tmp_path / "asm_2",
        assembly_family="flange_bolted_joint",
        change_prompt="法兰外径220mm，加4个螺栓",
    )
    assert r2["status"] == "passed", r2["failure_reasons"]
    assert r2["config"]["outer_diameter"] == pytest.approx(220.0)
    assert r2["config"]["bolt_count"] == 12

    r3 = propagate_generalized_assembly_change(
        tmp_path / "asm_3",
        assembly_family="flange_bolted_joint",
        change_prompt="把螺栓M12升级为M16并改为12个",
    )
    assert r3["status"] == "passed", r3["failure_reasons"]
    assert r3["config"]["fastener_size"] == "M16"
    assert r3["config"]["bolt_count"] == 12

    with pytest.raises(ValueError, match="4 孔"):
        parse_fixture_change_request(DrillingJigConfig(), change_prompt="底板增加 20 个孔")

    res_replay = propagate_fixture_engineering_change(
        tmp_path / "fix_ok",
        change_prompt="",
        parameter_updates={"fastener_size": "M10", "base_thickness": 25.0},
    )
    assert res_replay["status"] == "passed", res_replay["failure_reasons"]

    with pytest.raises(ValueError, match="nonexistent_param"):
        propagate_fixture_engineering_change(
            tmp_path / "fix_unk",
            change_prompt="",
            parameter_updates={"nonexistent_param": 999.0},
        )


def test_r8_p1_17_spec_compiler_counterbore_supplemental_clause_order_and_syntaxes() -> None:
    # 1. supplemental_text counterbore must not overwrite through-hole diameter
    sp_supp = compile_spec_from_fragments(
        [_frag("轴承座：底板长160，底板宽100，总高90，轴承孔Φ40H7，材料 HT250")],
        supplemental_text="安装孔 4×Φ12，沉孔 4×Φ18深6",
    )
    assert sp_supp.validation.conflicts == []
    assert sp_supp.geometry.parameters["drawing_readiness"] == "fit_ready"
    assert sp_supp.geometry.parameters["hole_diameter"] == pytest.approx(12.0)
    assert sp_supp.geometry.parameters["counterbore_diameter"] == pytest.approx(18.0)
    assert sp_supp.geometry.parameters["counterbore_depth"] == pytest.approx(6.0)

    # 2. Reversed clause "沉孔 Φ18，4×Φ12" must not steal 4 as cb_depth or erase through-holes
    sp_rev = compile_spec_from_fragments(
        [_frag("轴承座：底板长160，底板宽100，总高90，沉孔 Φ18，4×Φ12，材料 HT250")]
    )
    assert sp_rev.validation.conflicts == []
    assert sp_rev.geometry.parameters["hole_count"] == 4
    assert sp_rev.geometry.parameters["hole_diameter"] == pytest.approx(12.0)
    assert sp_rev.geometry.parameters["counterbore_diameter"] == pytest.approx(18.0)
    assert sp_rev.geometry.parameters.get("counterbore_depth") is None

    # 3. Full counterbore notation variants (including C-BORE Φ18x6 without fake ISO zone 'x6')
    for txt in [
        "轴承座：底板长160，底板宽100，总高90，安装孔 4×Φ12 / 4×Φ18深6，材料 HT250",
        "轴承座：底板长160，底板宽100，总高90，4-Φ12，沉孔 4-Φ18深6，材料 HT250",
        "轴承座：底板长160，底板宽100，总高90，4×Φ12 ⌴Φ18深6，材料 HT250",
        "Bearing block: base 160x100, height 90, 4xΦ12 C-BORE Φ18x6",
        r"轴承座：底板长160，底板宽100，总高90，4×Φ12\P沉孔 4×Φ18深6",
    ]:
        sp = compile_spec_from_fragments([_frag(txt)])
        pr = sp.geometry.parameters
        assert sp.validation.conflicts == [], txt
        assert pr["hole_count"] == 4, txt
        assert pr["hole_diameter"] == pytest.approx(12.0), txt
        assert pr["counterbore_diameter"] == pytest.approx(18.0), txt
        assert pr["counterbore_depth"] == pytest.approx(6.0), txt
        assert not pr.get("iso_tolerance_zones"), txt


def test_r8_p1_18_p1_19_and_p2_3_scale_dfm_gdt_iso286_and_stackup(tmp_path: Path) -> None:
    # 1. Scale detection: hyphenated codes preserved, section A-A ignored, TITLE_BLOCK beats DIM regardless of order
    for txt, exp_s in [
        ("GB-T 比例 1:5", 0.2),
        ("PART-A SCALE 1:2", 0.5),
        (r"DWG-NO: FL-A\P比例 1:5", 0.2),
        ("X-Y 支架 比例 2:1", 2.0),
    ]:
        d_sc = ezdxf.new("R2010", units=ezdxf.units.MM)
        d_sc.modelspace().add_mtext(txt, dxfattribs={"layer": "TEXT"})
        assert _detect_dxf_view_scale(d_sc) == pytest.approx(exp_s)

    d_ord = ezdxf.new("R2010", units=ezdxf.units.MM)
    d_ord.modelspace().add_text("1:1", dxfattribs={"layer": "DIM"})
    d_ord.modelspace().add_text("1:2", dxfattribs={"layer": "TITLE_BLOCK"})
    assert _detect_dxf_view_scale(d_ord) == pytest.approx(0.5)

    # 2. Thin-wall DFM: 4-LINE plate, r>25mm large bore, concave L-plate step, wrapped elliptical arc, single 1.5mm boss
    p_line = tmp_path / "line_plate.dxf"
    d_line = ezdxf.new("R2010", units=ezdxf.units.MM)
    for p0, p1 in [((0, 0), (100, 0)), ((100, 0), (100, 60)), ((100, 60), (0, 60)), ((0, 60), (0, 0))]:
        d_line.modelspace().add_line(p0, p1, dxfattribs={"layer": "OUTLINE"})
    d_line.modelspace().add_circle((5.2, 30.0), 5.0, dxfattribs={"layer": "OUTLINE"})
    d_line.saveas(p_line)
    rep_line = audit_mechanical_dfm(dxf_path=p_line)
    assert rep_line["status"] == "failed"
    assert any(i["code"] == "DFM_THIN_WALL_RISK" for i in rep_line["issues"])

    p_bore = tmp_path / "big_bore.dxf"
    d_bore = ezdxf.new("R2010", units=ezdxf.units.MM)
    d_bore.modelspace().add_lwpolyline([(0, 0), (100, 0), (100, 100), (0, 100)], close=True, dxfattribs={"layer": "OUTLINE"})
    d_bore.modelspace().add_circle((30.3, 50.0), 30.0, dxfattribs={"layer": "OUTLINE"})
    d_bore.saveas(p_bore)
    assert audit_mechanical_dfm(dxf_path=p_bore)["status"] == "failed"

    p_lplate = tmp_path / "concave_lplate.dxf"
    d_lp = ezdxf.new("R2010", units=ezdxf.units.MM)
    d_lp.modelspace().add_lwpolyline(
        [(0, 0), (100, 0), (100, 50), (50, 50), (50, 100), (0, 100)],
        close=True,
        dxfattribs={"layer": "OUTLINE"},
    )
    d_lp.modelspace().add_circle((40.0, 60.0), 6.0, dxfattribs={"layer": "OUTLINE"})
    d_lp.modelspace().add_circle((40.0, 60.0), 9.5, dxfattribs={"layer": "OUTLINE"})
    d_lp.saveas(p_lplate)
    assert audit_mechanical_dfm(dxf_path=p_lplate)["status"] == "failed"

    p_boss15 = tmp_path / "boss_15mm.dxf"
    d_b15 = ezdxf.new("R2010", units=ezdxf.units.MM)
    d_b15.modelspace().add_lwpolyline([(0, 0), (100, 0), (100, 100), (0, 100)], close=True, dxfattribs={"layer": "OUTLINE"})
    d_b15.modelspace().add_circle((50.0, 50.0), 4.0, dxfattribs={"layer": "OUTLINE"})
    d_b15.modelspace().add_circle((50.0, 50.0), 5.5, dxfattribs={"layer": "OUTLINE"})
    d_b15.saveas(p_boss15)
    assert audit_mechanical_dfm(dxf_path=p_boss15, min_wall_thickness_mm=2.0)["status"] == "failed"

    for hx, exp_status in [(65.5, "failed"), (25.5, "passed")]:
        p_ea = tmp_path / f"ell_arc_{hx}.dxf"
        d_ea = ezdxf.new("R2010", units=ezdxf.units.MM)
        d_ea.modelspace().add_lwpolyline([(0, 0), (120, 0), (120, 100), (0, 100)], close=True, dxfattribs={"layer": "OUTLINE"})
        d_ea.modelspace().add_ellipse(
            center=(50.0, 50.0),
            major_axis=(20.0, 0.0),
            ratio=0.5,
            start_param=1.5 * math.pi,
            end_param=0.5 * math.pi,
            dxfattribs={"layer": "OUTLINE"},
        )
        d_ea.modelspace().add_circle((hx, 50.0), 4.0, dxfattribs={"layer": "OUTLINE"})
        d_ea.saveas(p_ea)
        assert audit_mechanical_dfm(dxf_path=p_ea)["status"] == exp_status

    # 3. AutoCAD TOLERANCE {\Fgdt;n/m/l} modifiers preserve datum A and catch undefined datum Z
    p_gdt = tmp_path / "gdt_mmc.dxf"
    d_gdt = ezdxf.new("R2010", units=ezdxf.units.MM)
    d_gdt.modelspace().add_text("A", dxfattribs={"layer": "TEXT", "insert": (10.0, 10.0), "height": 3.5})
    d_gdt.modelspace().add_lwpolyline([(7.0, 7.0), (13.0, 7.0), (13.0, 13.0), (7.0, 13.0)], close=True, dxfattribs={"layer": "DIM"})
    d_gdt.modelspace().new_entity(
        "TOLERANCE",
        {"insert": (40.0, 40.0), "content": r"{\Fgdt;b}%%v{\Fgdt;n}0.05{\Fgdt;m}%%vA{\Fgdt;m}", "layer": "DIM"},
    )
    d_gdt.modelspace().new_entity(
        "TOLERANCE",
        {"insert": (80.0, 40.0), "content": r"{\Fgdt;j}%%v{\Fgdt;n}0.05{\Fgdt;m}%%vZ{\Fgdt;m}", "layer": "DIM"},
    )
    d_gdt.saveas(p_gdt)
    rep_gdt = audit_fit_and_gdt_on_dxf(p_gdt)
    frames = rep_gdt["gdt_frames"]
    assert [f["datum_refs"] for f in frames] == [["A"], ["Z"]]
    assert all("position" not in str(f["tolerance_text"]) for f in frames)
    assert [i["code"] for i in rep_gdt["issues"]] == ["GDT_UNDEFINED_DATUM_REF"]

    # 4. ISO 286 rejects b/B for D <= 1.0 mm; stackup fails on RSS breach & preserves non-positive cpk
    for bad_zone in ("b9", "B9", "b11", "B12"):
        with pytest.raises(ValueError):
            lookup_iso286_limit_deviations(1.0, bad_zone)

    st_rss_fail = analyze_tolerance_stackup_1d(
        [
            {"name": "A", "nominal_mm": 10.0, "plus_minus_mm": 0.05, "direction": 1.0, "cpk": 0.5},
            {"name": "B", "nominal_mm": 10.0, "plus_minus_mm": 0.05, "direction": 1.0, "cpk": 0.5},
        ],
        target_min_mm=19.88,
        target_max_mm=20.12,
    )
    assert st_rss_fail["worst_case"]["passed"] is True
    assert st_rss_fail["rss_3sigma"]["passed"] is False
    assert st_rss_fail["status"] == "failed"

    st_neg = analyze_tolerance_stackup_1d(
        [{"name": "A", "nominal_mm": 10.0, "plus_minus_mm": 0.05, "direction": 1.0, "cpk": -2.0}],
        target_min_mm=9.90,
        target_max_mm=10.10,
    )
    assert st_neg["sensitivity_ranking"][0]["cpk"] == pytest.approx(-2.0)
    assert st_neg["rss_3sigma"]["passed"] is False
    assert st_neg["status"] == "failed"


def test_r8_p1_20_large_flange_3d_ray_parity_fixture_scale_and_hlr_depth_eps(tmp_path: Path) -> None:
    # 1. OD=420, BCD=320, 12-bolt flange joint passes 3D collision audit without grazing ray parity desync
    res_fl = propagate_generalized_assembly_change(
        tmp_path / "big_flange",
        assembly_family="flange_bolted_joint",
        parameter_updates={
            "outer_diameter": 420.0,
            "bore_diameter": 180.0,
            "bolt_circle_diameter": 320.0,
            "hub_diameter": 220.0,
            "bolt_count": 12,
        },
    )
    assert res_fl["status"] == "passed", res_fl["failure_reasons"]

    # 2. Oversized 360x240 jig auto-scales to 1:2 on A2 and passes reopened 2D readback
    res_jig = propagate_fixture_engineering_change(
        tmp_path / "big_jig",
        change_prompt="",
        parameter_updates={
            "base_width": 360.0,
            "base_depth": 240.0,
            "hole_pitch_x": 300.0,
            "hole_pitch_y": 180.0,
        },
    )
    assert res_jig["status"] == "passed", res_jig["failure_reasons"]
    assert res_jig["failure_reasons"] == []

    # 3. 500 mm deep assembly with 0.3 mm solid front shield plate does not leak rear edges onto OUTLINE
    rear = build_solid_mesh(Box3D(kind="box", width=20.0, depth=500.0, height=20.0, source_id="rear"))
    shield = build_solid_mesh(Box3D(kind="box", width=60.0, depth=0.3, height=60.0, source_id="shield"))
    rear_v = rear.vertices + np.array([0.0, 250.0, -10.0], dtype=np.float64)
    shield_v = shield.vertices + np.array([0.0, -0.15, -30.0], dtype=np.float64)
    combined = SolidMesh3D(
        vertices=np.vstack([rear_v, shield_v]),
        faces=np.vstack([rear.faces, shield.faces + len(rear_v)]),
        expected_bbox_mm=(60.0, 500.3, 60.0),
        expected_volume_mm3=rear.expected_volume_mm3 + shield.expected_volume_mm3,
    )
    hlr_ents = project_mesh_view_hlr(combined, "front", source_id="hlr-shield")
    leaked = [
        e
        for e in hlr_ents
        if e.layer == "OUTLINE"
        and e.kind == "line"
        and 15.0 <= min(e.start[0], e.end[0])
        and max(e.start[0], e.end[0]) <= 45.0
        and 15.0 <= min(e.start[1], e.end[1])
        and max(e.start[1], e.end[1]) <= 45.0
    ]
    assert leaked == []
    assert sum(1 for e in hlr_ents if e.layer == "HIDDEN") >= 4


def test_r8_p1_21_and_p2_2_enterprise_pack_center_linetype_titleblock_and_audit(tmp_path: Path) -> None:
    pack_zip = tmp_path / "corp.cad-pack.zip"
    create_enterprise_pack(pack_zip, pack_id="corp-v1", organization_name="ACME重工设计院", org_code="ACME")

    d_src = ezdxf.new("R2010")
    d_src.modelspace().add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    d_src.modelspace().add_lwpolyline([(25, 10), (410, 10), (410, 287), (25, 287)], close=True)
    p_src = tmp_path / "src.dxf"
    d_src.saveas(p_src)

    p_app = tmp_path / "applied.dxf"
    apply_enterprise_pack_to_dxf(p_src, pack_zip, p_app)
    d_app = ezdxf.readfile(p_app)
    center_dashes = [t.value for t in d_app.linetypes.get("CENTER").pattern_tags.tags if t.code == 49]
    assert len(center_dashes) == 4
    assert audit_against_enterprise_pack(p_app, pack_zip)["passed"] is True

    # Tampered layers, lw, linetype, and font must fail compliance gate
    d_bad = ezdxf.readfile(p_app)
    d_bad.layers.remove("HIDDEN")
    d_bad.layers.get("OUTLINE").dxf.lineweight = 5
    d_bad.layers.get("OUTLINE").dxf.linetype = "HIDDEN"
    d_bad.styles.get("ENT_STD_TEXT").dxf.font = "ComicSansMS.ttf"
    d_bad.styles.get("ENT_STD_TEXT").dxf.bigfont = ""
    p_bad = tmp_path / "bad.dxf"
    d_bad.saveas(p_bad)
    rep_bad = audit_against_enterprise_pack(p_bad, pack_zip)
    assert rep_bad["passed"] is False
    bad_codes = {i["code"] for i in rep_bad["issues"]}
    assert {
        "MISSING_ENTERPRISE_LAYER",
        "ENTERPRISE_LAYER_LINEWEIGHT_MISMATCH",
        "ENTERPRISE_LAYER_LINETYPE_MISMATCH",
        "ENTERPRISE_TEXT_STYLE_FONT_MISMATCH",
    } <= bad_codes

    # Narrow 5mm left margin countersign overlap inside frame must fail audit
    d_nar = ezdxf.new("R2010")
    d_nar.modelspace().add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "FRAME"})
    d_nar.modelspace().add_lwpolyline([(5, 10), (410, 10), (410, 287), (5, 287)], close=True, dxfattribs={"layer": "FRAME"})
    d_nar.modelspace().add_lwpolyline([(6, 220), (20, 220), (20, 270), (6, 270)], close=True, dxfattribs={"layer": "OUTLINE"})
    p_nar = tmp_path / "narrow.dxf"
    d_nar.saveas(p_nar)
    p_nar_app = tmp_path / "narrow_app.dxf"
    apply_enterprise_pack_to_dxf(p_nar, pack_zip, p_nar_app)
    rep_nar = audit_against_enterprise_pack(p_nar_app, pack_zip)
    assert rep_nar["passed"] is False

    # Custom 100x30 title block scaled inside [-100, 0] x [0, 30] + quote in block_name sanitized
    pack_custom = tmp_path / "custom.cad-pack.zip"
    with zipfile.ZipFile(pack_zip, "r") as zin, zipfile.ZipFile(pack_custom, "w") as zout:
        for item in zin.infolist():
            raw_b = zin.read(item.filename)
            if item.filename == "manifest.json":
                man = json.loads(raw_b.decode("utf-8"))
                man["title_block"].update({"width_mm": 100.0, "height_mm": 30.0, "block_name": 'TB_12"_REV'})
                raw_b = json.dumps(man, ensure_ascii=False).encode("utf-8")
            zout.writestr(item.filename, raw_b)
    p_cust_out = tmp_path / "cust_out.dxf"
    apply_enterprise_pack_to_dxf(p_src, pack_custom, p_cust_out)
    d_cust = ezdxf.readfile(p_cust_out)
    blk = d_cust.blocks.get("TB_12_REV")
    xs_b: list[float] = []
    ys_b: list[float] = []
    for ent in blk:
        if ent.dxftype() == "LINE":
            xs_b.extend([ent.dxf.start.x, ent.dxf.end.x])
            ys_b.extend([ent.dxf.start.y, ent.dxf.end.y])
        elif ent.dxftype() == "LWPOLYLINE":
            for pt in ent.get_points("xy"):
                xs_b.append(pt[0])
                ys_b.append(pt[1])
        elif ent.dxftype() in {"TEXT", "ATTDEF"}:
            xs_b.append(ent.dxf.insert.x)
            ys_b.append(ent.dxf.insert.y)
    assert min(xs_b) >= -100.1
    assert max(ys_b) <= 30.1


def test_r8_p2_1_and_p2_4b_blind_hubbed_flange_het_box_holes_and_repair_flip() -> None:
    def _wrap_3d(body):
        return Model3DSpec(
            schema_version="1.0",
            project=Project3D(name="QA Part", drawing_number="QA-001"),
            material=SourcedMaterial3D(text="45钢", source_id=body.source_id),
            body=body,
            provenance=[Provenance3D(id=body.source_id, file="qa.txt", locator="L1", confidence=1.0)],
            validation=Validation3D(),
        )

    for hole_cnt, bcd, hd in [(4, 105.0, 12.0), (0, 0.0, 0.0)]:
        fl = Flange3D(
            kind="flange_3d",
            outer_diameter=140.0,
            bore_diameter=0.0,
            thickness=18.0,
            bolt_circle_diameter=bcd,
            hole_count=hole_cnt,
            hole_diameter=hd,
            hub_diameter=70.0,
            hub_height=24.0,
            source_id="fl-blind",
        )
        proj = project_model3d_to_drawing_spec(_wrap_3d(fl))
        hatches = [
            proj.geometry.entities[i]
            for i in proj.geometry.view_entity_indices["front"]
            if proj.geometry.entities[i].kind == "hatch"
        ]
        assert len(hatches) >= 1
        assert max(max(p[1] for p in h.boundary) for h in hatches) == pytest.approx(42.0)

    box_het = Box3D(
        kind="box",
        width=120.0,
        depth=80.0,
        height=20.0,
        through_holes=[(-30.0, 0.0, 10.0), (0.0, 0.0, 16.0), (30.0, 0.0, 22.0)],
        source_id="bx-het",
    )
    proj_box = project_model3d_to_drawing_spec(_wrap_3d(box_het))
    hole_dims = [(d.prefix, d.value) for d in proj_box.dimensions if d.kind == "diameter"]
    assert hole_dims == [("⌀", 10.0), ("⌀", 16.0), ("⌀", 22.0)]

    vb = Bounds(50.0, 50.0, 150.0, 150.0)
    printable = Bounds(25.0, 10.0, 410.0, 287.0)
    ann_top = AnnotationLayout(
        annotation_id="dim-top",
        kind="dimension",
        text="100",
        layer="DIM",
        style="normal",
        bounds=Bounds(50.0, 150.0, 150.0, 284.5),
        points=((50.0, 150.0), (150.0, 280.0)),
        owner_view="front",
        dim_kind="aligned",
        radius=50.0,
    )
    ann_left = AnnotationLayout(
        annotation_id="dim-left",
        kind="dimension",
        text="100",
        layer="DIM",
        style="normal",
        bounds=Bounds(26.0, 50.0, 50.0, 150.0),
        points=((50.0, 50.0), (30.0, 150.0)),
        owner_view="front",
        dim_kind="vertical",
        radius=150.0,
    )
    plan = LayoutPlan(
        sheet_bounds=Bounds(0.0, 0.0, 420.0, 297.0),
        printable_bounds=printable,
        title_block_bounds=Bounds(230.0, 10.0, 410.0, 66.0),
        technical_note_bounds=Bounds(25.0, 10.0, 220.0, 40.0),
        parts_list=PartsListLayout(bounds=Bounds(230.0, 66.0, 410.0, 90.0), rows=()),
        views=(
            ViewLayout(
                name="front",
                bounds=vb,
                label="FRONT",
                source_bounds=vb,
                geometry_bounds=vb,
                source_indices=(),
                scale=1.0,
                translation=(0.0, 0.0),
                annotation_bounds=vb,
                source_handles=(),
            ),
        ),
        annotations=(ann_top, ann_left),
        text_height_mm=3.5,
        dimension_gap_mm=5.0,
        dimension_text_height_mm=3.5,
        dimension_arrow_size_mm=3.5,
        layer_styles={},
        text_styles={},
    )
    adj_top = _apply_dimension_adjustment(ann_top, plan, {"track_offset": 15.0, "flip_side": 0.0})
    assert adj_top.bounds.max_y <= printable.max_y
    assert adj_top.bounds.min_y >= printable.min_y

    adj_left = _apply_dimension_adjustment(ann_left, plan, {"track_offset": 15.0, "flip_side": 0.0})
    assert adj_left.bounds.min_x >= printable.min_x
    assert adj_left.bounds.max_x <= printable.max_x
