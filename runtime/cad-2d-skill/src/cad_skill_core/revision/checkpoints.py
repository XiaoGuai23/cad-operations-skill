"""Operation log & atomic DXF checkpoint snapshot/rollback store (`.cad-checkpoints`).

Provides verifiable revision history, pre-edit safety snapshots, and hash-checked
rollback across CLI (`cad-skill checkpoint`), MCP (`cad_apply_revision_ir` /
`cad://checkpoints`), HTTP (`/api/v1/checkpoints`), and Web Studio.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
import uuid
from typing import Any

import ezdxf

from .common import _stable_lock_key, atomic_write_text, get_path_rlock, sha256_file

CHECKPOINT_SCHEMA = "cad-checkpoint-store/v1"
_CP_ID_RE = re.compile(r"^cp-[0-9]{12}-[0-9a-f]{6}$")
_THREAD_FLOCK_DEPTH: dict[tuple[int, str], int] = {}
_THREAD_FLOCK_META_LOCK = threading.Lock()


@contextmanager
def _checkpoint_store_lock(store_or_target: Path):
    """Acquire reentrant in-process `RLock` + cross-process advisory lock in system temp dir (leaving zero dotfiles in `.cad-checkpoints`)."""
    stable_key = _stable_lock_key(store_or_target)
    digest = hashlib.sha256(stable_key.encode("utf-8")).hexdigest()[:24]
    lock_dir = Path(tempfile.gettempdir()) / "cad_skill_locks"
    lock_file_path = lock_dir / f"cad-cp-{digest}.lock"
    thread_key = (threading.get_ident(), str(lock_file_path))

    with get_path_rlock(store_or_target):
        with _THREAD_FLOCK_META_LOCK:
            depth = _THREAD_FLOCK_DEPTH.get(thread_key, 0)
            _THREAD_FLOCK_DEPTH[thread_key] = depth + 1

        lock_fh = None
        locked_win = False
        try:
            if depth == 0:
                lock_dir.mkdir(parents=True, exist_ok=True)
                lock_fh = lock_file_path.open("a+b")
                if os.name == "nt":
                    import msvcrt

                    lock_fh.seek(0)
                    if lock_file_path.stat().st_size == 0:
                        lock_fh.write(b"\x00")
                        lock_fh.flush()
                    for attempt in range(6000):
                        lock_fh.seek(0)
                        try:
                            msvcrt.locking(lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
                            locked_win = True
                            break
                        except OSError:
                            if attempt == 5999:
                                raise
                            time.sleep(0.005)
                else:
                    import fcntl

                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                if lock_fh is not None:
                    if os.name == "nt":
                        import msvcrt

                        if locked_win:
                            lock_fh.seek(0)
                            msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                    lock_fh.close()
            finally:
                with _THREAD_FLOCK_META_LOCK:
                    rem = _THREAD_FLOCK_DEPTH.get(thread_key, 1) - 1
                    if rem <= 0:
                        _THREAD_FLOCK_DEPTH.pop(thread_key, None)
                    else:
                        _THREAD_FLOCK_DEPTH[thread_key] = rem


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_checkpoint_dir(workspace_or_base: Path) -> Path:
    return Path(workspace_or_base).expanduser().resolve() / ".cad-checkpoints"


def _load_index(store_dir: Path) -> dict[str, Any]:
    idx_path = store_dir / "checkpoints.json"
    if not idx_path.is_file():
        return {"schema": CHECKPOINT_SCHEMA, "checkpoints": []}
    raw = json.loads(idx_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or "checkpoints" not in raw:
        return {"schema": CHECKPOINT_SCHEMA, "checkpoints": []}
    return raw


def _save_index_atomic(store_dir: Path, payload: dict[str, Any]) -> None:
    idx_path = store_dir / "checkpoints.json"
    atomic_write_text(idx_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def append_operation_log(store_dir: Path, entry: dict[str, Any]) -> Path:
    """Append a structured audit record to `.cad-checkpoints/oplog.jsonl`."""
    store = Path(store_dir).expanduser().resolve()
    log_path = store / "oplog.jsonl"
    record = {"timestamp": _utc_now(), **entry}
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with _checkpoint_store_lock(store):
        store.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
    return log_path


def read_operation_log(store_dir: Path, *, limit: int = 100) -> list[dict[str, Any]]:
    store = Path(store_dir).expanduser().resolve()
    log_path = store / "oplog.jsonl"
    with _checkpoint_store_lock(store):
        if not log_path.is_file():
            return []
        lines = [ln.strip() for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    parsed: list[dict[str, Any]] = []
    for ln in lines[-max(1, int(limit)) :]:
        try:
            parsed.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return parsed


def create_dxf_checkpoint(
    dxf_path: Path | str,
    store_dir: Path | str,
    *,
    label: str = "",
    operation: str = "manual_checkpoint",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create an immutable, SHA-256-bound DXF checkpoint snapshot."""
    src = Path(dxf_path).expanduser().resolve(strict=True)
    store = Path(store_dir).expanduser().resolve()
    snaps_dir = store / "snapshots"

    doc = ezdxf.readfile(src)
    entity_count = sum(1 for e in doc.modelspace() if e.is_alive)
    src_bytes = src.read_bytes()
    src_sha = sha256_file(src)

    with _checkpoint_store_lock(store):
        snaps_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%y%m%d%H%M%S")
        cp_id = f"cp-{stamp}-{uuid.uuid4().hex[:6]}"
        snap_path = snaps_dir / f"{cp_id}.dxf"
        while snap_path.exists():
            cp_id = f"cp-{stamp}-{uuid.uuid4().hex[:6]}"
            snap_path = snaps_dir / f"{cp_id}.dxf"

        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=snaps_dir,
            prefix=f".{cp_id}-{os.getpid()}-{uuid.uuid4().hex[:6]}-",
            suffix=".dxf",
            delete=False,
        ) as tf:
            tmp_snap = Path(tf.name)
            tf.write(src_bytes)
            tf.flush()
        try:
            os.replace(tmp_snap, snap_path)
        finally:
            tmp_snap.unlink(missing_ok=True)

        if sha256_file(snap_path) != src_sha:
            snap_path.unlink(missing_ok=True)
            raise RuntimeError("checkpoint snapshot hash verification failed")

        entry: dict[str, Any] = {
            "checkpoint_id": cp_id,
            "created_at": _utc_now(),
            "label": label.strip() or f"Checkpoint of {src.name}",
            "operation": operation,
            "source_dxf_path": str(src),
            "source_filename": src.name,
            "snapshot_path": str(snap_path),
            "sha256": src_sha,
            "size_bytes": snap_path.stat().st_size,
            "entity_count": entity_count,
            "metadata": dict(metadata or {}),
        }

        idx = _load_index(store)
        idx["checkpoints"].append(entry)
        _save_index_atomic(store, idx)
        append_operation_log(
            store,
            {
                "event": "checkpoint_created",
                "checkpoint_id": cp_id,
                "operation": operation,
                "label": entry["label"],
                "source_dxf_path": str(src),
                "sha256": src_sha,
                "entity_count": entity_count,
            },
        )
    return entry


