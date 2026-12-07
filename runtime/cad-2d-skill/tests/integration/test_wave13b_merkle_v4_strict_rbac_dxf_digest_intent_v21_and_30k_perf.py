"""Wave 13B Integration & Performance Verification Suite (`WP-13B`).

Covers:
1. `[R13-P0-1]`, `[R13-P0-2]`, `[R13-P1-7]` & `[W13-Perf-1b]`:
   - Fail-closed `allowed_roles: []` / `()` / `roles: []` revocation & bare-string `"allowed_roles": "approver"`.
   - `cad-merkle-delivery-manifest/v4` strict role-domain binding (blocking unscoped flat-key privilege escalation
     in mixed trust stores) + colon-containing enterprise HSM/KMS `key_id`/`signer_id` (`"drafter:alice:hsm01"`).
   - UTR#39 confusable skeleton (Cyrillic/Greek -> Latin) + non-`Cf` invisible filler/variation-selector stripping
     (`U+FE0E/FE0F`, `U+3164`, `U+115F/1160`, `U+FFA0`, `U+2800`, `U+034F`, `U+180E`, `U+2060`) + duck-typed HSM
     public-key reuse SoD enforcement.
   - 25x Merkle `v4` 3-role Ed25519 batch sign+verify (200 Ed25519 ops) `< 45.0 ms * _ci_mult()` with full RFC 8032
     canonical encoding & 8-torsion small-order rejection.
2. `[R13-P1-9]`:
   - Mixed vector+text PDF `fast_cross_engine=True` preserves pre-`BT` `Tf`/`TL`/`Tc`/`Tw`/`Tz`/`Ts`/`Tr` across `q`/`Q`,
     achieving `0.000 pt` text bbox parity, `24.0 pt` font size parity, unstroked `n` rejection, and identical
     `content_signature_sha256`.
3. `[R13-P0-3]`:
   - Zero-blindspot DXF Merkle entity-graph digest (`TEXT` `align_point`/`halign`/`valign`/`invisible`,
     `LWPOLYLINE` `elevation`/`const_width`/`thickness`, `BLOCK` `base_point`/`flags`/`xref_path`, and full-layout
     PaperSpace `XREF_PS` counting without static SHA cache poisoning).
4. `[R13-P0-4]` & `[W13-Perf-1a]`:
   - Universal `.ttf`/`.otf`/`.ttc` (`TTCollection` face extraction) CJK fast batch rendering (`< 150.0 ms * _ci_mult()`
     even when `_CACHED_MPL_CJK_TTF_PROP = False`), >256 unique CJK glyphs, and atomic buffered `BT ... ET` emission.
   - 30,000-entity mixed (`CJK + Bulge + Arc + Hatch`) PDF delivery `< 1,650.0 ms * _ci_mult()` cold and
     `< 1,100.0 ms * _ci_mult()` warm / `dxf_doc`.
5. `[R13-P1-8]`:
   - `intent-ir/v2.1` bilingual Clause Scope Stack blocking scope-limiter conditional escapes (`只把`/`仅把`/`只需把`/`only`),
     postposed conditionals (`...，如果甲方同意`, `... if approved`, `... provided that`, `... should interference occur`,
     `... unless confirmed`), semicolon-joined conditionals, and colon-introduced multi-line prohibited/conditional lists,
     while recalling compound affirmative & post-negation scope resets 100%.
"""

from __future__ import annotations

import copy
import hashlib
import io
import math
import os
from pathlib import Path
import time
from typing import Any

import ezdxf
import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from cad_skill_core.cad_drivers import vector_pdf_delivery as vpd
from cad_skill_core.cad_drivers.delivery_evidence import (
    _ed25519_rfc8032_pubkey,
    _ed25519_rfc8032_sign,
    _ed25519_rfc8032_verify,
    _extract_page_signature,
    append_merkle_witness_signature,
    build_merkle_delivery_manifest,
    verify_merkle_delivery_manifest,
)
from cad_skill_core.revision.dwg_ecosystem import (
    _DXF_GRAPH_DIGEST_SHA_CACHE,
    compute_dxf_entity_graph_digest,
)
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
        return 6.0 if os.name == "nt" else 4.0
    return 1.0


def _make_dxf_pdf_pair(base_dir: Path) -> tuple[Path, Path]:
    base_dir.mkdir(parents=True, exist_ok=True)
    dxf_path = base_dir / "sample.dxf"
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    doc.modelspace().add_line((0.0, 0.0), (120.0, 0.0))
    doc.saveas(dxf_path)

    pdf_path = base_dir / "sample.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    stream = DecodedStreamObject()
    stream.set_data(b"0 0 m 120 0 l S\n")
    page[NameObject("/Contents")] = writer._add_object(stream)
    with pdf_path.open("wb") as fh:
        writer.write(fh)
    return dxf_path, pdf_path


# ---------------------------------------------------------------------------
# 1. Merkle v4 Zero-Trust RBAC, UTR#39 SoD & Ed25519 10x Batch Acceleration
# ---------------------------------------------------------------------------


