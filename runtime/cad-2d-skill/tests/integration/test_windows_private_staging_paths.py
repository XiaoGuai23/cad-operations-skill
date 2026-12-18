"""Windows path spelling is private to a validated staging directory."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest

from cad_skill_core import pipeline
from cad_skill_core.task import PipelineInputError, prepare_task


@pytest.mark.parametrize(("ordinary", "expected"), [
    (r"D:\cad\work", r"\\?\D:\cad\work"),
    (r"\\host\share\work", r"\\?\UNC\host\share\work"),
    (r"\\?\UNC\host\share\work", r"\\?\UNC\host\share\work"),
    (r"\\?\D:\cad\work", r"\\?\D:\cad\work"),
])
def test_extended_path_spelling_is_local_or_unc_without_network_access(ordinary, expected):
    assert pipeline._windows_extended_name(PureWindowsPath(ordinary)) == expected


@pytest.mark.parametrize("name", [r"work\iterations", r"D:work", r"D:\cad\..\outside", r"\\.\C:\cad"])
def test_no_conversion_of_relative_parent_or_device_paths(name):
    with pytest.raises(PipelineInputError):
        pipeline._windows_extended_name(PureWindowsPath(name))


def _task_root(base, units):
    # Make the task root deterministic in UTF-16 even on a non-ASCII user profile.
    base = base.resolve()
    n = units - len(str(base).encode("utf-16-le")) // 2 - 1
    if n < 1:
        pytest.skip("The temporary base already exceeds the path length under test")
    root = base / ("长" * n)
    root.mkdir()
    return root


def _spec_bytes():
    return json.dumps({
        "schema_version": "1.0",
        "project": {"name": "Path check", "drawing_number": "PATH-1", "drawing_type": "part"},
        "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
        "sheet": {"size": "A3", "orientation": "landscape", "scale": "1:1", "title_block_language": "en"},
        "requirements": {"views": ["front"], "technical_notes": [], "material": None},
        "geometry": {
            "parameters": {},
            "entities": [{"kind": "polyline", "layer": "OUTLINE", "source_id": "s", "closed": True,
                          "vertices": [(0, 0), (80, 0), (80, 42), (0, 42)]}],
            "view_entity_indices": {"front": [0]},
        },
        "dimensions": [{"kind": "linear", "value": 80, "source_id": "s", "owner_view": "front",
                        "orientation": "horizontal", "target_entity_index": 0, "origin": "derived"}],
        "provenance": [{"id": "s", "file": "example", "locator": "fixture", "confidence": 1}],
    }).encode("utf-8")


@pytest.mark.skipif(os.name != "nt", reason="Win32 path limit")
@pytest.mark.parametrize("units", [184, 190, 206])
def test_long_work_tree_publishes_ordinary_paths_and_preserves_inputs(tmp_path, units):
    root = _task_root(tmp_path, units)
    paths = prepare_task(root)
    source = paths.work / "drawing-spec.json"
    original = _spec_bytes()
    source.write_bytes(original)
    result = pipeline.run_task(root, pipeline.PipelineOptions(run_autocad=False))
    assert result.status == "partial", result.audit_path.read_text(encoding="utf-8")
    assert result.task_dir == root and result.audit_path == paths.output / "audit.json"
    assert {p.name for p in result.outputs} == {"drawing.dxf", "drawing.svg", "drawing.png", "audit.json", "audit-report.md"}
    assert all(p.parent == paths.output and p.stat().st_size > 0 for p in result.outputs)
    audit = json.loads(result.audit_path.read_bytes())
    record = audit["provenance"]["source_fragments"]
    assert record.startswith("work/extracted/source-fragments-")
    src = pipeline._private_work_dir(paths, paths.extracted) / Path(record).name
    assert hashlib.sha256(src.read_bytes()).hexdigest() == audit["provenance"]["source_fragments_sha256"]
    manifest = json.loads((paths.output / "pipeline-owned.json").read_bytes())
    assert any(a["path"] == record for a in manifest["artifacts"])
    assert all("?" not in a["path"] and not Path(a["path"]).is_absolute() for a in manifest["artifacts"])
    assert not list(paths.iterations.iterdir())
    if units == 206:
        saved = {p: p.read_bytes() for p in result.outputs}
        again = pipeline.run_task(root, pipeline.PipelineOptions(run_autocad=False))
        assert again.status == "partial" and set(again.outputs).isdisjoint(saved)
        assert all(p.read_bytes() == data for p, data in saved.items())
    assert source.read_bytes() == original


@pytest.mark.skipif(os.name != "nt", reason="Win32 path limit")
def test_work_tree_reparse_and_public_directories_never_get_extended_names(tmp_path, monkeypatch):
    paths = prepare_task(_task_root(tmp_path, 206))
    staged = pipeline._private_work_dir(paths, paths.iterations) / ".run-abcdefgh" / "iterations" / "01" / "drawing.dxf"
    assert pipeline._sanitize_text(str(staged), paths) == "work/iterations/01/drawing.dxf"
    with pytest.raises(PipelineInputError):
        pipeline._private_work_dir(paths, paths.output)

    original = Path.lstat

    def reparse(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        if self == paths.iterations:
            return SimpleNamespace(st_mode=result.st_mode, st_file_attributes=0x400)
        return result

    monkeypatch.setattr(Path, "lstat", reparse)
    with pytest.raises(PipelineInputError, match="reparse"):
        pipeline._private_work_dir(paths, paths.iterations)
