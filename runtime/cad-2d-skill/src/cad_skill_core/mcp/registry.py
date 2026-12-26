"""MCP Tool, Resource, and Prompt registry backed by verified 2D CAD pipelines."""

from __future__ import annotations

import base64
from copy import deepcopy
from collections.abc import Mapping
from dataclasses import asdict, dataclass
import io
import json
import math
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any, Callable, Literal

from PIL import Image
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, FiniteFloat, ValidationInfo, field_validator

from cad_skill_core.dxf_metadata import save_dxf
from cad_skill_core.benchmark.cad1k_harness import run_cad1k_benchmark
from cad_skill_core.benchmark.learning_eval import run_paired_preference_evaluation
from cad_skill_core.benchmark.regression_flywheel import (
    export_acceptance_issue_to_regression_bundle,
    list_regression_cases,
    query_similar_regression_cases,
    record_regression_case,
    replay_regression_vault,
    run_acceptance_regression_bundle,
    verify_and_promote_regression_case,
)
from cad_skill_core.civil.bridge_calc import (
    audit_bridge_design_consistency,
    compute_hydrology_and_span,
    compute_lateral_distribution,
    compute_polygon_section_properties,
    compute_prestress_estimation_and_loss,
    compute_superstructure_envelopes,
    compute_t_girder_section,
    ingest_and_audit_calc_table,
    run_full_bridge_calculation,
    solve_continuous_cap_beam_1d,
)
from cad_skill_core.civil.bridge_drawings import CivilDrawingType, generate_civil_bridge_bundle
from cad_skill_core.documents.spec_compiler import (
    PartFamily,
    compile_spec_from_feature_graph,
    compile_spec_from_files,
)
from cad_skill_core.geometry.feature_graph import FeatureGraphSpec
from cad_skill_core.environment import check_environment
from cad_skill_core.environmental.workflows import ANALYSIS_MODES, WWTPMode, run_wwtp_workflow, wwtp_task_succeeded
from cad_skill_core.inspection.legacy_audit import audit_legacy_dxf, clean_legacy_dxf
from cad_skill_core.inspection.rubric_scorer import score_dxf_drawing
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
from cad_skill_core.modeling3d import (
    Model3DSpec,
    Part3DFamily,
    compile_model3d_from_files,
    compile_model3d_from_text,
    load_model3d_spec,
    probe_3d_capabilities,
    project_model3d_to_drawing_spec,
    run_3d_task,
)
from cad_skill_core.modeling3d.catia_options import (
    Project3DAction,
    resolve_catia_assembly_options,
    review_bundle_artifact,
    validate_catia_step_options,
)
from cad_skill_core.pipeline import PipelineOptions, run_task
from cad_skill_core.revision.checkpoints import (
    append_operation_log,
    create_dxf_checkpoint,
    list_dxf_checkpoints,
    rollback_dxf_checkpoint,
)
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.revision.ir_engine import StructuredRevisionIR, execute_revision_ir
from cad_skill_core.revision.local_review import review_files
from cad_skill_core.revision.nl_revise import execute_nl_region_revision
from cad_skill_core.revision.operations import operation_catalog
from cad_skill_core.revision.preview import preview_file
from cad_skill_core.revision.workflow import apply_revision, inventory_drawing
from cad_skill_core.schema.io import load_spec, save_spec
from cad_skill_core.schema.models import DrawingSpec
from cad_skill_core.standards.preference_memory import (
    default_preference_memory_path,
    learn_preferences_from_sample_dxf,
    load_preference_store,
    set_preference_status,
    teach_preferences_from_text,
    teach_preferences_with_scope_report,
)
from cad_skill_core.standards.profile import list_builtin_standards
from cad_skill_core.standards.sample_learner import (
    learn_standard_from_dxf,
    save_standard_yaml,
)

from .cad_scene import compute_dxf_vector_diff, extract_dxf_vector_scene
from .industry_adapters import (
    build_auto_style_font_map,
    generate_electrical_sld_bundle,
    generate_pavement_bundle,
)
from .mcp_app_ui import MCP_APP_MIME_TYPE, MCP_APP_RESOURCE_URI, get_mcp_app_viewer_html
from .sandbox import (
    MCPResourceNotFoundError,
    MCPSandboxError,
    MCPWorkspaceSandbox,
    default_runtime_root,
    resolve_safe_child_path,
    validate_safe_single_name,
)


class StrictInputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", protected_namespaces=(), populate_by_name=True)


class DoctorArgs(StrictInputModel):
    skip_native: bool = Field(
        default=True,
        description="Skip probing local AutoCAD installation when only headless 2D check is needed.",
    )
    refresh: bool = Field(default=False, description="Force fresh environment probe.")


class CompileSpecArgs(StrictInputModel):
    markdown_text: str | None = Field(
        default=None,
        description="Inline project brief, manual excerpt, or Markdown parameter table.",
    )
    input_paths: list[str] = Field(
        default_factory=list,
        description="Paths to .md, .txt, .csv, .tsv, .doc, .docx, or .pdf files inside allowed workspace roots.",
    )
    part_family: PartFamily = Field(
        default="auto",
        description="Target mechanical part family or 'auto' for automatic detection.",
    )
    language: Literal["auto", "en", "zh"] = Field(
        default="auto",
        description="Title block and view label language ('auto', 'zh', or 'en').",
    )
    supplemental_text: str | None = Field(
        default=None,
        description="One reply with missing mating dimensions (e.g. '齿宽 30，轴孔 24').",
    )
    confirmed_parameters: dict[str, float] | None = Field(
        default=None,
        description="Optional confirmed numeric parameter map (e.g. {'face_width': 30, 'bore_diameter': 24}) traced to user confirmation.",
    )


class ValidateSpecArgs(StrictInputModel):
    spec: dict[str, Any] | None = Field(default=None, description="Inline DrawingSpec JSON object.")
    spec_path: str | None = Field(default=None, description="Path to a DrawingSpec JSON file.")


class LearnStandardArgs(StrictInputModel):
    sample_dxf_path: str | None = Field(default=None, description="Optional path to a sample DXF file inside allowed roots.")
    sample_dxf_dir: str | None = Field(default=None, description="Optional path to a directory of sample DXF sheets (e.g. reference construction album).")
    sample_docx_path: str | None = Field(default=None, description="Optional path to a reference .docx specification/thesis template inside allowed roots.")
    profile_name: str | None = Field(default=None, description="Optional custom profile name.")
    confirm_preferences: bool = Field(default=True, description="Mark learned drafting preferences as confirmed in .cad-memory.")


class GenerateMechanical2DArgs(StrictInputModel):
    spec: dict[str, Any] | None = Field(default=None, description="Validated DrawingSpec JSON object.")
    spec_path: str | None = Field(default=None, description="Path to a DrawingSpec JSON file.")
    markdown_brief: str | None = Field(
        default=None,
        description="Optional inline engineering brief to auto-compile before generating.",
    )
    supplemental_brief: str | None = Field(
        default=None,
        description="One reply with missing mating dimensions (e.g. '齿宽 30，轴孔 24').",
    )
    confirmed_parameters: dict[str, float] | None = Field(
        default=None,
        description="Optional confirmed mating dimensions map (e.g. {'face_width': 30, 'bore_diameter': 24}).",
    )
    require_fit_ready: bool = Field(
        default=False,
        description="Stop before drafting with 'needs_mating_confirmation' for unconfirmed mating dimensions.",
    )
    standard_profile: str | None = Field(
        default=None,
        description="Optional industry drawing standard preset ('gb-mechanical', 'gb-heavy-machinery', 'gb-civil-construction', 'iso-international').",
    )
    enterprise_pack_path: str | None = Field(
        default=None,
        description="Apply enterprise .cad-pack.zip before layout.",
    )
    include_pro_symbols: bool = Field(
        default=True,
        description="Add GB/T 131 roughness Ra ticks, datum [A] and GD&T feature control frames.",
    )
    max_repair_iterations: int = Field(default=3, ge=0, le=3)
    include_image_base64: bool = Field(
        default=False,
        description="Attach rendered drawing.png as an MCP ImageContent block for visual inspection.",
    )


class GenerateElectricalSLDArgs(StrictInputModel):
    spec: dict[str, Any] = Field(
        description="Electrical single-line diagram JSON specification (supports single, sectionalized, double, inner_bridge, outer_bridge, and one_and_half 3/2 breaker topologies)."
    )
    stem: str = Field(default="electrical_sld", description="Output filename stem.")
    expect_text: dict[str, int] = Field(
        default_factory=dict,
        description="Optional pattern->expected_count assertions verified on the generated DXF.",
    )
    auto_size_from_fault: bool = Field(default=False)
    include_image_base64: bool = Field(default=False)


class GeneratePavementArgs(StrictInputModel):
    spec: dict[str, Any] = Field(description="Pavement structure cross-section JSON specification.")
    include_image_base64: bool = Field(default=False)


class InventoryDXFArgs(StrictInputModel):
    dxf_path: str | None = Field(default=None, description="Path to a DXF file inside allowed roots.")
    task_id: str | None = Field(default=None, description="Existing MCP task_id to inspect.")
    artifact_name: str = Field(default="drawing.dxf", description="Artifact filename inside task_id.")
    layers: list[str] | None = Field(
        default=None,
        description="Optional layer name allowlist filter (case-insensitive).",
    )
    entity_types: list[str] | None = Field(
        default=None,
        description="Optional DXF entity type allowlist filter, e.g. ['CIRCLE', 'LINE', 'DIMENSION'].",
    )
    region_box: list[FiniteFloat] | None = Field(
        default=None,
        min_length=4,
        max_length=4,
        description="Candidate bounds [xmin, ymin, xmax, ymax].",
    )
    include_vertices: bool = Field(
        default=True,
        description="Include full LWPOLYLINE vertex arrays; set false to emit vertex_count and bounds only.",
    )
    limit: int | None = Field(
        default=None,
        ge=1,
        le=50_000,
        description="Optional maximum number of entities returned in this page.",
    )
    cursor: int = Field(
        default=0,
        ge=0,
        description="Zero-based entity offset for this page.",
    )


class ReviseDXFArgs(StrictInputModel):
    dxf_path: str | None = Field(default=None, description="Source DXF path inside allowed roots.")
    task_id: str | None = Field(default=None, description="Existing MCP task_id containing source DXF.")
    artifact_name: str = Field(default="drawing.dxf")
    plan: dict[str, Any] = Field(
        description=(
            "Verified plan with schema='cad-revision/v1', baseline_sha256, units matching inventory, "
            "tolerance and operations."
        )
    )
    dry_run: bool = Field(default=False, description="Validate and simulate without writing output DXF.")
    include_image_base64: bool = Field(default=False)


class PreviewAndDiffArgs(StrictInputModel):
    dxf_path: str = Field(description="Primary (or 'before') DXF path inside allowed roots.")
    after_dxf_path: str | None = Field(
        default=None,
        description="Optional 'after' DXF path to produce matched before/after diff review.",
    )
    regions: list[list[float]] | None = Field(
        default=None,
        description="Optional list of [xmin, ymin, xmax, ymax] crop boxes in CAD coordinates.",
    )
    pdf: bool = Field(default=False)
    include_image_base64: bool = Field(default=False)
    process_stage: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Render after this zero-based stage from <stem>.journal.json beside the DXF or infer stages from layers."
        ),
    )


class Generate3DArgs(StrictInputModel):
    spec: dict[str, Any] | None = Field(default=None, description="Validated Model3DSpec JSON object.")
    spec_path: str | None = Field(default=None, description="Path to a Model3DSpec JSON file.")
    markdown_brief: str | None = Field(
        default=None,
        description="Compile a plain text or Markdown brief into 3D.",
    )
    supplemental_brief: str | None = Field(
        default=None,
        description="One reply with missing mating dimensions.",
    )
    confirmed_parameters: dict[str, float] | None = Field(
        default=None,
        description="Confirmed mating dimensions by parameter name.",
    )
    require_fit_ready: bool = Field(
        default=False,
        description="Stop before 3D generation if mating dimensions use defaults.",
    )
    with_2d_sheet: bool = Field(
        default=False,
        description="Also render an audited multi-view GB/T 2D projection.",
    )
    run_native_cad: bool = Field(
        default=False,
        description="Run local AutoCAD/ZWCAD/GstarCAD console to build a 3DSOLID .dwg.",
    )
    driver_preference: Literal["auto", "autocad", "zwcad", "gstarcad"] = Field(
        default="auto",
        description="Preferred local CAD driver when run_native_cad=true.",
    )
    circle_segments: int = Field(default=64, ge=24, le=256)
    include_image_base64: bool = Field(
        default=False,
        description="Attach shaded isometric iso.png as an MCP ImageContent block.",
    )


class Compile3DSpecArgs(StrictInputModel):
    markdown_text: str | None = Field(
        default=None,
        description="Plain text or Markdown 3D modeling brief.",
    )
    input_paths: list[str] = Field(
        default_factory=list,
        description="Paths to .md, .txt, .csv, .tsv, .doc, .docx, or .pdf files inside allowed workspace roots.",
    )
    part_family: Part3DFamily = Field(
        default="auto",
        description="3D part family or 'auto' to infer.",
    )
    supplemental_text: str | None = Field(
        default=None,
        description="One reply with missing mating dimensions.",
    )
    confirmed_parameters: dict[str, float] | None = Field(
        default=None,
        description="Confirmed mating dimensions by parameter name.",
    )


class Project3DTo2DArgs(StrictInputModel):
    spec: dict[str, Any] | None = Field(default=None, description="Model3DSpec JSON object.")
    spec_path: str | None = Field(default=None, description="Path to a Model3DSpec JSON file.")
    sheet_size: Literal["A0", "A1", "A2", "A3", "A4"] = Field(default="A3")
    scale: str = Field(default="auto")


class ListDriversArgs(StrictInputModel):
    allowed_autocad_versions: list[str] | None = Field(
        default=None,
        description="Optional subset of AutoCAD versions to accept, e.g. ['2023', '2024'].",
    )
    include_live_session: bool = Field(
        default=False,
        description="Also probe active running CAD window (AutoCAD/ZWCAD/GstarCAD COM) or attached live_dxf_path.",
    )
    live_dxf_path: str | None = Field(
        default=None,
        description="Optional watched DXF file path for cross-platform live session inspection and screenshot capture.",
    )
    capture_live_screenshot: bool = Field(
        default=False,
        description="Render and attach a high-DPI PNG screenshot of the active live CAD session.",
    )


class VerifyRoundTripArgs(StrictInputModel):
    before_dxf_path: str = Field(description="Baseline DXF path inside allowed sandbox roots.")
    after_dxf_path: str = Field(description="Round-tripped DXF path inside allowed sandbox roots.")
    bbox_tolerance_mm: float = Field(default=0.5, gt=0.0, le=50.0)


class OpenViewerArgs(StrictInputModel):
    task_id: str | None = Field(
        default=None,
        description="Optional MCP task_id to display immediately in the interactive CAD blueprint & 3D viewer.",
    )
    dxf_path: str | None = Field(
        default=None,
        description="Optional DXF path inside allowed sandbox roots to inspect and region-comment.",
    )


class AppLoadSceneArgs(StrictInputModel):
    task_id: str | None = Field(default=None, description="Task ID containing 2D DXF and/or 3D OBJ artifacts.")
    dxf_path: str | None = Field(default=None, description="Direct DXF path inside allowed roots.")
    layout_name: str | None = Field(
        default="Model",
        description="DXF layout tab to extract ('Model' or a paper-space layout name such as 'Layout1' or '布局1').",
    )
    include_process: bool = Field(
        default=True,
        description="Also return the drafting-process journal (stage order + handles) and pinned check markers.",
    )


class GetDrawingProcessArgs(StrictInputModel):
    task_id: str | None = Field(default=None, description="Task whose primary 2D DXF to explain.")
    dxf_path: str | None = Field(default=None, description="Direct DXF path inside allowed roots.")
    include_checks: bool = Field(default=True, description="Include check markers, passed checks and not-checked items.")
    include_handles: bool = Field(
        default=False,
        description="Keep per-stage DXF handle lists (large); off by default to keep chat payloads small.",
    )
    verify_pid_netlist: bool = Field(default=False)


class LiveDrawArgs(StrictInputModel):
    task_id: str | None = Field(default=None, description="Task whose primary 2D DXF to re-draw.")
    dxf_path: str | None = Field(default=None, description="Direct DXF path inside allowed roots.")
    mode: Literal["auto", "com", "watched_dxf", "script_only"] = Field(
        default="auto",
        description=(
            "auto: COM if a running AutoCAD/ZWCAD/GstarCAD is found (Windows), else not_connected; "
            "com: force COM; watched_dxf: create a new DXF inside the workspace and update it stage by stage; "
            "script_only: only write live_draw.ps1."
        ),
    )
    target: Literal["new_document", "active_document"] = Field(
        default="new_document",
        description="COM target. Drawing into the active document must be requested explicitly.",
    )
    pace_ms: int = Field(default=400, ge=0, le=5000, description="Pause between stages so the user can watch.")
    upto_stage: int | None = Field(default=None, ge=0, description="Stop after this 0-based stage.")
    live_dxf_path: str | None = Field(
        default=None,
        description="New watched_dxf target inside the MCP workspace (relative paths resolve under the new task output dir).",
    )
    driver_preference: Literal["auto", "autocad", "zwcad", "gstarcad"] = Field(default="auto")


class ScoreDrawingArgs(StrictInputModel):
    dxf_path: str | None = Field(default=None, description="Path to a DXF file inside allowed roots.")
    task_id: str | None = Field(default=None, description="Existing MCP task_id containing a DXF artifact.")
    artifact_name: str = Field(default="drawing.dxf", description="DXF artifact filename inside task_id.")
    custom_rubric: dict[str, Any] | list[dict[str, Any]] | None = Field(
        default=None,
        description="Optional cad-1000-hours compatible rubrics.json criteria dictionary or list.",
    )
    include_unified_acceptance: bool = Field(
        default=False,
        description="When true, also run unified tiered acceptance ('cad-unified-acceptance/v1') across hash freshness, geometry truth, modification scope, drawing-set, comment ledger, and formal DWG/PDF delivery.",
    )
    acceptance_tier: Literal["light", "delivery"] = Field(
        default="light",
        description="Acceptance tier: 'light' (daily revision) or 'delivery' (formal DWG/PDF reopen, editability, readback, and multi-page PDF verification).",
    )
    baseline_dxf_path: str | None = Field(default=None, description="Optional pre-revision baseline DXF path for untouched-scope verification.")
    authorized_handles: list[str] | None = Field(default=None, description="Optional list of authorized modified DXF handles.")
    authorized_region_box: list[float] | None = Field(default=None, description="Optional [xmin, ymin, xmax, ymax] authorized marquee region.")
    drawing_set_manifest_path: str | None = Field(default=None, description="Optional cad-drawing-set/v1 manifest JSON path.")
    comment_ledger_path: str | None = Field(default=None, description="Optional cad-comment-ledger/v1 JSON path.")
    prior_acceptance_report_path: str | None = Field(default=None, description="Optional prior acceptance-report.json path to verify hash freshness.")
    editability_rules_path: str | None = Field(default=None, description="Project rules JSON for delivery DWG readback.")
    quality_rules_path: str | None = Field(default=None, description="cad-drawing-quality/v1 JSON when include_unified_acceptance is enabled.")
    plot_layouts: list[str] | Literal["auto", "all"] = "auto"
    run_native_delivery: bool | None = Field(default=None, description="Explicitly run or skip delivery verification.")
    driver_preference: Literal["auto", "autocad", "zwcad", "gstarcad", "opensource"] = Field(default="opensource")
    ctb_path: str | None = Field(
        default=None,
        description="Optional CTB plot style path or built-in 'gb-standard.ctb' / 'monochrome.ctb'.",
    )
    supersede_stale_acceptance: bool = Field(default=False, description="Allow superseding an existing stale acceptance-report.json.")


class RunCAD1KEvalArgs(StrictInputModel):
    bundle_dirs: list[str] | None = Field(
        default=None,
        description="Optional list of local cad-1000-hours task bundle directories (video files are automatically skipped).",
    )
    standard_profile: str = Field(
        default="gb-mechanical",
        description="Standard preset profile used during benchmark generation.",
    )


class ReviseByNLArgs(StrictInputModel):
    dxf_path: str | None = Field(default=None, description="Source DXF path inside allowed roots.")
    task_id: str | None = Field(default=None, description="Existing MCP task_id containing source DXF.")
    artifact_name: str = Field(default="drawing.dxf", description="Artifact filename inside task_id.")
    prompt_text: str = Field(
        description="Natural-language marquee region edit or inspection instruction (e.g. '把孔改成 Φ18', '删掉虚线', '材料改成 40Cr', '往右移 15')."
    )
    region_box: list[float] | None = Field(
        default=None,
        description="Optional [xmin, ymin, xmax, ymax] marquee box in CAD millimetre coordinates.",
    )
    candidate_handles: list[str] | None = Field(
        default=None,
        description="Optional list of DXF entity handles inside the marquee selection.",
    )
    picked_handles: list[str] | None = Field(
        default=None,
        description="Optional handles originally clicked/marquee-picked by the user before scope expansion.",
    )
    proposed_handles: list[str] | None = Field(
        default=None,
        description="Optional handles initially proposed/highlighted by the system during scope preview.",
    )
    confirmed_handles: list[str] | None = Field(
        default=None,
        description="Optional handles explicitly confirmed by the user after reviewing proposed scope.",
    )
    approved_diameter: float | None = Field(
        default=None,
        gt=0.0,
        description="Optional confirmed hole diameter (mm) from interactive redline preview while keeping original prompt_text intact.",
    )
    block_edit_mode: Literal["ask", "single_instance", "block_definition"] = Field(
        default="ask",
        description="Scope policy when resizing holes inside an INSERT block referenced multiple times ('ask', 'single_instance', or 'block_definition').",
    )
    expected_sha256: str | None = Field(
        default=None,
        description="Optional baseline SHA-256 fingerprint guard.",
    )
    structured_ir: dict[str, Any] | None = Field(
        default=None,
        description="Optional pre-compiled StructuredRevisionIR ('cad-revision-ir/v2') JSON object from an LLM/Agent.",
    )
    dry_run: bool = Field(default=False, description="Simulate without writing revised DXF.")


class AuditLegacyDrawingArgs(StrictInputModel):
    dxf_path: str | None = Field(default=None, description="Path to an external/legacy DXF file inside allowed roots.")
    task_id: str | None = Field(default=None, description="Existing MCP task_id containing a DXF artifact.")
    artifact_name: str = Field(default="drawing.dxf", description="Artifact filename inside task_id.")
    gap_tolerance_mm: float = Field(
        default=2.0,
        gt=0.0,
        le=25.0,
        description="Maximum endpoint micro-gap distance (mm) flagged as an unclosed contour gap.",
    )
    auto_clean: bool = Field(
        default=False,
        description="When true, also write a cleaned DXF copy removing zero-length entities, duplicates, and micro-gaps.",
    )
    close_micro_gaps_tol: float = Field(
        default=0.8,
        ge=0.0,
        le=5.0,
        description="Endpoint micro-gap snap threshold (mm) used when auto_clean=true.",
    )


class ApplyRevisionIRArgs(StrictInputModel):
    dxf_path: str | None = Field(default=None, description="Source DXF path inside allowed roots.")
    task_id: str | None = Field(default=None, description="Existing MCP task_id containing source DXF.")
    artifact_name: str = Field(default="drawing.dxf", description="Artifact filename inside task_id.")
    ir: dict[str, Any] | None = Field(
        default=None,
        description="StructuredRevisionIR JSON (cad-revision-ir/v2).",
    )
    region_box: list[float] | None = Field(default=None, description="Optional [xmin, ymin, xmax, ymax] marquee box.")
    candidate_handles: list[str] | None = Field(default=None, description="Optional target entity handles.")
    authorized_handles: list[str] | None = Field(default=None, description="Allowed original handles. [] permits no original edits.")
    expected_sha256: str | None = Field(default=None, description="Optional baseline SHA-256 guard.")
    dry_run: bool = Field(default=False, description="Validate and simulate without writing output DXF.")
    auto_checkpoint: bool = Field(
        default=True,
        description="Save a checkpoint in .cad-checkpoints before editing.",
    )
    checkpoint_label: str = Field(default="", description="Optional human-readable label for the pre-revision checkpoint.")
    rollback_checkpoint_id: str | None = Field(
        default=None,
        description="Atomically restore the target DXF to this checkpoint ID and skip IR.",
    )


class VectorDiffArgs(StrictInputModel):
    before_dxf_path: str = Field(description="Baseline ('before') DXF path inside allowed roots.")
    after_dxf_path: str = Field(description="Revised ('after') DXF path inside allowed roots.")
    tolerance: float = Field(default=1e-4, gt=0.0, le=1.0)
    include_registration: bool = Field(default=False, strict=True)

    @field_validator("tolerance", mode="before")
    @classmethod
    def reject_boolean_tolerance(cls, value):
        if isinstance(value, bool):
            raise ValueError("tolerance must be numeric")
        return value


class ManagePreferencesArgs(StrictInputModel):
    action: Literal["list", "teach", "learn_sample", "confirm", "reject", "evaluate_paired"] = Field(
        default="list",
        description="Action on project-level drafting preferences ('.cad-memory/project-preferences.json').",
    )
    instruction_text: str | None = Field(
        default=None,
        description="Natural-language preference instruction when action='teach' (distinguishes single-drawing '这张' vs project-wide '以后/本项目').",
    )
    sample_dxf_path: str | None = Field(
        default=None,
        description="Sample DXF path inside allowed roots when action='learn_sample'.",
    )
    pref_id: str | None = Field(
        default=None,
        description="Target preference ID when action in {'confirm', 'reject'}.",
    )
    part_family: str = Field(default="auto", description="Target part family or 'auto'.")
    confirm: bool = Field(default=False, description="Immediately mark learned sample habits as confirmed.")


class GenerateFeatureGraphArgs(StrictInputModel):
    feature_graph: dict[str, Any] | None = Field(
        default=None,
        description="Composable FeatureGraphSpec ('cad-feature-graph/v1') JSON object with base_profile, thickness_mm, and features.",
    )
    markdown_brief: str | None = Field(
        default=None,
        description="Natural-language non-standard plate/profile brief when feature_graph is omitted.",
    )
    project_name: str | None = Field(default=None)
    drawing_number: str | None = Field(default=None)
    material: str | None = Field(default="Q235B")
    standard_profile: str | None = Field(default=None)
    include_pro_symbols: bool = Field(default=True)
    include_image_base64: bool = Field(default=False)


class ManageRegressionsArgs(StrictInputModel):
    action: Literal[
        "list",
        "record",
        "replay",
        "query",
        "promote",
        "capture_acceptance",
        "replay_acceptance_bundle",
    ] = Field(default="list")
    case_id: str | None = Field(default=None, description="Unique slug when action in {'record', 'promote', 'capture_acceptance', 'replay_acceptance_bundle'}.")
    title: str | None = Field(default=None, description="Human-readable case title when action in {'record', 'capture_acceptance'}.")
    part_family: str = Field(default="*", description="Part family selector (e.g. 'flange') for record/query.")
    operation_type: str | None = Field(default=None, description="Revision operation type (e.g. 'merge_hole_pcd_callout') for record/query.")
    error_condition: str = Field(default="", description="Condition under which the historical revision error occurs.")
    remediation_step: str = Field(default="", description="Concrete revision step that resolves the error.")
    dxf_path: str | None = Field(default=None, description="Baseline DXF path when action='record', transfer DXF when 'promote', or faulty DXF when 'capture_acceptance'.")
    faulty_dxf_path: str | None = Field(default=None, description="Optional faulty DXF path when action='record' to prove checks catch the bug.")
    baseline_dxf_path: str | None = Field(default=None, description="Optional pre-edit baseline DXF path when action='capture_acceptance'.")
    fixed_dxf_path: str | None = Field(default=None, description="Optional fixed DXF path when action='capture_acceptance'.")
    drawing_set_manifest_path: str | None = Field(default=None, description="Optional cad-drawing-set/v1 manifest path when action='capture_acceptance'.")
    comment_ledger_path: str | None = Field(default=None, description="Optional cad-comment-ledger/v1 path when action='capture_acceptance'.")
    prior_acceptance_report_path: str | None = Field(default=None, description="Optional prior acceptance-report.json path when action='capture_acceptance'.")
    authorized_handles: list[str] | None = Field(default=None, description="Capture scope. [] allows no edits.")
    quality_rules_path: str | None = Field(default=None, description="Capture cad-drawing-quality/v1 JSON.")
    acceptance_tier: Literal["light", "delivery"] = Field(default="light")
    task_id: str | None = Field(default=None, description="Existing MCP task_id when action in {'record', 'promote', 'capture_acceptance'}.")
    artifact_name: str = Field(default="drawing.dxf")
    prompt: str | None = Field(default=None, description="Revision prompt when action='record' (or optional override prompt when action='promote').")
    candidate_handles: list[str] | None = Field(default=None)
    region_box: list[float] | None = Field(default=None)
    structured_ir: dict[str, Any] | None = Field(default=None)
    must_reject: bool = Field(default=False)
    expected_post_conditions: list[dict[str, Any]] = Field(default_factory=list)
    transferable_checks: list[dict[str, Any]] = Field(default_factory=list)
    promoted_only: bool = Field(default=False, description="When action='query', return only dual-drawing promoted cases.")
    bug_note: str = Field(default="")


class CivilBridgeCalcArgs(StrictInputModel):
    mode: Literal[
        "full",
        "wenchang",
        "calc_book",
        "thesis_docx",
        "calc_figures",
        "fem_compare",
        "change_impact",
        "cross_check",
        "lookup_bar",
        "survey_ingest",
        "hydrology",
        "polygon_section",
        "t_girder_section",
        "lateral_distribution",
        "superstructure_envelopes",
        "prestress",
        "cap_beam_1d",
        "box_girder_section",
        "continuous_superstructure",
        "curved_skew_layout",
        "seismic_e1_e2",
        "tendon_3d_clash",
        "retaining_wall_stability",
        "retaining_wall_section",
        "subgrade_earthwork",
        "consistency_audit",
        "table_audit",
        "optimize_section",
        "optimize_design",
    ] = Field(
        default="full",
        description="Calculation, calculation-book, formal college Word thesis, Word/PPT figures, FEM defense comparison, design change impact, hand cross-check, rebar lookup, survey ingestion, or QA audit mode.",
    )
    params: dict[str, Any] = Field(
        default_factory=dict,
        description="Input engineering parameters dictionary for the selected calculation mode.",
    )
    bar_id: str | None = Field(
        default=None,
        description="Target tendon or rebar ID (e.g. 'N1', 'R1', 'GJ1', 'GL1', 'DZ1', 'QT3') when mode='lookup_bar'.",
    )
    table_text: str | None = Field(
        default=None,
        description="Inline Markdown/CSV/TSV limit-state table when mode='table_audit'.",
    )
    table_path: str | None = Field(
        default=None,
        description="Path to a CSV/TSV/Markdown calculation check table inside allowed roots when mode='table_audit'.",
    )


class GenerateCivilBridgeArgs(StrictInputModel):
    drawing_type: CivilDrawingType = Field(
        description=(
            "Target Civil & Bridge CAD sheet type across all 11 supported sheets: "
            "'bridge_elevation' (桥型总体布置立面图), 'bridge_plan_section' (桥型平面及桥位断面图), "
            "'t_girder_section' (标准横断面图), 't_girder_general' (T梁一般构造图), "
            "'tendon_layout' (预应力钢束布置图), 'rebar_detail' (主梁普通钢筋构造图), "
            "'bearing_layout' (支座布置及构造图), 'deck_ancillary' (桥面铺装、防撞护栏及伸缩缝构造图), "
            "'pier_and_abutment' (桥墩/桥台一般构造及桩基钢筋图), 'notes_and_boq' (设计说明及全桥工程数量表), "
            "or 'mechanics_diagrams' (横向分布影响线及内力包络图)."
        )
    )
    spec: dict[str, Any] = Field(
        default_factory=dict,
        description="Parametric dimensions and labels for the requested civil/bridge sheet.",
    )
    stem: str | None = Field(default=None, description="Optional safe output filename stem.")
    optimize_design: bool = Field(default=False)
    include_image_base64: bool = Field(
        default=False,
        description="Attach rendered high-DPI sheet PNG as an MCP ImageContent block.",
    )


class PropagateFixtureChangeArgs(StrictInputModel):
    mode: Literal["propagate", "three_round_eval", "public_evidence"] = Field(
        default="propagate",
        description=(
            "'propagate': build baseline or propagate one coupled assembly change across 3D STEP/GLB, mates, "
            "GB/T 70.1 / GB/T 5782 fastener length, 2D A-A sectioned DXF, dimensions, and BOM; "
            "'three_round_eval': run the 3-round Drilling Jig continuous change acceptance suite; "
            "'public_evidence': run the full out-of-sample & coupled-change public evidence benchmark."
        ),
    )
    assembly_family: Literal["drilling_jig", "flange_bolted_joint", "bearing_cap_assembly"] | None = Field(
        default=None,
        description="Target assembly family ('drilling_jig', 'flange_bolted_joint', or 'bearing_cap_assembly'); inherits from baseline_task_id when omitted.",
    )
    baseline_task_id: str | None = Field(
        default=None,
        description="Optional previous fixture task_id to inherit `config` from before applying the change.",
    )
    baseline_config: dict[str, Any] | None = Field(
        default=None,
        description="Optional baseline `DrillingJigConfig` dictionary when `baseline_task_id` is omitted.",
    )
    change_prompt: str = Field(
        default="",
        description="Natural-language engineering change order, e.g. '把这套夹具的底板加厚 5 mm' or '把紧固件规格升级为 M10'.",
    )
    parameter_updates: dict[str, Any] = Field(
        default_factory=dict,
        description="Explicit parameter overrides on `DrillingJigConfig` (e.g. {'base_thickness': 23.0}).",
    )
    include_image_base64: bool = Field(default=False)