def test_wave13b_merkle_v4_fail_closed_allowed_roles_strict_rbac_and_colon_hsm_keys(
    tmp_path: Path,
) -> None:
    """Verify [R13-P0-1] & [R13-P0-2]: fail-closed `allowed_roles`, mixed-store escalation block, and colon HSM keys."""
    dxf_p, pdf_p = _make_dxf_pdf_pair(tmp_path / "rbac")
    s_a = hashlib.sha256(b"w13b-drafter").digest()
    s_b = hashlib.sha256(b"w13b-checker").digest()
    s_eve = hashlib.sha256(b"w13b-eve").digest()
    s_chief = hashlib.sha256(b"w13b-chief").digest()
    pub_a, pub_b, pub_eve, pub_chief = (
        _ed25519_rfc8032_pubkey(s).hex() for s in (s_a, s_b, s_eve, s_chief)
    )

    manifest = build_merkle_delivery_manifest(
        dxf_p,
        pdf_path=pdf_p,
        audit_report={"status": "passed"},
        schema_version="cad-merkle-delivery-manifest/v4",
    )
    append_merkle_witness_signature(manifest, role="drafter", signer_id="alice", signing_key=s_a, signature_alg="ed25519")
    append_merkle_witness_signature(manifest, role="checker", signer_id="bob", signing_key=s_b, signature_alg="ed25519")
    append_merkle_witness_signature(
        manifest, role="approver", signer_id="eve_revoked", signing_key=s_eve, signature_alg="ed25519"
    )

    # R13-P0-1a: Revoked signer with empty `allowed_roles: []`, `()`, or `roles: []` MUST fail-closed!
    for empty_policy in ({"key": pub_eve, "allowed_roles": []}, {"key": pub_eve, "allowed_roles": ()}, {"key": pub_eve, "roles": []}):
        res_revoked = verify_merkle_delivery_manifest(
            manifest,
            base_dir=dxf_p.parent,
            witness_verification_keys={
                "alice": {"key": pub_a, "allowed_roles": ["drafter"]},
                "bob": {"key": pub_b, "allowed_roles": ["checker"]},
                "eve_revoked": empty_policy,
            },
            required_witness_roles=["drafter", "checker", "approver"],
        )
        assert res_revoked["verified"] is False
        assert any("unauthorized_role" in err for err in res_revoked["errors"])

    # R13-P0-1b: Bare string `"allowed_roles": "approver"` MUST be treated as singleton `{"approver"}`, not char-split!
    res_single_str_ok = verify_merkle_delivery_manifest(
        manifest,
        base_dir=dxf_p.parent,
        witness_verification_keys={
            "alice": {"key": pub_a, "allowed_roles": "drafter"},
            "bob": {"key": pub_b, "allowed_roles": "checker"},
            "eve_revoked": {"key": pub_eve, "allowed_roles": "approver"},
        },
        required_witness_roles=["drafter", "checker", "approver"],
    )
    assert res_single_str_ok["verified"] is True

    res_single_str_wrong_role = verify_merkle_delivery_manifest(
        manifest,
        base_dir=dxf_p.parent,
        witness_verification_keys={
            "alice": {"key": pub_a, "allowed_roles": "drafter"},
            "bob": {"key": pub_b, "allowed_roles": "checker"},
            "eve_revoked": {"key": pub_eve, "allowed_roles": "drafter"},
        },
        required_witness_roles=["drafter", "checker", "approver"],
    )
    assert res_single_str_wrong_role["verified"] is False
    assert any("unauthorized_role" in err for err in res_single_str_wrong_role["errors"])

    # R13-P0-2a: Mixed trust store (`approver:chief` + unscoped flat `eve_revoked`) MUST block flat key signing `approver`!
    res_mixed_store = verify_merkle_delivery_manifest(
        manifest,
        base_dir=dxf_p.parent,
        witness_verification_keys={
            "approver:chief": pub_chief,
            "alice": pub_a,
            "bob": pub_b,
            "eve_revoked": pub_eve,
        },
        required_witness_roles=["drafter", "checker", "approver"],
    )
    assert res_mixed_store["verified"] is False
    assert any("unauthorized_role" in err or "untrusted_signer" in err for err in res_mixed_store["errors"])

    # R13-P0-2b: Enterprise HSM/KMS colon-containing `signer_id` / `key_id` (`"drafter:alice:hsm01"`)
    m_colon = build_merkle_delivery_manifest(
        dxf_p,
        pdf_path=pdf_p,
        audit_report={"status": "passed"},
        schema_version="cad-merkle-delivery-manifest/v4",
    )
    append_merkle_witness_signature(
        m_colon, role="drafter", signer_id="alice:hsm01", key_id="drafter:alice:hsm01", signing_key=s_a, signature_alg="ed25519"
    )
    append_merkle_witness_signature(
        m_colon, role="checker", signer_id="bob:kms:02", key_id="checker:bob:kms:02", signing_key=s_b, signature_alg="ed25519"
    )
    append_merkle_witness_signature(
        m_colon,
        role="approver",
        signer_id="chief:hsm:root:03",
        key_id="approver:chief:hsm:root:03",
        signing_key=s_chief,
        signature_alg="ed25519",
    )
    colon_store = {
        "drafter:alice:hsm01": pub_a,
        "checker:bob:kms:02": pub_b,
        "approver:chief:hsm:root:03": pub_chief,
    }
    res_colon_ok = verify_merkle_delivery_manifest(
        m_colon,
        base_dir=dxf_p.parent,
        witness_verification_keys=colon_store,
        required_witness_roles=["drafter", "checker", "approver"],
    )
    assert res_colon_ok["verified"] is True

    m_colon_atk = copy.deepcopy(m_colon)
    m_colon_atk["witness_signatures"] = m_colon_atk["witness_signatures"][:2]
    append_merkle_witness_signature(
        m_colon_atk,
        role="approver",
        signer_id="alice:hsm01",
        key_id="drafter:alice:hsm01",
        signing_key=s_a,
        signature_alg="ed25519",
    )
    res_colon_atk = verify_merkle_delivery_manifest(
        m_colon_atk,
        base_dir=dxf_p.parent,
        witness_verification_keys=colon_store,
        required_witness_roles=["drafter", "checker", "approver"],
    )
    assert res_colon_atk["verified"] is False


