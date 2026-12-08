"""Read the stdlib-only pavement export as a CAD reader would."""

import json
from pathlib import Path
import subprocess
import sys

import ezdxf


def test_stdlib_pavement_r12_text_round_trips(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[4]
    spec = json.loads((root / "examples/pavement_structure_spec.json").read_text(encoding="utf-8"))
    # The diameter symbol is outside Windows code page 936.
    note = "钻孔直径 ⌀12 mm"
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
