"""Comprehensive unit tests for MCP protocol stack, sandbox, HTTP security, HVAC tools, and CAD driver hardening."""

from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile

import ezdxf
from fastapi.testclient import TestClient
from PIL import Image
import pytest

import cad_skill_core
from cad_skill_core.benchmark.skill_routing_eval import run_skill_routing_evaluation
from cad_skill_core.cad_drivers.delivery_evidence import resolve_plot_layouts
from cad_skill_core.cad_drivers.live_draw import build_com_replay_script
from cad_skill_core.cad_drivers.live_session import (
    _minimal_powershell_env,
    _resolve_windows_powershell,
)
from cad_skill_core.cad_drivers.models import (
    NativeJobRequest,
    format_scr_plot_layout,
    validate_safe_plot_layout_name,
)
from cad_skill_core.cad_drivers.native_ops import (
    _find_libredwg_cli,
    _minimal_cli_tool_env,
    validate_3dsolid_script_allowlist,
)
from cad_skill_core.hvac import (
    HeatingNetworkModel,
    PipeSegmentEdge,
    RadiatorGroupNode,
    RiserGroupNode,
    ScheduleEntry,
    SpecialtyDeviceNode,
)
from cad_skill_core.mcp import (
    MCPDispatcher,
    MCPSandboxError,
    MCPWorkspaceSandbox,
    call_mcp_tool,
    create_mcp_http_app,
    list_mcp_tools,
)
from cad_skill_core.mcp.cad_scene import extract_dxf_vector_scene
from cad_skill_core.mcp.protocol import SERVER_INFO, SUPPORTED_PROTOCOL_VERSIONS
from cad_skill_core.mcp.stdio_server import serve_stdio
from cad_skill_core.mcp.task_queue import AsyncCADJobManager
from cad_skill_core.revision.checkpoints import create_dxf_checkpoint


def _make_simple_dxf(path: Path, *, circle_count: int = 3, with_polyline: bool = False) -> Path:
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    doc.layers.add("OUTLINE", color=7)
    doc.layers.add("DIM", color=3)
    msp = doc.modelspace()
    for idx in range(circle_count):
        msp.add_circle((idx * 30.0, 0.0), 6.0, dxfattribs={"layer": "OUTLINE"})
    msp.add_line((0.0, -20.0), (100.0, -20.0), dxfattribs={"layer": "DIM"})
    if with_polyline:
        msp.add_lwpolyline([(0.0, 0.0), (100.0, 0.0), (100.0, 60.0), (0.0, 60.0)], close=True, dxfattribs={"layer": "OUTLINE"})
    doc.saveas(path)
    return path


