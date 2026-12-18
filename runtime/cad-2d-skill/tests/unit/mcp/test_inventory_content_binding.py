"""Read-only inventory reuses evidence for the inspected bytes and policy only."""
import os
from hashlib import sha256

import ezdxf
import pytest
from pydantic import ValidationError

from cad_skill_core import dxf_safety
from cad_skill_core.mcp import registry
from cad_skill_core.mcp.http_app import WebInventoryRequest
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox


def _query(sb, path, **kw):
    return registry.call_mcp_tool(sb, "cad_inventory_dxf", {"dxf_path": str(path), "limit": 1, **kw},
                                  include_ui_views=False)


def _make(path, fmt="asc"):
    doc = ezdxf.new("R2010")
    doc.modelspace().add_line((0, 1), (2, 3))
    doc.modelspace().add_text("ABC", dxfattribs={"height": 5})
    doc.saveas(path, fmt=fmt)
    return path


@pytest.fixture
def scans(monkeypatch):
    seen = []
    original = dxf_safety._inspect_dxf_stream

    def observe(path, stream, **kw):
        seen.append((path.name, kw["max_entities"]))
        return original(path, stream, **kw)

    monkeypatch.setattr(dxf_safety, "_inspect_dxf_stream", observe)
    return seen


@pytest.mark.parametrize("fmt", ["asc", "bin"])
def test_pages_reuse_exact_byte_scan_only_in_the_same_policy(tmp_path, scans, fmt):
    path = _make(tmp_path / "源图.dxf", fmt)
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True, max_dxf_entities=200)
    first = _query(sb, path)
    assert not first["isError"], first
    assert first == _query(sb, path)
    assert _query(sb, path, cursor=1)["structuredContent"]["entities"][0]["geometry"]["text"] == "ABC"
    assert scans == [(path.name, 200)]
    # No persistent exemption outside paginated/region inventory.
    sb.resolve_readable_file(path)
    assert len(scans) == 2
    sb.max_dxf_entities = 1
    assert _query(sb, path)["isError"]
    assert _query(sb, path)["isError"]
    assert scans[2:] == [(path.name, 1)] * 2
    other = MCPWorkspaceSandbox(tmp_path, read_only=True, max_dxf_entities=200)
    assert first == _query(other, path)
    assert scans[-1] == (path.name, 200)
    before, st = path.read_bytes(), path.stat()
    updated = before.replace(b"ABC", b"XYZ")
    assert updated != before
    path.write_bytes(updated)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    row = _query(other, path, cursor=1)["structuredContent"]
    assert row["sha256"] == sha256(updated).hexdigest()
    assert row["entities"][0]["geometry"]["text"] == "XYZ"
    assert len(scans) == 6


def test_same_metadata_invalid_dxf_rechecked_before_parse(tmp_path, scans, monkeypatch):
    path = _make(tmp_path / "part.dxf")
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    assert not _query(sb, path)["isError"]
    original, st = path.read_bytes(), path.stat()
    path.write_bytes(b"BAD" + original[3:])
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    monkeypatch.setattr(registry, "inventory_drawing", lambda *a, **kw: pytest.fail("invalid data reached parser"))
    for _ in range(2):
        blocked = _query(sb, path)
        assert blocked["isError"] and "invalid ASCII group code" in blocked["structuredContent"]["error"]
    assert len(scans) == 3


@pytest.mark.parametrize("options", [
    {"limit": 1}, {"limit": None}, {"limit": None, "layers": ["0"]},
    {"limit": None, "entity_types": ["LINE", "TEXT"]}, {"limit": None, "include_vertices": False},
])
def test_inventory_parses_the_inspected_snapshot_even_if_source_briefly_changes(tmp_path, monkeypatch, options):
    path = _make(tmp_path / "raced.dxf")
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    original, st = path.read_bytes(), path.stat()
    load = registry.inventory_drawing

    def temporary_edit(*a, **kw):
        path.write_bytes(original.replace(b"ABC", b"XYZ"))
        try:
            return load(*a, **kw)
        finally:
            path.write_bytes(original)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))

    monkeypatch.setattr(registry, "inventory_drawing", temporary_edit)
    outcome = _query(sb, path, cursor=1, **options)
    assert not outcome["isError"], outcome
    payload = outcome["structuredContent"]
    assert payload["sha256"] == sha256(original).hexdigest()
    assert payload["entities"][0]["geometry"]["text"] == "ABC"
    assert _query(sb, path, cursor=1, **options) == outcome


@pytest.mark.parametrize("model", [WebInventoryRequest, registry.InventoryDXFArgs])
@pytest.mark.parametrize("coord", [float("inf"), float("-inf"), float("nan"), "NaN"])
def test_nonfinite_coordinate_does_not_expand_a_region_query(model, coord):
    with pytest.raises(ValidationError):
        model(dxf_path="drawing.dxf", region_box=[coord, 0, 1, 1])


