"""Subprocess-isolated concurrent async job queue for the Web Auto-Drafting Platform."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, Literal
from urllib.parse import quote, unquote

from .sandbox import MCPSandboxError, MCPWorkspaceSandbox

JobStatus = Literal["queued", "running", "completed", "failed", "cancelled"]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _attach_urls(payload: dict[str, Any]) -> dict[str, Any]:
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


class AsyncCADJobManager:
    """Executes CAD generation/revision jobs in isolated Python worker subprocesses."""

    def __init__(
        self,
        sandbox: MCPWorkspaceSandbox,
        *,
        max_workers: int = 2,
        job_timeout_seconds: float = 180.0,
    ) -> None:
        self.sandbox = sandbox
        self.jobs_root = sandbox.workspace_root / "jobs"
        if not sandbox.read_only:
            self.jobs_root.mkdir(parents=True, exist_ok=True)
        self.max_workers = max(1, int(max_workers))
        self.job_timeout_seconds = float(job_timeout_seconds)
        self._lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="cad-job")
        self._futures: dict[str, Future[None]] = {}
        self._procs: dict[str, subprocess.Popen[str]] = {}
        self._cancelled: set[str] = set()
        self._ephemeral_records: dict[str, dict[str, Any]] = {}
        if not sandbox.read_only and self.jobs_root.is_dir():
            self._fail_orphaned_jobs()

    def _fail_orphaned_jobs(self) -> None:
        """Jobs persisted as queued/running belong to a previous server process and can never finish."""
        if not self.jobs_root.is_dir():
            return
        for f in self.jobs_root.glob("job-*.json"):
            try:
                rec = json.loads(f.read_text(encoding="utf-8"))
                if rec.get("status") not in {"queued", "running"}:
                    continue
                rec["status"] = "failed"
                rec["error"] = "server restarted"
                rec["finished_at"] = _utc_now()
                self._write_record(str(rec.get("job_id") or f.stem), rec)
            except Exception:
                continue

    def check_job_policy(self, tool_name: str, arguments: dict[str, Any] | None = None) -> None:
        """Refuse up front (MCPSandboxError) when the sandbox policy would block ``tool_name``."""

        if self.sandbox.allowed_tools is not None and tool_name not in self.sandbox.allowed_tools:
            raise MCPSandboxError(f"Tool '{tool_name}' is blocked by the active MCP allowlist policy.")
        if self.sandbox.read_only:
            from .registry import READ_ONLY_SAFE_TOOLS

            if tool_name not in READ_ONLY_SAFE_TOOLS:
                raise MCPSandboxError(
                    f"Tool '{tool_name}' is disabled because the MCP server is in READ_ONLY policy mode."
                )
            args = arguments or {}
            if tool_name == "cad_manage_regressions":
                act = str(args.get("action", "list"))
                if act not in {"list", "query"}:
                    raise MCPSandboxError(
                        f"Regression action '{act}' is disabled in READ_ONLY policy mode."
                    )
            elif tool_name == "cad_manage_preferences":
                act = str(args.get("action", "list"))
                if act != "list":
                    raise MCPSandboxError(
                        f"Preference action '{act}' is disabled in READ_ONLY policy mode."
                    )
            elif tool_name == "cad_audit_legacy_drawing" and bool(args.get("auto_clean", False)):
                raise MCPSandboxError("auto_clean is disabled in READ_ONLY policy mode.")
            elif tool_name == "cad_score_drawing" and (
                str(args.get("acceptance_tier", "light")) == "delivery"
                or bool(args.get("run_native_delivery"))
            ):
                raise MCPSandboxError(
                    "delivery acceptance and native CAD execution are disabled in READ_ONLY policy mode."
                )

    def _validate_job_id_token(self, job_id: str) -> str:
        unq = unquote(job_id or "")
        if not job_id or any(ch in job_id or ch in unq for ch in ("/", "\\", "..", "\x00")):
            raise MCPSandboxError(f"invalid job_id: {job_id!r}")
        return job_id

    def _job_file(self, job_id: str) -> Path:
        self._validate_job_id_token(job_id)
        p = (self.jobs_root / f"{job_id}.json").resolve()
        self.sandbox._assert_within(p, self.jobs_root)
        return p

    def _write_record(self, job_id: str, record: dict[str, Any]) -> dict[str, Any]:
        self._validate_job_id_token(job_id)
        if self.sandbox.read_only:
            self._ephemeral_records[job_id] = dict(record)
            return record
        target = self._job_file(job_id)
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)
        return record

    def _read_record(self, job_id: str) -> dict[str, Any]:
        self._validate_job_id_token(job_id)
        if job_id in self._ephemeral_records:
            return dict(self._ephemeral_records[job_id])
        target = self._job_file(job_id)
        if not target.is_file():
            raise MCPSandboxError(f"unknown job_id: {job_id}")
        return json.loads(target.read_text(encoding="utf-8"))

    def submit_job(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        domain: str = "custom",
    ) -> dict[str, Any]:
        self.check_job_policy(tool_name, arguments)
        if not self.sandbox.read_only:
            self.jobs_root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%y%m%d%H%M%S")
        job_id = f"job-{stamp}-{uuid.uuid4().hex[:6]}"
        record: dict[str, Any] = {
            "job_id": job_id,
            "domain": domain,
            "tool_name": tool_name,
            "status": "queued",
            "created_at": _utc_now(),
            "started_at": None,
            "finished_at": None,
            "duration_seconds": None,
            "task_id": None,
            "result": None,
            "error": None,
            "status_url": f"/api/v1/jobs/{job_id}",
        }
        with self._lock:
            self._write_record(job_id, record)
            fut = self._executor.submit(self._run_worker_subprocess, job_id, tool_name, arguments)
            self._futures[job_id] = fut
        return record

    def _run_worker_subprocess(
        self,
        job_id: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> None:
        with self._lock:
            if job_id in self._cancelled:
                return
            rec = self._read_record(job_id)
            rec["status"] = "running"
            rec["started_at"] = _utc_now()
            self._write_record(job_id, rec)

        started = time.monotonic()
        src_root = str(Path(__file__).resolve().parents[2])
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONPATH"] = src_root + os.pathsep + env.get("PYTHONPATH", "")

        worker_payload = json.dumps(
            {
                "workspace_root": str(self.sandbox.workspace_root),
                "allowed_read_roots": [str(r) for r in self.sandbox.allowed_read_roots],
                # Propagate the parent's sandbox policy so async jobs cannot escape it.
                "read_only": bool(self.sandbox.read_only),
                "allowed_tools": (
                    sorted(self.sandbox.allowed_tools) if self.sandbox.allowed_tools is not None else None
                ),
                "max_dxf_entities": int(self.sandbox.max_dxf_entities),
                "tool_discovery_mode": self.sandbox.tool_discovery_mode,
                "tool_name": tool_name,
                "arguments": arguments,
            },
            ensure_ascii=False,
        )

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "cad_skill_core.mcp.task_queue", "--worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
            creationflags=creationflags,
        )
        with self._lock:
            self._procs[job_id] = proc
            if job_id in self._cancelled:
                proc.kill()

        try:
            stdout, stderr = proc.communicate(input=worker_payload, timeout=self.job_timeout_seconds)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            with self._lock:
                self._procs.pop(job_id, None)
                rec = self._read_record(job_id)
                rec["status"] = "failed"
                rec["finished_at"] = _utc_now()
                rec["duration_seconds"] = round(time.monotonic() - started, 3)
                rec["error"] = f"Job timed out after {self.job_timeout_seconds}s"
                self._write_record(job_id, rec)
            return

        with self._lock:
            self._procs.pop(job_id, None)
            if job_id in self._cancelled:
                rec = self._read_record(job_id)
                rec["status"] = "cancelled"
                rec["finished_at"] = _utc_now()
                rec["duration_seconds"] = round(time.monotonic() - started, 3)
                self._write_record(job_id, rec)
                return

            rec = self._read_record(job_id)
            rec["finished_at"] = _utc_now()
            rec["duration_seconds"] = round(time.monotonic() - started, 3)

            if proc.returncode != 0:
                rec["status"] = "failed"
                rec["error"] = (stderr or stdout or f"Worker exited {proc.returncode}").strip()[:1000]
                self._write_record(job_id, rec)
                return

            try:
                tool_res = json.loads(stdout.strip().splitlines()[-1])
            except Exception as exc:
                rec["status"] = "failed"
                rec["error"] = f"Malformed worker response: {exc}"
                self._write_record(job_id, rec)
                return

            structured = _attach_urls(tool_res.get("structuredContent") or {})
            rec["result"] = structured
            rec["task_id"] = structured.get("task_id")
            if tool_res.get("isError"):
                rec["status"] = "failed"
                rec["error"] = structured.get("error") or f"Tool {tool_name} reported failure"
            else:
                rec["status"] = "completed"
            self._write_record(job_id, rec)

    def get_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            return self._read_record(job_id)

    def list_jobs(self, *, limit: int = 50) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 200))
        items: list[dict[str, Any]] = []
        with self._lock:
            ephemeral_vals = [dict(v) for v in reversed(list(self._ephemeral_records.values()))]
        items.extend(ephemeral_vals[:capped])
        if self.jobs_root.is_dir() and len(items) < capped:
            files = sorted(self.jobs_root.glob("job-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            for f in files[: capped - len(items)]:
                try:
                    items.append(json.loads(f.read_text(encoding="utf-8")))
                except Exception:
                    continue
        return items

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        self._validate_job_id_token(job_id)
        if self.sandbox.read_only:
            raise MCPSandboxError(
                "Job cancellation is disabled because the MCP server is in READ_ONLY policy mode."
            )
        with self._lock:
            rec = self._read_record(job_id)
            if rec["status"] in {"completed", "failed", "cancelled"}:
                return rec
            self._cancelled.add(job_id)
            fut = self._futures.get(job_id)
            if fut is not None:
                fut.cancel()
            proc = self._procs.get(job_id)
            if proc is not None:
                try:
                    proc.kill()
                except OSError:
                    pass
            rec["status"] = "cancelled"
            rec["finished_at"] = _utc_now()
            return self._write_record(job_id, rec)

    def purge_finished_jobs(self, max_age_seconds: float, *, now: float | None = None) -> int:
        """Delete finished (completed/failed/cancelled) job records older than ``max_age_seconds``.

        Age is the record file's own mtime (``lstat``). Symlinked records are never followed:
        only the link itself is removed. Active jobs are never touched. Returns the count removed.
        """

        cutoff = (time.time() if now is None else now) - float(max_age_seconds)
        removed = 0
        for f in self.jobs_root.glob("job-*.json"):
            try:
                st = f.lstat()
                if st.st_mtime >= cutoff:
                    continue
                job_id = f.stem
                with self._lock:
                    if job_id in self._futures and not self._futures[job_id].done():
                        continue
                    if not f.is_symlink():
                        rec = json.loads(f.read_text(encoding="utf-8"))
                        if rec.get("status") not in {"completed", "failed", "cancelled"}:
                            continue
                    f.unlink()
                    self._futures.pop(job_id, None)
                    self._cancelled.discard(job_id)
                removed += 1
            except Exception:
                continue
        return removed

    def shutdown(self, *, wait: bool = False) -> None:
        with self._lock:
            procs = list(self._procs.values())
            self._procs.clear()
        for proc in procs:
            try:
                proc.kill()
            except OSError:
                pass
        self._executor.shutdown(wait=wait, cancel_futures=True)


def _worker_main() -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    from .registry import call_mcp_tool

    raw = sys.stdin.buffer.read().decode("utf-8") if hasattr(sys.stdin, "buffer") else sys.stdin.read()
    req = json.loads(raw)
    allowed_tools = req.get("allowed_tools")
    sb = MCPWorkspaceSandbox(
        Path(req["workspace_root"]),
        allowed_read_roots=[Path(p) for p in req.get("allowed_read_roots", [])],
        max_dxf_entities=int(req.get("max_dxf_entities") or 100_000),
        read_only=bool(req.get("read_only", False)),
        allowed_tools=list(allowed_tools) if allowed_tools is not None else None,
        tool_discovery_mode=req.get("tool_discovery_mode"),
    )
    res = call_mcp_tool(sb, req["tool_name"], req.get("arguments") or {})
    # Omit base64 image blobs in IPC output; artifacts are already persisted in task_dir
    out = {
        "isError": bool(res.get("isError")),
        "structuredContent": res.get("structuredContent") or {},
    }
    payload_bytes = (json.dumps(out, ensure_ascii=False) + "\n").encode("utf-8")
    if hasattr(sys.stdout, "buffer"):
        sys.stdout.buffer.write(payload_bytes)
        sys.stdout.buffer.flush()
    else:
        sys.stdout.write(payload_bytes.decode("utf-8"))
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    if "--worker" in sys.argv:
        raise SystemExit(_worker_main())
