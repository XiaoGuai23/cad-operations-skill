"""Inventory pages must be isolated, content-bound and authorized on every read."""
from hashlib import sha256
import os
from concurrent.futures import ThreadPoolExecutor

import ezdxf
import pytest

from cad_skill_core.mcp import registry
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox


def _drawing(path, *, xref=False):
    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    model.add_line((0, 0), (11, 3))
    model.add_lwpolyline([(0, 0), (5, 2), (8, 0)])
    model.add_circle((10, 3), 1)
    model.add_text("NOTE-A", dxfattribs={"insert": (2, 0)})
    if xref:
        doc.add_xref_def(filename="other.dxf", name="OTHER")
        model.add_blockref("OTHER", (0, 0))
    doc.saveas(path)
    return path


def _query(sb, path, **opts):
    result = registry.call_mcp_tool(sb, "cad_inventory_dxf", {"dxf_path": str(path), **opts}, include_ui_views=False)
    assert not result["isError"], result
    return result["structuredContent"]


@pytest.fixture
def counted(monkeypatch):
    reads = []
    load = registry.inventory_drawing

    def count(path, **options):
        reads.append(path)
        return load(path, **options)

    monkeypatch.setattr(registry, "inventory_drawing", count)
    return reads


def test_inventory_pages_reuse_one_audit_but_never_skip_safety_or_share_mutable_results(tmp_path, counted, monkeypatch):
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    source = _drawing(tmp_path / "model.dxf")
    before = source.read_bytes()
    scans = []
    scan = sb._check_dxf_safety

    def checked(path, stat):
        scans.append(path)
        return scan(path, stat)

    monkeypatch.setattr(sb, "_check_dxf_safety", checked)
    first = _query(sb, source, limit=2)
    first["entities"][0]["geometry"]["start"][0] = -999
    first["entity_counts"].clear()
    first["drawing_structure"]["paper_layouts"].clear()
    second = _query(sb, source, cursor=2, limit=2)
    fresh = _query(sb, source, limit=2)
    assert first["next_cursor"] == 2 and second["next_cursor"] is None
    assert fresh["entities"][0]["geometry"]["start"][0] == 0
    assert fresh["entity_counts"] and fresh["drawing_structure"]["paper_layouts"]
    slim = _query(sb, source, include_vertices=False, layers=["0"], entity_types=["lwpolyline"],
                  region_box=[8, 2, 0, -2])
    assert slim["entities"][0]["geometry"] == {"closed": False, "vertex_count": 3, "bounds": [0, 0, 8, 2]}
    assert slim["matched_entity_count"] == 1 and slim["total_entity_count"] == 4
    assert len(counted) == 1 and len(scans) == 4
    full = _query(sb, source)
    assert len(counted) == 2
    assert full == {**fresh, "entities": fresh["entities"] + second["entities"], "next_cursor": None}
    assert source.read_bytes() == before
    sb.max_dxf_entities = 1
    assert registry.call_mcp_tool(sb, "cad_inventory_dxf", {"dxf_path": str(source), "limit": 2})["isError"]