def list_dxf_checkpoints(
    store_dir: Path | str,
    *,
    dxf_path: Path | str | None = None,
    include_oplog: bool = True,
    oplog_limit: int = 50,
) -> dict[str, Any]:
    """List saved DXF checkpoints (newest first) and recent operation log entries."""
    store = Path(store_dir).expanduser().resolve()
    with _checkpoint_store_lock(store):
        idx = _load_index(store)
        oplog_items = read_operation_log(store, limit=oplog_limit) if include_oplog else None
    items = list(idx.get("checkpoints") or [])
    if dxf_path is not None:
        target_res = str(Path(dxf_path).expanduser().resolve(strict=False))
        items = [c for c in items if c.get("source_dxf_path") == target_res]
    items_sorted = list(reversed(items))
    out: dict[str, Any] = {
        "schema": CHECKPOINT_SCHEMA,
        "store_dir": str(store),
        "count": len(items_sorted),
        "checkpoints": items_sorted,
    }
    if include_oplog and oplog_items is not None:
        out["operation_log"] = oplog_items
    return out


def rollback_dxf_checkpoint(
    store_dir: Path | str,
    checkpoint_id: str,
    *,
    target_dxf_path: Path | str | None = None,
) -> dict[str, Any]:
    """Atomically restore a DXF file from a verified checkpoint snapshot."""
    clean_id = str(checkpoint_id).strip()
    if not _CP_ID_RE.fullmatch(clean_id):
        raise ValueError(f"invalid checkpoint_id format: {checkpoint_id!r}")

    store = Path(store_dir).expanduser().resolve()
    with _checkpoint_store_lock(store):
        idx = _load_index(store)
    entry = next((c for c in idx.get("checkpoints", []) if c.get("checkpoint_id") == clean_id), None)
    if entry is None:
        raise KeyError(f"unknown checkpoint_id: {clean_id}")

    snap_path = Path(entry["snapshot_path"]).resolve()
    if not snap_path.is_file():
        raise FileNotFoundError(f"checkpoint snapshot file missing: {snap_path}")
    actual_snap_sha = sha256_file(snap_path)
    if actual_snap_sha.lower() != str(entry["sha256"]).lower():
        raise ValueError(
            f"checkpoint {clean_id} snapshot SHA-256 mismatch (recorded={entry['sha256']}, actual={actual_snap_sha})"
        )

    # Audit snapshot before touching target
    doc = ezdxf.readfile(snap_path)
    aud = doc.audit()
    if aud.has_errors:
        raise ValueError(f"checkpoint {clean_id} failed ezdxf audit with {len(aud.errors)} errors")

    dest = (
        Path(target_dxf_path).expanduser().resolve()
        if target_dxf_path is not None
        else Path(entry["source_dxf_path"]).resolve()
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    snap_bytes = snap_path.read_bytes()

    with _checkpoint_store_lock(dest):
        prior_sha = sha256_file(dest) if dest.is_file() else None
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=dest.parent,
            prefix=f".{dest.stem}-cp-restore-{os.getpid()}-{uuid.uuid4().hex[:6]}-",
            suffix=".dxf",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(snap_bytes)
            tf.flush()
        try:
            for attempt in range(10):
                try:
                    os.replace(tmp_path, dest)
                    break
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.008 * (attempt + 1))
        finally:
            tmp_path.unlink(missing_ok=True)
        restored_sha = sha256_file(dest)

    if restored_sha.lower() != actual_snap_sha.lower():
        raise RuntimeError("restored DXF SHA-256 verification failed after atomic replace")

    result = {
        "status": "rolled_back",
        "checkpoint_id": clean_id,
        "label": entry.get("label"),
        "restored_dxf_path": str(dest),
        "prior_sha256": prior_sha,
        "restored_sha256": restored_sha,
        "entity_count": entry.get("entity_count"),
    }
    append_operation_log(
        store,
        {
            "event": "checkpoint_rolled_back",
            **result,
        },
    )
    return result
