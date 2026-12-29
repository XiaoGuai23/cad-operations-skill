"""Publish a verified private conversion only after all required sheet checks finish."""
from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile

from cad_skill_core.autocad.models import _reject_reparse_components
from cad_skill_core.cad_drivers.delivery_evidence import (
    ALL_FORMAL_DELIVERY_CHECKS, _seal_delivery_evidence, verify_delivery_evidence_freshness,
)
from cad_skill_core.cad_drivers.native_ops import _publish_output_safe
from cad_skill_core.revision.common import sha256_file


DIAGNOSTIC_SCHEMA = "cad-delivery-diagnostic/v1"


def publish_diagnostic(report: dict, destination: Path) -> None:
    """Keep the CLI's per-check feedback without exposing staged files or a reusable receipt."""
    formal = report["checks_by_id"]["formal_dwg_pdf_delivery"]
    evidence = formal["evidence"]
    checks = evidence.get("checks")
    if (report["status"] != "pending_confirmation" or report["delivery_allowed"] is not False
            or evidence.get("artifact_role") not in {"verification_copy", "preview"}
            or not isinstance(checks, dict) or not checks or os.path.lexists(destination)):
        return
    diagnostic = {
        "schema": DIAGNOSTIC_SCHEMA, "artifact_role": "diagnostic", "delivery_allowed": False,
        "status": report["status"], "source_dxf_sha256": report["bound_artifacts"]["target_dxf"]["sha256"],
        "verification_backend": evidence.get("verification_backend"),
        "checks": {key: {"status": checks[key]["status"]} for key in ALL_FORMAL_DELIVERY_CHECKS if key in checks},
        "missing_evidence": formal["missing_evidence"],
    }
    try:
        with tempfile.TemporaryDirectory(prefix="cad-diag-") as tmp:
            staged = Path(tmp) / "diagnostic.json"
            staged.write_text(json.dumps(diagnostic, ensure_ascii=False, indent=2), encoding="utf-8")
            _publish_output_safe(staged, destination)
    except (OSError, ValueError):
        # The full diagnostic is already in the CLI response even on read-only media.
        return


def recheck_inputs(bindings: dict) -> None:
    """Only called with bindings produced locally by the current check."""
    for role, binding in bindings.items():
        if not isinstance(binding, dict) or not binding.get("sha256") or not binding.get("path"):
            continue
        if sha256_file(Path(binding["path"])) != binding["sha256"]:
            raise ValueError(f"{role} changed during acceptance; rerun on a stable copy")


def _candidate(binding: dict, stage: Path, suffix: str) -> Path:
    path = Path(binding["path"])
    _reject_reparse_components(path, "staged_delivery")
    path = path.resolve(strict=True)
    if (path.parent != stage or path.suffix.lower() != suffix or not path.is_file()
            or path.stat().st_nlink != 1 or sha256_file(path) != binding["sha256"]):
        raise ValueError(f"Unverified delivery candidate {suffix}")
    return path


def check_candidate(report: dict, stage: Path, filename: str, source: Path, digest: str) -> None:
    """Bind the returned checks to the actual receipt, pair and original DXF."""
    receipt = stage / filename
    _reject_reparse_components(receipt, "staged_receipt")
    if (not receipt.is_file() or receipt.stat().st_nlink != 1
            or receipt != Path(report["evidence_path"]).resolve(strict=True)):
        raise ValueError("Missing staged delivery receipt")
    data = json.loads(receipt.read_text(encoding="utf-8-sig"))
    if json.dumps(data, sort_keys=True, allow_nan=False) != json.dumps(
        {k: v for k, v in report.items() if k != "evidence_path"}, sort_keys=True, allow_nan=False,
    ):
        raise ValueError("Staged receipt differs from the conversion result")
    bound = data["bound_files"]
    for role, suffix in (("delivered_dwg", ".dwg"), ("delivered_pdf", ".pdf")):
        _candidate(bound[role], stage, suffix)
    if Path(bound["source_dxf"]["path"]).resolve(strict=True) != source:
        raise ValueError("Delivery receipt belongs to another input")
    valid = verify_delivery_evidence_freshness(
        data, expected_dxf_sha256=digest, allowed_roots=[stage, source.parent],
    )
    if not valid["fresh"] or valid.get("status") != "passed":
        raise ValueError("Staged delivery verification failed: " + ", ".join(valid["mismatches"]))


def _retain_readback(report: dict, stage: Path, output: Path) -> None:
    """Keep the independently reopened DXF as a diagnostic. Never copy work DWGs or scripts."""
    if report.get("verification_backend") != "opensource_vector_closed_loop":
        return
    digest = report["checks"]["dwg_reopen_audit"].get("readback_dxf_sha256")
    work = Path(".opensource-delivery-work") / "reopen"
    for name in ("readback.dxf", "readback.repaired.dxf"):
        src = stage / work / name
        try:
            _reject_reparse_components(src, "readback_diagnostic")
            if digest and src.is_file() and sha256_file(src) == digest:
                _publish_output_safe(src, output / work / "readback.dxf", expected_sha256=digest)
                return
        except (OSError, ValueError):
            # This optional copy is not a formal artifact or release evidence.
            return


def publish_checked(report: dict, stage: Path, output: Path, filename: str,
                    *, formal: bool, bindings: dict, review: dict, review_digest: str, requirements: dict) -> dict:
    """No overwrites. The receipt is published last and acts as the commit marker."""
    result = deepcopy(report)
    result.pop("evidence_path", None)
    result.update(delivery_allowed=formal, artifact_role="formal_delivery" if formal else "preview",
                  origin=review["origin"])
    if formal:
        result["delivery_requirements"] = deepcopy(requirements)
        result["acceptance_review_sha256"] = review_digest
    bound = result["bound_files"]
    written: list[tuple[Path, os.stat_result, str]] = []

    def publish(src: Path, name: str, checksum: str) -> Path:
        dest = _publish_output_safe(src, output / name, expected_sha256=checksum)
        written.append((dest, dest.lstat(), checksum))
        return dest

    def recheck() -> None:
        recheck_inputs(bindings)
        recheck_inputs(review["bindings"])
        if formal:
            from ._delivery_requirements import current_project_rules

            if not current_project_rules(Path(bindings["target_dxf"]["path"]), requirements):
                raise ValueError("Project requirements changed during verification")
        for path, info, checksum in written:
            if not os.path.samestat(path.lstat(), info) or sha256_file(path) != checksum:
                raise ValueError("Delivery changed during publication")

    try:
        recheck()
        if not formal:
            bound["delivered_dwg"] = None
        for role, ext in (("delivered_dwg", ".dwg"), ("delivered_pdf", ".pdf")):
            if not formal and not bound.get(role):
                continue
            entry = bound[role]
            src = _candidate(entry, stage, ext)
            name = src.name if formal else f"{src.stem}.preview.pdf"
            entry["path"] = str(publish(src, name, entry["sha256"]))
        recheck()
        if formal and not _seal_delivery_evidence(result):
            raise ValueError("Cannot bind final artifacts to this review profile")
        receipt = stage / "checked-receipt.json"
        with receipt.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2, allow_nan=False)
        result["evidence_path"] = str(publish(receipt, filename, sha256_file(receipt)))
        recheck()
        if formal:
            _retain_readback(result, stage, output)
        return result
    except Exception:
        # Never remove a replacement or competing writer's file.
        for path, info, checksum in reversed(written):
            try:
                if os.path.samestat(path.lstat(), info) and sha256_file(path) == checksum:
                    path.unlink()
            except OSError:
                pass
        raise
