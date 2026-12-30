from __future__ import annotations

import base64
import os
from pathlib import Path

import ezdxf
import pytest
from fastapi.testclient import TestClient

from cad_skill_core.mcp import create_mcp_http_app
from cad_skill_core.mcp.cad_scene import extract_dxf_vector_scene


def _scene_with_reference(folder):
    child = folder / "detail.dxf"
    part = ezdxf.new("R2013")
    for x in range(400):
        part.modelspace().add_circle((x * 3, 4), 1)
    part.saveas(child)
    doc = ezdxf.new("R2013")
    doc.add_xref_def(filename=child.name, name="DETAIL")
    doc.modelspace().add_blockref("DETAIL", (1, 1))
    doc.saveas(folder / "main.dxf")
    return child


@pytest.mark.parametrize("limit", [100_000, 800])
def test_hot_scene_has_one_content_read_per_file_without_repo_fallback(tmp_path, monkeypatch, limit):
    from cad_skill_core.mcp import sandbox

    child = _scene_with_reference(tmp_path)
    request = {"dxf_path": "main.dxf", "encoding": "columnar"}
    with TestClient(create_mcp_http_app(tmp_path, max_dxf_entities=limit)) as client:
        initial = client.post("/api/v1/cad-scene", json=request)
        assert initial.status_code == 200, initial.text
        reads, probes = [], []
        real_open = Path.open
        real_fd_open = os.open

        def track(path, mode="r", *args, **kwargs):
            if mode.startswith("r") and path.suffix == ".dxf":
                reads.append(path.name)
            return real_open(path, mode, *args, **kwargs)

        def track_descriptor(path, flags, *args, **kwargs):
            # The main file checksum uses a raw descriptor. Xrefs may be
            # opened as streams. Count both and retain the exact read order.
            name = Path(os.fsdecode(path))
            if not (flags & os.O_WRONLY) and name.suffix == ".dxf":
                reads.append(name.name)
            return real_fd_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(Path, "open", track)
        monkeypatch.setattr(os, "open", track_descriptor)
        monkeypatch.setattr(sandbox, "_candidate_repo_root", lambda: probes.append(True))
        repeated = client.post("/api/v1/cad-scene", json=request)
        assert repeated.status_code == 200
        assert repeated.json() == initial.json()
        assert reads == ["main.dxf", child.name]
        assert not probes


def test_scene_in_stricter_workspace_rechecks_cached_reference_limits(tmp_path):
    _scene_with_reference(tmp_path)
    request = {"dxf_path": "main.dxf"}
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        assert client.post("/api/v1/cad-scene", json=request).status_code == 200
    with TestClient(create_mcp_http_app(tmp_path, max_dxf_entities=200)) as strict:
        rejected = strict.post("/api/v1/cad-scene", json=request)
        assert rejected.status_code == 422
        assert "detail.dxf" in rejected.text and "200" in rejected.text


def test_nested_xref_limit_applies_to_fresh_and_cached_drawings(tmp_path):
    leaf = _scene_with_reference(tmp_path)
    top = ezdxf.new("R2013")
    top.add_xref_def(filename="main.dxf", name="MAIN")
    top.modelspace().add_blockref("MAIN", (50, 20))
    top.saveas(tmp_path / "set.dxf")
    payload = {"dxf_path": "set.dxf"}
    for maximum, expected in ((200, 422), (800, 200), (200, 422), (800, 200)):
        with TestClient(create_mcp_http_app(tmp_path, max_dxf_entities=maximum)) as client:
            response = client.post("/api/v1/cad-scene", json=payload)
            assert response.status_code == expected, response.text[:140]
            if expected == 422:
                assert leaf.name in response.text and "200" in response.text


