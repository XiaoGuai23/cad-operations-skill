"""Offline command and Studio attribution. No downloads, native discovery or user tools."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import urllib.request

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core import cli
from cad_skill_core.cad_drivers import native_ops
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.mcp.studio_ui import render_studio_html


DWG = b"AC1032" + bytes(128)
ATTEMPTS = [
    {"engine_id": "libredwg", "operation": "write", "status": "failed", "error_code": "timeout", "warnings": 0},
    {"engine_id": "libredwg-alt", "operation": "write", "status": "succeeded", "error_code": None, "warnings": 1},
    {"engine_id": "acadsharp", "operation": "readback", "status": "succeeded", "error_code": None, "warnings": 0},
]


def forbidden(*args, **kwargs):
    pytest.fail("Unexpected install, network, desktop discovery or conversion")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    from ezdxf.addons import odafc

    monkeypatch.setattr(native_ops, "select_preferred_installation", forbidden)
    monkeypatch.setattr(native_ops, "execute_native_cad_job", forbidden)
    monkeypatch.setattr(native_ops, "setup_libredwg_converter", forbidden)
    monkeypatch.setattr(native_ops, "_find_libredwg_cli", lambda name: None)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(odafc, "is_installed", forbidden)


@pytest.fixture
def source(tmp_path):
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.modelspace().add_line((0, 0), (40, 0))
    doc.modelspace().add_linear_dim(base=(0, 6), p1=(0, 0), p2=(40, 0)).render()
    path = tmp_path / "原始图纸.DXF"
    doc.saveas(path)
    return path


def write_dwg(src, out, **kwargs):
    assert kwargs["preserve_default_color"] is True
    assert kwargs.get("libredwg_only", True) is True
    out.mkdir(parents=True, exist_ok=True)
    path = out / (kwargs["output_stem"] + ".dwg")
    path.write_bytes(DWG)
    return {
        "status": "succeeded", "dwg_path": str(path), "dwg_version": "AC1032", "driver_id": "libredwg",
        "engine_id": "libredwg-alt", "readback_driver_id": "acadsharp", "readback_engine_id": "acadsharp",
        "engine_attempts": ATTEMPTS, "fallback_used": True, "roundtrip_verified": True,
        "native_dimensions": {"count": 1, "types": {"linear": 1}},
    }


def reader(source):
    def read_dwg(src, out, **kwargs):
        assert src.read_bytes() == DWG and kwargs.get("libredwg_only", True) is True
        out.mkdir(parents=True, exist_ok=True)
        path = out / (kwargs["output_stem"] + ".dxf")
        shutil.copyfile(source, path)
        return {
            "status": "succeeded", "dxf_path": str(path), "dwg_version": "AC1032",
            "driver_id": "acadsharp", "engine_id": "acadsharp", "fallback_used": True,
            "engine_attempts": [
                {**ATTEMPTS[0], "operation": "read"}, {**ATTEMPTS[-1], "operation": "read"},
            ],
        }
    return read_dwg


def convert(source, out, *flags):
    return cli.main(["convert", str(source), "--output-dir", str(out), *flags, "--json"])


def test_cli_stages_original_and_versions_output(capsys, source, tmp_path, monkeypatch):
    data = source.read_bytes()
    out = tmp_path / "副本"
    out.mkdir()
    old = out / "制图.dwg"
    old.write_bytes(b"do not overwrite")

    def checked(src, folder, **kwargs):
        assert src != source and src.read_bytes() == data and folder != out
        assert kwargs["timeout_seconds"] == 17.5 and kwargs["expected_gear_sections"] == 2
        return write_dwg(src, folder, **kwargs)

    monkeypatch.setattr(native_ops, "convert_dxf_to_dwg_verified", checked)
    assert convert(source, out, "--output-stem", "制图", "--timeout", "17.5", "--expect-sections", "2") == 0
    result = json.loads(capsys.readouterr().out)
    dest = Path(result["output_path"])
    assert dest == out / "制图-v01.dwg" and str(dest) == result["dwg_path"]
    assert dest.read_bytes() == DWG and old.read_bytes() == b"do not overwrite" and source.read_bytes() == data
    assert result["source_sha256"] == hashlib.sha256(data).hexdigest()
    assert result["output_sha256"] == hashlib.sha256(DWG).hexdigest()
    assert result["engine_id"] == "libredwg-alt" and result["driver_id"] == "libredwg"
    assert result["engine_attempts"] == ATTEMPTS and result["readback_engine_id"] == "acadsharp"
    assert result["roundtrip_verified"] and result["fallback_used"] and result["native_dimensions"]["count"] == 1


def test_cli_dwg_read_rechecks_dimensions_and_gear_count(capsys, source, tmp_path, monkeypatch):
    monkeypatch.setattr(native_ops, "convert_dwg_to_dxf_verified", reader(source))
    original = tmp_path / "样件.DWG"
    original.write_bytes(DWG)
    out = tmp_path / "out"
    assert convert(original, out) == 0
    result = json.loads(capsys.readouterr().out)
    assert Path(result["dxf_path"]) == out / "样件.dxf"
    assert result["engine_id"] == "acadsharp" and result["native_dimensions"]["count"] == 1
    assert result["roundtrip_verified"] is False
    assert convert(original, out, "--output-stem", "拒绝", "--expect-sections", "1") == 1
    failure = json.loads(capsys.readouterr().out)
    assert failure["error_code"] == "gear-contour-review" and failure["engine_attempts"]
    assert not (out / "拒绝.dxf").exists() and "dxf_path" not in failure


@pytest.mark.parametrize("flag,value", [
    ("--timeout", "0"), ("--timeout", "nan"), ("--timeout", "inf"), ("--expect-sections", "-1"),
    ("--expect-sections", "0"), ("--output-stem", "../outside"), ("--output-stem", r"x\outside"),
    ("--output-stem", "CON"), ("--output-stem", "output.dwg"), ("--output-stem", ""),
])
def test_cli_rejects_bad_flags_before_engine(tmp_path, monkeypatch, flag, value, capsys):
    monkeypatch.setattr(native_ops, "convert_dwg_to_dxf_verified", forbidden)
    path = tmp_path / "a.dwg"
    path.write_bytes(DWG)
    assert convert(path, tmp_path / "out", flag, value) == 2
    assert json.loads(capsys.readouterr().err)["status"] == "error"
    assert not (tmp_path / "out").exists()


def test_cli_refuses_aliases_and_invalid_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(native_ops, "convert_dwg_to_dxf_verified", forbidden)
    path = tmp_path / "a.dwg"
    assert convert(path, tmp_path) == 2
    path.touch()
    assert convert(path, tmp_path) == 2
    path.write_bytes(DWG)
    assert convert(path, path) == 2
    alias = tmp_path / "a.dxf"
    try:
        os.link(path, alias)
    except OSError:
        # Sandboxed Windows may deny links. Still exercise the same-file guard.
        alias.write_bytes(DWG)
        samefile = Path.samefile
        monkeypatch.setattr(Path, "samefile", lambda p, q: (p == alias and q == path) or samefile(p, q))
    assert convert(path, tmp_path) == 2
    assert alias.read_bytes() == path.read_bytes() == DWG
    bad = tmp_path / "wrong.pdf"
    bad.write_bytes(DWG)
    assert convert(bad, tmp_path) == 2


@pytest.mark.parametrize("problem", ["no-proof", "wrong-path", "truncated", "changed-source"])
def test_cli_bad_candidate_is_never_published(source, tmp_path, monkeypatch, capsys, problem):
    def invalid(src, folder, **kwargs):
        result = write_dwg(src, folder, **kwargs)
        if problem == "no-proof":
            del result["roundtrip_verified"]
        elif problem == "wrong-path":
            result["dwg_path"] = str(source)
        elif problem == "truncated":
            Path(result["dwg_path"]).write_bytes(b"AC1032")
        else:
            source.write_bytes(b"new revision")
        return result

    monkeypatch.setattr(native_ops, "convert_dxf_to_dwg_verified", invalid)
    out = tmp_path / "out"
    assert convert(source, out) == 1
    failure = json.loads(capsys.readouterr().out)
    assert failure["error_code"] == "output-invalid" and "dwg_path" not in failure
    assert "output_path" not in failure and not out.exists()


def test_cli_unavailable_with_attempts_and_check_only(source, tmp_path, capsys, monkeypatch):
    out = tmp_path / "out"
    assert convert(source, out) == 1
    failure = json.loads(capsys.readouterr().out)
    assert failure["status"] == "unavailable" and failure["engine_attempts"] and not out.exists()

    def probe(*, libredwg_only):
        assert libredwg_only is True
        return {"ready": True, "available_engines": ["acadsharp"], "hint_zh": "就绪"}

    monkeypatch.setattr(native_ops, "probe_dwg_converter_status", probe)
    assert cli.main(["setup-dwg", "--check-only", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["available_engines"] == ["acadsharp"]


def upload(client, contents=DWG):
    return client.post("/api/v1/uploads/raw?filename=part.dwg", content=contents,
                       headers={"content-type": "application/octet-stream"})


def test_web_diagnostics_omit_private_binaries_but_explain_missing_readback(tmp_path, monkeypatch):
    info = {
        "ready": False, "active_driver": "libredwg", "hint_zh": "private-secret",
        "available_engines": ["libredwg", "private-secret"],
        "offline_engines": {"libredwg": {"read": False, "write": True}, "private-secret": {}},
        "dwg2dxf_path": "private-secret", "dxf2dwg_path": "private-secret",
    }

    def check(*, libredwg_only):
        assert libredwg_only is True
        return info

    monkeypatch.setattr(native_ops, "probe_dwg_converter_status", check)
    with TestClient(create_mcp_http_app(tmp_path / "web")) as client:
        res = client.get("/api/v1/drivers/dwg-status")
        assert res.status_code == 200 and "private-secret" not in res.text
        assert res.json()["available_engines"] == ["libredwg"] and "读取程序" in res.json()["hint_zh"]
        assert not res.json()["export_ready"] and res.json()["dxf2dwg_path"] is None
        monkeypatch.setattr(native_ops, "setup_libredwg_converter", lambda: {
            **info, "status": "installed", "ready": True, "message_zh": "private-secret", "install_dir": "private-secret",
        })
        setup = client.post("/api/v1/drivers/setup-dwg", json={})
        assert setup.status_code == 200 and setup.json()["status"] == "installed" and "private-secret" not in setup.text

        def failure():
            raise PermissionError("private-secret")

        monkeypatch.setattr(native_ops, "setup_libredwg_converter", failure)
        failed = client.post("/api/v1/drivers/setup-dwg", json={})
        assert failed.status_code == 502 and "private-secret" not in failed.text and "权限" in failed.json()["detail"]


def test_studio_reports_real_reader_writer_and_redacts_private_values(tmp_path, source, monkeypatch):
    def writer(src, out, **kwargs):
        result = write_dwg(src, out, **kwargs)
        result.update({
            "engine_attempts": [{**s, "stdout": "private-secret"} for s in ATTEMPTS],
            "stderr": "private-secret", "message_zh": "private-secret",
            "native_dimensions": {"count": 1, "private-secret": 7, "types": {"linear": 1, "private-secret": 8}},
        })
        return result

    monkeypatch.setattr(native_ops, "convert_dwg_to_dxf_verified", reader(source))
    monkeypatch.setattr(native_ops, "convert_dxf_to_dwg_verified", writer)
    with TestClient(create_mcp_http_app(tmp_path / "web")) as client:
        response = upload(client)
        assert response.status_code == 200, response.text
        imported = response.json()
        assert imported["engine_id"] == imported["conversion_driver"] == "acadsharp"
        assert imported["fallback_used"] and not imported["roundtrip_verified"]
        assert [a["operation"] for a in imported["engine_attempts"]] == ["read", "read"]
        req = {"dxf_path": imported["uploaded_path"], "expected_sha256": imported["inventory"]["sha256"]}
        export = client.post("/api/v1/tasks/export-dwg", json=req)
        assert export.status_code == 200, export.text
        assert "private-secret" not in export.text
        data = export.json()
        assert data["engine_attempts"] == ATTEMPTS
        assert data["engine_id"] == "libredwg-alt" and data["conversion_driver"] == data["driver_id"] == "libredwg"
        assert data["readback_engine_id"] == "acadsharp" and data["roundtrip_verified"] and data["fallback_used"]
        assert data["native_dimensions"] == {"count": 1, "types": {"linear": 1}}
        assert client.get(data["artifacts"][0]["download_url"]).content == DWG

        monkeypatch.setattr(native_ops, "convert_dxf_to_dwg_verified",
                            lambda *a, **k: {**writer(*a, **k), "roundtrip_verified": False})
        rejected = client.post("/api/v1/tasks/export-dwg", json=req)
        assert rejected.status_code == 422 and "artifacts" not in rejected.json()
        assert rejected.json()["error_code"] == "verification-failed" and "private-secret" not in rejected.text


def test_studio_never_promotes_or_deletes_outside_converter_files(tmp_path, source, monkeypatch):
    source_data = source.read_bytes()
    dwg = tmp_path / "private-secret.dwg"
    dwg.write_bytes(DWG)
    monkeypatch.setattr(native_ops, "convert_dwg_to_dxf_verified", lambda *a, **k: {
        "status": "succeeded", "dxf_path": str(source), "engine_id": "libredwg",
    })
    monkeypatch.setattr(native_ops, "convert_dxf_to_dwg_verified", lambda *a, **k: {
        "status": "succeeded", "dwg_path": str(dwg), "engine_id": "libredwg", "roundtrip_verified": True,
    })
    with TestClient(create_mcp_http_app(tmp_path / "web")) as client:
        failed = upload(client)
        assert failed.status_code == 422 and failed.json()["error_code"] == "output-invalid"
        assert source.read_bytes() == source_data
        accepted = client.post("/api/v1/uploads/raw?filename=drawing.dxf", content=source_data,
                               headers={"content-type": "application/octet-stream"})
        assert accepted.status_code == 200
        failed = client.post("/api/v1/tasks/export-dwg", json={"dxf_path": accepted.json()["uploaded_path"]})
        assert failed.status_code == 422 and failed.json()["error_code"] == "output-invalid"
        assert "private-secret" not in failed.text and dwg.read_bytes() == DWG


def test_studio_failure_details_are_limited_to_offline_engine_fields(tmp_path, monkeypatch):
    failure = {
        "status": "failed", "error_code": "private-secret", "driver_id": "private-secret",
        "engine_id": "private-secret", "native_reason": "private-secret", "dwg_version": "private-secret",
        "readback_engine_id": "private-secret", "message_zh": "private-secret", "fallback_used": True,
        "engine_attempts": [
            {**ATTEMPTS[0], "operation": "read", "error_code": "private-secret", "warnings": ["private-secret"]},
            {**ATTEMPTS[0], "operation": "private-secret"},
            {**ATTEMPTS[0], "engine_id": "private-secret"},
        ],
    }
    monkeypatch.setattr(native_ops, "convert_dwg_to_dxf_verified", lambda *a, **k: failure)
    with TestClient(create_mcp_http_app(tmp_path / "web")) as client:
        response = upload(client)
        assert response.status_code == 422 and "private-secret" not in response.text
        assert response.json()["engine_attempts"] == [{**ATTEMPTS[0], "operation": "read", "error_code": None}]
        assert response.json()["status"] == "dwg_conversion_failed"
        assert "uploaded_path" not in response.json()


def test_studio_export_feedback_distinguishes_writer_reader_and_passthrough(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required to exercise Studio actions")
    html = render_studio_html()
    js = html[html.index("async function exportCurrentDrawingAsDwg"):html.index("async function createStudioCheckpoint")]
    test = tmp_path / "feedback.cjs"
    test.write_text(js + """
