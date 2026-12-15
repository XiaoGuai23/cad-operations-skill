"""Replay and preview must stay bound to their actual inputs and outputs."""
from __future__ import annotations

import io
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import ezdxf
import pytest

from cad_skill_core.cad_drivers import live_draw, live_session
from cad_skill_core.process.journal import infer_journal_from_dxf


@pytest.fixture
def annotated(tmp_path):
    path = tmp_path / "底板.dxf"
    doc = ezdxf.new("R2018")
    doc.layers.add("OUTLINE", color=7, lineweight=70)
    doc.layers.add("文字", color=3, lineweight=35)
    msp = doc.modelspace()
    msp.add_line((0, 0), (40, 0), dxfattribs={"layer": "OUTLINE"})
    msp.add_mtext(
        r"孔径 ⌀20 ±0.1\P角度 30°  Φ  Ø  {\H0.7x;\S+0.2^ -0.1;}",
        dxfattribs={"layer": "文字", "char_height": 3.5, "width": 65, "attachment_point": 5},
    ).set_location((20, 20), rotation=30)
    doc.saveas(path)
    return path, infer_journal_from_dxf(path)


@pytest.mark.parametrize("kwargs", [
    {"target": "active"}, {"mode": "other"}, {"driver_preference": "bad"},
    {"timeout_s": float("nan")}, {"timeout_s": 0},
])
def test_replay_rejects_invalid_transport_options_before_writing(annotated, tmp_path, kwargs):
    src, journal = annotated
    output = tmp_path / "replay"
    with pytest.raises(ValueError):
        live_draw.live_draw_journal(
            src, journal, output, live_dxf_path=tmp_path / "watched.dxf",
            **{"mode": "script_only", **kwargs},
        )
    assert not (output / "live_draw.ps1").exists()
    assert not (tmp_path / "watched.dxf").exists()


def test_handleless_r12_preserves_handles_and_symbols_in_intermediate_frames(tmp_path):
    from cad_skill_core.dxf_safety import read_dxf_private

    src = tmp_path / "旧版.dxf"
    live = tmp_path / "progress.dxf"
    doc = ezdxf.new("R12")
    doc.header["$HANDLING"] = 0
    doc.encoding = "gbk"
    doc.header["$DWGCODEPAGE"] = "ANSI_936"
    doc.layers.add("A")
    doc.layers.add("B")
    doc.layers.add("C")
    for i, layer in enumerate(("C", "B", "A", "C", "B", "A")):
        doc.modelspace().add_text(
            rf"{layer} 孔 \U+230012 \U+00D8 \U+2205", height=3, dxfattribs={"layer": layer, "insert": (10, 10 * i)}
        )
    doc.saveas(src)
    original = src.read_bytes()
    journal = infer_journal_from_dxf(src)
    assert len(journal["stages"]) == 3
    frames = []

    def inspect(n, total, title):
        current = read_dxf_private(live)
        frames.append((current.dxfversion, {e.dxf.handle: e.dxf.text for e in current.modelspace()}))

    result = live_draw.live_draw_journal(
        src, journal, tmp_path, mode="watched_dxf", live_dxf_path=live, pace_ms=0, on_stage=inspect,
    )
    assert result["status"] == "completed"
    assert len(frames) == 3
    expected = {}
    labels = {e.dxf.handle: f"{e.dxf.layer} 孔 ⌀12 Ø ∅" for e in read_dxf_private(src).modelspace()}
    for stage, (version, actual) in zip(journal["stages"], frames):
        expected.update({handle: labels[handle] for handle in stage["handles"]})
        assert version == "AC1009"
        assert actual == expected
    assert src.read_bytes() == live.read_bytes() == original


def test_partial_frame_never_removes_entities_from_shared_readonly_doc(annotated, tmp_path):
    from cad_skill_core.dxf_safety import read_dxf_readonly_cached, readonly_dxf_parse_scope
    from cad_skill_core.process.snapshots import write_partial_dxf

    src, journal = annotated
    with readonly_dxf_parse_scope():
        shared = read_dxf_readonly_cached(src)
        original = [e.dxf.handle for e in shared.modelspace()]
        partial = write_partial_dxf(src, journal, 0, tmp_path / "partial.dxf")
        assert partial["removed"] > 0
        assert [e.dxf.handle for e in shared.modelspace()] == original
        assert Path(shared.filename) == src
        assert read_dxf_readonly_cached(src) is shared


