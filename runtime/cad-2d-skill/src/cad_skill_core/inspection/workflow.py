"""Mandatory drawing workflow. Evidence is computed from the bytes under review.

Only the delivery tier of unified acceptance can approve a release. This
state machine runs before converters and again for imported drawing copies.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
import tempfile
from typing import Any

from ..revision.common import sha256_file
from .workflow_records import (
    _StagedRun, read_object, regular, resolve_spec_path, run_evidence, spec_candidates, staged_run,
)

__all__ = ["preflight", "review_drawing", "resolve_spec_path", "staged_run"]

_PHASES = ("source", "validate-spec", "drawing-quality", "score-drawing", "compare-reference", "decision")


class _DeliverySource:
    """A fresh read for one acceptance. Never use a caller's preview as the source of a pass."""

    def __init__(self, path: Path, digest: str):
        from ..dxf_safety import read_dxf_private

        self.path = path
        self.digest = digest
        self.drawing = read_dxf_private(path)
        if sha256_file(path) != digest:
            raise ValueError("正式验收读取期间源图发生变化")


def issue(code: str, message: str, severity: str = "error", **kwargs) -> dict[str, Any]:
    return dict(code=code, message=message, severity=severity, **kwargs)


def verdict(issues: list[dict]) -> str:
    if any(item["severity"] == "error" for item in issues):
        return "failed"
    if any(item["severity"] == "pending" for item in issues):
        return "pending_confirmation"
    return "passed"


@dataclass
class _Review:
    """Missing phases, reorderings and failed checks cannot result in approval."""
    steps: list[dict] = field(default_factory=list)
    problems: list[dict] = field(default_factory=list)

    def record(self, operation: str, found=(), *, reason: str | None = None) -> None:
        if len(self.steps) >= len(_PHASES) or _PHASES[len(self.steps)] != operation:
            raise ValueError("Invalid drawing workflow transition")
        found = list(found)
        self.problems.extend(found)
        state = verdict(self.problems if operation == "decision" else found)
        entry = {"operation": operation, "status": state,
                 "codes": list(dict.fromkeys(item["code"] for item in found))}
        if reason:
            entry["reason"] = reason
        self.steps.append(entry)

    def status(self) -> str:
        if tuple(s["operation"] for s in self.steps) != _PHASES:
            raise ValueError("Drawing review is not complete")
        return verdict(self.problems)


def preflight(spec) -> dict:
    """Use the same readiness decision for typed sources and legacy companion JSON."""
    raw = spec if isinstance(spec, dict) else spec.model_dump(mode="json")
    val = raw.get("validation", {})
    errors = []
    if not isinstance(val, dict):
        val = {}
        errors.append(issue("INVALID_VALIDATION", "规约 validation 须为对象"))
    ready = val.get("readiness", raw.get("readiness", "fit_ready"))
    if "readiness" in raw and ready != raw["readiness"]:
        errors.append(issue("READINESS_CONFLICT", "规约就绪状态互相冲突"))
    if ready != "fit_ready":
        pending = ready in ("pending_confirmation", "schematic_only")
        errors.append(issue("READINESS_" + (str(ready).upper() if isinstance(ready, str) else "INVALID"),
                            f"绘图就绪状态为 {ready}，不能正式交付", "pending" if pending else "error"))
    for key, code, label in (("missing", "SPEC_MISSING", "缺失"), ("conflicts", "SPEC_CONFLICT", "冲突")):
        values = val.get(key, [])
        if not isinstance(values, list):
            errors.append(issue("INVALID_VALIDATION", f"{key} 必须为清单"))
        else:
            errors.extend(issue(code, f"规约{label}项 {value}") for value in values)
    assumed = val.get("parameter_provenance", [])
    if not isinstance(assumed, list):
        errors.append(issue("INVALID_VALIDATION", "规约参数来源须为清单"))
        assumed = []
    if val.get("unconfirmed_mating_params") or any(
        isinstance(p, dict) and p.get("origin") == "system_assumed" and p.get("affects_mating")
        for p in assumed
    ):
        errors.append(issue("UNCONFIRMED_MATING", "关键配合参数仍需确认", "pending"))
    geo = raw.get("geometry") or {}
    params = geo.get("parameters") if isinstance(geo, dict) else None
    if params is None:
        params = {}
    if not isinstance(geo, dict) or not isinstance(params, dict):
        errors.append(issue("INVALID_GEOMETRY", "几何和参数必须为对象"))
    else:
        if type(params.get("reference_redraw", False)) is not bool:
            errors.append(issue("INVALID_REDRAW_FLAG", "整图转绘标志 reference_redraw 须为布尔值"))
        contract = params.get("sheet_contract", raw.get("sheet_contract", {}))
        if ("sheet_contract" in raw and raw["sheet_contract"] != contract):
            errors.append(issue("CONFLICTING_CONTRACT", "规约中存在不同的图面验收要求"))
        if not isinstance(contract, dict):
            errors.append(issue("INVALID_CONTRACT", "图面要求必须为对象"))
        else:
            minimum = contract.get("minimum_dimensions", 0)
            score = contract.get("minimum_score", 0)
            if (type(minimum) is not int or minimum < 0 or type(score) not in (int, float)
                    or not 0 <= score <= 100):
                errors.append(issue("INVALID_THRESHOLD", "原生尺寸下限须为非负整数，分数须在 0 到 100 之间"))
            for field in ("features", "required_measurements"):
                if not isinstance(contract.get(field, []), list):
                    errors.append(issue("INVALID_CONTRACT", f"{field} 必须为清单"))
    status = verdict(errors)
    return {"status": status, "readiness": ready, "issues": errors,
            "draft_allowed": status == "passed" or (status == "pending_confirmation" and ready == "schematic_only"),
            "delivery_allowed": status == "passed"}


