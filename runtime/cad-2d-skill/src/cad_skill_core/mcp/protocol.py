"""Standards-compliant MCP JSON-RPC 2.0 protocol dispatcher."""

from __future__ import annotations

import json
from typing import Any, Callable

from cad_skill_core import __version__ as _CORE_VERSION
from cad_skill_core.process.progress import progress_emitter

from .registry import (
    TOOL_BY_NAME,
    call_mcp_tool,
    get_mcp_prompt,
    list_mcp_prompts,
    list_mcp_resources,
    list_mcp_tools,
    read_mcp_resource,
)
from .sandbox import MCPResourceNotFoundError, MCPWorkspaceSandbox

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "cad-operations-skill-mcp", "version": _CORE_VERSION}
_MAX_BATCH_SIZE = 32


def _is_valid_jsonrpc_id(val: Any) -> bool:
    return val is not None and not isinstance(val, bool) and isinstance(val, (str, int))


def _is_valid_client_response_frame(message: dict[str, Any]) -> bool:
    """Return True if ``message`` is a valid client-sent JSON-RPC 2.0 Response object."""
    if message.get("jsonrpc") != "2.0" or "method" in message:
        return False
    if "id" not in message or not _is_valid_jsonrpc_id(message["id"]):
        return False
    has_result = "result" in message
    has_error = "error" in message
    if has_result == has_error:
        return False
    if has_error:
        err = message["error"]
        if (
            not isinstance(err, dict)
            or isinstance(err.get("code"), bool)
            or not isinstance(err.get("code"), int)
            or not isinstance(err.get("message"), str)
        ):
            return False
    return True


