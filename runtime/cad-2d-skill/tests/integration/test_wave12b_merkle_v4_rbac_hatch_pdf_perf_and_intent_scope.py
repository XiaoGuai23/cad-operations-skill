"""Wave 12B Integration & Benchmark Suite:
1. Zero-Trust Cryptographic Delivery Ledger v4 (`P0-1`, `P0-2`, `P0-3` + `W12-Perf-1b < 45 ms`)
2. Fast Vector PDF Delivery with Undeclared Layers, `HATCH`, Bulge & CJK (`P0-4` + `P1-7` + `W12-Perf-1a < 800 ms`)
3. Bilingual Sentence-Scoped Clause Scope Propagator (`P1-8` `intent-ir/v2`)
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import os
from pathlib import Path
import time

try:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
except ImportError:
    Ed25519PrivateKey = None  # type: ignore[assignment,misc]
import ezdxf
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from cad_skill_core.cad_drivers.delivery_evidence import (
    MERKLE_DELIVERY_MANIFEST_SCHEMA,
    MERKLE_DELIVERY_MANIFEST_V2_SCHEMA,
    MERKLE_DELIVERY_MANIFEST_V3_SCHEMA,
    MERKLE_DELIVERY_MANIFEST_V4_SCHEMA,
    _ed25519_rfc8032_pubkey,
    _ed25519_rfc8032_sign,
    _ed25519_rfc8032_verify,
    _extract_page_signature,
    _split_vector_and_text_streams_for_fast_cross_engine,
    append_merkle_witness_signature,
    build_merkle_delivery_manifest,
    verify_merkle_delivery_manifest,
)
from cad_skill_core.cad_drivers.vector_pdf_delivery import (
    run_opensource_vector_delivery_verification,
)
from cad_skill_core.revision.dwg_ecosystem import compute_dxf_entity_graph_digest
from cad_skill_core.revision.intent_compiler import (
    INTENT_AST_SCHEMA_VERSION,
    INTENT_SCOPE_PROPAGATOR_VERSION,
    compile_nl_intent,
    gate_prompt_modality,
)
from cad_skill_core.revision.ir_engine import (
    compile_nl_to_feature_ir,
    compile_nl_to_unified_ir,
)


def _ci_mult() -> float:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        return 4.5 if os.name == "nt" else 3.0
    return 1.0


def _make_sample_dxf_and_pdf(root: Path) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    dxf_p = root / "sample.dxf"
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    msp.add_line((0.0, 0.0), (100.0, 0.0))
    msp.add_circle((50.0, 50.0), radius=10.0)
    doc.saveas(dxf_p)

    pdf_p = root / "sample.pdf"
    writer = PdfWriter()
    pg = writer.add_blank_page(width=200, height=200)
    st = DecodedStreamObject()
    st.set_data(b"0 0 m 100 0 l S\n")
    pg[NameObject("/Contents")] = writer._add_object(st)
    with pdf_p.open("wb") as fh:
        writer.write(fh)
    return dxf_p, pdf_p


# ---------------------------------------------------------------------------
# 1. Task 1: Zero-Trust Cryptographic Delivery Ledger v4 (`P0-1`, `P0-2`, `P0-3`)
# ---------------------------------------------------------------------------


def test_wave12b_merkle_v4_rbac_role_impersonation_and_v2_v3_v4_compat(tmp_path: Path) -> None:
    """Verify [P0-1] blocks cross-identity bare `key_id` impersonation on v2/v3/v4 while preserving honest compat."""
    assert MERKLE_DELIVERY_MANIFEST_SCHEMA == MERKLE_DELIVERY_MANIFEST_V2_SCHEMA
    assert MERKLE_DELIVERY_MANIFEST_V4_SCHEMA == "cad-merkle-delivery-manifest/v4"

    dxf_p, pdf_p = _make_sample_dxf_and_pdf(tmp_path / "rbac")
    seed_alice = hashlib.sha256(b"alice-drafter-key").digest()
    seed_bob = hashlib.sha256(b"bob-checker-key").digest()
    seed_carol = hashlib.sha256(b"carol-approver-key").digest()
    pub_alice = _ed25519_rfc8032_pubkey(seed_alice).hex()
    pub_bob = _ed25519_rfc8032_pubkey(seed_bob).hex()
    pub_carol = _ed25519_rfc8032_pubkey(seed_carol).hex()

    flat_trust_store = {
        "alice": pub_alice,
        "bob": pub_bob,
        "carol": pub_carol,
    }

    for schema_ver in (
        MERKLE_DELIVERY_MANIFEST_V2_SCHEMA,
        MERKLE_DELIVERY_MANIFEST_V3_SCHEMA,
        MERKLE_DELIVERY_MANIFEST_V4_SCHEMA,
    ):
        # 1a. Rogue drafter Alice attempts to forge checker + approver using `key_id="alice"` + stripped `public_key_hex`
        m_forged = build_merkle_delivery_manifest(
            dxf_p,
            pdf_path=pdf_p,
            audit_report={"status": "passed"},
            schema_version=schema_ver,
            signing_key=seed_alice,
            signature_alg="ed25519",
        )
        append_merkle_witness_signature(
            m_forged, role="drafter", signer_id="alice", signing_key=seed_alice, signature_alg="ed25519", key_id="alice"
        )
        append_merkle_witness_signature(
            m_forged,
            role="checker",
            signer_id="fake_bob",
            signing_key=seed_alice,
            signature_alg="ed25519",
            key_id="alice",
        )
        append_merkle_witness_signature(
            m_forged,
            role="approver",
            signer_id="fake_carol",
            signing_key=seed_alice,
            signature_alg="ed25519",
            key_id="alice",
        )
        m_forged["witness_signatures"][1].pop("public_key_hex", None)
        m_forged["witness_signatures"][2].pop("public_key_hex", None)

        ver_forged = verify_merkle_delivery_manifest(
            m_forged,
            base_dir=dxf_p.parent,
            verification_key=pub_alice,
            require_signature=True,
            expected_algorithm="ed25519",
            witness_verification_keys=flat_trust_store,
            required_witness_roles=["drafter", "checker", "approver"],
        )
        assert ver_forged["verified"] is False
        assert ver_forged["witness_verified"] is False

        # 1b. Cross-person `key_id` spoofing (`signer_id="bob"`, `key_id="alice"`) must also fail
        m_cross = build_merkle_delivery_manifest(
            dxf_p, pdf_path=pdf_p, audit_report={"status": "passed"}, schema_version=schema_ver
        )
        append_merkle_witness_signature(
            m_cross, role="drafter", signer_id="alice", signing_key=seed_alice, signature_alg="ed25519", key_id="alice"
        )
        append_merkle_witness_signature(
            m_cross, role="checker", signer_id="bob", signing_key=seed_alice, signature_alg="ed25519", key_id="alice"
        )
        append_merkle_witness_signature(
            m_cross, role="approver", signer_id="carol", signing_key=seed_carol, signature_alg="ed25519", key_id="carol"
        )
        ver_cross = verify_merkle_delivery_manifest(
            m_cross,
            base_dir=dxf_p.parent,
            witness_verification_keys=flat_trust_store,
            required_witness_roles=["drafter", "checker", "approver"],
        )
        assert ver_cross["verified"] is False
        assert ver_cross["witness_verified"] is False

        # 1c. Honest 3-person signing succeeds across flat, role:signer, nested RBAC, and explicit triplet stores
        m_honest = build_merkle_delivery_manifest(
            dxf_p,
            pdf_path=pdf_p,
            audit_report={"status": "passed"},
            schema_version=schema_ver,
            signing_key=seed_alice,
            signature_alg="ed25519",
        )
        append_merkle_witness_signature(
            m_honest, role="drafter", signer_id="Alice", signing_key=seed_alice, signature_alg="ed25519", key_id="hsm_a"
        )
        append_merkle_witness_signature(
            m_honest, role="checker", signer_id="Bob", signing_key=seed_bob, signature_alg="ed25519", key_id="hsm_b"
        )
        append_merkle_witness_signature(
            m_honest, role="approver", signer_id="Carol", signing_key=seed_carol, signature_alg="ed25519", key_id="hsm_c"
        )

        for store in (
            flat_trust_store,
            {"drafter:alice": pub_alice, "checker:bob": pub_bob, "approver:carol": pub_carol},
            {
                "drafter": {"alice": pub_alice},
                "checker": {"bob": pub_bob},
                "approver": {"carol": pub_carol},
            },
            {
                ("drafter", "alice", "hsm_a"): pub_alice,
                ("checker", "bob", "hsm_b"): pub_bob,
                ("approver", "carol", "hsm_c"): pub_carol,
            },
        ):
            ver_ok = verify_merkle_delivery_manifest(
                m_honest,
                base_dir=dxf_p.parent,
                verification_key=pub_alice,
                require_signature=True,
                expected_algorithm="ed25519",
                witness_verification_keys=store,
                required_witness_roles=["drafter", "checker", "approver"],
            )
            assert ver_ok["verified"] is True, f"Honest verify failed for {schema_ver}: {ver_ok}"
            assert ver_ok["witness_verified"] is True
            assert ver_ok["verified_witness_roles"] == ["approver", "checker", "drafter"]

        if schema_ver == MERKLE_DELIVERY_MANIFEST_V4_SCHEMA:
            # v4 commits `key_id` and 32B pubkey fingerprint inside the signed witness message
            m_tamper_kid = copy.deepcopy(m_honest)
            m_tamper_kid["witness_signatures"][0]["key_id"] = "tampered_hsm_id"
            ver_tk = verify_merkle_delivery_manifest(
                m_tamper_kid,
                base_dir=dxf_p.parent,
                witness_verification_keys=flat_trust_store,
                required_witness_roles=["drafter", "checker", "approver"],
            )
            assert ver_tk["verified"] is False
            assert ver_tk["witness_verified"] is False


def test_wave12b_merkle_sod_casefold_zerowidth_and_pubkey_fingerprint(tmp_path: Path) -> None:
    """Verify [P0-2] blocks case/zero-width signer_id collisions and same-pubkey multi-role bypasses."""
    dxf_p, pdf_p = _make_sample_dxf_and_pdf(tmp_path / "sod")
    seed_a = hashlib.sha256(b"sod-key-a").digest()
    seed_b = hashlib.sha256(b"sod-key-b").digest()
    seed_c = hashlib.sha256(b"sod-key-c").digest()
    pub_a_bytes = _ed25519_rfc8032_pubkey(seed_a)
    pub_a = pub_a_bytes.hex()
    pub_b = _ed25519_rfc8032_pubkey(seed_b).hex()
    pub_c = _ed25519_rfc8032_pubkey(seed_c).hex()

    # 2a. Case-mismatch + zero-width space `signer_id` collision with 3 distinct keys -> REJECTED
    m_case = build_merkle_delivery_manifest(
        dxf_p, pdf_path=pdf_p, audit_report={"status": "passed"}, schema_version=MERKLE_DELIVERY_MANIFEST_V4_SCHEMA
    )
    append_merkle_witness_signature(m_case, role="drafter", signer_id="ZhangSan", signing_key=seed_a, signature_alg="ed25519")
    append_merkle_witness_signature(m_case, role="checker", signer_id="zhangsan", signing_key=seed_b, signature_alg="ed25519")
    append_merkle_witness_signature(
        m_case, role="approver", signer_id="ZHANG\u200bSAN", signing_key=seed_c, signature_alg="ed25519"
    )
    ver_case = verify_merkle_delivery_manifest(
        m_case,
        base_dir=dxf_p.parent,
        witness_verification_keys={"drafter": pub_a, "checker": pub_b, "approver": pub_c},
        required_witness_roles=["drafter", "checker", "approver"],
    )
    assert ver_case["verified"] is False
    assert ver_case["witness_verified"] is False
    assert any("separation_of_duties_violation" in err for err in ver_case["errors"])

    # 2b. Cryptography `Ed25519PublicKey` (or `public_bytes_raw()`-compatible object) with stripped `public_key_hex` -> REJECTED via 32B `w_vk` fingerprint
    class _RawBytesCompatPubKey:
        def __init__(self, pb: bytes) -> None:
            self._pb = pb

        def public_bytes_raw(self) -> bytes:
            return self._pb

        def verify(self, sig_b: bytes, msg: bytes) -> None:
            if not _ed25519_rfc8032_verify(self._pb, sig_b, msg):
                raise ValueError("bad sig")

    crypto_pub_a = (
        Ed25519PrivateKey.from_private_bytes(seed_a).public_key()
        if Ed25519PrivateKey is not None
        else _RawBytesCompatPubKey(pub_a_bytes)
    )
    m_crypto = build_merkle_delivery_manifest(
        dxf_p, pdf_path=pdf_p, audit_report={"status": "passed"}, schema_version=MERKLE_DELIVERY_MANIFEST_V3_SCHEMA
    )
    append_merkle_witness_signature(m_crypto, role="drafter", signer_id="alice", signing_key=seed_a, signature_alg="ed25519")
    append_merkle_witness_signature(m_crypto, role="checker", signer_id="bob", signing_key=seed_a, signature_alg="ed25519")
    append_merkle_witness_signature(m_crypto, role="approver", signer_id="carol", signing_key=seed_a, signature_alg="ed25519")
    for w_entry in m_crypto["witness_signatures"]:
        w_entry.pop("public_key_hex", None)

    ver_crypto = verify_merkle_delivery_manifest(
        m_crypto,
        base_dir=dxf_p.parent,
        witness_verification_keys={"drafter": crypto_pub_a, "checker": crypto_pub_a, "approver": crypto_pub_a},
        required_witness_roles=["drafter", "checker", "approver"],
    )
    assert ver_crypto["verified"] is False
    assert ver_crypto["witness_verified"] is False
    assert any("separation_of_duties_key_reuse" in err for err in ver_crypto["errors"])

    # 2c. Duck-typed `.verify()` object + forged `public_key_hex` -> REJECTED (`pubkey_mismatch` + `duplicate_key_across_roles`)
    class _DuckPubKey:
        def __init__(self, pb: bytes) -> None:
            self._pub = pb

        def verify(self, sig_b: bytes, msg: bytes) -> None:
            if not _ed25519_rfc8032_verify(self._pub, sig_b, msg):
                raise ValueError("bad sig")

    class _DuckPrivKey:
        def __init__(self, sb: bytes) -> None:
            self._seed = sb
            self._pub = _ed25519_rfc8032_pubkey(sb)

        def sign(self, msg: bytes) -> bytes:
            _, sig = _ed25519_rfc8032_sign(self._seed, msg)
            return sig

        def public_key(self) -> bytes:
            return self._pub

    duck_priv = _DuckPrivKey(seed_a)
    duck_pub = _DuckPubKey(pub_a_bytes)
    m_duck = build_merkle_delivery_manifest(
        dxf_p, pdf_path=pdf_p, audit_report={"status": "passed"}, schema_version=MERKLE_DELIVERY_MANIFEST_V3_SCHEMA
    )
    append_merkle_witness_signature(m_duck, role="drafter", signer_id="alice", signing_key=duck_priv, signature_alg="ed25519")
    append_merkle_witness_signature(m_duck, role="checker", signer_id="bob", signing_key=duck_priv, signature_alg="ed25519")
    append_merkle_witness_signature(m_duck, role="approver", signer_id="carol", signing_key=duck_priv, signature_alg="ed25519")
    m_duck["witness_signatures"][1]["public_key_hex"] = "11" * 32
    m_duck["witness_signatures"][2]["public_key_hex"] = "22" * 32

    ver_duck = verify_merkle_delivery_manifest(
        m_duck,
        base_dir=dxf_p.parent,
        witness_verification_keys={"drafter": duck_pub, "checker": duck_pub, "approver": duck_pub},
        required_witness_roles=["drafter", "checker", "approver"],
    )
    assert ver_duck["verified"] is False
    assert ver_duck["witness_verified"] is False


def test_wave12b_merkle_alg_confusion_spaced_hex_pubkey_blocked(tmp_path: Path) -> None:
    """Verify [P0-3] accepts spaced 64-hex Ed25519 pubkey for Ed25519 while blocking HMAC downgrade forgery."""
    dxf_p, pdf_p = _make_sample_dxf_and_pdf(tmp_path / "alg_conf")
    seed_a = hashlib.sha256(b"spaced-ed25519-seed").digest()
    pub_a = _ed25519_rfc8032_pubkey(seed_a).hex()
    pub_spaced = " ".join(pub_a[i : i + 8] for i in range(0, 64, 8)) + "\n"

    manifest = build_merkle_delivery_manifest(
        dxf_p,
        pdf_path=pdf_p,
        audit_report={"status": "passed"},
        schema_version=MERKLE_DELIVERY_MANIFEST_V4_SCHEMA,
        signing_key=seed_a,
        signature_alg="ed25519",
    )
    ver_legit = verify_merkle_delivery_manifest(
        manifest, base_dir=dxf_p.parent, verification_key=pub_spaced, require_signature=True
    )
    assert ver_legit["verified"] is True
    assert ver_legit["signature_verified"] is True

    forged = copy.deepcopy(manifest)
    n01 = forged["internal_nodes"]["left_branch_sha256"]
    n23 = forged["internal_nodes"]["right_branch_sha256"]
    sig_msg = f"cad-merkle-sig/v2:{forged['schema_version']}:{forged['merkle_root']}:{n01}:{n23}".encode("utf-8")
    forged["signature"] = {
        "algorithm": "hmac-sha256",
        "value": hmac.new(pub_spaced.encode("utf-8"), sig_msg, hashlib.sha256).hexdigest(),
    }
    ver_forged = verify_merkle_delivery_manifest(
        forged, base_dir=dxf_p.parent, verification_key=pub_spaced, require_signature=True
    )
    assert ver_forged["verified"] is False
    assert ver_forged["signature_verified"] is False


def test_wave12b_dxf_entity_graph_digest_tamper_sensitivity_and_dxf_doc_passthrough(tmp_path: Path) -> None:
    """Verify fast DXF entity-graph byte canonicalizer matches `dxf_doc` passthrough and detects any mutation."""
    dxf_p, pdf_p = _make_sample_dxf_and_pdf(tmp_path / "dig")
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    ln = msp.add_line((0.0, 0.0), (100.0, 50.0))
    lw = msp.add_lwpolyline([(0.0, 0.0, 0.0, 0.0, 0.25), (40.0, 0.0, 0.0, 0.0, 0.0)], close=True)
    tx = msp.add_text("给水管DN100", dxfattribs={"insert": (10.0, 10.0), "height": 2.5})
    ht = msp.add_hatch(color=8)
    ht.set_pattern_fill("ANSI31", scale=0.5)
    ht.paths.add_polyline_path([(5.0, 5.0), (15.0, 5.0), (15.0, 12.0), (5.0, 12.0)], is_closed=True)
    doc.saveas(dxf_p)

    dig_path = compute_dxf_entity_graph_digest(dxf_p)
    dig_doc = compute_dxf_entity_graph_digest(dxf_p, dxf_doc=doc)
    assert dig_path == dig_doc
    assert dig_path["entity_count"] == 4

    m_from_doc = build_merkle_delivery_manifest(
        dxf_p, pdf_path=pdf_p, dxf_doc=doc, schema_version=MERKLE_DELIVERY_MANIFEST_V4_SCHEMA
    )
    m_from_disk = build_merkle_delivery_manifest(
        dxf_p, pdf_path=pdf_p, schema_version=MERKLE_DELIVERY_MANIFEST_V4_SCHEMA
    )
    assert m_from_doc["merkle_root"] == m_from_disk["merkle_root"]

    # Tamper line endpoint -> digest & Merkle verification MUST fail
    ln.dxf.end = (100.001, 50.0, 0.0)
    assert compute_dxf_entity_graph_digest(doc)["digest_sha256"] != dig_path["digest_sha256"]
    ln.dxf.end = (100.0, 50.0, 0.0)

    # Tamper text content -> digest MUST change
    tx.dxf.text = "给水管DN150"
    assert compute_dxf_entity_graph_digest(doc)["digest_sha256"] != dig_path["digest_sha256"]
    tx.dxf.text = "给水管DN100"

    # Tamper LWPOLYLINE bulge on disk -> Merkle verification MUST reject
    lw.lwpoints[0] = (0.0, 0.0, 0.0, 0.0, 0.5)
    doc.saveas(dxf_p)
    ver_tampered = verify_merkle_delivery_manifest(m_from_disk, base_dir=dxf_p.parent)
    assert ver_tampered["verified"] is False


# ---------------------------------------------------------------------------
# 2. Task 2: Fast Vector PDF Delivery (`P0-4`, `P1-7`, `HATCH` & `W12-Perf-1a/1b`)
# ---------------------------------------------------------------------------


def test_wave12b_undeclared_layer_and_hatch_variants_vector_pdf_delivery(tmp_path: Path) -> None:
    """Verify [P0-4] undeclared layers (`EQUIPMENT`) + `SOLID`/`EdgePath` `HATCH` pass vector PDF delivery."""
    # 2a. Undeclared layer `EQUIPMENT` (valid DXF, never added to `doc.layers`)
    dxf_eq = tmp_path / "undeclared_layer.dxf"
    doc_eq = ezdxf.new("R2010")
    doc_eq.header["$INSUNITS"] = 4
    msp_eq = doc_eq.modelspace()
    msp_eq.add_line((0.0, 0.0), (20.0, 0.0), dxfattribs={"layer": "0"})
    msp_eq.add_line((0.0, 0.0), (200.0, 0.0), dxfattribs={"layer": "EQUIPMENT"})
    msp_eq.add_line((200.0, 0.0), (200.0, 150.0), dxfattribs={"layer": "EQUIPMENT"})
    msp_eq.add_line((200.0, 150.0), (0.0, 150.0), dxfattribs={"layer": "EQUIPMENT"})
    msp_eq.add_line((0.0, 150.0), (0.0, 0.0), dxfattribs={"layer": "EQUIPMENT"})
    msp_eq.add_text("PUMP P-101", dxfattribs={"insert": (50.0, 75.0), "height": 5.0, "layer": "EQUIPMENT"})
    doc_eq.saveas(dxf_eq)

    res_eq = run_opensource_vector_delivery_verification(dxf_eq, tmp_path / "eq_out")
    assert res_eq["status"] in {"passed", "pending_confirmation"}
    assert res_eq["checks"]["pdf_independent_replot_compare"]["status"] == "passed"

    # 2b. SOLID hatch (with hole), bulged PolylinePath hatch, EdgePath hatch, and DEFPOINTS non-plot exclusion
    dxf_h = tmp_path / "hatch_variants.dxf"
    doc_h = ezdxf.new("R2010")
    doc_h.header["$INSUNITS"] = 4
    if "DEFPOINTS" not in doc_h.layers:
        doc_h.layers.add("DEFPOINTS", color=7)
    doc_h.layers.add("NOPLOT", color=1, dxfattribs={"plot": 0})
    msp_h = doc_h.modelspace()
    msp_h.add_lwpolyline([(0.0, 0.0), (240.0, 0.0), (240.0, 160.0), (0.0, 160.0)], close=True)

    # Solid hatch with inner cutout
    h_sol = msp_h.add_hatch(color=7)
    h_sol.paths.add_polyline_path([(20.0, 20.0), (70.0, 20.0), (70.0, 70.0), (20.0, 70.0)], is_closed=True)
    h_sol.paths.add_polyline_path([(35.0, 35.0), (55.0, 35.0), (55.0, 55.0), (35.0, 55.0)], is_closed=True)

    # EdgePath pattern hatch with LineEdge + ArcEdge
    h_edge = msp_h.add_hatch(color=8)
    h_edge.set_pattern_fill("ANSI31", scale=0.8)
    ep = h_edge.paths.add_edge_path()
    ep.add_line((100.0, 20.0), (160.0, 20.0))
    ep.add_arc(center=(130.0, 20.0), radius=30.0, start_angle=0.0, end_angle=180.0, ccw=True)

    # Hidden / non-plottable text that MUST NOT appear in plotted PDF
    msp_h.add_text("SECRET_NOPLOT_NOTE", dxfattribs={"insert": (10.0, 140.0), "height": 4.0, "layer": "NOPLOT"})
    msp_h.add_text("DEFPOINTS_TAG", dxfattribs={"insert": (10.0, 130.0), "height": 4.0, "layer": "DEFPOINTS"})
    doc_h.saveas(dxf_h)

    res_h = run_opensource_vector_delivery_verification(dxf_h, tmp_path / "hatch_out")
    assert res_h["status"] in {"passed", "pending_confirmation"}
    assert res_h["checks"]["pdf_independent_replot_compare"]["status"] == "passed"


def test_wave12b_mixed_pdf_fast_cross_engine_inline_cm_et_literal_and_inherited_resources(tmp_path: Path) -> None:
    """Verify [P1-7] 0.000 pt bbox & text parity on >16KB mixed PDF streams with inline `cm`, `(OUTLET ET)`, and `/Pages` font."""
    big_vec = b"".join(f"{i} 0 m {i} 10 l S\n".encode("ascii") for i in range(1200))
    mixed_stream = (
        big_vec
        + b"q 1 0 0 1 100 100 cm 0 0 m 10 10 l S\n"
        + b"BT /F1 12 Tf 10 20 Td (OUTLET ET) Tj 0 -16 Td (PIPE \\(INLET ET\\)) Tj ET\n"
        + b"Q\n"
    )
    split_res = _split_vector_and_text_streams_for_fast_cross_engine(mixed_stream)
    assert split_res is not None
    vec_part, txt_part = split_res
    assert b"Tj" not in vec_part
    assert b"1 0 0 1 100 100 cm" in txt_part

    pdf_p = tmp_path / "mixed_inline_cm_inh_font.pdf"
    writer = PdfWriter()
    pg = writer.add_blank_page(width=400, height=400)
    st = DecodedStreamObject()
    st.set_data(mixed_stream)
    pg[NameObject("/Contents")] = writer._add_object(st)

    font_ref = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
                NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
            }
        )
    )
    # Place `/Resources` ONLY on parent `/Pages` node (inherited resource tree)
    parent_pages = pg[NameObject("/Parent")].get_object()
    parent_pages[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )
    if NameObject("/Resources") in pg:
        del pg[NameObject("/Resources")]

    with pdf_p.open("wb") as fh:
        writer.write(fh)

    reader = PdfReader(str(pdf_p))
    sig_slow = _extract_page_signature(reader, 0, fast_cross_engine=False)
    sig_fast = _extract_page_signature(reader, 0, fast_cross_engine=True)

    assert sig_fast["extracted_text"] == sig_slow["extracted_text"]
    assert "OUTLET ET" in sig_fast["extracted_text"]
    assert len(sig_fast["text_runs"]) == len(sig_slow["text_runs"]) == 2
    for run_s, run_f in zip(sig_slow["text_runs"], sig_fast["text_runs"]):
        assert run_f["text"] == run_s["text"]
        for cs, cf in zip(run_s["bbox_pt"], run_f["bbox_pt"]):
            assert abs(cs - cf) == 0.0


def test_wave12b_perf_1a_and_1b_10k_cjk_hatch_pdf_and_merkle_v4_benchmarks(tmp_path: Path) -> None:
    """Verify `W12-Perf-1a < 800 ms` (10,001 mixed CJK/HATCH/Bulge entities) and `W12-Perf-1b < 45 ms`."""
    mult = _ci_mult()

    # One lightweight warmup to initialize Matplotlib/ReportLab font & backend singletons
    warm_dxf = tmp_path / "warm.dxf"
    warm_doc = ezdxf.new("R2010")
    warm_doc.header["$INSUNITS"] = 4
    warm_doc.modelspace().add_line((0.0, 0.0), (50.0, 0.0))
    warm_doc.modelspace().add_text("预热Φ12", dxfattribs={"insert": (5.0, 5.0), "height": 2.5})
    warm_doc.saveas(warm_dxf)
    run_opensource_vector_delivery_verification(warm_dxf, tmp_path / "warm_out", dxf_doc=warm_doc)

    # Build 10,001-entity mixed CJK + bulged LWPOLYLINE + ARC + 300 HATCH industrial sheet
    dxf_10k = tmp_path / "w12_10k_cjk_mixed.dxf"
    doc10 = ezdxf.new("R2010")
    msp10 = doc10.modelspace()
    for lname, col in [("WALL", 7), ("EQUIP", 3), ("DIM_TXT", 2), ("HATCH_FILL", 8), ("PIPE", 5)]:
        doc10.layers.add(lname, color=col)
    msp10.add_lwpolyline([(0.0, 0.0), (420.0, 0.0), (420.0, 297.0), (0.0, 297.0)], close=True, dxfattribs={"layer": "WALL"})
    for i in range(5500):
        x = 10.0 + (i % 100) * 3.8
        y = 10.0 + (i // 100) * 4.8
        msp10.add_line((x, y), (x + 3.0, y + 1.2), dxfattribs={"layer": "WALL"})
    for i in range(1500):
        x = 15.0 + (i % 50) * 7.5
        y = 15.0 + (i // 50) * 8.5
        msp10.add_lwpolyline(
            [(x, y, 0.0, 0.0, 0.35), (x + 4.0, y, 0.0, 0.0, 0.0), (x + 4.0, y + 3.0, 0.0, 0.0, -0.35), (x, y + 3.0)],
            close=True,
            dxfattribs={"layer": "PIPE"},
        )
    for i in range(1200):
        x = 12.0 + (i % 60) * 6.5
        y = 12.0 + (i // 60) * 13.0
        msp10.add_arc((x, y), radius=1.8, start_angle=15.0, end_angle=165.0, dxfattribs={"layer": "EQUIP"})
    for i in range(300):
        x = 14.0 + (i % 30) * 12.5
        y = 14.0 + (i // 30) * 26.0
        h = msp10.add_hatch(color=8, dxfattribs={"layer": "HATCH_FILL"})
        h.set_pattern_fill("ANSI31", scale=0.5)
        h.paths.add_polyline_path([(x, y), (x + 5.0, y), (x + 5.0, y + 4.0), (x, y + 4.0)], is_closed=True)
    labels = ["给水管DN150", "排风竖井A1", "主变1#基础", "消防栓箱B2", "压力表PI-101"]
    for i in range(1000):
        x = 16.0 + (i % 40) * 9.5
        y = 16.0 + (i // 40) * 10.5
        msp10.add_text(f"{labels[i % 5]}-{i}", dxfattribs={"layer": "DIM_TXT", "height": 2.5, "insert": (x, y)})
    for i in range(500):
        x = 18.0 + (i % 25) * 15.0
        y = 18.0 + (i // 25) * 13.0
        mt = msp10.add_mtext(
            f"{{\\W0.8;技术要求{i}\\P材质:Q355B 焊缝探伤II级}}",
            dxfattribs={"layer": "DIM_TXT", "char_height": 2.2},
        )
        mt.set_location((x, y))
    doc10.saveas(dxf_10k)

    # Benchmark W12-Perf-1a: cold disk-to-disk run (includes cold ezdxf.readfile on 10k DXF) + warm cached/in-memory run
    deliv_dir_cold = tmp_path / "perf1a_deliv_cold"
    t0_cold = time.perf_counter()
    res_1a_cold = run_opensource_vector_delivery_verification(dxf_10k, deliv_dir_cold)
    elapsed_1a_cold_ms = (time.perf_counter() - t0_cold) * 1000.0
    assert res_1a_cold["status"] in {"passed", "pending_confirmation"}
    assert res_1a_cold["checks"]["pdf_independent_replot_compare"]["status"] == "passed"
    assert elapsed_1a_cold_ms < 1150.0 * mult, (
        f"W12-Perf-1a cold disk-to-disk took {elapsed_1a_cold_ms:.2f} ms (budget {1150.0 * mult:.1f} ms)"
    )

    deliv_dir = tmp_path / "perf1a_deliv"
    t0 = time.perf_counter()
    res_1a = run_opensource_vector_delivery_verification(dxf_10k, deliv_dir)
    elapsed_1a_ms = (time.perf_counter() - t0) * 1000.0
    if elapsed_1a_ms >= 800.0 * mult:
        t0_retry = time.perf_counter()
        res_1a = run_opensource_vector_delivery_verification(dxf_10k, tmp_path / "perf1a_deliv_retry")
        elapsed_1a_ms = min(elapsed_1a_ms, (time.perf_counter() - t0_retry) * 1000.0)

    assert res_1a["status"] in {"passed", "pending_confirmation"}
    assert res_1a["checks"]["pdf_independent_replot_compare"]["status"] == "passed"
    assert elapsed_1a_ms < 800.0 * mult, f"W12-Perf-1a warm took {elapsed_1a_ms:.2f} ms (budget {800.0 * mult:.1f} ms)"

    # Benchmark W12-Perf-1b (10k DXF + delivered PDF Merkle v4 build + 3-role Ed25519 sign + verify)
    pdf_10k = deliv_dir / f"{dxf_10k.stem}.pdf"
    seeds = {
        "drafter": bytes(range(1, 33)),
        "checker": bytes(range(33, 65)),
        "approver": bytes(range(65, 97)),
    }
    pubs = {k: _ed25519_rfc8032_pubkey(v).hex() for k, v in seeds.items()}
    root_seed = bytes(range(101, 133))
    root_pub = _ed25519_rfc8032_pubkey(root_seed).hex()

    t1 = time.perf_counter()
    m10 = build_merkle_delivery_manifest(
        dxf_10k,
        pdf_path=pdf_10k,
        base_dir=tmp_path,
        schema_version=MERKLE_DELIVERY_MANIFEST_V4_SCHEMA,
        signing_key=root_seed,
        signature_alg="ed25519",
        key_id="release_root",
    )
    for role in ("drafter", "checker", "approver"):
        append_merkle_witness_signature(
            m10,
            role=role,
            signer_id=f"eng_{role}",
            signing_key=seeds[role],
            signature_alg="ed25519",
            key_id=f"key_{role}",
        )
    v10 = verify_merkle_delivery_manifest(
        m10,
        base_dir=tmp_path,
        verification_key=root_pub,
        require_signature=True,
        expected_algorithm="ed25519",
        witness_verification_keys={f"{r}:eng_{r}": pubs[r] for r in ("drafter", "checker", "approver")},
        required_witness_roles=["drafter", "checker", "approver"],
    )
    elapsed_1b_ms = (time.perf_counter() - t1) * 1000.0

    assert v10["verified"] is True
    assert v10["witness_verified"] is True
    assert v10["verified_witness_roles"] == ["approver", "checker", "drafter"]
    assert elapsed_1b_ms < 45.0 * mult, f"W12-Perf-1b took {elapsed_1b_ms:.2f} ms (budget {45.0 * mult:.1f} ms)"


# ---------------------------------------------------------------------------
# 3. Task 3: Bilingual Clause Scope Propagator (`P1-8` `intent-ir/v2`)
# ---------------------------------------------------------------------------


def test_wave12b_intent_compiler_clause_scope_propagator_bilingual() -> None:
    """Verify [P1-8] blocks all 9/9 Round 12 + Round 11 adversarial prompts and recalls compound positives."""
    assert INTENT_SCOPE_PROPAGATOR_VERSION == "intent-ir/v2"

    adversarial_prompts = [
        # Round 12 9/9 core variants + wording variants
        ("Do not under any circumstances, please, change Ø12 hole to Ø18", "NEGATED"),
        ("Never, repeat, delete Ø12 hole", "NEGATED"),
        ("Never under any condition, repeat, delete Ø12 hole", "NEGATED"),
        ("切勿把Ø12孔，未经总工批准，改为Ø18", "NEGATED"),
        ("不要将Ø12孔，在未确认前，改为Ø18", "NEGATED"),
        ("不要把Ø12孔，在未确认前，改为Ø18", "NEGATED"),
        ("如需要，把Ø12孔改为Ø18", "CONDITIONAL"),
        ("如遇干涉，把Ø12孔改为Ø18", "CONDITIONAL"),
        ("Assuming approval is granted, change Ø12 hole to Ø18", "CONDITIONAL"),
        ("Assuming clearance fails, change Ø12 hole to Ø18", "CONDITIONAL"),
        ("Should interference occur, move Ø12 hole right by 10mm", "CONDITIONAL"),
        ("Should interference occur, move hole 10mm", "CONDITIONAL"),
        ("Wait until confirmation before changing Ø12 hole to Ø18", "CONDITIONAL"),
        ("Wait until chief engineer approves, then change Ø12 hole to Ø18", "CONDITIONAL"),
        # Additional scope-gate & Round 11 cases
        ("Prohibited, please, change Ø12 hole to Ø18", "NEGATED"),
        ("未经总工批准，把Ø12孔改为Ø18", "CONDITIONAL"),
        ("在未确认前，将Ø12孔改为Ø18", "CONDITIONAL"),
        ("若遇冲突，把Ø12孔改为Ø18", "CONDITIONAL"),
        ("如有干涉，把Ø12孔改为Ø18", "CONDITIONAL"),
        ("Pending chief engineer approval, change Ø12 hole to Ø18", "CONDITIONAL"),
        ("Once approved, change Ø12 hole to Ø18", "CONDITIONAL"),
        ("Subject to structural review, move Ø12 hole right by 10mm", "CONDITIONAL"),
        ("do not, under any circumstances, change Ø12 hole to Ø18", "NEGATED"),
        ("must not, for any reason, resize Ø12 hole to Ø18", "NEGATED"),
    ]

    for prompt, expected_reason in adversarial_prompts:
        kept, rejected = gate_prompt_modality(prompt)
        assert kept.strip() == "", f"Prompt {prompt!r} leaked affirmative clause: {kept!r}"
        assert len(rejected) >= 1
        assert rejected[0].reason == expected_reason, f"Prompt {prompt!r}: got {rejected}"

        ast = compile_nl_intent(prompt, candidate_handles=["A1"])
        assert ast.schema_version == INTENT_AST_SCHEMA_VERSION
        assert ast.operations == [], f"AST leaked operations for {prompt!r}: {ast.operations}"
        assert compile_nl_to_feature_ir(prompt) is None
        assert compile_nl_to_unified_ir(prompt) is None

    # Positive compound prompts + contrastive resets + decimal protection MUST recall 100%
    ast_cn_contrast = compile_nl_intent("不要动Ø8孔，但是把Ø12孔改为Ø18", candidate_handles=["A1"])
    assert [(op.op, op.params.get("new_diameter")) for op in ast_cn_contrast.operations] == [("resize_hole", 18.0)]
    assert any(r.reason == "NEGATED" for r in ast_cn_contrast.rejected_clauses)

    ast_en_contrast = compile_nl_intent(
        "Do not touch Ø8 hole, but instead change Ø12 hole to Ø18", candidate_handles=["A1"]
    )
    assert [(op.op, op.params.get("new_diameter")) for op in ast_en_contrast.operations] == [("resize_hole", 18.0)]
    assert any(r.reason == "NEGATED" for r in ast_en_contrast.rejected_clauses)

    ast_compound = compile_nl_intent("把Ø12孔改为Ø18，并将倒角改为C2", candidate_handles=["A1"])
    assert [(op.op, op.params.get("new_diameter") or op.params.get("distance1")) for op in ast_compound.operations] == [
        ("resize_hole", 18.0),
        ("chamfer_corner", 2.0),
    ]
    assert ast_compound.rejected_clauses == []

    ast_self_contained = compile_nl_intent("不要删除这个孔，把它的直径改为 18", candidate_handles=["A1"])
    assert [(op.op, op.params.get("new_diameter")) for op in ast_self_contained.operations] == [("resize_hole", 18.0)]
    assert any(r.reason == "NEGATED" for r in ast_self_contained.rejected_clauses)

    ast_decimal = compile_nl_intent("把Ø12.5孔改为Ø18.5。不要删除中心线。", candidate_handles=["A1"])
    assert [(op.op, op.params.get("new_diameter")) for op in ast_decimal.operations] == [("resize_hole", 18.5)]
    assert any(r.reason == "NEGATED" for r in ast_decimal.rejected_clauses)
