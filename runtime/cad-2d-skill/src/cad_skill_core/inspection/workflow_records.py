"""Evidence for the controlled generator. DXF metadata and adjacent claims are never proof.

The receipt identifies a run in the same user profile. It is not a signature
by an external authority and never waives a quality or delivery check.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
from typing import Any

from ..revision.common import sha256_file


class _StagedRun:
    __slots__ = ("target", "spec")

    def __init__(self, target, spec):
        self.target, self.spec = target, spec


def staged_run(target_sha256: str, spec_sha256: str) -> _StagedRun:
    """In-process handoff from run_task, never accepted as a JSON parameter."""
    if any(not re.fullmatch(r"[0-9a-f]{64}", item) for item in (target_sha256, spec_sha256)):
        raise ValueError("Expected the staged drawing and source spec SHA-256")
    return _StagedRun(target_sha256, spec_sha256)


def regular(path: Path) -> bool:
    try:
        meta = path.lstat()
        return (stat.S_ISREG(meta.st_mode) and not getattr(meta, "st_file_attributes", 0) & 0x400
                and path.resolve(strict=True) == path.absolute())
    except (OSError, RuntimeError):
        return False


def read_object(path: Path) -> dict[str, Any]:
    if not regular(path) or path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("Expected a regular local JSON file")
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON property")
            result[key] = value
        return result
    def nonfinite(value):
        raise ValueError("Nonfinite JSON value")
    value = json.loads(path.read_bytes().decode("utf-8-sig"), object_pairs_hook=unique, parse_constant=nonfinite)
    if type(value) is not dict:
        raise ValueError("Expected a JSON object")
    return value


def _local_key(create: bool) -> bytes | None:
    # Store no drawing data or paths here. A different profile can still run
    # the full external review, without claiming this profile's provenance.
    root = Path.home().resolve(strict=True)
    for name in (".cad-operations", "evidence"):
        root = root / name
        if create:
            root.mkdir(mode=0o700, exist_ok=True)
        if root.resolve(strict=True) != root or not root.is_dir() or root.is_symlink():
            return None
    if os.name == "posix" and (root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077):
        return None
    path = root / "run-v1.key"
    if create and not path.exists():
        # Exclusive creation avoids replacing a prior profile key or opening
        # a pre-existing link for writing.
        try:
            with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                                    | getattr(os, "O_BINARY", 0), 0o600), "wb") as stream:
                stream.write(secrets.token_bytes(32))
        except FileExistsError:
            pass
    if not regular(path) or path.stat().st_nlink != 1 or path.stat().st_size != 32:
        return None
    if os.name == "posix" and (path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077):
        return None
    data = path.read_bytes()
    return data if len(data) == 32 else None


def _audit_tag(info: dict, *, create: bool = False) -> str | None:
    try:
        key = _local_key(create)
        if key:
            record = dict(info)
            embedded = dict(info["workflow"])
            embedded.pop("local_receipt", None)
            record["workflow"] = embedded
            content = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",",":"),
                                 allow_nan=False).encode("utf-8")
            return hmac.digest(key, b"cad-controlled-audit/v2\0" + content, hashlib.sha256).hex()
    except (OSError, RuntimeError, KeyError, ValueError, TypeError):
        pass
    return None


def seal_published_audit(info: dict) -> None:
    """Bind the final audit, including DFM, calls, canonical inputs and output checksums."""
    workflow = info.get("workflow")
    if (not isinstance(workflow, dict) or workflow.get("origin") != "controlled_pipeline"
            or info.get("status") not in ("partial","complete") or not info.get("pipeline_calls")):
        return
    stamp = _audit_tag(info, create=True)
    if stamp:
        workflow["local_receipt"] = stamp
        from .drawing_log import bind_run
        try:
            bind_run(info)
        except (OSError, RuntimeError, KeyError, ValueError, TypeError):
            workflow.pop("local_receipt", None)
    if not workflow.get("local_receipt"):
        workflow["receipt_status"] = "unavailable"


_SOURCE_DOMAIN = "cad-mcp-spec-snapshot/v1"


def source_marker(directory: Path, key: str, files: dict[str, str]) -> bytes:
    """Seal the sandbox-approved snapshots without copying a path into profile history."""
    from ..cad_drivers.delivery_evidence import _local_record
    from .drawing_log import _task_identity

    data = {"directory": _task_identity(directory), "scope": key, "files": files}
    stamp = _local_record(data, domain=_SOURCE_DOMAIN, create=True)
    if not stamp:
        raise ValueError("Cannot verify specification snapshots")
    return json.dumps(dict(data, stamp=stamp), ensure_ascii=False).encode("utf-8")


def verified_source_snapshot(directory: Path) -> tuple[str, dict[str, str]]:
    """Only digests can select a local history. Never reopen an original path from the snapshot."""
    from ..cad_drivers.delivery_evidence import _record_status
    from ._delivery_requirements import _project_history
    from .drawing_log import _task_identity

    data = read_object(directory / "mcp-spec-binding.json")
    stamp = data.pop("stamp", None)
    if (_record_status(data, stamp, domain=_SOURCE_DOMAIN) != "valid"
            or data["directory"] != _task_identity(directory)
            or not re.fullmatch("[0-9a-f]{64}", data["scope"])):
        raise ValueError("Invalid specification snapshots")
    current = _project_history(data["scope"])["mcp_spec"]
    if current["sha256"] != hashlib.sha256(json.dumps(data["files"], sort_keys=True).encode()).hexdigest():
        raise ValueError("Original specification has been superseded")
    return data["scope"], data["files"]


def verified_source_files(directory: Path) -> dict[str, str]:
    return verified_source_snapshot(directory)[1]


def _projection_master(path: Path) -> Path | None:
    # HLR publishes a copy next to a new, dedicated task. Never follow a
    # user-supplied pointer or search other jobs by basename/digest.
    if not re.fullmatch(r"projected_2d(?:-v\d+)?\.dxf", path.name):
        return None
    task = path.parent / "hlr_task"
    if os.path.lexists(task):
        return task / "output" / "drawing.dxf"
    return None


def _source_of_run(drawing: Path, target_sha: str) -> dict[str, Path]:
    """Resolve one exact run. Changed inputs never authorize a weaker baseline."""
    master = _projection_master(drawing)
    if master is not None:
        # Authenticate both the bytes published by HLR and the full underlying
        # pipeline run. A nearby directory or a detached copy proves nothing.
        if regular(master) and sha256_file(master) == target_sha:
            bound = _source_of_run(master, target_sha)
            if "drawing_spec" in bound:
                return {**bound, "projection_master": master}
        return {"invalid_run": master}
    if drawing.parent.name != "output" or drawing.suffix.lower() != ".dxf":
        return {}
    root = drawing.parent.parent
    name = drawing.relative_to(root).as_posix()
    stale = {}
    for marker in sorted(drawing.parent.glob("pipeline-owned*.json")):
        if not re.fullmatch(r"pipeline-owned(?:-v\d+)?\.json", marker.name):
            continue
        try:
            records = read_object(marker)
            if records.get("commit_marker") is not True:
                continue
            items = records["artifacts"]
            by_name = {item["path"]: item for item in items}
            if len(items) != len(by_name) or name not in by_name:
                continue
            # This marker explicitly owns the drawing. A missing or truncated
            # audit must not make it an unrestricted new external drawing.
            stale = {"invalid_run": marker}
            evidence = [p for p in by_name if re.fullmatch(r"output/audit(?:-v\d+)?\.json", p)]
            if len(evidence) != 1:
                continue
            audit = root / evidence[0]
            if not regular(audit):
                continue
            info = read_object(audit)
            claim = (info.get("workflow") or {}).get("local_receipt")
            if not claim:
                continue
            if by_name[name]["sha256"] != target_sha or sha256_file(audit) != by_name[evidence[0]]["sha256"]:
                continue
            if info.get("status") not in ("partial", "complete"):
                continue
            stamp = _audit_tag(info)
            if not stamp or not isinstance(claim, str) or not hmac.compare_digest(stamp, claim):
                continue
            if not any(a.get("path") == name and a.get("sha256") == target_sha for a in info["artifacts"]):
                continue
            provenance = info["provenance"]
            spec_rel = provenance["spec_source"]
            if spec_rel not in {"work/drawing-spec.json", "input/drawing-spec.json"}:
                continue
            spec = root/spec_rel
            if not regular(spec) or sha256_file(spec) != provenance["spec_source_sha256"]:
                continue
            rel = provenance["canonical_spec"]
            if not re.fullmatch(r"work/drawing-spec\.canonical(?:-[0-9a-f]{64}(?:-\d+)?)?\.json", rel):
                continue
            canonical = root/rel
            sha = provenance["canonical_spec_file_sha256"]
            if (sha != provenance["spec_canonical_sha256"] or sha != by_name[rel]["sha256"]
                    or not regular(canonical) or sha256_file(canonical) != sha):
                continue
            paths = {"run_manifest": marker, "run_audit": audit, "drawing_spec": spec,
                     "run_canonical": canonical}
            for n,row in enumerate(provenance["source_files"]):
                source = root/row["path"]
                if (not source.resolve(strict=True).is_relative_to(root/"input") or not regular(source)
                        or sha256_file(source) != row["sha256"]):
                    raise ValueError("Input snapshot changed")
                paths[f"run_source_{n}"] = source
                if source.name == "mcp-spec-binding.json":
                    expected = verified_source_files(source.parent)
                    actual = {Path(item["path"]).name: item["sha256"] for item in provenance["source_files"]
                              if item["path"] != row["path"]}
                    if expected != actual:
                        raise ValueError("Specification input set changed")
            return paths
        except (OSError, ValueError, KeyError, AttributeError, IndexError, TypeError, RecursionError, RuntimeError):
            continue
    # Catch an orphaned audit too. Bind by the recorded relative artifact
    # name so that other generations in the same task stay independent.
    if not stale:
        for file in drawing.parent.glob("audit*.json"):
            if not re.fullmatch(r"audit(?:-v\d+)?\.json", file.name):
                continue
            try:
                info = read_object(file)
                if ((info.get("workflow") or {}).get("schema") == "cad-drawing-workflow/v1"
                        and any(r.get("path") == name for r in info.get("artifacts", ()))):
                    return {"invalid_run": file}
            except (OSError, ValueError, AttributeError, TypeError, RuntimeError):
                continue
    return stale


def resolve_spec_path(target_dxf: Path, explicit: Path | None = None) -> Path | None:
    if explicit is not None:
        return Path(explicit).expanduser().absolute()
    path = Path(target_dxf).expanduser().resolve(strict=True)
    if path.parent.name == "output" or _projection_master(path) is not None:
        bound = _source_of_run(path, sha256_file(path))
        if "drawing_spec" in bound:
            return bound["drawing_spec"]
    return next((file for file in spec_candidates(path) if file.exists() or file.is_symlink()), None)


def spec_candidates(path: Path) -> list[Path]:
    result = []
    master = _projection_master(path)
    if master is not None and regular(master):
        result.extend(spec_candidates(master))
    if path.parent.name == "output":
        result.extend(path.parent.parent / source / "drawing-spec.json" for source in ("input", "work"))
    return result + [path.parent / "drawing-spec.json"]


def engineering_identity(raw: dict) -> str:
    """A renamed project caption alone is not a change of requirements."""
    data = dict(raw)
    if isinstance(raw.get("project"), dict):
        data["project"] = {k: v for k, v in raw["project"].items() if k != "name"}
    return hashlib.sha256(json.dumps(data, allow_nan=False, sort_keys=True,
                                     ensure_ascii=False, separators=(",", ":")).encode("utf8")).hexdigest()


def _verified_job_inputs(root: Path):
    from .drawing_log import task_input_records

    yield from task_input_records(root)
    for file in (root / "output").glob("audit*.json"):
        if not re.fullmatch(r"audit(?:-v\d+)?\.json", file.name):
            continue
        try:
            old = read_object(file)
        except (ValueError, OSError, RuntimeError, RecursionError):
            continue
        flow = old.get("workflow")
        if not isinstance(flow, dict) or not flow.get("local_receipt"):
            continue
        tag = _audit_tag(old)
        if not tag or not hmac.compare_digest(tag, str(flow["local_receipt"])):
            continue
        yield old["provenance"]


def prior_job_requirements(root: Path, current: dict, digest: str, *, canonical: Path | None = None,
                           reconstruction: dict | None = None, comparison: dict | None = None) -> list[str]:
    """Retain required features even if preflight stopped the first run before drawing."""
    from collections import Counter
    from ..schema.models import DrawingSpec
    from ._delivery_requirements import _retains, _spec_constraints
    from .drawing_log import remember_task_input
    from .sheet_review import _is_housing

    def bag(items):
        return Counter(json.dumps(v, ensure_ascii=False, sort_keys=True) for v in items)

    def constraints(spec):
        return _spec_constraints(spec, {"housing": _is_housing("", spec)})

    lost = set()
    checked = set()
    identity = engineering_identity(current)
    proposed_scope = None
    for record in _verified_job_inputs(root):
        if record.get("comparison") and not _retains(record["comparison"], comparison or {}):
            lost.add("reference_comparison")
        if record.get("reconstruction") and not _retains(record["reconstruction"], reconstruction or {}):
            lost.add("reconstruction")
        if record["spec_canonical_sha256"] == digest:
            continue
        rel = record["canonical_spec"]
        snapshot = (rel, record["spec_canonical_sha256"])
        if snapshot in checked:
            continue
        checked.add(snapshot)
        if not re.fullmatch(r"work/drawing-spec\.canonical(?:-[0-9a-f]{64}(?:-\d+)?)?\.json", rel):
            raise ValueError("Unknown original input")
        path = root / rel
        if not regular(path) or sha256_file(path) != record["spec_canonical_sha256"]:
            # A title-only reprint can still prove its unchanged engineering
            # payload from the authenticated digest of the original run.
            if record.get("engineering_sha256") != identity:
                lost.add("canonical_spec")
            continue
        before = DrawingSpec.model_validate(read_object(path)).model_dump(mode="json")
        if sha256_file(path) != record["spec_canonical_sha256"]:
            lost.add("canonical_spec")
            continue
        for category in ("dimensions", "datums", "gdt_frames", "surface_finishes", "parts_list", "annotations"):
            if bag(before.get(category, [])) - bag(current.get(category, [])):
                lost.add(category)
        material = before["requirements"].get("material")
        if material is not None and material != current["requirements"].get("material"):
            lost.add("material")
        for key in ("views", "technical_notes"):
            if bag(before["requirements"].get(key, [])) - bag(current["requirements"].get(key, [])):
                lost.add(key)
        previous, proposed = before["geometry"], current["geometry"]
        if bag(previous["entities"]) - bag(proposed["entities"]):
            lost.add("geometry")
        for key in ("profiles", "holes", "centerlines", "sections"):
            if bag(previous[key]) - bag(proposed[key]):
                lost.add("geometry." + key)
        for view, indexes in previous["view_entity_indices"].items():
            replacement = proposed["view_entity_indices"].get(view, [])
            if bag(previous["entities"][i] for i in indexes) - bag(proposed["entities"][i] for i in replacement):
                lost.add("view_entity_indices")
        a, b = previous["parameters"], proposed["parameters"]
        # The feature graph is an independent obligation. A missing bore
        # may not yet have an entity or a native dimension in a blocked job.
        if a.get("feature_expectations"):
            features = b.get("feature_expectations")
            if not isinstance(features, list) or bag(a["feature_expectations"]) - bag(features):
                lost.add("feature_expectations")
            for key in ("width_mm", "height_mm", "thickness_mm", "origin_offset_mm"):
                if key in a and a[key] != b.get(key):
                    lost.add(key)
        if a.get("orthographic_check", True) and b.get("orthographic_check") is False:
            lost.add("orthographic_check")
        if a.get("projected_from_3d_file") and (
            not b.get("projected_from_3d_file") or b.get("section_mode", "none") != a.get("section_mode", "none")
        ):
            lost.add("projection")
        for key in ("reference_comparison", "reference_redraw", "part_family"):
            if a.get(key) and b.get(key) != a[key]:
                lost.add(key)
        for key in ("wall_thickness_mm", "wall_thickness"):
            if a.get(key) is not None and b.get(key) is None:
                lost.add(key)
        baseline, requested = a.get("sheet_contract") or {}, b.get("sheet_contract") or {}
        for key, value in baseline.items():
            if key in {"minimum_score", "minimum_dimensions"}:
                weakened = requested.get(key, 0) < value
            elif isinstance(value, list):
                weakened = bool(bag(value) - bag(requested.get(key, [])))
            else:
                weakened = value != requested.get(key)
            if weakened:
                lost.add("sheet_contract." + key)
        # Apply the formal delivery comparison from the first readable
        # input, including drawing type, housing scope and view assignments.
        if not lost:
            if proposed_scope is None:
                proposed_scope = constraints(current)
            if not _retains(constraints(before), proposed_scope):
                lost.add("drawing_spec")
    if not lost and canonical is not None:
        remember_task_input(root, canonical, digest, identity, reconstruction=reconstruction, comparison=comparison)
    return sorted(lost)


def run_evidence(target: Path, digest: str, spec_digest: str | None, handoff) -> tuple[str, dict]:
    if isinstance(handoff, _StagedRun):
        if handoff.target != digest or handoff.spec != spec_digest:
            raise ValueError("生成期间图纸或规约已更改")
        return "controlled_pipeline", {}
    paths = _source_of_run(target, digest)
    if paths:
        if "drawing_spec" in paths and sha256_file(paths["drawing_spec"]) == spec_digest:
            return "controlled_pipeline", paths
        return "external", {"invalid_run": paths.get("invalid_run", paths.get("run_manifest"))}
    return "external", {}