def test_partial_frame_requires_its_previous_digest_before_replacing_a_file(annotated, tmp_path):
    from cad_skill_core.process.snapshots import write_partial_dxf

    src, journal = annotated
    dest = tmp_path / "preview.dxf"
    first = write_partial_dxf(src, journal, 0, dest)
    before = dest.read_bytes()
    with pytest.raises(ValueError, match="already exists"):
        write_partial_dxf(src, journal, 1, dest)
    assert dest.read_bytes() == before
    write_partial_dxf(src, journal, 1, dest, previous_sha256=first["sha256"])
    assert dest.read_bytes() == src.read_bytes()


@pytest.mark.parametrize("occupied", ["dxf", "png", "directory"])
def test_snapshot_preserves_prior_output_and_uses_a_distinct_name(annotated, tmp_path, occupied, monkeypatch):
    from cad_skill_core.process.snapshots import render_stage_snapshot
    from cad_skill_core.revision import preview

    src, journal = annotated
    out = tmp_path / "frames"
    out.mkdir()
    existing = (out / "stage_01_preview" / "notes.txt" if occupied == "directory"
                else out / ("stage_01." + occupied))
    existing.parent.mkdir(exist_ok=True)
    existing.write_bytes(b"earlier-output")

    def stub(source, destination, *, font_map):
        dest = Path(destination)
        dest.mkdir()
        (dest / "image.png").write_bytes(b"new-image")
        return {"images": ["image.png"]}

    monkeypatch.setattr(preview, "preview_file", stub)
    result = render_stage_snapshot(src, journal, 0, out)
    assert existing.read_bytes() == b"earlier-output"
    assert Path(result["png_path"]).read_bytes() == b"new-image"
    assert Path(result["partial_dxf_path"]).stem == Path(result["png_path"]).stem
    assert Path(result["png_path"]).stem != "stage_01"


def test_snapshot_refuses_to_truncate_a_png_created_during_render(annotated, tmp_path, monkeypatch):
    from cad_skill_core.process.snapshots import render_stage_snapshot
    from cad_skill_core.revision import preview

    src, journal = annotated
    out = tmp_path / "frames"
    saved = out / "stage_01.png"

    def concurrent_write(source, destination, *, font_map):
        destination.mkdir()
        (destination / "image.png").write_bytes(b"new-image")
        saved.write_bytes(b"unrelated-image")
        return {"images": ["image.png"]}

    monkeypatch.setattr(preview, "preview_file", concurrent_write)
    with pytest.raises(FileExistsError):
        render_stage_snapshot(src, journal, 0, out)
    assert saved.read_bytes() == b"unrelated-image"


def test_com_script_never_defaults_invalid_target_to_active(annotated):
    with pytest.raises(ValueError, match="target"):
        live_draw.build_com_replay_script(*annotated, target="typo")


@pytest.mark.parametrize("change", ["duplicate", "missing", "order", "source"])
def test_replay_rejects_invalid_or_stale_journals(annotated, tmp_path, change):
    src, journal = annotated
    first, last = journal["stages"]
    if change == "duplicate":
        last["handles"].append(first["handles"][0].lower())
    elif change == "missing":
        last["handles"].append("FFFF")
    elif change == "order":
        first["index"] = 1
    else:
        doc = ezdxf.readfile(src)
        doc.modelspace().query("LINE").first.dxf.end = (41, 0)
        doc.saveas(src)
    with pytest.raises(ValueError):
        live_draw.build_com_replay_script(src, journal)
    dest = tmp_path / "live.dxf"
    with pytest.raises(ValueError):
        live_draw.live_draw_journal(src, journal, tmp_path, mode="watched_dxf", live_dxf_path=dest, pace_ms=0)
    assert not dest.exists()


def test_preserves_mtext_codes_geometry_and_new_layer_properties(annotated, tmp_path):
    src, journal = annotated
    output = tmp_path / "out"
    output.mkdir()
    existing = output / "live_draw.ps1"
    existing.write_bytes(b"manual script")
    result = live_draw.live_draw_journal(src, journal, output, mode="script_only")
    assert existing.read_bytes() == b"manual script"
    raw = Path(result["script_path"]).read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and b"\r\r\n" not in raw
    ps = raw.decode("utf-8-sig")
    assert r"孔径 ⌀20 ±0.1\P角度 30°  Φ  Ø  {\H0.7x;\S+0.2^ -0.1;}" in ps
    assert "$o.AttachmentPoint = 5" in ps
    assert "$o.InsertionPoint = (P 20.0 20.0)" in ps
    assert "$o.Rotation = 0.523599" in ps
    assert ".Lineweight = 70" in ps and ".Color = 3" in ps
    assert "[Console]::OutputEncoding" in ps
    assert "catch {}" not in ps
    assert result["entities_planned"] == 2 and result["entities_drawn"] == 0


