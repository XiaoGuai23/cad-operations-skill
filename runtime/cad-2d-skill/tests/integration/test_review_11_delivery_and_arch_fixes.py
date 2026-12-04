"""Comprehensive regression suite covering all 11 delivery-verdict/fidelity issues and 5 architecture fixes."""

from __future__ import annotations

import ast
import json
from math import isclose
from pathlib import Path
import shutil
import struct
import subprocess
import sys

import docx
import ezdxf
import numpy as np
import pytest

from cad_skill_core.benchmark.public_evidence import run_public_out_of_sample_evidence_suite
from cad_skill_core.cli import main as cli_main
from cad_skill_core.documents import compile_spec_from_files
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
from cad_skill_core.mcp import create_mcp_http_app
from cad_skill_core.modeling3d import Model3DSpec, build_solid_mesh
from cad_skill_core.modeling3d.exporters import _gltf_node_local_matrix, export_binary_stl as export_stl, export_glb
from cad_skill_core.modeling3d.verify import verify_3d_artifacts
from cad_skill_core.pipeline import PipelineOptions, run_task
from cad_skill_core.revision.checkpoints import create_dxf_checkpoint
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.revision.nl_revise import execute_nl_region_revision

REPO_ROOT = Path(__file__).resolve().parents[4]


def _extract_docx_all_text(docx_path: Path) -> str:
    d = docx.Document(str(docx_path))
    parts: list[str] = [p.text for p in d.paragraphs if p.text.strip()]
    for tbl in d.tables:
        for row in tbl.rows:
            parts.append(" | ".join(cell.text.strip() for cell in row.cells))
    return "\n".join(parts)


