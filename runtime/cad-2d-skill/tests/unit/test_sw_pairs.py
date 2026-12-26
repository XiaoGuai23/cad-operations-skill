"""Regression coverage for SW1 conversion and paired-hole design intent. No desktop calls."""
from __future__ import annotations

from copy import deepcopy
from importlib.util import find_spec
import json
import math
import struct

import numpy as np
import pytest

from cad_skill_core.modeling3d import sw_delivery as delivery
from cad_skill_core.modeling3d.sw_features import (
    LegacyPairConflict, ModelError, compile_features, examples, read_json, rebuild, upgrade_sw1,
)

geometry = pytest.mark.skipif(find_spec("manifold3d") is None, reason="requires manifold3d")


def _old_example(name="flange"):
    old = examples()[name]
    holes, seat = old["features"][-2:]
    seat.pop("counterbore_of")
    seat["pattern"] = deepcopy(holes["pattern"])
    return old


def _plate():
    return dict(schema="cad-skill.sw/1", units="mm", name="台阶测试", features=[
        dict(id="base", name="基板", op="boss", profile="rect", width=100, height=60, depth=10),
        dict(id="bore", name="通孔", op="cut", profile="circle", x=8, y=6, diameter=4, through=True),
        dict(id="seat", name="沉孔", op="cut", profile="circle", support="base", depth=3,
             diameter=10, counterbore_of="bore"),
    ])


@pytest.mark.parametrize("name", ["flange", "fixture"])
def test_sw1_migration_persists_one_source_of_placement(name, tmp_path):
    old = _old_example(name)
    before = deepcopy(old)
    updated = delivery.as_project(old)
    assert old == before and updated == examples()[name]
    holes, seat = updated["features"][-2:]
    assert seat["counterbore_of"] == holes["id"]
    assert not {"x", "y", "pattern"}.intersection(seat)
    assert compile_features(old) == compile_features(updated)
    file = delivery.save_json(tmp_path / "upgraded.swmodel.json", old)
    assert read_json(file.read_bytes()) == updated
    assert upgrade_sw1(updated) == updated


@pytest.mark.parametrize("name", ["flange", "fixture"])
def test_old_misaligned_pairs_must_be_confirmed_but_independent_pockets_are_valid(name):
    old = _old_example(name)
    old["features"][-2]["x"] = 1
    before = deepcopy(old)
    with pytest.raises(LegacyPairConflict, match="孔位不一致"):
        compile_features(old)
    with pytest.raises(LegacyPairConflict):
        delivery.as_project(old)
    linked = delivery.as_project(old, conflict="link")
    detached = delivery.as_project(old, conflict="independent")
    assert old == before and detached["features"][-1]["counterbore_of"] == ""
    p, c = compile_features(linked)[-2:]
    assert p["centers"] == c["centers"]
    p, c = compile_features(detached)[-2:]
    assert p["centers"] != c["centers"]
    # A separate design with similar feature names must not be auto-linked.
    old["features"][0]["name"] = "自由设计"
    assert upgrade_sw1(old) == old
    p, c = compile_features(old)[-2:]
    assert p["centers"] != c["centers"] and "counterbore_of" not in c


def test_former_compound_counterbore_preserves_offsets_and_stays_editable():
    old = _plate()
    base, hole, seat = old["features"]
    base["id"] = "f1"
    hole.update(id="f2", name="沉孔底孔1")
    seat.update(id="f3", name="沉孔台阶1", support="f1", x=8, y=6)
    seat.pop("counterbore_of")
    upgraded = delivery.as_project(old)
    assert upgraded["features"][-1]["counterbore_of"] == "f2"
    upgraded["features"][1]["x"] += 3
    assert compile_features(upgraded)[-1]["centers"] == [[11, 6]]


@pytest.mark.parametrize("fault", [
    {"counterbore_of": None}, {"counterbore_of": "missing"}, {"counterbore_of": "base"},
    {"counterbore_of": "seat"}, {"counterbore_of": "BORE"}, {"x": 8}, {"y": 6},
    {"pattern": {"kind": "polar", "count": 2, "pcd": 40}}, {"diameter": 4}, {"diameter": 3},
    {"depth": 10}, {"through": True}, {"op": "boss"},
])
def test_invalid_counterbore_relationship_is_rejected(fault):
    model = _plate()
    model["features"][-1].update(fault)
    with pytest.raises(ModelError) as err:
        compile_features(model)
    assert err.value.feature_id == "seat"


def test_link_cannot_be_reordered_suppressed_or_cut_with_invalid_spacing():
    model = _plate()
    base, hole, seat = model["features"]
    with pytest.raises(ModelError):
        compile_features(dict(model, features=[base, seat, hole]))
    hole["suppressed"] = True
    with pytest.raises(ModelError, match="已压缩"):
        compile_features(model)
    seat["suppressed"] = True
    assert len(compile_features(model)) == 1
    seat["suppressed"] = hole["suppressed"] = False
    hole["pattern"] = dict(kind="grid", nx=2, ny=1, pitch_x=8, pitch_y=20)
    with pytest.raises(ModelError, match="间距过小") as err:
        compile_features(model)
    assert err.value.feature_id == "seat"


