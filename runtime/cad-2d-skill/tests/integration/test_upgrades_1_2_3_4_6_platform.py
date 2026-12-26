"""End-to-end verification for Platform Upgrades 1, 2, 3, 4, and 6."""

from __future__ import annotations

from dataclasses import replace
import http.server
import json
from pathlib import Path
import shutil
import subprocess
import threading
import zlib

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core.cad_drivers.vector_pdf_delivery import (
    export_dxf_vector_pdf_with_ctb,
    load_ctb_plot_styles,
)
from cad_skill_core.cli import main as cli_main
from cad_skill_core.documents.extract import extract_sources
from cad_skill_core.documents.semantic_parser import try_llm_semantic_brief_supplement
from cad_skill_core.documents.spec_compiler import compile_spec_from_fragments
from cad_skill_core.fonts.models import ResolvedFont, ResolvedFontRun
from cad_skill_core.geometry.dxf_writer import write_dxf
from cad_skill_core.layout import (
    AnnotationLayout,
    Bounds,
    apply_annotations,
    pack_linear_dimension_lanes,
    plan_layout,
)
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.mcp.studio_ui import render_studio_html
from cad_skill_core.modeling3d import (
    compile_model3d_from_text,
    probe_brep_backend,
    run_3d_task,
)
from cad_skill_core.rendering.vector_scene import extract_dxf_vector_scene
from cad_skill_core.revision.common import RevisionError, snapshot_modelspace
from cad_skill_core.revision.ir_engine import execute_revision_ir
from cad_skill_core.revision.nl_revise import execute_nl_region_revision
from cad_skill_core.schema.models import DrawingSpec
from cad_skill_core.standards.profile import load_standard
from tests.helpers import RUNTIME_ROOT

PROFILE_PATH = RUNTIME_ROOT / "knowledge/standards/gb-mechanical.yaml"


def _resolved_fonts() -> dict[str, ResolvedFont]:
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


