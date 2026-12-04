"""Newline-delimited JSON-RPC 2.0 stdio transport for local MCP clients."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
from typing import TextIO

from .protocol import MCPDispatcher
from .sandbox import MCPWorkspaceSandbox


def serve_stdio(
    *,
    workspace_root: Path | None = None,
    read_only: bool | None = None,
    allowed_tools: list[str] | None = None,
    tool_discovery_mode: str | None = None,
    domains: list[str] | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run MCP stdio server loop, keeping stdout strictly pure JSON-RPC frames."""

    in_stream = stdin if stdin is not None else io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8")
    out_stream = stdout if stdout is not None else io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True)
    err_stream = stderr if stderr is not None else sys.stderr

    sandbox = MCPWorkspaceSandbox(
        workspace_root,
        read_only=read_only,
        allowed_tools=allowed_tools,
        tool_discovery_mode=tool_discovery_mode,
        domains=domains,
    )
    dispatcher = MCPDispatcher(sandbox)

    def _write_notification(note: dict) -> None:
        out_stream.write(json.dumps(note, ensure_ascii=False) + "\n")
        out_stream.flush()

    # Server-initiated notifications (e.g. per-stage notifications/progress) share the
    # pure JSON-RPC stdout channel with responses.
    dispatcher.notifier = _write_notification

    for raw_line in in_stream:
        stripped = raw_line.strip()
        if not stripped:
            continue
        with contextlib.redirect_stdout(err_stream):
            response_line = dispatcher.handle_raw_json(stripped)
        if response_line is not None:
            out_stream.write(response_line + "\n")
            out_stream.flush()
    return 0
