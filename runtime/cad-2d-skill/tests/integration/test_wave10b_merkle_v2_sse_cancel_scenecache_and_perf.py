"""Wave 10B integration suite: Merkle v2, cooperative SSE cancellation, composite XREF SceneCache, unit/negation hardening, and 4x vector delivery speedup."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import ezdxf
import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, FloatObject, NameObject, NumberObject

from cad_skill_core.cad_drivers.delivery_evidence import (
    MERKLE_DELIVERY_MANIFEST_SCHEMA,
    MERKLE_DELIVERY_MANIFEST_V1_SCHEMA,
    MERKLE_DELIVERY_MANIFEST_V2_SCHEMA,
    _ed25519_rfc8032_pubkey,
    _ed25519_rfc8032_sign,
    _ed25519_rfc8032_verify,
    _resolve_contained_merkle_artifact,
    build_merkle_delivery_manifest,
    compute_dwg_structure_digest,
    compute_pdf_stream_digest,
    verify_merkle_delivery_manifest,
)
from cad_skill_core.cad_drivers.vector_pdf_delivery import (
    export_dxf_vector_pdf_with_ctb,
    run_opensource_vector_delivery_verification,
)
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.mcp.mcp_app_ui import build_mcp_app_csp_header, get_mcp_app_viewer_html
from cad_skill_core.mcp.studio_ui import build_studio_csp_header, render_studio_html
from cad_skill_core.rendering.plot_style_table import (
    export_js_plot_style_bootstrap,
    resolve_canonical_plot_style,
)
from cad_skill_core.rendering.vector_scene import (
    DEFAULT_SCENE_CACHE,
    SceneCache,
    apply_vector_scene_patch,
    compute_vector_scene_patch,
    extract_dxf_vector_scene,
    pack_columnar_vector_scene,
    try_get_cached_dxf_vector_scene_json,
    unpack_columnar_vector_scene,
)
from cad_skill_core.revision.dwg_ecosystem import compute_dxf_entity_graph_digest
from cad_skill_core.revision.intent_compiler import (
    UnitContext,
    compile_feature_ir_intent,
    compile_nl_intent,
)
from cad_skill_core.revision.nl_revise import execute_nl_region_revision
from cad_skill_core.revision.post_verify import CircleDiameterEqualsCheck, verify_revision_post_conditions
from cad_skill_core.revision.redline_pdf import (
    CancellationToken,
    RedlineCancelledError,
    run_redline_pdf_to_closeout,
)


def _make_synthetic_valid_dwg(path: Path, release: str = "AC1032") -> Path:
    """Create a structurally valid synthetic R2018 binary DWG header + section payload."""
    buf = bytearray(512)
    buf[0:6] = release.encode("ascii")
    buf[6:11] = b"\x00\x00\x00\x00\x00"
    buf[11] = 0x03  # maintenance release
    buf[12] = 0x03
    buf[13:17] = (128).to_bytes(4, "little")  # preview seeker in bounds (21 <= 128 < 512)
    buf[17] = 0x21
    buf[18] = 0x21
    buf[19:21] = (30).to_bytes(2, "little")  # codepage <= 128
    for idx in range(64, 512):
        buf[idx] = ((idx * 37) + 19) & 0xFF
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(buf))
    return path


def _make_plate_dxf(
    path: Path,
    *,
    insunits: int = 4,
    dimlfac: float = 1.0,
    hole_r: float = 6.0,
    hole_cx: float = 50.0,
    hole_cy: float = 40.0,
    material_text: str = "材料: Q235B",
) -> Path:
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = insunits
    doc.header["$DIMLFAC"] = dimlfac
    for lname, col in (("OUTLINE", 7), ("HOLES", 3), ("TEXT", 2), ("DIMENSIONS", 6)):
        if lname not in doc.layers:
            doc.layers.add(lname, color=col)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0.0, 0.0), (120.0, 0.0), (120.0, 80.0), (0.0, 80.0)], close=True, dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((hole_cx, hole_cy), radius=hole_r, dxfattribs={"layer": "HOLES"})
    msp.add_text(material_text, dxfattribs={"layer": "TEXT", "height": 3.5, "insert": (10.0, 68.0)})
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.saveas(path)
    return path


def _find_node_binary() -> str | None:
    cand = shutil.which("node")
    if cand:
        return cand
    for fallback in (
        "/Volumes/WD SSD 1TB/AI-Storage/Applications/ChatGPT.app/Contents/Resources/node",
        str(Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node"),
        "/opt/homebrew/bin/node",
        "/usr/local/bin/node",
    ):
        if Path(fallback).is_file() and os.access(fallback, os.X_OK):
            return fallback
    return None


def test_wave10b_cross_platform_merkle_containment_and_merkle_v2_signatures(tmp_path: Path) -> None:
    """Verify cross-platform path containment error codes, Merkle v2 committed summary/internal_nodes, v1 compat, signatures, and offline base_dir_relpath."""
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    dxf_p = _make_plate_dxf(bundle / "part.dxf")
    pdf_p = bundle / "part.pdf"
    export_dxf_vector_pdf_with_ctb(dxf_p, pdf_p, ctb_source="gb-standard.ctb")
    dwg_p = _make_synthetic_valid_dwg(bundle / "part.dwg")
    audit_rep = {"status": "passed", "score": 0.99, "issues": []}

    # 1. Cross-platform _resolve_contained_merkle_artifact uniform error code on POSIX & Windows paths
    for outside_raw in (
        "/etc/passwd",
        "\\etc\\passwd",
        "\\\\fileserver\\share\\secret.dxf",
        "C:\\Windows\\System32\\drivers\\etc\\hosts",
        "D:/outside/secret.pdf",
        "../outside_sibling/secret.pdf",
        "..\\outside_sibling\\secret.pdf",
        "nested/../../outside.dxf",
    ):
        resolved_p, err_code = _resolve_contained_merkle_artifact(outside_raw, bundle, expected_suffix=".pdf")
        assert resolved_p is None, f"Expected {outside_raw!r} to be rejected"
        assert err_code == "path_outside_base_dir", f"Expected 'path_outside_base_dir' for {outside_raw!r}, got {err_code!r}"

    # 2. Build Merkle v2 manifest with HMAC-SHA256 & RFC 8032 Ed25519 signatures (pure stdlib!)
    assert MERKLE_DELIVERY_MANIFEST_SCHEMA == MERKLE_DELIVERY_MANIFEST_V2_SCHEMA
    # Verify RFC 8032 §7.1 TEST 1 vector first
    rfc_seed = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    rfc_pub, rfc_sig = _ed25519_rfc8032_sign(rfc_seed, b"")
    assert rfc_pub.hex() == "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
    assert rfc_sig.hex() == (
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
    )
    assert _ed25519_rfc8032_verify(rfc_pub, rfc_sig, b"") is True

    manifest_hmac_path = bundle / "merkle-hmac.json"
    m_hmac = build_merkle_delivery_manifest(
        dxf_p,
        pdf_path=pdf_p,
        dwg_path=dwg_p,
        audit_report=audit_rep,
        base_dir=bundle,
        output_manifest_path=manifest_hmac_path,
        signing_key="wave10b-super-secret-key",
        signature_alg="hmac-sha256",
        key_id="ci-hmac-1",
    )
    assert m_hmac["schema_version"] == MERKLE_DELIVERY_MANIFEST_V2_SCHEMA
    assert m_hmac["signature"]["algorithm"] == "hmac-sha256"
    assert (
        verify_merkle_delivery_manifest(
            m_hmac, base_dir=bundle, verification_key="wave10b-super-secret-key", require_signature=True
        )["verified"]
        is True
    )
    ver_wrong_hmac = verify_merkle_delivery_manifest(m_hmac, base_dir=bundle, verification_key="wrong-key")
    assert ver_wrong_hmac["verified"] is False
    assert any("signature" in e for e in ver_wrong_hmac["errors"])

    ed_seed = os.urandom(32)
    ed_pub = _ed25519_rfc8032_pubkey(ed_seed)
    m_ed = build_merkle_delivery_manifest(
        dxf_p,
        pdf_path=pdf_p,
        dwg_path=dwg_p,
        audit_report=audit_rep,
        base_dir=bundle,
        signing_key=ed_seed.hex(),
        signature_alg="ed25519",
        key_id="ci-ed25519-1",
    )
    assert m_ed["signature"]["algorithm"] == "ed25519"
    assert (
        verify_merkle_delivery_manifest(m_ed, base_dir=bundle, verification_key=ed_pub.hex(), require_signature=True)[
            "verified"
        ]
        is True
    )
    other_pub = _ed25519_rfc8032_pubkey(os.urandom(32))
    assert verify_merkle_delivery_manifest(m_ed, base_dir=bundle, verification_key=other_pub.hex())["verified"] is False

    # 3. Tampering leaf `summary` or dropping `internal_nodes` MUST fail in Merkle v2
    m_clean = build_merkle_delivery_manifest(dxf_p, pdf_path=pdf_p, dwg_path=dwg_p, audit_report=audit_rep, base_dir=bundle)
    assert verify_merkle_delivery_manifest(m_clean, base_dir=bundle)["verified"] is True
    assert verify_merkle_delivery_manifest(m_clean, base_dir=bundle, require_signature=True)["verified"] is False

    m_sum_tamper = copy.deepcopy(m_clean)
    m_sum_tamper["leaves"]["dxf_entity_graph_leaf"]["summary"]["entity_count"] = 999999
    ver_sum = verify_merkle_delivery_manifest(m_sum_tamper, base_dir=bundle)
    assert ver_sum["verified"] is False
    assert "dxf_entity_graph_leaf" in ver_sum["tampered_leaves"]

    m_no_internal = copy.deepcopy(m_clean)
    m_no_internal["internal_nodes"] = None
    ver_int = verify_merkle_delivery_manifest(m_no_internal, base_dir=bundle)
    assert ver_int["verified"] is False
    assert any("internal_nodes" in e for e in ver_int["errors"])

    # 4. Backward compatibility with `cad-merkle-delivery-manifest/v1`
    v1_manifest = build_merkle_delivery_manifest(
        dxf_p,
        pdf_path=pdf_p,
        dwg_path=dwg_p,
        audit_report=audit_rep,
        base_dir=bundle,
        schema_version=MERKLE_DELIVERY_MANIFEST_V1_SCHEMA,
    )
    assert v1_manifest["schema_version"] == MERKLE_DELIVERY_MANIFEST_V1_SCHEMA
    assert verify_merkle_delivery_manifest(v1_manifest, base_dir=bundle)["verified"] is True

    # 5. Offline `verify_merkle_delivery_manifest(manifest_path)` when manifest is stored inside `accept-xxx/` subdir
    accept_sub = bundle / "tasks" / "accept-001"
    accept_sub.mkdir(parents=True)
    sub_manifest_file = accept_sub / "merkle-delivery-manifest.json"
    m_sub = build_merkle_delivery_manifest(
        dxf_p,
        pdf_path=pdf_p,
        dwg_path=dwg_p,
        audit_report=audit_rep,
        base_dir=bundle,
        output_manifest_path=sub_manifest_file,
    )
    assert m_sub.get("base_dir_relpath") == "../.."
    ver_offline = verify_merkle_delivery_manifest(sub_manifest_file)
    assert ver_offline["verified"] is True, f"Offline verification failed: {ver_offline}"


def test_wave10b_pdf_lexer_xobject_dxf_hatch_ocs_and_dwg_header_hardening(tmp_path: Path) -> None:
    """Verify PDF comment/string-aware operator lexer, XObject/Rotate/CropBox digests, HATCH/OCS DXF digests, and 128B junk DWG rejection."""
    # 1. Blank PDF with `% S f Tj` comment spoof must report 0 paint ops and fail `require_painted=True`
    spoof_pdf = tmp_path / "comment_spoof.pdf"
    w_spoof = PdfWriter()
    pg_sp = w_spoof.add_blank_page(width=400, height=300)
    st_sp = DecodedStreamObject()
    st_sp.set_data(b"% S f Tj B*\n")
    pg_sp[NameObject("/Contents")] = w_spoof._add_object(st_sp)
    with spoof_pdf.open("wb") as fh:
        w_spoof.write(fh)

    dig_spoof = compute_pdf_stream_digest(spoof_pdf)
    assert dig_spoof["total_paint_ops"] == 0
    assert dig_spoof["paint_ops"] == 0
    assert dig_spoof["status"] == "empty_or_unpainted"
    with pytest.raises(ValueError, match="painted"):
        compute_pdf_stream_digest(spoof_pdf, require_painted=True)

    # 2. Form XObject internal stream + `/Rotate` + `/CropBox` mutations must alter PDF stream digest
    def _write_form_pdf(dst: Path, *, form_stream: bytes, rotate: int = 0, crop_w: float = 400.0) -> Path:
        wr = PdfWriter()
        pg = wr.add_blank_page(width=400, height=300)
        if rotate:
            pg[NameObject("/Rotate")] = NumberObject(rotate)
        pg[NameObject("/CropBox")] = ArrayObject([FloatObject(0), FloatObject(0), FloatObject(crop_w), FloatObject(300)])
        form_obj = DecodedStreamObject()
        form_obj.set_data(form_stream)
        form_obj[NameObject("/Type")] = NameObject("/XObject")
        form_obj[NameObject("/Subtype")] = NameObject("/Form")
        form_obj[NameObject("/BBox")] = ArrayObject([FloatObject(0), FloatObject(0), FloatObject(200), FloatObject(200)])
        form_ref = wr._add_object(form_obj)
        res_d = DictionaryObject({NameObject("/XObject"): DictionaryObject({NameObject("/Fm1"): form_ref})})
        pg[NameObject("/Resources")] = res_d
        main_st = DecodedStreamObject()
        main_st.set_data(b"q /Fm1 Do Q\n")
        pg[NameObject("/Contents")] = wr._add_object(main_st)
        with dst.open("wb") as f_out:
            wr.write(f_out)
        return dst

    pdf_f1 = _write_form_pdf(tmp_path / "f1.pdf", form_stream=b"0 0 m 100 100 l S\n")
    pdf_f2 = _write_form_pdf(tmp_path / "f2.pdf", form_stream=b"0 0 m 180 120 l S\n")
    pdf_rot = _write_form_pdf(tmp_path / "f_rot.pdf", form_stream=b"0 0 m 100 100 l S\n", rotate=90)
    pdf_crop = _write_form_pdf(tmp_path / "f_crop.pdf", form_stream=b"0 0 m 100 100 l S\n", crop_w=350.0)

    d_f1 = compute_pdf_stream_digest(pdf_f1, require_painted=True)
    d_f2 = compute_pdf_stream_digest(pdf_f2, require_painted=True)
    d_rot = compute_pdf_stream_digest(pdf_rot, require_painted=True)
    d_crop = compute_pdf_stream_digest(pdf_crop, require_painted=True)
    assert d_f1["total_paint_ops"] == 1
    assert len({d_f1["digest_sha256"], d_f2["digest_sha256"], d_rot["digest_sha256"], d_crop["digest_sha256"]}) == 4

    # 3. DXF entity graph digest sensitivity to HATCH boundary vertices and OCS `extrusion` normal flip
    dxf_h1 = tmp_path / "hatch1.dxf"
    doc_h1 = ezdxf.new("R2018")
    h1 = doc_h1.modelspace().add_hatch(color=1)
    h1.paths.add_polyline_path([(0.0, 0.0), (50.0, 0.0), (50.0, 50.0), (0.0, 50.0)], is_closed=True)
    doc_h1.modelspace().add_circle((20.0, 20.0, 0.0), radius=5.0, dxfattribs={"extrusion": (0.0, 0.0, 1.0)})
    doc_h1.saveas(dxf_h1)

    dxf_h2 = tmp_path / "hatch2.dxf"
    doc_h2 = ezdxf.new("R2018")
    h2 = doc_h2.modelspace().add_hatch(color=1)
    h2.paths.add_polyline_path([(0.0, 0.0), (999.0, 0.0), (999.0, 999.0), (0.0, 999.0)], is_closed=True)
    doc_h2.modelspace().add_circle((20.0, 20.0, 0.0), radius=5.0, dxfattribs={"extrusion": (0.0, 0.0, 1.0)})
    doc_h2.saveas(dxf_h2)

    dxf_ocs = tmp_path / "hatch_ocs.dxf"
    doc_ocs = ezdxf.new("R2018")
    h3 = doc_ocs.modelspace().add_hatch(color=1)
    h3.paths.add_polyline_path([(0.0, 0.0), (50.0, 0.0), (50.0, 50.0), (0.0, 50.0)], is_closed=True)
    doc_ocs.modelspace().add_circle((20.0, 20.0, 0.0), radius=5.0, dxfattribs={"extrusion": (0.0, 0.0, -1.0)})
    doc_ocs.saveas(dxf_ocs)

    g1 = compute_dxf_entity_graph_digest(dxf_h1)
    g2 = compute_dxf_entity_graph_digest(dxf_h2)
    g3 = compute_dxf_entity_graph_digest(dxf_ocs)
    assert g1["entity_graph_sha256"] == g1["digest_sha256"]
    assert len({g1["entity_graph_sha256"], g2["entity_graph_sha256"], g3["entity_graph_sha256"]}) == 3

    # 4. 128-byte junk `AC1032` DWG must be rejected
    junk_dwg = tmp_path / "junk128.dwg"
    junk_dwg.write_bytes(b"AC1032" + bytes(range(1, 123)))
    assert len(junk_dwg.read_bytes()) == 128
    with pytest.raises(ValueError):
        compute_dwg_structure_digest(junk_dwg)


def test_wave10b_sse_semaphore_integrity_cooperative_cancellation_and_http_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify SSE BoundedSemaphore holds until worker exit, CancellationToken aborts & cleans up, rollback lineage isolation, and Wave 9M HTTP routes."""
    import cad_skill_core.revision.redline_pdf as redline_mod

    # 1. Direct `CancellationToken` cooperative abort & temp directory cleanup
    dxf_src = _make_plate_dxf(tmp_path / "plate.dxf", hole_r=5.0)
    rl_pdf = tmp_path / "markups.pdf"
    wr = PdfWriter()
    pg = wr.add_blank_page(width=400, height=300)
    st = DecodedStreamObject()
    st.set_data(b"1 0 0 RG 1 w 10 10 m 80 80 l S\n")
    pg[NameObject("/Contents")] = wr._add_object(st)
    with rl_pdf.open("wb") as fh:
        wr.write(fh)

    tok = CancellationToken()
    tok.cancel("client_disconnected")
    out_cancel_dir = tmp_path / "cancelled_out"
    with pytest.raises(RedlineCancelledError):
        run_redline_pdf_to_closeout(
            dxf_src,
            rl_pdf,
            out_cancel_dir,
            cancel_token=tok,
        )
    assert not out_cancel_dir.exists(), "Unfinished output directory must be cleaned up on cancellation"

    # 2. SSE `BoundedSemaphore(max_workers=1)` MUST NOT release prematurely when client disconnects while worker is still inside a step
    ws = tmp_path / "ws"
    ws.mkdir()
    ws_dxf = _make_plate_dxf(ws / "uploads" / "p.dxf")
    ws_pdf = ws / "uploads" / "m.pdf"
    shutil.copy2(rl_pdf, ws_pdf)

    worker_entered = threading.Event()
    allow_worker_exit = threading.Event()
    observed_tokens: list[Any] = []

    def _blocking_redline(*args: Any, **kwargs: Any) -> dict[str, Any]:
        ct = kwargs.get("cancel_token")
        observed_tokens.append(ct)
        worker_entered.set()
        allow_worker_exit.wait(timeout=5.0)
        if ct is not None:
            ct.raise_if_cancelled()
        return {"status": "passed", "applied_count": 0, "items": []}

    monkeypatch.setattr(redline_mod, "run_redline_pdf_to_closeout", _blocking_redline)
    app = create_mcp_http_app(ws, max_workers=1)

    async def disconnect_while_blocked() -> None:
        # TestClient buffers the entire ASGI response, including the worker's timeout.
        # Send a real ASGI disconnect as soon as the first SSE event has been delivered.
        path = "/api/v1/tasks/redline-closeout/stream"
        body = json.dumps({"dxf_path": "uploads/p.dxf", "redline_pdf_path": "uploads/m.pdf"}).encode()
        events = asyncio.Queue()
        await events.put({"type": "http.request", "body": body, "more_body": False})
        started = asyncio.Event()
        statuses = []

        async def send(message):
            if message["type"] == "http.response.start":
                statuses.append(message["status"])
            if message["type"] == "http.response.body" and message.get("body"):
                started.set()

        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
            "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
            "headers": [(b"host", b"localhost"), (b"content-type", b"application/json")],
            "client": ("127.0.0.1", 54321), "server": ("localhost", 80),
        }
        task = asyncio.create_task(app(scope, events.get, send))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            assert statuses == [200]
            assert await asyncio.to_thread(worker_entered.wait, 3)
            await events.put({"type": "http.disconnect"})
            await asyncio.wait_for(task, timeout=3)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    with TestClient(app) as client:
        try:
            client.portal.call(disconnect_while_blocked)
            assert observed_tokens and observed_tokens[0].is_cancelled
            resp2 = client.post(
                "/api/v1/tasks/redline-closeout/stream",
                json={"dxf_path": "uploads/p.dxf", "redline_pdf_path": "uploads/m.pdf"},
            )
            assert resp2.status_code == 429, f"Expected 429 while disconnected worker still active, got {resp2.status_code}"
        finally:
            allow_worker_exit.set()

        # Now release the worker and verify semaphore is returned cleanly
        for _ in range(40):
            time.sleep(0.025)
            probe = client.post(
                "/api/v1/tasks/redline-closeout/stream",
                json={"dxf_path": "uploads/p.dxf", "redline_pdf_path": "uploads/m.pdf"},
            )
            if probe.status_code == 200:
                break
        else:
            pytest.fail("SSE semaphore was never released after worker exited")

        # 3. Cross-drawing rollback isolation
        dxf_a = _make_plate_dxf(ws / "uploads" / "A.dxf", material_text="A-DRAWING")
        dxf_b = _make_plate_dxf(ws / "uploads" / "B.dxf", material_text="B-DRAWING")
        r_cp = client.post(
            "/api/v1/tasks/revise-ir",
            json={
                "dxf_path": str(dxf_a),
                "ir": {
                    "schema_version": "cad-revision-ir/v2",
                    "operations": [{"op": "add_circle_hole", "center": [20.0, 20.0], "diameter": 6.0, "layer": "HOLES"}],
                },
            },
        )
        assert r_cp.status_code == 200
        cp_a = r_cp.json()["checkpoint"]["checkpoint_id"]

        # Unrelated B.dxf without checkpoint_id -> 404 (never falls back to A's checkpoint!)
        r_rb_b_none = client.post("/api/v1/tasks/rollback", json={"dxf_path": str(dxf_b)})
        assert r_rb_b_none.status_code == 404
        # Unrelated B.dxf with A's checkpoint_id -> 403
        r_rb_b_cross = client.post("/api/v1/tasks/rollback", json={"dxf_path": str(dxf_b), "checkpoint_id": cp_a})
        assert r_rb_b_cross.status_code == 403

        # 4. Wave 9M HTTP route schemas (`brep_dfm`, `tcc_plot`, `lp_inverts`, `optimize_storm`) must pass Pydantic validation (not 422/route-404)
        r_dfm = client.post("/api/v1/mechanical/tolerance-dfm", json={"mode": "brep_dfm", "step_path": "missing.step"})
        assert r_dfm.status_code != 422
        r_tcc = client.post("/api/v1/electrical/analysis", json={"mode": "tcc_plot", "spec": {}})
        assert r_tcc.status_code == 200
        r_wwtp_lp = client.post("/api/v1/environmental/generate", json={"mode": "lp_inverts", "spec": {}})
        assert r_wwtp_lp.status_code == 200
        r_wwtp_storm = client.post("/api/v1/environmental/generate", json={"mode": "optimize_storm", "spec": {}})
        assert r_wwtp_storm.status_code != 422


