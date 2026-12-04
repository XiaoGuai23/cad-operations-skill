"""Regression tests for all 7 P1/P2 audit findings remediated together.

Covers:
1. P1-1: Compact A4 (297x210) SLD generation (single/double/3-level bus) without HV-LV wire shorts,
         plus `audit_electrical_sld` cross-voltage bus-to-bus short circuit detection.
2. P1-2: `audit_electrical_sld` missing main transformer symbol detection even when PT/reactor circles remain.
3. P2-2a: `validate_electrical_sld_spec` rejects empty/missing `voltage_levels` without silent fallback.
4. P1-3: MINSERT array expansion in `extract_dxf_vector_scene`, Studio per-cell marquee/click selection,
         and surgical single-cell revision in `execute_nl_region_revision`.
5. P1-4: OCS -> WCS transformation (`extrusion=(0, 0, -1)` and tilted 3D normals) in `extract_dxf_vector_scene`
         and Studio `StudioMeasurement` exact distance readout.
6. P1-5: `scripts/sync_agent_skills.py` preserves external symlink target directories during normal sync,
         dangling symlink replacement, and rollback.
7. P2-1 & P2-2b: `create_xref_preview` rebases relative XREF paths for remaining unbound XREFs on cross-directory
         output, and `.github/repo-metadata.json` MCP tool counts match the live registry.
"""

from __future__ import annotations

from importlib.resources import files
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess

import ezdxf
from ezdxf import units, xref
import pytest

from cad_skill_core.electrical.diagram_engine import validate_electrical_sld_spec
from cad_skill_core.electrical.sld import audit_electrical_sld, generate_electrical_sld_bundle
from cad_skill_core.inspection.xref_preview import create_xref_preview
from cad_skill_core.mcp.registry import TOOLS
from cad_skill_core.rendering.vector_scene import extract_dxf_vector_scene
from cad_skill_core.revision.nl_revise import execute_nl_region_revision

REPO_ROOT = Path(__file__).resolve().parents[4]


# ---------------------------------------------------------------------------
# P1-1, P1-2, P2-2a: Electrical SLD generation & audit
# ---------------------------------------------------------------------------


def test_p2_2a_validate_sld_rejects_empty_or_missing_voltage_levels():
    with pytest.raises(ValueError, match="voltage_levels"):
        validate_electrical_sld_spec({})
    with pytest.raises(ValueError, match="voltage_levels"):
        validate_electrical_sld_spec({"title": "Empty", "voltage_levels": []})


@pytest.mark.parametrize("bus_type", ["单母线", "双母线"])
def test_p1_1_a4_compact_sld_has_no_hv_lv_bus_short_and_passes_audit(tmp_path: Path, bus_type: str):
    spec = {
        "title": f"A4 Compact {bus_type}",
        "sheet": {"width_mm": 297.0, "height_mm": 210.0},
        "voltage_levels": [
            {
                "name": "110kV",
                "bus": bus_type,
                "incomers": ["进线1", "进线2"],
                "transformers": ["1#主变", "2#主变"],
            },
            {
                "name": "35kV",
                "bus": "单母线",
                "feeders": ["出线1", "出线2"],
            },
        ],
    }
    out_dir = tmp_path / f"a4_{bus_type}"
    res = generate_electrical_sld_bundle(spec, out_dir)
    audit = res["sld_audit"]
    assert res["status"] == "passed", audit
    assert audit["status"] == "passed", audit
    assert audit["equipment_checks"]["detected_transformer_count"] == 2
    assert audit["connectivity_checks"]["cross_voltage_short_count"] == 0
    # Verify actual sheet geometry stays within A4 (297 x 210 mm)
    dxf_path = next(out_dir.glob("*.dxf"))
    doc = ezdxf.readfile(dxf_path)
    bus_ys = [float(e.dxf.start.y) for e in doc.modelspace().query('LINE[layer=="BUS"]')]
    assert max(bus_ys) < 200.0 and min(bus_ys) > 30.0