def _bind(bindings: dict, role: str, path: Path) -> str:
    path = Path(path).expanduser().absolute()
    if not regular(path):
        raise ValueError(f"未找到安全的 {role} 文件")
    value = sha256_file(path)
    bindings[role] = {"path": str(path), "sha256": value}
    return value


def _external_dfm(doc, raw, quality):
    """Check actual geometry and explicit mechanical parameters, never a sidecar verdict."""
    project = raw.get("project") or {}
    geometry = raw.get("geometry") or {}
    params = geometry.get("parameters") or {}
    domain = str(project.get("discipline") or raw.get("discipline") or "").strip().lower()
    family = str(params.get("part_family") or "")
    kind = project.get("drawing_type", raw.get("drawing_type"))
    if kind == "assembly":
        return {"status": "skipped", "reason": "assembly_drawing"}, []
    if not quality.get("housing") and (
        domain not in ("", "mechanical", "机械", "机械制图") or
        not (kind == "part" or family or domain or any(key in scope for scope in (raw, params)
             for key in ("wall_thickness_mm", "wall_thickness")))
    ):
        return {"status": "not_applicable", "reason": "no_mechanical_part"}, []
    from .tolerance_and_dfm import (
        _detect_dxf_view_scale, _parse_view_scale_factor, audit_mechanical_dfm,
    )
    sheet = raw.get("sheet") or {}
    scale = _parse_view_scale_factor(sheet.get("scale")) or _detect_dxf_view_scale(doc)
    views = {}
    if len(quality.get("view_bounds", {})) > 1:
        entities = list(doc.modelspace())
        for view, indices in (geometry.get("view_entity_indices") or {}).items():
            for index in indices:
                handle = entities[index].dxf.handle
                views[handle] = (view, scale)
        contract = params.get("sheet_contract", raw.get("sheet_contract", {}))
        for view, handles in (contract.get("views") or {}).items():
            for handle in handles:
                views[str(handle).upper()] = (view, scale)
    result = audit_mechanical_dfm(
        doc, spec_dict=raw, view_scale=scale, view_by_handle=views or None,
        ignore_concentric_steps=family in {"spur-gear", "gear-section", "stepped-shaft"},
    )
    errors = [issue(item["code"], item.get("message_zh") or "零件未通过可制造性检查")
              for item in result["issues"] if item.get("severity") == "error"]
    if result["status"] not in ("passed", "warnings") and not errors:
        errors.append(issue("DFM_NOT_CONFIRMED", "外部零件可制造性尚未核准", "pending"))
    return {k: result[k] for k in ("status", "issues", "issue_count", "view_scale")}, errors