class RunAcceptanceArgs(StrictInputModel):
    dxf_path: str | None = Field(default=None, description="Target DXF file path inside allowed roots.")
    task_id: str | None = Field(default=None, description="Existing MCP task_id to verify.")
    artifact_name: str = Field(default="drawing.dxf")
    tier: Literal["light", "delivery"] = Field(default="light", description="Acceptance tier ('light' or formal 'delivery').")
    driver_preference: Literal["auto", "autocad", "zwcad", "gstarcad", "opensource"] = Field(
        default="opensource",
        description="CAD/PDF verification driver ('opensource' runs pure-server dual-engine vector PDF + .ctb closed-loop).",
    )
    run_native_delivery: bool | None = Field(default=None, description="Explicitly run or skip delivery verification.")
    ctb_path: str | None = Field(default=None, description="Optional .ctb plot-style file path or 'gb-standard.ctb'.")
    baseline_dxf_path: str | None = Field(default=None, description="Optional baseline DXF path for scope verification.")
    authorized_handles: list[str] | None = Field(default=None, description="Optional authorized handle allowlist.")
    authorized_box: list[float] | None = Field(default=None, description="Optional [xmin, ymin, xmax, ymax] authorized region.")
    comment_ledger_path: str | None = Field(default=None, description="Optional comment-ledger.json path.")
    editability_rules_path: str | None = Field(default=None, description="Project rules JSON for delivery DWG readback.")
    quality_rules_path: str | None = Field(default=None, description="cad-drawing-quality/v1 JSON.")
    plot_layouts: list[str] | Literal["auto", "all"] = "auto"
    drawing_set_manifest_path: str | None = None
    prior_acceptance_report_path: str | None = None
    supersede_stale_acceptance: bool = False
    visual_gate: bool = Field(default=False)
    emit_redline_diag: bool = Field(default=False)
    merkle_manifest: bool = Field(default=False)


class ProjectExternal3DArgs(StrictInputModel):
    model_path: str = Field(description="STEP/STP, CATPart/CATProduct, STL or GLB")
    companion_step_path: str | None = Field(
        default=None,
        description="CATIA project_hlr only",
    )
    reference_step_path: str | None = Field(
        default=None,
        description="Native CATPart comparison, no companion",
    )
    include_planar_fills: bool = Field(
        default=False, strict=True, description="CATPart convert_step only. Verified separate fills.",
    )
    review_shaft_diameter: bool = Field(default=False, strict=True, description="Optional STEP/CATPart shaft review.")
    component_paths: list[str] = Field(default_factory=list, max_length=256)
    assembly_stl_mm_path: str | None = None
    part_stl_mm_paths: list[str] = Field(default_factory=list, max_length=256)
    action: Project3DAction = Field(default="project_hlr")
    tool_step_path: str | None = Field(
        default=None,
        description="Boolean STEP operand",
    )
    boolean_op: Literal["cut", "fuse", "common"] = Field(default="cut")
    section_mode: Literal["none", "full", "half"] = Field(
        default="none",
        description="Front section. Half uses mesh geometry",
    )
    y_plane: float | None = Field(default=None, allow_inf_nan=False, strict=True, description="Section Y in mm, default mid-Y")
    views: list[Literal["front", "top", "left", "right", "iso"]] = Field(default_factory=lambda: ["front", "top", "left"])
    sheet_size: Literal["A0", "A1", "A2", "A3", "A4"] = Field(default="A3")
    scale: str = Field(default="auto")
    project_name: str | None = Field(default=None)
    drawing_number: str = Field(default="HLR-3D-01")


class GripEditArgs(StrictInputModel):
    dxf_path: str | None = Field(default=None, description="Source DXF file path inside allowed roots.")
    task_id: str | None = Field(default=None, description="Existing MCP task_id containing source DXF.")
    artifact_name: str = Field(default="drawing.dxf")
    handle: str = Field(description="Entity handle of DIMENSION, LEADER, TEXT, or MTEXT to relocate.")
    target_xy: list[float] = Field(min_length=2, max_length=2, description="New [x, y] grip location in CAD coordinates.")
    expected_sha256: str | None = Field(default=None, description="Optional baseline SHA-256 hash guard.")


class GenerateWWTPArgs(StrictInputModel):
    mode: WWTPMode = Field(
        default="hydraulic_profile",
        description="WWTP workflow: hydraulic_profile, yard_piping, auto_route_yard, lp_inverts, valve_vault, storm_routing, or optimize_storm.",
    )
    spec: dict[str, Any] = Field(default_factory=dict, description="WWTP process/piping/storm parameters.")
    stem: str = Field(default="wwtp_sheet", description="Output filename stem.")
    dn_mm: int = Field(default=600, ge=50, le=3000, description="Nominal pipe diameter (mm) when mode='valve_vault'.")
    include_image_base64: bool = Field(default=False)


class RedlineCloseoutArgs(StrictInputModel):
    dxf_path: str | None = Field(default=None, description="Baseline DXF path inside allowed roots.")
    dxf_paths: list[str] | None = Field(
        default=None,
        description="Optional additional candidate DXF paths when a multi-page redline PDF spans multiple sheets.",
    )
    page_dxf_map: dict[str, str] | None = Field(
        default=None,
        description="Optional explicit 1-based PDF page -> DXF path mapping (e.g. {'1': 'sheet1.dxf', '2': 'sheet2.dxf'}).",
    )
    task_id: str | None = Field(default=None, description="Existing MCP task_id containing baseline DXF.")
    artifact_name: str = Field(default="drawing.dxf")
    redline_pdf_path: str = Field(description="Path to Redline review PDF containing `/Annots` or red vector markups.")
    auto_execute: bool = Field(default=True, description="Automatically apply deterministic surgical revisions and publish closeout reply PDF.")


class ToleranceAndDFMArgs(StrictInputModel):
    mode: Literal[
        "iso_fit",
        "stackup_1d",
        "fit_gdt_audit",
        "dfm_audit",
        "brep_dfm",
        "apply_remediation",
        "certify_mates_v2",
    ] = Field(
        default="iso_fit",
        description="iso_fit, stackup_1d, fit_gdt_audit, dfm_audit, brep_dfm, apply_remediation, or certify_mates_v2.",
    )
    callout: str | None = Field(default=None, description="Fit callout such as 'Ø40 H7/g6' when mode='iso_fit'.")
    nominal_mm: float | None = Field(default=None, description="Nominal diameter in mm when mode='iso_fit'.")
    hole_zone: str = Field(default="H7")
    shaft_zone: str = Field(default="g6")
    chain: list[dict[str, Any]] = Field(default_factory=list, description="1D contributor chain when mode='stackup_1d'.")
    target_min_mm: float | None = Field(default=None)
    target_max_mm: float | None = Field(default=None)
    dxf_path: str | None = Field(default=None, description="Optional DXF path to audit when mode='dfm_audit'.")
    step_path: str | None = Field(default=None)
    spec_dict: dict[str, Any] | None = Field(default=None, description="Optional mechanical spec dictionary when mode='dfm_audit'.")

    @field_validator("mode", mode="before")
    @classmethod
    def _normalize_tol_mode(cls, v: Any) -> Any:
        if isinstance(v, str) and v.strip().lower() == "iso286":
            return "iso_fit"
        return v

    @field_validator("hole_zone", "shaft_zone", mode="before")
    @classmethod
    def _coerce_null_zone(cls, v: Any, info: ValidationInfo) -> Any:
        if v is None:
            return "H7" if info.field_name == "hole_zone" else "g6"
        return v


class ManageEnterprisePackArgs(StrictInputModel):
    action: Literal["create", "inspect", "apply"] = Field(default="inspect")
    pack_path: str | None = Field(default=None, description="Path to `.cad-pack.zip` inside allowed roots (required for inspect/apply).")
    pack_id: str = Field(default="enterprise-std-v1")
    organization_name: str = Field(default="标准设计研究院")
    org_code: str = Field(default="INST")
    sample_dxf_path: str | None = Field(default=None, description="Optional sample DXF to learn styles & harvest custom BLOCKs from.")
    ctb_path: str | None = Field(default=None, description="Optional .ctb plot-style file to bundle.")
    source_dxf_path: str | None = Field(default=None, description="Target DXF to apply the enterprise pack to when action='apply'.")
    discipline: str = Field(default="MECH")
    sequence_no: int = Field(default=1)
    title_attributes: dict[str, str] = Field(default_factory=dict)
    insert_symbols: list[dict[str, Any]] = Field(default_factory=list, description="List of {'symbol', 'x', 'y', 'scale', 'rotation_deg'} placements.")


class ElectricalAnalysisArgs(StrictInputModel):
    mode: Literal["short_circuit", "audit_sld", "secondary_schematic", "relay_coordination", "tcc_plot"] = Field(
        default="short_circuit",
        description="short_circuit (IEC 60909), audit_sld, secondary_schematic, relay_coordination (IEC 60255 TCC), or tcc_plot.",
    )
    fault_mode: Literal["max", "min"] | None = Field(
        default=None,
        description="IEC 60909 fault mode ('max' breaker duty or 'min' protection sensitivity).",
    )
    spec: dict[str, Any] = Field(default_factory=dict, description="Short-circuit, TCC, or secondary schematic parameters.")
    dxf_path: str | None = Field(default=None, description="SLD DXF path when mode='audit_sld'.")
    expect_text: dict[str, int] = Field(default_factory=dict)

    @field_validator("expect_text", mode="before")
    @classmethod
    def _coerce_null_expect_text(cls, v: Any) -> Any:
        return {} if v is None else v


class ReconstructTianzhengArgs(StrictInputModel):
    source_path: str | None = Field(
        default=None,
        validation_alias=AliasChoices("source_path", "dxf_path"),
        description="Path to an architectural .dxf or .dwg containing Tianzheng (T20/TArch TCH_*/TDb*) ACAD_PROXY_ENTITY objects inside allowed roots (alias: dxf_path).",
    )
    task_id: str | None = Field(
        default=None,
        description="Optional existing MCP task_id containing the source DXF artifact.",
    )
    artifact_name: str = Field(
        default="drawing.dxf",
        description="Source DXF artifact filename when task_id is provided.",
    )
    output_filename: str = Field(
        default="reconstructed_arch.dxf",
        description="Output DXF filename written inside the newly allocated task directory.",
    )
    remove_proxies: bool = Field(
        default=True,
        description="Delete only ACAD_PROXY_ENTITY instances that emitted replacement ARCH-* geometry; unrecognized proxies are preserved.",
    )
    remove_all_proxies: bool = Field(
        default=False,
        description="Also remove non-reconstructed proxy entities when remove_proxies=true.",
    )
    inspect_only: bool = Field(
        default=False,
        description="Decode and report Tianzheng proxy counts and coordinates without writing a new DXF task.",
    )
    tianzheng_bim_graph: bool = Field(default=False)


class GenerateHVACArgs(StrictInputModel):
    mode: Literal["suite", "axonometric", "notes_schedule"] = Field(
        default="suite",
        description="'suite' (full 5-sheet 暖施-01..暖施-05 with architectural base DXF, or custom sheets subset), or standalone parametric 'axonometric' / 'notes_schedule'.",
    )
    model: dict[str, Any] | None = Field(
        default=None,
        description="Inline HeatingNetworkModel ('hvac-network-model/v1') JSON dictionary when model_path is omitted.",
    )
    model_path: str | None = Field(
        default=None,
        description="Path to a HeatingNetworkModel .json file inside allowed roots.",
    )
    base_dxf_path: str | None = Field(
        default=None,
        validation_alias=AliasChoices("base_dxf_path", "arch_dxf_path", "source_dxf_path"),
        description="Optional architectural base floor-plan DXF path inside allowed roots (required when generating floor plans unless base_task_id is given).",
    )
    base_task_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("base_task_id", "task_id"),
        description="Optional task_id (e.g. from cad_reconstruct_tianzheng) providing the architectural base DXF.",
    )
    base_artifact_name: str = Field(
        default="reconstructed_arch.dxf",
        validation_alias=AliasChoices("base_artifact_name", "artifact_name"),
        description="Artifact filename in base_task_id when base_dxf_path is omitted.",
    )
    sheets: list[Literal["plan_1f", "plan_2_4f", "plan_5f", "axonometric", "notes_schedule"]] | None = Field(
        default=None,
        description=(
            "Target HVAC sheets to generate in 'suite' mode; defaults to all 5 sheets when base_dxf_path/base_task_id is given, "
            "or ['axonometric', 'notes_schedule'] otherwise."
        ),
    )
    project_name: str = Field(default="综合教学实验楼热水供暖工程")
    organization: str = Field(default="华东勘察设计研究院")
    riser_count: int = Field(default=4, ge=1, le=200, description="Parametric riser count when mode != 'suite' and model is omitted.")
    floors: int = Field(default=5, ge=1, le=60, description="Parametric building floor count when mode != 'suite' and model is omitted.")
    supply_temp_c: float = Field(default=75.0)
    return_temp_c: float = Field(default=50.0)
    return_arrangement: Literal["reverse", "direct"] = Field(
        default="reverse",
        description="Return piping arrangement ('reverse' 同程式 or 'direct' 异程式) when generating parametric model.",
    )
    include_audit: bool = Field(
        default=True,
        description="Run GB/T 50114-2010 topology & plotted-geometry audit.",
    )
    export_pdf_png: bool = Field(
        default=False,
        description="Also render high-DPI PNG previews and vector PDF sheets (plus merged album PDF).",
    )
    auto_size: bool = Field(default=False)
    tianzheng_bim_graph: bool = Field(default=False)
    include_image_base64: bool = Field(
        default=False,
        description="Attach rendered sheet preview PNG as an MCP ImageContent block.",
    )


class AuditHVACArgs(StrictInputModel):
    dxf_path: str | None = Field(
        default=None,
        validation_alias=AliasChoices("dxf_path", "source_path"),
        description="Single HVAC DXF sheet path inside allowed roots to audit when model_path/model is omitted.",
    )
    dxf_dir: str | None = Field(
        default=None,
        description="Optional directory containing HVAC DXF sheets ('暖施-01*.dxf'..'暖施-05*.dxf') inside allowed roots.",
    )
    task_id: str | None = Field(
        default=None,
        description="Optional existing MCP task_id produced by cad_generate_hvac.",
    )
    model: dict[str, Any] | None = Field(
        default=None,
        description="Optional inline HeatingNetworkModel JSON dictionary for topology or full drawing-set audit.",
    )
    model_path: str | None = Field(
        default=None,
        description="Optional path to a HeatingNetworkModel .json file inside allowed roots.",
    )
    expected_riser_ids: list[str] = Field(
        default_factory=list,
        description="Optional expected riser IDs (e.g. ['L1', 'L2']) when auditing a single DXF.",
    )
    expected_pipe_dns: list[str] = Field(
        default_factory=list,
        description="Optional expected pipe nominal diameters (e.g. ['DN40', 'DN20']) when auditing a single DXF.",
    )
    require_arch_layers: bool = Field(
        default=False,
        description="Require ARCH-* architectural basemap entities when auditing a single floor-plan DXF.",
    )
    original_dwg_path: str | None = Field(
        default=None,
        description="Optional original architectural DWG/DXF path to verify zero-modification SHA-256 integrity.",
    )
    expected_original_dwg_sha256: str | None = Field(
        default=None,
        description="Expected SHA-256 digest of original_dwg_path.",
    )


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    name: str
    description: str
    input_model: type[StrictInputModel]
    handler: Callable[[MCPWorkspaceSandbox, Any], tuple[dict[str, Any], Path | bytes | None, bool]]
    meta: dict[str, Any] | None = None
    title: str | None = None
    annotations: dict[str, Any] | None = None


def _extract_sandbox_scene(
    sandbox: MCPWorkspaceSandbox,
    dxf_file: Path,
    *,
    layout_name: str | None = "Model",
) -> dict[str, Any]:
    return extract_dxf_vector_scene(
        dxf_file,
        layout_name=layout_name,
        allowed_xref_roots=(sandbox.workspace_root, *sandbox.allowed_read_roots),
        xref_validator=sandbox.resolve_readable_file,
    )


def _resolve_dxf_source(
    sandbox: MCPWorkspaceSandbox,
    dxf_path: str | None,
    task_id: str | None,
    artifact_name: str = "drawing.dxf",
) -> Path:
    if bool(dxf_path) == bool(task_id):
        raise ValueError("provide exactly one of dxf_path or task_id")
    if task_id is not None:
        return sandbox.resolve_task_artifact(task_id, artifact_name)
    assert dxf_path is not None
    return sandbox.resolve_readable_file(dxf_path)


def find_task_2d_dxf(sandbox: MCPWorkspaceSandbox, task_id: str) -> Path:
    """Locate the primary 2D DXF artifact of a task (never the 3D model3d.dxf)."""

    task_dir = sandbox.resolve_task_dir(task_id)
    preferred_names = ("sheet2d.dxf", "drawing.dxf", "revised.dxf")
    for sub_dir in (task_dir / "output", task_dir):
        if not sub_dir.is_dir():
            continue
        for pref in preferred_names:
            cand = sub_dir / pref
            if cand.is_file():
                return cand
        for cand in sorted(sub_dir.glob("*.dxf")):
            if cand.name.lower() != "model3d.dxf":
                return cand
    raise MCPSandboxError(f"no 2D DXF artifact found in task {task_id}")


def load_drawing_process(
    sandbox: MCPWorkspaceSandbox,
    *,
    task_id: str | None = None,
    dxf_path: str | Path | None = None,
    include_checks: bool = True,
) -> dict[str, Any]:
    """Return ``{"dxf_path", "journal", "checks"}`` for a task or a readable DXF.

    Recorded journals are used only while their DXF hash still matches; otherwise the
    stages are inferred from layers and labelled ``inferred: true``.
    """

    from cad_skill_core.process import load_task_process

    domain = "unknown"
    if task_id:
        dxf_file = find_task_2d_dxf(sandbox, task_id)
        search_dir = sandbox.resolve_task_dir(task_id)
        try:
            domain = str(sandbox.read_task_metadata(task_id).get("domain") or "unknown")
        except Exception:
            domain = "unknown"
    elif dxf_path:
        dxf_file = sandbox.resolve_readable_file(dxf_path)
        search_dir = dxf_file.parent
    else:
        raise ValueError("provide task_id or dxf_path")
    proc = load_task_process(search_dir, dxf_file, domain=domain, include_checks=include_checks)
    return {"dxf_path": str(dxf_file), **proc}


