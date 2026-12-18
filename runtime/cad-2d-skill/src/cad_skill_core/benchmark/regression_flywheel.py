"""Failure-to-Regression Flywheel (`cad-regression-case/v1`).

Turns real-world revision bugs, unit-scaling pitfalls, and user corrections into
permanent, self-contained regression bundles (`baseline.dxf` + `case.json`) that
can be recorded in one call and replayed automatically in pytest / CI / MCP.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from cad_skill_core.revision.common import RevisionError, sha256_file
from cad_skill_core.revision.nl_revise import execute_nl_region_revision
from cad_skill_core.revision.post_verify import (
    PostConditionSpec,
    detect_bolt_circle_summary_mm,
    verify_revision_post_conditions,
)


class RegressionCaseManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["cad-regression-case/v1"] = "cad-regression-case/v1"
    domain: Literal["revision", "civil_bridge"] = "revision"
    case_id: str
    title: str
    part_family: str = "*"
    operation_type: str = "general_revision"
    error_condition: str = ""
    remediation_step: str = ""
    baseline_dxf: str = "baseline.dxf"
    baseline_sha256: str
    faulty_dxf: str | None = None
    faulty_sha256: str | None = None
    prompt: str
    candidate_handles: list[str] = Field(default_factory=list)
    region_box: list[float] | None = None
    structured_ir: dict[str, Any] | None = None
    must_reject: bool = False
    expected_post_conditions: list[PostConditionSpec] = Field(default_factory=list)
    transferable_checks: list[PostConditionSpec] = Field(default_factory=list)
    promotion_status: Literal["recorded", "promoted"] = "recorded"
    transfer_verification: dict[str, Any] | None = None
    civil_drawing_type: str | None = None
    civil_spec: dict[str, Any] | None = None
    civil_calc_params: dict[str, Any] | None = None
    expected_bad_code: str | None = None
    bug_note: str = ""
    recorded_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def _slugify_case_id(raw: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", raw.strip()).strip("-").lower()
    if not s:
        raise ValueError("case_id cannot be empty")
    return s[:64]


def record_regression_case(
    vault_dir: Path | str,
    *,
    case_id: str,
    title: str,
    source_dxf_path: Path | str,
    prompt: str,
    part_family: str = "*",
    operation_type: str = "general_revision",
    error_condition: str = "",
    remediation_step: str = "",
    faulty_dxf_path: Path | str | None = None,
    candidate_handles: Sequence[str] | None = None,
    region_box: Sequence[float] | None = None,
    structured_ir: dict[str, Any] | None = None,
    must_reject: bool = False,
    expected_post_conditions: Sequence[PostConditionSpec | dict[str, Any]] = (),
    transferable_checks: Sequence[PostConditionSpec | dict[str, Any]] = (),
    bug_note: str = "",
    overwrite: bool = True,
) -> dict[str, Any]:
    """Archive `source_dxf_path` + `prompt` + case/transferable post-conditions into `vault_dir/<case_id>`."""
    vault = Path(vault_dir).expanduser().resolve()
    slug = _slugify_case_id(case_id)
    case_dir = vault / slug
    if case_dir.exists() and not overwrite:
        raise FileExistsError(f"regression case already exists: {case_dir}")
    case_dir.mkdir(parents=True, exist_ok=True)

    src = Path(source_dxf_path).expanduser().resolve(strict=True)
    dst_dxf = case_dir / "baseline.dxf"
    if src != dst_dxf:
        shutil.copy2(src, dst_dxf)
    digest = sha256_file(dst_dxf)

    faulty_name: str | None = None
    faulty_digest: str | None = None
    if faulty_dxf_path is not None:
        f_src = Path(faulty_dxf_path).expanduser().resolve(strict=True)
        f_dst = case_dir / "faulty.dxf"
        if f_src != f_dst:
            shutil.copy2(f_src, f_dst)
        faulty_name = "faulty.dxf"
        faulty_digest = sha256_file(f_dst)

    from pydantic import TypeAdapter

    adapter: TypeAdapter[list[PostConditionSpec]] = TypeAdapter(list[PostConditionSpec])
    parsed_checks = adapter.validate_python(list(expected_post_conditions))
    parsed_transferable = adapter.validate_python(list(transferable_checks))

    norm_family = "*" if part_family in {"*", "auto", ""} else part_family.strip().lower()
    norm_op = (operation_type or "general_revision").strip().lower()

    manifest = RegressionCaseManifest(
        case_id=slug,
        title=title.strip() or slug,
        part_family=norm_family,
        operation_type=norm_op,
        error_condition=error_condition.strip(),
        remediation_step=remediation_step.strip(),
        baseline_dxf="baseline.dxf",
        baseline_sha256=digest,
        faulty_dxf=faulty_name,
        faulty_sha256=faulty_digest,
        prompt=prompt,
        candidate_handles=[str(h).upper() for h in (candidate_handles or []) if h],
        region_box=[float(v) for v in region_box] if region_box is not None else None,
        structured_ir=structured_ir,
        must_reject=must_reject,
        expected_post_conditions=parsed_checks,
        transferable_checks=parsed_transferable,
        bug_note=bug_note,
    )
    manifest_path = case_dir / "case.json"
    manifest_path.write_text(
        json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return {
        "status": "recorded",
        "case_id": slug,
        "part_family": norm_family,
        "operation_type": norm_op,
        "promotion_status": manifest.promotion_status,
        "case_dir": str(case_dir),
        "manifest_path": str(manifest_path),
        "baseline_sha256": digest,
        "post_condition_count": len(parsed_checks),
        "transferable_check_count": len(parsed_transferable),
        "must_reject": must_reject,
    }


def list_regression_cases(vault_dir: Path | str) -> list[dict[str, Any]]:
    vault = Path(vault_dir).expanduser().resolve()
    if not vault.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for p in sorted(vault.glob("*/case.json")):
        data = RegressionCaseManifest.model_validate(json.loads(p.read_text(encoding="utf-8")))
        items.append(
            {
                "case_id": data.case_id,
                "title": data.title,
                "part_family": data.part_family,
                "operation_type": data.operation_type,
                "promotion_status": data.promotion_status,
                "must_reject": data.must_reject,
                "post_condition_count": len(data.expected_post_conditions),
                "transferable_check_count": len(data.transferable_checks),
                "case_dir": str(p.parent),
            }
        )
    return items


def query_similar_regression_cases(
    vault_dir: Path | str,
    *,
    part_family: str = "*",
    operation_type: str | None = None,
    promoted_only: bool = False,
) -> list[dict[str, Any]]:
    """Retrieve matching historical revision cases (error_condition, remediation_step, transferable_checks)."""
    vault = Path(vault_dir).expanduser().resolve()
    if not vault.is_dir():
        return []
    norm_fam = "*" if part_family in {"*", "auto", ""} else part_family.strip().lower()
    norm_op = operation_type.strip().lower() if operation_type else None

    matched: list[dict[str, Any]] = []
    for p in sorted(vault.glob("*/case.json")):
        data = RegressionCaseManifest.model_validate(json.loads(p.read_text(encoding="utf-8")))
        if data.domain != "revision":
            continue
        if promoted_only and data.promotion_status != "promoted":
            continue
        if norm_fam != "*" and data.part_family not in {norm_fam, "*"}:
            continue
        if norm_op is not None and data.operation_type not in {norm_op, "general_revision"}:
            continue
        matched.append(
            {
                "case_id": data.case_id,
                "title": data.title,
                "part_family": data.part_family,
                "operation_type": data.operation_type,
                "promotion_status": data.promotion_status,
                "error_condition": data.error_condition,
                "remediation_step": data.remediation_step,
                "transferable_checks": [c.model_dump(mode="json") for c in data.transferable_checks],
                "case_dir": str(p.parent),
            }
        )
    return matched


def get_promoted_checks_for_task(
    vault_dir: Path | str | None,
    *,
    part_family: str = "*",
    operation_type: str | None = None,
) -> list[dict[str, Any]]:
    """Return deduplicated `transferable_checks` from cases that passed dual-drawing verification (`promoted`)."""
    if vault_dir is None:
        return []
    cases = query_similar_regression_cases(
        vault_dir,
        part_family=part_family,
        operation_type=operation_type,
        promoted_only=True,
    )
    seen_json: set[str] = set()
    out: list[dict[str, Any]] = []
    for c in cases:
        for chk in c["transferable_checks"]:
            canon = json.dumps(chk, sort_keys=True, ensure_ascii=False)
            if canon not in seen_json:
                seen_json.add(canon)
                out.append({"source_case_id": c["case_id"], "check_spec": chk})
    return out


def replay_regression_case(case_dir: Path | str) -> dict[str, Any]:
    """Replay one recorded regression case in an isolated workspace and verify post-conditions."""
    cdir = Path(case_dir).expanduser().resolve(strict=True)
    manifest_path = cdir / "case.json"
    manifest = RegressionCaseManifest.model_validate(
        json.loads(manifest_path.read_text(encoding="utf-8"))
    )
    base_dxf = cdir / manifest.baseline_dxf
    actual_sha = sha256_file(base_dxf)
    if actual_sha.lower() != manifest.baseline_sha256.lower():
        return {
            "case_id": manifest.case_id,
            "passed": False,
            "reason": f"baseline DXF sha256 mismatch: expected {manifest.baseline_sha256[:12]}, got {actual_sha[:12]}",
        }

    with tempfile.TemporaryDirectory() as tmp_d:
        if manifest.domain == "civil_bridge":
            from cad_skill_core.civil.bridge_calc import run_full_bridge_calculation
            from cad_skill_core.civil.bridge_drawings import generate_civil_bridge_dxf
            from cad_skill_core.civil.bridge_verify import verify_civil_dxf

            calc = (
                run_full_bridge_calculation(manifest.civil_calc_params)
                if manifest.civil_calc_params is not None
                else None
            )
            # 1. Verify the archived broken baseline DXF is flagged as expected
            base_ver = verify_civil_dxf(base_dxf, calc_report=calc, expected_spec=manifest.civil_spec)
            bad_caught = base_ver["status"] == "failed" and (
                manifest.expected_bad_code is None
                or any(i["code"] == manifest.expected_bad_code for i in base_ver["issues"])
            )
            if manifest.must_reject:
                return {
                    "case_id": manifest.case_id,
                    "title": manifest.title,
                    "passed": bad_caught,
                    "mode": "civil_must_reject",
                    "verification": base_ver,
                }
            # 2. Regenerate from corrected civil_spec and verify 0 errors on reopen
            spec_run = dict(manifest.civil_spec or {})
            if calc is not None:
                spec_run["_calc_report"] = calc
            regen_dxf = generate_civil_bridge_dxf(
                manifest.civil_drawing_type or "t_girder_section",  # type: ignore[arg-type]
                spec_run,
                Path(tmp_d) / "civil_out",
                stem="replayed",
            )
            fixed_ver = verify_civil_dxf(regen_dxf, calc_report=calc, expected_spec=spec_run)
            return {
                "case_id": manifest.case_id,
                "title": manifest.title,
                "passed": bool(bad_caught and fixed_ver["status"] == "passed"),
                "mode": "civil_correction",
                "baseline_caught": bad_caught,
                "verification": fixed_ver,
            }

        work_dxf = Path(tmp_d) / "work_baseline.dxf"
        shutil.copy2(base_dxf, work_dxf)
        out_dir = Path(tmp_d) / "out"

        if manifest.must_reject:
            try:
                execute_nl_region_revision(
                    work_dxf,
                    out_dir,
                    manifest.prompt,
                    region_box=manifest.region_box,
                    candidate_handles=manifest.candidate_handles or None,
                    structured_ir=manifest.structured_ir,
                )
            except RevisionError as exc:
                untouched = sha256_file(work_dxf) == actual_sha and not (out_dir / "revised.dxf").exists()
                return {
                    "case_id": manifest.case_id,
                    "title": manifest.title,
                    "passed": untouched,
                    "mode": "must_reject",
                    "detail": f"expected rejection verified ({exc})",
                }
            return {
                "case_id": manifest.case_id,
                "title": manifest.title,
                "passed": False,
                "mode": "must_reject",
                "detail": "expected RevisionError rejection, but revision succeeded!",
            }

        try:
            res = execute_nl_region_revision(
                work_dxf,
                out_dir,
                manifest.prompt,
                region_box=manifest.region_box,
                candidate_handles=manifest.candidate_handles or None,
                structured_ir=manifest.structured_ir,
            )
        except Exception as exc:
            return {
                "case_id": manifest.case_id,
                "title": manifest.title,
                "passed": False,
                "mode": "apply",
                "detail": f"execution raised {type(exc).__name__}: {exc}",
            }

        rev_dxf = Path(res["output_path"])
        combined_checks = [*manifest.expected_post_conditions, *manifest.transferable_checks]
        ver = verify_revision_post_conditions(work_dxf, rev_dxf, combined_checks)
        faulty_caught: bool | None = None
        if manifest.faulty_dxf:
            f_path = cdir / manifest.faulty_dxf
            if f_path.is_file():
                f_checks = manifest.transferable_checks or manifest.expected_post_conditions
                if f_checks:
                    f_ver = verify_revision_post_conditions(work_dxf, f_path, f_checks)
                    faulty_caught = not bool(f_ver["passed"])
        passed_all = bool(ver["passed"]) and (faulty_caught is not False)
        return {
            "case_id": manifest.case_id,
            "title": manifest.title,
            "part_family": manifest.part_family,
            "operation_type": manifest.operation_type,
            "promotion_status": manifest.promotion_status,
            "passed": passed_all,
            "faulty_caught": faulty_caught,
            "mode": "apply",
            "verification": ver,
            "detail": res.get("summary_zh", ""),
        }


def _dxf_geometry_signature(dxf_path: Path) -> dict[str, Any]:
    import ezdxf

    doc = ezdxf.readfile(dxf_path)
    units_code = int(getattr(doc, "units", 4) or 4)
    scale_mm = {1: 25.4, 2: 304.8, 4: 1.0, 5: 10.0, 6: 1000.0}.get(units_code, 1.0)
    ents = [e for e in doc.modelspace() if e.is_alive]
    bolt = detect_bolt_circle_summary_mm(ents, scale_mm)
    handles = sorted(str(e.dxf.handle).upper() for e in ents)
    return {
        "sha256": sha256_file(dxf_path),
        "entity_count": len(ents),
        "handles_sample": handles[:12],
        "handles_set": set(handles),
        "bolt_circle": bolt,
    }


def verify_and_promote_regression_case(
    case_dir: Path | str,
    *,
    transfer_dxf_path: Path | str,
    transfer_prompt: str | None = None,
    transfer_region_box: Sequence[float] | None = None,
    transfer_candidate_handles: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Verify a regression case on BOTH its original baseline AND a distinct second drawing before promoting it!

    Requires:
    1. Non-empty `transferable_checks` (free of original-drawing handle/diameter hardcoding);
    2. Original case replay passes (and catches archived `faulty.dxf` if present);
    3. `transfer_dxf_path` is a distinct drawing (different SHA-256, and when bolt circles exist, different hole count / hole diameter / handles);
    4. Revision + reopen-DXF `transferable_checks` pass on `transfer_dxf_path`.
    """
    cdir = Path(case_dir).expanduser().resolve(strict=True)
    manifest_path = cdir / "case.json"
    manifest = RegressionCaseManifest.model_validate(
        json.loads(manifest_path.read_text(encoding="utf-8"))
    )
    if not manifest.transferable_checks:
        return {
            "case_id": manifest.case_id,
            "promoted": False,
            "reason": "case has no parameter-free transferable_checks to promote",
        }

    orig_replay = replay_regression_case(cdir)
    if not orig_replay["passed"]:
        return {
            "case_id": manifest.case_id,
            "promoted": False,
            "reason": "original case replay failed",
            "original_replay": orig_replay,
        }

    base_dxf = cdir / manifest.baseline_dxf
    trans_src = Path(transfer_dxf_path).expanduser().resolve(strict=True)
    base_sig = _dxf_geometry_signature(base_dxf)
    trans_sig = _dxf_geometry_signature(trans_src)

    if base_sig["sha256"] == trans_sig["sha256"]:
        return {
            "case_id": manifest.case_id,
            "promoted": False,
            "reason": "transfer_dxf_path has the exact same SHA-256 as baseline.dxf; a distinct drawing is required",
        }

    b_bolt = base_sig["bolt_circle"]
    t_bolt = trans_sig["bolt_circle"]
    if b_bolt is not None and t_bolt is not None:
        if (
            b_bolt["count"] == t_bolt["count"]
            and abs(b_bolt["hole_diameter_mm"] - t_bolt["hole_diameter_mm"]) < 1e-3
        ):
            return {
                "case_id": manifest.case_id,
                "promoted": False,
                "reason": "transfer flange must differ in hole_count and/or hole_diameter to prove parameter-free transfer",
            }
        if set(b_bolt["hole_handles"]) == set(t_bolt["hole_handles"]):
            return {
                "case_id": manifest.case_id,
                "promoted": False,
                "reason": "transfer flange shares identical bolt-hole entity handles with baseline.dxf",
            }

    with tempfile.TemporaryDirectory() as tmp_d:
        work_trans = Path(tmp_d) / "transfer_baseline.dxf"
        shutil.copy2(trans_src, work_trans)
        out_trans = Path(tmp_d) / "transfer_out"
        try:
            trans_res = execute_nl_region_revision(
                work_trans,
                out_trans,
                transfer_prompt or manifest.prompt,
                region_box=transfer_region_box,
                candidate_handles=transfer_candidate_handles,
            )
        except Exception as exc:
            return {
                "case_id": manifest.case_id,
                "promoted": False,
                "reason": f"transfer drawing revision raised {type(exc).__name__}: {exc}",
                "original_replay": orig_replay,
            }

        rev_trans = Path(trans_res["output_path"])
        trans_ver = verify_revision_post_conditions(work_trans, rev_trans, manifest.transferable_checks)
        if not trans_ver["passed"]:
            return {
                "case_id": manifest.case_id,
                "promoted": False,
                "reason": "transfer drawing failed transferable_checks on reopen",
                "original_replay": orig_replay,
                "transfer_verification": trans_ver,
            }

    verification_record = {
        "verified_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "original_passed": True,
        "faulty_caught": orig_replay.get("faulty_caught"),
        "transfer_drawing": trans_src.name,
        "transfer_sha256": trans_sig["sha256"],
        "baseline_bolt_circle": (
            {
                "count": b_bolt["count"],
                "hole_diameter_mm": b_bolt["hole_diameter_mm"],
                "pcd_mm": b_bolt["pcd_mm"],
                "hole_handles": b_bolt["hole_handles"],
            }
            if b_bolt
            else None
        ),
        "transfer_bolt_circle": (
            {
                "count": t_bolt["count"],
                "hole_diameter_mm": t_bolt["hole_diameter_mm"],
                "pcd_mm": t_bolt["pcd_mm"],
                "hole_handles": t_bolt["hole_handles"],
            }
            if t_bolt
            else None
        ),
        "transfer_check_results": trans_ver,
    }
    manifest.promotion_status = "promoted"
    manifest.transfer_verification = verification_record
    manifest_path.write_text(
        json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return {
        "case_id": manifest.case_id,
        "part_family": manifest.part_family,
        "operation_type": manifest.operation_type,
        "promoted": True,
        "promotion_status": "promoted",
        "original_replay": orig_replay,
        "transfer_verification": verification_record,
    }


def replay_regression_vault(vault_dir: Path | str) -> dict[str, Any]:
    """Replay all recorded regression cases inside `vault_dir`."""
    vault = Path(vault_dir).expanduser().resolve()
    case_manifests = sorted(vault.glob("*/case.json")) if vault.is_dir() else []
    results = [replay_regression_case(m.parent) for m in case_manifests]
    passed_cnt = sum(1 for r in results if r["passed"])
    return {
        "vault_dir": str(vault),
        "total": len(results),
        "passed": passed_cnt,
        "failed": len(results) - passed_cnt,
        "all_passed": passed_cnt == len(results),
        "cases": results,
    }


def record_civil_correction_regression(
    vault_dir: Path | str,
    *,
    case_id: str,
    title: str,
    faulty_dxf_path: Path | str,
    drawing_type: str,
    corrected_spec: dict[str, Any],
    calc_params: dict[str, Any] | None = None,
    expected_bad_code: str | None = None,
    bug_note: str = "",
) -> dict[str, Any]:
    """Archive a user-corrected civil dimension/slope/scale error into the regression vault."""
    vault = Path(vault_dir).expanduser().resolve()
    slug = _slugify_case_id(case_id)
    case_dir = vault / slug
    case_dir.mkdir(parents=True, exist_ok=True)

    src = Path(faulty_dxf_path).expanduser().resolve(strict=True)
    dst_dxf = case_dir / "baseline.dxf"
    if src != dst_dxf:
        shutil.copy2(src, dst_dxf)
    digest = sha256_file(dst_dxf)

    manifest = RegressionCaseManifest(
        domain="civil_bridge",
        case_id=slug,
        title=title.strip() or slug,
        baseline_dxf="baseline.dxf",
        baseline_sha256=digest,
        prompt=bug_note or title,
        civil_drawing_type=drawing_type,
        civil_spec=dict(corrected_spec),
        civil_calc_params=dict(calc_params) if calc_params is not None else None,
        expected_bad_code=expected_bad_code,
        bug_note=bug_note,
    )
    manifest_path = case_dir / "case.json"
    manifest_path.write_text(
        json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return {
        "status": "recorded",
        "domain": "civil_bridge",
        "case_id": slug,
        "case_dir": str(case_dir),
        "manifest_path": str(manifest_path),
        "baseline_sha256": digest,
        "expected_bad_code": expected_bad_code,
    }


def export_acceptance_issue_to_regression_bundle(
    bundle_root_dir: Path | str,
    *,
    case_id: str,
    title: str,
    faulty_dxf_path: Path | str,
    description_zh: str = "",
    tier: Literal["light", "delivery"] = "light",
    fixed_dxf_path: Path | str | None = None,
    fixed_filename: Literal["fixed.dxf", "fixed-mm.dxf"] = "fixed.dxf",
    baseline_dxf_path: Path | str | None = None,
    authorized_handles: Sequence[str] | None = None,
    drawing_set_manifest_path: Path | str | None = None,
    comment_ledger_path: Path | str | None = None,
    prior_acceptance_report_path: Path | str | None = None,
    quality_rules_path: Path | str | None = None,
    expected_failed_checks: Sequence[str] | None = None,
    resolve_manifest_dxf: Callable[[Path], Path] | None = None,
) -> dict[str, Any]:
    """Export an audit/acceptance finding into a self-contained, reproducible acceptance regression bundle.

    Produces:
    - `inputs/` with copied DXF(s) and any companion manifest/ledger/prior-acceptance JSON
      (rewriting relative paths inside copied JSON files so the bundle is 100% portable);
    - `expected.json` recording expected `failed` check IDs on `faulty` (and `passed` on `fixed` if supplied);
    - `check-report.json` containing the actual unified acceptance output;
    - `README.md` documenting inputs, exact CLI commands, and expected results.
    """
    if fixed_filename not in {"fixed.dxf", "fixed-mm.dxf"}:
        raise ValueError("Unsupported regression fixture filename")
    root = Path(bundle_root_dir).expanduser().resolve()
    slug = _slugify_case_id(case_id)
    target = root / slug
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Regression case {slug} already exists. Use a new case ID.")
    root.mkdir(parents=True, exist_ok=True)
    # Keep partially built inputs and reports out of the discoverable case list.
    # A directory rename on this filesystem cannot replace a completed case.
    with tempfile.TemporaryDirectory(dir=root, prefix=".capture-") as work:
        staged = Path(work) / "bundle"
        result = _build_acceptance_bundle(
            staged, target, title=title, description_zh=description_zh, tier=tier,
            faulty_dxf_path=faulty_dxf_path, fixed_dxf_path=fixed_dxf_path, fixed_filename=fixed_filename,
            baseline_dxf_path=baseline_dxf_path, authorized_handles=authorized_handles,
            drawing_set_manifest_path=drawing_set_manifest_path, comment_ledger_path=comment_ledger_path,
            prior_acceptance_report_path=prior_acceptance_report_path, quality_rules_path=quality_rules_path,
            expected_failed_checks=expected_failed_checks, resolve_manifest_dxf=resolve_manifest_dxf,
        )
        try:
            staged.rename(target)
        except OSError as exc:
            if target.exists() or target.is_symlink():
                raise FileExistsError(f"Regression case {slug} already exists. Use a new case ID.") from exc
            raise
    return result


def _build_acceptance_bundle(
    bdir: Path, target: Path, *, title: str, description_zh: str, tier: str,
    faulty_dxf_path: Path | str, fixed_dxf_path: Path | str | None, fixed_filename: str,
    baseline_dxf_path: Path | str | None, authorized_handles: Sequence[str] | None,
    drawing_set_manifest_path: Path | str | None, comment_ledger_path: Path | str | None,
    prior_acceptance_report_path: Path | str | None, quality_rules_path: Path | str | None,
    expected_failed_checks: Sequence[str] | None, resolve_manifest_dxf: Callable[[Path], Path] | None,
) -> dict[str, Any]:
    slug = target.name
    inputs_dir = bdir / "inputs"
    inputs_dir.mkdir(parents=True)

    f_src = Path(faulty_dxf_path).expanduser().resolve(strict=True)
    reserved = {"baseline.dxf", fixed_filename}
    faulty_rel = "inputs/" + ("faulty.dxf" if f_src.name.casefold() in reserved else f_src.name)
    faulty_dst = bdir / faulty_rel
    shutil.copy2(f_src, faulty_dst)

    baseline_rel: str | None = None
    if baseline_dxf_path is not None:
        b_src = Path(baseline_dxf_path).expanduser().resolve(strict=True)
        baseline_rel = "inputs/baseline.dxf"
        shutil.copy2(b_src, bdir / baseline_rel)

    fixed_rel: str | None = None
    if fixed_dxf_path is not None:
        fx_src = Path(fixed_dxf_path).expanduser().resolve(strict=True)
        fixed_rel = f"inputs/{fixed_filename}"
        shutil.copy2(fx_src, bdir / fixed_rel)

    manifest_rel: str | None = None
    if drawing_set_manifest_path is not None:
        m_src = Path(drawing_set_manifest_path).expanduser().resolve(strict=True)
        m_data = json.loads(m_src.read_text(encoding="utf-8"))
        # Copy referenced drawings into `inputs/` so the drawing-set manifest is self-contained
        drawings_iter = (
            m_data.get("drawings", [])
            if isinstance(m_data.get("drawings"), list)
            else list((m_data.get("drawings") or {}).values())
        )
        for drw in drawings_iter:
            path = m_src.parent / drw["path"]
            orig_p = resolve_manifest_dxf(path) if resolve_manifest_dxf else path.resolve(strict=True)
            if orig_p.suffix.casefold() != ".dxf":
                raise ValueError("Each drawing-set input must be a DXF file")
            if orig_p == f_src:
                drw["path"] = faulty_dst.name
                drw["sha256"] = sha256_file(faulty_dst)
            else:
                mate_dst = inputs_dir / orig_p.name
                if mate_dst.exists():
                    if sha256_file(mate_dst) != sha256_file(orig_p):
                        raise ValueError(f"Conflicting drawing-set input filename: {orig_p.name}")
                else:
                    shutil.copy2(orig_p, mate_dst)
                drw["path"] = mate_dst.name
                drw["sha256"] = sha256_file(mate_dst)
        manifest_rel = "inputs/drawing-set.json"
        (bdir / manifest_rel).write_text(json.dumps(m_data, ensure_ascii=False, indent=2), encoding="utf-8")

    ledger_rel: str | None = None
    if comment_ledger_path is not None:
        l_src = Path(comment_ledger_path).expanduser().resolve(strict=True)
        ledger_rel = "inputs/comment-ledger.json"
        shutil.copy2(l_src, bdir / ledger_rel)

    quality_rel: str | None = None
    if quality_rules_path is not None:
        from cad_skill_core.inspection.drawing_quality import load_quality_rules

        quality_src = Path(quality_rules_path).expanduser().resolve(strict=True)
        _, quality_binding = load_quality_rules(quality_src)
        quality_rel = "inputs/quality-rules.json"
        data = quality_src.read_bytes()
        if hashlib.sha256(data).hexdigest() != quality_binding["sha256"]:
            raise ValueError("Quality rules changed during regression export")
        with (bdir / quality_rel).open("xb") as out:
            out.write(data)

    prior_acc_rel: str | None = None
    if prior_acceptance_report_path is not None:
        pa_src = Path(prior_acceptance_report_path).expanduser().resolve(strict=True)
        pa_data = json.loads(pa_src.read_text(encoding="utf-8"))
        # Re-point recorded paths to portable filenames inside `inputs/` while preserving recorded SHA-256s!
        if isinstance(pa_data.get("target_dxf"), dict):
            pa_data["target_dxf"]["path"] = faulty_dst.name
        if isinstance(pa_data.get("bound_artifacts"), dict):
            for role_k, info in pa_data["bound_artifacts"].items():
                if isinstance(info, dict) and "path" in info:
                    if role_k == "quality_rules" and quality_rel:
                        info["path"] = Path(quality_rel).name
                    elif role_k == "baseline_dxf" and baseline_rel:
                        info["path"] = Path(baseline_rel).name
                    else:
                        info["path"] = faulty_dst.name if role_k == "target_dxf" else Path(str(info["path"])).name
        for chk_item in pa_data.get("checks") or []:
            ev = chk_item.get("evidence")
            if isinstance(ev, dict) and isinstance(ev.get("ledger_origin"), str):
                ev["ledger_origin"] = Path(ev["ledger_origin"]).name
        if isinstance(pa_data.get("checks_by_id"), dict):
            for chk_item in pa_data["checks_by_id"].values():
                ev = chk_item.get("evidence")
                if isinstance(ev, dict) and isinstance(ev.get("ledger_origin"), str):
                    ev["ledger_origin"] = Path(ev["ledger_origin"]).name
        prior_acc_rel = "inputs/prior-acceptance-report.json"
        (bdir / prior_acc_rel).write_text(json.dumps(pa_data, ensure_ascii=False, indent=2), encoding="utf-8")

    bundle_spec = {
        "schema": "cad-acceptance-regression-bundle/v1",
        "case_id": slug,
        "title": title,
        "description_zh": description_zh,
        "tier": tier,
        "faulty_dxf": faulty_rel,
        "fixed_dxf": fixed_rel,
        "baseline_dxf": baseline_rel,
        "authorized_handles": [str(h) for h in (authorized_handles or [])],
        "authorized_handles_explicit": authorized_handles is not None,
        "drawing_set_manifest": manifest_rel,
        "comment_ledger": ledger_rel,
        "prior_acceptance_report": prior_acc_rel,
        **({"quality_rules": quality_rel, "quality_rules_sha256": quality_binding["sha256"]} if quality_rel else {}),
    }
    (bdir / "bundle.json").write_text(json.dumps(bundle_spec, ensure_ascii=False, indent=2), encoding="utf-8")

    # Execute immediately to capture deterministic check-report.json and verify expected failure
    exec_result = _execute_bundle_internal(bdir, bundle_spec)
    inferred_failed = [
        c["id"] for c in exec_result["faulty_report"]["checks"] if c["status"] == "failed"
    ]
    exp_failed = list(expected_failed_checks) if expected_failed_checks is not None else inferred_failed

    expected_payload = {
        "case_id": slug,
        "tier": tier,
        "faulty_expected_status": "failed",
        "expected_failed_checks": exp_failed,
        "fixed_expected_status": "passed" if fixed_rel else None,
    }
    (bdir / "expected.json").write_text(json.dumps(expected_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # Re-evaluate pass/fail against `expected.json`
    verified = run_acceptance_regression_bundle(bdir)
    verified["bundle_dir"] = str(target)
    (bdir / "check-report.json").write_text(json.dumps(verified, ensure_ascii=False, indent=2), encoding="utf-8")

    cli_parts = [f"python -m cad_skill_core.cli acceptance {faulty_rel} --tier {tier}"]
    if baseline_rel:
        cli_parts.append(f"--baseline {baseline_rel}")
    if authorized_handles is not None and not authorized_handles:
        cli_parts.append("--no-authorized-handles")
    for h in bundle_spec["authorized_handles"]:
        cli_parts.append(f"--authorized-handle {h}")
    if manifest_rel:
        cli_parts.append(f"--manifest {manifest_rel}")
    if ledger_rel:
        cli_parts.append(f"--ledger {ledger_rel}")
    if prior_acc_rel:
        cli_parts.append(f"--prior-acceptance {prior_acc_rel}")
    if quality_rel:
        cli_parts.append(f"--quality-rules {quality_rel}")
    cli_parts.append("--json")
    cli_cmd = " ".join(cli_parts)

    readme_lines = [
        f"# {title} (`{slug}`)",
        "",
        description_zh or "公开可复现审图与验收反例回归包。",
        "",
        "## 输入文件 (`inputs/`)",
        f"- 待检反例图纸: `{faulty_rel}`",
    ]
    if baseline_rel:
        readme_lines.append(f"- 改图前基线图纸: `{baseline_rel}`（授权修改句柄: `{bundle_spec['authorized_handles']}`）")
    if manifest_rel:
        readme_lines.append(f"- 跨图尺寸实测清单: `{manifest_rel}`")
    if ledger_rel:
        readme_lines.append(f"- 哈希绑定批注账本: `{ledger_rel}`")
    if prior_acc_rel:
        readme_lines.append(f"- 历史验收记录: `{prior_acc_rel}`")
    if quality_rel:
        readme_lines.append(f"- 项目图纸质量规则 `{quality_rel}`")
    if fixed_rel:
        readme_lines.append(f"- 修复后对照正例图纸: `{fixed_rel}`")
    readme_lines.extend(
        [
            "",
            "## 复现运行命令",
            "在当前案例目录下运行：",
            "```bash",
            cli_cmd,
            "```",
            "",
            "## 预期结果 (`expected.json`)",
            f"- 反例图纸 `{faulty_rel}` 验收结论必须为 `failed`（进程退出码 `1`），且精准命中失败项：`{exp_failed}`。",
            *(
                [f"- 修复后正例 `{fixed_rel}` 验收结论必须为 `passed`（进程退出码 `0`）。"]
                if fixed_rel
                else []
            ),
            "- 完整机器核验输出见同目录 `check-report.json`。",
            "",
        ]
    )
    (bdir / "README.md").write_text("\n".join(readme_lines), encoding="utf-8")
    return verified


def _execute_bundle_internal(bdir: Path, spec: dict[str, Any]) -> dict[str, Any]:
    from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance

    faulty_p = bdir / spec["faulty_dxf"]
    base_p = (bdir / spec["baseline_dxf"]) if spec.get("baseline_dxf") else None
    man_p = (bdir / spec["drawing_set_manifest"]) if spec.get("drawing_set_manifest") else None
    led_p = (bdir / spec["comment_ledger"]) if spec.get("comment_ledger") else None
    quality_p = None
    if "quality_rules" in spec or "quality_rules_sha256" in spec:
        quality_p = bdir / "inputs" / "quality-rules.json"
        if (spec.get("quality_rules") != "inputs/quality-rules.json" or quality_p.is_symlink()
                or not quality_p.resolve().is_relative_to(bdir.resolve())
                or sha256_file(quality_p) != spec.get("quality_rules_sha256")):
            raise ValueError("Invalid regression bundle quality rules or hash mismatch")
    # Older v1 bundles stored [] for omitted scope. New bundles distinguish
    # omission from an instruction that no existing handles may change.
    handles = spec.get("authorized_handles")
    if handles == [] and not spec.get("authorized_handles_explicit"):
        handles = None
    # The freshness checker resolves paths relative to the report's directory.
    prior = bdir / spec["prior_acceptance_report"] if spec.get("prior_acceptance_report") else None
    faulty_rep = run_unified_acceptance(
        faulty_p,
        tier=spec.get("tier", "light"),
        baseline_dxf=base_p,
        authorized_handles=handles,
        drawing_set_manifest=man_p,
        comment_ledger=led_p,
        quality_rules=quality_p,
        prior_acceptance_report=prior,
    )

    fixed_rep: dict[str, Any] | None = None
    if spec.get("fixed_dxf"):
        fixed_p = bdir / spec["fixed_dxf"]
        # If there is a drawing-set manifest pointing at faulty_dxf, build a transient manifest pointing at fixed_dxf
        fixed_man_tmp: Path | None = None
        fixed_led_obj: dict[str, Any] | None = None
        try:
            if man_p is not None:
                m_data = json.loads(man_p.read_text(encoding="utf-8"))
                drawings_iter = (
                    m_data.get("drawings", [])
                    if isinstance(m_data.get("drawings"), list)
                    else list((m_data.get("drawings") or {}).values())
                )
                for drw in drawings_iter:
                    if Path(drw["path"]).name == faulty_p.name:
                        drw["path"] = fixed_p.name
                        drw["sha256"] = sha256_file(fixed_p)
                with tempfile.NamedTemporaryFile(
                    "w", encoding="utf-8", dir=bdir / "inputs", prefix=".fixed-", suffix=".json", delete=False,
                ) as stream:
                    fixed_man_tmp = Path(stream.name)
                    json.dump(m_data, stream, ensure_ascii=False, indent=2)
            if led_p is not None and base_p is None:
                l_data = json.loads(led_p.read_text(encoding="utf-8"))
                l_data["drawing_sha256"] = sha256_file(fixed_p)
                fixed_led_obj = l_data

            fixed_rep = run_unified_acceptance(
                fixed_p,
                tier=spec.get("tier", "light"),
                baseline_dxf=base_p,
                authorized_handles=handles,
                drawing_set_manifest=fixed_man_tmp or man_p,
                comment_ledger=fixed_led_obj if fixed_led_obj is not None else led_p,
                quality_rules=quality_p,
                supersede_stale_acceptance=True,
            )
        finally:
            if fixed_man_tmp is not None:
                fixed_man_tmp.unlink(missing_ok=True)

    return {"faulty_report": faulty_rep, "fixed_report": fixed_rep}


def run_acceptance_regression_bundle(bundle_dir: Path | str) -> dict[str, Any]:
    """Replay one portable acceptance counterexample bundle and verify expected failures & fixes."""
    bdir = Path(bundle_dir).expanduser().resolve(strict=True)
    spec = json.loads((bdir / "bundle.json").read_text(encoding="utf-8"))
    expected = json.loads((bdir / "expected.json").read_text(encoding="utf-8"))
    runs = _execute_bundle_internal(bdir, spec)
    faulty_rep = runs["faulty_report"]
    fixed_rep = runs["fixed_report"]

    actual_failed_ids = [c["id"] for c in faulty_rep["checks"] if c["status"] == "failed"]
    expected_failed_ids = list(expected.get("expected_failed_checks") or [])
    faulty_caught = (
        faulty_rep["status"] == expected.get("faulty_expected_status", "failed")
        and all(cid in actual_failed_ids for cid in expected_failed_ids)
    )
    fixed_ok = True
    if expected.get("fixed_expected_status") is not None:
        fixed_ok = fixed_rep is not None and fixed_rep["status"] == expected["fixed_expected_status"]

    return {
        "schema": "cad-acceptance-regression-result/v1",
        "case_id": spec["case_id"],
        "title": spec["title"],
        "bundle_dir": str(bdir),
        "passed": bool(faulty_caught and fixed_ok),
        "faulty_caught": faulty_caught,
        "expected_failed_checks": expected_failed_ids,
        "actual_failed_checks": actual_failed_ids,
        "fixed_passed": fixed_ok if fixed_rep is not None else None,
        "faulty_acceptance": {
            "status": faulty_rep["status"],
            "tier": faulty_rep["tier"],
            "summary": faulty_rep["summary"],
            "checks": faulty_rep["checks"],
        },
        "fixed_acceptance": (
            {
                "status": fixed_rep["status"],
                "tier": fixed_rep["tier"],
                "summary": fixed_rep["summary"],
            }
            if fixed_rep is not None
            else None
        ),
    }
