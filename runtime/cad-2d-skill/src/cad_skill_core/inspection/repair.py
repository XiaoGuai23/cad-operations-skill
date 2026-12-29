"""Bounded generation, inspection, preview, and safe repair orchestration."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

import ezdxf
from fontTools.ttLib import TTFont

from cad_skill_core.fonts.models import ResolvedFont, ResolvedFontRun
from cad_skill_core.geometry.dxf_writer import save_dxf_deterministic, write_dxf
from cad_skill_core.layout.annotations import apply_annotations
from cad_skill_core.layout.models import (
    AnnotationLayout,
    Bounds,
    LayoutOverflowError,
    LayoutPlan,
)
from cad_skill_core.layout.plan import next_smaller_standard_scale, plan_layout
from cad_skill_core.rendering.preview import PreviewError, PreviewResult, render_preview
from cad_skill_core.schema.models import DrawingSpec
from cad_skill_core.standards.profile import DrawingStandard

from .checks import inspect_drawing
from .models import (
    AuditIssue,
    AuditReport,
    GenerationContext,
    RepairAction,
    RepairResult,
)


_DRAWING_CALLS: ContextVar[list[dict[str, str]] | None] = ContextVar("drawing_calls", default=None)


@contextmanager
def capture_drawing_calls():
    """One deterministic log per run, including failed iterations and nested calls."""
    from .drawing_log import IN_TASK
    task = IN_TASK.set(True)
    token = _DRAWING_CALLS.set([])
    try:
        yield
    finally:
        _DRAWING_CALLS.reset(token)
        IN_TASK.reset(task)


def drawing_calls() -> list[dict[str, str]]:
    return [entry.copy() for entry in _DRAWING_CALLS.get() or ()]


def traced_call(name, operation, /, *args, **kwargs):
    calls = _DRAWING_CALLS.get()
    if calls is None:
        return operation(*args, **kwargs)
    entry = {"operation": name, "outcome": "raised"}
    calls.append(entry)
    result = operation(*args, **kwargs)
    # A call returning normally does not imply a passing engineering review.
    entry["outcome"] = "returned"
    status = result.get("status") if isinstance(result, dict) else getattr(result, "status", None)
    if isinstance(status, str):
        entry["status"] = status
    elif isinstance(result, AuditReport):
        entry["status"] = "passed" if result.passed else "failed"
    return result


_PRIORITY = {
    "REASSIGN_LAYER": 0,
    "SELECT_VERIFIED_FALLBACK_FONT": 1,
    "SHIFT_TEXT": 2,
    "INCREASE_DIMENSION_OFFSET": 3,
    "INCREASE_VIEW_GAP": 4,
}


class EngineeringPayloadMutationError(RuntimeError):
    """Raised immediately if any repair changes engineering intent."""


class UnsafeRepairError(ValueError):
    """Raised when an approved class lacks enough verified repair evidence."""


@dataclass(slots=True)
class _RepairState:
    standard: DrawingStandard
    fonts: dict[str, ResolvedFont]
    text_shifts: dict[str, float | tuple[float, float]]
    layer_overrides: dict[str, str]
    dimension_adjustments: dict[str, dict[str, float]] = field(default_factory=dict)


def plan_repairs(report: AuditReport) -> tuple[RepairAction, ...]:
    """Map only unambiguous, explicitly approved audit codes to repairs."""

    actions = tuple(
        action
        for issue in report.issues
        if issue.repairable
        if (action := _planned_action(issue)) is not None
    )
    return tuple(
        sorted(actions, key=lambda action: (_PRIORITY[action.code], action.target))
    )


def run_repair_loop(
    context: GenerationContext,
    max_iterations: int = 3,
) -> RepairResult:
    """Generate, audit, preview, and apply at most three safe repair rounds."""

    if not isinstance(max_iterations, int) or max_iterations < 1:
        raise ValueError("max_iterations must be a positive integer")
    limit = min(max_iterations, 3)
    working_spec = context.spec.model_copy(deep=True)
    immutable = _engineering_payload(working_spec)
    state = _RepairState(
        context.standard.model_copy(deep=True),
        deepcopy(dict(context.fonts)),
        {},
        {},
    )
    iterations_root = context.task_work_dir / "iterations"
    iterations_root.mkdir(parents=True, exist_ok=True)
    last_result: RepairResult | None = None
    last_existing_dxf: Path | None = None

    for number in range(1, limit + 1):
        staging, final = _start_iteration(iterations_root, number)
        source_dxf = staging / "source.dxf"
        drawing_dxf = staging / "drawing.dxf"
        preview: PreviewResult | None = None
        plan: LayoutPlan | None = None
        try:
            _write_spec_snapshot(working_spec, staging / "drawing-spec.json")
            traced_call("write_dxf", write_dxf, working_spec, state.standard, state.fonts, source_dxf)
            document = ezdxf.readfile(source_dxf)
            plan = _apply_plan_state(
                traced_call("plan_layout", plan_layout, working_spec, state.standard),
                state.text_shifts,
                state.dimension_adjustments,
            )
            finalized = traced_call("apply_annotations", apply_annotations,
                document,
                plan,
                working_spec,
                state.standard,
                state.fonts,
            )
            _apply_layer_overrides(document, finalized, state.layer_overrides)
            traced_call("save_dxf_deterministic", save_dxf_deterministic, document, drawing_dxf)
            _require_validated_dxf(drawing_dxf)
            report = traced_call("inspect_drawing", inspect_drawing,
                working_spec,
                drawing_dxf,
                finalized,
                state.standard,
                state.fonts,
            )
            try:
                preview = traced_call("render_preview", render_preview,
                    drawing_dxf,
                    staging / "drawing.svg",
                    staging / "drawing.png",
                    fonts=state.fonts,
                )
            except PreviewError as error:
                report = AuditReport(
                    (
                        *report.issues,
                        AuditIssue(
                            "PREVIEW_RENDER_FAILED",
                            "error",
                            "font",
                            f"preview rendering failed for {drawing_dxf}: {error}",
                            (),
                            False,
                        ),
                    )
                )
            else:
                report = _resolve_render_verification(report, preview)
            _write_audit(report, staging / "audit.json")
            _write_manifest(
                staging / "iteration.json",
                number,
                "audit-clean",
                "drawing.dxf",
                "passed" if report.passed else "failed",
            )
            _publish_iteration(staging, final)
        except EngineeringPayloadMutationError:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        except LayoutOverflowError as error:
            next_sc = (
                next_smaller_standard_scale(
                    working_spec.sheet.scale, suggested=error.suggested_scale
                )
                if number < limit
                and error.reason
                not in {"scale-not-representable", "fixed-content-overflow"}
                else None
            )
            validated_name = _quarantine_or_validate(staging / "drawing.dxf")
            if validated_name is None:
                validated_name = _quarantine_or_validate(staging / "source.dxf")
            if next_sc is not None:
                report = AuditReport(
                    (
                        AuditIssue(
                            "LAYOUT_SCALE_OVERFLOW",
                            "error",
                            "layout",
                            f"iteration {number:02d} overflowed at scale "
                            f"{working_spec.sheet.scale} ({error.reason}); "
                            f"stepping down to {next_sc}",
                            (),
                            True,
                        ),
                    )
                )
                _write_audit(report, staging / "audit.json")
                if not (staging / "drawing-spec.json").exists():
                    _write_spec_snapshot(working_spec, staging / "drawing-spec.json")
                _write_manifest(
                    staging / "iteration.json",
                    number,
                    "audit-clean" if validated_name else "not-validated",
                    validated_name,
                    "failed",
                )
                _publish_iteration(staging, final)
                if validated_name:
                    last_existing_dxf = final / validated_name
                working_spec.sheet.scale = next_sc
                _assert_engineering_payload(working_spec, immutable)
                state.text_shifts.clear()
                state.dimension_adjustments.clear()
                continue
            report = AuditReport(
                (
                    AuditIssue(
                        "REPAIR_ITERATION_FAILED",
                        "error",
                        "structure",
                        f"iteration {number:02d} failed in {staging}: "
                        f"{type(error).__name__}: {error}",
                        (),
                        False,
                    ),
                )
            )
            _write_audit(report, staging / "audit.json")
            if not (staging / "drawing-spec.json").exists():
                _write_spec_snapshot(working_spec, staging / "drawing-spec.json")
            _write_manifest(
                staging / "iteration.json",
                number,
                "audit-clean" if validated_name else "not-validated",
                validated_name,
                "failed",
            )
            _publish_iteration(staging, final)
            current_validated = final / validated_name if validated_name else None
            last_dxf = current_validated or last_existing_dxf
            return RepairResult(
                "failed",
                working_spec.model_copy(deep=True),
                number,
                last_dxf,
                report,
            )
        except Exception as error:
            validated_name = _quarantine_or_validate(staging / "drawing.dxf")
            if validated_name is None:
                validated_name = _quarantine_or_validate(staging / "source.dxf")
            report = AuditReport(
                (
                    AuditIssue(
                        "REPAIR_ITERATION_FAILED",
                        "error",
                        "structure",
                        f"iteration {number:02d} failed in {staging}: "
                        f"{type(error).__name__}: {error}",
                        (),
                        False,
                    ),
                )
            )
            _write_audit(report, staging / "audit.json")
            if not (staging / "drawing-spec.json").exists():
                _write_spec_snapshot(working_spec, staging / "drawing-spec.json")
            _write_manifest(
                staging / "iteration.json",
                number,
                "audit-clean" if validated_name else "not-validated",
                validated_name,
                "failed",
            )
            _publish_iteration(staging, final)
            current_validated = final / validated_name if validated_name else None
            last_dxf = current_validated or last_existing_dxf
            return RepairResult(
                "failed",
                working_spec.model_copy(deep=True),
                number,
                last_dxf,
                report,
            )

        preview = _relocate_preview(preview, staging, final)
        last_existing_dxf = final / "drawing.dxf"
        last_result = RepairResult(
            "passed" if report.passed else "failed",
            working_spec.model_copy(deep=True),
            number,
            last_existing_dxf,
            report,
            plan=finalized,
            verified_roles=(preview.verified_roles if preview is not None else ()),
            evidence=(preview.evidence if preview is not None else ()),
        )
        _assert_engineering_payload(working_spec, immutable)
        if report.passed:
            return last_result
        if any(not issue.repairable for issue in report.issues if issue.severity != "info"):
            return last_result
        actions = plan_repairs(report)
        if not actions or number == limit:
            return last_result
        assert plan is not None
        finalized_document = ezdxf.readfile(final / "drawing.dxf")
        for action in actions:
            try:
                try:
                    traced_call("repair:" + action.code, _apply_action,
                        working_spec,
                        state,
                        action,
                        finalized,
                        finalized_document,
                    )
                finally:
                    _assert_engineering_payload(working_spec, immutable)
            except UnsafeRepairError:
                return last_result

    assert last_result is not None
    return last_result


def _engineering_payload(spec: DrawingSpec) -> dict[str, object]:
    # Scale may be reduced to fit the sheet. A layout repair must not change the
    # engineering requirements, including ownership, tolerances or readiness.
    return {
        "project": spec.project.model_dump(mode="json"),
        "standard": spec.standard.model_dump(mode="json"),
        "sheet": spec.sheet.model_dump(mode="json", exclude={"scale"}),
        "views": list(spec.requirements.views),
        "annotations": [item.model_dump(mode="json") for item in spec.annotations],
        "surface_finishes": [item.model_dump(mode="json") for item in spec.surface_finishes],
        "datums": [item.model_dump(mode="json") for item in spec.datums],
        "gdt_frames": [item.model_dump(mode="json") for item in spec.gdt_frames],
        "validation": spec.validation.model_dump(mode="json"),
        "geometry": spec.geometry.model_dump(mode="json"),
        "dimensions": [item.model_dump(mode="json") for item in spec.dimensions],
        "material": (
            spec.requirements.material.model_dump(mode="json")
            if spec.requirements.material is not None
            else None
        ),
        "technical_requirements": [
            item.model_dump(mode="json")
            for item in spec.requirements.technical_notes
        ],
        "parts_list": [item.model_dump(mode="json") for item in spec.parts_list],
        "provenance": [item.model_dump(mode="json") for item in spec.provenance],
    }


def _assert_engineering_payload(
    spec: DrawingSpec,
    expected: dict[str, object],
) -> None:
    actual = _engineering_payload(spec)
    changed = tuple(key for key in expected if actual[key] != expected[key])
    if changed:
        raise EngineeringPayloadMutationError(
            f"repair changed immutable engineering payload: {', '.join(changed)}"
        )


def _start_iteration(root: Path, number: int) -> tuple[Path, Path]:
    final = root / f"{number:02d}"
    if final.exists():
        raise FileExistsError(f"iteration directory already exists: {final}")
    staging = Path(tempfile.mkdtemp(prefix=f".{number:02d}-", dir=root))
    return staging, final


def _publish_iteration(staging: Path, final: Path) -> None:
    os.replace(staging, final)


def _write_spec_snapshot(spec: DrawingSpec, path: Path) -> None:
    value = spec.model_dump(mode="json")
    path.write_text(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _write_audit(report: AuditReport, path: Path) -> None:
    value = {
        "status": "passed" if report.passed else "failed",
        "issues": [asdict(issue) for issue in report.issues],
    }
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _write_manifest(
    path: Path,
    iteration: int,
    validation: str,
    validated_dxf: str | None,
    status: str,
) -> None:
    value = {
        "dxf_validation": validation,
        "iteration": iteration,
        "status": status,
        "validated_dxf": validated_dxf,
    }
    path.write_text(
        json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _require_validated_dxf(path: Path) -> None:
    try:
        if not path.is_file() or path.stat().st_size == 0:
            raise ValueError("file is missing or empty")
        document = ezdxf.readfile(path)
        if document.audit().has_errors:
            raise ValueError("ezdxf audit reported errors")
    except Exception as error:
        raise ValueError(f"DXF is not reopen/audit-clean: {path}: {error}") from error


def _quarantine_or_validate(path: Path) -> str | None:
    if not path.exists():
        return None
    try:
        _require_validated_dxf(path)
    except ValueError:
        failed = path.with_name(path.name + ".failed")
        os.replace(path, failed)
        return None
    return path.name


def _relocate_preview(
    preview: PreviewResult | None,
    staging: Path,
    final: Path,
) -> PreviewResult | None:
    if preview is None:
        return None
    return replace(
        preview,
        svg_path=final / preview.svg_path.relative_to(staging),
        png_path=final / preview.png_path.relative_to(staging),
    )


def _resolve_render_verification(
    report: AuditReport,
    preview: PreviewResult,
) -> AuditReport:
    retained: list[AuditIssue] = []
    resolved: set[str] = set()
    verified = set(preview.verified_roles)
    for issue in report.issues:
        if issue.code != "FONT_RENDER_VERIFICATION_REQUIRED":
            retained.append(issue)
            continue
        match = re.search(r"verification:\s*(.+)$", issue.message)
        roles = set(part.strip() for part in match.group(1).split(",")) if match else set()
        if roles and roles <= verified:
            resolved.update(roles)
        else:
            retained.append(issue)
    if resolved:
        retained.append(
            AuditIssue(
                "FONT_RENDER_VERIFIED",
                "info",
                "font",
                "preview verified mapped roles without replacement markers or backend warnings: "
                + ", ".join(sorted(resolved)),
                (),
                False,
            )
        )
    return AuditReport(tuple(retained))


def _apply_plan_state(
    plan: LayoutPlan,
    text_shifts: dict[str, float | tuple[float, float]],
    dimension_adjustments: dict[str, dict[str, float]] | None = None,
) -> LayoutPlan:
    dim_adjs = dimension_adjustments or {}
    annotations = tuple(
        _shift_annotation(
            _apply_dimension_adjustment(
                annotation, plan, dim_adjs.get(annotation.annotation_id)
            ),
            text_shifts.get(annotation.annotation_id, 0.0),
        )
        for annotation in plan.annotations
    )
    return replace(plan, annotations=annotations)


def _apply_dimension_adjustment(
    annotation: AnnotationLayout,
    plan: LayoutPlan,
    adj: dict[str, float] | None,
) -> AnnotationLayout:
    if adj is None or annotation.kind != "dimension":
        return annotation
    views_by_name = {v.name: v for v in plan.views}
    vb = views_by_name[annotation.owner_view].bounds if annotation.owner_view in views_by_name else None
    delta = float(adj.get("track_offset", 8.5))
    flip = float(adj.get("flip_side", 0.0)) > 0.5

    if annotation.dim_kind == "aligned" and len(annotation.points) >= 2:
        x0, y_ref = float(annotation.points[0][0]), float(annotation.points[0][1])
        x1, y_dim = float(annotation.points[1][0]), float(annotation.points[1][1])
        opp_y = float(annotation.radius) if annotation.radius is not None else None
        new_opp_y = opp_y
        if flip and vb is not None:
            if y_dim <= vb.center[1]:
                new_y_ref = opp_y if opp_y is not None else vb.max_y
                new_y_dim = vb.max_y + delta
            else:
                new_y_ref = opp_y if opp_y is not None else vb.min_y
                new_y_dim = vb.min_y - delta
            if opp_y is not None:
                new_opp_y = y_ref
        else:
            new_y_ref = y_ref
            new_y_dim = (
                (y_dim + delta)
                if (vb is not None and y_dim > vb.center[1])
                else (y_dim - delta)
            )
            if new_y_dim - 4.0 < plan.printable_bounds.min_y and vb is not None:
                new_y_ref = opp_y if opp_y is not None else vb.max_y
                new_y_dim = vb.max_y + delta
                if opp_y is not None:
                    new_opp_y = y_ref
            elif new_y_dim + 4.5 > plan.printable_bounds.max_y and vb is not None:
                new_y_ref = opp_y if opp_y is not None else vb.min_y
                new_y_dim = vb.min_y - delta
                if opp_y is not None:
                    new_opp_y = y_ref
        bx0, bx1 = (min(x0, x1), max(x0, x1)) if abs(x1 - x0) > 1e-6 else (x0 - 0.5, x0 + 0.5)
        by0, by1 = min(new_y_ref, new_y_dim - 2.0), max(new_y_ref, new_y_dim + 4.5)
        return replace(
            annotation,
            bounds=Bounds(bx0, by0, bx1, by1),
            points=((x0, new_y_ref), (x1, new_y_dim)),
            radius=new_opp_y,
        )

    if annotation.dim_kind == "vertical" and len(annotation.points) >= 2:
        x_edge, y0 = float(annotation.points[0][0]), float(annotation.points[0][1])
        x_line, y1 = float(annotation.points[1][0]), float(annotation.points[1][1])
        opp_x = float(annotation.radius) if annotation.radius is not None else None
        new_opp_x = opp_x
        if flip and vb is not None:
            if x_line >= vb.center[0]:
                new_x_edge = opp_x if opp_x is not None else vb.min_x
                new_x_line = vb.min_x - delta
            else:
                new_x_edge = opp_x if opp_x is not None else vb.max_x
                new_x_line = vb.max_x + delta
            if opp_x is not None:
                new_opp_x = x_edge
        else:
            new_x_edge = x_edge
            new_x_line = (
                (x_line - delta)
                if (x_line < vb.center[0] if vb is not None else False)
                else (x_line + delta)
            )
            if new_x_line + 4.5 > plan.printable_bounds.max_x and vb is not None:
                new_x_edge = opp_x if opp_x is not None else vb.min_x
                new_x_line = vb.min_x - delta
                if opp_x is not None:
                    new_opp_x = x_edge
            elif new_x_line - 3.5 < plan.printable_bounds.min_x and vb is not None:
                new_x_edge = opp_x if opp_x is not None else vb.max_x
                new_x_line = vb.max_x + delta
                if opp_x is not None:
                    new_opp_x = x_edge
        by0, by1 = (min(y0, y1), max(y0, y1)) if abs(y1 - y0) > 1e-6 else (y0 - 0.5, y0 + 0.5)
        bx0, bx1 = min(new_x_edge, new_x_line - 3.5), max(new_x_edge, new_x_line + 4.5)
        return replace(
            annotation,
            bounds=Bounds(bx0, by0, bx1, by1),
            points=((new_x_edge, y0), (new_x_line, y1)),
            radius=new_opp_x,
        )

    if annotation.dim_kind in {"diameter", "radius"} and len(annotation.points) >= 2:
        cx, cy = float(annotation.points[0][0]), float(annotation.points[0][1])
        cur_ang = float(annotation.points[1][0])
        cur_ext = float(annotation.points[1][1]) if len(annotation.points[1]) > 1 else 0.0
        r_s = float(annotation.radius or 8.0)
        min_outside = (0.5 * max(vb.width, vb.height) - r_s + 10.5) if vb is not None else 10.5
        new_ext = max(cur_ext + float(adj.get("extra_dist_add", 8.5)), max(10.0, min_outside))
        new_ang = (cur_ang + float(adj.get("angle_delta", 0.0))) % 360.0
        return replace(
            annotation,
            points=((cx, cy), (round(new_ang, 3), round(new_ext, 3))),
        )

    if annotation.dim_kind == "true_aligned" and annotation.radius is not None:
        sign = -1.0 if annotation.radius < 0 else 1.0
        new_r = sign * (abs(float(annotation.radius)) + delta)
        if flip:
            new_r = -new_r
        return replace(annotation, radius=new_r)

    return annotation


def _step_dimension_adjustment(
    annotation: AnnotationLayout,
    current_adjustments: dict[str, dict[str, float]],
    increment_mm: float = 1.0,
) -> dict[str, float]:
    prev = current_adjustments.get(annotation.annotation_id, {})
    steps = float(prev.get("steps", 0.0)) + 1.0
    step_track = max(8.5, increment_mm * 8.5)
    return {
        "steps": steps,
        "track_offset": float(prev.get("track_offset", 0.0)) + step_track,
        "extra_dist_add": float(prev.get("extra_dist_add", 0.0)) + step_track,
        "angle_delta": (35.0 * steps) % 360.0,
        "flip_side": 1.0 if steps >= 2.0 else 0.0,
    }


def _coerce_shift(shift: float | tuple[float, float]) -> tuple[float, float]:
    if isinstance(shift, tuple):
        return float(shift[0]), float(shift[1])
    val = float(shift)
    return val, val


def _shift_annotation(
    annotation: AnnotationLayout, shift: float | tuple[float, float]
) -> AnnotationLayout:
    dx, dy = _coerce_shift(shift)
    if (dx == 0.0 and dy == 0.0) or annotation.kind == "dimension":
        return annotation
    bounds = annotation.bounds
    shifted_bounds = Bounds(
        bounds.min_x + dx,
        bounds.min_y + dy,
        bounds.max_x + dx,
        bounds.max_y + dy,
    )
    if annotation.kind in {"surface-roughness", "gdt-frame"} and annotation.points:
        p0 = (annotation.points[0][0] + dx, annotation.points[0][1] + dy)
        return replace(
            annotation, bounds=shifted_bounds, points=(p0, *annotation.points[1:])
        )
    points = tuple((x + dx, y + dy) for x, y in annotation.points)
    return replace(annotation, bounds=shifted_bounds, points=points)


def _solve_text_avoidance_shift(
    target: AnnotationLayout,
    plan: LayoutPlan,
    current_shifts: dict[str, float | tuple[float, float]],
    base_distance: float,
) -> tuple[float, float]:
    """Search candidate 2D (dx, dy) offsets to resolve annotation overlap safely."""

    prev_dx, prev_dy = _coerce_shift(current_shifts.get(target.annotation_id, 0.0))
    zones = {
        "printable": plan.printable_bounds,
        "title": plan.title_block_bounds,
        "technical": plan.technical_note_bounds,
        "parts": plan.parts_list.bounds,
    }
    protected = (plan.title_block_bounds, plan.technical_note_bounds, plan.parts_list.bounds)
    other_bounds: list[Bounds] = []
    for other in plan.annotations:
        if other.annotation_id == target.annotation_id or other.kind == "frame":
            continue
        if other.group_id == target.group_id and (target.owner_zone is not None or other.kind in {"balloon", "leader"}):
            continue
        odx, ody = _coerce_shift(current_shifts.get(other.annotation_id, 0.0))
        ob = other.bounds
        other_bounds.append(Bounds(ob.min_x + odx, ob.min_y + ody, ob.max_x + odx, ob.max_y + ody))

    step = max(base_distance, target.bounds.height + 0.8)
    directions = (
        (0.0, 1.0),
        (0.0, -1.0),
        (1.0, 0.0),
        (-1.0, 0.0),
        (1.0, 1.0),
        (1.0, -1.0),
        (-1.0, 1.0),
        (-1.0, -1.0),
    )
    tb = target.bounds
    for mult in (1.0, 2.0, 3.0, 4.0, 6.0):
        for ux, uy in directions:
            dx = prev_dx + ux * step * mult
            dy = prev_dy + uy * step * mult
            cand = Bounds(tb.min_x + dx, tb.min_y + dy, tb.max_x + dx, tb.max_y + dy)
            if not plan.printable_bounds.contains(cand):
                continue
            if target.owner_zone is not None:
                if not zones[target.owner_zone].contains(cand):
                    continue
            else:
                if any(cand.intersects(z) for z in protected):
                    continue
                if any(cand.intersects(v.bounds) for v in plan.views):
                    continue
            if any(cand.intersects(ob) for ob in other_bounds):
                continue
            return (round(dx, 4), round(dy, 4))
    return (prev_dx + base_distance, prev_dy + base_distance)


def _verified_fallback_path(
    path: Path, candidate: str, resolved_runs: tuple[ResolvedFontRun, ...]
) -> bool:
    path = Path(path)
    if not path.is_file() or path.suffix.casefold() not in {".ttf", ".otf", ".ttc"}:
        return False
    try:
        with TTFont(
            path,
            lazy=True,
            fontNumber=0 if path.suffix.casefold() == ".ttc" else -1,
        ) as font:
            cmap = {
                int(codepoint)
                for table in font["cmap"].tables
                if table.isUnicode()
                for codepoint in table.cmap
            }
            identities = {path.name.casefold(), path.stem.casefold()}
            identities.update(
                record.toUnicode().strip().casefold()
                for record in font["name"].names
                if record.nameID in {1, 4, 6, 16}
            )
    except Exception:
        return False
    return candidate.casefold() in identities and all(
        character.isspace() or ord(character) in cmap
        for run in resolved_runs
        for character in run.text
    )


def _apply_action(
    spec: DrawingSpec,
    state: _RepairState,
    action: RepairAction,
    plan: LayoutPlan,
    document: ezdxf.document.Drawing,
) -> None:
    if action.code == "SELECT_VERIFIED_FALLBACK_FONT":
        resolved = state.fonts.get(action.target)
        candidate = resolved.fallbacks[0] if resolved and resolved.fallbacks else None
        candidate_path = (
            resolved.fallback_paths[0]
            if resolved and resolved.fallback_paths
            else None
        )
        if (
            resolved is None
            or resolved.requires_render_verification
            or resolved.missing_characters
            or candidate is None
            or candidate_path is None
            or len(resolved.fallback_paths) != len(resolved.fallbacks)
            or not resolved.resolved_runs
            or any(run.font != candidate for run in resolved.resolved_runs)
            or not _verified_fallback_path(
                candidate_path, candidate, resolved.resolved_runs
            )
        ):
            raise UnsafeRepairError(
                f"no verified fallback font is available for role {action.target}"
            )
        state.fonts[action.target] = replace(
            resolved,
            primary=candidate,
            primary_path=candidate_path,
            fallbacks=resolved.fallbacks[1:],
            fallback_paths=resolved.fallback_paths[1:],
        )
        return
    if action.code == "INCREASE_DIMENSION_OFFSET":
        increment = float(action.delta["increment_mm"])
        state.standard = state.standard.model_copy(
            update={
                "dimension": state.standard.dimension.model_copy(
                    update={"gap_mm": state.standard.dimension.gap_mm + increment}
                )
            },
            deep=True,
        )
        dim_handles = set(action.target.split(",")) if action.target else set()
        for annotation in plan.annotations:
            if annotation.kind == "dimension" and dim_handles.intersection(
                annotation.entity_handles
            ):
                state.dimension_adjustments[annotation.annotation_id] = (
                    _step_dimension_adjustment(
                        annotation, state.dimension_adjustments, increment
                    )
                )
        return
    if action.code == "INCREASE_VIEW_GAP":
        increment = float(action.delta["increment_mm"])
        state.standard = state.standard.model_copy(
            update={
                "spacing": state.standard.spacing.model_copy(
                    update={"view_gap_mm": state.standard.spacing.view_gap_mm + increment}
                )
            },
            deep=True,
        )
        return
    handles = set(action.target.split(","))
    if action.code == "SHIFT_TEXT":
        distance = float(action.delta["distance_mm"])
        movable_kinds = {
            "title-label",
            "title",
            "drawing-number",
            "scale",
            "projection",
            "notes-header",
            "parts-header",
            "parts-column",
            "parts-row",
            "view-label",
            "technical-note",
            "annotation",
            "balloon-text",
            "dimension",
            "surface-roughness",
            "gdt-frame",
        }
        header_kinds = {"title-label", "notes-header", "parts-header", "parts-column"}
        matched = [
            annotation
            for annotation in plan.annotations
            if handles.intersection(annotation.entity_handles)
            and annotation.kind in movable_kinds
        ]
        if len(matched) >= 2:
            # Prefer keeping structural headers / earlier items stationary so the
            # colliding annotation separates cleanly rather than moving together.
            non_headers = [a for a in matched if a.kind not in header_kinds]
            candidates_to_move = [non_headers[-1]] if non_headers else [matched[-1]]
        else:
            candidates_to_move = matched
        for annotation in candidates_to_move:
            if annotation.kind == "dimension":
                state.dimension_adjustments[annotation.annotation_id] = (
                    _step_dimension_adjustment(
                        annotation, state.dimension_adjustments, distance
                    )
                )
            else:
                state.text_shifts[annotation.annotation_id] = _solve_text_avoidance_shift(
                    annotation, plan, state.text_shifts, distance
                )
        return
    if action.code == "REASSIGN_LAYER":
        annotation_by_handle = {
            handle: annotation
            for annotation in plan.annotations
            for handle in annotation.entity_handles
        }
        source_by_handle = {
            handle: index
            for view in plan.views
            for index, handle in zip(view.source_indices, view.source_handles, strict=True)
        }
        for handle in sorted(handles):
            if handle in annotation_by_handle:
                annotation = annotation_by_handle[handle]
                state.layer_overrides[
                    f"annotation:{annotation.annotation_id}"
                ] = annotation.layer
            elif handle in source_by_handle:
                index = source_by_handle[handle]
                state.layer_overrides[f"source:{index}"] = spec.geometry.entities[index].layer
        return
    raise UnsafeRepairError(f"unsupported repair action: {action.code}")


def _apply_layer_overrides(
    document: ezdxf.document.Drawing,
    plan: LayoutPlan,
    overrides: dict[str, str],
) -> None:
    by_handle = {str(entity.dxf.handle): entity for entity in document.modelspace()}
    for view in plan.views:
        for index, handle in zip(view.source_indices, view.source_handles, strict=True):
            layer = overrides.get(f"source:{index}")
            if layer is not None and handle in by_handle:
                by_handle[handle].dxf.layer = layer
    for annotation in plan.annotations:
        layer = overrides.get(f"annotation:{annotation.annotation_id}")
        if layer is None:
            continue
        for handle in annotation.entity_handles:
            if handle in by_handle:
                by_handle[handle].dxf.layer = layer


def _planned_action(issue: AuditIssue) -> RepairAction | None:
    target = ",".join(issue.entity_handles)
    if issue.code == "STANDARD_ENTITY_LAYER" and target:
        return RepairAction("REASSIGN_LAYER", target, {"strategy": "entity-kind"})
    if issue.code == "FONT_MISSING_SELECTION":
        match = re.search(r"primary font:\s*(TEXT|DIM)\s*$", issue.message)
        if match:
            return RepairAction("SELECT_VERIFIED_FALLBACK_FONT", match.group(1), {})
    if issue.code == "LAYOUT_COLLISION" and target:
        return RepairAction("SHIFT_TEXT", target, {"distance_mm": 1.0})
    if (
        issue.code == "LAYOUT_VIEW_COLLISION"
        and target
        and re.search(r":\s*dimension-[^\s]+\s*$", issue.message)
    ):
        return RepairAction(
            "INCREASE_DIMENSION_OFFSET", target, {"increment_mm": 1.0}
        )
    if issue.code == "LAYOUT_VIEW_SPACING":
        match = re.search(r"views\s+(\S+)\s+and\s+(\S+)\s+", issue.message)
        if match:
            return RepairAction(
                "INCREASE_VIEW_GAP",
                ",".join(sorted(match.groups())),
                {"increment_mm": 1.0},
            )
    return None
