"""Newline-delimited JSON-RPC 2.0 stdio transport for local MCP clients."""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import threading
from typing import BinaryIO, TextIO

from .protocol import MCPDispatcher
from .sandbox import MCPWorkspaceSandbox

_MAX_STDIO_FRAME_BYTES = 16 * 1024 * 1024  # 16 MiB per-line limit


def _iter_bounded_frames(
    stdin: TextIO | BinaryIO | None,
    max_bytes: int = _MAX_STDIO_FRAME_BYTES,
) -> Iterator[tuple[str | None, dict | None]]:
    """Yield ``(decoded_line, error_obj)`` pairs with byte-bounded reading and UTF-8 validation."""
    bin_stream: BinaryIO | None = None
    if stdin is None:
        bin_stream = getattr(sys.stdin, "buffer", None)
    elif isinstance(stdin, (io.RawIOBase, io.BufferedIOBase)):
        bin_stream = stdin  # type: ignore[assignment]
    elif hasattr(stdin, "buffer") and isinstance(getattr(stdin, "buffer"), (io.RawIOBase, io.BufferedIOBase)):
        bin_stream = getattr(stdin, "buffer")

    if bin_stream is not None:
        while True:
            chunk = bin_stream.readline(max_bytes + 1)
            if not chunk:
                break
            body_bytes = chunk.rstrip(b"\r\n")
            if len(body_bytes) > max_bytes or (len(chunk) > max_bytes and not chunk.endswith(b"\n")):
                if not chunk.endswith(b"\n"):
                    while True:
                        rem = bin_stream.readline(65536)
                        if not rem or rem.endswith(b"\n"):
                            break
                yield None, MCPDispatcher._error(
                    None,
                    -32600,
                    f"Invalid Request: JSON-RPC frame exceeds {max_bytes} byte limit",
                )
                continue
            stripped_bytes = body_bytes.strip()
            if not stripped_bytes:
                continue
            try:
                decoded = stripped_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                yield None, MCPDispatcher._error(None, -32700, f"Parse error: invalid UTF-8 frame: {exc}")
                continue
            yield decoded, None
        return

    assert stdin is not None
    text_stream: TextIO = stdin  # type: ignore[assignment]
    while True:
        raw_line = text_stream.readline(max_bytes + 1)
        if not raw_line:
            break
        try:
            encoded = raw_line.rstrip("\r\n").encode("utf-8")
        except UnicodeEncodeError as exc:
            yield None, MCPDispatcher._error(None, -32700, f"Parse error: invalid UTF-8 frame: {exc}")
            continue
        if len(encoded) > max_bytes or (len(raw_line) > max_bytes and not raw_line.endswith("\n")):
            if not raw_line.endswith("\n"):
                while True:
                    rem_t = text_stream.readline(65536)
                    if not rem_t or rem_t.endswith("\n"):
                        break
            yield None, MCPDispatcher._error(
                None,
                -32600,
                f"Invalid Request: JSON-RPC frame exceeds {max_bytes} byte limit",
            )
            continue
        stripped = raw_line.strip()
        if not stripped:
            continue
        yield stripped, None


def serve_stdio(
    *,
    workspace_root: Path | None = None,
    read_only: bool | None = None,
    allowed_tools: list[str] | None = None,
    tool_discovery_mode: str | None = None,
    domains: list[str] | None = None,
    stdin: TextIO | BinaryIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    max_frame_bytes: int = _MAX_STDIO_FRAME_BYTES,
) -> int:
    """Run MCP stdio server loop, keeping stdout strictly pure JSON-RPC frames."""

    err_stream = stderr if stderr is not None else sys.stderr
    write_lock = threading.Lock()
    rpc_fd: int | None = None
    rpc_bin_out: io.FileIO | None = None

    if stdout is None:
        rpc_fd = os.dup(1)
        try:
            target_err_fd = err_stream.fileno()
        except (AttributeError, io.UnsupportedOperation, OSError):
            target_err_fd = 2
        os.dup2(target_err_fd, 1)
        rpc_bin_out = os.fdopen(rpc_fd, "wb", buffering=0, closefd=False)

    try:
        with contextlib.redirect_stdout(err_stream):
            sandbox = MCPWorkspaceSandbox(
                workspace_root,
                read_only=read_only,
                allowed_tools=allowed_tools,
                tool_discovery_mode=tool_discovery_mode,
                domains=domains,
            )
            dispatcher = MCPDispatcher(sandbox)

        def _write_frame(line_text: str) -> bool:
            with write_lock:
                try:
                    if rpc_bin_out is not None:
                        rpc_bin_out.write((line_text + "\n").encode("utf-8"))
                        rpc_bin_out.flush()
                    else:
                        assert stdout is not None
                        stdout.write(line_text + "\n")
                        stdout.flush()
                    return True
                except BrokenPipeError:
                    return False

        def _write_notification(note: dict) -> None:
            _write_frame(json.dumps(note, ensure_ascii=False))

        # Server-initiated notifications (e.g. per-stage notifications/progress) share the
        # pure JSON-RPC stdout channel with responses under a shared write lock.
        dispatcher.notifier = _write_notification

        for decoded_line, err_obj in _iter_bounded_frames(stdin, max_bytes=max_frame_bytes):
            if err_obj is not None:
                if not _write_frame(json.dumps(err_obj, ensure_ascii=False)):
                    break
                continue
            assert decoded_line is not None
            with contextlib.redirect_stdout(err_stream):
                response_line = dispatcher.handle_raw_json(decoded_line)
            if response_line is not None:
                if not _write_frame(response_line):
                    break
    finally:
        if rpc_bin_out is not None:
            with contextlib.suppress(OSError):
                rpc_bin_out.flush()
                rpc_bin_out.close()
        if rpc_fd is not None:
            with contextlib.suppress(OSError):
                os.dup2(rpc_fd, 1)
            with contextlib.suppress(OSError):
                os.close(rpc_fd)
    return 0
