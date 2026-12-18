"""Regression tests for concentric-circle post-verification, POSIX rollback disclosure, and missing-parameter guards."""

from __future__ import annotations

import json
from math import hypot, isclose
from pathlib import Path

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core import pipeline
from cad_skill_core.cli import main as cli_main
from cad_skill_core.documents import compile_spec_from_files
from cad_skill_core.mcp import create_mcp_http_app
from cad_skill_core.modeling3d import compile_model3d_from_text, run_3d_task
from cad_skill_core.pipeline import PipelineOptions, run_task
from cad_skill_core.revision.post_verify import verify_revision_post_conditions
from tests.helpers import copy_example


def test_concentric_bore_and_outer_circles_do_not_false_fail_bolt_resize_and_catch_real_bore_stale_dim(
    tmp_path: Path,
) -> None:
    """Ensure concentric circles (e.g. flange OD 140 + bore 48) bind dimensions by baseline measurement,
    never false-rejecting bolt-hole edits while still catching real stale bore dimensions.
    """
    app = create_mcp_http_app(tmp_path / "ws_conc")
    client = TestClient(app)
    try:
        gen = client.post(
            "/api/v1/tasks/generate",
            json={
                "domain": "mechanical_2d",
                "markdown_brief": "画个45钢连接法兰盘，外径140内孔48厚20，在102节圆上均布4个14的螺栓孔",
            },
        )
        assert gen.status_code == 200
        task_id = gen.json()["task_id"]
        dxf_art = next(a for a in gen.json()["artifacts"] if a["name"] == "drawing.dxf")
        base_dxf = Path(dxf_art["path"])

        inv = client.post("/api/v1/tasks/inventory", json={"task_id": task_id}).json()
        bolt_holes = [
            e["handle"]
            for e in inv["entities"]
            if e["type"] == "CIRCLE"
            and e["layer"] == "OUTLINE"
            and isclose(float(e["geometry"]["radius"]), 7.0, abs_tol=1e-3)
        ]
        assert len(bolt_holes) == 4

        rev = client.post(
            "/api/v1/tasks/revise-nl",
            json={
                "task_id": task_id,
                "prompt_text": "把框里的安装孔改成 Φ18",
                "candidate_handles": bolt_holes,
            },
        )
        assert rev.status_code == 200, rev.text
        assert rev.json()["verification"]["passed"] is True

        # Counterexample: resize concentric bore circle (r=24 -> r=28) WITHOUT updating its diameter dimension
        faulty_bore = tmp_path / "faulty_bore_stale.dxf"
        doc = ezdxf.readfile(base_dxf)
        mutated = 0
        for ent in doc.modelspace().query('CIRCLE[layer=="OUTLINE"]'):
            if isclose(float(ent.dxf.radius), 24.0, abs_tol=1e-3):
                ent.dxf.radius = 28.0
                mutated += 1
        assert mutated >= 1
        doc.saveas(faulty_bore)

        ver = verify_revision_post_conditions(
            base_dxf,
            faulty_bore,
            [{"check": "resized_circle_dimensions_synced"}],
        )
        assert ver["passed"] is False
        assert "meas=48.00 vs geom=56.00" in ver["items"][0]["detail"]
    finally:
        app.state.job_manager.shutdown()