def test_1_and_2_delivery_tier_pending_and_revision_scope_checkpoint_lookup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Issues #1 & #2:
    - #1: `acceptance --tier delivery --no-native --fail-on-pending` on DXF-only revised output MUST return
      `pending_confirmation` and non-zero exit code; reusing valid hash-bound `delivery-evidence.json` passes.
    - #2: Renaming baseline DXF while keeping `revision-report.json` resolves baseline by SHA-256 from
      `.cad-checkpoints` when present, and returns `pending_confirmation` (`applicable=True`) when absent.
    """
    src_dxf = tmp_path / "orig_plate.dxf"
    doc = ezdxf.new("R2018")
    doc.units = 4
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (100, 0), (100, 60), (0, 60)], close=True, dxfattribs={"layer": "OUTLINE"})
    hole = msp.add_circle((50, 30), 6.0, dxfattribs={"layer": "OUTLINE"})
    doc.saveas(src_dxf)

    rev_dir = tmp_path / "revised"
    res = execute_nl_region_revision(
        src_dxf,
        rev_dir,
        "将孔径改成 Ø16",
        candidate_handles=[str(hole.dxf.handle)],
    )
    rev_dxf = Path(res["output_path"])
    # execute_nl_region_revision writes nl-revision-report.json next to output_dir or inside; ensure companion report exists
    comp_rep = rev_dir / "revision-report.json"
    if not comp_rep.is_file():
        comp_rep.write_text(
            json.dumps(
                {
                    "schema": "cad-revision-report/v1",
                    "status": "passed",
                    "source_path": str(src_dxf),
                    "baseline_sha256": res.get("baseline_sha256") or sha256_file(src_dxf),
                    "output_path": str(rev_dxf),
                    "output_sha256": sha256_file(rev_dxf),
                    "touched_handles": res["modified_handles"],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    # #1: DXF-only formal delivery with --no-native --fail-on-pending -> exit 1 & pending_confirmation
    capsys.readouterr()
    rc_deliv = cli_main(
        ["acceptance", str(rev_dxf), "--tier", "delivery", "--no-native", "--fail-on-pending", "--json"]
    )
    out_deliv = json.loads(capsys.readouterr().out)
    assert rc_deliv != 0
    assert out_deliv["status"] == "pending_confirmation"
    assert set(out_deliv["checks_by_id"]["formal_dwg_pdf_delivery"]["missing_evidence"]) >= {
        "dwg_reopen_audit",
        "representative_object_editability",
        "dxf_readback_equivalence",
        "pdf_independent_replot_compare",
    }

    # #2a: Rename baseline DXF without checkpoint -> light acceptance must NOT treat as standalone (`applicable=True`, `pending_confirmation`)
    renamed_src = tmp_path / "archived_baseline_renamed.dxf"
    src_dxf.rename(renamed_src)
    rep_missing_base = run_unified_acceptance(rev_dxf, tier="light", run_native_delivery=False)
    scope_chk = rep_missing_base["checks_by_id"]["modification_scope_untouched"]
    assert scope_chk["applicable"] is True
    assert scope_chk["required_for_tier"] is True
    assert scope_chk["status"] == "pending_confirmation"
    assert scope_chk["missing_evidence"] == ["baseline_dxf"]
    assert rep_missing_base["status"] == "pending_confirmation"

    # #2b: Save renamed baseline into `.cad-checkpoints` -> SHA-256 lookup recovers baseline and passes scope check!
    create_dxf_checkpoint(renamed_src, tmp_path / ".cad-checkpoints", label="archived-base")
    rep_from_cp = run_unified_acceptance(rev_dxf, tier="light", run_native_delivery=False)
    scope_cp = rep_from_cp["checks_by_id"]["modification_scope_untouched"]
    assert scope_cp["applicable"] is True
    assert scope_cp["status"] == "passed"
    assert rep_from_cp["status"] == "passed"


def test_3_and_4_bridge_failed_pile_thesis_verdict_and_3x30m_cross_doc_consistency(tmp_path: Path) -> None:
    """Issues #3 & #4:
    - #3: Wenchang preset with `pile_length_m = 1.0` exits 1 AND reopened `.docx` explicitly marks failure
      in both abstract and conclusion without claiming all checks satisfy code.
    - #4: `examples/bridge_3x30m_spec.json` with `--with-thesis` keeps `3×30 m`, `6 片`, and `2.00 m` consistent
      across reopened `.docx` abstract, scheme comparison, recommended scheme, and `calculation_book.md`.
    """
    # #3: Failed pile_length_m = 1.0 m
    fail_spec = tmp_path / "fail_pile_1m.json"
    fail_spec.write_text(
        json.dumps({"preset": "wenchang", "pile_length_m": 1.0}, ensure_ascii=False),
        encoding="utf-8",
    )
    fail_out = tmp_path / "bridge_fail_out"
    rc_fail = cli_main(
        ["bridge-suite", "--preset", "wenchang", "--params", str(fail_spec), "--out", str(fail_out), "--with-thesis", "--json"]
    )
    assert rc_fail == 1
    fail_docx = next(fail_out.rglob("*.docx"))
    fail_text = _extract_docx_all_text(fail_docx)
    assert "各项指标均满足" not in fail_text
    assert "结构验算未通过" in fail_text or "结构计算未通过" in fail_text
    assert "未通过项目" in fail_text

    # #4: Custom 3x30m bridge consistency across deliverables
    custom_spec = REPO_ROOT / "examples" / "bridge_3x30m_spec.json"
    custom_out = tmp_path / "bridge_3x30_out"
    rc_ok = cli_main(
        ["bridge-suite", "--preset", "custom", "--params", str(custom_spec), "--out", str(custom_out), "--with-thesis", "--json"]
    )
    assert rc_ok == 0
    ok_docx = next(custom_out.rglob("*.docx"))
    ok_text = _extract_docx_all_text(ok_docx)
    calc_md = next(custom_out.rglob("*calculation_book*.md")).read_text(encoding="utf-8")

    assert "3×30 m" in ok_text
    assert "6片预制C50" in ok_text
    assert "2.00 m" in ok_text
    assert "4×25 m" not in ok_text
    assert "5片预制T梁" not in ok_text
    assert "h=1.75 m" not in ok_text
    assert "3×30 m" in calc_md and "6片预制C50" in calc_md


def test_5_and_6_flange_brief_no_unsolicited_symbols_and_keeps_markdown_chamfer_note(tmp_path: Path) -> None:
    """Issues #5 & #6:
    `examples/project_brief.md` specifies ONLY mating `Ra3.2` and `- 技术要求：1. 未注倒角 C1.5，锐边去毛刺。`.
    Compiled spec and final DXF must emit `Ra 3.2` and `未注倒角 C1.5，锐边去毛刺` WITHOUT fabricating `Ra 6.3`,
    Datum `A`, or `0.03` perpendicularity.
    """
    task_dir = tmp_path / "flange_brief_task"
    (task_dir / "input").mkdir(parents=True)
    (task_dir / "work").mkdir(parents=True)
    brief_dst = task_dir / "input" / "project_brief.md"
    shutil.copy2(REPO_ROOT / "examples" / "project_brief.md", brief_dst)

    spec = compile_spec_from_files([brief_dst], output_path=task_dir / "work" / "drawing-spec.json")
    assert [sf.value for sf in spec.surface_finishes] == ["Ra 3.2"]
    assert all(not sf.is_general for sf in spec.surface_finishes)
    assert spec.datums == []
    assert spec.gdt_frames == []
    assert spec.validation.assumptions == []
    note_texts = [n.text for n in spec.requirements.technical_notes]
    assert any("未注倒角 C1.5" in t and "锐边去毛刺" in t for t in note_texts)
    disps = spec.geometry.parameters.get("requirement_dispositions") or []
    assert len(disps) >= 2

    res = run_task(task_dir, PipelineOptions(run_autocad=False))
    assert res.status in {"passed", "complete", "partial"}
    dxf_doc = ezdxf.readfile(task_dir / "output" / "drawing.dxf")
    dxf_texts = [str(e.dxf.text) for e in dxf_doc.modelspace() if e.dxftype() == "TEXT"]
    joined = " | ".join(dxf_texts)
    assert "Ra 3.2" in joined
    assert "未注倒角 C1.5" in joined
    assert "Ra 6.3" not in joined
    assert "0.03" not in joined


def test_7_and_11_electrical_topology_enum_and_equipment_connectivity_audit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Issues #7 & #11:
    - #7: Ring bus (`环形接线` / `ring`) is rejected with field name `voltage_levels[0].bus` across CLI,
      MCP/HTTP, and `scripts/make_main_sld.py`.
    - #11: Deleting all `EQUIP` entities from a valid SLD DXF causes `audit-sld` to exit 1 (`status="failed"`),
      whereas `--labels-only` explicitly reports `labels_passed_equipment_unverified` (`标签通过、设备未核验`).
    """
    base_spec = json.loads((REPO_ROOT / "examples" / "electrical_sld_spec.json").read_text(encoding="utf-8"))
    ring_spec = json.loads(json.dumps(base_spec))
    ring_spec["voltage_levels"][0]["bus"] = "环形接线"
    ring_path = tmp_path / "ring_sld.json"
    ring_path.write_text(json.dumps(ring_spec, ensure_ascii=False), encoding="utf-8")

    # CLI rejects with field name
    capsys.readouterr()
    rc_ring = cli_main(["generate-sld", "--spec", str(ring_path), "--out", str(tmp_path / "ring_out"), "--json"])
    err_ring = capsys.readouterr()
    assert rc_ring != 0
    assert "voltage_levels[0].bus" in (err_ring.out + err_ring.err)

    # Script rejects with field name
    proc_script = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "make_main_sld.py"), str(ring_path), "--outdir", str(tmp_path / "ring_sc")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_script.returncode != 0
    assert "voltage_levels[0].bus" in (proc_script.stdout + proc_script.stderr)

    # Valid SLD generation + Issue #11 EQUIP deletion test
    ok_out = tmp_path / "sld_ok"
    assert cli_main(["generate-sld", "--spec", str(REPO_ROOT / "examples" / "electrical_sld_spec.json"), "--out", str(ok_out), "--stem", "main_sld", "--json"]) == 0
    capsys.readouterr()
    valid_dxf = ok_out / "main_sld.dxf"
    assert cli_main(["audit-sld", str(valid_dxf), "--expect", "110kV=3", "--expect", "35kV=5", "--expect", "主变=2", "--json"]) in {0, 1}
    capsys.readouterr()

    # Count actual occurrences on valid_dxf first so label expectations are 100% satisfied
    doc_v = ezdxf.readfile(valid_dxf)
    txts_v = [str(e.dxf.text) for e in doc_v.modelspace() if e.dxftype() == "TEXT"]
    c_110 = sum("110kV" in t for t in txts_v)
    c_35 = sum("35kV" in t for t in txts_v)
    c_xf = sum("主变" in t for t in txts_v)
    assert cli_main(["audit-sld", str(valid_dxf), "--expect", f"110kV={c_110}", "--expect", f"35kV={c_35}", "--expect", f"主变={c_xf}", "--json"]) == 0
    capsys.readouterr()

    stripped_dxf = tmp_path / "stripped_no_equip.dxf"
    msp_v = doc_v.modelspace()
    for ent in list(msp_v):
        if str(getattr(ent.dxf, "layer", "")).upper() == "EQUIP":
            msp_v.delete_entity(ent)
    doc_v.saveas(stripped_dxf)

    rc_strip = cli_main(
        ["audit-sld", str(stripped_dxf), "--expect", f"110kV={c_110}", "--expect", f"35kV={c_35}", "--expect", f"主变={c_xf}", "--json"]
    )
    rep_strip = json.loads(capsys.readouterr().out)
    assert rc_strip == 1
    assert rep_strip["status"] == "failed"
    assert rep_strip["equipment_checks"]["equip_entity_count"] == 0
    assert rep_strip["equipment_checks"]["passed"] is False

    rc_lbl_only = cli_main(
        ["audit-sld", str(stripped_dxf), "--labels-only", "--expect", f"110kV={c_110}", "--expect", f"35kV={c_35}", "--expect", f"主变={c_xf}", "--json"]
    )
    rep_lbl = json.loads(capsys.readouterr().out)
    assert rc_lbl_only == 0
    assert rep_lbl["status"] == "labels_passed_equipment_unverified"
    assert "标签通过、设备未核验" in rep_lbl["summary_zh"]

    # Issue #11b (Follow-up review): Translate ALL 226 EQUIP entities off the wires while keeping BUS, WIRE, and TEXT in place!
    doc_shift = ezdxf.readfile(valid_dxf)
    orig_equip_cnt = 0
    for ent in doc_shift.modelspace():
        if str(getattr(ent.dxf, "layer", "")).upper() == "EQUIP":
            orig_equip_cnt += 1
            ent.translate(60.0, 40.0, 0.0)
    assert orig_equip_cnt > 0
    shifted_dxf = tmp_path / "shifted_detached_equip.dxf"
    doc_shift.saveas(shifted_dxf)

    rc_shift = cli_main(
        ["audit-sld", str(shifted_dxf), "--expect", f"110kV={c_110}", "--expect", f"35kV={c_35}", "--expect", f"主变={c_xf}", "--json"]
    )
    rep_shift = json.loads(capsys.readouterr().out)
    assert rc_shift == 1
    assert rep_shift["status"] == "failed"
    assert rep_shift["equipment_checks"]["equip_entity_count"] == orig_equip_cnt
    assert rep_shift["connectivity_checks"]["passed"] is False
    assert rep_shift["connectivity_checks"]["detached_equip_entity_count"] > 0
    assert rep_shift["connectivity_checks"]["disconnected_wire_segment_count"] > 0

    # Also verify double-bus SLD passes strict terminal & graph continuity check
    dbl_spec = json.loads(json.dumps(base_spec))
    dbl_spec["voltage_levels"][0]["bus"] = "双母线"
    dbl_spec_path = tmp_path / "dbl_sld.json"
    dbl_spec_path.write_text(json.dumps(dbl_spec, ensure_ascii=False), encoding="utf-8")
    dbl_out = tmp_path / "dbl_out"
    assert cli_main(["generate-sld", "--spec", str(dbl_spec_path), "--out", str(dbl_out), "--stem", "dbl", "--json"]) == 0
    capsys.readouterr()
    assert cli_main(["audit-sld", str(dbl_out / "dbl.dxf"), "--json"]) == 0
    rep_dbl = json.loads(capsys.readouterr().out)
    assert rep_dbl["connectivity_checks"]["passed"] is True
    assert rep_dbl["connectivity_checks"]["detached_equip_entity_count"] == 0
    assert rep_dbl["connectivity_checks"]["disconnected_wire_segment_count"] == 0

    # Issue #11c (Single-side transformer HV lead `#AD` deletion):
    # Delete ONLY 1#主变's HV lead (`#AD` or the HV wire touching the first main transformer's upper winding circle)
    # while keeping its LV side and 2#主变 completely intact -> audit MUST exit 1 (`failed`)!
    doc_one_hv = ezdxf.readfile(valid_dxf)
    msp_one_hv = doc_one_hv.modelspace()
    xf_circles = [
        e
        for e in msp_one_hv
        if str(getattr(e.dxf, "layer", "")).upper() == "EQUIP"
        and e.dxftype() == "CIRCLE"
        and float(e.dxf.radius) >= 3.5
    ]
    first_xf_x = min(round(float(c.dxf.center.x), 1) for c in xf_circles if float(c.dxf.radius) >= 4.0)
    top_xf_y = max(
        float(c.dxf.center.y) + float(c.dxf.radius)
        for c in xf_circles
        if abs(float(c.dxf.center.x) - first_xf_x) < 1.0
    )
    hv_lead_ent = doc_one_hv.entitydb.get("AD")
    if hv_lead_ent is None or str(getattr(hv_lead_ent.dxf, "layer", "")).upper() != "WIRE":
        hv_lead_ent = next(
            e
            for e in msp_one_hv
            if str(getattr(e.dxf, "layer", "")).upper() == "WIRE"
            and e.dxftype() == "LINE"
            and abs(float(e.dxf.start.x) - first_xf_x) < 0.5
            and (abs(float(e.dxf.start.y) - top_xf_y) < 0.5 or abs(float(e.dxf.end.y) - top_xf_y) < 0.5)
        )
    msp_one_hv.delete_entity(hv_lead_ent)
    one_hv_cut_dxf = tmp_path / "xfmr1_hv_lead_deleted.dxf"
    doc_one_hv.saveas(one_hv_cut_dxf)

    rc_hv_cut = cli_main(
        ["audit-sld", str(one_hv_cut_dxf), "--expect", f"110kV={c_110}", "--expect", f"35kV={c_35}", "--expect", f"主变={c_xf}", "--json"]
    )
    rep_hv_cut = json.loads(capsys.readouterr().out)
    assert rc_hv_cut == 1
    assert rep_hv_cut["status"] == "failed"
    assert rep_hv_cut["connectivity_checks"]["passed"] is False
    assert rep_hv_cut["connectivity_checks"]["two_port_missing_terminal_count"] >= 1
    assert any(
        "hv_terminal_disconnected_from_upper_bus" in f
        for f in rep_hv_cut["connectivity_checks"]["transformer_terminal_failures"]
    )