@geometry
@pytest.mark.parametrize("name,pattern,number", [
    ("flange", {"angle": 0}, 8),
    ("flange", {"count": 6, "pcd": 130, "angle": 27}, 6),
    ("fixture", {"pitch_x": 106, "pitch_y": 56}, 4),
])
def test_rebuild_edit_export_and_reopen_keep_paired_centers(name, pattern, number, tmp_path):
    project = delivery.as_project(_old_example(name))
    holes = project["features"][-2]
    holes.update(x=1.5, y=-1)
    holes["pattern"].update(pattern)
    part = rebuild(project)
    pilot, seat = part.plan["features"][-2:]
    assert len(seat["centers"]) == number and seat["centers"] == pilot["centers"]
    assert seat["counterbore_of"] == pilot["id"] and part.steps[-1]["count"] == number
    assert delivery.export_exchange(part, tmp_path, "stl").stat().st_size > 84
    saved = delivery.save_json(tmp_path / "part.swmodel.json", part.model)
    again = rebuild(read_json(saved.read_bytes()))
    assert again.plan["features"][-1]["centers"] == seat["centers"]
    assert again.plan["volume_mm3"] == pytest.approx(part.plan["volume_mm3"])


@geometry
def test_sw1_angle_only_edit_measured_from_final_stl(tmp_path):
    """Fit real cylinder rims in the file, independently of the native plan and preview."""
    project = delivery.as_project(_old_example())
    project["features"][-2]["pattern"]["angle"] = 0
    saved = delivery.save_json(tmp_path / "flange.swmodel.json", project)
    raw = delivery.export_exchange(rebuild(read_json(saved.read_bytes())), tmp_path, "stl").read_bytes()
    count = struct.unpack_from("<I", raw, 80)[0]
    assert len(raw) == 84 + 50 * count
    dtype = np.dtype([("normal", "<f4", 3), ("vertices", "<f4", (3, 3)), ("tag", "<u2")])
    vertices = np.frombuffer(raw, dtype=dtype, offset=84)["vertices"].reshape(-1, 3)
    vertices = np.unique(vertices, axis=0).astype(float)
    for i in range(8):
        angle = math.tau * i / 8
        center = np.array([66 * math.cos(angle), 66 * math.sin(angle)])
        fitted = []
        for radius, z in ((6, 0), (6, 12), (10, 12), (10, 18)):
            layer = vertices[np.isclose(vertices[:, 2], z, rtol=0, atol=1e-6), :2]
            points = layer[np.abs(np.linalg.norm(layer - center, axis=1) - radius) < 1e-4]
            assert len(points) >= 32
            xy1 = np.column_stack((2 * points, np.ones(len(points))))
            x, y, k = np.linalg.lstsq(xy1, (points ** 2).sum(axis=1), rcond=None)[0]
            assert math.dist((x, y), center) < 1e-5
            assert abs(math.sqrt(k + x * x + y * y) - radius) < 1e-5
            fitted.append((x, y))
        assert max(math.dist(a, b) for a in fitted for b in fitted) < 1e-5


@geometry
def test_legacy_conflict_is_limited_to_rollback_prefix():
    old = _old_example()
    old["features"][-2]["pattern"]["angle"] = 0
    assert not rebuild(old, upto=5).complete
    with pytest.raises(LegacyPairConflict):
        rebuild(old)


@geometry
def test_paired_geometry_checks_apply_to_finished_part_not_just_a_valid_plan():
    model = _plate()
    model["features"][1]["x"] = 47
    with pytest.raises(ModelError, match="台阶不完整"):
        rebuild(model)
    model = _plate()
    model["features"].append(dict(id="cap", name="补料", op="boss", profile="circle",
                                  diameter=20, x=8, y=6, depth=3, support="base"))
    with pytest.raises(ModelError, match="封堵"):
        rebuild(model)
    model = _plate()
    model["features"].append(dict(id="rim", name="遮挡", op="boss", profile="circle",
                                  diameter=4, x=13, y=6, depth=3, support="base"))
    with pytest.raises(ModelError, match="开口被遮挡"):
        rebuild(model)


@geometry
def test_wrong_support_or_later_pocket_cannot_shorten_the_requested_counterbore():
    model = _plate()
    model["features"].insert(1, dict(id="boss", name="旁边的凸台", op="boss", profile="circle",
                                     diameter=10, depth=8, x=-35, support="base"))
    # Z=18 is the other boss. The stock at (8, 6) is only 10 mm thick.
    # An 11 mm cut from Z=18 removes 3 mm, leaving a plausible but false shoulder.
    model["features"][-1].update(support="boss", depth=11)
    with pytest.raises(ModelError, match="沉孔深度") as err:
        rebuild(model)
    assert err.value.feature_id == "seat"
    model["features"][-1].update(support="base", depth=3)
    rebuild(model)
    model["features"].append(dict(id="pocket", name="上方挖槽", op="cut", profile="rect",
                                  width=12, height=13, x=8, y=6, depth=1, support="base"))
    with pytest.raises(ModelError, match="沉孔深度"):
        rebuild(model)


