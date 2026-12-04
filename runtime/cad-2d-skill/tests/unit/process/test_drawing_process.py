"""Drafting-process visibility: step journal, live stage events, pinned checks, replay and live CAD drawing."""

from __future__ import annotations

import json
import os
from pathlib import Path

import ezdxf
import pytest
from fastapi.testclient import TestClient

from cad_skill_core.cad_drivers.live_draw import build_com_replay_script, live_draw_journal
from cad_skill_core.mcp import create_mcp_http_app
from cad_skill_core.mcp.industry_adapters import generate_electrical_sld_bundle
from cad_skill_core.mcp.protocol import MCPDispatcher
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
from cad_skill_core.process import (
    build_check_markers,
    build_process_journal,
    infer_journal_from_dxf,
    progress_emitter,
    stage_event_sink,
    write_partial_dxf,
)

REPO_ROOT = Path(__file__).resolve().parents[5]
SLD_SPEC = json.loads((REPO_ROOT / "examples" / "electrical_sld_spec.json").read_text(encoding="utf-8"))
PAVEMENT_SPEC = json.loads((REPO_ROOT / "examples" / "pavement_structure_spec.json").read_text(encoding="utf-8"))


def _msp_handles(dxf_path: Path) -> list[str]:
    return [str(e.dxf.handle).upper() for e in ezdxf.readfile(dxf_path).modelspace()]


def _parse_sse(text: str) -> list[tuple[str, dict]]:
    events = []
    for block in text.split("\n\n"):
        ev, data = "message", ""
        for line in block.splitlines():
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data += line[5:].strip()
        if data:
            events.append((ev, json.loads(data)))
    return events


@pytest.fixture(scope="module")
def sld_bundle(tmp_path_factory):
    out = tmp_path_factory.mktemp("sld") / "output"
    events: list[dict] = []
    progress: list[tuple] = []
    with stage_event_sink(events.append), progress_emitter(lambda p, t, m: progress.append((p, t, m))):
        bundle = generate_electrical_sld_bundle(SLD_SPEC, out, stem="demo_sld")
    return {"out": out, "bundle": bundle, "events": events, "progress": progress}


def test_sld_journal_records_every_entity_in_drafting_order(sld_bundle):
    out = sld_bundle["out"]
    journal = json.loads((out / "demo_sld.journal.json").read_text(encoding="utf-8"))
    assert journal["schema"] == "cad-process-journal/v1"
    assert journal["inferred"] is False
    assert journal["coverage"]["uncovered"] == 0
    assert journal["coverage"]["dropped_handles"] == 0

    titles = [st["title"] for st in journal["stages"]]
    assert titles[0] == "图框"
    assert titles[-1] == "标题栏"
    assert "110kV 母线" in titles and "35kV 母线" in titles
    assert "35kV 分段断路器" in titles
    assert any("主变连接" in t for t in titles)
    assert any(t == "35kV 35kV出线1" for t in titles)

    # Every DXF entity belongs to exactly one stage, in modelspace order.
    flat = [h for st in journal["stages"] for h in st["handles"]]
    assert flat == _msp_handles(out / "demo_sld.dxf")
    bus_stage = next(st for st in journal["stages"] if st["title"] == "35kV 母线")
    assert bus_stage["basis"]["母线形式"] == "单母分段"
    assert bus_stage["bbox"] is not None

    process = sld_bundle["bundle"]["process"]
    assert process["stage_count"] == journal["stage_count"]
    names = {a["name"] for a in sld_bundle["bundle"]["artifacts"]}
    assert {"demo_sld.journal.json", "demo_sld.checks.json"} <= names


def test_sld_stages_are_published_live_while_drawing(sld_bundle):
    events = sld_bundle["events"]
    journal = json.loads((sld_bundle["out"] / "demo_sld.journal.json").read_text(encoding="utf-8"))
    assert len(events) == journal["stage_count"]
    assert [e["index"] for e in events] == list(range(len(events)))
    assert all(e["type"] == "stage" and e["live"] is True for e in events)
    assert sum(len(e["primitives"]) for e in events) == journal["entity_count"]
    assert events[0]["sheet_bounds"] == [0.0, 0.0, 440.0, 317.0]
    kinds = {p["k"] for e in events for p in e["primitives"]}
    assert {"seg", "circle", "text"} <= kinds
    # MCP-style progress: one notification per finished stage
    assert [p[0] for p in sld_bundle["progress"]] == list(range(1, len(events) + 1))
    assert sld_bundle["progress"][0][2].startswith("第 1 步")


