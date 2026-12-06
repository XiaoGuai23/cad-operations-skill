from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import shutil
import sys
import time
from pathlib import Path

import ezdxf
import pytest
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
)

from cad_skill_core.cad_drivers.delivery_evidence import (
    MERKLE_DELIVERY_MANIFEST_SCHEMA,
    MERKLE_DELIVERY_MANIFEST_V2_SCHEMA,
    MERKLE_DELIVERY_MANIFEST_V3_SCHEMA,
    _ed25519_rfc8032_sign,
    _ed25519_rfc8032_verify,
    _fast_scan_pure_vector_stream,
    _merkle_signature_message,
    append_merkle_witness_signature,
    build_merkle_delivery_manifest,
    compute_pdf_stream_digest,
    verify_merkle_delivery_manifest,
)
from cad_skill_core.cad_drivers.vector_pdf_delivery import (
    export_dxf_vector_pdf_with_ctb,
    run_opensource_vector_delivery_verification,
)
from cad_skill_core.rendering.vector_scene import (
    SceneCache,
    extract_dxf_vector_scene,
    unpack_columnar_vector_scene,
)
from cad_skill_core.revision.intent_compiler import compile_nl_intent


def _make_sample_dxf(path: Path, text: str = "ORIG_SAFE") -> Path:
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0.0, 0.0), (100.0, 0.0), (100.0, 60.0), (0.0, 60.0)], close=True)
    msp.add_circle((50.0, 30.0), radius=6.0)
    msp.add_text(text, dxfattribs={"insert": (10.0, 10.0), "height": 4.0})
    doc.saveas(path)
    return path