const alerts = [];
const getActiveVersionBinding2D = () => ({dxfPath:"plate.dxf"});
const authHeaders = () => ({});
const setAlert = text => alerts.push(text);
const document = {createElement: () => ({click(){}})};
const URL = {createObjectURL:() => "test", revokeObjectURL(){}};
const setTimeout = () => {};
let ok = true;
const fetch = async url => url === "/result" ? {ok, blob:()=>({})} : {ok, json:async()=>({
    status: ok ? "exported" : "dwg_converter_unavailable", engine_id:"libredwg-alt", driver_id:"libredwg",
    readback_engine_id:"acadsharp", fallback_used:true, roundtrip_verified:true,
    artifacts:[{download_url:"/result", name:"result.dwg"}],
    engine_attempts:[{engine_id:"private-secret"},{engine_id:"acadsharp"},{engine_id:"acadsharp"}]
})};
(async () => {
  await exportCurrentDrawingAsDwg();
  ok = false;
  await exportCurrentDrawingAsDwg();
  alerts.push(dwgConversionSummary({conversion_driver:"dxf-passthrough", fallback_used:true}));
  console.log(JSON.stringify(alerts));
})().catch(err => {console.error(err);process.exit(1)});
""", encoding="utf-8")
    result = subprocess.run([node, str(test)], capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert result.returncode == 0, result.stderr
    _, success, _, failed, passthrough = json.loads(result.stdout)
    assert all(word in success for word in ["LibreDWG 备用程序", "ACadSharp 回读", "自动切换", "回读校验通过"])
    assert failed.count("ACadSharp") == 1 and "private-secret" not in failed and "不可用" in failed
    assert "未执行 DWG 转换" in passthrough and "切换" not in passthrough
