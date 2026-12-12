"""WWTP operations shared by local commands and workspace-backed tools."""

from pathlib import Path
from typing import Any, Literal

from cad_skill_core.path_guard import validate_safe_single_name

from .wwtp_drawings import generate_wwtp_hydraulic_bundle
from .wwtp_yard_and_storm import (
    auto_resolve_wwtp_yard_clashes,
    generate_valve_vault_detail_dxf,
    generate_wwtp_yard_piping_bundle,
    optimize_storm_detention_and_outfall,
    simulate_wwtp_dynamic_storm_routing,
    solve_wwtp_gravity_inverts_lp,
)

WWTPMode = Literal[
    "hydraulic_profile", "yard_piping", "auto_route_yard", "valve_vault",
    "storm_routing", "lp_inverts", "optimize_storm",
]
ANALYSIS_MODES = frozenset({"storm_routing", "lp_inverts", "optimize_storm"})


def wwtp_task_succeeded(mode: WWTPMode, result: dict[str, Any]) -> bool:
    # A simulation can successfully identify a hazard. Keep its compliance
    # verdict separate so Studio can display the overflow time and volume.
    if mode == "storm_routing":
        return result.get("status") in {"passed", "overflow_detected", "freeboard_insufficient"}
    return result.get("status") == "passed" and result.get("passed", True) is True


def run_wwtp_workflow(
    mode: WWTPMode,
    spec: dict[str, Any],
    output_dir: Path | None,
    *,
    stem: str,
    dn_mm: int = 600,
    preference_memory_path: Path | None = None,
    render_lock: Any = None,
) -> dict[str, Any]:
    """Run a single operation. Only drawing modes need an output directory."""
    if mode == "storm_routing":
        return simulate_wwtp_dynamic_storm_routing(spec)
    if mode == "lp_inverts":
        return solve_wwtp_gravity_inverts_lp(spec)
    if mode == "optimize_storm":
        return optimize_storm_detention_and_outfall(spec or None)

    if output_dir is None:
        raise ValueError(f"--out is required for 'generate-wwtp' when --mode {mode.replace('_', '-')}")
    if mode == "hydraulic_profile":
        result = generate_wwtp_hydraulic_bundle(
            spec, output_dir, stem=stem,
            preference_memory_path=preference_memory_path, render_lock=render_lock,
        )
        if result.get("preview_png_path") is not None:
            result["preview_png_path"] = str(result["preview_png_path"])
        return result
    if mode == "valve_vault":
        if not 50 <= dn_mm <= 3000:
            raise ValueError("dn_mm must be between 50 and 3000")
        safe_stem = validate_safe_single_name(stem, label="stem")
        return generate_valve_vault_detail_dxf(output_dir / f"{safe_stem}.dxf", dn_mm=dn_mm)
    if mode == "yard_piping":
        return generate_wwtp_yard_piping_bundle(spec, output_dir, stem=stem)
    if mode == "auto_route_yard":
        route = auto_resolve_wwtp_yard_clashes(spec)
        bundle = generate_wwtp_yard_piping_bundle(route["resolved_spec"], output_dir, stem=stem)
        for key in (
            "before_clash_count", "after_clash_count", "rerouted_pipe_ids", "regraded_pipe_ids",
            "added_bend_manhole_count", "resolved_pipes", "lp_optimization",
        ):
            if key in route:
                bundle[key] = route[key]
        bundle["routing_status"] = route["status"]
        if not route["passed"]:
            bundle.update(status="failed", passed=False)
        return bundle
    raise ValueError(f"unsupported WWTP mode: {mode}")
