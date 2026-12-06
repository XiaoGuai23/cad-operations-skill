"""Web/MCP security middleware: DNS-rebinding Host/Origin guard, constant-time API key auth, CORS, and DXF limits."""

from __future__ import annotations

import hmac
import ipaddress
import os
import re
from typing import Sequence
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from cad_skill_core.dxf_safety import (
    DEFAULT_MAX_ABS_COORD,
    DEFAULT_MAX_DXF_ENTITIES,
    DXFBombError,
    inspect_dxf_safety_limits,
)
from .sandbox import MCPSandboxError

_LOOPBACK_HOSTS: frozenset[str] = frozenset(
    {
        "localhost",
        "127.0.0.1",
        "::1",
        "[::1]",
    }
)

DEFAULT_MAX_API_BODY_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_UPLOAD_BODY_BYTES = 34 * 1024 * 1024


class _PayloadTooLargeASGIError(BaseException):
    def __init__(self, limit_bytes: int) -> None:
        super().__init__(f"request body exceeds {limit_bytes} byte limit")
        self.limit_bytes = limit_bytes

_LOOPBACK_ORIGIN_RE = re.compile(
    r"^https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::(\d{1,5}))?$",
    re.IGNORECASE,
)


def resolve_configured_api_key(explicit_api_key: str | None = None) -> str | None:
    raw = explicit_api_key if explicit_api_key is not None else os.environ.get("CAD_API_KEY")
    if raw is None:
        return None
    cleaned = raw.strip()
    return cleaned or None


def check_request_api_key(request: Request, expected_key: str | None) -> bool:
    """Constant-time check of Authorization: Bearer <key> or X-API-Key header."""

    if not expected_key:
        return True
    candidate = ""
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        candidate = auth_header[7:].strip()
    elif "x-api-key" in request.headers:
        candidate = request.headers.get("x-api-key", "").strip()
    if not candidate:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected_key.encode("utf-8"))


def _parse_host_header(raw_host: str) -> str | None:
    val = raw_host.strip().lower()
    if not val or any(ch in val for ch in (" ", "\t", "/", "\\", "@", ",", "?")):
        return None
    if val.startswith("["):
        end = val.find("]")
        if end == -1:
            return None
        ip_body = val[1:end]
        rest = val[end + 1 :]
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                return None
            port = int(rest[1:])
            if not (1 <= port <= 65535):
                return None
        return f"[{ip_body}]"
    if val == "::1":
        return "::1"
    if ":" in val:
        if val.count(":") > 1:
            try:
                ipaddress.ip_address(val)
                return val
            except ValueError:
                return None
        host_part, port_part = val.rsplit(":", 1)
        if not host_part or not port_part.isdigit():
            return None
        port = int(port_part)
        if not (1 <= port <= 65535):
            return None
        return host_part
    return val


def _bound_non_wildcard_ip(request: Request) -> set[str]:
    server = request.scope.get("server")
    if not isinstance(server, (tuple, list)) or not server:
        return set()
    srv_host = str(server[0] or "").strip().lower().strip("[]")
    if not srv_host or srv_host in {"0.0.0.0", "::"}:
        return set()
    try:
        ip_obj = ipaddress.ip_address(srv_host)
    except ValueError:
        return set()
    if ip_obj.is_unspecified:
        return set()
    if ip_obj.version == 6:
        return {srv_host, f"[{srv_host}]"}
    return {srv_host}


def _is_inprocess_asgi_testclient(request: Request, raw_host: str) -> bool:
    """Allow bare `Host: testserver` ONLY on Starlette's in-process ASGI TestClient unless disabled by env."""
    env_ts = os.environ.get("CAD_MCP_ALLOW_TESTSERVER", "").strip().lower()
    if env_ts in {"0", "false", "no", "off"}:
        return False
    if env_ts in {"1", "true", "yes", "on"}:
        return _parse_host_header(raw_host) == "testserver"
    if raw_host.strip().lower() != "testserver":
        return False
    client_info = request.scope.get("client")
    server_info = request.scope.get("server")
    return (
        isinstance(client_info, (tuple, list))
        and len(client_info) >= 1
        and client_info[0] == "testclient"
        and isinstance(server_info, (tuple, list))
        and len(server_info) >= 1
        and server_info[0] == "testserver"
    )


def _raw_header_values(scope: dict, header_name_lower: bytes) -> list[str]:
    values: list[str] = []
    for k, v in scope.get("headers") or ():
        if isinstance(k, (bytes, bytearray)) and k.lower() == header_name_lower:
            try:
                values.append(bytes(v).decode("latin-1"))
            except Exception:
                values.append("")
    return values