@pytest.mark.parametrize(("stdout", "ok", "completed"), [
    ("STAGE 1/2 轮廓\nSTAGE 2/2 标注\nDONE\n", True, 2),
    ("STAGE 1/2 轮廓\nSTAGE 2/2 标注\n", False, 2),
    ("STAGE 1/2 轮廓\nSTAGE 1/2 轮廓\nDONE\n", False, 1),
    ("STAGE 2/2 标注\nSTAGE 1/2 轮廓\nDONE\n", False, 0),
    ("STAGE 1/3 轮廓\nSTAGE 2/3 标注\nDONE\n", False, 0),
])
def test_com_requires_ordered_progress_and_completion(annotated, tmp_path, monkeypatch, stdout, ok, completed):
    seen = []
    proc = SimpleNamespace(stdout=io.StringIO(stdout), stderr=io.StringIO(""), wait=lambda timeout: 0, poll=lambda: 0)
    monkeypatch.setattr(live_draw, "_is_windows", lambda: True)
    monkeypatch.setattr(live_draw, "_resolve_windows_powershell", lambda: tmp_path / "worker.exe")
    def launch(args, **kwargs):
        assert kwargs["stdin"] == subprocess.DEVNULL
        return proc

    monkeypatch.setattr(live_draw.subprocess, "Popen", launch)
    result = live_draw.live_draw_journal(
        *annotated, tmp_path / "out", mode="com", pace_ms=0,
        on_stage=lambda n, total, title: seen.append((n, total, title)),
    )
    assert result["status"] == ("completed" if ok else "failed")
    assert result["stages_completed"] == completed
    assert result["entities_drawn"] == completed
    assert bool(result["error"]) is not ok
    assert seen == [(1, 2, "轮廓"), (2, 2, "标注")][:completed]


def test_snapshot_cannot_replace_source_preview_or_existing_artifacts(tmp_path):
    # File isolation must also be tested on hosts without any CJK fonts.
    src = tmp_path / "watched.dxf"
    doc = ezdxf.new()
    doc.modelspace().add_circle((20, 10), 5)
    doc.saveas(src)
    output = tmp_path / "snapshot"
    preview_dir = output / "preview"
    preview_dir.mkdir(parents=True)
    keep = [preview_dir / "baseline.dwg", output / "live_snapshot.dxf", output / "live_viewport.png"]
    for p in keep:
        p.write_bytes(b"user data")
    result = live_session.capture_live_session_snapshot(output, live_dxf_path=src)
    assert result["status"] == "captured"
    assert Path(result["snapshot_dxf_path"]).read_bytes() == src.read_bytes()
    assert Path(result["preview_png_path"]).read_bytes().startswith(b"\x89PNG")
    assert all(p.read_bytes() == b"user data" for p in keep)
    # Reusing a snapshot as the next input should never copy a file onto itself.
    another = live_session.capture_live_session_snapshot(
        Path(result["snapshot_dxf_path"]).parent, live_dxf_path=result["snapshot_dxf_path"],
    )
    assert another["snapshot_sha256"] == result["snapshot_sha256"]
    assert another["snapshot_dxf_path"] != result["snapshot_dxf_path"]


def test_snapshot_mixed_cjk_and_diameter_uses_a_font_covering_the_whole_string(tmp_path, annotated):
    from cad_skill_core.fonts.style_map import build_auto_style_font_map, _font_covers_text

    src, _ = annotated
    original = src.read_bytes()
    chars = set("孔径⌀20±0.1角度30°ΦØ")
    font = Path(build_auto_style_font_map(src)["standard"])
    result = live_session.capture_live_session_snapshot(tmp_path / "mixed", live_dxf_path=src)
    if not _font_covers_text(font, chars):
        assert result["status"] == "preview_failed" and result["preview_png_path"] is None
        assert "glyph" in result["error"]
    else:
        assert result["status"] == "captured", result
        assert Path(result["preview_png_path"]).read_bytes().startswith(b"\x89PNG")
    assert src.read_bytes() == original == Path(result["snapshot_dxf_path"]).read_bytes()


@pytest.fixture
def watched_section(tmp_path):
    src = tmp_path / "剖面.dxf"
    doc = ezdxf.new("R2018")
    section = doc.modelspace().add_hatch()
    section.set_pattern_fill("ANSI31", color=7, scale=2)
    section.paths.add_polyline_path([(0, 0), (70, 0), (70, 25), (0, 25)], is_closed=True)
    doc.saveas(src)
    return src