def _reference(target, raw, spec, bindings, *, original_spec=None):
    """Run the same parameter evaluator as compare-reference when a mapping is supplied."""
    from ..revision.reference import compare_reference
    from ..comparison_inputs import comparison_scope, locate_comparison
    params = (raw.get("geometry") or {}).get("parameters") or {}
    requested = params.get("reference_comparison", raw.get("reference_comparison"))
    directory, requested = locate_comparison(spec or target, requested)
    if original_spec is not None and original_spec.parent != (spec or target).parent:
        if requested is not None or locate_comparison(original_spec, None)[1] is not None:
            raise ValueError("A detached specification cannot replace a controlled task's reference inputs")
    if requested is None:
        if "run_audit" in bindings:
            prior = read_object(Path(bindings["run_audit"]["path"]))["workflow"].get("reference") or {}
            if prior.get("mapping_status", prior.get("status")) not in (None, "not_applicable"):
                raise ValueError("The reference mapping used during generation is missing")
        return {"status": "not_applicable", "reason": "no_reference_mapping"}, []
    def local(key):
        name = requested.get(key)
        if not isinstance(name, str) or not name or any(c in name for c in "\\/:") or name in (".", ".."):
            raise ValueError("Reference inputs must be local files next to the drawing specification")
        return directory / name
    sample, mapping = local("reference"), local("mapping")
    _bind(bindings, "reference_dxf", sample)
    mapping_sha = _bind(bindings, "reference_mapping", mapping)
    data = read_object(mapping)
    constraints = comparison_scope(data)
    if "run_audit" in bindings:
        previous = read_object(Path(bindings["run_audit"]["path"]))["workflow"]["bindings"]
        for role in ("reference_mapping", "reference_dxf"):
            if role in previous and previous[role]["sha256"] != bindings[role]["sha256"]:
                raise ValueError("Original reference changed")
    snapshots = None
    for label, styles in data.get("font_maps", {}).items():
        for index, (name, font) in enumerate(styles.items()):
            file = Path(font)
            if not file.is_absolute() or file.suffix.lower() not in (".ttf", ".ttc", ".otf"):
                raise ValueError("Automatic comparisons use only local fonts next to the spec")
            if file.parent != directory:
                # MCP copied the approved siblings. Never reopen a font at
                # the absolute path recorded on the user's source machine.
                if snapshots is None:
                    from .workflow_records import verified_source_files
                    snapshots = verified_source_files(directory)
                    if snapshots.get(mapping.name) != mapping_sha:
                        raise ValueError("Unverified reference mapping")
                file = directory / file.name
                if file.name not in snapshots:
                    raise ValueError("Unexpected reference font")
                styles[name] = str(file)
            value = _bind(bindings, f"reference_font_{label}_{index}", file)
            if snapshots is not None and snapshots.get(file.name) != value:
                raise ValueError("Changed reference font")
    with tempfile.TemporaryDirectory(prefix="ref-") as temp:
        expected = mapping_sha
        if snapshots is not None:
            import json
            if sha256_file(mapping) != mapping_sha:
                raise ValueError("Changed reference mapping")
            mapping = Path(temp) / "local-map.json"
            mapping.write_text(json.dumps(data, allow_nan=False), encoding="utf-8")
            expected = sha256_file(mapping)
        report = compare_reference(target, sample, mapping, Path(temp)/"result",
                                   expected_mapping_sha256=expected)
    status = report["status"]
    output = {"status":status, "parameters":[{"id": p["id"], "status":p["status"]}
                                             for p in report["parameters"]],
              "visual_review":report["visual_review"], "comparison": constraints}
    problems = []
    if any(p["status"] == "needs_update" for p in report["parameters"]):
        problems.append(issue("REFERENCE_MISMATCH", "样图指定参数超出原公差"))
    if status in ("needs_authorization", "needs_visual_review"):
        problems.append(issue("REFERENCE_UNCONFIRMED", "样图尚需核准", "pending"))
    if report.get("visual_review") == "required":
        ok = False
        if "approval" in requested:
            record = local("approval")
            _bind(bindings, "reference_approval", record)
            approved = read_object(record)
            ok = (approved.get("status") == "approved" and bool(str(approved.get("reviewer") or "").strip())
                  and approved.get("current_sha256") == report["current"]["sha256"]
                  and approved.get("reference_sha256") == report["reference"]["sha256"]
                  and approved.get("mapping_sha256") == mapping_sha)
        if not ok:
            problems.append(issue("REFERENCE_VISUAL_REVIEW", "须按本次图纸和样图摘要确认视觉复核", "pending"))
        else:
            output["visual_review"] = "approved"
            if status == "needs_visual_review":
                output["status"] = "checked"
                problems = [p for p in problems if p["code"] != "REFERENCE_UNCONFIRMED"]
    return output, problems