def _is_trusted_host(request: Request, configured_hosts: frozenset[str]) -> bool:
    raw_hosts = _raw_header_values(request.scope, b"host")
    if len(raw_hosts) != 1:
        return False
    raw_host = raw_hosts[0]
    parsed = _parse_host_header(raw_host)
    if parsed is None:
        return False
    allowed = set(_LOOPBACK_HOSTS) | set(configured_hosts) | _bound_non_wildcard_ip(request)
    if "*" in allowed:
        return True
    bare = parsed.strip("[]")
    if parsed in allowed or bare in allowed:
        return True
    return _is_inprocess_asgi_testclient(request, raw_host)


def _is_trusted_origin(
    origin_raw: str,
    resolved_origins: Sequence[str],
    configured_hosts: frozenset[str],
    bound_ips: set[str],
) -> bool:
    orig = origin_raw.strip()
    if not orig:
        return False
    norm_allowed = {o.strip().rstrip("/").lower() for o in resolved_origins if o.strip()}
    if "*" in norm_allowed:
        return True
    if orig.lower() == "null":
        return "null" in norm_allowed
    if orig.rstrip("/").lower() in norm_allowed:
        return True
    m_loop = _LOOPBACK_ORIGIN_RE.fullmatch(orig)
    if m_loop is not None:
        port_s = m_loop.group(1)
        if port_s is not None and not (1 <= int(port_s) <= 65535):
            return False
        return True

    extra_hosts = {h.strip("[]") for h in (set(configured_hosts) | bound_ips) if h and h != "*"}
    if extra_hosts:
        try:
            parts = urlsplit(orig)
        except ValueError:
            return False
        if (
            parts.scheme.lower() in {"http", "https"}
            and not parts.path
            and not parts.query
            and not parts.fragment
            and (parts.hostname or "").lower() in extra_hosts
        ):
            return True
    return False


def _resolve_max_api_body_bytes(explicit_limit: int | None = None) -> int:
    if explicit_limit is not None:
        return max(1024, int(explicit_limit))
    env_raw = os.environ.get("CAD_MAX_API_BODY_BYTES", "").strip()
    if env_raw:
        try:
            return max(1024, int(env_raw))
        except ValueError:
            pass
    return DEFAULT_MAX_API_BODY_BYTES