def test_sld_checks_list_passed_and_not_checked_items(sld_bundle):
    checks = json.loads((sld_bundle["out"] / "demo_sld.checks.json").read_text(encoding="utf-8"))
    assert checks["schema"] == "cad-process-checks/v1"
    passed_items = {p["item"] for p in checks["passed"]}
    assert "DXF 结构审计" in passed_items
    assert "步骤日志完整性" in passed_items
    assert any("拓扑" in c["item"] for c in checks["not_checked"])
    for m in checks["markers"]:
        if m["box"] is not None:
            assert len(m["box"]) == 4
            assert m["stage_id"] is not None


def _toy_dxf(path: Path) -> Path:
    doc = ezdxf.new("R2010")
    for name in ("TITLE", "WIRE", "BORDER", "TEXT", "EQUIP"):
        doc.layers.add(name)
    msp = doc.modelspace()
    # Deliberately out of drafting order: title block first, frame last.
    msp.add_line((300, 10), (380, 10), dxfattribs={"layer": "TITLE"})
    msp.add_line((0, 50), (100, 50), dxfattribs={"layer": "WIRE"})  # crossing A (no junction)
    msp.add_line((50, 0), (50, 60), dxfattribs={"layer": "WIRE"})
    msp.add_line((0, 80), (100, 80), dxfattribs={"layer": "WIRE"})  # crossing B (with junction)
    msp.add_line((20, 60), (20, 100), dxfattribs={"layer": "WIRE"})
    msp.add_circle((20, 80), 0.7, dxfattribs={"layer": "EQUIP"})
    msp.add_text("出线一回路", dxfattribs={"layer": "TEXT", "height": 3.0, "insert": (120, 40)})
    msp.add_text("出线二回路", dxfattribs={"layer": "TEXT", "height": 3.0, "insert": (121, 40.5)})
    msp.add_lwpolyline([(0, 0), (400, 0), (400, 300), (0, 300)], close=True, dxfattribs={"layer": "BORDER"})
    doc.saveas(path)
    return path


def test_layer_inference_orders_frame_first_and_title_last(tmp_path):
    dxf = _toy_dxf(tmp_path / "toy.dxf")
    journal = infer_journal_from_dxf(dxf, domain="test")
    assert journal["inferred"] is True
    layers = [st["basis"]["layer"] for st in journal["stages"]]
    assert layers[0] == "BORDER"
    assert layers[-1] == "TITLE"
    assert journal["coverage"]["uncovered"] == 0
    assert sum(st["entity_count"] for st in journal["stages"]) == len(_msp_handles(dxf))


def test_check_markers_pin_unjunctioned_crossing_and_text_overlap_to_stages(tmp_path):
    dxf = _toy_dxf(tmp_path / "toy.dxf")
    journal = infer_journal_from_dxf(dxf)
    checks = build_check_markers(dxf, journal)
    crossings = [m for m in checks["markers"] if m["kind"] == "crossing_without_junction"]
    assert len(crossings) == 1
    assert crossings[0]["point"] == [50.0, 50.0]
    wire_stage = next(st["id"] for st in journal["stages"] if st["basis"]["layer"] == "WIRE")
    assert crossings[0]["stage_id"] == wire_stage
    overlaps = [m for m in checks["markers"] if m["kind"] == "text_overlap"]
    assert len(overlaps) == 1 and "出线一回路" in overlaps[0]["message_zh"]
    assert checks["not_checked"], "a clean canvas must never imply everything was checked"


def test_recorded_journal_keeps_declared_order_and_collects_uncovered(tmp_path):
    dxf = _toy_dxf(tmp_path / "toy.dxf")
    handles = _msp_handles(dxf)
    journal = build_process_journal(
        dxf,
        [{"key": "frame", "title": "图框", "handles": [handles[-1]]}, {"key": "wires", "title": "连线", "handles": handles[1:5] + ["FFFF"]}],
        domain="test",
        generator="unit",
    )
    assert [st["key"] for st in journal["stages"]] == ["frame", "wires", "uncovered"]
    assert journal["coverage"]["dropped_handles"] == 1
    assert journal["stages"][-1]["uncovered"] is True