def _discipline_review(target, doc, raw, quality, *, generated=False, presentation=None):
    from .engineering_style import inspect_engineering_style
    from .discipline_review import review_disciplines
    style = inspect_engineering_style(doc, generated=generated, presentation=presentation)
    quality["engineering_style"] = style
    quality["issues"].extend(style["issues"])
    try:
        summaries, problems = review_disciplines(target, doc, raw)
        if summaries:
            quality["disciplines"] = summaries
        quality["issues"].extend(problems)
    except Exception as exc:
        quality["issues"].append(issue("DISCIPLINE_REVIEW_INCOMPLETE",
                                      f"专业检查无法完成 ({type(exc).__name__})", "pending"))


@lru_cache(maxsize=16)
def _light_inspection(path: Path, digest: str):
    """Keep small, content-keyed summaries only. Never cache release decisions."""
    from ..dxf_safety import read_dxf_readonly_cached
    from .sheet_review import inspect_sheet
    from .rubric_scorer import _score_dxf
    if sha256_file(path) != digest:
        raise ValueError("输入在审查前发生变化")
    doc = read_dxf_readonly_cached(path, _expected_sha256=digest)
    summary = inspect_sheet(doc, {}, formal=False, name=path.name, controlled=False)
    _discipline_review(path, doc, {}, summary)
    rating = _score_dxf(path, draft_document=doc)
    if sha256_file(path) != digest:
        raise ValueError("输入在审查期间发生变化")
    return summary, (rating.grade, rating.total_score, rating.max_score, rating.entity_count)