def test_digest_invalidates_same_size_same_mtime_and_workspace_isolated(tmp_path, counted):
    one = MCPWorkspaceSandbox(tmp_path, read_only=True)
    two = MCPWorkspaceSandbox(tmp_path, read_only=False)
    src = _drawing(tmp_path / "model.dxf")
    initial = _query(one, src, limit=4)
    assert _query(two, src, limit=4) == initial
    assert len(counted) == 2
    stat = src.stat()
    updated = src.read_bytes().replace(b"NOTE-A", b"NOTE-B")
    src.write_bytes(updated)
    os.utime(src, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    result = _query(one, src, limit=4)
    assert result["sha256"] == sha256(updated).hexdigest() != initial["sha256"]
    assert result["entities"][-1]["geometry"]["text"] == "NOTE-B"
    assert _query(one, src, limit=4) == result and len(counted) == 3
    other = _drawing(tmp_path / "other.dxf")
    _query(one, other, limit=1)
    _query(one, src, limit=1)
    assert len(counted) == 5


def test_xref_is_not_reused(tmp_path, counted):
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    path = _drawing(tmp_path / "host.dxf", xref=True)
    assert _query(sb, path, limit=1) == _query(sb, path, limit=1)
    result = _query(sb, path, region_box=[100, 100, 110, 110], entity_types=["INSERT"])
    assert result["region_review"]["count"] == result["matched_entity_count"] == 1
    assert len(counted) == 3 and sb._inventory_snapshot is None


def test_changed_source_during_population_never_publishes_stale_inventory(tmp_path, monkeypatch):
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    path = _drawing(tmp_path / "model.dxf")
    load = registry.inventory_drawing

    def replace_after_read(src, **options):
        inventory = load(src, **options)
        src.write_bytes(src.read_bytes().replace(b"NOTE-A", b"NOTE-B"))
        return inventory

    with monkeypatch.context() as patch:
        patch.setattr(registry, "inventory_drawing", replace_after_read)
        result = registry.call_mcp_tool(sb, "cad_inventory_dxf", {"dxf_path": str(path), "limit": 4})
        assert result["isError"] and "changed" in result["structuredContent"]["error"]
    assert _query(sb, path, limit=4)["entities"][-1]["geometry"]["text"] == "NOTE-B"


def test_changed_source_during_cached_read_invalidates_before_return(tmp_path, monkeypatch):
    from cad_skill_core.mcp import inventory_query

    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    path = _drawing(tmp_path / "model.dxf")
    _query(sb, path, limit=4)
    content_key = inventory_query.dxf_file_content_key

    def replace_after_key(src):
        key = content_key(src)
        src.write_bytes(src.read_bytes().replace(b"NOTE-A", b"NOTE-B"))
        return key

    with monkeypatch.context() as patch:
        patch.setattr(inventory_query, "dxf_file_content_key", replace_after_key)
        result = registry.call_mcp_tool(sb, "cad_inventory_dxf", {"dxf_path": str(path), "limit": 4})
        assert result["isError"] and "changed" in result["structuredContent"]["error"]
    assert sb._inventory_snapshot is None
    assert _query(sb, path, limit=4)["entities"][-1]["geometry"]["text"] == "NOTE-B"


def test_oversized_index_keeps_the_same_results_without_retention(tmp_path, monkeypatch, counted):
    from cad_skill_core.mcp import inventory_query

    monkeypatch.setattr(inventory_query, "_MAX_SNAPSHOT_BYTES", 128)
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    path = _drawing(tmp_path / "model.dxf")
    assert _query(sb, path, limit=2) == _query(sb, path, limit=2)
    assert len(counted) == 2


def test_concurrent_pages_never_mix_workspaces_or_versions(tmp_path):
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    files = [_drawing(tmp_path / f"copy-{i}.dxf") for i in range(2)]
    expected = [_query(sb, path) for path in files]

    def page(i):
        path, cursor = files[i % 2], i % 4
        result = _query(sb, path, limit=1, cursor=cursor)
        assert result["sha256"] == expected[i % 2]["sha256"]
        assert result["entities"] == expected[i % 2]["entities"][cursor:cursor + 1]

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(page, range(12)))


@pytest.mark.parametrize("budget", [32 * 1024 * 1024, 1])
def test_candidate_extents_cover_arc_wrap_bulge_spline_and_insert(tmp_path, monkeypatch, budget):
    from cad_skill_core.mcp import inventory_query

    monkeypatch.setattr(inventory_query, "_MAX_SNAPSHOT_BYTES", budget)
    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    model.add_arc((0, 0), 10, 350, 10)
    model.add_lwpolyline([(20, 0, 1), (40, 0, 0)], format="xyb")
    doc.blocks.new("part").add_line((5, 0), (15, 0))
    model.add_blockref("part", (60, 0))
    model.add_line((100, 0), (120, 0))
    model.add_spline([(140, 0), (145, 3), (150, 0)])
    path = tmp_path / "shapes.dxf"
    doc.saveas(path)
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    _query(sb, path, limit=1)
    for x, y, expected in [(10, 0, ["ARC"]), (-10, 0, []), (30, -10, ["LWPOLYLINE"]),
                           (70, 0, ["INSERT"]), (110, 0, ["LINE"]), (145, 3, ["SPLINE"])]:
        result = _query(sb, path, region_box=[x-.5, y-.5, x+.5, y+.5], include_vertices=False)
        assert [e["type"] for e in result["entities"]] == expected
        if expected == ["LWPOLYLINE"]:
            assert result["entities"][0]["geometry"]["bounds"] == [20, -10, 40, 0]


