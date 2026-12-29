"""FastAPI Streamable HTTP MCP endpoint + Auto-Drafting Web Platform & Studio 2.0 API."""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
import fnmatch
import functools
import hashlib
import inspect
import json
import logging
import math
import os
from pathlib import Path
import queue
import re
import shutil
import tempfile
import threading
import time
from typing import Any, Literal
from urllib.parse import quote
import uuid
import weakref

import ezdxf
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, PrivateAttr, ValidationInfo, field_validator, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.gzip import GZipMiddleware, GZipResponder


class _SSEPassthroughResponder(GZipResponder):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._is_sse = False

    async def send_with_gzip(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            headers = MutableHeaders(raw=message["headers"])
            if headers.get("content-type", "").lower().startswith("text/event-stream"):
                self._is_sse = True
        if self._is_sse:
            await self.send(message)
            return
        await super().send_with_gzip(message)


class _CompatGZipMiddleware(GZipMiddleware):
    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            if "gzip" in headers.get("Accept-Encoding", ""):
                lvl = getattr(self, "compresslevel", 9)
                try:
                    responder = _SSEPassthroughResponder(self.app, self.minimum_size, compresslevel=lvl)
                except TypeError:
                    responder = _SSEPassthroughResponder(self.app, self.minimum_size)
                await responder(scope, receive, send)
                return

            async def _send_with_vary(message: dict[str, Any]) -> None:
                if message["type"] == "http.response.start":
                    mheaders = MutableHeaders(raw=message["headers"])
                    if not mheaders.get("content-type", "").lower().startswith("text/event-stream"):
                        mheaders.add_vary_header("Accept-Encoding")
                await send(message)

            await self.app(scope, receive, _send_with_vary)
            return
        await self.app(scope, receive, send)

from cad_skill_core.cad_drivers import probe_all_cad_drivers
from cad_skill_core.documents.spec_compiler import PartFamily
from cad_skill_core.dxf_safety import (
    _SHARED_LEGACY_AUDIT_CACHE,
    DXFContentKey,
    dxf_file_content_key,
    readonly_dxf_parse_scope,
)
from cad_skill_core.environmental.workflows import ANALYSIS_MODES, WWTPMode
from cad_skill_core.modeling3d import Part3DFamily
from cad_skill_core.modeling3d.catia_options import Project3DAction, review_bundle_artifact, validate_catia_step_options
from cad_skill_core.process.progress import progress_emitter, stage_event_sink
from cad_skill_core.rendering.vector_scene import (
    compute_inverse_scene_patch,
    compute_vector_scene_patch,
    extract_dxf_vector_scene,
)
from cad_skill_core.revision.workflow import inventory_drawing
from cad_skill_core.standards.profile import list_builtin_standards

from .protocol import MCPDispatcher, SERVER_INFO, SUPPORTED_PROTOCOL_VERSIONS
from .registry import (
    CATPART_REVIEW_TASK_PREFIX,
    AuditHVACArgs,
    DoctorArgs,
    Generate3DArgs,
    GenerateElectricalSLDArgs,
    GenerateMechanical2DArgs,
    GeneratePavementArgs,
    LearnStandardArgs,
    ListDriversArgs,
    OpenViewerArgs,
    Project3DTo2DArgs,
    ValidateSpecArgs,
    VectorDiffArgs,
    VerifyRoundTripArgs,
    call_mcp_tool,
    collect_projection_artifacts,
    list_mcp_tools,
    load_drawing_process,
)
from .sandbox import MCPSandboxError, MCPWorkspaceSandbox, _SAFE_FILENAME_RE
from .security import DXFBombError, install_security_middlewares
from .showcase_ui import render_showcase_html
from .studio_ui import build_studio_csp_header, render_studio_html
from .task_queue import AsyncCADJobManager
from cad_skill_core.web_assets import (
    resolve_public_asset_file,
    resolve_public_doc_or_example_file,
    validate_safe_rel_segments,
)

CivilDrawingType = Literal[
    "bridge_elevation",
    "bridge_plan_section",
    "t_girder_section",
    "t_girder_general",
    "tendon_layout",
    "rebar_detail",
    "bearing_layout",
    "deck_ancillary",
    "pier_and_abutment",
    "notes_and_boq",
    "mechanics_diagrams",
]

_MEDIA_TYPES = {
    ".dxf": "application/dxf",
    ".dwg": "application/acad",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".pdf": "application/pdf",
    ".step": "application/step",
    ".stp": "application/step",
    ".stl": "model/stl",
    ".obj": "model/obj",
    ".glb": "model/gltf-binary",
    ".scr": "text/plain; charset=utf-8",
    ".json": "application/json",
    ".csv": "text/csv; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".yaml": "application/x-yaml",
    ".gif": "image/gif",
    ".html": "text/html; charset=utf-8",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".zip": "application/zip",
    ".ctb": "application/octet-stream",
}

_ALLOWED_UPLOAD_EXTS = frozenset(
    {
        ".dxf",
        ".dwg",
        ".md",
        ".txt",
        ".csv",
        ".tsv",
        ".doc",
        ".docx",
        ".pdf",
        ".json",
        ".zip",
        ".ctb",
        ".step",
        ".stp",
        ".catpart",
        ".catproduct",
        ".iges",
        ".igs",
        ".stl",
        ".obj",
        ".glb",
    }
)
_3D_UPLOAD_EXTS = frozenset({".step", ".stp", ".catpart", ".catproduct", ".iges", ".igs", ".stl", ".obj", ".glb"})
_MAX_UPLOAD_BYTES = 32 * 1024 * 1024
_MAX_MCP_BODY_BYTES = 16 * 1024 * 1024
# Longest base64 text that can decode to <= _MAX_UPLOAD_BYTES (+4 slack for padding quirks).
_MAX_UPLOAD_B64_CHARS = 4 * math.ceil(_MAX_UPLOAD_BYTES / 3) + 4
_RAW_UPLOAD_MEDIA_TYPE = "application/octet-stream"
_DEFAULT_RETENTION_DAYS = 14.0

_log = logging.getLogger(__name__)

# Hardening headers for the HTML shells. No CSP: the pages rely on inline handlers.
_HTML_SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}

_GENERATE_DOMAIN_TOOLS = frozenset({"mechanical_2d", "electrical_sld", "model_3d", "civil_bridge", "pavement"})


def _format_validation_errors(errors: Sequence[Any]) -> str:
    parts: list[str] = []
    for err in errors:
        if not isinstance(err, dict):
            parts.append(str(err))
            continue
        loc = [str(p) for p in (err.get("loc") or ()) if p != "body"]
        msg = str(err.get("msg") or "invalid value")
        parts.append(f"{'.'.join(loc)}: {msg}" if loc else msg)
    return "; ".join(parts) or "request validation failed"


class WebCompileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    markdown_text: str | None = None
    input_paths: list[str] = Field(default_factory=list)
    part_family: PartFamily = "auto"
    language: Literal["auto", "en", "zh"] = "auto"
    supplemental_text: str | None = None
    confirmed_parameters: dict[str, float] | None = None


class WebCompile3DRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    markdown_text: str | None = None
    input_paths: list[str] = Field(default_factory=list)
    part_family: Part3DFamily = "auto"
    supplemental_text: str | None = None
    confirmed_parameters: dict[str, float] | None = None


class WebGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    domain: Literal[
        "mechanical_2d",
        "electrical_sld",
        "pavement",
        "civil_bridge",
        "environmental_wwtp",
        "model_3d",
    ] = "mechanical_2d"
    drawing_type: CivilDrawingType = "bridge_elevation"
    spec: dict[str, Any] | None = None
    markdown_brief: str | None = None
    supplemental_brief: str | None = None
    confirmed_parameters: dict[str, float] | None = None
    require_fit_ready: bool = False
    standard_profile: str | None = None
    include_pro_symbols: bool = True
    with_2d_sheet: bool = False
    run_native_cad: bool = False
    driver_preference: Literal["auto", "autocad", "zwcad", "gstarcad"] = "auto"
    max_repair_iterations: int = Field(default=3, ge=0, le=3)
    wwtp_mode: WWTPMode = "hydraulic_profile"
    dn_mm: int = Field(default=600, ge=50, le=3000)


class WebReviseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str | None = None
    dxf_path: str | None = None
    artifact_name: str = "drawing.dxf"
    plan: dict[str, Any]
    dry_run: bool = False
    include_image_base64: bool = False


class WebNLReviseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str | None = None
    dxf_path: str | None = None
    artifact_name: str = "drawing.dxf"
    prompt_text: str
    region_box: list[float] | None = None
    candidate_handles: list[str] | None = None
    picked_handles: list[str] | None = None
    proposed_handles: list[str] | None = None
    confirmed_handles: list[str] | None = None
    approved_diameter: float | None = Field(default=None, gt=0.0)
    block_edit_mode: Literal["ask", "single_instance", "block_definition"] = "ask"
    expected_sha256: str | None = None
    structured_ir: dict[str, Any] | None = None
    dry_run: bool = False


class WebProposeScopeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str | None = None
    dxf_path: str | None = None
    artifact_name: str = "drawing.dxf"
    picked_handles: list[str] = Field(default_factory=list)
    prompt_text: str = ""


class WebSelectionFeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["list", "mark_undone"] = "list"
    feedback_id: str | None = None
    task_id: str | None = None


class WebRevisionIRRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str | None = None
    dxf_path: str | None = None
    artifact_name: str = "drawing.dxf"
    ir: dict[str, Any] | None = None
    region_box: list[float] | None = None
    candidate_handles: list[str] | None = None
    authorized_handles: list[str] | None = None
    expected_sha256: str | None = None
    dry_run: bool = False
    auto_checkpoint: bool = True
    checkpoint_label: str = ""
    rollback_checkpoint_id: str | None = None


class WebCheckpointRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["list", "create", "rollback"] = "list"
    dxf_path: str | None = None
    task_id: str | None = None
    artifact_name: str = "drawing.dxf"
    checkpoint_id: str | None = None
    label: str = ""


class WebTaskRollbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dxf_path: str | None = None
    task_id: str | None = None
    artifact_name: str = "drawing.dxf"
    checkpoint_id: str | None = None
    target_dxf_path: str | None = None
    in_place: bool = False


class WebLiveSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["status", "snapshot"] = "status"
    live_dxf_path: str | None = None
    driver_preference: Literal["auto", "autocad", "zwcad", "gstarcad"] = "auto"
    regions: list[list[float]] | None = None


class WebGenerateStreamRequest(WebGenerateRequest):
    """Generate a deliverable and stream its drafting stages as Server-Sent Events."""

    pace_ms: int = Field(
        default=300,
        ge=0,
        le=2000,
        description="Viewing pace between streamed stages; generation itself is not slowed down.",
    )


class WebProcessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str | None = None
    dxf_path: str | None = None
    include_checks: bool = True
    include_handles: bool = True
    verify_pid_netlist: bool = False


class WebLiveDrawRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str | None = None
    dxf_path: str | None = None
    mode: Literal["auto", "com", "watched_dxf", "script_only"] = "auto"
    target: Literal["new_document", "active_document"] = "new_document"
    pace_ms: int = Field(default=400, ge=0, le=5000)
    upto_stage: int | None = Field(default=None, ge=0)
    live_dxf_path: str | None = Field(
        default=None,
        description="watched_dxf target inside the MCP workspace (relative paths resolve under the new task output dir).",
    )
    driver_preference: Literal["auto", "autocad", "zwcad", "gstarcad"] = "auto"


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


class WebEnvironmentalGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: WWTPMode = "hydraulic_profile"
    spec: dict[str, Any] = Field(default_factory=dict)
    stem: str = "wwtp_sheet"
    dn_mm: int = Field(default=600, ge=50, le=3000)
    include_image_base64: bool = False


class WebLegacyAuditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str | None = None
    dxf_path: str | None = None
    artifact_name: str = "drawing.dxf"
    gap_tolerance_mm: float = 2.0
    auto_clean: bool = False
    close_micro_gaps_tol: float = 0.8


class WebVectorDiffRequest(VectorDiffArgs):
    """Use the same numeric input compatibility and validation on both transports."""


class WebInventoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dxf_path: str | None = None
    task_id: str | None = None
    artifact_name: str = "drawing.dxf"
    layers: list[str] | None = None
    entity_types: list[str] | None = None
    region_box: list[FiniteFloat] | None = Field(default=None, min_length=4, max_length=4)
    include_vertices: bool = True
    limit: int | None = None
    cursor: int = 0


class WebCadSceneRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dxf_path: str | None = None
    task_id: str | None = None
    artifact_name: str = "drawing.dxf"
    layout_name: str | None = "Model"
    encoding: Literal["object", "columnar"] = "object"
    include_process: bool = False


class WebGripEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dxf_path: str | None = None
    task_id: str | None = None
    artifact_name: str = "drawing.dxf"
    handle: str
    target_xy: tuple[float, float]
    expected_sha256: str | None = None


class WebProject3DRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", protected_namespaces=("model_validate", "model_dump"))

    input_3d_path: str | None = None
    model_path: str | None = None
    action: Project3DAction = "project_hlr"
    companion_step_path: str | None = None
    reference_step_path: str | None = None
    include_planar_fills: bool = Field(default=False, strict=True)
    review_shaft_diameter: bool = Field(default=False, strict=True)
    component_paths: list[str] = Field(default_factory=list, max_length=256)
    assembly_stl_mm_path: str | None = None
    part_stl_mm_paths: list[str] = Field(default_factory=list, max_length=256)
    tool_step_path: str | None = None
    boolean_op: Literal["cut", "fuse", "common"] = "cut"
    views: list[Literal["front", "top", "left", "right", "iso"]] = Field(
        default_factory=lambda: ["front", "top", "left"]
    )
    project_name: str | None = None
    drawing_number: str = "HLR-3D-01"
    section_mode: Literal["none", "full", "half"] = "none"
    y_plane: float | None = Field(default=None, allow_inf_nan=False, strict=True)
    sheet_size: Literal["A0", "A1", "A2", "A3", "A4"] = "A3"
    scale: str = "auto"

    @model_validator(mode="after")
    def _resolve_model_or_input_path(self) -> WebProject3DRequest:
        chosen = (self.model_path if self.model_path is not None else self.input_3d_path)
        if chosen is None or not str(chosen).strip():
            raise ValueError("Either 'model_path' or 'input_3d_path' must be a non-empty path.")
        cleaned = str(chosen).strip()
        if (self.action == "review_solid_and_fills" and self.input_3d_path is not None
                and self.input_3d_path.strip() != cleaned):
            raise ValueError("review_solid_and_fills requires a single CATPart path.")
        self.model_path = cleaned
        self.input_3d_path = cleaned
        validate_catia_step_options(
            Path(cleaned), self.action, companion_step_path=self.companion_step_path,
            reference_step_path=self.reference_step_path,
            include_planar_fills=self.include_planar_fills,
            component_paths=self.component_paths, assembly_stl_mm_path=self.assembly_stl_mm_path,
            part_stl_mm_paths=self.part_stl_mm_paths,
            boolean_requested=self.tool_step_path is not None or "boolean_op" in self.model_fields_set,
            section_mode=self.section_mode, y_plane=self.y_plane, views=self.views,
            review_shaft_diameter=self.review_shaft_diameter,
        )
        return self


class WebBooleanStepRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_path: str
    tool_path: str
    operation: Literal["cut", "fuse", "common"] = "cut"
    output_name: str = "boolean_result.step"


class WebDiffRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    before_dxf_path: str | None = None
    dxf_path: str | None = None
    after_dxf_path: str | None = None
    regions: list[list[float]] | None = None
    pdf: bool = False
    include_image_base64: bool = False
    process_stage: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _resolve_primary_dxf(self) -> WebDiffRequest:
        chosen = self.dxf_path if self.dxf_path is not None else self.before_dxf_path
        if chosen is None or not str(chosen).strip():
            raise ValueError("Either 'dxf_path' or 'before_dxf_path' must be a non-empty path.")
        cleaned = str(chosen).strip()
        self.dxf_path = cleaned
        self.before_dxf_path = cleaned
        return self


class WebUploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str
    content_base64: str


class WebExportDwgRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dxf_path: str | None = None
    task_id: str | None = None
    artifact_name: str = "drawing.dxf"
    output_filename: str | None = None
    expected_gear_sections: int | None = Field(default=None, ge=1, strict=True)
    expected_sha256: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{64}$")


class WebScoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dxf_path: str | None = None
    task_id: str | None = None
    artifact_name: str = "drawing.dxf"
    custom_rubric: dict[str, Any] | list[dict[str, Any]] | None = None
    include_unified_acceptance: bool = False
    acceptance_tier: Literal["light", "delivery"] = "light"
    baseline_dxf_path: str | None = None
    authorized_handles: list[str] | None = None
    authorized_region_box: list[float] | None = None
    drawing_set_manifest_path: str | None = None
    comment_ledger_path: str | None = None
    prior_acceptance_report_path: str | None = None
    editability_rules_path: str | None = None
    quality_rules_path: str | None = None
    plot_layouts: list[str] | Literal["auto", "all"] = "auto"
    run_native_delivery: bool | None = None
    driver_preference: Literal["auto", "autocad", "zwcad", "gstarcad", "opensource"] = "opensource"
    ctb_path: str | None = None
    supersede_stale_acceptance: bool = False


class WebAcceptanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dxf_path: str | None = None
    task_id: str | None = None
    artifact_name: str = "drawing.dxf"
    tier: Literal["light", "delivery"] = "light"
    baseline_dxf_path: str | None = None
    authorized_handles: list[str] | None = None
    authorized_region_box: list[float] | None = None
    authorized_box: list[float] | None = None
    drawing_set_manifest_path: str | None = None
    comment_ledger_path: str | None = None
    prior_acceptance_report_path: str | None = None
    editability_rules_path: str | None = None
    quality_rules_path: str | None = None
    plot_layouts: list[str] | Literal["auto", "all"] = "auto"
    run_native_delivery: bool | None = None
    driver_preference: Literal["auto", "autocad", "zwcad", "gstarcad", "opensource"] = "opensource"
    ctb_path: str | None = None
    supersede_stale_acceptance: bool = False
    visual_gate: bool = False
    emit_redline_diag: bool = False
    merkle_manifest: bool = False


class WebCAD1KEvalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bundle_dirs: list[str] | None = None
    standard_profile: str = "gb-mechanical"


class WebPreferencesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["list", "teach", "learn_sample", "confirm", "reject", "evaluate_paired"] = "list"
    instruction_text: str | None = None
    sample_dxf_path: str | None = None
    pref_id: str | None = None
    part_family: str = "auto"
    confirm: bool = False


class WebFeatureGraphRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    feature_graph: dict[str, Any] | None = None
    markdown_brief: str | None = None
    project_name: str | None = None
    drawing_number: str | None = None
    material: str | None = "Q235B"
    standard_profile: str | None = None
    include_pro_symbols: bool = True
    include_image_base64: bool = False


class WebFixtureChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["propagate", "three_round_eval", "public_evidence"] = "propagate"
    assembly_family: Literal["drilling_jig", "flange_bolted_joint", "bearing_cap_assembly"] | None = None
    baseline_task_id: str | None = None
    baseline_config: dict[str, Any] | None = None
    change_prompt: str = ""
    parameter_updates: dict[str, Any] = Field(default_factory=dict)
    include_image_base64: bool = False


class WebRegressionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal[
        "list",
        "record",
        "replay",
        "query",
        "promote",
        "capture_acceptance",
        "replay_acceptance_bundle",
    ] = "list"
    case_id: str | None = None
    title: str | None = None
    part_family: str = "*"
    operation_type: str | None = None
    error_condition: str = ""
    remediation_step: str = ""
    dxf_path: str | None = None
    faulty_dxf_path: str | None = None
    baseline_dxf_path: str | None = None
    fixed_dxf_path: str | None = None
    drawing_set_manifest_path: str | None = None
    comment_ledger_path: str | None = None
    prior_acceptance_report_path: str | None = None
    authorized_handles: list[str] | None = None
    quality_rules_path: str | None = None
    acceptance_tier: Literal["light", "delivery"] = "light"
    task_id: str | None = None
    artifact_name: str = "drawing.dxf"
    prompt: str | None = None
    candidate_handles: list[str] | None = None
    region_box: list[float] | None = None
    structured_ir: dict[str, Any] | None = None
    must_reject: bool = False
    expected_post_conditions: list[dict[str, Any]] = Field(default_factory=list)
    transferable_checks: list[dict[str, Any]] = Field(default_factory=list)
    promoted_only: bool = False
    bug_note: str = ""


class WebCivilCalcRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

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
    ] = "full"
    params: dict[str, Any] = Field(default_factory=dict)
    bar_id: str | None = None
    table_text: str | None = None
    table_path: str | None = None


class WebCivilGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    drawing_type: CivilDrawingType
    spec: dict[str, Any] = Field(default_factory=dict)
    stem: str | None = None
    optimize_design: bool = False
    include_image_base64: bool = False


class WebRedlineCloseoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dxf_path: str | None = None
    dxf_paths: list[str] | None = None
    page_dxf_map: dict[str, str] | None = None
    task_id: str | None = None
    artifact_name: str = "drawing.dxf"
    redline_pdf_path: str
    auto_execute: bool = True
    pace_ms: int = Field(default=0, ge=0, le=2000)


class WebToleranceDFMRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal[
        "iso_fit",
        "stackup_1d",
        "fit_gdt_audit",
        "dfm_audit",
        "brep_dfm",
        "apply_remediation",
        "certify_mates_v2",
    ] = "iso_fit"
    callout: str | None = None
    nominal_mm: float | None = None
    hole_zone: str = "H7"
    shaft_zone: str = "g6"
    chain: list[dict[str, Any]] = Field(default_factory=list)
    target_min_mm: float | None = None
    target_max_mm: float | None = None
    dxf_path: str | None = None
    step_path: str | None = None
    spec_dict: dict[str, Any] | None = None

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


class WebEnterprisePackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["create", "inspect", "apply"] = "inspect"
    pack_path: str | None = None
    pack_id: str = "enterprise-std-v1"
    organization_name: str = "标准设计研究院"
    org_code: str = "INST"
    sample_dxf_path: str | None = None
    ctb_path: str | None = None
    source_dxf_path: str | None = None
    title_attributes: dict[str, str] = Field(default_factory=dict)
    discipline: str = "MECH"
    sequence_no: int = 1
    insert_symbols: list[dict[str, Any]] = Field(default_factory=list)


class WebElectricalAnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal[
        "short_circuit",
        "audit_sld",
        "secondary_schematic",
        "relay_coordination",
        "tcc_plot",
    ] = "short_circuit"
    fault_mode: Literal["max", "min"] | None = None
    spec: dict[str, Any] = Field(default_factory=dict)
    dxf_path: str | None = None
    expect_text: dict[str, int] = Field(default_factory=dict)

    @field_validator("expect_text", mode="before")
    @classmethod
    def _coerce_null_expect_text(cls, v: Any) -> Any:
        return {} if v is None else v


_HVAC_LEGACY_MODE_CTX: ContextVar[str | None] = ContextVar("_HVAC_LEGACY_MODE_CTX", default=None)


class WebHVACRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", protected_namespaces=("model_validate", "model_dump"))

    _legacy_mode: str | None = PrivateAttr(default=None)

    mode: Literal["suite", "axonometric", "notes_schedule"] = "suite"
    model: dict[str, Any] | None = None
    spec: dict[str, Any] | None = None
    model_path: str | None = None
    base_dxf_path: str | None = None
    base_task_id: str | None = None
    base_artifact_name: str = "reconstructed_arch.dxf"
    sheets: list[Literal["plan_1f", "plan_2_4f", "plan_5f", "axonometric", "notes_schedule"]] | None = None
    dxf_path: str | None = None
    task_id: str | None = None
    artifact_name: str = "drawing.dxf"
    project_name: str = "综合教学实验楼热水供暖工程"
    organization: str = "华东勘察设计研究院"
    supply_temp_c: float = 75.0
    return_temp_c: float = 50.0
    riser_count: int = Field(default=4, ge=1, le=200)
    floors: int = Field(default=5, ge=1, le=60)
    return_arrangement: Literal["reverse", "direct"] = "reverse"
    include_audit: bool = True
    export_pdf_png: bool = False
    auto_size: bool = False
    tianzheng_bim_graph: bool = False
    include_image_base64: bool = False

    @model_validator(mode="before")
    @classmethod
    def _capture_legacy_hvac_mode(cls, data: Any) -> Any:
        _HVAC_LEGACY_MODE_CTX.set(None)
        if isinstance(data, dict):
            raw_m = data.get("mode")
            if raw_m in {"schedule", "reconstruct_tianzheng", "audit_dxf"}:
                _HVAC_LEGACY_MODE_CTX.set(str(raw_m))
                return {
                    **data,
                    "mode": "notes_schedule" if raw_m == "schedule" else "axonometric",
                }
        return data

    @model_validator(mode="after")
    def _restore_legacy_hvac_mode(self) -> WebHVACRequest:
        leg = _HVAC_LEGACY_MODE_CTX.get()
        _HVAC_LEGACY_MODE_CTX.set(None)
        self._legacy_mode = leg
        return self


class WebTianzhengReconstructRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dxf_path: str | None = None
    source_path: str | None = None
    task_id: str | None = None
    artifact_name: str = "drawing.dxf"
    output_filename: str = "reconstructed_arch.dxf"
    remove_proxies: bool = True
    remove_all_proxies: bool = False
    inspect_only: bool = False
    tianzheng_bim_graph: bool = False