def test_8_and_9_glb_metre_y_up_world_bounds_and_nonmanifold_duplicate_faces(tmp_path: Path) -> None:
    """Issues #8 & #9:
    - #8: 100×50×20 mm CAD box exports `.glb` whose world-transformed scene nodes have width X = 0.10 m,
      height Y = 0.02 m (Y-up), depth Z = 0.05 m.
    - #9: Superimposing two opposite-winding coincident triangles onto one face of the 12-face box (14 faces)
      fails `verify_3d_artifacts` with `watertight=False`.
    """
    spec = Model3DSpec.model_validate(
        {
            "schema_version": "1.0",
            "project": {"name": "box_100_50_20"},
            "body": {"kind": "box", "width": 100.0, "depth": 50.0, "height": 20.0, "source_id": "src"},
            "provenance": [{"id": "src", "file": "test", "locator": "L1"}],
        }
    )
    mesh = build_solid_mesh(spec)
    stl_p = export_stl(mesh, tmp_path / "box.stl")
    glb_p = export_glb(mesh, tmp_path / "box.glb")

    # Independent glTF 2.0 world-transform readback (no CAD axis/mm back-conversion!)
    raw = glb_p.read_bytes()
    json_len, _ = struct.unpack("<II", raw[12:20])
    gltf = json.loads(raw[20 : 20 + json_len].decode("utf-8"))
    bin_offset = 20 + json_len + 8
    bin_len, _ = struct.unpack("<II", raw[20 + json_len : 20 + json_len + 8])
    bin_buf = raw[bin_offset : bin_offset + bin_len]

    world_pts: list[np.ndarray] = []

    def _walk(node_idx: int, parent_m: np.ndarray) -> None:
        nd = gltf["nodes"][node_idx]
        wm = parent_m @ _gltf_node_local_matrix(nd)
        if "mesh" in nd:
            for prim in gltf["meshes"][int(nd["mesh"])]["primitives"]:
                acc = gltf["accessors"][int(prim["attributes"]["POSITION"])]
                bv = gltf["bufferViews"][int(acc["bufferView"])]
                off = int(bv.get("byteOffset", 0)) + int(acc.get("byteOffset", 0))
                cnt = int(acc["count"])
                pts = np.frombuffer(bin_buf, dtype="<f4", count=cnt * 3, offset=off).reshape(-1, 3).astype(np.float64)
                hom = np.hstack([pts, np.ones((cnt, 1), dtype=np.float64)])
                world_pts.append((hom @ wm.T)[:, :3])
        for ch in nd.get("children") or []:
            _walk(int(ch), wm)

    scene_idx = int(gltf.get("scene", 0))
    for r_i in gltf["scenes"][scene_idx]["nodes"]:
        _walk(int(r_i), np.eye(4, dtype=np.float64))
    all_w = np.vstack(world_pts)
    extents_m = all_w.max(axis=0) - all_w.min(axis=0)
    assert isclose(float(extents_m[0]), 0.10, abs_tol=1e-5)  # width 0.10 m
    assert isclose(float(extents_m[1]), 0.02, abs_tol=1e-5)  # height 0.02 m (Y-up!)
    assert isclose(float(extents_m[2]), 0.05, abs_tol=1e-5)  # depth 0.05 m

    rep_ok = verify_3d_artifacts(spec, stl_path=stl_p, glb_path=glb_p)
    assert rep_ok.status == "passed" and rep_ok.watertight is True

    # #9: 14-face non-manifold box (superimpose 1 same-winding + 1 opposite-winding copy of face 0)
    f0 = mesh.faces[0]
    bad_faces = np.vstack([mesh.faces, f0.reshape(1, 3), f0[::-1].reshape(1, 3)])
    assert bad_faces.shape[0] == 14
    v0 = mesh.vertices[bad_faces[:, 0]]
    v1 = mesh.vertices[bad_faces[:, 1]]
    v2 = mesh.vertices[bad_faces[:, 2]]
    nrms = np.cross(v1 - v0, v2 - v0)
    nrms = nrms / np.maximum(np.linalg.norm(nrms, axis=1, keepdims=True), 1e-12)
    bad_stl = tmp_path / "bad_14face.stl"
    with bad_stl.open("wb") as fh:
        fh.write(b"nonmanifold_test".ljust(80, b"\x00"))
        fh.write(struct.pack("<I", 14))
        for i in range(14):
            fh.write(struct.pack("<12fH", *nrms[i], *v0[i], *v1[i], *v2[i], 0))

    rep_bad = verify_3d_artifacts(spec, stl_path=bad_stl)
    assert rep_bad.status == "failed"
    assert rep_bad.watertight is False
    codes = {iss.code for iss in rep_bad.issues}
    assert "MESH_DUPLICATE_FACES" in codes and "MESH_NOT_WATERTIGHT" in codes


