"""Web/MCP security middleware: constant-time API key auth, CORS, and anti-DXF-bomb guards."""

from __future__ import annotations

import hmac
import os
from pathlib import Path
from typing import Sequence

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


def install_security_middlewares(
    app: FastAPI,
    *,
    api_key: str | None = None,
    cors_origins: Sequence[str] | None = None,
) -> None:
    """Attach optional CORS policy and constant-time API key guard to FastAPI app."""

    env_origins_raw = os.environ.get("CAD_CORS_ORIGINS", "").strip()
    resolved_origins = (
        list(cors_origins)
        if cors_origins is not None
        else ([o.strip() for o in env_origins_raw.split(",") if o.strip()] if env_origins_raw else [])
    )
    if resolved_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=resolved_origins,
            # Auth uses an explicit Bearer / X-API-Key header, never cookies: do not
            # let cross-origin pages send ambient credentials.
            allow_credentials=False,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-API-Key"],
        )

    expected_key = resolve_configured_api_key(api_key)
    app.state.api_key_required = expected_key is not None
    # Lets auth-exempt routes (e.g. health) decide whether to reveal sensitive fields.
    app.state.is_request_authorized = lambda request: check_request_api_key(request, expected_key)

    @app.middleware("http")
    async def _api_key_guard(request: Request, call_next):
        path = request.url.path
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
            return await call_next(request)
        if not check_request_api_key(request, expected_key):
            return JSONResponse(
                status_code=401,
                content={
                    "status": "error",
                    "error": "unauthorized: valid Bearer token or X-API-Key required",
                },
            )
        return await call_next(request)