@pytest.mark.parametrize("entity_type", ["TEXT", "MTEXT"])
def test_inventory_keeps_wide_glyphs_outside_nominal_advance(tmp_path, entity_type):
    doc = ezdxf.new("R2010")
    m = doc.modelspace()
    if entity_type == "TEXT":
        text = m.add_text("WWWWWWWW", dxfattribs={"height": 5})
    else:
        text = m.add_mtext("WWWWWWWW", dxfattribs={"char_height": 5})
    path = tmp_path / "wide.dxf"
    doc.saveas(path)
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    result = _query(sb, path, region_box=[45, -5, 53, 5])
    assert [e["handle"] for e in result["structuredContent"]["entities"]] == [text.dxf.handle]
    assert _query(sb, path, region_box=[45, -5, 53, 5]) == result


@pytest.mark.parametrize("content,width", [(r"iiiiiiiiiiii\PWWWWWWWW", 0), ("WWWWWWWW", 20)])
def test_unreliable_mtext_extents_survive_filtering_for_review(tmp_path, content, width):
    doc = ezdxf.new("R2010")
    text = doc.modelspace().add_mtext(content, dxfattribs={"char_height": 5, "width": width})
    path = tmp_path / "wrapped.dxf"
    doc.saveas(path)
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    result = _query(sb, path, region_box=[45, -15, 53, 1])["structuredContent"]
    assert result["region_review"]["sample_handles"] == [text.dxf.handle]
    assert result["entities"][0]["handle"] == text.dxf.handle


def test_cached_windows_equal_streaming_on_combined_filters_pages_and_unknown_bounds(tmp_path, monkeypatch):
    from cad_skill_core.mcp import inventory_query

    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    layers = ("工程-A", "PLAN-2", "DIM")
    for layer in layers:
        doc.layers.add(layer)
    # Interleave unknown extents, arcs and non-spatial order on purpose.
    for i in range(270):
        p = (i * 93 % 73, i * 41 % 29)
        attrs = {"layer": layers[i % 3]}
        if i % 11 == 0:
            model.add_ray(p, (1, 0), dxfattribs=attrs)
        elif i % 4 == 0:
            model.add_circle(p, 2, dxfattribs=attrs)
        else:
            model.add_lwpolyline([p, (p[0] + 2, p[1] - 3)], dxfattribs=attrs)
    path = tmp_path / "filtered.dxf"
    doc.saveas(path)
    cached = MCPWorkspaceSandbox(tmp_path, read_only=True)
    streaming = MCPWorkspaceSandbox(tmp_path, read_only=True)
    assert not _query(cached, path)["isError"]
    assert cached._inventory_snapshot
    cases = [
        {"region_box": [5, 4, 20, 12], "cursor": 8, "limit": 18},
        {"region_box": [60, 6, 2, 0], "layers": ["工程-a", "pLan-2"], "cursor": 3,
         "limit": 16, "include_vertices": False},
        {"region_box": [0, 0, 50, 12], "entity_types": ["ray", "CIRCLE"], "limit": 10},
        {"region_box": [500, 500, 500, 500], "limit": 3, "cursor": 24},
        {"layers": ["工程-A"], "entity_types": ["lwpolyline"], "include_vertices": False, "cursor": 13},
        {"region_box": [0, 0, 50, 12], "layers": ["unmatched"]},
        {"region_box": [0, 0, 50, 12], "layers": [" "]},
        {"entity_types": ["CIRCLE"], "cursor": 500},
        {"cursor": 10**25}, {"cursor": 1, "limit": 25, "include_vertices": False},
    ]
    with monkeypatch.context() as patch:
        patch.setattr(inventory_query, "_MAX_SNAPSHOT_BYTES", 1)
        expected = [_query(streaming, path, **options) for options in cases]
        assert streaming._inventory_snapshot is None
    for result, options in zip(expected, cases):
        assert not result["isError"]
        assert _query(cached, path, **options) == result


def test_index_does_not_decode_all_filtered_entities_when_returning_one(tmp_path, monkeypatch):
    from cad_skill_core.mcp import inventory_query

    doc = ezdxf.new("R2010")
    doc.layers.add("A")
    for i in range(500):
        doc.modelspace().add_line((i, 0), (i, 1), dxfattribs={"layer": "A" if i % 2 else "0"})
    path = tmp_path / "paged.dxf"
    doc.saveas(path)
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    _query(sb, path)
    original = inventory_query.json.loads
    decoded = []

    def track(data, *args, **kwargs):
        item = original(data, *args, **kwargs)
        if isinstance(item, dict) and item.get("type") == "LINE" and "handle" in item:
            decoded.append(item["handle"])
        return item

    monkeypatch.setattr(inventory_query.json, "loads", track)
    result = _query(sb, path, layers=["a"], entity_types=["line"], cursor=127)["structuredContent"]
    assert result["entities"][0]["geometry"]["start"][0] == 255
    assert result["matched_entity_count"] == 250
    assert decoded == [result["entities"][0]["handle"]]