def test_p1_1_a4_three_level_sld_and_synthetic_short_circuit_audit(tmp_path: Path):
    spec3 = {
        "title": "A4 3-Level Double Bus SLD",
        "sheet": {"width_mm": 297.0, "height_mm": 210.0},
        "voltage_levels": [
            {
                "name": "110kV",
                "bus": "双母线",
                "incomers": ["进线1"],
                "transformers": ["1#主变"],
            },
            {
                "name": "35kV",
                "bus": "双母线",
                "transformers": ["2#主变"],
            },
            {
                "name": "10kV",
                "bus": "单母线",
                "feeders": ["出线1"],
            },
        ],
    }
    out_dir = tmp_path / "a4_3level"
    res = generate_electrical_sld_bundle(spec3, out_dir)
    assert res["status"] == "passed", res["sld_audit"]
    assert res["sld_audit"]["equipment_checks"]["detected_transformer_count"] == 2
    assert res["sld_audit"]["connectivity_checks"]["cross_voltage_short_count"] == 0

    # Inject a direct WIRE shorting top and bottom busbars inside their shared X span -> audit MUST fail
    dxf_path = next(out_dir.glob("*.dxf"))
    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()
    bus_lines = list(msp.query('LINE[layer=="BUS"]'))
    bus_ys = sorted({round(float(e.dxf.start.y), 2) for e in bus_lines})
    assert len(bus_ys) >= 3 and max(bus_ys) < 200.0
    shared_x = 0.5 * (max(float(e.dxf.start.x) for e in bus_lines) + min(float(e.dxf.end.x) for e in bus_lines))
    msp.add_line((shared_x, bus_ys[0]), (shared_x, bus_ys[-1]), dxfattribs={"layer": "WIRE"})
    shorted_dxf = tmp_path / "shorted.dxf"
    doc.saveas(shorted_dxf)

    short_audit = audit_electrical_sld(shorted_dxf, expected_transformers=2)
    assert short_audit["status"] == "failed"
    assert short_audit["connectivity_checks"]["cross_voltage_short_count"] >= 1
    assert any("cross_voltage_bus_short_circuit" in i for i in short_audit["connectivity_checks"]["issues"])


def test_p1_2_audit_detects_missing_main_transformers_despite_other_equip_circles(tmp_path: Path):
    spec_path = REPO_ROOT / "examples" / "electrical_sld_spec.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    out_dir = tmp_path / "std_sld"
    res = generate_electrical_sld_bundle(spec, out_dir)
    assert res["status"] == "passed"
    assert res["sld_audit"]["equipment_checks"]["detected_transformer_count"] == 2

    dxf_path = next(out_dir.glob("*.dxf"))
    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()
    bus_ys = sorted({round(float(e.dxf.start.y), 2) for e in msp.query('LINE[layer=="BUS"]')})
    lo_y, hi_y = bus_ys[0], bus_ys[-1]
    for ent in list(msp):
        if ent.dxftype() == "TEXT" or ent.dxf.layer not in {"EQUIP", "WIRE"}:
            continue
        if ent.dxftype() == "CIRCLE" and lo_y < float(ent.dxf.center.y) < hi_y:
            msp.delete_entity(ent)
        elif ent.dxftype() == "LINE":
            y0, y1 = float(ent.dxf.start.y), float(ent.dxf.end.y)
            if lo_y - 0.05 <= min(y0, y1) and max(y0, y1) <= hi_y + 0.05:
                msp.delete_entity(ent)

    missing_xfmr_dxf = tmp_path / "missing_xfmr.dxf"
    doc.saveas(missing_xfmr_dxf)

    audit = audit_electrical_sld(missing_xfmr_dxf, [("主变", 2)])
    assert audit["status"] == "failed"
    assert audit["equipment_checks"]["equip_circle_count"] >= 10
    assert audit["equipment_checks"]["detected_transformer_count"] == 0
    assert audit["equipment_checks"]["expected_transformer_count"] == 2
    assert any("missing_main_transformer_symbols" in i for i in audit["equipment_checks"]["issues"])