@geometry
def test_stale_plan_is_refused_before_any_exchange_or_native_submission(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery, "installed_bridge", lambda: pytest.fail("Native check must not run"))
    model = _plate()
    part = rebuild(model)
    model["features"][1]["x"] = 99
    assert part.model["features"][1]["x"] == 8
    part.plan["features"][-1]["centers"][0][0] += 2
    with pytest.raises(ModelError, match="重新生成"):
        delivery.export_exchange(part, tmp_path, "step")
    with pytest.raises(ModelError, match="重新生成"):
        delivery.export_native(part, tmp_path, confirm=False)
    assert not list(tmp_path.iterdir())


@geometry
def test_export_requires_the_mesh_rebuilt_from_the_same_work_tree(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery, "installed_bridge", lambda: pytest.fail("Native check must not run"))
    model = _plate()
    part = rebuild(model)
    # Same volume, same bounds, different hole position. A valid plan alone cannot
    # establish that a cached mesh actually belongs to it.
    model["features"][1]["x"] = 12
    other = rebuild(model)
    part.model.update(other.model)
    part.plan.update(other.plan)
    for stale in (part, other):
        if stale is other:
            other.mesh.vertices[0][0] += 1
        with pytest.raises(ModelError, match="重新生成"):
            delivery.export_exchange(stale, tmp_path, "stl")
        with pytest.raises(ModelError, match="重新生成"):
            delivery.export_native(stale, tmp_path, confirm=False)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("raw", [
    b'{"schema":"cad-skill.sw/1","units":"mm","name":"A","features":[{"depth":10,"depth":20}]}',
    br'{"features":[{"pattern":{"count":3,"co\u0075nt":9}}]}',
    b'{"body":{"height":2,"height":3}}',
])
def test_cli_and_browser_use_the_same_duplicate_key_guard(raw, tmp_path, capsys):
    from cad_skill_core import cli
    from cad_skill_core.mcp.http_app import create_mcp_http_app
    from fastapi.testclient import TestClient

    src = tmp_path / "invalid.json"
    src.write_bytes(raw)
    assert cli.main(["solidworks", str(src), "--out", str(tmp_path / "never"), "--json"]) == 2
    assert "重复字段" in capsys.readouterr().err
    assert not (tmp_path / "never").exists() and src.read_bytes() == raw
    with TestClient(create_mcp_http_app(tmp_path / "web", retention_days=0)) as web:
        response = web.post("/api/v1/solidworks/import", content=raw,
                            headers={"Content-Type": "application/json", "X-CAD-Skill": "solidworks"})
        assert response.status_code == 422 and "重复字段" in response.json()["detail"]
        html = web.get("/solidworks").text
        assert "request('import',file)" in html and "JSON.parse((await file.text())" not in html


@geometry
def test_raw_import_migrates_a_copy_and_requires_explicit_resolution_of_old_misalignment(tmp_path):
    from cad_skill_core.mcp.http_app import create_mcp_http_app
    from fastapi.testclient import TestClient
    headers = {"Content-Type": "application/json", "X-CAD-Skill": "solidworks"}
    old = _old_example()
    url = "/api/v1/solidworks/import"
    with TestClient(create_mcp_http_app(tmp_path / "web", retention_days=0)) as web:
        raw = json.dumps(old, ensure_ascii=False).encode("utf-8-sig")
        valid = web.post(url, headers=headers, content=raw)
        assert valid.status_code == 200 and valid.json()["upgraded"]
        assert valid.json()["model"] == examples()["flange"]
        assert web.post(url, headers=headers, content=b'{"name":"\xff"}').status_code == 422
        old["features"][-2]["pattern"]["angle"] = 0
        conflict = web.post(url, headers=headers, json=old)
        assert conflict.status_code == 409 and conflict.json()["sw1_conflict"]
        assert conflict.json()["feature_id"] == "f6"
        for choice in ("link", "independent"):
            result = web.post(url + "?sw1=" + choice, headers=headers, json=old)
            assert result.status_code == 200 and result.json()["upgraded"]
            resolved = result.json()["model"]
            p, c = compile_features(resolved)[-2:]
            assert (p["centers"] == c["centers"]) is (choice == "link")
            assert web.post(url, headers=headers, json=resolved).json()["model"] == resolved
        exported = web.post("/api/v1/solidworks/export", headers=headers, json={"format": "stl", "model": old})
        assert exported.status_code == 409 and exported.json()["sw1_conflict"]
