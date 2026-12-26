"""Unit tests for out-of-tree Wheel asset resolution, dual pyproject parity, font security, CLI exit codes, and CI guards."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib
from types import SimpleNamespace
import zipfile

import ezdxf
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
import pytest
import yaml

import cad_skill_core
from cad_skill_core import cli, environment, web_assets
from cad_skill_core.autocad import executor as autocad_executor
from cad_skill_core.autocad.models import AutoCADRequest
from cad_skill_core.cad_drivers.vendors import DomesticCOMSession
from cad_skill_core.fonts import (
    FontPolicy,
    discover_fonts,
    inventory as font_inventory,
    load_font_policy,
    policy as font_policy_mod,
    resolve_font_policy_path,
)
from cad_skill_core.fonts.style_map import build_auto_style_font_map_for_doc, resolve_trusted_requested_font
from cad_skill_core.modeling3d.models import Model3DSpec
from cad_skill_core.modeling3d.projection import project_model3d_to_drawing_spec
from cad_skill_core.path_guard import MCPSandboxError
from cad_skill_core.revision import preview as revision_preview
from cad_skill_core.revision.common import RevisionError
from cad_skill_core.standards.sample_learner import learn_standard_from_dxf

REPO_ROOT = Path(__file__).resolve().parents[4]
RUNTIME_ROOT = Path(__file__).resolve().parents[2]


def _write_minimal_ttf(path: Path, family: str = "TestUntrustedFont", chars: str = "ABC123") -> Path:
    glyph_names = [".notdef", *[f"uni{ord(ch):04X}" for ch in sorted(set(chars))]]
    fb = FontBuilder(1000, isTTF=True)
    fb.setupGlyphOrder(glyph_names)
    fb.setupCharacterMap({ord(ch): f"uni{ord(ch):04X}" for ch in set(chars)})
    fb.setupGlyf({g: TTGlyphPen(None).glyph() for g in glyph_names})
    fb.setupHorizontalMetrics({g: (600, 0) for g in glyph_names})
    fb.setupHorizontalHeader(ascent=800, descent=-200)
    fb.setupNameTable({"familyName": family, "styleName": "Regular"})
    fb.setupOS2(sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200)
    fb.setupPost()
    fb.setupMaxp()
    fb.save(path)
    return path


def test_web_assets_out_of_tree_wheel_fallback_and_dxf_doc_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_site_pkg = tmp_path / "venv" / "lib" / "python3.12" / "site-packages" / "cad_skill_core"
    fake_web_assets = fake_site_pkg / "web_assets"
    (fake_web_assets / "knowledge" / "standards").mkdir(parents=True)
    (fake_web_assets / "knowledge" / "drawing-rules").mkdir(parents=True)
    (fake_web_assets / "templates" / "autocad").mkdir(parents=True)
    (fake_web_assets / "docs_bundle" / "examples" / "public-regressions" / "case-01" / "inputs").mkdir(parents=True)

    shutil.copy2(
        RUNTIME_ROOT / "knowledge" / "standards" / "gb-mechanical.yaml",
        fake_web_assets / "knowledge" / "standards" / "gb-mechanical.yaml",
    )
    shutil.copy2(
        RUNTIME_ROOT / "knowledge" / "drawing-rules" / "font-policy.yaml",
        fake_web_assets / "knowledge" / "drawing-rules" / "font-policy.yaml",
    )
    shutil.copy2(
        RUNTIME_ROOT / "templates" / "autocad" / "convert-and-plot.scr.j2",
        fake_web_assets / "templates" / "autocad" / "convert-and-plot.scr.j2",
    )
    sample_dxf = fake_web_assets / "docs_bundle" / "examples" / "public-regressions" / "case-01" / "inputs" / "part.dxf"
    doc = ezdxf.new("R2018")
    doc.modelspace().add_circle((0.0, 0.0), 25.0, dxfattribs={"layer": "0"})
    doc.saveas(sample_dxf)
    (fake_site_pkg / "__init__.py").write_text(f"__version__ = {cad_skill_core.__version__!r}\n", encoding="utf-8")
    (fake_web_assets / "__init__.py").write_text("# simulated wheel\n", encoding="utf-8")

    monkeypatch.setattr(web_assets, "__file__", str(fake_web_assets / "__init__.py"))
    monkeypatch.setattr(web_assets, "PACKAGE_WEB_ASSETS_ROOT", fake_web_assets)

    assert web_assets._candidate_repo_root() is None
    assert web_assets.resolve_knowledge_dir() == fake_web_assets / "knowledge"
    assert web_assets.resolve_templates_dir() == fake_web_assets / "templates"
    tpl_path = web_assets.resolve_template_file("autocad/convert-and-plot.scr.j2")
    assert tpl_path == (fake_web_assets / "templates" / "autocad" / "convert-and-plot.scr.j2").resolve()

    with pytest.raises(ValueError, match="invalid relative path"):
        web_assets.resolve_template_file("../secret.j2")

    resolved_dxf = web_assets.resolve_public_doc_or_example_file(
        "examples", "public-regressions/case-01/inputs/part.dxf"
    )
    assert resolved_dxf == sample_dxf.resolve()

    # AutoCAD script rendering works out-of-tree without parents[3]/templates
    req = AutoCADRequest(sample_dxf, tmp_path / "acad_out", tmp_path / "acad_work")
    rendered = autocad_executor._render_script(req)
    assert "_.AUDIT" in rendered and "_.QUIT" in rendered

    # 3D -> 2D auto-scale projection works out-of-tree without parents[3]/knowledge
    from cad_skill_core.modeling3d import compile_model3d_from_text

    spec_3d = compile_model3d_from_text("绘制一个外径 60、内孔 20、高度 40 的圆柱套筒")
    projected = project_model3d_to_drawing_spec(spec_3d, scale="auto")
    assert ":" in projected.sheet.scale

    # Sample DXF standard learner works out-of-tree without parents[3]/knowledge
    learned = learn_standard_from_dxf(sample_dxf)
    assert learned.standard.family == "GB/T"

    # Environment check with package_root=None uses packaged knowledge/templates & cad_skill_core *.py
    monkeypatch.setattr(environment, "__file__", str(fake_site_pkg / "environment.py"))
    (fake_site_pkg / "environment.py").write_text("# simulated wheel environment\n", encoding="utf-8")
    env_rep = environment.check_environment(skip_native=True)
    assert env_rep["resources"]["missing"] == []
    assert len(env_rep["resources"]["files"]) == 3


def test_autocad_executor_cleans_up_staging_tempdir_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dxf_in = tmp_path / "in.dxf"
    doc = ezdxf.new("R2018")
    doc.modelspace().add_line((0, 0), (10, 10))
    doc.saveas(dxf_in)

    fake_acad = tmp_path / "acad_bin"
    fake_acad.mkdir()
    acad_exe = fake_acad / "acad.exe"
    console_exe = fake_acad / "accoreconsole.exe"
    acad_exe.write_bytes(b"MZ-fake-acad")
    console_exe.write_bytes(b"MZ-fake-console")

    from cad_skill_core.autocad.models import AutoCADInstallation, ExecutableIdentity

    def _ident(p: Path) -> ExecutableIdentity:
        st = p.stat()
        return ExecutableIdentity(p.resolve(), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, "0" * 64, "CN=Test", "AA")

    inst = AutoCADInstallation(acad_exe, console_exe, "2023", fake_acad, _ident(acad_exe), _ident(console_exe), True)
    monkeypatch.setattr(autocad_executor, "discover_autocad", lambda _p=None: inst)
    monkeypatch.setattr(autocad_executor, "revalidate_installation", lambda _i: None)
    fake_sys32 = tmp_path / "Win" / "System32"
    fake_sys32.mkdir(parents=True)
    monkeypatch.setattr(autocad_executor, "_trusted_system_directory", lambda: fake_sys32)

    observed_cwds: list[Path] = []

    def _fake_fail_run(argv, *, cwd, env, timeout_seconds, stdout_path, stderr_path, **_kw):
        observed_cwds.append(cwd)
        assert cwd.is_dir()
        stdout_path.write_text("simulated failure", encoding="utf-8")
        stderr_path.write_text("", encoding="utf-8")
        return autocad_executor._ProcessOutcome(1, False)

    monkeypatch.setattr(autocad_executor, "_run_process", _fake_fail_run)
    work_dir = tmp_path / "work"
    res = autocad_executor.execute_autocad(AutoCADRequest(dxf_in, tmp_path / "out", work_dir, operations=("plot-pdf",)))
    assert res.status == "failed"
    assert len(observed_cwds) == 1
    assert not observed_cwds[0].exists(), "run-* staging directory should be cleaned up on exit"


def test_dual_pyproject_requirements_gitignore_and_built_wheel_contents(tmp_path: Path) -> None:
    root_toml = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    sub_toml = tomllib.loads((RUNTIME_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert root_toml["project"]["version"] == sub_toml["project"]["version"] == cad_skill_core.__version__
    assert root_toml["project"]["scripts"] == sub_toml["project"]["scripts"] == {
        "cad-skill": "cad_skill_core.cli:main",
        "cad-cn": "cad_skill_core.cad_cn:main",
    }
    assert root_toml["project"]["dependencies"] == sub_toml["project"]["dependencies"]
    assert root_toml["project"]["optional-dependencies"] == sub_toml["project"]["optional-dependencies"]
    for extra_key in ("step-hlr", "brep", "pdf-diff", "windows-com", "dev"):
        assert extra_key in root_toml["project"]["optional-dependencies"]

    root_pkg_data = root_toml["tool"]["setuptools"]["package-data"]["cad_skill_core"]
    sub_pkg_data = sub_toml["tool"]["setuptools"]["package-data"]["cad_skill_core"]
    assert root_pkg_data == sub_pkg_data
    assert "web_assets/templates/**/*" in root_pkg_data

    assert "hvac" in root_toml["project"]["keywords"]
    assert "hvac" in sub_toml["project"]["keywords"]
    assert "readme" in sub_toml["project"]
    assert "license" in sub_toml["project"]

    reqs = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "ezdxf>=1.4,<1.5" in reqs
    assert "fastapi>=" in reqs

    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "!runtime/cad-2d-skill/src/cad_skill_core/web_assets/docs_bundle/examples/public-regressions/case-*/inputs/*.dxf" in gitignore

    meta = json.loads((REPO_ROOT / ".github" / "repo-metadata.json").read_text(encoding="utf-8"))
    assert "hvac" in meta["topics"]

    # Build wheel without network and verify packaged template & knowledge assets exist in the archive
    whl_dir = tmp_path / "wheels"
    whl_dir.mkdir()
    subprocess.run(
        [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", str(REPO_ROOT), "-w", str(whl_dir)],
        check=True,
        capture_output=True,
        text=True,
    )
    whl_files = list(whl_dir.glob("cad_operations_skill-*.whl"))
    assert len(whl_files) == 1
    with zipfile.ZipFile(whl_files[0]) as zf:
        names = set(zf.namelist())
    assert not any("__pycache__/" in name or name.endswith((".pyc", ".pyo")) for name in names)
    assert "cad_skill_core/environmental/workflows.py" in names
    for module in (
        "cad_cn.py", "drawing_time.py", "drawing_time_io.py",
        "cad_drivers/_libredwg_bylayer.py", "cad_drivers/bylayer.py",
        "inspection/sheet_integrity.py", "inspection/sheet_references.py",
        "modeling3d/sw_features.py", "modeling3d/sw_convert.py", "modeling3d/sw_delivery.py",
        "mcp/sw_studio.py", "web_assets/docs_bundle/references/local-drawing.md",
    ):
        assert f"cad_skill_core/{module}" in names
    assert any(n.startswith("cad_skill_core/web_assets/assets/solidworks/") and n.endswith(".js") for n in names)
    assert "cad_skill_core/web_assets/docs_bundle/examples/wwtp_yard_spec.json" in names
    assert "cad_skill_core/web_assets/docs_bundle/references/catia-v5-and-step.md" in names
    for module in ("catia_part_probe", "catia_input", "catia_surface", "catia_product", "catia_pair",
                   "catia_placement", "catia_stl", "catia_assembly", "catia_step_writer", "step_integrity",
                   "catia_auxiliary", "catia_cylinder_mesh", "catia_intersections", "catia_mixed",
                   "catia_boundaries", "catia_ball_trims", "catia_offsets", "catia_cgr", "catia_cgr_edges",
                   "catia_cgr_screen", "catia_cgr_surfaces",
                   "catia_periodic", "catia_recovery", "catia_revolution", "catia_rolling_ball",
                   "catia_ruled", "catia_spherical", "catia_topology", "catia_trim_accuracy", "catia_trim_mesh",
                   "_projection_output", "projected_assembly", "projected_circles", "projected_dimensions"):
        assert f"cad_skill_core/modeling3d/{module}.py" in names
    assert not any(name.lower().endswith((".catpart", ".catproduct", "/cadmpeg.exe")) for name in names)
    assert "cad_skill_core/web_assets/templates/autocad/convert-and-plot.scr.j2" in names
    assert "cad_skill_core/web_assets/knowledge/standards/gb-mechanical.yaml" in names


def test_vendors_com_session_missing_pywin32_raises_clear_runtime_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "win32com", None)
    monkeypatch.setitem(sys.modules, "win32com.client", None)
    session = DomesticCOMSession("AutoCAD.Application")
    with pytest.raises(RuntimeError, match="pywin32"):
        with session:
            pass


def test_font_policy_env_override_inventory_lock_and_untrusted_path_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. CAD_FONT_POLICY_PATH overrides default resolution but NOT explicit `load_font_policy(path)`
    override_yaml = tmp_path / "ci-font-policy.yaml"
    override_yaml.write_text(
        yaml.safe_dump({"fonts": {"cjk": ["Unifont"], "latin": ["Unifont"], "engineering": ["Unifont"]}}),
        encoding="utf-8",
    )
    explicit_yaml = tmp_path / "explicit-policy.yaml"
    explicit_yaml.write_text(
        yaml.safe_dump({"fonts": {"cjk": ["SimHei"], "latin": ["Arial"], "engineering": ["Arial"]}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CAD_FONT_POLICY_PATH", str(override_yaml))
    assert resolve_font_policy_path() == override_yaml.resolve()
    assert font_policy_mod.resolve_font_policy_path() == override_yaml.resolve()
    pol_default = load_font_policy()
    assert isinstance(pol_default, FontPolicy) and pol_default.cjk == ("Unifont",)
    pol_explicit = load_font_policy(explicit_yaml)
    assert pol_explicit.cjk == ("SimHei",)

    # 2. Thread-safe font discovery cache lock
    font_dir = tmp_path / "trusted_fonts"
    font_dir.mkdir()
    _write_minimal_ttf(font_dir / "threadfont.ttf", family="ThreadSafeFont", chars="ABCD")
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: discover_fonts((font_dir,)), range(18)))
    assert all(inv.find("ThreadSafeFont") is not None for inv in results)
    assert hasattr(font_inventory, "_FONT_FACE_CACHE_LOCK")

    # 3. Untrusted host font path in DXF STYLE is rejected, while trusted root path succeeds
    untrusted_dir = tmp_path / "untrusted_payload"
    untrusted_dir.mkdir()
    untrusted_ttf = _write_minimal_ttf(untrusted_dir / "evil_probe.ttf", family="EvilProbeFont", chars="TEST")

    assert resolve_trusted_requested_font(str(untrusted_ttf)) is None
    assert resolve_trusted_requested_font(str(font_dir / "threadfont.ttf"), extra_roots=(font_dir,)) == (
        font_dir / "threadfont.ttf"
    ).resolve()

    doc = ezdxf.new("R2018")
    doc.styles.get("Standard").dxf.font = str(untrusted_ttf)
    doc.modelspace().add_text("TEST", dxfattribs={"style": "Standard", "height": 2.5})

    style_map = build_auto_style_font_map_for_doc(doc)
    assert Path(style_map["standard"]).resolve() != untrusted_ttf.resolve()

    with pytest.raises(RevisionError, match="font unavailable"):
        revision_preview._font_path(doc.styles.get("Standard"), {})


def test_cli_version_flags_exit_codes_utf8_bom_and_mcp_error_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. --version outputs __version__ and returns 0
    assert cli.main(["--version"]) == 0
    ver_out = capsys.readouterr().out
    assert cad_skill_core.__version__ in ver_out

    # 2. setup-dwg --check-only returns 0 when ready and 1 when not ready without network calls
    from cad_skill_core.cad_drivers import native_ops

    monkeypatch.setattr(
        native_ops,
        "setup_libredwg_converter",
        lambda **_kw: (_ for _ in ()).throw(AssertionError("must not download in --check-only mode")),
    )
    monkeypatch.setattr(
        native_ops,
        "probe_dwg_converter_status",
        lambda *, libredwg_only: {"ready": False, "import_ready": False, "export_ready": False, "active_driver": None, "hint_zh": "missing"},
    )
    assert cli.main(["setup-dwg", "--check-only", "--json"]) == 1
    capsys.readouterr()

    monkeypatch.setattr(
        native_ops,
        "probe_dwg_converter_status",
        lambda *, libredwg_only: {"ready": True, "import_ready": True, "export_ready": True, "active_driver": "libredwg", "hint_zh": "ok"},
    )
    assert cli.main(["setup-dwg", "--check-only", "--json"]) == 0
    chk_payload = json.loads(capsys.readouterr().out)
    assert chk_payload["check_only"] is True and chk_payload["ready"] is True

    # 3. bridge-suite supports all new parity CLI flags & non-zero exit on missing bar
    parsed_bs = cli._parser().parse_args(
        [
            "bridge-suite",
            "--sheet-scheme",
            "wenchang_22",
            "--calc-only",
            "--drbridge-tendon-model",
            str(tmp_path / "tendon.json"),
            "--substructure-fem",
            str(tmp_path / "sub.json"),
            "--fem-solver",
            "builtin_frame_fem",
            "--baseline",
            str(tmp_path / "base.json"),
            "--student-info",
            str(tmp_path / "student.json"),
            "--learn-docx",
            str(tmp_path / "ref.docx"),
            "--learn-dxf",
            str(tmp_path / "ref.dxf"),
            "--template-dir",
            str(tmp_path / "mem"),
            "--lookup-bar",
            "N1",
            "--with-previews",
            "--no-previews",
            "--out",
            str(tmp_path / "bs_out"),
            "--json",
        ]
    )
    assert parsed_bs.sheet_scheme == "wenchang_22"
    assert parsed_bs.calc_only is True
    assert parsed_bs.fem_solver == "builtin_frame_fem"
    assert parsed_bs.lookup_bar == "N1"

    assert cli.main(["bridge-suite", "--lookup-bar", "N1", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["bridge-suite", "--lookup-bar", "NONEXISTENT_BAR_999", "--json"]) == 1
    capsys.readouterr()

    # 4. bridge-calc exit code 1 on found=False or failed calculation, plus UTF-8 BOM params
    assert cli.main(["bridge-calc", "--mode", "lookup-bar", "--bar-id", "NONEXISTENT_BAR_999", "--json"]) == 1
    capsys.readouterr()

    bad_bridge_params = tmp_path / "bom_bad_bridge.json"
    bad_bridge_params.write_bytes(
        "\ufeff".encode("utf-8")
        + json.dumps({"preset": "wenchang", "seismic_checks": {"status": "failed"}}).encode("utf-8")
    )
    assert cli.main(["bridge-calc", "--mode", "full", "--strict", "--params", str(bad_bridge_params), "--json"]) == 1
    capsys.readouterr()

    # 5. learn-template without --docx and without --dxf returns exit code 2
    assert cli.main(["learn-template", "--json"]) == 2
    capsys.readouterr()

    # 6. live-session --snapshot returns 1 when not connected
    from cad_skill_core.cad_drivers import live_session

    monkeypatch.setattr(
        live_session,
        "capture_live_session_snapshot",
        lambda *_a, **_kw: {"status": "not_connected", "session": {"connected": False}, "preview_png_path": None},
    )
    assert cli.main(["live-session", "--snapshot", "--out", str(tmp_path / "live_out"), "--json"]) == 1
    capsys.readouterr()

    # 7. score-drawing reads UTF-8 BOM rubrics and returns 1 when not passed
    dxf_empty = tmp_path / "empty.dxf"
    ezdxf.new("R2018").saveas(dxf_empty)
    bom_rubric = tmp_path / "bom_rubric.json"
    bom_rubric.write_bytes(
        "\ufeff".encode("utf-8")
        + json.dumps({"criteria": [{"id": "R-1", "description": "need 5 dims", "weight": 100, "min_dimensions": 5}]}).encode("utf-8")
    )
    assert cli.main(["score-drawing", str(dxf_empty), "--rubrics", str(bom_rubric), "--json"]) == 1
    capsys.readouterr()

    # 8. generate-pavement accepts UTF-8 BOM spec JSON cleanly
    bom_pav = tmp_path / "bom_pavement.json"
    bom_pav.write_bytes(
        "\ufeff".encode("utf-8")
        + json.dumps(
            {
                "title": "BOM 路面测试",
                "width": 8000,
                "vertical_exaggeration": 5,
                "layers": [{"name": "上面层", "material": "AC-13C", "thickness": 40}],
            },
            ensure_ascii=False,
        ).encode("utf-8")
    )
    assert cli.main(["generate-pavement", "--spec", str(bom_pav), "--out", str(tmp_path / "pav_bom"), "--json"]) == 0
    capsys.readouterr()

    # 9. reconstruct-tianzheng atomic output & returns 1 if audit reports errors
    tz_in = tmp_path / "tz_src.dxf"
    doc_tz = ezdxf.new("R2018")
    doc_tz.modelspace().add_line((0, 0), (100, 0))
    doc_tz.saveas(tz_in)
    tz_out = tmp_path / "tz_out" / "clean.dxf"
    assert cli.main(["reconstruct-tianzheng", str(tz_in), "--out", str(tz_out), "--json"]) == 0
    assert tz_out.is_file()
    assert [p.name for p in tz_out.parent.iterdir()] == ["clean.dxf"]
    capsys.readouterr()

    real_readfile = ezdxf.readfile

    def _audit_err_readfile(p):
        d = real_readfile(p)
        monkeypatch.setattr(d, "audit", lambda: SimpleNamespace(has_errors=True, errors=["mock_audit_err"]))
        return d

    monkeypatch.setattr(ezdxf, "readfile", _audit_err_readfile)
    assert cli.main(["reconstruct-tianzheng", str(tz_in), "--out", str(tmp_path / "tz_bad.dxf"), "--json"]) == 1
    assert not (tmp_path / "tz_bad.dxf").exists()
    monkeypatch.setattr(ezdxf, "readfile", real_readfile)
    capsys.readouterr()

    # 10. generate-hvac validates model pre-drafting and audits set post-drafting, returning 1 on error
    real_hvac_json = json.loads(
        (REPO_ROOT / "cases" / "hvac-comprehensive-building" / "intermediate" / "network_model" / "heating_network_model.json").read_text(
            encoding="utf-8"
        )
    )
    bad_hvac_payload = {**real_hvac_json, "risers": [], "radiators": [], "pipe_segments": []}
    bad_hvac_model = tmp_path / "bad_hvac.json"
    bad_hvac_model.write_text(json.dumps(bad_hvac_payload, ensure_ascii=False), encoding="utf-8")
    assert (
        cli.main(
            [
                "generate-hvac",
                "--model",
                str(bad_hvac_model),
                "--base-dxf",
                str(tz_in),
                "--out",
                str(tmp_path / "hvac_bad_out"),
                "--json",
            ]
        )
        == 1
    )
    assert not (tmp_path / "hvac_bad_out").exists()
    capsys.readouterr()

    # Post-drafting audit runs automatically in generate-hvac and returns 1 when audit reports errors
    valid_hvac_model = REPO_ROOT / "cases" / "hvac-comprehensive-building" / "intermediate" / "network_model" / "heating_network_model.json"
    assert (
        cli.main(
            [
                "generate-hvac",
                "--model",
                str(valid_hvac_model),
                "--base-dxf",
                str(tz_in),
                "--out",
                str(tmp_path / "hvac_ok_out"),
                "--json",
            ]
        )
        == 0
    )
    ok_hvac_out = json.loads(capsys.readouterr().out)
    assert ok_hvac_out["audit_summary"]["overall_passed"] is True

    from cad_skill_core.hvac import auditor as hvac_auditor

    monkeypatch.setattr(
        hvac_auditor,
        "audit_hvac_drawing_set",
        lambda *_a, **_kw: {"overall_passed": False, "error_count": 2, "warning_count": 0, "issues": [{"severity": "error"}]},
    )
    assert (
        cli.main(
            [
                "generate-hvac",
                "--model",
                str(valid_hvac_model),
                "--base-dxf",
                str(tz_in),
                "--out",
                str(tmp_path / "hvac_post_fail_out"),
                "--json",
            ]
        )
        == 1
    )
    capsys.readouterr()

    # 11. _mcp_command handles MCPSandboxError & OSError cleanly without traceback
    from cad_skill_core.mcp import stdio_server

    monkeypatch.setattr(
        stdio_server,
        "serve_stdio",
        lambda **_kw: (_ for _ in ()).throw(MCPSandboxError("sandbox blocked workspace")),
    )
    assert cli.main(["mcp-stdio"]) == 2
    assert "sandbox blocked workspace" in capsys.readouterr().err

    monkeypatch.setattr(
        stdio_server,
        "serve_stdio",
        lambda **_kw: (_ for _ in ()).throw(OSError("pipe broken")),
    )
    assert cli.main(["mcp-stdio"]) == 1
    assert "pipe broken" in capsys.readouterr().err


def test_ci_workflow_and_node_skip_regression_guards() -> None:
    v216_text = (
        RUNTIME_ROOT / "tests" / "integration" / "test_v2_16_1_missing_params_and_ci_regressions.py"
    ).read_text(encoding="utf-8")
    assert 'pytest.skip("node binary not available")' in v216_text
