"""Freeze the selected DrawingSpec and approved sibling inputs for an MCP generation."""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import stat

from cad_skill_core.inspection._delivery_requirements import (
    _project_history, _register_project_rules, _retains, _spec_constraints,
)
from cad_skill_core.inspection.drawing_log import _task_identity
from cad_skill_core.inspection.sheet_review import _is_housing
from cad_skill_core.inspection.workflow import issue, preflight
from cad_skill_core.inspection.workflow_records import source_marker
from cad_skill_core.path_guard import MCPSandboxError, validate_safe_single_name
from cad_skill_core.revision.reference import _validate as validate_map
from cad_skill_core.schema.io import _nonfinite, _unique_fields
from cad_skill_core.schema.models import DrawingSpec


def _digest(data):
    return sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _json(data):
    obj = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_fields, parse_constant=_nonfinite)
    if not isinstance(obj, dict):
        raise ValueError("Expected a JSON object")
    return obj


def _snapshot(sandbox, path: Path) -> bytes:
    # Check direct siblings before even invoking the sandbox's DXF pre-scan.
    initial = path.lstat()
    if (not stat.S_ISREG(initial.st_mode) or initial.st_nlink != 1
            or getattr(initial, "st_file_attributes", 0) & 0x400
            or sandbox.resolve_readable_file(path) != path):
        raise MCPSandboxError("Expected a regular, sandbox-approved drawing input")
    with path.open("rb") as stream:
        if not os.path.samestat(initial, os.fstat(stream.fileno())):
            raise MCPSandboxError("Drawing input replaced during read")
        data = stream.read(initial.st_size + 1)
    final = path.lstat()
    if (len(data) != initial.st_size or not os.path.samestat(initial, final)
            or initial.st_mtime_ns != final.st_mtime_ns):
        raise MCPSandboxError("Drawing input changed during read")
    return data


def _reference(sandbox, source, requested, files, add):
    """Read only explicitly named local siblings, never paths from a task manifest."""
    if not isinstance(requested, dict):
        raise ValueError("Invalid reference_comparison")

    def sibling(name, extensions):
        if not isinstance(name, str) or name.strip() != name:
            raise ValueError("Invalid reference filename")
        validate_safe_single_name(name.replace(" ", "_"), label="reference")
        if (Path(name).suffix.lower() not in extensions
                or name.casefold() in {"drawing-spec.json", "mcp-spec-binding.json", source.name.casefold()}):
            raise ValueError("Invalid reference filename")
        if name not in files:
            # Bound the total across a map referencing many different fonts.
            if len(files) >= 128 or sum(map(len, files.values())) > 96 * 1024 * 1024:
                raise ValueError("Reference bundle exceeds the input limit")
            files[name] = _snapshot(sandbox, source.parent / name)
        return files[name]

    mapping = _json(sibling(requested.get("mapping"), {".json"}))
    validate_map(mapping)
    sample = sibling(requested.get("reference"), {".dxf"})
    if sha256(sample).hexdigest() != mapping["reference_sha256"].lower():
        raise ValueError("Reference drawing differs from mapping")
    for styles in mapping.get("font_maps", {}).values():
        for value in styles.values():
            path = Path(value)
            if not path.is_absolute() or path.parent != source.parent:
                raise MCPSandboxError("Reference fonts must be next to the approved specification")
            sibling(path.name, {".ttf", ".ttc", ".otf"})
    # Retain criteria across jobs, allowing an updated current-file digest
    # and a newly supplied authorization for an existing parameter.
    for key in ("reference_sha256", "units", "font_maps"):
        if key in mapping:
            add(key, mapping[key])
    for row in mapping["regions"]:
        add("region", row)
    for row in mapping["parameters"]:
        add("parameter", {k: v for k, v in row.items() if k != "authorization"})
    if "approval" in requested:
        _json(sibling(requested["approval"], {".json"}))