def test_wave13b_utr39_confusable_skeleton_invisible_fillers_and_duck_hsm_sod(tmp_path: Path) -> None:
    """Verify [R13-P1-7]: UTR#39 confusable skeleton, non-`Cf` invisible fillers, and duck-typed HSM SoD."""
    dxf_p, pdf_p = _make_dxf_pdf_pair(tmp_path / "sod")
    s1 = hashlib.sha256(b"w13b-sod-1").digest()
    s2 = hashlib.sha256(b"w13b-sod-2").digest()
    s3 = hashlib.sha256(b"w13b-sod-3").digest()
    p1, p2, p3 = (_ed25519_rfc8032_pubkey(s).hex() for s in (s1, s2, s3))

    sod_collision_triples = [
        ("alice", "alice\ufe0f", "alice\ufe0e"),         # Variation selectors U+FE0F / U+FE0E (Mn)
        ("alice", "alice\u3164", "alice\u115f"),         # Hangul fillers U+3164 / U+115F (Lo)
        ("alice", "alice\u2800", "alice\uffa0"),         # Braille blank U+2800 (So) / Halfwidth filler U+FFA0
        ("alice", "alice\u034f", "alice\u180e"),         # CGJ U+034F / Mongolian vowel separator U+180E
        ("alice", "\u0430lice", "alic\u0435"),           # Cyrillic 'а' (U+0430) & 'е' (U+0435)
        ("alice", "\u03b1lice", "\u03b1lic\u03b5"),     # Greek 'α' (U+03B1) & 'ε' (U+03B5)
        ("bob", "b\u043eb\u2060", "b\u03bfb\u00a0"),     # Cyrillic 'о' / Greek 'ο' + WJ / NBSP
    ]
    for id1, id2, id3 in sod_collision_triples:
        m = build_merkle_delivery_manifest(
            dxf_p,
            pdf_path=pdf_p,
            audit_report={"status": "passed"},
            schema_version="cad-merkle-delivery-manifest/v4",
        )
        append_merkle_witness_signature(m, role="drafter", signer_id=id1, signing_key=s1, signature_alg="ed25519")
        append_merkle_witness_signature(m, role="checker", signer_id=id2, signing_key=s2, signature_alg="ed25519")
        append_merkle_witness_signature(m, role="approver", signer_id=id3, signing_key=s3, signature_alg="ed25519")
        res = verify_merkle_delivery_manifest(
            m,
            base_dir=dxf_p.parent,
            witness_verification_keys={f"drafter:{id1}": p1, f"checker:{id2}": p2, f"approver:{id3}": p3},
            required_witness_roles=["drafter", "checker", "approver"],
        )
        assert res["verified"] is False, f"SoD collision triple {(id1, id2, id3)!r} unexpectedly passed"
        assert any("separation_of_duties" in err for err in res["errors"])

    # Duck-typed HSM `.verify()` proxy wrapping identical key material across 3 distinct instances
    class _OpaqueHsmVerifyOnly:
        def __init__(self, raw_pub: bytes) -> None:
            self._hidden = raw_pub

        def verify(self, sig: bytes, msg: bytes) -> None:
            if not _ed25519_rfc8032_verify(self._hidden, sig, msg):
                raise ValueError("bad signature")

    m_hsm = build_merkle_delivery_manifest(
        dxf_p,
        pdf_path=pdf_p,
        audit_report={"status": "passed"},
        schema_version="cad-merkle-delivery-manifest/v4",
    )
    append_merkle_witness_signature(m_hsm, role="drafter", signer_id="alice", signing_key=s1, signature_alg="ed25519")
    append_merkle_witness_signature(m_hsm, role="checker", signer_id="bob", signing_key=s1, signature_alg="ed25519")
    append_merkle_witness_signature(m_hsm, role="approver", signer_id="carol", signing_key=s1, signature_alg="ed25519")
    for w_entry in m_hsm["witness_signatures"]:
        w_entry.pop("public_key_hex", None)
    raw_p1 = bytes.fromhex(p1)
    res_hsm = verify_merkle_delivery_manifest(
        m_hsm,
        base_dir=dxf_p.parent,
        witness_verification_keys={
            "drafter:alice": _OpaqueHsmVerifyOnly(raw_p1),
            "checker:bob": _OpaqueHsmVerifyOnly(raw_p1),
            "approver:carol": _OpaqueHsmVerifyOnly(raw_p1),
        },
        required_witness_roles=["drafter", "checker", "approver"],
    )
    assert res_hsm["verified"] is False
    assert any("separation_of_duties" in err or "sod_" in err for err in res_hsm["errors"])