def test_partial_dxf_contains_only_stages_up_to_k(sld_bundle, tmp_path):
    out = sld_bundle["out"]
    journal = json.loads((out / "demo_sld.journal.json").read_text(encoding="utf-8"))
    rep = write_partial_dxf(out / "demo_sld.dxf", journal, 2, tmp_path / "upto3.dxf")
    expected = [h for st in journal["stages"][:3] for h in st["handles"]]
    assert _msp_handles(Path(rep["path"])) == expected


def test_com_replay_script_draws_stage_by_stage_into_new_document(sld_bundle):
    out = sld_bundle["out"]
    journal = json.loads((out / "demo_sld.journal.json").read_text(encoding="utf-8"))
    built = build_com_replay_script(out / "demo_sld.dxf", journal, prog_id="ZWCAD.Application", pace_ms=250)
    script = built["script"]
    assert "GetActiveObject('ZWCAD.Application')" in script
    assert "$app.Documents.Add()" in script and "ActiveDocument" not in script
    assert ",([double[]]@($x, $y, 0.0))" in script
    assert script.count("Write-Output 'STAGE ") == journal["stage_count"]
    assert script.count("$app.ZoomExtents()") == journal["stage_count"]
    assert "AddLine(" in script and "AddCircle(" in script and "AddText('" in script
    # Blank title-block value cells have nothing to draw; they are reported, not hidden.
    assert built["entities_drawn"] + sum(built["skipped_by_type"].values()) == journal["entity_count"]
    assert set(built["skipped_by_type"]) <= {"TEXT(empty)"}
    with pytest.raises(ValueError):
        build_com_replay_script(out / "demo_sld.dxf", journal, prog_id="Evil.App")


def test_live_draw_watched_dxf_grows_to_complete_drawing(sld_bundle, tmp_path):
    out = sld_bundle["out"]
    journal = json.loads((out / "demo_sld.journal.json").read_text(encoding="utf-8"))
    seen: list[tuple[int, int, str]] = []
    rep = live_draw_journal(
        out / "demo_sld.dxf",
        journal,
        tmp_path / "live",
        mode="watched_dxf",
        pace_ms=0,
        live_dxf_path=tmp_path / "live" / "session.dxf",
        on_stage=lambda n, tot, title: seen.append((n, tot, title)),
    )
    assert rep["status"] == "completed"
    assert [f["entities"] for f in rep["frames"]] == sorted(f["entities"] for f in rep["frames"])
    assert (tmp_path / "live" / "session.dxf").read_bytes() == (out / "demo_sld.dxf").read_bytes()
    assert seen[0][0] == 1 and seen[-1][0] == journal["stage_count"]


def test_watched_replay_preserves_source_and_rejects_stale_frame(tmp_path):
    from cad_skill_core.mcp.registry import call_mcp_tool

    sandbox = MCPWorkspaceSandbox(tmp_path)
    src = tmp_path / "original.dxf"
    doc = ezdxf.new()
    doc.modelspace().add_line((0, 0), (10, 0), dxfattribs={"layer": "AXIS"})
    doc.modelspace().add_text("A", dxfattribs={"layer": "TEXT"})
    doc.saveas(src)
    original = src.read_bytes()
    alias = tmp_path / "same-file.dxf"
    os.link(src, alias)
    for path in (src, alias):
        rep = call_mcp_tool(sandbox, "cad_live_draw", {
            "dxf_path": str(src), "mode": "watched_dxf", "live_dxf_path": str(path), "pace_ms": 0,
        })
        assert rep["isError"]
        assert "different file" in str(rep["structuredContent"])
        assert src.read_bytes() == path.read_bytes() == original

    journal = infer_journal_from_dxf(src)
    journal["stages"][-1]["handles"].append("FFFF")
    preview = tmp_path / "preview.dxf"
    write_partial_dxf(src, journal, 0, preview)
    first_frame = preview.read_bytes()
    with pytest.raises(ValueError, match="entity handles"):
        write_partial_dxf(src, journal, len(journal["stages"]) - 1, preview)
    assert preview.read_bytes() == first_frame