def inline_preflight(spec):
    """A JSON request alone has no authorized source files or review checklist."""
    gate = preflight(spec)
    if spec.geometry.parameters.get("reference_redraw"):
        gate["issues"].append(issue("REFERENCE_INCOMPLETE", "整图重建须使用 spec_path 提供原件和复核清单"))
        gate.update(status="failed", draft_allowed=False, delivery_allowed=False)
    if spec.geometry.parameters.get("reference_comparison") is not None:
        gate["issues"].append(issue("REFERENCE_INCOMPLETE", "样图比对须使用 spec_path 提供样图和对照表"))
        gate.update(status="failed", draft_allowed=False, delivery_allowed=False)
    return gate


def prepare_spec_path(sandbox, supplied, *, destination: Path | None = None):
    """Validation is read-only. Generation pins obligations even if preflight blocks it."""
    source = sandbox.resolve_readable_file(supplied)
    files = {"drawing-spec.json": _snapshot(sandbox, source)}
    spec = DrawingSpec.model_validate(_json(files["drawing-spec.json"]))
    gate = preflight(spec)
    if any(i["code"].startswith("INVALID_") for i in gate["issues"]):
        return spec, gate
    raw = spec.model_dump(mode="json")
    scope = _spec_constraints(raw, {"housing": _is_housing("", raw)})

    def add(kind, value):
        key = _digest(("mcp", kind, value))
        counts = scope["minimum_counts"]
        counts[key] = counts.get(key, 0) + 1

    def block(code, message):
        gate["issues"].append(issue(code, message))
        gate.update(status="failed", draft_allowed=False, delivery_allowed=False)

    geo = raw["geometry"]
    params = geo["parameters"]
    for view, indices in geo["view_entity_indices"].items():
        for index in indices:
            add(("view", view), geo["entities"][index])

    requested = params.get("reference_comparison")

    def capture_redraw(path):
        data = _snapshot(sandbox, path)
        if path.name in files:
            raise ValueError("Duplicate reference input")
        files[path.name] = data
        return data

    from cad_skill_core.redraw_evidence import check_reconstruction, source_directory
    redraw = check_reconstruction(source_directory(source), spec, snapshot=capture_redraw)
    redraw.apply(gate)
    if redraw.scope:
        scope["reconstruction"] = redraw.scope
    from cad_skill_core.comparison_inputs import locate_comparison
    try:
        mapping_dir, requested = locate_comparison(source, requested)
        scope["reference_required"] = requested is not None
        if requested is not None:
            _reference(sandbox, mapping_dir / source.name, requested, files, add)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, OverflowError):
        scope["reference_required"] = True
        block("REFERENCE_INCOMPLETE", "原规约的对照表、样图、审批或字体无法在同一授权目录内核实")

    # A new mech2d task ID is not a new design. Bind the original directory
    # identity and filename without storing a path in the local order index.
    key = _digest(("cad-mcp-spec/v1", _task_identity(source.parent), os.path.normcase(source.name)))
    snapshots = {name: sha256(data).hexdigest() for name, data in files.items()}
    rules = {"mcp_spec": {"sha256": _digest(snapshots), "constraints": scope}}
    history = _project_history(key)
    if history and not _retains(history["mcp_spec"]["constraints"], scope):
        block("REQUIREMENTS_WEAKENED", "原规约已绑定的结构、标注、样图或验收要求不能删减")
    elif destination is not None:
        if history != rules:
            _register_project_rules(key, rules)
            if _project_history(key) != rules:
                raise ValueError("Concurrent specification change")
        if gate["draft_allowed"]:
            files["mcp-spec-binding.json"] = source_marker(destination, key, snapshots)
            for name, data in files.items():
                output = sandbox.resolve_writable_workspace_file(destination / name)
                if output.parent != destination:
                    raise MCPSandboxError("Unverified drawing task location")
                with output.open("xb") as stream:
                    stream.write(data)
    return spec, gate