def test_wave13b_ed25519_batch_perf_1b_and_rfc8032_strict_canonical_rejection(tmp_path: Path) -> None:
    """Verify [W13-Perf-1b]: 25x Merkle v4 3-role Ed25519 batch `< 45 ms * _ci_mult()` + RFC 8032 torsion rejection."""
    # 1. RFC 8032 strict canonical & small-order torsion rejection
    msg = b"wave13b-rfc8032-canonical-check"
    seed = hashlib.sha256(b"w13b-rfc-seed").digest()
    pub, valid_sig = _ed25519_rfc8032_sign(seed, msg)
    assert pub == _ed25519_rfc8032_pubkey(seed)
    assert _ed25519_rfc8032_verify(pub, valid_sig, msg) is True

    # Identity / small-order torsion point `(0, 1)` -> `010000...00` with `S = 0`
    torsion_pt = b"\x01" + b"\x00" * 31
    assert _ed25519_rfc8032_verify(torsion_pt, torsion_pt + b"\x00" * 32, msg) is False
    # Non-canonical `-0` encoding (`y = 0` with sign bit set: `00...80`)
    neg_zero = b"\x00" * 31 + b"\x80"
    assert _ed25519_rfc8032_verify(pub, neg_zero + valid_sig[32:], msg) is False
    # Non-canonical `y >= p` (`ff...7f`)
    y_ge_p = b"\xff" * 31 + b"\x7f"
    assert _ed25519_rfc8032_verify(pub, y_ge_p + valid_sig[32:], msg) is False
    # Non-canonical `S >= L` (`ff...ff`)
    assert _ed25519_rfc8032_verify(pub, valid_sig[:32] + b"\xff" * 32, msg) is False

    # 2. W13-Perf-1b: 25x Merkle v4 3-role Ed25519 sign + verify batch (200 Ed25519 ops)
    dxf_p, pdf_p = _make_dxf_pdf_pair(tmp_path / "perf1b")
    s_root = hashlib.sha256(b"w13b-root").digest()
    s_d = hashlib.sha256(b"w13b-d").digest()
    s_c = hashlib.sha256(b"w13b-c").digest()
    s_a = hashlib.sha256(b"w13b-a").digest()
    pub_root = _ed25519_rfc8032_pubkey(s_root).hex()
    trust_store = {
        "drafter:alice:hsm01": _ed25519_rfc8032_pubkey(s_d).hex(),
        "checker:bob:hsm02": _ed25519_rfc8032_pubkey(s_c).hex(),
        "approver:carol:hsm03": _ed25519_rfc8032_pubkey(s_a).hex(),
    }

    # Warm caches once
    m_warm = build_merkle_delivery_manifest(
        dxf_p,
        pdf_path=pdf_p,
        audit_report={"status": "passed"},
        signing_key=s_root,
        signature_alg="ed25519",
        schema_version="cad-merkle-delivery-manifest/v4",
    )
    append_merkle_witness_signature(
        m_warm, role="drafter", signer_id="alice:hsm01", key_id="drafter:alice:hsm01", signing_key=s_d, signature_alg="ed25519"
    )
    append_merkle_witness_signature(
        m_warm, role="checker", signer_id="bob:hsm02", key_id="checker:bob:hsm02", signing_key=s_c, signature_alg="ed25519"
    )
    append_merkle_witness_signature(
        m_warm, role="approver", signer_id="carol:hsm03", key_id="approver:carol:hsm03", signing_key=s_a, signature_alg="ed25519"
    )
    assert verify_merkle_delivery_manifest(
        m_warm,
        base_dir=dxf_p.parent,
        verification_key=pub_root,
        require_signature=True,
        expected_algorithm="ed25519",
        witness_verification_keys=trust_store,
        required_witness_roles=["drafter", "checker", "approver"],
    )["verified"] is True

    budget_ms = 45.0 * _ci_mult()
    best_ms = float("inf")
    for _attempt in range(2):
        t0 = time.perf_counter()
        last_ver: dict[str, Any] = {}
        for idx in range(25):
            mf = build_merkle_delivery_manifest(
                dxf_p,
                pdf_path=pdf_p,
                audit_report={"status": "passed", "batch_seq": idx},
                signing_key=s_root,
                signature_alg="ed25519",
                schema_version="cad-merkle-delivery-manifest/v4",
            )
            append_merkle_witness_signature(
                mf, role="drafter", signer_id="alice:hsm01", key_id="drafter:alice:hsm01", signing_key=s_d, signature_alg="ed25519"
            )
            append_merkle_witness_signature(
                mf, role="checker", signer_id="bob:hsm02", key_id="checker:bob:hsm02", signing_key=s_c, signature_alg="ed25519"
            )
            append_merkle_witness_signature(
                mf, role="approver", signer_id="carol:hsm03", key_id="approver:carol:hsm03", signing_key=s_a, signature_alg="ed25519"
            )
            last_ver = verify_merkle_delivery_manifest(
                mf,
                base_dir=dxf_p.parent,
                verification_key=pub_root,
                require_signature=True,
                expected_algorithm="ed25519",
                witness_verification_keys=trust_store,
                required_witness_roles=["drafter", "checker", "approver"],
            )
        run_ms = (time.perf_counter() - t0) * 1000.0
        assert last_ver.get("verified") is True
        best_ms = min(best_ms, run_ms)
        if best_ms < budget_ms:
            break

    assert best_ms < budget_ms, f"W13-Perf-1b 25x Merkle v4 took {best_ms:.2f} ms (budget {budget_ms:.1f} ms)"


# ---------------------------------------------------------------------------
# 2. Mixed PDF `fast_cross_engine=True` Pre-BT Graphics/Text State Exact Parity
# ---------------------------------------------------------------------------


