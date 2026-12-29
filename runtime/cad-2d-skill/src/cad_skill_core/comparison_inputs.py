"""Keep a specification's local DXF comparison obligations across generation and retry."""
from __future__ import annotations

from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path

from .path_guard import validate_safe_single_name
from .redraw_evidence import Redraw, _snapshot, source_directory


def _name(value, suffix):
    if not isinstance(value, str) or value.strip() != value or Path(value).suffix.lower() != suffix:
        raise ValueError("Invalid comparison sibling")
    validate_safe_single_name(value.replace(" ", "_"), label="reference")
    if value.casefold() in {"drawing-spec.json", "mcp-spec-binding.json", "reconstruction.json"}:
        raise ValueError("Reserved comparison sibling")
    return value


def locate_comparison(source: Path, requested):
    """A work spec can use input/ siblings. Never resolve arbitrary paths from JSON."""
    if requested is None:
        name = "reference-map.json"
        directory = source_directory(source, name)
        if os.path.lexists(directory / name):
            requested = {"mapping": name, "reference": "reference.dxf"}
    else:
        if not isinstance(requested, dict):
            raise ValueError("Invalid reference_comparison")
        directory = source_directory(source, _name(requested.get("mapping"), ".json"))
    return directory, requested


def comparison_scope(data):
    """Keep the sample, regions and measurements while allowing a new output and approval."""
    counts = Counter()
    for key in ("units", "reference_sha256", "font_maps", "regions", "parameters"):
        if key not in data:
            continue
        rows = data[key] if key in {"parameters", "regions"} else [data[key]]
        for row in rows:
            if key == "parameters":
                row = {k: v for k, v in row.items() if k != "authorization"}
            text = json.dumps([key, row], allow_nan=False, sort_keys=True)
            counts[sha256(text.encode()).hexdigest()] += 1
    return {"required": True, "minimum_counts": dict(counts)}


def prepare_comparison(source: Path, selected: Path, inputs: Path | None, spec, write_new=None) -> Redraw:
    """Snapshot adjacent evidence before drawing, including implicit reference-map.json."""
    result = Redraw()
    request = spec.geometry.parameters.get("reference_comparison")
    try:
        folder, requested = locate_comparison(source, request)
        local, existing = locate_comparison(selected, request)
        if requested is None:
            if existing is None:
                return result
            folder, requested = local, existing
        result.scope["required"] = True
        captured = {}
        destination = local if existing is not None or inputs is None else inputs
        if inputs and folder in (inputs, inputs.parent / "work") and folder != destination:
            raise ValueError("Ambiguous comparison location")

        def capture(role, key, suffix):
            name = _name(requested.get(key), suffix)
            path = folder / name
            if path == source or path.lstat().st_size > 128 * 1024**2:
                raise ValueError("Invalid comparison input")
            data = _snapshot(path)
            captured[name] = data
            result.bindings[role] = {"path": str(destination / name), "sha256": sha256(data).hexdigest()}
            return data

        from .revision.reference import _validate
        from .schema.io import _nonfinite, _unique_fields
        data = json.loads(capture("reference_mapping", "mapping", ".json").decode("utf-8-sig"),
                          object_pairs_hook=_unique_fields, parse_constant=_nonfinite)
        _validate(data)
        result.scope = comparison_scope(data)
        capture("reference_dxf", "reference", ".dxf")
        if result.bindings["reference_dxf"]["sha256"] != data["reference_sha256"].lower():
            raise ValueError("Comparison sample changed")
        if "approval" in requested:
            capture("reference_approval", "approval", ".json")
        if folder != destination:
            if inputs is None or write_new is None:
                raise ValueError("Read-only comparison cannot import files")
            if data.get("font_maps"):
                # Absolute font paths may only be rebased by an authenticated MCP snapshot.
                result.errors.append("对照表含本地字体，请在原任务目录运行或通过 MCP 携带字体快照")
                return result
            for name, data in captured.items():
                target = destination / name
                if os.path.lexists(target) and _snapshot(target) != data:
                    raise ValueError("Conflicting comparison input")
            for name, data in captured.items():
                target = destination / name
                if not os.path.lexists(target):
                    write_new(target, data)
                if _snapshot(target) != data:
                    raise ValueError("Comparison copy changed")
    except Exception as exc:
        result.scope["required"] = True
        result.errors.append(f"样图、对照表或复核记录缺失、冲突或内容不符 ({type(exc).__name__})")
    return result
