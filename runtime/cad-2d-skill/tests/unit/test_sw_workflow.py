"""The solid model must work offline. No test in this module touches a desktop application."""
from __future__ import annotations

import hashlib
from importlib.util import find_spec
import json
from pathlib import Path
import struct
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from cad_skill_core import cli
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.mcp import sw_studio
from cad_skill_core.modeling3d import sw_delivery as delivery
from cad_skill_core.modeling3d.sw_features import ModelError, examples, rebuild

kernel = pytest.mark.skipif(find_spec("manifold3d") is None, reason="manifold3d extra required for geometry")
BASE = "/api/v1/solidworks/"
HEADERS = {"X-CAD-Skill": "solidworks"}


def legacy():
    return {"project": {"name": "测试件", "units": "mm"},
            "body": {"kind": "box", "source_id": "src", "width": 80, "depth": 52, "height": 8,
                     "through_holes": [[15, 0, 10]]},
            "provenance": [{"id": "src", "file": "drawing.dxf", "locator": "1"}]}


@pytest.fixture(autouse=True)
def never_attach(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("A CAD task or subprocess was requested without explicit desktop action")
    monkeypatch.setattr(delivery, "installed_bridge", fail)
    monkeypatch.setattr(sw_studio, "installed_bridge", fail)
    monkeypatch.setattr(delivery, "_launch", fail)


@pytest.fixture()
def web(tmp_path):
    with TestClient(create_mcp_http_app(tmp_path, retention_days=0)) as client:
        yield client


def test_examples_do_not_attach(web):
    res = web.get(BASE+"examples")
    assert res.status_code == 200 and res.json()["native_enabled"] is False
    assert res.json()["examples"] == list(examples().values())


def test_unknown_unsafe_fields_and_native_network_calls_refused(web):
    model = examples()["shaft"]
    for endpoint, extra, code in [
        ("preview", {"path": "../project"}, 422),
        ("preview", {"upto": -5}, 422),
        ("export", {"format": "sldprt"}, 403),
        ("export", {"format": "step", "upto": 2}, 422),
        ("export", {"format": "dwg"}, 422),
        ("export", {"format": "glb", "path": "my/path"}, 422),
        ("export", {"format": ["glb"]}, 422),
        ("open", {}, 404),
    ]:
        r = web.post(BASE+endpoint, json={"model": model, **extra}, headers=HEADERS)
        assert r.status_code == code, (r.status_code, r.text[:140])
    assert web.post(BASE+"preview", json={"model": model}).status_code == 403
    assert web.post(BASE+"preview", content="abc", headers=HEADERS).status_code == 415
    assert web.post(BASE+"preview", json={"model": model}, headers={**HEADERS, "Origin": "https://example.org"}).status_code == 403
    bad = {**HEADERS, "Content-Type": "application/json"}
    for raw in (b'{"model":{},"model":{}}', b'{', b'{"model":{"v":NaN}}', b"[" * 270000):
        assert web.post(BASE+"preview", content=raw, headers=bad).status_code in (413, 422)


@pytest.mark.parametrize("kwargs,code", [({"read_only": True}, 403), ({"allowed_tools": ["cad_list_drivers"]}, 403),
                                        ({"api_key": "a-test-local-key"}, 401)])
def test_permissions_preserved(tmp_path, kwargs, code):
    with TestClient(create_mcp_http_app(tmp_path, retention_days=0, **kwargs)) as c:
        r = c.post(BASE+"export", json={"model": examples()["shaft"], "format": "step"}, headers=HEADERS)
        assert r.status_code == code


def test_native_requires_our_own_loopback_host_origin():
    from starlette.requests import Request

    def allowed(host="127.0.0.1:8899", origin="http://127.0.0.1:8899", ip="127.0.0.1", port=8899):
        request = Request({"type": "http", "client": (ip, 1000), "method": "POST", "path": "/",
                           "scheme": "http", "headers": [(b"host", host.encode()), (b"origin", origin.encode())],
                           "app": SimpleNamespace(state=SimpleNamespace(solidworks_local_port=port))})
        return sw_studio._loopback(request)
    assert allowed()
    assert not allowed(origin="http://127.0.0.1:8900")
    assert not allowed(host="localhost:8899")
    assert not allowed(ip="10.0.0.100")
    assert not allowed(port=None)
    assert not allowed(origin="null")


@kernel
def test_legacy_import_preview_rollback_and_error_location(web):
    project = web.post(BASE+"convert", headers=HEADERS, json={"model": legacy()}).json()["model"]
    assert project["features"][1]["name"] == "通孔1"
    def preview(upto=None):
        return web.post(BASE+"preview", headers=HEADERS, json={"model": project, "upto": upto})
    r = preview(1).json()
    assert not r["complete"] and len(r["steps"]) == 1 and r["volume_mm3"] == pytest.approx(80*52*8)
    r = preview().json()
    assert r["complete"] and len(r["steps"]) == 2 and r["volume_mm3"] < 80*52*8
    assert r["bounds"] == [-40, -26, 0, 40, 26, 8]
    project["features"][1]["x"] = 1000
    bad = preview()
    assert bad.status_code == 422 and bad.json()["feature_id"] == "f2"


@kernel
@pytest.mark.parametrize("fmt", ["glb", "stl", "step"])
def test_browser_export_is_real_exchange_file(web, fmt):
    model = examples()["bracket"]
    res = web.post(BASE+"export", headers=HEADERS, json={"model": model, "format": fmt})
    assert res.status_code == 200 and "attachment" in res.headers["content-disposition"]
    buf = res.content
    if fmt == "glb":
        assert struct.unpack_from("<4sII", buf) == (b"glTF", 2, len(buf))
    elif fmt == "stl":
        assert len(buf) == 84 + 50*struct.unpack_from("<I", buf, 80)[0]
    else:
        assert buf.startswith(b"ISO-10303-21;") and b"FACETED_BREP" in buf and buf.rstrip().endswith(b"END-ISO-10303-21;")


@kernel
def test_native_click_always_confirms_and_retains_project_on_cancel(web, monkeypatch):
    seen = []
    def desktop(part, folder, *, confirm):
        assert confirm and (folder/"part.swmodel.json").is_file()
        seen.append(part.model["name"])
        return {"status": "cancelled", "message": "用户取消"}, None
    monkeypatch.setattr(sw_studio, "_loopback", lambda _: True)
    monkeypatch.setattr(sw_studio, "installed_bridge", lambda: Path("test"))
    monkeypatch.setattr(sw_studio, "export_native", desktop)
    model = examples()["slot"]
    r = web.post(BASE+"export", headers=HEADERS, json={"model": model, "format": "sldprt"})
    assert r.status_code == 409 and seen == [model["name"]]


@kernel
def test_cli_reopen_and_edit_no_clobber_or_false_native(tmp_path, capsys, monkeypatch):
    out = tmp_path/"法兰 1"
    assert cli.main(["solidworks", "--example", "flange", "--out", str(out), "--json"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["native"]["status"] == "disabled" and info["active_features"] == 6
    for f in info["artifacts"]:
        assert hashlib.sha256(Path(f["path"]).read_bytes()).hexdigest() == f["sha256"]
    path = out/"part.swmodel.json"
    data = json.loads(path.read_text("utf-8"))
    data["features"][0]["depth"] += 10
    path.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    assert cli.main(["solidworks", str(path), "--out", str(out), "--json"]) == 2
    capsys.readouterr()
    assert json.loads(path.read_text("utf-8")) == data
    monkeypatch.setattr(delivery, "installed_bridge", lambda: None)
    later = tmp_path/"法兰 2"
    assert cli.main(["solidworks", str(path), "--out", str(later), "--native", "--json"]) == 1
    info = json.loads(capsys.readouterr().out)
    assert info["native"]["status"] == "unavailable" and info["status"] == "partial"
    assert info["bounds"][-1] == 60 and not list(later.glob("*.SLDPRT"))
    assert json.loads((later/"sw-plan.json").read_text("utf-8"))["features"][1]["z"] == 28
    assert (later/"part.swmodel.json").is_file()


@kernel
def test_rollback_cannot_be_exported(tmp_path):
    part = rebuild(examples()["fixture"], upto=2)
    with pytest.raises(ModelError):
        delivery.export_exchange(part, tmp_path, "step")
    with pytest.raises(ModelError):
        delivery.export_native(part, tmp_path, confirm=True)
    assert not list(tmp_path.iterdir())


@kernel
def test_existing_flow_includes_traceable_feature_project(tmp_path):
    from cad_skill_core.modeling3d.pipeline3d import run_3d_task
    from cad_skill_core.modeling3d.models import Model3DSpec
    spec = Model3DSpec.model_validate(legacy())
    report = run_3d_task(spec, tmp_path)
    assert report["feature_tree"]["status"] == "rebuilt"
    tree = next(a for a in report["artifacts"] if a["name"] == "part.swmodel.json")
    assert json.loads(Path(tree["path"]).read_text("utf-8")) == delivery.as_project(legacy())


def test_suppressed_references_stay_reopenable():
    from cad_skill_core.modeling3d.sw_features import compile_features
    data = examples()["flange"]
    data["features"][2].update(suppressed=True, support="missing")
    with pytest.raises(ModelError) as exc:
        compile_features(data)
    assert exc.value.feature_id == "f3"


@kernel
def test_acceptance_requires_verified_order_hash_centers_and_no_simulation(tmp_path):
    part = rebuild(examples()["flange"])
    plan = delivery.save_json(tmp_path/"plan.json", part.plan)
    # Stub bytes for testing only this secondary guard. No real native part or COM call.
    stub = tmp_path/"contract-test.bin"
    stub.write_bytes(bytes.fromhex("d0cf11e0a1b11ae1") + b"TEST ONLY" + b"\0"*512)
    def receipt(f):
        count = len(f["centers"]) if f["profile"] == "circle" else 0
        return {"name": f["name"], "id": f["id"], "sketch": {"verified_fixed_circle_centers": count},
                "dimensions": [{"driving": True, "read_only": False} for _ in range(count + int(not f["through"]))]}

    data = {"status": "verified", "phase": "complete", "simulation": False, "filename": stub.name,
            "plan_name": part.model["name"], "sha256": hashlib.sha256(stub.read_bytes()).hexdigest(),
            "plan_sha256": hashlib.sha256(plan.read_bytes()).hexdigest(), "open_errors": 0, "save_errors": 0,
            "readback": [receipt(f) for f in part.plan["features"]],
            "preferences": [{"restored": True}], "planned_features": 6,
            "counterbore_links": [{"pilot_id": "f5", "counterbore_id": "f6", "centers": 8}],
            "edit_probe": {"restored": True, "paired_centers_checked": 8},
            "driving_dimensions": 24, "verified_fixed_circle_centers": 20}
    bits = ("attached", "new_document", "saved", "reopened", "features_verified", "sketches_verified",
            "dimensions_verified", "volume_verified", "bounds_verified", "edit_probe_verified")
    data.update(dict.fromkeys(bits, True))
    assert delivery._verified(data, plan, stub)
    for key in bits:
        assert not delivery._verified({**data, key: False}, plan, stub)
    for k, bad in (("status", "simulated"), ("simulation", True), ("preferences", [{"restored": False}]),
                   ("readback", data["readback"][::-1]), ("driving_dimensions", 0),
                   ("counterbore_links", []), ("edit_probe", {"restored": True, "paired_centers_checked": 7}),
                   ("edit_probe", {"restored": False, "paired_centers_checked": 8}),
                   ("counterbore_links", [{"pilot_id": "f4", "counterbore_id": "f6", "centers": 8}]),
                   ("verified_fixed_circle_centers", 19), ("planned_features", 5), ("sha256", ""),
                   ("plan_sha256", "0" * 64), ("preferences", []), ("open_errors", 1), ("save_errors", 1),
                   ("readback", [*data["readback"][:-1], dict(data["readback"][-1], dimensions=[])]),
                   ("readback", [*data["readback"][:-1], dict(data["readback"][-1], sketch={})])):
        assert not delivery._verified({**data, k: bad}, plan, stub)
    changed = examples()["flange"]
    changed["features"][-2]["pattern"]["angle"] = 0
    new_plan = delivery.save_json(tmp_path / "changed-plan.json", rebuild(changed).plan)
    assert not delivery._verified(data, new_plan, stub)
    stub.write_bytes(b"modified")
    assert not delivery._verified(data, plan, stub)


@kernel
def test_browser_receipt_contains_summary_without_local_paths(web, monkeypatch):
    def simulated(part, folder, *, confirm):
        assert confirm
        placeholder = folder / "test-contract.bin"
        placeholder.write_bytes(b"test only")
        return {"status": "verified", "features": 6, "driving_dimensions": 24,
                "fixed_centers": 20, "paired_centers": 8, "warnings": ["sample"]}, placeholder
    monkeypatch.setattr(sw_studio, "_loopback", lambda _: True)
    monkeypatch.setattr(sw_studio, "installed_bridge", lambda: Path("test"))
    monkeypatch.setattr(sw_studio, "export_native", simulated)
    res = web.post(BASE+"export", headers=HEADERS, json={"model": examples()["flange"], "format": "sldprt"})
    assert res.status_code == 200
    info = json.loads(res.headers["X-CAD-Readback"])
    assert info.pop("task").startswith("sw-")
    assert info == {"features": 6, "dimensions": 24, "centers": 20, "paired_centers": 8,
                    "warnings": 1, "filename": "test-contract.bin"}


def test_static_editor_has_single_self_contained_script_and_no_remote_requirements(web):
    res = web.get("/solidworks")
    assert res.status_code == 200
    assert "sha256-" in res.headers["content-security-policy"]
    assert res.text.count("<script>") == 1 and "/*__" not in res.text
    assert "src=\"http" not in res.text and "href=\"https://" not in res.text
    assert 'href="/solidworks"' in web.get("/studio").text
    assert 'href="/solidworks"' in web.get("/studio?zone=mech&tab=model3d").text