_DWG_ENGINES = ("libredwg", "libredwg-alt", "acadsharp")
_DWG_CODES = {
    "not-installed", "engine-unavailable", "engine-crashed", "timeout", "conversion-failed", "verification-failed",
    "gear-contour-review", "gear-contour-readback", "output-invalid", "process-failed",
}


def _dwg_id(value: Any) -> str | None:
    return value if value in (*_DWG_ENGINES, "dxf-passthrough") else None


def _dwg_code(value: Any) -> str | None:
    return value if isinstance(value, str) and value in _DWG_CODES else None


def _dwg_job_artifact(result: dict[str, Any], expected: Path) -> bool:
    """Never promote or clean up an arbitrary path returned by a converter."""
    from cad_skill_core.autocad.models import _reject_reparse_components
    from cad_skill_core.cad_drivers.native_ops import _validate_dwg_header

    key = "dwg_path" if expected.suffix == ".dwg" else "dxf_path"
    try:
        if not result.get(key) or Path(result[key]) != expected:
            return False
        _reject_reparse_components(expected, "converted_file")
        if not expected.is_file() or not expected.stat().st_size:
            return False
        if key == "dwg_path":
            _validate_dwg_header(expected)
        return True
    except (TypeError, ValueError, OSError):
        return False


def _dwg_public_status(result: dict[str, Any], *, allow_setup: bool = False) -> dict[str, Any]:
    """Retain the diagnostics contract, but keep executable and install paths local to the CLI."""
    state: dict[str, Any] = {key: result.get(key) is True for key in ("ready", "import_ready", "export_ready", "bundled")}
    # The POST endpoint also enforces policy. The UI must not offer a download
    # for a bundle, an unknown provider or a read-only server.
    state["can_auto_install"] = (
        allow_setup and not state["ready"] and result.get("bundled") is False
        and result.get("can_auto_install") is True
    )
    driver = result.get("active_driver")
    driver = driver if driver in _DWG_ENGINES else None
    version = result.get("driver_version")
    listed = result.get("available_engines")
    engines = [k for k in _DWG_ENGINES if k in listed] if isinstance(listed, list) else ([driver] if driver else [])
    caps = result.get("offline_engines")
    caps = caps if isinstance(caps, dict) else {}
    abilities = {
        k: {direction: caps[k].get(direction) is True for direction in ("read", "write")}
        for k in _DWG_ENGINES if isinstance(caps.get(k), dict)
    }
    if state["ready"]:
        hint = "离线 DWG 导入、写出与回读校验可用。"
        if state["bundled"]:
            hint += "使用整合包内置程序，无需下载。"
        if len(engines) > 1:
            hint += "转换失败时会尝试其他可用程序并重新校验。"
        if driver == "acadsharp":
            hint += "当前使用 ACadSharp，LibreDWG 读写组件不完整。"
        elif state["bundled"] and not all(abilities.get("libredwg", {}).get(k) for k in ("read", "write")):
            hint += "主程序不完整，已启用可用的备用程序。"
    elif state["import_ready"]:
        hint = "当前仅可导入 DWG，缺少可用的写入程序。"
    elif any(info["write"] for info in abilities.values()):
        hint = "缺少 DWG 读取程序，无法导入，也无法校验写出的 DWG。"
    else:
        hint = "未找到通过检查的离线 DWG 转换器。"
    if not state["ready"]:
        if state["bundled"]:
            hint += "请保留原图，重启后仍不可用时用一键整合包修复。"
        elif state["can_auto_install"]:
            hint += "若已安装整合包，请从对应目录启动 CAD Studio。独立环境可手动配置。"
        else:
            hint += "请核对启动目录和转换器状态，保留原图。"
    state.update({
        "active_driver": driver,
        "driver_version": version if isinstance(version, str) and re.fullmatch(r"v?[0-9.]{1,32}", version) else None,
        "available_engines": engines, "offline_engines": abilities, "hint_zh": hint,
        "dwg2dxf_path": None, "dxf2dwg_path": None, "native_skip_reason": None,
    })
    if result.get("status") in ("already_ready", "installed", "manual_action_required"):
        state.update(status=result["status"], message_zh=hint)
    if "install_dir" in result:
        state["install_dir"] = None
    if "license_note" in result:
        state["license_note"] = "GNU LibreDWG (GPLv3, standalone external CLI)"
    return state


def _dwg_setup_error(exc: Exception) -> str:
    from subprocess import TimeoutExpired
    from urllib.error import URLError
    from zipfile import BadZipFile

    if isinstance(exc, (TimeoutError, TimeoutExpired)):
        return "DWG 转换器下载或自检超时。"
    if isinstance(exc, URLError):
        return "无法下载 DWG 转换器，请检查网络连接。"
    if isinstance(exc, PermissionError):
        return "无法访问转换器安装目录，请检查目录权限或文件占用。"
    if isinstance(exc, (ValueError, BadZipFile)):
        return "DWG 转换器安装包损坏或未通过安全校验，已停止安装。"
    if isinstance(exc, RuntimeError) and str(exc).startswith("unsupported Windows architecture"):
        return "当前系统架构不支持此 DWG 转换器。"
    return "DWG 转换器安装或自检失败，请运行本地检查命令 cad-skill setup-dwg --check-only。"


def _dwg_public_result(result: dict[str, Any]) -> dict[str, Any]:
    """Only expose stable attribution, counts and outcome codes, never converter logs or paths."""
    driver = _dwg_id(result.get("driver_id"))
    passthrough = driver == "dxf-passthrough"
    attempts = []
    raw = result.get("engine_attempts")
    if isinstance(raw, list) and not passthrough:
        for step in raw:
            if not isinstance(step, dict) or step.get("engine_id") not in _DWG_ENGINES:
                continue
            if step.get("operation") not in ("read", "write", "readback", "verify"):
                continue
            if step.get("status") not in ("succeeded", "failed", "unavailable"):
                continue
            count = step.get("warnings")
            attempts.append({
                "engine_id": step["engine_id"], "operation": step["operation"], "status": step["status"],
                "error_code": _dwg_code(step.get("error_code")),
                "warnings": count if type(count) is int and count >= 0 else 0,
            })
    version = result.get("dwg_version")
    public = {
        "dwg_version": version if isinstance(version, str) and re.fullmatch(r"AC10[0-9]{2}|DXF-TEXT", version) else None,
        "conversion_driver": driver, "driver_id": driver,
        "engine_id": driver if passthrough else _dwg_id(result.get("engine_id")),
        "readback_driver_id": _dwg_id(result.get("readback_driver_id")),
        "readback_engine_id": _dwg_id(result.get("readback_engine_id")),
        "fallback_used": not passthrough and result.get("fallback_used") is True,
        "roundtrip_verified": not passthrough and result.get("roundtrip_verified") is True,
        "engine_attempts": attempts,
    }
    dims = result.get("native_dimensions")
    if isinstance(dims, dict):
        summary = {k: dims[k] for k in ("count", "top_level", "in_blocks", "measured", "overridden", "suppressed")
                   if type(dims.get(k)) is int and dims[k] >= 0}
        if isinstance(dims.get("types"), dict):
            summary["types"] = {
                k: v for k, v in dims["types"].items()
                if k in {"linear", "aligned", "angular", "diameter", "radius", "angular_3p", "ordinate", "other"}
                and type(v) is int and v >= 0
            }
        if dims.get("geometry_association") == "not_verified":
            summary["geometry_association"] = "not_verified"
        public["native_dimensions"] = summary
    return public


def _dwg_conversion_error(result: dict[str, Any]) -> JSONResponse:
    unavailable = result.get("status") == "unavailable"
    code = _dwg_code(result.get("error_code"))
    detail = {
        "timeout": "离线转换超时，未发布结果。请保留原图并重试。",
        "verification-failed": "DWG 回读或图纸一致性校验失败，未发布结果。请核对源 DXF。",
        "gear-contour-review": "源图的齿轮剖视需要复核，请检查可见轮廓及剖视数量。",
        "gear-contour-readback": "DWG 回读后的齿轮剖视未通过校验，请核对原图。",
    }.get(code, "离线 DWG 转换器不可用，请使用 DXF。" if unavailable else "图纸转换未通过验证，未发布结果。")
    return JSONResponse(
        status_code=422,
        content={
            "status": "dwg_converter_unavailable" if unavailable else "dwg_conversion_failed",
            "detail": detail, "error_code": code, "driver_reason": None,
            **_dwg_public_result(result),
            **({"gear_contours": result["gear_contours"]} if result.get("gear_contours") else {}),
        },
    )


def _sandbox_http_status(exc: MCPSandboxError, *, missing_status: int = 404) -> int:
    if isinstance(exc, DXFBombError):
        return 422
    msg = str(exc).lower()
    if any(
        tok in msg
        for tok in (
            "escapes ",
            "symlinks are not permitted",
            "read_only",
            "allowlist",
            "blocked by the active",
            "disabled by active domain",
            "domain isolation",
            "domain policy",
            "unsupported mcp domain",
            "security violation",
            "writable target",
            "invalid job_id",
            "invalid task_id",
            "invalid artifact",
            "disallowed artifact",
            "must be a .dxf",
        )
    ):
        return 403
    if "exceeds " in msg and "byte limit" in msg:
        return 413
    return missing_status


def _enrich_error_payload(payload: dict[str, Any], status_code: int) -> dict[str, Any]:
    out = dict(payload)
    err_str = str(out.get("error") or out.get("detail") or "request failed")
    out.setdefault("status", "error")
    out.setdefault("error", err_str)
    out.setdefault("detail", err_str)
    if status_code == 422:
        out.setdefault("error_code", "DXF_SAFETY_REJECTED")
        out.setdefault("hint_zh", "图纸超出实体数量/阵列/极值坐标安全上限或已损坏，请检查并清理异常图块或坐标后重试。")
    elif status_code == 404:
        out.setdefault("error_code", "ARTIFACT_NOT_FOUND")
        out.setdefault("hint_zh", "指定的工作区图纸、任务或异步作业不存在，请核对路径或编号。")
    elif status_code == 403:
        out.setdefault("error_code", "SANDBOX_FORBIDDEN")
        out.setdefault("hint_zh", "请求被沙箱目录边界、只读模式或专业域安全策略拦截。")
    elif status_code == 413:
        out.setdefault("error_code", "PAYLOAD_TOO_LARGE")
        out.setdefault("hint_zh", "请求体或图纸文件体积超出允许上限。")
    else:
        out.setdefault("error_code", "BAD_REQUEST")
        out.setdefault("hint_zh", "请求参数不合法或文件处理失败，请检查输入参数。")
    return out


def _mcp_error_http_status(structured: dict[str, Any], *, default_error_status: int = 400) -> int:
    err_type = str(structured.get("error_type") or "")
    err_msg = str(structured.get("error") or "").lower()
    if err_type == "DXFBombError" or "dxf safety guard blocked" in err_msg:
        return 422
    if err_type == "MCPSandboxError":
        if "exceeds " in err_msg and "byte limit" in err_msg:
            return 413
        if any(
            tok in err_msg
            for tok in (
                "file does not exist:",
                "directory does not exist:",
                "not found in task",
                "unknown task_id",
                "task metadata missing",
                "unknown job_id",
            )
        ):
            return 404
        return 403
    if err_type == "FileNotFoundError":
        return 404
    return default_error_status


def _attach_download_urls(payload: dict[str, Any]) -> dict[str, Any]:
    task_id = payload.get("task_id")
    if not task_id or "artifacts" not in payload:
        return payload
    enriched = dict(payload)
    enriched["artifacts"] = [
        {
            **art,
            "download_url": f"/api/v1/tasks/{task_id}/artifacts/{quote(str(art['name']), safe='')}",
        }
        for art in payload.get("artifacts", [])
    ]
    return enriched


def _map_generate_to_tool(req: WebGenerateRequest) -> tuple[str, dict[str, Any]]:
    if req.domain == "mechanical_2d":
        return (
            "cad_generate_mechanical_2d",
            {
                "spec": req.spec,
                "markdown_brief": req.markdown_brief,
                "supplemental_brief": req.supplemental_brief,
                "confirmed_parameters": req.confirmed_parameters,
                "require_fit_ready": req.require_fit_ready,
                "standard_profile": req.standard_profile,
                "include_pro_symbols": req.include_pro_symbols,
                "max_repair_iterations": req.max_repair_iterations,
            },
        )
    if req.domain == "electrical_sld":
        if req.spec is None:
            raise HTTPException(status_code=400, detail="electrical_sld requires 'spec'")
        return ("cad_generate_electrical_sld", {"spec": req.spec})
    if req.domain == "model_3d":
        if req.spec is None and not req.markdown_brief:
            raise HTTPException(status_code=400, detail="model_3d requires 'spec' or 'markdown_brief'")
        return (
            "cad_generate_3d",
            {
                "spec": req.spec,
                "markdown_brief": req.markdown_brief,
                "supplemental_brief": req.supplemental_brief,
                "confirmed_parameters": req.confirmed_parameters,
                "require_fit_ready": req.require_fit_ready,
                "with_2d_sheet": req.with_2d_sheet,
                "run_native_cad": req.run_native_cad,
                "driver_preference": req.driver_preference,
            },
        )
    if req.domain == "civil_bridge":
        return (
            "cad_generate_civil_bridge",
            {
                "drawing_type": req.drawing_type,
                "spec": req.spec or {},
            },
        )
    if req.domain != "pavement":
        # Never silently fall through to the pavement generator for other domains
        # (e.g. environmental_wwtp, which attaches extra audit reports below).
        raise HTTPException(
            status_code=400,
            detail=(
                f"不支持的出图领域 '{req.domain}'（该接口仅支持：{', '.join(sorted(_GENERATE_DOMAIN_TOOLS))}）。"
                f" Unsupported domain '{req.domain}' for this endpoint; supported: "
                f"{', '.join(sorted(_GENERATE_DOMAIN_TOOLS))}."
            ),
        )
    if req.spec is None:
        raise HTTPException(status_code=400, detail="pavement requires 'spec'")
    return ("cad_generate_pavement", {"spec": req.spec})


def _locate_task_2d_dxf(sandbox: MCPWorkspaceSandbox, task_id: str) -> Path:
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


def _find_task_2d_dxf(sandbox: MCPWorkspaceSandbox, task_id: str) -> Path:
    """Locate a task's primary 2D DXF and run it through the sandbox read checks.

    Applies the same symlink / sandbox-root / 32 MiB size / DXF-bomb pre-scan guards as any
    other readable file (raises MCPSandboxError, or its DXFBombError subclass).
    """

    return sandbox.resolve_readable_file(_locate_task_2d_dxf(sandbox, task_id))


_SETUP_DWG_TOOLS: frozenset[str] = frozenset({"cad_verify_roundtrip"})

_UPLOAD_CAPABLE_TOOLS: frozenset[str] = frozenset(
    {
        "cad_compile_spec",
        "cad_compile_3d_spec",
        "cad_project_external_3d",
        "cad_inventory_dxf",
        "cad_revise_dxf",
        "cad_revise_by_nl",
        "cad_apply_revision_ir",
        "cad_redline_closeout",
        "cad_reconstruct_tianzheng",
        "cad_learn_standard",
        "cad_manage_enterprise_pack",
    }
)

_EXPORT_DWG_CAPABLE_TOOLS: frozenset[str] = frozenset(
    {
        "cad_verify_roundtrip",
        "cad_revise_dxf",
        "cad_revise_by_nl",
        "cad_apply_revision_ir",
        "cad_redline_closeout",
        "cad_generate_mechanical_2d",
        "cad_generate_electrical_sld",
        "cad_generate_civil_bridge",
        "cad_generate_pavement",
        "cad_generate_hvac",
        "cad_reconstruct_tianzheng",
        "cad_generate_wwtp",
        "cad_project_3d_to_2d",
        "cad_project_external_3d",
    }
)

_SCENE_AND_DXF_READ_TOOLS: frozenset[str] = frozenset(
    {
        "cad_app_load_scene",
        "cad_open_viewer",
        "cad_inventory_dxf",
        "cad_preview_and_diff",
        "cad_vector_diff",
        "cad_score_drawing",
        "cad_run_acceptance",
        "cad_audit_legacy_drawing",
        "cad_revise_dxf",
        "cad_revise_by_nl",
        "cad_apply_revision_ir",
        "cad_grip_edit",
        "cad_redline_closeout",
        "cad_generate_mechanical_2d",
        "cad_generate_feature_graph",
        "cad_generate_electrical_sld",
        "cad_electrical_analysis",
        "cad_generate_civil_bridge",
        "cad_generate_pavement",
        "cad_generate_hvac",
        "cad_reconstruct_tianzheng",
        "cad_generate_wwtp",
        "cad_project_3d_to_2d",
        "cad_project_external_3d",
    }
)


def _enforce_direct_route_policy(
    sandbox: MCPWorkspaceSandbox,
    candidate_tools: frozenset[str],
    route_label: str,
    *,
    mutating: bool = False,
) -> None:
    """Enforce ``read_only``, ``domains``, and ``allowed_tools`` policies on direct HTTP routes."""
    sandbox.enforce_http_policy(mutating=mutating)
    if sandbox.domain_allowed_tools is not None and not (sandbox.domain_allowed_tools & candidate_tools):
        dom_list = ", ".join(sorted(sandbox.domains or ()))
        raise MCPSandboxError(
            f"Endpoint '{route_label}' is blocked by the active MCP domain isolation policy "
            f"(allowed domains: {dom_list})."
        )
    if sandbox.explicit_allowed_tools is not None and not (sandbox.explicit_allowed_tools & candidate_tools):
        raise MCPSandboxError(f"Endpoint '{route_label}' is blocked by the active MCP allowlist policy.")
    if sandbox.allowed_tools is not None and not (sandbox.allowed_tools & candidate_tools):
        raise MCPSandboxError(f"Endpoint '{route_label}' is blocked by the active MCP allowlist policy.")


def _post_commit_views(dxf_path: Path, sandbox: MCPWorkspaceSandbox | None = None) -> dict[str, Any]:
    """Build post-commit ``scene`` and ``inventory`` views without failing an already-committed edit."""

    views: dict[str, Any] = {}
    with readonly_dxf_parse_scope():
        try:
            if sandbox is not None:
                xref_roots = (sandbox.workspace_root, *sandbox.allowed_read_roots)
                views["scene"] = extract_dxf_vector_scene(
                    dxf_path,
                    allowed_xref_roots=xref_roots,
                    xref_validator=sandbox.resolve_readable_file,
                )
            else:
                views["scene"] = extract_dxf_vector_scene(dxf_path)
        except Exception as exc:
            views["scene"] = None
            views["scene_error"] = f"{type(exc).__name__}: {exc}"
        try:
            views["inventory"] = inventory_drawing(dxf_path)
        except Exception as exc:
            views["inventory"] = None
            views["inventory_error"] = f"{type(exc).__name__}: {exc}"
    return views


# --- Upload analysis: share the legacy audit between unified acceptance and the upload ----------
#
# Unified acceptance internally runs ``audit_legacy_dxf(dxf)`` and the upload then runs the same
# audit again for its ``legacy_audit`` field. Inside ``_shared_legacy_audit()`` (a ContextVar scope,
# so other requests/threads are unaffected) the second identical call reuses the first report,
# keyed by file identity (resolved path, size, mtime_ns, inode) plus the fully bound arguments.

_LEGACY_AUDIT_MEMO: ContextVar[dict[tuple[Any, ...], Any] | None] = ContextVar("cad_legacy_audit_memo", default=None)