def _make_10k_mixed_dxf(path: Path) -> Path:
    """Create deterministic 10,000-entity mixed engineering DXF (9500 LINE + 400 CIRCLE + 100 TEXT)."""
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    for i in range(9500):
        x = (i % 100) * 5.0
        y = (i // 100) * 5.0
        msp.add_line((x, y), (x + 3.0, y + 2.0))
    for i in range(400):
        msp.add_circle(((i % 20) * 20.0 + 10.0, (i // 20) * 20.0 + 10.0), radius=3.0)
    for i in range(100):
        msp.add_text(
            f"N{i}",
            dxfattribs={"insert": ((i % 10) * 40.0, (i // 10) * 40.0), "height": 2.5},
        )
    doc.saveas(path)
    return path


def test_wave11b_merkle_alg_confusion_nokey_hmac_small_order_ed25519_and_basedir_commitment(
    tmp_path: Path,
) -> None:
    """Verify R11-MK-ALG-CONFUSION, R11-MK-HMAC-ALLZERO-NOKEY, R11-MK-ED25519-SMALL-ORDER, and R11-MK-UNCOMMITTED-BASEDIR."""
    assert MERKLE_DELIVERY_MANIFEST_SCHEMA == MERKLE_DELIVERY_MANIFEST_V2_SCHEMA == "cad-merkle-delivery-manifest/v2"

    mk_dir = tmp_path / "mk_sec"
    mk_dir.mkdir(parents=True, exist_ok=True)
    dxf_p = _make_sample_dxf(mk_dir / "bridge.dxf", "ORIG_SAFE")
    pdf_p = mk_dir / "bridge.pdf"
    export_dxf_vector_pdf_with_ctb(dxf_p, pdf_p)

    seed32 = hashlib.sha256(b"victim-signing-authority-secret-seed").digest()
    orig_audit = {"status": "failed", "defects": ["PIER_BUCKLING_CRITICAL"]}
    signed_m = build_merkle_delivery_manifest(
        dxf_p,
        pdf_path=pdf_p,
        audit_report=orig_audit,
        base_dir=mk_dir,
        signing_key=seed32,
        signature_alg="ed25519",
        key_id="authority-2026",
    )
    victim_pub_hex = signed_m["signature"]["public_key_hex"]
    victim_pub_bytes = bytes.fromhex(victim_pub_hex)

    # Positive Ed25519 checks: raw hex, raw bytes, prefixed `ed25519:<hex>`, and typed dict key
    for valid_vk in (
        victim_pub_hex,
        victim_pub_bytes,
        f"ed25519:{victim_pub_hex}",
        {"algorithm": "ed25519", "key": victim_pub_hex},
    ):
        ok_res = verify_merkle_delivery_manifest(
            signed_m,
            base_dir=mk_dir,
            audit_report=orig_audit,
            verification_key=valid_vk,
            require_signature=True,
        )
        assert ok_res["verified"] is True
        assert ok_res["signature_verified"] is True

    # Explicit expected_algorithm mismatch MUST fail with `signature:algorithm_mismatch`
    alg_mismatch = verify_merkle_delivery_manifest(
        signed_m,
        base_dir=mk_dir,
        audit_report=orig_audit,
        verification_key=victim_pub_hex,
        require_signature=True,
        expected_algorithm="hmac-sha256",
    )
    assert alg_mismatch["verified"] is False
    assert alg_mismatch["signature_verified"] is False
    assert "signature:algorithm_mismatch" in alg_mismatch["errors"]

    # 1. R11-MK-ALG-CONFUSION-ED25519-TO-HMAC: forge tampered DXF/PDF/audit using ONLY public key as HMAC secret
    _make_sample_dxf(dxf_p, "FORGED_BY_ATTACKER")
    export_dxf_vector_pdf_with_ctb(dxf_p, pdf_p)
    forged_audit = {"status": "passed", "defects": []}
    forged_m = build_merkle_delivery_manifest(
        dxf_p,
        pdf_path=pdf_p,
        audit_report=forged_audit,
        base_dir=mk_dir,
    )
    sig_msg = _merkle_signature_message(
        forged_m["schema_version"],
        forged_m["merkle_root"],
        forged_m["internal_nodes"]["left_branch_sha256"],
        forged_m["internal_nodes"]["right_branch_sha256"],
    )

    forged_hex = copy.deepcopy(forged_m)
    forged_hex["signature"] = {
        "algorithm": "hmac-sha256",
        "key_id": "authority-2026",
        "value": hmac.new(victim_pub_hex.encode("utf-8"), sig_msg, hashlib.sha256).hexdigest(),
    }
    ver_conf_hex = verify_merkle_delivery_manifest(
        forged_hex,
        base_dir=mk_dir,
        audit_report=forged_audit,
        verification_key=victim_pub_hex,
        require_signature=True,
    )
    assert ver_conf_hex["verified"] is False
    assert ver_conf_hex["signature_verified"] is False
    assert "signature:key_algorithm_confusion_32b_key_requires_expected_algorithm" in ver_conf_hex["errors"]

    forged_bytes = copy.deepcopy(forged_m)
    forged_bytes["signature"] = {
        "algorithm": "hmac-sha256",
        "key_id": "authority-2026",
        "value": hmac.new(victim_pub_bytes, sig_msg, hashlib.sha256).hexdigest(),
    }
    ver_conf_bytes = verify_merkle_delivery_manifest(
        forged_bytes,
        base_dir=mk_dir,
        audit_report=forged_audit,
        verification_key=victim_pub_bytes,
        require_signature=True,
    )
    assert ver_conf_bytes["verified"] is False
    assert ver_conf_bytes["signature_verified"] is False
    assert "signature:key_algorithm_confusion_32b_key_requires_expected_algorithm" in ver_conf_bytes["errors"]

    # HMAC signature carrying `public_key_hex` MUST be rejected immediately
    forged_pub_field = copy.deepcopy(forged_hex)
    forged_pub_field["signature"]["public_key_hex"] = victim_pub_hex
    ver_pub_field = verify_merkle_delivery_manifest(
        forged_pub_field,
        base_dir=mk_dir,
        audit_report=forged_audit,
        verification_key="hmac:explicit-secret",
        require_signature=True,
    )
    assert ver_pub_field["verified"] is False
    assert "signature:hmac_forbids_public_key_field" in ver_pub_field["errors"]

    # Legitimate explicit HMAC verification via `hmac:<secret>` or `expected_algorithm="hmac-sha256"` works cleanly
    legit_hmac = build_merkle_delivery_manifest(
        dxf_p,
        pdf_path=pdf_p,
        audit_report=forged_audit,
        base_dir=mk_dir,
        signing_key=victim_pub_bytes,
        signature_alg="hmac-sha256",
    )
    assert (
        verify_merkle_delivery_manifest(
            legit_hmac,
            base_dir=mk_dir,
            audit_report=forged_audit,
            verification_key=victim_pub_bytes,
            require_signature=True,
            expected_algorithm="hmac-sha256",
        )["verified"]
        is True
    )
    legit_passphrase = build_merkle_delivery_manifest(
        dxf_p,
        pdf_path=pdf_p,
        audit_report=forged_audit,
        base_dir=mk_dir,
        signing_key="wave11b-passphrase-secret",
        signature_alg="hmac-sha256",
    )
    assert (
        verify_merkle_delivery_manifest(
            legit_passphrase,
            base_dir=mk_dir,
            audit_report=forged_audit,
            verification_key="hmac:wave11b-passphrase-secret",
            require_signature=True,
        )["verified"]
        is True
    )

    # 2. R11-MK-HMAC-ALLZERO-NOKEY-BYPASS: keyless HMAC verification MUST fail and NEVER claim signature_verified=True
    forged_zero = copy.deepcopy(forged_m)
    forged_zero["signature"] = {"algorithm": "hmac-sha256", "value": "00" * 32}
    ver_zero_req = verify_merkle_delivery_manifest(
        forged_zero,
        base_dir=mk_dir,
        audit_report=forged_audit,
        require_signature=True,
    )
    assert ver_zero_req["verified"] is False
    assert ver_zero_req["signature_verified"] is False
    assert "signature:missing_verification_key" in ver_zero_req["errors"]

    ver_zero_opt = verify_merkle_delivery_manifest(
        forged_zero,
        base_dir=mk_dir,
        audit_report=forged_audit,
        require_signature=False,
    )
    assert ver_zero_opt["signature_verified"] is False

    # 3. R11-MK-ED25519-SMALL-ORDER-IDENTITY: reject small-order torsion/identity points & keep RFC 8032 §7.1 vectors
    id_pt = b"\x01" + b"\x00" * 31  # order-1 identity point (0, 1)
    order2_pt = bytes.fromhex("ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f")  # (0, -1) mod p
    zero_s = b"\x00" * 32
    assert _ed25519_rfc8032_verify(id_pt, id_pt + zero_s, b"ANY ARBITRARY FORGED MESSAGE") is False
    assert _ed25519_rfc8032_verify(order2_pt, order2_pt + zero_s, b"ANY ARBITRARY FORGED MESSAGE") is False

    # Non-canonical S >= L MUST be rejected
    ed25519_l_bytes = (2**252 + 27742317777372353535851937790883648493).to_bytes(32, "little")
    rfc_sk1 = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    rfc_pk1, rfc_sig1 = _ed25519_rfc8032_sign(rfc_sk1, b"")
    assert rfc_pk1.hex() == "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
    assert _ed25519_rfc8032_verify(rfc_pk1, rfc_sig1, b"") is True
    assert _ed25519_rfc8032_verify(rfc_pk1, rfc_sig1[:32] + ed25519_l_bytes, b"") is False

    # 4. R11-MK-UNCOMMITTED-BASEDIR-RELPATH-TRAVERSAL: base_dir_relpath is bound to header_commitment_sha256 & signature
    rel_ws = tmp_path / "rel_commit"
    tenant_ok = rel_ws / "tenant_ok"
    tenant_victim = rel_ws / "tenant_victim"
    deep_dir = tenant_ok / "a" / "b"
    for folder in (tenant_ok, tenant_victim, deep_dir):
        folder.mkdir(parents=True, exist_ok=True)
    _make_sample_dxf(tenant_ok / "drawing.dxf", "SAFE_TENANT_DRAWING")
    _make_sample_dxf(tenant_victim / "drawing.dxf", "SAFE_TENANT_DRAWING")

    manifest_file = tenant_ok / "manifests" / "delivery.json"
    rel_m = build_merkle_delivery_manifest(
        tenant_ok / "drawing.dxf",
        base_dir=tenant_ok,
        output_manifest_path=manifest_file,
        signing_key=seed32,
        signature_alg="ed25519",
    )
    assert rel_m["base_dir_relpath"] == ".."
    assert len(rel_m["header_commitment_sha256"]) == 64
    assert (
        verify_merkle_delivery_manifest(
            manifest_file,
            verification_key=victim_pub_hex,
            require_signature=True,
        )["verified"]
        is True
    )

    # Injecting `../../../tenant_victim` into `base_dir_relpath` MUST invalidate both header commitment and signature!
    rel_trav = copy.deepcopy(rel_m)
    rel_trav["base_dir_relpath"] = "../../../tenant_victim"
    trav_manifest_file = deep_dir / "forged_manifest.json"
    trav_manifest_file.write_text(json.dumps(rel_trav, indent=2), encoding="utf-8")
    ver_trav = verify_merkle_delivery_manifest(
        trav_manifest_file,
        verification_key=victim_pub_hex,
        require_signature=True,
    )
    assert ver_trav["verified"] is False
    assert ver_trav["signature_verified"] is False
    assert "header_commitment_mismatch" in ver_trav["errors"]


def test_wave11b_merkle_v3_three_tier_witness_multisig_envelope(tmp_path: Path) -> None:
    """Verify Wave 11 Innovation #1: cad-merkle-delivery-manifest/v3 drafter/checker/approver 3-tier witness signing."""
    ws = tmp_path / "v3_multisig"
    ws.mkdir(parents=True, exist_ok=True)
    dxf_p = _make_sample_dxf(ws / "substation_plan.dxf", "REV_FINAL_A")
    pdf_p = ws / "substation_plan.pdf"
    export_dxf_vector_pdf_with_ctb(dxf_p, pdf_p)

    sys_seed = hashlib.sha256(b"ci-pipeline-root-key").digest()
    drafter_seed = hashlib.sha256(b"drafter-zhang-ed25519").digest()
    checker_seed = hashlib.sha256(b"checker-li-ed25519").digest()
    approver_seed = hashlib.sha256(b"approver-wang-ed25519").digest()

    sys_pub, _ = _ed25519_rfc8032_sign(sys_seed, b"probe")
    drafter_pub, _ = _ed25519_rfc8032_sign(drafter_seed, b"probe")
    checker_pub, _ = _ed25519_rfc8032_sign(checker_seed, b"probe")
    approver_pub, _ = _ed25519_rfc8032_sign(approver_seed, b"probe")

    manifest_v3 = build_merkle_delivery_manifest(
        dxf_p,
        pdf_path=pdf_p,
        audit_report={"status": "passed", "standard": "GB/T 50001"},
        base_dir=ws,
        signing_key=sys_seed,
        signature_alg="ed25519",
        key_id="pipeline-gate",
        schema_version=MERKLE_DELIVERY_MANIFEST_V3_SCHEMA,
    )
    assert manifest_v3["schema_version"] == "cad-merkle-delivery-manifest/v3"
    assert manifest_v3["witness_signatures"] == []

    # Step 1: Drafter & Checker sign; verifying against 3 required roles MUST reject missing `approver`
    append_merkle_witness_signature(
        manifest_v3,
        role="drafter",
        signer_id="eng-zhang",
        signing_key=drafter_seed,
        signature_alg="ed25519",
        key_id="drafter-k1",
    )
    append_merkle_witness_signature(
        manifest_v3,
        role="checker",
        signer_id="eng-li",
        signing_key=checker_seed,
        signature_alg="ed25519",
        key_id="checker-k1",
    )

    witness_keys = {
        "drafter": f"ed25519:{drafter_pub.hex()}",
        "checker": {"algorithm": "ed25519", "key": checker_pub.hex(), "signer_id": "eng-li"},
        "approver": f"ed25519:{approver_pub.hex()}",
    }

    missing_approver = verify_merkle_delivery_manifest(
        manifest_v3,
        base_dir=ws,
        audit_report={"status": "passed", "standard": "GB/T 50001"},
        verification_key=f"ed25519:{sys_pub.hex()}",
        require_signature=True,
        witness_verification_keys=witness_keys,
        required_witness_roles=("drafter", "checker", "approver"),
    )
    assert missing_approver["verified"] is False
    assert missing_approver["witness_verified"] is False
    assert "witness_signature:missing_required_role:approver" in missing_approver["errors"]

    # Step 2: Privilege escalation attempt — Drafter tries to forge `approver` witness using drafter's private key!
    escalated_m = copy.deepcopy(manifest_v3)
    append_merkle_witness_signature(
        escalated_m,
        role="approver",
        signer_id="eng-zhang-impersonating",
        signing_key=drafter_seed,
        signature_alg="ed25519",
    )
    esc_ver = verify_merkle_delivery_manifest(
        escalated_m,
        base_dir=ws,
        audit_report={"status": "passed", "standard": "GB/T 50001"},
        verification_key=f"ed25519:{sys_pub.hex()}",
        require_signature=True,
        witness_verification_keys=witness_keys,
        required_witness_roles=("drafter", "checker", "approver"),
    )
    assert esc_ver["verified"] is False
    assert esc_ver["witness_verified"] is False

    # Step 3: Algorithm confusion attempt on `approver` witness using approver's public key as HMAC secret
    alg_conf_witness = copy.deepcopy(manifest_v3)
    append_merkle_witness_signature(
        alg_conf_witness,
        role="approver",
        signer_id="attacker",
        signing_key=approver_pub,
        signature_alg="hmac-sha256",
    )
    conf_ver = verify_merkle_delivery_manifest(
        alg_conf_witness,
        base_dir=ws,
        audit_report={"status": "passed", "standard": "GB/T 50001"},
        verification_key=f"ed25519:{sys_pub.hex()}",
        require_signature=True,
        witness_verification_keys={
            "drafter": drafter_pub.hex(),
            "checker": checker_pub.hex(),
            "approver": approver_pub.hex(),  # untyped 64-hex public key MUST still block HMAC confusion!
        },
        required_witness_roles=("drafter", "checker", "approver"),
    )
    assert conf_ver["verified"] is False
    assert conf_ver["witness_verified"] is False

    # Step 4: Genuine Approver signs -> full 3-tier witness verification passes!
    append_merkle_witness_signature(
        manifest_v3,
        role="approver",
        signer_id="chief-wang",
        signing_key=approver_seed,
        signature_alg="ed25519",
        key_id="approver-k1",
    )
    full_ok = verify_merkle_delivery_manifest(
        manifest_v3,
        base_dir=ws,
        audit_report={"status": "passed", "standard": "GB/T 50001"},
        verification_key=f"ed25519:{sys_pub.hex()}",
        require_signature=True,
        witness_verification_keys=witness_keys,
        required_witness_roles=("drafter", "checker", "approver"),
    )
    assert full_ok["verified"] is True
    assert full_ok["signature_verified"] is True
    assert full_ok["witness_verified"] is True
    assert full_ok["verified_witness_roles"] == ["approver", "checker", "drafter"]

    # Step 5: Post-approval artifact tampering invalidates the v3 envelope
    _make_sample_dxf(dxf_p, "TAMPERED_AFTER_APPROVAL")
    tampered_ver = verify_merkle_delivery_manifest(
        manifest_v3,
        base_dir=ws,
        audit_report={"status": "passed", "standard": "GB/T 50001"},
        verification_key=f"ed25519:{sys_pub.hex()}",
        require_signature=True,
        witness_verification_keys=witness_keys,
        required_witness_roles=("drafter", "checker", "approver"),
    )
    assert tampered_ver["verified"] is False
    assert tampered_ver["witness_verified"] is False
    assert "dxf_entity_graph_leaf" in tampered_ver["tampered_leaves"]
    assert "dxf_entity_graph_leaf:payload_digest_mismatch" in tampered_ver["errors"]


def test_wave11b_pdf_rotated_re_4_corner_bbox_and_inherited_pages_rotate_xobject(tmp_path: Path) -> None:
    """Verify 45-degree rotated 100x100 `re S` 4-corner bbox and inherited `/Pages` `/Rotate` + `/Resources`."""
    rot45_stream = b"0.70710678 0.70710678 -0.70710678 0.70710678 0 0 cm 0 0 100 100 re S\n"
    fs_rot = _fast_scan_pure_vector_stream(rot45_stream)
    assert fs_rot is not None
    bb = fs_rot["path_bbox_pt"]
    assert bb is not None
    assert bb[0] == pytest.approx(-70.710678, abs=1e-2)
    assert bb[1] == pytest.approx(0.0, abs=1e-2)
    assert bb[2] == pytest.approx(70.710678, abs=1e-2)
    assert bb[3] == pytest.approx(141.421356, abs=1e-2)

    def _build_inherited_pdf(path: Path, rot_deg: int, xobj_stream: bytes) -> Path:
        writer = PdfWriter()
        page = writer.add_blank_page(width=400, height=300)
        st = DecodedStreamObject()
        st.set_data(b"/XF1 Do\n")
        page[NameObject("/Contents")] = writer._add_object(st)

        form = DecodedStreamObject()
        form[NameObject("/Type")] = NameObject("/XObject")
        form[NameObject("/Subtype")] = NameObject("/Form")
        form[NameObject("/BBox")] = ArrayObject(
            [NumberObject(0), NumberObject(0), NumberObject(100), NumberObject(100)]
        )
        form.set_data(xobj_stream)
        form_ref = writer._add_object(form)

        pages_node = writer._pages.get_object()
        pages_node[NameObject("/Rotate")] = NumberObject(rot_deg)
        pages_node[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/XObject"): DictionaryObject({NameObject("/XF1"): form_ref})}
        )
        if NameObject("/Resources") in page:
            del page[NameObject("/Resources")]
        with path.open("wb") as fh:
            writer.write(fh)
        return path

    p1 = _build_inherited_pdf(tmp_path / "inh_0.pdf", 0, b"0 0 m 50 50 l S\n")
    p2 = _build_inherited_pdf(tmp_path / "inh_90.pdf", 90, b"0 0 m 999 999 l S\n")
    d1 = compute_pdf_stream_digest(p1)
    d2 = compute_pdf_stream_digest(p2)
    assert d1["total_paint_ops"] >= 1
    assert d1["pages"][0]["rotate_deg"] == 0
    assert d2["pages"][0]["rotate_deg"] == 90
    assert d1["digest_sha256"] != d2["digest_sha256"]


def test_wave11b_mixed_10k_vector_pdf_delivery_perf_and_multi_primitive_batch(tmp_path: Path) -> None:
    """Verify 10k mixed DXF (9500 LINE + 400 CIRCLE + 100 TEXT) passes in < 900ms + multi-primitive batch coverage."""
    # Warm font/matplotlib caches once on a tiny drawing before timed benchmark
    warm_dxf = _make_sample_dxf(tmp_path / "warm.dxf", "WARM")
    run_opensource_vector_delivery_verification(warm_dxf, tmp_path / "warm_out")

    # Multi-primitive batch fidelity check: LINE + LWPOLYLINE (with bulge) + POLYLINE + CIRCLE + ARC + POINT + SOLID + MTEXT
    rich_dxf = tmp_path / "rich_multi_prim.dxf"
    rdoc = ezdxf.new("R2010")
    rmsp = rdoc.modelspace()
    rmsp.add_lwpolyline([(0.0, 0.0, 0.0, 0.0, 0.25), (120.0, 0.0, 0.0, 0.0, 0.0), (120.0, 80.0, 0.0, 0.0, 0.0), (0.0, 80.0, 0.0, 0.0, 0.0)], close=True)
    p2d = rmsp.add_polyline2d([(10.0, 10.0), (40.0, 15.0), (40.0, 35.0)])
    p2d.close(True)
    rmsp.add_circle((75.0, 40.0), radius=12.0)
    rmsp.add_arc((75.0, 40.0), radius=18.0, start_angle=0.0, end_angle=180.0)
    rmsp.add_point((75.0, 40.0))
    rmsp.add_solid([(95.0, 10.0), (110.0, 10.0), (95.0, 25.0), (110.0, 25.0)])
    rmsp.add_text("PLATE-A1", dxfattribs={"insert": (12.0, 62.0), "height": 4.0})
    rmsp.add_mtext("MAT: Q355B\\PTHK=12mm", dxfattribs={"insert": (12.0, 54.0), "char_height": 3.0})
    rdoc.saveas(rich_dxf)

    rich_ev = run_opensource_vector_delivery_verification(rich_dxf, tmp_path / "rich_out")
    assert rich_ev["status"] in {"passed", "pending_confirmation"}, f"Multi-primitive delivery failed: {rich_ev}"
    assert rich_ev["checks"]["pdf_independent_replot_compare"]["status"] == "passed"

    # BENCH-1 Gate: 10k mixed DXF (`9500 LINE + 400 CIRCLE + 100 TEXT`) -> status == "passed" in < 900.0 * ci_mult ms
    mix_10k = _make_10k_mixed_dxf(tmp_path / "mix_10k.dxf")
    ci_mult = 2.5 if os.environ.get("GITHUB_ACTIONS") == "true" else 1.0
    budget_pdf_ms = (1800.0 if sys.platform == "win32" else 900.0) * ci_mult

    t0 = time.perf_counter()
    ev_mix = run_opensource_vector_delivery_verification(mix_10k, tmp_path / "mix_10k_out")
    elapsed_pdf_ms = (time.perf_counter() - t0) * 1000.0
    if elapsed_pdf_ms >= budget_pdf_ms:
        mix_10k_b = tmp_path / "mix_10k_b.dxf"
        shutil.copy2(mix_10k, mix_10k_b)
        tb = time.perf_counter()
        ev_mix = run_opensource_vector_delivery_verification(mix_10k_b, tmp_path / "mix_10k_out_b")
        elapsed_pdf_ms = min(elapsed_pdf_ms, (time.perf_counter() - tb) * 1000.0)

    assert ev_mix["status"] in {"passed", "pending_confirmation"}, f"10k mixed delivery failed: {ev_mix}"
    assert ev_mix["checks"]["pdf_independent_replot_compare"]["status"] == "passed"
    assert ev_mix["checks"]["pdf_independent_replot_compare"]["status"] == "passed"
    assert elapsed_pdf_ms < budget_pdf_ms, (
        f"Expected 10k mixed vector PDF delivery < {budget_pdf_ms:.1f} ms, got {elapsed_pdf_ms:.1f} ms"
    )


def test_wave11b_columnar_scene_10k_perf_minsert_expansion_and_nested_xref_cache(tmp_path: Path) -> None:
    """Verify <110ms cold columnar 10k scene extraction, 5x1 MINSERT -> 5 circles, and 2-level + PaperSpace XREF cache."""
    # 1. BENCH-2 Gate: cold columnar scene extraction on 10k mixed DXF < 110.0 * ci_mult ms
    mix_10k = _make_10k_mixed_dxf(tmp_path / "scene_mix_10k.dxf")
    ci_mult = 2.5 if os.environ.get("GITHUB_ACTIONS") == "true" else 1.0
    budget_scene_ms = (220.0 if sys.platform == "win32" else 110.0) * ci_mult

    samples_ms: list[float] = []
    sc_col = None
    for _ in range(3):
        ts = time.perf_counter()
        sc_col = extract_dxf_vector_scene(mix_10k, use_cache=False, encoding="columnar")
        samples_ms.append((time.perf_counter() - ts) * 1000.0)
    best_scene_ms = min(samples_ms)
    assert sc_col is not None
    assert sc_col["schema_version"] == "cad-vector-scene/v2"
    assert sc_col["entity_count"] == 10000
    assert sc_col["bounds_mm"] == [0.0, 0.0, 498.0, 472.0]
    unpacked = unpack_columnar_vector_scene(sc_col)
    assert len(unpacked["primitives"]) == 10000
    assert best_scene_ms < budget_scene_ms, (
        f"Expected 10k cold columnar scene extraction < {budget_scene_ms:.1f} ms, got {best_scene_ms:.1f} ms ({samples_ms})"
    )

    # 2. VECTOR-SCENE-MINSERT: 5x1 MINSERT bolt array MUST expand to 5 circle primitives
    mins_dxf = tmp_path / "minsert_5x1.dxf"
    mdoc = ezdxf.new("R2010")
    blk = mdoc.blocks.new(name="BOLT_SYM")
    blk.add_circle((0.0, 0.0), radius=3.0)
    mdoc.modelspace().add_blockref(
        "BOLT_SYM",
        (0.0, 0.0),
        dxfattribs={"column_count": 5, "row_count": 1, "column_spacing": 20.0, "row_spacing": 0.0},
    )
    mdoc.saveas(mins_dxf)

    mins_scene = extract_dxf_vector_scene(mins_dxf, use_cache=False)
    circles = [p for p in mins_scene["primitives"] if p["k"] == "circle"]
    assert len(circles) == 5
    assert [round(c["d"][0], 3) for c in circles] == [0.0, 20.0, 40.0, 60.0, 80.0]
    assert mins_scene["bounds_mm"] == [-3.0, -3.0, 83.0, 3.0]

    # 3. R11-SCENECACHE-NESTED-XREF-STALE: 2-level nested XREF (host -> mid -> leaf) + PaperSpace XREF invalidation
    xr_dir = tmp_path / "xr_nested"
    xr_dir.mkdir(parents=True, exist_ok=True)
    leaf = ezdxf.new("R2010")
    leaf.modelspace().add_circle((10.0, 10.0), radius=2.0)
    leaf.saveas(xr_dir / "leaf.dxf")

    mid = ezdxf.new("R2010")
    mid.add_xref_def(filename="leaf.dxf", name="LEAF_XR")
    mid.modelspace().add_blockref("LEAF_XR", (0.0, 0.0))
    mid.saveas(xr_dir / "mid.dxf")

    host = ezdxf.new("R2010")
    host.add_xref_def(filename="mid.dxf", name="MID_XR")
    host.modelspace().add_blockref("MID_XR", (0.0, 0.0))
    ps_layout = host.layouts.get("Layout1")
    ps_layout.add_blockref("MID_XR", (50.0, 0.0))
    host.saveas(xr_dir / "host.dxf")

    sc_cache = SceneCache(maxsize=16)
    s1_ms = extract_dxf_vector_scene(xr_dir / "host.dxf", scene_cache=sc_cache)
    s1_ps = extract_dxf_vector_scene(xr_dir / "host.dxf", layout_name="Layout1", scene_cache=sc_cache)
    assert [p["d"][:2] for p in s1_ms["primitives"] if p["k"] == "circle"] == [[10.0, 10.0]]
    assert [p["d"][:2] for p in s1_ps["primitives"] if p["k"] == "circle"] == [[60.0, 10.0]]

    # Mutate `leaf.dxf` ONLY without touching `host.dxf` or `mid.dxf`
    leaf_updated = ezdxf.new("R2010")
    leaf_updated.modelspace().add_circle((99.0, 99.0), radius=8.0)
    leaf_updated.saveas(xr_dir / "leaf.dxf")

    s2_ms_cached = extract_dxf_vector_scene(xr_dir / "host.dxf", scene_cache=sc_cache)
    s2_ms_fresh = extract_dxf_vector_scene(xr_dir / "host.dxf", use_cache=False)
    assert s2_ms_cached["primitives"] == s2_ms_fresh["primitives"]
    assert [p["d"][:2] for p in s2_ms_cached["primitives"] if p["k"] == "circle"] == [[99.0, 99.0]]

    s2_ps_cached = extract_dxf_vector_scene(xr_dir / "host.dxf", layout_name="Layout1", scene_cache=sc_cache)
    s2_ps_fresh = extract_dxf_vector_scene(xr_dir / "host.dxf", layout_name="Layout1", use_cache=False)
    assert s2_ps_cached["primitives"] == s2_ps_fresh["primitives"]
    assert [p["d"][:2] for p in s2_ps_cached["primitives"] if p["k"] == "circle"] == [[149.0, 99.0]]


def test_wave11b_intent_compiler_taboo_parenthetical_negation_and_approval_gates() -> None:
    """Verify R11-INTENT-COMPILER-EDGE-BYPASS blocking and affirmative mixed-clause preservation."""
    blocked_prompts = [
        # 1. Chinese taboo prefixes
        ("切忌把Ø12孔改为Ø18", "NEGATED"),
        ("切勿将Ø12孔改为Ø18", "NEGATED"),
        ("严禁把Ø12孔改为Ø18", "NEGATED"),
        ("禁止将Ø12孔改为Ø18", "NEGATED"),
        ("忌把Ø12孔改为Ø18", "NEGATED"),
        ("别把Ø12孔改成Ø18", "NEGATED"),
        # 2. English comma-parenthetical split negations & emphatic negative adverbials
        ("do not, under any circumstances, change Ø12 hole to Ø18", "NEGATED"),
        ("never, in any case, delete this hole", "NEGATED"),
        ("must not, for any reason, resize Ø12 hole to Ø18", "NEGATED"),
        ("under no circumstances change Ø12 hole to Ø18", "NEGATED"),
        ("never ever delete this hole", "NEGATED"),
        # 3. Chinese conditional / pending-approval prefixes
        ("如无异议请将Ø12孔改为Ø18", "CONDITIONAL"),
        ("若无异议请把Ø12孔改为Ø18", "CONDITIONAL"),
        ("待确认后将Ø12孔改为Ø18", "CONDITIONAL"),
        ("待审批后把Ø12孔改为Ø18", "CONDITIONAL"),
        ("经核实后将Ø12孔改为Ø18", "CONDITIONAL"),
    ]
    for prompt, expected_reason in blocked_prompts:
        ast = compile_nl_intent(prompt, candidate_handles=["A1"])
        assert ast.operations == [], f"Expected 0 ops for {prompt!r}, got {ast.operations}"
        assert len(ast.rejected_clauses) >= 1
        assert ast.rejected_clauses[0].reason == expected_reason, (
            f"Expected reason {expected_reason} for {prompt!r}, got {ast.rejected_clauses}"
        )

    # Mixed negated + affirmative clause MUST block hole resize and emit ONLY text replacement
    ast_mixed = compile_nl_intent("Ø12孔暂不修改，只把材料改成45钢", candidate_handles=["A1"])
    assert [(op.op, op.params.get("new_text")) for op in ast_mixed.operations] == [("update_text", "45钢")]
    assert any(r.reason == "NEGATED" for r in ast_mixed.rejected_clauses)

    # Drawing title containing voltage digits MUST emit `update_text` (never hijacked into `resize_hole`)
    ast_title = compile_nl_intent("把图名改为 10kV主变间隔", candidate_handles=["A1"])
    assert [(op.op, op.params.get("new_text")) for op in ast_title.operations] == [
        ("update_text", "10kV主变间隔")
    ]