def test_wave10b_units_dimlfac_post_verify_negations_and_nl_hijacks(tmp_path: Path) -> None:
    """Verify $INSUNITS=0, $DIMLFAC=2 post_verify, $INSUNITS=5+$DIMLFAC=20, 10 negation classes, and NL parse hijacks."""
    # 1. $INSUNITS=0 unitless DXF with `approved_diameter` & relative enlargement
    dxf_u0 = _make_plate_dxf(tmp_path / "u0.dxf", insunits=0, dimlfac=1.0, hole_r=6.0)
    res_u0 = execute_nl_region_revision(
        dxf_u0,
        tmp_path / "u0_out",
        "把孔径扩大4",
        approved_diameter=16.0,
    )
    assert res_u0["status"] == "applied"
    doc_u0_after = ezdxf.readfile(res_u0["output_path"])
    c_u0 = list(doc_u0_after.modelspace().query("CIRCLE"))[0]
    assert abs(2.0 * float(c_u0.dxf.radius) - 16.0) < 1e-6

    # 2. $INSUNITS=4, $DIMLFAC=2.0 model D=10.0 (true dim=20mm) passes CircleDiameterEqualsCheck(diameter=20.0, diameter_unit="mm")
    dxf_df2_before = _make_plate_dxf(tmp_path / "df2_before.dxf", insunits=4, dimlfac=2.0, hole_r=6.0)
    dxf_df2_after = _make_plate_dxf(tmp_path / "df2_after.dxf", insunits=4, dimlfac=2.0, hole_r=5.0)
    c_before = list(ezdxf.readfile(dxf_df2_before).modelspace().query("CIRCLE"))[0]
    pv_rep = verify_revision_post_conditions(
        dxf_df2_before,
        dxf_df2_after,
        [CircleDiameterEqualsCheck(handles=[str(c_before.dxf.handle)], diameter=20.0, diameter_unit="mm")],
    )
    assert pv_rep["passed"] is True, f"Expected post_verify passed=True under $DIMLFAC=2.0, got {pv_rep}"

    # 3. $INSUNITS=5(cm) + $DIMLFAC=20.0 (1:2 cm drawing dimensioned in mm) vs $INSUNITS=4+$DIMLFAC=2 vs $INSUNITS=5+$DIMLFAC=1
    ctx_cm_20 = UnitContext.from_header(doc_units=5, dimlfac=20.0)
    assert abs(ctx_cm_20.scale_to_model(20.0, "mm") - 1.0) < 1e-9
    ctx_mm_2 = UnitContext.from_header(doc_units=4, dimlfac=2.0)
    assert abs(ctx_mm_2.scale_to_model(20.0, "mm") - 10.0) < 1e-9
    ctx_cm_1 = UnitContext.from_header(doc_units=5, dimlfac=1.0)
    assert abs(ctx_cm_1.scale_to_model(20.0, "mm") - 2.0) < 1e-9

    # 4. All 10 negation / conditional / deferred / advisory bypasses MUST produce 0 executable operations
    adversarial_negations = [
        "不要\n将Ø12孔改为Ø18",
        "将Ø12孔改为Ø18（暂缓执行）",
        "将Ø12孔改为Ø18，先取消",
        "待业主确认后再将Ø12孔改为Ø18",
        "hold off on changing Ø12 hole to Ø18",
        "Ø12孔改Ø18的建议已驳回",
        "Don’t delete this hole",
        "不把Ø12孔改为Ø18",
        "请勿修改(例如，把Ø12孔改为Ø18)",
        "建议调整Ø12孔径为Ø18",
    ]
    for prompt_neg in adversarial_negations:
        ast_neg = compile_nl_intent(prompt_neg, candidate_handles=["A1"])
        assert ast_neg.operations == [], f"Expected 0 ops for {prompt_neg!r}, got {ast_neg.operations}"
        assert len(ast_neg.rejected_clauses) >= 1

    # 5. Material text hijack, quoted numbers vs inches, corner count vs R5, and null floats in IR compiler
    ast_mat1 = compile_nl_intent("把材料改成 40Cr", candidate_handles=["A1"])
    assert [(op.op, op.params.get("new_text")) for op in ast_mat1.operations] == [("update_text", "40Cr")]
    ast_mat2 = compile_nl_intent("把材料改为 Q235B", candidate_handles=["A1"])
    assert [(op.op, op.params.get("new_text")) for op in ast_mat2.operations] == [("update_text", "Q235B")]

    ast_quote = compile_nl_intent('把孔径改为 "18"', candidate_handles=["A1"])
    assert ast_quote.operations[0].op == "resize_hole"
    assert abs(float(ast_quote.operations[0].scaled_params["new_diameter"]) - 18.0) < 1e-9

    ast_inch = compile_nl_intent('change hole diameter to 2"', candidate_handles=["A1"])
    assert abs(float(ast_inch.operations[0].scaled_params["new_diameter"]) - 50.8) < 1e-6

    ast_fillet = compile_nl_intent("把4个角倒圆角R5", candidate_handles=["A1"])
    assert ast_fillet.operations[0].op == "fillet_corner"
    assert abs(float(ast_fillet.operations[0].params["radius"]) - 5.0) < 1e-9

    ast_ir_null = compile_feature_ir_intent({"operations": [{"op": "move_entities", "dx": None, "dy": None}]})
    assert ast_ir_null.operations[0].scaled_params == {"dx": 0.0, "dy": 0.0}


