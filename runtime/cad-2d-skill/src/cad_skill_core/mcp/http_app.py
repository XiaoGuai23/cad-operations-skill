"""FastAPI Streamable HTTP MCP endpoint + Auto-Drafting Web Platform & Studio 2.0 API."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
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
from pydantic import BaseModel, ConfigDict, Field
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
                responder = _SSEPassthroughResponder(self.app, self.minimum_size, compresslevel=self.compresslevel)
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
from cad_skill_core.modeling3d import Part3DFamily
from cad_skill_core.process.progress import progress_emitter, stage_event_sink
from cad_skill_core.rendering.vector_scene import extract_dxf_vector_scene
from cad_skill_core.revision.workflow import inventory_drawing
from cad_skill_core.standards.profile import list_builtin_standards

from .protocol import MCPDispatcher, SERVER_INFO, SUPPORTED_PROTOCOL_VERSIONS
from .registry import call_mcp_tool, list_mcp_tools, load_drawing_process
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
    ".md": "text/markdown; charset=utf-8",
    ".yaml": "application/x-yaml",
    ".gif": "image/gif",
    ".html": "text/html; charset=utf-8",
}

_ALLOWED_UPLOAD_EXTS = frozenset(
    {
        ".dxf",
        ".dwg",
        ".md",
        ".txt",
        ".csv",
        ".tsv",
        ".docx",
        ".pdf",
        ".json",
        ".step",
        ".stp",
        ".iges",
        ".igs",
        ".stl",
        ".obj",
        ".glb",
    }
)
_3D_UPLOAD_EXTS = frozenset({".step", ".stp", ".iges", ".igs", ".stl", ".obj", ".glb"})
_MAX_UPLOAD_BYTES = 32 * 1024 * 1024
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


class WebReviseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str | None = None
    dxf_path: str | None = None
    artifact_name: str = "drawing.dxf"
    plan: dict[str, Any]
    dry_run: bool = False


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

    spec: dict[str, Any] = Field(default_factory=dict)
    stem: str = "wwtp_hydraulic_elevation"


class WebLegacyAuditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str | None = None
    dxf_path: str | None = None
    artifact_name: str = "drawing.dxf"
    gap_tolerance_mm: float = 2.0
    auto_clean: bool = False
    close_micro_gaps_tol: float = 0.8


class WebVectorDiffRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    before_dxf_path: str
    after_dxf_path: str
    tolerance: float = 1e-4


class WebInventoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dxf_path: str | None = None
    task_id: str | None = None
    artifact_name: str = "drawing.dxf"


class WebCadSceneRequest(WebInventoryRequest):
    layout_name: str = "Model"


class WebGripEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dxf_path: str
    handle: str
    target_xy: tuple[float, float]
    expected_sha256: str | None = None


class WebProject3DRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_3d_path: str
    project_name: str | None = None
    drawing_number: str = "HLR-01"
    section_mode: Literal["none", "full", "half"] = "none"
    sheet_size: Literal["A0", "A1", "A2", "A3", "A4"] = "A3"


class WebBooleanStepRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_path: str
    tool_path: str
    operation: Literal["cut", "fuse", "common"] = "cut"
    output_name: str = "boolean_result.step"


class WebDiffRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    before_dxf_path: str
    after_dxf_path: str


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
    run_native_delivery: bool | None = None
    driver_preference: Literal["auto", "autocad", "zwcad", "gstarcad", "opensource"] = "autocad"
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
    drawing_set_manifest_path: str | None = None
    comment_ledger_path: str | None = None
    prior_acceptance_report_path: str | None = None
    run_native_delivery: bool | None = None
    driver_preference: Literal["auto", "autocad", "zwcad", "gstarcad", "opensource"] = "autocad"
    supersede_stale_acceptance: bool = False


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


class WebFixtureChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["propagate", "three_round_eval", "public_evidence"] = "propagate"
    assembly_family: Literal["drilling_jig", "flange_bolted_joint", "bearing_cap_assembly"] | None = None
    baseline_task_id: str | None = None
    baseline_config: dict[str, Any] | None = None
    change_prompt: str = ""
    parameter_updates: dict[str, Any] = Field(default_factory=dict)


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
        "consistency_audit",
        "table_audit",
    ] = "full"
    params: dict[str, Any] = Field(default_factory=dict)
    bar_id: str | None = None
    table_text: str | None = None
    table_path: str | None = None


class WebCivilGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    drawing_type: CivilDrawingType = "bridge_elevation"
    spec: dict[str, Any] = Field(default_factory=dict)
    stem: str | None = None


def _dwg_conversion_error(result: dict[str, Any]) -> JSONResponse:
    unavailable = result.get("status") == "unavailable"
    return JSONResponse(
        status_code=422,
        content={
            "status": "dwg_converter_unavailable" if unavailable else "dwg_conversion_failed",
            "detail": result.get("message_zh") or ("DWG 转换器不可用" if unavailable else "图纸转换未通过验证"),
            "error_code": result.get("error_code"),
            "dwg_version": result.get("dwg_version"),
            "driver_reason": result.get("native_reason"),
        },
    )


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
        # (e.g. environmental_wwtp, which has no MCP tool and is handled inline by /generate).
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


def _post_commit_views(dxf_path: Path, sandbox: MCPWorkspaceSandbox | None = None) -> dict[str, Any]:
    """Build post-commit ``scene`` and ``inventory`` views without failing an already-committed edit."""

    views: dict[str, Any] = {}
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


def _memoizable_legacy_audit(fn: Callable[..., Any]) -> Callable[..., Any]:
    if getattr(fn, "__cad_legacy_audit_memo__", False):
        return fn
    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def _wrapper(*args: Any, **kwargs: Any) -> Any:
        memo = _LEGACY_AUDIT_MEMO.get()
        if memo is None:
            return fn(*args, **kwargs)
        try:
            bound = sig.bind(*args, **kwargs)
            bound.apply_defaults()
            items = dict(bound.arguments)
            path = Path(items.pop("dxf_path")).expanduser().resolve(strict=True)
            st = path.stat()
            key = (str(path), st.st_size, st.st_mtime_ns, st.st_ino, tuple(sorted(items.items())))
            hash(key)
        except Exception:
            return fn(*args, **kwargs)
        if key not in memo:
            memo[key] = fn(*args, **kwargs)
        return memo[key]

    _wrapper.__cad_legacy_audit_memo__ = True  # type: ignore[attr-defined]
    return _wrapper


def _install_legacy_audit_memo() -> None:
    from cad_skill_core.inspection import unified_acceptance as _ua_mod
    from . import registry as _registry_mod

    for mod in (_ua_mod, _registry_mod):
        current = getattr(mod, "audit_legacy_dxf", None)
        if callable(current):
            setattr(mod, "audit_legacy_dxf", _memoizable_legacy_audit(current))


@contextmanager
def _shared_legacy_audit() -> Iterator[None]:
    _install_legacy_audit_memo()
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
    """One generate-stream concurrency slot, released once both the worker and the stream finish."""

    def __init__(self, sem: threading.BoundedSemaphore) -> None:
        self._sem = sem
        self._lock = threading.Lock()
        self._pending = {"worker", "stream"}

    def done(self, part: str) -> None:
        with self._lock:
            if part not in self._pending:
                return
            self._pending.discard(part)
            if self._pending:
                return
        self._sem.release()

    def abort(self) -> None:
        with self._lock:
            if not self._pending:
                return
            self._pending.clear()
        self._sem.release()


def create_mcp_http_app(
    workspace_root: Path | None = None,
    *,
    allowed_read_roots: Sequence[Path] | None = None,
    api_key: str | None = None,
    cors_origins: Sequence[str] | None = None,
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
    dispatcher = MCPDispatcher(sandbox)
    job_manager = AsyncCADJobManager(sandbox, max_workers=max_workers)
    # Bounds concurrent /tasks/generate-stream generations like the async job pool.
    stream_slots = threading.BoundedSemaphore(job_manager.max_workers)

    app = FastAPI(
        title="CAD Operations Skill MCP & Web Auto-Drafting Gateway",
        version=SERVER_INFO["version"],
    )
    app.state.sandbox = sandbox
    app.state.dispatcher = dispatcher
    app.state.job_manager = job_manager
    app.state.generate_stream_slots = stream_slots
    app.state.retention_days = _resolve_retention_days(retention_days)
    app.state.retention_sweep_thread = _start_retention_sweep(sandbox, job_manager, app.state.retention_days)

    install_security_middlewares(app, api_key=api_key, cors_origins=cors_origins)

    # _CompatGZipMiddleware excludes `text/event-stream` and emits `Vary: Accept-Encoding`
    # on both gzip and identity responses across all Starlette versions.
    app.add_middleware(_CompatGZipMiddleware, minimum_size=1024)

    @app.exception_handler(RequestValidationError)
    async def _validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        message = _format_validation_errors(exc.errors())
        return JSONResponse(
            status_code=422,
            content={
                "status": "error",
                "error": message,
                "detail": message,
                "errors": jsonable_encoder(exc.errors()),
            },
        )

    @app.exception_handler(Exception)
    async def _unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        message = f"{type(exc).__name__}: {exc}"
        return JSONResponse(status_code=500, content={"status": "error", "error": message, "detail": message})

    @app.get("/", response_class=HTMLResponse)
    @app.get("/showcase", response_class=HTMLResponse)
    def web_showcase(lang: str | None = None) -> HTMLResponse:
        return HTMLResponse(content=render_showcase_html(initial_lang=lang or "zh"), headers=_HTML_SECURITY_HEADERS)

    @app.get("/studio", response_class=HTMLResponse)
    def web_studio(zone: str | None = None, tab: str | None = None) -> HTMLResponse:
        html = render_studio_html(initial_zone=zone, initial_tab=tab)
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

        return probe_dwg_converter_status()

    @app.post("/api/v1/drivers/setup-dwg")
    def setup_dwg_converter_endpoint(request: Request) -> JSONResponse:
        if sandbox.read_only:
            raise HTTPException(status_code=403, detail="当前服务处于 --read-only 只读模式，禁止下载安装外部工具")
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
            return JSONResponse(
                status_code=502,
                content={"status": "error", "detail": f"自动配置 DWG 转换器失败：{exc}"},
            )
        code = 200 if res.get("ready") else 422
        return JSONResponse(status_code=code, content=res)

    @app.get("/api/v1/standards")
    def get_standards() -> dict[str, Any]:
        return {"standards": list_builtin_standards()}

    def _validate_upload_name(filename: str) -> tuple[str, str]:
        if sandbox.read_only:
            raise HTTPException(status_code=403, detail="当前服务处于 --read-only 只读模式，禁止上传文件 (uploads are disabled in READ_ONLY mode)")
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
        # One analysis scope: the DXF bomb pre-scan runs once per unchanged file and the legacy
        # audit computed inside unified acceptance is reused for the `legacy_audit` field.
        with sandbox.reuse_dxf_safety_scans(), _shared_legacy_audit():
            return _process_uploaded_file_inner(dest, clean_name, ext, size, created_paths, sha256_hex)

    def _process_uploaded_file_inner(
        dest: Path, clean_name: str, ext: str, size: int, created_paths: list[Path], sha256_hex: str | None
    ) -> JSONResponse:
        try:
            validated_path = sandbox.resolve_readable_file(dest)
        except MCPSandboxError as exc:
            dest.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail=str(exc)) from exc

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
                )
            except ValueError as exc:
                dest.unlink(missing_ok=True)
                shutil.rmtree(conv_work, ignore_errors=True)
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            finally:
                shutil.rmtree(conv_work, ignore_errors=True)

            if conv.get("status") != "succeeded":
                dest.unlink(missing_ok=True)
                return _dwg_conversion_error(conv)
            raw_conv_dxf = Path(str(conv["dxf_path"])).resolve()
            friendly_dxf = (sandbox.uploads_root / f"{dest.stem}.converted.dxf").resolve()
            created_paths.extend([raw_conv_dxf, friendly_dxf])
            sandbox._assert_within(friendly_dxf, sandbox.uploads_root)
            os.replace(raw_conv_dxf, friendly_dxf)
            cad_dxf_path = sandbox.resolve_readable_file(friendly_dxf)
            payload["original_dwg_path"] = str(validated_path)
            payload["uploaded_path"] = str(cad_dxf_path)
            payload["source_format"] = "dwg"
            payload["dwg_version"] = conv.get("dwg_version")
            payload["conversion_driver"] = conv.get("driver_id")
        elif ext == ".dxf":
            cad_dxf_path = validated_path
            payload["source_format"] = "dxf"
            # validated_path is the file we just wrote from these exact bytes.
            scene_sha = sha256_hex
        elif ext in _3D_UPLOAD_EXTS:
            payload["source_format"] = ext.lstrip(".")
            payload["is_3d_model"] = True

        if cad_dxf_path is not None:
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
            if "structuredContent" in score_res and score_res["structuredContent"].get("status") == "scored":
                sc = score_res["structuredContent"]
                payload["rubric_score"] = sc
                payload["unified_acceptance"] = sc.get("unified_acceptance")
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
        from cad_skill_core.cad_drivers.native_ops import convert_dxf_to_dwg_verified
        from cad_skill_core.revision.common import sha256_file

        try:
            if req.task_id:
                src_dxf = sandbox.resolve_task_artifact(req.task_id, req.artifact_name)
            elif req.dxf_path:
                src_dxf = sandbox.resolve_readable_file(req.dxf_path)
            else:
                raise HTTPException(status_code=400, detail="请提供 dxf_path 或 task_id")
        except MCPSandboxError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        exp_task_id, exp_dir = sandbox.allocate_task_dir("dwgexp")
        out_dir = exp_dir / "output"
        out_dir.mkdir(parents=True, exist_ok=True)
        # Verify and convert the same bytes even if an in-place rollback happens during export.
        try:
            with tempfile.TemporaryDirectory(prefix="dwg-source-", dir=exp_dir) as temp:
                source_copy = Path(temp) / "source.dxf"
                shutil.copyfile(src_dxf, source_copy)
                source_sha = sha256_file(source_copy)
                if req.expected_sha256 and source_sha != req.expected_sha256.lower():
                    raise HTTPException(status_code=409, detail="图纸已更新，请刷新当前版本后重新导出。")
                conv = convert_dxf_to_dwg_verified(
                    source_copy, out_dir, output_stem="exported_cad", work_dir=Path(temp) / "work",
                )
        except HTTPException:
            shutil.rmtree(exp_dir, ignore_errors=True)
            raise
        except (OSError, ValueError) as exc:
            shutil.rmtree(exp_dir, ignore_errors=True)
            raise HTTPException(status_code=422, detail=f"无法读取或转换 DXF：{exc}") from exc
        if conv.get("status") != "succeeded":
            shutil.rmtree(exp_dir, ignore_errors=True)
            return _dwg_conversion_error(conv)

        produced_dwg = Path(str(conv["dwg_path"])).resolve()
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
            "source_sha256": source_sha,
            "checked_native_dimensions": conv.get("checked_native_dimensions"),
            "dwg_version": conv.get("dwg_version"),
            "conversion_driver": conv.get("driver_id"),
            "artifacts": [
                {
                    "name": final_dwg.name,
                    "path": str(final_dwg),
                    "size": final_dwg.stat().st_size,
                    "sha256": sha256_file(final_dwg),
                }
            ],
        }
        sandbox.write_task_metadata(exp_task_id, meta)
        return JSONResponse(status_code=200, content=_attach_download_urls(meta))

    @app.post("/api/v1/tasks/export-dxf")
    def export_dxf_endpoint(req: WebExportDwgRequest) -> Response:
        from cad_skill_core.revision.common import sha256_file

        try:
            if req.task_id:
                src_dxf = sandbox.resolve_task_artifact(req.task_id, req.artifact_name)
            elif req.dxf_path:
                src_dxf = sandbox.resolve_readable_file(req.dxf_path)
            else:
                raise HTTPException(status_code=400, detail="请提供 dxf_path 或 task_id")
        except MCPSandboxError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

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
            },
        )

    @app.get("/api/v1/tasks/{task_id}/cad-scene")
    def get_task_cad_scene(task_id: str) -> dict[str, Any]:
        try:
            located = _locate_task_2d_dxf(sandbox, task_id)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        try:
            # Same size / symlink / DXF-bomb guards as every other readable file.
            dxf_path = sandbox.resolve_readable_file(located)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        xref_roots = (sandbox.workspace_root, *sandbox.allowed_read_roots)
        try:
            return extract_dxf_vector_scene(
                dxf_path,
                allowed_xref_roots=xref_roots,
                xref_validator=sandbox.resolve_readable_file,
            )
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/v1/cad-scene")
    def post_cad_scene(req: WebCadSceneRequest) -> dict[str, Any]:
        try:
            if req.task_id:
                located = sandbox.resolve_task_artifact(req.task_id, req.artifact_name)
                dxf_path = sandbox.resolve_readable_file(located)
            elif req.dxf_path:
                dxf_path = sandbox.resolve_readable_file(req.dxf_path)
            else:
                raise HTTPException(status_code=400, detail="provide dxf_path or task_id")
        except DXFBombError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except MCPSandboxError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        xref_roots = (sandbox.workspace_root, *sandbox.allowed_read_roots)
        try:
            return extract_dxf_vector_scene(
                dxf_path,
                layout_name=req.layout_name,
                allowed_xref_roots=xref_roots,
                xref_validator=sandbox.resolve_readable_file,
            )
        except (MCPSandboxError, ezdxf.DXFError, OSError, ValueError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/v1/tasks/grip-edit")
    def post_grip_edit(req: WebGripEditRequest) -> JSONResponse:
        if sandbox.read_only:
            raise HTTPException(status_code=403, detail="server is running in --read-only mode")
        from cad_skill_core.revision.common import RevisionError, sha256_file
        from cad_skill_core.revision.grip_edit import apply_annotation_grip_drag

        try:
            src_dxf = sandbox.resolve_readable_file(req.dxf_path)
        except DXFBombError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except MCPSandboxError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        task_id, task_dir = sandbox.allocate_task_dir("grip")
        out_dxf = task_dir / "output" / "revised.dxf"
        try:
            res = apply_annotation_grip_drag(
                src_dxf,
                out_dxf,
                handle=req.handle,
                target_xy=req.target_xy,
                expected_sha256=req.expected_sha256,
            )
            inv_res = call_mcp_tool(sandbox, "cad_inventory_dxf", {"dxf_path": str(out_dxf)})
            xref_roots = (sandbox.workspace_root, *sandbox.allowed_read_roots)
            scene = extract_dxf_vector_scene(
                out_dxf,
                allowed_xref_roots=xref_roots,
                xref_validator=sandbox.resolve_readable_file,
            )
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
        if sandbox.read_only:
            raise HTTPException(status_code=403, detail="server is running in --read-only mode")
        from cad_skill_core.modeling3d.hlr_projector import project_external_3d_file_to_2d
        from cad_skill_core.revision.common import sha256_file

        try:
            src_3d = sandbox.resolve_readable_file(req.input_3d_path)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        task_id, task_dir = sandbox.allocate_task_dir("hlr3d")
        out_dir = task_dir / "output"
        try:
            res = project_external_3d_file_to_2d(
                src_3d,
                out_dir,
                project_name=req.project_name,
                drawing_number=req.drawing_number,
                section_mode=req.section_mode,
                sheet_size=req.sheet_size,
            )
        except Exception as exc:
            shutil.rmtree(task_dir, ignore_errors=True)
            return JSONResponse(status_code=422, content={"status": "failed", "detail": str(exc)})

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
        arts = []
        for key_p in ("dxf_path", "svg_path", "png_path"):
            fp = Path(res[key_p])
            if fp.is_file():
                arts.append({"name": fp.name, "path": str(fp), "size": fp.stat().st_size, "sha256": sha256_file(fp)})
        payload = _attach_download_urls({**res, "task_id": task_id, "scene": scene, "artifacts": arts})
        sandbox.write_task_metadata(task_id, payload)
        return JSONResponse(status_code=200, content=payload)

    @app.post("/api/v1/tasks/boolean-step")
    def post_boolean_step(req: WebBooleanStepRequest) -> JSONResponse:
        if sandbox.read_only:
            raise HTTPException(status_code=403, detail="server is running in --read-only mode")
        from cad_skill_core.modeling3d.step_brep import boolean_step
        from cad_skill_core.revision.common import sha256_file

        try:
            base_p = sandbox.resolve_readable_file(req.base_path)
            tool_p = sandbox.resolve_readable_file(req.tool_path)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        safe_out = re.sub(r"[^A-Za-z0-9._-]", "_", req.output_name.strip()) or "boolean_result.step"
        if not safe_out.lower().endswith((".step", ".stp")):
            safe_out += ".step"
        task_id, task_dir = sandbox.allocate_task_dir("bool3d")
        out_step = task_dir / "output" / safe_out
        try:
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
        try:
            body = await request.json()
        except Exception as exc:
            err = MCPDispatcher._error(None, -32700, f"Parse error: {exc}")
            return JSONResponse(status_code=400, content=err)

        # Tool calls are synchronous and may take seconds: keep them off the event loop.
        result = await run_in_threadpool(dispatcher.handle_payload, body)
        if result is None:
            return Response(status_code=202)
        return JSONResponse(status_code=200, content=result)

    @app.post("/api/v1/tasks/compile")
    def web_compile(req: WebCompileRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_compile_spec", req.model_dump())
        status_code = 400 if res["isError"] else 200
        return JSONResponse(
            status_code=status_code,
            content=_attach_download_urls(res["structuredContent"]),
        )

    @app.post("/api/v1/tasks/compile-3d")
    def web_compile_3d(req: WebCompile3DRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_compile_3d_spec", req.model_dump())
        status_code = 400 if res["isError"] else 200
        return JSONResponse(
            status_code=status_code,
            content=_attach_download_urls(res["structuredContent"]),
        )

    @app.post("/api/v1/tasks/inventory")
    def web_inventory(req: WebInventoryRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_inventory_dxf", req.model_dump())
        status_code = 400 if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=res["structuredContent"])

    @app.post("/api/v1/tasks/diff")
    def web_diff(req: WebDiffRequest) -> JSONResponse:
        res = call_mcp_tool(
            sandbox,
            "cad_preview_and_diff",
            {
                "dxf_path": req.before_dxf_path,
                "after_dxf_path": req.after_dxf_path,
            },
        )
        structured = _attach_download_urls(res["structuredContent"])
        status_code = 400 if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    def _run_environmental_wwtp_task(spec_obj: dict[str, Any], stem: str = "wwtp_hydraulic_elevation") -> dict[str, Any]:
        from cad_skill_core.environmental import generate_wwtp_hydraulic_bundle
        from cad_skill_core.inspection.rubric_scorer import score_dxf_drawing
        from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
        from cad_skill_core.path_guard import validate_safe_single_name

        clean_stem = validate_safe_single_name(stem, label="stem")
        task_id, task_dir = sandbox.allocate_task_dir("envwwtp")
        out_dir = task_dir / "output"
        from cad_skill_core.standards.preference_memory import default_preference_memory_path

        bundle = generate_wwtp_hydraulic_bundle(
            spec_obj,
            out_dir,
            stem=clean_stem,
            preference_memory_path=default_preference_memory_path(sandbox.workspace_root),
            render_lock=sandbox.render_lock,
        )
        bundle.pop("preview_png_path", None)
        dxf_p = Path(bundle["dxf_path"])
        rubric_dict = score_dxf_drawing(dxf_p).to_dict() if dxf_p.is_file() else None
        acc_dict = (
            run_unified_acceptance(
                dxf_p,
                tier="light",
                supersede_stale_acceptance=True,
                output_report_path=out_dir / "acceptance-report.json",
            )
            if dxf_p.is_file()
            else None
        )
        payload = {
            "task_id": task_id,
            "domain": "environmental_wwtp",
            "rubric_score": rubric_dict,
            "unified_acceptance": acc_dict,
            **bundle,
        }
        sandbox.write_task_metadata(task_id, payload)
        return _attach_download_urls(payload)

    @app.post("/api/v1/tasks/generate")
    def web_generate(req: WebGenerateRequest) -> JSONResponse:
        if req.domain == "environmental_wwtp":
            try:
                content = _run_environmental_wwtp_task(req.spec or {})
                return JSONResponse(status_code=200, content=content)
            except MCPSandboxError as exc:
                return JSONResponse(status_code=403, content={"status": "error", "error": str(exc)})
            except Exception as exc:
                return JSONResponse(status_code=422, content={"status": "error", "error": str(exc)})
        tool_name, tool_args = _map_generate_to_tool(req)
        res = call_mcp_tool(sandbox, tool_name, tool_args)
        structured = _attach_download_urls(res["structuredContent"])
        status_code = 422 if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/env/generate")
    def web_env_generate(req: WebEnvironmentalGenerateRequest) -> JSONResponse:
        try:
            content = _run_environmental_wwtp_task(req.spec, stem=req.stem)
            return JSONResponse(status_code=200, content=content)
        except MCPSandboxError as exc:
            return JSONResponse(status_code=403, content={"status": "error", "error": str(exc)})
        except Exception as exc:
            return JSONResponse(status_code=422, content={"status": "error", "error": str(exc)})

    @app.get("/api/v1/tasks/{task_id}/process")
    def get_task_process(task_id: str, include_checks: bool = True) -> dict[str, Any]:
        """Drafting stages (recorded or layer-inferred) + check markers for a task's 2D DXF."""
        try:
            return load_drawing_process(sandbox, task_id=task_id, include_checks=include_checks)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"{type(exc).__name__}: {exc}") from exc

    @app.post("/api/v1/process")
    def post_process(req: WebProcessRequest) -> dict[str, Any]:
        try:
            return load_drawing_process(
                sandbox, task_id=req.task_id, dxf_path=req.dxf_path, include_checks=req.include_checks
            )
        except MCPSandboxError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/tasks/generate-stream", response_model=None)
    def web_generate_stream(req: WebGenerateStreamRequest) -> Response:
        """Generate and stream drafting stages as Server-Sent Events.

        Events: ``start`` → ``stage``* → ``process`` → ``result`` → ``done`` (or ``error`` → ``done``).
        Generators that journal while drawing (electrical SLD) emit ``stage`` events live
        with provisional handles; for other domains the stages are replayed from the
        finished DXF (``replay: true``) using its recorded or layer-inferred journal. If that
        replay fails, a ``replay_error`` event is sent and ``result`` + ``done`` still follow.
        Concurrent streams are bounded like the async job pool (429 when saturated).
        """

        gen_req = WebGenerateRequest(**req.model_dump(exclude={"pace_ms"}))
        pace_s = req.pace_ms / 1000.0
        is_env = gen_req.domain == "environmental_wwtp"
        tool_name, tool_args = ("", {}) if is_env else _map_generate_to_tool(gen_req)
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
        events: queue.Queue[dict[str, Any] | None] = queue.Queue()

        def _worker() -> None:
            try:
                with stage_event_sink(events.put), progress_emitter(None):
                    try:
                        if is_env:
                            payload = _run_environmental_wwtp_task(gen_req.spec or {})
                            ok = True
                        else:
                            res = call_mcp_tool(sandbox, tool_name, tool_args)
                            payload = _attach_download_urls(res["structuredContent"])
                            ok = not res["isError"]
                        events.put({"type": "result", "ok": ok, "payload": payload})
                    except Exception as exc:
                        events.put({"type": "error", "error": f"{type(exc).__name__}: {exc}"})
                    finally:
                        events.put(None)
            finally:
                slot.done("worker")

        def _replay_events(payload: dict[str, Any], live_stages: int) -> Iterator[str]:
            task_id = payload.get("task_id")
            if not task_id:
                return
            try:
                proc = load_drawing_process(sandbox, task_id=task_id)
            except Exception:
                proc = None
            if proc is None:
                return
            if live_stages == 0:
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
                    prims = [p for h in st["handles"] for p in by_handle.get(h, [])]
                    yield _sse(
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
                    if pace_s:
                        time.sleep(pace_s)
            yield _sse("process", {"journal": proc["journal"], "checks": proc["checks"]})

        def _stream() -> Iterator[str]:
            try:
                yield _sse("start", {"domain": gen_req.domain, "pace_ms": req.pace_ms})
                live_stages = 0
                outcome: dict[str, Any] | None = None
                while True:
                    evt = events.get()
                    if evt is None:
                        break
                    if evt.get("type") == "stage":
                        live_stages += 1
                        yield _sse("stage", evt)
                        if pace_s:
                            time.sleep(pace_s)
                    else:
                        outcome = evt
                if outcome is None or outcome.get("type") == "error":
                    yield _sse("error", {"error": (outcome or {}).get("error", "generation produced no result")})
                    yield _sse("done", {"ok": False})
                    return
                payload = outcome["payload"]
                ok = bool(outcome.get("ok"))
                if ok:
                    try:
                        for chunk in _replay_events(payload, live_stages):
                            yield chunk
                    except Exception as exc:
                        # The deliverable exists; only the stage replay failed. Never drop the result.
                        yield _sse("replay_error", {"error": f"{type(exc).__name__}: {exc}"})
                try:
                    result_chunk = _sse("result", {"ok": ok, "payload": payload})
                except Exception as exc:
                    yield _sse("error", {"error": f"result serialization failed: {type(exc).__name__}: {exc}"})
                    yield _sse("done", {"ok": False})
                    return
                yield result_chunk
                yield _sse("done", {"ok": ok})
            finally:
                slot.done("stream")

        try:
            threading.Thread(target=_worker, name="cad-generate-stream", daemon=True).start()
        except BaseException:
            slot.abort()
            raise
        body = _stream()
        # Also release if the generator is discarded without ever being started (client gone).
        weakref.finalize(body, slot.done, "stream")
        return StreamingResponse(
            body,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/v1/live-draw")
    def web_live_draw(req: WebLiveDrawRequest) -> JSONResponse:
        """Re-draw a task/DXF stage by stage into a running CAD (COM) or a watched DXF (same as MCP `cad_live_draw`)."""
        res = call_mcp_tool(sandbox, "cad_live_draw", req.model_dump())
        structured = res["structuredContent"]
        if res["isError"] and structured.get("status") == "error":
            err_type = structured.get("error_type")
            code = 403 if err_type == "MCPSandboxError" else (400 if err_type in {"ValueError", "TypeError", "FileNotFoundError", "KeyError"} else 500)
            return JSONResponse(status_code=code, content=structured)
        return JSONResponse(status_code=422 if res["isError"] else 200, content=_attach_download_urls(structured))

    @app.post("/api/v1/checkpoints")
    def web_checkpoints(req: WebCheckpointRequest) -> JSONResponse:
        from cad_skill_core.revision.checkpoints import (
            create_dxf_checkpoint,
            list_dxf_checkpoints,
            rollback_dxf_checkpoint,
        )

        try:
            resolved_dxf: Path | None = None
            if req.task_id:
                resolved_dxf = sandbox.resolve_task_artifact(req.task_id, req.artifact_name)
            elif req.dxf_path:
                resolved_dxf = sandbox.resolve_readable_file(req.dxf_path)

            if req.action == "list":
                return JSONResponse(
                    status_code=200,
                    content=list_dxf_checkpoints(sandbox.checkpoint_dir, dxf_path=resolved_dxf),
                )
            if sandbox.read_only:
                raise MCPSandboxError(f"Checkpoint action '{req.action}' is disabled in READ_ONLY policy mode.")
            if req.action == "create":
                if resolved_dxf is None:
                    raise ValueError("provide dxf_path or task_id for checkpoint creation")
                created = create_dxf_checkpoint(resolved_dxf, sandbox.checkpoint_dir, label=req.label)
                return JSONResponse(status_code=200, content={"status": "created", **created})
            if not req.checkpoint_id:
                raise ValueError("checkpoint_id is required for rollback")
            rb = rollback_dxf_checkpoint(
                sandbox.checkpoint_dir,
                req.checkpoint_id,
                target_dxf_path=resolved_dxf,
            )
            restored_p = Path(rb["restored_dxf_path"])
            # The rollback is already committed: a preview/inventory failure must not turn it into an error.
            return JSONResponse(status_code=200, content={**rb, **_post_commit_views(restored_p, sandbox)})
        except MCPSandboxError as exc:
            return JSONResponse(status_code=403, content={"status": "error", "error": str(exc)})
        except (ValueError, KeyError, FileNotFoundError) as exc:
            return JSONResponse(status_code=400, content={"status": "error", "error": str(exc)})

    @app.post("/api/v1/live-session")
    def web_live_session(req: WebLiveSessionRequest) -> JSONResponse:
        from cad_skill_core.cad_drivers.live_session import (
            capture_live_session_snapshot,
            probe_live_cad_session,
        )

        try:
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
            return JSONResponse(status_code=403, content={"status": "error", "error": str(exc)})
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
        status_code = 400 if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/tasks/revise-nl")
    def web_revise_nl(req: WebNLReviseRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_revise_by_nl", req.model_dump())
        structured = _attach_download_urls(res["structuredContent"])
        status_code = 400 if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/tasks/propose-scope")
    def web_propose_scope(req: WebProposeScopeRequest) -> JSONResponse:
        from cad_skill_core.revision.scope_learning import detect_hole_groups_and_propose_scope
        from cad_skill_core.standards.preference_memory import default_preference_memory_path

        try:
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
            return JSONResponse(status_code=403, content={"status": "error", "error": str(exc)})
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
            if req.action == "list":
                rows = read_selection_feedback_ledger(ledger_path)
                return JSONResponse(status_code=200, content={"count": len(rows), "entries": rows})
            if sandbox.read_only:
                raise MCPSandboxError("Marking selection feedback undone is disabled in READ_ONLY policy mode.")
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

    @app.post("/api/v1/tasks/revise-ir")
    def web_revise_ir(req: WebRevisionIRRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_apply_revision_ir", req.model_dump())
        structured = _attach_download_urls(res["structuredContent"])
        status_code = 400 if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/tasks/legacy-audit")
    def web_legacy_audit(req: WebLegacyAuditRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_audit_legacy_drawing", req.model_dump())
        structured = _attach_download_urls(res["structuredContent"])
        status_code = 400 if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/tasks/vector-diff")
    def web_vector_diff(req: WebVectorDiffRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_vector_diff", req.model_dump())
        status_code = 400 if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=res["structuredContent"])

    @app.post("/api/v1/tasks/score")
    def web_score_drawing(req: WebScoreRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_score_drawing", req.model_dump())
        structured = res["structuredContent"]
        if res["isError"] and "unified_acceptance" not in structured:
            return JSONResponse(status_code=400, content=structured)
        return JSONResponse(status_code=200, content=structured)

    @app.post("/api/v1/tasks/acceptance")
    def web_unified_acceptance(req: WebAcceptanceRequest) -> JSONResponse:
        res = call_mcp_tool(
            sandbox,
            "cad_score_drawing",
            {
                "dxf_path": req.dxf_path,
                "task_id": req.task_id,
                "artifact_name": req.artifact_name,
                "include_unified_acceptance": True,
                "acceptance_tier": req.tier,
                "baseline_dxf_path": req.baseline_dxf_path,
                "authorized_handles": req.authorized_handles,
                "authorized_region_box": req.authorized_region_box,
                "drawing_set_manifest_path": req.drawing_set_manifest_path,
                "comment_ledger_path": req.comment_ledger_path,
                "prior_acceptance_report_path": req.prior_acceptance_report_path,
                "run_native_delivery": req.run_native_delivery,
                "driver_preference": req.driver_preference,
                "supersede_stale_acceptance": req.supersede_stale_acceptance,
            },
        )
        structured = res["structuredContent"]
        if "unified_acceptance" not in structured:
            return JSONResponse(status_code=400, content=structured)
        return JSONResponse(status_code=200, content=structured["unified_acceptance"])

    @app.get("/api/v1/tasks/{task_id}/acceptance")
    def get_task_acceptance(task_id: str, tier: Literal["light", "delivery"] = "light") -> JSONResponse:
        try:
            dxf_p = _find_task_2d_dxf(sandbox, task_id)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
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
            raise HTTPException(status_code=422, detail=structured.get("error", "acceptance check failed"))
        return JSONResponse(status_code=200, content=structured["unified_acceptance"])

    @app.post("/api/v1/benchmark/cad1k")
    def web_benchmark_cad1k(req: WebCAD1KEvalRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_run_cad1k_eval", req.model_dump())
        structured = _attach_download_urls(res["structuredContent"])
        status_code = 400 if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/preferences")
    def web_manage_preferences(req: WebPreferencesRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_manage_preferences", req.model_dump())
        status_code = 400 if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=res["structuredContent"])

    @app.post("/api/v1/draft/feature-graph")
    def web_draft_feature_graph(req: WebFeatureGraphRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_generate_feature_graph", req.model_dump())
        structured = _attach_download_urls(res["structuredContent"])
        status_code = 400 if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/fixture/propagate-change")
    def web_propagate_fixture_change(req: WebFixtureChangeRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_propagate_fixture_change", req.model_dump())
        structured = _attach_download_urls(res["structuredContent"])
        status_code = 400 if (res["isError"] and structured.get("status") == "error") else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.post("/api/v1/regressions")
    def web_manage_regressions(req: WebRegressionsRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_manage_regressions", req.model_dump())
        status_code = 400 if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=res["structuredContent"])

    @app.post("/api/v1/civil/calc")
    def web_civil_calc(req: WebCivilCalcRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_civil_bridge_calc", req.model_dump())
        status_code = 400 if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=res["structuredContent"])

    @app.post("/api/v1/civil/generate")
    def web_civil_generate(req: WebCivilGenerateRequest) -> JSONResponse:
        res = call_mcp_tool(sandbox, "cad_generate_civil_bridge", req.model_dump())
        structured = _attach_download_urls(res["structuredContent"])
        status_code = 422 if res["isError"] else 200
        return JSONResponse(status_code=status_code, content=structured)

    @app.get("/api/v1/tasks/{task_id}")
    def get_task(task_id: str) -> dict[str, Any]:
        try:
            meta = sandbox.read_task_metadata(task_id)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _attach_download_urls(meta)

    @app.get("/api/v1/tasks/{task_id}/artifacts/{filename}")
    def download_artifact(task_id: str, filename: str) -> FileResponse:
        try:
            artifact_path = sandbox.resolve_task_artifact(task_id, filename)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        media_type = _MEDIA_TYPES.get(artifact_path.suffix.lower(), "application/octet-stream")
        return FileResponse(path=artifact_path, filename=artifact_path.name, media_type=media_type)

    # Phase 5 Subprocess-Isolated Async Job Endpoints
    @app.post("/api/v1/jobs", status_code=202)
    def submit_async_job(req: WebGenerateRequest) -> dict[str, Any]:
        tool_name, tool_args = _map_generate_to_tool(req)
        try:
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

    @app.get("/api/v1/jobs/{job_id}")
    def get_async_job(job_id: str) -> dict[str, Any]:
        try:
            return job_manager.get_job(job_id)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/v1/jobs/{job_id}/cancel")
    def cancel_async_job(job_id: str) -> dict[str, Any]:
        try:
            return job_manager.cancel_job(job_id)
        except MCPSandboxError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    return app
