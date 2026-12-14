"""Exercise real no-replace publication on Windows without invoking any CAD process."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
from threading import Barrier

import ezdxf
from ezdxf import units, xref
import pytest

from cad_skill_core import pipeline
from cad_skill_core.autocad import executor
from cad_skill_core.inspection.xref_preview import create_xref_preview
from cad_skill_core.task import PipelineInputError, prepare_task
from tests.helpers import copy_example


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows file publication")


def _unavailable(code=5):
    return OSError(0, "hard link unavailable", None, code)


def _inputs(tmp_path):
    paths = prepare_task(copy_example("simple-flange", tmp_path))
    source = paths.work / "verified.md"
    source.write_text("泵站 Ø25 ±0.2", encoding="utf-8")
    return paths, source, paths.output / "工程图 𠀀.md"


def _deny_link(*args):
    raise _unavailable()


@pytest.mark.parametrize("code", [1, 5, 50])
def test_no_links_commits_complete_bytes_then_manifest(tmp_path, monkeypatch, code):
    paths, source, drawing = _inputs(tmp_path)
    marker = paths.output / "pipeline-owned.json"
    attempts = []

    def no_links(staged, target):
        attempts.append(Path(target))
        assert not marker.exists()
        if target == marker:
            assert drawing.read_bytes() == source.read_bytes()
        raise _unavailable(code)

    monkeypatch.setattr(os, "link", no_links)
    pipeline._publish_file(source, drawing, paths)
    assert attempts == [drawing, marker]
    assert set(paths.output.iterdir()) == {drawing, marker}
    manifest = json.loads(marker.read_text(encoding="utf-8"))
    assert manifest["commit_marker"] is True
    record, = manifest["artifacts"]
    assert record["path"] == "output/" + drawing.name
    assert record["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert record["size"] == drawing.stat().st_size


@pytest.mark.parametrize("code", [17, 32, 112])
def test_other_link_failures_are_not_retried(tmp_path, monkeypatch, code):
    paths, source, drawing = _inputs(tmp_path)

    def fail(*args):
        raise _unavailable(code)

    monkeypatch.setattr(os, "link", fail)
    with pytest.raises(PipelineInputError, match="could not atomically publish"):
        pipeline._publish_file(source, drawing, paths)
    assert not list(paths.output.iterdir())


@pytest.mark.parametrize("entry", ["pipeline", "executor"])
def test_competitor_wins_at_windows_rename(tmp_path, monkeypatch, entry):
    paths, source, drawing = _inputs(tmp_path)
    original = executor._rename_windows_handle

    def race(handle, target):
        with target.open("xb") as out:
            out.write(b"competing drawing")
        return original(handle, target)

    monkeypatch.setattr(os, "link", _deny_link)
    monkeypatch.setattr(executor, "_rename_windows_handle", race)
    if entry == "pipeline":
        with pytest.raises(PipelineInputError, match="competitor"):
            pipeline._publish_file(source, drawing, paths)
    else:
        parent = executor._capture_directory_identity(paths.output)
        with pytest.raises(FileExistsError):
            executor._publish_atomic(source, drawing, parent)
    assert list(paths.output.iterdir()) == [drawing]
    assert drawing.read_bytes() == b"competing drawing"


@pytest.mark.parametrize("entry", ["pipeline", "executor"])
@pytest.mark.parametrize("mode", ["replace", "rewrite"])
def test_untrusted_partial_stays_unpublished_and_untouched(tmp_path, monkeypatch, entry, mode):
    paths, source, drawing = _inputs(tmp_path)
    other = b"#" * source.stat().st_size
    replaced = []

    def swap_partial(staged, target):
        staged = Path(staged)
        old = staged.stat()
        if mode == "replace":
            staged.rename(paths.work / "displaced.md")
        staged.write_bytes(other)
        os.utime(staged, ns=(old.st_atime_ns, old.st_mtime_ns))
        replaced.append(staged)
        raise _unavailable()

    monkeypatch.setattr(os, "link", swap_partial)
    if entry == "pipeline":
        with pytest.raises(PipelineInputError, match="changed"):
            pipeline._publish_file(source, drawing, paths)
    else:
        parent = executor._capture_directory_identity(paths.output)
        with pytest.raises(OSError, match="changed"):
            executor._publish_atomic(source, drawing, parent)
    assert list(paths.output.iterdir()) == replaced
    assert replaced[0].read_bytes() == other


def test_failed_manifest_rolls_back_only_our_own_output(tmp_path, monkeypatch):
    paths, source, drawing = _inputs(tmp_path)
    marker = paths.output / "pipeline-owned.json"

    def race(staged, target):
        if target == marker:
            assert drawing.read_bytes() == source.read_bytes()
            marker.write_bytes(b"unrelated")
        raise _unavailable()

    monkeypatch.setattr(os, "link", race)
    with pytest.raises(PipelineInputError, match="competitor"):
        pipeline._publish_file(source, drawing, paths)
    assert list(paths.output.iterdir()) == [marker]
    assert marker.read_bytes() == b"unrelated"


@pytest.mark.parametrize("entry", ["pipeline", "executor"])
def test_reused_temp_name_survives_successful_move(tmp_path, monkeypatch, entry):
    paths, source, drawing = _inputs(tmp_path)
    original = executor._rename_windows_handle
    reused = []

    def move(handle, target):
        temporary, = paths.output.glob("*.partial")
        original(handle, target)
        with temporary.open("xb") as other:
            other.write(b"another task")
        reused.append(temporary)

    monkeypatch.setattr(os, "link", _deny_link)
    monkeypatch.setattr(executor, "_rename_windows_handle", move)
    if entry == "pipeline":
        artifact = pipeline._snapshot_artifact(source, "markdown", drawing.name)
        record = pipeline._publish_validated_artifact(paths, artifact, drawing)
    else:
        parent = executor._capture_directory_identity(paths.output)
        record = executor._publish_atomic(source, drawing, parent)
    assert record.identity == executor._capture_file_identity(drawing)
    assert record.sha256 == hashlib.sha256(source.read_bytes()).hexdigest()
    assert drawing.read_bytes() == source.read_bytes()
    assert reused[0].read_bytes() == b"another task"


def test_concurrent_writers_publish_one_whole_file(tmp_path, monkeypatch):
    output = tmp_path / "图纸"
    output.mkdir()
    drawing = output / "联合校核.pdf"
    parent = executor._capture_directory_identity(output)
    barrier = Barrier(4)

    def collide(*args):
        barrier.wait(timeout=20)
        raise _unavailable()

    def publish(i):
        source = tmp_path / f"{i}.pdf"
        source.write_bytes(bytes([i]) * (65536 + i))
        try:
            executor._publish_atomic(source, drawing, parent)
        except FileExistsError:
            return None
        return source.read_bytes()

    monkeypatch.setattr(os, "link", collide)
    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(publish, range(4)))
    assert results.count(None) == 3
    assert drawing.read_bytes() in results
    assert list(output.iterdir()) == [drawing]


def test_xref_preview_without_link_support_keeps_both_sources(tmp_path, monkeypatch):
    host, pump, output = (tmp_path / name for name in ("总图.dxf", "泵.dxf", "预览.dxf"))
    ref = ezdxf.new("R2013", units=units.MM)
    ref.modelspace().add_circle((0, 0), 8)
    ref.saveas(pump)
    plan = ezdxf.new("R2013", units=units.MM)
    xref.attach(plan, block_name="Pump", filename=pump.name, insert=(10, 20))
    plan.saveas(host)
    originals = host.read_bytes(), pump.read_bytes()
    monkeypatch.setattr(os, "link", _deny_link)
    assert create_xref_preview(host, "Pump", pump, output)["status"] == "rendered"
    assert not ezdxf.readfile(output).blocks.get("Pump").block.is_xref
    before = output.read_bytes()
    with pytest.raises(FileExistsError):
        create_xref_preview(host, "Pump", pump, output)
    assert output.read_bytes() == before
    assert (host.read_bytes(), pump.read_bytes()) == originals


@pytest.mark.parametrize("mode", ["owned", "rewritten", "replaced", "busy"])
def test_executor_rollback_checks_open_file_before_deletion(tmp_path, monkeypatch, mode):
    paths, source, drawing = _inputs(tmp_path)
    monkeypatch.setattr(os, "link", _deny_link)
    parent = executor._capture_directory_identity(paths.output)
    record = executor._publish_atomic(source, drawing, parent)
    if mode == "busy":
        with drawing.open("rb") as reader:
            assert executor._rollback_published((record,)) == (drawing,)
            assert reader.read() == source.read_bytes()
    if mode in {"owned", "busy"}:
        assert executor._rollback_published((record,)) == ()
        assert not drawing.exists()
        assert source.is_file()
        return

    old = drawing.stat()
    if mode == "replaced":
        drawing.rename(paths.work / "displaced.md")
        drawing.write_bytes(source.read_bytes())
    else:
        drawing.write_bytes(b"?" * old.st_size)
    os.utime(drawing, ns=(old.st_atime_ns, old.st_mtime_ns))
    before = drawing.read_bytes()
    assert executor._rollback_published((record,)) == ()
    assert drawing.read_bytes() == before


@pytest.mark.parametrize("entry", ["pipeline", "executor"])
def test_post_move_competitor_survives_revalidation(tmp_path, monkeypatch, entry):
    paths, source, drawing = _inputs(tmp_path)
    monkeypatch.setattr(os, "link", _deny_link)
    module = pipeline if entry == "pipeline" else executor
    capture = module._capture_file_identity

    def replace_after_move(path):
        if path == drawing:
            drawing.rename(paths.work / "displaced.md")
            drawing.write_bytes(b"other task")
        return capture(path)

    monkeypatch.setattr(module, "_capture_file_identity", replace_after_move)
    if entry == "pipeline":
        with pytest.raises(PipelineInputError, match="identity"):
            pipeline._publish_file(source, drawing, paths)
    else:
        parent = executor._capture_directory_identity(paths.output)
        with pytest.raises(executor.AutoCADExecutionError, match="identity"):
            executor._publish_atomic(source, drawing, parent)
    assert list(paths.output.iterdir()) == [drawing]
    assert drawing.read_bytes() == b"other task"


def test_executor_rejects_same_size_rewrite_after_publication(tmp_path, monkeypatch):
    paths, source, drawing = _inputs(tmp_path)
    monkeypatch.setattr(os, "link", _deny_link)
    parent = executor._capture_directory_identity(paths.output)
    capture = executor._capture_file_identity
    different = b"!" * source.stat().st_size

    def edit_after_move(path):
        if path == drawing:
            old = path.stat()
            path.write_bytes(different)
            os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
        return capture(path)

    monkeypatch.setattr(executor, "_capture_file_identity", edit_after_move)
    with pytest.raises(executor.AutoCADExecutionError, match="content"):
        executor._publish_atomic(source, drawing, parent)
    assert drawing.read_bytes() == different
    assert list(paths.output.iterdir()) == [drawing]


def test_executor_preserves_replaced_staging_name_after_success(tmp_path, monkeypatch):
    paths, source, drawing = _inputs(tmp_path)
    parent = executor._capture_directory_identity(paths.output)
    publish = executor._publish_staged_file
    reused = []

    def reuse(staged, candidate):
        # A third party acquires the old name after publication. Exercise
        # cleanup for a remaining name even on a drive without hard links.
        remaining = publish(staged, candidate)
        if remaining is not None:
            assert remaining.samefile(candidate.path)
            remaining.unlink()
        with staged.open("xb") as out:
            out.write(b"unrelated partial")
        reused.append(staged)
        return staged

    monkeypatch.setattr(executor, "_publish_staged_file", reuse)
    executor._publish_atomic(source, drawing, parent)
    assert drawing.read_bytes() == source.read_bytes()
    assert reused[0].read_bytes() == b"unrelated partial"