def test_posix_rollback_branch_invokes_delete_owned_publication_and_reports_retained_partials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify non-Windows (`os.name == 'posix'`) transaction rollback routes through `_delete_owned_publication`."""
    import os as std_os
    import types

    posix_os_shim = types.SimpleNamespace(**{k: getattr(std_os, k) for k in dir(std_os) if not k.startswith("__")})
    posix_os_shim.name = "posix"
    monkeypatch.setattr(pipeline, "os", posix_os_shim)

    # 1. Direct POSIX branch inside `_delete_owned_publication` deletes owned file and reports `owned-retained` on unlink failure
    sample_file = tmp_path / "owned.dxf"
    sample_file.write_text("dxf-bytes", encoding="utf-8")
    file_ident = pipeline._capture_file_identity(sample_file)
    pub = pipeline._PublishedFile(
        sample_file,
        file_ident,
        file_ident,
        pipeline._sha256(sample_file),
    )
    assert pipeline._delete_owned_publication(pub) == "deleted"
    assert not sample_file.exists()

    # 2. Full `run_task` rollback under `pipeline.os.name == 'posix'` honors `_delete_owned_publication`
    task_dir = copy_example("simple-flange", tmp_path / "task_posix")
    real_publish = pipeline._publish_validated_artifact

    def fail_audit(paths, artifact, destination):
        if artifact.logical_name == "audit.json":
            raise pipeline._PublicationStepError("injected audit publication failure")
        return real_publish(paths, artifact, destination)

    monkeypatch.setattr(pipeline, "_publish_validated_artifact", fail_audit)
    monkeypatch.setattr(
        pipeline, "_delete_owned_publication", lambda _publication: "owned-retained"
    )

    result = run_task(task_dir, PipelineOptions(run_autocad=False))
    assert result.status == "failed"
    audit = json.loads(result.audit_path.read_text(encoding="utf-8"))
    msg = audit["issues"][0]["message"]
    assert "retained partials" in msg
    assert "drawing.dxf" in msg


@pytest.mark.parametrize(
    "incomplete_brief",
    [
        "画一个机械零件图",
        "画一个安装支架",
        "画一根转轴",
        "画一个T型滑块",
    ],
)
def test_missing_base_parameters_block_2d_drafting_instead_of_emitting_silent_defaults(
    tmp_path: Path, incomplete_brief: str
) -> None:
    brief_file = tmp_path / "incomplete.md"
    brief_file.write_text(incomplete_brief + "\n", encoding="utf-8")
    spec = compile_spec_from_files([brief_file])
    assert spec.validation.readiness == "incomplete"
    assert len(spec.validation.missing) >= 1

    app = create_mcp_http_app(tmp_path / "ws_block2d")
    client = TestClient(app)
    try:
        resp = client.post(
            "/api/v1/tasks/generate",
            json={"domain": "mechanical_2d", "markdown_brief": incomplete_brief},
        )
        assert resp.status_code == 422
        body = resp.json()
        assert body["status"] == "blocked_by_spec_validation"
        assert body["artifacts"] == []
    finally:
        app.state.job_manager.shutdown()


def test_custom_profile_and_3d_missing_params_enforce_provenance_and_reject_incomplete_specs(
    tmp_path: Path,
) -> None:
    # 1. Custom profile plate without thickness -> schematic_only (not falsely fit_ready!), gated by require_fit_ready
    plate_md = tmp_path / "plate.md"
    plate_md.write_text("画一块连接板，总长 120，总高 80，中心开 Φ24 通孔\n", encoding="utf-8")
    plate_spec = compile_spec_from_files([plate_md])
    assert plate_spec.validation.readiness == "schematic_only"
    assert "thickness" in plate_spec.validation.unconfirmed_mating_params

    plate_fit = compile_spec_from_files([plate_md], confirmed_parameters={"thickness": 14})
    assert plate_fit.validation.readiness == "fit_ready"
    assert plate_fit.validation.unconfirmed_mating_params == []
    assert plate_fit.geometry.parameters["thickness_mm"] == pytest.approx(14.0)

    # 2. Incomplete 3D spec written by compile-3d MUST be rejected by run_3d_task, CLI generate-3d, and HTTP generate
    inc_3d = compile_model3d_from_text("做一个三维连接法兰")
    assert inc_3d.validation.readiness == "incomplete"
    assert inc_3d.validation.missing
    with pytest.raises(ValueError, match="incomplete"):
        run_3d_task(inc_3d, tmp_path / "blocked_3d_out")

    inc_3d_path = tmp_path / "incomplete_3d.json"
    inc_3d_path.write_text(json.dumps(inc_3d.model_dump(mode="json"), ensure_ascii=False), encoding="utf-8")
    assert cli_main(["generate-3d", str(inc_3d_path), "--out", str(tmp_path / "cli_3d_blocked"), "--json"]) == 2

    # 3. Partial 3D flange (only outer_diameter) reports schematic_only, pauses when require_fit_ready=True, and completes in 1 step
    part_3d = compile_model3d_from_text("做一个三维连接法兰，外径 150")
    assert part_3d.validation.readiness == "schematic_only"
    assert part_3d.validation.unconfirmed_mating_params == ["bore_diameter", "thickness"]

    app = create_mcp_http_app(tmp_path / "ws_3d_gate")
    client = TestClient(app)
    try:
        gate_resp = client.post(
            "/api/v1/tasks/generate",
            json={
                "domain": "model_3d",
                "markdown_brief": "做一个三维连接法兰，外径 150",
                "require_fit_ready": True,
            },
        )
        assert gate_resp.status_code == 200
        assert gate_resp.json()["status"] == "needs_mating_confirmation"
        assert gate_resp.json()["unconfirmed_mating_params"] == ["bore_diameter", "thickness"]
        assert gate_resp.json()["artifacts"] == []

        ok_resp = client.post(
            "/api/v1/tasks/generate",
            json={
                "domain": "model_3d",
                "markdown_brief": "做一个三维连接法兰，外径 150",
                "confirmed_parameters": {"bore_diameter": 50, "thickness": 22},
                "require_fit_ready": True,
            },
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json()["drawing_readiness"] == "fit_ready"
        assert ok_resp.json()["unconfirmed_mating_params"] == []
    finally:
        app.state.job_manager.shutdown()


def test_comment_ledger_demo_and_shx_standard_style_render_without_crash(tmp_path: Path) -> None:
    """Ensure comment-ledger evidence & local review handle default `Standard -> txt` SHX styles cleanly."""
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[4]
    demo_script = repo_root / "examples" / "comment-ledger" / "make_demo.py"
    out_dir = tmp_path / "ledger_demo_out"
    cp = subprocess.run(
        [sys.executable, str(demo_script), str(out_dir)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
        check=False,
    )
    assert cp.returncode == 0, cp.stderr or cp.stdout
    assert (out_dir / "round-1" / "comments" / "index.html").is_file()
    assert (out_dir / "round-2" / "comments" / "comment-report.json").is_file()
    assert (out_dir / "curve-review" / "index.html").is_file()


def test_feature_graph_markdown_brief_planar_len_wid_and_center_hole(tmp_path: Path) -> None:
    """Verify `cad_generate_feature_graph` accepts Chinese `长+宽+厚` plates without false width conflicts."""
    from cad_skill_core.mcp.registry import call_mcp_tool
    from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox

    sb = MCPWorkspaceSandbox(tmp_path / "fg_ws")
    res = call_mcp_tool(
        sb,
        "cad_generate_feature_graph",
        {
            "markdown_brief": "长120宽80厚12的Q235B安装板，四角R8圆角，中间一个⌀28通孔",
            "project_name": "安装板",
        },
    )
    assert not res.get("isError"), res
    sc = res["structuredContent"]
    assert sc["status"] in {"passed", "partial"}, sc
    dxf_art = next(a for a in sc["artifacts"] if a["name"] == "drawing.dxf")
    doc = ezdxf.readfile(dxf_art["path"])
    circles = [
        e for e in doc.modelspace() if e.dxftype() == "CIRCLE" and e.dxf.layer == "OUTLINE"
    ]
    assert any(isclose(float(c.dxf.radius) * 2.0, 28.0, rel_tol=0.05) for c in circles)

    # Genuine duplicate `宽120 ... 宽80` conflict MUST still be caught
    dup_md = tmp_path / "dup_width.md"
    dup_md.write_text("连接板：宽 120，高 90，宽 80，厚 10", encoding="utf-8")
    dup_spec = compile_spec_from_files([dup_md], enable_preferences=False)
    assert any("parameter 'width' conflict" in c for c in dup_spec.validation.conflicts)


def test_studio_dwg_upload_revision_and_dwg_export_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify Studio UI advertises `.dxf / .dwg`, `/api/v1/uploads` converts `.dwg` cleanly (and rejects corrupt bytes),
    and `/api/v1/tasks/export-dwg` exports revised `.dwg` downloadable from the sandbox.
    """
    import base64
    import zlib
    import os
    import sys

    from cad_skill_core.mcp.studio_ui import render_studio_html

    html = render_studio_html()
    assert "第 1 步：导入现有 DXF / DWG 图纸" in html
    assert "点击或拖拽上传本地 .dxf / .dwg 图纸进入改图台" in html
    assert "installDwgConverterStudio" in html
    assert 'accept=".dxf,.dwg,' in html

    # Build a valid reference DXF to back a deterministic fake `dwg2dxf` / `dxf2dwg` CLI in LIBREDWG_BIN_DIR
    ref_dxf = tmp_path / "ref_part.dxf"
    doc = ezdxf.new("R2018")
    doc.units = 4
    msp = doc.modelspace()
    msp.add_circle((0.0, 0.0), 60.0, dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((35.0, 0.0), 6.0, dxfattribs={"layer": "OUTLINE"})
    doc.saveas(ref_dxf)

    fake_bin = tmp_path / "fake_libredwg"
    fake_bin.mkdir()
    py_exe = sys.executable

    # The simulated codec reopens the exact geometry written by the export process.
    dwg2dxf_py = fake_bin / "dwg2dxf_impl.py"
    dwg2dxf_py.write_text(
        """from pathlib import Path
import sys, zlib
out = Path(sys.argv[sys.argv.index("-o") + 1])
out.write_bytes(zlib.decompress(Path(sys.argv[-1]).read_bytes()[6:]))
""",
        encoding="utf-8",
    )
    dxf2dwg_py = fake_bin / "dxf2dwg_impl.py"
    dxf2dwg_py.write_text(
        """from pathlib import Path
import sys, zlib
out = Path(sys.argv[sys.argv.index("-o") + 1])
out.write_bytes(b"AC1032" + zlib.compress(Path(sys.argv[-1]).read_bytes()))
""",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        from pip._vendor.distlib.scripts import ScriptMaker

        src_scripts = tmp_path / "fake_libredwg_src"
        src_scripts.mkdir()
        (src_scripts / "dwg2dxf.py").write_text(f"#!python\nimport runpy\nrunpy.run_path({str(dwg2dxf_py)!r}, run_name='__main__')\n", encoding="utf-8")
        (src_scripts / "dxf2dwg.py").write_text(f"#!python\nimport runpy\nrunpy.run_path({str(dxf2dwg_py)!r}, run_name='__main__')\n", encoding="utf-8")
        maker = ScriptMaker(str(src_scripts), str(fake_bin))
        maker.executable = py_exe
        maker.make("dwg2dxf.py")
        maker.make("dxf2dwg.py")
    else:
        for sh_name, impl_p in (("dwg2dxf", dwg2dxf_py), ("dxf2dwg", dxf2dwg_py)):
            sh_p = fake_bin / sh_name
            sh_p.write_text(f'#!/bin/sh\nexec "{py_exe}" "{impl_p}" "$@"\n', encoding="utf-8")
            sh_p.chmod(0o755)

    app = create_mcp_http_app(tmp_path / "dwg_ws")
    client = TestClient(app)
    try:
        # 1. Corrupt non-DWG header -> 400 Bad Request
        bad_b64 = base64.b64encode(b"NOT_A_VALID_DWG_HEADER_123456").decode("ascii")
        bad_resp = client.post("/api/v1/uploads", json={"filename": "bad.dwg", "content_base64": bad_b64})
        assert bad_resp.status_code == 400
        assert "AC10" in bad_resp.json()["detail"]

        # 2. Valid AC1032 DWG with converter configured via PATH/LIBREDWG_BIN_DIR -> full inventory + revise + export .dwg
        monkeypatch.setenv("LIBREDWG_BIN_DIR", str(fake_bin))
        monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
        st_resp = client.get("/api/v1/drivers/dwg-status")
        assert st_resp.status_code == 200 and st_resp.json()["ready"] is True
        setup_resp = client.post("/api/v1/drivers/setup-dwg")
        assert setup_resp.status_code == 200 and setup_resp.json()["ready"] is True
        assert cli_main(["setup-dwg", "--json"]) == 0
        valid_dwg_bytes = b"AC1032" + zlib.compress(ref_dxf.read_bytes())
        ok_b64 = base64.b64encode(valid_dwg_bytes).decode("ascii")
        up_resp = client.post("/api/v1/uploads", json={"filename": "法兰零件.dwg", "content_base64": ok_b64})
        assert up_resp.status_code == 200, up_resp.text
        up_data = up_resp.json()
        assert up_data["source_format"] == "dwg"
        assert up_data["dwg_version"] == "AC1032"
        assert up_data["inventory"]["entities"]
        assert up_data["scene"] is not None

        small_hole = next(
            e["handle"]
            for e in up_data["inventory"]["entities"]
            if e["type"] == "CIRCLE" and isclose(float(e["geometry"]["radius"]), 6.0, abs_tol=1e-3)
        )
        rev_resp = client.post(
            "/api/v1/tasks/revise-nl",
            json={
                "dxf_path": up_data["uploaded_path"],
                "prompt_text": "把这个孔改成 Φ16",
                "candidate_handles": [small_hole],
            },
        )
        assert rev_resp.status_code == 200, rev_resp.text
        revised_dxf = rev_resp.json()["output_path"]
        old_sha = up_data["inventory"]["sha256"]
        stale = client.post("/api/v1/tasks/export-dwg", json={"dxf_path": revised_dxf, "expected_sha256": old_sha})
        assert stale.status_code == 409

        exp_resp = client.post(
            "/api/v1/tasks/export-dwg",
            json={"dxf_path": revised_dxf, "output_filename": "法兰零件-revised.dwg",
                  "expected_sha256": rev_resp.json()["inventory"]["sha256"]},
        )
        assert exp_resp.status_code == 200, exp_resp.text
        exp_data = exp_resp.json()
        assert exp_data["status"] == "exported"
        assert exp_data["source_sha256"] == rev_resp.json()["inventory"]["sha256"]
        dl_url = exp_data["artifacts"][0]["download_url"]
        dl_resp = client.get(dl_url)
        assert dl_resp.status_code == 200
        assert dl_resp.content[:6] == b"AC1032"
        assert zlib.decompress(dl_resp.content[6:]) == Path(revised_dxf).read_bytes()

        # Neither a plausible header, a failed writer, nor stale original geometry is a deliverable.
        for changed_writer in (
            "out.write_bytes(b'AC1032' + bytes(128))",
            "out.write_bytes(b'AC1032' + zlib.compress(Path(sys.argv[-1]).read_bytes())); sys.exit(1)",
            f"out.write_bytes(b'AC1032' + zlib.compress(Path({str(ref_dxf)!r}).read_bytes()))",
        ):
            dxf2dwg_py.write_text(
                'from pathlib import Path\nimport sys, zlib\nout = Path(sys.argv[sys.argv.index("-o") + 1])\n'
                + changed_writer + '\n', encoding="utf-8",
            )
            failed = client.post("/api/v1/tasks/export-dwg", json={"dxf_path": revised_dxf})
            assert failed.status_code == 422
            assert not failed.json().get("artifacts")

        # A converter that can only output ENTITIES in --minimal mode cannot supply an edit baseline.
        dwg2dxf_py.write_text(
            'from pathlib import Path\nimport sys, zlib\n'
            'if "--minimal" not in sys.argv: sys.exit(1)\n'
            'Path(sys.argv[sys.argv.index("-o")+1]).write_bytes(zlib.decompress(Path(sys.argv[-1]).read_bytes()[6:]))\n',
            encoding="utf-8",
        )
        incomplete = client.post("/api/v1/uploads", json={"filename": "minimal-only.dwg", "content_base64": ok_b64})
        assert incomplete.status_code == 422
        assert not incomplete.json().get("uploaded_path")
    finally:
        app.state.job_manager.shutdown()


def test_studio_strict_window_marquee_and_clear_canvas_button(tmp_path: Path) -> None:
    """Verify:
    1. Studio marquee selection (`hitTestMarquee2D`) strictly selects ONLY entities whose entire
       geometry lies inside the selection window, excluding giant overlapping HATCHes, diagonal
       LEADERs whose AABB overlaps the box, and long walls passing through the box.
    2. Backend `/api/v1/tasks/revise-nl` also uses strict window containment on `region_box` and
       respects `candidate_handles=[]` without expanding to overlapping entities.
    3. Studio renders `#btnClearCanvas2D` (`✕`) in the top-right corner of the white drawing sheet
       (clamped inside the viewport when zoomed in) and clicking it clears the loaded drawing state.
    """
    import shutil
    import subprocess

    from cad_skill_core.mcp.studio_ui import render_studio_html

    # 1. Backend strict window containment & empty candidate_handles verification
    ws_dir = tmp_path / "ws_marquee"
    ws_dir.mkdir(parents=True, exist_ok=True)
    dxf_path = ws_dir / "cylinder_assy.dxf"
    doc = ezdxf.new("R2018")
    doc.units = 4
    msp = doc.modelspace()
    small_hole = msp.add_circle((115.0, 115.0), 5.0, dxfattribs={"layer": "OUTLINE"})
    local_slot = msp.add_line((108.0, 115.0), (122.0, 115.0), dxfattribs={"layer": "OUTLINE"})
    through_wall = msp.add_line((0.0, 115.0), (240.0, 115.0), dxfattribs={"layer": "OUTLINE"})
    diag_leader = msp.add_line((20.0, 165.0), (220.0, 75.0), dxfattribs={"layer": "DIM"})
    big_hatch = msp.add_hatch(color=5, dxfattribs={"layer": "HATCH"})
    big_hatch.paths.add_polyline_path(
        [(90.0, 40.0), (180.0, 40.0), (180.0, 160.0), (90.0, 160.0)],
        is_closed=True,
    )
    doc.saveas(dxf_path)

    h_hole = str(small_hole.dxf.handle).upper()
    h_slot = str(local_slot.dxf.handle).upper()
    h_wall = str(through_wall.dxf.handle).upper()
    h_ldr = str(diag_leader.dxf.handle).upper()
    h_hat = str(big_hatch.dxf.handle).upper()

    app = create_mcp_http_app(ws_dir)
    client = TestClient(app)
    try:
        # Question pin with `region_box` only -> hits ONLY enclosed hole + slot, NOT wall/leader/hatch
        q_box = client.post(
            "/api/v1/tasks/revise-nl",
            json={
                "dxf_path": str(dxf_path),
                "prompt_text": "框里有什么？",
                "region_box": [100.0, 100.0, 130.0, 130.0],
            },
        )
        assert q_box.status_code == 200, q_box.text
        hit_handles = set(q_box.json()["hit_handles"])
        assert hit_handles == {h_hole, h_slot}
        assert hit_handles.isdisjoint({h_wall, h_ldr, h_hat})

        # Explicit empty `candidate_handles=[]` must NOT fall back to `region_box` expansion
        q_empty = client.post(
            "/api/v1/tasks/revise-nl",
            json={
                "dxf_path": str(dxf_path),
                "prompt_text": "框里有什么？",
                "region_box": [100.0, 100.0, 130.0, 130.0],
                "candidate_handles": [],
            },
        )
        assert q_empty.status_code == 200, q_empty.text
        assert q_empty.json()["hit_count"] == 0
        assert q_empty.json()["hit_handles"] == []
    finally:
        app.state.job_manager.shutdown()

    # 2. Frontend Studio JS verification via Node VM (`hitTestMarquee2D` + `#btnClearCanvas2D`)
    html = render_studio_html()
    assert 'id="btnClearCanvas2D"' in html
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not available")

    script_start = html.index("<script>") + len("<script>")
    script_end = html.rindex("</script>")
    studio_js = html[script_start:script_end]
    js_path = tmp_path / "studio_code.js"
    js_path.write_text(studio_js, encoding="utf-8")

    harness = tmp_path / "verify_marquee_and_clear.js"
    harness.write_text(
        r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf-8");

function makeEl(id) {
  return {
    id,
    value: "",
    textContent: "",
    innerHTML: "",
    title: "",
    width: 960,
    height: 640,
    clientWidth: 960,
    clientHeight: 640,
    style: { display: id === "btnClearCanvas2D" ? "none" : "block" },
    dataset: {},
    children: [],
    classList: {
      _s: new Set(),
      add(c) { this._s.add(c); },
      remove(c) { this._s.delete(c); },
      toggle(c, f) { if (f === undefined) { if (this._s.has(c)) this._s.delete(c); else this._s.add(c); } else if (f) this._s.add(c); else this._s.delete(c); },
      contains(c) { return this._s.has(c); }
    },
    addEventListener: () => {},
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 960, height: 640 }),
    getContext: () => new Proxy({}, { get: () => () => ({ width: 20, addColorStop: () => {} }) }),
    appendChild: function(ch) { this.children.push(ch); return ch; },
    append: function(...chs) { this.children.push(...chs); },
    replaceChildren: function(...chs) { this.children = [...chs]; },
    querySelector: () => makeEl("q"),
    querySelectorAll: () => [],
  };
}
const els = new Map();
function getEl(id) {
  if (!els.has(id)) {
    const e = makeEl(id);
    els.set(id, e);
    e.parentElement = makeEl(id + "_parent");
  }
  return els.get(id);
}

const sandbox = {
  console,
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  URLSearchParams,
  window: { location: { search: "", pathname: "/studio" }, devicePixelRatio: 1, addEventListener: () => {} },
  navigator: { clipboard: { writeText: () => {} } },
  fetch: async () => ({ ok: true, json: async () => ({ tool_count: 31, drivers: {}, ready: true, active_driver: "libredwg" }) }),
  document: {
    getElementById: id => getEl(id),
    createElement: tag => makeEl(tag),
    addEventListener: () => {},
    querySelectorAll: () => [],
  },
};
vm.createContext(sandbox);
vm.runInContext(code + `
  // Initially empty -> clear button hidden
  draw2DScene();
  if (document.getElementById("btnClearCanvas2D").style.display !== "none") {
    throw new Error("btnClearCanvas2D should be hidden before loading a drawing");
  }

  // Load hydraulic cylinder scene with enclosed screw + giant multi-stroke HATCH + diagonal LEADER + through wall
  activeTab = "revise";
  revState = {
    dxfPath: "/ws/YYJ-01.dxf",
    originalFilename: "YYJ-01.dwg",
    sourceFormat: "dwg",
    sha256: "abcdef1234567890",
    units: "mm",
    entities: [
      { handle: "H_HOLE", type: "CIRCLE", layer: "OUTLINE", geometry: { radius: 5 } },
      { handle: "H_SLOT", type: "LINE", layer: "OUTLINE", geometry: { length: 14 } },
      { handle: "H_WALL", type: "LINE", layer: "OUTLINE", geometry: { length: 240 } },
      { handle: "H_LDR", type: "LEADER", layer: "DIM", geometry: {} },
      { handle: "H_CAP", type: "HATCH", layer: "HATCH", geometry: {} }
    ],
    boxSelectedHandles: [],
    selectedEntity: null
  };
  cadScene = {
    dxf_path: "/ws/YYJ-01.dxf",
    sha256: "abcdef1234567890",
    bounds_mm: [0, 0, 240, 180],
    primitive_count: 6,
    layers: [{ name: "OUTLINE", count: 3, hex_light: "#111", hex_dark: "#fff" }, { name: "HATCH", count: 2, hex_light: "#111", hex_dark: "#fff" }, { name: "DIM", count: 1, hex_light: "#111", hex_dark: "#fff" }],
    primitives: [
      { k: "circle", h: "H_HOLE", l: "OUTLINE", d: [115, 115, 5] },
      { k: "seg", h: "H_SLOT", l: "OUTLINE", d: [108, 115, 122, 115] },
      { k: "seg", h: "H_WALL", l: "OUTLINE", d: [0, 115, 240, 115] },
      { k: "seg", h: "H_LDR", l: "DIM", d: [20, 165, 220, 75] },
      // Multi-stroke hatch: first stroke is completely inside [100,100,130,130], second stroke extends outside!
      { k: "seg", h: "H_CAP", l: "HATCH", d: [105, 105, 125, 125] },
      { k: "seg", h: "H_CAP", l: "HATCH", d: [90, 40, 180, 160] }
    ]
  };
  legacyAuditIssues2D = [{ issue_id: "ISS-1", code: "GAP", location_box: [10, 10, 20, 20] }];
  savedRegionPins2D = [{ idx: 1, wx0: 10, wy0: 10, wx1: 20, wy1: 20, text: "p1", handles: ["H_HOLE"] }];
  fit2DCamera();
  draw2DScene();

  const clearBtn = document.getElementById("btnClearCanvas2D");
  if (clearBtn.style.display !== "inline-flex") {
    throw new Error("btnClearCanvas2D should be visible when a drawing is loaded");
  }
  // The VM doesn't resolve CSS layout. Resolve either edge against the fake viewport
  // so the same bounds assertion covers the sheet anchor and the viewport fallback.
  const viewport = document.getElementById("vp2d");
  const viewW = viewport.clientWidth, viewH = viewport.clientHeight;
  const buttonSize = 30; // .canvas-clear-btn dimensions
  function assertClearButtonInView() {
    const { left, right, top } = clearBtn.style;
    const leftPx = parseFloat(left), rightPx = parseFloat(right);
    const anchoredLeft = Number.isFinite(leftPx) && right === "auto";
    const anchoredRight = Number.isFinite(rightPx) && left === "auto";
    const x = anchoredLeft ? leftPx : viewW - rightPx - buttonSize;
    const y = parseFloat(top);
    if (!(anchoredLeft || anchoredRight) ||
        !(x >= 8 && y >= 8 && x + buttonSize <= viewW - 8 && y + buttonSize <= viewH - 8)) {
      throw new Error("btnClearCanvas2D is outside the viewport: " + JSON.stringify({ left, right, top }));
    }
  }

  camScale *= 5.0;
  draw2DScene();
  assertClearButtonInView();
  // Explicitly cover the sheet anchor too, even when the rendered scene uses the fallback.
  syncClearCanvasButton2D({ sx0: 80, sy0: 90, sx1: 300, sy1: 220 }, viewW, viewH);
  if (clearBtn.style.right !== "auto") throw new Error("Expected the sheet anchor");
  assertClearButtonInView();
  syncClearCanvasButton2D(null, viewW, viewH);
  if (clearBtn.style.left !== "auto") throw new Error("Expected the viewport fallback");
  assertClearButtonInView();

  // Marquee [100, 100, 130, 130] -> ONLY H_HOLE and H_SLOT!
  const hits = hitTestMarquee2D(100, 100, 130, 130);
  if (JSON.stringify(hits) !== JSON.stringify(["H_HOLE", "H_SLOT"])) {
    throw new Error("Unexpected marquee hits: " + JSON.stringify(hits));
  }
  syncCanvasSelectionToReviseSidebar2D(hits);
  if (document.getElementById("revEntityList").children.length !== 2) {
    throw new Error("Revise sidebar did not filter strictly to the 2 box-selected entities!");
  }

  // Click X button -> everything cleared cleanly
  document.getElementById("hiddenFileInput").value = "C:\\\\fakepath\\\\YYJ-01.dwg";
  clearBtn.onclick({ preventDefault() {}, stopPropagation() {} });
  if (cadScene !== null || revState.dxfPath !== null || revState.entities.length !== 0 || legacyAuditIssues2D.length !== 0 || savedRegionPins2D.length !== 0) {
    throw new Error("clearCurrentDrawingStudio left stale state!");
  }
  if (document.getElementById("hiddenFileInput").value !== "") {
    throw new Error("hiddenFileInput was not reset!");
  }
  if (clearBtn.style.display !== "none") {
    throw new Error("btnClearCanvas2D should hide after clearing drawing!");
  }
  console.log("STRICT_MARQUEE_AND_CLEAR_OK");
`, sandbox);
""",
        encoding="utf-8",
    )
    proc = subprocess.run([node_bin, str(harness), str(js_path)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"STDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    assert "STRICT_MARQUEE_AND_CLEAR_OK" in proc.stdout