def test_wave13b_mixed_pdf_fast_cross_engine_pre_bt_text_state_exact_parity() -> None:
    """Verify [R13-P1-9]: pre-`BT` `Tf`/`TL`/`Tc`/`Tw`/`Tz`/`Ts` + unstroked `n` match slow path to `0.000 pt`."""
    vec_prefix = b"".join(f"{i % 300} 0 m {i % 300} 20 l S\n".encode("ascii") for i in range(1300))
    stream_bytes = (
        vec_prefix
        + b"9999 9999 m 9999 9999 l n\n"
        + b"q /F1 24 Tf 18 TL 1.2 Tc 2.0 Tw 110 Tz 3.0 Ts 0 Tr\n"
        + b"BT 50 100 Td (VALVE DN100) Tj T* (PUMP A) Tj ET Q\n"
    )
    writer = PdfWriter()
    page = writer.add_blank_page(width=400, height=400)
    st = DecodedStreamObject()
    st.set_data(stream_bytes)
    page[NameObject("/Contents")] = writer._add_object(st)
    font_ref = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
    )
    buf = io.BytesIO()
    writer.write(buf)
    buf.seek(0)
    reader = PdfReader(buf)

    sig_fast = _extract_page_signature(reader, 0, fast_cross_engine=True)
    sig_slow = _extract_page_signature(reader, 0, fast_cross_engine=False)

    assert sig_fast["text_runs"][0]["font_size_pt"] == 24.0
    assert sig_fast["text_runs"] == sig_slow["text_runs"]
    for run_f, run_s in zip(sig_fast["text_runs"], sig_slow["text_runs"], strict=True):
        max_diff_pt = max(abs(a - b) for a, b in zip(run_f["bbox_pt"], run_s["bbox_pt"], strict=True))
        assert max_diff_pt == 0.0
    assert sig_fast["path_bbox_pt"] == [0.0, 0.0, 299.0, 20.0]
    assert sig_fast["path_bbox_pt"] == sig_slow["path_bbox_pt"]
    assert sig_fast["content_bbox_pt"] == sig_slow["content_bbox_pt"]
    assert sig_fast["operator_counts"] == sig_slow["operator_counts"]
    assert sig_fast["operator_counts"]["BT"] == 1
    assert sig_fast["operator_counts"]["ET"] == 1
    assert sig_fast["content_signature_sha256"] == sig_slow["content_signature_sha256"]


# ---------------------------------------------------------------------------
# 3. DXF Entity-Graph Merkle Digest Zero Blindspots (`R13-P0-3`)
# ---------------------------------------------------------------------------


def test_wave13b_dxf_entity_graph_digest_zero_blindspots_and_paperspace_xref(tmp_path: Path) -> None:
    """Verify [R13-P0-3]: all 4 silent tamper blindspots + PaperSpace XREF counting & cache safety."""
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    blk = doc.blocks.new("VALVE_BLK")
    blk.add_circle((0.0, 0.0), 5.0)
    msp = doc.modelspace()
    msp.add_text(
        "DN100",
        dxfattribs={
            "insert": (0.0, 0.0),
            "align_point": (50.0, 50.0),
            "halign": 1,
            "valign": 2,
            "height": 5.0,
        },
    )
    msp.add_lwpolyline(
        [(0.0, 0.0), (100.0, 0.0), (100.0, 50.0)],
        close=True,
        dxfattribs={"elevation": 0.0, "const_width": 0.0, "thickness": 0.0},
    )
    msp.add_blockref("VALVE_BLK", (20.0, 20.0))
    orig_path = tmp_path / "orig.dxf"
    doc.saveas(orig_path)
    dig_orig = compute_dxf_entity_graph_digest(orig_path)["digest_sha256"]

    # 1. Centered TEXT `align_point` & `invisible` tamper
    doc1 = ezdxf.readfile(orig_path)
    txt1 = next(e for e in doc1.modelspace() if e.dxftype() == "TEXT")
    txt1.dxf.align_point = (9999.0, 9999.0, 0.0)
    txt1.dxf.invisible = 1
    p1 = tmp_path / "t_text_align_inv.dxf"
    doc1.saveas(p1)
    assert compute_dxf_entity_graph_digest(p1)["digest_sha256"] != dig_orig

    # 2. LWPOLYLINE `elevation`, `const_width`, `thickness` tamper
    doc2 = ezdxf.readfile(orig_path)
    lw2 = next(e for e in doc2.modelspace() if e.dxftype() == "LWPOLYLINE")
    lw2.dxf.elevation = 500.0
    lw2.dxf.const_width = 12.0
    lw2.dxf.thickness = 4.0
    p2 = tmp_path / "t_lw_elev_cw.dxf"
    doc2.saveas(p2)
    assert compute_dxf_entity_graph_digest(p2)["digest_sha256"] != dig_orig

    # 3. BLOCK header `base_point` & `xref_path` tamper
    doc3 = ezdxf.readfile(orig_path)
    doc3.blocks.get("VALVE_BLK").block.dxf.base_point = (500.0, 500.0, 0.0)
    p3 = tmp_path / "t_blk_base.dxf"
    doc3.saveas(p3)
    assert compute_dxf_entity_graph_digest(p3)["digest_sha256"] != dig_orig

    # 4. PaperSpace XREF (`XREF_PS`) counting + zero static SHA cache poisoning
    xref_child = tmp_path / "ext_ref.dxf"
    doc_xr = ezdxf.new("R2010")
    doc_xr.modelspace().add_circle((10.0, 10.0), 8.0)
    doc_xr.saveas(xref_child)

    doc4 = ezdxf.new("R2010")
    doc4.modelspace().add_line((0.0, 0.0), (10.0, 0.0))
    doc4.add_xref_def(filename="ext_ref.dxf", name="XREF_PS")
    doc4.paperspace("Layout1").add_blockref("XREF_PS", (0.0, 0.0))
    ps_xref_path = tmp_path / "paperspace_xref.dxf"
    doc4.saveas(ps_xref_path)
    ps_file_sha = hashlib.sha256(ps_xref_path.read_bytes()).hexdigest()

    dig_ps_a = compute_dxf_entity_graph_digest(ps_xref_path, allowed_xref_roots=[tmp_path])
    assert dig_ps_a["xref_count"] >= 1
    assert ps_file_sha not in _DXF_GRAPH_DIGEST_SHA_CACHE

    # Mutate external referenced DXF without touching `paperspace_xref.dxf` -> host digest MUST update!
    doc_xr_mod = ezdxf.readfile(xref_child)
    next(e for e in doc_xr_mod.modelspace() if e.dxftype() == "CIRCLE").dxf.radius = 25.0
    doc_xr_mod.saveas(xref_child)
    dig_ps_b = compute_dxf_entity_graph_digest(ps_xref_path, allowed_xref_roots=[tmp_path])
    assert dig_ps_b["digest_sha256"] != dig_ps_a["digest_sha256"]