# ---------------------------------------------------------------------------
# P1-3: MINSERT array extraction, Studio marquee/click selection & surgical edit
# ---------------------------------------------------------------------------


def test_p1_3_minsert_extraction_marquee_and_surgical_single_cell_revision(tmp_path: Path):
    doc = ezdxf.new("R2010")
    doc.units = 4
    blk = doc.blocks.new("HOLE")
    blk.add_circle((0.0, 0.0), 6.0, dxfattribs={"layer": "HOLES"})
    ins = doc.modelspace().add_blockref(
        "HOLE",
        (0.0, 0.0),
        dxfattribs={"column_count": 2, "column_spacing": 200.0, "layer": "HOLES"},
    )
    ins_h = str(ins.dxf.handle).upper()
    src_dxf = tmp_path / "minsert.dxf"
    doc.saveas(src_dxf)

    # 1. Vector scene MUST emit both array cells with distinct cell tags `mc`
    scene = extract_dxf_vector_scene(src_dxf)
    circles = [p for p in scene["primitives"] if p["k"] == "circle"]
    assert len(circles) == 2
    assert {tuple(p["d"]) for p in circles} == {(0.0, 0.0, 6.0), (200.0, 0.0, 6.0)}
    assert {p["mc"] for p in circles} == {0, 1}

    # 2. Studio JS marquee & single-click bounds handle per-cell MINSERT selection
    node = shutil.which("node")
    if node:
        js_src = (
            files("cad_skill_core.web_assets")
            .joinpath("assets/studio/canvas-selection-and-scope.js")
            .read_text(encoding="utf-8")
        )
        # Extract primitiveBounds2D, hitTestMarquee2D, computeHandlesBounds2D via a tiny VM wrapper
        harness = tmp_path / "minsert_marquee.cjs"
        harness.write_text(
            "const assert = require('node:assert/strict');\n"
            f"const cadScene = {json.dumps(scene)};\n"
            "function selectablePrimitive2D(p) { return true; }\n"
            + js_src[js_src.index("function primitiveBounds2D"):js_src.index("function findClickedLegacyPin2D")]
            + f"""
const hit0 = hitTestMarquee2D(-15, -15, 15, 15);
assert.deepEqual(hit0, [{json.dumps(ins_h)}]);
const hitEmpty = hitTestMarquee2D(40, -15, 160, 15);
assert.deepEqual(hitEmpty, []);
const hitBoth = hitTestMarquee2D(-15, -15, 215, 15);
assert.deepEqual(hitBoth, [{json.dumps(ins_h)}]);
const b0 = computeHandlesBounds2D([{json.dumps(ins_h)}], {{x: 0, y: 0}});
assert.ok(b0 && b0.wx0 >= -10 && b0.wx1 <= 10, JSON.stringify(b0));
const b1 = computeHandlesBounds2D([{json.dumps(ins_h)}], {{x: 200, y: 0}});
assert.ok(b1 && b1.wx0 >= 190 && b1.wx1 <= 210, JSON.stringify(b1));
""",
            encoding="utf-8",
        )
        subprocess.run([node, str(harness)], check=True)

    # 3. `ask` mode MUST ask confirmation because cell 1 lies outside the marquee
    ask_res = execute_nl_region_revision(
        src_dxf,
        tmp_path / "out_ask",
        "把孔径改成 Φ18",
        region_box=[-15.0, -15.0, 15.0, 15.0],
        block_edit_mode="ask",
    )
    assert ask_res["mode"] == "block_scope_confirmation"
    assert ask_res["status"] == "confirmation_required"
    assert ask_res["block_reference_info"]["total_instances"] == 2
    assert ask_res["block_reference_info"]["unselected_array_cell_count"] == 1

    # 4. `single_instance` and `instance_only` resize ONLY x=0 -> Ø18, preserving x=200 at Ø12
    for mode in ("single_instance", "instance_only"):
        res = execute_nl_region_revision(
            src_dxf,
            tmp_path / f"out_{mode}",
            "把孔径改成 Φ18",
            region_box=[-15.0, -15.0, 15.0, 15.0],
            block_edit_mode=mode,
        )
        assert res["status"] == "applied"
        out_dxf = Path(res["output_path"])
        sc_after = extract_dxf_vector_scene(out_dxf)
        after_circles = sorted(tuple(p["d"]) for p in sc_after["primitives"] if p["k"] == "circle")
        assert after_circles == [(0.0, 0.0, 9.0), (200.0, 0.0, 6.0)]
        # Verify the out-of-box cell was preserved as an intact single-cell INSERT referencing HOLE
        doc_after = ezdxf.readfile(out_dxf)
        rem_inserts = [e for e in doc_after.modelspace() if e.dxftype() == "INSERT"]
        assert len(rem_inserts) == 1
        assert rem_inserts[0].dxf.name == "HOLE"
        assert abs(float(rem_inserts[0].dxf.insert.x) - 200.0) < 1e-4

    # 5. `block_definition` updates BOTH array cells to Ø18
    def_res = execute_nl_region_revision(
        src_dxf,
        tmp_path / "out_def",
        "把孔径改成 Φ18",
        region_box=[-15.0, -15.0, 15.0, 15.0],
        block_edit_mode="block_definition",
    )
    assert def_res["status"] == "applied"
    sc_def = extract_dxf_vector_scene(Path(def_res["output_path"]))
    def_circles = sorted(tuple(p["d"]) for p in sc_def["primitives"] if p["k"] == "circle")
    assert def_circles == [(0.0, 0.0, 9.0), (200.0, 0.0, 9.0)]


