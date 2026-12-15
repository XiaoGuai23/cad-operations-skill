"""Read the stdlib-only pavement export as a CAD reader would."""

import json
from pathlib import Path
import subprocess
import sys

import ezdxf
import pytest

from cad_skill_core.cad_drivers.libredwg import prepare_converter_input
from cad_skill_core.cad_drivers.roundtrip import verify_dxf_structural_equivalence
from cad_skill_core.dxf_safety import (
    decode_r12_labels,
    read_dxf_private,
    read_dxf_readonly_cached,
    safe_readfile,
)
from cad_skill_core.inspection.legacy_audit import audit_legacy_dxf


def test_stdlib_pavement_r12_text_round_trips(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[4]
    spec = json.loads((root / "examples/pavement_structure_spec.json").read_text(encoding="utf-8"))
    # The diameter symbol is outside Windows code page 936.
    note = "钻孔直径 ⌀12 mm，中文 Φ Ø ∅ ± °"
    spec["annotations"] = [note]
    source = tmp_path / "spec.json"
    source.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    subprocess.run(
        [sys.executable, "-I", "-S", str(root / "scripts/generate_pavement_cad.py"),
         str(source), "--out", str(tmp_path)],
        check=True,
    )

    drawing = ezdxf.readfile(tmp_path / f"{spec['output_basename']}.dxf")
    assert drawing.dxfversion == "AC1009"
    labels = {ezdxf.decode_dxf_unicode(e.dxf.text) for e in drawing.modelspace().query("TEXT")}
    assert spec["title"] in labels
    assert f"注：{note}" in labels
    path = tmp_path / f"{spec['output_basename']}.dxf"
    original = path.read_bytes()
    assert b"\\U+2300" in original
    assert audit_legacy_dxf(path).summary["duplicate_count"] == 0
    assert not drawing.modelspace().query("DIMENSION HATCH")
    for load in (safe_readfile, read_dxf_private, read_dxf_readonly_cached):
        parsed = load(path)
        assert f"注：{note}" in {e.dxf.text for e in parsed.modelspace().query("TEXT")}
        assert parsed.dxfversion == ezdxf.DXF12

    # Compare with the original under the same strict rule as converter readback.
    candidate = read_dxf_private(path)
    assert prepare_converter_input(candidate)
    assert candidate.dxfversion == ezdxf.DXF2010
    assert read_dxf_readonly_cached(path).dxfversion == ezdxf.DXF12
    staged = tmp_path / "private.dxf"
    candidate.saveas(staged)
    assert verify_dxf_structural_equivalence(path, staged, compare_edit_geometry=True).status == "passed"
    label = next(e for e in candidate.modelspace().query("TEXT") if note in e.dxf.text)
    for i, symbol in enumerate(("⌀", "Ø", "∅")):
        label.dxf.text = f"注：{note}".replace(symbol, "Φ")
        changed = tmp_path / f"changed-{i}.dxf"
        candidate.saveas(changed)
        report = verify_dxf_structural_equivalence(path, changed, compare_edit_geometry=True)
        assert report.status == "failed"
        assert any(i.code == "ROUNDTRIP_EDIT_GEOMETRY_CHANGED" for i in report.issues)
    assert path.read_bytes() == original


@pytest.mark.parametrize("kind", ["TEXT", "ATTDEF", "ATTRIB"])
def test_preloaded_label_decode_is_lazy_and_does_not_edit_the_source(kind):
    for version in ("R12", "R2010"):
        doc = ezdxf.new(version)
        entity = doc.modelspace().new_entity(kind, dxfattribs={"text": r"\\U+2300 \U+000A \U+D801"})
        assert decode_r12_labels(doc, copy_on_change=True) is doc
        entity.dxf.text = r"REV-B \U+230012 \U+00D8"
        view = decode_r12_labels(doc, copy_on_change=True)
        assert entity.dxf.text == r"REV-B \U+230012 \U+00D8"
        if version == "R12":
            assert view is not doc
            assert view.entitydb[entity.dxf.handle].dxf.text == "REV-B ⌀12 Ø"
        else:
            assert view is doc
        assert decode_r12_labels(view, copy_on_change=True) is view


@pytest.mark.parametrize("kind", ["TEXT", "ATTDEF", "ATTRIB"])
def test_only_printable_legacy_escapes_are_resolved(kind: str) -> None:
    raw = r"\\U+2300 \U+000A \U+005C \U+D801 \U+GGGG \U+230012 \U+D840\U+DC00"
    expected = r"\\U+2300 \U+000A \U+005C \U+D801 \U+GGGG " + "⌀12 𠀀"
    for version, value in (("R12", expected), ("R2010", raw)):
        doc = ezdxf.new(version)
        ent = doc.modelspace().new_entity(kind, dxfattribs={"text": raw})
        decode_r12_labels(doc)
        assert ent.dxf.text == value
        decode_r12_labels(doc)
        assert ent.dxf.text == value


@pytest.mark.parametrize("stdlib", [False, True], ids=["r2010", "standalone-r12"])
@pytest.mark.parametrize("font", ["ARIALUNI.ttf", "项目指定 字体.ttc", "hztxt.shx"])
def test_model_pavement_project_font_survives_reopen(tmp_path, stdlib, font):
    root = Path(__file__).resolve().parents[4]
    spec = json.loads((root / "examples/pavement_structure_spec.json").read_text(encoding="utf-8"))
    # Also exercise a document in which the default font already covers every glyph.
    spec["font"] = font
    if font != "ARIALUNI.ttf":
        spec["annotations"] = ["直径 ⌀12 mm，中文 ±0.2 °"]
    src = tmp_path / "project.json"
    src.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    script = root / "scripts/generate_pavement_cad.py"
    switches = ["-I", "-S"] if stdlib else ["-E", "-X", "utf8"]
    subprocess.run([sys.executable, *switches, str(script), str(src), "--out", str(tmp_path)],
                   cwd=tmp_path, check=True)
    doc = ezdxf.readfile(tmp_path / f"{spec['output_basename']}.dxf")
    assert doc.dxfversion == ("AC1009" if stdlib else "AC1024")
    assert doc.styles.get("CNSTYLE").dxf.font == font
    labels = list(doc.modelspace().query("TEXT"))
    assert labels and all(t.dxf.style == "CNSTYLE" for t in labels)
    assert any(spec["annotations"][0] in ezdxf.decode_dxf_unicode(t.dxf.text) for t in labels)
    if not stdlib:
        dim = next(iter(doc.modelspace().query("DIMENSION")))
        assert doc.dimstyles.get(dim.dxf.dimstyle).dxf.dimtxsty == "CNSTYLE"
    assert not doc.audit().has_errors


@pytest.mark.parametrize("font", [
    "", 12, " ", "../a.ttf", r"C:\fonts\foo.ttf", r"\\host\share\font.ttf",
    "a.ttf\n0\nLINE", "foo.ttf\r", "a\x00.ttf", "x\u2028y.shx", "f:more.ttf",
])
def test_model_pavement_invalid_style_rejected_before_write(tmp_path, font):
    import runpy
    root = Path(__file__).resolve().parents[4]
    build = runpy.run_path(str(root / "scripts/generate_pavement_cad.py"))["make_drawing"]
    spec = {"font": font, "layers": [{"name": "基层", "thickness": 150}]}
    for use_stdlib in (True, False):
        with pytest.raises(ValueError, match="font"):
            build(spec, tmp_path, force_stdlib=use_stdlib)
    assert not list(tmp_path.glob("*.dxf"))


@pytest.mark.parametrize("engine", ["model", "framed", "specified", "standalone"])
def test_new_road_uses_a_complete_default_font_but_honors_a_specified_style(tmp_path, engine):
    import runpy
    from cad_skill_core.civil.pavement import make_pavement_dxf
    from cad_skill_core.fonts.style_map import (
        _collect_style_used_chars, _font_covers_text, build_auto_style_font_map_for_doc, resolve_trusted_requested_font,
    )

    root = Path(__file__).resolve().parents[4]
    spec = json.loads((root / "examples/pavement_structure_spec.json").read_text(encoding="utf-8"))
    spec["annotations"] = ["钻孔直径 ⌀12 mm", "中文 Φ Ø ∅ ± °"]
    if engine == "specified":
        spec["font"] = "simsun.ttc"
    if engine == "standalone":
        # A source checkout must work with no editable install or inherited PYTHONPATH.
        src = tmp_path / "source.json"
        src.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf8")
        script = root / "scripts/generate_pavement_cad.py"
        subprocess.run([sys.executable, "-E", "-X", "utf8", str(script), str(src), "--out", str(tmp_path)],
                       cwd=tmp_path, check=True)
        path = tmp_path / f"{spec['output_basename']}.dxf"
        name = "cnstyle"
    elif engine == "model":
        path = runpy.run_path(str(root / "scripts/generate_pavement_cad.py"))["make_drawing"](spec, tmp_path)
        name = "cnstyle"
    else:
        path = make_pavement_dxf(spec, tmp_path)
        name = "fangsong"
    doc = ezdxf.readfile(path)
    font = doc.styles.get(name).dxf.font
    if engine == "specified":
        assert font == spec["font"]
        return
    chars = _collect_style_used_chars(doc)[name]
    assert set("⌀∅±Ø") <= chars
    candidate = Path(build_auto_style_font_map_for_doc(doc)[name])
    if not _font_covers_text(candidate, chars):
        pytest.skip("No single locally available font for this set of labels")
    selected = resolve_trusted_requested_font(font)
    assert selected is not None and _font_covers_text(selected, chars)
