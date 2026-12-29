"""Controlled workspace sandboxing, path boundary checks, and render locking for MCP."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import uuid
from typing import Any

from cad_skill_core.path_guard import (
    MCPSandboxError,
    resolve_safe_child_path,
    validate_safe_single_name,
)
from cad_skill_core.rendering.preview import _FONT_RENDER_LOCK
from cad_skill_core.web_assets import (
    PACKAGE_WEB_ASSETS_ROOT,
    _candidate_repo_root,
    resolve_knowledge_dir,
)

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{2,80}$")
_SAFE_FILENAME_RE = re.compile(r"^[\w\u4e00-\u9fff][\w\u4e00-\u9fff. ()_-]{0,120}$")
_MAX_INPUT_BYTES = 32 * 1024 * 1024  # 32 MiB guard against oversized uploads


def approved_delivery(report: dict[str, Any]) -> bool:
    """Only a complete delivery-tier report can authorize publication."""
    if not isinstance(report, dict) or report.get("tier") != "delivery":
        return False
    if report.get("delivery_allowed") is not True or report.get("status") != "passed":
        return False
    workflow = report.get("workflow")
    if not isinstance(workflow, dict) or workflow.get("status") != "passed" or workflow.get("delivery_allowed") is not True:
        return False
    checks = report.get("checks")
    if not isinstance(checks, list) or not checks:
        return False
    if any(not isinstance(c, dict) or c.get("status") == "failed" or (
        c.get("required_for_tier") and c.get("status") != "passed"
    ) for c in checks):
        return False
    indexed = report.get("checks_by_id")
    formal = indexed.get("formal_dwg_pdf_delivery") if isinstance(indexed, dict) else None
    decision = workflow.get("acceptance")
    target = report.get("target_dxf")
    return (isinstance(formal, dict) and formal.get("status") == "passed" and formal in checks
            and isinstance(target, dict) and isinstance(decision, dict)
            and decision.get("delivery_allowed") is True and decision.get("tier") == "delivery"
            and decision.get("status") == "passed" and decision.get("target_sha256") == target.get("sha256"))

# Per-context memo of DXF files that already passed the bomb pre-scan, keyed by file identity
# (path, size, mtime_ns, inode, entity limit). Only active inside ``reuse_dxf_safety_scans()``.
_DXF_SCAN_MEMO: ContextVar[set[tuple[Any, ...]] | None] = ContextVar("cad_dxf_scan_memo", default=None)

# Only the inventory reader retains the inspected bytes until parsing.
# Never pass a file buffer or a scan exemption to another tool or workspace.
_InventorySource = dict[Path, tuple[str, bytes]]
_INVENTORY_INPUT: ContextVar[tuple[object, _InventorySource] | None] = ContextVar(
    "cad_inventory_input", default=None
)


class MCPResourceNotFoundError(LookupError):
    """Raised when an MCP resource URI refers to a non-existent task, artifact, or resource."""


def default_repo_root() -> Path:
    repo = _candidate_repo_root()
    if repo is not None:
        return repo
    return Path.cwd().resolve()


def default_runtime_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _is_symlink_or_reparse(path: Path) -> bool:
    """Return True if ``path`` itself (without following links) is a symlink or Windows reparse point."""
    try:
        st = path.lstat()
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(stat.S_ISLNK(st.st_mode) or (attrs & 0x400))


def _is_writable_workspace_candidate(path: Path, *, read_only: bool = False) -> bool:
    anc = path
    while not anc.exists() and anc != anc.parent:
        anc = anc.parent
    if not os.access(anc, os.W_OK):
        return False
    if not read_only:
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False
    return True


def _resolve_default_workspace_root(*, read_only: bool = False) -> Path:
    repo = _candidate_repo_root()
    if repo is not None:
        return repo / "output" / "mcp_workspace"
    cwd_ws = Path.cwd() / "output" / "mcp_workspace"
    if _is_writable_workspace_candidate(cwd_ws, read_only=read_only):
        return cwd_ws
    return Path.home() / ".cad-operations" / "mcp_workspace"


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
        self.explicit_allowed_tools: frozenset[str] | None = (
            frozenset(raw_allowed) if raw_allowed is not None else None
        )

        env_dom = os.environ.get("CAD_MCP_DOMAINS", "").strip()
        raw_domains = (
            [str(d).strip().lower() for d in domains if str(d).strip()]
            if domains is not None
            else ([d.strip().lower() for d in env_dom.split(",") if d.strip()] if env_dom else None)
        )
        self.domains: frozenset[str] | None = frozenset(raw_domains) if raw_domains else None
        self.domain_allowed_tools: frozenset[str] | None = None
        if self.domains is not None:
            from .registry import DOMAIN_TOOL_GROUPS, resolve_domain_allowed_tools

            unknown_domains = sorted(d for d in self.domains if d not in DOMAIN_TOOL_GROUPS)
            if unknown_domains:
                raise MCPSandboxError(
                    f"Unsupported MCP domain(s): {', '.join(unknown_domains)}; "
                    f"supported: {', '.join(sorted(DOMAIN_TOOL_GROUPS))}"
                )
            self.domain_allowed_tools = resolve_domain_allowed_tools(self.domains)

        if self.explicit_allowed_tools is not None and self.domain_allowed_tools is not None:
            self.allowed_tools: frozenset[str] | None = (
                self.explicit_allowed_tools & self.domain_allowed_tools
            )
        elif self.explicit_allowed_tools is not None:
            self.allowed_tools = self.explicit_allowed_tools
        elif self.domain_allowed_tools is not None:
            self.allowed_tools = self.domain_allowed_tools
        else:
            self.allowed_tools = None

        raw_mode = (tool_discovery_mode or os.environ.get("CAD_MCP_TOOL_MODE") or "full").strip().lower()
        self.tool_discovery_mode: str = "compact" if raw_mode == "compact" else "full"

        env_ws = os.environ.get("CAD_MCP_WORKSPACE")
        raw_root = (
            Path(workspace_root)
            if workspace_root is not None
            else (Path(env_ws) if env_ws else _resolve_default_workspace_root(read_only=self.read_only))
        )
        self.workspace_root = raw_root.expanduser().resolve()
        self.tasks_root = self.workspace_root / "tasks"
        self.uploads_root = self.workspace_root / "uploads"
        self.checkpoint_dir = self.workspace_root / ".cad-checkpoints"
        self.memory_dir = self.workspace_root / ".cad-memory"
        self.live_sessions_root = self.workspace_root / "live_sessions"
        if not self.read_only:
            self.tasks_root.mkdir(parents=True, exist_ok=True)
            self.uploads_root.mkdir(parents=True, exist_ok=True)

        repo_root = _candidate_repo_root()
        runtime_root = default_runtime_root()
        know_dir = resolve_knowledge_dir()
        bundled_examples = PACKAGE_WEB_ASSETS_ROOT / "docs_bundle" / "examples"
        default_reads: list[Path] = [self.workspace_root]
        if repo_root is not None:
            default_reads.extend(
                [
                    repo_root / "examples",
                    runtime_root / "examples",
                    know_dir,
                    bundled_examples,
                ]
            )
        else:
            default_reads.extend(
                [
                    bundled_examples,
                    know_dir,
                ]
            )
        extras = [Path(p).expanduser().resolve() for p in (allowed_read_roots or ())]
        self.allowed_read_roots: tuple[Path, ...] = tuple(
            dict.fromkeys(p.resolve() for p in (*default_reads, *extras) if p.exists() or p == self.workspace_root)
        )
        self.render_lock = _FONT_RENDER_LOCK

    def enforce_http_policy(self, mapped_tool: str | None = None, *, mutating: bool = False) -> None:
        """Enforce ``domains``, ``allowed_tools``, and ``read_only`` policies on direct HTTP endpoints."""
        if (
            mapped_tool is not None
            and self.domain_allowed_tools is not None
            and mapped_tool not in self.domain_allowed_tools
        ):
            dom_list = ", ".join(sorted(self.domains or ()))
            raise MCPSandboxError(
                f"Tool '{mapped_tool}' is blocked by the active MCP domain isolation policy (allowed domains: {dom_list})."
            )
        if (
            mapped_tool is not None
            and self.explicit_allowed_tools is not None
            and mapped_tool not in self.explicit_allowed_tools
        ):
            raise MCPSandboxError(f"Tool '{mapped_tool}' is blocked by the active MCP allowlist policy.")
        if mapped_tool is not None and self.allowed_tools is not None and mapped_tool not in self.allowed_tools:
            raise MCPSandboxError(f"Tool '{mapped_tool}' is blocked by the active MCP allowlist policy.")
        if self.read_only:
            if mutating:
                raise MCPSandboxError("Operation is disabled because the MCP server is in READ_ONLY policy mode.")
            if mapped_tool is not None:
                from .registry import READ_ONLY_SAFE_TOOLS

                if mapped_tool not in READ_ONLY_SAFE_TOOLS:
                    raise MCPSandboxError(
                        f"Tool '{mapped_tool}' is disabled because the MCP server is in READ_ONLY policy mode."
                    )

    def _walk_and_check_under_roots(
        self,
        cand: Path,
        roots: Sequence[Path],
        raw_label: str,
    ) -> tuple[Path, Path] | None:
        """Match ``cand`` against ``roots`` and verify zero symlinks/reparse points BEFORE ``.resolve()``."""
        parts = cand.parts
        if not parts:
            return None
        root_set = tuple(roots)
        # A direct child of a named root can start the walk at its parent.
        # The leaf still undergoes the reparse check and final containment test.
        direct_child = cand.parent in root_set and cand not in root_set and cand.name != ".."
        for idx in range(len(parts) - int(direct_child), 0, -1):
            prefix = Path(*parts[:idx])
            matched_root: Path | None = None
            if prefix in root_set:
                matched_root = prefix
            elif prefix.exists():
                try:
                    resolved_prefix = prefix.resolve(strict=False)
                except OSError:
                    resolved_prefix = None
                if resolved_prefix is not None and resolved_prefix in root_set:
                    if _is_symlink_or_reparse(prefix):
                        raise MCPSandboxError(f"symlinks are not permitted in sandbox: {raw_label}")
                    matched_root = resolved_prefix

            if matched_root is None:
                continue

            cur = matched_root
            if _is_symlink_or_reparse(cur):
                raise MCPSandboxError(f"symlinks are not permitted in sandbox: {raw_label}")
            escaped = False
            for seg in parts[idx:]:
                if seg in {"", "."}:
                    continue
                if seg == "..":
                    cur = cur.parent
                    if not self._is_within(cur, matched_root):
                        escaped = True
                        break
                    continue
                cur = cur / seg
                if _is_symlink_or_reparse(cur):
                    raise MCPSandboxError(f"symlinks are not permitted in sandbox: {raw_label}")
            if escaped:
                continue
            try:
                resolved = cur.resolve(strict=False)
            except OSError as exc:
                raise MCPSandboxError(f"invalid path {raw_label!r}: {exc}") from exc
            if self._is_within(resolved, matched_root):
                return resolved, matched_root
        return None

    def allocate_task_dir(self, prefix: str = "task") -> tuple[str, Path]:
        if self.read_only:
            raise MCPSandboxError(
                f"MCP server is running in READ_ONLY policy mode; mutating task allocation '{prefix}' is disabled."
            )
        clean_prefix = re.sub(r"[^A-Za-z0-9_-]", "", prefix)[:8] or "t"
        stamp = datetime.now(timezone.utc).strftime("%y%m%d%H%M%S")
        task_id = f"{clean_prefix}-{stamp}-{uuid.uuid4().hex[:6]}"
        self.tasks_root.mkdir(parents=True, exist_ok=True)
        raw_task_dir = self.tasks_root / task_id
        if _is_symlink_or_reparse(self.tasks_root) or _is_symlink_or_reparse(raw_task_dir):
            raise MCPSandboxError("symlinks are not permitted in sandbox task directory")
        task_dir = raw_task_dir.resolve()
        self._assert_within(task_dir, self.tasks_root)
        task_dir.mkdir(parents=True, exist_ok=False)
        return task_id, task_dir

    def resolve_task_dir(self, task_id: str) -> Path:
        if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
            raise MCPSandboxError(f"invalid task_id format: {task_id!r}")
        raw_cand = self.tasks_root / task_id
        if _is_symlink_or_reparse(self.tasks_root) or _is_symlink_or_reparse(raw_cand):
            raise MCPSandboxError(f"symlinks are not permitted in sandbox: {task_id}")
        candidate = raw_cand.resolve()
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
            matched = self._walk_and_check_under_roots(sub, (task_dir,), filename)
            if matched is None:
                raise MCPSandboxError(f"artifact {filename!r} escapes task directory")
            resolved, _ = matched
            self._assert_within(resolved, task_dir)
            if resolved.is_file():
                st = resolved.stat()
                if st.st_size > _MAX_INPUT_BYTES:
                    raise MCPSandboxError(f"artifact exceeds {_MAX_INPUT_BYTES} byte limit: {filename}")
                if resolved.suffix.casefold() == ".dxf":
                    self._check_dxf_safety(resolved, st)
                elif resolved.suffix.casefold() in {".dwg", ".pdf"}:
                    self.check_published_product(task_id, resolved)
                return resolved
        raise MCPSandboxError(f"artifact {filename!r} not found in task {task_id}")

    def check_published_product(self, task_id: str, product: Path, *, digest: str | None = None) -> str:
        """Use the current task's evidence, never a guessed download name or a previous revision."""
        from cad_skill_core.revision.common import sha256_file

        controlled = task_id.casefold().startswith(("accept-", "mech2d-", "dwgexp-"))
        metadata = self.resolve_task_dir(task_id) / "task-meta.json"
        if not controlled and not metadata.is_file():
            return "working_copy"
        try:
            meta = self.read_task_metadata(task_id)
            report = meta.get("unified_acceptance") or meta
            row = next((item for item in meta.get("artifacts", ()) if item.get("name") == product.name), {})
            published = row.get("artifact_role") == "delivery"
            if not controlled and not published and meta.get("domain") not in {"acceptance", "mechanical_2d", "dwg_export"}:
                # Preserve independent disciplinary deliverables. A stale formal
                # drawing from a previous review is not part of their manifest.
                if not row and meta.get("unified_acceptance"):
                    raise ValueError("unlisted drawing")
                return "working_copy"
            if meta.get("task_id") != task_id or not row or Path(row["path"]) != product:
                raise ValueError("unlisted drawing")
            checksum = digest or sha256_file(product)
            if row["sha256"] != checksum:
                raise ValueError("stale drawing")
            if task_id.startswith("dwgexp-") and meta.get("domain") == "dwg_export":
                if (product.suffix.lower() == ".dwg" and meta.get("artifact_role") == "working_copy"
                        and meta.get("delivery_allowed") is False and meta.get("roundtrip_verified") is True):
                    return "working_copy"
                raise ValueError("unverified conversion")
            if not published or not approved_delivery(report):
                raise ValueError("no delivery approval")
            # A task can be rechecked in place. The latest persisted decision
            # must still agree with the task metadata and its own bound bytes.
            from cad_skill_core.inspection.workflow_records import read_object
            record = next((item for item in meta["artifacts"]
                           if item.get("name") in {"acceptance-report.json", "unified-acceptance.json"}), None)
            if not record:
                raise ValueError("missing delivery report")
            record_path = product.parent / record["name"]
            if (Path(record["path"]) != record_path or self.resolve_readable_file(record_path) != record_path
                    or sha256_file(record_path) != record["sha256"]):
                raise ValueError("stale delivery report")
            persisted = read_object(record_path)
            if not approved_delivery(persisted) or any(
                persisted.get(k) != report.get(k) for k in (
                    "schema", "target_dxf", "workflow", "checks", "checks_by_id", "bound_artifacts"
                )
            ):
                raise ValueError("conflicting delivery decision")
            evidence = persisted["checks_by_id"]["formal_dwg_pdf_delivery"]["evidence"]
            role = "delivered_dwg" if product.suffix.lower() == ".dwg" else "delivered_pdf"
            bound = evidence["bound_files"][role]
            if Path(bound["path"]) != product or bound["sha256"] != checksum:
                raise ValueError("unexpected delivered file")
            # Recheck the approved drawing and workflow inputs even if someone
            # edits them in place without updating the task record.
            self._verify_published_report(persisted, product.parent)
            return "delivery"
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, MCPSandboxError) as exc:
            raise MCPSandboxError("blocked by the active delivery policy: unapproved or outdated drawing") from exc

    def _verify_published_report(self, report: dict[str, Any], directory: Path) -> None:
        """Recheck the approved bytes and discover new input conflicts before each release."""
        from cad_skill_core.cad_drivers.delivery_evidence import verify_delivery_evidence_freshness
        from cad_skill_core.inspection.unified_acceptance import (
            UNIFIED_ACCEPTANCE_SCHEMA, _same_json_evidence, _verify_workflow,
        )
        from cad_skill_core.inspection.workflow_records import read_object, spec_candidates
        from cad_skill_core.revision.common import sha256_file

        if report.get("schema") != UNIFIED_ACCEPTANCE_SCHEMA:
            raise ValueError("unsupported approval")
        # With no resolved inputs the verifier authenticates the report and
        # decision without following embedded paths. Re-run after binding.
        mismatches: list[str] = []
        _verify_workflow(report, {}, mismatches)
        if mismatches:
            raise ValueError("unverified acceptance decision")
        checked: dict[Path, str] = {}

        def contained(path: Path) -> bool:
            return path.is_absolute() and ".." not in path.parts and any(
                path.is_relative_to(root) for root in self.allowed_read_roots
            )

        def verify_file(binding: dict[str, Any]) -> Path:
            path = Path(binding["path"])
            if path not in checked:
                # Reject out-of-workspace claims before probing a filesystem.
                if not contained(path) or self.resolve_readable_file(path) != path:
                    raise ValueError("unexpected evidence location")
                checked[path] = sha256_file(path)
            if checked[path] != binding["sha256"]:
                raise ValueError("superseded source")
            return path

        source = verify_file(report["target_dxf"])
        if source.suffix.lower() != ".dxf":
            raise ValueError("unexpected source")
        verified = {role: verify_file(item) for role, item in report["bound_artifacts"].items()}
        if verified["target_dxf"] != source or verified["delivery_evidence"].parent != directory:
            raise ValueError("unrelated delivery evidence")
        for item in report["workflow"]["bindings"].values():
            verify_file(item)
        proof = read_object(verified["delivery_evidence"])
        formal = report["checks_by_id"]["formal_dwg_pdf_delivery"]["evidence"]
        if (proof.get("delivery_allowed") is not True or proof.get("artifact_role") != "formal_delivery"
                or proof.get("origin") != report["workflow"]["origin"]
                or not _same_json_evidence(proof, {k: v for k, v in formal.items() if k != "evidence_path"})):
            raise ValueError("inconsistent delivery evidence")
        files = {role: verify_file(item) for role, item in proof["bound_files"].items()}
        if files["source_dxf"] != source or any(
            files[role].parent != directory for role in ("delivered_dwg", "delivered_pdf")
        ):
            raise ValueError("unrelated product")
        fresh = verify_delivery_evidence_freshness(
            proof, expected_dxf_sha256=checked[source], allowed_roots=[directory, source.parent],
            require_local_receipt=True,
        )
        if fresh.get("fresh") is not True or fresh.get("status") != "passed":
            raise ValueError("unverified delivery")
        # A previously absent companion may now conflict with the approved
        # specification. Only discover siblings inside the current sandbox.
        for candidate in spec_candidates(source):
            if (not contained(candidate)
                    or self._walk_and_check_under_roots(candidate, self.allowed_read_roots, candidate.name) is None):
                raise ValueError("untrusted specification location")
        _verify_workflow(report, verified, mismatches)
        if mismatches:
            raise ValueError("superseded workflow")

    def resolve_writable_workspace_file(self, supplied_path: str | Path) -> Path:
        """Validate a writable target file strictly inside ``self.workspace_root`` (non-read_only, no symlinks)."""
        if self.read_only:
            raise MCPSandboxError("MCP server is running in READ_ONLY policy mode; writing workspace files is disabled.")
        raw = str(supplied_path).strip()
        if not raw:
            raise MCPSandboxError("empty file path")
        path_obj = Path(raw).expanduser()
        cand = path_obj if path_obj.is_absolute() else (self.workspace_root / path_obj)
        matched = self._walk_and_check_under_roots(cand, (self.workspace_root,), raw)
        if matched is None:
            raise MCPSandboxError(f"path {raw!r} escapes writable workspace boundary")
        resolved, _ = matched
        if resolved == self.workspace_root or not self._is_within(resolved, self.workspace_root):
            raise MCPSandboxError(f"path {raw!r} escapes writable workspace boundary")
        if resolved.exists() and resolved.is_dir():
            raise MCPSandboxError(f"writable target cannot be a directory: {raw!r}")
        return resolved

    def resolve_live_draw_dxf_target(
        self,
        supplied_path: str | Path,
        *,
        task_out_dir: Path,
        source_dxf_path: Path | None = None,
    ) -> Path:
        """Validate ``watched_dxf`` / ``live_dxf_path`` strictly via ``lstat()`` walk and isolated live-draw roots."""
        if self.read_only:
            raise MCPSandboxError("live drawing writes CAD content and is disabled in READ_ONLY mode")
        raw = str(supplied_path).strip()
        if not raw:
            raise MCPSandboxError("empty live_dxf_path")
        path_obj = Path(raw).expanduser()
        if path_obj.is_absolute():
            cand = path_obj
        else:
            first_part = path_obj.parts[0] if path_obj.parts else ""
            if first_part in {
                ".cad-checkpoints",
                ".cad-memory",
                "uploads",
                "tasks",
                "jobs",
                "live_sessions",
                "..",
            }:
                cand = self.workspace_root / path_obj
            else:
                cand = task_out_dir / path_obj

        # Step 1: Segment-by-segment lstat() symlink/reparse check BEFORE .resolve()
        resolved = self.resolve_writable_workspace_file(cand)
        if resolved.suffix.lower() != ".dxf":
            raise ValueError("live_dxf_path must end with .dxf")

        # Step 2: Reject overwriting the source DXF (including hardlink aliases)
        if source_dxf_path is not None and resolved.exists():
            try:
                same_as_source = os.path.samefile(source_dxf_path, resolved)
            except OSError:
                same_as_source = False
            if same_as_source:
                raise MCPSandboxError(
                    "Security violation: live_dxf_path must point to a different file than source dxf_path"
                )

        # Step 3: Enforce strict isolation to current livedraw task out_dir or workspace_root / "live_sessions"
        allowed_task_out = task_out_dir.resolve()
        allowed_live_sessions = self.live_sessions_root.resolve()
        jobs_dir = (self.workspace_root / "jobs").resolve()

        if self._is_within(resolved, self.checkpoint_dir):
            raise MCPSandboxError(
                "Security violation: watched_dxf cannot write into immutable checkpoint store (.cad-checkpoints)"
            )
        if self._is_within(resolved, self.memory_dir):
            raise MCPSandboxError(
                "Security violation: watched_dxf cannot write into preference/regression memory store (.cad-memory)"
            )
        if self._is_within(resolved, self.uploads_root):
            raise MCPSandboxError(
                "Security violation: watched_dxf cannot overwrite user uploads directory (uploads)"
            )
        if self._is_within(resolved, jobs_dir):
            raise MCPSandboxError(
                "Security violation: watched_dxf cannot write into async jobs directory (jobs)"
            )
        if self._is_within(resolved, self.tasks_root) and (
            resolved == allowed_task_out or not self._is_within(resolved, allowed_task_out)
        ):
            raise MCPSandboxError(
                "Security violation: watched_dxf cannot overwrite another task's directory under tasks/<other_id>"
            )
        in_task_out = resolved != allowed_task_out and self._is_within(resolved, allowed_task_out)
        in_live_sessions = resolved != allowed_live_sessions and self._is_within(resolved, allowed_live_sessions)
        if not (in_task_out or in_live_sessions):
            raise MCPSandboxError(
                "Security violation: watched_dxf target must reside inside the current livedraw task output directory or workspace_root/live_sessions"
            )
        if resolved.exists():
            try:
                if resolved.lstat().st_nlink > 1:
                    raise MCPSandboxError(
                        "Security violation: watched_dxf refuses to overwrite hard-linked target file"
                    )
            except OSError as exc:
                raise MCPSandboxError(f"cannot inspect watched_dxf target {raw!r}: {exc}") from exc
            raise MCPSandboxError("Choose a new watched DXF path; this file already exists")
        resolved.parent.mkdir(parents=True, exist_ok=True)
        return resolved

    def _candidate_paths(self, path_obj: Path) -> Iterator[Path]:
        if path_obj.is_absolute():
            yield path_obj
            return
        yield self.workspace_root / path_obj
        repo_root = _candidate_repo_root()
        if repo_root is not None:
            yield repo_root / path_obj

    def _resolve_file_stat(self, supplied_path: str | Path) -> tuple[Path, os.stat_result]:
        """Check roots, links, type and size. DXF callers must also scan the content."""
        raw = str(supplied_path).strip()
        if not raw:
            raise MCPSandboxError("empty file path")
        path_obj = Path(raw).expanduser()
        candidates = self._candidate_paths(path_obj)
        saw_in_bounds = False
        for cand in candidates:
            matched = self._walk_and_check_under_roots(cand, self.allowed_read_roots, raw)
            if matched is None:
                continue
            saw_in_bounds = True
            resolved, _ = matched
            try:
                st = resolved.stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if st.st_size > _MAX_INPUT_BYTES:
                raise MCPSandboxError(f"input file exceeds {_MAX_INPUT_BYTES} byte limit: {raw}")
            return resolved, st
        if saw_in_bounds:
            raise MCPSandboxError(f"file does not exist: {raw}")
        raise MCPSandboxError(f"path {raw!r} escapes allowed sandbox roots")

    def resolve_readable_file(self, supplied_path: str | Path) -> Path:
        resolved, st = self._resolve_file_stat(supplied_path)
        if resolved.suffix.casefold() == ".dxf":
            self._check_dxf_safety(resolved, st)
        return resolved

    def resolve_readable_dir(self, supplied_dir: str | Path) -> Path:
        raw = str(supplied_dir).strip()
        if not raw:
            raise MCPSandboxError("empty directory path")
        path_obj = Path(raw).expanduser()
        candidates = self._candidate_paths(path_obj)
        saw_in_bounds = False
        for cand in candidates:
            matched = self._walk_and_check_under_roots(cand, self.allowed_read_roots, raw)
            if matched is None:
                continue
            saw_in_bounds = True
            resolved, _ = matched
            if not resolved.is_dir():
                continue
            for walk_root, dirnames, filenames in os.walk(resolved, followlinks=False):
                walk_path = Path(walk_root)
                for dname in dirnames:
                    dpath = walk_path / dname
                    if _is_symlink_or_reparse(dpath):
                        raise MCPSandboxError(f"symlinks are not permitted in sandbox: {dname}")
                for fname in filenames:
                    fpath = walk_path / fname
                    if _is_symlink_or_reparse(fpath):
                        raise MCPSandboxError(f"symlinks are not permitted in sandbox: {fname}")
                    if fpath.suffix.casefold() == ".dxf":
                        self.resolve_readable_file(fpath)
            return resolved
        if saw_in_bounds:
            raise MCPSandboxError(f"directory does not exist: {raw}")
        raise MCPSandboxError(f"directory {raw!r} escapes allowed sandbox roots")

    def write_task_metadata(self, task_id: str, metadata: dict[str, Any]) -> Path:
        if self.read_only:
            raise MCPSandboxError("MCP server is running in READ_ONLY policy mode; writing task metadata is disabled.")
        task_dir = self.resolve_task_dir(task_id)
        meta_path = task_dir / "task-meta.json"
        if _is_symlink_or_reparse(meta_path):
            raise MCPSandboxError("symlinks are not permitted in sandbox metadata")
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
        if _is_symlink_or_reparse(meta_path):
            raise MCPSandboxError("symlinks are not permitted in sandbox metadata")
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

    @contextmanager
    def capture_inventory_input(self, *, paged: bool) -> Iterator[_InventorySource]:
        """Bind a single authorized inventory to the bytes checked at resolution."""
        captured: _InventorySource = {}
        # An upload's existing scoped audit shares its own read-only parse.
        # Only independent calls and paged requests need a private buffer.
        enabled = paged or _DXF_SCAN_MEMO.get() is None
        token = _INVENTORY_INPUT.set((self, captured) if enabled else None)
        try:
            yield captured
        finally:
            _INVENTORY_INPUT.reset(token)

    def _check_dxf_safety(self, resolved: Path, st: os.stat_result) -> None:
        from .security import inspect_dxf_safety_limits

        memo = _DXF_SCAN_MEMO.get()
        limit = self.max_dxf_entities
        key = (str(resolved), st.st_size, st.st_mtime_ns, st.st_ino, limit)
        scope = _INVENTORY_INPUT.get()
        if scope is not None and scope[0] is self:
            from cad_skill_core.dxf_safety import inspect_dxf_bytes

            with resolved.open("rb") as stream:
                data = stream.read(st.st_size + 1)
            if len(data) != st.st_size:
                raise MCPSandboxError(f"DXF changed during inventory query: {resolved.name}")
            digest = sha256(data).hexdigest()
            # A content match is valid only for the same file and limits.
            # The ordinary metadata-only request memo cannot establish this.
            proof = (*key, digest)
            if getattr(self, "_inventory_scan_proof", None) != proof:
                inspect_dxf_bytes(resolved, data, max_entities=limit)
                self._inventory_scan_proof = proof
            scope[1][resolved] = (digest, data)
            return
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
            raise MCPSandboxError("path escapes allowed sandbox root")