def review_drawing(target_dxf: Path, *, spec_path: Path | None = None, baseline: Path | None = None,
                   dimension_baseline: Path | None = None, frame: Path | None = None,
                   formal: bool = True, document=None, audit=None, presentation=None) -> dict:
    from ..dxf_safety import read_dxf_private
    from .rubric_scorer import _score_dxf, score_dxf_drawing
    from .sheet_review import inspect_sheet

    state = _Review()
    target = Path(target_dxf).expanduser().resolve(strict=True)
    bindings = {}
    digest = _bind(bindings, "target_dxf", target)
    staged = isinstance(audit, _StagedRun)
    origin, proofs = "external", {}
    spec = resolve_spec_path(target, spec_path)
    raw, source_issues = {}, []
    redraw_scopes = []
    comparisons = []
    try:
        spec_digest = _bind(bindings, "drawing_spec", spec) if spec else None
        for role, source in (("baseline_dxf", baseline), ("dimension_baseline", dimension_baseline),
                             ("sheet_frame", frame)):
            if source is not None:
                _bind(bindings, role, source)
        origin, proofs = run_evidence(target, digest, spec_digest, audit)
        if origin == "external" and formal:
            from .drawing_log import reimport_restriction
            reason = reimport_restriction(digest, spec_digest, redraw_scopes=redraw_scopes,
                                          comparisons=comparisons)
            if reason:
                source_issues.append(issue(reason, "重新导入的工作副本未附原规约或原检查仍未通过，请核实源任务后重新出图",
                                           "pending"))
        if "invalid_run" in proofs:
            source_issues.append(issue("SOURCE_BASELINE_CHANGED",
                                       "关联任务的原图、规约快照或调用审计已变化，须从受控输入重新验收",
                                       "error" if formal else "pending"))
        for role, path in proofs.items():
            if role != "drawing_spec":
                _bind(bindings, role, path)
        if spec:
            raw = read_object(spec)
            if raw.get("schema_version") == "1.0" and "project" in raw:
                from ..schema.models import DrawingSpec
                DrawingSpec.model_validate(raw)
            # Repair staging contains an expanded, layout-adjusted specification.
            # Its engineering payload is checked by run_task and repair. Never
            # let that scratch file supplant the pinned user input.
            for candidate in ([] if staged else spec_candidates(target)):
                if candidate != spec and candidate.is_file() and read_object(candidate) != raw:
                    source_issues.append(issue("AMBIGUOUS_SPEC", "发现不同内容的同名规约，须先核定原始输入"))
        if formal and "run_audit" in proofs:
            dfm = read_object(proofs["run_audit"]).get("dfm_audit") or {}
            exempt = (dfm.get("status") == "skipped" and dfm.get("reason") == "assembly_drawing"
                      and raw.get("project", {}).get("drawing_type") == "assembly")
            if dfm.get("status") not in {"passed", "warnings"} and not exempt:
                source_issues.append(issue("DFM_NOT_CONFIRMED", "关联的可制造性检查未通过",
                                           "pending" if dfm.get("status") == "pending_confirmation" else "error"))
    except (KeyError, TypeError, OSError, ValueError, RuntimeError, RecursionError) as exc:
        source_issues.append(issue("SOURCE_NOT_VERIFIED", f"规约或来源文件校验失败 ({type(exc).__name__})"))
    state.record("source", source_issues, reason=origin)
    check = preflight(raw)
    state.record("validate-spec", check["issues"], reason=str(check["readiness"]) if spec else "external_without_spec")
    cached = None
    if (presentation is None and not formal and not staged and not source_issues and not spec and not baseline and not dimension_baseline
            and not (target.parent / "reconstruction.json").exists()
            and not frame and target.parent.name != "output" and target.stat().st_size >= 262144
            and not any(target.parent.glob("audit*.json")) and not (target.parent/"reference-map.json").exists()):
        try:
            quality, cached = deepcopy(_light_inspection(target, digest))
        except Exception:
            # A transient parse failure is retried below, never remembered as a pass.
            cached = None
    if cached is None:
        if formal:
            if not isinstance(document, _DeliverySource):
                document = _DeliverySource(target, digest)
            if document.path != target or document.digest != digest:
                raise ValueError("正式复核与本次源图不一致")
            doc = document.drawing
        else:
            doc = document if document is not None else read_dxf_private(target)
        quality = inspect_sheet(doc, raw, formal=formal, name=target.name,
                                controlled=origin == "controlled_pipeline")
        _discipline_review(target, doc, raw, quality, generated=origin == "controlled_pipeline",
                           presentation=presentation)
        if formal and origin == "external":
            # A detached construction line with no design context can be
            # converted, but does not establish a complete drawing by itself.
            model = doc.modelspace()
            if (len(model) == 1 and model[0].dxftype() in {"LINE", "POINT", "ARC"}
                    and not baseline and not dimension_baseline and not frame
                    and not any(raw.get(k) for k in ("project", "geometry", "sheet_contract",
                                                     "reference_comparison", "discipline"))
                    and not ((spec or target).parent / "reference-map.json").exists()
                    and not any(len(layout) for layout in doc.layouts if not layout.is_modelspace)):
                quality["issues"].append(issue("EXTERNAL_SCOPE_UNCONFIRMED",
                    "外部图只有孤立图元，缺少能核实完整性的规约、图框或尺寸基准", "pending"))
            try:
                quality["dfm"], errors = _external_dfm(doc, raw, quality)
                quality["issues"].extend(errors)
            except Exception as exc:
                quality["issues"].append(issue("DFM_NOT_CONFIRMED",
                                               f"外部零件可制造性无法核实 ({type(exc).__name__})", "pending"))
    state.record("drawing-quality", quality["issues"])

    score = {}
    problems = []
    try:
        if cached is None:
            record = proofs.get("run_audit") if origin == "controlled_pipeline" else None
            if formal:
                rating = score_dxf_drawing(target, audit_json_path=record)
            else:
                rating = _score_dxf(target, draft_document=doc, audit_json_path=record)
            cached = rating.grade, rating.total_score, rating.max_score, rating.entity_count
        score = dict(zip(("grade","total","maximum","entities"), cached))
        if score["maximum"] <= 0 or not (0 <= score["total"] <= score["maximum"]):
            problems.append(issue("INVALID_SCORE", "评分结果无效"))
        parameters = (raw.get("geometry") or {}).get("parameters") or {}
        contract = parameters.get("sheet_contract",raw.get("sheet_contract",{}))
        minimum = contract.get("minimum_score")
        if minimum is not None or quality.get("housing"):
            if minimum is not None and (type(minimum) not in (float,int) or not 0 <= minimum <= 100):
                problems.append(issue("INVALID_THRESHOLD", "评分门槛无效"))
            elif score["total"] < max(70 if quality.get("housing") else 0, minimum or 0):
                problems.append(issue("SCORE_BELOW_REQUIREMENT", "图纸评分未达到验收下限"))
    except Exception as exc:
        problems.append(issue("SCORING_INCOMPLETE", f"无法完成图纸评分 ({type(exc).__name__})", "pending"))
    state.record("score-drawing", problems)
    try:
        reference, problems = _reference(target, raw, spec, bindings, original_spec=proofs.get("drawing_spec"))
        if comparisons:
            from ._delivery_requirements import _retains
            if any(not _retains(old, reference.get("comparison", {})) for old in comparisons):
                raise ValueError("Original reference criteria missing")
    except Exception as exc:
        reference = {"status": "failed"}
        problems = [issue("REFERENCE_INCOMPLETE", f"指定参考图或对照表不可验证 ({type(exc).__name__})")]
    try:
        from ..redraw_evidence import check_reconstruction, source_directory
        from ..schema.models import DrawingSpec

        directory = source_directory(proofs.get("drawing_spec", spec)) if spec else target.parent
        params = (raw.get("geometry") or {}).get("parameters") or {}
        checklist = directory / "reconstruction.json"
        if params.get("reference_redraw") or checklist.exists() or checklist.is_symlink() or redraw_scopes:
            from ._delivery_requirements import _retains
            redraw = check_reconstruction(directory, DrawingSpec.model_validate(raw), doc)
            if any(not _retains(previous, redraw.scope) for previous in redraw_scopes):
                redraw.errors.append("重导入图纸必须保留原件、页码、视图、剖视标记及原生尺寸下限")
            bindings.update(redraw.bindings)
            reference["mapping_status"] = reference["status"]
            reference["reconstruction"] = redraw.public()
            problems.extend(issue("REFERENCE_INCOMPLETE", msg) for msg in redraw.errors)
            reference["status"] = verdict(problems)
    except Exception as exc:
        reference["status"] = "failed"
        problems.append(issue("REFERENCE_INCOMPLETE", f"整图重建证据无法核实 ({type(exc).__name__})"))
    state.record("compare-reference", problems, reason=reference["status"])
    changed = []
    for role, binding in bindings.items():
        path = Path(binding["path"])
        try:
            if not regular(path) or sha256_file(path) != binding["sha256"]:
                changed.append(role)
        except OSError:
            changed.append(role)
    state.record("decision", [issue("REVIEW_INPUT_CHANGED", f"复核期间文件变化 {key}") for key in changed])
    result = state.status()
    if staged:
        bindings = {key: {"path": key, "sha256": one["sha256"]} for key, one in bindings.items()}
    return {
        "schema": "cad-drawing-workflow/v1", "status": result,
        "origin": origin, "readiness": check["readiness"] if spec else "external",
        "delivery_allowed": formal and result == "passed", "approval_scope": "preflight_only",
        "steps": state.steps, "issues": state.problems, "bindings": bindings, "score": score,
        "reference": reference, "inspection": {k: v for k, v in quality.items() if k != "issues"},
    }