def test_watched_hatch_is_stable_between_independent_snapshots(watched_section, tmp_path):
    import random

    src = watched_section
    before = src.read_bytes()
    original_state = random.getstate()
    previews = []
    try:
        for seed in (11, 29):
            random.seed(seed)
            result = live_session.capture_live_session_snapshot(tmp_path / "live", live_dxf_path=src)
            assert result["status"] == "captured"
            assert Path(result["snapshot_dxf_path"]).read_bytes() == before
            previews.append(Path(result["preview_png_path"]))
    finally:
        random.setstate(original_state)
    assert previews[0] != previews[1]
    assert previews[0].read_bytes() == previews[1].read_bytes()
    assert src.read_bytes() == before


def test_watched_hatch_timeout_preserves_dxf_and_publishes_no_image(watched_section, tmp_path, monkeypatch):
    from cad_skill_core.rendering import deterministic_hatch

    times = iter((0.0, 1e9))
    monkeypatch.setattr(deterministic_hatch, "time", SimpleNamespace(perf_counter=times.__next__))
    before = watched_section.read_bytes()
    out = tmp_path / "live"
    result = live_session.capture_live_session_snapshot(out, live_dxf_path=watched_section)
    assert result["status"] == "preview_failed" and "hatching timeout" in result["error"]
    assert Path(result["snapshot_dxf_path"]).read_bytes() == before == watched_section.read_bytes()
    assert result["preview_png_path"] is None and not list(out.rglob("*.png"))


def test_snapshot_cannot_reuse_stale_png(annotated, tmp_path, monkeypatch):
    output = tmp_path / "old"
    output.mkdir()
    (output / "live_viewport.png").write_bytes(b"stale")
    monkeypatch.setattr(live_session, "preview_file", lambda *_a, **_kw: {"images": []})
    result = live_session.capture_live_session_snapshot(output, live_dxf_path=annotated[0])
    assert result["status"] == "preview_failed"
    assert result["preview_png_path"] is None


@pytest.mark.parametrize("fail", ["timeout", "missing"])
def test_com_snapshot_handles_timeout_and_missing_export_without_stale_file(tmp_path, monkeypatch, fail):
    session = {"connected": True, "mode": "com_active_window", "prog_id": "AutoCAD.Application",
               "doc_name": "待核验.dwg", "doc_full_name": r"D:\图纸\待核验.dwg"}
    monkeypatch.setattr(live_session, "probe_live_cad_session", lambda **kwargs: session)
    monkeypatch.setattr(live_session, "_resolve_windows_powershell", lambda: tmp_path / "worker.exe")
    monkeypatch.setattr(live_session, "_minimal_powershell_env", lambda *a, **kw: {})
    monkeypatch.setattr(live_session, "os", SimpleNamespace(name="nt"))
    (tmp_path / "live_snapshot.dxf").write_bytes(b"previous user drawing")
    def run(argv, **kwargs):
        assert "-STA" in argv
        assert kwargs["stdin"] == subprocess.DEVNULL
        script = argv[-1]
        assert "待核验.dwg" in script and "[guid]::NewGuid()" in script
        assert ".Delete()" in script and "SelectionSets.Item" not in script
        if fail == "timeout":
            raise subprocess.TimeoutExpired("worker", 15)
        return SimpleNamespace(returncode=0, stderr="")
    monkeypatch.setattr(live_session.subprocess, "run", run)
    result = live_session.capture_live_session_snapshot(tmp_path)
    assert result["status"] == "export_failed" and result["error"]
    assert result["preview_png_path"] is None
    assert (tmp_path / "live_snapshot.dxf").read_bytes() == b"previous user drawing"


def test_probe_is_noninteractive_and_uses_only_system_modules(tmp_path, monkeypatch):
    system = tmp_path / "System32"
    ps = system / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    monkeypatch.setenv("PSModulePath", str(tmp_path / "untrusted"))
    monkeypatch.setattr(live_session, "trusted_system_directory", lambda: system)
    monkeypatch.setattr(live_session, "_resolve_windows_powershell", lambda: ps)
    monkeypatch.setattr(live_session, "os", SimpleNamespace(
        name="nt", environ=os.environ, pathsep=";",
    ))
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["env"]["PSModulePath"] == str(ps.parent / "Modules")
        return SimpleNamespace(returncode=0, stderr="", stdout=(
            '{"driver_id":"autocad","prog_id":"AutoCAD.Application","doc_name":"已有图纸.dwg","doc_full_name":""}'
        ))

    monkeypatch.setattr(live_session.subprocess, "run", run)
    result = live_session._probe_windows_active_com("autocad")
    assert result["connected"] and result["doc_name"] == "已有图纸.dwg"
    assert len(calls) == 1