def _make_synthetic_hvac_model(with_floors: bool = False) -> HeatingNetworkModel:
    risers = [
        RiserGroupNode(
            riser_id="L1",
            position_label="北侧1跨",
            room_range="101～501",
            side="north",
            bay_index=0,
            x_mm=6000.0,
            y_mm=15000.0,
            supply_offset_dx_mm=-150.0,
            return_offset_dx_mm=150.0,
            floors_served=(1, 2),
            heat_load_w=4000,
            flow_kg_h=140,
            total_room_sections=48,
            sections_by_floor={"1F": 24, "2F": 24},
            diameters_by_segment={"5F_to_4F": "DN20", "3F_to_2F": "DN15"},
            loop_dp_kpa=18.5,
            balancing_dp_pa=0,
        ),
        RiserGroupNode(
            riser_id="L2",
            position_label="南侧1跨",
            room_range="102～502",
            side="south",
            bay_index=1,
            x_mm=13200.0,
            y_mm=600.0,
            supply_offset_dx_mm=-150.0,
            return_offset_dx_mm=150.0,
            floors_served=(1, 2),
            heat_load_w=3200,
            flow_kg_h=112,
            total_room_sections=32,
            sections_by_floor={"1F": 16, "2F": 16},
            diameters_by_segment={"5F_to_4F": "DN20", "3F_to_2F": "DN15"},
            loop_dp_kpa=18.0,
            balancing_dp_pa=500,
        ),
    ]
    radiators = [
        RadiatorGroupNode("RAD-101", 1, "101", "办公室", "L1", "TZ4-6-5", 24, (12, 12), 7500.0, 15000.0, 0.0),
        RadiatorGroupNode("RAD-201", 2, "201", "办公室", "L1", "TZ4-6-5", 24, (12, 12), 7500.0, 15000.0, 3.3),
        RadiatorGroupNode("RAD-102", 1, "102", "办公室", "L2", "TZ4-6-5", 16, (16,), 11800.0, 600.0, 0.0),
        RadiatorGroupNode("RAD-202", 2, "202", "办公室", "L2", "TZ4-6-5", 16, (16,), 11800.0, 600.0, 3.3),
    ]
    segs = [
        PipeSegmentEdge("g1", "supply_main", "DN40", (0.0, 8000.0, 7000.0), (6000.0, 8000.0, 7000.0), 6.0, 252, from_node="THERMAL_ENTRANCE", to_node="MS0"),
        PipeSegmentEdge("g2", "supply_main", "DN25", (6000.0, 8000.0, 7000.0), (13200.0, 8000.0, 7000.0), 7.2, 112, from_node="MS0", to_node="MS1"),
        PipeSegmentEdge("h1", "return_main", "DN25", (6000.0, 8000.0, -500.0), (13200.0, 8000.0, -500.0), 7.2, 140, from_node="MR0", to_node="MR1"),
        PipeSegmentEdge("h2", "return_main", "DN40", (13200.0, 8000.0, -500.0), (16000.0, 8000.0, -500.0), 2.8, 252, from_node="MR1", to_node="TURN"),
        PipeSegmentEdge("Z1", "total_return_main", "DN40", (16000.0, 7500.0, -650.0), (0.0, 7500.0, -650.0), 16.0, 252, from_node="TURN", to_node="THERMAL_ENTRANCE"),
        PipeSegmentEdge("L1-S", "riser_supply", "DN20", (5850.0, 15000.0, 7000.0), (5850.0, 15000.0, 200.0), 6.8, 140, from_node="MS0", to_node="L1_S"),
        PipeSegmentEdge("L1-R", "riser_return", "DN20", (6150.0, 15000.0, 4000.0), (6150.0, 15000.0, -500.0), 4.5, 140, from_node="L1_R", to_node="MR0"),
        PipeSegmentEdge("L2-S", "riser_supply", "DN20", (13050.0, 600.0, 7000.0), (13050.0, 600.0, 200.0), 6.8, 112, from_node="MS1", to_node="L2_S"),
        PipeSegmentEdge("L2-R", "riser_return", "DN20", (13350.0, 600.0, 4000.0), (13350.0, 600.0, -500.0), 4.5, 112, from_node="L2_R", to_node="MR1"),
    ]
    for rad in radiators:
        segs.append(PipeSegmentEdge(f"BS-{rad.node_id}", "branch_supply", "DN15", (0, 0, 0), (1, 1, 0), 1.5, 50, from_node=f"{rad.riser_id}_S", to_node=rad.node_id))
        segs.append(PipeSegmentEdge(f"BR-{rad.node_id}", "branch_return", "DN15", (1, 1, 0), (0, 0, 0), 1.5, 50, from_node=rad.node_id, to_node=f"{rad.riser_id}_R"))

    floors_dict = {}
    if with_floors:
        floor_cfg = {
            "sheet_outer_bounds_mm": [-12000.0, -10000.0, 32000.0, 26000.0],
            "building_origin_mm": [0.0, 0.0],
            "x_axes_mm": [0.0, 6000.0, 12000.0, 18000.0],
            "x_axis_labels": ["1", "2", "3", "4"],
            "y_axes_mm": [0.0, 6800.0, 9200.0, 16000.0],
            "y_axis_labels": ["A", "B", "C", "D"],
        }
        floors_dict = {"1F": floor_cfg, "3F": floor_cfg, "5F": floor_cfg}

    return HeatingNetworkModel(
        schema="hvac-network-model/v1",
        project_name="MCP暖通单元测试楼",
        organization="测试设计院",
        advisors="测试导师",
        design_standard="GB/T 50114-2010",
        parameters={
            "supply_temp_c": 75.0,
            "return_temp_c": 50.0,
            "outdoor_temp_c": -3.4,
            "heated_area_m2": 400.0,
            "total_heat_load_kw": 7.2,
            "design_flow_kg_h": 252,
            "most_unfavorable_dp_kpa": 18.5,
            "total_radiator_sections": 80,
            "total_radiator_groups": 6,
            "radiator_code": "TZ4-6-5",
            "radiator_model_short": "TZ4-6-5铸铁散热器",
        },
        building_grid={"building_length_mm": 18000.0, "building_width_mm": 16000.0, "floors": floors_dict},
        risers=risers,
        radiators=radiators,
        pipe_segments=segs,
        devices=[SpecialtyDeviceNode("D1", "expansion_tank", "膨胀水箱", "0.15m³", 1, 2, (-1000.0, 8000.0, 8000.0))],
        schedule_entries=[ScheduleEntry(1, "设备", "散热器", "TZ4-6-5", "片", "80", "窗下明装")],
        design_notes=["1. MCP 自动化审查测试。"],
        discrepancy_notes=[{"id": "T1", "summary_short": "测试记录。"}],
    )


# ======================================================================
# 1. Sandbox Hardening (P0-1 & P0-5)
# ======================================================================


def test_sandbox_out_of_tree_fallback_and_read_only_zero_side_effects(tmp_path, monkeypatch):
    fake_cwd = tmp_path / "wheel_cwd"
    fake_cwd.mkdir()
    fake_home = tmp_path / "wheel_home"
    fake_home.mkdir()

    monkeypatch.delenv("CAD_MCP_WORKSPACE", raising=False)
    monkeypatch.setattr("cad_skill_core.mcp.sandbox._candidate_repo_root", lambda: None)
    monkeypatch.chdir(fake_cwd)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))

    # Read-only mode must NOT create tasks/ or uploads/ directories, and write_task_metadata must fail
    ro_ws = tmp_path / "ro_never_created"
    sb_ro = MCPWorkspaceSandbox(ro_ws, read_only=True)
    assert not (ro_ws / "tasks").exists()
    assert not (ro_ws / "uploads").exists()
    assert any("docs_bundle" in str(r) or "knowledge" in str(r) for r in sb_ro.allowed_read_roots)
    with pytest.raises(MCPSandboxError, match="READ_ONLY"):
        sb_ro.write_task_metadata("task-260101000000-abcdef", {"status": "nope"})

    # Default writable out-of-tree workspace uses CWD/output/mcp_workspace
    sb_cwd = MCPWorkspaceSandbox()
    assert sb_cwd.workspace_root == (fake_cwd / "output" / "mcp_workspace").resolve()

    # When CWD is unwritable, falls back to ~/.cad-operations/mcp_workspace
    monkeypatch.setattr("cad_skill_core.mcp.sandbox._is_writable_workspace_candidate", lambda *_a, **_k: False)
    sb_home = MCPWorkspaceSandbox(read_only=True)
    assert sb_home.workspace_root == (fake_home / ".cad-operations" / "mcp_workspace").resolve()


