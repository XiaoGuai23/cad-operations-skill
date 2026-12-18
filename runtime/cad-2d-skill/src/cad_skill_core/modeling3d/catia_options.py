"""Validate explicit CATIA inputs without choosing a caller's file access policy."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal


Project3DAction = Literal[
    "project_hlr", "read_xcaf_bom", "inspect_catpart", "project_analytic_hlr", "convert_step",
    "review_solid_and_fills",
]


def validate_shaft_request(model: Path, action: str, section: str, views: Sequence[str]) -> None:
    """Only the complete unsectioned first-angle sheet can bind both side views."""
    if (action != "project_hlr" or model.suffix.lower() not in {".step", ".stp", ".catpart"}
            or section != "none" or len(views) != 3 or set(views) != {"front", "top", "left"}):
        raise ValueError(
            "Shaft review (--review-shaft-diameter) requires project_hlr on an unsectioned STEP or CATPart "
            "with front, top and left views"
        )


def validate_catia_step_options(
    model: Path, action: str, *, companion_step_path: str | Path | None = None,
    reference_step_path: str | Path | None = None, boolean_requested: bool = False,
    include_planar_fills: bool = False,
    component_paths: Sequence[str | Path] = (), assembly_stl_mm_path: str | Path | None = None,
    part_stl_mm_paths: Sequence[str | Path] = (),
    section_mode: str = "none", y_plane: float | None = None,
    views: Sequence[str] = ("front", "top", "left"), review_shaft_diameter: bool = False,
) -> None:
    if review_shaft_diameter:
        validate_shaft_request(model, action, section_mode, views)
    if action == "review_solid_and_fills":
        if (model.suffix.lower() != ".catpart" or boolean_requested or include_planar_fills
                or companion_step_path is not None or reference_step_path is not None
                or component_paths or assembly_stl_mm_path is not None or part_stl_mm_paths
                or section_mode != "none" or y_plane is not None or tuple(views) != ("front", "top", "left")):
            raise ValueError(
                "review_solid_and_fills requires a single native CATPart with front, top and left views, "
                "without additional models, boolean operations, include_planar_fills or section options."
            )
        return
    if include_planar_fills and (model.suffix.lower() != ".catpart" or action != "convert_step"
                                 or reference_step_path is not None or companion_step_path is not None or boolean_requested):
        raise ValueError("include_planar_fills (--include-planar-fills) requires native CATPart convert_step alone.")
    if reference_step_path is not None and companion_step_path is not None:
        raise ValueError("reference_step_path (--reference-step) and companion_step_path (--companion-step) are mutually exclusive.")
    product = model.suffix.lower() == ".catproduct"
    if action == "inspect_catpart":
        if (model.suffix.lower() != ".catpart" or boolean_requested or component_paths or part_stl_mm_paths
                or assembly_stl_mm_path is not None or companion_step_path is not None or reference_step_path is not None):
            raise ValueError("inspect_catpart requires only the native CATPart, without boolean or additional model inputs.")
        return
    if product and action == "read_xcaf_bom" and boolean_requested:
        raise ValueError("CATProduct read_xcaf_bom cannot use boolean operations or tool_step_path.")
    if (component_paths or assembly_stl_mm_path is not None or part_stl_mm_paths
            or (product and action == "convert_step")):
        if not product or action not in {"read_xcaf_bom", "convert_step"}:
            raise ValueError("Assembly components and STL inputs require CATProduct read_xcaf_bom or convert_step.")
        if boolean_requested or companion_step_path is not None or reference_step_path is not None:
            raise ValueError("CATProduct assembly checks cannot use boolean, companion_step_path or reference_step_path.")
        if len(component_paths) > 256 or len(part_stl_mm_paths) > 256:
            raise ValueError("component_paths and part_stl_mm_paths each allow at most 256 files.")
        if (assembly_stl_mm_path is not None) != bool(part_stl_mm_paths):
            raise ValueError("Provide assembly_stl_mm_path and part_stl_mm_paths together.")
        if action == "convert_step" and (not component_paths or not part_stl_mm_paths):
            raise ValueError("CATProduct convert_step requires CATPart component_paths, assembly_stl_mm_path and part_stl_mm_paths.")
        if any(Path(item).suffix.lower() != ".catpart" for item in component_paths):
            raise ValueError("Each component_paths entry must be a .CATPart file.")
        if assembly_stl_mm_path is not None and (Path(assembly_stl_mm_path).suffix.lower() != ".stl"
                or any(Path(item).suffix.lower() != ".stl" for item in part_stl_mm_paths)):
            raise ValueError("Assembly and part STL inputs must be .stl files in millimetres.")
        return
    if reference_step_path is not None or action == "convert_step":
        option = "reference_step_path (--reference-step)" if reference_step_path is not None else "convert_step"
        if action not in {"project_hlr", "project_analytic_hlr", "convert_step"}:
            raise ValueError(f"{option} is not supported for {action}.")
        if model.suffix.lower() != ".catpart":
            raise ValueError(f"{option} requires a native CATPart primary model.")
        if boolean_requested:
            raise ValueError(f"{option} cannot be used with a boolean operation or tool_step_path.")
        if reference_step_path is not None and Path(reference_step_path).suffix.lower() not in {".step", ".stp"}:
            raise ValueError("reference_step_path must be a STEP/STP file (.step or .stp).")
    if companion_step_path is None:
        return
    if action != "project_hlr":
        raise ValueError("companion_step_path (--companion-step) is only supported by project_hlr (project-hlr).")
    if boolean_requested:
        raise ValueError("companion_step_path cannot be used with a boolean operation or tool_step_path.")
    if model.suffix.lower() not in {".catpart", ".catproduct"}:
        raise ValueError("companion_step_path requires a CATPart or CATProduct primary model.")
    if Path(companion_step_path).suffix.lower() not in {".step", ".stp"}:
        raise ValueError("companion_step_path must be a STEP/STP file (.step or .stp).")


def review_bundle_artifact(
    result: dict[str, Any], output_dir: Path, *, resolve_artifact: Callable[[str], Path] | None = None,
) -> dict[str, Any]:
    """Only expose the nonempty review ZIP returned by this run."""
    from cad_skill_core.revision.common import sha256_file

    if result.get("status") != "partial" or result.get("review_required") is not True:
        raise ValueError("Expected a partial CATPart review with review_required=true.")
    bundle = Path(result.get("output_bundle_path") or "")
    if bundle.suffix.lower() != ".zip" or bundle.parent.absolute() != output_dir.expanduser().absolute():
        raise ValueError("Expected a ZIP directly in the review output directory.")
    if resolve_artifact is not None and resolve_artifact(bundle.name) != bundle:
        raise ValueError("Unexpected review bundle path.")
    if bundle.is_symlink() or not bundle.is_file() or bundle.resolve().parent != output_dir.expanduser().resolve():
        raise ValueError("Missing or invalid CATPart review ZIP.")
    size = bundle.stat().st_size
    if not size:
        raise ValueError("Empty CATPart review ZIP.")
    digest = sha256_file(bundle)
    if digest != result.get("bundle_sha256"):
        raise ValueError("CATPart review ZIP hash mismatch.")
    return {"name": bundle.name, "path": str(bundle), "size": size, "sha256": digest}


def resolve_catia_assembly_options(
    component_paths: Sequence[str | Path], assembly_stl_mm_path: str | Path | None,
    part_stl_mm_paths: Sequence[str | Path], resolve_file: Callable[[str | Path], Path],
) -> dict[str, Any]:
    """Resolve only explicit inputs, using the caller's existing read policy."""
    if not component_paths and assembly_stl_mm_path is None and not part_stl_mm_paths:
        return {}
    return {
        "component_paths": [resolve_file(p) for p in component_paths],
        "assembly_stl_mm_path": resolve_file(assembly_stl_mm_path) if assembly_stl_mm_path is not None else None,
        "part_stl_mm_paths": [resolve_file(p) for p in part_stl_mm_paths],
    }
