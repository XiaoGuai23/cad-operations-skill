"""Wave 10 Innovation #1 — Unified Single-Source Surface Schema Compiler & Parity Verifier.

Introspects canonical Pydantic input models in `mcp/registry.py`, FastAPI request models & routes
in `mcp/http_app.py`, and CLI subcommand definitions in `cli.py` to compile a single canonical
surface manifest (`cad-surface-schema-manifest/v1`) and verify zero mode/action/parameter drift,
strict read/write security separation (`READ_ONLY_SAFE_TOOLS` & `readOnlyHint`), and MCP schema
token budgets (`< 57,000` full / `< 11,500` compact).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import types
from typing import Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel

from cad_skill_core.cli import _parser as build_cli_parser
from cad_skill_core.mcp import http_app as _http_app
from cad_skill_core.mcp.registry import (
    COMPACT_CORE_TOOLS,
    READ_ONLY_SAFE_TOOLS,
    TOOL_BY_NAME,
    TOOLS,
    list_mcp_tools,
)
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox

SURFACE_SCHEMA_MANIFEST_VERSION = "cad-surface-schema-manifest/v1"


@dataclass(frozen=True)
class SurfaceBindingSpec:
    """Canonical binding between an MCP tool, its HTTP request model/route, and CLI subcommand."""

    mcp_tool: str
    enum_field: str | None
    http_model: type[BaseModel]
    http_enum_field: str | None
    http_route: str
    cli_command: str | None = None
    cli_enum_dest: str | None = None
    cli_aliases: dict[str, str] | None = None
    http_alias_pairs: tuple[tuple[str, str], ...] = ()


SURFACE_BINDINGS: tuple[SurfaceBindingSpec, ...] = (
    SurfaceBindingSpec(
        mcp_tool="cad_tolerance_and_dfm",
        enum_field="mode",
        http_model=_http_app.WebToleranceDFMRequest,
        http_enum_field="mode",
        http_route="/api/v1/mechanical/tolerance-dfm",
        cli_command="tolerance-dfm",
        cli_enum_dest="mode",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_electrical_analysis",
        enum_field="mode",
        http_model=_http_app.WebElectricalAnalysisRequest,
        http_enum_field="mode",
        http_route="/api/v1/electrical/analysis",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_generate_wwtp",
        enum_field="mode",
        http_model=_http_app.WebEnvironmentalGenerateRequest,
        http_enum_field="mode",
        http_route="/api/v1/environmental/generate",
        cli_command="generate-wwtp",
        cli_enum_dest="mode",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_civil_bridge_calc",
        enum_field="mode",
        http_model=_http_app.WebCivilCalcRequest,
        http_enum_field="mode",
        http_route="/api/v1/civil/calc",
        cli_command="bridge-calc",
        cli_enum_dest="mode",
        cli_aliases={
            "section": "t_girder_section",
            "lateral": "lateral_distribution",
            "envelopes": "superstructure_envelopes",
            "cap_beam": "cap_beam_1d",
            "consistency": "consistency_audit",
        },
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_propagate_fixture_change",
        enum_field="mode",
        http_model=_http_app.WebFixtureChangeRequest,
        http_enum_field="mode",
        http_route="/api/v1/fixture/propagate-change",
        cli_command="fixture-change",
        cli_enum_dest="mode",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_manage_enterprise_pack",
        enum_field="action",
        http_model=_http_app.WebEnterprisePackRequest,
        http_enum_field="action",
        http_route="/api/v1/standards/enterprise-pack",
        cli_command="enterprise-pack",
        cli_enum_dest="action",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_manage_preferences",
        enum_field="action",
        http_model=_http_app.WebPreferencesRequest,
        http_enum_field="action",
        http_route="/api/v1/preferences",
        cli_command="preferences",
        cli_enum_dest="action",
        cli_aliases={"evaluate": "evaluate_paired"},
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_manage_regressions",
        enum_field="action",
        http_model=_http_app.WebRegressionsRequest,
        http_enum_field="action",
        http_route="/api/v1/regressions",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_run_acceptance",
        enum_field="tier",
        http_model=_http_app.WebAcceptanceRequest,
        http_enum_field="tier",
        http_route="/api/v1/tasks/acceptance",
        cli_command="acceptance",
        cli_enum_dest="tier",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_project_external_3d",
        enum_field="action",
        http_model=_http_app.WebProject3DRequest,
        http_enum_field="action",
        http_route="/api/v1/tasks/project-3d",
        cli_command="project-3d",
        cli_enum_dest="action",
        http_alias_pairs=(("model_path", "input_3d_path"),),
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_compile_spec",
        enum_field=None,
        http_model=_http_app.WebCompileRequest,
        http_enum_field=None,
        http_route="/api/v1/tasks/compile",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_compile_3d_spec",
        enum_field=None,
        http_model=_http_app.WebCompile3DRequest,
        http_enum_field=None,
        http_route="/api/v1/tasks/compile-3d",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_inventory_dxf",
        enum_field=None,
        http_model=_http_app.WebInventoryRequest,
        http_enum_field=None,
        http_route="/api/v1/tasks/inventory",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_revise_dxf",
        enum_field=None,
        http_model=_http_app.WebReviseRequest,
        http_enum_field=None,
        http_route="/api/v1/tasks/revise",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_revise_by_nl",
        enum_field="block_edit_mode",
        http_model=_http_app.WebNLReviseRequest,
        http_enum_field="block_edit_mode",
        http_route="/api/v1/tasks/revise-nl",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_generate_feature_graph",
        enum_field=None,
        http_model=_http_app.WebFeatureGraphRequest,
        http_enum_field=None,
        http_route="/api/v1/draft/feature-graph",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_run_cad1k_eval",
        enum_field=None,
        http_model=_http_app.WebCAD1KEvalRequest,
        http_enum_field=None,
        http_route="/api/v1/benchmark/cad1k",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_redline_closeout",
        enum_field=None,
        http_model=_http_app.WebRedlineCloseoutRequest,
        http_enum_field=None,
        http_route="/api/v1/tasks/redline-closeout",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_generate_civil_bridge",
        enum_field=None,
        http_model=_http_app.WebCivilGenerateRequest,
        http_enum_field=None,
        http_route="/api/v1/civil/generate",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_live_draw",
        enum_field="mode",
        http_model=_http_app.WebLiveDrawRequest,
        http_enum_field="mode",
        http_route="/api/v1/tasks/live-draw",
    ),
    # Wave 12: Complete 42/42 single-source surface bindings across all remaining 22 MCP tools
    SurfaceBindingSpec(
        mcp_tool="cad_grip_edit",
        enum_field=None,
        http_model=_http_app.WebGripEditRequest,
        http_enum_field=None,
        http_route="/api/v1/tasks/grip-edit",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_generate_hvac",
        enum_field="mode",
        http_model=_http_app.WebHVACRequest,
        http_enum_field="mode",
        http_route="/api/v1/hvac/generate",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_reconstruct_tianzheng",
        enum_field=None,
        http_model=_http_app.WebTianzhengReconstructRequest,
        http_enum_field=None,
        http_route="/api/v1/hvac/reconstruct-tianzheng",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_get_drawing_process",
        enum_field=None,
        http_model=_http_app.WebProcessRequest,
        http_enum_field=None,
        http_route="/api/v1/process",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_preview_and_diff",
        enum_field=None,
        http_model=_http_app.WebDiffRequest,
        http_enum_field=None,
        http_route="/api/v1/tasks/diff",
        http_alias_pairs=(("dxf_path", "before_dxf_path"),),
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_score_drawing",
        enum_field="acceptance_tier",
        http_model=_http_app.WebScoreRequest,
        http_enum_field="acceptance_tier",
        http_route="/api/v1/tasks/score",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_audit_legacy_drawing",
        enum_field=None,
        http_model=_http_app.WebLegacyAuditRequest,
        http_enum_field=None,
        http_route="/api/v1/tasks/legacy-audit",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_apply_revision_ir",
        enum_field=None,
        http_model=_http_app.WebRevisionIRRequest,
        http_enum_field=None,
        http_route="/api/v1/tasks/revise-ir",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_vector_diff",
        enum_field=None,
        http_model=_http_app.WebVectorDiffRequest,
        http_enum_field=None,
        http_route="/api/v1/tasks/vector-diff",
        cli_command="vector-diff",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_app_load_scene",
        enum_field=None,
        http_model=_http_app.WebCadSceneRequest,
        http_enum_field=None,
        http_route="/api/v1/cad-scene",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_doctor",
        enum_field=None,
        http_model=TOOL_BY_NAME["cad_doctor"].input_model,
        http_enum_field=None,
        http_route="/api/v1/doctor",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_validate_spec",
        enum_field=None,
        http_model=TOOL_BY_NAME["cad_validate_spec"].input_model,
        http_enum_field=None,
        http_route="/api/v1/tasks/validate-spec",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_learn_standard",
        enum_field=None,
        http_model=TOOL_BY_NAME["cad_learn_standard"].input_model,
        http_enum_field=None,
        http_route="/api/v1/standards/learn",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_generate_mechanical_2d",
        enum_field=None,
        http_model=TOOL_BY_NAME["cad_generate_mechanical_2d"].input_model,
        http_enum_field=None,
        http_route="/api/v1/mechanical/generate-2d",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_generate_electrical_sld",
        enum_field=None,
        http_model=TOOL_BY_NAME["cad_generate_electrical_sld"].input_model,
        http_enum_field=None,
        http_route="/api/v1/electrical/generate-sld",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_generate_pavement",
        enum_field=None,
        http_model=TOOL_BY_NAME["cad_generate_pavement"].input_model,
        http_enum_field=None,
        http_route="/api/v1/civil/generate-pavement",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_generate_3d",
        enum_field="driver_preference",
        http_model=TOOL_BY_NAME["cad_generate_3d"].input_model,
        http_enum_field="driver_preference",
        http_route="/api/v1/mechanical/generate-3d",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_project_3d_to_2d",
        enum_field="sheet_size",
        http_model=TOOL_BY_NAME["cad_project_3d_to_2d"].input_model,
        http_enum_field="sheet_size",
        http_route="/api/v1/mechanical/project-3d-spec",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_list_drivers",
        enum_field=None,
        http_model=TOOL_BY_NAME["cad_list_drivers"].input_model,
        http_enum_field=None,
        http_route="/api/v1/drivers/query",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_verify_roundtrip",
        enum_field=None,
        http_model=TOOL_BY_NAME["cad_verify_roundtrip"].input_model,
        http_enum_field=None,
        http_route="/api/v1/tasks/verify-roundtrip",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_open_viewer",
        enum_field=None,
        http_model=TOOL_BY_NAME["cad_open_viewer"].input_model,
        http_enum_field=None,
        http_route="/api/v1/viewer/open",
    ),
    SurfaceBindingSpec(
        mcp_tool="cad_audit_hvac",
        enum_field=None,
        http_model=TOOL_BY_NAME["cad_audit_hvac"].input_model,
        http_enum_field=None,
        http_route="/api/v1/hvac/audit",
    ),
)

# Tools that possess artifact-writing / task-allocating modes and MUST NOT be marked
# readOnlyHint=True or unconditionally admitted into READ_ONLY_SAFE_TOOLS without guards.
MUTATING_CAPABLE_TOOLS_DENY_READONLY: frozenset[str] = frozenset(
    {
        "cad_tolerance_and_dfm",
        "cad_civil_bridge_calc",
        "cad_generate_mechanical_2d",
        "cad_generate_feature_graph",
        "cad_generate_3d",
        "cad_project_3d_to_2d",
        "cad_project_external_3d",
        "cad_propagate_fixture_change",
        "cad_generate_civil_bridge",
        "cad_generate_pavement",
        "cad_generate_electrical_sld",
        "cad_electrical_analysis",
        "cad_generate_wwtp",
        "cad_generate_hvac",
        "cad_reconstruct_tianzheng",
        "cad_revise_dxf",
        "cad_revise_by_nl",
        "cad_apply_revision_ir",
        "cad_grip_edit",
        "cad_redline_closeout",
        "cad_run_acceptance",
        "cad_manage_enterprise_pack",
        "cad_live_draw",
    }
)

# Explicit, narrow whitelist of intentional transport-specific read-only UI verbosity/bundling defaults.
# Deliverable-controlling fields (`deliverable_controlling=True`) are NEVER permitted here; every mutating
# or output-shaping parameter across all 42 tools must share identical defaults between MCP and HTTP.
INTENTIONAL_SURFACE_DEFAULT_DIFFERENCES: dict[tuple[str, str], dict[str, Any]] = {
    ("cad_get_drawing_process", "include_handles"): {
        "mcp_default": False,
        "http_default": True,
        "deliverable_controlling": False,
        "reason": "Read-only journal response verbosity: MCP omits large handle arrays by default to conserve LLM context tokens, while Studio Web UI requires handles for interactive canvas highlighting.",
    },
    ("cad_app_load_scene", "include_process"): {
        "mcp_default": True,
        "http_default": False,
        "deliverable_controlling": False,
        "reason": "Read-only scene bundling: MCP App bundles process journal in a single tool call, while Web Studio loads `/api/v1/process` asynchronously.",
    },
}


def _extract_field_default_signature(field_info: Any) -> tuple[bool, Any]:
    """Return `(is_required, effective_default)` for a Pydantic v2 `FieldInfo` (calling `default_factory` if present)."""
    if field_info.is_required():
        return True, "<REQUIRED>"
    if field_info.default_factory is not None:
        try:
            return False, field_info.default_factory()
        except TypeError:
            return False, "<FACTORY>"
    return False, field_info.default


def _extract_literal_values(annotation: Any) -> tuple[str, ...]:
    origin = get_origin(annotation)
    if origin is Literal:
        return tuple(str(v) for v in get_args(annotation))
    for arg in get_args(annotation):
        vals = _extract_literal_values(arg)
        if vals:
            return vals
    return ()


def _annotation_allows_none(annotation: Any) -> bool:
    if annotation is type(None) or annotation is None:
        return True
    if annotation is Any or annotation is object:
        return True
    orig = get_origin(annotation)
    if orig in (Union, types.UnionType):
        return any(_annotation_allows_none(a) for a in get_args(annotation))
    return False


def _normalize_type_categories(annotation: Any) -> frozenset[str]:
    if annotation is type(None) or annotation is None:
        return frozenset()
    if annotation is Any or annotation is object:
        return frozenset({"any"})
    orig = get_origin(annotation)
    if orig in (Union, types.UnionType):
        cats: set[str] = set()
        for sub in get_args(annotation):
            cats.update(_normalize_type_categories(sub))
        return frozenset(cats)
    if orig is Literal:
        vals = get_args(annotation)
        cats = set()
        for v in vals:
            if isinstance(v, bool):
                cats.add("bool")
            elif isinstance(v, (int, float)):
                cats.add("number")
            elif isinstance(v, str):
                cats.add("str")
        return frozenset(cats or {"str"})
    base = orig or annotation
    if base is bool:
        return frozenset({"bool"})
    if base in (int, float):
        return frozenset({"number"})
    if base is str:
        return frozenset({"str"})
    if base in (list, tuple, set, frozenset):
        return frozenset({"sequence"})
    if base is dict:
        return frozenset({"mapping"})
    if isinstance(base, type) and issubclass(base, BaseModel):
        return frozenset({"mapping"})
    return frozenset({str(base)})


def extract_model_enum_values(model_cls: type[BaseModel], field_name: str) -> tuple[str, ...]:
    """Extract canonical Literal values from a Pydantic v2 model field."""
    field_info = model_cls.model_fields.get(field_name)
    if field_info is None:
        return ()
    return _extract_literal_values(field_info.annotation)


def extract_cli_subparser_choices() -> dict[str, dict[str, tuple[str, ...]]]:
    """Introspect CLI `_parser()` subcommands and return `{subcommand: {dest: choices}}`."""
    parser = build_cli_parser()
    out: dict[str, dict[str, tuple[str, ...]]] = {}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for cmd_name, sub_p in action.choices.items():
                cmd_choices: dict[str, tuple[str, ...]] = {}
                for sub_act in sub_p._actions:
                    if sub_act.choices is not None:
                        cmd_choices[sub_act.dest] = tuple(str(c) for c in sub_act.choices)
                out[cmd_name] = cmd_choices
    return out


def compile_canonical_surface_manifest() -> dict[str, Any]:
    """Compile a deterministic single-source contract manifest across MCP, HTTP, and CLI."""
    cli_map = extract_cli_subparser_choices()
    entries: list[dict[str, Any]] = []
    for spec in SURFACE_BINDINGS:
        tool_def = TOOL_BY_NAME[spec.mcp_tool]
        mcp_vals = (
            extract_model_enum_values(tool_def.input_model, spec.enum_field)
            if spec.enum_field
            else ()
        )
        http_vals = (
            extract_model_enum_values(spec.http_model, spec.http_enum_field)
            if spec.http_enum_field
            else ()
        )
        cli_raw = (
            cli_map.get(spec.cli_command or "", {}).get(spec.cli_enum_dest or "", ())
            if spec.cli_command and spec.cli_enum_dest
            else ()
        )
        aliases = spec.cli_aliases or {}
        cli_norm = tuple(
            dict.fromkeys(
                aliases.get(v.replace("-", "_"), v.replace("-", "_"))
                for v in cli_raw
            )
        )
        entries.append(
            {
                "mcp_tool": spec.mcp_tool,
                "http_route": spec.http_route,
                "http_model": spec.http_model.__name__,
                "enum_field": spec.enum_field,
                "canonical_modes": list(mcp_vals),
                "http_modes": list(http_vals),
                "cli_command": spec.cli_command,
                "cli_normalized_modes": list(cli_norm),
                "mcp_fields": sorted(tool_def.input_model.model_fields.keys()),
                "http_fields": sorted(spec.http_model.model_fields.keys()),
                "read_only_safe": spec.mcp_tool in READ_ONLY_SAFE_TOOLS,
                "read_only_hint": bool((tool_def.annotations or {}).get("readOnlyHint", False)),
            }
        )

    return {
        "schema_version": SURFACE_SCHEMA_MANIFEST_VERSION,
        "tool_count": len(TOOLS),
        "compact_core_tools": list(COMPACT_CORE_TOOLS),
        "read_only_safe_tools": sorted(READ_ONLY_SAFE_TOOLS),
        "intentional_default_differences": [
            {"mcp_tool": k[0], "field": k[1], **v}
            for k, v in sorted(INTENTIONAL_SURFACE_DEFAULT_DIFFERENCES.items())
        ],
        "surface_bindings": entries,
    }


def audit_surface_schema_parity(
    *,
    full_schema_char_budget: int = 57_000,
    compact_schema_char_budget: int = 11_500,
) -> dict[str, Any]:
    """Verify zero MCP <-> HTTP <-> CLI schema drift, read/write separation, and token budgets."""
    manifest = compile_canonical_surface_manifest()
    issues: list[dict[str, Any]] = []

    # 0. Wave 12: Enforce 100% 42/42 MCP tool binding coverage & zero duplicate bindings
    bound_tool_list = [s.mcp_tool for s in SURFACE_BINDINGS]
    bound_tool_set = set(bound_tool_list)
    if len(bound_tool_list) != len(bound_tool_set):
        issues.append(
            {
                "code": "DUPLICATE_SURFACE_BINDINGS",
                "count": len(bound_tool_list) - len(bound_tool_set),
            }
        )
    unbound_tools = sorted(set(TOOL_BY_NAME.keys()) - bound_tool_set)
    if unbound_tools:
        issues.append(
            {
                "code": "UNBOUND_MCP_TOOLS",
                "unbound_tools": unbound_tools,
            }
        )

    # 1. Verify FastAPI route registration & exact MCP <-> HTTP enum/field/nullability/type parity + CLI coverage
    probe_app = _http_app.create_mcp_http_app()
    try:
        registered_routes = {
            getattr(route, "path", "")
            for route in probe_app.routes
            if getattr(route, "path", None)
        }
    finally:
        jm = getattr(getattr(probe_app, "state", None), "job_manager", None)
        if jm is not None and hasattr(jm, "shutdown"):
            jm.shutdown()

    for spec, entry in zip(SURFACE_BINDINGS, manifest["surface_bindings"]):
        if spec.http_route not in registered_routes:
            issues.append(
                {
                    "code": "MISSING_HTTP_ROUTE",
                    "mcp_tool": spec.mcp_tool,
                    "http_route": spec.http_route,
                }
            )
        mcp_set = set(entry["canonical_modes"])
        http_set = set(entry["http_modes"])
        if mcp_set != http_set:
            issues.append(
                {
                    "code": "MCP_HTTP_ENUM_DRIFT",
                    "mcp_tool": spec.mcp_tool,
                    "http_model": entry["http_model"],
                    "missing_in_http": sorted(mcp_set - http_set),
                    "extra_in_http": sorted(http_set - mcp_set),
                }
            )
        # Wave 11/12 field-level parameter, enum, nullability & type parity
        mcp_fields_set = set(entry["mcp_fields"])
        http_fields_set = set(entry["http_fields"])
        missing_http_fields = sorted(mcp_fields_set - http_fields_set)
        if missing_http_fields:
            issues.append(
                {
                    "code": "MCP_HTTP_MISSING_FIELDS",
                    "mcp_tool": spec.mcp_tool,
                    "http_model": entry["http_model"],
                    "missing_in_http": missing_http_fields,
                }
            )
        alias_primary_fields = {pair[0] for pair in spec.http_alias_pairs}
        for mcp_f, alias_f in spec.http_alias_pairs:
            if alias_f not in http_fields_set:
                issues.append(
                    {
                        "code": "MCP_HTTP_MISSING_ALIAS_FIELD",
                        "mcp_tool": spec.mcp_tool,
                        "http_model": entry["http_model"],
                        "field": mcp_f,
                        "expected_alias": alias_f,
                    }
                )
        tool_input_cls = TOOL_BY_NAME[spec.mcp_tool].input_model
        for shared_field in sorted(mcp_fields_set & http_fields_set):
            m_lit = set(extract_model_enum_values(tool_input_cls, shared_field))
            h_lit = set(extract_model_enum_values(spec.http_model, shared_field))
            if (m_lit or h_lit) and m_lit != h_lit:
                issues.append(
                    {
                        "code": "MCP_HTTP_FIELD_ENUM_DRIFT",
                        "mcp_tool": spec.mcp_tool,
                        "http_model": entry["http_model"],
                        "field": shared_field,
                        "missing_in_http": sorted(m_lit - h_lit),
                        "extra_in_http": sorted(h_lit - m_lit),
                    }
                )
            m_info = tool_input_cls.model_fields[shared_field]
            h_info = spec.http_model.model_fields[shared_field]
            m_none = _annotation_allows_none(m_info.annotation)
            h_none = _annotation_allows_none(h_info.annotation)
            if shared_field not in alias_primary_fields and m_none != h_none:
                issues.append(
                    {
                        "code": "MCP_HTTP_NULLABILITY_DRIFT",
                        "mcp_tool": spec.mcp_tool,
                        "http_model": entry["http_model"],
                        "field": shared_field,
                        "mcp_allows_none": m_none,
                        "http_allows_none": h_none,
                    }
                )
            m_cats = _normalize_type_categories(m_info.annotation)
            h_cats = _normalize_type_categories(h_info.annotation)
            if "any" not in m_cats and "any" not in h_cats and m_cats != h_cats:
                issues.append(
                    {
                        "code": "MCP_HTTP_TYPE_DRIFT",
                        "mcp_tool": spec.mcp_tool,
                        "http_model": entry["http_model"],
                        "field": shared_field,
                        "mcp_types": sorted(m_cats),
                        "http_types": sorted(h_cats),
                    }
                )
            if shared_field not in alias_primary_fields:
                m_req, m_def = _extract_field_default_signature(m_info)
                h_req, h_def = _extract_field_default_signature(h_info)
                exc_meta = INTENTIONAL_SURFACE_DEFAULT_DIFFERENCES.get((spec.mcp_tool, shared_field))
                if (m_req, m_def) != (h_req, h_def):
                    if (
                        exc_meta is None
                        or bool(exc_meta.get("deliverable_controlling", True))
                        or m_req
                        or h_req
                        or exc_meta.get("mcp_default") != m_def
                        or exc_meta.get("http_default") != h_def
                    ):
                        issues.append(
                            {
                                "code": "MCP_HTTP_DEFAULT_DRIFT",
                                "mcp_tool": spec.mcp_tool,
                                "http_model": entry["http_model"],
                                "field": shared_field,
                                "mcp_required": m_req,
                                "http_required": h_req,
                                "mcp_default": m_def,
                                "http_default": h_def,
                            }
                        )
                elif exc_meta is not None:
                    issues.append(
                        {
                            "code": "STALE_DEFAULT_DIFFERENCE_WHITELIST",
                            "mcp_tool": spec.mcp_tool,
                            "http_model": entry["http_model"],
                            "field": shared_field,
                            "default": m_def,
                        }
                    )
        if spec.cli_command and entry["cli_normalized_modes"]:
            cli_set = set(entry["cli_normalized_modes"])
            unknown_cli = sorted(cli_set - mcp_set)
            if unknown_cli:
                issues.append(
                    {
                        "code": "CLI_ORPHAN_MODE",
                        "mcp_tool": spec.mcp_tool,
                        "cli_command": spec.cli_command,
                        "orphan_modes": unknown_cli,
                    }
                )

    bound_by_tool = {s.mcp_tool: s for s in SURFACE_BINDINGS}
    for (exc_tool, exc_field), exc_val in sorted(INTENTIONAL_SURFACE_DEFAULT_DIFFERENCES.items()):
        sb_exc = bound_by_tool.get(exc_tool)
        if sb_exc is None or bool(exc_val.get("deliverable_controlling", True)):
            issues.append(
                {
                    "code": "INVALID_DEFAULT_DIFFERENCE_WHITELIST",
                    "mcp_tool": exc_tool,
                    "field": exc_field,
                }
            )
            continue
        m_fields_exc = TOOL_BY_NAME[exc_tool].input_model.model_fields
        h_fields_exc = sb_exc.http_model.model_fields
        if exc_field not in m_fields_exc or exc_field not in h_fields_exc:
            issues.append(
                {
                    "code": "INVALID_DEFAULT_DIFFERENCE_WHITELIST",
                    "mcp_tool": exc_tool,
                    "field": exc_field,
                }
            )

    # 2. Verify acceptance Wave 9/10 flag parity across MCP RunAcceptanceArgs & HTTP WebAcceptanceRequest
    acc_mcp_fields = set(TOOL_BY_NAME["cad_run_acceptance"].input_model.model_fields.keys())
    acc_http_fields = set(_http_app.WebAcceptanceRequest.model_fields.keys())
    for req_flag in ("visual_gate", "emit_redline_diag", "merkle_manifest", "authorized_box",
                     "editability_rules_path", "quality_rules_path", "plot_layouts", "drawing_set_manifest_path",
                     "prior_acceptance_report_path", "supersede_stale_acceptance"):
        if req_flag not in acc_mcp_fields or req_flag not in acc_http_fields:
            issues.append(
                {
                    "code": "ACCEPTANCE_FLAG_DRIFT",
                    "flag": req_flag,
                    "in_mcp": req_flag in acc_mcp_fields,
                    "in_http": req_flag in acc_http_fields,
                }
            )

    # 3. Verify strict read/write security separation on READ_ONLY_SAFE_TOOLS & readOnlyHint
    leaked_ro = sorted(READ_ONLY_SAFE_TOOLS & MUTATING_CAPABLE_TOOLS_DENY_READONLY)
    if leaked_ro:
        issues.append(
            {
                "code": "MUTATING_TOOL_IN_READONLY_SAFE",
                "tools": leaked_ro,
            }
        )
    for t_name in MUTATING_CAPABLE_TOOLS_DENY_READONLY:
        t_def = TOOL_BY_NAME.get(t_name)
        if t_def is not None and bool((t_def.annotations or {}).get("readOnlyHint", False)):
            issues.append(
                {
                    "code": "MUTATING_TOOL_MISLABELED_READONLY_HINT",
                    "tool": t_name,
                }
            )

    # 4. Verify MCP tool count & serialized JSON schema character budgets
    full_tools = list_mcp_tools()
    full_chars = len(json.dumps(full_tools, ensure_ascii=False))
    comp_sb = MCPWorkspaceSandbox(tool_discovery_mode="compact")
    comp_tools = list_mcp_tools(sandbox=comp_sb)
    comp_chars = len(json.dumps(comp_tools, ensure_ascii=False))
    if len(full_tools) != 42:
        issues.append({"code": "TOOL_COUNT_DRIFT", "actual": len(full_tools), "expected": 42})
    if full_chars >= full_schema_char_budget:
        issues.append(
            {
                "code": "FULL_SCHEMA_BUDGET_EXCEEDED",
                "actual_chars": full_chars,
                "budget_chars": full_schema_char_budget,
            }
        )
    if comp_chars >= compact_schema_char_budget:
        issues.append(
            {
                "code": "COMPACT_SCHEMA_BUDGET_EXCEEDED",
                "actual_chars": comp_chars,
                "budget_chars": compact_schema_char_budget,
            }
        )

    return {
        "schema_version": SURFACE_SCHEMA_MANIFEST_VERSION,
        "status": "passed" if not issues else "failed",
        "passed": len(issues) == 0,
        "issue_count": len(issues),
        "issues": issues,
        "tool_count": len(full_tools),
        "full_schema_chars": full_chars,
        "compact_tool_count": len(comp_tools),
        "compact_schema_chars": comp_chars,
        "read_only_safe_count": len(READ_ONLY_SAFE_TOOLS),
        "manifest": manifest,
    }
