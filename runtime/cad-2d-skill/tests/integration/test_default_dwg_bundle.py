"""Standalone routing, pinned delivery checks and Studio setup permissions."""
from __future__ import annotations

import json
from pathlib import Path
import urllib.request

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core.cad_drivers import _installed_bundle as installed
from cad_skill_core.cad_drivers import native_ops, offline_engines
from cad_skill_core.inspection import project_editability as edit
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.revision.common import sha256_file


def installation(home: Path, version: str = "2.18.2") -> Path:
    active = "r123456789abc"
    runtime = home / "v" / active
    runtime.mkdir(parents=True)
    common = {"schema": 1, "version": version, "bundle_id": f"CAD-Skill-{version}-Win64"}
    (runtime / "skills.json").write_text(json.dumps(common), "utf8")
    (home / "active.txt").write_text(active + "\n", "ascii")
    (home / ".cad-skill-state.json").write_text(
        json.dumps(dict(common, product="CAD-Skill.Windows.v2", active=active)), "utf8",
    )
    return runtime


def test_current_runtime_only_no_python_import_and_explicit_portable_first(tmp_path, monkeypatch):
    base = tmp_path.resolve() / "CAD-Skill"
    assert installed._select(base) == installed._Selection()
    runtime = installation(base, "2.18.0")
    (base / "v" / "rffffffffffff").mkdir()
    (runtime / "install.py").write_text("raise AssertionError('foreign Python')", "utf8")
    selected = installed._select(base)
    assert selected.runtime == runtime and not selected.needs_repair
    monkeypatch.setattr(installed, "_SELECTED", selected)
    monkeypatch.setattr(offline_engines, "_BUNDLE_ROOT", None)
    assert offline_engines.bundle_root() == runtime
    (base / "active.txt").unlink()
    # During this job, only the already selected files can ever be used.
    assert offline_engines.bundle_root() == runtime
    assert not offline_engines.packaged_tool("dwgread")
    portable = tmp_path / "portable"
    monkeypatch.setattr(offline_engines, "_BUNDLE_ROOT", portable)
    assert offline_engines.bundle_root() == portable


@pytest.mark.parametrize("fault", ["absent", "traversal", "oversize", "metadata", "manifest", "stale"])
def test_invalid_active_record_never_uses_path_or_downloads(tmp_path, monkeypatch, fault):
    home = tmp_path.resolve() / "CAD-Skill"
    runtime = installation(home, "2.16.1" if fault == "stale" else "2.18.2")
    marker = home / "active.txt"
    record = home / ".cad-skill-state.json"
    if fault == "absent":
        marker.unlink()
        record.unlink()
    if fault == "traversal":
        marker.write_text("../external", "ascii")
    if fault == "oversize":
        marker.write_text("r123456789abc" + " " * 1024, "ascii")
    if fault == "metadata":
        record.write_text("[]", "ascii")
    if fault == "manifest":
        (runtime / "skills.json").write_text("{}", "ascii")
    selected = installed._select(home)
    assert selected.runtime is None and selected.needs_repair
    monkeypatch.setattr(installed, "_SELECTED", selected)
    monkeypatch.setattr(offline_engines, "_BUNDLE_ROOT", None)
    external = tmp_path / "外部"
    external.mkdir()
    (external / "dwg2dxf.exe").write_bytes(b"wrong entry")
    monkeypatch.setenv("LIBREDWG_BIN_DIR", str(external))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_k: pytest.fail("download attempted"))
    assert native_ops._find_libredwg_cli("dwg2dxf") is None
    result = native_ops.setup_libredwg_converter(force=True)
    assert result["bundled"] and not result["ready"] and not result["can_auto_install"]
    assert "修复" in result["hint_zh"]


def test_no_auto_discovery_when_user_tools_are_disabled(monkeypatch):
    monkeypatch.setenv("CAD_DISABLE_USER_TOOLS", "1")
    assert installed._default_home() is None


@pytest.mark.parametrize(("options", "provider", "show"), [
    ({}, {"bundled": False}, True),
    ({"read_only": True}, {"bundled": False}, False),
    ({"allowed_tools": ["cad_doctor"]}, {"bundled": False}, False),
    ({}, {"bundled": True}, False),
    ({}, {"bundled": False, "ready": True}, False),
    ({}, {}, False),
])
def test_studio_setup_matches_provider_and_server_policy(tmp_path, monkeypatch, options, provider, show):
    status = {"ready": False, "can_auto_install": True, "hint_zh": "private-path", **provider}
    monkeypatch.setattr(native_ops, "probe_dwg_converter_status", lambda **kw: status)
    monkeypatch.setattr(native_ops, "setup_libredwg_converter", lambda: pytest.fail("installation attempted"))
    with TestClient(create_mcp_http_app(tmp_path / "web", **options)) as client:
        response = client.get("/api/v1/drivers/dwg-status")
        assert response.status_code == 200 and "private-path" not in response.text
        assert response.json()["can_auto_install"] is show
        assert response.json()["bundled"] is provider.get("bundled", False)
        if provider.get("bundled"):
            assert "修复" in response.json()["hint_zh"]
        if options:
            assert client.post("/api/v1/drivers/setup-dwg", json={}).status_code == 403


def test_studio_reports_bundle_repair_without_fake_success(tmp_path, monkeypatch):
    monkeypatch.setattr(native_ops, "setup_libredwg_converter", lambda: {
        "status": "manual_action_required", "ready": False, "bundled": True,
        "message_zh": "private-path", "can_auto_install": True,
    })
    with TestClient(create_mcp_http_app(tmp_path / "web")) as client:
        result = client.post("/api/v1/drivers/setup-dwg", json={})
        assert result.status_code == 422 and "private-path" not in result.text
        assert result.json()["bundled"] and not result.json()["can_auto_install"]
        assert "修复" in result.json()["message_zh"]


@pytest.mark.parametrize(("engine", "driver"), [("libredwg-alt", "libredwg"), ("acadsharp", "acadsharp")])
def test_new_offline_review_accepts_alternate_but_replay_pins_reader(tmp_path, monkeypatch, engine, driver):
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"schema": "cad-project-editability/v1",
                                 "layers": [{"layer": "0", "minimum_counts": {"LINE": 1}}]}), "utf8")
    source = tmp_path / "part.dwg"
    source.write_bytes(b"AC1032" + bytes(128))
    entry = {"path": str(source), "sha256": sha256_file(source)}

    def read(snapshot, folder, **options):
        assert options["libredwg_only"] is True and snapshot != source
        folder.mkdir()
        doc = ezdxf.new("R2018")
        doc.modelspace().add_line((0, 0), (2, 0))
        doc.saveas(folder / "part.dxf")
        return {"status": "succeeded", "engine_id": engine, "driver_id": driver,
                "dxf_path": str(folder / "part.dxf")}

    monkeypatch.setattr(edit, "convert_dwg_to_dxf_verified", read)
    args = (*edit.load_project_rules(rules), entry)
    fresh = edit.project_editability_check(*args, libredwg_only=True)
    assert fresh["status"] == "passed" and fresh["evidence"]["readback_engine"] == engine
    pinned = edit.project_editability_check(*args, libredwg_only=True, _required_reader="libredwg")
    assert pinned["status"] == "failed" and "driver" in pinned["evidence"]["error"]