def test_no_loss_for_reflected_ocs_or_unknown_bounds(tmp_path):
    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    model.add_arc((30, 0), 10, 350, 10, dxfattribs={"extrusion": (0, 0, -1)})
    ray = model.add_ray((0, 0), (1, 0))
    path = tmp_path / "unbounded.dxf"
    doc.saveas(path)
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    result = _query(sb, path, region_box=[-41, -1, -39, 1])
    assert [e["type"] for e in result["entities"]] == ["ARC", "RAY"]
    assert result["region_review"]["sample_handles"] == [ray.dxf.handle]
    assert "region_review" not in _query(sb, path, region_box=[-41, -1, -39, 1], entity_types=["ARC"])


@pytest.mark.parametrize("budget", [32 * 1024 * 1024, 1])
def test_rotated_scaled_insert_and_array_use_world_bounds_without_expanding_the_grid(tmp_path, monkeypatch, budget):
    from cad_skill_core.mcp import inventory_query

    monkeypatch.setattr(inventory_query, "_MAX_SNAPSHOT_BYTES", budget)
    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    doc.blocks.new("part", base_point=(1, 2)).add_line((6, 2), (16, 2))
    pair = doc.blocks.new("pair")
    pair.add_blockref("part", (0, 0))
    pair.add_blockref("part", (0, 4))
    model.add_blockref("pair", (60, 0), dxfattribs={"rotation": 90, "xscale": 2, "yscale": 3})
    grid = model.add_blockref("part", (0, 0), dxfattribs={"rotation": 90, "xscale": 2, "yscale": 3})
    grid.grid(size=(2, 3), spacing=(4, 30))
    path = tmp_path / "rotated.dxf"
    doc.saveas(path)
    original = path.read_bytes()
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    for x, y, expected in [(48, 30, 1), (60, 0, 0), (70, 0, 0), (-4, 90, 1), (0, 10, 1), (-12, 90, 0)]:
        result = _query(sb, path, region_box=[x, y, x, y])
        assert result["matched_entity_count"] == expected, (x, y, result)
        assert "region_review" not in result
    assert path.read_bytes() == original


def test_closing_bulge_and_reflected_and_tilted_ocs_are_filtered_in_world_space(tmp_path):
    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    model.add_lwpolyline([(20, 0, 0), (40, 0, 1)], format="xyb", close=True,
                         dxfattribs={"extrusion": (0, 0, -1)})
    model.add_circle((80, 0, 5), 4, dxfattribs={"extrusion": (0, 1, 0)})
    model.add_arc((100, 0), 10, 350, 10, dxfattribs={"extrusion": (0, 0, -1)})
    path = tmp_path / "ocs.dxf"
    doc.saveas(path)
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    for x, y, expected in [(-30, 10, ["LWPOLYLINE"]), (30, 10, []), (-80, 5, ["CIRCLE"]),
                           (-80, 0, []), (-110, 0, ["ARC"]), (-90, 0, [])]:
        result = _query(sb, path, region_box=[x-.1, y-.1, x+.1, y+.1], include_vertices=False)
        assert [e["type"] for e in result["entities"]] == expected
        if expected == ["LWPOLYLINE"]:
            assert result["entities"][0]["geometry"]["bounds"] == [-40, 0, -20, 10]
    assert _query(sb, path, limit=1)["entities"][0]["geometry"]["vertices"][1][-1] == 1