@pytest.mark.parametrize("conflict", ["preexisting", "edited", "removed"])
def test_watched_replay_stops_without_overwriting_unowned_frames(annotated, tmp_path, conflict):
    src, journal = annotated
    original = src.read_bytes()
    target = tmp_path / "progress.dxf"
    other = b"unrelated drawing"
    if conflict == "preexisting":
        target.write_bytes(other)
    seen = []

    def external_edit(n, *_):
        seen.append(n)
        if n == 1 and conflict == "edited":
            target.write_bytes(other)
        if n == 1 and conflict == "removed":
            target.unlink()

    with pytest.raises(ValueError, match="watched DXF"):
        live_draw.live_draw_journal(
            src, journal, tmp_path, mode="watched_dxf", live_dxf_path=target,
            on_stage=external_edit, pace_ms=0,
        )
    assert src.read_bytes() == original
    assert seen == ([] if conflict == "preexisting" else [1])
    if conflict == "removed":
        assert not target.exists()
    else:
        assert target.read_bytes() == other


@pytest.mark.parametrize("change", ["stage_count", "entity_count", "handles"])
def test_replay_rejects_malformed_stage_metadata(annotated, change):
    _, journal = annotated
    if change == "stage_count":
        journal["stage_count"] += 1
    elif change == "entity_count":
        journal["stages"][0]["entity_count"] += 1
    else:
        journal["stages"][0]["handles"] = {journal["stages"][0]["handles"][0]: True}
    with pytest.raises(ValueError):
        live_draw.build_com_replay_script(*annotated)


@pytest.mark.parametrize("mode", ["auto", "com"])
def test_active_replay_checks_probed_identity_and_never_accepts_stderr(annotated, tmp_path, monkeypatch, mode):
    session = {"connected": True, "mode": "com_active_window", "prog_id": "ZWCAD.Application",
               "doc_name": "用户's.dwg", "doc_full_name": r"D:\工图\用户's.dwg"}
    monkeypatch.setattr(live_draw, "probe_live_cad_session", lambda **kwargs: session)
    monkeypatch.setattr(live_draw, "_is_windows", lambda: True)
    monkeypatch.setattr(live_draw, "_resolve_windows_powershell", lambda: tmp_path / "worker.exe")
    proc = SimpleNamespace(stdout=io.StringIO("STAGE 1/2 A\nSTAGE 2/2 B\nDONE\n"),
                           stderr=io.StringIO("CAD layer assignment failed"), wait=lambda timeout: 0, poll=lambda: 0)
    monkeypatch.setattr(live_draw.subprocess, "Popen", lambda *_a, **_k: proc)
    result = live_draw.live_draw_journal(*annotated, tmp_path, mode=mode, target="active_document")
    assert result["status"] == "failed" and "layer assignment" in result["error"]
    assert result["prog_id"] == session["prog_id"]
    script = Path(result["script_path"]).read_text(encoding="utf-8-sig")
    assert script.index(r"D:\工图\用户''s.dwg") < script.index("$ms = $doc.ModelSpace")
    assert "Active CAD document changed" in script


def test_active_replay_without_identified_document_does_not_start_worker(annotated, tmp_path, monkeypatch):
    monkeypatch.setattr(live_draw, "probe_live_cad_session", lambda **kw: {"mode": "none", "connected": False})
    monkeypatch.setattr(live_draw, "_is_windows", lambda: False)
    result = live_draw.live_draw_journal(*annotated, tmp_path, mode="com", target="active_document")
    assert result["status"] == "not_connected"
    assert not (tmp_path / "live_draw.ps1").exists()


def test_disappearing_source_never_yields_a_stale_capture(tmp_path, annotated, monkeypatch):
    src, _ = annotated
    status = live_session.probe_live_cad_session(live_dxf_path=src)
    monkeypatch.setattr(live_session, "probe_live_cad_session", lambda **kw: status)
    src.rename(tmp_path / "moved.dxf")
    result = live_session.capture_live_session_snapshot(tmp_path, live_dxf_path=src)
    assert result["status"] == "export_failed" and result["error"]
    assert result["preview_png_path"] is None