def test_extract_dxf_vector_scene_preserves_layers_handles_colors_and_bounds(tmp_path):
    dxf_path = tmp_path / "scene_test.dxf"
    doc = ezdxf.new("R2018", setup=True)
    doc.header["$INSUNITS"] = 4
    doc.layers.add("OUTLINE", color=7, linetype="CONTINUOUS")
    doc.layers.add("CENTER", color=1, linetype="CENTER")
    doc.layers.add("DIM", color=2, linetype="CONTINUOUS")

    msp = doc.modelspace()
    poly = msp.add_lwpolyline([(0, 0), (120, 0), (120, 80), (0, 80)], close=True, dxfattribs={"layer": "OUTLINE"})
    circ = msp.add_circle((60, 40), 18.0, dxfattribs={"layer": "OUTLINE"})
    axis = msp.add_line((-10, 40), (130, 40), dxfattribs={"layer": "CENTER"})
    dim = msp.add_linear_dim(base=(60, 95), p1=(0, 80), p2=(120, 80), dxfattribs={"layer": "DIM"})
    dim.render()
    doc.saveas(dxf_path)

    scene = extract_dxf_vector_scene(dxf_path)
    assert scene["dxf_name"] == "scene_test.dxf"
    assert scene["bounds_mm"][0] <= -10.0 and scene["bounds_mm"][2] >= 130.0
    layer_names = {l["name"] for l in scene["layers"]}
    assert {"OUTLINE", "CENTER", "DIM"} <= layer_names
    handles_in_scene = {p["h"] for p in scene["primitives"]}
    assert str(poly.dxf.handle) in handles_in_scene
    assert str(circ.dxf.handle) in handles_in_scene
    assert str(axis.dxf.handle) in handles_in_scene


def test_upload_endpoint_accepts_dxf_and_markdown_and_rejects_disallowed_extensions(tmp_path):
    app = create_mcp_http_app(tmp_path / "up_ws")
    client = TestClient(app)
    try:
        # 1. Upload DXF -> auto-returns inventory + vector scene
        src_dxf = tmp_path / "part.dxf"
        doc = ezdxf.new("R2018")
        doc.header["$INSUNITS"] = 4
        doc.layers.add("OUTLINE", color=7)
        doc.modelspace().add_line((0, 0), (60, 0), dxfattribs={"layer": "OUTLINE"})
        doc.modelspace().add_circle((30, 20), 10.0, dxfattribs={"layer": "OUTLINE"})
        doc.saveas(src_dxf)

        b64_dxf = base64.b64encode(src_dxf.read_bytes()).decode("ascii")
        r_dxf = client.post(
            "/api/v1/uploads",
            json={"filename": "零件原图.dxf", "content_base64": b64_dxf},
        )
        assert r_dxf.status_code == 200, r_dxf.text
        body = r_dxf.json()
        assert body["status"] == "uploaded"
        assert len(body["inventory"]["entities"]) == 2
        assert body["scene"]["primitive_count"] >= 2

        # 2. Reject executable / disallowed extension
        r_bad = client.post(
            "/api/v1/uploads",
            json={"filename": "payload.exe", "content_base64": b64_dxf},
        )
        assert r_bad.status_code == 400
    finally:
        app.state.job_manager.shutdown()


def test_scene_reports_limit_only_when_a_renderable_primitive_is_omitted(tmp_path, monkeypatch):
    from cad_skill_core.mcp import cad_scene

    monkeypatch.setattr(cad_scene, "_SCENE_PRIMITIVE_LIMIT", 2)
    path = tmp_path / "limit.dxf"
    doc = ezdxf.new("R2010")
    block = doc.blocks.new("details")
    block.add_line((0, 0), (5, 0))
    block.add_circle((3, 0), 2)
    doc.modelspace().add_blockref("details", (1, 1))
    doc.saveas(path)
    assert not extract_dxf_vector_scene(path)["preview_truncated"]

    block.add_circle((5, 0), 4)
    doc.saveas(path)
    scene = extract_dxf_vector_scene(path)
    assert scene["preview_truncated"]
    assert scene["primitive_count"] == sum(layer["count"] for layer in scene["layers"]) == 2