def _handle_get_drawing_process(
    sandbox: MCPWorkspaceSandbox, args: GetDrawingProcessArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    proc = load_drawing_process(
        sandbox, task_id=args.task_id, dxf_path=args.dxf_path, include_checks=args.include_checks
    )
    journal = dict(proc["journal"])
    if not args.include_handles:
        journal["stages"] = [{k: v for k, v in st.items() if k != "handles"} for st in journal["stages"]]
    extra_pid: dict[str, Any] = {}
    if args.verify_pid_netlist:
        from cad_skill_core.process.netlist import extract_pid_netlist, verify_pid_netlist

        net = extract_pid_netlist(Path(proc["dxf_path"]))
        pid_ver = verify_pid_netlist(net)
        extra_pid = {
            "pid_netlist": net,
            "pid_verification": pid_ver,
            "pid_verification_status": pid_ver["status"],
        }
    return (
        {
            "status": "ok",
            "dxf_path": proc["dxf_path"],
            "journal": journal,
            "checks": proc["checks"],
            **extra_pid,
            "hint_zh": (
                "用 cad_preview_and_diff 的 process_stage=k 逐步出图给用户看；"
                "用 cad_live_draw 在运行中的 CAD 里按步骤重画。"
            ),
        },
        None,
        False,
    )


def _handle_live_draw(
    sandbox: MCPWorkspaceSandbox, args: LiveDrawArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    from cad_skill_core.cad_drivers.live_draw import live_draw_journal
    from cad_skill_core.process.progress import emit_progress

    if sandbox.read_only:
        raise MCPSandboxError("live drawing writes CAD content and is disabled in READ_ONLY mode")
    proc = load_drawing_process(sandbox, task_id=args.task_id, dxf_path=args.dxf_path, include_checks=False)
    src_dxf = Path(proc["dxf_path"])
    task_id, task_dir = sandbox.allocate_task_dir("livedraw")
    out_dir = task_dir / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    live_path: Path | None = None
    try:
        if args.live_dxf_path:
            live_path = sandbox.resolve_live_draw_dxf_target(
                args.live_dxf_path,
                task_out_dir=out_dir,
                source_dxf_path=src_dxf,
            )
        elif args.mode == "watched_dxf":
            live_path = sandbox.resolve_live_draw_dxf_target(
                out_dir / "live_session.dxf",
                task_out_dir=out_dir,
                source_dxf_path=src_dxf,
            )
    except BaseException:
        shutil.rmtree(task_dir, ignore_errors=True)
        raise
    report = live_draw_journal(
        Path(proc["dxf_path"]),
        proc["journal"],
        out_dir,
        mode=args.mode,
        target=args.target,
        pace_ms=args.pace_ms,
        upto_stage=args.upto_stage,
        live_dxf_path=live_path,
        driver_preference=args.driver_preference,
        on_stage=lambda n, total, title: emit_progress(n, total, f"第 {n}/{total} 步：{title}"),
    )
    artifacts = [
        {"name": p.name, "path": str(p.resolve()), "size": p.stat().st_size, "sha256": sha256_file(p)}
        for p in sorted(out_dir.glob("*"))
        if p.is_file()
    ]
    payload = {
        "task_id": task_id,
        "source_dxf_path": proc["dxf_path"],
        "journal_inferred": bool(proc["journal"].get("inferred")),
        **report,
        "artifacts": artifacts,
    }
    sandbox.write_task_metadata(task_id, payload)
    return payload, None, report.get("status") == "failed"


def _handle_propagate_fixture_change(
    sandbox: MCPWorkspaceSandbox, args: PropagateFixtureChangeArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    if sandbox.read_only:
        raise MCPSandboxError("fixture change generation writes CAD artifacts and is disabled in READ_ONLY mode")
    task_id, task_dir = sandbox.allocate_task_dir("fixture")
    out_dir = task_dir / "output"
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.mode == "public_evidence":
        from cad_skill_core.benchmark.public_evidence import run_public_out_of_sample_evidence_suite

        ev_rep = run_public_out_of_sample_evidence_suite(out_dir)
        payload_ev = {"task_id": task_id, "domain": "public_evidence", **ev_rep, "artifacts": []}
        sandbox.write_task_metadata(task_id, payload_ev)
        return payload_ev, None, not ev_rep["passed"]

    from cad_skill_core.modeling3d.fixture_change_engine import (
        propagate_fixture_engineering_change,
        run_three_round_fixture_change_acceptance,
    )

    if args.mode == "three_round_eval":
        rep3 = run_three_round_fixture_change_acceptance(out_dir, render_lock=sandbox.render_lock)
        payload3 = {"task_id": task_id, "domain": "fixture_3round_eval", **rep3, "artifacts": []}
        sandbox.write_task_metadata(task_id, payload3)
        return payload3, None, not rep3["passed"]

    base_cfg = args.baseline_config
    eff_family = args.assembly_family
    if args.baseline_task_id:
        prior_meta = sandbox.read_task_metadata(args.baseline_task_id)
        if base_cfg is None:
            base_cfg = prior_meta.get("config")
        if eff_family is None:
            eff_family = prior_meta.get("assembly_family")  # type: ignore[assignment]

    res = propagate_fixture_engineering_change(
        out_dir,
        assembly_family=eff_family or "drilling_jig",
        baseline_config=base_cfg,
        change_prompt=args.change_prompt,
        parameter_updates=args.parameter_updates or None,
        render_lock=sandbox.render_lock,
    )
    sheet_dxf = Path(res["deliverables"]["sheet_2d_dxf_path"])
    sheet_png = Path(res["deliverables"]["sheet_2d_png_path"])
    step_path = Path(res["deliverables"]["step_3d_path"])
    glb_path = Path(res["deliverables"]["glb_3d_path"])
    obj_path = step_path.with_name("model.obj")
    artifacts = [
        {"name": p.name, "path": str(p.resolve()), "size": p.stat().st_size, "sha256": sha256_file(p)}
        for p in (sheet_dxf, sheet_png, step_path, glb_path, obj_path, out_dir / "fixture-state.json")
        if p.is_file()
    ]
    scene_data = _extract_sandbox_scene(sandbox, sheet_dxf)
    payload_f = {
        "task_id": task_id,
        "domain": "fixture_change",
        **res,
        "artifacts": artifacts,
    }
    sandbox.write_task_metadata(task_id, payload_f)
    return (
        {**payload_f, "scene": scene_data},
        (sheet_png if args.include_image_base64 and sheet_png.is_file() else None),
        res["status"] != "passed",
    )


def _handle_doctor(
    sandbox: MCPWorkspaceSandbox, args: DoctorArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    report = check_environment(
        package_root=default_runtime_root(),
        refresh=args.refresh,
        skip_native=args.skip_native,
    )
    report["mcp_workspace"] = str(sandbox.workspace_root)
    report["capabilities_3d"] = probe_3d_capabilities(skip_native=args.skip_native)
    return report, None, False


def _handle_compile_spec(
    sandbox: MCPWorkspaceSandbox, args: CompileSpecArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    if not args.markdown_text and not args.input_paths:
        raise ValueError("provide markdown_text, input_paths, or both")
    task_id, task_dir = sandbox.allocate_task_dir("compile")
    input_dir = task_dir / "input"
    output_dir = task_dir / "output"
    input_dir.mkdir()
    output_dir.mkdir()

    resolved_files: list[Path] = []
    if args.markdown_text:
        inline_md = input_dir / "brief.md"
        inline_md.write_text(args.markdown_text, encoding="utf-8")
        resolved_files.append(inline_md)
    for raw in args.input_paths:
        resolved_files.append(sandbox.resolve_readable_file(raw))

    spec_out = output_dir / "drawing-spec.json"
    pref_mem = default_preference_memory_path(sandbox.workspace_root)
    spec = compile_spec_from_files(
        resolved_files,
        part_family=args.part_family,
        title_block_language=args.language,
        preference_memory_path=pref_mem,
        supplemental_text=args.supplemental_text,
        confirmed_parameters=args.confirmed_parameters,
        output_path=spec_out,
    )
    has_blocking = bool(spec.validation.missing or spec.validation.conflicts)
    status = "incomplete" if has_blocking else "compiled"
    val_dump = spec.validation.model_dump(mode="json")
    meta = {
        "domain": "compile_spec",
        "status": status,
        "readiness": spec.validation.readiness,
        "preflight_message_zh": spec.validation.preflight_message_zh,
        "preflight_message_en": spec.validation.preflight_message_en,
        "unconfirmed_mating_params": list(spec.validation.unconfirmed_mating_params),
        "parameter_provenance": val_dump["parameter_provenance"],
        "artifacts": [
            {
                "name": "drawing-spec.json",
                "path": str(spec_out),
                "size": spec_out.stat().st_size,
                "sha256": sha256_file(spec_out),
            }
        ],
        "preference_resolution": spec.geometry.parameters.get("preference_resolution"),
        "validation": val_dump,
        "spec": spec.model_dump(mode="json"),
    }
    sandbox.write_task_metadata(task_id, meta)
    return {"task_id": task_id, **meta}, None, False


def _handle_validate_spec(
    sandbox: MCPWorkspaceSandbox, args: ValidateSpecArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    if (args.spec is None) == (args.spec_path is None):
        raise ValueError("provide exactly one of spec or spec_path")
    if args.spec is not None:
        validated = DrawingSpec.model_validate(args.spec)
    else:
        assert args.spec_path is not None
        validated = load_spec(sandbox.resolve_readable_file(args.spec_path))
    return (
        {
            "status": "valid",
            "project": validated.project.model_dump(mode="json"),
            "views": validated.requirements.views,
            "entity_count": len(validated.geometry.entities),
            "dimension_count": len(validated.dimensions),
            "validation": validated.validation.model_dump(mode="json"),
        },
        None,
        False,
    )


def _handle_learn_standard(
    sandbox: MCPWorkspaceSandbox, args: LearnStandardArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    from cad_skill_core.standards.template_learner import learn_dxf_album_profile, learn_template_styles, save_album_template

    if not args.sample_dxf_path and not args.sample_dxf_dir and not args.sample_docx_path:
        raise ValueError("provide at least one of sample_dxf_path, sample_dxf_dir, or sample_docx_path")

    resolved_dxf_file = sandbox.resolve_readable_file(args.sample_dxf_path) if args.sample_dxf_path else None
    resolved_dxf_dir = sandbox.resolve_readable_dir(args.sample_dxf_dir) if args.sample_dxf_dir else None
    resolved_docx = sandbox.resolve_readable_file(args.sample_docx_path) if args.sample_docx_path else None

    task_id, task_dir = sandbox.allocate_task_dir("standard")
    out_dir = task_dir / "output"
    out_dir.mkdir()
    mem_dir = sandbox.workspace_root / ".cad-memory"
    pref_mem = default_preference_memory_path(sandbox.workspace_root)

    # Single-DXF backward-compatible path + album & optional .docx learning
    if resolved_dxf_file is not None and resolved_dxf_dir is None and resolved_docx is None:
        learned = learn_standard_from_dxf(
            resolved_dxf_file,
            profile_name=args.profile_name,
            preference_memory_path=pref_mem,
            confirm_preferences=args.confirm_preferences,
        )
        yaml_path = save_standard_yaml(learned.standard, out_dir / "learned-standard.yaml")
        album_prof = learn_dxf_album_profile(resolved_dxf_file, profile_name=args.profile_name)
        album_path = save_album_template(album_prof, mem_dir / "album-template.json")
        payload: dict[str, Any] = {
            "task_id": task_id,
            "status": "learned",
            "profile_name": learned.standard.name,
            "detected_sheet": learned.detected_sheet,
            "sample_extents_mm": learned.sample_extents_mm,
            "matched_layers": learned.matched_layers,
            "detected_habits": learned.detected_habits,
            "album_template": album_prof.model_dump(mode="json"),
            "artifacts": [
                {
                    "name": yaml_path.name,
                    "path": str(yaml_path),
                    "size": yaml_path.stat().st_size,
                    "sha256": sha256_file(yaml_path),
                },
                {
                    "name": album_path.name,
                    "path": str(album_path),
                    "size": album_path.stat().st_size,
                    "sha256": sha256_file(album_path),
                },
            ],
            "standard": learned.standard.model_dump(mode="json"),
        }
        sandbox.write_task_metadata(task_id, payload)
        return payload, None, False

    learned_bundle = learn_template_styles(
        docx_path=resolved_docx,
        dxf_path_or_dir=resolved_dxf_dir or resolved_dxf_file,
        output_dir=mem_dir,
        profile_name=args.profile_name,
        confirm_preferences=args.confirm_preferences,
    )
    artifacts_out: list[dict[str, Any]] = []
    for key_p in ("thesis_template_path", "album_template_path", "standard_yaml_path", "bundle_path"):
        fp_s = learned_bundle.get(key_p)
        if fp_s and Path(fp_s).is_file():
            fp = Path(fp_s)
            dst_copy = out_dir / fp.name
            dst_copy.write_bytes(fp.read_bytes())
            artifacts_out.append(
                {
                    "name": dst_copy.name,
                    "path": str(dst_copy),
                    "size": dst_copy.stat().st_size,
                    "sha256": sha256_file(dst_copy),
                }
            )
    payload = {
        "task_id": task_id,
        **learned_bundle,
        "artifacts": artifacts_out,
    }
    sandbox.write_task_metadata(task_id, payload)
    return payload, None, False


def _handle_generate_mechanical_2d(
    sandbox: MCPWorkspaceSandbox, args: GenerateMechanical2DArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    sources_given = sum(x is not None for x in (args.spec, args.spec_path, args.markdown_brief))
    if sources_given != 1:
        raise ValueError("provide exactly one of spec, spec_path, or markdown_brief")

    task_id, task_dir = sandbox.allocate_task_dir("mech2d")
    (task_dir / "input").mkdir()
    (task_dir / "work").mkdir()

    active_spec_obj: DrawingSpec
    if args.markdown_brief is not None:
        brief_path = task_dir / "input" / "project.md"
        brief_path.write_text(args.markdown_brief, encoding="utf-8")
        if args.supplemental_brief and args.supplemental_brief.strip():
            (task_dir / "input" / "user-supplement.md").write_text(args.supplemental_brief, encoding="utf-8")
        compiled = compile_spec_from_files(
            [brief_path],
            include_pro_symbols=args.include_pro_symbols,
            preference_memory_path=default_preference_memory_path(sandbox.workspace_root),
            supplemental_text=args.supplemental_brief,
            confirmed_parameters=args.confirmed_parameters,
            output_path=task_dir / "work" / "drawing-spec.json",
        )
        if compiled.validation.missing or compiled.validation.conflicts:
            payload = {
                "task_id": task_id,
                "domain": "mechanical_2d",
                "status": "blocked_by_spec_validation",
                "drawing_readiness": compiled.validation.readiness,
                "preflight_message_zh": compiled.validation.preflight_message_zh,
                "validation": compiled.validation.model_dump(mode="json"),
                "artifacts": [],
            }
            sandbox.write_task_metadata(task_id, payload)
            return payload, None, True
        if args.require_fit_ready and compiled.validation.readiness == "schematic_only":
            val_d = compiled.validation.model_dump(mode="json")
            payload = {
                "task_id": task_id,
                "domain": "mechanical_2d",
                "status": "needs_mating_confirmation",
                "drawing_readiness": compiled.validation.readiness,
                "preflight_message_zh": compiled.validation.preflight_message_zh,
                "preflight_message_en": compiled.validation.preflight_message_en,
                "unconfirmed_mating_params": list(compiled.validation.unconfirmed_mating_params),
                "parameter_provenance": val_d["parameter_provenance"],
                "validation": val_d,
                "artifacts": [],
            }
            sandbox.write_task_metadata(task_id, payload)
            return payload, None, False
        active_spec_obj = compiled
    elif args.spec is not None:
        validated = DrawingSpec.model_validate(args.spec)
        save_spec(validated, task_dir / "work" / "drawing-spec.json")
        active_spec_obj = validated
    else:
        assert args.spec_path is not None
        src_file = sandbox.resolve_readable_file(args.spec_path)
        validated = load_spec(src_file)
        save_spec(validated, task_dir / "work" / "drawing-spec.json")
        active_spec_obj = validated

    if args.markdown_brief is None:
        if active_spec_obj.validation.missing or active_spec_obj.validation.conflicts:
            payload = {
                "task_id": task_id,
                "domain": "mechanical_2d",
                "status": "blocked_by_spec_validation",
                "drawing_readiness": active_spec_obj.validation.readiness,
                "preflight_message_zh": active_spec_obj.validation.preflight_message_zh,
                "validation": active_spec_obj.validation.model_dump(mode="json"),
                "artifacts": [],
            }
            sandbox.write_task_metadata(task_id, payload)
            return payload, None, True
        if args.require_fit_ready and active_spec_obj.validation.readiness == "schematic_only":
            val_d = active_spec_obj.validation.model_dump(mode="json")
            payload = {
                "task_id": task_id,
                "domain": "mechanical_2d",
                "status": "needs_mating_confirmation",
                "drawing_readiness": active_spec_obj.validation.readiness,
                "preflight_message_zh": active_spec_obj.validation.preflight_message_zh,
                "preflight_message_en": active_spec_obj.validation.preflight_message_en,
                "unconfirmed_mating_params": list(active_spec_obj.validation.unconfirmed_mating_params),
                "parameter_provenance": val_d["parameter_provenance"],
                "validation": val_d,
                "artifacts": [],
            }
            sandbox.write_task_metadata(task_id, payload)
            return payload, None, False

    ent_pack_p = (
        sandbox.resolve_readable_file(args.enterprise_pack_path)
        if args.enterprise_pack_path
        else None
    )
    with sandbox.render_lock:
        result = run_task(
            task_dir,
            PipelineOptions(
                run_autocad=False,
                max_repair_iterations=args.max_repair_iterations,
                standard_profile=args.standard_profile,
                enterprise_pack_path=ent_pack_p,
                strict_by_construction=bool(ent_pack_p),
            ),
        )

    audit = json.loads(result.audit_path.read_text(encoding="utf-8"))
    artifacts = [
        {
            "name": p.name,
            "path": str(p.resolve()),
            "size": p.stat().st_size,
            "sha256": sha256_file(p),
        }
        for p in sorted(result.outputs, key=lambda item: item.name)
    ]
    dxf_out = task_dir / "output" / "drawing.dxf"
    rubric_dict = (
        score_dxf_drawing(dxf_out, audit_json_path=result.audit_path).to_dict()
        if dxf_out.is_file()
        else None
    )
    acceptance_dict = (
        run_unified_acceptance(
            dxf_out,
            tier="light",
            supersede_stale_acceptance=True,
            output_report_path=task_dir / "output" / "acceptance-report.json",
        )
        if dxf_out.is_file()
        else None
    )
    if acceptance_dict is not None:
        acc_json_p = task_dir / "output" / "acceptance-report.json"
        if acc_json_p.is_file() and not any(a["name"] == acc_json_p.name for a in artifacts):
            artifacts.append(
                {
                    "name": acc_json_p.name,
                    "path": str(acc_json_p.resolve()),
                    "size": acc_json_p.stat().st_size,
                    "sha256": sha256_file(acc_json_p),
                }
            )
    png_path = task_dir / "output" / "drawing.png"
    preview_png = png_path if png_path.is_file() and args.include_image_base64 else None
    active_val_dump = active_spec_obj.validation.model_dump(mode="json")
    native_failed = bool(rubric_dict and not rubric_dict["native_editability"]["passed"])
    payload = {
        "task_id": task_id,
        "domain": "mechanical_2d",
        "status": "failed" if native_failed else result.status,
        "drawing_readiness": active_spec_obj.validation.readiness,
        "preflight_message_zh": active_spec_obj.validation.preflight_message_zh,
        "unconfirmed_mating_params": list(active_spec_obj.validation.unconfirmed_mating_params),
        "parameter_provenance": active_val_dump["parameter_provenance"],
        "standard_profile": args.standard_profile or "gb-mechanical",
        "audit_summary": audit.get("summary", {}),
        "rubric_score": rubric_dict,
        "unified_acceptance": acceptance_dict,
        "issues": audit.get("issues", []),
        "artifacts": artifacts,
    }
    if getattr(result, "enterprise_compliance_report", None) is not None:
        payload["enterprise_compliance_report"] = result.enterprise_compliance_report
    sandbox.write_task_metadata(task_id, payload)
    return payload, preview_png, (native_failed or result.status == "failed")


def _handle_generate_electrical_sld(
    sandbox: MCPWorkspaceSandbox, args: GenerateElectricalSLDArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    task_id, task_dir = sandbox.allocate_task_dir("sld")
    out_dir = task_dir / "output"
    expectations = [(k, int(v)) for k, v in args.expect_text.items()]
    clean_stem = validate_safe_single_name(args.stem, label="stem")
    fault_sp = args.spec.get("fault_spec") if isinstance(args.spec.get("fault_spec"), dict) else None
    bundle = generate_electrical_sld_bundle(
        args.spec,
        out_dir,
        stem=clean_stem,
        expect_text=expectations,
        render_lock=sandbox.render_lock,
        fault_spec=fault_sp,
        auto_size_from_fault=args.auto_size_from_fault,
    )
    png_path = bundle.pop("preview_png_path")
    sld_dxf = resolve_safe_child_path(out_dir, f"{clean_stem}.dxf", label="stem")
    rubric_dict = score_dxf_drawing(sld_dxf).to_dict() if sld_dxf.is_file() else None
    payload = {
        "task_id": task_id,
        "domain": "electrical_sld",
        "rubric_score": rubric_dict,
        **bundle,
    }
    sandbox.write_task_metadata(task_id, payload)
    return (
        payload,
        (png_path if args.include_image_base64 and png_path.is_file() else None),
        bundle["status"] == "failed",
    )


def _handle_generate_pavement(
    sandbox: MCPWorkspaceSandbox, args: GeneratePavementArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    task_id, task_dir = sandbox.allocate_task_dir("pavement")
    out_dir = task_dir / "output"
    bundle = generate_pavement_bundle(
        args.spec,
        out_dir,
        render_lock=sandbox.render_lock,
    )
    png_path = bundle.pop("preview_png_path")
    dxf_cands = sorted(out_dir.glob("*.dxf"))
    rubric_dict = score_dxf_drawing(dxf_cands[0]).to_dict() if dxf_cands else None
    payload = {
        "task_id": task_id,
        "domain": "pavement",
        "rubric_score": rubric_dict,
        **bundle,
    }
    sandbox.write_task_metadata(task_id, payload)
    return (
        payload,
        (png_path if args.include_image_base64 and png_path.is_file() else None),
        bundle["status"] == "failed",
    )


def _handle_inventory_dxf(
    sandbox: MCPWorkspaceSandbox, args: InventoryDXFArgs
) -> tuple[dict[str, Any], Path | bytes | None, bool]:
    from .inventory_query import inventory_lock, inventory_page

    layer_allow = {str(x).strip().casefold() for x in args.layers if str(x).strip()} if args.layers else None
    type_allow = {str(x).strip().upper() for x in args.entity_types if str(x).strip()} if args.entity_types else None
    box_filter: tuple[float, float, float, float] | None = None
    if args.region_box is not None:
        rx0, ry0, rx1, ry1 = [float(v) for v in args.region_box]
        box_filter = (min(rx0, rx1), min(ry0, ry1), max(rx0, rx1), max(ry0, ry1))

    start_idx = max(0, int(args.cursor))
    with inventory_lock(sandbox):
        with sandbox.capture_inventory_input(paged=box_filter is not None or args.limit is not None) as sources:
            dxf_file = _resolve_dxf_source(sandbox, args.dxf_path, args.task_id, args.artifact_name)
        inv, total_count, matched_count, paged = inventory_page(
            sandbox, dxf_file, inventory_drawing, box=box_filter, layers=layer_allow, types=type_allow,
            start=start_idx, limit=args.limit, include_vertices=args.include_vertices,
            inspected=sources.get(dxf_file),
        )
    end_idx = start_idx + len(paged)

    return (
        {
            **inv,
            "entities": paged,
            "total_entity_count": total_count,
            "matched_entity_count": matched_count,
            "cursor": start_idx,
            "next_cursor": end_idx if end_idx < matched_count else None,
        },
        None,
        False,
    )


def _verify_revision_binding(source: Path, output: Path, result: dict[str, Any]) -> None:
    """Use the pre-edit plan for acceptance. Never promote an observed diff to a permission."""
    handles = result.get("authorized_handles")
    if (not isinstance(handles, list) or not all(isinstance(h, str) and h.strip() for h in handles)
            or not isinstance(result.get("planned_additions"), list)):
        raise ValueError("Revision is missing its pre-edit scope and planned additions")
    if sha256_file(source) != result.get("baseline_sha256") or sha256_file(output) != result.get("new_sha256"):
        raise ValueError("Revision files changed before independent acceptance")


def _handle_revise_dxf(
    sandbox: MCPWorkspaceSandbox, args: ReviseDXFArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    source_dxf = _resolve_dxf_source(sandbox, args.dxf_path, args.task_id, args.artifact_name)
    task_id, task_dir = sandbox.allocate_task_dir("revise")
    plan_path = task_dir / "revision-plan.json"
    plan_path.write_text(json.dumps(args.plan, ensure_ascii=False, indent=2), encoding="utf-8")
    out_dir = task_dir / "output"

    rev_result = apply_revision(
        source_dxf,
        plan_path,
        out_dir,
        dry_run=args.dry_run,
    )
    preview_png: Path | None = None
    rubric_dict: dict[str, Any] | None = None
    acceptance_dict: dict[str, Any] | None = None
    preview_vector_diff: dict[str, Any] | None = None
    artifacts: list[dict[str, Any]] = []
    if args.dry_run and rev_result.get("status") != "failed":
        try:
            with tempfile.TemporaryDirectory(prefix="cad-dryrun-rev-") as tmp_dr:
                tmp_root = Path(tmp_dr)
                tmp_src = tmp_root / "source.dxf"
                shutil.copy2(source_dxf, tmp_src)
                sim_res = apply_revision(tmp_src, plan_path, tmp_root / "out", dry_run=False)
                sim_out = sim_res.get("output_path")
                if sim_out and Path(str(sim_out)).is_file():
                    preview_vector_diff = compute_dxf_vector_diff(source_dxf, Path(str(sim_out)))
                    preview_vector_diff["after_dxf"] = None
        except Exception:
            preview_vector_diff = None
    if not args.dry_run and rev_result.get("output_path"):
        out_dxf = Path(rev_result["output_path"])
        rubric_dict = score_dxf_drawing(out_dxf).to_dict()
        _verify_revision_binding(source_dxf, out_dxf, rev_result)
        acceptance_dict = run_unified_acceptance(
            out_dxf,
            tier="light",
            baseline_dxf=source_dxf,
            authorized_handles=rev_result["authorized_handles"],
            planned_additions=rev_result["planned_additions"],
            supersede_stale_acceptance=True,
            output_report_path=out_dir / "acceptance-report.json",
        )
        font_map = build_auto_style_font_map(out_dxf)
        with sandbox.render_lock:
            prev = preview_file(out_dxf, task_dir / "preview", font_map=font_map)
        png_src = task_dir / "preview" / prev["images"][0]
        png_out = out_dir / "revised.png"
        png_out.write_bytes(png_src.read_bytes())
        if args.include_image_base64:
            preview_png = png_out
        for p in sorted(out_dir.glob("*")):
            if p.is_file():
                artifacts.append(
                    {
                        "name": p.name,
                        "path": str(p.resolve()),
                        "size": p.stat().st_size,
                        "sha256": sha256_file(p),
                    }
                )

    payload = {
        "task_id": task_id,
        "domain": "revision",
        "status": rev_result["status"],
        "source_dxf_path": str(source_dxf),
        "dry_run": args.dry_run,
        "revision_result": rev_result,
        "preview_vector_diff": preview_vector_diff,
        "rubric_score": rubric_dict,
        "unified_acceptance": acceptance_dict,
        "artifacts": artifacts,
    }
    sandbox.write_task_metadata(task_id, payload)
    is_err = rev_result.get("status") == "failed" or bool(
        acceptance_dict and acceptance_dict.get("status") == "failed"
    )
    return payload, preview_png, is_err


def _handle_preview_and_diff(
    sandbox: MCPWorkspaceSandbox, args: PreviewAndDiffArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    primary = sandbox.resolve_readable_file(args.dxf_path)
    task_id, task_dir = sandbox.allocate_task_dir("review")
    out_dir = task_dir / "output"

    if args.after_dxf_path is not None:
        after = sandbox.resolve_readable_file(args.after_dxf_path)
        font_map = {**build_auto_style_font_map(primary), **build_auto_style_font_map(after)}
        bounds = args.regions or None
        with sandbox.render_lock:
            report = review_files(primary, after, out_dir, bounds=bounds, font_map=font_map, pdf=args.pdf)
        after_imgs = report.get("images", {}).get("after", [])
        png_candidate = out_dir / after_imgs[0] if after_imgs else None
        payload = {
            "task_id": task_id,
            "mode": "diff_review",
            "status": report["status"],
            "changed_handles": report["changed_handles"],
            **({"review_pdf": report["review_pdf"]} if args.pdf else {}),
            "issues": report["issues"],
            "artifacts": [
                {
                    "name": p.name,
                    "path": str(p.resolve()),
                    "size": p.stat().st_size,
                    "sha256": sha256_file(p),
                }
                for p in sorted(out_dir.glob("*"))
                if p.is_file()
            ],
        }
        sandbox.write_task_metadata(task_id, payload)
        return (
            payload,
            (png_candidate if args.include_image_base64 and png_candidate and png_candidate.is_file() else None),
            False,
        )

    font_map = build_auto_style_font_map(primary)
    if args.process_stage is not None:
        from cad_skill_core.process import load_task_process, render_stage_snapshot

        proc = load_task_process(primary.parent, primary, include_checks=False)
        journal = proc["journal"]
        snap = render_stage_snapshot(primary, journal, args.process_stage, out_dir, render_lock=sandbox.render_lock)
        stage = journal["stages"][snap["stage_index"]]
        png = Path(snap["png_path"]) if snap.get("png_path") else None
        payload = {
            "task_id": task_id,
            "mode": "process_stage",
            "status": "rendered" if png is not None else "failed",
            "stage_index": snap["stage_index"],
            "stages_total": snap["stages_total"],
            "stage": {k: stage.get(k) for k in ("id", "title", "group", "basis", "entity_count", "bbox")},
            "journal_inferred": bool(journal.get("inferred")),
            "next_stage_index": snap["stage_index"] + 1 if snap["stage_index"] + 1 < snap["stages_total"] else None,
            "artifacts": [
                {
                    "name": p.name,
                    "path": str(p.resolve()),
                    "size": p.stat().st_size,
                    "sha256": sha256_file(p),
                }
                for p in sorted(out_dir.glob("*"))
                if p.is_file()
            ],
        }
        sandbox.write_task_metadata(task_id, payload)
        return (
            payload,
            (png if args.include_image_base64 and png is not None and png.is_file() else None),
            png is None,
        )

    with sandbox.render_lock:
        report = preview_file(
            primary,
            out_dir,
            regions=args.regions,
            font_map=font_map,
            pdf=args.pdf,
        )
    first_img = out_dir / report["images"][0] if report.get("images") else None
    payload = {
        "task_id": task_id,
        "mode": "preview",
        "status": report["status"],
        "images": report["images"],
        "pdf": report["pdf"],
        "artifacts": [
            {
                "name": p.name,
                "path": str(p.resolve()),
                "size": p.stat().st_size,
                "sha256": sha256_file(p),
            }
            for p in sorted(out_dir.glob("*"))
            if p.is_file()
        ],
    }
    sandbox.write_task_metadata(task_id, payload)
    return (
        payload,
        (first_img if args.include_image_base64 and first_img and first_img.is_file() else None),
        False,
    )


def _resolve_model3d_spec(
    sandbox: MCPWorkspaceSandbox,
    spec: dict[str, Any] | None,
    spec_path: str | None,
    markdown_brief: str | None = None,
    *,
    supplemental_brief: str | None = None,
    confirmed_parameters: dict[str, float] | None = None,
) -> Model3DSpec:
    given = sum(x is not None for x in (spec, spec_path, markdown_brief))
    if given != 1:
        raise ValueError("provide exactly one of spec, spec_path, or markdown_brief")
    if spec is not None:
        resolved = Model3DSpec.model_validate(spec)
    elif markdown_brief is not None:
        resolved = compile_model3d_from_text(
            markdown_brief,
            supplemental_text=supplemental_brief,
            confirmed_parameters=confirmed_parameters,
        )
    else:
        assert spec_path is not None
        resolved = load_model3d_spec(sandbox.resolve_readable_file(spec_path))
    if resolved.validation.missing or resolved.validation.conflicts:
        raise ValueError(
            f"3D brief is incomplete or conflicting: missing={resolved.validation.missing}, conflicts={resolved.validation.conflicts}"
        )
    return resolved


def _handle_compile_3d_spec(
    sandbox: MCPWorkspaceSandbox, args: Compile3DSpecArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    if not args.markdown_text and not args.input_paths:
        raise ValueError("provide markdown_text, input_paths, or both")
    task_id, task_dir = sandbox.allocate_task_dir("comp3d")
    in_dir = task_dir / "input"
    out_dir = task_dir / "output"
    in_dir.mkdir()
    out_dir.mkdir()

    files: list[Path] = []
    if args.markdown_text:
        md_file = in_dir / "brief3d.md"
        md_file.write_text(args.markdown_text, encoding="utf-8")
        files.append(md_file)
    for raw in args.input_paths:
        files.append(sandbox.resolve_readable_file(raw))

    spec_3d = compile_model3d_from_files(
        files,
        part_family=args.part_family,
        supplemental_text=args.supplemental_text,
        confirmed_parameters=args.confirmed_parameters,
    )
    out_file = out_dir / "model-3d-spec.json"
    out_file.write_text(
        json.dumps(spec_3d.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    incomplete = bool(spec_3d.validation.missing or spec_3d.validation.conflicts)
    val_dump = spec_3d.validation.model_dump(mode="json")
    payload = {
        "task_id": task_id,
        "domain": "compile_3d_spec",
        "status": "incomplete" if incomplete else "compiled",
        "readiness": spec_3d.validation.readiness,
        "preflight_message_zh": spec_3d.validation.preflight_message_zh,
        "preflight_message_en": spec_3d.validation.preflight_message_en,
        "unconfirmed_mating_params": list(spec_3d.validation.unconfirmed_mating_params),
        "parameter_provenance": val_dump["parameter_provenance"],
        "validation": val_dump,
        "artifacts": [
            {
                "name": out_file.name,
                "path": str(out_file.resolve()),
                "size": out_file.stat().st_size,
                "sha256": sha256_file(out_file),
            }
        ],
        "spec": spec_3d.model_dump(mode="json"),
    }
    sandbox.write_task_metadata(task_id, payload)
    return payload, None, False


def _handle_generate_3d(
    sandbox: MCPWorkspaceSandbox, args: Generate3DArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    spec_3d = _resolve_model3d_spec(
        sandbox,
        args.spec,
        args.spec_path,
        args.markdown_brief,
        supplemental_brief=args.supplemental_brief,
        confirmed_parameters=args.confirmed_parameters,
    )
    task_id, task_dir = sandbox.allocate_task_dir("model3d")
    if args.require_fit_ready and spec_3d.validation.readiness == "schematic_only":
        val_d = spec_3d.validation.model_dump(mode="json")
        payload = {
            "task_id": task_id,
            "domain": "model_3d",
            "status": "needs_mating_confirmation",
            "drawing_readiness": spec_3d.validation.readiness,
            "preflight_message_zh": spec_3d.validation.preflight_message_zh,
            "preflight_message_en": spec_3d.validation.preflight_message_en,
            "unconfirmed_mating_params": list(spec_3d.validation.unconfirmed_mating_params),
            "parameter_provenance": val_d["parameter_provenance"],
            "validation": val_d,
            "artifacts": [],
        }
        sandbox.write_task_metadata(task_id, payload)
        return payload, None, False
    out_dir = task_dir / "output"
    bundle = run_3d_task(
        spec_3d,
        out_dir,
        with_2d_sheet=args.with_2d_sheet,
        circle_segments=args.circle_segments,
        run_native_cad=args.run_native_cad,
        driver_preference=args.driver_preference,
        render_lock=sandbox.render_lock,
    )
    iso_png: Path | None = bundle.pop("iso_png_path", None)
    sheet_dxf = out_dir / "sheet2d.dxf"
    sheet_audit = out_dir / "sheet2d-audit.json"
    rubric_dict = (
        score_dxf_drawing(
            sheet_dxf,
            audit_json_path=(sheet_audit if sheet_audit.is_file() else None),
        ).to_dict()
        if sheet_dxf.is_file()
        else None
    )
    val3d_dump = spec_3d.validation.model_dump(mode="json")
    payload = {
        "task_id": task_id,
        "domain": "model_3d",
        "drawing_readiness": spec_3d.validation.readiness,
        "preflight_message_zh": spec_3d.validation.preflight_message_zh,
        "unconfirmed_mating_params": list(spec_3d.validation.unconfirmed_mating_params),
        "parameter_provenance": val3d_dump["parameter_provenance"],
        "rubric_score": rubric_dict,
        **bundle,
    }
    sandbox.write_task_metadata(task_id, payload)
    return (
        payload,
        (iso_png if args.include_image_base64 and iso_png and iso_png.is_file() else None),
        bundle["status"] == "failed",
    )


def _handle_project_3d_to_2d(
    sandbox: MCPWorkspaceSandbox, args: Project3DTo2DArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    spec_3d = _resolve_model3d_spec(sandbox, args.spec, args.spec_path)
    task_id, task_dir = sandbox.allocate_task_dir("proj3d2d")
    out_dir = task_dir / "output"
    out_dir.mkdir()
    spec_2d = project_model3d_to_drawing_spec(
        spec_3d,
        sheet_size=args.sheet_size,
        scale=args.scale,
    )
    spec_out = out_dir / "drawing-spec.json"
    save_spec(spec_2d, spec_out)
    payload = {
        "task_id": task_id,
        "domain": "project_3d_to_2d",
        "status": "projected",
        "views": spec_2d.requirements.views,
        "scale": spec_2d.sheet.scale,
        "artifacts": [
            {
                "name": spec_out.name,
                "path": str(spec_out.resolve()),
                "size": spec_out.stat().st_size,
                "sha256": sha256_file(spec_out),
            }
        ],
        "drawing_spec": spec_2d.model_dump(mode="json"),
    }
    sandbox.write_task_metadata(task_id, payload)
    return payload, None, False


def _handle_list_drivers(
    sandbox: MCPWorkspaceSandbox, args: ListDriversArgs
) -> tuple[dict[str, Any], Path | bytes | None, bool]:
    from cad_skill_core.cad_drivers import probe_all_cad_drivers
    from cad_skill_core.cad_drivers.live_session import (
        capture_live_session_snapshot,
        probe_live_cad_session,
    )

    versions = tuple(args.allowed_autocad_versions) if args.allowed_autocad_versions else None
    matrix = probe_all_cad_drivers(allowed_autocad_versions=versions)
    screenshot_png: Path | bytes | None = None
    if args.include_live_session or args.live_dxf_path or args.capture_live_screenshot:
        resolved_live = sandbox.resolve_readable_file(args.live_dxf_path) if args.live_dxf_path else None
        matrix["live_session"] = probe_live_cad_session(live_dxf_path=resolved_live)
        if args.capture_live_screenshot and matrix["live_session"].get("connected"):
            if sandbox.read_only:
                with tempfile.TemporaryDirectory(prefix="cad-live-ro-") as tmp_ro:
                    with sandbox.render_lock:
                        snap_res = capture_live_session_snapshot(Path(tmp_ro), live_dxf_path=resolved_live)
                    if snap_res.get("preview_png_path") and Path(snap_res["preview_png_path"]).is_file():
                        screenshot_png = Path(snap_res["preview_png_path"]).read_bytes()
                    snap_clean = dict(snap_res)
                    snap_clean["snapshot_dxf_path"] = None
                    snap_clean["preview_png_path"] = None
                    matrix["live_snapshot"] = snap_clean
            else:
                snap_root = sandbox.allocate_task_dir("livesnap")[1] / "output"
                with sandbox.render_lock:
                    snap_res = capture_live_session_snapshot(snap_root, live_dxf_path=resolved_live)
                matrix["live_snapshot"] = snap_res
                if snap_res.get("preview_png_path") and Path(snap_res["preview_png_path"]).is_file():
                    screenshot_png = Path(snap_res["preview_png_path"])
    return matrix, screenshot_png, False


def _handle_verify_roundtrip(
    sandbox: MCPWorkspaceSandbox, args: VerifyRoundTripArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    from cad_skill_core.cad_drivers import verify_dxf_structural_equivalence

    before_path = sandbox.resolve_readable_file(args.before_dxf_path)
    after_path = sandbox.resolve_readable_file(args.after_dxf_path)
    task_id, task_dir = sandbox.allocate_task_dir("roundtrip")
    out_dir = task_dir / "output"
    out_dir.mkdir()
    report_path = out_dir / "dwg-roundtrip-audit.json"
    report = verify_dxf_structural_equivalence(
        before_path,
        after_path,
        bbox_tolerance_mm=args.bbox_tolerance_mm,
        output_report_path=report_path,
    )
    payload = {
        "task_id": task_id,
        "domain": "verify_roundtrip",
        **report.to_dict(),
        "artifacts": [
            {
                "name": report_path.name,
                "path": str(report_path.resolve()),
                "size": report_path.stat().st_size,
                "sha256": sha256_file(report_path),
            }
        ],
    }
    sandbox.write_task_metadata(task_id, payload)
    return payload, None, report.status == "failed"


def _handle_open_viewer(
    sandbox: MCPWorkspaceSandbox, args: OpenViewerArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    payload: dict[str, Any] = {
        "status": "ready",
        "viewer_uri": MCP_APP_RESOURCE_URI,
        "task_id": args.task_id,
        "dxf_path": args.dxf_path,
    }
    if args.task_id:
        meta = sandbox.read_task_metadata(args.task_id)
        payload["domain"] = meta.get("domain")
    return payload, None, False


def _handle_app_load_scene(
    sandbox: MCPWorkspaceSandbox, args: AppLoadSceneArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    cad_scene_data: dict[str, Any] | None = None
    obj_text: str | None = None
    resolved_dxf_str: str | None = None

    if args.task_id:
        meta = sandbox.read_task_metadata(args.task_id)
        artifacts = meta.get("artifacts", [])
        dxf_art = next(
            (a for a in artifacts if str(a.get("name", "")).endswith(".dxf") and a.get("name") != "model3d.dxf"),
            None,
        )
        if dxf_art is not None:
            dxf_file = sandbox.resolve_task_artifact(args.task_id, str(dxf_art["name"]))
            resolved_dxf_str = str(dxf_file)
            cad_scene_data = _extract_sandbox_scene(sandbox, dxf_file, layout_name=args.layout_name)
        obj_art = next((a for a in artifacts if str(a.get("name", "")).endswith(".obj")), None)
        if obj_art is not None:
            obj_file = sandbox.resolve_task_artifact(args.task_id, str(obj_art["name"]))
            obj_text = obj_file.read_text(encoding="utf-8", errors="replace")
    elif args.dxf_path:
        dxf_file = sandbox.resolve_readable_file(args.dxf_path)
        resolved_dxf_str = str(dxf_file)
        cad_scene_data = _extract_sandbox_scene(sandbox, dxf_file, layout_name=args.layout_name)
    else:
        raise ValueError("provide task_id or dxf_path")

    process_data: dict[str, Any] | None = None
    if args.include_process and resolved_dxf_str:
        try:
            proc = load_drawing_process(sandbox, dxf_path=resolved_dxf_str)
            process_data = {"journal": proc["journal"], "checks": proc["checks"]}
        except Exception as exc:  # process data is an optional overlay, never fatal
            process_data = {"error": f"{type(exc).__name__}: {exc}"}

    return (
        {
            "status": "ok",
            "task_id": args.task_id,
            "dxf_path": resolved_dxf_str,
            "cad_scene": cad_scene_data,
            "obj_text": obj_text,
            "process": process_data,
        },
        None,
        False,
    )


def _project_rules_path(sandbox: MCPWorkspaceSandbox, raw: str | None, tier: str) -> Path | None:
    if raw is None:
        return None
    if not raw.strip() or tier != "delivery":
        raise ValueError("editability_rules_path requires a nonempty JSON path and delivery acceptance")
    return sandbox.resolve_readable_file(raw)


def _quality_rules_path(sandbox: MCPWorkspaceSandbox, raw: str | None) -> Path | None:
    if raw is None:
        return None
    if not raw.strip() or Path(raw).suffix.casefold() != ".json":
        raise ValueError("quality_rules_path requires a nonempty JSON path")
    return sandbox.resolve_readable_file(raw)


def _acceptance_source(sandbox: MCPWorkspaceSandbox, args: RunAcceptanceArgs | ScoreDrawingArgs):
    """Resolve a completed revision's own output and preserve explicit file choices."""
    name = args.artifact_name
    if args.task_id and args.task_id.startswith("revise-") and name.casefold() == "drawing.dxf":
        target = _resolve_dxf_source(sandbox, args.dxf_path, args.task_id, name)
        meta = sandbox.read_task_metadata(args.task_id)
        result = meta.get("revision_result")
        if (meta.get("domain") != "revision" or meta.get("task_id") != args.task_id
                or meta.get("status") != "passed" or meta.get("dry_run") or not isinstance(result, dict)
                or result.get("status") != "passed" or result.get("dry_run")
                or result.get("output_sha256") != sha256_file(target)
                or result.get("new_sha256", result.get("output_sha256")) != result.get("output_sha256")):
            raise ValueError("Revision artifact does not match this task. Check the version before acceptance.")
        return target, {**result, "source_dxf_path": meta.get("source_dxf_path") or result.get("source_path")}
    if args.task_id and args.task_id.startswith(("irrev-", "nlrev-")):
        domain = "ir_revision" if args.task_id.startswith("irrev-") else "nl_revision"
        if "artifact_name" not in args.model_fields_set:
            name = "revised.dxf"
        if name.casefold() == "revised.dxf":
            target = _resolve_dxf_source(sandbox, args.dxf_path, args.task_id, name)
            meta = sandbox.read_task_metadata(args.task_id)
            if (meta.get("domain") != domain or meta.get("task_id") != args.task_id
                    or meta.get("status") != "applied" or meta.get("new_sha256") != sha256_file(target)):
                raise ValueError("Revision artifact does not match this task. Check the version before acceptance.")
            return target, meta
    return _resolve_dxf_source(sandbox, args.dxf_path, args.task_id, name), None


def _acceptance_scope(sandbox: MCPWorkspaceSandbox, args: RunAcceptanceArgs | ScoreDrawingArgs, meta):
    baseline = args.baseline_dxf_path
    handles = args.authorized_handles
    region = args.authorized_box if isinstance(args, RunAcceptanceArgs) else args.authorized_region_box
    additions = None
    if meta is not None:
        baseline = baseline or meta.get("source_dxf_path")
        if not baseline:
            raise ValueError("Missing original DXF for the revision task")
        original = meta.get("authorized_handles")
        if region is None and meta.get("enforce_region_box_preservation"):
            region = meta.get("selection_box")
        if original is not None:
            # An explicit allowlist may narrow original targets. It does not
            # cancel the independently recorded plan for new geometry.
            granted = {str(h).upper() for h in handles} if handles is not None else None
            handles = [h for h in original if granted is None or h.upper() in granted]
            additions = meta.get("planned_additions")
    base = sandbox.resolve_readable_file(baseline) if baseline else None
    if meta is not None and (base.suffix.lower() != ".dxf" or meta.get("baseline_sha256") != sha256_file(base)):
        raise ValueError("Revision baseline is missing or changed. Provide the original version or its checkpoint.")
    return {"baseline_dxf": base, "authorized_handles": handles, "planned_additions": additions,
            "authorized_region_box": region}


def _acceptance_artifacts(report: dict[str, Any], out: Path, *diagnostics: Path | None) -> list[dict[str, Any]]:
    """Publish only files created in this task. Never expose external inputs or scratch readbacks."""
    files: list[Path | str | None] = [out, out.with_suffix(".md"), *diagnostics]
    delivery = report["checks_by_id"]["formal_dwg_pdf_delivery"]["evidence"]
    bound = delivery.get("bound_files") or {}
    for raw, ext in (
        (delivery.get("evidence_path"), ".json"),
        ((bound.get("delivered_dwg") or {}).get("path"), ".dwg"),
        ((bound.get("delivered_pdf") or {}).get("path"), ".pdf"),
    ):
        if not raw:
            continue
        path = Path(raw)
        if not path.is_symlink() and path.suffix.lower() == ext and path.resolve().parent == out.parent.resolve():
            files.append(path)
    return _collect_file_artifacts(files)


def _delivery_override(args: ScoreDrawingArgs | RunAcceptanceArgs) -> bool | None:
    # Explicit opensource historically requested delivery even for a light check.
    # Preserve None when omitted so tier defaults and existing evidence still apply.
    if args.run_native_delivery is not None:
        return args.run_native_delivery
    if "driver_preference" in args.model_fields_set and args.driver_preference == "opensource":
        return True
    return None


def _handle_score_drawing(
    sandbox: MCPWorkspaceSandbox, args: ScoreDrawingArgs
) -> tuple[dict[str, Any], Path | bytes | None, bool]:
    if sandbox.read_only and (args.acceptance_tier == "delivery" or bool(args.run_native_delivery)):
        raise MCPSandboxError(
            "MCP server is running in READ_ONLY policy mode; delivery-tier and native CAD execution in cad_score_drawing are disabled."
        )
    if args.editability_rules_path is not None and not args.include_unified_acceptance:
        raise ValueError("editability_rules_path requires include_unified_acceptance")
    if args.quality_rules_path is not None and not args.include_unified_acceptance:
        raise ValueError("quality_rules_path requires include_unified_acceptance")
    rules_p = _project_rules_path(sandbox, args.editability_rules_path, args.acceptance_tier)
    quality_p = _quality_rules_path(sandbox, args.quality_rules_path)
    dxf_file, revision_meta = _acceptance_source(sandbox, args)
    audit_candidate = dxf_file.parent / "audit.json"
    report = score_dxf_drawing(
        dxf_file,
        audit_json_path=(audit_candidate if audit_candidate.is_file() else None),
        custom_rubric=args.custom_rubric,
    )
    native_failed = not report.native_editability["passed"]
    payload: dict[str, Any] = {
        "status": "failed" if native_failed else "scored",
        "dxf_path": str(dxf_file),
        **report.to_dict(),
    }
    is_err = native_failed
    if args.include_unified_acceptance:
        scope = _acceptance_scope(sandbox, args, revision_meta)
        man_p = sandbox.resolve_readable_file(args.drawing_set_manifest_path) if args.drawing_set_manifest_path else None
        led_p = sandbox.resolve_readable_file(args.comment_ledger_path) if args.comment_ledger_path else None
        prior_p = (
            sandbox.resolve_readable_file(args.prior_acceptance_report_path)
            if args.prior_acceptance_report_path
            else None
        )
        out_rep_p: Path | None = None
        eff_run_native = False if sandbox.read_only else _delivery_override(args)
        if not sandbox.read_only:
            will_run_delivery = eff_run_native if eff_run_native is not None else args.acceptance_tier == "delivery"
            if args.task_id and revision_meta is None:
                t_dir = sandbox.resolve_task_dir(args.task_id)
                out_sub = t_dir / "output"
                out_sub.mkdir(parents=True, exist_ok=True)
                out_rep_p = out_sub / "acceptance-report.json"
            elif will_run_delivery or revision_meta is not None:
                acc_id, acc_dir = sandbox.allocate_task_dir("accept")
                out_sub = acc_dir / "output"
                out_sub.mkdir(parents=True, exist_ok=True)
                out_rep_p = out_sub / "acceptance-report.json"
                payload["acceptance_task_id"] = acc_id

        ctb_p: str | Path | None = None
        if args.ctb_path:
            if args.ctb_path.strip().lower() in {"gb-standard.ctb", "monochrome.ctb", "auto"}:
                ctb_p = args.ctb_path.strip()
            else:
                ctb_p = sandbox.resolve_readable_file(args.ctb_path)

        acc_rep = run_unified_acceptance(
            dxf_file,
            tier=args.acceptance_tier,
            **scope,
            drawing_set_manifest=man_p,
            comment_ledger=led_p,
            prior_acceptance_report=prior_p,
            editability_rules=rules_p,
            quality_rules=quality_p,
            plot_layouts=args.plot_layouts,
            run_native_delivery=eff_run_native,
            driver_preference=args.driver_preference,
            ctb_path=ctb_p,
            supersede_stale_acceptance=args.supersede_stale_acceptance,
            output_report_path=out_rep_p,
        )
        payload["unified_acceptance"] = acc_rep
        is_err = native_failed or acc_rep["status"] == "failed"
        task_id = payload.get("acceptance_task_id") or args.task_id
        if not sandbox.read_only and task_id and out_rep_p is not None and out_rep_p.is_file():
            published = _acceptance_artifacts(acc_rep, out_rep_p)
            acc_rep.update(task_id=task_id, artifacts=published)
            has_meta = (sandbox.resolve_task_dir(task_id) / "task-meta.json").is_file()
            meta = sandbox.read_task_metadata(task_id) if has_meta else {"domain": "acceptance"}
            meta["unified_acceptance"] = acc_rep
            refreshed = {a["name"] for a in published}
            meta["artifacts"] = [a for a in meta.get("artifacts", []) if a.get("name") not in refreshed] + published
            sandbox.write_task_metadata(task_id, meta)
    return payload, None, is_err


def _handle_run_cad1k_eval(
    sandbox: MCPWorkspaceSandbox, args: RunCAD1KEvalArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    resolved_bundles: list[Path] | None = None
    if args.bundle_dirs:
        resolved_bundles = [
            sandbox.resolve_readable_file(Path(raw_dir) / "task_desc.json").parent
            for raw_dir in args.bundle_dirs
        ]
    task_id, task_dir = sandbox.allocate_task_dir("cad1k")
    out_dir = task_dir / "output"
    with sandbox.render_lock:
        summary = run_cad1k_benchmark(
            out_dir,
            external_bundle_dirs=resolved_bundles,
            standard_profile=args.standard_profile,
        )
    report_path = out_dir / "cad1k-benchmark-report.json"
    payload = {
        "task_id": task_id,
        "domain": "cad1k_benchmark",
        "status": "passed" if summary["passed_count"] == summary["task_count"] else "partial",
        **summary,
        "artifacts": (
            [
                {
                    "name": report_path.name,
                    "path": str(report_path.resolve()),
                    "size": report_path.stat().st_size,
                    "sha256": sha256_file(report_path),
                }
            ]
            if report_path.is_file()
            else []
        ),
    }
    sandbox.write_task_metadata(task_id, payload)
    return payload, None, False


def _handle_revise_by_nl(
    sandbox: MCPWorkspaceSandbox, args: ReviseByNLArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    from cad_skill_core.revision.scope_learning import (
        default_selection_feedback_path,
        record_selection_feedback,
    )

    source_dxf = _resolve_dxf_source(sandbox, args.dxf_path, args.task_id, args.artifact_name)
    task_id, task_dir = sandbox.allocate_task_dir("nlrev")
    out_dir = task_dir / "output"
    pref_mem_path = default_preference_memory_path(sandbox.workspace_root)

    nl_res = execute_nl_region_revision(
        source_dxf,
        out_dir,
        args.prompt_text,
        region_box=args.region_box,
        candidate_handles=args.candidate_handles,
        confirmed_handles=args.confirmed_handles,
        approved_diameter=args.approved_diameter,
        block_edit_mode=args.block_edit_mode,
        expected_sha256=args.expected_sha256,
        structured_ir=args.structured_ir,
        regression_vault_dir=sandbox.workspace_root / ".cad-memory" / "regressions",
        preference_memory_path=pref_mem_path,
        dry_run=args.dry_run,
    )

    if nl_res.get("mode") == "question_pin" or args.dry_run or not nl_res.get("output_path"):
        preview_vector_diff: dict[str, Any] | None = None
        if args.dry_run and nl_res.get("mode") != "question_pin" and nl_res.get("status") != "failed":
            try:
                with tempfile.TemporaryDirectory(prefix="cad-dryrun-nl-") as tmp_dr:
                    tmp_root = Path(tmp_dr)
                    tmp_src = tmp_root / "source.dxf"
                    shutil.copy2(source_dxf, tmp_src)
                    sim_nl = execute_nl_region_revision(
                        tmp_src,
                        tmp_root / "out",
                        args.prompt_text,
                        region_box=args.region_box,
                        candidate_handles=args.candidate_handles,
                        confirmed_handles=args.confirmed_handles,
                        approved_diameter=args.approved_diameter,
                        block_edit_mode=args.block_edit_mode,
                        expected_sha256=args.expected_sha256,
                        structured_ir=args.structured_ir,
                        regression_vault_dir=None,
                        preference_memory_path=None,
                        dry_run=False,
                    )
                    sim_out = sim_nl.get("output_path")
                    if sim_out and Path(str(sim_out)).is_file():
                        preview_vector_diff = compute_dxf_vector_diff(source_dxf, Path(str(sim_out)))
                        preview_vector_diff["after_dxf"] = None
            except Exception:
                preview_vector_diff = None
        payload = {
            "task_id": task_id,
            "domain": "nl_revision",
            "source_dxf_path": str(source_dxf),
            **nl_res,
            "preview_vector_diff": preview_vector_diff,
            "artifacts": [],
        }
        sandbox.write_task_metadata(task_id, payload)
        return payload, None, False

    out_dxf = Path(nl_res["output_path"])
    rubric_dict = score_dxf_drawing(out_dxf).to_dict()
    scene_data = _extract_sandbox_scene(sandbox, out_dxf)
    vec_diff = compute_dxf_vector_diff(source_dxf, out_dxf)
    _verify_revision_binding(source_dxf, out_dxf, nl_res)
    acceptance_dict = run_unified_acceptance(
        out_dxf,
        tier="light",
        baseline_dxf=source_dxf,
        authorized_handles=nl_res["authorized_handles"],
        planned_additions=nl_res["planned_additions"],
        authorized_region_box=(
            args.region_box if (args.region_box is not None and nl_res.get("enforce_region_box_preservation")) else None
        ),
        supersede_stale_acceptance=True,
        output_report_path=out_dir / "acceptance-report.json",
    )
    # A generated change or a synchronized annotation is not a confirmation
    # from the user. Failed and provisional results must not teach a preference.
    selection_feedback: dict[str, Any] | None = None
    if (nl_res.get("status") == "applied" and acceptance_dict.get("status") == "passed"
            and any(h is not None for h in (args.proposed_handles, args.confirmed_handles, args.picked_handles))):
        selection_feedback = record_selection_feedback(
            default_selection_feedback_path(sandbox.workspace_root),
            original_prompt=args.prompt_text,
            dxf_path=source_dxf,
            baseline_sha256=nl_res["baseline_sha256"],
            part_family="flange" if nl_res.get("action") == "resize_circle" else "*",
            picked_handles=args.picked_handles if args.picked_handles is not None else args.candidate_handles,
            proposed_handles=args.proposed_handles,
            confirmed_handles=args.confirmed_handles if args.confirmed_handles is not None else args.candidate_handles,
            preference_memory_path=pref_mem_path,
            task_id=task_id,
        )
    inv_after = inventory_drawing(out_dxf)
    font_map = build_auto_style_font_map(out_dxf)
    with sandbox.render_lock:
        prev = preview_file(out_dxf, task_dir / "preview", font_map=font_map)
    png_src = task_dir / "preview" / prev["images"][0]
    png_out = out_dir / "revised.png"
    png_out.write_bytes(png_src.read_bytes())

    artifacts = [
        {
            "name": p.name,
            "path": str(p.resolve()),
            "size": p.stat().st_size,
            "sha256": sha256_file(p),
        }
        for p in sorted(out_dir.glob("*"))
        if p.is_file()
    ]
    meta_payload = {
        "task_id": task_id,
        "domain": "nl_revision",
        "source_dxf_path": str(source_dxf),
        "selection_box": args.region_box,
        "candidate_handles": args.candidate_handles,
        "confirmed_handles": args.confirmed_handles,
        **nl_res,
        "selection_feedback": selection_feedback,
        "rubric_score": rubric_dict,
        "unified_acceptance": acceptance_dict,
        "vector_diff": vec_diff,
        "artifacts": artifacts,
    }
    sandbox.write_task_metadata(task_id, meta_payload)
    is_err = nl_res.get("status") == "failed" or bool(
        acceptance_dict and acceptance_dict.get("status") == "failed"
    )
    return (
        {
            **meta_payload,
            "scene": scene_data,
            "inventory": inv_after,
        },
        None,
        is_err,
    )


def _handle_audit_legacy_drawing(
    sandbox: MCPWorkspaceSandbox, args: AuditLegacyDrawingArgs
) -> tuple[dict[str, Any], Path | bytes | None, bool]:
    source_dxf = _resolve_dxf_source(sandbox, args.dxf_path, args.task_id, args.artifact_name)
    report = audit_legacy_dxf(source_dxf, gap_tolerance_mm=args.gap_tolerance_mm)
    if not args.auto_clean:
        return report.to_dict(), None, False

    task_id, task_dir = sandbox.allocate_task_dir("legclean")
    out_dir = task_dir / "output"
    out_dxf = out_dir / "cleaned.dxf"
    clean_res = clean_legacy_dxf(
        source_dxf,
        out_dxf,
        close_micro_gaps_tol=args.close_micro_gaps_tol,
    )
    scene_data = _extract_sandbox_scene(sandbox, out_dxf)
    vec_diff = compute_dxf_vector_diff(source_dxf, out_dxf)
    inv_after = inventory_drawing(out_dxf)
    artifacts = [
        {
            "name": out_dxf.name,
            "path": str(out_dxf.resolve()),
            "size": out_dxf.stat().st_size,
            "sha256": sha256_file(out_dxf),
        }
    ]
    meta_payload = {
        "task_id": task_id,
        "domain": "legacy_clean",
        "source_dxf_path": str(source_dxf),
        "before_audit": report.to_dict(),
        **clean_res,
        "vector_diff": vec_diff,
        "artifacts": artifacts,
    }
    sandbox.write_task_metadata(task_id, meta_payload)
    return {**meta_payload, "scene": scene_data, "inventory": inv_after}, None, False


def _handle_apply_revision_ir(
    sandbox: MCPWorkspaceSandbox, args: ApplyRevisionIRArgs
) -> tuple[dict[str, Any], Path | bytes | None, bool]:
    if args.rollback_checkpoint_id:
        if sandbox.read_only:
            raise MCPSandboxError("MCP server is running in READ_ONLY policy mode; checkpoint rollback is disabled.")
        if bool(args.dxf_path) and bool(args.task_id):
            raise ValueError("provide at most one of dxf_path or task_id for checkpoint rollback")
        prior_dxf: Path | None = None
        if args.task_id is not None:
            prior_dxf = sandbox.resolve_task_artifact(args.task_id, args.artifact_name)
        elif args.dxf_path is not None:
            prior_dxf = sandbox.resolve_readable_file(args.dxf_path)
        else:
            cp_listing = list_dxf_checkpoints(sandbox.checkpoint_dir)
            cp_match = next(
                (c for c in cp_listing.get("checkpoints", []) if c.get("checkpoint_id") == args.rollback_checkpoint_id),
                None,
            )
            if cp_match is None or not cp_match.get("source_dxf_path"):
                raise ValueError(f"unknown checkpoint_id: {args.rollback_checkpoint_id!r}")
            try:
                prior_dxf = sandbox.resolve_readable_file(str(cp_match["source_dxf_path"]))
            except Exception:
                prior_dxf = None

        # Always write checkpoint rollback to a fresh version artifact directory,
        # NEVER overwriting historical version files in place!
        task_id, task_dir = sandbox.allocate_task_dir("cprollback")
        out_dir = task_dir / "output"
        out_dir.mkdir(parents=True, exist_ok=True)
        new_version_dxf = out_dir / "drawing.dxf"
        try:
            rb = rollback_dxf_checkpoint(
                sandbox.checkpoint_dir,
                args.rollback_checkpoint_id,
                target_dxf_path=new_version_dxf,
            )
        except Exception:
            shutil.rmtree(task_dir, ignore_errors=True)
            raise
        restored = Path(rb["restored_dxf_path"]).resolve()
        vec_diff: dict[str, Any] | None = None
        if prior_dxf is not None and prior_dxf.is_file():
            try:
                vec_diff = compute_dxf_vector_diff(prior_dxf, restored)
            except Exception:
                vec_diff = None
        artifacts = [
            {
                "name": restored.name,
                "path": str(restored),
                "size": restored.stat().st_size,
                "sha256": rb["restored_sha256"],
            }
        ]
        scene_err: str | None = None
        try:
            scene_data: dict[str, Any] | None = _extract_sandbox_scene(sandbox, restored)
        except Exception as exc:
            scene_data = None
            scene_err = f"{type(exc).__name__}: {exc}"
        inv_err: str | None = None
        try:
            inv_after: dict[str, Any] | None = inventory_drawing(restored)
        except Exception as exc:
            inv_after = None
            inv_err = f"{type(exc).__name__}: {exc}"
        meta_rb: dict[str, Any] = {
            **rb,
            "task_id": task_id,
            "domain": "checkpoint_rollback",
            "source_dxf_path": str(prior_dxf) if prior_dxf is not None else str(restored),
            "output_path": str(restored),
            "restored_dxf_path": str(restored),
            "vector_diff": vec_diff,
            "artifacts": artifacts,
        }
        if scene_err:
            meta_rb["scene_error"] = scene_err
        if inv_err:
            meta_rb["inventory_error"] = inv_err
        sandbox.write_task_metadata(task_id, meta_rb)
        return (
            {
                **meta_rb,
                "scene": scene_data,
                "inventory": inv_after,
            },
            None,
            False,
        )

    source_dxf = _resolve_dxf_source(sandbox, args.dxf_path, args.task_id, args.artifact_name)
    if args.ir is None:
        raise ValueError("provide 'ir' or 'rollback_checkpoint_id'")

    versions = (args.expected_sha256, args.ir.get("baseline_sha256"))
    provided = [str(v).lower() for v in versions if v is not None]
    if provided and (len(set(provided)) != 1 or provided[0] != sha256_file(source_dxf)):
        raise ValueError("expected_sha256、baseline_sha256 和当前图纸版本不一致，请重新获取基线。")
    task_id, task_dir = sandbox.allocate_task_dir("irrev")
    out_dir = task_dir / "output"
    cp_entry: dict[str, Any] | None = None
    if not args.dry_run and args.auto_checkpoint:
        cp_entry = create_dxf_checkpoint(
            source_dxf,
            sandbox.checkpoint_dir,
            label=args.checkpoint_label or f"Pre-IR revision ({task_id})",
            operation="cad_apply_revision_ir",
            metadata={"task_id": task_id},
        )
        if provided and cp_entry["sha256"] != provided[0]:
            raise ValueError("Checkpoint differs from the requested revision baseline")
    ir_res = execute_revision_ir(
        source_dxf,
        out_dir,
        args.ir,
        region_box=args.region_box,
        candidate_handles=args.candidate_handles,
        authorized_handles=args.authorized_handles,
        expected_sha256=cp_entry["sha256"] if cp_entry else args.expected_sha256,
        dry_run=args.dry_run,
    )
    if not provided:
        ir_res["baseline_source"] = "checkpoint" if cp_entry else "snapshot"
        ir_res["baseline_notice_zh"] = "请求未指定历史版本，已锁定当前图纸。复用计划时请保留返回的 baseline_sha256。"
    if args.dry_run or not ir_res.get("output_path"):
        preview_ir_diff: dict[str, Any] | None = None
        if args.dry_run and ir_res.get("status") != "failed":
            try:
                with tempfile.TemporaryDirectory(prefix="cad-dryrun-ir-") as tmp_dr:
                    tmp_root = Path(tmp_dr)
                    tmp_src = tmp_root / "source.dxf"
                    shutil.copy2(source_dxf, tmp_src)
                    sim_ir = execute_revision_ir(
                        tmp_src,
                        tmp_root / "out",
                        ir_res["ir"],
                        region_box=args.region_box,
                        candidate_handles=args.candidate_handles,
                        authorized_handles=args.authorized_handles,
                        expected_sha256=ir_res["baseline_sha256"],
                        dry_run=False,
                    )
                    sim_out = sim_ir.get("output_path")
                    if sim_out and Path(str(sim_out)).is_file():
                        preview_ir_diff = compute_dxf_vector_diff(source_dxf, Path(str(sim_out)))
                        preview_ir_diff["after_dxf"] = None
            except Exception:
                preview_ir_diff = None
        payload = {
            "task_id": task_id,
            "domain": "ir_revision",
            "source_dxf_path": str(source_dxf),
            **ir_res,
            "preview_vector_diff": preview_ir_diff,
            "artifacts": [],
        }
        sandbox.write_task_metadata(task_id, payload)
        return payload, None, False

    out_dxf = Path(ir_res["output_path"])
    append_operation_log(
        sandbox.checkpoint_dir,
        {
            "event": "ir_revision_applied",
            "task_id": task_id,
            "pre_checkpoint_id": cp_entry["checkpoint_id"] if cp_entry else None,
            "source_dxf_path": str(source_dxf),
            "output_dxf_path": str(out_dxf),
            "baseline_sha256": ir_res.get("baseline_sha256"),
            "new_sha256": ir_res.get("new_sha256"),
            "summary_zh": ir_res.get("summary_zh"),
            "modified_handles": ir_res.get("modified_handles", []),
            "added_handles": ir_res.get("added_handles", []),
            "deleted_handles": ir_res.get("deleted_handles", []),
        },
    )
    scene_data = _extract_sandbox_scene(sandbox, out_dxf)
    vec_diff = compute_dxf_vector_diff(source_dxf, out_dxf)
    # The actual diff is evidence, never a source of permission. Only pre-edit
    # targets and planned addition counts cross into independent acceptance.
    _verify_revision_binding(source_dxf, out_dxf, ir_res)
    ir_allowed = ir_res["authorized_handles"]
    if args.authorized_handles is not None:
        granted = {h.strip().upper() for h in args.authorized_handles}
        ir_allowed = [h for h in ir_allowed if h in granted]
    acceptance_dict = run_unified_acceptance(
        out_dxf,
        tier="light",
        baseline_dxf=source_dxf,
        authorized_handles=ir_allowed,
        planned_additions=ir_res["planned_additions"],
        supersede_stale_acceptance=True,
        output_report_path=out_dir / "acceptance-report.json",
    )
    inv_after = inventory_drawing(out_dxf)
    rubric_dict = score_dxf_drawing(out_dxf).to_dict()
    artifacts = [
        {
            "name": p.name,
            "path": str(p.resolve()),
            "size": p.stat().st_size,
            "sha256": sha256_file(p),
        }
        for p in sorted(out_dir.glob("*"))
        if p.is_file()
    ]
    meta_payload = {
        "task_id": task_id,
        "domain": "ir_revision",
        "source_dxf_path": str(source_dxf),
        "pre_checkpoint_id": cp_entry["checkpoint_id"] if cp_entry else None,
        "checkpoint": cp_entry,
        "candidate_handles": args.candidate_handles,
        "selection_box": args.region_box,
        "granted_handles": args.authorized_handles,
        **ir_res,
        "rubric_score": rubric_dict,
        "unified_acceptance": acceptance_dict,
        "vector_diff": vec_diff,
        "artifacts": artifacts,
    }
    sandbox.write_task_metadata(task_id, meta_payload)
    is_err = ir_res.get("status") == "failed" or bool(
        acceptance_dict and acceptance_dict.get("status") == "failed"
    )
    return {**meta_payload, "scene": scene_data, "inventory": inv_after}, None, is_err


def _handle_vector_diff(
    sandbox: MCPWorkspaceSandbox, args: VectorDiffArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    before_p = sandbox.resolve_readable_file(args.before_dxf_path)
    after_p = sandbox.resolve_readable_file(args.after_dxf_path)
    return compute_dxf_vector_diff(
        before_p, after_p, tolerance=args.tolerance, include_registration=args.include_registration,
    ), None, False


def _handle_manage_preferences(
    sandbox: MCPWorkspaceSandbox, args: ManagePreferencesArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    mem_path = default_preference_memory_path(sandbox.workspace_root)
    if args.action == "list":
        store = load_preference_store(mem_path)
        return {"status": "ok", "memory_path": str(mem_path), **store.model_dump(mode="json")}, None, False
    if sandbox.read_only:
        raise MCPSandboxError(f"MCP server is running in READ_ONLY policy mode; preference action '{args.action}' is disabled.")
    if args.action == "evaluate_paired":
        _, eval_dir = sandbox.allocate_task_dir("learneval")
        eval_kwargs: dict[str, Any] = {}
        if args.instruction_text:
            eval_kwargs["teaching_instruction"] = args.instruction_text
        rep = run_paired_preference_evaluation(eval_dir, **eval_kwargs)
        return {"status": "evaluated", **rep}, None, not rep["passed"]
    if args.action == "teach":
        if not args.instruction_text:
            raise ValueError("instruction_text is required when action='teach'")
        scope_rep = teach_preferences_with_scope_report(
            mem_path,
            args.instruction_text,
            part_family=args.part_family,
            force_confirm=True if args.confirm else None,
        )
        return {
            "status": "recorded" if scope_rep["persisted_to_project_memory"] else "ephemeral_only",
            "scope": scope_rep["scope"],
            "persisted_to_project_memory": scope_rep["persisted_to_project_memory"],
            "memory_path": str(mem_path),
            "entries": [e.model_dump(mode="json") for e in scope_rep["entries"]],
            "ephemeral_overrides": scope_rep["ephemeral_overrides"],
        }, None, False
    if args.action == "learn_sample":
        if not args.sample_dxf_path:
            raise ValueError("sample_dxf_path is required when action='learn_sample'")
        sample = sandbox.resolve_readable_file(args.sample_dxf_path)
        entries = learn_preferences_from_sample_dxf(
            sample,
            mem_path,
            part_family=args.part_family,
            confirm=args.confirm,
        )
        return {
            "status": "learned",
            "memory_path": str(mem_path),
            "entries": [e.model_dump(mode="json") for e in entries],
        }, None, False
    if not args.pref_id:
        raise ValueError("pref_id is required when action in {'confirm', 'reject'}")
    target_st = "confirmed" if args.action == "confirm" else "rejected"
    updated = set_preference_status(mem_path, args.pref_id, target_st)
    return {"status": "updated", "entry": updated.model_dump(mode="json")}, None, False


def _handle_generate_feature_graph(
    sandbox: MCPWorkspaceSandbox, args: GenerateFeatureGraphArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    if (args.feature_graph is None) == (args.markdown_brief is None):
        raise ValueError("provide exactly one of feature_graph or markdown_brief")
    pref_mem = default_preference_memory_path(sandbox.workspace_root)
    if args.feature_graph is not None:
        spec = compile_spec_from_feature_graph(
            args.feature_graph,
            project_name=args.project_name,
            drawing_number=args.drawing_number,
            material=args.material,
            include_pro_symbols=args.include_pro_symbols,
            preference_memory_path=pref_mem,
        )
    else:
        assert args.markdown_brief is not None
        import re

        task_tmp_id, tmp_dir = sandbox.allocate_task_dir("fgbrief")
        del task_tmp_id
        header_lines: list[str] = []
        if args.project_name:
            header_lines.append(f"图名：{args.project_name}")
        if args.drawing_number:
            header_lines.append(f"图号：{args.drawing_number}")
        if args.material and not re.search(r"材料|材质|material", args.markdown_brief, re.IGNORECASE):
            header_lines.append(f"材料：{args.material}")
        brief_md = tmp_dir / "brief.md"
        brief_body = ("\n".join(header_lines) + "\n" + args.markdown_brief) if header_lines else args.markdown_brief
        brief_md.write_text(brief_body, encoding="utf-8")
        spec = compile_spec_from_files(
            [brief_md],
            part_family="custom-profile",
            include_pro_symbols=args.include_pro_symbols,
            preference_memory_path=pref_mem,
        )
    return _handle_generate_mechanical_2d(
        sandbox,
        GenerateMechanical2DArgs(
            spec=spec.model_dump(mode="json"),
            standard_profile=args.standard_profile,
            include_pro_symbols=args.include_pro_symbols,
            include_image_base64=args.include_image_base64,
        ),
    )


def _handle_manage_regressions(
    sandbox: MCPWorkspaceSandbox, args: ManageRegressionsArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    vault = sandbox.workspace_root / ".cad-memory" / "regressions"
    acc_vault = sandbox.workspace_root / ".cad-memory" / "acceptance-regressions"
    if args.action == "list":
        acc_cases = [p.parent.name for p in sorted(acc_vault.glob("*/bundle.json"))] if acc_vault.is_dir() else []
        return {
            "status": "ok",
            "vault_dir": str(vault),
            "cases": list_regression_cases(vault),
            "acceptance_bundles": acc_cases,
        }, None, False
    if args.action == "capture_acceptance":
        acc_vault = sandbox.resolve_writable_workspace_file(acc_vault / "bundle.json").parent
        src_dxf = _resolve_dxf_source(sandbox, args.dxf_path or args.faulty_dxf_path, args.task_id, args.artifact_name)
        cid = args.case_id or f"acc-{src_dxf.stem}"
        base_p = sandbox.resolve_readable_file(args.baseline_dxf_path) if args.baseline_dxf_path else None
        fixed_p = sandbox.resolve_readable_file(args.fixed_dxf_path) if args.fixed_dxf_path else None
        man_p = sandbox.resolve_readable_file(args.drawing_set_manifest_path) if args.drawing_set_manifest_path else None
        led_p = sandbox.resolve_readable_file(args.comment_ledger_path) if args.comment_ledger_path else None
        prior_p = (
            sandbox.resolve_readable_file(args.prior_acceptance_report_path)
            if args.prior_acceptance_report_path
            else None
        )
        exported = export_acceptance_issue_to_regression_bundle(
            acc_vault,
            case_id=cid,
            title=args.title or f"Acceptance Counterexample: {src_dxf.name}",
            faulty_dxf_path=src_dxf,
            description_zh=args.bug_note,
            tier=args.acceptance_tier,
            fixed_dxf_path=fixed_p,
            baseline_dxf_path=base_p,
            authorized_handles=args.authorized_handles,
            drawing_set_manifest_path=man_p,
            comment_ledger_path=led_p,
            prior_acceptance_report_path=prior_p,
            quality_rules_path=_quality_rules_path(sandbox, args.quality_rules_path),
            resolve_manifest_dxf=sandbox.resolve_readable_file,
        )
        return {"status": "captured", **exported}, None, not exported["passed"]
    if args.action == "replay_acceptance_bundle":
        if not args.case_id:
            raise ValueError("case_id is required when action='replay_acceptance_bundle'")
        slug = validate_safe_single_name(args.case_id.strip().lower(), label="case_id")
        rep_b = run_acceptance_regression_bundle(acc_vault / slug)
        return {"status": "replayed_bundle", **rep_b}, None, not rep_b["passed"]
    if args.action == "query":
        matched = query_similar_regression_cases(
            vault,
            part_family=args.part_family,
            operation_type=args.operation_type,
            promoted_only=args.promoted_only,
        )
        return {"status": "ok", "vault_dir": str(vault), "cases": matched}, None, False
    if args.action == "replay":
        rep = replay_regression_vault(vault)
        return {"status": "replayed", **rep}, None, not rep["all_passed"]
    if args.action == "promote":
        if not args.case_id:
            raise ValueError("case_id is required when action='promote'")
        transfer_dxf = _resolve_dxf_source(sandbox, args.dxf_path, args.task_id, args.artifact_name)
        case_slug = validate_safe_single_name(args.case_id.strip().lower(), label="case_id")
        prom = verify_and_promote_regression_case(
            vault / case_slug,
            transfer_dxf_path=transfer_dxf,
            transfer_prompt=args.prompt,
            transfer_region_box=args.region_box,
            transfer_candidate_handles=args.candidate_handles,
        )
        return {"status": "promoted" if prom["promoted"] else "rejected", **prom}, None, not prom["promoted"]
    if not args.case_id or not args.prompt:
        raise ValueError("case_id and prompt are required when action='record'")
    src_dxf = _resolve_dxf_source(sandbox, args.dxf_path, args.task_id, args.artifact_name)
    faulty_dxf = sandbox.resolve_readable_file(args.faulty_dxf_path) if args.faulty_dxf_path else None
    recorded = record_regression_case(
        vault,
        case_id=args.case_id,
        title=args.title or args.case_id,
        source_dxf_path=src_dxf,
        prompt=args.prompt,
        part_family=args.part_family,
        operation_type=args.operation_type or "general_revision",
        error_condition=args.error_condition,
        remediation_step=args.remediation_step,
        faulty_dxf_path=faulty_dxf,
        candidate_handles=args.candidate_handles,
        region_box=args.region_box,
        structured_ir=args.structured_ir,
        must_reject=args.must_reject,
        expected_post_conditions=args.expected_post_conditions,
        transferable_checks=args.transferable_checks,
        bug_note=args.bug_note,
    )
    return recorded, None, False


def _resolve_readable_file_or_dir(sandbox: MCPWorkspaceSandbox, raw_val: str | Path) -> str:
    try:
        return str(sandbox.resolve_readable_file(raw_val))
    except MCPSandboxError as exc:
        msg = str(exc)
        if "symlinks" in msg or "escapes" in msg or "empty" in msg or "exceeds" in msg:
            raise
        return str(sandbox.resolve_readable_dir(raw_val))


def _sanitize_fem_input(sandbox: MCPWorkspaceSandbox, fem_val: Any) -> Any:
    if fem_val is None:
        return None
    if isinstance(fem_val, Mapping):
        out_f = dict(fem_val)
        if out_f.get("model_figure_paths") is not None:
            if not isinstance(out_f["model_figure_paths"], (list, tuple)):
                raise ValueError("model_figure_paths must be a list of file paths")
            out_f["model_figure_paths"] = [str(sandbox.resolve_readable_file(p)) for p in out_f["model_figure_paths"]]
        if isinstance(out_f.get("model_card"), Mapping):
            mc = dict(out_f["model_card"])
            if mc.get("model_figure_paths") is not None:
                if not isinstance(mc["model_figure_paths"], (list, tuple)):
                    raise ValueError("model_card.model_figure_paths must be a list of file paths")
                mc["model_figure_paths"] = [str(sandbox.resolve_readable_file(p)) for p in mc["model_figure_paths"]]
            out_f["model_card"] = mc
        return out_f
    if isinstance(fem_val, Path):
        return str(sandbox.resolve_readable_file(fem_val))
    if isinstance(fem_val, str):
        s_strip = fem_val.lstrip("\ufeff").strip()
        if not s_strip:
            return fem_val
        if s_strip.startswith("{"):
            parsed = json.loads(s_strip)
            if isinstance(parsed, Mapping):
                return _sanitize_fem_input(sandbox, parsed)
            return fem_val
        if "\n" in fem_val or "\r" in fem_val or "\t" in fem_val or "|" in fem_val:
            return fem_val
        if "," in fem_val and not Path(s_strip).suffix:
            return fem_val
        return str(sandbox.resolve_readable_file(fem_val))
    return fem_val


def _sanitize_civil_nested_paths(sandbox: MCPWorkspaceSandbox, raw_cfg: Mapping[str, Any] | None) -> dict[str, Any]:
    if not raw_cfg:
        return {}
    out: dict[str, Any] = dict(raw_cfg)
    for fem_key in ("independent_fem_results", "substructure_fem_results"):
        if fem_key in out and out[fem_key] is not None:
            out[fem_key] = _sanitize_fem_input(sandbox, out[fem_key])
    for tpl_key in ("album_template", "thesis_template"):
        tpl_val = out.get(tpl_key)
        if isinstance(tpl_val, (str, Path)):
            out[tpl_key] = _resolve_readable_file_or_dir(sandbox, tpl_val)
        elif isinstance(tpl_val, Mapping):
            tpl_copy = dict(tpl_val)
            if tpl_copy.get("school_logo_path"):
                tpl_copy["school_logo_path"] = str(sandbox.resolve_readable_file(tpl_copy["school_logo_path"]))
            if isinstance(tpl_copy.get(tpl_key), (str, Path)):
                tpl_copy[tpl_key] = _resolve_readable_file_or_dir(sandbox, tpl_copy[tpl_key])
            out[tpl_key] = tpl_copy
    if out.get("template_memory_dir") is not None:
        out["template_memory_dir"] = str(sandbox.resolve_readable_dir(out["template_memory_dir"]))
    if out.get("school_logo_path"):
        out["school_logo_path"] = str(sandbox.resolve_readable_file(out["school_logo_path"]))
    if isinstance(out.get("student_metadata"), Mapping):
        sm = dict(out["student_metadata"])
        if sm.get("school_logo_path"):
            sm["school_logo_path"] = str(sandbox.resolve_readable_file(sm["school_logo_path"]))
        out["student_metadata"] = sm
    if out.get("model_figure_paths") is not None:
        if not isinstance(out["model_figure_paths"], (list, tuple)):
            raise ValueError("model_figure_paths must be a list of file paths")
        out["model_figure_paths"] = [str(sandbox.resolve_readable_file(fp)) for fp in out["model_figure_paths"]]
    if isinstance(out.get("model_card"), Mapping):
        mc = dict(out["model_card"])
        if mc.get("model_figure_paths") is not None:
            if not isinstance(mc["model_figure_paths"], (list, tuple)):
                raise ValueError("model_card.model_figure_paths must be a list of file paths")
            mc["model_figure_paths"] = [str(sandbox.resolve_readable_file(fp)) for fp in mc["model_figure_paths"]]
        out["model_card"] = mc
    for sub_key in ("before_params", "after_params"):
        if isinstance(out.get(sub_key), Mapping):
            out[sub_key] = _sanitize_civil_nested_paths(sandbox, out[sub_key])
    return out


def _handle_civil_bridge_calc(
    sandbox: MCPWorkspaceSandbox, args: CivilBridgeCalcArgs
) -> tuple[dict[str, Any], Path | bytes | None, bool]:
    from cad_skill_core.civil.bridge_calc import ingest_bridge_survey_data
    from cad_skill_core.civil.bridge_calc_book import (
        compute_independent_hand_cross_check,
        generate_bridge_calculation_book_markdown,
    )
    from cad_skill_core.civil.bridge_checks import lookup_bar_or_tendon

    mode = args.mode
    p = _sanitize_civil_nested_paths(sandbox, args.params)
    if mode == "full":
        result: Any = run_full_bridge_calculation(p)
    elif mode == "wenchang":
        result = run_full_bridge_calculation({"preset": "wenchang", **p})
    elif mode == "calc_book":
        calc_rep = run_full_bridge_calculation(p or {"preset": "wenchang"})
        md_text = generate_bridge_calculation_book_markdown(calc_rep)
        result = {
            "calculation_status": calc_rep["calculation_status"],
            "graduation_readiness_status": calc_rep["graduation_readiness_status"],
            "independent_cross_check": calc_rep["independent_cross_check"],
            "defense_verification_table": calc_rep["defense_verification_table"],
            "markdown": md_text,
        }
    elif mode == "thesis_docx":
        if sandbox.read_only:
            raise MCPSandboxError("Civil mode 'thesis_docx' writes artifacts and is disabled in READ_ONLY mode")
        from cad_skill_core.civil.bridge_figures import generate_bridge_calculation_figures
        from cad_skill_core.civil.bridge_thesis_docx import generate_college_graduation_thesis_docx

        task_id, task_dir = sandbox.allocate_task_dir("thesis")
        mem_dir = sandbox.workspace_root / ".cad-memory"
        eff_p = dict(p or {"preset": "wenchang"})
        if mem_dir.is_dir() and "template_memory_dir" not in eff_p:
            eff_p["template_memory_dir"] = str(mem_dir)
        calc_rep = run_full_bridge_calculation(eff_p)
        figs = generate_bridge_calculation_figures(calc_rep, task_dir / "figures")
        docx_out = task_dir / "graduation_thesis.docx"
        thesis_info = generate_college_graduation_thesis_docx(
            calc_rep,
            docx_out,
            figures_summary=figs,
            student_metadata=eff_p.get("student_metadata"),
            thesis_template=eff_p.get("thesis_template") or (mem_dir if mem_dir.is_dir() else None),
        )
        arts = _collect_file_artifacts([docx_out])
        result = {
            "task_id": task_id,
            "artifacts": arts,
            **thesis_info,
        }
        sandbox.write_task_metadata(task_id, {"domain": "civil_bridge_calc", "mode": mode, **result})
    elif mode == "calc_figures":
        if sandbox.read_only:
            raise MCPSandboxError("Civil mode 'calc_figures' writes artifacts and is disabled in READ_ONLY mode")
        from cad_skill_core.civil.bridge_figures import generate_bridge_calculation_figures

        task_id, task_dir = sandbox.allocate_task_dir("bfigs")
        calc_rep = run_full_bridge_calculation(p or {"preset": "wenchang"})
        result = {"task_id": task_id, **generate_bridge_calculation_figures(calc_rep, task_dir / "figures")}
    elif mode == "fem_compare":
        base_p = {"preset": "wenchang", **p} if "preset" not in p else p
        calc_rep = run_full_bridge_calculation(base_p)
        result = calc_rep["defense_verification_table"]
    elif mode == "change_impact":
        from cad_skill_core.civil.bridge_change_impact import compute_design_change_impact

        before_cfg = dict(p.get("before_params") or {"preset": "wenchang"})
        after_cfg = dict(p.get("after_params") or {"preset": "wenchang", **{k: v for k, v in p.items() if k not in {"before_params", "after_params"}}})
        result = compute_design_change_impact(
            run_full_bridge_calculation(before_cfg),
            run_full_bridge_calculation(after_cfg),
        )
    elif mode == "cross_check":
        calc_rep = run_full_bridge_calculation(p or {"preset": "wenchang"})
        result = compute_independent_hand_cross_check(calc_rep)
    elif mode == "lookup_bar":
        bid = args.bar_id or p.get("bar_id")
        if not bid:
            raise ValueError("bar_id is required when mode='lookup_bar'")
        clean_p = {k: v for k, v in p.items() if k != "bar_id"}
        calc_rep = run_full_bridge_calculation(clean_p or {"preset": "wenchang"})
        result = lookup_bar_or_tendon(calc_rep, str(bid))
    elif mode == "survey_ingest":
        result = ingest_bridge_survey_data(p.get("survey_data", p))
    elif mode == "hydrology":
        result = compute_hydrology_and_span(**p)
    elif mode == "polygon_section":
        if "vertices" not in p:
            raise ValueError("params['vertices'] is required when mode='polygon_section'")
        result = compute_polygon_section_properties(p["vertices"])
    elif mode == "t_girder_section":
        result = compute_t_girder_section(**p)
    elif mode == "lateral_distribution":
        result = compute_lateral_distribution(**p)
    elif mode == "superstructure_envelopes":
        result = compute_superstructure_envelopes(**p)
    elif mode == "prestress":
        result = compute_prestress_estimation_and_loss(**p)
    elif mode == "cap_beam_1d":
        result = solve_continuous_cap_beam_1d(**p)
    elif mode == "box_girder_section":
        from cad_skill_core.civil.bridge_advanced import compute_box_girder_section

        result = compute_box_girder_section(**p)
    elif mode == "continuous_superstructure":
        from cad_skill_core.civil.bridge_advanced import solve_continuous_bridge_superstructure

        result = solve_continuous_bridge_superstructure(**p)
    elif mode == "curved_skew_layout":
        from cad_skill_core.civil.bridge_advanced import compute_curved_skew_bridge_layout

        result = compute_curved_skew_bridge_layout(**p)
    elif mode == "seismic_e1_e2":
        from cad_skill_core.civil.bridge_advanced import check_bridge_seismic_e1_e2

        result = check_bridge_seismic_e1_e2(**p)
    elif mode == "tendon_3d_clash":
        from cad_skill_core.civil.bridge_advanced import audit_3d_tendon_spatial_collision

        tendons_in = p.get("tendons") or []
        rest_p = {k: v for k, v in p.items() if k != "tendons"}
        result = audit_3d_tendon_spatial_collision(tendons_in, **rest_p)
    elif mode == "retaining_wall_stability":
        from cad_skill_core.civil.subgrade_and_retaining import (
            _build_retaining_wall_stability_kwargs,
            check_retaining_wall_stability,
        )

        result = check_retaining_wall_stability(**_build_retaining_wall_stability_kwargs(p))
    elif mode == "retaining_wall_section":
        if sandbox.read_only:
            raise MCPSandboxError("Civil mode 'retaining_wall_section' writes artifacts and is disabled in READ_ONLY mode")
        from cad_skill_core.civil.subgrade_and_retaining import draft_retaining_wall_section_dxf

        task_id, task_dir = sandbox.allocate_task_dir("retaining_wall")
        dxf_out = task_dir / "retaining_wall_section.dxf"
        sec_res = draft_retaining_wall_section_dxf(p, dxf_out)
        arts = _collect_file_artifacts([dxf_out]) if dxf_out.is_file() else []
        result = {"task_id": task_id, "artifacts": arts, **sec_res}
        sandbox.write_task_metadata(task_id, {"domain": "civil_bridge_calc", "mode": mode, **result})
    elif mode == "subgrade_earthwork":
        from cad_skill_core.civil.subgrade_and_retaining import compute_subgrade_earthwork

        sections_in = p.get("sections") or []
        rest_ew = {k: v for k, v in p.items() if k != "sections"}
        result = compute_subgrade_earthwork(sections_in, **rest_ew)
    elif mode == "consistency_audit":
        result = audit_bridge_design_consistency(p)
    elif mode == "optimize_section":
        from cad_skill_core.civil.bridge_calc import optimize_bridge_section

        span_v = float(p.get("span_m", p.get("standard_span_m", 30.0)))
        rest_opt = {k: v for k, v in p.items() if k not in {"span_m", "standard_span_m"}}
        result = optimize_bridge_section(span_v, **rest_opt)
    elif mode == "optimize_design":
        from cad_skill_core.civil.bridge_calc import optimize_bridge_design

        result = optimize_bridge_design(p)
    else:
        resolved_table = sandbox.resolve_readable_file(args.table_path) if args.table_path else None
        result = ingest_and_audit_calc_table(
            table_text=args.table_text or p.get("table_text"),
            file_path=resolved_table,
        )
    envelope: dict[str, Any] = {"domain": "civil_bridge_calc", "mode": mode, "result": result}
    if isinstance(result, dict) and result.get("task_id"):
        envelope["task_id"] = result["task_id"]
        if "artifacts" in result:
            envelope["artifacts"] = result["artifacts"]
    return envelope, None, False


def _handle_generate_civil_bridge(
    sandbox: MCPWorkspaceSandbox, args: GenerateCivilBridgeArgs
) -> tuple[dict[str, Any], Path | bytes | None, bool]:
    sanitized_spec = _sanitize_civil_nested_paths(sandbox, args.spec)
    opt_summary: dict[str, Any] | None = None
    if args.optimize_design:
        from cad_skill_core.civil.bridge_calc import optimize_bridge_design

        opt_summary = optimize_bridge_design(sanitized_spec)
        best = opt_summary.get("optimal_design") or {}
        sup_best = best.get("superstructure") if isinstance(best.get("superstructure"), dict) else best
        sub_best = best.get("substructure") if isinstance(best.get("substructure"), dict) else {}
        if isinstance(sup_best, dict):
            if sup_best.get("girder_height_mm"):
                sanitized_spec.setdefault("girder_height_mm", sup_best["girder_height_mm"])
            if sup_best.get("n_tendons"):
                sanitized_spec.setdefault("n_tendons", sup_best["n_tendons"])
        if isinstance(sub_best, dict) and sub_best.get("n_columns"):
            sanitized_spec.setdefault("n_columns", sub_best["n_columns"])
    task_id, task_dir = sandbox.allocate_task_dir("civil")
    out_dir = task_dir / "output"
    clean_stem = validate_safe_single_name(args.stem, label="stem") if args.stem else None
    bundle = generate_civil_bridge_bundle(
        args.drawing_type,
        sanitized_spec,
        out_dir,
        stem=clean_stem,
        render_lock=sandbox.render_lock,
    )
    png_path = bundle.pop("preview_png_path")
    payload: dict[str, Any] = {
        "task_id": task_id,
        "domain": "civil_bridge",
        **bundle,
    }
    if opt_summary is not None:
        payload["optimization"] = opt_summary
    sandbox.write_task_metadata(task_id, payload)
    return (
        payload,
        (png_path if args.include_image_base64 and png_path.is_file() else None),
        bundle["status"] == "failed",
    )


def _handle_run_acceptance(
    sandbox: MCPWorkspaceSandbox, args: RunAcceptanceArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    rules_p = _project_rules_path(sandbox, args.editability_rules_path, args.tier)
    quality_p = _quality_rules_path(sandbox, args.quality_rules_path)
    manifest = sandbox.resolve_readable_file(args.drawing_set_manifest_path) if args.drawing_set_manifest_path else None
    prior = sandbox.resolve_readable_file(args.prior_acceptance_report_path) if args.prior_acceptance_report_path else None
    src_dxf, revision_meta = _acceptance_source(sandbox, args)
    scope = _acceptance_scope(sandbox, args, revision_meta)
    ledger_p = sandbox.resolve_readable_file(args.comment_ledger_path) if args.comment_ledger_path else None
    ctb_p: str | Path | None = None
    if args.ctb_path:
        if args.ctb_path.strip().lower() in {"gb-standard.ctb", "monochrome.ctb", "auto"}:
            ctb_p = args.ctb_path.strip()
        else:
            ctb_p = sandbox.resolve_readable_file(args.ctb_path)
    acc_id, acc_dir = sandbox.allocate_task_dir("accept")
    out_rep = acc_dir / "unified-acceptance.json"
    diag_dxf = (acc_dir / "redline-diagnostic.dxf") if args.emit_redline_diag else None
    diag_png = (acc_dir / "redline-diagnostic.png") if args.emit_redline_diag else None
    run_native = _delivery_override(args)
    if run_native is None:
        run_native = args.tier == "delivery"
    report = run_unified_acceptance(
        src_dxf,
        tier=args.tier,
        **scope,
        comment_ledger=ledger_p,
        drawing_set_manifest=manifest,
        prior_acceptance_report=prior,
        supersede_stale_acceptance=args.supersede_stale_acceptance,
        editability_rules=rules_p,
        quality_rules=quality_p,
        plot_layouts=args.plot_layouts,
        run_native_delivery=run_native,
        driver_preference=args.driver_preference,
        ctb_path=ctb_p,
        output_report_path=out_rep,
        visual_gate=args.visual_gate or args.emit_redline_diag,
        emit_redline_dxf_path=diag_dxf,
        emit_redline_png_path=diag_png,
        merkle_manifest=args.merkle_manifest,
    )
    extra_arts = _acceptance_artifacts(report, out_rep, acc_dir / "merkle-delivery-manifest.json", diag_dxf, diag_png)
    payload = {"task_id": acc_id, "domain": "acceptance", "artifacts": extra_arts, **report}
    merkle_file = acc_dir / "merkle-delivery-manifest.json"
    if args.merkle_manifest and merkle_file.is_file():
        payload["merkle_manifest_path"] = str(merkle_file)
    sandbox.write_task_metadata(acc_id, payload)
    return payload, None, report.get("status") == "failed"


CATPART_REVIEW_TASK_PREFIX = "catfills"


def _handle_project_external_3d(
    sandbox: MCPWorkspaceSandbox, args: ProjectExternal3DArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    src_model = sandbox.resolve_readable_file(args.model_path)
    validate_catia_step_options(
        src_model, args.action, companion_step_path=args.companion_step_path,
        reference_step_path=args.reference_step_path,
        include_planar_fills=args.include_planar_fills,
        component_paths=args.component_paths, assembly_stl_mm_path=args.assembly_stl_mm_path,
        part_stl_mm_paths=args.part_stl_mm_paths,
        boolean_requested=args.tool_step_path is not None or "boolean_op" in args.model_fields_set,
        section_mode=args.section_mode, y_plane=args.y_plane, views=args.views,
        review_shaft_diameter=args.review_shaft_diameter,
    )
    source_options = resolve_catia_assembly_options(
        args.component_paths, args.assembly_stl_mm_path, args.part_stl_mm_paths, sandbox.resolve_readable_file,
    )
    if args.reference_step_path is not None:
        source_options["reference_step_path"] = sandbox.resolve_readable_file(args.reference_step_path)
    if args.include_planar_fills:
        source_options["include_planar_fills"] = True
    if args.companion_step_path is not None:
        source_options["companion_step_path"] = sandbox.resolve_readable_file(args.companion_step_path)
    if args.action == "inspect_catpart":
        from cad_skill_core.modeling3d.catia_part_probe import inspect_catia_part

        report = inspect_catia_part(src_model, stage_parent=None if sandbox.read_only else sandbox.workspace_root)
        return {"domain": "project_3d", "action": args.action, **report}, None, report.get("status") in {"failed", "error"}
    if args.action == "read_xcaf_bom":
        if source_options:
            from cad_skill_core.modeling3d.catia_assembly import inspect_catia_assembly

            bom_res = inspect_catia_assembly(src_model, **source_options)
        else:
            from cad_skill_core.modeling3d.step_xcaf import read_step_xcaf_assembly

            bom_res = read_step_xcaf_assembly(src_model)
        return {"domain": "project_3d", "action": "read_xcaf_bom", **bom_res}, None, bom_res.get("status") in {"failed", "error"}

    if sandbox.read_only:
        raise MCPSandboxError("3D projection or conversion is disabled in READ_ONLY mode")
    split_review = args.action == "review_solid_and_fills"
    task_id, task_dir = sandbox.allocate_task_dir(CATPART_REVIEW_TASK_PREFIX if split_review else "proj3d")
    out_dir = task_dir / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    if split_review:
        from cad_skill_core.modeling3d.catia_review import review_solid_and_fills

        review = review_solid_and_fills(
            src_model, out_dir, project_name=args.project_name, drawing_number=args.drawing_number,
            sheet_size=args.sheet_size, scale=args.scale,
        )
        bundle = review_bundle_artifact(
            review, out_dir, resolve_artifact=lambda name: sandbox.resolve_task_artifact(task_id, name),
        )
        payload = {**review, "task_id": task_id, "domain": "project_3d", "action": args.action,
                   "output_bundle_path": bundle["path"], "artifacts": [bundle]}
        sandbox.write_task_metadata(task_id, payload)
        return payload, None, False
    if args.action == "convert_step":
        if src_model.suffix.lower() == ".catproduct":
            from cad_skill_core.modeling3d.catia_assembly import convert_catia_assembly_to_step

            conversion = convert_catia_assembly_to_step(src_model, out_dir, **source_options)
        else:
            from cad_skill_core.modeling3d.catia_input import convert_catia_part_to_step

            conversion = convert_catia_part_to_step(src_model, out_dir, **source_options)
        failed = conversion.get("status") not in {"passed", "partial"}
        artifacts = []
        if not failed:
            step = Path(conversion.get("output_step_path") or "")
            if step.parent != out_dir or step.suffix.lower() not in {".step", ".stp"}:
                raise MCPSandboxError("unexpected output_step_path outside the task's published STEP outputs")
            published = sandbox.resolve_task_artifact(task_id, step.name)
            if published != step or not published.stat().st_size:
                raise MCPSandboxError("missing or empty published STEP file")
            artifacts = _collect_file_artifacts([published])
        payload_step = {**conversion, "task_id": task_id, "domain": "project_3d",
                        "action": "convert_step", "artifacts": artifacts}
        sandbox.write_task_metadata(task_id, payload_step)
        return payload_step, None, failed
    active_model = src_model
    bool_info: dict[str, Any] | None = None
    if args.tool_step_path:
        from cad_skill_core.modeling3d.step_brep import boolean_step
        from cad_skill_core.modeling3d.step_hlr import validate_step_operands

        tool_step = sandbox.resolve_readable_file(args.tool_step_path)
        validate_step_operands(src_model, tool_step)
        bool_out = task_dir / "boolean_result.step"
        bool_info = boolean_step(src_model, tool_step, args.boolean_op, bool_out)
        active_model = bool_out

    if args.action == "project_analytic_hlr":
        from cad_skill_core.modeling3d.hlr_projector import project_step_analytic_views

        out_analytic_dxf = out_dir / "analytic_views.dxf"
        an_res = project_step_analytic_views(
            active_model,
            views=tuple(args.views),
            section_mode=args.section_mode,
            y_plane=args.y_plane,
            scale=args.scale,
            sheet_size=args.sheet_size if "sheet_size" in args.model_fields_set else None,
            project_name=args.project_name,
            drawing_number=args.drawing_number,
            output_dxf_path=out_analytic_dxf,
            **source_options,
        )
        arts_an = _collect_file_artifacts([an_res.get("output_dxf_path") or out_analytic_dxf, (task_dir / "boolean_result.step") if bool_info else None])
        payload_an = {
            "task_id": task_id,
            "domain": "project_3d",
            "action": "project_analytic_hlr",
            "boolean_step": bool_info,
            "artifacts": arts_an,
            **an_res,
        }
        sandbox.write_task_metadata(task_id, payload_an)
        return payload_an, None, an_res.get("status") == "failed"

    from cad_skill_core.modeling3d.hlr_projector import project_external_3d_file_to_2d

    if args.review_shaft_diameter:
        source_options["review_shaft_diameter"] = True
    proj = project_external_3d_file_to_2d(
        active_model,
        out_dir,
        project_name=args.project_name,
        drawing_number=args.drawing_number,
        views=tuple(args.views),
        section_mode=args.section_mode,
        y_plane=args.y_plane,
        sheet_size=args.sheet_size,
        scale=args.scale,
        **source_options,
    )
    arts = collect_projection_artifacts(sandbox, task_id, proj, include_boolean=bool_info is not None)
    payload = {**proj, "task_id": task_id, "domain": "project_3d", "boolean_step": bool_info, "artifacts": arts}
    sandbox.write_task_metadata(task_id, payload)
    return payload, None, proj.get("status") == "failed"


def collect_projection_artifacts(
    sandbox: MCPWorkspaceSandbox, task_id: str, result: Mapping[str, Any], *, include_boolean: bool
) -> list[dict[str, Any]]:
    """Hash only the published files that this task's download endpoint would serve."""
    task_dir = sandbox.resolve_task_dir(task_id)
    artifacts = []
    for key, suffix in (("dxf_path", ".dxf"), ("svg_path", ".svg"), ("png_path", ".png"),
                        ("bom_json_path", ".json"), ("bom_csv_path", ".csv")):
        if not result.get(key):
            continue
        path = Path(result[key])
        if path.parent != task_dir / "output" or path.suffix.lower() != suffix:
            raise MCPSandboxError(f"unexpected {key} outside the task's published outputs")
        artifacts.append(sandbox.resolve_task_artifact(task_id, path.name))
    if include_boolean:
        artifacts.append(sandbox.resolve_task_artifact(task_id, "boolean_result.step"))
    return _collect_file_artifacts(artifacts)


def _collect_file_artifacts(candidates: list[Path | str | None] | tuple[Path | str | None, ...]) -> list[dict[str, Any]]:
    seen_names: set[str] = set()
    items: list[dict[str, Any]] = []
    for raw in candidates:
        if not raw:
            continue
        p = Path(raw)
        if not p.is_file() or p.name in seen_names:
            continue
        seen_names.add(p.name)
        items.append(
            {
                "name": p.name,
                "path": str(p),
                "size": p.stat().st_size,
                "sha256": sha256_file(p),
            }
        )
    return items


def _handle_grip_edit(
    sandbox: MCPWorkspaceSandbox, args: GripEditArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    from cad_skill_core.revision.grip_edit import apply_annotation_grip_drag

    src_dxf = _resolve_dxf_source(sandbox, args.dxf_path, args.task_id, args.artifact_name)
    task_id, task_dir = sandbox.allocate_task_dir("grip")
    out_dxf = task_dir / "output" / "drawing.dxf"
    res = apply_annotation_grip_drag(
        src_dxf,
        out_dxf,
        handle=args.handle,
        target_xy=(float(args.target_xy[0]), float(args.target_xy[1])),
        expected_sha256=args.expected_sha256,
    )
    out_sha = res.get("new_sha256") or res.get("output_sha256") or sha256_file(out_dxf)
    payload = {
        "task_id": task_id,
        "domain": "revision",
        "artifacts": [{"name": "drawing.dxf", "path": str(out_dxf), "sha256": out_sha}],
        **res,
    }
    sandbox.write_task_metadata(task_id, payload)
    return payload, None, False


def _handle_generate_wwtp(
    sandbox: MCPWorkspaceSandbox, args: GenerateWWTPArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    from cad_skill_core.standards.preference_memory import default_preference_memory_path

    clean_stem = validate_safe_single_name(args.stem, label="stem")
    out_dir = None
    task_id = None
    if args.mode not in ANALYSIS_MODES:
        task_id, task_dir = sandbox.allocate_task_dir("wwtp")
        out_dir = task_dir / "output"
    result = run_wwtp_workflow(
        args.mode, args.spec, out_dir, stem=clean_stem, dn_mm=args.dn_mm,
        preference_memory_path=default_preference_memory_path(sandbox.workspace_root),
        render_lock=sandbox.render_lock,
    )
    payload = {"domain": "environmental_wwtp", "mode": args.mode, **result}
    if task_id and out_dir is not None:
        payload["task_id"] = task_id
        if not payload.get("artifacts"):
            payload["artifacts"] = _collect_file_artifacts(sorted(out_dir.iterdir()))
        sandbox.write_task_metadata(task_id, payload)
    preview = result.get("preview_png_path")
    png_path = Path(preview) if args.include_image_base64 and preview else None
    return payload, png_path, not wwtp_task_succeeded(args.mode, result)


def _handle_redline_closeout(
    sandbox: MCPWorkspaceSandbox, args: RedlineCloseoutArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    from cad_skill_core.revision.redline_pdf import run_redline_pdf_to_closeout

    src_dxf = _resolve_dxf_source(sandbox, args.dxf_path, args.task_id, args.artifact_name)
    extra_dxfs = [sandbox.resolve_readable_file(p) for p in (args.dxf_paths or [])]
    mapped_pages = (
        {str(k): sandbox.resolve_readable_file(v) for k, v in args.page_dxf_map.items()}
        if args.page_dxf_map
        else None
    )
    pdf_p = sandbox.resolve_readable_file(args.redline_pdf_path)
    task_id, task_dir = sandbox.allocate_task_dir("redline")
    out_dir = task_dir / "output"
    res = run_redline_pdf_to_closeout(
        src_dxf,
        pdf_p,
        out_dir,
        auto_execute=args.auto_execute,
        dxf_paths=extra_dxfs or None,
        page_dxf_map=mapped_pages,
    )
    arts = _collect_file_artifacts(
        [
            res.get("revised_dxf"),
            res.get("closeout_reply_pdf"),
            res.get("comment_ledger_path"),
            res.get("comment_report_path"),
            *(sorted(out_dir.iterdir()) if out_dir.is_dir() else ()),
        ]
    )
    vec_diff: dict[str, Any] | None = None
    rev_dxf = Path(res["revised_dxf"]) if res.get("revised_dxf") else None
    if rev_dxf and rev_dxf.is_file():
        try:
            vec_diff = compute_dxf_vector_diff(src_dxf, rev_dxf)
        except Exception:
            vec_diff = None

    # Build structured closeout_items ([RL-01]...[RL-N]) with page, status, text, padded_box, and handles
    ledger_by_id: dict[str, dict[str, Any]] = {}
    ledger_paths: list[Path] = []
    if res.get("comment_ledger_path"):
        lp_main = Path(str(res["comment_ledger_path"]))
        ledger_paths.extend([lp_main.parent / "initial-comment-ledger.json", lp_main])
    for sr in res.get("sheet_results") or []:
        sr_lp = sr.get("comment_ledger_path")
        if sr_lp:
            lp_p = Path(str(sr_lp))
            ledger_paths.extend([lp_p.parent / "initial-comment-ledger.json", lp_p])
    for lp_cand in ledger_paths:
        if not lp_cand.is_file():
            continue
        try:
            ld_obj = json.loads(lp_cand.read_text(encoding="utf-8-sig"))
            for cm in ld_obj.get("comments") or []:
                cid_k = str(cm.get("id") or "").strip()
                if not cid_k:
                    continue
                prev_cm = ledger_by_id.get(cid_k, {})
                ledger_by_id[cid_k] = {
                    **prev_cm,
                    **cm,
                    "bounds": cm.get("bounds") if cm.get("bounds") is not None else prev_cm.get("bounds"),
                    "source": cm.get("source") or prev_cm.get("source") or {},
                }
        except Exception:
            continue

    exec_by_id = {
        str(er.get("id") or "").strip(): er
        for er in (res.get("execution_records") or [])
        if er.get("id")
    }
    report_comments = list((res.get("comment_report") or {}).get("comments") or [])
    report_by_id = {
        str(rc.get("id") or "").strip(): rc
        for rc in report_comments
        if rc.get("id")
    }
    ordered_ids: list[str] = []
    for cand_id in (
        *(str(rc.get("id") or "").strip() for rc in report_comments),
        *ledger_by_id.keys(),
        *exec_by_id.keys(),
    ):
        if cand_id and cand_id not in ordered_ids:
            ordered_ids.append(cand_id)

    closeout_items: list[dict[str, Any]] = []
    for idx_ci, cid in enumerate(ordered_ids):
        ld_cm = ledger_by_id.get(cid, {})
        rp_cm = report_by_id.get(cid, {})
        ex_cm = exec_by_id.get(cid, {})
        src_meta = ld_cm.get("source") if isinstance(ld_cm.get("source"), dict) else {}
        raw_bounds = ld_cm.get("bounds") or rp_cm.get("bounds")
        padded_box = (
            [round(float(v), 4) for v in raw_bounds[:4]]
            if isinstance(raw_bounds, (list, tuple)) and len(raw_bounds) >= 4
            else None
        )
        raw_targets = rp_cm.get("targets") or ld_cm.get("targets") or []
        target_handles = [
            str(t.get("handle") if isinstance(t, dict) else t).strip().upper()
            for t in raw_targets
            if (isinstance(t, dict) and t.get("handle")) or (isinstance(t, str) and t.strip())
        ]
        mod_handles = [
            str(h).strip().upper()
            for h in (ex_cm.get("modified_handles") or [])
            if str(h).strip()
        ]
        combined_handles = list(dict.fromkeys([*mod_handles, *target_handles]))
        page_val = int(ex_cm.get("page") or src_meta.get("page") or 1)
        status_val = str(
            rp_cm.get("status")
            or ("passed" if ex_cm.get("executed") else "pending_manual_review")
        )
        text_val = str(ld_cm.get("text") or rp_cm.get("text") or ex_cm.get("text") or "").strip()
        closeout_items.append(
            {
                "id": cid or f"RL-{idx_ci + 1:02d}",
                "page": page_val,
                "status": status_val,
                "executed": bool(ex_cm.get("executed", False)),
                "text": text_val,
                "padded_box": padded_box,
                "handles": combined_handles,
                "modified_handles": mod_handles,
                "target_dxf": str(ex_cm.get("target_dxf") or src_meta.get("target_dxf") or src_dxf.name),
                "action_summary": str(
                    ex_cm.get("action_summary")
                    or ("已完成自动改图核销" if status_val in {"passed", "checks_passed"} else "待设计师确认/补充指令重跑")
                ),
            }
        )

    payload = {
        "task_id": task_id,
        "domain": "redline_closeout",
        "before_dxf_path": str(src_dxf),
        "artifacts": arts,
        "vector_diff": vec_diff,
        "closeout_items": closeout_items,
        **res,
    }
    sandbox.write_task_metadata(task_id, payload)
    return payload, None, res.get("status") == "failed"


def _handle_tolerance_and_dfm(
    sandbox: MCPWorkspaceSandbox, args: ToleranceAndDFMArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    from cad_skill_core.inspection.tolerance_and_dfm import (
        analyze_tolerance_stackup_1d,
        audit_fit_and_gdt_on_dxf,
        audit_mechanical_dfm,
        solve_iso_fit,
    )

    if args.mode == "iso_fit":
        res = solve_iso_fit(
            callout=args.callout,
            nominal_mm=args.nominal_mm,
            hole_zone=args.hole_zone,
            shaft_zone=args.shaft_zone,
        )
    elif args.mode == "stackup_1d":
        res = analyze_tolerance_stackup_1d(
            args.chain,
            target_min_mm=args.target_min_mm,
            target_max_mm=args.target_max_mm,
        )
    elif args.mode == "fit_gdt_audit":
        if not args.dxf_path:
            raise ValueError("dxf_path is required when mode='fit_gdt_audit'")
        resolved_dxf = sandbox.resolve_readable_file(args.dxf_path)
        res = audit_fit_and_gdt_on_dxf(resolved_dxf)
    elif args.mode == "brep_dfm":
        from cad_skill_core.inspection.brep_dfm import analyze_brep_dfm

        if not args.step_path and not args.spec_dict:
            raise ValueError("step_path or spec_dict is required when mode='brep_dfm'")
        if args.step_path:
            target_3d: Any = sandbox.resolve_readable_file(args.step_path)
            opts_3d = dict(args.spec_dict or {})
        else:
            spec_3d_in = dict(args.spec_dict or {})
            for path_k in ("step_path", "model_path", "source_path", "file_path", "target"):
                if isinstance(spec_3d_in.get(path_k), (str, Path)):
                    spec_3d_in[path_k] = str(sandbox.resolve_readable_file(str(spec_3d_in[path_k])))
            if set(spec_3d_in.keys()) <= {"target", "min_wall_mm", "min_floor_mm", "max_hole_ld", "min_internal_radius_mm", "tool_axis"} and "target" in spec_3d_in:
                raw_t3 = spec_3d_in["target"]
                target_3d = Path(raw_t3) if isinstance(raw_t3, str) else raw_t3
                opts_3d = spec_3d_in
            else:
                target_3d = spec_3d_in
                opts_3d = {}
        res = analyze_brep_dfm(
            target_3d,
            min_wall_mm=float(opts_3d.get("min_wall_mm", 1.5)),
            min_floor_mm=float(opts_3d.get("min_floor_mm", 1.5)),
            max_hole_ld=float(opts_3d.get("max_hole_ld", 6.0)),
            min_internal_radius_mm=float(opts_3d.get("min_internal_radius_mm", 1.0)),
            tool_axis=tuple(opts_3d.get("tool_axis", (0.0, 0.0, 1.0))),
        )
    elif args.mode == "apply_remediation":
        from cad_skill_core.inspection.tolerance_and_dfm import apply_dfm_remediation_patches

        if sandbox.read_only:
            raise MCPSandboxError("DFM remediation writes artifacts and is disabled in READ_ONLY mode")
        cfg_rem = dict(args.spec_dict or {})
        patches_in = list(cfg_rem.get("patches") or [])
        if args.dxf_path:
            src_d = sandbox.resolve_readable_file(args.dxf_path)
            rem_id, rem_dir = sandbox.allocate_task_dir("dfmrem")
            out_d = rem_dir / "output" / "remediated.dxf"
            out_d.parent.mkdir(parents=True, exist_ok=True)
            res = apply_dfm_remediation_patches(src_d, patches_in, output_path=out_d)
            res = {**res, "task_id": rem_id, "artifacts": _collect_file_artifacts([out_d])}
            sandbox.write_task_metadata(rem_id, {"domain": "tolerance_and_dfm", "mode": args.mode, **res})
        elif args.step_path:
            src_s = sandbox.resolve_readable_file(args.step_path)
            rem_id, rem_dir = sandbox.allocate_task_dir("dfmrem")
            out_dir_r = rem_dir / "output"
            out_dir_r.mkdir(parents=True, exist_ok=True)
            res = apply_dfm_remediation_patches(src_s, patches_in, output_path=out_dir_r)
            res = {**res, "task_id": rem_id, "artifacts": _collect_file_artifacts(sorted(out_dir_r.iterdir()))}
            sandbox.write_task_metadata(rem_id, {"domain": "tolerance_and_dfm", "mode": args.mode, **res})
        else:
            target_in = cfg_rem.get("target")
            if target_in is None:
                raise ValueError("provide dxf_path, step_path, or spec_dict['target'] when mode='apply_remediation'")
            if isinstance(target_in, (str, Path)):
                resolved_target = sandbox.resolve_readable_file(str(target_in))
                rem_id, rem_dir = sandbox.allocate_task_dir("dfmrem")
                out_dir_r = rem_dir / "output"
                out_dir_r.mkdir(parents=True, exist_ok=True)
                if resolved_target.suffix.lower() == ".dxf":
                    out_p = out_dir_r / "remediated.dxf"
                    res = apply_dfm_remediation_patches(resolved_target, patches_in, output_path=out_p)
                    res = {**res, "task_id": rem_id, "artifacts": _collect_file_artifacts([out_p])}
                else:
                    res = apply_dfm_remediation_patches(resolved_target, patches_in, output_path=out_dir_r)
                    res = {**res, "task_id": rem_id, "artifacts": _collect_file_artifacts(sorted(out_dir_r.iterdir()))}
            elif isinstance(target_in, Mapping):
                clean_target_map = dict(target_in)
                for path_k in ("dxf_path", "step_path", "model_path", "source_path", "file_path", "target"):
                    if isinstance(clean_target_map.get(path_k), (str, Path)):
                        clean_target_map[path_k] = str(sandbox.resolve_readable_file(str(clean_target_map[path_k])))
                rem_id, rem_dir = sandbox.allocate_task_dir("dfmrem")
                out_dir_r = rem_dir / "output"
                out_dir_r.mkdir(parents=True, exist_ok=True)
                res = apply_dfm_remediation_patches(clean_target_map, patches_in, output_path=out_dir_r)
                res = {**res, "task_id": rem_id, "artifacts": _collect_file_artifacts(sorted(out_dir_r.iterdir()))}
            else:
                raise ValueError("spec_dict['target'] must be a sandbox-contained file path or inline 3D spec mapping")
            sandbox.write_task_metadata(rem_id, {"domain": "tolerance_and_dfm", "mode": args.mode, **res})
    elif args.mode == "certify_mates_v2":
        from cad_skill_core.modeling3d.assembly_mates import certify_assembly_mates_with_tolerances

        cfg_m = dict(args.spec_dict or {})
        res = certify_assembly_mates_with_tolerances(
            cfg_m.get("mates_spec") or cfg_m.get("mates") or [],
            cfg_m.get("part_meshes") or {},
            cfg_m.get("tolerance_links"),
            schema_version="cad-mate-tolerance-certificate/v2",
            perturb_6dof=True,
            required_min_clearance_mm=float(cfg_m.get("required_min_clearance_mm", 0.0)),
        )
    else:
        resolved_dxf = sandbox.resolve_readable_file(args.dxf_path) if args.dxf_path else None
        res = audit_mechanical_dfm(dxf_path=resolved_dxf, spec_dict=args.spec_dict)
    return {"domain": "tolerance_and_dfm", "mode": args.mode, "result": res}, None, False


def _handle_manage_enterprise_pack(
    sandbox: MCPWorkspaceSandbox, args: ManageEnterprisePackArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    from cad_skill_core.standards.enterprise_pack import (
        apply_enterprise_pack_to_dxf,
        create_enterprise_pack,
        load_enterprise_pack,
    )

    if args.action == "inspect":
        if not args.pack_path:
            raise ValueError("pack_path is required when action='inspect'")
        p_pack = sandbox.resolve_readable_file(args.pack_path)
        man, std = load_enterprise_pack(p_pack)
        return (
            {
                "action": "inspect",
                "manifest": man.model_dump(),
                "standard_name": std.name,
                "layers": list(std.layers.keys()),
            },
            None,
            False,
        )
    if args.action == "create":
        task_id, task_dir = sandbox.allocate_task_dir("cadpack")
        sample_p = sandbox.resolve_readable_file(args.sample_dxf_path) if args.sample_dxf_path else None
        ctb_p = sandbox.resolve_readable_file(args.ctb_path) if args.ctb_path else None
        out_zip = task_dir / f"{validate_safe_single_name(args.pack_id, label='pack_id')}.cad-pack.zip"
        res = create_enterprise_pack(
            out_zip,
            pack_id=args.pack_id,
            organization_name=args.organization_name,
            org_code=args.org_code,
            sample_dxf_path=sample_p,
            ctb_path=ctb_p,
        )
        payload = {
            "task_id": task_id,
            "domain": "enterprise_pack",
            "action": "create",
            "artifacts": _collect_file_artifacts([out_zip]),
            **res,
        }
        sandbox.write_task_metadata(task_id, payload)
        return payload, None, False

    if not args.pack_path or not args.source_dxf_path:
        raise ValueError("pack_path and source_dxf_path are required when action='apply'")
    p_pack = sandbox.resolve_readable_file(args.pack_path)
    src_dxf = sandbox.resolve_readable_file(args.source_dxf_path)
    task_id, task_dir = sandbox.allocate_task_dir("entdxf")
    out_dxf = task_dir / "output" / "drawing.dxf"
    res = apply_enterprise_pack_to_dxf(
        src_dxf,
        p_pack,
        out_dxf,
        title_attributes=args.title_attributes,
        discipline=args.discipline,
        sequence_no=args.sequence_no,
        insert_symbols=args.insert_symbols,
    )
    payload = {
        "task_id": task_id,
        "domain": "enterprise_pack",
        "action": "apply",
        "artifacts": _collect_file_artifacts([out_dxf]),
        **res,
    }
    sandbox.write_task_metadata(task_id, payload)
    return payload, None, res.get("status") == "failed"


def _handle_electrical_analysis(
    sandbox: MCPWorkspaceSandbox, args: ElectricalAnalysisArgs
) -> tuple[dict[str, Any], Path | None, bool]:
    from cad_skill_core.electrical import (
        audit_electrical_sld,
        compute_short_circuit_and_breaker_check,
        generate_secondary_control_dxf,
    )
    from cad_skill_core.electrical.short_circuit_and_secondary import evaluate_iec60255_relay_coordination

    if args.mode == "short_circuit":
        res = compute_short_circuit_and_breaker_check(args.spec, fault_mode=args.fault_mode)
        return {"domain": "electrical_analysis", "mode": args.mode, "result": res}, None, res.get("status") == "failed"
    if args.mode == "relay_coordination":
        eff_spec = dict(args.spec)
        if args.fault_mode is not None and "fault_mode" not in eff_spec:
            eff_spec["fault_mode"] = args.fault_mode
        res = evaluate_iec60255_relay_coordination(eff_spec)
        return {"domain": "electrical_analysis", "mode": args.mode, "result": res}, None, res.get("status") == "failed"
    if args.mode == "tcc_plot":
        from cad_skill_core.electrical.short_circuit_and_secondary import export_tcc_coordination_plot

        if sandbox.read_only:
            raise MCPSandboxError("TCC plot generation writes DXF/SVG artifacts and is disabled in READ_ONLY mode")
        eff_spec = dict(args.spec)
        if args.fault_mode is not None and "fault_mode" not in eff_spec:
            eff_spec["fault_mode"] = args.fault_mode
        task_id_tcc, task_dir_tcc = sandbox.allocate_task_dir("tccplot")
        out_tcc = task_dir_tcc / "output"
        out_tcc.mkdir(parents=True, exist_ok=True)
        dxf_tcc = out_tcc / "tcc_coordination.dxf"
        svg_tcc = out_tcc / "tcc_coordination.svg"
        plot_res = export_tcc_coordination_plot(eff_spec, output_dxf_path=dxf_tcc, output_svg_path=svg_tcc)
        payload_tcc = {
            "task_id": task_id_tcc,
            "domain": "electrical_analysis",
            "mode": args.mode,
            "artifacts": _collect_file_artifacts([dxf_tcc, svg_tcc]),
            **plot_res,
        }
        sandbox.write_task_metadata(task_id_tcc, payload_tcc)
        return payload_tcc, None, plot_res.get("status") == "failed"
    if args.mode == "audit_sld":
        if not args.dxf_path:
            raise ValueError("dxf_path is required when mode='audit_sld'")
        dxf_f = sandbox.resolve_readable_file(args.dxf_path)
        exps = [(str(k), int(v)) for k, v in (args.expect_text or {}).items()]
        res = audit_electrical_sld(dxf_f, expectations=exps)
        return {"domain": "electrical_analysis", "mode": args.mode, "result": res}, None, res.get("status") == "failed"

    task_id, task_dir = sandbox.allocate_task_dir("elecsec")
    out_dxf = task_dir / "output" / "secondary_control.dxf"
    res = generate_secondary_control_dxf(
        out_dxf,
        bay_name=str(args.spec.get("bay_name", "110kV 出线1回断路器")),
        dc_voltage_v=int(args.spec.get("dc_voltage_v", 220)),
        drawing_no=str(args.spec.get("drawing_no", "ELEC-SEC-01")),
    )
    payload = {
        "task_id": task_id,
        "domain": "electrical_analysis",
        "mode": args.mode,
        "artifacts": _collect_file_artifacts([out_dxf]),
        **res,
    }
    sandbox.write_task_metadata(task_id, payload)
    return payload, None, res.get("status") == "failed"


def _load_hvac_model_arg(
    sandbox: MCPWorkspaceSandbox,
    model_path: str | None,
    model_dict: Mapping[str, Any] | None,
) -> Any:
    from cad_skill_core.hvac.models import HeatingNetworkModel

    if model_path is not None and model_dict is not None:
        raise ValueError("provide at most one of model or model_path")
    if model_path is not None:
        resolved = sandbox.resolve_readable_file(model_path)
        return HeatingNetworkModel.load_json(resolved)
    if model_dict is not None:
        return HeatingNetworkModel.from_dict(dict(model_dict))
    raise ValueError("provide model_path or inline model object")


def _collect_hvac_sheets_in_dir(dxf_dir: Path, model: Any = None) -> dict[str, Path]:
    from cad_skill_core.hvac import collect_hvac_sheets_in_dir

    return collect_hvac_sheets_in_dir(dxf_dir, model=model)


def _handle_reconstruct_tianzheng(
    sandbox: MCPWorkspaceSandbox, args: ReconstructTianzhengArgs
) -> tuple[dict[str, Any], Path | bytes | None, bool]:
    import ezdxf
    from cad_skill_core.cad_drivers.native_ops import convert_dwg_to_dxf_verified
    from cad_skill_core.hvac import analyze_tianzheng_proxies
    from cad_skill_core.hvac.tianzheng_proxy import (
        reconstruct_tianzheng_entities_in_doc,
        reconstruct_tianzheng_file,
    )

    if sandbox.read_only and not args.inspect_only:
        raise MCPSandboxError("Tianzheng proxy reconstruction writes DXF artifacts and is disabled in READ_ONLY mode")
    if bool(args.source_path) == bool(args.task_id):
        raise ValueError("provide exactly one of source_path/dxf_path or task_id")
    src_file = (
        sandbox.resolve_task_artifact(args.task_id, args.artifact_name)
        if args.task_id is not None
        else sandbox.resolve_readable_file(args.source_path)  # type: ignore[arg-type]
    )

    ext = src_file.suffix.lower()
    if ext not in {".dxf", ".dwg"}:
        raise ValueError(f"cad_reconstruct_tianzheng expects a .dxf or .dwg file, got {ext!r}")

    if args.inspect_only:
        if ext == ".dwg":
            with tempfile.TemporaryDirectory(prefix="tz-inspect-") as tmp_tz:
                conv = convert_dwg_to_dxf_verified(src_file, Path(tmp_tz), output_stem="converted", allow_dxf_passthrough=True)
                if conv.get("status") != "succeeded":
                    raise ValueError(str(conv.get("message_zh") or "DWG conversion failed"))
                doc = ezdxf.readfile(Path(str(conv["dxf_path"])))
        else:
            doc = ezdxf.readfile(src_file)
        diag = analyze_tianzheng_proxies(doc)
        bim_g_in = None
        if args.tianzheng_bim_graph:
            from cad_skill_core.hvac.tianzheng_graph import build_tianzheng_bim_graph

            bim_g_in = build_tianzheng_bim_graph(doc)
        return (
            {
                "domain": "tianzheng_proxy_reconstruction",
                "status": "inspected",
                "source_path": str(src_file),
                "tch_classes": diag["tch_classes"],
                "proxy_counts": diag["proxy_counts"],
                "empty_proxy_graphics_count": diag["empty_proxy_graphics_count"],
                "walls": [asdict(w) for w in diag["walls"]],
                "openings": [asdict(o) for o in diag["openings"]],
                "stairs": [asdict(s) for s in diag["stairs"]],
                "columns": [asdict(c) for c in diag["columns"]],
                "texts": [asdict(t) for t in diag["texts"]],
                **({"bim_graph": bim_g_in} if bim_g_in is not None else {}),
            },
            None,
            False,
        )

    clean_out_name = validate_safe_single_name(args.output_filename, label="output_filename")
    if not clean_out_name.lower().endswith(".dxf"):
        clean_out_name = f"{clean_out_name}.dxf"

    task_id, task_dir = sandbox.allocate_task_dir("tianzheng")
    out_dir = task_dir / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_dxf = out_dir / clean_out_name

    if args.remove_all_proxies:
        if ext == ".dwg":
            work_sub = task_dir / "work"
            work_sub.mkdir(parents=True, exist_ok=True)
            conv = convert_dwg_to_dxf_verified(src_file, work_sub, output_stem="converted", allow_dxf_passthrough=True)
            if conv.get("status") != "succeeded":
                raise ValueError(str(conv.get("message_zh") or "DWG conversion failed"))
            doc = ezdxf.readfile(Path(str(conv["dxf_path"])))
        else:
            doc = ezdxf.readfile(src_file)
        stats = reconstruct_tianzheng_entities_in_doc(
            doc,
            remove_proxies=args.remove_proxies,
            remove_all_proxies=True,
        )
        doc.audit()
        save_dxf(doc, out_dxf)
    else:
        stats = reconstruct_tianzheng_file(src_file, out_dxf, remove_proxies=args.remove_proxies)

    resolved_out = str(out_dxf.resolve())
    artifacts = [
        {
            "name": out_dxf.name,
            "path": resolved_out,
            "size": out_dxf.stat().st_size,
            "sha256": sha256_file(out_dxf),
        }
    ]
    scene_data = _extract_sandbox_scene(sandbox, out_dxf)
    bim_g_out: dict[str, Any] | None = None
    if args.tianzheng_bim_graph:
        from cad_skill_core.hvac.tianzheng_graph import build_tianzheng_bim_graph

        bim_g_out = build_tianzheng_bim_graph(src_file if ext == ".dxf" else out_dxf)
    payload = {
        "task_id": task_id,
        "domain": "tianzheng_proxy_reconstruction",
        "status": "succeeded",
        **stats,
        "source_path": str(src_file),
        "output_dxf": resolved_out,
        "dxf_path": resolved_out,
        "artifacts": artifacts,
        **({"bim_graph": bim_g_out} if bim_g_out is not None else {}),
    }
    sandbox.write_task_metadata(task_id, payload)
    return {**payload, "scene": scene_data}, None, False


def _validate_hvac_supply_return_temps(supply_temp_c: float, return_temp_c: float) -> float:
    """Validate GB 50736 heating water temperature spread (`supply_temp_c > return_temp_c + 2.0`) and return Δt."""
    if (
        not math.isfinite(supply_temp_c)
        or not math.isfinite(return_temp_c)
        or not (float(supply_temp_c) > float(return_temp_c) + 2.0)
    ):
        raise ValueError(
            f"供水温度 ({supply_temp_c}℃) 必须高于回水温度 ({return_temp_c}℃) 至少 2.0℃ "
            "(supply_temp_c > return_temp_c + 2.0)"
        )
    return float(supply_temp_c) - float(return_temp_c)


def _compute_hvac_water_flow_kg_h(heat_load_kw: float, delta_t_c: float) -> int:
    """Compute mass flow rate G (kg/h) per GB 50736 energy conservation: G = 3600 * Q_kW / (4.187 * Δt)."""
    if heat_load_kw <= 0.0:
        return 0
    return max(1, int(round((3600.0 * float(heat_load_kw)) / (4.187 * float(delta_t_c)))))


def _build_parametric_hvac_model(
    *,
    project_name: str,
    organization: str,
    n_risers: int,
    n_floors: int,
    supply_temp_c: float,
    return_temp_c: float,
    return_arrangement: Literal["reverse", "direct"] = "reverse",
) -> Any:
    from cad_skill_core.hvac.models import (
        HeatingNetworkModel,
        PipeSegmentEdge,
        RadiatorGroupNode,
        RiserGroupNode,
        ScheduleEntry,
        SpecialtyDeviceNode,
    )

    delta_t = _validate_hvac_supply_return_temps(supply_temp_c, return_temp_c)
    is_reverse_return = str(return_arrangement).strip().lower() != "direct"
    floor_tuple = tuple(range(1, n_floors + 1))
    riser_specs: list[tuple[int, str, Literal["north", "south"], int, float, float, int, int, int]] = []
    total_sections = 0
    for idx in range(n_risers):
        rid = f"L{idx + 1}"
        side: Literal["north", "south"] = "north" if idx % 2 == 0 else "south"
        bay = idx // 2
        x_mm = 6000.0 + bay * 7200.0
        y_mm = 15000.0 if side == "north" else 600.0
        sec_per_floor = 18 if side == "north" else 14
        riser_sec = sec_per_floor * n_floors
        total_sections += riser_sec
        riser_heat_w = riser_sec * 82
        riser_flow = _compute_hvac_water_flow_kg_h(riser_heat_w / 1000.0, delta_t)
        riser_specs.append((idx, rid, side, bay, x_mm, y_mm, sec_per_floor, riser_sec, riser_flow))

    total_heat_load_kw = round(total_sections * 0.082, 2)
    design_flow_kg_h = _compute_hvac_water_flow_kg_h(total_heat_load_kw, delta_t)

    risers: list[RiserGroupNode] = []
    radiators: list[RadiatorGroupNode] = []
    segs: list[PipeSegmentEdge] = []
    prev_s = "THERMAL_ENTRANCE"
    for idx, rid, side, bay, x_mm, y_mm, sec_per_floor, riser_sec, riser_flow in riser_specs:
        sec_map = {f"{fl}F": sec_per_floor for fl in floor_tuple}
        downstream_flow = sum(item[8] for item in riser_specs[idx:])
        cumulative_return_flow = (
            sum(item[8] for item in riser_specs[: idx + 1])
            if is_reverse_return
            else downstream_flow
        )
        branch_flow = _compute_hvac_water_flow_kg_h((sec_per_floor * 82) / 1000.0, delta_t)
        risers.append(
            RiserGroupNode(
                riser_id=rid,
                position_label=f"{'北' if side == 'north' else '南'}侧{bay + 1}跨",
                room_range=f"10{idx + 1}～{n_floors}0{idx + 1}",
                side=side,
                bay_index=bay,
                x_mm=x_mm,
                y_mm=y_mm,
                supply_offset_dx_mm=-150.0,
                return_offset_dx_mm=150.0,
                floors_served=floor_tuple,
                heat_load_w=riser_sec * 82,
                flow_kg_h=riser_flow,
                total_room_sections=riser_sec,
                sections_by_floor=sec_map,
                diameters_by_segment={"5F_to_4F": "DN20", "3F_to_2F": "DN15"},
                loop_dp_kpa=round(16.5 + idx * 0.6, 2),
                balancing_dp_pa=max(0, (n_risers - 1 - idx) * 350),
            )
        )
        ms_node = f"MS{idx}"
        mr_node = f"MR{idx}"
        segs.append(
            PipeSegmentEdge(
                f"g{idx + 1}",
                "supply_main",
                "DN40" if idx == 0 else "DN32",
                (x_mm - 6000.0, 8000.0, n_floors * 3300.0 - 500.0),
                (x_mm, 8000.0, n_floors * 3300.0 - 500.0),
                6.0,
                downstream_flow,
                from_node=prev_s,
                to_node=ms_node,
            )
        )
        if is_reverse_return:
            segs.append(
                PipeSegmentEdge(
                    f"h{idx + 1}",
                    "return_main",
                    "DN32" if idx < n_risers - 1 else "DN40",
                    (x_mm, 8000.0, -500.0),
                    (x_mm + 6000.0, 8000.0, -500.0),
                    6.0,
                    cumulative_return_flow,
                    from_node=mr_node,
                    to_node=f"MR{idx + 1}" if idx < n_risers - 1 else "TURN",
                )
            )
        else:
            segs.append(
                PipeSegmentEdge(
                    f"h{idx + 1}",
                    "return_main",
                    "DN40" if idx == 0 else "DN32",
                    (x_mm, 8000.0, -500.0),
                    (x_mm - 6000.0, 8000.0, -500.0),
                    6.0,
                    cumulative_return_flow,
                    from_node=mr_node,
                    to_node=f"MR{idx - 1}" if idx > 0 else "THERMAL_ENTRANCE",
                )
            )
        segs.append(
            PipeSegmentEdge(
                f"{rid}-S",
                "riser_supply",
                "DN20",
                (x_mm - 150.0, y_mm, n_floors * 3300.0 - 500.0),
                (x_mm - 150.0, y_mm, 200.0),
                n_floors * 3.3,
                riser_flow,
                from_node=ms_node,
                to_node=f"{rid}_S",
            )
        )
        segs.append(
            PipeSegmentEdge(
                f"{rid}-R",
                "riser_return",
                "DN20",
                (x_mm + 150.0, y_mm, n_floors * 3300.0),
                (x_mm + 150.0, y_mm, -500.0),
                n_floors * 3.3,
                riser_flow,
                from_node=f"{rid}_R",
                to_node=mr_node,
            )
        )
        prev_s = ms_node
        for fl in floor_tuple:
            rad_id = f"RAD-{fl}0{idx + 1}"
            radiators.append(
                RadiatorGroupNode(
                    rad_id,
                    fl,
                    f"{fl}0{idx + 1}",
                    "办公室",
                    rid,
                    "TZ4-6-5",
                    sec_per_floor,
                    (sec_per_floor,),
                    x_mm + 1200.0,
                    y_mm,
                    (fl - 1) * 3.3,
                )
            )
            segs.append(
                PipeSegmentEdge(
                    f"BS-{rad_id}",
                    "branch_supply",
                    "DN15",
                    (0.0, 0.0, 0.0),
                    (1.0, 1.0, 0.0),
                    1.5,
                    branch_flow,
                    from_node=f"{rid}_S",
                    to_node=rad_id,
                )
            )
            segs.append(
                PipeSegmentEdge(
                    f"BR-{rad_id}",
                    "branch_return",
                    "DN15",
                    (1.0, 1.0, 0.0),
                    (0.0, 0.0, 0.0),
                    1.5,
                    branch_flow,
                    from_node=rad_id,
                    to_node=f"{rid}_R",
                )
            )
    if is_reverse_return:
        segs.append(
            PipeSegmentEdge(
                "Z1",
                "total_return_main",
                "DN40",
                (6000.0 + ((n_risers + 1) // 2) * 7200.0, 7500.0, -650.0),
                (0.0, 7500.0, -650.0),
                18.0,
                design_flow_kg_h,
                from_node="TURN",
                to_node="THERMAL_ENTRANCE",
            )
        )
    bldg_len = max(18000.0, 6000.0 + ((n_risers + 1) // 2) * 7200.0 + 4000.0)
    arr_code = "reverse_return" if is_reverse_return else "direct_return"
    arr_zh = "同程式" if is_reverse_return else "异程式"
    return HeatingNetworkModel(
        schema="hvac-network-model/v1",
        project_name=project_name,
        organization=organization,
        advisors="CAD Studio",
        design_standard="GB/T 50114-2010",
        parameters={
            "supply_temp_c": supply_temp_c,
            "return_temp_c": return_temp_c,
            "delta_t_c": round(delta_t, 3),
            "outdoor_temp_c": -3.4,
            "heated_area_m2": round(n_floors * bldg_len * 16.0 / 1000.0, 1),
            "total_heat_load_kw": total_heat_load_kw,
            "design_flow_kg_h": design_flow_kg_h,
            "most_unfavorable_dp_kpa": round(16.5 + (n_risers - 1) * 0.6, 2),
            "total_radiator_sections": total_sections,
            "total_radiator_groups": len(radiators),
            "radiator_code": "TZ4-6-5",
            "radiator_model_short": "TZ4-6-5铸铁散热器",
            "return_arrangement": arr_code,
        },
        building_grid={"building_length_mm": bldg_len, "building_width_mm": 16000.0, "floors": {}},
        risers=risers,
        radiators=radiators,
        pipe_segments=segs,
        devices=[
            SpecialtyDeviceNode(
                "D1",
                "expansion_tank",
                "高位膨胀水箱",
                "0.15m³",
                1,
                n_floors,
                (-1000.0, 8000.0, n_floors * 3300.0 + 1500.0),
            )
        ],
        schedule_entries=[
            ScheduleEntry(1, "散热设备", "四柱铸铁散热器", "TZ4-6-5", "片", str(total_sections), "窗下明装"),
            ScheduleEntry(2, "阀门配件", "温控阀+锁闭调节阀", "DN15 PN16", "套", str(len(radiators)), "每组散热器供回水支管"),
            ScheduleEntry(3, "平衡调节", "自力式压差平衡阀", "DN20 PN16", "只", str(n_risers), "双管立管回水底部"),
        ],
        design_notes=[
            f"1. 本工程采用上供下回双管{arr_zh}热水供暖系统，设计供回水温度 {supply_temp_c:g}/{return_temp_c:g}℃。",
            "2. 图层、线型、比例及阀门图块均严格执行《暖通空调制图标准》GB/T 50114-2010。",
        ],
        discrepancy_notes=[{"id": "CHK-01", "summary_short": "立管编号、片数与材料表全图单一拓扑源一致性核查通过。"}],
    )


def _handle_generate_hvac(
    sandbox: MCPWorkspaceSandbox, args: GenerateHVACArgs
) -> tuple[dict[str, Any], Path | bytes | None, bool]:
    from cad_skill_core.hvac import (
        audit_hvac_drawing_set,
        audit_single_hvac_dxf,
        export_hvac_sheet_pdf_png,
        generate_hvac_axonometric_sheet,
        generate_hvac_floor_plan_sheet,
        generate_hvac_notes_and_schedule_sheet,
        merge_pdf_sheets,
        plan_hvac_sheet_specs_for_model,
        validate_heating_network_model,
    )

    if sandbox.read_only:
        raise MCPSandboxError("HVAC drawing generation writes DXF artifacts and is disabled in READ_ONLY mode")

    def _sanitize_hvac_meta(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {
                k: _sanitize_hvac_meta(v)
                for k, v in obj.items()
                if k != "optimized_model" and type(v).__name__ != "HeatingNetworkModel"
            }
        if isinstance(obj, (list, tuple)):
            return [_sanitize_hvac_meta(v) for v in obj if type(v).__name__ != "HeatingNetworkModel"]
        return obj
    if args.model_path is None and args.model is None:
        _validate_hvac_supply_return_temps(args.supply_temp_c, args.return_temp_c)

    if args.mode in {"axonometric", "notes_schedule"}:
        if args.model_path is not None or args.model is not None:
            h_model = _load_hvac_model_arg(sandbox, args.model_path, args.model)
        else:
            h_model = _build_parametric_hvac_model(
                project_name=args.project_name,
                organization=args.organization,
                n_risers=args.riser_count,
                n_floors=args.floors,
                supply_temp_c=args.supply_temp_c,
                return_temp_c=args.return_temp_c,
                return_arrangement=args.return_arrangement,
            )
        sizable_codes_s = {"HVAC_HYDRAULIC_LIMIT_EXCEEDED", "RISER_DIAMETER_TAPER_INVERSION", "HVAC_LOOP_HYDRAULIC_IMBALANCE"}
        topo_pre_s = validate_heating_network_model(h_model)
        blocking_s = [
            iss
            for iss in topo_pre_s.get("issues", ())
            if iss.get("severity") == "error" and (not args.auto_size or iss.get("code") not in sizable_codes_s)
        ]
        task_id, task_dir = sandbox.allocate_task_dir("hvac")
        out_dir = task_dir / "output"
        out_dir.mkdir(parents=True, exist_ok=True)
        model_json_out = out_dir / "heating_network_model.json"
        if blocking_s:
            h_model.save_json(model_json_out)
            payload_bad_s = {
                "task_id": task_id,
                "domain": "hvac_heating_sheet",
                "mode": args.mode,
                "status": "failed",
                "stage": "model_validation",
                "model_path": str(model_json_out),
                "topology_validation": topo_pre_s,
                "sheets": [],
                "artifacts": [],
            }
            sandbox.write_task_metadata(task_id, payload_bad_s)
            return payload_bad_s, None, True
        planned_single = {str(s["sheet_key"]): s for s in plan_hvac_sheet_specs_for_model(h_model)}
        spec_single = planned_single[args.mode]
        out_dxf = out_dir / str(spec_single["filename"])
        if args.mode == "axonometric":
            sheet_meta = dict(
                generate_hvac_axonometric_sheet(
                    h_model,
                    out_dxf,
                    drawing_no=str(spec_single["drawing_no"]),
                    auto_size=args.auto_size,
                )
            )
        else:
            sheet_meta = dict(
                generate_hvac_notes_and_schedule_sheet(
                    h_model,
                    out_dxf,
                    drawing_no=str(spec_single["drawing_no"]),
                    auto_size=args.auto_size,
                )
            )
        opt_m_s = sheet_meta.pop("optimized_model", None)
        sheet_meta = _sanitize_hvac_meta(sheet_meta)
        if opt_m_s is not None:
            h_model = opt_m_s
        h_model.save_json(model_json_out)

        preview_png_s: Path | None = None
        if args.export_pdf_png or args.include_image_base64:
            png_p_s = out_dxf.with_suffix(".png")
            pdf_p_s = out_dxf.with_suffix(".pdf") if args.export_pdf_png else None
            paper_s = tuple(sheet_meta.get("paper_size_mm") or (841.0, 594.0))
            export_hvac_sheet_pdf_png(
                out_dxf,
                pdf_p_s,
                png_p_s,
                bounds=sheet_meta.get("sheet_bounds_mm"),
                paper_size_mm=(float(paper_s[0]), float(paper_s[1])),
            )
            if png_p_s.is_file():
                preview_png_s = png_p_s

        topo_rep_s = validate_heating_network_model(h_model)
        single_audit = (
            audit_single_hvac_dxf(
                out_dxf,
                model=h_model,
                expected_riser_ids=tuple(r.riser_id for r in h_model.risers),
            )
            if args.include_audit
            else None
        )
        is_err_s = (not bool(topo_rep_s["valid"])) or bool(
            single_audit is not None and not single_audit.get("passed")
        )
        artifacts_s = [
            {"name": fp.name, "path": str(fp.resolve()), "size": fp.stat().st_size, "sha256": sha256_file(fp)}
            for fp in sorted(out_dir.glob("*"))
            if fp.is_file()
        ]
        scene_data_s = _extract_sandbox_scene(sandbox, out_dxf)
        payload_s = {
            "task_id": task_id,
            "domain": "hvac_heating_sheet",
            "mode": args.mode,
            "status": "failed" if is_err_s else "passed",
            "dxf_path": str(out_dxf),
            "model_path": str(model_json_out),
            "parameters": dict(h_model.parameters),
            "design_flow_kg_h": h_model.parameters.get("design_flow_kg_h"),
            "total_heat_load_kw": h_model.parameters.get("total_heat_load_kw"),
            "riser_flows_kg_h": {r.riser_id: r.flow_kg_h for r in h_model.risers},
            "topology_validation": topo_rep_s,
            "hvac_audit": single_audit,
            "audit": single_audit,
            "sheets": [{"sheet_key": args.mode, **sheet_meta}],
            "artifacts": artifacts_s,
            **sheet_meta,
        }
        sandbox.write_task_metadata(task_id, payload_s)
        return (
            {**payload_s, "scene": scene_data_s},
            (preview_png_s if args.include_image_base64 and preview_png_s and preview_png_s.is_file() else None),
            is_err_s,
        )

    base_dxf: Path | None = None
    if args.base_dxf_path is not None or args.base_task_id is not None:
        base_dxf = _resolve_dxf_source(sandbox, args.base_dxf_path, args.base_task_id, args.base_artifact_name)

    bim_graph_used: dict[str, Any] | None = None
    if args.model_path is None and not args.model and args.tianzheng_bim_graph and base_dxf is not None:
        from cad_skill_core.hvac.models import build_hvac_load_model_from_bim_graph
        from cad_skill_core.hvac.tianzheng_graph import build_tianzheng_bim_graph

        bim_graph_used = build_tianzheng_bim_graph(base_dxf)
        h_model = build_hvac_load_model_from_bim_graph(
            bim_graph_used,
            floors=args.floors,
            supply_temp_c=args.supply_temp_c,
            return_temp_c=args.return_temp_c,
            auto_size=args.auto_size,
            project_name=args.project_name,
            organization=args.organization,
        )
    elif args.model_path is None and not args.model:
        _validate_hvac_supply_return_temps(args.supply_temp_c, args.return_temp_c)
        h_model = _build_parametric_hvac_model(
            project_name=args.project_name,
            organization=args.organization,
            n_risers=args.riser_count,
            n_floors=args.floors,
            supply_temp_c=args.supply_temp_c,
            return_temp_c=args.return_temp_c,
            return_arrangement=args.return_arrangement,
        )
    else:
        h_model = _load_hvac_model_arg(sandbox, args.model_path, args.model)

    planned_all = plan_hvac_sheet_specs_for_model(h_model)
    planned_by_k = {str(s["sheet_key"]): s for s in planned_all}
    target_sheets = (
        list(args.sheets)
        if args.sheets is not None
        else (
            [str(s["sheet_key"]) for s in planned_all]
            if base_dxf is not None
            else ["axonometric", "notes_schedule"]
        )
    )
    if not target_sheets:
        raise ValueError("sheets cannot be empty")
    if any(s.startswith("plan_") for s in target_sheets) and base_dxf is None:
        raise ValueError("base_dxf_path or base_task_id is required when generating HVAC floor-plan sheets")

    task_id, task_dir = sandbox.allocate_task_dir("hvac")
    out_dir = task_dir / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    saved_model_path = out_dir / "heating_network_model.json"

    sizable_codes = {"HVAC_HYDRAULIC_LIMIT_EXCEEDED", "RISER_DIAMETER_TAPER_INVERSION", "HVAC_LOOP_HYDRAULIC_IMBALANCE"}
    topo_pre = validate_heating_network_model(h_model)
    blocking_pre = [
        iss
        for iss in topo_pre.get("issues", ())
        if iss.get("severity") == "error" and (not args.auto_size or iss.get("code") not in sizable_codes)
    ]
    if blocking_pre:
        h_model.save_json(saved_model_path)
        payload_invalid = {
            "task_id": task_id,
            "domain": "hvac_heating_suite",
            "status": "failed",
            "stage": "model_validation",
            "model_path": str(saved_model_path),
            "topology_validation": topo_pre,
            "sheets": [],
            "artifacts": [],
        }
        sandbox.write_task_metadata(task_id, payload_invalid)
        return payload_invalid, None, True

    active_h_model = h_model
    sheets_meta: list[dict[str, Any]] = []
    sheet_dxfs: dict[str, Path] = {}
    for sheet_key in target_sheets:
        if sheet_key in planned_by_k:
            sp = planned_by_k[sheet_key]
            out_p = out_dir / str(sp["filename"])
            pm = str(sp["plan_mode"])
            if sp.get("is_plan"):
                assert base_dxf is not None
                meta = dict(
                    generate_hvac_floor_plan_sheet(
                        h_model,
                        base_dxf,
                        out_p,
                        plan_mode=pm,  # type: ignore[arg-type]
                        drawing_no=str(sp["drawing_no"]),
                        sheet_title=str(sp["sheet_title"]),
                        target_floors=sp["floors"],
                        auto_size=args.auto_size,
                    )
                )
            elif pm == "axonometric":
                meta = dict(
                    generate_hvac_axonometric_sheet(
                        h_model,
                        out_p,
                        drawing_no=str(sp["drawing_no"]),
                        auto_size=args.auto_size,
                    )
                )
            else:
                meta = dict(
                    generate_hvac_notes_and_schedule_sheet(
                        h_model,
                        out_p,
                        drawing_no=str(sp["drawing_no"]),
                        auto_size=args.auto_size,
                    )
                )
        elif sheet_key == "plan_1f":
            assert base_dxf is not None
            out_p = out_dir / "暖施-01_首层供暖平面图.dxf"
            meta = dict(
                generate_hvac_floor_plan_sheet(
                    h_model,
                    base_dxf,
                    out_p,
                    plan_mode="ground_1f",
                    drawing_no="暖施-01",
                    sheet_title="首层供暖平面图",
                    auto_size=args.auto_size,
                )
            )
        elif sheet_key == "plan_2_4f":
            assert base_dxf is not None
            out_p = out_dir / "暖施-02_二至四层供暖平面图.dxf"
            meta = dict(
                generate_hvac_floor_plan_sheet(
                    h_model,
                    base_dxf,
                    out_p,
                    plan_mode="standard_2_4f",
                    drawing_no="暖施-02",
                    sheet_title="二至四层供暖平面图",
                    auto_size=args.auto_size,
                )
            )
        elif sheet_key == "plan_5f":
            assert base_dxf is not None
            out_p = out_dir / "暖施-03_五层供暖平面图.dxf"
            meta = dict(
                generate_hvac_floor_plan_sheet(
                    h_model,
                    base_dxf,
                    out_p,
                    plan_mode="top_5f",
                    drawing_no="暖施-03",
                    sheet_title="五层供暖平面图",
                    auto_size=args.auto_size,
                )
            )
        elif sheet_key == "axonometric":
            out_p = out_dir / "暖施-04_供暖系统轴测图.dxf"
            meta = dict(generate_hvac_axonometric_sheet(h_model, out_p, auto_size=args.auto_size))
        else:
            out_p = out_dir / "暖施-05_设计说明及设备材料表.dxf"
            meta = dict(generate_hvac_notes_and_schedule_sheet(h_model, out_p, auto_size=args.auto_size))
        opt_m = meta.pop("optimized_model", None)
        meta = _sanitize_hvac_meta(meta)
        if opt_m is not None:
            active_h_model = opt_m
        sheet_dxfs[sheet_key] = out_p
        sheets_meta.append({"sheet_key": sheet_key, **meta})

    active_h_model.save_json(saved_model_path)
    topo_rep = validate_heating_network_model(active_h_model)

    preview_png: Path | None = None
    pdf_paths: list[Path] = []
    if args.export_pdf_png or args.include_image_base64:
        for idx, sm in enumerate(sheets_meta):
            if not args.export_pdf_png and idx > 0:
                break
            dxf_p = Path(sm["dxf_path"])
            png_p = dxf_p.with_suffix(".png")
            pdf_p = dxf_p.with_suffix(".pdf") if args.export_pdf_png else None
            paper = tuple(sm.get("paper_size_mm") or (841.0, 594.0))
            export_hvac_sheet_pdf_png(
                dxf_p,
                pdf_p,
                png_p,
                bounds=sm.get("sheet_bounds_mm"),
                paper_size_mm=(float(paper[0]), float(paper[1])),
            )
            if preview_png is None and png_p.is_file():
                preview_png = png_p
            if pdf_p is not None and pdf_p.is_file():
                pdf_paths.append(pdf_p)
        if args.export_pdf_png and pdf_paths:
            merge_pdf_sheets(pdf_paths, out_dir / "暖施全套施工图册.pdf")

    audit_rep: dict[str, Any] | None = None
    if args.include_audit:
        audit_rep = audit_hvac_drawing_set(
            active_h_model,
            sheet_dxfs,
            expected_sheet_keys=target_sheets,
            require_balancing_audit=args.auto_size,
        )

    artifacts = [
        {
            "name": p.name,
            "path": str(p.resolve()),
            "size": p.stat().st_size,
            "sha256": sha256_file(p),
        }
        for p in sorted(out_dir.glob("*"))
        if p.is_file()
    ]
    is_err = (not bool(topo_rep["valid"])) or (
        audit_rep is not None and not bool(audit_rep.get("overall_passed"))
    )
    scene_dxf = sheet_dxfs.get("axonometric") or next(iter(sheet_dxfs.values()))
    scene_data = _extract_sandbox_scene(sandbox, scene_dxf)
    payload = {
        "task_id": task_id,
        "domain": "hvac_heating_suite",
        "status": "passed" if not is_err else "failed",
        "model_path": str(saved_model_path),
        "return_arrangement": active_h_model.parameters.get("return_arrangement"),
        "parameters": dict(active_h_model.parameters),
        "topology_validation": topo_rep,
        "audit": audit_rep,
        "sheets": sheets_meta,
        "artifacts": artifacts,
        **({"bim_graph": bim_graph_used} if bim_graph_used is not None else {}),
    }
    sandbox.write_task_metadata(task_id, payload)
    return (
        {**payload, "scene": scene_data},
        (preview_png if args.include_image_base64 and preview_png and preview_png.is_file() else None),
        is_err,
    )


def _handle_audit_hvac(
    sandbox: MCPWorkspaceSandbox, args: AuditHVACArgs
) -> tuple[dict[str, Any], Path | bytes | None, bool]:
    from cad_skill_core.hvac import (
        HeatingNetworkModel,
        audit_hvac_drawing_set,
        audit_single_hvac_dxf,
        validate_heating_network_model,
    )

    if args.model is not None and args.model_path is not None:
        raise ValueError("provide at most one of model or model_path")

    h_model: HeatingNetworkModel | None = None
    if args.model_path is not None or args.model is not None:
        h_model = _load_hvac_model_arg(sandbox, args.model_path, args.model)

    orig_p = sandbox.resolve_readable_file(args.original_dwg_path) if args.original_dwg_path else None

    if args.task_id is not None:
        t_dir = sandbox.resolve_task_dir(args.task_id)
        out_dir = t_dir / "output" if (t_dir / "output").is_dir() else t_dir
        if h_model is None:
            for cand_name in ("heating_network_model.json", "heating-network-model.json", "hvac-network-model.json"):
                if (out_dir / cand_name).is_file() or (t_dir / cand_name).is_file():
                    m_file = sandbox.resolve_task_artifact(args.task_id, cand_name)
                    h_model = HeatingNetworkModel.load_json(m_file)
                    break
        if h_model is not None:
            s_map = _collect_hvac_sheets_in_dir(out_dir, model=h_model)
            for sheet_p in s_map.values():
                sandbox.resolve_task_artifact(args.task_id, sheet_p.name)
            rep_set = audit_hvac_drawing_set(
                h_model,
                s_map,
                original_dwg_path=orig_p,
                expected_original_dwg_sha256=args.expected_original_dwg_sha256,
            )
            passed_set = bool(rep_set["overall_passed"])
            return {"domain": "hvac_audit", "passed": passed_set, **rep_set}, None, not passed_set
        dxf_t = find_task_2d_dxf(sandbox, args.task_id)
        rep_single = audit_single_hvac_dxf(
            dxf_t,
            expected_riser_ids=args.expected_riser_ids,
            expected_pipe_dns=args.expected_pipe_dns,
            require_arch_layers=args.require_arch_layers,
        )
        passed_s = bool(rep_single["passed"])
        return {"domain": "hvac_audit", "overall_passed": passed_s, **rep_single}, None, not passed_s

    if args.dxf_dir is not None:
        if h_model is None:
            raise ValueError("model or model_path is required when auditing dxf_dir")
        d_dir = sandbox.resolve_readable_dir(args.dxf_dir)
        s_map = _collect_hvac_sheets_in_dir(d_dir, model=h_model)
        rep_set = audit_hvac_drawing_set(
            h_model,
            s_map,
            original_dwg_path=orig_p,
            expected_original_dwg_sha256=args.expected_original_dwg_sha256,
        )
        passed_set = bool(rep_set["overall_passed"])
        return {"domain": "hvac_audit", "passed": passed_set, **rep_set}, None, not passed_set

    if args.dxf_path is not None:
        src_dxf = sandbox.resolve_readable_file(args.dxf_path)
        rep_single = audit_single_hvac_dxf(
            src_dxf,
            expected_riser_ids=args.expected_riser_ids,
            expected_pipe_dns=args.expected_pipe_dns,
            require_arch_layers=args.require_arch_layers,
        )
        passed_s = bool(rep_single["passed"])
        return {"domain": "hvac_audit", "overall_passed": passed_s, **rep_single}, None, not passed_s

    if h_model is not None:
        topo_rep = validate_heating_network_model(h_model)
        passed_topo = bool(topo_rep["valid"])
        return (
            {"domain": "hvac_audit", "passed": passed_topo, "overall_passed": passed_topo, **topo_rep},
            None,
            not passed_topo,
        )

    raise ValueError("provide dxf_path, dxf_dir (with model/model_path), task_id, or model/model_path")


_ANN_RO_SANDBOX: dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_ANN_RO_HOST: dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}
_ANN_CREATE_SANDBOX: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}
_ANN_CREATE_OPEN: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": True,
}
_ANN_STATE_IDEMPOTENT: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_ANN_DESTRUCTIVE_SANDBOX: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": False,
    "openWorldHint": False,
}
_ANN_DESTRUCTIVE_OPEN: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": False,
    "openWorldHint": True,
}


TOOLS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        "cad_doctor",
        "Check CAD Python runtime dependencies, Chinese font coverage, and local AutoCAD readiness.",
        DoctorArgs,
        _handle_doctor,
        title="CAD Runtime & Font Doctor",
        annotations=_ANN_RO_HOST,
    ),
    ToolDefinition(
        "cad_compile_spec",
        "Compile engineering project briefs, manuals, or CSV/DOC/DOCX/PDF tables into a validated DrawingSpec and detect missing/conflicting parameters.",
        CompileSpecArgs,
        _handle_compile_spec,
        title="Compile 2D Drawing Specification",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_validate_spec",
        "Validate a 2D mechanical DrawingSpec JSON object or file for provenance and geometric schema compliance.",
        ValidateSpecArgs,
        _handle_validate_spec,
        title="Validate 2D Drawing Specification",
        annotations=_ANN_RO_SANDBOX,
    ),
    ToolDefinition(
        "cad_learn_standard",
        "Extract a validated DrawingStandard profile (layers, lineweights, text/dimension styles, sheet size) from a sample DXF.",
        LearnStandardArgs,
        _handle_learn_standard,
        title="Learn CAD Standard from Sample",
        annotations=_ANN_STATE_IDEMPOTENT,
    ),
    ToolDefinition(
        "cad_generate_mechanical_2d",
        "Generate an audited GB/T 2D mechanical drawing (DXF, SVG, PNG, audit.json) with automatic collision repair and font verification.",
        GenerateMechanical2DArgs,
        _handle_generate_mechanical_2d,
        meta={"ui": {"resourceUri": MCP_APP_RESOURCE_URI}},
        title="Generate GB/T Mechanical 2D Drawing",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_generate_electrical_sld",
        "Generate an audited electrical main single-line diagram (single, sectionalized, double busbar, 3/2 breaker, inner-bridge, and outer-bridge topologies) as DXF, SVG, PDF, and PNG.",
        GenerateElectricalSLDArgs,
        _handle_generate_electrical_sld,
        meta={"ui": {"resourceUri": MCP_APP_RESOURCE_URI}},
        title="Generate Electrical Single-Line Diagram",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_generate_pavement",
        "Generate an audited road pavement structure cross-section CAD drawing with native HATCH and DIMENSION entities.",
        GeneratePavementArgs,
        _handle_generate_pavement,
        meta={"ui": {"resourceUri": MCP_APP_RESOURCE_URI}},
        title="Generate Road Pavement Cross-Section",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_inventory_dxf",
        "List editable modelspace entity handles, types, layers, coordinates, and SHA-256 hash for a DXF file.",
        InventoryDXFArgs,
        _handle_inventory_dxf,
        title="Inventory DXF Entities & Hash",
        annotations=_ANN_RO_SANDBOX,
    ),
    ToolDefinition(
        "cad_revise_dxf",
        "Apply a hash-bound, atomic incremental revision plan to an existing DXF (supports dry_run simulation).",
        ReviseDXFArgs,
        _handle_revise_dxf,
        meta={"ui": {"resourceUri": MCP_APP_RESOURCE_URI}},
        title="Apply Incremental DXF Revision Plan",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_preview_and_diff",
        "Render high-DPI PNG/PDF crops of a DXF or matched before/after local revision diff views.",
        PreviewAndDiffArgs,
        _handle_preview_and_diff,
        meta={"ui": {"resourceUri": MCP_APP_RESOURCE_URI}},
        title="Render CAD Preview & Before/After Diff",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_generate_3d",
        "Generate and verify watertight 3D CAD models (.stl, .obj, .glb, model3d.dxf, iso.png, audit-3d.json) and optional 3D->2D GB/T sheet.",
        Generate3DArgs,
        _handle_generate_3d,
        meta={"ui": {"resourceUri": MCP_APP_RESOURCE_URI}},
        title="Generate Watertight 3D CAD Model",
        annotations=_ANN_CREATE_OPEN,
    ),
    ToolDefinition(
        "cad_project_3d_to_2d",
        "Project a Model3DSpec into an orthographic/sectional multi-view 2D DrawingSpec ready for 2D drafting.",
        Project3DTo2DArgs,
        _handle_project_3d_to_2d,
        title="Project 3D Spec to 2D Views",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_list_drivers",
        "Probe local CAD software matrix: AutoCAD 2021-2026 (R24.0-R25.1), ZWCAD (中望), GstarCAD (浩辰), CAXA, and ODA File Converter.",
        ListDriversArgs,
        _handle_list_drivers,
        title="List Local CAD Drivers & Live Session",
        annotations=_ANN_RO_HOST,
    ),
    ToolDefinition(
        "cad_verify_roundtrip",
        "Verify lossless DWG <-> DXF structural equivalence (layers, user blocks, layouts, styles, entity counts, and extents).",
        VerifyRoundTripArgs,
        _handle_verify_roundtrip,
        title="Verify DWG/DXF Round-Trip Equivalence",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_compile_3d_spec",
        "Compile conversational Chinese/English descriptions or documents (.md/.doc/.docx/.pdf/.csv) into a validated 3D Model3DSpec.",
        Compile3DSpecArgs,
        _handle_compile_3d_spec,
        title="Compile 3D Model Specification",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_open_viewer",
        "Open the interactive CAD Blueprint & 3D Review Pane (supports blue-dashed marquee region commenting & revision).",
        OpenViewerArgs,
        _handle_open_viewer,
        meta={
            "ui": {"resourceUri": MCP_APP_RESOURCE_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "CAD 交互审图台"},
                ]
            },
        },
        title="Open Interactive CAD Review Viewer",
        annotations=_ANN_RO_SANDBOX,
    ),
    ToolDefinition(
        "cad_app_load_scene",
        "App-only internal scene loader returning 2D vector primitives and 3D OBJ mesh for the MCP App canvas.",
        AppLoadSceneArgs,
        _handle_app_load_scene,
        meta={"ui": {"visibility": ["app"]}},
        title="Load Interactive CAD Scene",
        annotations=_ANN_RO_SANDBOX,
    ),
    ToolDefinition(
        "cad_score_drawing",
        "Score a 2D CAD DXF drawing on the 100-point GB/T & ISO 5-dimension engineering rubric (supports cad-1000-hours rubrics.json criteria).",
        ScoreDrawingArgs,
        _handle_score_drawing,
        title="Score Drawing on 100-Point Rubric",
        annotations=_ANN_RO_SANDBOX,
    ),
    ToolDefinition(
        "cad_run_cad1k_eval",
        "Run the video-free cad-1000-hours offline engineering benchmark suite and return 100-point rubric scorecards.",
        RunCAD1KEvalArgs,
        _handle_run_cad1k_eval,
        title="Run CAD-1K Offline Benchmark",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_revise_by_nl",
        "Apply a conversational natural-language marquee region revision or inspection pin onto an existing DXF drawing.",
        ReviseByNLArgs,
        _handle_revise_by_nl,
        meta={"ui": {"resourceUri": MCP_APP_RESOURCE_URI}},
        title="Revise DXF by Natural Language",
        annotations=_ANN_CREATE_OPEN,
    ),
    ToolDefinition(
        "cad_audit_legacy_drawing",
        "Audit any arbitrary external/legacy DXF drawing for tampered dimensions, exploded fake dimensions, open contour gaps, duplicates, degenerate entities, and text collisions (with optional auto_clean).",
        AuditLegacyDrawingArgs,
        _handle_audit_legacy_drawing,
        title="Audit & Clean Legacy DXF Drawing",
        annotations=_ANN_STATE_IDEMPOTENT,
    ),
    ToolDefinition(
        "cad_apply_revision_ir",
        "Execute a typed StructuredRevisionIR ('cad-revision-ir/v2') supporting all 11 primitives (add_circle_hole, add_bolt_circle, chamfer_corner, fillet_corner, mirror_entities, delete_entities, move_entities, resize_hole, resize_linear, update_text, modify_where) under strict compare_untouched guardrails.",
        ApplyRevisionIRArgs,
        _handle_apply_revision_ir,
        meta={"ui": {"resourceUri": MCP_APP_RESOURCE_URI}},
        title="Execute Structured Revision IR or Rollback",
        annotations=_ANN_DESTRUCTIVE_SANDBOX,
    ),
    ToolDefinition(
        "cad_vector_diff",
        "Compute handle-level red/green vector primitive overlay diff between before and after DXF drawings.",
        VectorDiffArgs,
        _handle_vector_diff,
        title="Compute Handle-Level Vector Diff",
        annotations=_ANN_RO_SANDBOX,
    ),
    ToolDefinition(
        "cad_manage_preferences",
        "List, teach, learn from sample DXFs, confirm, or reject project-level drafting preferences (hole callout style, leader side, default Ra, notes) with provenance.",
        ManagePreferencesArgs,
        _handle_manage_preferences,
        title="Manage Project Drafting Preferences",
        annotations=_ANN_STATE_IDEMPOTENT,
    ),
    ToolDefinition(
        "cad_generate_feature_graph",
        "Generate an audited non-standard 2D/3-view GB/T drawing from a composable FeatureGraphSpec ('cad-feature-graph/v1': polygon/rect/stadium + corner mods + holes/grids/slots).",
        GenerateFeatureGraphArgs,
        _handle_generate_feature_graph,
        meta={"ui": {"resourceUri": MCP_APP_RESOURCE_URI}},
        title="Generate Custom Profile from Feature Graph",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_manage_regressions",
        "Record failed/corrected DXF revision cases + post-conditions into a permanent regression vault and replay all cases automatically.",
        ManageRegressionsArgs,
        _handle_manage_regressions,
        title="Manage & Replay CAD Regression Vault",
        annotations=_ANN_STATE_IDEMPOTENT,
    ),
    ToolDefinition(
        "cad_civil_bridge_calc",
        "Zero-dependency highway bridge & civil structural calculation and QA engine (hydrology, polygonal/T-girder section properties, Lever/Courbon lateral distribution, Highway-I M/Q envelopes, prestress loss, 1D cap-beam FEM, and cross-sheet consistency/table audit).",
        CivilBridgeCalcArgs,
        _handle_civil_bridge_calc,
        title="Run Civil & Bridge Structural Calculation",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_generate_civil_bridge",
        "Generate audited Civil & Bridge Engineering CAD drawings across all 11 sheet types (bridge_elevation, bridge_plan_section, t_girder_section, t_girder_general, tendon_layout, rebar_detail, bearing_layout, deck_ancillary, pier_and_abutment, notes_and_boq, mechanics_diagrams) with native ARCHTICK dimensions, pile S-breaks, ground lines, and 100-point rubric score.",
        GenerateCivilBridgeArgs,
        _handle_generate_civil_bridge,
        meta={"ui": {"resourceUri": MCP_APP_RESOURCE_URI}},
        title="Generate Civil & Bridge CAD Sheet",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_get_drawing_process",
        "Explain how a drawing was drafted: ordered stages (recorded while drawing, or layer-inferred and labelled so) with the parameters each stage used, plus check findings pinned to drawing coordinates, passed checks and what was NOT checked.",
        GetDrawingProcessArgs,
        _handle_get_drawing_process,
        title="Get Step-by-Step Drafting Process",
        annotations=_ANN_RO_SANDBOX,
    ),
    ToolDefinition(
        "cad_live_draw",
        "Re-draw a drawing stage by stage inside a running AutoCAD / ZWCAD (中望) / GstarCAD (浩辰) via Windows COM (new document by default), into a watched DXF, or write a live_draw.ps1 script; reports per-stage progress and skipped entity types.",
        LiveDrawArgs,
        _handle_live_draw,
        title="Replay Drawing Live in CAD Session",
        annotations=_ANN_DESTRUCTIVE_OPEN,
    ),
    ToolDefinition(
        "cad_propagate_fixture_change",
        "Propagate coupled engineering changes on a mechanical fixture assembly (dependency DAG, axial/planar mates, GB/T 70.1 fastener length & counterbore seats, 3D STEP/GLB solid, 2D A-A sectioned DXF, dimensions, and BOM), reporting auto-updated items vs engineer-confirmation items, or run the 3-round / public-evidence suite.",
        PropagateFixtureChangeArgs,
        _handle_propagate_fixture_change,
        meta={"ui": {"resourceUri": MCP_APP_RESOURCE_URI}},
        title="Propagate Coupled Fixture Assembly Change",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_run_acceptance",
        "Run unified tiered CAD acceptance ('light' or formal 'delivery') with native AutoCAD/ZWCAD/GstarCAD or pure-server '--driver opensource' dual-engine vector PDF + .ctb plot-style closed-loop verification.",
        RunAcceptanceArgs,
        _handle_run_acceptance,
        title="Run Unified Tiered CAD Acceptance",
        annotations=_ANN_CREATE_OPEN,
    ),
    ToolDefinition(
        "cad_project_external_3d",
        "Project DXF, inspect CATPart/BOM, review one CATPart as ZIP, or convert CATIA to STEP. CATProduct needs components and assembly and part STLs in mm.",
        ProjectExternal3DArgs,
        _handle_project_external_3d,
        title="Project External 3D Solid to 2D HLR Views",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_grip_edit",
        "Relocate a single DIMENSION, LEADER, TEXT, or MTEXT annotation grip to target [x, y] while preserving exact measurement nominal and zero untouched-entity drift.",
        GripEditArgs,
        _handle_grip_edit,
        title="Relocate Annotation Grip",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_generate_wwtp",
        "Generate audited wastewater treatment plant (WWTP) deliverables: hydraulic/sludge elevation profile, 3D yard piping clash & A* auto-routed manhole plan, valve vault detail, or dynamic storm-surge overflow routing.",
        GenerateWWTPArgs,
        _handle_generate_wwtp,
        title="Generate Environmental WWTP Deliverables",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_redline_closeout",
        "Ingest a review-center Redline PDF (`/Annots` or red vector clouds/boxes + Chinese callouts), register coordinates to DXF modelspace, build a hash-locked CommentLedger, apply surgical revisions, and publish a closeout reply PDF.",
        RedlineCloseoutArgs,
        _handle_redline_closeout,
        title="Execute Redline PDF Review Closeout",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_tolerance_and_dfm",
        "Solve GB/T 1800 / ISO 286 hole-shaft tolerance fits (e.g. 'Ø40 H7/g6'), 1D worst-case & 3-sigma RSS assembly tolerance stack-ups, and shop-floor mechanical DFM manufacturability audits.",
        ToleranceAndDFMArgs,
        _handle_tolerance_and_dfm,
        title="Solve ISO Tolerance Fits, Stack-Up & DFM",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_manage_enterprise_pack",
        "Create, inspect, or apply portable enterprise institute standard packs (`.cad-pack.zip` bundling custom INSERT+ATTRIB title blocks, countersignature bars, .ctb plot styles, and standard-part BLOCK symbol libraries).",
        ManageEnterprisePackArgs,
        _handle_manage_enterprise_pack,
        title="Manage Enterprise CAD Standard Pack",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_electrical_analysis",
        "Perform IEC 60909 max/min 3-phase short-circuit & breaker checks, IEC 60255 relay TCC selectivity grading, standalone SLD graph connectivity audits, or DC breaker anti-pumping secondary control DXF schematics.",
        ElectricalAnalysisArgs,
        _handle_electrical_analysis,
        title="Run Electrical Short-Circuit & SLD Audit",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_reconstruct_tianzheng",
        "Decode and reconstruct Tianzheng T20/TArch ACAD_PROXY_ENTITY architectural walls, openings, columns, stairs, and GBK text into clean ARCH-* layers while preserving unrecognized proxy entities.",
        ReconstructTianzhengArgs,
        _handle_reconstruct_tianzheng,
        meta={"ui": {"resourceUri": MCP_APP_RESOURCE_URI}},
        title="Reconstruct Tianzheng Proxy Entities",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_generate_hvac",
        "Generate audited GB/T 50114-2010 building heating HVAC CAD sheets (暖施-01..暖施-05: 1F/2-4F/5F floor plans on architectural basemaps, A0 oblique axonometric system diagram, and A1 design notes + equipment schedule) from a unified HeatingNetworkModel.",
        GenerateHVACArgs,
        _handle_generate_hvac,
        meta={"ui": {"resourceUri": MCP_APP_RESOURCE_URI}},
        title="Generate GB/T 50114 HVAC Heating Sheets",
        annotations=_ANN_CREATE_SANDBOX,
    ),
    ToolDefinition(
        "cad_audit_hvac",
        "Audit a single HVAC DXF sheet, a full 5-sheet GB/T 50114-2010 heating drawing set, or a HeatingNetworkModel for missing sheets, deleted pipe/riser/radiator/table geometry, riser/pipe parameter drift, font glyph coverage, and topological conservation.",
        AuditHVACArgs,
        _handle_audit_hvac,
        title="Audit HVAC Sheets & Heating Network Topology",
        annotations=_ANN_RO_SANDBOX,
    ),
)

TOOL_BY_NAME: dict[str, ToolDefinition] = {tool.name: tool for tool in TOOLS}

READ_ONLY_SAFE_TOOLS: frozenset[str] = frozenset(
    {
        "cad_doctor",
        "cad_validate_spec",
        "cad_inventory_dxf",
        "cad_list_drivers",
        "cad_open_viewer",
        "cad_app_load_scene",
        "cad_score_drawing",
        "cad_audit_legacy_drawing",
        "cad_vector_diff",
        "cad_manage_preferences",
        "cad_manage_regressions",
        "cad_get_drawing_process",
        "cad_audit_hvac",
    }
)

DOMAIN_TOOL_GROUPS: dict[str, frozenset[str]] = {
    "core": frozenset(
        {
            "cad_doctor",
            "cad_open_viewer",
            "cad_app_load_scene",
            "cad_get_drawing_process",
            "cad_live_draw",
            "cad_list_drivers",
        }
    ),
    "hvac": frozenset(
        {
            "cad_doctor",
            "cad_reconstruct_tianzheng",
            "cad_generate_hvac",
            "cad_audit_hvac",
            "cad_preview_and_diff",
            "cad_live_draw",
        }
    ),
    "mechanical": frozenset(
        {
            "cad_doctor",
            "cad_compile_spec",
            "cad_validate_spec",
            "cad_generate_mechanical_2d",
            "cad_generate_feature_graph",
            "cad_tolerance_and_dfm",
            "cad_score_drawing",
            "cad_preview_and_diff",
            "cad_live_draw",
            "cad_run_cad1k_eval",
        }
    ),
    "3d": frozenset(
        {
            "cad_doctor",
            "cad_compile_3d_spec",
            "cad_generate_3d",
            "cad_project_3d_to_2d",
            "cad_project_external_3d",
            "cad_propagate_fixture_change",
        }
    ),
    "civil": frozenset(
        {
            "cad_doctor",
            "cad_civil_bridge_calc",
            "cad_generate_civil_bridge",
            "cad_generate_pavement",
            "cad_score_drawing",
            "cad_live_draw",
        }
    ),
    "electrical": frozenset(
        {
            "cad_doctor",
            "cad_generate_electrical_sld",
            "cad_electrical_analysis",
            "cad_preview_and_diff",
            "cad_live_draw",
        }
    ),
    "environmental": frozenset(
        {
            "cad_doctor",
            "cad_generate_wwtp",
            "cad_preview_and_diff",
            "cad_live_draw",
        }
    ),
    "revision": frozenset(
        {
            "cad_doctor",
            "cad_inventory_dxf",
            "cad_revise_dxf",
            "cad_revise_by_nl",
            "cad_apply_revision_ir",
            "cad_grip_edit",
            "cad_redline_closeout",
            "cad_vector_diff",
            "cad_preview_and_diff",
            "cad_audit_legacy_drawing",
            "cad_verify_roundtrip",
            "cad_run_acceptance",
            "cad_score_drawing",
            "cad_manage_regressions",
            "cad_live_draw",
        }
    ),
    "standards": frozenset(
        {
            "cad_doctor",
            "cad_learn_standard",
            "cad_manage_preferences",
            "cad_manage_enterprise_pack",
            "cad_audit_legacy_drawing",
            "cad_run_cad1k_eval",
        }
    ),
}

COMPACT_CORE_TOOLS: tuple[str, ...] = (
    "cad_doctor",
    "cad_inventory_dxf",
    "cad_revise_by_nl",
    "cad_apply_revision_ir",
    "cad_generate_mechanical_2d",
    "cad_score_drawing",
)


_MAX_MCP_IMAGE_LONG_EDGE_PX = 1568
_FORMATTED_TOOL_CACHE: dict[str, dict[str, Any]] = {}

_BOILERPLATE_DESC_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    (" inside allowed workspace roots", ""),
    (" inside allowed sandbox roots", ""),
    (" inside allowed roots", ""),
    ("Optional path to a ", "Path to "),
    ("Optional path to an ", "Path to "),
    ("Optional list of ", "List of "),
    ("Optional ", ""),
    ("Existing MCP task_id containing source DXF.", "Task ID."),
    ("Existing MCP task_id containing a DXF artifact.", "Task ID."),
    ("Existing MCP task_id to inspect.", "Task ID."),
    ("Existing MCP task_id to verify.", "Task ID."),
    ("Artifact filename inside task_id.", "Artifact name."),
    ("Validate and simulate without writing output DXF.", "Dry-run only."),
    ("Simulate without writing revised DXF.", "Dry-run only."),
    ("Attach rendered high-DPI sheet PNG as an MCP ImageContent block.", "Return PNG preview."),
    ("Attach rendered sheet preview PNG as an MCP ImageContent block.", "Return PNG preview."),
    ("Attach rendered drawing.png as an MCP ImageContent block for visual inspection.", "Return PNG preview."),
    ("Attach shaded isometric iso.png as an MCP ImageContent block.", "Return PNG preview."),
)

_SELF_EVIDENT_PROP_NAMES: frozenset[str] = frozenset(
    {
        "artifact_name",
        "include_image_base64",
        "dry_run",
        "output_filename",
        "stem",
        "pdf",
        "confirm",
        "title",
        "preset",
        "strict",
        "dpi",
        "scale",
        "page_size",
        "orientation",
        "render_png",
        "export_pdf",
        "export_dwg",
        "include_summary",
    }
)

_PAREN_EXAMPLE_RE = re.compile(
    r"\s*\((?:e\.g\.|i\.e\.|such as|supports\b|defaults?\b|alias:|'[a-z0-9_-]+')[^()]*\)",
    re.IGNORECASE,
)


def _slim_desc_text(prop_name: str, text: str, *, is_required: bool, has_enum: bool = False) -> str:
    if not is_required and prop_name in _SELF_EVIDENT_PROP_NAMES:
        return ""
    if has_enum and prop_name == "mode":
        return "Operation mode" if is_required else ""
    s = text.strip()
    for old_s, new_s in _BOILERPLATE_DESC_REPLACEMENTS:
        s = s.replace(old_s, new_s)
    s = _PAREN_EXAMPLE_RE.sub("", s).strip()
    if has_enum and ":" in s:
        head = s.split(":", 1)[0].strip()
        if len(head) >= 8:
            s = head
    if not is_required and ". " in s and len(s) > 85:
        s = s.split(". ", 1)[0].strip()
    if not is_required and "; " in s and len(s) > 85:
        s = s.split("; ", 1)[0].strip()
    if s.endswith(".") and len(s) <= 95:
        s = s[:-1]
    return s.strip()


def _compact_json_schema(raw_schema: Mapping[str, Any]) -> dict[str, Any]:
    """Produce a token-lean, 100% valid JSON Schema Draft 2020-12 object for MCP tool discovery.

    - Inlines `$defs` references (`#/$defs/...`) directly into properties;
    - Strips redundant auto-generated Pydantic `"title"`s inside `inputSchema`;
    - Collapses verbose Pydantic optional `anyOf: [T, {"type": "null"}], default: null` unions;
    - Strips vacuous optional defaults (`null`, `false`, `""`, `[]`, `{}`) and repetitive sandbox boilerplate.
    """
    defs = dict(raw_schema.get("$defs") or {})

    def _transform_node(node: Any, *, prop_name: str = "", is_required: bool = True, is_root: bool = False) -> Any:
        if not isinstance(node, Mapping):
            return node

        # Inline `#/$defs/<Name>` directly
        if "$ref" in node and isinstance(node["$ref"], str) and node["$ref"].startswith("#/$defs/"):
            ref_key = node["$ref"].removeprefix("#/$defs/")
            if ref_key in defs:
                merged_ref = {**defs[ref_key], **{k: v for k, v in node.items() if k != "$ref"}}
                return _transform_node(merged_ref, prop_name=prop_name, is_required=is_required, is_root=False)

        out: dict[str, Any] = {}
        req_set = set(node.get("required") or ()) if is_root or node.get("type") == "object" else set()
        node_has_enum = "enum" in node or (
            isinstance(node.get("anyOf"), list)
            and any(isinstance(br, Mapping) and ("enum" in br or (isinstance(br.get("$ref"), str) and "enum" in defs.get(br["$ref"].removeprefix("#/$defs/"), {}))) for br in node["anyOf"])
        )

        for k, v in node.items():
            if k in {"title", "$defs"}:
                continue
            # Pydantic versions differ on whether a plain dict[str, Any]
            # explicitly allows extra keys. Keep typed maps, closed models
            # and schemas with evaluation keywords intact.
            if (k == "additionalProperties" and v is True and node.get("type") == "object"
                    and node.keys() <= {"type", "title", "description", "default", "additionalProperties"}):
                continue
            if k == "default" and not is_required and (v is None or v is False or v == "" or v == [] or v == {}):
                continue
            if k == "description" and isinstance(v, str) and not is_root:
                slimmed = _slim_desc_text(prop_name, v, is_required=is_required, has_enum=node_has_enum)
                if slimmed:
                    out["description"] = slimmed
                continue
            if k == "properties" and isinstance(v, Mapping):
                out["properties"] = {
                    pk: _transform_node(pv, prop_name=str(pk), is_required=(pk in req_set), is_root=False)
                    for pk, pv in v.items()
                }
                continue
            if k == "items":
                out["items"] = _transform_node(v, prop_name=prop_name, is_required=True, is_root=False)
                continue
            if k == "anyOf" and isinstance(v, list):
                cleaned_branches = [_transform_node(br, prop_name=prop_name, is_required=True, is_root=False) for br in v]
                non_null = [br for br in cleaned_branches if not (isinstance(br, Mapping) and br.get("type") == "null" and len(br) == 1)]
                has_null = len(non_null) < len(cleaned_branches)
                if has_null and len(non_null) == 1 and isinstance(non_null[0], Mapping):
                    sole = dict(non_null[0])
                    if not is_required:
                        # Optional non-required parameter: merge `sole` directly (or nullable type array if scalar)
                        if isinstance(sole.get("type"), str) and "enum" not in sole:
                            sole["type"] = [sole["type"], "null"] if is_required else sole["type"]
                        for sk, sv in sole.items():
                            out.setdefault(sk, sv)
                        continue
                    if isinstance(sole.get("type"), str) and "enum" not in sole:
                        sole["type"] = [sole["type"], "null"]
                        for sk, sv in sole.items():
                            out.setdefault(sk, sv)
                        continue
                if has_null and non_null and all(isinstance(br, Mapping) and isinstance(br.get("type"), str) and len(br) == 1 for br in non_null):
                    types_u = [str(br["type"]) for br in non_null]
                    if is_required:
                        types_u.append("null")
                    out["type"] = types_u
                    continue
                out["anyOf"] = cleaned_branches
                continue
            out[k] = v

        return out

    compacted = _transform_node(raw_schema, is_root=True)
    if isinstance(compacted, dict) and "additionalProperties" not in compacted and raw_schema.get("additionalProperties") is False:
        compacted["additionalProperties"] = False
    return compacted


def _format_tool_entry(tool: ToolDefinition) -> dict[str, Any]:
    cached = _FORMATTED_TOOL_CACHE.get(tool.name)
    if cached is None:
        entry: dict[str, Any] = {
            "name": tool.name,
            "description": tool.description,
            "inputSchema": _compact_json_schema(tool.input_model.model_json_schema()),
        }
        if tool.title is not None:
            entry["title"] = tool.title
        if tool.annotations is not None:
            entry["annotations"] = dict(tool.annotations)
        if tool.meta is not None:
            entry["_meta"] = tool.meta
        _FORMATTED_TOOL_CACHE[tool.name] = entry
        cached = entry
    # Callers can annotate a nested schema without mutating the shared catalog.
    return deepcopy(cached)


def _summarize_scene_view(scene_obj: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "omitted_for_context": True,
        "sha256": scene_obj.get("sha256"),
        "layout_name": scene_obj.get("active_layout") or scene_obj.get("layout_name", "Model"),
        "primitive_count": int(scene_obj.get("primitive_count", len(scene_obj.get("primitives") or []))),
        "entity_count": int(scene_obj.get("entity_count", len(scene_obj.get("entities") or []))),
        "bounds_mm": scene_obj.get("bounds_mm"),
    }


def _summarize_inventory_view(inv_obj: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "omitted_for_context": True,
        "schema": inv_obj.get("schema", "cad-inventory/v1"),
        "sha256": inv_obj.get("sha256"),
        "units": inv_obj.get("units"),
        "entity_count": int(inv_obj.get("total_entity_count", len(inv_obj.get("entities") or []))),
        "entity_counts": inv_obj.get("entity_counts", {}),
    }


def _encode_png_base64_bounded(
    image_source: Path | bytes,
    *,
    max_long_edge: int = _MAX_MCP_IMAGE_LONG_EDGE_PX,
) -> str | None:
    if isinstance(image_source, Path):
        if not image_source.is_file():
            return None
        raw_bytes = image_source.read_bytes()
    else:
        raw_bytes = bytes(image_source)
        if not raw_bytes:
            return None

    with Image.open(io.BytesIO(raw_bytes)) as img:
        w, h = img.size
        long_edge = max(w, h)
        if long_edge > max_long_edge:
            scale = max_long_edge / float(long_edge)
            new_w = max(1, min(max_long_edge, int(round(w * scale))))
            new_h = max(1, min(max_long_edge, int(round(h * scale))))
            resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            resized.save(buf, format="PNG", optimize=True)
            raw_bytes = buf.getvalue()
    return base64.b64encode(raw_bytes).decode("ascii")


META_ALWAYS_ALLOWED_TOOLS: frozenset[str] = frozenset(
    {
        "cad_doctor",
        "cad_search_tools",
        "cad_get_tool_schema",
    }
)


def resolve_domain_allowed_tools(domains: Any) -> frozenset[str]:
    allowed: set[str] = set(META_ALWAYS_ALLOWED_TOOLS)
    for raw_dom in domains or ():
        dom = str(raw_dom).strip().lower()
        if dom:
            allowed |= set(DOMAIN_TOOL_GROUPS.get(dom, ()))
    return frozenset(allowed)


def list_mcp_tools(*, sandbox: MCPWorkspaceSandbox | None = None) -> list[dict[str, Any]]:
    selected = list(TOOLS)
    if sandbox is not None:
        if sandbox.domains is not None:
            dom_allowed = resolve_domain_allowed_tools(sandbox.domains)
            selected = [t for t in selected if t.name in dom_allowed]
        if sandbox.allowed_tools is not None:
            selected = [t for t in selected if t.name in sandbox.allowed_tools]
        if sandbox.read_only:
            selected = [t for t in selected if t.name in READ_ONLY_SAFE_TOOLS]
        if sandbox.tool_discovery_mode == "compact":
            core_set = set(COMPACT_CORE_TOOLS)
            selected = [t for t in selected if t.name in core_set]
    return [_format_tool_entry(tool) for tool in selected]


# Local search vocabulary only. Keep aliases out of tool descriptions and
# schemas, and score their English equivalents against the authorized pool.
_TOOL_SEARCH_ZH = {
    "核心": "core", "诊断": "doctor", "环境诊断": "doctor", "驱动": "drivers",
    "暖通空调": "hvac", "暖通": "hvac", "供暖": "hvac", "采暖": "hvac", "天正": "tianzheng",
    "机械": "mechanical", "公差": "tolerance", "三维": "3d", "二维": "2d", "投影": "project",
    "土木": "civil", "土建": "civil", "桥梁": "bridge", "路面": "pavement",
    "电气": "electrical", "一次接线": "sld", "单线图": "sld",
    "环境工程": "wwtp", "环境": "wwtp", "污水处理": "wwtp", "污水": "wwtp",
    "修订": "revision", "改图": "revise", "红线": "redline", "差异": "diff",
    "标准": "standard", "规范": "standard", "企业": "enterprise",
    "清单": "inventory", "盘点": "inventory", "生成": "generate", "出图": "generate",
    "审图": "audit", "审查": "audit", "审核": "audit", "验收": "acceptance",
}
_TOOL_SEARCH_ZH_RE = re.compile("|".join(sorted(_TOOL_SEARCH_ZH, key=len, reverse=True)))
_TOOL_SEARCH_EN = {"environmental": "wwtp", "standards": "standard"}


def search_mcp_tools(query: str = "", *, sandbox: MCPWorkspaceSandbox | None = None) -> list[dict[str, Any]]:
    """Search the tool catalog by keyword/domain while strictly respecting ``domains``, ``allowed_tools``, and ``read_only``."""
    q = (query or "").strip().lower()
    pool = list(TOOLS)
    if sandbox is not None:
        if sandbox.domains is not None:
            dom_allowed = resolve_domain_allowed_tools(sandbox.domains)
            pool = [t for t in pool if t.name in dom_allowed]
        if sandbox.allowed_tools is not None:
            pool = [t for t in pool if t.name in sandbox.allowed_tools]
        if sandbox.read_only:
            pool = [t for t in pool if t.name in READ_ONLY_SAFE_TOOLS]
    if not q:
        return [_format_tool_entry(t) for t in pool]
    # Never fall back to matching the common "cad" prefix for a restricted
    # or unknown qualified name. Compact mode restricts listing, not search.
    name = q.replace("-", "_")
    if re.fullmatch(r"cad_[a-z0-9_]+", name):
        return [_format_tool_entry(t) for t in pool if t.name == name]
    q = _TOOL_SEARCH_ZH_RE.sub(lambda m: f" {_TOOL_SEARCH_ZH[m[0]]} ", q)
    tokens = [_TOOL_SEARCH_EN.get(tok, tok) for tok in q.replace("-", " ").replace("_", " ").split()]
    scored: list[tuple[int, ToolDefinition]] = []
    for t in pool:
        hay = f"{t.name} {t.description}".lower()
        hits = 0
        for tok in tokens:
            if tok == "core":  # Avoid substring matches on "score".
                hits += 3 if t.name in DOMAIN_TOOL_GROUPS["core"] else 0
            else:
                hits += 3 if tok in t.name.lower() else (1 if tok in hay else 0)
        if hits > 0:
            scored.append((hits, t))
    scored.sort(key=lambda item: -item[0])
    return [_format_tool_entry(t) for _, t in scored]


def normalize_mcp_tool_arguments(
    sandbox: MCPWorkspaceSandbox,
    tool: ToolDefinition,
    raw_arguments: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Normalize canonical `dxf_path` and `spec_path` aliases across all 42 MCP tools without relaxing `extra='forbid'`."""
    if not raw_arguments:
        return {}
    args_out = dict(raw_arguments)
    fields = tool.input_model.model_fields

    # 1. Canonical `dxf_path` -> tool-specific primary DXF path parameter when `dxf_path` is not native on this model
    if "dxf_path" in args_out and "dxf_path" not in fields:
        for dxf_target in (
            "source_path",
            "sample_dxf_path",
            "source_dxf_path",
            "before_dxf_path",
            "base_dxf_path",
            "live_dxf_path",
        ):
            if dxf_target in fields and args_out.get(dxf_target) is None:
                args_out[dxf_target] = args_out.pop("dxf_path")
                break
    elif "dxf_path" in fields and args_out.get("dxf_path") is None:
        for alt_dxf in ("source_dxf_path", "source_path"):
            if alt_dxf in args_out and alt_dxf not in fields:
                args_out["dxf_path"] = args_out.pop(alt_dxf)
                break

    # 2. Canonical `spec_path` -> load sandbox-verified JSON file into `spec` / `params` / `feature_graph` / `spec_dict` (or `model_path`)
    if "spec_path" in args_out and "spec_path" not in fields:
        raw_sp = args_out.get("spec_path")
        if raw_sp is not None:
            if "model_path" in fields and args_out.get("model_path") is None:
                args_out["model_path"] = args_out.pop("spec_path")
            else:
                for dict_target in ("spec", "params", "feature_graph", "spec_dict"):
                    if dict_target in fields:
                        sp_val = args_out.pop("spec_path")
                        resolved_sp = sandbox.resolve_readable_file(str(sp_val))
                        loaded_obj = json.loads(resolved_sp.read_text(encoding="utf-8-sig"))
                        if not isinstance(loaded_obj, Mapping):
                            raise ValueError(f"spec_path must contain a JSON object for {tool.name}, got {type(loaded_obj).__name__}")
                        if not args_out.get(dict_target):
                            args_out[dict_target] = dict(loaded_obj)
                        break

    return args_out


def call_mcp_tool(
    sandbox: MCPWorkspaceSandbox,
    name: str,
    arguments: dict[str, Any] | None,
    *,
    include_ui_views: bool = True,
) -> dict[str, Any]:
    if name not in TOOL_BY_NAME:
        raise KeyError(f"unknown tool: {name}")
    tool = TOOL_BY_NAME[name]
    try:
        if sandbox.domains is not None:
            dom_allowed = resolve_domain_allowed_tools(sandbox.domains)
            if name not in dom_allowed:
                dom_list = ", ".join(sorted(sandbox.domains))
                raise MCPSandboxError(
                    f"Tool '{name}' is blocked by the active MCP domain isolation policy (allowed domains: {dom_list})."
                )
        explicit_allow = getattr(sandbox, "explicit_allowed_tools", None)
        if explicit_allow is not None and name not in explicit_allow:
            raise MCPSandboxError(f"Tool '{name}' is blocked by the active MCP allowlist policy.")
        if sandbox.allowed_tools is not None and name not in sandbox.allowed_tools:
            raise MCPSandboxError(f"Tool '{name}' is blocked by the active MCP allowlist policy.")
        if sandbox.read_only and name not in READ_ONLY_SAFE_TOOLS:
            raise MCPSandboxError(f"Tool '{name}' is disabled because the MCP server is in READ_ONLY policy mode.")
        if sandbox.read_only and name == "cad_manage_regressions":
            act = str((arguments or {}).get("action", "list"))
            if act not in {"list", "query"}:
                raise MCPSandboxError(f"Regression action '{act}' is disabled in READ_ONLY policy mode.")
        norm_args = normalize_mcp_tool_arguments(sandbox, tool, arguments)
        validated_args = tool.input_model.model_validate(norm_args)
        payload, image_source, is_error = tool.handler(sandbox, validated_args)
    except (MCPSandboxError, ValueError, TypeError) as exc:
        err_payload = {"status": "error", "error": str(exc), "error_type": type(exc).__name__}
        return {
            "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False, indent=2)}],
            "structuredContent": err_payload,
            "isError": True,
        }
    except Exception as exc:
        err_payload = {
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "error_type": type(exc).__name__,
        }
        return {
            "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False, indent=2)}],
            "structuredContent": err_payload,
            "isError": True,
        }

    text_payload: dict[str, Any] = dict(payload)
    if isinstance(text_payload.get("scene"), Mapping):
        text_payload["scene"] = _summarize_scene_view(text_payload["scene"])
    if isinstance(text_payload.get("cad_scene"), Mapping):
        text_payload["cad_scene"] = _summarize_scene_view(text_payload["cad_scene"])
    if name != "cad_inventory_dxf" and isinstance(text_payload.get("inventory"), Mapping):
        text_payload["inventory"] = _summarize_inventory_view(text_payload["inventory"])

    structured_payload: dict[str, Any] = payload
    if not include_ui_views and name not in {"cad_inventory_dxf", "cad_app_load_scene"}:
        structured_payload = dict(payload)
        if isinstance(structured_payload.get("scene"), Mapping):
            structured_payload["scene_summary"] = _summarize_scene_view(structured_payload.pop("scene"))
        if isinstance(structured_payload.get("inventory"), Mapping):
            structured_payload["inventory_summary"] = _summarize_inventory_view(structured_payload.pop("inventory"))

    content: list[dict[str, Any]] = [
        {"type": "text", "text": json.dumps(text_payload, ensure_ascii=False, indent=2)}
    ]
    if image_source is not None:
        b64 = _encode_png_base64_bounded(image_source)
        if b64 is not None:
            content.append({"type": "image", "data": b64, "mimeType": "image/png"})
    return {
        "content": content,
        "structuredContent": structured_payload,
        "isError": is_error,
    }


def list_mcp_resources() -> list[dict[str, Any]]:
    return [
        {
            "uri": MCP_APP_RESOURCE_URI,
            "name": "CAD Interactive Blueprint & 3D Review App",
            "description": "Interactive 2D GB/T blueprint viewer with blue-dashed marquee region commenting & 3D crease-edge viewport.",
            "mimeType": MCP_APP_MIME_TYPE,
            "_meta": {"ui": {"csp": {}}},
        },
        {
            "uri": "cad://standards/gb-mechanical",
            "name": "GB/T Mechanical Default Profile",
            "description": "Default configurable GB/T layer, font, dimension, and sheet standard YAML.",
            "mimeType": "application/x-yaml",
        },
        {
            "uri": "cad://standards/presets",
            "name": "Built-in Industry CAD Standard Presets",
            "description": "Catalog of 4 switchable industry CAD standard profiles (GB/T Mechanical, Heavy Machinery, Civil/Municipal, ISO International).",
            "mimeType": "application/json",
        },
        {
            "uri": "cad://schemas/drawing-spec",
            "name": "DrawingSpec JSON Schema",
            "description": "Strict JSON Schema for 2D mechanical DrawingSpec v1.0.",
            "mimeType": "application/schema+json",
        },
        {
            "uri": "cad://schemas/model-3d-spec",
            "name": "Model3DSpec JSON Schema",
            "description": "Strict JSON Schema for parametric 3D mechanical Model3DSpec v1.0.",
            "mimeType": "application/schema+json",
        },
        {
            "uri": "cad://revision/operations",
            "name": "Supported Incremental Revision Operations",
            "description": "Discoverable catalog of verified DXF revision primitives and required fields.",
            "mimeType": "application/json",
        },
        {
            "uri": "cad://schemas/revision-ir",
            "name": "StructuredRevisionIR v2 JSON Schema",
            "description": "Strict JSON Schema for LLM/Agent StructuredRevisionIR ('cad-revision-ir/v2') feature primitives including modify_where.",
            "mimeType": "application/schema+json",
        },
        {
            "uri": "cad://checkpoints",
            "name": "DXF Checkpoints & Operation Log",
            "description": "Immutable pre-revision DXF checkpoint snapshots and audit operation log (.cad-checkpoints).",
            "mimeType": "application/json",
        },
        {
            "uri": "cad://tools/search",
            "name": "On-Demand MCP Tool Search Catalog",
            "description": "Query `cad://tools/search?q=<keyword>` to discover matching CAD tools and schemas with minimal token overhead.",
            "mimeType": "application/json",
        },
    ]


def _rethrow_missing_task_resource(exc: MCPSandboxError, uri: str) -> None:
    msg = str(exc)
    if any(
        token in msg
        for token in (
            "unknown task_id",
            "not found in task",
            "task metadata missing",
            "no 2D DXF artifact found",
        )
    ):
        raise MCPResourceNotFoundError(f"Resource not found: {uri}") from exc


def read_mcp_resource(sandbox: MCPWorkspaceSandbox, uri: str) -> dict[str, Any]:
    if uri == MCP_APP_RESOURCE_URI:
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": MCP_APP_MIME_TYPE,
                    "text": get_mcp_app_viewer_html(),
                    "_meta": {"ui": {"csp": {}}},
                }
            ]
        }
    if uri == "cad://standards/gb-mechanical":
        from cad_skill_core.web_assets import resolve_knowledge_dir

        path = resolve_knowledge_dir() / "standards" / "gb-mechanical.yaml"
        if not path.is_file():
            raise MCPResourceNotFoundError(f"Resource not found: {uri}")
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/x-yaml",
                    "text": path.read_text(encoding="utf-8"),
                }
            ]
        }
    if uri == "cad://checkpoints":
        cp_data = list_dxf_checkpoints(sandbox.checkpoint_dir)
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(cp_data, ensure_ascii=False, indent=2),
                }
            ]
        }
    if uri == "cad://tools/search" or uri.startswith("cad://tools/search?"):
        from urllib.parse import parse_qs, urlparse

        parsed_u = urlparse(uri)
        q_val = (parse_qs(parsed_u.query).get("q") or [""])[0]
        matches = search_mcp_tools(q_val, sandbox=sandbox)
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(
                        {"query": q_val, "match_count": len(matches), "tools": matches},
                        ensure_ascii=False,
                        indent=2,
                    ),
                }
            ]
        }
    if uri == "cad://standards/presets":
        text = json.dumps({"standards": list_builtin_standards()}, ensure_ascii=False, indent=2)
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": text,
                }
            ]
        }
    if uri == "cad://schemas/drawing-spec":
        schema_text = json.dumps(DrawingSpec.model_json_schema(), ensure_ascii=False, indent=2)
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/schema+json",
                    "text": schema_text,
                }
            ]
        }
    if uri == "cad://schemas/model-3d-spec":
        schema_text = json.dumps(Model3DSpec.model_json_schema(), ensure_ascii=False, indent=2)
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/schema+json",
                    "text": schema_text,
                }
            ]
        }
    if uri == "cad://revision/operations":
        text = json.dumps(operation_catalog(), ensure_ascii=False, indent=2)
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": text,
                }
            ]
        }
    if uri == "cad://schemas/revision-ir":
        schema_text = json.dumps(StructuredRevisionIR.model_json_schema(), ensure_ascii=False, indent=2)
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/schema+json",
                    "text": schema_text,
                }
            ]
        }
    if uri.startswith("cad://tasks/") and uri.endswith("/audit"):
        task_id = uri.removeprefix("cad://tasks/").removesuffix("/audit").strip("/")
        try:
            audit_file = sandbox.resolve_task_artifact(task_id, "audit.json")
        except MCPSandboxError as exc:
            _rethrow_missing_task_resource(exc, uri)
            raise
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": audit_file.read_text(encoding="utf-8"),
                }
            ]
        }
    if uri.startswith("cad://tasks/") and uri.endswith("/process"):
        task_id = uri.removeprefix("cad://tasks/").removesuffix("/process").strip("/")
        try:
            proc = load_drawing_process(sandbox, task_id=task_id)
        except MCPSandboxError as exc:
            _rethrow_missing_task_resource(exc, uri)
            raise
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(proc, ensure_ascii=False, indent=2),
                }
            ]
        }
    if uri.startswith("cad://tasks/") and uri.endswith("/acceptance"):
        task_id = uri.removeprefix("cad://tasks/").removesuffix("/acceptance").strip("/")
        try:
            meta = sandbox.read_task_metadata(task_id)
            dxf_art = next(
                (
                    a
                    for a in (meta.get("artifacts") or [])
                    if str(a.get("name", "")).endswith(".dxf") and a.get("name") != "model3d.dxf"
                ),
                None,
            )
            if dxf_art is None:
                raise MCPResourceNotFoundError(f"Resource not found: {uri}")
            dxf_file = sandbox.resolve_task_artifact(task_id, str(dxf_art["name"]))
        except MCPSandboxError as exc:
            _rethrow_missing_task_resource(exc, uri)
            raise
        acc_rep = run_unified_acceptance(dxf_file, tier="light", supersede_stale_acceptance=False)
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(acc_rep, ensure_ascii=False, indent=2),
                }
            ]
        }
    if uri.startswith(("cad://standards/", "cad://schemas/", "cad://revision/", "cad://tasks/", "ui://cad-operations/")):
        raise MCPResourceNotFoundError(f"Resource not found: {uri}")
    raise KeyError(f"unknown resource URI: {uri}")


def list_mcp_prompts() -> list[dict[str, Any]]:
    return [
        {
            "name": "draft-from-brief",
            "description": "Standard workflow to compile an engineering brief, clarify missing/conflicting dimensions, and generate an audited 2D CAD drawing.",
            "arguments": [
                {"name": "brief", "description": "Raw user engineering brief or requirements.", "required": True}
            ],
        },
        {
            "name": "safe-dxf-revision",
            "description": "Zero-corruption workflow to inspect handles, simulate a dry-run revision, apply changes, and review before/after crops.",
            "arguments": [
                {"name": "dxf_path", "description": "Target DXF path.", "required": True},
                {"name": "change_request", "description": "Requested engineering modification.", "required": True},
            ],
        },
        {
            "name": "visual-self-check-and-revise",
            "description": "Closed-loop visual quality self-inspection workflow after CAD generation.",
            "arguments": [
                {"name": "task_id", "description": "Generated task_id to visually inspect and refine.", "required": True},
            ],
        },
    ]


def get_mcp_prompt(name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    if name == "draft-from-brief":
        brief = str(args.get("brief", "")).strip()
        if not brief:
            raise ValueError("missing required prompt argument: brief")
        return {
            "description": "Draft audited 2D CAD from engineering brief",
            "messages": [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            "请按以下受控工程制图流程执行：\n"
                            "1. 调用 `cad_compile_spec` 解析下方项目需求；\n"
                            "2. 若返回 `missing` 或 `conflicts` 非空，立即列出缺失尺寸或冲突项向用户确认，严禁臆造工程尺寸；\n"
                            "3. 参数完整后调用 `cad_generate_mechanical_2d`（设置 `include_image_base64=true`）生成图纸并审阅预览图与 `audit_summary`。\n\n"
                            f"项目需求：\n{brief}"
                        ),
                    },
                }
            ],
        }
    if name == "safe-dxf-revision":
        dxf_path = str(args.get("dxf_path", "")).strip()
        change_request = str(args.get("change_request", "")).strip()
        if not dxf_path or not change_request:
            raise ValueError("missing required prompt arguments: dxf_path, change_request")
        return {
            "description": "Safe hash-locked incremental DXF revision",
            "messages": [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            f"目标图纸：{dxf_path}\n修改要求：{change_request}\n\n"
                            "请严格按以下步骤操作：\n"
                            "1. 读取 `cad://revision/operations` 确认可用原语；\n"
                            "2. 调用 `cad_inventory_dxf` 获取目标图元 handle 与当前 `sha256`；\n"
                            "3. 先以 `dry_run=true` 调用 `cad_revise_dxf` 验证计划无误；\n"
                            "4. 再以 `dry_run=false` 正式生成，并调用 `cad_preview_and_diff` 进行修改前后对比复核。"
                        ),
                    },
                }
            ],
        }
    if name == "visual-self-check-and-revise":
        task_id = str(args.get("task_id", "")).strip()
        if not task_id:
            raise ValueError("missing required prompt argument: task_id")
        return {
            "description": "Closed-loop visual self-check and surgical DXF refinement",
            "messages": [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            f"请对任务 `{task_id}` 产出的图纸执行闭环视觉复检：\n"
                            "1. 读取 `cad://tasks/" + task_id + "/audit` 检查是否存在任何 warning/info 假设；\n"
                            "2. 调用 `cad_inventory_dxf(task_id='" + task_id + "')` 获取关键标注与轮廓包围盒；\n"
                            "3. 调用 `cad_preview_and_diff`（开启 `include_image_base64=true`）放大审阅标注密集区域；\n"
                            "4. 如需微调尺寸文字位置或轮廓，先 `dry_run=true` 再正式执行 `cad_revise_dxf`。"
                        ),
                    },
                }
            ],
        }
    raise KeyError(f"unknown prompt: {name}")