# ---------------------------------------------------------------------------
# P1-4: OCS -> WCS transform & Studio exact measurement
# ---------------------------------------------------------------------------


def test_p1_4_ocs_inverted_and_tilted_entities_transform_to_wcs_and_measure_exact(tmp_path: Path):
    doc = ezdxf.new("R2010")
    doc.units = 4
    msp = doc.modelspace()
    c_inv = msp.add_circle((-50.0, 0.0, 0.0), 5.0, dxfattribs={"extrusion": (0, 0, -1), "layer": "HOLES"})
    c_std = msp.add_circle((60.0, 0.0, 0.0), 5.0, dxfattribs={"layer": "HOLES"})
    a_inv = msp.add_arc(
        (-50.0, 10.0, 0.0), 5.0, start_angle=0.0, end_angle=90.0,
        dxfattribs={"extrusion": (0, 0, -1), "layer": "ARCS"},
    )
    p_inv = msp.add_lwpolyline([(-10.0, 0.0), (-20.0, 10.0)], dxfattribs={"extrusion": (0, 0, -1), "layer": "POLY"})
    t_inv = msp.add_text("NEGZ", dxfattribs={"insert": (-30.0, 5.0), "extrusion": (0, 0, -1), "layer": "TEXT"})
    s_inv = msp.add_solid(
        [(-5.0, 0.0), (-15.0, 0.0), (-5.0, 5.0), (-15.0, 5.0)],
        dxfattribs={"extrusion": (0, 0, -1), "layer": "SOLID"},
    )
    c_tilt = msp.add_circle((10.0, 20.0, 0.0), 5.0, dxfattribs={"extrusion": (0, 1, 1), "layer": "TILT"})

    dxf_path = tmp_path / "ocs_entities.dxf"
    doc.saveas(dxf_path)

    scene = extract_dxf_vector_scene(dxf_path)
    by_h = {p["h"]: p for p in scene["primitives"]}

    c_inv_h = str(c_inv.dxf.handle).upper()
    c_std_h = str(c_std.dxf.handle).upper()
    assert by_h[c_inv_h]["d"] == [50.0, 0.0, 5.0]
    assert by_h[c_std_h]["d"] == [60.0, 0.0, 5.0]
    assert "(50.0, 0.0)" in scene["entities_meta"][c_inv_h]["desc"]
    assert by_h[str(a_inv.dxf.handle).upper()]["d"] == [50.0, 10.0, 5.0, 90.0, 180.0]
    assert by_h[str(p_inv.dxf.handle).upper()]["pts"] == [[10.0, 0.0], [20.0, 10.0]]
    assert (by_h[str(t_inv.dxf.handle).upper()]["x"], by_h[str(t_inv.dxf.handle).upper()]["y"]) == (30.0, 5.0)
    assert [pt[0] for pt in by_h[str(s_inv.dxf.handle).upper()]["pts"]] == [5.0, 15.0, 15.0, 5.0]
    assert by_h[str(c_tilt.dxf.handle).upper()]["k"] == "poly"
    assert by_h[str(c_tilt.dxf.handle).upper()]["c"] is True

    # Studio StudioMeasurement MUST measure 10 mm between c_inv (50,0) and c_std (60,0), NOT 110 mm
    node = shutil.which("node")
    if node:
        measure_js = (
            files("cad_skill_core.web_assets").joinpath("assets/studio/measure.js").read_text(encoding="utf-8")
        )
        harness = tmp_path / "ocs_measure.cjs"
        harness.write_text(
            measure_js
            + "\nconst assert = require('node:assert/strict');\n"
            + f"const scene = {json.dumps(scene)};\n"
            + r"""
const tool = new StudioMeasurement(() => scene.primitives, p => p.l === "HOLES");
const cam = {scale: 2, panX: 0, panY: 200};
tool.start("distance", scene);
// Screen x = panX + wx * scale -> wx=50 => sx=100, wx=60 => sx=120; wy=0 => sy=200
assert.equal(tool.pick(100, 200, cam), true);
assert.equal(tool.pick(120, 200, cam), true);
assert.deepEqual(tool.points.map(p => [p.x, p.y]), [[50, 0], [60, 0]]);
assert.match(tool.readout(), /\b10 mm\b/);
""",
            encoding="utf-8",
        )
        subprocess.run([node, str(harness)], check=True)


