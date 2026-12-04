"""Controlled workspace sandboxing, path boundary checks, and render locking for MCP."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import uuid
from typing import Any

from cad_skill_core.path_guard import (
    MCPSandboxError,
    resolve_safe_child_path,
    validate_safe_single_name,
)
from cad_skill_core.rendering.preview import _FONT_RENDER_LOCK

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{2,80}$")
_SAFE_FILENAME_RE = re.compile(r"^[\w\u4e00-\u9fff][\w\u4e00-\u9fff. ()_-]{0,120}$")
_MAX_INPUT_BYTES = 32 * 1024 * 1024  # 32 MiB guard against oversized uploads

# Per-context memo of DXF files that already passed the bomb pre-scan, keyed by file identity
# (path, size, mtime_ns, inode, entity limit). Only active inside ``reuse_dxf_safety_scans()``.
_DXF_SCAN_MEMO: ContextVar[set[tuple[Any, ...]] | None] = ContextVar("cad_dxf_scan_memo", default=None)


def default_repo_root() -> Path:
    return Path(__file__).resolve().parents[5]


def default_runtime_root() -> Path:
    return Path(__file__).resolve().parents[3]


class MCPWorkspaceSandbox:
    """Isolates MCP/API tasks inside a controlled root directory with optional READ_ONLY & allowlist policies."""

    def __init__(
        self,
        workspace_root: Path | None = None,
        *,
        allowed_read_roots: Sequence[Path] | None = None,
        max_dxf_entities: int = 100_000,
        read_only: bool | None = None,
        allowed_tools: Sequence[str] | None = None,
        tool_discovery_mode: str | None = None,
        domains: Sequence[str] | None = None,
    ) -> None:
        self.max_dxf_entities = int(max_dxf_entities)
        env_ro = os.environ.get("CAD_MCP_READ_ONLY", "").strip().lower()
        self.read_only: bool = bool(read_only) if read_only is not None else (env_ro in {"1", "true", "yes", "on"})

        env_allow = os.environ.get("CAD_MCP_ALLOWED_TOOLS", "").strip()
        raw_allowed = (
            list(allowed_tools)
            if allowed_tools is not None
            else ([t.strip() for t in env_allow.split(",") if t.strip()] if env_allow else None)
        )
        self.allowed_tools: frozenset[str] | None = frozenset(raw_allowed) if raw_allowed is not None else None

        env_dom = os.environ.get("CAD_MCP_DOMAINS", "").strip()
        raw_domains = (
            [str(d).strip().lower() for d in domains if str(d).strip()]
            if domains is not None
            else ([d.strip().lower() for d in env_dom.split(",") if d.strip()] if env_dom else None)
        )
        self.domains: frozenset[str] | None = frozenset(raw_domains) if raw_domains else None

        raw_mode = (tool_discovery_mode or os.environ.get("CAD_MCP_TOOL_MODE") or "full").strip().lower()
        self.tool_discovery_mode: str = "compact" if raw_mode == "compact" else "full"

        env_ws = os.environ.get("CAD_MCP_WORKSPACE")
        raw_root = (
            Path(workspace_root)
            if workspace_root is not None
            else (Path(env_ws) if env_ws else default_repo_root() / "output" / "mcp_workspace")
        )
        self.workspace_root = raw_root.expanduser().resolve()
        self.tasks_root = self.workspace_root / "tasks"
        self.uploads_root = self.workspace_root / "uploads"
        self.checkpoint_dir = self.workspace_root / ".cad-checkpoints"
        self.tasks_root.mkdir(parents=True, exist_ok=True)
        self.uploads_root.mkdir(parents=True, exist_ok=True)

        repo_root = default_repo_root()
        runtime_root = default_runtime_root()
        default_reads = [
            self.workspace_root,
            repo_root / "examples",
            runtime_root / "examples",
            runtime_root / "knowledge",
        ]
        extras = [Path(p).expanduser().resolve() for p in (allowed_read_roots or ())]
        self.allowed_read_roots: tuple[Path, ...] = tuple(
            dict.fromkeys(p.resolve() for p in (*default_reads, *extras) if p.exists() or p == self.workspace_root)
        )
        self.render_lock = _FONT_RENDER_LOCK

    def allocate_task_dir(self, prefix: str = "task") -> tuple[str, Path]:
        if self.read_only:
            raise MCPSandboxError(
                f"MCP server is running in READ_ONLY policy mode; mutating task allocation '{prefix}' is disabled."
            )
        clean_prefix = re.sub(r"[^A-Za-z0-9_-]", "", prefix)[:8] or "t"
        stamp = datetime.now(timezone.utc).strftime("%y%m%d%H%M%S")
        task_id = f"{clean_prefix}-{stamp}-{uuid.uuid4().hex[:6]}"
        task_dir = (self.tasks_root / task_id).resolve()
        self._assert_within(task_dir, self.tasks_root)
        task_dir.mkdir(parents=True, exist_ok=False)
        return task_id, task_dir

    def resolve_task_dir(self, task_id: str) -> Path:
        if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
            raise MCPSandboxError(f"invalid task_id format: {task_id!r}")
        candidate = (self.tasks_root / task_id).resolve()
        self._assert_within(candidate, self.tasks_root)
        if not candidate.is_dir():
            raise MCPSandboxError(f"unknown task_id: {task_id}")
        return candidate

    def resolve_task_artifact(self, task_id: str, filename: str) -> Path:
        if not isinstance(filename, str) or ".." in filename or "/" in filename or "\\" in filename:
            raise MCPSandboxError(f"invalid artifact filename: {filename!r}")
        if not _SAFE_FILENAME_RE.fullmatch(filename):
            raise MCPSandboxError(f"disallowed artifact filename: {filename!r}")
        task_dir = self.resolve_task_dir(task_id)
        for sub in (task_dir / "output" / filename, task_dir / filename):
            resolved = sub.resolve()
            self._assert_within(resolved, task_dir)
            if resolved.is_file():
                return resolved
        raise MCPSandboxError(f"artifact {filename!r} not found in task {task_id}")

    def resolve_readable_file(self, supplied_path: str | Path) -> Path:
        raw = str(supplied_path).strip()
        if not raw:
            raise MCPSandboxError("empty file path")
        path_obj = Path(raw).expanduser()
        candidates = (
            [path_obj]
            if path_obj.is_absolute()
            else [self.workspace_root / path_obj, default_repo_root() / path_obj]
        )
        for cand in candidates:
            try:
                resolved = cand.resolve(strict=False)
            except OSError as exc:
                raise MCPSandboxError(f"invalid path {raw!r}: {exc}") from exc
            if any(self._is_within(resolved, root) for root in self.allowed_read_roots):
                if not resolved.is_file():
                    raise MCPSandboxError(f"file does not exist: {raw}")
                if resolved.is_symlink():
                    raise MCPSandboxError(f"symlinks are not permitted in sandbox: {raw}")
                st = resolved.stat()
                if st.st_size > _MAX_INPUT_BYTES:
                    raise MCPSandboxError(f"input file exceeds {_MAX_INPUT_BYTES} byte limit: {raw}")
                if resolved.suffix.casefold() == ".dxf":
                    self._check_dxf_safety(resolved, st)
                return resolved
        raise MCPSandboxError(
            f"path {raw!r} escapes allowed sandbox roots {[str(r) for r in self.allowed_read_roots]}"
        )

    def resolve_readable_dir(self, supplied_dir: str | Path) -> Path:
        raw = str(supplied_dir).strip()
        if not raw:
            raise MCPSandboxError("empty directory path")
        path_obj = Path(raw).expanduser()
        candidates = (
            [path_obj]
            if path_obj.is_absolute()
            else [self.workspace_root / path_obj, default_repo_root() / path_obj]
        )
        for cand in candidates:
            try:
                resolved = cand.resolve(strict=False)
            except OSError as exc:
                raise MCPSandboxError(f"invalid path {raw!r}: {exc}") from exc
            if any(self._is_within(resolved, root) for root in self.allowed_read_roots):
                if not resolved.is_dir():
                    raise MCPSandboxError(f"directory does not exist: {raw}")
                if resolved.is_symlink():
                    raise MCPSandboxError(f"symlinks are not permitted in sandbox: {raw}")
                for dxf_child in resolved.rglob("*.dxf"):
                    self.resolve_readable_file(dxf_child)
                return resolved
        raise MCPSandboxError(
            f"directory {raw!r} escapes allowed sandbox roots {[str(r) for r in self.allowed_read_roots]}"
        )

    def write_task_metadata(self, task_id: str, metadata: dict[str, Any]) -> Path:
        task_dir = self.resolve_task_dir(task_id)
        meta_path = task_dir / "task-meta.json"
        payload = {
            "task_id": task_id,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            **metadata,
        }
        meta_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return meta_path

    def read_task_metadata(self, task_id: str) -> dict[str, Any]:
        task_dir = self.resolve_task_dir(task_id)
        meta_path = task_dir / "task-meta.json"
        if not meta_path.is_file():
            raise MCPSandboxError(f"task metadata missing for {task_id}")
        return json.loads(meta_path.read_text(encoding="utf-8"))

    @contextmanager
    def reuse_dxf_safety_scans(self) -> Iterator[None]:
        """Within this block, skip re-running the DXF bomb pre-scan on a file that already passed it.

        A file is only treated as already scanned while its identity (resolved path, size,
        mtime_ns, inode) is unchanged, so a rewritten file is always rescanned. The memo is a
        ContextVar: it never leaks to other requests/threads and ends with the block.
        """

        if _DXF_SCAN_MEMO.get() is not None:
            yield
            return
        token = _DXF_SCAN_MEMO.set(set())
        try:
            yield
        finally:
            _DXF_SCAN_MEMO.reset(token)

    def _check_dxf_safety(self, resolved: Path, st: os.stat_result) -> None:
        from .security import inspect_dxf_safety_limits

        memo = _DXF_SCAN_MEMO.get()
        key = (str(resolved), st.st_size, st.st_mtime_ns, st.st_ino, self.max_dxf_entities)
        if memo is not None and key in memo:
            return
        inspect_dxf_safety_limits(resolved, max_entities=self.max_dxf_entities)
        if memo is not None:
            memo.add(key)

    @staticmethod
    def _is_within(target: Path, root: Path) -> bool:
        try:
            target.relative_to(root)
            return True
        except ValueError:
            return False

    def _assert_within(self, target: Path, root: Path) -> None:
        if not self._is_within(target, root):
            raise MCPSandboxError(f"path {target} escapes sandbox root {root}")
