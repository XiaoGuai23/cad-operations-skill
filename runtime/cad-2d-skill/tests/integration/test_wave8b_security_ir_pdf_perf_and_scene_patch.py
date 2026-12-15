"""Wave 8B integration & regression tests:
- Round 9 Track B P0/P1/P2 security, DXF anti-bomb, `.scr` validator, acceptance freshness,
  delivery header/stream verification, Feature IR corner & `$DIMLFAC`, Redline PDF (`BI..EI`,
  old->new diameter, negation/conditional, rotated Form XObject), PaperSpace/CTB/XREF fidelity,
  MCP session/policy/rollback/422 hardening, and Studio 2.0 JS fixes (`JS-1/2/3`).
- Performance optimizations: Opt-O1a (`read_dxf_readonly_cached` + `readonly_dxf_parse_scope`),
  Opt-O4 (state-diffed & batched vector PDF export), Opt-O5 (`spatial_index.js` bundled in Studio + LOD).
- Flagship innovations: `cad-scene-patch/v1` (`compute_vector_scene_patch`, `/api/v1/tasks/grip-edit`,
  `applyScenePatch2D`) and `cad-pdf-stream-digest/v1` (`compute_pdf_stream_digest`).
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any

import ezdxf
from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
    TextStringObject,
)
import pytest

from cad_skill_core.cad_drivers.delivery_evidence import (
    ALL_FORMAL_DELIVERY_CHECKS,
    DELIVERY_EVIDENCE_SCHEMA,
    compute_pdf_stream_digest,
    verify_delivery_evidence_freshness,
)
from cad_skill_core.cad_drivers.live_draw import (
    _ps_str,
    build_com_replay_script,
    live_draw_journal,
)
from cad_skill_core.cad_drivers.live_session import (
    _escape_ps_single_quoted,
    probe_live_cad_session,
)
from cad_skill_core.cad_drivers.native_ops import validate_3dsolid_script_allowlist
from cad_skill_core.cad_drivers.vector_pdf_delivery import (
    MM_TO_PT,
    _extract_pdf_page_painted_styles,
    export_dxf_vector_pdf_with_ctb,
    run_opensource_vector_delivery_verification,
    verify_pdf_ctb_plot_styles,
)
from cad_skill_core.dxf_safety import (
    DXFBombError,
    _READONLY_DXF_CACHE,
    _READONLY_DXF_CACHE_LOCK,
    inspect_dxf_safety_limits,
    safe_readfile,
)
from cad_skill_core.inspection.unified_acceptance import (
    run_unified_acceptance,
    verify_acceptance_report_freshness,
)
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.mcp.studio_ui import build_studio_csp_header, render_studio_html
from cad_skill_core.rendering.vector_scene import (
    compute_vector_scene_patch,
    extract_dxf_vector_scene,
)
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.revision.ir_engine import StructuredRevisionIR, execute_revision_ir
from cad_skill_core.revision.nl_revise import execute_nl_region_revision
from cad_skill_core.revision.redline_pdf import (
    _infer_ledger_checks_for_comment,
    _parse_pdf_page_graphics,
    create_redline_pdf_from_dxf,
    run_redline_pdf_to_closeout,
)


def _find_node_binary() -> str | None:
    found = shutil.which("node")
    if found:
        return found
    mac_fallback = Path("/Volumes/WD SSD 1TB/AI-Storage/Applications/ChatGPT.app/Contents/Resources/node")
    if mac_fallback.is_file():
        return str(mac_fallback)
    return None


def _make_clean_part_dxf(
    path: Path,
    *,
    dimlfac: float = 1.0,
    corner_xy: tuple[float, float] = (150.0, 50.0),
) -> dict[str, str]:
    doc = ezdxf.new("R2018")
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    doc.header["$DIMLFAC"] = float(dimlfac)
    doc.layers.add("OUTLINE", color=7, lineweight=50)
    doc.layers.add("DIM", color=3, lineweight=18)
    msp = doc.modelspace()
    cx, cy = corner_xy
    frame = msp.add_lwpolyline(
        [(0.0, 0.0), (420.0, 0.0), (420.0, 297.0), (0.0, 297.0)],
        close=True,
        dxfattribs={"layer": "OUTLINE"},
    )
    l1 = msp.add_line((cx - 80.0, cy), (cx, cy), dxfattribs={"layer": "OUTLINE"})
    l2 = msp.add_line((cx, cy), (cx, cy + 80.0), dxfattribs={"layer": "OUTLINE"})
    c1 = msp.add_circle((100.0, 150.0), 6.0, dxfattribs={"layer": "OUTLINE"})
    t1 = msp.add_text("技术要求: 未注公差按 GB/T 1804-m", dxfattribs={"layer": "DIM", "height": 3.5})
    t1.set_placement((20.0, 20.0))
    doc.saveas(path)
    return {
        "frame": str(frame.dxf.handle).upper(),
        "l1": str(l1.dxf.handle).upper(),
        "l2": str(l2.dxf.handle).upper(),
        "c1": str(c1.dxf.handle).upper(),
        "t1": str(t1.dxf.handle).upper(),
    }


def _make_dense_grid_dxf(path: Path, n_lines: int) -> Path:
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    doc.layers.add("OUTLINE", color=7, lineweight=50)
    doc.layers.add("AXIS", color=1, lineweight=18, linetype="CENTER")
    doc.layers.add("HIDDEN", color=4, lineweight=25, linetype="DASHED")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "OUTLINE"})
    lyrs = ("OUTLINE", "AXIS", "HIDDEN")
    for i in range(n_lines):
        x = 15.0 + (i % 100) * 3.8
        y = 15.0 + (i // 100) * 4.5
        msp.add_line((x, y), (x + 2.6, y + 1.8), dxfattribs={"layer": lyrs[i % 3]})
    doc.saveas(path)
    return path


def test_r9_p0_5_scr_validator_blocks_whitespace_breakout_and_new_dangerous_commands(tmp_path: Path) -> None:
    """R9-P0-5: Block double-space, tab, trailing-space prompt breakouts and newly denylisted AutoCAD commands."""
    malicious_payloads = [
        "-LAYER _M L1  SECURELOAD 0  CUILOAD evil.cuix\n._QSAVE\n_QUIT _Y\n",
        "-LAYER _M L1  DELAY 99999999\n._QSAVE\n_QUIT _Y\n",
        "-LAYER _M L1  W evil.dwg  0,0,0 _ALL\n._QSAVE\n_QUIT _Y\n",
        "-LAYER _M L1  EXPORTPDF  ETRANSMIT  MENULOAD evil.mnu\n._QSAVE\n_QUIT _Y\n",
        "_EXTRUDE L  10 0  SECURELOAD 0\n._QSAVE\n_QUIT _Y\n",
        "_UNITS 2 4  UNDEFINE QUIT\n._QSAVE\n_QUIT _Y\n",
        "_BOX 0,0,0 10,10,10  \n._QSAVE\n_QUIT _Y\n",
        "-LAYER\t_M\tL1\t\tSECURELOAD\t0\n._QSAVE\n_QUIT _Y\n",
    ]
    for content in malicious_payloads:
        with pytest.raises(ValueError):
            validate_3dsolid_script_allowlist(content)

    normalized_text = validate_3dsolid_script_allowlist(
        '-LAYER _M PART_BODY _C 7 PART_BODY \n_BOX 0,0,0 50,40,20\n_.SAVEAS\n2018\n"model3d.dwg"\n_QUIT _Y\n'
    )
    assert "  " not in normalized_text
    assert "\t" not in normalized_text
    assert "_.SAVEAS" in normalized_text


def test_r9_p0_3_4_and_p1_8_dxf_safety_and_live_driver_guards(tmp_path: Path) -> None:
    """R9-P0-3, R9-P0-4, R9-P1-8, R9-P2-1a: Block layout-prefix bombs, code-3 decoys, DIMENSION fanout, poly bombs."""
    # 1. `*MODEL_SPACE_BOMB` cyclic block reference
    p_ms_cycle = tmp_path / "bomb_ms_cycle.dxf"
    doc = ezdxf.new("R2018")
    blk = doc.blocks.new("*MODEL_SPACE_BOMB")
    blk.add_blockref("*MODEL_SPACE_BOMB", (0, 0))
    doc.modelspace().add_blockref("*MODEL_SPACE_BOMB", (0, 0))
    doc.saveas(p_ms_cycle)
    with pytest.raises(DXFBombError, match="cyclic"):
        inspect_dxf_safety_limits(p_ms_cycle)

    # 2. `*MODEL_SPACE_MID/LEAF` nested MINSERT array bomb (ASCII & Binary DXF)
    p_ms_minsert = tmp_path / "bomb_ms_minsert.dxf"
    doc2 = ezdxf.new("R2018")
    b_leaf = doc2.blocks.new("*MODEL_SPACE_LEAF")
    b_leaf.add_line((0, 0), (1, 1))
    b_mid = doc2.blocks.new("*MODEL_SPACE_MID")
    ins_mid = b_mid.add_blockref("*MODEL_SPACE_LEAF", (0, 0))
    ins_mid.dxf.row_count = 50
    ins_mid.dxf.column_count = 50
    ins_root = doc2.modelspace().add_blockref("*MODEL_SPACE_MID", (0, 0))
    ins_root.dxf.row_count = 50
    ins_root.dxf.column_count = 50
    doc2.saveas(p_ms_minsert)
    with pytest.raises(DXFBombError, match="MINSERT"):
        inspect_dxf_safety_limits(p_ms_minsert)

    p_ms_bin = tmp_path / "bomb_ms_minsert_bin.dxf"
    with p_ms_bin.open("wb") as fh:
        doc2.write(fh, fmt="bin")
    with pytest.raises(DXFBombError, match="MINSERT"):
        inspect_dxf_safety_limits(p_ms_bin)

    # 3. Group-code `3` decoy before group-code `2` in `BLOCK` header
    p_code3_decoy = tmp_path / "bomb_code3_decoy.dxf"
    doc3 = ezdxf.new("R2018")
    b_cyc = doc3.blocks.new("CYCLE_BLK")
    b_cyc.add_blockref("CYCLE_BLK", (0, 0))
    doc3.modelspace().add_blockref("CYCLE_BLK", (0, 0))
    doc3.saveas(p_code3_decoy)
    raw_lines = p_code3_decoy.read_text(encoding="utf-8").splitlines()
    mutated: list[str] = []
    i = 0
    while i < len(raw_lines):
        if (
            i + 3 < len(raw_lines)
            and raw_lines[i].strip() == "0"
            and raw_lines[i + 1].strip() == "BLOCK"
        ):
            mutated.extend([raw_lines[i], raw_lines[i + 1], "  3", "DECOY_NAME"])
            i += 2
            continue
        mutated.append(raw_lines[i])
        i += 1
    p_code3_decoy.write_text("\n".join(mutated) + "\n", encoding="utf-8")
    with pytest.raises(DXFBombError, match="cyclic"):
        safe_readfile(p_code3_decoy)

    # 4. DIMENSION anonymous `*D` block fan-out (`500 * 500 = 250,000 > 100,000`)
    p_dim_fanout = tmp_path / "bomb_dim_fanout.dxf"
    doc4 = ezdxf.new("R2018")
    d_blk = doc4.blocks.new("*D999")
    for k in range(500):
        d_blk.add_line((0, 0), (float(k + 1), 1.0))
    msp4 = doc4.modelspace()
    for _ in range(500):
        dim_e = msp4.new_entity("DIMENSION", dxfattribs={"geometry": "*D999", "layer": "0"})
        dim_e.dxf.defpoint = (10.0, 10.0, 0.0)
        # Group code 42 on DIMENSION is actual_measurement (must NOT trigger bulge guard on valid dims!)
        dim_e.dxf.actual_measurement = 2500000.0
    doc4.saveas(p_dim_fanout)
    with pytest.raises(DXFBombError, match="virtual expanded entity count"):
        inspect_dxf_safety_limits(p_dim_fanout)

    # Verify a single DIMENSION with large `actual_measurement` (`code 42 = 2.5e6`) is ALLOWED
    p_valid_dim = tmp_path / "valid_large_measurement_dim.dxf"
    doc_vd = ezdxf.new("R2018")
    db_vd = doc_vd.blocks.new("*D1")
    db_vd.add_line((0, 0), (10, 0))
    de_vd = doc_vd.modelspace().new_entity("DIMENSION", dxfattribs={"geometry": "*D1", "layer": "0"})
    de_vd.dxf.actual_measurement = 2500000.0
    doc_vd.saveas(p_valid_dim)
    assert len(list(safe_readfile(p_valid_dim).modelspace())) == 1

    # 5. LWPOLYLINE 150k vertices & extreme bulge `1e200`
    p_lwpoly = tmp_path / "bomb_lwpoly_150k.dxf"
    doc5 = ezdxf.new("R2018")
    # ezdxf 1.4 appends individual points by copying the whole array. Populate
    # the same XY, start width, end width and bulge values in a single batch.
    polyline = doc5.modelspace().add_lwpolyline([])
    polyline.lwpoints.extend([(float(j % 100), float(j // 100), 0.0, 0.0, 0.0) for j in range(150_000)])
    assert len(polyline) == 150_000
    doc5.saveas(p_lwpoly)
    with pytest.raises(DXFBombError, match="LWPOLYLINE vertex count"):
        inspect_dxf_safety_limits(p_lwpoly)

    p_bulge = tmp_path / "bomb_bulge.dxf"
    doc6 = ezdxf.new("R2018")
    doc6.modelspace().add_lwpolyline([(0.0, 0.0, 0.0, 0.0, 1.0e200), (10.0, 0.0, 0.0, 0.0, 0.0)], format="xyseb")
    doc6.saveas(p_bulge)
    with pytest.raises(DXFBombError, match="bulge"):
        inspect_dxf_safety_limits(p_bulge)

    # 6. `live_session` & `live_draw` block DXF bombs via `safe_readfile`
    p_coord_bomb = tmp_path / "bomb_coord.dxf"
    doc7 = ezdxf.new("R2018")
    doc7.modelspace().add_circle((1.0e12, 0.0), 10.0)
    doc7.saveas(p_coord_bomb)
    with pytest.raises(DXFBombError):
        probe_live_cad_session(live_dxf_path=p_coord_bomb)
    with pytest.raises(DXFBombError):
        build_com_replay_script(p_coord_bomb, {"stages": [{"entities": ["1"]}]})
    with pytest.raises(DXFBombError):
        live_draw_journal(
            p_coord_bomb,
            {"stages": [{"entities": ["1"]}]},
            tmp_path / "live_out",
            mode="watched_dxf",
            live_dxf_path=tmp_path / "watched.dxf",
        )

    # 7. R9-P2-1a: PowerShell single-quote escaping preserves `\u2032` (`′`) and `\uff07`
    for ch in ("'", "\u2018", "\u2019", "\u201a", "\u201b"):
        assert _escape_ps_single_quoted(f"a{ch}b").count(ch) == 2
        assert _ps_str(f"a{ch}b")[1:-1].count(ch) == 2
    assert _escape_ps_single_quoted("45°30\u2032 / 10\uff07") == "45°30\u2032 / 10\uff07"
    assert _ps_str("45°30\u2032") == "'45°30\u2032'"


def test_r9_p0_1_p1_9_p1_10_and_pdf_stream_digest_freshness(tmp_path: Path) -> None:
    """R9-P0-1, R9-P1-9, R9-P1-10 & Pillar 5c: Acceptance target_dxf hash, sibling JSON oracle, DWG/PDF structural digest."""
    ws = tmp_path / "ws"
    out_dir = ws / "task_a" / "output"
    out_dir.mkdir(parents=True)
    dxf_p = out_dir / "drawing.dxf"
    handles = _make_clean_part_dxf(dxf_p)

    # Generate initial passing acceptance report
    rep_path = out_dir / "acceptance-report.json"
    acc1 = run_unified_acceptance(dxf_p, tier="light", output_report_path=rep_path)
    assert acc1["status"] == "passed"

    # Tamper drawing.dxf in-place AFTER acceptance report was written
    doc_t = ezdxf.readfile(dxf_p)
    doc_t.entitydb[handles["c1"]].dxf.radius = 25.0
    doc_t.saveas(dxf_p)

    fresh_t = verify_acceptance_report_freshness(rep_path, expected_target_dxf=dxf_p)
    assert fresh_t["fresh"] is False
    assert "target_dxf:sha256_changed" in fresh_t["mismatches"]
    acc_stale = run_unified_acceptance(dxf_p, tier="light", prior_acceptance_report=rep_path)
    assert acc_stale["status"] == "failed"

    # Sibling-directory `.json` existence/hash oracle blocked (`unsafe_path`)
    secret_dir = ws / "sibling_secret"
    secret_dir.mkdir(parents=True)
    secret_json = secret_dir / "secret.json"
    secret_json.write_text('{"token":"top-secret"}', encoding="utf-8")
    forged_acc = json.loads(rep_path.read_text(encoding="utf-8"))
    if isinstance(forged_acc.get("target_dxf"), dict):
        forged_acc["target_dxf"]["sha256"] = sha256_file(dxf_p)
    forged_acc["bound_artifacts"]["target_dxf"]["sha256"] = sha256_file(dxf_p)
    forged_acc["bound_artifacts"]["nl-revision-report.json"] = {
        "path": str(secret_json),
        "sha256": "0" * 64,
    }
    forged_acc["bound_artifacts"]["probe_missing.json"] = {
        "path": str(secret_dir / "nonexistent.json"),
        "sha256": "0" * 64,
    }
    forged_acc_path = out_dir / "forged-acceptance.json"
    forged_acc_path.write_text(json.dumps(forged_acc), encoding="utf-8")
    oracle_res = verify_acceptance_report_freshness(forged_acc_path, expected_target_dxf=dxf_p)
    assert oracle_res["fresh"] is False
    assert "nl-revision-report.json:unsafe_path" in oracle_res["mismatches"]
    assert "probe_missing.json:unsafe_path" in oracle_res["mismatches"]

    # Forged 10-byte `%PDF-1.4` and 64-byte zero-padded `AC1032` DWG rejected by delivery freshness
    deliv_dir = ws / "task_deliv" / "output"
    deliv_dir.mkdir(parents=True)
    src_dxf = deliv_dir / "drawing.dxf"
    _make_clean_part_dxf(src_dxf)
    fake_pdf = deliv_dir / "drawing.pdf"
    fake_pdf.write_bytes(b"%PDF-1.4\n%")
    fake_dwg = deliv_dir / "drawing.dwg"
    fake_dwg.write_bytes(b"AC1032" + b"\x00" * 58)
    ev_path = deliv_dir / "delivery-evidence.json"
    ev_payload = {
        "schema": DELIVERY_EVIDENCE_SCHEMA,
        "status": "passed",
        "cad_driver": "AutoCAD Core Console (accoreconsole.exe)",
        "driver_id": "autocad_accoreconsole",
        "bound_files": {
            "source_dxf": {"path": str(src_dxf), "sha256": sha256_file(src_dxf), "size": src_dxf.stat().st_size},
            "delivered_dwg": {"path": str(fake_dwg), "sha256": sha256_file(fake_dwg), "size": fake_dwg.stat().st_size},
            "delivered_pdf": {
                "path": str(fake_pdf),
                "sha256": sha256_file(fake_pdf),
                "size": fake_pdf.stat().st_size,
                "page_count": 1,
            },
        },
        "checks": {cid: {"id": cid, "status": "passed", "missing_evidence": []} for cid in ALL_FORMAL_DELIVERY_CHECKS},
        "missing_evidence": [],
    }
    ev_path.write_text(json.dumps(ev_payload), encoding="utf-8")
    fresh_ev = verify_delivery_evidence_freshness(ev_path, expected_dxf_sha256=sha256_file(src_dxf))
    assert fresh_ev["fresh"] is False
    assert "delivered_dwg:invalid_dwg_header" in fresh_ev["mismatches"]
    assert "delivered_pdf:invalid_pdf_structure" in fresh_ev["mismatches"]
    acc_deliv = run_unified_acceptance(src_dxf, tier="delivery")
    assert acc_deliv["status"] == "failed"

    # Pillar 5c: `compute_pdf_stream_digest` deterministic & detects painted-stroke tampering
    real_pdf = tmp_path / "real_plot.pdf"
    export_dxf_vector_pdf_with_ctb(src_dxf, real_pdf, ctb_source="monochrome.ctb")
    dig1 = compute_pdf_stream_digest(real_pdf)
    dig2 = compute_pdf_stream_digest(real_pdf)
    assert dig1["schema"] == "cad-pdf-stream-digest/v1"
    assert dig1["total_paint_ops"] > 0
    assert dig1["digest_sha256"] == dig2["digest_sha256"]

    # Tamper painted stroke color inside PDF while updating file sha256/size in manifest -> stream digest catches it!
    tampered_pdf = tmp_path / "tampered_plot.pdf"
    w_t = PdfWriter()
    pg_t = w_t.add_blank_page(width=500, height=400)
    s_t = DecodedStreamObject()
    s_t.set_data(b"1 0 0 RG 2 w 10 10 m 200 10 l S\n")
    pg_t[NameObject("/Contents")] = w_t._add_object(s_t)
    with tampered_pdf.open("wb") as fh:
        w_t.write(fh)
    dig_tampered = compute_pdf_stream_digest(tampered_pdf)
    assert dig_tampered["digest_sha256"] != dig1["digest_sha256"]


def test_r9_p1_11_p1_12_p2_3_mcp_sessions_policies_rollback_and_422_mapping(tmp_path: Path) -> None:
    """R9-P1-11, R9-P1-12, R9-P2-3: MCP session eviction defense, SSE initialize sid, strict allowlist, rollback guard, 422."""
    ws = tmp_path / "mcp_ws"
    ws.mkdir()
    dxf_in_ws = ws / "uploads" / "sample.dxf"
    dxf_in_ws.parent.mkdir(parents=True, exist_ok=True)
    _make_clean_part_dxf(dxf_in_ws)

    app = create_mcp_http_app(ws)
    with TestClient(app) as client:
        # 1. Legitimate 2025-06-18 session cannot be evicted by forged Mcp-Session-Id flood
        r_init = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        )
        assert r_init.status_code == 200
        legit_sid = r_init.headers.get("Mcp-Session-Id")
        assert legit_sid and legit_sid.startswith("mcp-")

        for i in range(140):
            rf = client.post(
                "/mcp",
                headers={"Mcp-Session-Id": f"forged-session-{i}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert rf.status_code == 404

        r_batch = client.post(
            "/mcp",
            headers={"Mcp-Session-Id": legit_sid},
            json=[{"jsonrpc": "2.0", "id": 3, "method": "ping"}],
        )
        assert r_batch.status_code == 200
        assert "disallowed in MCP protocol 2025-06-18" in r_batch.json()["error"]["message"]

        # 2. SSE `/mcp` initialize with progressToken mints and returns `Mcp-Session-Id`
        r_sse_init = client.post(
            "/mcp",
            headers={"Accept": "text/event-stream, application/json"},
            json={
                "jsonrpc": "2.0",
                "id": 10,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "_meta": {"progressToken": "tok-init"}},
            },
        )
        assert r_sse_init.status_code == 200
        sse_sid = r_sse_init.headers.get("Mcp-Session-Id")
        assert sse_sid and sse_sid.startswith("mcp-")
        r_sse_follow = client.post(
            "/mcp",
            headers={"Mcp-Session-Id": sse_sid},
            json=[{"jsonrpc": "2.0", "id": 11, "method": "ping"}],
        )
        assert "disallowed in MCP protocol 2025-06-18" in r_sse_follow.json()["error"]["message"]

        # 3. Checkpoint rollback blocks cross-task overwrite while allowing legitimate bound rollback
        victim_dir = ws / "tasks" / "task-260101000000-victim" / "output"
        victim_dir.mkdir(parents=True, exist_ok=True)
        victim_dxf = victim_dir / "drawing.dxf"
        doc_v = ezdxf.new("R2018")
        doc_v.modelspace().add_circle((500.0, 500.0), 50.0)
        doc_v.saveas(victim_dxf)
        victim_sha_before = sha256_file(victim_dxf)

        orig_src_sha = sha256_file(dxf_in_ws)
        r_cp = client.post("/api/v1/checkpoints", json={"action": "create", "dxf_path": str(dxf_in_ws), "label": "s1"})
        assert r_cp.status_code == 200
        cp_id = r_cp.json()["checkpoint_id"]

        r_hijack = client.post(
            "/api/v1/checkpoints",
            json={"action": "rollback", "checkpoint_id": cp_id, "dxf_path": str(victim_dxf)},
        )
        assert r_hijack.status_code == 403
        assert sha256_file(victim_dxf) == victim_sha_before

        # Modify dxf_in_ws and legitimately rollback to cp_id
        doc_mod = ezdxf.readfile(dxf_in_ws)
        doc_mod.modelspace().add_circle((220.0, 120.0), 15.0)
        doc_mod.saveas(dxf_in_ws)
        assert sha256_file(dxf_in_ws) != orig_src_sha
        r_ok_rb = client.post(
            "/api/v1/checkpoints",
            json={"action": "rollback", "checkpoint_id": cp_id, "dxf_path": str(dxf_in_ws)},
        )
        assert r_ok_rb.status_code == 200
        assert sha256_file(dxf_in_ws) == orig_src_sha

        # 4. DXFBombError uniformly returns HTTP 422 across all CAD routes
        bomb_dxf = ws / "uploads" / "bomb_1e12.dxf"
        doc_b = ezdxf.new("R2018")
        doc_b.modelspace().add_circle((1.0e12, 0.0), 10.0)
        doc_b.saveas(bomb_dxf)
        blank_pdf = ws / "uploads" / "blank.pdf"
        wp = PdfWriter()
        wp.add_blank_page(200, 200)
        with blank_pdf.open("wb") as fh:
            wp.write(fh)

        for ep, payload in [
            ("/api/v1/live-draw", {"dxf_path": str(bomb_dxf), "mode": "script_only"}),
            ("/api/v1/live-session", {"action": "status", "live_dxf_path": str(bomb_dxf)}),
            ("/api/v1/tasks/redline-closeout", {"dxf_path": str(bomb_dxf), "redline_pdf_path": str(blank_pdf)}),
            ("/api/v1/mechanical/tolerance-dfm", {"mode": "dfm_audit", "dxf_path": str(bomb_dxf)}),
            ("/api/v1/electrical/analysis", {"mode": "audit_sld", "dxf_path": str(bomb_dxf)}),
        ]:
            resp_b = client.post(ep, json=payload)
            assert resp_b.status_code == 422, f"{ep} returned {resp_b.status_code}: {resp_b.text}"
            assert resp_b.json()["error_code"] == "DXF_SAFETY_REJECTED"

    # 5. Strict allowlist (`allowed_tools=["cad_list_drivers"]`) blocks direct file/scene/export routes with 403
    app_strict = create_mcp_http_app(ws, allowed_tools=["cad_list_drivers"])
    with TestClient(app_strict) as c_strict:
        assert c_strict.post("/api/v1/tasks/export-dxf", json={"dxf_path": str(dxf_in_ws)}).status_code == 403
        assert c_strict.post("/api/v1/cad-scene", json={"dxf_path": str(dxf_in_ws)}).status_code == 403
        assert (
            c_strict.post(
                "/api/v1/uploads",
                json={"filename": "sneaky.txt", "content_base64": base64.b64encode(b"hi").decode("ascii")},
            ).status_code
            == 403
        )
        assert c_strict.post("/api/v1/tasks/export-dwg", json={"dxf_path": str(dxf_in_ws)}).status_code == 403
        assert c_strict.post("/api/v1/drivers/setup-dwg", json={}).status_code == 403


def test_r9_p1_13_ctb_bylayer_lw_paperspace_sub_and_xref_child_layers(tmp_path: Path) -> None:
    """R9-P1-13: gb-standard BYLAYER lw with explicit ACI, PaperSpace INSERT sub lw, and XREF nested child layers."""
    # 1. `gb-standard.ctb` preserves explicit layer lw (`0.70mm`) when entity has explicit ACI (`2`) + BYLAYER lw (`-1`)
    dxf_5a = tmp_path / "ctb_bylayer_lw.dxf"
    doc_a = ezdxf.new("R2018")
    doc_a.units = 4
    doc_a.layers.add("THICK_WALL", color=1, lineweight=70)
    msp_a = doc_a.modelspace()
    msp_a.add_line((10, 10), (100, 10), dxfattribs={"layer": "THICK_WALL"})
    msp_a.add_line((10, 30), (100, 30), dxfattribs={"layer": "THICK_WALL", "color": 2, "lineweight": -1})
    doc_a.saveas(dxf_5a)
    pdf_a = tmp_path / "ctb_gb.pdf"
    export_dxf_vector_pdf_with_ctb(dxf_5a, pdf_a, ctb_source="gb-standard.ctb")
    st_a = _extract_pdf_page_painted_styles(PdfReader(str(pdf_a)).pages[0])
    lws_a = sorted({round(w / MM_TO_PT, 2) for _r, _g, _b, w in st_a["strokes"]})
    assert lws_a == [0.7]

    # 2. PaperSpace viewport projection preserves `sub=True` so child BYLAYER `0.13mm` is not clobbered by parent INSERT `0.90mm`
    dxf_5b = tmp_path / "ps_insert_sub.dxf"
    doc_b = ezdxf.new("R2018")
    doc_b.units = 4
    doc_b.layers.add("THIN_SYM", color=3, lineweight=13)
    doc_b.layers.add("HEAVY_HOST", color=1, lineweight=90)
    blk_b = doc_b.blocks.new("VALVE_SYM")
    blk_b.add_line((0, 0), (30, 0), dxfattribs={"layer": "THIN_SYM"})
    doc_b.modelspace().add_blockref("VALVE_SYM", (50, 50), dxfattribs={"layer": "HEAVY_HOST"})
    ps = doc_b.layouts.get("Layout1")
    ps.page_setup(size=(420, 297), margins=(0, 0, 0, 0), units="mm")
    vp = ps.add_viewport(center=(210, 148.5), size=(400, 280), view_center_point=(65, 50), view_height=280)
    vp.dxf.status = 1
    doc_b.saveas(dxf_5b)

    sc_ps = extract_dxf_vector_scene(dxf_5b, layout_name="Layout1", plot_only=True)
    vp_prims = [p for p in sc_ps["primitives"] if p.get("vp")]
    assert vp_prims and all(p.get("sub") is True for p in vp_prims)

    pdf_ps = tmp_path / "ps_layout1.pdf"
    export_dxf_vector_pdf_with_ctb(dxf_5b, pdf_ps, ctb_source="monochrome.ctb", layout_name="Layout1")
    st_ps = _extract_pdf_page_painted_styles(PdfReader(str(pdf_ps)).pages[0])
    lws_ps = sorted({round(w / MM_TO_PT, 2) for _r, _g, _b, w in st_ps["strokes"]})
    assert 0.13 in lws_ps
    assert 0.9 not in lws_ps

    # 3. XREF nested block child entities preserve `XREF|<stem>|<child_layer>`
    xref_dir = tmp_path / "xref_case"
    xref_dir.mkdir()
    child_dxf = xref_dir / "ref_child.dxf"
    doc_xr = ezdxf.new("R2018")
    doc_xr.units = 4
    doc_xr.layers.add("WALL_THICK", color=1, lineweight=70)
    doc_xr.layers.add("AXIS_THIN", color=3, lineweight=13)
    b_xr = doc_xr.blocks.new("SUB_UNIT")
    b_xr.add_line((0, 0), (40, 0), dxfattribs={"layer": "WALL_THICK"})
    b_xr.add_line((0, 10), (40, 10), dxfattribs={"layer": "AXIS_THIN"})
    doc_xr.modelspace().add_blockref("SUB_UNIT", (0, 0), dxfattribs={"layer": "0"})
    doc_xr.saveas(child_dxf)

    host_dxf = xref_dir / "host.dxf"
    doc_host = ezdxf.new("R2018")
    doc_host.units = 4
    doc_host.add_xref_def(filename=str(child_dxf), name="REF_CHILD")
    doc_host.modelspace().add_blockref("REF_CHILD", (0, 0), dxfattribs={"layer": "0"})
    doc_host.saveas(host_dxf)

    sc_xr = extract_dxf_vector_scene(host_dxf, allowed_xref_roots=(xref_dir,))
    xr_layers = [p.get("l") for p in sc_xr["primitives"]]
    assert xr_layers == ["XREF|ref_child|WALL_THICK", "XREF|ref_child|AXIS_THIN"]


def test_r9_p0_2_p0_6_p1_14_p1_15_p1_16_p1_17_redline_and_feature_ir(tmp_path: Path) -> None:
    """R9-P0-2, R9-P0-6, R9-P1-14, R9-P1-15, R9-P1-16, R9-P1-17: Corner geometry, $DIMLFAC, BI..EI, old->new, negations, rotated XObject."""
    # 1. R9-P0-6: Inline image `BI..ID..EI` sets `has_raster_image=True` and prevents uncalibrated auto-mutation
    dxf_scan = tmp_path / "scan_target.dxf"
    h_scan = _make_clean_part_dxf(dxf_scan)
    pdf_bi = tmp_path / "inline_scan.pdf"
    w = PdfWriter()
    pg = w.add_blank_page(width=420.0 * MM_TO_PT, height=297.0 * MM_TO_PT)
    rx0, ry0 = 80.0 * MM_TO_PT, 130.0 * MM_TO_PT
    rw, rh = 40.0 * MM_TO_PT, 40.0 * MM_TO_PT
    s_obj = DecodedStreamObject()
    s_obj.set_data(
        b"q 100 0 0 100 10 10 cm\n"
        b"BI /W 2 /H 2 /CS /G /BPC 8 ID \xff\x80\x80\xff EI\n"
        b"Q\n"
        + f"1 0 0 RG 2 w {rx0:.2f} {ry0:.2f} {rw:.2f} {rh:.2f} re S\n".encode("ascii")
    )
    pg[NameObject("/Contents")] = w._add_object(s_obj)
    annot = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Square"),
            NameObject("/Rect"): ArrayObject(
                [FloatObject(rx0), FloatObject(ry0), FloatObject(rx0 + rw), FloatObject(ry0 + rh)]
            ),
            NameObject("/Contents"): TextStringObject("将此孔直径改为Ø20"),
        }
    )
    pg[NameObject("/Annots")] = ArrayObject([w._add_object(annot)])
    with pdf_bi.open("wb") as fh:
        w.write(fh)

    g_bi = _parse_pdf_page_graphics(PdfReader(str(pdf_bi)).pages[0])
    assert g_bi["has_raster_image"] is True
    close_bi = run_redline_pdf_to_closeout(dxf_scan, pdf_bi, tmp_path / "out_bi", auto_execute=True)
    assert close_bi["status"] == "pending_confirmation"
    assert ezdxf.readfile(close_bi["revised_dxf"]).entitydb[h_scan["c1"]].dxf.radius == pytest.approx(6.0)

    # 2. R9-P1-14: Old->new diameter phrases extract NEW diameter & pass end-to-end closeout
    doc_6b = ezdxf.readfile(dxf_scan)
    c1_ent = doc_6b.entitydb[h_scan["c1"]]
    for phrase, exp_r in [
        ("将Ø12孔改为Ø18", 9.0),
        ("原孔径12改为18", 9.0),
        ("Ø12通孔扩至Ø18", 9.0),
        ("直径12改为20", 10.0),
    ]:
        _, chks, _, auto_ok = _infer_ledger_checks_for_comment(phrase, [c1_ent], doc=doc_6b)
        assert auto_ok is True
        assert chks == [{"type": "property", "target": {"handle": h_scan["c1"]}, "attribute": "radius", "value": exp_r}]

    pdf_o2n = tmp_path / "o2n_redline.pdf"
    create_redline_pdf_from_dxf(
        dxf_scan,
        pdf_o2n,
        [{"bounds_cad": [85.0, 135.0, 115.0, 165.0], "text": "将Ø12孔改为Ø18", "id": "C-01"}],
    )
    res_o2n = run_redline_pdf_to_closeout(dxf_scan, pdf_o2n, tmp_path / "out_o2n", auto_execute=True)
    assert res_o2n["status"] == "checks_passed"
    assert ezdxf.readfile(res_o2n["revised_dxf"]).entitydb[h_scan["c1"]].dxf.radius == pytest.approx(9.0)

    # 3. R9-P1-15: Negations & conditionals blocked while non-negation words (`识别`/`特别`) still work
    for neg_phrase in [
        "暂不改为Ø20",
        "别改为Ø20",
        "不应改为Ø20",
        "如果干涉则改为Ø20",
        "若强度不足改为Ø20",
        "should not delete this hole",
        "avoid changing diameter to Ø20",
    ]:
        _, chks_n, _, auto_ok_n = _infer_ledger_checks_for_comment(neg_phrase, [c1_ent], doc=doc_6b)
        assert auto_ok_n is False and chks_n == [], f"Failed to gate {neg_phrase!r}"

    _, chks_pos, _, auto_ok_pos = _infer_ledger_checks_for_comment("识别该圆孔并改为Ø18", [c1_ent], doc=doc_6b)
    assert auto_ok_pos is True and chks_pos[0]["value"] == pytest.approx(9.0)

    # 4. R9-P0-2: Chamfer & Fillet at asymmetric corner `(150, 50)` (`px != py`)
    dxf_corner = tmp_path / "corner_150_50.dxf"
    h_cr = _make_clean_part_dxf(dxf_corner, dimlfac=1.0, corner_xy=(150.0, 50.0))
    r_cham = execute_nl_region_revision(
        dxf_corner, tmp_path / "out_cham_150_50", "倒角 C4", candidate_handles=[h_cr["l1"], h_cr["l2"]]
    )
    d_ch = ezdxf.readfile(r_cham["output_path"])
    assert (round(d_ch.entitydb[h_cr["l1"]].dxf.end.x, 2), round(d_ch.entitydb[h_cr["l1"]].dxf.end.y, 2)) == (146.0, 50.0)
    assert (round(d_ch.entitydb[h_cr["l2"]].dxf.start.x, 2), round(d_ch.entitydb[h_cr["l2"]].dxf.start.y, 2)) == (150.0, 54.0)

    r_fil = execute_nl_region_revision(
        dxf_corner, tmp_path / "out_fil_150_50", "倒圆角 R10", candidate_handles=[h_cr["l1"], h_cr["l2"]]
    )
    d_fl = ezdxf.readfile(r_fil["output_path"])
    assert (round(d_fl.entitydb[h_cr["l1"]].dxf.end.x, 2), round(d_fl.entitydb[h_cr["l1"]].dxf.end.y, 2)) == (140.0, 50.0)
    assert (round(d_fl.entitydb[h_cr["l2"]].dxf.start.x, 2), round(d_fl.entitydb[h_cr["l2"]].dxf.start.y, 2)) == (150.0, 60.0)
    arcs = [
        (round(a.dxf.center.x, 2), round(a.dxf.center.y, 2), round(a.dxf.radius, 2))
        for a in d_fl.modelspace()
        if a.dxftype() == "ARC"
    ]
    assert arcs == [(140.0, 60.0, 10.0)]

    # 5. R9-P1-16: Feature IR scales ALL geometric operations by `$DIMLFAC` (`$DIMLFAC = 2.0`)
    dxf_lfac = tmp_path / "dimlfac_2.dxf"
    h_lf = _make_clean_part_dxf(dxf_lfac, dimlfac=2.0, corner_xy=(150.0, 50.0))
    ir = StructuredRevisionIR.model_validate(
        {
            "operations": [
                {"op": "move_entities", "handles": [h_lf["c1"]], "dx": 10.0, "dy": -6.0},
                {"op": "resize_hole", "handles": [h_lf["c1"]], "new_diameter": 20.0},
                {"op": "fillet_corner", "handles": [h_lf["l1"], h_lf["l2"]], "radius": 10.0},
                {"op": "add_circle_hole", "center": [200.0, 100.0], "diameter": 16.0, "layer": "OUTLINE"},
            ],
        }
    )
    ir_res = execute_revision_ir(dxf_lfac, tmp_path / "out_ir", ir)
    out_ir_dxf = Path(ir_res["output_path"])
    doc_after_ir = ezdxf.readfile(out_ir_dxf)
    c1_after = doc_after_ir.entitydb[h_lf["c1"]]
    assert (round(c1_after.dxf.center.x, 3), round(c1_after.dxf.center.y, 3)) == (105.0, 147.0)
    assert round(c1_after.dxf.radius, 3) == 5.0
    ir_arcs = [round(float(a.dxf.radius), 3) for a in doc_after_ir.modelspace() if a.dxftype() == "ARC"]
    assert ir_arcs == [5.0]
    added_circles = [
        c for c in doc_after_ir.modelspace() if c.dxftype() == "CIRCLE" and str(c.dxf.handle).upper() != h_lf["c1"]
    ]
    assert len(added_circles) == 1
    assert round(float(added_circles[0].dxf.radius), 3) == 4.0

    # 6. R9-P1-17: 45°-rotated Form XObject excluded from `drawn_frame_rects_pt`, reflected `[-1 0 0 -1]` preserved
    pdf_rot = tmp_path / "rot_xobj.pdf"
    w_r = PdfWriter()
    pg_r = w_r.add_blank_page(width=600, height=400)
    fs_r = DecodedStreamObject()
    fs_r.set_data(b"0 0 0 RG 1 w 0 0 200 140 re S\n")
    fs_r[NameObject("/Type")] = NameObject("/XObject")
    fs_r[NameObject("/Subtype")] = NameObject("/Form")
    fs_r[NameObject("/BBox")] = ArrayObject([NumberObject(0), NumberObject(0), NumberObject(200), NumberObject(140)])
    fs_r[NameObject("/Matrix")] = ArrayObject(
        [FloatObject(0.7071), FloatObject(0.7071), FloatObject(-0.7071), FloatObject(0.7071), FloatObject(250), FloatObject(100)]
    )
    pg_r[NameObject("/Resources")] = DictionaryObject({NameObject("/XObject"): DictionaryObject({NameObject("/Fm1"): w_r._add_object(fs_r)})})
    ps_r = DecodedStreamObject()
    ps_r.set_data(b"q /Fm1 Do Q\n")
    pg_r[NameObject("/Contents")] = w_r._add_object(ps_r)
    with pdf_rot.open("wb") as fh:
        w_r.write(fh)
    assert _parse_pdf_page_graphics(PdfReader(str(pdf_rot)).pages[0])["drawn_frame_rects_pt"] == []

    pdf_ref = tmp_path / "ref_xobj.pdf"
    w_f = PdfWriter()
    pg_f = w_f.add_blank_page(width=600, height=400)
    fs_f = DecodedStreamObject()
    fs_f.set_data(b"0 0 0 RG 1 w 0 0 200 140 re S\n")
    fs_f[NameObject("/Type")] = NameObject("/XObject")
    fs_f[NameObject("/Subtype")] = NameObject("/Form")
    fs_f[NameObject("/BBox")] = ArrayObject([NumberObject(0), NumberObject(0), NumberObject(200), NumberObject(140)])
    fs_f[NameObject("/Matrix")] = ArrayObject(
        [FloatObject(-1), FloatObject(0), FloatObject(0), FloatObject(-1), FloatObject(400), FloatObject(300)]
    )
    pg_f[NameObject("/Resources")] = DictionaryObject({NameObject("/XObject"): DictionaryObject({NameObject("/FmR"): w_f._add_object(fs_f)})})
    ps_f = DecodedStreamObject()
    ps_f.set_data(b"q /FmR Do Q\n")
    pg_f[NameObject("/Contents")] = w_f._add_object(ps_f)
    with pdf_ref.open("wb") as fh:
        w_f.write(fh)
    assert _parse_pdf_page_graphics(PdfReader(str(pdf_ref)).pages[0])["drawn_frame_rects_pt"] == [
        [200.0, 160.0, 400.0, 300.0]
    ]


def test_opt_o1a_and_opt_o4_dxf_parse_cache_and_batched_pdf_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opt-O1a & Opt-O4: Shared read-only DXF parse cache (`1×`/`<=2×` reads) and batched PDF stream (`<60 KB`, `<=25` ops)."""
    dxf_5k = _make_dense_grid_dxf(tmp_path / "dense_5k.dxf", 5000)

    with _READONLY_DXF_CACHE_LOCK:
        _READONLY_DXF_CACHE.clear()

    real_readfile = ezdxf.readfile
    read_counter = {"count": 0}

    def _counting_readfile(filename: Any, *args: Any, **kwargs: Any) -> Any:
        read_counter["count"] += 1
        return real_readfile(filename, *args, **kwargs)

    monkeypatch.setattr(ezdxf, "readfile", _counting_readfile)

    # 1. `export_dxf_vector_pdf_with_ctb` + `verify_pdf_ctb_plot_styles`: 1 read total + batched PDF stream!
    out_pdf = tmp_path / "dense_5k.pdf"
    exp_info = export_dxf_vector_pdf_with_ctb(dxf_5k, out_pdf, ctb_source="gb-standard.ctb")
    assert Path(exp_info["pdf_path"]).is_file()
    reads_after_export = read_counter["count"]
    ver_info = verify_pdf_ctb_plot_styles(dxf_5k, out_pdf, ctb_source="gb-standard.ctb")
    assert ver_info["status"] == "passed"
    assert reads_after_export == 1
    assert read_counter["count"] == 1

    # Verify Opt-O4 stream batching & compression on 5,001 primitives (3 styles -> <=25 ops vs 25,005 unbatched!)
    pdf_size_kb = out_pdf.stat().st_size / 1024.0
    raw_stream = PdfReader(str(out_pdf)).pages[0].get_contents().get_data().decode("latin1", errors="ignore")
    op_counts = {op: len(re.findall(rf"(?<!\S){op}(?!\S)", raw_stream)) for op in ("RG", "w", "d", "S")}
    assert pdf_size_kb < 75.0, f"Expected compressed batched PDF < 75 KB, got {pdf_size_kb:.1f} KB"
    assert sum(op_counts.values()) <= 25, f"Expected <= 25 batched state/stroke ops, got {op_counts}"

    # 2. `POST /api/v1/uploads/raw` on 2,000-entity DXF: exactly 1 `ezdxf.readfile` call!
    dxf_2k = _make_dense_grid_dxf(tmp_path / "upload_2k.dxf", 2000)
    raw_bytes = dxf_2k.read_bytes()
    with _READONLY_DXF_CACHE_LOCK:
        _READONLY_DXF_CACHE.clear()
    read_counter["count"] = 0

    app_up = create_mcp_http_app(tmp_path / "ws_up")
    with TestClient(app_up) as client_up:
        r_up = client_up.post(
            "/api/v1/uploads/raw?filename=upload_2k.dxf",
            content=raw_bytes,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert r_up.status_code == 200
        up_json = r_up.json()
        assert up_json["status"] == "uploaded"
        assert up_json["inventory"]["total_entity_count"] >= 2001
        assert up_json["unified_acceptance"]["status"] in ("passed", "warnings", "failed")
        assert "legacy_audit" in up_json
        assert up_json["scene"]["primitive_count"] >= 2001
    assert read_counter["count"] == 1

    # 3. `run_opensource_vector_delivery_verification` (CI-compatible with or without `dxf2dwg`): `<= 2` reads on source DXF!
    dxf_deliv = _make_clean_part_dxf_for_delivery(tmp_path / "part_deliv.dxf")
    with _READONLY_DXF_CACHE_LOCK:
        _READONLY_DXF_CACHE.clear()
    source_reads = {"count": 0}
    deliv_resolved = dxf_deliv.resolve()

    def _counting_source_readfile(filename: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            if Path(filename).resolve() == deliv_resolved:
                source_reads["count"] += 1
        except Exception:
            pass
        return real_readfile(filename, *args, **kwargs)

    monkeypatch.setattr(ezdxf, "readfile", _counting_source_readfile)
    deliv_rep = run_opensource_vector_delivery_verification(
        dxf_deliv,
        output_dir=tmp_path / "os_deliv_out",
        ctb_source="monochrome.ctb",
    )
    assert deliv_rep["status"] in ("passed", "pending_confirmation")
    assert deliv_rep["pdf_stream_digest"]["schema"] == "cad-pdf-stream-digest/v1"
    assert deliv_rep["pdf_stream_digest"]["total_paint_ops"] > 0
    assert source_reads["count"] <= 2


def _make_clean_part_dxf_for_delivery(path: Path) -> Path:
    _make_clean_part_dxf(path)
    return path


def test_opt_o5_and_pillar_1_scene_patch_v1_and_studio_spatial_bundle(tmp_path: Path) -> None:
    """Opt-O5 & Pillar 1: `spatial_index.js` bundled in Studio, `cad-scene-patch/v1` >90% smaller, `/grip-edit` + `applyScenePatch2D`."""
    # 1. Studio HTML bundles `spatial_index.js` (`StudioSpatial2D`) and CSP SHA-256 matches
    html = render_studio_html()
    assert "StudioSpatial2D" in html
    assert "SpatialIndex2D" in html
    assert "applyScenePatch2D" in html
    csp = build_studio_csp_header(html)
    assert "'sha256-" in csp

    # 2. `compute_vector_scene_patch` on a 1,500-entity drawing achieves >90% JSON payload reduction
    dxf_before = _make_dense_grid_dxf(tmp_path / "patch_before.dxf", 1500)
    doc_b = ezdxf.readfile(dxf_before)
    txt_ent = doc_b.modelspace().add_text("Φ20H7", dxfattribs={"layer": "OUTLINE", "height": 3.5})
    txt_ent.set_placement((60.0, 260.0))
    txt_handle = str(txt_ent.dxf.handle).upper()
    doc_b.saveas(dxf_before)

    sc_before = extract_dxf_vector_scene(dxf_before)
    full_json_bytes = len(json.dumps(sc_before, ensure_ascii=False).encode("utf-8"))

    ws = tmp_path / "grip_ws"
    ws.mkdir()
    ws_dxf = ws / "uploads" / "grip_sheet.dxf"
    ws_dxf.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(dxf_before, ws_dxf)

    app = create_mcp_http_app(ws)
    with TestClient(app) as client:
        r_grip = client.post(
            "/api/v1/tasks/grip-edit",
            json={
                "dxf_path": str(ws_dxf),
                "handle": txt_handle,
                "target_xy": [95.0, 272.0],
                "expected_sha256": sha256_file(ws_dxf),
            },
        )
        assert r_grip.status_code == 200, r_grip.text
        grip_payload = r_grip.json()
        patch = grip_payload["scene_patch"]
        sc_after = grip_payload["scene"]

    assert patch["schema"] == "cad-scene-patch/v1"
    assert patch["base_sha256"] == sha256_file(ws_dxf)
    assert patch["target_sha256"] == sc_after["sha256"]
    assert txt_handle in patch["upserted_handles"]
    assert patch["deleted_handles"] == []
    patch_json_bytes = len(json.dumps(patch, ensure_ascii=False).encode("utf-8"))
    assert patch_json_bytes < full_json_bytes * 0.10, (
        f"Expected scene_patch < 10% of full scene ({patch_json_bytes} B vs {full_json_bytes} B)"
    )

    # 3. Verify Studio JS (`JS-1`, `JS-2`, `JS-3`, `SpatialIndex2D`, `applyScenePatch2D`) in Node VM
    node_bin = _find_node_binary()
    if node_bin is None:
        pytest.skip("node binary not installed in environment")

    studio_dir = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "cad_skill_core"
        / "web_assets"
        / "assets"
        / "studio"
    )
    for js_file in (
        "spatial_index.js",
        "scene-index.js",
        "canvas-renderer.js",
        "canvas-selection-and-scope.js",
        "cad_tools.js",
    ):
        chk = subprocess.run([node_bin, "--check", str(studio_dir / js_file)], capture_output=True, text=True)
        assert chk.returncode == 0, f"node --check failed on {js_file}: {chk.stderr}"

    fixture_path = tmp_path / "patch_fixture.json"
    fixture_path.write_text(
        json.dumps({"base": sc_before, "patch": patch, "expected": sc_after}, ensure_ascii=False),
        encoding="utf-8",
    )
    js_harness = tmp_path / "run_wave8b_js.mjs"
    js_harness.write_text(
        f"""
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";

const STUDIO_DIR = {json.dumps(str(studio_dir))};
const FIXTURE = JSON.parse(fs.readFileSync({json.dumps(str(fixture_path))}, "utf8"));
const readStudio = (n) => fs.readFileSync(path.join(STUDIO_DIR, n), "utf8");

const elements = new Map();
function createEl(tag, id = "") {{
  const el = {{
    tagName: String(tag || "DIV").toUpperCase(),
    id, className: "", style: {{}}, dataset: {{}}, children: [], _innerHTML: "",
    textContent: "", value: "", disabled: false, checked: false,
    width: 1200, height: 800, clientWidth: 1200, clientHeight: 800,
    attributes: new Map(), listeners: new Map(),
    classList: {{ _s: new Set(), add(c){{this._s.add(c);}}, remove(c){{this._s.delete(c);}}, toggle(){{}}, contains(c){{return this._s.has(c);}} }},
    setAttribute(k, v) {{ this.attributes.set(k, String(v)); }},
    getAttribute(k) {{ return this.attributes.get(k) ?? null; }},
    addEventListener(ev, fn) {{ if (!this.listeners.has(ev)) this.listeners.set(ev, []); this.listeners.get(ev).push(fn); }},
    getBoundingClientRect() {{ return {{ left: 0, top: 0, right: 1200, bottom: 800, width: 1200, height: 800 }}; }},
    appendChild(c) {{ this.children.push(c); return c; }},
    querySelector(sel) {{
      if (sel === "input") {{
        const m = this._innerHTML.match(/<input[^>]*>/i);
        if (!m) return null;
        if (!this._cb) {{ this._cb = createEl("input"); this._cb.checked = /\\bchecked\\b/i.test(m[0]); }}
        return this._cb;
      }}
      if (sel === ".lyr-solo") {{ if (!this._solo) this._solo = createEl("button"); return this._solo; }}
      if (sel.startsWith("#")) return elements.get(sel.slice(1)) || null;
      return null;
    }},
    querySelectorAll() {{ return []; }},
    get innerHTML() {{ return this._innerHTML; }},
    set innerHTML(v) {{ this._innerHTML = String(v); this.children = []; this._cb = null; this._solo = null; }},
  }};
  if (id) elements.set(id, el);
  return el;
}}
for (const id of ["canvas2d","viewer3d","layerPanel","selLayout2D","layoutTabsBar2D","btnPlotPreview2D","selAcceptanceCtb","dryRunPreviewBar2D","dryRunSummary2D","vpDiff","vp2d","redlineCloseoutBox","coordReadout"]) {{
  createEl("div", id);
}}
const ctx = {{
  window: {{ addEventListener(){{}}, devicePixelRatio: 1 }},
  document: {{ getElementById(id){{ if (!elements.has(id)) createEl("div", id); return elements.get(id); }}, createElement(t){{ return createEl(t); }}, querySelectorAll(){{ return []; }} }},
  console, setTimeout, clearTimeout, requestAnimationFrame: () => 0,
  Math, Number, String, Boolean, Array, Object, Set, Map, WeakSet, WeakMap, JSON, RegExp, Date, Error, Float64Array, Int32Array,
  cadScene: null, hiddenLayers: new Set(), darkCadTheme: true, plotPreviewMode2D: false,
  camScale: 1.0, camPanX: 0, camPanY: 800, savedLayerIsolationSnapshot2D: null,
  draw2DScene(){{}}, draw3D(){{}}, setAlert(){{}}, syncLayerIsolationButtons2D(){{}}, syncLayerIsolationBannerDOM2D(){{}}, studioWritePref(){{}},
}};
ctx.globalThis = ctx;
vm.createContext(ctx);
for (const f of ["core-utils.js","cad_tools.js","canvas-renderer.js","spatial_index.js","scene-index.js","canvas-selection-and-scope.js"]) {{
  vm.runInContext(readStudio(f), ctx);
}}
ctx.draw2DScene = () => {{}};

// JS-1 CSS breakout guard
ctx.cadScene = {{
  active_layout: "Model", insunits: 4, bounds_mm: [0,0,100,100],
  layers: [{{ name: "OUTLINE", hex_dark: "red;position:fixed;inset:0", hex_light: "#000", aci_color: 7, lineweight_mm: 0.5, count: 1, is_off: false, is_frozen: false }}],
  primitives: [], entities_meta: {{}},
}};
ctx.renderLayerPanel();
assert.equal(elements.get("layerPanel").children[0].innerHTML.includes("position:fixed"), false);

// JS-2 & JS-3 Solo->Restore + OFF-layer grip binding
const offScene = {{
  active_layout: "Model", insunits: 4, bounds_mm: [0,0,200,200],
  layers: [
    {{ name: "OUTLINE", hex_dark: "#fff", hex_light: "#000", aci_color: 7, lineweight_mm: 0.5, count: 1, is_off: false, is_frozen: false }},
    {{ name: "DIM", hex_dark: "#38bdf8", hex_light: "#0284c7", aci_color: 4, lineweight_mm: 0.25, count: 1, is_off: false, is_frozen: false }},
    {{ name: "AUX_OFF", hex_dark: "#94a3b8", hex_light: "#64748b", aci_color: 8, lineweight_mm: 0.25, count: 1, is_off: true, is_frozen: false }},
  ],
  primitives: [
    {{ k: "seg", h: "100", l: "OUTLINE", d: [0,0,100,0] }},
    {{ k: "seg", h: "150", l: "DIM", d: [0,20,100,20] }},
    {{ k: "text", h: "200", l: "AUX_OFF", x: 50, y: 50, s: 5, t: "DIM 50" }},
  ],
  entities_meta: {{ "100": {{ t: "LINE", l: "OUTLINE" }}, "150": {{ t: "LINE", l: "DIM" }}, "200": {{ t: "DIMENSION", l: "AUX_OFF" }} }},
}};
ctx.hiddenLayers.clear();
ctx.cadScene = offScene;
ctx.renderLayerPanel();
const lp = elements.get("layerPanel");
lp.children[0].querySelector(".lyr-solo").onclick({{ preventDefault(){{}}, stopPropagation(){{}} }});
lp.children[0].querySelector(".lyr-solo").onclick({{ preventDefault(){{}}, stopPropagation(){{}} }});
assert.equal(lp.children[2].querySelector("input").checked, false);
lp.children[2].querySelector("input").onchange({{ target: {{ checked: true }} }});
assert.equal(ctx.StudioCadTools2D.collectAnnotationGrips2D(ctx.cadScene, ctx.hiddenLayers).length, 1);

// SpatialIndex2D + applyScenePatch2D end-to-end parity with backend scene
const qFn = ctx.createSceneIndex(FIXTURE.base.primitives, FIXTURE.base.bounds_mm);
assert.equal(Boolean(qFn.spatial), true);
const patched = ctx.applyScenePatch2D(FIXTURE.patch, Object.assign({{}}, FIXTURE.base, {{ sha256: FIXTURE.patch.base_sha256 }}));
assert.equal(patched.sha256, FIXTURE.expected.sha256);
assert.equal(patched.primitives.length, FIXTURE.expected.primitives.length);
const movedPrim = Array.from(patched.primitives).find(p => p.h === {json.dumps(txt_handle)});
const expPrim = FIXTURE.expected.primitives.find(p => p.h === {json.dumps(txt_handle)});
assert.equal(movedPrim.x, expPrim.x);
assert.equal(movedPrim.y, expPrim.y);
""",
        encoding="utf-8",
    )
    res_js = subprocess.run([node_bin, str(js_harness)], capture_output=True, text=True)
    assert res_js.returncode == 0, f"JS harness failed:\nSTDOUT:\n{res_js.stdout}\nSTDERR:\n{res_js.stderr}"
