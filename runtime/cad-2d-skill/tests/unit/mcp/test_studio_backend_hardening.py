"""Backend hardening for CAD Operations Studio: MCP endpoint, error envelopes, async job policy,
uploads, domain mapping, restart recovery, compression/security headers, health, and CORS."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import subprocess
import sys

import ezdxf
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
import pytest

from cad_skill_core.mcp import create_mcp_http_app
from cad_skill_core.mcp import http_app as http_app_module
from cad_skill_core.mcp import task_queue as task_queue_module
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
from cad_skill_core.mcp.task_queue import AsyncCADJobManager

SRC_ROOT = Path(task_queue_module.__file__).resolve().parents[2]
API_KEY = "studio-hardening-key"


def _make_dxf(path: Path) -> Path:
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 4
    doc.modelspace().add_line((0, 0), (60, 0))
    doc.modelspace().add_circle((30, 20), 10.0)
    doc.saveas(path)
    return path


@pytest.fixture
def make_client(tmp_path):
    apps = []

    def _factory(name: str = "ws", *, raise_server_exceptions: bool = True, **kwargs):
        app = create_mcp_http_app(tmp_path / name, **kwargs)
        apps.append(app)
        return app, TestClient(app, raise_server_exceptions=raise_server_exceptions)

    yield _factory
    for app in apps:
        app.state.job_manager.shutdown()


# 1. /mcp ---------------------------------------------------------------------------------------


def test_mcp_endpoint_rejects_non_json_content_type(make_client):
    _, client = make_client()
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    resp = client.post("/mcp", content=payload, headers={"Content-Type": "text/plain"})
    assert resp.status_code == 415
    body = resp.json()
    assert body["jsonrpc"] == "2.0"
    assert body["error"]["code"] == -32600
    assert "application/json" in body["error"]["message"]

    missing = client.post("/mcp", content=payload, headers={"Content-Type": ""})
    assert missing.status_code == 415

    ok = client.post(
        "/mcp", content=payload, headers={"Content-Type": "application/json; charset=utf-8"}
    )
    assert ok.status_code == 200
    assert ok.json()["result"]["tools"]


def test_mcp_endpoint_dispatches_off_the_event_loop(make_client):
    app, client = make_client()
    seen: dict[str, bool] = {}
    dispatcher = app.state.dispatcher
    original = dispatcher.handle_payload

    def _spy(payload):
        try:
            asyncio.get_running_loop()
            seen["on_loop"] = True
        except RuntimeError:
            seen["on_loop"] = False
        return original(payload)

    dispatcher.handle_payload = _spy
    resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
    assert resp.status_code == 200
    assert seen == {"on_loop": False}


# 2. Exception handlers -------------------------------------------------------------------------


def test_unhandled_exceptions_return_json_500(make_client):
    app, client = make_client(raise_server_exceptions=False)

    def _boom() -> dict:
        raise RuntimeError("kaboom")

    app.add_api_route("/api/v1/__boom", _boom, methods=["GET"])
    resp = client.get("/api/v1/__boom")
    assert resp.status_code == 500
    assert resp.json() == {"status": "error", "error": "RuntimeError: kaboom", "detail": "RuntimeError: kaboom"}


def test_validation_errors_return_readable_string_detail(make_client):
    _, client = make_client()
    resp = client.post("/api/v1/jobs", json={"domain": "not_a_domain", "bogus": 1})
    assert resp.status_code == 422
    body = resp.json()
    assert body["status"] == "error"
    assert isinstance(body["detail"], str) and body["detail"] == body["error"]
    assert "domain" in body["detail"] and "bogus" in body["detail"]
    assert isinstance(body["errors"], list) and body["errors"]


def test_http_exception_detail_shape_unchanged(make_client):
    _, client = make_client()
    resp = client.get("/api/v1/jobs/job-does-not-exist")
    assert resp.status_code == 404
    assert set(resp.json()) == {"detail"}
    assert "unknown job_id" in resp.json()["detail"]


# 3. Async job sandbox policy -------------------------------------------------------------------


def test_async_jobs_refuse_mutating_tools_in_read_only_mode(make_client):
    _, client = make_client("ro_ws", read_only=True)
    resp = client.post("/api/v1/jobs", json={"domain": "pavement", "spec": {"x": 1}})
    assert resp.status_code == 403
    assert "READ_ONLY" in resp.json()["detail"]
    assert client.get("/api/v1/jobs").json()["jobs"] == []


def test_async_jobs_refuse_tools_outside_allowlist(make_client):
    _, client = make_client("allow_ws", allowed_tools=["cad_doctor"])
    resp = client.post("/api/v1/jobs", json={"domain": "pavement", "spec": {"x": 1}})
    assert resp.status_code == 403
    assert "allowlist" in resp.json()["detail"]


def test_async_worker_payload_carries_sandbox_policy(tmp_path, monkeypatch):
    sandbox = MCPWorkspaceSandbox(
        tmp_path / "policy_ws", read_only=True, allowed_tools=["cad_doctor", "cad_inventory_dxf"], max_dxf_entities=123
    )
    manager = AsyncCADJobManager(sandbox, max_workers=1)
    captured: dict[str, str] = {}

    class _FakeProc:
        returncode = 0

        def communicate(self, input=None, timeout=None):
            captured["input"] = input
            return (json.dumps({"isError": False, "structuredContent": {"status": "ok"}}) + "\n", "")

        def kill(self):
            pass

    monkeypatch.setattr(task_queue_module.subprocess, "Popen", lambda *a, **k: _FakeProc())
    try:
        rec = manager.submit_job(tool_name="cad_doctor", arguments={})
        manager._futures[rec["job_id"]].result(timeout=10)
    finally:
        manager.shutdown(wait=True)
    payload = json.loads(captured["input"])
    assert payload["read_only"] is True
    assert payload["allowed_tools"] == ["cad_doctor", "cad_inventory_dxf"]
    assert payload["max_dxf_entities"] == 123


def test_async_worker_subprocess_enforces_read_only_policy(tmp_path):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env.pop("CAD_MCP_READ_ONLY", None)
    env.pop("CAD_MCP_ALLOWED_TOOLS", None)
    req = {
        "workspace_root": str(tmp_path / "worker_ws"),
        "allowed_read_roots": [],
        "read_only": True,
        "allowed_tools": None,
        "max_dxf_entities": 100,
        "tool_name": "cad_generate_pavement",
        "arguments": {"spec": {}},
    }
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "cad_skill_core.mcp.task_queue", "--worker"],
        input=json.dumps(req).encode("utf-8"),
        capture_output=True,
        env=env,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    out = json.loads(proc.stdout.decode("utf-8").strip().splitlines()[-1])
    assert out["isError"] is True
    assert "READ_ONLY" in out["structuredContent"]["error"]


# 4. Uploads ------------------------------------------------------------------------------------


def test_upload_refused_in_read_only_mode(make_client, tmp_path):
    _, client = make_client("ro_up_ws", read_only=True)
    b64 = base64.b64encode(b"# hello\n").decode("ascii")
    resp = client.post("/api/v1/uploads", json={"filename": "note.md", "content_base64": b64})
    assert resp.status_code == 403


def test_upload_rejects_oversized_base64_before_decoding(make_client, monkeypatch):
    _, client = make_client("big_up_ws")
    monkeypatch.setattr(http_app_module, "_MAX_UPLOAD_B64_CHARS", 16)

    def _no_decode(*a, **k):  # pragma: no cover - must not be reached
        raise AssertionError("base64 must not be decoded for oversized payloads")

    monkeypatch.setattr(http_app_module.base64, "b64decode", _no_decode)
    resp = client.post("/api/v1/uploads", json={"filename": "note.md", "content_base64": "QUJD" * 10})
    assert resp.status_code == 413


def test_upload_rejects_invalid_base64(make_client):
    _, client = make_client("bad_b64_ws")
    resp = client.post("/api/v1/uploads", json={"filename": "note.md", "content_base64": "@@not*base64@@"})
    assert resp.status_code == 400
    assert "invalid base64" in resp.json()["detail"]


def test_upload_accepts_line_wrapped_base64(make_client):
    app, client = make_client("wrapped_ws")
    b64 = base64.encodebytes(b"# notes\n" * 40).decode("ascii")
    assert "\n" in b64
    resp = client.post("/api/v1/uploads", json={"filename": "note.md", "content_base64": b64})
    assert resp.status_code == 200, resp.text
    assert resp.json()["size"] == len(b"# notes\n" * 40)


def test_upload_cleans_up_file_when_post_processing_fails(make_client, tmp_path, monkeypatch):
    app, client = make_client("cleanup_ws", raise_server_exceptions=False)

    def _explode(*a, **k):
        raise RuntimeError("inventory exploded")

    monkeypatch.setattr(http_app_module, "call_mcp_tool", _explode)
    src = _make_dxf(tmp_path / "part.dxf")
    b64 = base64.b64encode(src.read_bytes()).decode("ascii")
    resp = client.post("/api/v1/uploads", json={"filename": "part.dxf", "content_base64": b64})
    assert resp.status_code == 500
    assert resp.json()["error"] == "RuntimeError: inventory exploded"
    uploads_root = app.state.sandbox.uploads_root
    assert not any(p.is_file() for p in uploads_root.glob("*part.dxf"))


# 5. Domain mapping -----------------------------------------------------------------------------


def test_jobs_reject_domains_without_async_tool(make_client):
    _, client = make_client("domain_ws")
    resp = client.post("/api/v1/jobs", json={"domain": "environmental_wwtp", "spec": {"a": 1}})
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert "environmental_wwtp" in detail and "Unsupported domain" in detail and "不支持" in detail
    assert client.get("/api/v1/jobs").json()["jobs"] == []

    pav = client.post("/api/v1/jobs", json={"domain": "pavement"})
    assert pav.status_code == 400
    assert pav.json()["detail"] == "pavement requires 'spec'"


def test_map_generate_to_tool_keeps_supported_domains():
    req = http_app_module.WebGenerateRequest(domain="pavement", spec={"a": 1})
    assert http_app_module._map_generate_to_tool(req) == ("cad_generate_pavement", {"spec": {"a": 1}})
    req = http_app_module.WebGenerateRequest(domain="electrical_sld", spec={"a": 1})
    assert http_app_module._map_generate_to_tool(req)[0] == "cad_generate_electrical_sld"


# 6. Restart recovery ---------------------------------------------------------------------------


def test_job_manager_fails_orphaned_jobs_on_startup(tmp_path):
    ws = tmp_path / "restart_ws"
    jobs_root = ws / "jobs"
    jobs_root.mkdir(parents=True)
    for job_id, status in (("job-1-running", "running"), ("job-2-queued", "queued"), ("job-3-done", "completed")):
        (jobs_root / f"{job_id}.json").write_text(
            json.dumps({"job_id": job_id, "status": status, "error": None}), encoding="utf-8"
        )
    manager = AsyncCADJobManager(MCPWorkspaceSandbox(ws), max_workers=1)
    try:
        assert manager.get_job("job-1-running")["status"] == "failed"
        assert manager.get_job("job-1-running")["error"] == "server restarted"
        assert manager.get_job("job-2-queued")["status"] == "failed"
        assert manager.get_job("job-3-done")["status"] == "completed"
        assert manager.get_job("job-3-done")["error"] is None
    finally:
        manager.shutdown()


# 7. Compression and HTML security headers ------------------------------------------------------


def test_studio_and_showcase_are_gzipped_with_security_headers(make_client):
    _, client = make_client("hdr_ws")
    for path in ("/studio", "/showcase", "/"):
        resp = client.get(path, headers={"Accept-Encoding": "gzip"})
        assert resp.status_code == 200
        assert resp.headers.get("content-encoding") == "gzip", path
        assert resp.headers["x-frame-options"] == "DENY"
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["referrer-policy"] == "no-referrer"
        assert resp.headers["cache-control"] == "no-cache"
        if path == "/studio":
            csp = resp.headers.get("content-security-policy", "")
            assert "script-src 'self' 'sha256-" in csp
            assert "'unsafe-inline'" not in csp.split("style-src")[0]
            assert "object-src 'none'" in csp
            assert "frame-ancestors 'none'" in csp
        else:
            assert "content-security-policy" not in resp.headers


def test_event_streams_are_not_gzipped(make_client):
    app, client = make_client("sse_ws")

    def _sse() -> StreamingResponse:
        return StreamingResponse(iter(["data: " + "x" * 4000 + "\n\n"]), media_type="text/event-stream")

    app.add_api_route("/api/v1/__sse", _sse, methods=["GET"])
    resp = client.get("/api/v1/__sse", headers={"Accept-Encoding": "gzip"})
    assert resp.status_code == 200
    assert "content-encoding" not in resp.headers


# 8. Health -------------------------------------------------------------------------------------


def test_health_hides_workspace_root_from_unauthenticated_callers(make_client):
    _, client = make_client("health_key_ws", api_key=API_KEY)
    anon = client.get("/api/v1/health")
    assert anon.status_code == 200
    assert "workspace_root" not in anon.json()
    authed = client.get("/api/v1/health", headers={"Authorization": f"Bearer {API_KEY}"})
    assert authed.json()["workspace_root"].endswith("health_key_ws")

    _, open_client = make_client("health_open_ws")
    assert "workspace_root" in open_client.get("/api/v1/health").json()


# 9. CORS ---------------------------------------------------------------------------------------


def test_cors_does_not_allow_credentials(make_client):
    _, client = make_client("cors_ws", cors_origins=["http://localhost:3000"])
    preflight = client.options(
        "/api/v1/tasks/generate",
        headers={"Origin": "http://localhost:3000", "Access-Control-Request-Method": "POST"},
    )
    assert preflight.status_code == 200
    assert preflight.headers.get("access-control-allow-origin") == "http://localhost:3000"
    assert "access-control-allow-credentials" not in preflight.headers



# 10. Round-two backend hardening ---------------------------------------------------------------


def test_raw_upload_matches_json_upload_and_enforces_guards(make_client, tmp_path, monkeypatch):
    app, client = make_client("raw_up_ws", api_key=API_KEY)
    src = _make_dxf(tmp_path / "raw_part.dxf")
    raw_bytes = src.read_bytes()
    auth = {"Authorization": f"Bearer {API_KEY}"}

    # Unauthenticated rejected
    unauth = client.post(
        "/api/v1/uploads/raw?filename=raw_part.dxf",
        content=raw_bytes,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert unauth.status_code == 401

    # Wrong Content-Type rejected (415) so simple cross-site posts cannot bypass CORS preflight
    bad_ct = client.post(
        "/api/v1/uploads/raw?filename=raw_part.dxf",
        content=raw_bytes,
        headers={**auth, "Content-Type": "text/plain"},
    )
    assert bad_ct.status_code == 415

    # Valid raw upload matches /api/v1/uploads payload keys & scene
    ok_raw = client.post(
        "/api/v1/uploads/raw?filename=raw_part.dxf",
        content=raw_bytes,
        headers={**auth, "Content-Type": "application/octet-stream"},
    )
    assert ok_raw.status_code == 200, ok_raw.text
    ok_json = client.post(
        "/api/v1/uploads",
        json={"filename": "raw_part.dxf", "content_base64": base64.b64encode(raw_bytes).decode("ascii")},
        headers=auth,
    )
    assert ok_json.status_code == 200
    d_raw, d_json = ok_raw.json(), ok_json.json()
    assert set(d_raw.keys()) == set(d_json.keys())
    assert d_raw["size"] == len(raw_bytes)
    assert d_raw["inventory"]["sha256"] == d_json["inventory"]["sha256"]
    assert d_raw["scene"]["primitive_count"] == d_json["scene"]["primitive_count"]

    # Read-only mode refuses raw uploads
    _, ro_client = make_client("raw_ro_ws", read_only=True)
    ro_resp = ro_client.post(
        "/api/v1/uploads/raw?filename=note.md",
        content=b"# hi\n",
        headers={"Content-Type": "application/octet-stream"},
    )
    assert ro_resp.status_code == 403

    # Streaming size cap rejects oversized body and cleans up partial file
    monkeypatch.setattr(http_app_module, "_MAX_UPLOAD_BYTES", 32)
    too_big = client.post(
        "/api/v1/uploads/raw?filename=big.md",
        content=b"x" * 128,
        headers={**auth, "Content-Type": "application/octet-stream"},
    )
    assert too_big.status_code == 413
    assert not list(app.state.sandbox.uploads_root.glob("*big.md"))


def test_upload_deduplicates_safety_scan_and_legacy_audit(make_client, tmp_path, monkeypatch):
    from cad_skill_core.mcp import security as security_mod

    _, client = make_client("dedup_up_ws")
    src = _make_dxf(tmp_path / "dedup.dxf")
    safety_calls = 0
    real_inspect = security_mod.inspect_dxf_safety_limits

    def _counting_inspect(p, *a, **kw):
        nonlocal safety_calls
        safety_calls += 1
        return real_inspect(p, *a, **kw)

    monkeypatch.setattr(security_mod, "inspect_dxf_safety_limits", _counting_inspect)
    resp = client.post(
        "/api/v1/uploads/raw?filename=dedup.dxf",
        content=src.read_bytes(),
        headers={"Content-Type": "application/octet-stream"},
    )
    assert resp.status_code == 200, resp.text
    assert safety_calls == 1
    body = resp.json()
    assert "legacy_audit" in body and "unified_acceptance" in body


def test_task_cad_scene_enforces_sandbox_limits_and_truncation_skips_extents(make_client, tmp_path, monkeypatch):
    from cad_skill_core.mcp import cad_scene as cad_scene_mod

    app, client = make_client("scene_guard_ws", max_dxf_entities=2)
    _, task_dir = app.state.sandbox.allocate_task_dir("many")
    out_dir = task_dir / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    dxf_p = out_dir / "drawing.dxf"
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    for i in range(6):
        msp.add_line((i * 10, 0), (i * 10 + 5, 5))
    dim = msp.add_linear_dim(base=(0, 15), p1=(0, 0), p2=(20, 0))
    dim.render()
    doc.saveas(dxf_p)

    # Exceeding max_dxf_entities -> 422 via sandbox.resolve_readable_file
    r_blocked = client.get(f"/api/v1/tasks/{task_dir.name}/cad-scene")
    assert r_blocked.status_code == 422

    # DIMENSION entities_meta includes dimtype, and truncated scene computes bounds without bbox.extents
    scene_full = cad_scene_mod.extract_dxf_vector_scene(dxf_p)
    dim_metas = [m for m in scene_full["entities_meta"].values() if m.get("t") == "DIMENSION"]
    assert dim_metas and isinstance(dim_metas[0].get("dimtype"), int)

    monkeypatch.setattr(cad_scene_mod, "_SCENE_PRIMITIVE_LIMIT", 3)

    def _forbid_extents(*a, **kw):
        raise AssertionError("bbox.extents must not run when preview is truncated")

    monkeypatch.setattr(cad_scene_mod.bbox, "extents", _forbid_extents)
    trunc = cad_scene_mod.extract_dxf_vector_scene(dxf_p)
    assert trunc["preview_truncated"] is True
    assert trunc["primitive_count"] == 3
    assert len(trunc["bounds_mm"]) == 4


def test_generate_stream_survives_replay_failure_and_enforces_concurrency_cap(make_client, monkeypatch):
    app, client = make_client("stream_ws", max_workers=1)

    def _boom_replay(*a, **kw):
        raise RuntimeError("replay exploded")

    monkeypatch.setattr(http_app_module, "extract_dxf_vector_scene", _boom_replay)
    resp = client.post(
        "/api/v1/tasks/generate-stream",
        json={"domain": "pavement", "pace_ms": 0, "spec": {"layers": [{"name": "AC-13", "material": "沥青", "thickness": 40}]}},
    )
    assert resp.status_code == 200
    text = resp.text
    assert "event: result" in text
    assert "event: done" in text

    # Saturate concurrency semaphore -> 429 JSON
    assert app.state.generate_stream_slots.acquire(blocking=False) is True
    try:
        busy = client.post(
            "/api/v1/tasks/generate-stream",
            json={"domain": "pavement", "pace_ms": 0, "spec": {"layers": [{"name": "AC-13", "material": "沥青", "thickness": 40}]}},
        )
        assert busy.status_code == 429
        assert "429" in str(busy.status_code) and busy.json()["status"] == "error"
    finally:
        app.state.generate_stream_slots.release()


def test_workspace_retention_sweep_preserves_normal_tasks_and_unlinks_symlinks(tmp_path):
    ws = tmp_path / "ret_ws"
    outside = tmp_path / "outside_keep.txt"
    outside.write_text("precious", encoding="utf-8")

    sb = MCPWorkspaceSandbox(ws)
    jm = AsyncCADJobManager(sb, max_workers=1)
    try:
        old_ts = 1_000_000.0
        now_ts = old_ts + 30 * 86400.0

        old_upload = sb.uploads_root / "old.dxf"
        old_upload.write_text("old", encoding="utf-8")
        os.utime(old_upload, (old_ts, old_ts))

        sym_upload = sb.uploads_root / "link_out.txt"
        try:
            sym_upload.symlink_to(outside)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise

        exp_dir = sb.tasks_root / "dwgexp-old"
        exp_dir.mkdir(parents=True)
        (exp_dir / "a.dwg").write_text("dwg", encoding="utf-8")
        os.utime(exp_dir / "a.dwg", (old_ts, old_ts))
        os.utime(exp_dir, (old_ts, old_ts))

        normal_task = sb.tasks_root / "task-keep-001"
        normal_task.mkdir(parents=True)
        os.utime(normal_task, (old_ts, old_ts))

        old_job = jm.jobs_root / "job-old-done.json"
        old_job.write_text(json.dumps({"job_id": "job-old-done", "status": "completed"}), encoding="utf-8")
        os.utime(old_job, (old_ts, old_ts))

        res = http_app_module.sweep_workspace_retention(sb, jm, max_age_days=14.0, now=now_ts)
        assert res["uploads"] >= 1
        assert res["dwg_exports"] == 1
        assert res["jobs"] == 1
        assert not old_upload.exists()
        assert not exp_dir.exists()
        assert not old_job.exists()
        assert normal_task.exists()
        assert outside.read_text(encoding="utf-8") == "precious"
    finally:
        jm.shutdown()


def test_revise_and_checkpoint_rollback_survive_post_commit_scene_errors(make_client, tmp_path, monkeypatch):
    app, client = make_client("post_commit_ws")
    src = _make_dxf(app.state.sandbox.uploads_root / "rev_me.dxf")
    inv = client.post("/api/v1/tasks/inventory", json={"dxf_path": str(src)}).json()
    line_h = next(e["handle"] for e in inv["entities"] if e["type"] == "LINE")

    cp = client.post("/api/v1/checkpoints", json={"action": "create", "dxf_path": str(src), "label": "snap"}).json()
    assert cp["status"] == "created"

    def _broken_scene(*a, **kw):
        raise RuntimeError("scene renderer boom")

    monkeypatch.setattr(http_app_module, "extract_dxf_vector_scene", _broken_scene)

    rev = client.post(
        "/api/v1/tasks/revise",
        json={
            "dxf_path": str(src),
            "plan": {
                "schema": "cad-revision/v1",
                "baseline_sha256": inv["sha256"],
                "units": "mm",
                "tolerance": 1e-4,
                "operations": [{"id": "op-1", "type": "delete_entities", "targets": [{"handle": line_h}]}],
            },
            "dry_run": False,
        },
    )
    assert rev.status_code == 200, rev.text
    rev_body = rev.json()
    assert rev_body["scene"] is None
    assert "scene renderer boom" in rev_body["scene_error"]
    assert rev_body["inventory"] is not None

    rb = client.post(
        "/api/v1/checkpoints",
        json={"action": "rollback", "checkpoint_id": cp["checkpoint_id"], "dxf_path": str(src)},
    )
    assert rb.status_code == 200, rb.text
    rb_body = rb.json()
    assert rb_body["scene"] is None
    assert "scene renderer boom" in rb_body["scene_error"]