def install_security_middlewares(
    app: FastAPI,
    *,
    api_key: str | None = None,
    cors_origins: Sequence[str] | None = None,
    allowed_hosts: Sequence[str] | None = None,
    max_api_body_bytes: int | None = None,
) -> None:
    """Attach pure-ASGI DNS-rebinding Host/Origin guard, streaming body limit, API key auth, and outermost CORS."""

    env_origins_raw = os.environ.get("CAD_CORS_ORIGINS", "").strip()
    resolved_origins = (
        list(cors_origins)
        if cors_origins is not None
        else ([o.strip() for o in env_origins_raw.split(",") if o.strip()] if env_origins_raw else [])
    )
    api_body_limit = _resolve_max_api_body_bytes(max_api_body_bytes)
    upload_body_limit = max(api_body_limit, DEFAULT_MAX_UPLOAD_BODY_BYTES)

    env_hosts_raw = os.environ.get("CAD_ALLOWED_HOSTS", "").strip()
    raw_hosts = (
        list(allowed_hosts)
        if allowed_hosts is not None
        else ([h.strip() for h in env_hosts_raw.split(",") if h.strip()] if env_hosts_raw else [])
    )
    normalized_hosts: set[str] = set()
    for h_item in raw_hosts:
        if h_item.strip() == "*":
            normalized_hosts.add("*")
        else:
            parsed_h = _parse_host_header(h_item)
            if parsed_h:
                normalized_hosts.add(parsed_h)
    configured_hosts = frozenset(normalized_hosts)

    expected_key = resolve_configured_api_key(api_key)
    app.state.api_key_required = expected_key is not None
    # Lets auth-exempt routes (e.g. health) decide whether to reveal sensitive fields.
    app.state.is_request_authorized = lambda request: check_request_api_key(request, expected_key)

    class _SecurityAndApiKeyMiddleware:
        def __init__(self, inner_app) -> None:
            self.app = inner_app

        async def __call__(self, scope, receive, send) -> None:
            if scope.get("type") != "http":
                await self.app(scope, receive, send)
                return

            request = Request(scope)
            path = request.url.path
            is_mcp_route = path == "/mcp" or path.startswith("/mcp/")
            is_local_api_without_key = expected_key is None and path.startswith("/api/") and path != "/api/v1/health"

            # DNS rebinding & cross-origin browser protection on /mcp and unauthenticated local APIs
            if is_mcp_route or is_local_api_without_key:
                if not _is_trusted_host(request, configured_hosts):
                    resp = JSONResponse(
                        status_code=403,
                        content={
                            "status": "error",
                            "error": "forbidden: untrusted Host header (DNS rebinding protection)",
                        },
                    )
                    await resp(scope, receive, send)
                    return
                raw_origins = _raw_header_values(scope, b"origin")
                if raw_origins:
                    if len(raw_origins) != 1 or "," in raw_origins[0] or not _is_trusted_origin(
                        raw_origins[0],
                        resolved_origins,
                        configured_hosts,
                        _bound_non_wildcard_ip(request),
                    ):
                        resp = JSONResponse(
                            status_code=403,
                            content={
                                "status": "error",
                                "error": "forbidden: untrusted Origin header",
                            },
                        )
                        await resp(scope, receive, send)
                        return

            # Public endpoints: health probe, Showcase Portal (`/` & `/showcase`), Web Studio (`/studio`),
            # and read-only packaged showcase media & workflow docs/examples
            if (
                request.method == "OPTIONS"
                or path in {"/", "/studio", "/showcase", "/api/v1/health"}
                or (
                    request.method == "GET"
                    and path.startswith(("/assets/", "/studio-assets/", "/references/", "/companion-skills/", "/examples/"))
                )
            ):
                await self.app(scope, receive, send)
                return
            if not check_request_api_key(request, expected_key):
                resp = JSONResponse(
                    status_code=401,
                    content={
                        "status": "error",
                        "error": "unauthorized: valid Bearer token or X-API-Key required",
                    },
                )
                await resp(scope, receive, send)
                return

            # Pure-ASGI streaming request body byte cap for /api/v1/* and /mcp write requests
            if request.method in {"POST", "PUT", "PATCH"} and (path.startswith("/api/v1/") or is_mcp_route):
                is_upload_route = path in {"/api/v1/uploads", "/api/v1/uploads/raw"}
                body_limit = upload_body_limit if is_upload_route else api_body_limit
                cl_header = request.headers.get("content-length", "").strip()
                if cl_header:
                    try:
                        if int(cl_header) > body_limit:
                            msg_413 = f"payload too large: request body exceeds {body_limit} byte limit"
                            resp = JSONResponse(
                                status_code=413,
                                content={"status": "error", "error": msg_413, "detail": msg_413},
                            )
                            await resp(scope, receive, send)
                            return
                    except ValueError:
                        pass

                received_bytes = 0
                response_started = False

                async def _tracked_send(message) -> None:
                    nonlocal response_started
                    if message.get("type") == "http.response.start":
                        response_started = True
                    await send(message)

                async def _limited_receive():
                    nonlocal received_bytes
                    msg = await receive()
                    if msg.get("type") == "http.request":
                        chunk = msg.get("body", b"") or b""
                        received_bytes += len(chunk)
                        if received_bytes > body_limit:
                            raise _PayloadTooLargeASGIError(body_limit)
                    return msg

                try:
                    await self.app(scope, _limited_receive, _tracked_send)
                except _PayloadTooLargeASGIError as exc:
                    if not response_started:
                        msg_413 = f"payload too large: {exc}"
                        resp = JSONResponse(
                            status_code=413,
                            content={"status": "error", "error": msg_413, "detail": msg_413},
                        )
                        await resp(scope, receive, send)
                    return
                return

            await self.app(scope, receive, send)

    app.add_middleware(_SecurityAndApiKeyMiddleware)
    # Register CORSMiddleware LAST so it sits at the outermost ASGI layer and attaches
    # Access-Control-Allow-Origin even on early 401 / 403 / 413 security responses.
    if resolved_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=resolved_origins,
            # Auth uses an explicit Bearer / X-API-Key header, never cookies: do not
            # let cross-origin pages send ambient credentials.
            allow_credentials=False,
            allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "X-API-Key",
                "MCP-Protocol-Version",
                "Mcp-Session-Id",
                "Last-Event-ID",
                "Accept",
            ],
            expose_headers=["Mcp-Session-Id", "MCP-Protocol-Version"],
        )