def test_region_returns_box_candidates_and_review_count_even_when_page_omits_them(tmp_path):
    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    model.add_line((0, 0), (10, 10))
    rays = [model.add_ray((0, i), (1, 0)) for i in range(12)]
    path = tmp_path / "uncertain.dxf"
    doc.saveas(path)
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    # The diagonal misses this window. Selection here is only a candidate pass.
    result = _query(sb, path, region_box=[0, 9, 1, 10], limit=1)
    assert result["matched_entity_count"] == 13 and result["next_cursor"] == 1
    assert result["entities"][0]["type"] == "LINE"
    assert result["region_review"]["count"] == 12
    assert result["region_review"]["sample_handles"] == [r.dxf.handle for r in rays[:10]]
    assert _query(sb, path, region_box=[0, 9, 1, 10], limit=1) == result
    assert "region_review" not in _query(sb, path, limit=1)
    empty = _query(sb, path, limit=1, cursor=14)
    assert empty["entities"] == [] and empty["matched_entity_count"] == 13 and empty["next_cursor"] is None


def test_concurrent_cold_pages_share_only_one_snapshot(tmp_path, counted):
    source = _drawing(tmp_path / "shared.dxf")
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        pages = list(pool.map(lambda i: _query(sb, source, limit=1, cursor=i), range(4)))
    assert len(counted) == 1
    assert len({p["entities"][0]["handle"] for p in pages}) == 4
    assert 0 < sb._inventory_snapshot.size_bytes <= 32 * 1024 * 1024


def test_cached_inventory_still_requires_root_and_tool_permission(tmp_path, counted):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = _drawing(tmp_path / "external.dxf")
    sb = MCPWorkspaceSandbox(workspace, read_only=True, allowed_read_roots=[tmp_path])
    _query(sb, source, limit=1)
    sb.allowed_read_roots = (workspace,)
    args = {"dxf_path": str(source), "limit": 1}
    denied = registry.call_mcp_tool(sb, "cad_inventory_dxf", args)
    assert denied["isError"] and "escapes" in denied["structuredContent"]["error"]
    sb.allowed_read_roots = (tmp_path,)
    sb.allowed_tools = frozenset()
    denied = registry.call_mcp_tool(sb, "cad_inventory_dxf", args)
    assert denied["isError"] and "allowlist" in denied["structuredContent"]["error"]
    assert len(counted) == 1


@pytest.mark.parametrize("budget", [32 * 1024 * 1024, 1])
def test_tangent_windows_survive_roundoff_and_insert_cancellation(tmp_path, monkeypatch, budget):
    from cad_skill_core.mcp import inventory_query

    monkeypatch.setattr(inventory_query, "_MAX_SNAPSHOT_BYTES", budget)
    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    model.add_arc((0, 0), 10, 0, 60)
    model.add_circle((.8, 0), .1)
    doc.blocks.new("offset").add_line((1e7, 0), (1e7 + 10, 0))
    model.add_blockref("offset", (0, -1e7), dxfattribs={"rotation": 90})
    path = tmp_path / "tangencies.dxf"
    doc.saveas(path)
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    for kind, x, y in [("ARC", 5, 8), ("CIRCLE", .7, 0), ("INSERT", 0, 1)]:
        opts = {"entity_types": [kind], "region_box": [x - 1, y, x, y + 1]}
        result = _query(sb, path, **opts)
        assert result["matched_entity_count"] == 1 and "region_review" not in result
        assert _query(sb, path, **opts) == result
        opts["region_box"][2] -= 1e-6
        assert _query(sb, path, **opts)["matched_entity_count"] == 0


