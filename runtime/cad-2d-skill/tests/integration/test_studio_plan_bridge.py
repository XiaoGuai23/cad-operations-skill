"""Exercise a real DXF through both interactive planning modes without a cloud account."""
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import ezdxf
import pytest
from fastapi.testclient import TestClient

from cad_skill_core.mcp.http_app import create_mcp_http_app

API = "/api/studio/ai"
ORIGIN = "http://127.0.0.1:8973"


def client(root, **kwargs):
    return TestClient(create_mcp_http_app(root, **kwargs), base_url=ORIGIN, client=("127.0.0.1", 50980))


def rpc(c, method, **params):
    res = c.post(API + "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    assert res.status_code == 200
    return res.json()


@pytest.mark.parametrize("mode", ["mcp", "independent", "manual"])
def test_plan_is_only_a_proposal(tmp_path, mode):
    path = tmp_path / "flange.dxf"
    doc = ezdxf.new("R2013", units=4)
    handle, other = [doc.modelspace().add_circle((x, 0), 6).dxf.handle for x in (0, 50)]
    doc.saveas(path)
    original = path.read_bytes()
    sha = hashlib.sha256(original).hexdigest()
    context = {"handles": [handle], "baseline_sha256": sha, "unit": "mm"}
    proposal = {"operations": [{"op": "resize_hole", "handles": [handle], "new_diameter": 16}]}
    body = {"context": context, "instruction": "选中孔的直径改为16"}
    with client(tmp_path) as c:
        if mode == "mcp":
            task = c.post(API + "/tasks", json=body).json()
            key = task["task_id"]
            assert sha not in task["prompt"] and task["status"] == "pending"
            url = API + "/tasks/" + key
            assert c.get(url).json()["status"] == "pending"
            assert rpc(c, "initialize")["result"]["capabilities"] == {"tools": {"listChanged": False}}
            assert len(rpc(c, "tools/list")["result"]["tools"]) == 2
            assert "error" in rpc(c, "tools/call", name="cad_apply_revision_ir", arguments={})
            get = rpc(c, "tools/call", name="cad_studio_get_task", arguments={"task_id": key})
            assert task["prompt"] == get["result"]["content"][0]["text"]
            def submit(data):
                return rpc(c, "tools/call", name="cad_studio_submit_plan", arguments={"task_id": key, "plan": data})
            assert "error" in submit({"operations": [dict(proposal["operations"][0], handles=[other])]})
            assert "result" in submit(proposal)
            assert "error" in submit(proposal)
            plan = c.get(url).json()["plan"]
        elif mode == "manual":
            plan = c.post(API + "/validate", json={"context": context, "plan": proposal}).json()["plan"]
        else:
            received = []
            class MockModel(BaseHTTPRequestHandler):
                def do_POST(self):
                    received.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"message": {"content": json.dumps(proposal)}}).encode())
                def log_message(self, *args):
                    pass
            with HTTPServer(("127.0.0.1", 0), MockModel) as server:
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                try:
                    res = c.post(API + "/plan", json=dict(body, provider="ollama", model="test",
                                 base_url=f"http://127.0.0.1:{server.server_port}/api", api_key=""))
                    plan = res.json()["plan"]
                finally:
                    server.shutdown()
                    worker.join()
            assert received[0][0] == "/api/chat"
            assert sha.encode() not in received[0][1] and b"flange.dxf" not in received[0][1]
        assert plan["baseline_sha256"] == sha
        params = dict(dxf_path=str(path), ir=plan, authorized_handles=[handle], expected_sha256=sha)
        url = "/api/v1/tasks/revise-ir"
        preview = c.post(url, json=dict(params, dry_run=True)).json()
        assert preview["status"] == "simulated" and preview["baseline_sha256"] == sha, str(preview)[:500]
        assert preview["preview_vector_diff"]["preview_after_primitives"]
        assert preview["preview_vector_diff"]["summary"]["total_changed"]
        assert path.read_bytes() == original
        result = c.post(url, json=dict(params, dry_run=False))
        assert result.status_code == 200, result.text[:400]
        assert path.read_bytes() == original
        outputs = list(tmp_path.rglob("revised.dxf"))
        assert len(outputs) == 1
        revised = ezdxf.readfile(outputs[0])
        assert revised.entitydb[handle].dxf.radius == 8 and revised.entitydb[other].dxf.radius == 6
        doc.entitydb[other].dxf.radius = 7
        doc.saveas(path)
        assert c.post(url, json=dict(params, dry_run=False)).status_code >= 400


def test_local_only_no_key_echo(tmp_path):
    with client(tmp_path) as c:
        assert c.post(API + "/tasks", headers={"Origin": "http://localhost:9876"}, json={}).status_code == 403
        assert c.post(API + "/tasks", content="x").status_code == 415
        assert c.post(API + "/plan", json={"input": "x" * 140000}).status_code == 413
        res = c.post(API + "/tasks", json={"api_key": "sensitive-value"})
        assert res.status_code == 400 and "sensitive-value" not in res.text
        assert c.get(API + "/tasks/bogus").status_code == 404
    for opts in ({"read_only": True}, {"allowed_tools": ["cad_inventory"]}):
        with client(tmp_path, **opts) as c:
            assert c.post(API + "/tasks", json={}).status_code == 403
    with client(tmp_path, api_key="studio-test") as c:
        assert c.post(API + "/plan", json={}).status_code == 401
    with TestClient(create_mcp_http_app(tmp_path), base_url=ORIGIN, client=("192.0.2.1", 10000)) as c:
        assert c.post(API + "/plan", json={}).status_code == 403