class MCPDispatcher:
    """Stateless/sandbox-bound JSON-RPC 2.0 dispatcher for MCP requests.

    ``notifier`` (optional) receives server-initiated JSON-RPC notifications while a
    request is running. When a ``tools/call`` carries ``params._meta.progressToken``,
    drawing generators report each finished stage as ``notifications/progress`` through
    it, so clients can show the drawing process instead of a silent wait.
    """

    def __init__(
        self,
        sandbox: MCPWorkspaceSandbox | None = None,
        *,
        notifier: Callable[[dict[str, Any]], None] | None = None,
        remember_negotiated_version: bool = True,
    ) -> None:
        self.sandbox = sandbox or MCPWorkspaceSandbox()
        self.notifier = notifier
        self._negotiated_version: str | None = None
        self._remember_negotiated_version: bool = bool(remember_negotiated_version)

    def handle_raw_json(self, raw_line: str, *, protocol_version: str | None = None) -> str | None:
        try:
            parsed = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            return json.dumps(
                self._error(None, -32700, f"Parse error: {exc}"),
                ensure_ascii=False,
            )
        response = self.handle_payload(parsed, protocol_version=protocol_version)
        if response is None:
            return None
        return json.dumps(response, ensure_ascii=False)

    def handle_payload(
        self,
        payload: Any,
        *,
        protocol_version: str | None = None,
    ) -> dict[str, Any] | list[dict[str, Any]] | None:
        if isinstance(payload, list):
            if not payload:
                return self._error(None, -32600, "Invalid Request: empty batch")
            eff_ver = (protocol_version or self._negotiated_version or "").strip()
            has_2025_06_18_init = any(
                isinstance(it, dict)
                and it.get("method") == "initialize"
                and str((it.get("params") if isinstance(it.get("params"), dict) else {}).get("protocolVersion", DEFAULT_PROTOCOL_VERSION)).strip()
                == "2025-06-18"
                for it in payload
            )
            if eff_ver == "2025-06-18" or has_2025_06_18_init:
                return self._error(
                    None,
                    -32600,
                    "Invalid Request: JSON-RPC batching is disallowed in MCP protocol 2025-06-18",
                )
            if len(payload) > _MAX_BATCH_SIZE:
                return self._error(
                    None,
                    -32600,
                    f"Invalid Request: batch size {len(payload)} exceeds maximum {_MAX_BATCH_SIZE}",
                )
            responses = [
                resp
                for item in payload
                if (resp := self._handle_single(item)) is not None
            ]
            return responses if responses else None
        return self._handle_single(payload)

    def _handle_single(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raw_id = message.get("id") if isinstance(message, dict) else None
            safe_id = raw_id if _is_valid_jsonrpc_id(raw_id) else None
            return self._error(safe_id, -32600, "Invalid Request: expected JSON-RPC 2.0 object")

        # Client-sent JSON-RPC Response frame (e.g. reply to server request) -> acknowledge with None (HTTP 202)
        if "method" not in message and _is_valid_client_response_frame(message):
            return None

        has_id = "id" in message
        req_id = message.get("id")
        if has_id and not _is_valid_jsonrpc_id(req_id):
            return self._error(
                None,
                -32600,
                "Invalid Request: request 'id' must be a non-null string or integer",
            )

        method = message.get("method")
        if not isinstance(method, str) or not method:
            return self._error(req_id if has_id else None, -32600, "Invalid Request: missing method")

        is_notification = not has_id
        params = message.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if is_notification:
                return None
            return self._error(req_id, -32602, "Invalid params: expected object")

        if is_notification:
            return None

        if method.startswith("notifications/"):
            return self._error(req_id, -32601, f"Method not found: {method}")

        try:
            result = self._dispatch_method(method, params)
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except (MCPResourceNotFoundError, FileNotFoundError) as exc:
            code = -32002 if method == "resources/read" else -32602
            return self._error(req_id, code, f"Resource not found: {exc}")
        except KeyError as exc:
            code = -32601 if method not in {
                "tools/call",
                "resources/read",
                "prompts/get",
            } else -32602
            return self._error(req_id, code, str(exc))
        except (ValueError, TypeError) as exc:
            return self._error(req_id, -32602, f"Invalid params: {exc}")
        except Exception as exc:
            return self._error(req_id, -32603, f"Internal error: {type(exc).__name__}: {exc}")

    @staticmethod
    def _validate_list_cursor(params: dict[str, Any]) -> None:
        if "cursor" not in params or params["cursor"] is None:
            return
        cursor = params["cursor"]
        if not isinstance(cursor, str) or cursor != "":
            raise ValueError(f"Invalid or unknown pagination cursor: {cursor!r}")

    def _dispatch_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            raw_ver = params.get("protocolVersion")
            if raw_ver is None:
                negotiated = DEFAULT_PROTOCOL_VERSION
            else:
                requested_version = str(raw_ver).strip()
                if requested_version in SUPPORTED_PROTOCOL_VERSIONS:
                    negotiated = requested_version
                elif requested_version and requested_version < SUPPORTED_PROTOCOL_VERSIONS[-1]:
                    negotiated = SUPPORTED_PROTOCOL_VERSIONS[-1]
                else:
                    negotiated = DEFAULT_PROTOCOL_VERSION
            if self._remember_negotiated_version:
                self._negotiated_version = negotiated
            return {
                "protocolVersion": negotiated,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                    "prompts": {"listChanged": False},
                    "extensions": {
                        "io.modelcontextprotocol/ui": {
                            "mimeTypes": ["text/html;profile=mcp-app"]
                        }
                    },
                },
                "serverInfo": SERVER_INFO,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            self._validate_list_cursor(params)
            return {"tools": list_mcp_tools(sandbox=self.sandbox)}
        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                raise ValueError("tools/call requires string 'name'")
            tool_args = params.get("arguments", {})
            if tool_args is not None and not isinstance(tool_args, dict):
                raise ValueError("tools/call 'arguments' must be an object")
            if tool_name not in TOOL_BY_NAME:
                raise KeyError(f"Unknown tool: {tool_name}")
            meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
            progress_token = meta.get("progressToken")
            if progress_token is None or self.notifier is None:
                return call_mcp_tool(
                    self.sandbox,
                    tool_name,
                    tool_args,
                    include_ui_views=False,
                )
            notifier = self.notifier

            def _notify_progress(progress: float, total: float | None, message: str | None) -> None:
                note_params: dict[str, Any] = {"progressToken": progress_token, "progress": progress}
                if total is not None:
                    note_params["total"] = total
                if message:
                    note_params["message"] = message
                notifier({"jsonrpc": "2.0", "method": "notifications/progress", "params": note_params})

            with progress_emitter(_notify_progress):
                return call_mcp_tool(
                    self.sandbox,
                    tool_name,
                    tool_args,
                    include_ui_views=False,
                )
        if method == "resources/list":
            self._validate_list_cursor(params)
            return {"resources": list_mcp_resources()}
        if method == "resources/templates/list":
            self._validate_list_cursor(params)
            return {
                "resourceTemplates": [
                    {
                        "uriTemplate": "cad://tasks/{task_id}/audit",
                        "name": "Task Audit Report",
                        "description": "Audit JSON generated for a specific MCP task_id.",
                        "mimeType": "application/json",
                    },
                    {
                        "uriTemplate": "cad://tasks/{task_id}/process",
                        "name": "Task Drafting Process",
                        "description": "Ordered drafting stages (cad-process-journal/v1) and check markers pinned to drawing coordinates.",
                        "mimeType": "application/json",
                    },
                    {
                        "uriTemplate": "cad://tasks/{task_id}/acceptance",
                        "name": "Task Unified Acceptance Report",
                        "description": "Unified tiered CAD acceptance report (cad-unified-acceptance/v1) for a specific MCP task_id.",
                        "mimeType": "application/json",
                    },
                    {
                        "uriTemplate": "cad://tools/search?q={query}",
                        "name": "On-Demand MCP Tool Search",
                        "description": "Search CAD MCP tools and schemas by keyword or engineering domain.",
                        "mimeType": "application/json",
                    },
                ]
            }
        if method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri:
                raise ValueError("resources/read requires string 'uri'")
            return read_mcp_resource(self.sandbox, uri)
        if method == "prompts/list":
            self._validate_list_cursor(params)
            return {"prompts": list_mcp_prompts()}
        if method == "prompts/get":
            pname = params.get("name")
            if not isinstance(pname, str) or not pname:
                raise ValueError("prompts/get requires string 'name'")
            pargs = params.get("arguments", {})
            if pargs is not None and not isinstance(pargs, dict):
                raise ValueError("prompts/get 'arguments' must be an object")
            return get_mcp_prompt(pname, pargs)
        raise KeyError(f"Method not found: {method}")

    @staticmethod
    def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }
