"""Unit tests for `cad_drivers/libredwg.py` and `cad_drivers/roundtrip.py` hardening."""

from __future__ import annotations

import os
from pathlib import Path
import shlex
import stat
import sys

import ezdxf
import pytest

from cad_skill_core.cad_drivers import libredwg
from cad_skill_core.cad_drivers.roundtrip import verify_dxf_structural_equivalence


def _make_dimension_dxf(path: Path, *, binary: bool = False, text_override: str = "") -> Path:
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    msp.add_line((0.0, 0.0), (80.0, 0.0))
    dim = msp.add_linear_dim(
        base=(40.0, 15.0),
        p1=(0.0, 0.0),
        p2=(80.0, 0.0),
        angle=30.0,
        text=text_override,
    )
    dim.render()
    doc.saveas(path, fmt="bin" if binary else "asc")
    return path


def test_libredwg_stage_dxf_duplicates_rotated_dim_angle_and_preserves_binary_dxf(tmp_path: Path) -> None:
    ascii_src = _make_dimension_dxf(tmp_path / "rot_dim_asc.dxf", binary=False)
    staged_asc = tmp_path / "staged" / "out_asc.dxf"
    libredwg.stage_dxf(ascii_src, staged_asc)

    assert staged_asc.is_file()
    raw_lines = [ln.strip() for ln in staged_asc.read_bytes().splitlines()]
    pairs = list(zip(raw_lines[0::2], raw_lines[1::2]))
    # Locate DIMENSION entity and verify tag 50 is present after AcDbRotatedDimension
    dim_indices = [idx for idx, pair in enumerate(pairs) if pair == (b"0", b"DIMENSION")]
    assert len(dim_indices) == 1
    d0 = dim_indices[0]
    next_ent = next(
        (idx for idx in range(d0 + 1, len(pairs)) if pairs[idx][0] == b"0"),
        len(pairs),
    )
    dim_slice = pairs[d0:next_ent]
    rot_sub_idx = dim_slice.index((b"100", b"AcDbRotatedDimension"))
    after_rot_codes = [c for c, _ in dim_slice[rot_sub_idx + 1 :]]
    assert b"50" in after_rot_codes
    # No leftover temporary staging files
    assert [p.name for p in staged_asc.parent.iterdir()] == ["out_asc.dxf"]

    # Binary DXF must be copied byte-for-byte without ASCII line corruption
    bin_src = _make_dimension_dxf(tmp_path / "rot_dim_bin.dxf", binary=True)
    assert bin_src.read_bytes()[:22] == b"AutoCAD Binary DXF\r\n\x1a\x00"
    staged_bin = tmp_path / "staged_bin" / "out_bin.dxf"
    libredwg.stage_dxf(bin_src, staged_bin)
    assert staged_bin.read_bytes() == bin_src.read_bytes()


def test_libredwg_check_native_dimensions_pass_drift_and_readonly_dwg_dir(tmp_path: Path) -> None:
    # 0 dimensions + reader=None -> 0
    no_dim_src = tmp_path / "no_dim.dxf"
    doc0 = ezdxf.new("R2018")
    doc0.modelspace().add_line((0, 0), (10, 0))
    doc0.saveas(no_dim_src)
    dummy_dwg = tmp_path / "dwg_dir" / "part.dwg"
    dummy_dwg.parent.mkdir(parents=True, exist_ok=True)
    dummy_dwg.write_bytes(b"AC1032-FAKE")
    assert libredwg.check_native_dimensions(no_dim_src, dummy_dwg, None, 5.0) == 0

    # Has dimensions + reader=None -> ValueError
    dim_src = _make_dimension_dxf(tmp_path / "with_dim.dxf")
    with pytest.raises(ValueError, match="需要 dwg2dxf"):
        libredwg.check_native_dimensions(dim_src, dummy_dwg, None, 5.0)

    # Mock dwg2dxf CLI script controlled via an environment variable / mode file
    mode_file = tmp_path / "mode.txt"
    script_body = (
        "import shutil, sys\n"
        "from pathlib import Path\n"
        "import ezdxf\n"
        f"src = Path({str(dim_src)!r})\n"
        f"mode = Path({str(mode_file)!r}).read_text(encoding='utf-8').strip()\n"
        "out_idx = sys.argv.index('-o') + 1\n"
        "out_p = Path(sys.argv[out_idx])\n"
        "if mode == 'ok':\n"
        "    shutil.copyfile(src, out_p)\n"
        "    sys.exit(0)\n"
        "if mode == 'fail_rc':\n"
        "    sys.exit(2)\n"
        "doc = ezdxf.readfile(src)\n"
        "msp = doc.modelspace()\n"
        "dim = next(iter(msp.query('DIMENSION')))\n"
        "if mode == 'drop_dim':\n"
        "    msp.delete_entity(dim)\n"
        "elif mode == 'tamper_text':\n"
        "    dim.dxf.text = '999'\n"
        "doc.saveas(out_p)\n"
    )
    if sys.platform == "win32":
        from pip._vendor.distlib.scripts import ScriptMaker

        src_scripts = tmp_path / "win_src"
        bin_scripts = tmp_path / "win_bin"
        src_scripts.mkdir()
        bin_scripts.mkdir()
        (src_scripts / "fake_dwg2dxf.py").write_text("#!python\n" + script_body, encoding="utf-8")
        maker = ScriptMaker(str(src_scripts), str(bin_scripts))
        maker.executable = sys.executable
        made = maker.make("fake_dwg2dxf.py")
        fake_reader = Path(made[0])
    else:
        # POSIX shebangs cannot quote a venv interpreter path containing spaces.
        implementation = tmp_path / "fake converter.py"
        implementation.write_text(script_body, encoding="utf-8")
        fake_reader = tmp_path / "fake_dwg2dxf"
        command = shlex.join([sys.executable, str(implementation)])
        fake_reader.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
        fake_reader.chmod(fake_reader.stat().st_mode | stat.S_IXUSR)

    # Make dwg.parent read-only to prove check_native_dimensions uses TemporaryDirectory and leaves no files
    mode_file.write_text("ok", encoding="utf-8")
    orig_mode = dummy_dwg.parent.stat().st_mode
    try:
        if os.name != "nt":
            dummy_dwg.parent.chmod(stat.S_IRUSR | stat.S_IXUSR)
        checked = libredwg.check_native_dimensions(dim_src, dummy_dwg, fake_reader, 10.0)
        assert checked == 1
        assert [p.name for p in dummy_dwg.parent.iterdir()] == ["part.dwg"]
    finally:
        dummy_dwg.parent.chmod(orig_mode)

    mode_file.write_text("drop_dim", encoding="utf-8")
    with pytest.raises(ValueError, match="句柄集合发生变化"):
        libredwg.check_native_dimensions(dim_src, dummy_dwg, fake_reader, 10.0)

    mode_file.write_text("tamper_text", encoding="utf-8")
    with pytest.raises(ValueError, match="发生变化"):
        libredwg.check_native_dimensions(dim_src, dummy_dwg, fake_reader, 10.0)

    mode_file.write_text("fail_rc", encoding="utf-8")
    with pytest.raises(ValueError, match="DWG 回读失败"):
        libredwg.check_native_dimensions(dim_src, dummy_dwg, fake_reader, 10.0)


def test_roundtrip_unconditional_units_garbled_text_and_metre_extents_tolerance(tmp_path: Path) -> None:
    # 1. Unconditional $INSUNITS check (even when compare_edit_geometry=False)
    before_m = tmp_path / "before_m.dxf"
    doc_b = ezdxf.new("R2018")
    doc_b.units = 6  # metres
    doc_b.header["$INSUNITS"] = 6
    msp_b = doc_b.modelspace()
    msp_b.add_lwpolyline([(0.0, 0.0), (10.0, 0.0), (10.0, 5.0), (0.0, 5.0)], close=True)
    msp_b.add_text("技术要求：未注公差按GB/T 1804-m；是否复核?", dxfattribs={"height": 0.25, "insert": (0.5, 5.5)})
    msp_b.add_text("⌀20", dxfattribs={"height": 0.25, "insert": (2.0, 5.5)})
    doc_b.saveas(before_m)

    # Identical copy (including legitimate single '?' in source text) must pass cleanly
    after_identical = tmp_path / "after_identical.dxf"
    doc_b.saveas(after_identical)
    rep_ok = verify_dxf_structural_equivalence(before_m, after_identical, bbox_tolerance_mm=0.5)
    assert rep_ok.status == "passed"
    assert rep_ok.issues == ()

    # Changing $INSUNITS from 6 (m) to 0 (unitless) or 4 (mm) must fail with ROUNDTRIP_UNITS_CHANGED
    after_units = tmp_path / "after_units.dxf"
    doc_u = ezdxf.readfile(before_m)
    doc_u.header["$INSUNITS"] = 0
    doc_u.saveas(after_units)
    rep_units = verify_dxf_structural_equivalence(before_m, after_units, compare_edit_geometry=False)
    assert rep_units.status == "failed"
    assert "ROUNDTRIP_UNITS_CHANGED" in {i.code for i in rep_units.issues}

    # 2. Garbled CJK / diameter symbol substituted with '?' or '\ufffd' must fail unconditionally
    after_garbled = tmp_path / "after_garbled.dxf"
    doc_g = ezdxf.readfile(before_m)
    for t_ent in doc_g.modelspace().query("TEXT"):
        if "⌀20" in t_ent.dxf.text:
            t_ent.dxf.text = "?20"
    doc_g.saveas(after_garbled)
    rep_garbled = verify_dxf_structural_equivalence(before_m, after_garbled, compare_edit_geometry=False)
    assert rep_garbled.status == "failed"
    assert "ROUNDTRIP_TEXT_GARBLED" in {i.code for i in rep_garbled.issues}

    # 3. $INSUNITS=6 (metres) scales bbox_tolerance_mm=0.5 -> 0.0005 m:
    #    - 0.0002 m (0.2 mm) passes
    #    - 0.002 m (2.0 mm, previously missed when raw 0.002 <= 0.5!) fails with ROUNDTRIP_EXTENTS_DRIFT
    after_tiny_shift = tmp_path / "after_0_2mm.dxf"
    doc_tiny = ezdxf.readfile(before_m)
    pl_tiny = next(iter(doc_tiny.modelspace().query("LWPOLYLINE")))
    pl_tiny.set_points([(0.0, 0.0), (10.0002, 0.0), (10.0002, 5.0), (0.0, 5.0)])
    doc_tiny.saveas(after_tiny_shift)
    rep_tiny = verify_dxf_structural_equivalence(before_m, after_tiny_shift, bbox_tolerance_mm=0.5)
    assert rep_tiny.status == "passed"

    after_2mm_shift = tmp_path / "after_2mm.dxf"
    doc_2mm = ezdxf.readfile(before_m)
    pl_2mm = next(iter(doc_2mm.modelspace().query("LWPOLYLINE")))
    pl_2mm.set_points([(0.0, 0.0), (10.002, 0.0), (10.002, 5.0), (0.0, 5.0)])
    doc_2mm.saveas(after_2mm_shift)
    rep_2mm = verify_dxf_structural_equivalence(before_m, after_2mm_shift, bbox_tolerance_mm=0.5)
    assert rep_2mm.status == "failed"
    drift_issues = [i for i in rep_2mm.issues if i.code == "ROUNDTRIP_EXTENTS_DRIFT"]
    assert len(drift_issues) == 1
    assert drift_issues[0].details["max_delta_mm"] == pytest.approx(2.0, abs=1e-2)