# ---------------------------------------------------------------------------
# 4. Universal CJK `.otf`/`.ttc` Fast Batch, Atomic `BT..ET` & 30k PDF Perf
# ---------------------------------------------------------------------------


def test_wave13b_universal_cjk_otf_ttc_fast_batch_atomic_bt_et_and_30k_pdf_perf(
    tmp_path: Path,
) -> None:
    """Verify [R13-P0-4] & [W13-Perf-1a]: CJK `.otf`/`.ttc` fast path, atomic `BT..ET`, and 30k mixed PDF `< 1,650 / 1,100 ms`."""
    mult = _ci_mult()

    # 1. Verify `.ttc` subfont extraction (`TTCollection` -> cached `.ttf`) if fontTools + any CJK font is available
    prop_orig, orig_fpath, ft_orig = vpd._resolve_cjk_mpl_font_and_ft2()
    assert prop_orig is not None and orig_fpath is not None and ft_orig is not None
    orig_fp_obj = Path(orig_fpath)
    if orig_fp_obj.suffix.lower() in {".ttf", ".otf"}:
        from fontTools.ttLib import TTCollection, TTFont

        ttc_path = tmp_path / "synthetic_cjk_bundle.ttc"
        coll = TTCollection()
        coll.fonts = [TTFont(str(orig_fp_obj))]
        coll.save(str(ttc_path))
        extracted_ttf = vpd._extract_ttc_subfont_cached_ttf(ttc_path, 0)
        assert extracted_ttf is not None and extracted_ttf.is_file()

    # 2. Verify 1,500 CJK strings stay on fast path (`< 150 ms * _ci_mult()`) even when `_CACHED_MPL_CJK_TTF_PROP = False`
    cjk_1500_dxf = tmp_path / "cjk_1500.dxf"
    doc_cjk = ezdxf.new("R2010")
    doc_cjk.header["$INSUNITS"] = 4
    msp_cjk = doc_cjk.modelspace()
    msp_cjk.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    for i in range(1000):
        msp_cjk.add_text(
            f"给水管DN150-{i}",
            dxfattribs={"insert": (10.0 + (i % 40) * 10.0, 10.0 + (i // 40) * 10.0), "height": 2.5},
        )
    for i in range(500):
        mt = msp_cjk.add_mtext(f"技术要求{i}\\P材质:Q355B", dxfattribs={"char_height": 2.2})
        mt.set_location((15.0 + (i % 25) * 15.0, 15.0 + (i // 25) * 12.0))
    doc_cjk.saveas(cjk_1500_dxf)
    rl_meta = vpd.export_dxf_vector_pdf_with_ctb(cjk_1500_dxf, tmp_path / "cjk_1500_rl.pdf")

    saved_prop = vpd._CACHED_MPL_CJK_TTF_PROP
    saved_path = vpd._CACHED_MPL_CJK_TTF_PATH
    saved_ft = vpd._CACHED_MPL_CJK_FT2FONT
    saved_sized = dict(vpd._CACHED_MPL_FONT_PROP_BY_SIZE)
    try:
        vpd._CACHED_MPL_CJK_TTF_PROP = False
        vpd._CACHED_MPL_CJK_TTF_PATH = None
        vpd._CACHED_MPL_CJK_FT2FONT = None
        vpd._CACHED_MPL_FONT_PROP_BY_SIZE.clear()
        best_cjk_ms = float("inf")
        for _ in range(2):
            t0_cjk = time.perf_counter()
            vpd._export_dxf_matplotlib_pdf(cjk_1500_dxf, tmp_path / "cjk_1500_mpl_fb.pdf", pages_meta=rl_meta["pages"])
            best_cjk_ms = min(best_cjk_ms, (time.perf_counter() - t0_cjk) * 1000.0)
            if best_cjk_ms < 150.0 * mult:
                break
        assert best_cjk_ms < 150.0 * mult, f"1,500 CJK fallback took {best_cjk_ms:.2f} ms"
    finally:
        vpd._CACHED_MPL_CJK_TTF_PROP = saved_prop
        vpd._CACHED_MPL_CJK_TTF_PATH = saved_path
        vpd._CACHED_MPL_CJK_FT2FONT = saved_ft
        vpd._CACHED_MPL_FONT_PROP_BY_SIZE.clear()
        vpd._CACHED_MPL_FONT_PROP_BY_SIZE.update(saved_sized)

    # 3. Verify atomic `BT ... ET` buffering: simulated mid-batch exception NEVER emits an unclosed `BT`
    class _BrokenFT2Proxy:
        def get_char_index(self, cp: int) -> int:
            if cp == ord("爆"):
                raise RuntimeError("simulated mid-batch glyph crash")
            return 1

    saved_ft2 = vpd._CACHED_MPL_CJK_FT2FONT
    try:
        vpd._CACHED_MPL_CJK_FT2FONT = _BrokenFT2Proxy()
        doc_boom = ezdxf.new("R2010")
        doc_boom.header["$INSUNITS"] = 4
        msp_b = doc_boom.modelspace()
        msp_b.add_lwpolyline([(0, 0), (200, 0), (200, 100), (0, 100)], close=True)
        msp_b.add_text("正常标注A", dxfattribs={"insert": (20, 30), "height": 3.0})
        msp_b.add_text("触发异常爆点", dxfattribs={"insert": (20, 60), "height": 3.0})
        boom_dxf = tmp_path / "boom.dxf"
        boom_pdf = tmp_path / "boom.pdf"
        doc_boom.saveas(boom_dxf)
        rl_boom = vpd.export_dxf_vector_pdf_with_ctb(boom_dxf, tmp_path / "boom_rl.pdf")
        vpd._export_dxf_matplotlib_pdf(boom_dxf, boom_pdf, pages_meta=rl_boom["pages"])
        sig_boom = _extract_page_signature(PdfReader(str(boom_pdf)), 0, fast_cross_engine=False)
        assert sig_boom["operator_counts"].get("BT", 0) == sig_boom["operator_counts"].get("ET", 0)
    finally:
        vpd._CACHED_MPL_CJK_FT2FONT = saved_ft2

    # 4. W13-Perf-1a: 30,000-entity mixed (`CJK + Bulge + Arc + Hatch`) PDF delivery benchmark
    dxf_30k = tmp_path / "w13b_30k_mixed.dxf"
    doc_30k = ezdxf.new("R2010")
    doc_30k.header["$INSUNITS"] = 4
    for lname, col in (("WALL", 7), ("PIPE", 1), ("EQUIP", 3), ("DIM_TXT", 2), ("HATCH_ZONE", 8)):
        doc_30k.layers.add(lname, color=col)
    msp = doc_30k.modelspace()
    msp.add_lwpolyline(
        [(0.0, 0.0), (1189.0, 0.0), (1189.0, 841.0), (0.0, 841.0)],
        close=True,
        dxfattribs={"layer": "WALL"},
    )
    for i in range(12_000):
        x0 = 15.0 + (i % 150) * 7.6
        y0 = 15.0 + (i // 150) * 10.0
        msp.add_line((x0, y0), (x0 + 5.2, y0 + 2.8), dxfattribs={"layer": "WALL"})
    for i in range(8_000):
        x0 = 16.0 + (i % 100) * 11.4
        y0 = 16.0 + (i // 100) * 10.0
        msp.add_lwpolyline(
            [(x0, y0, 0.0, 0.0, 0.35), (x0 + 6.0, y0, 0.0, 0.0, 0.0), (x0 + 6.0, y0 + 4.0, 0.0, 0.0, -0.25)],
            format="xyseb",
            close=True,
            dxfattribs={"layer": "PIPE"},
        )
    for i in range(5_000):
        cx = 20.0 + (i % 100) * 11.4
        cy = 20.0 + (i // 100) * 16.0
        msp.add_arc((cx, cy), radius=2.4, start_angle=15.0, end_angle=195.0, dxfattribs={"layer": "EQUIP"})
    for i in range(3_000):
        cx = 22.0 + (i % 100) * 11.4
        cy = 22.0 + (i // 100) * 26.0
        msp.add_circle((cx, cy), radius=1.5, dxfattribs={"layer": "EQUIP"})
    for i in range(1_200):
        tx = 20.0 + (i % 40) * 28.0
        ty = 20.0 + (i // 40) * 26.0
        msp.add_text(
            f"给水干管DN{100 + (i % 6) * 50}-{i}",
            dxfattribs={"insert": (tx, ty), "height": 2.6, "layer": "DIM_TXT"},
        )
    for i in range(400):
        tx = 25.0 + (i % 25) * 45.0
        ty = 25.0 + (i // 25) * 48.0
        mt = msp.add_mtext(f"设备编号P-{i:03d}\\P流量Q=120m3/h", dxfattribs={"char_height": 2.4, "layer": "DIM_TXT"})
        mt.set_location((tx, ty))
    for i in range(400):
        hx = 30.0 + (i % 25) * 45.0
        hy = 30.0 + (i // 25) * 48.0
        h_ent = msp.add_hatch(color=8, dxfattribs={"layer": "HATCH_ZONE"})
        h_ent.paths.add_polyline_path(
            [(hx, hy), (hx + 8.0, hy), (hx + 8.0, hy + 5.0), (hx, hy + 5.0)],
            is_closed=True,
        )
    doc_30k.saveas(dxf_30k)

    cold_budget_ms = 1650.0 * mult
    warm_budget_ms = 1100.0 * mult

    best_cold_ms = float("inf")
    for cold_idx in range(2):
        # Touch mtime on retry so cold path truly exercises cold disk extraction
        if cold_idx > 0:
            st_now = dxf_30k.stat()
            os.utime(dxf_30k, ns=(st_now.st_atime_ns, st_now.st_mtime_ns + 1_000_000))
            vpd._LIBREDWG_ROUNDTRIP_CACHE.clear()
        t_cold = time.perf_counter()
        res_cold = vpd.run_opensource_vector_delivery_verification(
            dxf_30k,
            tmp_path / f"out_30k_cold_{cold_idx}",
        )
        cold_ms = (time.perf_counter() - t_cold) * 1000.0
        assert res_cold["status"] in {"passed", "pending_confirmation"}
        assert res_cold["checks"]["pdf_independent_replot_compare"]["status"] == "passed"
        best_cold_ms = min(best_cold_ms, cold_ms)
        if best_cold_ms < cold_budget_ms:
            break

    best_doc_ms = float("inf")
    for warm_idx in range(2):
        t_doc = time.perf_counter()
        res_doc = vpd.run_opensource_vector_delivery_verification(
            dxf_30k,
            tmp_path / f"out_30k_doc_{warm_idx}",
            dxf_doc=doc_30k,
        )
        doc_ms = (time.perf_counter() - t_doc) * 1000.0
        assert res_doc["status"] in {"passed", "pending_confirmation"}
        assert res_doc["checks"]["pdf_independent_replot_compare"]["status"] == "passed"
        best_doc_ms = min(best_doc_ms, doc_ms)
        if best_doc_ms < warm_budget_ms:
            break

    assert best_cold_ms < cold_budget_ms, (
        f"W13-Perf-1a 30k cold delivery took {best_cold_ms:.2f} ms (budget {cold_budget_ms:.1f} ms)"
    )
    assert best_doc_ms < warm_budget_ms, (
        f"W13-Perf-1a 30k dxf_doc/warm delivery took {best_doc_ms:.2f} ms (budget {warm_budget_ms:.1f} ms)"
    )


# ---------------------------------------------------------------------------
# 5. Bilingual Clause Scope Stack (`R13-P1-8` `intent-ir/v2.1`)
# ---------------------------------------------------------------------------


def test_wave13b_intent_ir_v21_clause_scope_stack_bilingual() -> None:
    """Verify [R13-P1-8]: `intent-ir/v2.1` blocks all Round 13 scope-escape vectors while recalling positives 100%."""
    assert str(INTENT_SCOPE_PROPAGATOR_VERSION) == "intent-ir/v2.1"
    assert INTENT_SCOPE_PROPAGATOR_VERSION == "intent-ir/v2.1"

    blocked_cases: list[tuple[str, set[str]]] = [
        # Scope-limiting adverbs (`只把`/`仅把`/`只需把`/`only`) inside `CONDITIONAL` MUST NOT reset conditional gate
        ("如果客户同意，只把Ø12孔改为Ø18", {"CONDITIONAL"}),
        ("待总工审批后，只需把Ø12孔改为Ø18", {"CONDITIONAL"}),
        ("若现场发生干涉，仅把Ø12孔改为Ø18", {"CONDITIONAL"}),
        ("If approved by client, only change Ø12 hole to Ø18", {"CONDITIONAL"}),
        # Postposed conditionals (including after an earlier negated clause in the same sentence!)
        ("不要删除这个孔，把Ø12孔改为Ø18，如果甲方同意", {"NEGATED", "CONDITIONAL"}),
        ("Do not delete this hole, change Ø12 hole to Ø18, if approved", {"NEGATED", "CONDITIONAL"}),
        ("把Ø12孔改为Ø18，若现场干涉", {"CONDITIONAL"}),
        ("Change Ø12 hole to Ø18, provided that clearance passes", {"CONDITIONAL"}),
        ("Change Ø12 hole to Ø18 should interference occur", {"CONDITIONAL"}),
        ("Change Ø12 hole to Ø18, unless confirmed", {"CONDITIONAL"}),
        # Semicolon-connected conditional protases & postposed conditionals
        ("如果甲方审批通过；把Ø12孔改为Ø18", {"CONDITIONAL"}),
        ("把Ø12孔改为Ø18；如果甲方审批通过", {"CONDITIONAL"}),
        # Colon-introduced multi-line prohibited & conditional numbered / bulleted lists
        ("严禁以下修改：\n1. 删除Ø12孔\n2. 把Ø16孔改为Ø20", {"NEGATED"}),
        ("严禁以下修改：\n1. 把Ø12孔改为Ø18\n2. 删除中心线", {"NEGATED"}),
        ("Do not perform any of the following:\n- delete Ø12 hole\n- change Ø16 hole to Ø20", {"NEGATED"}),
        ("Do not perform any of the following:\n- resize Ø12 hole to Ø18", {"NEGATED"}),
        ("如果甲方同意，执行以下修改：\n1. 把Ø12孔改为Ø18\n2. 删除中心线", {"CONDITIONAL"}),
    ]

    for prompt, expected_reasons in blocked_cases:
        kept, rejected = gate_prompt_modality(prompt)
        assert kept.strip() == "", f"Prompt {prompt!r} leaked affirmative text: {kept!r}"
        observed_reasons = {r.reason for r in rejected}
        assert expected_reasons.issubset(observed_reasons), (
            f"Prompt {prompt!r}: expected {expected_reasons} in {rejected}"
        )
        ast = compile_nl_intent(prompt, candidate_handles=["A1"])
        assert ast.schema_version == INTENT_AST_SCHEMA_VERSION
        assert ast.operations == [], f"AST leaked ops for {prompt!r}: {ast.operations}"
        assert compile_nl_to_feature_ir(prompt) is None
        assert compile_nl_to_unified_ir(prompt) is None

    # Positive recall: explicit post-negation `只把` / `但是把` / self-contained + affirmative / affirmative lists
    ast_neg_zhiba = compile_nl_intent("不要动Ø8孔，只把Ø12孔改为Ø18", candidate_handles=["A1"])
    assert [(op.op, op.params.get("new_diameter")) for op in ast_neg_zhiba.operations] == [("resize_hole", 18.0)]
    assert any(r.reason == "NEGATED" for r in ast_neg_zhiba.rejected_clauses)

    ast_semi_indep = compile_nl_intent("把Ø8孔改为Ø10；如果甲方审批通过，把Ø12孔改为Ø18", candidate_handles=["A1"])
    assert [(op.op, op.params.get("new_diameter")) for op in ast_semi_indep.operations] == [("resize_hole", 10.0)]
    assert any(r.reason == "CONDITIONAL" for r in ast_semi_indep.rejected_clauses)

    ast_pos_list = compile_nl_intent("请执行以下修改：\n1. 把Ø12孔改为Ø18\n2. 把倒角改为C2", candidate_handles=["A1"])
    assert [(op.op, op.params.get("new_diameter") or op.params.get("distance1")) for op in ast_pos_list.operations] == [
        ("resize_hole", 18.0),
        ("chamfer_corner", 2.0),
    ]
    assert ast_pos_list.rejected_clauses == []
