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
from typing import Any, Literal, get_args, get_origin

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


def _extract_literal_values(annotation: Any) -> tuple[str, ...]:
    origin = get_origin(annotation)
    if origin is Literal:
        return tuple(str(v) for v in get_args(annotation))
    for arg in get_args(annotation):
        vals = _extract_literal_values(arg)
        if vals:
            return vals
    return ()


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

    # 1. Verify FastAPI route registration & exact MCP <-> HTTP enum parity + CLI coverage
    probe_app = _http_app.create_mcp_http_app()
    registered_routes = {
        getattr(route, "path", "")
        for route in probe_app.routes
        if getattr(route, "path", None)
    }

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
        # Wave 11 field-level parameter parity + all-shared-field Literal enum parity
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

    # 2. Verify acceptance Wave 9/10 flag parity across MCP RunAcceptanceArgs & HTTP WebAcceptanceRequest
    acc_mcp_fields = set(TOOL_BY_NAME["cad_run_acceptance"].input_model.model_fields.keys())
    acc_http_fields = set(_http_app.WebAcceptanceRequest.model_fields.keys())
    for req_flag in ("visual_gate", "emit_redline_diag", "merkle_manifest", "authorized_box"):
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