_WIN_ABS_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s'\":;,)\]}]+")
_POSIX_ABS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:])/(?:(?:Users|home|root|var|private|tmp|etc|usr|opt|Volumes|mnt|srv|proc|sys|dev|Library|System|Applications)(?:/[^\s'\":;,)\]}]*)?|(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+)"
)


def _redact_host_paths(message: str, sandbox: MCPWorkspaceSandbox | None = None) -> str:
    """Scrub host filesystem paths from external 500 error strings while keeping exception summary readable."""
    sanitized = message
    if sandbox is not None:
        roots = sorted(
            {str(sandbox.workspace_root), *(str(r) for r in sandbox.allowed_read_roots)},
            key=len,
            reverse=True,
        )
        for root_str in roots:
            if root_str and root_str in sanitized:
                sanitized = sanitized.replace(root_str, "<redacted-path>")
    sanitized = _WIN_ABS_PATH_RE.sub("<redacted-path>", sanitized)
    sanitized = _POSIX_ABS_PATH_RE.sub("<redacted-path>", sanitized)
    return sanitized


@contextmanager
def _shared_legacy_audit() -> Iterator[None]:
    """Context-local memo scope for legacy DXF audit reuse without mutating global module attributes."""
    if _LEGACY_AUDIT_MEMO.get() is not None:
        yield
        return
    token = _LEGACY_AUDIT_MEMO.set({})
    try:
        yield
    finally:
        _LEGACY_AUDIT_MEMO.reset(token)


# --- Workspace retention -----------------------------------------------------------------------


def _resolve_retention_days(explicit: float | None = None) -> float:
    if explicit is not None:
        return max(0.0, float(explicit))
    raw = os.environ.get("CAD_WORKSPACE_RETENTION_DAYS", "").strip()
    if not raw:
        return _DEFAULT_RETENTION_DAYS
    try:
        val = float(raw)
    except ValueError:
        _log.warning("invalid CAD_WORKSPACE_RETENTION_DAYS=%r; using %s", raw, _DEFAULT_RETENTION_DAYS)
        return _DEFAULT_RETENTION_DAYS
    if not math.isfinite(val) or val < 0:
        _log.warning("invalid CAD_WORKSPACE_RETENTION_DAYS=%r; using %s", raw, _DEFAULT_RETENTION_DAYS)
        return _DEFAULT_RETENTION_DAYS
    return val


def _remove_entry_no_follow(entry: Path) -> None:
    """Delete a file, symlink (the link only) or real directory without following symlinks."""

    if entry.is_symlink() or not entry.is_dir():
        entry.unlink()
    else:
        shutil.rmtree(entry)  # never follows symlinks (raises on a symlinked root; links inside are unlinked)


def _newest_mtime_no_follow(entry: Path) -> float:
    st = entry.lstat()
    newest = st.st_mtime
    if not entry.is_symlink() and entry.is_dir():
        try:
            for child in entry.iterdir():
                try:
                    newest = max(newest, child.lstat().st_mtime)
                except OSError:
                    continue
        except OSError:
            pass
    return newest


def sweep_workspace_retention(
    sandbox: MCPWorkspaceSandbox,
    job_manager: AsyncCADJobManager | None,
    max_age_days: float,
    *,
    now: float | None = None,
) -> dict[str, int]:
    """Delete stale scratch data: ``uploads/*``, ``tasks/dwgexp-*`` and finished ``jobs/*.json``.

    Only these three locations are touched (normal task dirs are kept). Each location must
    resolve inside the workspace root; symlinked entries are removed as links and never
    followed. Errors are logged per entry and the sweep continues.
    """

    removed = {"uploads": 0, "dwg_exports": 0, "jobs": 0, "errors": 0}
    if max_age_days <= 0:
        return removed
    current = time.time() if now is None else now
    cutoff = current - max_age_days * 86400.0
    ws = sandbox.workspace_root

    def _safe_root(root: Path) -> Path | None:
        try:
            if root.is_symlink() or not root.is_dir():
                return None
            resolved = root.resolve()
        except OSError:
            return None
        return resolved if sandbox._is_within(resolved, ws) and resolved != ws else None

    def _sweep(root: Path | None, pattern: str, bucket: str) -> None:
        if root is None:
            return
        try:
            entries = [e for e in root.iterdir() if fnmatch.fnmatchcase(e.name, pattern)]
        except OSError as exc:
            removed["errors"] += 1
            _log.warning("retention sweep could not list %s: %s", root, exc)
            return
        for entry in entries:
            try:
                if _newest_mtime_no_follow(entry) >= cutoff:
                    continue
                _remove_entry_no_follow(entry)
                removed[bucket] += 1
            except Exception as exc:  # log-and-continue
                removed["errors"] += 1
                _log.warning("retention sweep could not remove %s: %s", entry, exc)

    _sweep(_safe_root(sandbox.uploads_root), "*", "uploads")
    _sweep(_safe_root(sandbox.tasks_root), "dwgexp-*", "dwg_exports")
    if job_manager is not None and _safe_root(job_manager.jobs_root) is not None:
        try:
            removed["jobs"] = job_manager.purge_finished_jobs(max_age_days * 86400.0, now=current)
        except Exception as exc:
            removed["errors"] += 1
            _log.warning("retention sweep could not purge finished jobs: %s", exc)
    return removed


def _start_retention_sweep(
    sandbox: MCPWorkspaceSandbox, job_manager: AsyncCADJobManager, max_age_days: float
) -> threading.Thread | None:
    if max_age_days <= 0 or sandbox.read_only:
        return None

    def _run() -> None:
        try:
            result = sweep_workspace_retention(sandbox, job_manager, max_age_days)
            if any(result.values()):
                _log.info("workspace retention sweep (%s days): %s", max_age_days, result)
        except Exception:
            _log.exception("workspace retention sweep failed")

    thread = threading.Thread(target=_run, name="cad-workspace-retention", daemon=True)
    thread.start()
    return thread


class _StreamSlot:
    """One SSE concurrency slot whose semaphore is NEVER released until the background worker thread exits.

    Both ``"worker"`` and ``"stream"`` must call ``done(...)`` before ``self._sem.release()`` fires.
    On client disconnect or generator GC, ``stream_closed()`` removes only ``"stream"``, leaving the
    slot held until ``_worker`` hits its ``finally: slot.done("worker")``. ``abort_unstarted()`` is
    reserved strictly for when ``threading.Thread.start()`` itself fails before ``_worker`` runs.
    """

    def __init__(self, sem: threading.BoundedSemaphore) -> None:
        self._sem = sem
        self._lock = threading.Lock()
        self._pending = {"worker", "stream"}
        self._released = False

    def done(self, part: str) -> None:
        release_now = False
        with self._lock:
            self._pending.discard(part)
            if not self._pending and not self._released:
                self._released = True
                release_now = True
        if release_now:
            self._sem.release()

    def stream_closed(self) -> None:
        """Mark HTTP SSE stream finished/disconnected without prematurely releasing active worker slot."""
        self.done("stream")

    def abort_unstarted(self) -> None:
        """Release slot ONLY when the worker thread failed to start and will never execute."""
        release_now = False
        with self._lock:
            self._pending.clear()
            if not self._released:
                self._released = True
                release_now = True
        if release_now:
            self._sem.release()


def create_mcp_http_app(
    workspace_root: Path | None = None,
    *,
    allowed_read_roots: Sequence[Path] | None = None,
    api_key: str | None = None,
    cors_origins: Sequence[str] | None = None,
    allowed_hosts: Sequence[str] | None = None,
    max_workers: int = 2,
    max_dxf_entities: int = 100_000,
    read_only: bool | None = None,
    allowed_tools: Sequence[str] | None = None,
    tool_discovery_mode: str | None = None,
    domains: Sequence[str] | None = None,
    retention_days: float | None = None,
) -> FastAPI:
    """Create FastAPI app serving `/studio`, `/mcp` JSON-RPC, `/api/v1/tasks/*`, and `/api/v1/jobs/*`.

    ``retention_days`` (default: env ``CAD_WORKSPACE_RETENTION_DAYS``, else 14; 0 disables)
    controls a non-blocking startup sweep of stale uploads, DWG-export scratch tasks and
    finished job records.
    """

    sandbox = MCPWorkspaceSandbox(
        workspace_root,
        allowed_read_roots=allowed_read_roots,
        max_dxf_entities=max_dxf_entities,
        read_only=read_only,
        allowed_tools=allowed_tools,
        tool_discovery_mode=tool_discovery_mode,
        domains=domains,
    )
    dispatcher = MCPDispatcher(sandbox, remember_negotiated_version=False)
    mcp_sessions_lock = threading.Lock()
    mcp_session_dispatchers: dict[str, MCPDispatcher] = {}
    job_manager = AsyncCADJobManager(sandbox, max_workers=max_workers)
    # Bounds concurrent /tasks/generate-stream and /mcp SSE streams like the async job pool.
    stream_slots = threading.BoundedSemaphore(job_manager.max_workers)
    mcp_sse_slots = threading.BoundedSemaphore(max(4, job_manager.max_workers * 4))

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        try:
            yield
        finally:
            job_manager.shutdown()

    fastapi_kwargs: dict[str, Any] = {
        "title": "CAD Operations Skill MCP & Web Auto-Drafting Gateway",
        "version": SERVER_INFO["version"],
        "lifespan": _lifespan,
    }
    if (
        "telemetry" in inspect.signature(FastAPI.__init__).parameters
        and os.environ.get("CAD_SKILL_FASTAPI_TELEMETRY", "").strip() != "1"
    ):
        fastapi_kwargs["telemetry"] = {"tracing": False, "metrics": False, "logs": False}
    app = FastAPI(**fastapi_kwargs)
    app.state.sandbox = sandbox
    app.state.dispatcher = dispatcher
    app.state.job_manager = job_manager
    app.state.generate_stream_slots = stream_slots
    app.state.stream_slots = stream_slots
    app.state.mcp_sse_slots = mcp_sse_slots
    app.state.retention_days = _resolve_retention_days(retention_days)
    app.state.retention_sweep_thread = _start_retention_sweep(sandbox, job_manager, app.state.retention_days)

    # _CompatGZipMiddleware excludes `text/event-stream` and emits `Vary: Accept-Encoding`
    # on both gzip and identity responses across all Starlette versions.
    # Installed BEFORE security & CORS so _SecurityAndApiKeyMiddleware and outermost CORSMiddleware
    # wrap outside GZip (ensuring 401/403/413 carry Access-Control-Allow-Origin and streaming body guard runs first).
    app.add_middleware(_CompatGZipMiddleware, minimum_size=1024)

    install_security_middlewares(
        app,
        api_key=api_key,
        cors_origins=cors_origins,
        allowed_hosts=allowed_hosts,
    )

    @app.exception_handler(RequestValidationError)
    async def _validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        message = _format_validation_errors(exc.errors())
        return JSONResponse(
            status_code=422,
            content={
                "status": "error",
                "error": message,
                "detail": message,
                # Numeric overflow in a rejected coordinate must not make the 422 response invalid JSON.
                "errors": jsonable_encoder(
                    exc.errors(), custom_encoder={float: lambda v: v if math.isfinite(v) else str(v)}
                ),
            },
        )

    @app.exception_handler(Exception)
    async def _unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        _log.exception("Unhandled error on %s", request.url.path)
        message = _redact_host_paths(f"{type(exc).__name__}: {exc}", sandbox)
        return JSONResponse(status_code=500, content={"status": "error", "error": message, "detail": message})

    @app.get("/", response_class=HTMLResponse)
    @app.get("/showcase", response_class=HTMLResponse)
    def web_showcase(lang: str | None = None) -> HTMLResponse:
        # Browser navigation cannot attach the API's Bearer header. Keep the
        # editor private on protected instances and link its public guide.
        html = render_showcase_html(initial_lang=lang or "zh", editor_available=not app.state.api_key_required)
        return HTMLResponse(content=html, headers=_HTML_SECURITY_HEADERS)

    from .sw_studio import register_solidworks
    from .studio_bridge import register_ai
    register_ai(app, sandbox)
    register_solidworks(app, sandbox, _HTML_SECURITY_HEADERS)

    @app.get("/studio", response_class=HTMLResponse)
    def web_studio(zone: str | None = None, tab: str | None = None) -> HTMLResponse:
        html = render_studio_html(initial_zone=zone, initial_tab=tab)
        if app.state.api_key_required:
            html = html.replace('href="/solidworks"', 'href="/references/solidworks-mcp.md"').replace(
                "SOLIDWORKS 工作树 ↗", "SOLIDWORKS 工作树说明 ↗"
            )
        headers = {
            **_HTML_SECURITY_HEADERS,
            "Content-Security-Policy": build_studio_csp_header(html),
        }
        return HTMLResponse(content=html, headers=headers)

    @app.get("/studio-assets/{asset_name}")
    def serve_studio_modular_asset(asset_name: str) -> FileResponse:
        try:
            validate_safe_rel_segments(asset_name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid studio asset filename") from exc
        if "/" in asset_name or "\\" in asset_name:
            raise HTTPException(status_code=400, detail="invalid studio asset filename")
        target = resolve_public_asset_file(f"studio/{asset_name}")
        if target is None or target.suffix.lower() not in {".css", ".js"}:
            raise HTTPException(status_code=404, detail=f"studio asset not found: {asset_name}")
        media = "text/css; charset=utf-8" if target.suffix.lower() == ".css" else "application/javascript; charset=utf-8"
        return FileResponse(path=target, media_type=media)

    @app.get("/assets/{asset_rel_path:path}")
    def serve_repo_asset(asset_rel_path: str) -> FileResponse:
        try:
            validate_safe_rel_segments(asset_rel_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid asset path") from exc
        target = resolve_public_asset_file(asset_rel_path)
        if target is None:
            raise HTTPException(status_code=404, detail=f"asset not found: {asset_rel_path}")
        media_type = _MEDIA_TYPES.get(target.suffix.lower(), "application/octet-stream")
        return FileResponse(path=target, media_type=media_type)

    def _serve_public_doc(prefix: str, rel_path: str) -> FileResponse:
        try:
            validate_safe_rel_segments(rel_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid document path") from exc
        target = resolve_public_doc_or_example_file(prefix, rel_path)
        if target is None:
            raise HTTPException(status_code=404, detail=f"{prefix} file not found: {rel_path}")
        media_type = _MEDIA_TYPES.get(target.suffix.lower(), "text/plain; charset=utf-8")
        return FileResponse(path=target, media_type=media_type)

    @app.get("/references/{rel_path:path}")
    def serve_reference_doc(rel_path: str) -> FileResponse:
        return _serve_public_doc("references", rel_path)

    @app.get("/companion-skills/{rel_path:path}")
    def serve_companion_skill_doc(rel_path: str) -> FileResponse:
        return _serve_public_doc("companion-skills", rel_path)

    @app.get("/examples/{rel_path:path}")
    def serve_example_file(rel_path: str) -> FileResponse:
        return _serve_public_doc("examples", rel_path)

    @app.get("/api/v1/health")
    def health(request: Request) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": "ok",
            "server": SERVER_INFO,
            "supported_mcp_versions": list(SUPPORTED_PROTOCOL_VERSIONS),
            "tool_count": len(list_mcp_tools()),
            "exposed_tool_count": len(list_mcp_tools(sandbox=sandbox)),
            "read_only": sandbox.read_only,
            "tool_discovery_mode": sandbox.tool_discovery_mode,
            "auth_required": bool(app.state.api_key_required),
            "studio_url": "/studio",
        }
        # Health is auth-exempt: only reveal the server filesystem path to authorized callers
        # (always true when no API key is configured).
        if app.state.is_request_authorized(request):
            payload["workspace_root"] = str(sandbox.workspace_root)
        return payload

    @app.get("/api/v1/drivers")
    def get_drivers() -> dict[str, Any]:
        return probe_all_cad_drivers()

    @app.get("/api/v1/drivers/dwg-status")
    def get_dwg_converter_status() -> dict[str, Any]:
        from cad_skill_core.cad_drivers.native_ops import probe_dwg_converter_status

        status = probe_dwg_converter_status(libredwg_only=True)
        try:
            _enforce_direct_route_policy(sandbox, _SETUP_DWG_TOOLS, "/api/v1/drivers/setup-dwg", mutating=True)
        except MCPSandboxError:
            return _dwg_public_status(status)
        return _dwg_public_status(status, allow_setup=True)

    @app.post("/api/v1/drivers/setup-dwg")
    def setup_dwg_converter_endpoint(request: Request) -> JSONResponse:
        try:
            _enforce_direct_route_policy(sandbox, _SETUP_DWG_TOOLS, "/api/v1/drivers/setup-dwg", mutating=True)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=403, detail=f"当前服务安全策略禁止下载安装外部工具 ({exc})") from exc
        if not app.state.api_key_required:
            media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
            is_json_ct = media_type == "application/json" or (
                media_type.startswith("application/") and media_type.endswith("+json")
            )
            has_browser_origin = any(
                h in request.headers for h in ("origin", "referer", "sec-fetch-site")
            )
            try:
                content_len = int(request.headers.get("content-length") or 0)
            except ValueError:
                content_len = 1
            if not is_json_ct and (media_type != "" or has_browser_origin or content_len > 0):
                raise HTTPException(
                    status_code=415,
                    detail="Unsupported Media Type: Content-Type must be application/json",
                )
        from cad_skill_core.cad_drivers.native_ops import setup_libredwg_converter

        try:
            res = setup_libredwg_converter()
        except Exception as exc:
            return JSONResponse(status_code=502, content={"status": "error", "detail": _dwg_setup_error(exc)})
        code = 200 if res.get("ready") is True else 422
        return JSONResponse(status_code=code, content=_dwg_public_status(res, allow_setup=True))

    @app.get("/api/v1/standards")
    def get_standards() -> dict[str, Any]:
        return {"standards": list_builtin_standards()}

    def _validate_upload_name(filename: str) -> tuple[str, str]:
        try:
            _enforce_direct_route_policy(sandbox, _UPLOAD_CAPABLE_TOOLS, "/api/v1/uploads", mutating=True)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=403, detail=f"当前服务安全策略禁止上传文件 ({exc})") from exc
        clean_name = re.sub(r'[<>:"/\\|?*]', "_", filename.strip())
        if not _SAFE_FILENAME_RE.fullmatch(clean_name):
            raise HTTPException(status_code=400, detail=f"invalid upload filename: {filename!r}")
        ext = Path(clean_name).suffix.lower()
        if ext not in _ALLOWED_UPLOAD_EXTS:
            raise HTTPException(
                status_code=400,
                detail=f"unsupported file extension {ext!r}; allowed: {sorted(_ALLOWED_UPLOAD_EXTS)}",
            )
        return clean_name, ext

    def _new_upload_dest(clean_name: str) -> Path:
        sandbox.uploads_root.mkdir(parents=True, exist_ok=True)
        dest = (sandbox.uploads_root / f"{uuid.uuid4().hex[:8]}-{clean_name}").resolve()
        sandbox._assert_within(dest, sandbox.uploads_root)
        return dest

    def _process_upload_or_cleanup(
        dest: Path, clean_name: str, ext: str, size: int, sha256_hex: str
    ) -> JSONResponse:
        created_paths: list[Path] = [dest]
        try:
            return _process_uploaded_file(dest, clean_name, ext, size, created_paths, sha256_hex=sha256_hex)
        except BaseException:
            for leftover in created_paths:
                try:
                    leftover.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

    @app.post("/api/v1/uploads")
    def upload_file(req: WebUploadRequest) -> JSONResponse:
        clean_name, ext = _validate_upload_name(req.filename)
        b64_text = req.content_base64
        if len(b64_text) > _MAX_UPLOAD_B64_CHARS:
            raise HTTPException(status_code=413, detail="upload exceeds 32 MiB limit")
        if re.search(r"\s", b64_text):
            b64_text = re.sub(r"\s+", "", b64_text)
        try:
            raw_bytes = base64.b64decode(b64_text, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"invalid base64 payload: {exc}") from exc
        if len(raw_bytes) > _MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="upload exceeds 32 MiB limit")

        dest = _new_upload_dest(clean_name)
        dest.write_bytes(raw_bytes)
        return _process_upload_or_cleanup(
            dest, clean_name, ext, len(raw_bytes), hashlib.sha256(raw_bytes).hexdigest()
        )

    @app.post("/api/v1/uploads/raw")
    async def upload_file_raw(request: Request, filename: str) -> JSONResponse:
        """Upload a file as the raw request body (``Content-Type: application/octet-stream``).

        Same validation, size cap (32 MiB, 413 as soon as exceeded) and JSON response as
        ``POST /api/v1/uploads`` without the base64/JSON overhead. The strict content type
        forces a CORS preflight, so cross-site "simple" form posts cannot upload.
        """

        clean_name, ext = _validate_upload_name(filename)
        media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if media_type != _RAW_UPLOAD_MEDIA_TYPE:
            raise HTTPException(
                status_code=415,
                detail=f"Unsupported Media Type: Content-Type must be {_RAW_UPLOAD_MEDIA_TYPE}",
            )
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                declared_len = int(declared)
            except ValueError:
                raise HTTPException(status_code=400, detail="invalid Content-Length header") from None
            if declared_len > _MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="upload exceeds 32 MiB limit")

        dest = _new_upload_dest(clean_name)
        digest = hashlib.sha256()
        size = 0
        too_large = False
        try:
            with dest.open("xb") as fh:
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > _MAX_UPLOAD_BYTES:
                        too_large = True
                        break
                    digest.update(chunk)
                    fh.write(chunk)
        except BaseException:
            dest.unlink(missing_ok=True)
            raise
        if too_large:
            dest.unlink(missing_ok=True)
            raise HTTPException(status_code=413, detail="upload exceeds 32 MiB limit")
        # Analysis is synchronous and CPU-bound: keep it off the event loop.
        return await run_in_threadpool(_process_upload_or_cleanup, dest, clean_name, ext, size, digest.hexdigest())

    def _process_uploaded_file(
        dest: Path,
        clean_name: str,
        ext: str,
        size: int,
        created_paths: list[Path],
        *,
        sha256_hex: str | None = None,
    ) -> JSONResponse:
        # One analysis scope: the DXF bomb pre-scan and read-only ezdxf parse run once per unchanged file,
        # and the legacy audit computed inside unified acceptance is reused for the `legacy_audit` field.
        with sandbox.reuse_dxf_safety_scans(), readonly_dxf_parse_scope(), _shared_legacy_audit():
            return _process_uploaded_file_inner(dest, clean_name, ext, size, created_paths, sha256_hex)

    def _process_uploaded_file_inner(
        dest: Path, clean_name: str, ext: str, size: int, created_paths: list[Path], sha256_hex: str | None
    ) -> JSONResponse:
        try:
            validated_path = sandbox.resolve_readable_file(dest)
        except MCPSandboxError as exc:
            dest.unlink(missing_ok=True)
            st_code = _sandbox_http_status(exc, missing_status=422)
            return JSONResponse(
                status_code=st_code,
                content=_enrich_error_payload(
                    {"status": "error", "error": str(exc), "error_type": type(exc).__name__},
                    st_code,
                ),
            )

        payload: dict[str, Any] = {
            "status": "uploaded",
            "filename": clean_name,
            "uploaded_path": str(validated_path),
            "size": size,
        }
        cad_dxf_path: Path | None = None
        scene_sha: str | None = None
        if ext == ".dwg":
            from cad_skill_core.cad_drivers.native_ops import convert_dwg_to_dxf_verified

            ascii_stem = f"dwg_{uuid.uuid4().hex[:8]}"
            conv_work = sandbox.uploads_root / f".work_{ascii_stem}"
            try:
                conv = convert_dwg_to_dxf_verified(
                    validated_path,
                    sandbox.uploads_root,
                    output_stem=ascii_stem,
                    work_dir=conv_work,
                    allow_dxf_passthrough=True,
                )
            except ValueError as exc:
                dest.unlink(missing_ok=True)
                raise HTTPException(status_code=400, detail="请提供有效的 AC10xx DWG 文件或原始 DXF。") from exc
            except (OSError, RuntimeError):
                dest.unlink(missing_ok=True)
                return _dwg_conversion_error({"status": "failed", "error_code": "conversion-failed"})
            finally:
                shutil.rmtree(conv_work, ignore_errors=True)

            if conv.get("status") != "succeeded":
                dest.unlink(missing_ok=True)
                return _dwg_conversion_error(conv)
            raw_conv_dxf = sandbox.uploads_root / f"{ascii_stem}.dxf"
            if not _dwg_job_artifact(conv, raw_conv_dxf):
                dest.unlink(missing_ok=True)
                return _dwg_conversion_error({**conv, "status": "failed", "error_code": "output-invalid"})
            friendly_dxf = (sandbox.uploads_root / f"{dest.stem}.converted.dxf").resolve()
            created_paths.extend([raw_conv_dxf, friendly_dxf])
            sandbox._assert_within(friendly_dxf, sandbox.uploads_root)
            os.replace(raw_conv_dxf, friendly_dxf)
            try:
                cad_dxf_path = sandbox.resolve_readable_file(friendly_dxf)
            except MCPSandboxError as exc:
                dest.unlink(missing_ok=True)
                friendly_dxf.unlink(missing_ok=True)
                st_code = _sandbox_http_status(exc, missing_status=422)
                return JSONResponse(
                    status_code=st_code,
                    content=_enrich_error_payload(
                        {"status": "error", "error": str(exc), "error_type": type(exc).__name__},
                        st_code,
                    ),
                )
            payload["original_dwg_path"] = str(validated_path)
            payload["uploaded_path"] = str(cad_dxf_path)
            payload["source_format"] = "dwg"
            payload.update(_dwg_public_result(conv))
        elif ext == ".dxf":
            cad_dxf_path = validated_path
            payload["source_format"] = "dxf"
            # validated_path is the file we just wrote from these exact bytes.
            scene_sha = sha256_hex
        elif ext in _3D_UPLOAD_EXTS:
            payload["source_format"] = ext.lstrip(".")
            payload["is_3d_model"] = True
        elif ext == ".zip":
            payload["source_format"] = "zip"
            payload["is_cad_pack"] = True
            try:
                from cad_skill_core.standards.enterprise_pack import load_enterprise_pack

                man, std = load_enterprise_pack(validated_path)
                payload["cad_pack_manifest"] = man.model_dump()
                payload["cad_pack_standard"] = std.name
            except Exception:
                payload["is_cad_pack"] = clean_name.lower().endswith(".cad-pack.zip")
        elif ext == ".ctb":
            payload["source_format"] = "ctb"
            payload["is_ctb_style"] = True

        if cad_dxf_path is not None:
            # Uploaded files have no controlled generation receipt in this task.
            payload.update(origin="external", artifact_role="working_copy", delivery_allowed=False)
            inv_res = call_mcp_tool(sandbox, "cad_inventory_dxf", {"dxf_path": str(cad_dxf_path)})
            if not inv_res["isError"]:
                payload["inventory"] = inv_res["structuredContent"]
            score_res = call_mcp_tool(
                sandbox,
                "cad_score_drawing",
                {
                    "dxf_path": str(cad_dxf_path),
                    "include_unified_acceptance": True,
                    "acceptance_tier": "light",
                    "supersede_stale_acceptance": True,
                },
            )
            if "unified_acceptance" in score_res.get("structuredContent", {}):
                sc = score_res["structuredContent"]
                payload["rubric_score"] = sc
                payload["unified_acceptance"] = sc.get("unified_acceptance")
            shared_leg_memo = _SHARED_LEGACY_AUDIT_CACHE.get()
            leg_cache_key: DXFContentKey | None = None
            if shared_leg_memo is not None:
                try:
                    _, leg_cache_key = dxf_file_content_key(cad_dxf_path)
                except OSError:
                    leg_cache_key = None
            cached_leg = (
                shared_leg_memo.get(leg_cache_key)
                if (shared_leg_memo is not None and leg_cache_key is not None)
                else None
            )
            if cached_leg is not None and hasattr(cached_leg, "to_dict"):
                try:
                    sandbox.enforce_http_policy("cad_audit_legacy_drawing", mutating=False)
                    payload["legacy_audit"] = cached_leg.to_dict()
                except MCPSandboxError:
                    pass
            else:
                leg_res = call_mcp_tool(sandbox, "cad_audit_legacy_drawing", {"dxf_path": str(cad_dxf_path)})
                if not leg_res["isError"]:
                    payload["legacy_audit"] = leg_res["structuredContent"]
            try:
                xref_roots = (sandbox.workspace_root, *sandbox.allowed_read_roots)
                payload["scene"] = extract_dxf_vector_scene(
                    cad_dxf_path,
                    sha256=scene_sha,
                    allowed_xref_roots=xref_roots,
                    xref_validator=sandbox.resolve_readable_file,
                )
            except Exception:
                pass
        return JSONResponse(status_code=200, content=payload)

    @app.post("/api/v1/tasks/export-dwg")
    def export_dwg_endpoint(req: WebExportDwgRequest) -> JSONResponse:
        try:
            _enforce_direct_route_policy(sandbox, _EXPORT_DWG_CAPABLE_TOOLS, "/api/v1/tasks/export-dwg", mutating=True)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        from cad_skill_core.cad_drivers.native_ops import convert_dxf_to_dwg_verified
        from cad_skill_core.inspection.gear_review import needs_gear_review
        from cad_skill_core.revision.common import sha256_file

        try:
            if req.task_id:
                src_dxf = sandbox.resolve_task_artifact(req.task_id, req.artifact_name)
            elif req.dxf_path:
                src_dxf = sandbox.resolve_readable_file(req.dxf_path)
            else:
                raise HTTPException(status_code=400, detail="请提供 dxf_path 或 task_id")
        except MCPSandboxError as exc:
            raise HTTPException(status_code=_sandbox_http_status(exc, missing_status=404), detail=str(exc)) from exc

        exp_task_id, exp_dir = sandbox.allocate_task_dir("dwgexp")
        out_dir = exp_dir / "output"
        out_dir.mkdir(parents=True, exist_ok=True)
        # Verify and convert the same bytes even if an in-place rollback happens during export.
        try:
            with tempfile.TemporaryDirectory(prefix="d-", dir=exp_dir) as temp:
                source_copy = Path(temp) / "source.dxf"
                shutil.copyfile(src_dxf, source_copy)
                source_sha = sha256_file(source_copy)
                if req.expected_sha256 and source_sha != req.expected_sha256.lower():
                    raise HTTPException(status_code=409, detail="图纸已更新，请刷新当前版本后重新导出。")
                # The stable snapshot is called source.dxf. Preserve the intent
                # of a named gear drawing without using user input as its path.
                count = req.expected_gear_sections
                if count is None and (needs_gear_review(src_dxf.stem) or needs_gear_review(req.output_filename or "")):
                    count = 1
                conv = convert_dxf_to_dwg_verified(
                    source_copy, out_dir, output_stem="exported_cad", work_dir=Path(temp),
                    preserve_default_color=True,
                    **({"expected_gear_sections": count} if count else {}),
                )
        except HTTPException:
            shutil.rmtree(exp_dir, ignore_errors=True)
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            shutil.rmtree(exp_dir, ignore_errors=True)
            raise HTTPException(status_code=422, detail="无法读取或转换 DXF，请核对源文件。") from exc
        produced_dwg = out_dir / "exported_cad.dwg"
        if conv.get("status") == "succeeded":
            if conv.get("roundtrip_verified") is not True:
                conv = {**conv, "status": "failed", "error_code": "verification-failed"}
            elif not _dwg_job_artifact(conv, produced_dwg):
                conv = {**conv, "status": "failed", "error_code": "output-invalid"}
        if conv.get("status") != "succeeded":
            shutil.rmtree(exp_dir, ignore_errors=True)
            return _dwg_conversion_error(conv)

        raw_desired = (req.output_filename or src_dxf.stem).strip()
        if raw_desired.lower().endswith(".converted"):
            raw_desired = raw_desired[: -len(".converted")]
        if raw_desired.lower().endswith((".dwg", ".dxf")):
            raw_desired = Path(raw_desired).stem
        clean_dwg_name = re.sub(r'[<>:"/\\|?*]', "_", f"{raw_desired or 'revised'}.dwg")
        if not _SAFE_FILENAME_RE.fullmatch(clean_dwg_name):
            clean_dwg_name = "revised.dwg"
        final_dwg = (out_dir / clean_dwg_name).resolve()
        sandbox._assert_within(final_dwg, out_dir)
        if produced_dwg != final_dwg:
            os.replace(produced_dwg, final_dwg)

        meta = {
            "status": "exported",
            "task_id": exp_task_id,
            "domain": "dwg_export",
            "artifact_role": "working_copy",
            "delivery_allowed": False,
            "source_sha256": source_sha,
            "checked_native_dimensions": (conv["checked_native_dimensions"]
                                          if type(conv.get("checked_native_dimensions")) is int else None),
            **_dwg_public_result(conv),
            **({"gear_contours": conv["gear_contours"]} if conv.get("gear_contours") else {}),
            "artifacts": [
                {
                    "name": final_dwg.name,
                    "path": str(final_dwg),
                    "artifact_role": "working_copy",
                    "size": final_dwg.stat().st_size,
                    "sha256": sha256_file(final_dwg),
                }
            ],
        }
        sandbox.write_task_metadata(exp_task_id, meta)
        return JSONResponse(status_code=200, content=_attach_download_urls(meta))

    @app.post("/api/v1/tasks/export-dxf")
    def export_dxf_endpoint(req: WebExportDwgRequest) -> Response:
        try:
            _enforce_direct_route_policy(sandbox, _SCENE_AND_DXF_READ_TOOLS, "/api/v1/tasks/export-dxf", mutating=False)
            if req.task_id:
                src_dxf = sandbox.resolve_task_artifact(req.task_id, req.artifact_name)
            elif req.dxf_path:
                src_dxf = sandbox.resolve_readable_file(req.dxf_path)
            else:
                return JSONResponse(
                    status_code=400,
                    content=_enrich_error_payload({"status": "error", "error": "请提供 dxf_path 或 task_id"}, 400),
                )
        except MCPSandboxError as exc:
            st_code = _sandbox_http_status(exc, missing_status=404)
            return JSONResponse(
                status_code=st_code,
                content=_enrich_error_payload(
                    {"status": "error", "error": str(exc), "error_type": type(exc).__name__},
                    st_code,
                ),
            )

        if src_dxf.suffix.lower() != ".dxf":
            return JSONResponse(
                status_code=403,
                content=_enrich_error_payload(
                    {
                        "status": "error",
                        "error": f"Only .dxf files may be exported via /api/v1/tasks/export-dxf (got {src_dxf.suffix or 'none'})",
                        "error_code": "NON_DXF_EXPORT_FORBIDDEN",
                        "hint_zh": "该接口仅允许导出 .dxf 图纸文件，禁止读取非 DXF 工作区配置或元数据。",
                    },
                    403,
                ),
            )

        try:
            raw_bytes = src_dxf.read_bytes()
        except OSError as exc:
            raise HTTPException(status_code=422, detail=f"无法读取 DXF：{exc}") from exc

        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if req.expected_sha256 and actual_sha != req.expected_sha256.lower():
            raise HTTPException(status_code=409, detail="图纸已更新，请刷新当前版本后重新下载。")

        raw_desired = (req.output_filename or src_dxf.stem).strip()
        if raw_desired.lower().endswith(".converted"):
            raw_desired = raw_desired[: -len(".converted")]
        if raw_desired.lower().endswith((".dwg", ".dxf")):
            raw_desired = Path(raw_desired).stem
        clean_dxf_name = re.sub(r'[<>:"/\\|?*]', "_", f"{raw_desired or 'drawing'}.dxf")
        if not _SAFE_FILENAME_RE.fullmatch(clean_dxf_name):
            clean_dxf_name = "drawing.dxf"
        return Response(
            content=raw_bytes,
            media_type=_MEDIA_TYPES.get(".dxf", "application/dxf"),
            headers={
                "Content-Disposition": f'attachment; filename="{quote(clean_dxf_name)}"',
                "X-CAD-SHA256": actual_sha,
                "X-CAD-Artifact-Role": "working_copy",
                "X-CAD-Delivery-Allowed": "false",
            },
        )

    _safe_dxf_sha_lock = threading.Lock()
    _safe_dxf_shas: list[str] = []

    def _resolve_readable_dxf_with_sha(supplied_path: str | Path) -> tuple[Path, str | None]:
        """Validate path containment + symlinks on every call, skipping redundant DXF-bomb scan when SHA-256 already verified."""
        from cad_skill_core.revision.common import sha256_file

        path, st = sandbox._resolve_file_stat(supplied_path)
        if path.suffix.casefold() != ".dxf":
            return path, None
        digest = sha256_file(path)
        with _safe_dxf_sha_lock:
            if digest in _safe_dxf_shas:
                return path, digest
        sandbox._check_dxf_safety(path, st)
        if sha256_file(path) != digest:
            raise MCPSandboxError(f"DXF changed during validation: {path.name}")
        with _safe_dxf_sha_lock:
            if digest not in _safe_dxf_shas:
                _safe_dxf_shas.append(digest)
                if len(_safe_dxf_shas) > 256:
                    _safe_dxf_shas.pop(0)
        return path, digest

    def _fast_xref_validator(xr_p: Path) -> Path:
        # Authorize on each request. The scene reader scans the same bytes it
        # hashes and parses, including any lower workspace entity limit.
        verified, _ = sandbox._resolve_file_stat(xr_p)
        if verified != xr_p:
            raise MCPSandboxError(f"XREF target changed during validation: {xr_p.name}")
        return verified

    @app.get("/api/v1/tasks/{task_id}/cad-scene")
    async def get_task_cad_scene(
        task_id: str,
        layout_name: str | None = None,
        encoding: Literal["object", "columnar"] = "object",
    ) -> Response:
        from cad_skill_core.rendering.vector_scene import try_get_cached_dxf_vector_scene_json

        try:
            _enforce_direct_route_policy(
                sandbox, _SCENE_AND_DXF_READ_TOOLS, "/api/v1/tasks/{task_id}/cad-scene", mutating=False
            )
            located = _locate_task_2d_dxf(sandbox, task_id)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=_sandbox_http_status(exc, missing_status=404), detail=str(exc)) from exc
        try:
            # Same size / symlink / DXF-bomb guards as every other readable file.
            dxf_path, dxf_sha = _resolve_readable_dxf_with_sha(located)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=_sandbox_http_status(exc, missing_status=422), detail=str(exc)) from exc
        xref_roots = (sandbox.workspace_root, *sandbox.allowed_read_roots)
        try:
            raw_cached = try_get_cached_dxf_vector_scene_json(
                dxf_path,
                _verified_sha256=dxf_sha,
                layout_name=layout_name,
                allowed_xref_roots=xref_roots,
                xref_validator=_fast_xref_validator,
                max_xref_entities=sandbox.max_dxf_entities,
                encoding=encoding,
            )
            if raw_cached is not None:
                return Response(content=raw_cached, media_type="application/json")
            scene_dict = await run_in_threadpool(
                functools.partial(
                    extract_dxf_vector_scene,
                    dxf_path,
                    _verified_sha256=dxf_sha,
                    layout_name=layout_name,
                    allowed_xref_roots=xref_roots,
                    xref_validator=_fast_xref_validator,
                    max_xref_entities=sandbox.max_dxf_entities,
                    encoding=encoding,
                )
            )
            return Response(
                content=json.dumps(scene_dict, separators=(",", ":"), ensure_ascii=False),
                media_type="application/json",
            )
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/v1/cad-scene")
    async def post_cad_scene(req: WebCadSceneRequest) -> Response:
        from cad_skill_core.rendering.vector_scene import try_get_cached_dxf_vector_scene_json

        try:
            _enforce_direct_route_policy(sandbox, _SCENE_AND_DXF_READ_TOOLS, "/api/v1/cad-scene", mutating=False)
            if req.task_id:
                located = sandbox.resolve_task_artifact(req.task_id, req.artifact_name)
                dxf_path, dxf_sha = _resolve_readable_dxf_with_sha(located)
            elif req.dxf_path:
                dxf_path, dxf_sha = _resolve_readable_dxf_with_sha(req.dxf_path)
            else:
                raise HTTPException(status_code=400, detail="provide dxf_path or task_id")
        except DXFBombError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except MCPSandboxError as exc:
            raise HTTPException(status_code=_sandbox_http_status(exc, missing_status=404), detail=str(exc)) from exc
        xref_roots = (sandbox.workspace_root, *sandbox.allowed_read_roots)
        try:
            if not req.include_process:
                raw_cached = try_get_cached_dxf_vector_scene_json(
                    dxf_path,
                    _verified_sha256=dxf_sha,
                    layout_name=req.layout_name,
                    allowed_xref_roots=xref_roots,
                    xref_validator=_fast_xref_validator,
                    max_xref_entities=sandbox.max_dxf_entities,
                    encoding=req.encoding,
                )
                if raw_cached is not None:
                    return Response(content=raw_cached, media_type="application/json")
            scene_dict = await run_in_threadpool(
                functools.partial(
                    extract_dxf_vector_scene,
                    dxf_path,
                    _verified_sha256=dxf_sha,
                    layout_name=req.layout_name,
                    allowed_xref_roots=xref_roots,
                    xref_validator=_fast_xref_validator,
                    max_xref_entities=sandbox.max_dxf_entities,
                    encoding=req.encoding,
                )
            )
            if req.include_process:
                proc_payload = load_drawing_process(
                    sandbox, task_id=req.task_id, dxf_path=str(dxf_path), include_checks=True
                )
                scene_dict = {**scene_dict, "process": proc_payload}
            return Response(
                content=json.dumps(scene_dict, separators=(",", ":"), ensure_ascii=False),
                media_type="application/json",
            )
        except MCPSandboxError as exc:
            raise HTTPException(status_code=_sandbox_http_status(exc, missing_status=422), detail=str(exc)) from exc
        except (ezdxf.DXFError, OSError, ValueError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/v1/tasks/grip-edit")
    def post_grip_edit(req: WebGripEditRequest) -> JSONResponse:
        try:
            sandbox.enforce_http_policy("cad_grip_edit", mutating=True)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        from cad_skill_core.revision.common import RevisionError, sha256_file
        from cad_skill_core.revision.grip_edit import apply_annotation_grip_drag

        try:
            if req.dxf_path:
                src_dxf = sandbox.resolve_readable_file(req.dxf_path)
            elif req.task_id:
                src_dxf = sandbox.resolve_task_artifact(req.task_id, req.artifact_name)
            else:
                raise HTTPException(status_code=400, detail="provide dxf_path or task_id")
        except DXFBombError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except MCPSandboxError as exc:
            raise HTTPException(status_code=_sandbox_http_status(exc, missing_status=404), detail=str(exc)) from exc

        task_id, task_dir = sandbox.allocate_task_dir("grip")
        out_dxf = task_dir / "output" / "revised.dxf"
        try:
            xref_roots = (sandbox.workspace_root, *sandbox.allowed_read_roots)
            before_scene = extract_dxf_vector_scene(
                src_dxf,
                allowed_xref_roots=xref_roots,
                xref_validator=sandbox.resolve_readable_file,
            )
            res = apply_annotation_grip_drag(
                src_dxf,
                out_dxf,
                handle=req.handle,
                target_xy=req.target_xy,
                expected_sha256=req.expected_sha256,
            )
            with readonly_dxf_parse_scope():
                inv_res = call_mcp_tool(sandbox, "cad_inventory_dxf", {"dxf_path": str(out_dxf)})
                scene = extract_dxf_vector_scene(
                    out_dxf,
                    allowed_xref_roots=xref_roots,
                    xref_validator=sandbox.resolve_readable_file,
                )
            scene_patch = compute_vector_scene_patch(before_scene, scene)
        except (RevisionError, MCPSandboxError, ezdxf.DXFError, OSError, ValueError, UnicodeDecodeError) as exc:
            shutil.rmtree(task_dir, ignore_errors=True)
            return JSONResponse(status_code=422, content={"status": "rejected", "detail": str(exc)})
        except Exception:
            shutil.rmtree(task_dir, ignore_errors=True)
            raise

        payload = _attach_download_urls(
            {
                **res,
                "task_id": task_id,
                "scene": scene,
                "scene_patch": scene_patch,
                "inventory": inv_res["structuredContent"] if not inv_res["isError"] else None,
                "artifacts": [
                    {
                        "name": out_dxf.name,
                        "path": str(out_dxf),
                        "size": out_dxf.stat().st_size,
                        "sha256": sha256_file(out_dxf),
                    }
                ],
            }
        )
        sandbox.write_task_metadata(task_id, payload)
        return JSONResponse(status_code=200, content=payload)

    @app.post("/api/v1/tasks/project-3d")
    def post_project_3d(req: WebProject3DRequest) -> JSONResponse:
        target_model_raw = str(req.model_path or req.input_3d_path or "")
        if req.action in {"read_xcaf_bom", "inspect_catpart", "project_analytic_hlr", "convert_step", "review_solid_and_fills"}:
            try:
                sandbox.enforce_http_policy(
                    "cad_project_external_3d",
                    mutating=(req.action not in {"read_xcaf_bom", "inspect_catpart"}),
                )
            except MCPSandboxError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            # Preserve the distinction between an explicit boolean operation
            # or sheet size and the defaults of the shared request model.
            mcp_proj_args = req.model_dump(exclude={"input_3d_path"}, exclude_unset=True)
            mcp_proj_args["model_path"] = target_model_raw
            res_3d = call_mcp_tool(
                sandbox,
                "cad_project_external_3d",
                mcp_proj_args,
            )
            structured_3d = _attach_download_urls(res_3d["structuredContent"])
            if res_3d["isError"]:
                code_3d = _mcp_error_http_status(structured_3d, default_error_status=422)
                return JSONResponse(status_code=code_3d, content=structured_3d)
            return JSONResponse(status_code=200, content=structured_3d)

        try:
            sandbox.enforce_http_policy("cad_project_external_3d", mutating=True)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        from cad_skill_core.modeling3d.hlr_projector import project_external_3d_file_to_2d

        try:
            src_3d = sandbox.resolve_readable_file(target_model_raw)
            source_options = {}
            if req.review_shaft_diameter:
                source_options["review_shaft_diameter"] = True
            if req.companion_step_path is not None:
                source_options["companion_step_path"] = sandbox.resolve_readable_file(req.companion_step_path)
            if req.reference_step_path is not None:
                source_options["reference_step_path"] = sandbox.resolve_readable_file(req.reference_step_path)
            tool_3d = sandbox.resolve_readable_file(req.tool_step_path) if req.tool_step_path else None
        except MCPSandboxError as exc:
            raise HTTPException(status_code=_sandbox_http_status(exc, missing_status=404), detail=str(exc)) from exc

        task_id, task_dir = sandbox.allocate_task_dir("hlr3d")
        out_dir = task_dir / "output"
        bool_info: dict[str, Any] | None = None
        active_src_3d = src_3d
        try:
            if tool_3d is not None:
                from cad_skill_core.modeling3d.step_brep import boolean_step
                from cad_skill_core.modeling3d.step_hlr import validate_step_operands

                validate_step_operands(src_3d, tool_3d)
                bool_out = task_dir / "boolean_result.step"
                bool_info = boolean_step(src_3d, tool_3d, req.boolean_op, bool_out)
                active_src_3d = bool_out
            res = project_external_3d_file_to_2d(
                active_src_3d,
                out_dir,
                project_name=req.project_name,
                drawing_number=req.drawing_number,
                views=tuple(req.views),
                section_mode=req.section_mode,
                y_plane=req.y_plane,
                sheet_size=req.sheet_size,
                scale=req.scale,
                **source_options,
            )
        except Exception as exc:
            shutil.rmtree(task_dir, ignore_errors=True)
            return JSONResponse(status_code=422, content={"status": "failed", "detail": str(exc)})

        if (res.get("status") == "failed" or res.get("task_status") == "failed"
                or not res.get("dxf_path") or not Path(res["dxf_path"]).is_file()):
            detail = res.get("detail") or res.get("error") or "投影未生成有效的 DXF，请检查图幅、比例和模型。"
            return JSONResponse(status_code=422, content={**res, "status": "failed", "detail": detail})
        try:
            arts = collect_projection_artifacts(sandbox, task_id, res, include_boolean=bool_info is not None)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        dxf_p = Path(res["dxf_path"])
        xref_roots = (sandbox.workspace_root, *sandbox.allowed_read_roots)
        scene = (
            extract_dxf_vector_scene(
                dxf_p,
                allowed_xref_roots=xref_roots,
                xref_validator=sandbox.resolve_readable_file,
            )
            if dxf_p.is_file()
            else None
        )
        payload = _attach_download_urls(
            {**res, "task_id": task_id, "boolean_step": bool_info, "scene": scene, "artifacts": arts}
        )
        sandbox.write_task_metadata(task_id, payload)
        return JSONResponse(status_code=200, content=payload)

    @app.post("/api/v1/tasks/boolean-step")
    def post_boolean_step(req: WebBooleanStepRequest) -> JSONResponse:
        try:
            sandbox.enforce_http_policy("cad_project_external_3d", mutating=True)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        from cad_skill_core.modeling3d.step_brep import boolean_step
        from cad_skill_core.modeling3d.step_hlr import validate_step_operands
        from cad_skill_core.revision.common import sha256_file

        try:
            base_p = sandbox.resolve_readable_file(req.base_path)
            tool_p = sandbox.resolve_readable_file(req.tool_path)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=_sandbox_http_status(exc, missing_status=404), detail=str(exc)) from exc

        safe_out = re.sub(r"[^A-Za-z0-9._-]", "_", req.output_name.strip()) or "boolean_result.step"
        if not safe_out.lower().endswith((".step", ".stp")):
            safe_out += ".step"
        task_id, task_dir = sandbox.allocate_task_dir("bool3d")
        out_step = task_dir / "output" / safe_out
        try:
            validate_step_operands(base_p, tool_p)
            res = boolean_step(base_p, tool_p, req.operation, out_step)
        except Exception as exc:
            shutil.rmtree(task_dir, ignore_errors=True)
            return JSONResponse(status_code=422, content={"status": "failed", "detail": str(exc)})

        arts = [
            {
                "name": out_step.name,
                "path": str(out_step),
                "size": out_step.stat().st_size,
                "sha256": sha256_file(out_step),
            }
        ]
        payload = _attach_download_urls({**res, "task_id": task_id, "output_path": str(out_step), "artifacts": arts})
        sandbox.write_task_metadata(task_id, payload)
        return JSONResponse(status_code=200, content=payload)

    def _payload_has_progress_token(payload_obj: Any) -> bool:
        if isinstance(payload_obj, dict):
            params = payload_obj.get("params")
            meta = params.get("_meta") if isinstance(params, dict) else None
            return isinstance(meta, dict) and meta.get("progressToken") is not None
        if isinstance(payload_obj, list):
            return any(_payload_has_progress_token(it) for it in payload_obj)
        return False

    @app.post("/mcp")
    async def mcp_endpoint(request: Request) -> Response:
        # Require a JSON content type: blocks "simple" cross-site text/plain form posts
        # (no CORS preflight) from driving tools when no API key is configured.
        media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if media_type != "application/json" and not (media_type.startswith("application/") and media_type.endswith("+json")):
            err = MCPDispatcher._error(
                None, -32600, "Unsupported Media Type: Content-Type must be application/json"
            )
            return JSONResponse(status_code=415, content=err)

        declared_cl = request.headers.get("content-length")
        if declared_cl is not None:
            try:
                cl_int = int(declared_cl)
            except ValueError:
                err = MCPDispatcher._error(None, -32600, "Invalid Content-Length header")
                return JSONResponse(status_code=400, content=err)
            if cl_int > _MAX_MCP_BODY_BYTES:
                err = MCPDispatcher._error(None, -32600, "Payload Too Large: MCP request exceeds 16 MiB limit")
                return JSONResponse(status_code=413, content=err)

        raw_chunks = bytearray()
        async for chunk in request.stream():
            if not chunk:
                continue
            raw_chunks.extend(chunk)
            if len(raw_chunks) > _MAX_MCP_BODY_BYTES:
                err = MCPDispatcher._error(None, -32600, "Payload Too Large: MCP request exceeds 16 MiB limit")
                return JSONResponse(status_code=413, content=err)

        try:
            body = json.loads(raw_chunks.decode("utf-8"))
        except Exception as exc:
            err = MCPDispatcher._error(None, -32700, f"Parse error: {exc}")
            return JSONResponse(status_code=400, content=err)

        def _is_initialize_payload(payload_obj: Any) -> bool:
            return isinstance(payload_obj, dict) and payload_obj.get("method") == "initialize"

        def _mint_mcp_session(neg_ver: str | None) -> str:
            new_sid = f"mcp-{uuid.uuid4().hex[:16]}"
            with mcp_sessions_lock:
                if len(mcp_session_dispatchers) >= 128:
                    oldest_k = next(iter(mcp_session_dispatchers))
                    mcp_session_dispatchers.pop(oldest_k, None)
                minted_disp = MCPDispatcher(sandbox, remember_negotiated_version=True)
                minted_disp._negotiated_version = neg_ver
                mcp_session_dispatchers[new_sid] = minted_disp
            return new_sid

        req_proto_ver = request.headers.get("mcp-protocol-version", "").strip() or None
        raw_session_id = request.headers.get("mcp-session-id", "").strip() or None
        session_disp: MCPDispatcher | None = None
        is_init_req = _is_initialize_payload(body)
        if raw_session_id is not None:
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", raw_session_id):
                err = MCPDispatcher._error(
                    body.get("id") if isinstance(body, dict) else None,
                    -32600,
                    "Invalid Mcp-Session-Id header",
                )
                return JSONResponse(status_code=400, content=err)
            with mcp_sessions_lock:
                session_disp = mcp_session_dispatchers.get(raw_session_id)
                if session_disp is not None:
                    # Refresh MRU order so active initialized sessions are never evicted by older peers.
                    mcp_session_dispatchers.pop(raw_session_id, None)
                    mcp_session_dispatchers[raw_session_id] = session_disp
            if session_disp is None and not is_init_req:
                # Never auto-create dispatchers from uninitialized client-chosen session IDs
                # (prevents FIFO eviction of legitimate sessions & protocol-version downgrade).
                err = MCPDispatcher._error(
                    body.get("id") if isinstance(body, dict) else None,
                    -32001,
                    "Session not found: unknown or expired Mcp-Session-Id",
                )
                return JSONResponse(status_code=404, content=err)

        accept_hdr = request.headers.get("accept", "").lower()
        if "text/event-stream" in accept_hdr and _payload_has_progress_token(body):
            if is_init_req:
                init_queue: queue.Queue[dict[str, Any] | list[dict[str, Any]] | None] = queue.Queue()
                init_stream_disp = MCPDispatcher(sandbox, notifier=init_queue.put, remember_negotiated_version=True)
                if req_proto_ver is not None:
                    init_resp = await run_in_threadpool(
                        functools.partial(init_stream_disp.handle_payload, body, protocol_version=req_proto_ver)
                    )
                else:
                    init_resp = await run_in_threadpool(init_stream_disp.handle_payload, body)
                if init_resp is not None:
                    init_queue.put(init_resp)
                init_queue.put(None)
                sse_init_headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
                if isinstance(init_resp, dict) and isinstance(init_resp.get("result"), dict):
                    neg_ver = str(init_resp["result"].get("protocolVersion") or "").strip() or None
                    sse_init_headers["Mcp-Session-Id"] = _mint_mcp_session(neg_ver)

                def _iter_init_sse() -> Iterator[str]:
                    while True:
                        msg = init_queue.get()
                        if msg is None:
                            break
                        yield f"event: message\ndata: {json.dumps(msg, ensure_ascii=False)}\n\n"

                return StreamingResponse(
                    _iter_init_sse(),
                    media_type="text/event-stream",
                    headers=sse_init_headers,
                )

            if not mcp_sse_slots.acquire(blocking=False):
                err = MCPDispatcher._error(
                    body.get("id") if isinstance(body, dict) else None,
                    -32000,
                    "Too many concurrent MCP SSE streams; retry shortly",
                )
                return JSONResponse(status_code=429, content=err)
            sse_slot = _StreamSlot(mcp_sse_slots)
            sse_queue: queue.Queue[dict[str, Any] | list[dict[str, Any]] | None] = queue.Queue()

            def _run_sse_dispatch() -> None:
                stream_disp = MCPDispatcher(sandbox, notifier=sse_queue.put)
                if session_disp is not None:
                    stream_disp._negotiated_version = session_disp._negotiated_version
                try:
                    if req_proto_ver is not None:
                        resp_obj = stream_disp.handle_payload(body, protocol_version=req_proto_ver)
                    else:
                        resp_obj = stream_disp.handle_payload(body)
                    if resp_obj is not None:
                        sse_queue.put(resp_obj)
                finally:
                    sse_queue.put(None)
                    sse_slot.done("worker")

            def _iter_mcp_sse() -> Iterator[str]:
                try:
                    while True:
                        msg = sse_queue.get()
                        if msg is None:
                            break
                        yield f"event: message\ndata: {json.dumps(msg, ensure_ascii=False)}\n\n"
                finally:
                    sse_slot.stream_closed()

            try:
                threading.Thread(target=_run_sse_dispatch, name="cad-mcp-sse", daemon=True).start()
            except BaseException:
                sse_slot.abort_unstarted()
                raise
            sse_body = _iter_mcp_sse()
            weakref.finalize(sse_body, sse_slot.stream_closed)
            sse_headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
            if raw_session_id is not None and session_disp is not None:
                sse_headers["Mcp-Session-Id"] = raw_session_id
            return StreamingResponse(
                sse_body,
                media_type="text/event-stream",
                headers=sse_headers,
            )

        target_disp = session_disp if (session_disp is not None and not is_init_req) else dispatcher
        # Tool calls are synchronous and may take seconds: keep them off the event loop.
        if req_proto_ver is not None:
            result = await run_in_threadpool(
                functools.partial(target_disp.handle_payload, body, protocol_version=req_proto_ver)
            )
        else:
            result = await run_in_threadpool(target_disp.handle_payload, body)
        if result is None:
            return Response(status_code=202)
        resp_headers_mcp: dict[str, str] = {}
        if (
            is_init_req
            and isinstance(result, dict)
            and isinstance(result.get("result"), dict)
        ):
            neg_ver = str(result["result"].get("protocolVersion") or "").strip() or None
            resp_headers_mcp["Mcp-Session-Id"] = _mint_mcp_session(neg_ver)
        elif raw_session_id is not None and session_disp is not None:
            resp_headers_mcp["Mcp-Session-Id"] = raw_session_id
        return JSONResponse(status_code=200, content=result, headers=resp_headers_mcp or None)

    @app.post("/api/v1/tasks/compile")
    def web_compile(req: WebCompileRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_compile_spec", req.model_dump())
        structured = _attach_download_urls(res["structuredContent"])
        if res["isError"]:
            st_code = _mcp_error_http_status(structured, default_error_status=400)
            return JSONResponse(status_code=st_code, content=_enrich_error_payload(structured, st_code))
        return JSONResponse(status_code=200, content=structured)

    @app.post("/api/v1/tasks/compile-3d")
    def web_compile_3d(req: WebCompile3DRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_compile_3d_spec", req.model_dump())
        structured = _attach_download_urls(res["structuredContent"])
        if res["isError"]:
            st_code = _mcp_error_http_status(structured, default_error_status=400)
            return JSONResponse(status_code=st_code, content=_enrich_error_payload(structured, st_code))
        return JSONResponse(status_code=200, content=structured)

    @app.post("/api/v1/tasks/inventory")
    def web_inventory(req: WebInventoryRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_inventory_dxf", req.model_dump())
        if res["isError"]:
            st_code = _mcp_error_http_status(res["structuredContent"], default_error_status=400)
            return JSONResponse(status_code=st_code, content=_enrich_error_payload(res["structuredContent"], st_code))
        return JSONResponse(status_code=200, content=res["structuredContent"])

    @app.post("/api/v1/tasks/diff")
    def web_diff(req: WebDiffRequest) -> JSONResponse:
        diff_args: dict[str, Any] = {
            "dxf_path": req.dxf_path,
            "after_dxf_path": req.after_dxf_path,
            "regions": req.regions,
            "pdf": req.pdf,
            "include_image_base64": req.include_image_base64,
            "process_stage": req.process_stage,
        }
        res = call_mcp_tool(
            sandbox,
            "cad_preview_and_diff",
            {k: v for k, v in diff_args.items() if v is not None},
        )
        structured = _attach_download_urls(res["structuredContent"])
        if res["isError"]:
            st_code = _mcp_error_http_status(structured, default_error_status=400)
            return JSONResponse(status_code=st_code, content=_enrich_error_payload(structured, st_code))
        return JSONResponse(status_code=200, content=structured)

    def _run_environmental_wwtp_task(
        spec_obj: dict[str, Any],
        stem: str = "wwtp_hydraulic_elevation",
        *,
        mode: WWTPMode = "hydraulic_profile",
        dn_mm: int = 600,
    ) -> tuple[dict[str, Any], int]:
        sandbox.enforce_http_policy("cad_generate_wwtp", mutating=mode not in ANALYSIS_MODES)
        res = call_mcp_tool(
            sandbox, "cad_generate_wwtp",
            {"mode": mode, "spec": spec_obj, "stem": stem, "dn_mm": dn_mm},
        )
        structured = dict(res["structuredContent"])
        if res["isError"]:
            # A rejected design still has useful diagnostics and may have a
            # review DXF. Preserve both instead of throwing a generic error.
            return _attach_download_urls(structured), _mcp_error_http_status(structured, default_error_status=422)
        dxf_raw = structured.get("dxf_path")
        if dxf_raw and Path(dxf_raw).is_file():
            from cad_skill_core.inspection.rubric_scorer import score_dxf_drawing
            from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance

            dxf_p = Path(dxf_raw)
            structured["rubric_score"] = score_dxf_drawing(dxf_p).to_dict()
            structured["unified_acceptance"] = run_unified_acceptance(
                dxf_p,
                tier="light",
                supersede_stale_acceptance=True,
                output_report_path=dxf_p.parent / "acceptance-report.json",
            )
            if mode == "hydraulic_profile":
                structured.pop("preview_png_path", None)
            else:
                structured.update(_post_commit_views(dxf_p, sandbox))
            sandbox.write_task_metadata(structured["task_id"], structured)
        return _attach_download_urls(structured), 200

    @app.post("/api/v1/tasks/generate")
    def web_generate(req: WebGenerateRequest) -> JSONResponse:
        if req.domain == "environmental_wwtp":
            try:
                content, status_code = _run_environmental_wwtp_task(
                    req.spec or {},
                    mode=req.wwtp_mode,
                    dn_mm=req.dn_mm,
                )
                return JSONResponse(status_code=status_code, content=content)
            except MCPSandboxError as exc:
                return JSONResponse(status_code=403, content={"status": "error", "error": str(exc)})
            except Exception as exc:
                return JSONResponse(status_code=422, content={"status": "error", "error": str(exc)})
        tool_name, tool_args = _map_generate_to_tool(req)
        res = call_mcp_tool(sandbox, tool_name, tool_args)
        structured = _attach_download_urls(res["structuredContent"])
        if res["isError"] and structured.get("error_type") == "MCPSandboxError":
            return JSONResponse(status_code=403, content=structured)
        status_code = 422 if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/env/generate")
    @app.post("/api/v1/environmental/generate")
    def web_env_generate(req: WebEnvironmentalGenerateRequest) -> JSONResponse:
        try:
            content, status_code = _run_environmental_wwtp_task(
                req.spec,
                stem=req.stem,
                mode=req.mode,
                dn_mm=req.dn_mm,
            )
            return JSONResponse(status_code=status_code, content=content)
        except MCPSandboxError as exc:
            return JSONResponse(status_code=403, content={"status": "error", "error": str(exc)})
        except Exception as exc:
            return JSONResponse(status_code=422, content={"status": "error", "error": str(exc)})

    @app.get("/api/v1/tasks/{task_id}/process")
    def get_task_process(task_id: str, include_checks: bool = True) -> dict[str, Any]:
        """Drafting stages (recorded or layer-inferred) + check markers for a task's 2D DXF."""
        try:
            sandbox.enforce_http_policy("cad_get_drawing_process", mutating=False)
            return load_drawing_process(sandbox, task_id=task_id, include_checks=include_checks)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=_sandbox_http_status(exc, missing_status=404), detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"{type(exc).__name__}: {exc}") from exc

    @app.post("/api/v1/process")
    def post_process(req: WebProcessRequest) -> dict[str, Any]:
        try:
            sandbox.enforce_http_policy("cad_get_drawing_process", mutating=False)
            proc = load_drawing_process(
                sandbox, task_id=req.task_id, dxf_path=req.dxf_path, include_checks=req.include_checks
            )
            if not req.include_handles:
                journal = dict(proc["journal"])
                journal["stages"] = [
                    {k: v for k, v in st.items() if k != "handles"} for st in journal["stages"]
                ]
                proc = {**proc, "journal": journal}
            if req.verify_pid_netlist:
                from cad_skill_core.process.netlist import extract_pid_netlist, verify_pid_netlist

                net = extract_pid_netlist(Path(proc["dxf_path"]))
                proc = {**proc, "pid_netlist": net, "pid_verification": verify_pid_netlist(net)}
            return proc
        except MCPSandboxError as exc:
            raise HTTPException(status_code=_sandbox_http_status(exc, missing_status=404), detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/tasks/generate-stream", response_model=None)
    async def web_generate_stream(req: WebGenerateStreamRequest, request: Request) -> Response:
        """Generate and stream drafting stages as Server-Sent Events.

        Events: ``start`` → ``stage``* → ``process`` → ``result`` → ``done`` (or ``error`` → ``done``).
        Generators that journal while drawing (electrical SLD) emit ``stage`` events live
        with provisional handles; for other domains the stages are replayed from the
        finished DXF (``replay: true``) using its recorded or layer-inferred journal. If that
        replay fails, a ``replay_error`` event is sent and ``result`` + ``done`` still follow.
        Concurrent streams are bounded like the async job pool (429 when saturated), and
        client disconnects immediately signal ``cancel_event`` and release the stream slot.
        """

        gen_req = WebGenerateRequest(**req.model_dump(exclude={"pace_ms"}))
        pace_s = req.pace_ms / 1000.0
        is_env = gen_req.domain == "environmental_wwtp"
        tool_name, tool_args = ("", {}) if is_env else _map_generate_to_tool(gen_req)
        try:
            sandbox.enforce_http_policy(
                "cad_generate_wwtp" if is_env else tool_name,
                mutating=(not is_env or gen_req.wwtp_mode not in ANALYSIS_MODES),
            )
        except MCPSandboxError as exc:
            return JSONResponse(status_code=403, content={"status": "error", "error": str(exc), "detail": str(exc)})
        if not stream_slots.acquire(blocking=False):
            msg = (
                f"生成流并发已满（最多 {job_manager.max_workers} 个），请稍后重试。"
                f" Too many concurrent generate streams (max {job_manager.max_workers}); retry later."
            )
            return JSONResponse(
                status_code=429,
                content={"status": "error", "error": msg, "detail": msg},
                headers={"Retry-After": "5"},
            )
        slot = _StreamSlot(stream_slots)
        cancel_event = threading.Event()
        events: queue.Queue[dict[str, Any] | None] = queue.Queue()

        def _stage_sink(evt: dict[str, Any]) -> None:
            if not cancel_event.is_set():
                events.put(evt)

        def _worker() -> None:
            try:
                if cancel_event.is_set():
                    events.put(None)
                    return
                with stage_event_sink(_stage_sink), progress_emitter(None):
                    try:
                        if is_env:
                            payload, status_code = _run_environmental_wwtp_task(
                                gen_req.spec or {},
                                mode=gen_req.wwtp_mode,
                                dn_mm=gen_req.dn_mm,
                            )
                            ok = status_code == 200
                        else:
                            res = call_mcp_tool(sandbox, tool_name, tool_args)
                            payload = _attach_download_urls(res["structuredContent"])
                            ok = not res["isError"]
                        if not cancel_event.is_set():
                            events.put({"type": "result", "ok": ok, "payload": payload})
                    except Exception as exc:
                        if not cancel_event.is_set():
                            events.put({"type": "error", "error": f"{type(exc).__name__}: {exc}"})
                    finally:
                        events.put(None)
            finally:
                slot.done("worker")

        def _prepare_replay_chunks(payload: dict[str, Any], live_stages: int) -> tuple[list[str], str | None]:
            if cancel_event.is_set():
                return [], None
            task_id = payload.get("task_id")
            if not task_id:
                return [], None
            try:
                proc = load_drawing_process(sandbox, task_id=task_id)
            except Exception:
                proc = None
            if proc is None:
                return [], None
            stage_chunks: list[str] = []
            if live_stages == 0 and not cancel_event.is_set():
                xref_roots = (sandbox.workspace_root, *sandbox.allowed_read_roots)
                scene = extract_dxf_vector_scene(
                    Path(proc["dxf_path"]),
                    allowed_xref_roots=xref_roots,
                    xref_validator=sandbox.resolve_readable_file,
                )
                by_handle: dict[str, list[dict[str, Any]]] = {}
                for prim in scene["primitives"]:
                    by_handle.setdefault(prim["h"], []).append(prim)
                journal = proc["journal"]
                for st in journal["stages"]:
                    if cancel_event.is_set():
                        return [], None
                    prims = [p for h in st["handles"] for p in by_handle.get(h, [])]
                    stage_chunks.append(
                        _sse(
                            "stage",
                            {
                                "type": "stage",
                                "live": False,
                                "replay": True,
                                "inferred": bool(journal.get("inferred")),
                                "index": st["index"],
                                "id": st["id"],
                                "key": st["key"],
                                "title": st["title"],
                                "group": st.get("group", ""),
                                "basis": st.get("basis", {}),
                                "elapsed_ms": st.get("elapsed_ms"),
                                "entity_count": st["entity_count"],
                                "sheet_bounds": scene["bounds_mm"],
                                "layers": [l["name"] for l in scene["layers"]],
                                "primitives": prims,
                            },
                        )
                    )
            process_chunk = _sse("process", {"journal": proc["journal"], "checks": proc["checks"]})
            return stage_chunks, process_chunk

        async def _client_gone() -> bool:
            if cancel_event.is_set():
                return True
            try:
                if await request.is_disconnected():
                    cancel_event.set()
                    return True
            except Exception:
                cancel_event.set()
                return True
            return False

        async def _sleep_or_disconnect(seconds: float) -> bool:
            if seconds <= 0:
                return await _client_gone()
            deadline = time.monotonic() + seconds
            while True:
                if await _client_gone():
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                await asyncio.sleep(min(0.02, remaining))

        async def _stream() -> AsyncIterator[str]:
            completed_normally = False
            try:
                if await _client_gone():
                    return
                yield _sse("start", {"domain": gen_req.domain, "pace_ms": req.pace_ms})
                live_stages = 0
                outcome: dict[str, Any] | None = None
                while True:
                    if await _client_gone():
                        return
                    try:
                        evt = events.get_nowait()
                    except queue.Empty:
                        await asyncio.sleep(0.015)
                        continue
                    if evt is None:
                        break
                    if evt.get("type") == "stage":
                        live_stages += 1
                        yield _sse("stage", evt)
                        if pace_s > 0 and await _sleep_or_disconnect(pace_s):
                            return
                    else:
                        outcome = evt
                if await _client_gone():
                    return
                if outcome is None or outcome.get("type") == "error":
                    yield _sse("error", {"error": (outcome or {}).get("error", "generation produced no result")})
                    yield _sse("done", {"ok": False})
                    completed_normally = True
                    return
                payload = outcome["payload"]
                ok = bool(outcome.get("ok"))
                if ok:
                    try:
                        stage_chunks, process_chunk = await run_in_threadpool(
                            _prepare_replay_chunks, payload, live_stages
                        )
                        for chunk in stage_chunks:
                            if await _client_gone():
                                return
                            yield chunk
                            if pace_s > 0 and await _sleep_or_disconnect(pace_s):
                                return
                        if await _client_gone():
                            return
                        if process_chunk is not None:
                            yield process_chunk
                    except ( asyncio.CancelledError, GeneratorExit ):
                        cancel_event.set()
                        raise
                    except Exception as exc:
                        # The deliverable exists; only the stage replay failed. Never drop the result.
                        yield _sse("replay_error", {"error": f"{type(exc).__name__}: {exc}"})
                if await _client_gone():
                    return
                try:
                    result_chunk = _sse("result", {"ok": ok, "payload": payload})
                except Exception as exc:
                    yield _sse("error", {"error": f"result serialization failed: {type(exc).__name__}: {exc}"})
                    yield _sse("done", {"ok": False})
                    completed_normally = True
                    return
                yield result_chunk
                yield _sse("done", {"ok": ok})
                completed_normally = True
            except (asyncio.CancelledError, GeneratorExit):
                cancel_event.set()
                raise
            finally:
                if not completed_normally:
                    cancel_event.set()
                slot.stream_closed()

        try:
            threading.Thread(target=_worker, name="cad-generate-stream", daemon=True).start()
        except BaseException:
            cancel_event.set()
            slot.abort_unstarted()
            raise
        body = _stream()

        def _finalize_gen_stream() -> None:
            cancel_event.set()
            slot.stream_closed()

        # Signal cooperative cancellation if generator is GC'd; semaphore waits for _worker finally.
        weakref.finalize(body, _finalize_gen_stream)
        return StreamingResponse(
            body,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    def _build_live_draw_scene_patches(
        req: WebLiveDrawRequest,
        structured: dict[str, Any],
        prior_live_scene: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Build incremental `cad-scene-patch/v1` frames (`<2 KB` per stage) for `live-draw`."""
        xref_roots = (sandbox.workspace_root, *sandbox.allowed_read_roots)
        stage_patches: list[dict[str, Any]] = []
        top_patch: dict[str, Any] | None = None
        try:
            proc = load_drawing_process(sandbox, task_id=req.task_id, dxf_path=req.dxf_path, include_checks=False)
            src_dxf = Path(proc["dxf_path"])
            src_scene = extract_dxf_vector_scene(
                src_dxf,
                allowed_xref_roots=xref_roots,
                xref_validator=sandbox.resolve_readable_file,
            )
            by_h: dict[str, list[dict[str, Any]]] = {}
            for p in src_scene.get("primitives") or []:
                h = str(p.get("h") or "")
                if h:
                    by_h.setdefault(h, []).append(p)
            src_meta = dict(src_scene.get("entities_meta") or {})
            stages = list((proc.get("journal") or {}).get("stages") or [])
            last_idx = len(stages) - 1 if req.upto_stage is None else min(len(stages) - 1, int(req.upto_stage))
            cum_ents = 0
            cum_prims = 0
            for idx_s, st in enumerate(stages[: max(0, last_idx + 1)]):
                st_handles = [str(h) for h in (st.get("handles") or []) if h]
                st_prims = [p for h in st_handles for p in by_h.get(h, [])]
                st_meta = {h: src_meta[h] for h in st_handles if h in src_meta}
                cum_ents += len(st_handles)
                cum_prims += len(st_prims)
                stage_patches.append(
                    {
                        "schema": "cad-scene-patch/v1",
                        "stage_index": idx_s,
                        "stage_title": st.get("title", f"stage-{idx_s}"),
                        "base_sha256": None,
                        "target_sha256": src_scene.get("sha256") if idx_s == len(stages) - 1 else None,
                        "dxf_path": structured.get("live_dxf_path") or str(src_dxf),
                        "dxf_name": Path(str(structured.get("live_dxf_path") or src_dxf)).name,
                        "active_layout": src_scene.get("active_layout", "Model"),
                        "upserted_handles": st_handles,
                        "upserted_primitives": st_prims,
                        "deleted_handles": [],
                        "upserted_entities_meta": st_meta,
                        "upserted_layers": [],
                        "bounds": list(src_scene.get("bounds_mm") or [0.0, 0.0, 420.0, 297.0]),
                        "bounds_mm": list(src_scene.get("bounds_mm") or [0.0, 0.0, 420.0, 297.0]),
                        "entity_count": cum_ents,
                        "entity_count_delta": len(st_handles),
                        "primitive_count": cum_prims,
                        "primitive_count_delta": len(st_prims),
                    }
                )

            live_out_raw = structured.get("live_dxf_path")
            if live_out_raw and Path(str(live_out_raw)).is_file():
                after_live_scene = extract_dxf_vector_scene(
                    Path(str(live_out_raw)),
                    allowed_xref_roots=xref_roots,
                    xref_validator=sandbox.resolve_readable_file,
                )
                if prior_live_scene is not None:
                    top_patch = compute_vector_scene_patch(prior_live_scene, after_live_scene)
                elif req.upto_stage == 0:
                    empty_base = {
                        "sha256": None,
                        "dxf_path": str(live_out_raw),
                        "dxf_name": Path(str(live_out_raw)).name,
                        "active_layout": after_live_scene.get("active_layout", "Model"),
                        "bounds_mm": after_live_scene.get("bounds_mm"),
                        "layers": after_live_scene.get("layers", []),
                        "entities_meta": {},
                        "entity_count": 0,
                        "primitives": [],
                        "primitive_count": 0,
                    }
                    top_patch = compute_vector_scene_patch(empty_base, after_live_scene)
                elif stage_patches and req.upto_stage is not None:
                    top_patch = {**stage_patches[-1], "target_sha256": after_live_scene.get("sha256")}
                else:
                    top_patch = compute_vector_scene_patch(src_scene, after_live_scene)
            else:
                top_patch = stage_patches[-1] if stage_patches else compute_vector_scene_patch(src_scene, src_scene)
        except Exception:
            top_patch = None
        out_extra: dict[str, Any] = {}
        if top_patch is not None:
            out_extra["scene_patch"] = top_patch
        if stage_patches:
            out_extra["stage_scene_patches"] = stage_patches
        return out_extra

    @app.post("/api/v1/live-draw")
    @app.post("/api/v1/tasks/live-draw")
    def web_live_draw(req: WebLiveDrawRequest) -> JSONResponse:
        """Re-draw a task/DXF stage by stage into a running CAD (COM) or a watched DXF (same as MCP `cad_live_draw`)."""
        prior_live_scene: dict[str, Any] | None = None
        if req.live_dxf_path:
            try:
                existing_live = sandbox.resolve_readable_file(req.live_dxf_path)
                if existing_live.is_file() and existing_live.suffix.lower() == ".dxf":
                    xref_roots = (sandbox.workspace_root, *sandbox.allowed_read_roots)
                    prior_live_scene = extract_dxf_vector_scene(
                        existing_live,
                        allowed_xref_roots=xref_roots,
                        xref_validator=sandbox.resolve_readable_file,
                    )
            except Exception:
                prior_live_scene = None

        res = call_mcp_tool(sandbox, "cad_live_draw", req.model_dump())
        structured = res["structuredContent"]
        if res["isError"] and structured.get("status") == "error":
            err_type = str(structured.get("error_type") or "")
            default_err_code = (
                400 if err_type in {"ValueError", "TypeError", "KeyError"} else 500
            )
            code = _mcp_error_http_status(structured, default_error_status=default_err_code)
            return JSONResponse(status_code=code, content=_enrich_error_payload(structured, code))
        enriched = _attach_download_urls(structured)
        if not res["isError"]:
            enriched.update(_build_live_draw_scene_patches(req, enriched, prior_live_scene))
        return JSONResponse(status_code=422 if res["isError"] else 200, content=enriched)

    @app.post("/api/v1/checkpoints")
    def web_checkpoints(req: WebCheckpointRequest) -> JSONResponse:
        from cad_skill_core.revision.checkpoints import (
            create_dxf_checkpoint,
            list_dxf_checkpoints,
            rollback_dxf_checkpoint,
        )

        try:
            sandbox.enforce_http_policy("cad_apply_revision_ir", mutating=(req.action != "list"))
            resolved_dxf: Path | None = None
            if req.task_id:
                resolved_dxf = sandbox.resolve_task_artifact(req.task_id, req.artifact_name)
            elif req.dxf_path:
                resolved_dxf = sandbox.resolve_readable_file(req.dxf_path)

            if req.action == "list":
                if resolved_dxf is not None and resolved_dxf.suffix.lower() != ".dxf":
                    raise MCPSandboxError("Checkpoint target must be a .dxf drawing file.")
                return JSONResponse(
                    status_code=200,
                    content=list_dxf_checkpoints(sandbox.checkpoint_dir, dxf_path=resolved_dxf),
                )
            if req.action == "create":
                if resolved_dxf is None:
                    raise ValueError("provide dxf_path or task_id for checkpoint creation")
                if resolved_dxf.suffix.lower() != ".dxf":
                    raise MCPSandboxError("Checkpoint target must be a .dxf drawing file.")
                created = create_dxf_checkpoint(resolved_dxf, sandbox.checkpoint_dir, label=req.label)
                return JSONResponse(status_code=200, content={"status": "created", **created})
            if not req.checkpoint_id:
                raise ValueError("checkpoint_id is required for rollback")
            clean_cp_id = req.checkpoint_id.strip()
            cp_listing = list_dxf_checkpoints(sandbox.checkpoint_dir, include_oplog=False)
            cp_entry = next(
                (c for c in (cp_listing.get("checkpoints") or []) if c.get("checkpoint_id") == clean_cp_id),
                None,
            )
            if cp_entry is None:
                raise FileNotFoundError(f"Unknown checkpoint_id: {clean_cp_id}")
            bound_source_raw = cp_entry.get("source_dxf_path")
            if not bound_source_raw:
                raise MCPSandboxError("Security violation: checkpoint is missing its bound source_dxf_path.")
            bound_target = sandbox.resolve_writable_workspace_file(bound_source_raw)
            explicit_raw: str | Path | None = resolved_dxf if resolved_dxf is not None else req.dxf_path
            if explicit_raw is not None:
                requested_target = sandbox.resolve_writable_workspace_file(explicit_raw)
                if requested_target.resolve() != bound_target.resolve():
                    raise MCPSandboxError(
                        "Security violation: checkpoint rollback target does not match the checkpoint's bound source DXF."
                    )
                writable_target = requested_target
            else:
                writable_target = bound_target
            if writable_target is None or writable_target.suffix.lower() != ".dxf":
                raise MCPSandboxError("Checkpoint rollback target must be a .dxf drawing file.")
            if (
                sandbox._is_within(writable_target, sandbox.checkpoint_dir)
                or sandbox._is_within(writable_target, sandbox.memory_dir)
                or sandbox._is_within(writable_target, job_manager.jobs_root)
            ):
                raise MCPSandboxError(
                    "Security violation: checkpoint rollback cannot overwrite internal sandbox state directories."
                )
            before_rb_scene: dict[str, Any] | None = None
            if writable_target.is_file():
                try:
                    xref_roots = (sandbox.workspace_root, *sandbox.allowed_read_roots)
                    before_rb_scene = extract_dxf_vector_scene(
                        writable_target,
                        allowed_xref_roots=xref_roots,
                        xref_validator=sandbox.resolve_readable_file,
                    )
                except Exception:
                    before_rb_scene = None
            rb = rollback_dxf_checkpoint(
                sandbox.checkpoint_dir,
                req.checkpoint_id,
                target_dxf_path=writable_target,
            )
            restored_p = Path(rb["restored_dxf_path"])
            views = _post_commit_views(restored_p, sandbox)
            if before_rb_scene is not None and isinstance(views.get("scene"), dict):
                views["scene_patch"] = compute_vector_scene_patch(before_rb_scene, views["scene"])
                views["redo_scene_patch"] = compute_inverse_scene_patch(before_rb_scene, views["scene"])
            # The rollback is already committed: a preview/inventory failure must not turn it into an error.
            return JSONResponse(status_code=200, content={**rb, **views})
        except MCPSandboxError as exc:
            st_code = _sandbox_http_status(exc, missing_status=404)
            return JSONResponse(
                status_code=st_code,
                content=_enrich_error_payload(
                    {"status": "error", "error": str(exc), "error_type": type(exc).__name__},
                    st_code,
                ),
            )
        except (ValueError, KeyError, FileNotFoundError) as exc:
            st_code = 404 if isinstance(exc, FileNotFoundError) else 400
            return JSONResponse(
                status_code=st_code,
                content=_enrich_error_payload({"status": "error", "error": str(exc)}, st_code),
            )

    @app.post("/api/v1/live-session")
    def web_live_session(req: WebLiveSessionRequest) -> JSONResponse:
        from cad_skill_core.cad_drivers.live_session import (
            capture_live_session_snapshot,
            probe_live_cad_session,
        )

        try:
            sandbox.enforce_http_policy("cad_list_drivers", mutating=(req.action != "status"))
            resolved_live = sandbox.resolve_readable_file(req.live_dxf_path) if req.live_dxf_path else None
            if req.action == "status":
                return JSONResponse(
                    status_code=200,
                    content=probe_live_cad_session(
                        live_dxf_path=resolved_live,
                        driver_preference=req.driver_preference,
                    ),
                )
            _, snap_task_dir = sandbox.allocate_task_dir("livesnap")
            with sandbox.render_lock:
                snap = capture_live_session_snapshot(
                    snap_task_dir / "output",
                    live_dxf_path=resolved_live,
                    driver_preference=req.driver_preference,
                    regions=req.regions,
                )
            return JSONResponse(status_code=200, content=snap)
        except MCPSandboxError as exc:
            st_code = _sandbox_http_status(exc, missing_status=404)
            return JSONResponse(
                status_code=st_code,
                content=_enrich_error_payload(
                    {"status": "error", "error": str(exc), "error_type": type(exc).__name__},
                    st_code,
                ),
            )
        except Exception as exc:
            return JSONResponse(status_code=400, content={"status": "error", "error": str(exc)})

    @app.post("/api/v1/tasks/revise")
    def web_revise(req: WebReviseRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_revise_dxf", req.model_dump())
        structured = _attach_download_urls(res["structuredContent"])
        output_path = (structured.get("revision_result") or {}).get("output_path")
        if not res["isError"] and not req.dry_run and output_path:
            # The revised DXF is already written: a preview/inventory failure must not turn it into a 500.
            structured.update(_post_commit_views(Path(output_path), sandbox))
        status_code = _mcp_error_http_status(structured, default_error_status=400) if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/tasks/revise-nl")
    def web_revise_nl(req: WebNLReviseRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_revise_by_nl", req.model_dump())
        structured = _attach_download_urls(res["structuredContent"])
        status_code = _mcp_error_http_status(structured, default_error_status=400) if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/tasks/propose-scope")
    def web_propose_scope(req: WebProposeScopeRequest) -> JSONResponse:
        from cad_skill_core.revision.scope_learning import detect_hole_groups_and_propose_scope
        from cad_skill_core.standards.preference_memory import default_preference_memory_path

        try:
            sandbox.enforce_http_policy("cad_revise_by_nl", mutating=False)
            if req.task_id:
                resolved_dxf = sandbox.resolve_task_artifact(req.task_id, req.artifact_name)
            elif req.dxf_path:
                resolved_dxf = sandbox.resolve_readable_file(req.dxf_path)
            else:
                raise ValueError("provide dxf_path or task_id")
            proposal = detect_hole_groups_and_propose_scope(
                resolved_dxf,
                picked_handles=req.picked_handles,
                prompt_text=req.prompt_text,
                preference_memory_path=default_preference_memory_path(sandbox.workspace_root),
            )
            return JSONResponse(status_code=200, content=proposal)
        except MCPSandboxError as exc:
            return JSONResponse(
                status_code=_sandbox_http_status(exc, missing_status=404),
                content={"status": "error", "error": str(exc)},
            )
        except Exception as exc:
            return JSONResponse(status_code=400, content={"status": "error", "error": str(exc)})

    @app.post("/api/v1/selection-feedback")
    def web_selection_feedback(req: WebSelectionFeedbackRequest) -> JSONResponse:
        from cad_skill_core.revision.scope_learning import (
            default_selection_feedback_path,
            mark_selection_feedback_undone,
            read_selection_feedback_ledger,
        )
        from cad_skill_core.standards.preference_memory import default_preference_memory_path

        ledger_path = default_selection_feedback_path(sandbox.workspace_root)
        try:
            sandbox.enforce_http_policy("cad_revise_by_nl", mutating=(req.action != "list"))
            if req.action == "list":
                rows = read_selection_feedback_ledger(ledger_path)
                return JSONResponse(status_code=200, content={"count": len(rows), "entries": rows})
            res_u = mark_selection_feedback_undone(
                ledger_path,
                feedback_id=req.feedback_id,
                task_id=req.task_id,
                preference_memory_path=default_preference_memory_path(sandbox.workspace_root),
            )
            return JSONResponse(status_code=200, content=res_u)
        except MCPSandboxError as exc:
            return JSONResponse(status_code=403, content={"status": "error", "error": str(exc)})
        except KeyError as exc:
            return JSONResponse(status_code=404, content={"status": "error", "error": str(exc)})
        except Exception as exc:
            return JSONResponse(status_code=400, content={"status": "error", "error": str(exc)})

    @app.post("/api/v1/tasks/rollback")
    def web_task_rollback(req: WebTaskRollbackRequest) -> JSONResponse:
        """Roll back a DXF drawing to a checkpoint (or prior version) and emit exact inverse `cad-scene-patch/v1`."""
        from cad_skill_core.revision.checkpoints import (
            list_dxf_checkpoints,
            rollback_dxf_checkpoint,
        )
        from cad_skill_core.revision.common import sha256_file

        try:
            sandbox.enforce_http_policy("cad_apply_revision_ir", mutating=True)
            current_dxf: Path | None = None
            if req.task_id:
                current_dxf = sandbox.resolve_task_artifact(req.task_id, req.artifact_name)
                current_dxf = sandbox.resolve_readable_file(current_dxf)
            elif req.dxf_path:
                current_dxf = sandbox.resolve_readable_file(req.dxf_path)

            xref_roots = (sandbox.workspace_root, *sandbox.allowed_read_roots)
            current_scene: dict[str, Any] | None = None
            if current_dxf is not None:
                if current_dxf.suffix.lower() != ".dxf":
                    raise MCPSandboxError("Rollback source must be a .dxf drawing file.")
                current_scene = extract_dxf_vector_scene(
                    current_dxf,
                    allowed_xref_roots=xref_roots,
                    xref_validator=sandbox.resolve_readable_file,
                )

            if req.target_dxf_path and not req.checkpoint_id:
                target_src = sandbox.resolve_readable_file(req.target_dxf_path)
                if target_src.suffix.lower() != ".dxf":
                    raise MCPSandboxError("Rollback target_dxf_path must be a .dxf drawing file.")
                rb_task_id, rb_task_dir = sandbox.allocate_task_dir("rollback")
                out_dxf = rb_task_dir / "output" / "revised.dxf"
                out_dxf.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(target_src, out_dxf)
                restored_sha = sha256_file(out_dxf)
                restored_scene = extract_dxf_vector_scene(
                    out_dxf,
                    sha256=restored_sha,
                    allowed_xref_roots=xref_roots,
                    xref_validator=sandbox.resolve_readable_file,
                )
                base_for_patch = current_scene if current_scene is not None else restored_scene
                inv_patch = compute_vector_scene_patch(base_for_patch, restored_scene)
                redo_patch = compute_inverse_scene_patch(base_for_patch, restored_scene)
                inv_info = inventory_drawing(out_dxf)
                arts = [{"name": out_dxf.name, "path": str(out_dxf), "size": out_dxf.stat().st_size, "sha256": restored_sha}]
                payload = _attach_download_urls(
                    {
                        "status": "rolled_back",
                        "task_id": rb_task_id,
                        "output_path": str(out_dxf),
                        "restored_dxf_path": str(out_dxf),
                        "restored_sha256": restored_sha,
                        "scene": restored_scene,
                        "scene_patch": inv_patch,
                        "redo_scene_patch": redo_patch,
                        "inventory": inv_info,
                        "artifacts": arts,
                    }
                )
                sandbox.write_task_metadata(rb_task_id, payload)
                return JSONResponse(status_code=200, content=payload)

            cp_listing = list_dxf_checkpoints(sandbox.checkpoint_dir, include_oplog=True, oplog_limit=500)
            all_cps = list(cp_listing.get("checkpoints") or [])
            oplog_rows = list(cp_listing.get("operation_log") or [])

            def _build_dxf_lineage(target_p: Path) -> tuple[set[Path], set[str]]:
                lineage_paths: set[Path] = set()
                lineage_task_ids: set[str] = set()
                queue: list[Path] = [target_p.resolve()]
                tasks_root_res = sandbox.tasks_root.resolve()
                while queue and len(lineage_paths) < 64:
                    cur_p = queue.pop(0)
                    if cur_p in lineage_paths:
                        continue
                    lineage_paths.add(cur_p)
                    try:
                        rel_t = cur_p.relative_to(tasks_root_res)
                        if rel_t.parts:
                            tid_cand = rel_t.parts[0]
                            lineage_task_ids.add(tid_cand)
                            for meta_fn in ("task-meta.json", "task.json"):
                                t_meta_p = tasks_root_res / tid_cand / meta_fn
                                if t_meta_p.is_file():
                                    t_meta = json.loads(t_meta_p.read_text(encoding="utf-8"))
                                    for k_src in ("source_dxf_path", "input_dxf_path", "prior_dxf_path"):
                                        raw_s = t_meta.get(k_src)
                                        if raw_s:
                                            queue.append(Path(str(raw_s)).resolve())
                    except Exception:
                        pass
                    for op_r in oplog_rows:
                        out_op = op_r.get("output_dxf_path") or op_r.get("restored_dxf_path")
                        src_op = op_r.get("source_dxf_path")
                        if out_op and src_op:
                            try:
                                if Path(str(out_op)).resolve() == cur_p:
                                    queue.append(Path(str(src_op)).resolve())
                            except Exception:
                                pass
                return lineage_paths, lineage_task_ids

            def _cp_matches_lineage(cp_obj: dict[str, Any], lin_paths: set[Path], lin_tids: set[str]) -> bool:
                raw_cp_src = cp_obj.get("source_dxf_path")
                if raw_cp_src:
                    try:
                        if Path(str(raw_cp_src)).resolve() in lin_paths:
                            return True
                    except Exception:
                        pass
                cp_tid = str((cp_obj.get("metadata") or {}).get("task_id") or "")
                return bool(cp_tid and cp_tid in lin_tids)

            lineage_set: tuple[set[Path], set[str]] | None = (
                _build_dxf_lineage(current_dxf) if current_dxf is not None else None
            )
            cp_entry: dict[str, Any] | None = None
            if req.checkpoint_id:
                clean_cp = req.checkpoint_id.strip()
                cp_entry = next((c for c in all_cps if c.get("checkpoint_id") == clean_cp), None)
                if cp_entry is None:
                    raise FileNotFoundError(f"Unknown checkpoint_id: {clean_cp}")
                if lineage_set is not None and not _cp_matches_lineage(cp_entry, lineage_set[0], lineage_set[1]):
                    raise MCPSandboxError(
                        "Security violation: checkpoint_id does not belong to the requested source DXF."
                    )
            elif lineage_set is not None:
                cp_entry = next(
                    (c for c in all_cps if _cp_matches_lineage(c, lineage_set[0], lineage_set[1])),
                    None,
                )
            elif all_cps:
                cp_entry = all_cps[0]

            if cp_entry is None:
                raise FileNotFoundError("No matching checkpoint found for rollback")

            bound_source_raw = cp_entry.get("source_dxf_path")
            if not bound_source_raw:
                raise MCPSandboxError("Security violation: checkpoint is missing its bound source_dxf_path.")
            bound_target = sandbox.resolve_writable_workspace_file(bound_source_raw)
            if current_dxf is None and bound_target.is_file():
                current_dxf = sandbox.resolve_readable_file(bound_target)
                current_scene = extract_dxf_vector_scene(
                    current_dxf,
                    allowed_xref_roots=xref_roots,
                    xref_validator=sandbox.resolve_readable_file,
                )

            if req.in_place:
                if current_dxf is not None and current_dxf.resolve() != bound_target.resolve():
                    raise MCPSandboxError(
                        "Security violation: checkpoint rollback target does not match the checkpoint's bound source DXF."
                    )
                if (
                    sandbox._is_within(bound_target, sandbox.checkpoint_dir)
                    or sandbox._is_within(bound_target, sandbox.memory_dir)
                    or sandbox._is_within(bound_target, job_manager.jobs_root)
                ):
                    raise MCPSandboxError(
                        "Security violation: checkpoint rollback cannot overwrite internal sandbox state directories."
                    )
                rb = rollback_dxf_checkpoint(
                    sandbox.checkpoint_dir,
                    str(cp_entry["checkpoint_id"]),
                    target_dxf_path=bound_target,
                )
                restored_p = Path(rb["restored_dxf_path"])
                views = _post_commit_views(restored_p, sandbox)
                restored_sc = views.get("scene")
                if isinstance(restored_sc, dict):
                    base_sc = current_scene if current_scene is not None else restored_sc
                    views["scene_patch"] = compute_vector_scene_patch(base_sc, restored_sc)
                    views["redo_scene_patch"] = compute_inverse_scene_patch(base_sc, restored_sc)
                return JSONResponse(status_code=200, content={**rb, **views})

            # Non-destructive rollback into a fresh task artifact (preserves Studio undo/redo history!)
            res_ir = call_mcp_tool(
                sandbox,
                "cad_apply_revision_ir",
                {
                    "dxf_path": str(current_dxf or bound_target),
                    "rollback_checkpoint_id": str(cp_entry["checkpoint_id"]),
                },
            )
            structured_rb = _attach_download_urls(res_ir["structuredContent"])
            if res_ir["isError"]:
                code_rb = _mcp_error_http_status(structured_rb, default_error_status=400)
                return JSONResponse(status_code=code_rb, content=_enrich_error_payload(structured_rb, code_rb))
            restored_sc2 = structured_rb.get("scene")
            if not isinstance(restored_sc2, dict):
                out_p_rb = structured_rb.get("output_path") or structured_rb.get("restored_dxf_path")
                if out_p_rb and Path(str(out_p_rb)).is_file():
                    structured_rb.update(_post_commit_views(Path(str(out_p_rb)), sandbox))
                    restored_sc2 = structured_rb.get("scene")
            if isinstance(restored_sc2, dict):
                base_sc2 = current_scene if current_scene is not None else restored_sc2
                structured_rb["scene_patch"] = compute_vector_scene_patch(base_sc2, restored_sc2)
                structured_rb["redo_scene_patch"] = compute_inverse_scene_patch(base_sc2, restored_sc2)
            return JSONResponse(status_code=200, content=structured_rb)
        except DXFBombError as exc:
            return JSONResponse(
                status_code=422,
                content=_enrich_error_payload({"status": "error", "error": str(exc), "error_type": type(exc).__name__}, 422),
            )
        except MCPSandboxError as exc:
            st_code = _sandbox_http_status(exc, missing_status=404)
            return JSONResponse(
                status_code=st_code,
                content=_enrich_error_payload({"status": "error", "error": str(exc), "error_type": type(exc).__name__}, st_code),
            )
        except (ValueError, KeyError, FileNotFoundError) as exc:
            st_code = 404 if isinstance(exc, FileNotFoundError) else 400
            return JSONResponse(
                status_code=st_code,
                content=_enrich_error_payload({"status": "error", "error": str(exc)}, st_code),
            )

    @app.post("/api/v1/tasks/revise-ir")
    def web_revise_ir(req: WebRevisionIRRequest) -> JSONResponse:
        before_ir_scene: dict[str, Any] | None = None
        try:
            src_ir = (
                sandbox.resolve_task_artifact(req.task_id, req.artifact_name)
                if req.task_id
                else (sandbox.resolve_readable_file(req.dxf_path) if req.dxf_path else None)
            )
            if src_ir is not None and src_ir.is_file():
                xref_roots = (sandbox.workspace_root, *sandbox.allowed_read_roots)
                before_ir_scene = extract_dxf_vector_scene(
                    src_ir,
                    allowed_xref_roots=xref_roots,
                    xref_validator=sandbox.resolve_readable_file,
                )
        except Exception:
            before_ir_scene = None
        res = call_mcp_tool(sandbox, "cad_apply_revision_ir", req.model_dump())
        structured = _attach_download_urls(res["structuredContent"])
        if res["isError"]:
            code = _mcp_error_http_status(structured, default_error_status=400)
            return JSONResponse(status_code=code, content=structured)
        if before_ir_scene is not None and isinstance(structured.get("scene"), dict):
            structured["scene_patch"] = compute_vector_scene_patch(before_ir_scene, structured["scene"])
            structured["redo_scene_patch"] = compute_inverse_scene_patch(before_ir_scene, structured["scene"])
        return JSONResponse(status_code=200, content=structured)

    @app.post("/api/v1/tasks/legacy-audit")
    def web_legacy_audit(req: WebLegacyAuditRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_audit_legacy_drawing", req.model_dump())
        structured = _attach_download_urls(res["structuredContent"])
        status_code = _mcp_error_http_status(structured, default_error_status=400) if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/tasks/vector-diff")
    def web_vector_diff(req: WebVectorDiffRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_vector_diff", req.model_dump())
        structured = res["structuredContent"]
        status_code = _mcp_error_http_status(structured, default_error_status=400) if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/tasks/score")
    def web_score_drawing(req: WebScoreRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_score_drawing", req.model_dump(exclude_unset=True))
        structured = res["structuredContent"]
        if res["isError"] and "unified_acceptance" not in structured:
            return JSONResponse(
                status_code=_mcp_error_http_status(structured, default_error_status=400),
                content=structured,
            )
        if "unified_acceptance" in structured:
            structured["unified_acceptance"] = _attach_download_urls(structured["unified_acceptance"])
        return JSONResponse(status_code=200, content=structured)

    @app.post("/api/v1/tasks/acceptance")
    def web_unified_acceptance(req: WebAcceptanceRequest) -> JSONResponse:
        eff_box = req.authorized_box if req.authorized_box is not None else req.authorized_region_box
        driver_override = req.model_dump(include={"driver_preference", "artifact_name"}, exclude_unset=True)
        # Keep the existing task-scoped scoring route where available. A
        # workspace limited to acceptance can use its own mapped operation.
        # Choose once, before dispatch. Never retry a denied or failed call.
        acceptance_only = (
            sandbox.allowed_tools is not None
            and "cad_run_acceptance" in sandbox.allowed_tools
            and "cad_score_drawing" not in sandbox.allowed_tools
        )
        if acceptance_only or req.visual_gate or req.emit_redline_diag or req.merkle_manifest:
            res_acc = call_mcp_tool(
                sandbox,
                "cad_run_acceptance",
                {
                    "dxf_path": req.dxf_path,
                    "task_id": req.task_id,
                    "tier": req.tier,
                    "baseline_dxf_path": req.baseline_dxf_path,
                    "authorized_handles": req.authorized_handles,
                    "authorized_box": eff_box,
                    "comment_ledger_path": req.comment_ledger_path,
                    "drawing_set_manifest_path": req.drawing_set_manifest_path,
                    "prior_acceptance_report_path": req.prior_acceptance_report_path,
                    "supersede_stale_acceptance": req.supersede_stale_acceptance,
                    "editability_rules_path": req.editability_rules_path,
                    "quality_rules_path": req.quality_rules_path,
                    "plot_layouts": req.plot_layouts,
                    "run_native_delivery": req.run_native_delivery,
                    **driver_override,
                    "ctb_path": req.ctb_path,
                    "visual_gate": req.visual_gate,
                    "emit_redline_diag": req.emit_redline_diag,
                    "merkle_manifest": req.merkle_manifest,
                },
            )
            structured_acc = _attach_download_urls(res_acc["structuredContent"])
            if res_acc["isError"] and structured_acc.get("status") == "error":
                return JSONResponse(
                    status_code=_mcp_error_http_status(structured_acc, default_error_status=400),
                    content=structured_acc,
                )
            return JSONResponse(status_code=200, content=structured_acc)
        res = call_mcp_tool(
            sandbox,
            "cad_score_drawing",
            {
                "dxf_path": req.dxf_path,
                "task_id": req.task_id,
                "include_unified_acceptance": True,
                "acceptance_tier": req.tier,
                "baseline_dxf_path": req.baseline_dxf_path,
                "authorized_handles": req.authorized_handles,
                "authorized_region_box": eff_box,
                "drawing_set_manifest_path": req.drawing_set_manifest_path,
                "comment_ledger_path": req.comment_ledger_path,
                "prior_acceptance_report_path": req.prior_acceptance_report_path,
                "editability_rules_path": req.editability_rules_path,
                "quality_rules_path": req.quality_rules_path,
                "plot_layouts": req.plot_layouts,
                "run_native_delivery": req.run_native_delivery,
                **driver_override,
                "ctb_path": req.ctb_path,
                "supersede_stale_acceptance": req.supersede_stale_acceptance,
            },
        )
        structured = res["structuredContent"]
        if "unified_acceptance" not in structured:
            return JSONResponse(
                status_code=_mcp_error_http_status(structured, default_error_status=400),
                content=structured,
            )
        return JSONResponse(status_code=200, content=_attach_download_urls(structured["unified_acceptance"]))

    @app.get("/api/v1/tasks/{task_id}/acceptance")
    def get_task_acceptance(task_id: str, tier: Literal["light", "delivery"] = "light") -> JSONResponse:
        try:
            sandbox.enforce_http_policy("cad_score_drawing", mutating=False)
            dxf_p = _find_task_2d_dxf(sandbox, task_id)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=_sandbox_http_status(exc, missing_status=404), detail=str(exc)) from exc
        res = call_mcp_tool(
            sandbox,
            "cad_score_drawing",
            {
                "task_id": task_id,
                "artifact_name": dxf_p.name,
                "include_unified_acceptance": True,
                "acceptance_tier": tier,
                "supersede_stale_acceptance": False,
            },
        )
        structured = res["structuredContent"]
        if "unified_acceptance" not in structured:
            raise HTTPException(
                status_code=_mcp_error_http_status(structured, default_error_status=422),
                detail=structured.get("error", "acceptance check failed"),
            )
        return JSONResponse(status_code=200, content=structured["unified_acceptance"])

    @app.post("/api/v1/benchmark/cad1k")
    def web_benchmark_cad1k(req: WebCAD1KEvalRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_run_cad1k_eval", req.model_dump())
        structured = _attach_download_urls(res["structuredContent"])
        status_code = _mcp_error_http_status(structured, default_error_status=400) if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/preferences")
    def web_manage_preferences(req: WebPreferencesRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_manage_preferences", req.model_dump())
        structured = res["structuredContent"]
        status_code = _mcp_error_http_status(structured, default_error_status=400) if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/draft/feature-graph")
    def web_draft_feature_graph(req: WebFeatureGraphRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_generate_feature_graph", req.model_dump())
        structured = _attach_download_urls(res["structuredContent"])
        status_code = _mcp_error_http_status(structured, default_error_status=400) if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/fixture/propagate-change")
    def web_propagate_fixture_change(req: WebFixtureChangeRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_propagate_fixture_change", req.model_dump())
        structured = _attach_download_urls(res["structuredContent"])
        status_code = (
            _mcp_error_http_status(structured, default_error_status=400)
            if (res["isError"] and structured.get("status") == "error")
            else 200
        )
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/regressions")
    def web_manage_regressions(req: WebRegressionsRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_manage_regressions", req.model_dump())
        structured = res["structuredContent"]
        status_code = _mcp_error_http_status(structured, default_error_status=400) if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/civil/calc")
    def web_civil_calc(req: WebCivilCalcRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_civil_bridge_calc", req.model_dump())
        structured = _attach_download_urls(res["structuredContent"])
        status_code = _mcp_error_http_status(structured, default_error_status=400) if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/tasks/redline-closeout")
    def web_redline_closeout(req: WebRedlineCloseoutRequest) -> JSONResponse:
        payload_args = req.model_dump(exclude={"pace_ms"}, exclude_none=True)
        res = call_mcp_tool(sandbox, "cad_redline_closeout", payload_args)
        structured = _attach_download_urls(res["structuredContent"])
        if res["isError"]:
            code = _mcp_error_http_status(structured, default_error_status=400)
            return JSONResponse(status_code=code, content=_enrich_error_payload(structured, code))
        rev_path = structured.get("revised_dxf") or structured.get("revised_dxf_path")
        if rev_path and Path(str(rev_path)).is_file():
            structured.update(_post_commit_views(Path(str(rev_path)), sandbox))
        return JSONResponse(status_code=200, content=structured)

    @app.post("/api/v1/tasks/redline-closeout/stream", response_model=None)
    async def web_redline_closeout_stream(req: WebRedlineCloseoutRequest, request: Request) -> Response:
        """Stream per-markup `event: scene_patch` (`cad-scene-patch/v1`) frames & final closeout result via SSE."""
        from cad_skill_core.revision.common import sha256_file
        from cad_skill_core.revision.redline_pdf import run_redline_pdf_to_closeout

        try:
            sandbox.enforce_http_policy("cad_redline_closeout", mutating=req.auto_execute)
        except MCPSandboxError as exc:
            return JSONResponse(
                status_code=403,
                content=_enrich_error_payload({"status": "error", "error": str(exc), "detail": str(exc)}, 403),
            )

        # Pre-stream synchronous validation so DXF bombs, missing files, or path escapes fail closed BEFORE 200 SSE!
        try:
            if req.task_id:
                located_dxf = sandbox.resolve_task_artifact(req.task_id, req.artifact_name)
                src_dxf = sandbox.resolve_readable_file(located_dxf)
            elif req.dxf_path:
                src_dxf = sandbox.resolve_readable_file(req.dxf_path)
            else:
                return JSONResponse(
                    status_code=400,
                    content=_enrich_error_payload({"status": "error", "error": "provide dxf_path or task_id"}, 400),
                )
            if src_dxf.suffix.lower() != ".dxf":
                raise MCPSandboxError("Redline closeout source must be a .dxf drawing file.")

            extra_dxfs: list[Path] | None = None
            if req.dxf_paths:
                extra_dxfs = []
                for raw_ep in req.dxf_paths:
                    ep = sandbox.resolve_readable_file(raw_ep)
                    if ep.suffix.lower() != ".dxf":
                        raise MCPSandboxError("All dxf_paths entries must be .dxf files.")
                    extra_dxfs.append(ep)

            resolved_page_map: dict[str, Path] | None = None
            if req.page_dxf_map:
                resolved_page_map = {}
                for k_pg, raw_mp in req.page_dxf_map.items():
                    mp = sandbox.resolve_readable_file(raw_mp)
                    if mp.suffix.lower() != ".dxf":
                        raise MCPSandboxError("All page_dxf_map entries must be .dxf files.")
                    resolved_page_map[str(k_pg)] = mp

            src_pdf = sandbox.resolve_readable_file(req.redline_pdf_path)
            if src_pdf.suffix.lower() != ".pdf":
                raise ValueError("redline_pdf_path must be a .pdf file")
        except DXFBombError as exc:
            return JSONResponse(
                status_code=422,
                content=_enrich_error_payload(
                    {"status": "error", "error": str(exc), "detail": str(exc), "error_type": type(exc).__name__},
                    422,
                ),
            )
        except MCPSandboxError as exc:
            st_code = _sandbox_http_status(exc, missing_status=404)
            return JSONResponse(
                status_code=st_code,
                content=_enrich_error_payload(
                    {"status": "error", "error": str(exc), "detail": str(exc), "error_type": type(exc).__name__},
                    st_code,
                ),
            )
        except (FileNotFoundError, ValueError) as exc:
            st_code = 404 if isinstance(exc, FileNotFoundError) else 400
            return JSONResponse(
                status_code=st_code,
                content=_enrich_error_payload({"status": "error", "error": str(exc), "detail": str(exc)}, st_code),
            )

        if not stream_slots.acquire(blocking=False):
            msg = (
                f"红线流式销项并发已满（最多 {job_manager.max_workers} 个），请稍后重试。"
                f" Too many concurrent redline streams (max {job_manager.max_workers}); retry later."
            )
            return JSONResponse(
                status_code=429,
                content={"status": "error", "error": msg, "detail": msg},
                headers={"Retry-After": "5"},
            )

        from cad_skill_core.revision.redline_pdf import (
            CancellationToken,
            RedlineCancelledError,
            run_redline_pdf_to_closeout,
        )

        slot = _StreamSlot(stream_slots)
        cancel_event = threading.Event()
        cancel_token = CancellationToken(cancel_event)
        events: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue()
        pace_s = max(0.0, float(req.pace_ms) / 1000.0)
        xref_roots = (sandbox.workspace_root, *sandbox.allowed_read_roots)

        def _worker() -> None:
            task_id, task_dir = sandbox.allocate_task_dir("redline")
            out_dir = task_dir / "output"
            out_dir.mkdir(parents=True, exist_ok=True)
            try:
                if cancel_token.is_cancelled:
                    shutil.rmtree(task_dir, ignore_errors=True)
                    return

                prev_scenes_by_dxf: dict[str, dict[str, Any]] = {}
                try:
                    prev_scenes_by_dxf[src_dxf.name] = extract_dxf_vector_scene(
                        src_dxf,
                        allowed_xref_roots=xref_roots,
                        xref_validator=sandbox.resolve_readable_file,
                    )
                except Exception:
                    pass

                def _on_step(step_evt: dict[str, Any]) -> None:
                    cancel_token.raise_if_cancelled()
                    rec = step_evt.get("record") or {}
                    tgt_name = str(step_evt.get("target_dxf") or src_dxf.name)
                    if rec.get("executed") and step_evt.get("after_dxf"):
                        after_p = Path(str(step_evt["after_dxf"]))
                        before_p = Path(str(step_evt.get("before_dxf") or src_dxf))
                        prev_sc = prev_scenes_by_dxf.get(tgt_name)
                        if prev_sc is None and before_p.is_file():
                            prev_sc = extract_dxf_vector_scene(
                                before_p,
                                allowed_xref_roots=xref_roots,
                                xref_validator=sandbox.resolve_readable_file,
                            )
                        cur_sc = extract_dxf_vector_scene(
                            after_p,
                            allowed_xref_roots=xref_roots,
                            xref_validator=sandbox.resolve_readable_file,
                        )
                        prev_scenes_by_dxf[tgt_name] = cur_sc
                        if prev_sc is not None:
                            patch = compute_vector_scene_patch(prev_sc, cur_sc)
                            frame = {
                                **patch,
                                "step_index": step_evt.get("step_index"),
                                "total_steps": step_evt.get("total_steps"),
                                "markup_id": rec.get("id"),
                                "action": rec.get("action"),
                            }
                            events.put(("scene_patch", frame))
                    else:
                        events.put(
                            (
                                "markup_status",
                                {
                                    "step_index": step_evt.get("step_index"),
                                    "total_steps": step_evt.get("total_steps"),
                                    "markup_id": rec.get("id"),
                                    "executed": False,
                                    "status": rec.get("status"),
                                    "reason": rec.get("reason"),
                                },
                            )
                        )

                result = run_redline_pdf_to_closeout(
                    src_dxf,
                    src_pdf,
                    out_dir,
                    auto_execute=req.auto_execute,
                    dxf_paths=extra_dxfs,
                    page_dxf_map=resolved_page_map,
                    step_callback=_on_step,
                    cancel_token=cancel_token,
                )
                if cancel_token.is_cancelled:
                    shutil.rmtree(task_dir, ignore_errors=True)
                    return
                artifacts: list[dict[str, Any]] = []
                for p_cand in sorted(out_dir.glob("*")):
                    if p_cand.is_file():
                        artifacts.append(
                            {
                                "name": p_cand.name,
                                "path": str(p_cand),
                                "size": p_cand.stat().st_size,
                                "sha256": sha256_file(p_cand),
                            }
                        )
                rev_path_s = result.get("revised_dxf")
                views_final = (
                    _post_commit_views(Path(str(rev_path_s)), sandbox)
                    if (rev_path_s and Path(str(rev_path_s)).is_file())
                    else {}
                )
                final_payload = _attach_download_urls(
                    {
                        **result,
                        "task_id": task_id,
                        "artifacts": artifacts,
                        **views_final,
                    }
                )
                if cancel_token.is_cancelled:
                    shutil.rmtree(task_dir, ignore_errors=True)
                    return
                sandbox.write_task_metadata(task_id, final_payload)
                if not cancel_token.is_cancelled:
                    events.put(("result", {"ok": True, "task_id": task_id, "payload": final_payload}))
            except RedlineCancelledError:
                shutil.rmtree(task_dir, ignore_errors=True)
            except Exception as exc:
                shutil.rmtree(task_dir, ignore_errors=True)
                if not cancel_token.is_cancelled:
                    events.put(("error", {"ok": False, "error": f"{type(exc).__name__}: {exc}"}))
            finally:
                events.put(None)
                slot.done("worker")

        async def _client_gone() -> bool:
            if cancel_event.is_set():
                return True
            try:
                if await request.is_disconnected():
                    cancel_event.set()
                    return True
            except Exception:
                cancel_event.set()
                return True
            return False

        async def _stream() -> AsyncIterator[str]:
            completed_normally = False
            try:
                if await _client_gone():
                    return
                yield _sse("start", {"dxf_name": src_dxf.name, "pdf_name": src_pdf.name, "auto_execute": req.auto_execute})
                ok_flag = False
                while True:
                    if await _client_gone():
                        return
                    try:
                        item = events.get_nowait()
                    except queue.Empty:
                        await asyncio.sleep(0.01)
                        continue
                    if item is None:
                        break
                    ev_name, ev_data = item
                    if ev_name == "result":
                        ok_flag = bool(ev_data.get("ok"))
                    yield _sse(ev_name, ev_data)
                    if ev_name == "scene_patch" and pace_s > 0:
                        await asyncio.sleep(pace_s)
                if not await _client_gone():
                    yield _sse("done", {"ok": ok_flag})
                    completed_normally = True
            except (asyncio.CancelledError, GeneratorExit):
                cancel_event.set()
                raise
            finally:
                if not completed_normally:
                    cancel_event.set()
                slot.stream_closed()

        try:
            threading.Thread(target=_worker, name="cad-redline-closeout-stream", daemon=True).start()
        except BaseException:
            cancel_event.set()
            slot.abort_unstarted()
            raise
        body = _stream()

        def _finalize_redline_stream() -> None:
            cancel_event.set()
            slot.stream_closed()

        weakref.finalize(body, _finalize_redline_stream)
        return StreamingResponse(
            body,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/v1/mechanical/tolerance-dfm")
    def web_tolerance_dfm(req: WebToleranceDFMRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_tolerance_and_dfm", req.model_dump(exclude_none=True))
        structured = res["structuredContent"]
        if res["isError"]:
            code = _mcp_error_http_status(structured, default_error_status=400)
            return JSONResponse(status_code=code, content=_enrich_error_payload(structured, code))
        return JSONResponse(status_code=200, content=structured)

    @app.post("/api/v1/standards/enterprise-pack")
    def web_enterprise_pack(req: WebEnterprisePackRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_manage_enterprise_pack", req.model_dump(exclude_none=True))
        structured = _attach_download_urls(res["structuredContent"])
        if res["isError"]:
            code = _mcp_error_http_status(structured, default_error_status=400)
            return JSONResponse(status_code=code, content=_enrich_error_payload(structured, code))
        out_dxf = structured.get("output_dxf") or structured.get("output_dxf_path")
        if out_dxf and Path(str(out_dxf)).is_file():
            structured.update(_post_commit_views(Path(str(out_dxf)), sandbox))
        return JSONResponse(status_code=200, content=structured)

    @app.post("/api/v1/electrical/analysis")
    def web_electrical_analysis(req: WebElectricalAnalysisRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_electrical_analysis", req.model_dump(exclude_none=True))
        structured = _attach_download_urls(res["structuredContent"])
        if res["isError"]:
            code = _mcp_error_http_status(structured, default_error_status=400)
            return JSONResponse(status_code=code, content=_enrich_error_payload(structured, code))
        dxf_out = structured.get("dxf_path")
        if dxf_out and Path(str(dxf_out)).is_file():
            structured.update(_post_commit_views(Path(str(dxf_out)), sandbox))
        return JSONResponse(status_code=200, content=structured)

    def _execute_tianzheng_reconstruct_http(
        *,
        src_path: Path,
        output_filename: str = "reconstructed_arch.dxf",
        remove_proxies: bool = True,
        remove_all_proxies: bool = False,
        mode_label: str = "reconstruct_tianzheng",
    ) -> JSONResponse:
        from cad_skill_core.hvac.tianzheng_proxy import reconstruct_tianzheng_file
        from cad_skill_core.path_guard import validate_safe_single_name
        from cad_skill_core.revision.common import sha256_file

        ext_tz = src_path.suffix.lower()
        if ext_tz not in {".dxf", ".dwg"}:
            raise ValueError(f"Tianzheng reconstruction expects a .dxf or .dwg file, got {ext_tz!r}")
        clean_out = validate_safe_single_name(output_filename, label="output_filename")
        if not clean_out.lower().endswith(".dxf"):
            clean_out = f"{clean_out}.dxf"
        task_id, task_dir = sandbox.allocate_task_dir("tzarch")
        out_dxf = task_dir / "output" / clean_out
        out_dxf.parent.mkdir(parents=True, exist_ok=True)
        try:
            stats = reconstruct_tianzheng_file(
                src_path,
                out_dxf,
                remove_proxies=remove_proxies,
                remove_all_proxies=remove_all_proxies,
            )
        except Exception:
            shutil.rmtree(task_dir, ignore_errors=True)
            raise
        arts = [
            {
                "name": out_dxf.name,
                "path": str(out_dxf),
                "size": out_dxf.stat().st_size,
                "sha256": sha256_file(out_dxf),
            }
        ]
        payload = _attach_download_urls(
            {
                "status": "reconstructed",
                "task_id": task_id,
                "domain": "hvac_tianzheng",
                "mode": mode_label,
                "source_path": str(src_path),
                "output_dxf": str(out_dxf),
                "dxf_path": str(out_dxf),
                "proxy_summary": {
                    "walls_detected": int(stats.get("walls_reconstructed", 0)),
                    "openings_detected": int(stats.get("openings_reconstructed", 0)),
                    "stairs_detected": int(stats.get("stairs_reconstructed", 0)),
                    "columns_detected": int(stats.get("columns_reconstructed", 0)),
                    "tch_classes": list(stats.get("tch_classes") or []),
                },
                "reconstruction": stats,
                **stats,
                "artifacts": arts,
                **_post_commit_views(out_dxf, sandbox),
            }
        )
        sandbox.write_task_metadata(task_id, payload)
        return JSONResponse(status_code=200, content=payload)

    @app.post("/api/v1/hvac/reconstruct-tianzheng")
    def web_hvac_reconstruct_tianzheng(req: WebTianzhengReconstructRequest) -> JSONResponse:
        try:
            sandbox.enforce_http_policy("cad_reconstruct_tianzheng", mutating=(not req.inspect_only))
            raw_p = req.source_path or req.dxf_path
            if req.inspect_only or req.tianzheng_bim_graph:
                res = call_mcp_tool(
                    sandbox,
                    "cad_reconstruct_tianzheng",
                    {
                        "source_path": raw_p,
                        "task_id": req.task_id,
                        "artifact_name": req.artifact_name,
                        "output_filename": req.output_filename,
                        "remove_proxies": req.remove_proxies,
                        "remove_all_proxies": req.remove_all_proxies,
                        "inspect_only": req.inspect_only,
                        "tianzheng_bim_graph": req.tianzheng_bim_graph,
                    },
                )
                structured_tz = _attach_download_urls(res["structuredContent"])
                if res["isError"]:
                    st_code = _mcp_error_http_status(structured_tz, default_error_status=400)
                    return JSONResponse(
                        status_code=st_code,
                        content=_enrich_error_payload(structured_tz, st_code),
                    )
                return JSONResponse(status_code=200, content=structured_tz)
            if bool(raw_p) == bool(req.task_id):
                raise ValueError("provide exactly one of dxf_path/source_path or task_id")
            src_file = (
                sandbox.resolve_task_artifact(req.task_id, req.artifact_name)
                if req.task_id is not None
                else sandbox.resolve_readable_file(raw_p)  # type: ignore[arg-type]
            )
            return _execute_tianzheng_reconstruct_http(
                src_path=src_file,
                output_filename=req.output_filename,
                remove_proxies=req.remove_proxies,
                remove_all_proxies=req.remove_all_proxies,
            )
        except MCPSandboxError as exc:
            st_code = _sandbox_http_status(exc, missing_status=404)
            return JSONResponse(
                status_code=st_code,
                content=_enrich_error_payload(
                    {"status": "error", "error": str(exc), "error_type": type(exc).__name__},
                    st_code,
                ),
            )
        except Exception as exc:
            return JSONResponse(status_code=400, content={"status": "error", "error": str(exc)})

    @app.post("/api/v1/hvac/generate")
    def web_hvac_generate(req: WebHVACRequest) -> JSONResponse:
        from cad_skill_core.hvac import (
            HeatingNetworkModel,
            PipeSegmentEdge,
            RadiatorGroupNode,
            RiserGroupNode,
            ScheduleEntry,
            SpecialtyDeviceNode,
            audit_hvac_drawing_set,
            audit_single_hvac_dxf,
            generate_hvac_axonometric_sheet,
            generate_hvac_notes_and_schedule_sheet,
            validate_heating_network_model,
        )
        from cad_skill_core.inspection.rubric_scorer import score_dxf_drawing
        from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
        from cad_skill_core.revision.common import sha256_file

        try:
            eff_hvac_mode = req._legacy_mode or req.mode
            if eff_hvac_mode in {"reconstruct_tianzheng", "audit_dxf"}:
                if eff_hvac_mode == "audit_dxf":
                    sandbox.enforce_http_policy("cad_audit_hvac", mutating=False)
                else:
                    sandbox.enforce_http_policy("cad_reconstruct_tianzheng", mutating=True)
                if req.task_id:
                    src_dxf = sandbox.resolve_task_artifact(req.task_id, req.artifact_name)
                elif req.dxf_path:
                    src_dxf = sandbox.resolve_readable_file(req.dxf_path)
                else:
                    raise ValueError("provide dxf_path or task_id")
                if eff_hvac_mode == "audit_dxf":
                    rep = audit_single_hvac_dxf(src_dxf)
                    return JSONResponse(status_code=200, content={"status": "audited", "mode": eff_hvac_mode, "report": rep})
                return _execute_tianzheng_reconstruct_http(
                    src_path=src_dxf,
                    output_filename="reconstructed_arch.dxf",
                    remove_proxies=True,
                    remove_all_proxies=False,
                    mode_label=eff_hvac_mode,
                )

            if (
                req.mode == "suite"
                or req.model is not None
                or req.spec is not None
                or req.model_path is not None
                or req.base_dxf_path is not None
                or req.base_task_id is not None
                or req.sheets is not None
                or req.tianzheng_bim_graph
            ):
                resolved_inline_model = req.model if req.model is not None else (req.spec if req.spec else None)
                mcp_hvac_args: dict[str, Any] = {
                    "mode": req.mode,
                    "model": resolved_inline_model,
                    "model_path": req.model_path,
                    "base_dxf_path": req.base_dxf_path,
                    "base_task_id": req.base_task_id,
                    "base_artifact_name": req.base_artifact_name,
                    "sheets": req.sheets,
                    "project_name": req.project_name,
                    "organization": req.organization,
                    "riser_count": req.riser_count,
                    "floors": req.floors,
                    "supply_temp_c": req.supply_temp_c,
                    "return_temp_c": req.return_temp_c,
                    "return_arrangement": req.return_arrangement,
                    "include_audit": req.include_audit,
                    "export_pdf_png": req.export_pdf_png,
                    "auto_size": req.auto_size,
                    "tianzheng_bim_graph": req.tianzheng_bim_graph,
                    "include_image_base64": req.include_image_base64,
                }
                res_hv = call_mcp_tool(
                    sandbox,
                    "cad_generate_hvac",
                    {k: v for k, v in mcp_hvac_args.items() if v is not None},
                )
                structured_hv = _attach_download_urls(res_hv["structuredContent"])
                if res_hv["isError"]:
                    st_hv = _mcp_error_http_status(structured_hv, default_error_status=422)
                    return JSONResponse(status_code=st_hv, content=_enrich_error_payload(structured_hv, st_hv))
                return JSONResponse(status_code=200, content=structured_hv)

            sandbox.enforce_http_policy("cad_generate_hvac", mutating=True)
            if (
                not math.isfinite(req.supply_temp_c)
                or not math.isfinite(req.return_temp_c)
                or not (float(req.supply_temp_c) > float(req.return_temp_c) + 2.0)
            ):
                raise ValueError(
                    f"供水温度 ({req.supply_temp_c}℃) 必须高于回水温度 ({req.return_temp_c}℃) 至少 2.0℃ "
                    "(supply_temp_c > return_temp_c + 2.0)"
                )
            delta_t = float(req.supply_temp_c) - float(req.return_temp_c)

            def _flow_from_kw(q_kw: float) -> int:
                if q_kw <= 0.0:
                    return 0
                return max(1, int(round((3600.0 * q_kw) / (4.187 * delta_t))))

            from cad_skill_core.hvac.drafter import select_hvac_pipe_diameter

            n_risers = req.riser_count
            n_floors = req.floors
            is_reverse_return = req.return_arrangement == "reverse"
            room_num_width = max(2, len(str(n_risers)))

            def _format_room_no(fl_num: int, riser_zero_idx: int) -> str:
                return f"{fl_num}{riser_zero_idx + 1:0{room_num_width}d}"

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
                riser_flow = _flow_from_kw(riser_heat_w / 1000.0)
                riser_specs.append((idx, rid, side, bay, x_mm, y_mm, sec_per_floor, riser_sec, riser_flow))

            total_heat_load_kw = round(total_sections * 0.082, 2)
            design_flow_kg_h = _flow_from_kw(total_heat_load_kw)
            entrance_main_hyd = select_hvac_pipe_diameter(design_flow_kg_h, is_main=True)
            entrance_main_dn = entrance_main_hyd["dn"]

            risers: list[RiserGroupNode] = []
            radiators: list[RadiatorGroupNode] = []
            segs: list[PipeSegmentEdge] = []
            main_pipe_hydraulics: dict[str, dict[str, Any]] = {}
            riser_hydraulics: dict[str, dict[str, Any]] = {}
            pipe_len_by_dn_m: dict[str, float] = {}

            def _accum_len(dn_label: str, length_m: float) -> None:
                pipe_len_by_dn_m[dn_label] = round(pipe_len_by_dn_m.get(dn_label, 0.0) + float(length_m), 1)

            n_bays = max(1, (n_risers + 1) // 2)
            bay_flows: dict[int, int] = {}
            for _i, _rid, _side, b_idx, _xm, _ym, _spf, _rsec, r_flw in riser_specs:
                bay_flows[b_idx] = bay_flows.get(b_idx, 0) + r_flw

            for b_idx in range(n_bays):
                bay_x = 6000.0 + b_idx * 7200.0
                prev_bay_x = 0.0 if b_idx == 0 else (6000.0 + (b_idx - 1) * 7200.0)
                seg_len_m = round(abs(bay_x - prev_bay_x) / 1000.0, 1)
                downstream_flow = sum(bay_flows.get(k, 0) for k in range(b_idx, n_bays))
                cumulative_return_flow = (
                    sum(bay_flows.get(k, 0) for k in range(0, b_idx + 1))
                    if is_reverse_return
                    else downstream_flow
                )
                supp_hyd = select_hvac_pipe_diameter(downstream_flow, is_main=True)
                retn_hyd = select_hvac_pipe_diameter(cumulative_return_flow, is_main=True)
                main_pipe_hydraulics[f"g{b_idx + 1}"] = {"flow_kg_h": downstream_flow, **supp_hyd}
                main_pipe_hydraulics[f"h{b_idx + 1}"] = {"flow_kg_h": cumulative_return_flow, **retn_hyd}
                _accum_len(supp_hyd["dn"], seg_len_m)
                _accum_len(retn_hyd["dn"], seg_len_m)

                ms_node = f"MS{b_idx}"
                mr_node = f"MR{b_idx}"
                prev_s_bay = "THERMAL_ENTRANCE" if b_idx == 0 else f"MS{b_idx - 1}"
                segs.append(
                    PipeSegmentEdge(
                        f"g{b_idx + 1}",
                        "supply_main",
                        supp_hyd["dn"],
                        (prev_bay_x, 8000.0, n_floors * 3300.0 - 500.0),
                        (bay_x, 8000.0, n_floors * 3300.0 - 500.0),
                        seg_len_m,
                        downstream_flow,
                        from_node=prev_s_bay,
                        to_node=ms_node,
                    )
                )
                if is_reverse_return:
                    retn_from = mr_node
                    retn_to = f"MR{b_idx + 1}" if b_idx < n_bays - 1 else "TURN"
                    next_bay_x = (6000.0 + (b_idx + 1) * 7200.0) if b_idx < n_bays - 1 else (bay_x + 4000.0)
                    retn_len_m = round(abs(next_bay_x - bay_x) / 1000.0, 1)
                    retn_p0 = (bay_x, 8000.0, -500.0)
                    retn_p1 = (next_bay_x, 8000.0, -500.0)
                else:
                    retn_from = mr_node
                    retn_to = f"MR{b_idx - 1}" if b_idx > 0 else "THERMAL_ENTRANCE"
                    retn_len_m = seg_len_m
                    retn_p0 = (bay_x, 8000.0, -500.0)
                    retn_p1 = (prev_bay_x, 8000.0, -500.0)
                segs.append(
                    PipeSegmentEdge(
                        f"h{b_idx + 1}",
                        "return_main",
                        retn_hyd["dn"],
                        retn_p0,
                        retn_p1,
                        retn_len_m,
                        cumulative_return_flow,
                        from_node=retn_from,
                        to_node=retn_to,
                    )
                )

            for idx, rid, side, bay, x_mm, y_mm, sec_per_floor, riser_sec, riser_flow in riser_specs:
                sec_map = {f"{fl}F": sec_per_floor for fl in floor_tuple}
                branch_flow = _flow_from_kw((sec_per_floor * 82) / 1000.0)
                branch_hyd = select_hvac_pipe_diameter(branch_flow, is_main=False)
                branch_dn = branch_hyd["dn"]

                # Dynamic N-story riser hydraulic sizing: accumulate thermal load from top floor down to 1F
                diameters_by_seg: dict[str, str] = {}
                seg_hyd_detail: dict[str, dict[str, Any]] = {}
                for fl_hi in range(n_floors, 1, -1):
                    floors_accum = n_floors - fl_hi + 1
                    q_cum_kw = round((floors_accum * sec_per_floor * 82) / 1000.0, 3)
                    g_cum = _flow_from_kw(q_cum_kw)
                    seg_hyd = select_hvac_pipe_diameter(g_cum, is_main=False)
                    seg_key = f"{fl_hi}F_to_{fl_hi - 1}F"
                    diameters_by_seg[seg_key] = seg_hyd["dn"]
                    seg_hyd_detail[seg_key] = {"q_cum_kw": q_cum_kw, "flow_kg_h": g_cum, **seg_hyd}
                    _accum_len(seg_hyd["dn"], 3.3 * 2.0)

                riser_trunk_hyd = select_hvac_pipe_diameter(riser_flow, is_main=False)
                riser_trunk_dn = riser_trunk_hyd["dn"]
                diameters_by_seg["1F_to_main"] = riser_trunk_dn
                seg_hyd_detail["1F_to_main"] = {
                    "q_cum_kw": round((riser_sec * 82) / 1000.0, 3),
                    "flow_kg_h": riser_flow,
                    **riser_trunk_hyd,
                }
                _accum_len(riser_trunk_dn, 3.3 * 2.0)
                riser_hydraulics[rid] = seg_hyd_detail

                risers.append(
                    RiserGroupNode(
                        riser_id=rid,
                        position_label=f"{'北' if side == 'north' else '南'}侧{bay + 1}跨",
                        room_range=f"{_format_room_no(1, idx)}～{_format_room_no(n_floors, idx)}",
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
                        diameters_by_segment=diameters_by_seg,
                        loop_dp_kpa=round(16.5 + n_floors * 0.45 + idx * 0.5, 2),
                        balancing_dp_pa=max(0, (n_risers - 1 - idx) * 350),
                        balancing_valve_dn=riser_trunk_dn,
                    )
                )

                ms_node = f"MS{bay}"
                mr_node = f"MR{bay}"
                segs.append(
                    PipeSegmentEdge(
                        f"{rid}-S",
                        "riser_supply",
                        riser_trunk_dn,
                        (x_mm - 150.0, y_mm, n_floors * 3300.0 - 500.0),
                        (x_mm - 150.0, y_mm, 200.0),
                        round(n_floors * 3.3, 2),
                        riser_flow,
                        from_node=ms_node,
                        to_node=f"{rid}_S",
                    )
                )
                segs.append(
                    PipeSegmentEdge(
                        f"{rid}-R",
                        "riser_return",
                        riser_trunk_dn,
                        (x_mm + 150.0, y_mm, n_floors * 3300.0),
                        (x_mm + 150.0, y_mm, -500.0),
                        round(n_floors * 3.3, 2),
                        riser_flow,
                        from_node=f"{rid}_R",
                        to_node=mr_node,
                    )
                )
                for fl in floor_tuple:
                    room_no = _format_room_no(fl, idx)
                    rad_id = f"RAD-{room_no}"
                    rad_x_mm = x_mm + 1200.0
                    z_fl_m = round((fl - 1) * 3.3, 3)
                    z_fl_mm = z_fl_m * 1000.0
                    rad_half_len_mm = 0.5 * max(420.0, min(1350.0, sec_per_floor * 65.0))
                    rad_port_x_mm = rad_x_mm - rad_half_len_mm
                    br_supp_len_m = round(abs(rad_port_x_mm - (x_mm - 150.0)) / 1000.0, 2)
                    br_retn_len_m = round(abs(rad_port_x_mm - (x_mm + 150.0)) / 1000.0, 2)
                    radiators.append(
                        RadiatorGroupNode(
                            rad_id,
                            fl,
                            room_no,
                            "办公室",
                            rid,
                            "TZ4-6-5",
                            sec_per_floor,
                            (sec_per_floor,),
                            rad_x_mm,
                            y_mm,
                            z_fl_m,
                            branch_dn=branch_dn,
                        )
                    )
                    segs.append(
                        PipeSegmentEdge(
                            f"BS-{rad_id}",
                            "branch_supply",
                            branch_dn,
                            (x_mm - 150.0, y_mm, z_fl_mm + 650.0),
                            (rad_port_x_mm, y_mm, z_fl_mm + 650.0),
                            br_supp_len_m,
                            branch_flow,
                            from_node=f"{rid}_S",
                            to_node=rad_id,
                        )
                    )
                    segs.append(
                        PipeSegmentEdge(
                            f"BR-{rad_id}",
                            "branch_return",
                            branch_dn,
                            (rad_port_x_mm, y_mm, z_fl_mm + 150.0),
                            (x_mm + 150.0, y_mm, z_fl_mm + 150.0),
                            br_retn_len_m,
                            branch_flow,
                            from_node=rad_id,
                            to_node=f"{rid}_R",
                        )
                    )
                    _accum_len(branch_dn, br_supp_len_m + br_retn_len_m)

            bldg_len = max(18000.0, 6000.0 + ((n_risers + 1) // 2) * 7200.0 + 4000.0)
            if is_reverse_return:
                z1_len_m = round((6000.0 + ((n_risers + 1) // 2) * 7200.0) / 1000.0, 1)
                segs.append(
                    PipeSegmentEdge(
                        "Z1",
                        "total_return_main",
                        entrance_main_dn,
                        (6000.0 + ((n_risers + 1) // 2) * 7200.0, 7500.0, -650.0),
                        (0.0, 7500.0, -650.0),
                        z1_len_m,
                        design_flow_kg_h,
                        from_node="TURN",
                        to_node="THERMAL_ENTRANCE",
                    )
                )
                main_pipe_hydraulics["Z1"] = {"flow_kg_h": design_flow_kg_h, **entrance_main_hyd}
                _accum_len(entrance_main_dn, z1_len_m)

            max_main_v = max((float(v["velocity_m_s"]) for v in main_pipe_hydraulics.values()), default=0.0)
            hydraulic_exceedances: list[dict[str, Any]] = []
            exceeded_dns: set[str] = set()
            for seg_id_k, hyd_v in main_pipe_hydraulics.items():
                if not bool(hyd_v.get("within_limits", True)):
                    exceeded_dns.add(str(hyd_v["dn"]))
                    hydraulic_exceedances.append({"segment_id": seg_id_k, "scope": "main", **hyd_v})
            for rid_k, r_seg_map in riser_hydraulics.items():
                for r_seg_k, hyd_v in r_seg_map.items():
                    if not bool(hyd_v.get("within_limits", True)):
                        exceeded_dns.add(str(hyd_v["dn"]))
                        hydraulic_exceedances.append(
                            {"segment_id": f"{rid_k}:{r_seg_k}", "scope": "riser", **hyd_v}
                        )
            hydraulic_sizing_exceeded = bool(hydraulic_exceedances or not entrance_main_hyd.get("within_limits", True))

            bal_dns_sorted = sorted({r.balancing_valve_dn for r in risers}, key=lambda s: int(s[2:]))
            bal_spec_str = "/".join(bal_dns_sorted) + " PN16"
            branch_dns_sorted = sorted({rad.branch_dn for rad in radiators}, key=lambda s: int(s[2:]))
            branch_spec_str = "/".join(branch_dns_sorted) + " PN16"
            exp_vol_m3 = round(max(0.15, 0.0032 * total_heat_load_kw), 2)
            arrangement_zh = "同程式" if is_reverse_return else "异程式"
            sys_type_str = f"垂直双管、上供下回、{arrangement_zh}"
            all_riser_dns_sorted = sorted(
                {dn for r in risers for dn in r.diameters_by_segment.values()},
                key=lambda s: int(s[2:]),
            )
            riser_dn_span = (
                f"{all_riser_dns_sorted[0]}～{all_riser_dns_sorted[-1]}"
                if len(all_riser_dns_sorted) >= 2
                else (all_riser_dns_sorted[0] if all_riser_dns_sorted else "DN20")
            )

            sched_entries = [
                ScheduleEntry(1, "散热设备", "四柱铸铁散热器", "TZ4-6-5", "片", str(total_sections), "窗下明装"),
                ScheduleEntry(2, "阀门配件", "温控阀+锁闭调节阀", branch_spec_str, "套", str(len(radiators)), "每组散热器供回水支管"),
                ScheduleEntry(3, "平衡调节", "自力式压差平衡阀", bal_spec_str, "只", str(n_risers), "双管立管回水底部"),
                ScheduleEntry(4, "干管阀门", "法兰截止/闸阀", f"{entrance_main_dn} PN16", "只", "4", "热力入口供回水总管"),
            ]
            for dn_idx, dn_key in enumerate(sorted(pipe_len_by_dn_m, key=lambda s: int(s[2:])), start=5):
                pipe_remark = (
                    "GB/T 3091 水力选径 [超限]"
                    if dn_key in exceeded_dns
                    else "GB/T 3091 水力选径"
                )
                sched_entries.append(
                    ScheduleEntry(
                        dn_idx,
                        "采暖管材",
                        "热镀锌/无缝焊接钢管",
                        dn_key,
                        "m",
                        f"{pipe_len_by_dn_m[dn_key]:g}",
                        pipe_remark,
                    )
                )

            ent_v = float(entrance_main_hyd["velocity_m_s"])
            ent_v_cap = float(entrance_main_hyd.get("max_velocity_m_s", 1.5))
            ent_rm = float(entrance_main_hyd["specific_friction_pa_m"])
            ent_rm_cap = float(entrance_main_hyd.get("max_specific_friction_pa_m", 70.0))
            if ent_v <= ent_v_cap and ent_rm <= ent_rm_cap:
                ent_hyd_note = f"设计流速 {ent_v}m/s≤{ent_v_cap:g}m/s"
            else:
                v_rel = f"{ent_v}m/s>{ent_v_cap:g}m/s" if ent_v > ent_v_cap else f"{ent_v}m/s≤{ent_v_cap:g}m/s"
                rm_rel = f"比摩阻 {ent_rm}Pa/m>{ent_rm_cap:g}Pa/m" if ent_rm > ent_rm_cap else f"比摩阻 {ent_rm}Pa/m≤{ent_rm_cap:g}Pa/m"
                ent_hyd_note = f"设计流速 {v_rel}，{rm_rel} [超限]"

            disc_notes = (
                [
                    {
                        "id": "CHK-ERR-HYD",
                        "summary_short": (
                            f"水力选径超限：{entrance_main_dn} 总干管流速 {ent_v}m/s、比摩阻 {ent_rm}Pa/m 超出 GB 50736 上限 [超限]。"
                        ),
                    }
                ]
                if hydraulic_sizing_exceeded
                else [{"id": "CHK-01", "summary_short": "立管编号、片数与材料表全图单一拓扑源一致性核查通过。"}]
            )

            model = HeatingNetworkModel(
                schema="hvac-network-model/v1",
                project_name=req.project_name,
                organization=req.organization,
                advisors="CAD Studio",
                design_standard="GB/T 50114-2010",
                parameters={
                    "supply_temp_c": req.supply_temp_c,
                    "return_temp_c": req.return_temp_c,
                    "delta_t_c": round(delta_t, 3),
                    "outdoor_temp_c": -3.4,
                    "heated_area_m2": round(n_floors * bldg_len * 16.0 / 1000.0, 1),
                    "total_heat_load_kw": total_heat_load_kw,
                    "design_flow_kg_h": design_flow_kg_h,
                    "most_unfavorable_dp_kpa": round(16.5 + n_floors * 0.45 + (n_risers - 1) * 0.5, 2),
                    "total_radiator_sections": total_sections,
                    "total_radiator_groups": len(radiators),
                    "radiator_code": "TZ4-6-5",
                    "radiator_model_short": "TZ4-6-5铸铁散热器",
                    "system_type": sys_type_str,
                    "return_arrangement": req.return_arrangement,
                    "entrance_supply_dn": entrance_main_dn,
                    "max_main_velocity_m_s": max_main_v,
                    "hydraulic_sizing_exceeded": hydraulic_sizing_exceeded,
                    "hydraulic_exceedances": hydraulic_exceedances,
                    "main_pipe_hydraulics": main_pipe_hydraulics,
                    "riser_hydraulics": riser_hydraulics,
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
                        f"{exp_vol_m3:g}m³",
                        1,
                        n_floors,
                        (-1000.0, 8000.0, n_floors * 3300.0 + 1500.0),
                    )
                ],
                schedule_entries=sched_entries,
                design_notes=[
                    (
                        f"1. 本工程采用上供下回垂直双管{arrangement_zh}机械循环热水供暖系统，"
                        f"设计供回水温度 {req.supply_temp_c:g}/{req.return_temp_c:g}℃，"
                        f"总干管管径 {entrance_main_dn}（{ent_hyd_note}），"
                        f"立管按各层累计负荷变径（{riser_dn_span}）。"
                    ),
                    "2. 图层、线型、比例及阀门图块均严格执行《暖通空调制图标准》GB/T 50114-2010 与《民用建筑供暖通风与空气调节设计规范》GB 50736-2012。",
                ],
                discrepancy_notes=disc_notes,
            )
            topo_check = validate_heating_network_model(model)
            task_id, task_dir = sandbox.allocate_task_dir("hvac")
            out_dir = task_dir / "output"
            out_dir.mkdir(parents=True, exist_ok=True)
            out_dxf = out_dir / "drawing.dxf"
            if req.mode == "axonometric":
                sheet_meta = generate_hvac_axonometric_sheet(model, out_dxf)
            else:
                sheet_meta = generate_hvac_notes_and_schedule_sheet(model, out_dxf)
            model_json_p = model.save_json(out_dir / "hvac-network-model.json")
            hvac_audit = audit_single_hvac_dxf(
                out_dxf,
                model=model,
                expected_riser_ids=tuple(r.riser_id for r in risers),
            )
            eff_sheet_key = "axonometric" if req.mode == "axonometric" else "notes_schedule"
            drawing_set_audit = audit_hvac_drawing_set(
                model,
                {eff_sheet_key: out_dxf},
                expected_sheet_keys=(eff_sheet_key,),
            )
            overall_ok = bool(
                topo_check.get("valid", False)
                and hvac_audit.get("passed", False)
                and drawing_set_audit.get("overall_passed", False)
                and not hydraulic_sizing_exceeded
            )
            rubric_dict = score_dxf_drawing(out_dxf).to_dict()
            acc_dict = run_unified_acceptance(
                out_dxf,
                tier="light",
                supersede_stale_acceptance=True,
                output_report_path=out_dir / "acceptance-report.json",
            )
            arts = [
                {
                    "name": p.name,
                    "path": str(p),
                    "size": p.stat().st_size,
                    "sha256": sha256_file(p),
                }
                for p in (out_dxf, model_json_p)
                if p.is_file()
            ]
            raw_payload: dict[str, Any] = {
                "status": "generated" if overall_ok else "failed",
                "audit_passed": overall_ok,
                "overall_passed": overall_ok,
                "task_id": task_id,
                "domain": "hvac",
                "mode": req.mode,
                "dxf_path": str(out_dxf),
                "parameters": dict(model.parameters),
                "design_flow_kg_h": design_flow_kg_h,
                "total_heat_load_kw": total_heat_load_kw,
                "entrance_supply_dn": entrance_main_dn,
                "max_main_velocity_m_s": max_main_v,
                "room_ids": [rad.room_id for rad in radiators],
                "riser_flows_kg_h": {r.riser_id: r.flow_kg_h for r in risers},
                "topology_validation": topo_check,
                "hvac_audit": hvac_audit,
                "drawing_set_audit": drawing_set_audit,
                "rubric_score": rubric_dict,
                "unified_acceptance": acc_dict,
                "artifacts": arts,
                **sheet_meta,
                **_post_commit_views(out_dxf, sandbox),
            }
            if not overall_ok:
                err_msgs = [
                    str(it.get("message", ""))
                    for it in (*topo_check.get("issues", ()), *hvac_audit.get("issues", ()))
                    if it.get("severity") == "error" and it.get("message")
                ]
                err_summary = err_msgs[0] if err_msgs else "暖通管网水力或拓扑一致性校核未通过"
                raw_payload["error"] = err_summary
                raw_payload["detail"] = err_summary
            payload = _attach_download_urls(raw_payload)
            sandbox.write_task_metadata(task_id, payload)
            return JSONResponse(status_code=200 if overall_ok else 422, content=payload)
        except MCPSandboxError as exc:
            st_code = _sandbox_http_status(exc, missing_status=404)
            return JSONResponse(
                status_code=st_code,
                content=_enrich_error_payload(
                    {"status": "error", "error": str(exc), "error_type": type(exc).__name__},
                    st_code,
                ),
            )
        except Exception as exc:
            return JSONResponse(status_code=400, content={"status": "error", "error": str(exc)})

    @app.post("/api/v1/civil/generate")
    def web_civil_generate(req: WebCivilGenerateRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_generate_civil_bridge", req.model_dump())
        structured = _attach_download_urls(res["structuredContent"])
        status_code = _mcp_error_http_status(structured, default_error_status=422) if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    def _dispatch_mcp_rest_tool(
        tool_name: str, req: BaseModel, *, default_error_status: int = 400
    ) -> JSONResponse:
        res = call_mcp_tool(sandbox, tool_name, req.model_dump(exclude_unset=True))
        structured = _attach_download_urls(res["structuredContent"])
        if res["isError"]:
            st_code = _mcp_error_http_status(structured, default_error_status=default_error_status)
            return JSONResponse(status_code=st_code, content=_enrich_error_payload(structured, st_code))
        return JSONResponse(status_code=200, content=structured)

    @app.post("/api/v1/doctor")
    def web_doctor(req: DoctorArgs) -> JSONResponse:
        return _dispatch_mcp_rest_tool("cad_doctor", req)

    @app.post("/api/v1/tasks/validate-spec")
    def web_validate_spec(req: ValidateSpecArgs) -> JSONResponse:
        return _dispatch_mcp_rest_tool("cad_validate_spec", req)

    @app.post("/api/v1/standards/learn")
    def web_learn_standard(req: LearnStandardArgs) -> JSONResponse:
        return _dispatch_mcp_rest_tool("cad_learn_standard", req)

    @app.post("/api/v1/mechanical/generate-2d")
    def web_generate_mechanical_2d(req: GenerateMechanical2DArgs) -> JSONResponse:
        return _dispatch_mcp_rest_tool("cad_generate_mechanical_2d", req, default_error_status=422)

    @app.post("/api/v1/electrical/generate-sld")
    def web_generate_electrical_sld(req: GenerateElectricalSLDArgs) -> JSONResponse:
        return _dispatch_mcp_rest_tool("cad_generate_electrical_sld", req, default_error_status=422)

    @app.post("/api/v1/civil/generate-pavement")
    def web_generate_pavement(req: GeneratePavementArgs) -> JSONResponse:
        return _dispatch_mcp_rest_tool("cad_generate_pavement", req, default_error_status=422)

    @app.post("/api/v1/mechanical/generate-3d")
    def web_generate_3d(req: Generate3DArgs) -> JSONResponse:
        return _dispatch_mcp_rest_tool("cad_generate_3d", req, default_error_status=422)

    @app.post("/api/v1/mechanical/project-3d-spec")
    def web_project_3d_to_2d(req: Project3DTo2DArgs) -> JSONResponse:
        return _dispatch_mcp_rest_tool("cad_project_3d_to_2d", req, default_error_status=422)

    @app.post("/api/v1/drivers/query")
    def web_query_drivers(req: ListDriversArgs) -> JSONResponse:
        return _dispatch_mcp_rest_tool("cad_list_drivers", req)

    @app.post("/api/v1/tasks/verify-roundtrip")
    def web_verify_roundtrip(req: VerifyRoundTripArgs) -> JSONResponse:
        return _dispatch_mcp_rest_tool("cad_verify_roundtrip", req)

    @app.post("/api/v1/viewer/open")
    def web_open_viewer(req: OpenViewerArgs) -> JSONResponse:
        return _dispatch_mcp_rest_tool("cad_open_viewer", req)

    @app.post("/api/v1/hvac/audit")
    def web_audit_hvac(req: AuditHVACArgs) -> JSONResponse:
        return _dispatch_mcp_rest_tool("cad_audit_hvac", req)

    @app.get("/api/v1/tasks/{task_id}")
    def get_task(task_id: str) -> dict[str, Any]:
        try:
            meta = sandbox.read_task_metadata(task_id)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=_sandbox_http_status(exc, missing_status=404), detail=str(exc)) from exc
        return _attach_download_urls(meta)

    @app.get("/api/v1/tasks/{task_id}/artifacts/{filename}")
    def download_artifact(task_id: str, filename: str) -> Response:
        try:
            if task_id.casefold().startswith(CATPART_REVIEW_TASK_PREFIX + "-"):
                # A failed or incomplete review must never expose a staging file by name.
                sandbox.enforce_http_policy("cad_project_external_3d")
                meta = sandbox.read_task_metadata(task_id)
                if (meta.get("action") != "review_solid_and_fills"
                        or Path(meta.get("output_bundle_path") or "").name != filename):
                    raise HTTPException(status_code=404, detail="No published review ZIP with this name.")
                try:
                    bundle = review_bundle_artifact(
                        meta, sandbox.resolve_task_dir(task_id) / "output",
                        resolve_artifact=lambda name: sandbox.resolve_task_artifact(task_id, name),
                    )
                except MCPSandboxError:
                    raise
                except ValueError as exc:
                    raise HTTPException(status_code=409, detail="The published review ZIP has changed.") from exc
                artifact_path = Path(bundle["path"])
            else:
                artifact_path = sandbox.resolve_task_artifact(task_id, filename)
                if artifact_path.suffix.lower() in {".dwg", ".pdf"}:
                    # Send exactly the bytes checked against the approved digest, even if
                    # another process changes the path before the response is consumed.
                    with artifact_path.open("rb") as source:
                        data = source.read(32 * 1024 * 1024 + 1)
                    if len(data) > 32 * 1024 * 1024:
                        raise HTTPException(status_code=413, detail="Artifact exceeds the download limit.")
                    digest = hashlib.sha256(data).hexdigest()
                    role = sandbox.check_published_product(task_id, artifact_path, digest=digest)
                    return Response(content=data, media_type=_MEDIA_TYPES.get(artifact_path.suffix.lower()), headers={
                        "Content-Disposition": f"attachment; filename*=utf-8''{quote(artifact_path.name)}",
                        "X-CAD-Artifact-Role": role,
                        "X-CAD-Delivery-Allowed": "true" if role == "delivery" else "false",
                        "X-CAD-SHA256": digest,
                    })
        except MCPSandboxError as exc:
            raise HTTPException(status_code=_sandbox_http_status(exc, missing_status=404), detail=str(exc)) from exc
        media_type = _MEDIA_TYPES.get(artifact_path.suffix.lower(), "application/octet-stream")
        return FileResponse(path=artifact_path, filename=artifact_path.name, media_type=media_type)

    # Phase 5 Subprocess-Isolated Async Job Endpoints
    @app.post("/api/v1/jobs", status_code=202)
    def submit_async_job(req: WebGenerateRequest) -> dict[str, Any]:
        tool_name, tool_args = _map_generate_to_tool(req)
        try:
            sandbox.enforce_http_policy(tool_name, mutating=True)
            return job_manager.submit_job(
                tool_name=tool_name,
                arguments=tool_args,
                domain=req.domain,
            )
        except MCPSandboxError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.get("/api/v1/jobs")
    def list_async_jobs(limit: int = 50) -> dict[str, Any]:
        return {"jobs": job_manager.list_jobs(limit=limit)}

    @app.post("/api/v1/jobs/{job_id:path}/cancel")
    def cancel_async_job(job_id: str) -> JSONResponse:
        try:
            sandbox.enforce_http_policy(mutating=True)
            rec = job_manager.cancel_job(job_id)
            return JSONResponse(status_code=200, content=rec)
        except MCPSandboxError as exc:
            st_code = _sandbox_http_status(exc, missing_status=404)
            return JSONResponse(
                status_code=st_code,
                content=_enrich_error_payload(
                    {"status": "error", "error": str(exc), "error_type": type(exc).__name__},
                    st_code,
                ),
            )

    @app.get("/api/v1/jobs/{job_id:path}")
    def get_async_job(job_id: str) -> dict[str, Any]:
        try:
            return job_manager.get_job(job_id)
        except MCPSandboxError as exc:
            raise HTTPException(
                status_code=_sandbox_http_status(exc, missing_status=404),
                detail=str(exc),
            ) from exc

    return app