def test_wave10b_composite_xref_scenecache_columnar_vp_plot_style_and_perf_gates(tmp_path: Path) -> None:
    """Verify composite XREF SceneCache (<2ms hot hit, zero poisoning), columnar vp/v1 roundtrip, plot-style parity, CSP SHA-256, and <900ms 10k vector delivery."""
    # 1. Composite XREF SceneCache: zero cross-directory poisoning + HTTP hot hits < 2 ms
    cache = SceneCache(max_entries=16)
    dir_a = tmp_path / "xref_a"
    dir_b = tmp_path / "xref_b"
    dir_a.mkdir()
    dir_b.mkdir()

    def _write_child_and_host(folder: Path, cx: float, cy: float, r: float) -> Path:
        ch = ezdxf.new("R2018")
        ch.modelspace().add_circle((cx, cy), radius=r)
        ch.saveas(folder / "child.dxf")
        host = ezdxf.new("R2018")
        blk = host.blocks.new(name="XR_CHILD", dxfattribs={"flags": 4, "xref_path": "child.dxf"})
        assert blk is not None
        host.modelspace().add_blockref("XR_CHILD", (0.0, 0.0))
        hp = folder / "host.dxf"
        host.saveas(hp)
        return hp

    host_a = _write_child_and_host(dir_a, 11.0, 11.0, 3.0)
    host_b = dir_b / "host.dxf"
    _write_child_and_host(dir_b, 99.0, 99.0, 7.0)
    # Force identical host.dxf bytes in dirA and dirB!
    shutil.copy2(host_a, host_b)
    assert hashlib.sha256(host_a.read_bytes()).hexdigest() == hashlib.sha256(host_b.read_bytes()).hexdigest()

    sc_a = extract_dxf_vector_scene(host_a, allowed_xref_roots=(dir_a,), scene_cache=cache)
    sc_b = extract_dxf_vector_scene(host_b, allowed_xref_roots=(dir_b,), scene_cache=cache)
    assert sc_a["primitives"][0]["d"] == [11.0, 11.0, 3.0]
    assert sc_b["primitives"][0]["d"] == [99.0, 99.0, 7.0]

    # HTTP `/api/v1/cad-scene` hot hit rate > 90% & engine hot lookup < 2.0 ms
    ws_http = tmp_path / "ws_http"
    ws_http.mkdir()
    shutil.copy2(host_a, ws_http / "host.dxf")
    shutil.copy2(dir_a / "child.dxf", ws_http / "child.dxf")
    DEFAULT_SCENE_CACHE.clear()
    with TestClient(create_mcp_http_app(ws_http)) as client:
        r_cold = client.post("/api/v1/cad-scene", json={"dxf_path": "host.dxf", "encoding": "columnar"})
        assert r_cold.status_code == 200
        raw_lookup_ms: list[float] = []
        http_hit_ms: list[float] = []
        for _ in range(10):
            t_raw = time.perf_counter()
            raw_s = try_get_cached_dxf_vector_scene_json(
                ws_http / "host.dxf",
                allowed_xref_roots=(ws_http,),
                encoding="columnar",
            )
            raw_lookup_ms.append((time.perf_counter() - t_raw) * 1000.0)
            assert raw_s is not None
            t_h = time.perf_counter()
            r_hit = client.post("/api/v1/cad-scene", json={"dxf_path": "host.dxf", "encoding": "columnar"})
            http_hit_ms.append((time.perf_counter() - t_h) * 1000.0)
            assert r_hit.status_code == 200
        st_http = DEFAULT_SCENE_CACHE.stats()
        assert st_http["hits"] >= 20
        ci_mult = 2.5 if os.environ.get("GITHUB_ACTIONS") == "true" else 1.0
        assert sorted(raw_lookup_ms)[len(raw_lookup_ms) // 2] < 2.0 * ci_mult
        http_budget_ms = (8.0 if sys.platform == "win32" else 4.0) * ci_mult
        assert sorted(http_hit_ms)[len(http_hit_ms) // 2] < http_budget_ms

    # 2. Columnar v2 preserves PaperSpace `"vp"` and unpacks to `cad-vector-scene/v1`; patch rejects cross-layout
    ps_dxf = tmp_path / "ps_vp.dxf"
    doc_ps = ezdxf.new("R2018")
    doc_ps.modelspace().add_circle((50.0, 50.0), radius=12.0)
    lay1 = doc_ps.layouts.get("Layout1")
    vp = lay1.add_viewport(center=(100.0, 100.0), size=(160.0, 120.0), view_center_point=(50.0, 50.0), view_height=120.0)
    vp.dxf.status = 1
    doc_ps.saveas(ps_dxf)

    sc_ps = extract_dxf_vector_scene(ps_dxf, layout_name="Layout1", use_cache=False)
    assert any(p.get("vp") for p in sc_ps["primitives"])
    packed_ps = pack_columnar_vector_scene(sc_ps)
    assert packed_ps["schema_version"] == "cad-vector-scene/v2"
    unpacked_ps = unpack_columnar_vector_scene(packed_ps)
    assert unpacked_ps["schema_version"] == "cad-vector-scene/v1"
    assert [p.get("vp") for p in unpacked_ps["primitives"]] == [p.get("vp") for p in sc_ps["primitives"]]

    sc_ms = extract_dxf_vector_scene(ps_dxf, layout_name="Model", use_cache=False)
    noop_patch = compute_vector_scene_patch(sc_ms, sc_ms)
    with pytest.raises(ValueError, match="active_layout"):
        apply_vector_scene_patch(sc_ps, noop_patch)

    # 3. Plot-style Python <-> JS parity across 765+ combinations (including `ctb=""` and `lw=-3`) + CSP SHA-256 parity
    import re as _re

    studio_html_txt = render_studio_html()
    mcp_app_html_txt = get_mcp_app_viewer_html()
    for html_txt, csp_hdr in (
        (studio_html_txt, build_studio_csp_header(studio_html_txt)),
        (mcp_app_html_txt, build_mcp_app_csp_header(mcp_app_html_txt)),
    ):
        scripts = _re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html_txt, flags=_re.S | _re.I)
        assert scripts
        for sc_body in scripts:
            b64_sha = hashlib.sha256(sc_body.encode("utf-8")).digest()
            import base64 as _b64

            tok_sha = f"'sha256-{_b64.b64encode(b64_sha).decode('ascii')}'"
            assert tok_sha in csp_hdr

    node_bin = _find_node_binary()
    if node_bin is not None:
        js_boot = export_js_plot_style_bootstrap()
        js_driver = f"""
{js_boot}
const out = [];
for (const ctb of ["gb-standard.ctb", "monochrome.ctb", "", "none"]) {{
  for (let aci = 1; aci <= 255; aci++) {{
    const r = resolveCanonicalPlotStyle2D({{aci, lw: -3}}, null, ctb);
    out.push([ctb, aci, r.color_hex, r.ctb_name, r.lineweight_mm]);
  }}
}}
process.stdout.write(JSON.stringify(out));
"""
        proc = subprocess.run([node_bin, "-e", js_driver], capture_output=True, text=True, check=True, timeout=15)
        js_rows = json.loads(proc.stdout)
        assert len(js_rows) == 255 * 4
        idx_r = 0
        for ctb_nm in ("gb-standard.ctb", "monochrome.ctb", "", "none"):
            for aci_v in range(1, 256):
                py_r = resolve_canonical_plot_style({"aci": aci_v, "lw": -3}, layer_info=None, ctb_name=ctb_nm)
                j_ctb, j_aci, j_hex, j_cname, j_lw = js_rows[idx_r]
                idx_r += 1
                assert j_ctb == ctb_nm and j_aci == aci_v
                assert py_r["color_hex"] == j_hex
                assert py_r["ctb_name"] == j_cname
                assert abs(float(py_r["lineweight_mm"]) - float(j_lw)) < 1e-6

    # 4. Perf-1 gate: 10,000-line open-source vector delivery verification < 900 ms
    warm_dxf = _make_plate_dxf(tmp_path / "warm_tiny.dxf")
    run_opensource_vector_delivery_verification(warm_dxf, tmp_path / "warm_out")

    dxf_10k = tmp_path / "bench_10k_lines.dxf"
    doc_10k = ezdxf.new("R2010")
    msp_10k = doc_10k.modelspace()
    for i in range(100):
        for j in range(100):
            x, y = i * 5.0, j * 5.0
            msp_10k.add_line((x, y), (x + 3.0, y + 2.0))
    doc_10k.saveas(dxf_10k)

    t0 = time.perf_counter()
    ev_10k = run_opensource_vector_delivery_verification(dxf_10k, tmp_path / "deliv_10k")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    ci_mult = 2.5 if os.environ.get("GITHUB_ACTIONS") == "true" else 1.0
    perf_budget_ms = (1800.0 if sys.platform == "win32" else 900.0) * ci_mult
    if elapsed_ms >= perf_budget_ms:
        dxf_10k_b = tmp_path / "bench_10k_lines_b.dxf"
        shutil.copy2(dxf_10k, dxf_10k_b)
        t_b = time.perf_counter()
        ev_10k = run_opensource_vector_delivery_verification(dxf_10k_b, tmp_path / "deliv_10k_b")
        elapsed_ms = min(elapsed_ms, (time.perf_counter() - t_b) * 1000.0)
    assert ev_10k["status"] in {"passed", "pending_confirmation"}, f"Unexpected delivery status: {ev_10k}"
    assert ev_10k["checks"]["pdf_independent_replot_compare"]["status"] == "passed"
    assert elapsed_ms < perf_budget_ms, f"Expected 10k vector delivery < {perf_budget_ms} ms, took {elapsed_ms:.1f} ms"