def test_upgrade_1_brep_solids_nl_compiler_and_external_3d_hlr_section_projection(tmp_path: Path) -> None:
    backend_info = probe_brep_backend()
    assert backend_info["active_engine"] in {"build123d-ocp", "numpy-manifold-csg-kernel"}

    # 1. Compile and build all 4 freeform/CSG B-Rep solid families from Chinese briefs
    briefs = [
        ("loft_3d", "项目名称：天圆地方放样过渡接头\n材料：304不锈钢\n长110 宽76 外径56 高64 内孔26 圆角8"),
        ("sweep_3d", "项目名称：空间扫掠90度高压弯管\n材料：20钢\n外径36 内径24 宽88 圆角42"),
        ("shell_3d", "项目名称：电控盒薄壁抽壳壳体\n材料：ADC12铝合金\n长120 宽80 高46 壁厚4 圆角6"),
        ("boolean_csg_3d", "项目名称：正交相贯圆角三通阀体\n材料：WCB铸钢\n长110 外径56 止口直径40 内孔24 圆角5.5"),
    ]
    step_for_hlr: Path | None = None
    stl_for_hlr: Path | None = None

    for expected_kind, text in briefs:
        spec3d = compile_model3d_from_text(text)
        assert spec3d.body.kind == expected_kind
        out_dir = tmp_path / expected_kind
        res = run_3d_task(spec3d, out_dir, with_2d_sheet=True, circle_segments=48)
        assert res["status"] == "passed", f"{expected_kind} failed 3D audit: {res}"
        audit = res["audit_3d"]
        assert audit["watertight"] is True
        assert audit["open_boundary_edges"] == 0
        assert audit["degenerate_faces"] == 0
        art_by_name = {a["name"]: Path(a["path"]) for a in res["artifacts"]}
        assert art_by_name["model.glb"].is_file()
        assert art_by_name["model.step"].is_file()
        assert art_by_name["sheet2d.dxf"].is_file()
        if expected_kind == "loft_3d":
            step_for_hlr = art_by_name["model.step"]
        elif expected_kind == "boolean_csg_3d":
            stl_for_hlr = art_by_name["model.stl"]

    assert step_for_hlr is not None and stl_for_hlr is not None

    # 2. CLI `cad-skill project-3d` from external STEP with half-section & HLR
    hlr_cli_out = tmp_path / "hlr_from_step"
    rc = cli_main(
        [
            "project-3d",
            str(step_for_hlr),
            "--out",
            str(hlr_cli_out),
            "--section",
            "half",
            "--title",
            "外部STEP消隐半剖三视图",
            "--json",
        ]
    )
    assert rc == 0
    hlr_dxf = hlr_cli_out / "projected_2d.dxf"
    assert hlr_dxf.is_file()
    doc_step = ezdxf.readfile(hlr_dxf)
    layers_step = {str(e.dxf.layer) for e in doc_step.modelspace()}
    assert {"OUTLINE", "HATCH", "DIM"} <= layers_step
    assert any(e.dxftype() == "HATCH" for e in doc_step.modelspace())

    # 3. HTTP `POST /api/v1/tasks/project-3d` from external STL with full-section & HLR
    app = create_mcp_http_app(workspace_root=tmp_path)
    client = TestClient(app)
    resp = client.post(
        "/api/v1/tasks/project-3d",
        json={
            "input_3d_path": str(stl_for_hlr),
            "section_mode": "full",
            "project_name": "三通阀体全剖消隐工程图",
        },
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["status"] in {"passed", "partial"}
    http_dxf = Path(payload["dxf_path"])
    assert http_dxf.is_file()
    doc_stl = ezdxf.readfile(http_dxf)
    msp_stl = list(doc_stl.modelspace())
    assert any(e.dxf.layer == "OUTLINE" for e in msp_stl)
    assert any(e.dxf.layer == "HIDDEN" for e in msp_stl)
    assert any(e.dxftype() == "HATCH" for e in msp_stl)


def test_upgrade_2_context_aware_table_unrolling_colloquial_superlatives_and_llm_guard(tmp_path: Path) -> None:
    # 1. Non-standard multi-column Markdown table with units in headers (`cm`), `"同上"` continuation,
    #    Chinese numerals (`六个`), and workshop colloquialisms (`45号钢`)
    brief_md = tmp_path / "workshop_table_brief.md"
    brief_md.write_text(
        "\n".join(
            [
                "# 车间非标法兰盘技术单",
                "| 材质 | 外径(cm) | 通孔(cm) | 厚度(mm) | 节圆直径(cm) |",
                "| --- | --- | --- | --- | --- |",
                "| 45号钢 | 16 | 5 | 22 | 11.8 |",
                "| 同上 | 同上 | 同上 | 同上 | 同上 |",
                "- 盘面均布六个直径14毫米沉头眼",
                "- 技术要求：配合端面粗糙度 Ra 3.2，锐边倒钝去毛刺。",
            ]
        ),
        encoding="utf-8",
    )
    frags = extract_sources([brief_md])
    spec = compile_spec_from_fragments(frags)
    assert spec.validation.readiness == "fit_ready", spec.validation.model_dump()
    gp = spec.geometry.parameters
    assert float(gp["outer_diameter"]) == pytest.approx(160.0)
    assert float(gp["bore_diameter"]) == pytest.approx(50.0)
    assert float(gp["thickness"]) == pytest.approx(22.0)
    assert float(gp["bolt_circle_diameter"]) == pytest.approx(118.0)
    assert int(gp["hole_count"]) == 6
    assert float(gp["hole_diameter"]) == pytest.approx(14.0)

    # 2. Live-canvas spatial/size superlative coreference + relative hole delta in `nl_revise`
    plate_dxf = tmp_path / "multi_hole_plate.dxf"
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (160, 0), (160, 90), (0, 90)], close=True, dxfattribs={"layer": "OUTLINE"})
    c_left = msp.add_circle((25.0, 45.0), radius=6.0, dxfattribs={"layer": "OUTLINE"})   # ⌀12 leftmost
    c_mid = msp.add_circle((80.0, 45.0), radius=10.0, dxfattribs={"layer": "OUTLINE"})   # ⌀20 largest
    c_tiny = msp.add_circle((135.0, 45.0), radius=3.5, dxfattribs={"layer": "OUTLINE"})  # ⌀7 smallest
    h_left, h_mid, h_tiny = str(c_left.dxf.handle), str(c_mid.dxf.handle), str(c_tiny.dxf.handle)
    doc.saveas(plate_dxf)

    out_step1 = tmp_path / "rev_step1"
    rep1 = execute_nl_region_revision(plate_dxf, out_step1, "把最左边的孔扩大 4 毫米")
    assert rep1["status"] == "applied"
    d1 = ezdxf.readfile(rep1["output_path"])
    by_h1 = {str(e.dxf.handle): e for e in d1.modelspace() if e.dxftype() == "CIRCLE"}
    assert float(by_h1[h_left].dxf.radius) == pytest.approx(8.0)   # ⌀12 + 4mm = ⌀16 -> R8
    assert float(by_h1[h_mid].dxf.radius) == pytest.approx(10.0)   # untouched
    assert float(by_h1[h_tiny].dxf.radius) == pytest.approx(3.5)   # untouched

    out_step2 = tmp_path / "rev_step2"
    rep2 = execute_nl_region_revision(Path(rep1["output_path"]), out_step2, "删除最小的圆")
    assert rep2["status"] in {"applied", "passed"}
    d2 = ezdxf.readfile(rep2["output_path"])
    by_h2 = {str(e.dxf.handle): e for e in d2.modelspace() if e.dxftype() == "CIRCLE"}
    assert h_tiny not in by_h2
    assert set(by_h2.keys()) == {h_left, h_mid}

    # 3. Anti-hallucination filter on optional OpenAI-compatible LLM adapter
    source_text = "做一个圆盘外圈180中间通眼60"
    received: list[tuple[str, str]] = []

    class _MockLLMHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            # Closing a socket with unread POST data can reset the response on Windows.
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, request["messages"][-1]["content"]))
            body = json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "part_family": "flange",
                                        "parameters": {
                                            "outer_diameter": 180.0,       # grounded in source ("180")
                                            "bore_diameter": 60.0,         # grounded in source ("60")
                                            "bolt_circle_diameter": 999.0, # HALLUCINATED! Not in source!
                                        },
                                    }
                                )
                            }
                        }
                    ]
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return

    srv = http.server.HTTPServer(("127.0.0.1", 0), _MockLLMHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        llm_res = try_llm_semantic_brief_supplement(
            source_text,
            api_key="test-local-key",
            base_url=f"http://127.0.0.1:{srv.server_port}/v1",
            timeout_sec=3.0,
        )
    finally:
        srv.shutdown()
        srv.server_close()

    assert received == [("/v1/chat/completions", source_text)]
    assert llm_res is not None
    assert llm_res["parameters"]["outer_diameter"] == pytest.approx(180.0)
    assert llm_res["parameters"]["bore_diameter"] == pytest.approx(60.0)
    assert "bolt_circle_diameter" not in llm_res["parameters"], "Hallucinated number 999.0 must be rejected!"


def test_upgrade_3_dynamic_blocks_xref_proxy_paperspace_viewports_and_opensource_ctb_pdf(tmp_path: Path) -> None:
    # 1. Dynamic block (`*U1` with `AcDbBlockRepresentation` XDictionary): surgical single-instance edit
    dyn_dxf = tmp_path / "dynamic_blocks.dxf"
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    blk = doc.blocks.new(name="*U1")
    blk.add_lwpolyline([(-20, -20), (20, -20), (20, 20), (-20, 20)], close=True, dxfattribs={"layer": "OUTLINE"})
    blk.add_circle((0.0, 0.0), radius=7.0, dxfattribs={"layer": "OUTLINE"})  # ⌀14
    msp = doc.modelspace()
    ins1 = msp.add_blockref("*U1", (40.0, 50.0), dxfattribs={"layer": "OUTLINE"})
    xdict1 = ins1.new_extension_dict()
    xdict1.add_placeholder("AcDbBlockRepresentation")
    ins2 = msp.add_blockref("*U1", (130.0, 50.0), dxfattribs={"layer": "OUTLINE"})
    xdict2 = ins2.new_extension_dict()
    xdict2.add_placeholder("AcDbBlockRepresentation")
    h_ins1, h_ins2 = str(ins1.dxf.handle).upper(), str(ins2.dxf.handle).upper()
    doc.saveas(dyn_dxf)

    dyn_out = tmp_path / "dyn_revised"
    rep_dyn = execute_nl_region_revision(
        dyn_dxf,
        dyn_out,
        "孔径改为 24",
        candidate_handles=[h_ins1],
        block_edit_mode="single_instance",
    )
    assert rep_dyn["status"] == "applied"
    reopened_dyn = ezdxf.readfile(rep_dyn["output_path"])
    msp_dyn = list(reopened_dyn.modelspace())
    # ins2 must still point to original `*U1` with R=7 (⌀14), while materialized `ins1` circle has R=12 (⌀24)
    still_ins2 = next(e for e in msp_dyn if str(e.dxf.handle).upper() == h_ins2)
    assert still_ins2.dxftype() == "INSERT" and still_ins2.dxf.name == "*U1"
    orig_blk_circle = next(e for e in reopened_dyn.blocks.get("*U1") if e.dxftype() == "CIRCLE")
    assert float(orig_blk_circle.dxf.radius) == pytest.approx(7.0)
    top_circles = [e for e in msp_dyn if e.dxftype() == "CIRCLE"]
    assert len(top_circles) == 1 and float(top_circles[0].dxf.radius) == pytest.approx(12.0)

    # 2. External Reference (`Xref`) read-only Studio mounting + fail-closed edit protection + PaperSpace multi-viewport
    xref_file = tmp_path / "site_grid_xref.dxf"
    xr_doc = ezdxf.new("R2010")
    xr_doc.modelspace().add_line((0, 0), (200, 0), dxfattribs={"layer": "AXIS"})
    xr_doc.modelspace().add_circle((100, 60), radius=18.0, dxfattribs={"layer": "AXIS"})
    xr_doc.saveas(xref_file)

    host_dxf = tmp_path / "host_with_xref_and_viewports.dxf"
    hdoc = ezdxf.new("R2010")
    hdoc.header["$INSUNITS"] = 4
    xr_blk = hdoc.blocks.new(name="SITE_GRID", dxfattribs={"flags": 4, "xref_path": "site_grid_xref.dxf"})
    hmsp = hdoc.modelspace()
    xr_ins = hmsp.add_blockref("SITE_GRID", (0.0, 0.0), dxfattribs={"layer": "0"})
    xr_handle = str(xr_ins.dxf.handle).upper()
    part_poly = hmsp.add_lwpolyline([(20, 20), (120, 20), (120, 80), (20, 80)], close=True, dxfattribs={"layer": "OUTLINE"})
    hmsp.add_circle((70, 50), radius=15.0, dxfattribs={"layer": "OUTLINE"})

    # Configure PaperSpace `Layout1` with two scaled viewports + sheet border
    layout1 = hdoc.layouts.get("Layout1")
    layout1.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "FRAME"})
    layout1.add_viewport(
        center=(115.0, 150.0),
        size=(160.0, 120.0),
        view_center_point=(70.0, 50.0, 0.0),
        view_height=120.0,  # 1:1 scale
    )
    layout1.add_viewport(
        center=(315.0, 150.0),
        size=(140.0, 100.0),
        view_center_point=(70.0, 50.0, 0.0),
        view_height=200.0,  # 1:2 detail overview scale
    )
    hdoc.saveas(host_dxf)

    scene_ms = extract_dxf_vector_scene(host_dxf, layout_name="Model", allowed_xref_roots=(tmp_path,))
    assert any(p["l"].startswith("XREF|site_grid_xref|") for p in scene_ms["primitives"])
    assert scene_ms["entities_meta"][xr_handle]["ro"] is True

    # Fail-closed edit guard on Xref handle
    with pytest.raises(RevisionError, match="外部参照"):
        execute_revision_ir(
            host_dxf,
            tmp_path / "xref_blocked_out",
            {"operations": [{"op": "delete_entities", "handles": [xr_handle]}]},
        )

    # PaperSpace multi-viewport extraction & Liang-Barsky clipping
    scene_ps = extract_dxf_vector_scene(host_dxf, layout_name="Layout1", allowed_xref_roots=(tmp_path,))
    assert scene_ps["active_layout"] == "Layout1"
    assert scene_ps["bounds_mm"] == [0.0, 0.0, 420.0, 297.0]
    ps_circles = [p for p in scene_ps["primitives"] if p["k"] == "circle"]
    # R=15 circle appears at 1:1 (R=15) in VP1 and 1:2 (R=7.5) in VP2!
    radii_ps = sorted(round(c["d"][2], 2) for c in ps_circles if c["l"] == "OUTLINE")
    assert 7.5 in radii_ps and 15.0 in radii_ps

    # 3. Binary zlib AutoCAD `.ctb` parser + `driver_preference="opensource"` vector PDF closed-loop acceptance
    ctb_body = (
        'plot_style{\n'
        ' 0{\n  color=-16777216\n  lineweight=1\n }\n'
        ' 6{\n  color=-16777216\n  lineweight=12\n }\n'
        '}\n'
    ).encode("utf-8")
    ctb_file = tmp_path / "institute_plot.ctb"
    ctb_file.write_bytes(b"PIAFILEVERSION_2.0,CTB,compress\r\npmzlibcodec" + zlib.compress(ctb_body))
    parsed_ctb = load_ctb_plot_styles(ctb_file)
    assert parsed_ctb[1].lineweight_mm == pytest.approx(0.05)   # index 0 -> ACI 1 -> table[1]=0.05mm
    assert parsed_ctb[7].lineweight_mm == pytest.approx(0.50)   # index 6 -> ACI 7 -> table[12]=0.50mm

    pdf_res = export_dxf_vector_pdf_with_ctb(host_dxf, tmp_path / "layout1_vector.pdf", layout_name="Layout1", ctb_source=ctb_file)
    assert Path(pdf_res["pdf_path"]).is_file() and pdf_res["primitive_count"] > 5

    # Review #1 honesty preserved: default `--no-native --fail-on-pending` MUST still return non-zero (`pending_confirmation`)
    rc_pending = cli_main(["acceptance", str(part_poly_dxf := dyn_dxf), "--tier", "delivery", "--no-native", "--fail-on-pending", "--json"])
    assert rc_pending == 1

    # Opt-in `--run-native --driver opensource`: generates independent dual-engine vector PDFs and runs full comparison
    rc_os = cli_main(
        [
            "acceptance",
            str(part_poly_dxf),
            "--tier",
            "delivery",
            "--run-native",
            "--driver",
            "opensource",
            "--json",
        ]
    )
    assert rc_os in {0, 1}
    ev_json = dyn_dxf.parent / "delivery-evidence.json"
    assert ev_json.is_file()
    ev_data = json.loads(ev_json.read_text(encoding="utf-8"))
    assert ev_data["verification_backend"] == "opensource_vector_closed_loop"
    assert ev_data["checks"]["pdf_independent_replot_compare"]["status"] == "passed"


