"""Private, per-profile export receipts. They can restrict a review, never approve one.

Record hashes and operation names only. The readable task audit contains the
detailed engineering evidence. No drawing paths, drawing text, model geometry
or environment variables are kept in the profile index.
"""
from __future__ import annotations

from contextvars import ContextVar
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import warnings

from .. import __version__
from ..revision.common import sha256_file
from .workflow_records import _local_key, read_object, regular

IN_TASK = ContextVar("cad_audit_in_task", default=False)
_DOMAIN = b"cad-drawing-restriction/v1\0"


def _directory(*parts: str, create: bool) -> Path:
    root = Path.home().resolve(strict=True)
    for part in (".cad-operations", "evidence", *parts):
        root = root / part
        if create:
            root.mkdir(mode=0o700, exist_ok=True)
        info = root.lstat()
        if (not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                or root.resolve(strict=True) != root):
            raise ValueError("Unsafe export receipt directory")
        if part == "evidence" and os.name == "posix" and (
                info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError("Private evidence directory required")
    return root


def _write(folder: Path, prefix: str, data: dict) -> Path:
    path = folder / f"{prefix}-{secrets.token_hex(12)}.json"
    payload = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False).encode("utf8")
    with os.fdopen(os.open(path, os.O_EXCL | os.O_WRONLY | os.O_CREAT |
                            getattr(os, "O_BINARY", 0), 0o600), "wb") as stream:
        stream.write(payload)
    return path


def record_export(path: Path, *, operation: str, origin: str, **facts) -> None:
    """Diagnostics for library exports and working copies outside run_task."""
    if IN_TASK.get():
        return
    try:
        if not regular(path.absolute()):
            raise ValueError("Export is not a regular file")
        utc = datetime.now(timezone.utc)
        digest = sha256_file(path)
        folder = _directory("exports", utc.strftime("%Y-%m"), create=True)
        _write(folder, digest, {
            "schema": "cad-export-audit/v1", "timestamp_utc": utc.isoformat(),
            "runtime": __version__, "operation": operation, "origin": origin,
            "artifact_sha256": digest, "bytes": path.stat().st_size,
            "artifact_role": "working_copy", "delivery_allowed": False, **facts,
        })
    except (ValueError, RuntimeError, TypeError, OSError) as exc:
        # A working file is never elevated just because its diagnostics could
        # not be saved, e.g. on a read-only service account.
        warnings.warn(f"本地工作副本审计未写入 ({type(exc).__name__})", RuntimeWarning, stacklevel=2)


def _mac(key, row):
    data = json.dumps(row, sort_keys=True, allow_nan=False, separators=(",", ":")).encode("utf8")
    return hmac.digest(key, _DOMAIN + data, hashlib.sha256).hex()


def bind_run(audit: dict) -> None:
    """Keep the original decision when a controlled drawing is re-uploaded alone."""
    flow = audit["workflow"]
    key = _local_key(False)
    if not key:
        raise ValueError("Cannot bind local drawing receipt")
    for item in audit["artifacts"]:
        if item.get("type") != "dxf":
            continue
        digest = item["sha256"]
        if not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Invalid drawing hash")
        dfm = audit.get("dfm_audit") or {}
        dfm_ok = dfm.get("status") in ("passed", "warnings") or (
            dfm.get("status") == "skipped" and dfm.get("reason") == "assembly_drawing")
        row = {
            "schema": "cad-run-baseline/v1", "runtime": __version__,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "operation": "run_task", "artifact_sha256": digest,
            "spec_sha256": audit["provenance"]["spec_source_sha256"],
            "readiness": audit["preflight"]["readiness"],
            "original_checks_passed": (flow.get("status") == "passed" and dfm_ok and
                                       audit["preflight"].get("delivery_allowed") is True),
            "artifact_role": "working_copy", "delivery_allowed": False,
        }
        redraw = (flow.get("reference") or {}).get("reconstruction")
        comparison = (flow.get("reference") or {}).get("comparison")
        if comparison:
            row["comparison"] = comparison
        if redraw:
            row["reconstruction"] = redraw["constraints"]
        row["tag"] = _mac(key, row)
        _write(_directory("baselines", digest[:2], create=True), digest, row)