# ---------------------------------------------------------------------------
# P1-5: sync_agent_skills.py symlink safety
# ---------------------------------------------------------------------------


def _load_sync_module():
    script_path = REPO_ROOT / "scripts" / "sync_agent_skills.py"
    spec = importlib.util.spec_from_file_location("sync_agent_skills_under_test", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="os.symlink unavailable")
def test_p1_5_sync_global_skill_roots_never_touches_symlink_targets(tmp_path: Path):
    mod = _load_sync_module()
    expected_names = [
        "cad-operations",
        *sorted(p.name for p in mod.COMPANIONS_SRC.iterdir() if p.is_dir() and (p / "SKILL.md").is_file()),
    ]
    assert len(expected_names) == 10

    # 1. Replace 9 live symlinks without touching their external target directories
    ext_root = tmp_path / "user_custom_skills"
    target_root = tmp_path / "agent_skills"
    ext_root.mkdir()
    target_root.mkdir()
    for name in expected_names:
        ext_dir = ext_root / name
        ext_dir.mkdir()
        (ext_dir / "CUSTOM_KEEP.txt").write_text(f"preserve-{name}", encoding="utf-8")
        try:
            os.symlink(ext_dir, target_root / name)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows unprivileged symlink creation unavailable (WinError 1314)")
            raise

    mod.sync_global_skill_roots([target_root])
    for name in expected_names:
        assert (ext_root / name / "CUSTOM_KEEP.txt").read_text(encoding="utf-8") == f"preserve-{name}"
        assert not (target_root / name).is_symlink()
        assert (target_root / name / "SKILL.md").is_file()

    # 2. Dangling symlink is replaced cleanly
    dangling_root = tmp_path / "dangling_root"
    dangling_root.mkdir()
    os.symlink(tmp_path / "does_not_exist", dangling_root / "cad-operations")
    mod.sync_global_skill_roots([dangling_root])
    assert not (dangling_root / "cad-operations").is_symlink()
    assert (dangling_root / "cad-operations" / "SKILL.md").is_file()

    # 3. Rollback restores original symlinks and preserves external targets
    rb_ext = tmp_path / "rb_ext"
    rb_root = tmp_path / "rb_root"
    rb_ext.mkdir()
    rb_root.mkdir()
    for name in expected_names:
        ext_dir = rb_ext / name
        ext_dir.mkdir()
        (ext_dir / "KEEP.txt").write_text(f"rb-{name}", encoding="utf-8")
        os.symlink(ext_dir, rb_root / name)

    def _fail_validator(_root: Path) -> None:
        raise RuntimeError("forced post-swap failure")

    with pytest.raises(RuntimeError, match="forced post-swap failure"):
        mod.sync_global_skill_roots([rb_root], post_swap_validator=_fail_validator)

    for name in expected_names:
        assert (rb_root / name).is_symlink()
        assert (rb_root / name).resolve() == (rb_ext / name).resolve()
        assert (rb_ext / name / "KEEP.txt").read_text(encoding="utf-8") == f"rb-{name}"
    assert not any(p.name.startswith((".stg-", ".bak-")) for p in rb_root.iterdir())


