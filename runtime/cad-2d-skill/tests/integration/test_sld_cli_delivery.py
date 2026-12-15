"""Windows pipe encodings, compatibility flags and safe standalone SLD output."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import ezdxf
import pytest

from cad_skill_core.electrical import diagram_engine as de


ROOT = Path(__file__).resolve().parents[4]
BUNDLE = ROOT / "runtime/cad-2d-skill/src/cad_skill_core/web_assets/scripts_bundle"


def _spec(tmp_path, *, bus="single", label="110kV", bom=False):
    path = tmp_path / "电气输入.json"
    spec = {"title": "主接线图", "voltage_levels": [{
        "bus": bus, "name": label, "feeders": ["回路1", "回路2"],
        "transformers": ["1#主变", "2#主变"],
    }]}
    path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8-sig" if bom else "utf-8")
    return path


def _run(entry, *args, encoding):
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / entry), *map(str, args)],
        capture_output=True, check=False, timeout=90, cwd=ROOT,
        env={**os.environ, "PYTHONUTF8": "0", "PYTHONIOENCODING": encoding},
    )
    return proc.returncode, proc.stdout.decode("utf-8"), proc.stderr.decode("utf-8")


@pytest.mark.parametrize("entry", ["make_main_sld.py", "audit_sld.py"])
def test_sld_published_scripts_match_source(entry):
    assert (ROOT / "scripts" / entry).read_bytes() == (BUNDLE / entry).read_bytes()


def test_legacy_child_error_is_valid_json_for_utf8_parent(tmp_path):
    spec = _spec(tmp_path, bus="环形接线")
    code, out, err = _run("make_main_sld.py", spec, "--outdir", tmp_path / "err", encoding="gbk")
    assert code == 2 and not out
    data = json.loads(err)
    assert data["status"] == "error" and "voltage_levels[0].bus" in data["error"]
    assert "环形接线" in data["error"]
    assert not list(tmp_path.rglob("*.dxf"))


def test_chinese_path_and_audit_survive_legacy_pipes(tmp_path):
    src = _spec(tmp_path)
    dest = tmp_path / "总图"
    code, out, err = _run(
        "make_main_sld.py", src, "--outdir", dest, "--stem", "一次接线",
        "--no-pdf", "--no-svg", encoding="ascii",
    )
    assert code == 0, err
    drawing = dest / "一次接线.dxf"
    journal = dest / "一次接线.journal.json"
    assert json.loads(out)["written"] == [str(drawing), str(journal)]
    meta = json.loads(journal.read_text(encoding="utf-8-sig"))
    assert meta["dxf_name"] == drawing.name
    assert meta["dxf_sha256"] == hashlib.sha256(drawing.read_bytes()).hexdigest()
    assert meta["generator"] == "cad_skill_core.electrical.sld"
    code, out, err = _run("audit_sld.py", drawing, "--expect-text", "主变=2", encoding="gbk")
    assert code == 0, err
    report = json.loads(out)
    assert report["status"] == "passed" and "主变" in json.dumps(report, ensure_ascii=False)
    assert set(dest.iterdir()) == {drawing, journal}


def test_sld_audit_pipe_preserves_chinese_fields(tmp_path):
    source = _spec(tmp_path)
    picture = tmp_path / "主图.dxf"
    de.export_dxf(de.draw_diagram(json.loads(source.read_text(encoding="utf-8"))), picture)
    code, out, err = _run("audit_sld.py", picture, "--expect-text", "主变=2", encoding="gbk")
    assert code == 0, err
    assert "主变" in json.dumps(json.loads(out), ensure_ascii=False)


@pytest.mark.parametrize("bom", [True, False])
def test_script_accepts_saved_utf8_json_and_respects_partial_output(tmp_path, capsys, bom):
    path = _spec(tmp_path, bom=bom)
    target = tmp_path / "只出预览"
    assert de.main([str(path), "--outdir", str(target), "--no-pdf", "--no-dxf"]) == 0
    svg = target / "主接线图.svg"
    assert list(target.iterdir()) == [svg]
    assert json.loads(capsys.readouterr().out)["written"] == [str(svg)]


def test_script_requires_common_symbol_font_before_writing(tmp_path, monkeypatch, capsys):
    path = _spec(tmp_path, label="110kV ⌀120管母")
    monkeypatch.setattr(de, "TTFont", None)
    target = tmp_path / "校验"
    assert de.main([str(path), "--outdir", str(target)]) == 2
    assert "U+2300" in json.loads(capsys.readouterr().err)["error"]
    assert not list(target.glob("*"))


def test_script_uses_verified_face_for_each_enabled_format(tmp_path, monkeypatch, capsys):
    path = _spec(tmp_path, label="110kV ⌀120管母")
    face = {"pdf_name": "TEST", "filename": "unicode.ttf", "family": "Unicode Test"}
    monkeypatch.setattr(de, "resolve_bundle_symbol_font", lambda _: face.copy())
    fonts = []

    def record_pdf(diagram, destination, *, font_name=None):
        fonts.append(font_name)
        destination.write_bytes(b"test stub")

    monkeypatch.setattr(de, "export_pdf", record_pdf)
    folder = tmp_path / "符号"
    assert de.main([str(path), "--outdir", str(folder), "--stem", "test"]) == 0
    assert fonts == ["TEST"]
    assert json.loads(capsys.readouterr().out)["symbol_font"] == face
    doc = ezdxf.readfile(folder / "test.dxf")
    assert doc.styles.get("CN").dxf.font == "unicode.ttf"
    assert any("⌀120管母" in e.dxf.text for e in doc.modelspace().query("TEXT"))
    assert "⌀120管母" in (folder / "test.svg").read_text(encoding="utf-8")


@pytest.mark.parametrize("suffix", [".dxf", ".svg", ".journal.json", ".pdf"])
def test_output_name_collision_preserves_existing_file(tmp_path, capsys, suffix):
    path = _spec(tmp_path)
    folder = tmp_path / "已有"
    folder.mkdir()
    existing = folder / ("电气 1#" + suffix)
    existing.write_bytes(b"existing drawing")
    assert de.main([str(path), "--outdir", str(folder), "--stem", "电气 1#"]) == 2
    assert json.loads(capsys.readouterr().err)["status"] == "error"
    assert list(folder.iterdir()) == [existing]
    assert existing.read_bytes() == b"existing drawing"


def test_render_failure_does_not_leave_a_partial_set(tmp_path, capsys, monkeypatch):
    spec = _spec(tmp_path)
    dest = tmp_path / "output"

    def fail(*args, **kwargs):
        raise OSError("plotter busy")

    monkeypatch.setattr(de, "export_pdf", fail)
    assert de.main([str(spec), "--outdir", str(dest)]) == 2
    assert "plotter busy" in json.loads(capsys.readouterr().err)["error"]
    assert not list(dest.glob("*"))


def test_concurrent_name_claim_cannot_overwrite_another_job(tmp_path, capsys, monkeypatch):
    spec = _spec(tmp_path)
    dest = tmp_path / "output"
    winner = dest / "main.dxf"
    export = de.export_svg

    def claim(*args, **kwargs):
        winner.write_bytes(b"claim")
        return export(*args, **kwargs)

    monkeypatch.setattr(de, "export_svg", claim)
    assert de.main([str(spec), "--outdir", str(dest), "--stem", "main", "--no-pdf"]) == 2
    assert json.loads(capsys.readouterr().err)["status"] == "error"
    assert winner.read_bytes() == b"claim" and list(dest.iterdir()) == [winner]


@pytest.mark.parametrize("stem", ["../escape", "..\\escape", "D:escape", ".."])
def test_script_stem_cannot_leave_output_folder(tmp_path, capsys, stem):
    path = _spec(tmp_path)
    dest = tmp_path / "only-here"
    assert de.main([str(path), "--outdir", str(dest), "--stem", stem]) == 2
    assert "invalid SLD output stem" in json.loads(capsys.readouterr().err)["error"]
    assert list(tmp_path.iterdir()) == [path]


def test_second_file_race_is_reported_without_claiming_a_complete_set(tmp_path, capsys, monkeypatch):
    path = _spec(tmp_path)
    dest = tmp_path / "review"
    competitor = dest / "sheet.svg"
    method = "rename" if os.name == "nt" else "link"
    publish = getattr(os, method)

    def compete(source, target, *args, **kwargs):
        if Path(target) == competitor:
            with competitor.open("xb") as stream:
                stream.write(b"other job")
        return publish(source, target, *args, **kwargs)

    monkeypatch.setattr(os, method, compete)
    assert de.main([str(path), "--outdir", str(dest), "--stem", "sheet", "--no-pdf"]) == 2
    result = json.loads(capsys.readouterr().err)
    assert result["status"] == "error" and "sheet.dxf" in result["error"]
    assert (dest / "sheet.dxf").is_file() and competitor.read_bytes() == b"other job"
    assert not (dest / "sheet.journal.json").exists()