def test_shallow_bulge_and_exact_endpoints_in_model_and_block(tmp_path):
    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    for owner in [model, doc.blocks.new("shallow")]:
        owner.add_lwpolyline([(0, 0, 1e-7), (1e6, 0, 0)], format="xyb")
        owner.add_lwpolyline([(0, 10, -.01), (1e6, 10, 0)], format="xyb")
    model.add_blockref("shallow", (0, 0))
    path = tmp_path / "shallow.dxf"
    doc.saveas(path)
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    # Signed sagitta is half the chord times bulge, even for near-flat arcs.
    for x, y in [(5e5, -.05), (1e6, 0), (5e5, 5010), (1e6, 10)]:
        result = _query(sb, path, region_box=[x, y, x, y], include_vertices=False)
        assert [e["type"] for e in result["entities"]] == ["LWPOLYLINE", "INSERT"]
        assert "region_review" not in result
    assert not _query(sb, path, region_box=[0, -.1, 1e6, -.051])["entities"]


def test_inline_text_height_is_not_clipped_to_the_base_height(tmp_path):
    doc = ezdxf.new("R2010")
    doc.layers.add("工程-A")
    model = doc.modelspace()
    rich = model.add_mtext(r"\H10x;H", dxfattribs={"insert": (0, 0), "char_height": 2.5, "layer": "工程-A"})
    model.add_mtext("PLAIN", dxfattribs={"insert": (200, 0), "layer": "工程-A"})
    path = tmp_path / "text.dxf"
    doc.saveas(path)
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    opts = {"region_box": [-100, -30, 100, -5], "layers": ["工程-a"]}
    result = _query(sb, path, **opts)
    assert [e["handle"] for e in result["entities"]] == [rich.dxf.handle]
    assert result["region_review"]["sample_handles"] == [rich.dxf.handle]
    assert _query(sb, path, **opts) == result


def test_major_bulge_extrema_in_tilted_plane(tmp_path):
    doc = ezdxf.new("R2010")
    # Radius 6.25, center (5, 3.75) in OCS. X is reversed, Y projects
    # with factor -0.8. Both horizontal extrema lie beyond the endpoints.
    doc.modelspace().add_lwpolyline([(0, 0, -2), (10, 0, 0)], format="xyb",
                                    dxfattribs={"extrusion": (0, .6, .8)})
    path = tmp_path / "tilt.dxf"
    doc.saveas(path)
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    for x, y in [(-11.25, -3), (1.25, -3), (-5, -8)]:
        result = _query(sb, path, region_box=[x, y, x, y], include_vertices=False)
        assert result["entities"][0]["geometry"]["bounds"] == [-11.25, -8, 1.25, 0]
    assert not _query(sb, path, region_box=[-5, -8.1, -5, -8.01])["entities"]


def test_nested_rotated_arrays_then_unit_change_and_missing_xref(tmp_path):
    doc = ezdxf.new("R2010", units=4)
    doc.blocks.new("detail").add_line((0, 0), (2, 1))
    inner = doc.blocks.new("multi")
    inner.add_blockref("detail", (2, 0)).grid(size=(2, 3), spacing=(10, 20))
    outer = doc.modelspace().add_blockref("multi", (100, 200),
                                          dxfattribs={"rotation": 90, "xscale": 2, "yscale": 3})
    outer.grid(size=(2, 2), spacing=(50, 100))
    path = tmp_path / "array.dxf"
    doc.saveas(path)
    sb = MCPWorkspaceSandbox(tmp_path, read_only=True)
    # Outer origin (50,300) + transformed inner corner (44,11) = (17,388).
    opts = {"region_box": [17, 388, 17, 388]}
    first = _query(sb, path, **opts)
    assert first["units"] == "mm" and first["matched_entity_count"] == 1
    assert "region_review" not in first and _query(sb, path, **opts) == first
    doc.units = 6
    doc.saveas(path)
    second = _query(sb, path, **opts)
    assert second["units"] == "m" and second["entities"] == first["entities"]
    doc.add_xref_def(filename="missing.dxf", name="external")
    inner.add_blockref("external", (0, 0))
    doc.saveas(path)
    unknown = _query(sb, path, region_box=[-100, -100, -99, -99])
    assert unknown["region_review"]["sample_handles"] == [outer.dxf.handle]
    assert sb._inventory_snapshot is None