# ---------------------------------------------------------------------------
# P2-1 & P2-2b: XREF preview path rebasing & repo metadata count alignment
# ---------------------------------------------------------------------------


def test_p2_1_xref_preview_rebases_remaining_relative_xref_paths_across_directories(tmp_path: Path):
    refs = tmp_path / "refs"
    refs.mkdir()
    pump = refs / "Pump.dxf"
    wall = refs / "Wall.dxf"
    for p in (pump, wall):
        d = ezdxf.new("R2013", units=units.MM)
        d.modelspace().add_circle((0.0, 0.0), 10.0)
        d.saveas(p)

    host = tmp_path / "host.dxf"
    hdoc = ezdxf.new("R2013", units=units.MM)
    xref.attach(hdoc, block_name="Pump", filename="refs/Pump.dxf", insert=(0, 0))
    xref.attach(hdoc, block_name="Wall", filename="refs/Wall.dxf", insert=(50, 0))
    xref.attach(hdoc, block_name="WinWall", filename="refs\\Wall.dxf", insert=(80, 0))
    xref.attach(hdoc, block_name="AbsRef", filename="/opt/shared/Grid.dxf", insert=(100, 0))
    hdoc.saveas(host)

    out = tmp_path / "review" / "preview_bound.dxf"
    res = create_xref_preview(host, "Pump", pump, out)
    assert res["rebased_remaining_xrefs"]["Wall"] == {"from": "refs/Wall.dxf", "to": "../refs/Wall.dxf"}
    assert res["rebased_remaining_xrefs"]["WinWall"] == {"from": "refs\\Wall.dxf", "to": "..\\refs\\Wall.dxf"}
    assert "AbsRef" not in res["rebased_remaining_xrefs"]

    reopened = ezdxf.readfile(out)
    assert not reopened.blocks.get("Pump").block.is_xref
    wall_path = reopened.blocks.get("Wall").block.dxf.get("xref_path")
    assert wall_path == "../refs/Wall.dxf"
    assert (out.parent / wall_path).resolve() == wall.resolve()
    assert reopened.blocks.get("WinWall").block.dxf.get("xref_path") == "..\\refs\\Wall.dxf"
    assert reopened.blocks.get("AbsRef").block.dxf.get("xref_path") == "/opt/shared/Grid.dxf"


def test_p2_2b_repo_metadata_matches_registered_mcp_tool_count():
    meta_path = REPO_ROOT / ".github" / "repo-metadata.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    n_tools = len(TOOLS)
    assert f"({n_tools} MCP Tools + Studio)" in meta["description"]
    assert f"({n_tools} MCP Tools + Studio)" in meta["gh_cli_sync_command"]
    assert f"{n_tools}-Tool MCP Server" in meta["awesome_cad_agent_submission_markdown"]