@pytest.mark.skipif(os.name == "nt", reason="probes real COM sessions on Windows")
def test_live_draw_auto_without_cad_reports_not_connected(sld_bundle, tmp_path):
    out = sld_bundle["out"]
    journal = json.loads((out / "demo_sld.journal.json").read_text(encoding="utf-8"))
    rep = live_draw_journal(out / "demo_sld.dxf", journal, tmp_path / "x", mode="auto")
    assert rep["status"] == "not_connected"
    assert "script_only" in rep["hint_zh"]


def test_http_process_endpoint_and_sse_stream_for_sld(tmp_path):
    client = TestClient(create_mcp_http_app(tmp_path / "ws"))
    r = client.post("/api/v1/tasks/generate", json={"domain": "electrical_sld", "spec": SLD_SPEC})
    assert r.status_code == 200, r.text
    task_id = r.json()["task_id"]
    proc = client.get(f"/api/v1/tasks/{task_id}/process").json()
    assert proc["journal"]["inferred"] is False
    assert proc["journal"]["stage_count"] > 10
    assert proc["checks"]["schema"] == "cad-process-checks/v1"

    s = client.post(
        "/api/v1/tasks/generate-stream",
        json={"domain": "electrical_sld", "spec": SLD_SPEC, "pace_ms": 0},
    )
    assert s.status_code == 200
    assert s.headers["content-type"].startswith("text/event-stream")
    events = _parse_sse(s.text)
    names = [e for e, _ in events]
    assert names[0] == "start" and names[-1] == "done"
    stages = [d for e, d in events if e == "stage"]
    assert stages and all(d["live"] for d in stages)
    process = next(d for e, d in events if e == "process")
    assert process["journal"]["stage_count"] == len(stages)
    result = next(d for e, d in events if e == "result")
    assert result["ok"] is True and result["payload"]["task_id"]


def test_http_stream_replays_inferred_stages_for_domains_without_journal(tmp_path):
    client = TestClient(create_mcp_http_app(tmp_path / "ws"))
    s = client.post("/api/v1/tasks/generate-stream", json={"domain": "pavement", "spec": PAVEMENT_SPEC, "pace_ms": 0})
    events = _parse_sse(s.text)
    stages = [d for e, d in events if e == "stage"]
    assert stages, events[-3:]
    assert all(d["replay"] and d["inferred"] and not d["live"] for d in stages)
    assert sum(len(d["primitives"]) for d in stages) > 0


def test_http_live_draw_script_only_is_downloadable(tmp_path):
    client = TestClient(create_mcp_http_app(tmp_path / "ws"))
    task_id = client.post("/api/v1/tasks/generate", json={"domain": "electrical_sld", "spec": SLD_SPEC}).json()["task_id"]
    r = client.post("/api/v1/live-draw", json={"task_id": task_id, "mode": "script_only", "pace_ms": 100})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "script_written"
    art = next(a for a in body["artifacts"] if a["name"] == "live_draw.ps1")
    dl = client.get(art["download_url"])
    assert dl.status_code == 200 and "STAGE 1/" in dl.text

    bad = client.post(
        "/api/v1/live-draw",
        json={"task_id": task_id, "mode": "watched_dxf", "live_dxf_path": str(tmp_path / "outside.dxf")},
    )
    assert bad.status_code == 403