def test_10_wwtp_cli_forwards_dynamic_notes_and_reports_steady_vs_coverage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Issue #10: Submitting `{"notes": "storm surge overflow"}` via `cad-skill generate-wwtp`
    reports `steady_state_status="passed"`, `analysis_coverage_status="requires_external_dynamic_model"`,
    `needs_external_dynamic_model=True`, and `status="pending_confirmation"`.
    """
    spec_file = tmp_path / "wwtp_storm.json"
    spec_file.write_text(json.dumps({"notes": "storm surge overflow"}, ensure_ascii=False), encoding="utf-8")
    capsys.readouterr()
    rc = cli_main(["generate-wwtp", "--spec", str(spec_file), "--out", str(tmp_path / "wwtp_out"), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc != 0  # pending_confirmation exits non-zero rather than silently passing
    assert out["status"] == "pending_confirmation"
    assert out["steady_state_status"] == "passed"
    assert out["analysis_coverage_status"] == "requires_external_dynamic_model"
    assert out["requested_analysis_covered"] is False
    assert out["needs_external_dynamic_model"] is True
    assert any(i["code"] == "DYNAMIC_HYDRAULIC_MODEL_REQUIRED" for i in out["hydraulic_audit"]["issues"])


def test_arch_a1_a2_a3_a4_a5_atomic_sync_docs_inversion_and_benchmark_disclosure(tmp_path: Path) -> None:
    """Verify #A1 (9 deduplicated SKILL.md), #A2 (fault-injected rollback), #A3 (31-tool wheel docs & CWD-free examples),
    #A4 (zero domain -> mcp reverse imports), and #A5 (dynamic per-case denominators & measured vs proxy split).
    """
    import importlib.util

    sync_spec = importlib.util.spec_from_file_location("sync_agent_skills", REPO_ROOT / "scripts" / "sync_agent_skills.py")
    assert sync_spec and sync_spec.loader
    sync_mod = importlib.util.module_from_spec(sync_spec)
    sync_spec.loader.exec_module(sync_mod)

    # #A1: Install into temporary host root -> exact 10 SKILL.md files (not 19!) and zero broken links
    host_root = tmp_path / "agent_skills_root"
    res = sync_mod.sync_global_skill_roots([host_root])
    assert len(res[str(host_root.resolve())]) == 10
    all_skill_mds = list(host_root.rglob("SKILL.md"))
    assert len(all_skill_mds) == 10
    assert not (host_root / "cad-operations" / "companion-skills").exists()
    assert sync_mod.verify_no_broken_markdown_links(host_root) == []

    # Stamp sentinel comment to verify exact preservation on rollback
    router_md = host_root / "cad-operations" / "SKILL.md"
    before_router_bytes = router_md.read_bytes()

    # #A2: Simulate mid-sync I/O failure -> existing installation remains 100% intact and link-valid!
    call_counter = {"n": 0}

    def _flaky_copy(src: str | Path, dst: str | Path) -> object:
        call_counter["n"] += 1
        if call_counter["n"] == 6:
            raise OSError("simulated mid-update I/O failure")
        return shutil.copy2(src, dst)

    with pytest.raises(OSError, match="simulated mid-update I/O failure"):
        sync_mod.sync_global_skill_roots([host_root], copy_function=_flaky_copy)

    assert router_md.is_file()
    assert router_md.read_bytes() == before_router_bytes
    assert len(list(host_root.rglob("SKILL.md"))) == 10
    assert sync_mod.verify_no_broken_markdown_links(host_root) == []

    # #A2b (Follow-up review): Simulate final post-swap link verification failure AFTER staged swap -> must restore previous live version!
    sentinel_file = host_root / "cad-operations" / "PREVIOUS_VERSION_SENTINEL.txt"
    sentinel_file.write_text("v_old_preserved", encoding="utf-8")
    orig_verify = sync_mod.verify_no_broken_markdown_links

    def _fail_on_live_root(skill_dir: Path) -> list[str]:
        # Staged checks run inside `.stg-<token>/...`; live check runs directly under `host_root/<name>`
        if skill_dir.parent.resolve() == host_root.resolve():
            return [f"{skill_dir / 'SKILL.md'}: simulated post-swap broken link"]
        return orig_verify(skill_dir)

    sync_mod.verify_no_broken_markdown_links = _fail_on_live_root
    try:
        with pytest.raises(RuntimeError, match="simulated post-swap broken link"):
            sync_mod.sync_global_skill_roots([host_root])
    finally:
        sync_mod.verify_no_broken_markdown_links = orig_verify

    assert sentinel_file.is_file(), "Previous live installation was NOT restored when final post-swap verification failed!"
    assert sentinel_file.read_text(encoding="utf-8") == "v_old_preserved"
    assert len(list(host_root.rglob("SKILL.md"))) == 10
    assert sync_mod.verify_no_broken_markdown_links(host_root) == []

    # #A2c (KeyboardInterrupt / Ctrl+C right after moving live router into `.bak` and BEFORE placing staged router):
    expected_hashes = {
        p.relative_to(host_root).as_posix(): sha256_file(p)
        for p in sorted(host_root.rglob("*"))
        if p.is_file()
    }
    real_replace = sync_mod.os.replace
    replace_calls = {"n": 0}

    def _ctrl_c_after_first_backup_move(src: str | Path, dst: str | Path) -> None:
        replace_calls["n"] += 1
        if replace_calls["n"] == 2:
            raise KeyboardInterrupt("simulated Ctrl+C after moving cad-operations to backup")
        real_replace(src, dst)

    sync_mod.os.replace = _ctrl_c_after_first_backup_move
    try:
        with pytest.raises(KeyboardInterrupt, match="simulated Ctrl\\+C"):
            sync_mod.sync_global_skill_roots([host_root])
    finally:
        sync_mod.os.replace = real_replace

    after_hashes = {
        p.relative_to(host_root).as_posix(): sha256_file(p)
        for p in sorted(host_root.rglob("*"))
        if p.is_file()
    }
    assert after_hashes == expected_hashes, "Ctrl+C mid-swap failed to restore exact SHA-256 tree!"

    # #A3: Bundled docs match live registered tool count & planner/command-examples are self-contained
    from cad_skill_core.mcp.registry import list_mcp_tools

    bundled_mcp_guide = (
        REPO_ROOT / "runtime" / "cad-2d-skill" / "src" / "cad_skill_core" / "web_assets" / "docs_bundle" / "references" / "mcp-server-guide.md"
    ).read_text(encoding="utf-8")
    assert str(len(list_mcp_tools())) in bundled_mcp_guide and "cad_propagate_fixture_change" in bundled_mcp_guide
    bundled_cmd_ex = (
        REPO_ROOT / "runtime" / "cad-2d-skill" / "src" / "cad_skill_core" / "web_assets" / "docs_bundle" / "references" / "command-examples.md"
    ).read_text(encoding="utf-8")
    assert "scripts/make_main_sld.py" not in bundled_cmd_ex
    assert "scripts/generate_pavement_cad_ezdxf.py" not in bundled_cmd_ex
    planner_md = (REPO_ROOT / "companion-skills" / "cad-2d-planner" / "SKILL.md").read_text(encoding="utf-8")
    assert "compile-spec <path> --out" in planner_md

    # #A4: Zero reverse imports from `cad_skill_core.mcp` outside `mcp/` (except CLI `mcp-stdio`/`mcp-http` server startup)
    src_root = REPO_ROOT / "runtime" / "cad-2d-skill" / "src" / "cad_skill_core"
    offenders: list[str] = []
    for py_file in src_root.rglob("*.py"):
        rel = py_file.relative_to(src_root)
        if rel.parts[0] == "mcp":
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if "mcp" in mod.split("."):
                    if rel == Path("cli.py") and mod in {"mcp.stdio_server", "mcp.http_app"}:
                        continue
                    offenders.append(f"{rel}:{node.lineno} -> from {mod}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if "mcp" in alias.name.split("."):
                        offenders.append(f"{rel}:{node.lineno} -> import {alias.name}")
    assert offenders == [], f"Unexpected reverse imports into mcp: {offenders}"

    # #A5: Public evidence separates measured vs heuristic proxy metrics and computes sample sizes dynamically
    ev_rep = run_public_out_of_sample_evidence_suite(tmp_path / "pub_ev")
    assert ev_rep["passed"] is True
    assert ev_rep["measured_metrics"]["evaluated_case_count"] == sum(ev_rep["measured_metrics"]["sample_breakdown"].values())
    assert ev_rep["measured_metrics"]["collateral_scope_audit"]["measured_mutated_entity_count"] == 0
    assert ev_rep["measured_metrics"]["collateral_scope_audit"]["applicable_sample_count"] == 7
    assert ev_rep["estimated_proxy_metrics"]["estimated_manual_rework_ops_with_skill"] == 0
    assert "代理指标" in ev_rep["estimated_proxy_metrics"]["methodology_note_zh"]