def reimport_restriction(digest: str, spec_digest: str | None, *,
                         redraw_scopes: list[dict] | None = None,
                         comparisons: list[dict] | None = None) -> str | None:
    """A detached copy cannot silently forget an incomplete or changed source."""
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Invalid drawing hash")
    try:
        folder = _directory("baselines", digest[:2], create=False)
    except FileNotFoundError:
        return None
    key = None
    matched = known = False
    for file in folder.glob(digest + "-*.json"):
        key = key or _local_key(False)
        row = read_object(file)
        tag = row.pop("tag", None)
        if (not key or not isinstance(tag, str) or row.get("artifact_sha256") != digest
                or not hmac.compare_digest(tag, _mac(key, row))):
            raise ValueError("Invalid local baseline receipt")
        known = True
        if redraw_scopes is not None and row.get("reconstruction"):
            redraw_scopes.append(row["reconstruction"])
        if comparisons is not None and row.get("comparison"):
            comparisons.append(row["comparison"])
        if row["original_checks_passed"] is not True or row["readiness"] != "fit_ready":
            return "REIMPORT_UNCONFIRMED"
        matched |= spec_digest == row["spec_sha256"]
    return "REIMPORT_BASELINE_REQUIRED" if known and not matched else None


def _task_identity(root: Path) -> str:
    directory = root.resolve(strict=True)
    info = directory.stat()
    created = getattr(info, "st_birthtime_ns", info.st_ctime_ns if os.name == "nt" else 0)
    identity = [os.path.normcase(str(directory)), info.st_dev, info.st_ino, created]
    return hashlib.sha256(json.dumps(identity).encode("utf8")).hexdigest()


def task_input_records(root: Path) -> list[dict]:
    """Require an intact original input even when a first attempt produced no DXF."""
    job = _task_identity(root)
    try:
        folder = _directory("task-inputs", job[:2], create=False)
    except FileNotFoundError:
        return []
    records = []
    key = None
    for file in folder.iterdir():
        if not file.name.startswith(job[:32] + "-"):
            continue
        key = key or _local_key(False)
        row = read_object(file)
        tag = row.pop("tag", None)
        if (not key or not isinstance(tag, str) or row.get("job") != job
                or row.get("schema") != "cad-task-input/v1"
                or not hmac.compare_digest(tag, _mac(key, row))):
            raise ValueError("Invalid task input record")
        records.append(row)
    return records


def remember_task_input(root: Path, canonical: Path, digest: str, identity: str, *,
                        reconstruction: dict | None = None, comparison: dict | None = None) -> None:
    """Pin a canonical task snapshot. These restrictions confer no drawing or delivery approval."""
    rel = canonical.relative_to(root).as_posix()
    if (not re.fullmatch(r"work/drawing-spec\.canonical(?:-[0-9a-f]{64}(?:-\d+)?)?\.json", rel)
            or not regular(canonical) or sha256_file(canonical) != digest):
        raise ValueError("Changed canonical specification")
    job = _task_identity(root)
    folder = _directory("task-inputs", job[:2], create=True)
    key = _local_key(True)
    if not key:
        raise ValueError("Cannot verify task input record")
    row = {
        "schema": "cad-task-input/v1", "job": job, "canonical_spec": rel,
        "spec_canonical_sha256": digest, "engineering_sha256": identity,
    }
    if reconstruction:
        row["reconstruction"] = reconstruction
    if comparison:
        row["comparison"] = comparison
    row["tag"] = _mac(key, row)
    # Expose only a complete receipt. An interrupted write cannot grant a pass.
    tmp = _write(folder, ".incoming", row)
    try:
        # Keep names short on Windows. The record authenticates both full
        # digests before any restriction is used.
        os.replace(tmp, folder / f"{job[:32]}-{digest[:32]}.json")
    finally:
        tmp.unlink(missing_ok=True)