def test_mcp_progress_notifications_stage_preview_scene_process_and_resource(tmp_path):
    notes: list[dict] = []
    dispatcher = MCPDispatcher(MCPWorkspaceSandbox(tmp_path / "ws"), notifier=notes.append)
    resp = dispatcher.handle_payload(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "cad_generate_electrical_sld",
                "arguments": {"spec": SLD_SPEC},
                "_meta": {"progressToken": "tok-1"},
            },
        }
    )
    payload = resp["result"]["structuredContent"]
    assert payload["status"] in {"passed", "failed"}
    assert notes and all(n["method"] == "notifications/progress" for n in notes)
    assert all(n["params"]["progressToken"] == "tok-1" for n in notes)
    assert len(notes) == payload["process"]["stage_count"]

    # Without a progress token nothing is emitted.
    notes.clear()
    dispatcher.handle_payload(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "cad_generate_electrical_sld", "arguments": {"spec": SLD_SPEC}}}
    )
    assert notes == []

    task_id = payload["task_id"]
    dxf_path = next(a["path"] for a in payload["artifacts"] if a["name"].endswith(".dxf"))
    prev = dispatcher.handle_payload(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "cad_preview_and_diff",
                "arguments": {"dxf_path": dxf_path, "process_stage": 1, "include_image_base64": True},
            },
        }
    )["result"]
    sc = prev["structuredContent"]
    assert sc["mode"] == "process_stage" and sc["stage_index"] == 1
    assert sc["journal_inferred"] is False and sc["next_stage_index"] == 2
    assert any(c["type"] == "image" for c in prev["content"])

    scene = dispatcher.handle_payload(
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "cad_app_load_scene", "arguments": {"task_id": task_id}}}
    )["result"]["structuredContent"]
    assert scene["process"]["journal"]["stage_count"] == payload["process"]["stage_count"]

    res = dispatcher.handle_payload(
        {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": f"cad://tasks/{task_id}/process"}}
    )
    body = json.loads(res["result"]["contents"][0]["text"])
    assert body["journal"]["inferred"] is False
    templates = dispatcher.handle_payload({"jsonrpc": "2.0", "id": 6, "method": "resources/templates/list"})
    assert any(t["uriTemplate"].endswith("/process") for t in templates["result"]["resourceTemplates"])


def test_mcp_get_drawing_process_and_live_draw_tools(tmp_path):
    from cad_skill_core.mcp.registry import READ_ONLY_SAFE_TOOLS, TOOL_BY_NAME, call_mcp_tool

    assert "cad_get_drawing_process" in READ_ONLY_SAFE_TOOLS
    assert "cad_live_draw" in TOOL_BY_NAME and "cad_live_draw" not in READ_ONLY_SAFE_TOOLS

    sandbox = MCPWorkspaceSandbox(tmp_path / "ws")
    gen = call_mcp_tool(sandbox, "cad_generate_electrical_sld", {"spec": SLD_SPEC})["structuredContent"]
    task_id = gen["task_id"]

    proc = call_mcp_tool(sandbox, "cad_get_drawing_process", {"task_id": task_id})
    assert not proc["isError"]
    sc = proc["structuredContent"]
    assert sc["journal"]["inferred"] is False
    assert all("handles" not in st for st in sc["journal"]["stages"])
    assert sc["checks"]["not_checked"]

    script = call_mcp_tool(sandbox, "cad_live_draw", {"task_id": task_id, "mode": "script_only"})
    assert not script["isError"]
    assert script["structuredContent"]["status"] == "script_written"

    progress: list[tuple] = []
    with progress_emitter(lambda p, t, m: progress.append((p, t, m))):
        watched = call_mcp_tool(sandbox, "cad_live_draw", {"task_id": task_id, "mode": "watched_dxf", "pace_ms": 0})
    ws = watched["structuredContent"]
    assert ws["status"] == "completed" and ws["mode"] == "watched_dxf"
    assert len(progress) == ws["stages"] and progress[-1][0] == progress[-1][1]

    escaped = call_mcp_tool(
        sandbox, "cad_live_draw", {"task_id": task_id, "mode": "watched_dxf", "live_dxf_path": str(tmp_path / "x.dxf")}
    )
    assert escaped["isError"] and escaped["structuredContent"]["error_type"] == "MCPSandboxError"

    ro = MCPWorkspaceSandbox(tmp_path / "ws", read_only=True)
    blocked = call_mcp_tool(ro, "cad_live_draw", {"task_id": task_id, "mode": "script_only"})
    assert blocked["isError"]
    assert not call_mcp_tool(ro, "cad_get_drawing_process", {"task_id": task_id})["isError"]


def test_recorded_journal_falls_back_to_inference_after_the_dxf_is_edited(tmp_path):
    client = TestClient(create_mcp_http_app(tmp_path / "ws"))
    payload = client.post("/api/v1/tasks/generate", json={"domain": "electrical_sld", "spec": SLD_SPEC}).json()
    dxf_path = Path(next(a["path"] for a in payload["artifacts"] if a["name"].endswith(".dxf")))
    doc = ezdxf.readfile(dxf_path)
    doc.modelspace().add_line((0, 0), (5, 5), dxfattribs={"layer": "WIRE"})
    doc.saveas(dxf_path)
    proc = client.get(f"/api/v1/tasks/{payload['task_id']}/process").json()
    assert proc["journal"]["inferred"] is True
    assert proc["journal"]["meta"]["stale_recorded_journal"].endswith(".journal.json")