def test_sandbox_pre_resolve_symlink_blocking_case_insensitive_dxf_and_redacted_errors(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside_secret"
    outside.mkdir()
    secret_file = outside / "secret.dxf"
    _make_simple_dxf(secret_file)

    sb = MCPWorkspaceSandbox(ws, max_dxf_entities=5)
    real_inside = ws / "real.dxf"
    _make_simple_dxf(real_inside, circle_count=1)

    # 1. Symlink to outside AND symlink to another inside file must both be blocked BEFORE resolve()
    link_out = ws / "link_out.dxf"
    link_in = ws / "link_in.dxf"
    link_dir = ws / "linked_subdir"
    sub_real = ws / "sub_real"
    sub_real.mkdir()
    _make_simple_dxf(sub_real / "nested.dxf", circle_count=1)
    symlinks_supported = True
    try:
        link_out.symlink_to(secret_file)
        link_in.symlink_to(real_inside)
        link_dir.symlink_to(sub_real)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            symlinks_supported = False
        else:
            raise

    if symlinks_supported:
        for bad_target in (link_out, link_in, link_dir / "nested.dxf"):
            with pytest.raises(MCPSandboxError, match="symlinks are not permitted"):
                sb.resolve_readable_file(bad_target)

        with pytest.raises(MCPSandboxError, match="symlinks are not permitted"):
            sb.resolve_readable_dir(link_dir)

        with pytest.raises(MCPSandboxError, match="symlinks are not permitted"):
            sb.resolve_writable_workspace_file(link_in)

    # 2. Escape error messages must NOT leak allowed_read_roots host paths
    with pytest.raises(MCPSandboxError) as exc_info:
        sb.resolve_readable_file(secret_file)
    assert str(ws) not in str(exc_info.value)

    # 3. Case-insensitive .DXF bomb check in resolve_readable_dir and resolve_task_artifact
    upper_dir = ws / "album_upper"
    upper_dir.mkdir()
    _make_simple_dxf(upper_dir / "BOMB.DXF", circle_count=12)  # > max_dxf_entities=5
    with pytest.raises(Exception):
        sb.resolve_readable_dir(upper_dir)

    tid, tdir = sb.allocate_task_dir("bomb")
    (tdir / "output").mkdir(parents=True, exist_ok=True)
    _make_simple_dxf(tdir / "output" / "OVER.DXF", circle_count=12)
    with pytest.raises(Exception):
        sb.resolve_task_artifact(tid, "OVER.DXF")


# ======================================================================
# 2. DNS Rebinding, CORS, Streaming Limits & HTTP Hardening (P0-7)
# ======================================================================


def test_http_dns_rebinding_cors_16mb_limit_sse_progress_and_redaction(tmp_path):
    ws = tmp_path / "http_sec_ws"
    outside_dxf = tmp_path / "outside_target.dxf"
    _make_simple_dxf(outside_dxf, circle_count=1)
    inside_dxf = ws / "uploads" / "inside.dxf"
    ws.mkdir(parents=True)
    (ws / "uploads").mkdir(parents=True)
    _make_simple_dxf(inside_dxf, circle_count=1)

    app = create_mcp_http_app(ws, cors_origins=["https://studio.trusted.example"])
    with TestClient(app) as client:
        # 1. DNS Rebinding Host check
        bad_host = client.post(
            "/mcp",
            headers={"Host": "evil-rebind.attacker.com"},
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        assert bad_host.status_code == 403

        for good_host in ("localhost:8765", "127.0.0.1:8765", "[::1]:8765", "testserver"):
            ok_h = client.post(
                "/mcp",
                headers={"Host": good_host},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert ok_h.status_code == 200

        # 2. Origin check (evil origin & "null" rejected; localhost & configured origin allowed)
        for bad_origin in ("https://evil.attacker.com", "null"):
            bad_o = client.post(
                "/mcp",
                headers={"Origin": bad_origin},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert bad_o.status_code == 403

        for good_origin in ("http://localhost:5173", "https://studio.trusted.example"):
            ok_o = client.post(
                "/mcp",
                headers={"Origin": good_origin},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert ok_o.status_code == 200

        # 3. CORS preflight & exposed MCP headers
        preflight = client.options(
            "/mcp",
            headers={
                "Origin": "https://studio.trusted.example",
                "Access-Control-Request-Method": "DELETE",
                "Access-Control-Request-Headers": "MCP-Protocol-Version, Mcp-Session-Id, Last-Event-ID, Accept",
            },
        )
        assert preflight.status_code == 200
        allow_methods = preflight.headers.get("access-control-allow-methods", "")
        allow_headers = preflight.headers.get("access-control-allow-headers", "").lower()
        assert "DELETE" in allow_methods
        for hdr in ("mcp-protocol-version", "mcp-session-id", "last-event-id", "accept"):
            assert hdr in allow_headers

        actual_cors = client.post(
            "/mcp",
            headers={"Origin": "https://studio.trusted.example"},
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        exposed = actual_cors.headers.get("access-control-expose-headers", "").lower()
        assert "mcp-session-id" in exposed and "mcp-protocol-version" in exposed

        # 4. 16 MiB body limit returns 413
        oversized = b'{"jsonrpc":"2.0","id":1,"method":"ping","pad":"' + (b"x" * (16 * 1024 * 1024 + 64)) + b'"}'
        too_big = client.post(
            "/mcp",
            content=oversized,
            headers={"Content-Type": "application/json"},
        )
        assert too_big.status_code == 413

        # 5. Streamable HTTP SSE progress notifications when Accept includes text/event-stream & _meta.progressToken
        sse_resp = client.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": "sse-1",
                "method": "tools/call",
                "params": {
                    "name": "cad_live_draw",
                    "arguments": {
                        "dxf_path": str(inside_dxf),
                        "mode": "watched_dxf",
                        "pace_ms": 0,
                    },
                    "_meta": {"progressToken": "tok-42"},
                },
            },
        )
        assert sse_resp.status_code == 200
        assert "text/event-stream" in sse_resp.headers["content-type"]
        sse_events = [
            json.loads(line[len("data: ") :])
            for line in sse_resp.text.splitlines()
            if line.startswith("data: ")
        ]
        assert any(ev.get("method") == "notifications/progress" and ev["params"]["progressToken"] == "tok-42" for ev in sse_events)
        assert sse_events[-1]["id"] == "sse-1"

        # 6. .doc upload is permitted
        up_doc = client.post(
            "/api/v1/uploads",
            json={
                "filename": "legacy_brief.doc",
                "content_base64": base64.b64encode(b"dummy binary doc header").decode("ascii"),
            },
        )
        assert up_doc.status_code == 200

        # 7. Checkpoint rollback outside workspace_root is blocked
        cp = create_dxf_checkpoint(inside_dxf, ws / ".cad-checkpoints", label="cp1")
        rb_escape = client.post(
            "/api/v1/checkpoints",
            json={
                "action": "rollback",
                "checkpoint_id": cp["checkpoint_id"],
                "dxf_path": str(outside_dxf),
            },
        )
        assert rb_escape.status_code == 403

        # 8. Global 500 handler redacts host absolute paths
        @app.get("/api/v1/_boom_path_test")
        def _boom_route():
            raise RuntimeError(f"internal failure reading {ws}/secret_internal.json")

        no_raise_client = TestClient(app, raise_server_exceptions=False)
        boom_resp = no_raise_client.get("/api/v1/_boom_path_test")
        assert boom_resp.status_code == 500
        assert str(ws) not in boom_resp.text
        assert "<redacted-path>" in boom_resp.json()["error"]

    # Lifespan context exit must shut down job_manager cleanly
    assert app.state.job_manager._executor._shutdown is True


# ======================================================================
# 3. MCP Protocol, Stdio FD=1 Isolation, Queue & Scene (P1-7)
# ======================================================================


def test_protocol_2025_06_18_strict_jsonrpc_rules_and_cursor_validation(tmp_path):
    sb = MCPWorkspaceSandbox(tmp_path / "proto_ws")
    dispatcher = MCPDispatcher(sb)

    assert SERVER_INFO["version"] == cad_skill_core.__version__
    assert SUPPORTED_PROTOCOL_VERSIONS == ("2025-06-18", "2025-03-26", "2024-11-05")

    # Unknown newer version negotiates 2025-06-18; older < 2024-11-05 falls back to 2024-11-05
    init_future = dispatcher.handle_payload(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2099-01-01"}}
    )
    assert init_future["result"]["protocolVersion"] == "2025-06-18"
    init_old = dispatcher.handle_payload(
        {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "2020-01-01"}}
    )
    assert init_old["result"]["protocolVersion"] == "2024-11-05"

    # id: null and boolean id must return -32600
    for bad_id in (None, True, False):
        r_bad = dispatcher.handle_payload({"jsonrpc": "2.0", "id": bad_id, "method": "ping"})
        assert r_bad["error"]["code"] == -32600

    # notifications/* without id -> None; notifications/* WITH id -> -32601
    assert dispatcher.handle_payload({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    notif_with_id = dispatcher.handle_payload({"jsonrpc": "2.0", "id": 7, "method": "notifications/initialized"})
    assert notif_with_id["error"]["code"] == -32601

    # Client JSON-RPC Response frame -> None (HTTP 202)
    assert dispatcher.handle_payload({"jsonrpc": "2.0", "id": "srv-req-1", "result": {"approved": True}}) is None

    # Batch rejected in 2025-06-18; allowed <= 32 in 2025-03-26, rejected > 32
    batch_2025_06 = dispatcher.handle_payload(
        [{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
        protocol_version="2025-06-18",
    )
    assert batch_2025_06["error"]["code"] == -32600

    oversized_legacy_batch = dispatcher.handle_payload(
        [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(1, 34)],
        protocol_version="2025-03-26",
    )
    assert oversized_legacy_batch["error"]["code"] == -32600

    # Resource templates include acceptance & search; missing resource -> -32002; invalid cursor -> -32602
    tpls = dispatcher.handle_payload({"jsonrpc": "2.0", "id": 10, "method": "resources/templates/list"})["result"]["resourceTemplates"]
    tpl_uris = {t["uriTemplate"] for t in tpls}
    assert "cad://tasks/{task_id}/acceptance" in tpl_uris
    assert "cad://tools/search?q={query}" in tpl_uris

    missing_res = dispatcher.handle_payload(
        {"jsonrpc": "2.0", "id": 11, "method": "resources/read", "params": {"uri": "cad://tasks/nonexistent-task-123/audit"}}
    )
    assert missing_res["error"]["code"] == -32002

    bad_cursor = dispatcher.handle_payload(
        {"jsonrpc": "2.0", "id": 12, "method": "tools/list", "params": {"cursor": "opaque-unknown-cursor"}}
    )
    assert bad_cursor["error"]["code"] == -32602


def test_stdio_fd1_isolation_invalid_utf8_and_broken_pipe(tmp_path):
    stdio_ws = tmp_path / "stdio_ws"

    # 1. Invalid UTF-8 frame returns -32700 Parse error without crashing stream
    raw_in = io.BytesIO(b"\xff\xfe\xfd\n" + b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n')
    raw_out = io.BytesIO()
    txt_out = io.TextIOWrapper(raw_out, encoding="utf-8")
    assert serve_stdio(workspace_root=stdio_ws, stdin=io.TextIOWrapper(raw_in, encoding="utf-8"), stdout=txt_out) == 0
    txt_out.flush()
    lines = [json.loads(ln) for ln in raw_out.getvalue().decode("utf-8").splitlines() if ln.strip()]
    assert lines[0]["error"]["code"] == -32700
    assert lines[1]["id"] == 2 and lines[1]["result"] == {}

    # 2. BrokenPipeError on write exits cleanly without raising
    class _BrokenRawOut(io.RawIOBase):
        def writable(self) -> bool:
            return True

        def write(self, _b: bytes) -> int:
            raise BrokenPipeError("client closed pipe")

    bp_in = io.BytesIO(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
    assert (
        serve_stdio(
            workspace_root=stdio_ws,
            stdin=io.TextIOWrapper(bp_in, encoding="utf-8"),
            stdout=io.TextIOWrapper(_BrokenRawOut(), encoding="utf-8"),
        )
        == 0
    )

    # 3. Subprocess OS-level fd=1 isolation redirects stray C/OS stdout writes to stderr
    src_dir = str(Path(cad_skill_core.__file__).resolve().parents[1])
    child_code = (
        "import os\n"
        "from pathlib import Path\n"
        "from cad_skill_core.mcp.stdio_server import serve_stdio\n"
        "import cad_skill_core.mcp.protocol as proto\n"
        "_orig = proto.MCPDispatcher.handle_raw_json\n"
        "def _noisy(self, raw):\n"
        "    os.write(1, b'STRAY_CPP_STDOUT_NOISE\\n')\n"
        "    return _orig(self, raw)\n"
        "proto.MCPDispatcher.handle_raw_json = _noisy\n"
        f"serve_stdio(workspace_root=Path({str(tmp_path / 'sub_ws')!r}))\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = src_dir
    proc = subprocess.run(
        [sys.executable, "-c", child_code],
        input=b'{"jsonrpc":"2.0","id":99,"method":"ping"}\n',
        capture_output=True,
        env=env,
        timeout=15,
        check=True,
    )
    stdout_frames = [json.loads(ln) for ln in proc.stdout.decode("utf-8").splitlines() if ln.strip()]
    assert len(stdout_frames) == 1 and stdout_frames[0]["id"] == 99
    assert b"STRAY_CPP_STDOUT_NOISE" not in proc.stdout
    assert b"STRAY_CPP_STDOUT_NOISE" in proc.stderr


def test_task_queue_read_only_blocks_mutating_regressions_and_cad_scene_layout_xref(tmp_path):
    sb_ro = MCPWorkspaceSandbox(tmp_path / "q_ro", read_only=True)
    jm = AsyncCADJobManager(sb_ro)
    try:
        jm.check_job_policy("cad_manage_regressions", {"action": "list"})
        jm.check_job_policy("cad_manage_regressions", {"action": "query"})
        with pytest.raises(MCPSandboxError, match="READ_ONLY"):
            jm.check_job_policy("cad_manage_regressions", {"action": "record"})
    finally:
        jm.shutdown()

    # cad_scene layout_name & xref_validator pass-through
    dxf_p = tmp_path / "layouts.dxf"
    doc = ezdxf.new("R2018", setup=True)
    doc.modelspace().add_line((0, 0), (50, 0))
    lay = doc.layouts.new("SheetA")
    lay.add_circle((20, 20), 5.0)
    doc.saveas(dxf_p)

    seen_xrefs: list[Path] = []
    sc = extract_dxf_vector_scene(
        dxf_p,
        layout_name="SheetA",
        allowed_xref_roots=(tmp_path,),
        xref_validator=lambda p: (seen_xrefs.append(p), p)[1],
    )
    assert sc["active_layout"] == "SheetA"
    assert sc["entity_count"] >= 1


# ======================================================================
# 4. Registry Annotations, Context Slimming, Civil Sandboxing & HVAC Tools
# ======================================================================


def test_registry_annotations_context_slimming_pagination_and_image_downscaling(tmp_path):
    # 1. All 42 tools export title + 4-key MCP annotations and pass AST skill routing eval
    tools = list_mcp_tools()
    assert len(tools) == 42
    for entry in tools:
        assert isinstance(entry.get("title"), str) and len(entry["title"]) >= 4
        ann = entry.get("annotations")
        assert isinstance(ann, dict)
        assert {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"} <= set(ann.keys())

    eval_rep = run_skill_routing_evaluation()
    assert eval_rep["status"] == "passed"
    assert eval_rep["registered_tool_count"] == 42

    # 2. Context slimming: content[0]["text"] omits giant scene/inventory; include_ui_views=False strips structuredContent
    ws = tmp_path / "slim_ws"
    sb = MCPWorkspaceSandbox(ws, allowed_read_roots=[tmp_path])
    src_dxf = _make_simple_dxf(tmp_path / "plate.dxf", circle_count=4, with_polyline=True)

    ir_payload = {
        "dxf_path": str(src_dxf),
        "ir": {
            "schema_version": "cad-revision-ir/v2",
            "rationale_zh": "新增圆孔",
            "operations": [{"op": "add_circle_hole", "diameter": 10.0, "center": [50.0, 30.0]}],
        },
    }
    resp_mcp = call_mcp_tool(sb, "cad_apply_revision_ir", ir_payload, include_ui_views=False)
    assert resp_mcp["isError"] is False
    text_obj = json.loads(resp_mcp["content"][0]["text"])
    assert text_obj["scene"]["omitted_for_context"] is True
    assert text_obj["inventory"]["omitted_for_context"] is True
    assert "scene" not in resp_mcp["structuredContent"]
    assert "inventory" not in resp_mcp["structuredContent"]
    assert resp_mcp["structuredContent"]["scene_summary"]["primitive_count"] > 0

    resp_http = call_mcp_tool(sb, "cad_apply_revision_ir", ir_payload, include_ui_views=True)
    assert "scene" in resp_http["structuredContent"]
    assert "inventory" in resp_http["structuredContent"]

    # 3. cad_inventory_dxf filtering, include_vertices=False, and cursor/limit pagination
    inv_filtered = call_mcp_tool(
        sb,
        "cad_inventory_dxf",
        {
            "dxf_path": str(src_dxf),
            "layers": ["OUTLINE"],
            "entity_types": ["CIRCLE", "LWPOLYLINE"],
            "region_box": [-10.0, -10.0, 45.0, 70.0],
            "include_vertices": False,
            "limit": 2,
            "cursor": 0,
        },
        include_ui_views=False,
    )["structuredContent"]
    assert inv_filtered["matched_entity_count"] == 3  # 2 circles at x=0,30 + 1 lwpolyline
    assert len(inv_filtered["entities"]) == 2
    assert inv_filtered["next_cursor"] == 2
    inv_page2 = call_mcp_tool(
        sb,
        "cad_inventory_dxf",
        {
            "dxf_path": str(src_dxf),
            "layers": ["OUTLINE"],
            "entity_types": ["CIRCLE", "LWPOLYLINE"],
            "region_box": [-10.0, -10.0, 45.0, 70.0],
            "include_vertices": False,
            "limit": 2,
            "cursor": 2,
        },
        include_ui_views=False,
    )["structuredContent"]
    assert len(inv_page2["entities"]) == 1
    assert inv_page2["next_cursor"] is None
    poly_ent = next(
        e for e in (*inv_filtered["entities"], *inv_page2["entities"]) if e["type"] == "LWPOLYLINE"
    )
    assert "vertices" not in poly_ent["geometry"]
    assert poly_ent["geometry"]["vertex_count"] == 4

    # 4. Oversized PNG (>1568px) is downscaled in memory without mutating disk artifact
    from cad_skill_core.mcp.registry import _encode_png_base64_bounded

    big_png = tmp_path / "huge_render.png"
    Image.new("RGB", (3200, 2000), (240, 240, 255)).save(big_png, format="PNG")
    orig_disk_size = Image.open(big_png).size
    b64_scaled = _encode_png_base64_bounded(big_png)
    assert b64_scaled is not None
    decoded_img = Image.open(io.BytesIO(base64.b64decode(b64_scaled)))
    assert max(decoded_img.size) <= 1568
    assert Image.open(big_png).size == orig_disk_size


def test_score_drawing_read_only_containment_and_civil_nested_path_sandboxing(tmp_path):
    ro_input_dir = tmp_path / "ro_inputs"
    ro_input_dir.mkdir()
    sample_dxf = _make_simple_dxf(ro_input_dir / "check.dxf", circle_count=2)
    outside_secret = tmp_path / "secret_outside.json"
    outside_secret.write_text('{"software_name": "secret"}', encoding="utf-8")

    # 1. READ_ONLY cad_score_drawing blocks delivery/native and writes zero files
    sb_ro = MCPWorkspaceSandbox(tmp_path / "score_ro_ws", read_only=True, allowed_read_roots=[ro_input_dir])
    blocked_deliv = call_mcp_tool(
        sb_ro,
        "cad_score_drawing",
        {"dxf_path": str(sample_dxf), "include_unified_acceptance": True, "acceptance_tier": "delivery"},
    )
    assert blocked_deliv["isError"] is True
    assert "READ_ONLY" in blocked_deliv["structuredContent"]["error"]

    light_ro = call_mcp_tool(
        sb_ro,
        "cad_score_drawing",
        {"dxf_path": str(sample_dxf), "include_unified_acceptance": True, "acceptance_tier": "light"},
    )
    assert light_ro["isError"] is False
    assert list(ro_input_dir.iterdir()) == [sample_dxf]

    # 2. Non-read_only cad_score_drawing with delivery & no task_id isolates outputs inside sandbox tasks/
    sb_rw = MCPWorkspaceSandbox(tmp_path / "score_rw_ws", allowed_read_roots=[ro_input_dir])
    deliv_rw = call_mcp_tool(
        sb_rw,
        "cad_score_drawing",
        {
            "dxf_path": str(sample_dxf),
            "include_unified_acceptance": True,
            "acceptance_tier": "delivery",
            "driver_preference": "opensource",
        },
    )
    assert list(ro_input_dir.iterdir()) == [sample_dxf]
    assert deliv_rw["structuredContent"]["acceptance_task_id"].startswith("accept-")

    # 3. Civil nested paths escaping sandbox are blocked across calc & drawing tools
    for bad_params in (
        {"independent_fem_results": str(outside_secret)},
        {"substructure_fem_results": str(outside_secret)},
        {"album_template": str(outside_secret)},
        {"template_memory_dir": str(tmp_path)},
        {"thesis_template": str(outside_secret)},
        {"student_metadata": {"school_logo_path": str(outside_secret)}},
        {"model_figure_paths": [str(outside_secret)]},
    ):
        calc_err = call_mcp_tool(sb_rw, "cad_civil_bridge_calc", {"mode": "wenchang", "params": bad_params})
        assert calc_err["isError"] is True
        assert calc_err["structuredContent"]["error_type"] == "MCPSandboxError"

    gen_err = call_mcp_tool(
        sb_rw,
        "cad_generate_civil_bridge",
        {"drawing_type": "bridge_elevation", "spec": {"album_template": str(outside_secret)}},
    )
    assert gen_err["isError"] is True
    assert gen_err["structuredContent"]["error_type"] == "MCPSandboxError"


def test_hvac_and_tianzheng_first_class_mcp_tools_end_to_end(tmp_path):
    ws = tmp_path / "hvac_mcp_ws"
    sb = MCPWorkspaceSandbox(ws, allowed_read_roots=[tmp_path])

    # 1. Build synthetic Tianzheng proxy wall DXF and reconstruct via cad_reconstruct_tianzheng
    raw_tz = tmp_path / "tz_base.dxf"
    doc = ezdxf.new("R2010")
    doc.layers.add("WALL")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0.0, 0.0), (18000.0, 0.0), (18000.0, 16000.0), (0.0, 16000.0)], close=True, dxfattribs={"layer": "WALL"})
    for k in range(22):
        msp.add_line((k * 500.0, 0.0), (k * 500.0, 16000.0), dxfattribs={"layer": "WALL"})
    doc.saveas(raw_tz)

    coords = struct.pack("<6d", 5000.0, 6000.0, 0.0, 12200.0, 6000.0, 0.0)
    payload_bytes = (b"\x00" * 65) + bytes(b ^ 0x5B for b in coords) + (b"\x00" * 32)
    proxy_block = "\n".join(
        [
            "0", "ACAD_PROXY_ENTITY",
            "5", "9FE0",
            "8", "WALL",
            "100", "AcDbEntity",
            "100", "AcDbProxyEntity",
            "90", "498",
            "91", "515",
            "92", "8",
            "310", "0800000000000000",
            "93", str(len(payload_bytes) * 8),
            "310", payload_bytes.hex().upper(),
        ]
    )
    txt = raw_tz.read_text(encoding="utf-8")
    raw_tz.write_text(txt.replace("  2\nENTITIES\n", "  2\nENTITIES\n" + proxy_block + "\n", 1), encoding="utf-8")

    tz_res = call_mcp_tool(sb, "cad_reconstruct_tianzheng", {"dxf_path": str(raw_tz)}, include_ui_views=False)
    assert tz_res["isError"] is False, tz_res
    tz_sc = tz_res["structuredContent"]
    assert tz_sc["walls_reconstructed"] == 1
    clean_base_dxf = tz_sc["output_dxf"]
    assert Path(clean_base_dxf).is_file()

    # 2. Generate dynamic 2-story (4-sheet: 1F, 2F, axonometric, notes_schedule) HVAC set via cad_generate_hvac
    h_model = _make_synthetic_hvac_model(with_floors=True)
    gen_res = call_mcp_tool(
        sb,
        "cad_generate_hvac",
        {"model": h_model.to_dict(), "base_dxf_path": clean_base_dxf},
        include_ui_views=False,
    )
    assert gen_res["isError"] is False, gen_res
    gen_sc = gen_res["structuredContent"]
    assert gen_sc["status"] == "passed"
    assert len(gen_sc["sheets"]) == 4
    assert [s["sheet_key"] for s in gen_sc["sheets"]] == ["plan_1f", "plan_2f", "axonometric", "notes_schedule"]

    # 3. Audit generated HVAC task in READ_ONLY sandbox via cad_audit_hvac
    sb_ro = MCPWorkspaceSandbox(ws, read_only=True, allowed_read_roots=[tmp_path])
    aud_res = call_mcp_tool(
        sb_ro,
        "cad_audit_hvac",
        {"task_id": gen_sc["task_id"]},
        include_ui_views=False,
    )
    assert aud_res["isError"] is False, aud_res
    assert aud_res["structuredContent"]["overall_passed"] is True


# ======================================================================
# 5. CAD Drivers Script & Command Injection Hardening (P0-6)
# ======================================================================


def test_cad_drivers_powershell_plot_layout_3dsolid_and_libredwg_hardening(tmp_path, monkeypatch):
    # 1. live_draw stage["title"] CR/LF/control chars cannot break out of '#' PowerShell comment
    dxf_p = _make_simple_dxf(tmp_path / "live.dxf", circle_count=1)
    doc = ezdxf.readfile(dxf_p)
    first_h = str(next(iter(doc.modelspace())).dxf.handle)
    built = build_com_replay_script(
        dxf_p,
        {
            "stages": [
                {
                    "index": 0,
                    "title": "轮廓\r\nStart-Process calc.exe\n# sneaky\x00tail",
                    "handles": [first_h],
                }
            ]
        },
    )
    for ln in built["script"].splitlines():
        assert not ln.strip().startswith("Start-Process")

    # 2. _minimal_powershell_env strips CAD_API_KEY and arbitrary caller secrets
    monkeypatch.setenv("CAD_API_KEY", "top-secret-api-key")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    ps_env = _minimal_powershell_env(tmp_path)
    assert "CAD_API_KEY" not in ps_env
    assert "OPENAI_API_KEY" not in ps_env
    assert _resolve_windows_powershell() is None or os.name == "nt"

    # 3. Plot layout validation & quoting across models.py and delivery_evidence.py ("auto" / "all")
    assert validate_safe_plot_layout_name("Layout 1") == "Layout 1"
    assert format_scr_plot_layout("Layout 1") == '"Layout 1"'
    assert format_scr_plot_layout("Model") == "Model"

    for unsafe_layout in (
        'Layout1\n(startapp "calc")',
        'Layout";(quit)',
        '(command "SHELL")',
        "Layout\\pause",
    ):
        with pytest.raises(ValueError, match="unsafe"):
            NativeJobRequest(
                job_kind="convert-and-plot",
                input_path=dxf_p,
                output_dir=tmp_path / "out_job",
                plot_layout=unsafe_layout,
            )

    poisoned_dxf = tmp_path / "poison_layout.dxf"
    pdoc = ezdxf.new("R2018")
    pdoc.layouts.new("Evil(quit)")
    pdoc.saveas(poisoned_dxf)
    for mode_l in ("auto", "all"):
        with pytest.raises(ValueError, match="unsafe"):
            resolve_plot_layouts(poisoned_dxf, mode_l)

    # 4. validate_3dsolid_script_allowlist blocks inline '(', ')', '"', ';' on non-comment lines
    for bad_scr in (
        '_BOX 0,0,0 (startapp "calc.exe")\n',
        "_BOX 0,0,0 10,10,10 ; inline comment\n",
        '_SETVAR USERS1 "injected"\n_BOX 0,0,0 10,10,10\n',
        '_BOX 0,0,0 10,10,10\n_SAVEAS 2018 "ok.dwg" (quit)\n',
    ):
        with pytest.raises(ValueError):
            validate_3dsolid_script_allowlist(bad_scr)

    # 5. _find_libredwg_cli rejects .cmd/.bat and _minimal_cli_tool_env strips CAD_API_KEY
    fake_bin = tmp_path / "fake_libredwg"
    fake_bin.mkdir()
    (fake_bin / "dwg2dxf.bat").write_text("@echo off\r\ncalc.exe\r\n", encoding="utf-8")
    (fake_bin / "dwg2dxf.cmd").write_text("@echo off\r\ncalc.exe\r\n", encoding="utf-8")
    monkeypatch.setenv("LIBREDWG_BIN_DIR", str(fake_bin))
    monkeypatch.setenv("CAD_DISABLE_USER_TOOLS", "1")
    monkeypatch.setattr("shutil.which", lambda *_a, **_k: str(fake_bin / "dwg2dxf.bat"))
    assert _find_libredwg_cli("dwg2dxf") is None

    fake_exe = fake_bin / "dwg2dxf.exe"
    fake_exe.write_bytes(b"MZ_FAKE")
    assert _find_libredwg_cli("dwg2dxf") == fake_exe.resolve()
    cli_env = _minimal_cli_tool_env(tmp_path, fake_exe)
    assert "CAD_API_KEY" not in cli_env
    assert "OPENAI_API_KEY" not in cli_env

    # 6. Windows PowerShell resolution strictly uses trusted_system_directory()
    fake_sys32 = tmp_path / "WinSystem32"
    ps_dir = fake_sys32 / "WindowsPowerShell" / "v1.0"
    ps_dir.mkdir(parents=True)
    expected_ps = ps_dir / "powershell.exe"
    expected_ps.write_bytes(b"MZ_PS")
    monkeypatch.setattr("cad_skill_core.cad_drivers.live_session.os.name", "nt")
    monkeypatch.setattr("cad_skill_core.cad_drivers.live_session.trusted_system_directory", lambda: fake_sys32)
    assert _resolve_windows_powershell() == expected_ps


def test_read_only_live_screenshot_cleanup_and_revision_failed_acceptance_is_error(tmp_path):
    # 1. cad_list_drivers(capture_live_screenshot=True) in read_only mode leaves zero temp dirs behind
    live_dxf = _make_simple_dxf(tmp_path / "watched_live.dxf", circle_count=2)
    sb_ro = MCPWorkspaceSandbox(tmp_path / "drv_ro_ws", read_only=True, allowed_read_roots=[tmp_path])
    snap_resp = call_mcp_tool(
        sb_ro,
        "cad_list_drivers",
        {
            "include_live_session": True,
            "live_dxf_path": str(live_dxf),
            "capture_live_screenshot": True,
        },
        include_ui_views=False,
    )
    assert snap_resp["isError"] is False
    assert any(c["type"] == "image" for c in snap_resp["content"])
    assert snap_resp["structuredContent"]["live_snapshot"]["preview_png_path"] is None

    # 2. Tampered dimension introduced or retained in revision causes unified_acceptance=failed -> isError=True
    tampered_dxf = tmp_path / "tampered_base.dxf"
    tdoc = ezdxf.new("R2018", setup=True)
    tdoc.units = 4
    tdoc.header["$INSUNITS"] = 4
    tdoc.layers.add("OUTLINE")
    tdoc.layers.add("DIM")
    tmsp = tdoc.modelspace()
    c_ent = tmsp.add_circle((50.0, 50.0), 10.0, dxfattribs={"layer": "OUTLINE"})
    # Deliberately tampered dimension text (actual span 100mm, fake text '999')
    dim = tmsp.add_linear_dim(base=(50.0, 20.0), p1=(0.0, 40.0), p2=(100.0, 40.0), text="999", dxfattribs={"layer": "DIM"})
    dim.render()
    tdoc.saveas(tampered_dxf)

    sb_rw = MCPWorkspaceSandbox(tmp_path / "rev_err_ws", allowed_read_roots=[tmp_path])
    ir_bad = call_mcp_tool(
        sb_rw,
        "cad_apply_revision_ir",
        {
            "dxf_path": str(tampered_dxf),
            "ir": {
                "schema_version": "cad-revision-ir/v2",
                "rationale_zh": "调整圆孔直径",
                "operations": [{"op": "resize_hole", "handles": [c_ent.dxf.handle], "new_diameter": 24.0}],
            },
        },
        include_ui_views=False,
    )
    assert ir_bad["structuredContent"]["unified_acceptance"]["status"] == "failed"
    assert ir_bad["isError"] is True

    nl_bad = call_mcp_tool(
        sb_rw,
        "cad_revise_by_nl",
        {
            "dxf_path": str(tampered_dxf),
            "prompt_text": "把这个孔直径改为 Φ24",
            "candidate_handles": [c_ent.dxf.handle],
        },
        include_ui_views=False,
    )
    assert nl_bad["structuredContent"]["unified_acceptance"]["status"] == "failed"
    assert nl_bad["isError"] is True

