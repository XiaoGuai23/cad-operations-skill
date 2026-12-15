"""A referenced drawing is checked and hashed from a single bounded read."""

from hashlib import sha256
import json
import os
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.dxf_safety import DXFBombError
from cad_skill_core.path_guard import MCPSandboxError
from cad_skill_core.rendering import vector_scene as scene
from cad_skill_core.revision.dwg_ecosystem import _lookup_xref_from_resolved_host, resolve_safe_xref_dxf_path


@pytest.mark.parametrize("fmt", ["asc", "bin"])
def test_hot_xref_reads_once_and_revalidates_even_same_size_edits(tmp_path, monkeypatch, fmt):
    host, child = tmp_path / "host.dxf", tmp_path / "child.dxf"
    doc = ezdxf.new("R2013")
    doc.saveas(host)
    doc.modelspace().add_text("DUCT 125", height=4)
    doc.saveas(child, fmt=fmt)
    host_key = sha256(host.read_bytes()).hexdigest()
    original = child.read_bytes()
    modified = original.replace(b"DUCT 125", b"DUCT 150")
    assert original != modified and len(original) == len(modified)
    stamp = child.stat()
    cache = scene.SceneCache()
    cache.set_host_xref_specs(host_key, (child.name,))
    log, reads = [], []
    real_open = Path.open

    def observe(path, mode="r", *args, **kwargs):
        if path == child and mode.startswith("r"):
            reads.append(mode)
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", observe)
    for data in (original, original, modified):
        if data is modified:
            child.write_bytes(modified)
            os.utime(child, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        key = sha256(data).hexdigest()
        cache.set_host_xref_specs(key, ())
        reads.clear()
        pairs = scene._resolve_transitive_xref_digests_from_cache(
            host.resolve(), host_key, cache, (tmp_path,), log.append, _lookup_xref_from_resolved_host,
        )
        assert pairs == [(scene._xref_chain_key("", child.name, child), key)]
        assert reads == ["rb"]
    assert log == [child] * 3


def test_xref_hot_lookup_never_reuses_a_validated_name_for_invalid_content(tmp_path, monkeypatch):
    path = tmp_path / "reference.dxf"
    path.write_bytes(b"0\nSECTION\n2\nENTITIES\n0\nLINE\n10\n1.0\n0\nENDSEC\n0\nEOF\n")
    expected = sha256(path.read_bytes()).hexdigest()
    assert scene._checked_xref_snapshot(path) == (expected, path.read_bytes())
    path.write_bytes(path.read_bytes().replace(b"1.0", b"1e9"))
    with pytest.raises(DXFBombError):
        scene._checked_xref_snapshot(path)
    monkeypatch.setattr("cad_skill_core.dxf_safety.DEFAULT_MAX_INPUT_BYTES", 12)
    with pytest.raises(MCPSandboxError, match="exceeds"):
        scene._checked_xref_snapshot(path)


@pytest.mark.parametrize("fmt", ["asc", "bin"])
def test_xref_limit_on_the_same_snapshot_without_a_scene_cache(tmp_path, fmt):
    doc = ezdxf.new("R2013")
    host, child = tmp_path / "host.dxf", tmp_path / "detail.dxf"
    for i in range(80):
        doc.modelspace().add_circle((i, 0), 0.25)
    doc.saveas(child, fmt=fmt)
    source = ezdxf.new("R2013")
    source.add_xref_def(filename=child.name, name="DETAIL")
    source.modelspace().add_blockref("DETAIL", (0, 0))
    source.saveas(host)
    with pytest.raises(DXFBombError, match="detail.dxf"):
        scene.extract_dxf_vector_scene(host, use_cache=False, max_xref_entities=30)


def test_xref_validator_can_still_refuse_before_reading(tmp_path):
    def refuse(path):
        raise MCPSandboxError("outside scope")

    with pytest.raises(MCPSandboxError, match="outside scope"):
        scene._checked_xref_snapshot(tmp_path / "inaccessible.dxf", refuse)


def test_content_checks_are_bounded_and_cleared_with_the_scene(tmp_path, monkeypatch):
    from cad_skill_core import dxf_safety

    cache = scene.SceneCache(maxsize=1)
    child = tmp_path / "part.dxf"
    checked, allowed = [], []
    inspect = dxf_safety.inspect_xref_bytes

    def scan(path, data, **limits):
        checked.append(data)
        inspect(path, data, **limits)

    monkeypatch.setattr(dxf_safety, "inspect_xref_bytes", scan)
    original = b"0\nSECTION\n2\nENTITIES\n0\nLINE\n10\n1.0\n0\nENDSEC\n0\nEOF\n"
    revised = original.replace(b"1.0", b"2.0")
    for data in (original, original, revised, original):
        child.write_bytes(data)
        scene._checked_xref_snapshot(child, allowed.append, cache)
    assert checked == [original, revised, original]
    assert allowed == [child] * 4
    cache.clear()
    scene._checked_xref_snapshot(child, allowed.append, cache)
    assert len(checked) == 4
    child.write_bytes(original.replace(b"1.0", b"9e9"))
    for _ in range(2):
        with pytest.raises(DXFBombError):
            scene._checked_xref_snapshot(child, allowed.append, cache)
    assert len(checked) == 6 and len(allowed) == 7


def test_xref_resolution_follows_the_current_target_and_authorized_roots(tmp_path):
    inside = tmp_path / "host"
    inside.mkdir()
    host, child = inside / "host.dxf", inside / "child.dxf"
    other = tmp_path / "other"
    other.mkdir()
    external = other / "child.dxf"
    for path in (host, child, external):
        path.write_bytes(b"0\nEOF\n")
    assert resolve_safe_xref_dxf_path("child.dxf", host) == child
    child.rename(inside / "retired.dxf")
    assert resolve_safe_xref_dxf_path("../other/child.dxf", host) is None
    assert resolve_safe_xref_dxf_path("../other/child.dxf", host, (other,)) == external


@pytest.mark.parametrize("kind", ["symlink", "junction"] if os.name == "nt" else ["symlink"])
def test_xref_link_must_resolve_within_an_authorized_root(tmp_path, kind):
    inside, other = tmp_path / "host", tmp_path / "other"
    inside.mkdir()
    other.mkdir()
    host, external = inside / "host.dxf", other / "child.dxf"
    for path in (host, external):
        path.write_bytes(b"0\nEOF\n")
    if kind == "junction":
        import _winapi

        _winapi.CreateJunction(str(other), str(inside / "external"))
        relative = "external/child.dxf"
    else:
        relative = "child.dxf"
        try:
            (inside / relative).symlink_to(external)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
            pytest.skip("Windows file symlink privilege unavailable (WinError 1314)")
    assert (inside / relative).samefile(external)
    for roots, target in [((), None), ((other,), external)]:
        assert resolve_safe_xref_dxf_path(relative, host, roots) == target
        assert _lookup_xref_from_resolved_host(relative, host.resolve(), roots) == target


def test_regular_looking_windows_reparse_point_uses_full_resolver(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cad_skill_core.revision import dwg_ecosystem

    child = tmp_path / "child.dxf"
    child.write_bytes(b"0\nEOF\n")
    stat = child.lstat()
    real_lstat = Path.lstat

    def lstat(path):
        if path == child:
            return SimpleNamespace(st_mode=stat.st_mode, st_file_attributes=0x400)
        return real_lstat(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(dwg_ecosystem, "resolve_safe_xref_dxf_path", lambda *args: None)
    assert _lookup_xref_from_resolved_host(child.name, tmp_path / "host.dxf", ()) is None


def _make_pair(folder, version="R2013"):
    host, child = folder / "host.dxf", folder / "child.dxf"
    doc = ezdxf.new(version)
    doc.modelspace().add_text(r"\U+7BA1\U+5F84 \U+230012", height=4)
    doc.modelspace().add_circle((1, 2), 5)
    doc.saveas(child)
    master = ezdxf.new("R2013")
    master.add_xref_def(filename=child.name, name="XR_CHILD")
    master.modelspace().add_blockref("XR_CHILD", (0, 0))
    master.saveas(host)
    return host, child


@pytest.mark.parametrize("encoding", ["object", "columnar"])
def test_copy_of_entire_bundle_does_not_keep_original_mount_paths(tmp_path, encoding):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    original, part = _make_pair(first)
    host, child = second / original.name, second / part.name
    host.write_bytes(original.read_bytes())
    child.write_bytes(part.read_bytes())
    cache = scene.SceneCache()
    for path in (original, host, original):
        result = scene.extract_dxf_vector_scene(path, scene_cache=cache, encoding=encoding)
        raw = scene.try_get_cached_dxf_vector_scene_json(path, scene_cache=cache, encoding=encoding)
        for value in (result, json.loads(raw)):
            mount = value["ecosystem"]["xref_inserts"][0]
            assert mount["resolved_dxf_path"] == str(path.parent / part.name)


def test_replacement_during_render_cannot_cache_old_geometry_as_new(tmp_path, monkeypatch):
    host, child = _make_pair(tmp_path)
    cache = scene.SceneCache()
    transform = scene._transform_xref_primitive
    replaced = False

    def replace_after_read(*args, **kwargs):
        nonlocal replaced
        if not replaced:
            replacement = ezdxf.new("R2013")
            replacement.modelspace().add_circle((14, 9), 22)
            replacement.saveas(child)
            replaced = True
        return transform(*args, **kwargs)

    monkeypatch.setattr(scene, "_transform_xref_primitive", replace_after_read)
    scene.extract_dxf_vector_scene(host, scene_cache=cache)
    assert replaced
    refreshed = scene.extract_dxf_vector_scene(host, scene_cache=cache)
    assert [p["d"] for p in refreshed["primitives"] if p["k"] == "circle"] == [[14, 9, 22]]


@pytest.mark.parametrize("fmt", ["asc", "bin"])
@pytest.mark.parametrize("version, expected", [("R12", "管径 ⌀12"), ("R2013", r"\U+7BA1\U+5F84 \U+230012")])
def test_xref_labels_follow_the_host_escape_rules(tmp_path, version, expected, fmt):
    host, child = _make_pair(tmp_path, version)
    if fmt == "bin":
        ezdxf.readfile(child).saveas(child, fmt=fmt)
    raw = child.read_bytes()
    result = scene.extract_dxf_vector_scene(host, scene_cache=scene.SceneCache())
    assert [p["t"] for p in result["primitives"] if p["k"] == "text"] == [expected]
    assert child.read_bytes() == raw


@pytest.mark.parametrize("use_cache", [False, True])
@pytest.mark.parametrize("uppercase", [False, True])
def test_scene_checks_external_digest_even_after_same_size_host_edit(tmp_path, use_cache, uppercase):
    host = tmp_path / "duct.dxf"
    doc = ezdxf.new("R2013")
    doc.modelspace().add_text("DUCT 125", height=4)
    doc.saveas(host)
    original = host.read_bytes()
    key = sha256(original).hexdigest()
    cache = scene.SceneCache()
    opts = {"scene_cache": cache, "use_cache": use_cache}
    supplied = key.upper() if uppercase else key
    assert scene.extract_dxf_vector_scene(host, sha256=supplied, **opts)["sha256"] == key
    assert scene.extract_dxf_vector_scene(host, sha256=key, **opts)["sha256"] == key
    stamp = host.stat()
    host.write_bytes(original.replace(b"DUCT 125", b"DUCT 150"))
    os.utime(host, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert scene.try_get_cached_dxf_vector_scene_json(host, sha256=key, scene_cache=cache) is None
    with pytest.raises(ValueError, match="DXF changed"):
        scene.extract_dxf_vector_scene(host, sha256=key, **opts)
    current = scene.extract_dxf_vector_scene(host, **opts)
    assert [p["t"] for p in current["primitives"] if p["k"] == "text"] == ["DUCT 150"]
    assert current["sha256"] == sha256(host.read_bytes()).hexdigest()


def test_xref_warm_lookup_uses_actual_case_of_mounted_file(tmp_path):
    host, child = _make_pair(tmp_path)
    mixed = child.with_name("Child.dxf")
    if not mixed.exists() or not mixed.samefile(child):
        pytest.skip("Requires a case-insensitive directory")
    master = ezdxf.readfile(host)
    master.blocks.get("XR_CHILD").block.dxf.xref_path = mixed.name
    master.saveas(host)
    cache = scene.SceneCache()
    cold = scene.extract_dxf_vector_scene(host, scene_cache=cache)
    hit = scene.try_get_cached_dxf_vector_scene_json(host, scene_cache=cache)
    assert hit is not None
    mount = json.loads(hit)["ecosystem"]["xref_inserts"][0]
    assert mount["resolved_dxf_path"] == str(child.resolve())
    assert mount == cold["ecosystem"]["xref_inserts"][0]


@pytest.mark.parametrize("encoding", ["object", "columnar"])
def test_equal_xref_stems_keep_colors_and_nonplot_flags_separate(tmp_path, encoding):
    host = tmp_path / "site.dxf"
    master = ezdxf.new("R2013")
    for name, color, plot in (("A", 1, 1), ("B", 3, 0)):
        part = tmp_path / name / "detail.dxf"
        part.parent.mkdir()
        doc = ezdxf.new("R2013")
        doc.layers.add("WALL", color=color).dxf.plot = plot
        doc.modelspace().add_line((0, 1), (10, 1), dxfattribs={"layer": "WALL"})
        doc.saveas(part)
        master.add_xref_def(filename=f"{name}/detail.dxf", name=name)
    for i, name in enumerate(("A", "B", "A")):
        master.modelspace().add_blockref(name, (20 * i, 0))
    master.saveas(host)
    cache = scene.SceneCache()
    result = scene.extract_dxf_vector_scene(host, scene_cache=cache, encoding=encoding)
    hit = scene.try_get_cached_dxf_vector_scene_json(host, scene_cache=cache, encoding=encoding)
    for value in (result, json.loads(hit)):
        if encoding == "columnar":
            value = scene.unpack_columnar_vector_scene(value)
        layers = {x["name"]: x for x in value["layers"]}
        names = [p["l"] for p in value["primitives"] if p["k"] == "seg"]
        assert len(names) == 3 and names[0] == names[2] == "XREF|detail|WALL"
        assert names[0] != names[1]
        assert [(layers[n]["aci"], layers[n]["plottable"]) for n in names] == [(1, True), (3, False), (1, True)]
    plotted = scene.extract_dxf_vector_scene(host, scene_cache=cache, plot_only=True)
    assert [p["l"] for p in plotted["primitives"] if p["k"] == "seg"] == ["XREF|detail|WALL"] * 2