def test_upgrade_4_modular_studio_assets_60k_spatial_index_osnap_and_http_grip_edit(tmp_path: Path) -> None:
    app = create_mcp_http_app(workspace_root=tmp_path)
    client = TestClient(app)

    # 1. Modular assets served cleanly via `/studio-assets/*` + `render_studio_html()` valid JS syntax
    for asset_name, expected_token in (
        ("studio.css", "--bg:"),
        ("spatial_index.js", "SpatialIndex2D"),
        ("cad_tools.js", "collectAnnotationGrips2D"),
    ):
        r_asset = client.get(f"/studio-assets/{asset_name}")
        assert r_asset.status_code == 200
        assert expected_token in r_asset.text

    html = render_studio_html()
    assert "btnDistance2D" in html and "btnAngle2D" in html and "selLayout2D" in html

    node_bin = shutil.which("node")
    if node_bin:
        assets_dir = RUNTIME_ROOT / "src/cad_skill_core/web_assets/assets/studio"
        # Use CommonJS explicitly, including when a parent workspace uses ES modules.
        bench_js = tmp_path / "bench_60k_spatial_osnap.cjs"
        bench_js.write_text(
            f"""
            const assert = require('assert');
            const sp = require({json.dumps(str((assets_dir / 'spatial_index.js').resolve()))});
            const ct = require({json.dumps(str((assets_dir / 'cad_tools.js').resolve()))});

            // Generate 60,000 CAD primitives across a 4000x3000mm General Plan sheet
            const prims = [];
            for (let i = 0; i < 59995; i++) {{
              const x = (i % 300) * 13.0;
              const y = Math.floor(i / 300) * 14.0;
              prims.push({{ k: 'seg', h: 'H' + i, l: 'GRID', d: [x, y, x + 8.0, y + 6.0] }});
            }}
            // Known exact geometry for OSNAP & Grips
            prims.push({{ k: 'seg', h: 'L1', l: 'OUTLINE', d: [0, 0, 100, 0] }});
            prims.push({{ k: 'seg', h: 'L2', l: 'OUTLINE', d: [50, -30, 50, 30] }});
            prims.push({{ k: 'circle', h: 'C1', l: 'OUTLINE', d: [200, 100, 25] }});
            prims.push({{ k: 'text', h: 'D1', l: 'DIM', x: 50, y: -15, s: 3.5, t: '100' }});

            const t0 = Date.now();
            const idx = new sp.SpatialIndex2D(prims, 64);
            const buildMs = Date.now() - t0;
            assert(idx.count === prims.length);
            assert(buildMs < 1500, '60k spatial index build too slow: ' + buildMs + 'ms');

            const t1 = Date.now();
            const q = idx.queryViewport(-20, -40, 260, 140, 0.5);
            const queryMs = Date.now() - t1;
            assert(q.length > 0 && q.length < 2500);
            assert(queryMs < 100, '60k frustum query too slow: ' + queryMs + 'ms');

            // Verify ENDPOINT, MIDPOINT, INTERSECTION, CENTER, QUADRANT OSNAP
            const snapInter = sp.findNearestOsnap2D(idx, prims, 50.4, 0.3, 4.0, null);
            assert(snapInter && snapInter.kind === 'INTERSECTION' && Math.abs(snapInter.wx - 50) < 1e-6 && Math.abs(snapInter.wy - 0) < 1e-6);
            const snapCenter = sp.findNearestOsnap2D(idx, prims, 201.0, 99.5, 4.0, null);
            assert(snapCenter && snapCenter.kind === 'CENTER' && snapCenter.wx === 200 && snapCenter.wy === 100);
            const snapQuad = sp.findNearestOsnap2D(idx, prims, 224.8, 100.2, 4.0, null);
            assert(snapQuad && snapQuad.kind === 'QUADRANT' && snapQuad.wx === 225 && snapQuad.wy === 100);

            // Verify annotation grip collection
            const grips = ct.collectAnnotationGrips2D({{
              primitives: prims.slice(-4),
              entities_meta: {{ D1: {{ t: 'DIMENSION', l: 'DIM' }} }}
            }}, null);
            assert(grips.length === 1 && grips[0].handle === 'D1');
            console.log(JSON.stringify({{ buildMs, queryMs, total: idx.count, visible: q.length }}));
            """,
            encoding="utf-8",
        )
        proc = subprocess.run([node_bin, str(bench_js)], capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, proc.stderr or proc.stdout
        metrics = json.loads(proc.stdout.strip())
        assert metrics["total"] == 59999 and metrics["visible"] < 2500

    # 2. End-to-end HTTP `POST /api/v1/tasks/grip-edit` preserving nominal measurement & untouched entities
    grip_dxf = tmp_path / "grip_dim_test.dxf"
    gdoc = ezdxf.new("R2010")
    gdoc.header["$INSUNITS"] = 4
    gmsp = gdoc.modelspace()
    untouched_line = gmsp.add_line((0.0, 0.0), (100.0, 0.0), dxfattribs={"layer": "OUTLINE"})
    untouched_circle = gmsp.add_circle((50.0, 35.0), radius=12.0, dxfattribs={"layer": "OUTLINE"})
    dim_override = gmsp.add_linear_dim(base=(50.0, -14.0), p1=(0.0, 0.0), p2=(100.0, 0.0), dxfattribs={"layer": "DIM"})
    dim_override.render()
    dim_ent = dim_override.dimension
    dim_handle = str(dim_ent.dxf.handle).upper()
    orig_meas = float(dim_ent.get_measurement())
    gdoc.saveas(grip_dxf)
    before_snap = snapshot_modelspace(ezdxf.readfile(grip_dxf))

    r_grip = client.post(
        "/api/v1/tasks/grip-edit",
        json={
            "dxf_path": str(grip_dxf),
            "handle": dim_handle,
            "target_xy": [55.0, -28.0],
        },
    )
    assert r_grip.status_code == 200, r_grip.text
    g_payload = r_grip.json()
    assert g_payload["status"] == "applied"
    reopened_g = ezdxf.readfile(g_payload["output_path"])
    after_snap = snapshot_modelspace(reopened_g)
    # Zero untouched entity drift
    for h_untouched in (str(untouched_line.dxf.handle), str(untouched_circle.dxf.handle)):
        assert before_snap[h_untouched] == after_snap[h_untouched]
    edited_dim = next(e for e in reopened_g.modelspace() if str(e.dxf.handle).upper() == dim_handle)
    assert float(edited_dim.get_measurement()) == pytest.approx(orig_meas, abs=1e-6)
    assert float(edited_dim.dxf.text_midpoint.y) == pytest.approx(-28.0, abs=1.0)


def test_upgrade_6_interval_lane_packing_and_global_collision_free_annotation_solver(tmp_path: Path) -> None:
    standard = load_standard(PROFILE_PATH)
    spec = DrawingSpec.model_validate(
        {
            "schema_version": "1.0",
            "project": {"name": "Dense Multi-Step & Concentric Hub", "drawing_number": "SOLVE-06", "drawing_type": "part"},
            "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
            "sheet": {"size": "A3", "orientation": "landscape", "scale": "1:1"},
            "requirements": {"views": ["front", "top"]},
            "geometry": {
                "view_entity_indices": {"front": [0], "top": [1, 2, 3, 4]},
                "entities": [
                    {"kind": "polyline", "layer": "OUTLINE", "vertices": [[0, 0], [120, 0], [120, 40], [0, 40]], "closed": True, "source_id": "s1"},
                    {"kind": "circle", "layer": "OUTLINE", "center": [0, 0], "radius": 42.0, "source_id": "s1"},
                    {"kind": "circle", "layer": "OUTLINE", "center": [0, 0], "radius": 32.0, "source_id": "s1"},
                    {"kind": "circle", "layer": "OUTLINE", "center": [0, 0], "radius": 22.0, "source_id": "s1"},
                    {"kind": "circle", "layer": "OUTLINE", "center": [0, 0], "radius": 12.0, "source_id": "s1"},
                ],
            },
            "dimensions": [
                {"kind": "linear", "value": 120.0, "owner_view": "front", "orientation": "horizontal", "source_id": "s1"},
                {"kind": "linear", "value": 75.0, "owner_view": "front", "orientation": "horizontal", "source_id": "s1"},
                {"kind": "linear", "value": 35.0, "owner_view": "front", "orientation": "horizontal", "source_id": "s1"},
            ],
            "provenance": [{"id": "s1", "file": "brief.md", "locator": "line 1", "confidence": 1.0}],
        }
    )
    src_dxf = write_dxf(spec, standard, _resolved_fonts(), tmp_path / "dense_source.dxf")
    base_plan = plan_layout(spec, standard)
    front_v = next(v for v in base_plan.views if v.name == "front")
    top_v = next(v for v in base_plan.views if v.name == "top")
    band = base_plan.dimension_gap_mm + base_plan.dimension_text_height_mm + base_plan.dimension_arrow_size_mm

    # 1. Scrambled horizontal linear dimensions on `front`:
    #    Overall [0..120] placed FIRST on inner lane, short steps [0..35], [35..75], [75..120] placed on outer lanes!
    fx0 = front_v.bounds.min_x
    fy0 = front_v.bounds.min_y
    scrambled_linear = [
        AnnotationLayout(annotation_id="dim-overall-120", kind="dimension", layer="DIM", text="120", bounds=Bounds(fx0, fy0 - band, fx0 + 120, fy0), points=((fx0, fy0), (fx0 + 120, fy0 - band + 5)), owner_view="front", group_id="g-ov", allowed_contact=("own-view-endpoint",), dim_kind="aligned"),
        AnnotationLayout(annotation_id="dim-sub-75", kind="dimension", layer="DIM", text="75", bounds=Bounds(fx0, fy0 - 2 * band, fx0 + 75, fy0 - band), points=((fx0, fy0), (fx0 + 75, fy0 - 2 * band + 5)), owner_view="front", group_id="g-75", allowed_contact=("own-view-endpoint",), dim_kind="aligned"),
        AnnotationLayout(annotation_id="dim-step1-35", kind="dimension", layer="DIM", text="35", bounds=Bounds(fx0, fy0 - 3 * band, fx0 + 35, fy0 - 2 * band), points=((fx0, fy0), (fx0 + 35, fy0 - 3 * band + 5)), owner_view="front", group_id="g-s1", allowed_contact=("own-view-endpoint",), dim_kind="aligned"),
        AnnotationLayout(annotation_id="dim-step2-40", kind="dimension", layer="DIM", text="40", bounds=Bounds(fx0 + 35, fy0 - 4 * band, fx0 + 75, fy0 - 3 * band), points=((fx0 + 35, fy0), (fx0 + 75, fy0 - 4 * band + 5)), owner_view="front", group_id="g-s2", allowed_contact=("own-view-endpoint",), dim_kind="aligned"),
        AnnotationLayout(annotation_id="dim-step3-45", kind="dimension", layer="DIM", text="45", bounds=Bounds(fx0 + 75, fy0 - 5 * band, fx0 + 120, fy0 - 4 * band), points=((fx0 + 75, fy0), (fx0 + 120, fy0 - 5 * band + 5)), owner_view="front", group_id="g-s3", allowed_contact=("own-view-endpoint",), dim_kind="aligned"),
    ]

    # 2. Four concentric radial dimensions on `top` deliberately initialized at nearly identical angles (`44°..47°`)
    #    where rigid global rotation `_dimension_variant_plans` STILL collides for every uniform rotation delta!
    tcx, tcy = top_v.bounds.center
    colliding_radials = [
        AnnotationLayout(annotation_id=f"dim-rad-{idx}", kind="dimension", layer="DIM", text=f"%%c{int(2 * r)}", bounds=Bounds(tcx, tcy, tcx + r, tcy + r), points=((tcx, tcy), (44.0 + idx, 0.0)), radius=r, owner_view="top", group_id=f"gr-{idx}", allowed_contact=("own-view-feature",), dim_kind="diameter")
        for idx, r in enumerate((42.0, 32.0, 22.0, 12.0))
    ]

    non_dim_anns = [a for a in base_plan.annotations if a.kind != "dimension"]
    test_plan = replace(base_plan, annotations=(*non_dim_anns, *scrambled_linear, *colliding_radials))
    packed = pack_linear_dimension_lanes(test_plan)
    by_id = {a.annotation_id: a for a in packed.annotations}
    # Verify GB/T 4458.4 "小尺寸在内、大尺寸在外" AND non-overlapping interval sharing:
    # Step1 (35), Step2 (40), Step3 (45) all share INNER lane 1 (highest Y, closest to `front_v.bounds.min_y`);
    # Sub-span (75) sits on lane 2; Overall (120) sits on OUTER lane 3 (lowest Y)!
    y_step1 = by_id["dim-step1-35"].points[1][1]
    y_step2 = by_id["dim-step2-40"].points[1][1]
    y_step3 = by_id["dim-step3-45"].points[1][1]
    y_sub75 = by_id["dim-sub-75"].points[1][1]
    y_ov120 = by_id["dim-overall-120"].points[1][1]
    assert y_step1 == pytest.approx(y_step2) == pytest.approx(y_step3)
    assert y_step1 > y_sub75 > y_ov120

    # Verify `apply_annotations` invokes `solve_global_annotation_layout` to separate the 4 colliding radial dimensions!
    doc_final = ezdxf.readfile(src_dxf.path)
    finalized = apply_annotations(doc_final, test_plan, spec, standard, _resolved_fonts())
    rad_final = [a for a in finalized.annotations if a.annotation_id.startswith("dim-rad-")]
    assert len(rad_final) == 4
    for i, a1 in enumerate(rad_final):
        for a2 in rad_final[i + 1 :]:
            ang_d = abs(float(a1.points[1][0]) - float(a2.points[1][0])) % 180.0
            assert min(ang_d, 180.0 - ang_d) >= 18.0, f"{a1.annotation_id} and {a2.annotation_id} rays were not separated!"
