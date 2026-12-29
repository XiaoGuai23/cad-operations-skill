"""Project requirements evaluated on a readback of the hash-bound delivery DWG."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
from math import isclose, isfinite
from pathlib import Path
import shutil
import tempfile
from typing import Annotated, Any, Literal

import ezdxf
from ezdxf.entities.dxfentity import DXFTagStorage
from ezdxf.lldxf import const
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from cad_skill_core.cad_drivers.native_ops import _validate_dwg_header, convert_dwg_to_dxf_verified
from cad_skill_core.dxf_safety import safe_readfile
from cad_skill_core.revision.common import sha256_file


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
TypeName = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, min_length=1)]
Minimum = Annotated[int, Field(ge=1)]
ObjectKind = Literal["proxy", "underlay", "xref", "image"]


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class LayerRule(Rule):
    layer: Name
    layout: Name = "Model"
    minimum_counts: dict[TypeName, Minimum] = Field(default_factory=dict)
    allowed_types: list[TypeName] | None = Field(default=None, min_length=1)
    associative_hatches: bool = False
    forbidden_objects: list[ObjectKind] = Field(default_factory=list)
    locked: bool | None = None
    visible: bool | None = None
    plottable: bool | None = None
    color_aci: Annotated[int, Field(ge=1, le=255)] | None = None
    lineweight: int | None = None  # DXF group 370, 1/100 mm or -3 (default)

    @field_validator("minimum_counts", mode="before")
    @classmethod
    def distinct_counts(cls, value):
        if isinstance(value, dict) and len({str(k).strip().upper() for k in value}) != len(value):
            raise ValueError("Duplicate entity types in minimum_counts")
        return value

    @model_validator(mode="after")
    def require_condition(self):
        states = (self.locked, self.visible, self.plottable, self.color_aci, self.lineweight)
        if not (self.minimum_counts or self.allowed_types or self.associative_hatches or self.forbidden_objects
                or any(v is not None for v in states)):
            raise ValueError("A layer rule must specify a condition.")
        if self.lineweight not in (None, -3, *const.VALID_DXF_LINEWEIGHTS):
            raise ValueError("Invalid DXF layer lineweight in hundredths of a millimetre")
        required = set(self.minimum_counts)
        if self.associative_hatches:
            required.add("HATCH")
        if self.allowed_types and required.difference(self.allowed_types):
            raise ValueError("Required native types must be included in allowed_types")
        return self


class ViewportRule(Rule):
    layout: Name
    layer: Name | None = None
    viewport_id: Annotated[int, Field(ge=2)] | None = None
    scale: Annotated[float, Field(gt=0)] | None = None
    locked: bool | None = None

    @model_validator(mode="after")
    def require_condition(self):
        if self.scale is None and self.locked is None:
            raise ValueError("A viewport rule must specify scale or locked.")
        return self


class EditabilityRules(Rule):
    schema_id: Literal["cad-project-editability/v1"] = Field(alias="schema")
    layers: list[LayerRule] = Field(default_factory=list)
    viewports: list[ViewportRule] = Field(default_factory=list)
    forbidden_objects: list[ObjectKind] = Field(default_factory=list)

    @model_validator(mode="after")
    def require_condition(self):
        if not (self.layers or self.viewports or self.forbidden_objects):
            raise ValueError("Specify a layer rule, viewport rule, or forbidden object kind.")
        return self


def _unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError(f"Duplicate field in project rules: {key!r}")
        fields[key] = value
    return fields


def read_bound_rules(path: Path, *, label: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read and hash exactly the JSON bytes that will be validated, including any BOM."""
    path = Path(path).expanduser().resolve(strict=True)
    if path.suffix.lower() != ".json":
        raise ValueError(f"{label} must be a .json file")
    data = path.read_bytes()
    payload = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_fields)
    return payload, {
        "path": str(path), "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)
    }


def load_project_rules(path: Path) -> tuple[EditabilityRules, dict[str, Any]]:
    payload, binding = read_bound_rules(path, label="Project editability rules")
    return EditabilityRules.model_validate(payload), binding


def _location(entity: Any) -> dict[str, str]:
    return {"handle": entity.dxf.handle, "entity_type": entity.dxftype(), "layer": _layer(entity)}


def _layer(entity: Any) -> str:
    if isinstance(entity, DXFTagStorage):
        return entity.graphic_properties().get("layer", "0")
    return entity.dxf.layer


def _hatch_findings(doc, hatch, layout):
    location = {"layout": layout, **_location(hatch)}
    if not hatch.dxf.associative or not len(hatch.paths):
        yield {"code": "hatch_not_associative", **location}
    for i, boundary in enumerate(hatch.paths):
        handles = boundary.source_boundary_objects
        if not handles:
            yield {"code": "hatch_boundary_unlinked", "path_index": i, **location}
        for handle in handles:
            source = doc.entitydb.get(handle)
            if source is None or not source.is_alive:
                problem = "missing_entity"
            elif source.dxf.owner != hatch.dxf.owner:
                problem = "different_owner"
            elif source.dxftype() not in {"LINE", "ARC", "CIRCLE", "ELLIPSE", "SPLINE", "LWPOLYLINE", "POLYLINE", "REGION"}:
                problem = "invalid_boundary_type"
            elif hatch.dxf.handle not in source.get_reactors():
                problem = "missing_back_reference"
            else:
                continue
            yield {"code": "hatch_boundary_invalid", "path_index": i, "boundary_handle": handle,
                   "reason": problem, **location}


def _reference_findings(doc, layout, global_kinds, layer_kinds):
    # Inspect reachable block definitions once for each effective insert layer.
    visited = set()
    stack = [(layout, "0", ())]
    while stack:
        container, parent_layer, chain = stack.pop()
        for entity in container:
            etype = entity.dxftype()
            layer = _layer(entity)
            effective_layer = parent_layer if layer == "0" else layer
            kind = None
            if etype == "INSERT":
                block = doc.blocks.get(entity.dxf.name)
                if block is None:
                    if global_kinds or layer_kinds.get(effective_layer.casefold()):
                        yield {"code": "unresolved_insert", "layout": layout.name,
                               **_location(entity), "block": entity.dxf.name,
                               "effective_layer": effective_layer, "insert_handles": list(chain)}
                    continue
                if block.block.dxf.flags & (const.BLK_XREF | const.BLK_XREF_OVERLAY):
                    kind = "xref"
                else:
                    key = (block.name.casefold(), effective_layer.casefold())
                    if key not in visited:
                        visited.add(key)
                        stack.append((block, effective_layer, (*chain, entity.dxf.handle)))
            elif etype == "ACAD_PROXY_ENTITY" or etype.startswith(("TCH_", "TDB")):
                kind = "proxy"
            elif etype in {"PDFUNDERLAY", "DWFUNDERLAY", "DGNUNDERLAY"}:
                kind = "underlay"
            elif etype == "IMAGE":
                kind = "image"
            if kind and (kind in global_kinds or kind in layer_kinds.get(effective_layer.casefold(), ())):
                yield {"code": "forbidden_object", "kind": kind, "layout": layout.name,
                       **_location(entity), "effective_layer": effective_layer, "insert_handles": list(chain)}


def inspect_editability(doc, rules: EditabilityRules, *,
                        observations: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    findings = []
    if observations is not None:
        observations.update(layers=[], viewports=[])
    layouts = {layout.name.casefold(): layout for layout in doc.layouts}
    # Keep only requested layers and preserve layout/entity order for handle samples.
    by_layout: dict[str, dict[str, list[Any]]] = {}
    for rule in rules.layers:
        by_layout.setdefault(rule.layout.casefold(), {}).setdefault(rule.layer.casefold(), [])
    for name, by_layer in by_layout.items():
        if name in layouts:
            for entity in layouts[name]:
                selected = by_layer.get(_layer(entity).casefold())
                if selected is not None:
                    selected.append(entity)
    for rule in rules.layers:
        layout = layouts.get(rule.layout.casefold())
        location = {"layout": rule.layout, "layer": rule.layer}
        if layout is None:
            findings.append({"code": "layout_missing", **location})
            continue
        if rule.layer not in doc.layers:
            findings.append({"code": "layer_missing", **location})
            continue
        entities = by_layout[rule.layout.casefold()][rule.layer.casefold()]
        counts = Counter(e.dxftype() for e in entities)
        layer = doc.layers.get(rule.layer)
        states = {
            "locked": layer.is_locked(), "visible": layer.is_on() and not layer.is_frozen(),
            "plottable": bool(layer.dxf.plot), "color_aci": layer.color, "lineweight": layer.dxf.lineweight,
        }
        if observations is not None:
            observations["layers"].append({
                **location, **states, "counts": dict(counts),
                "sample_handles": [e.dxf.handle for e in entities[:20]],
            })
        for key, actual in states.items():
            expected = getattr(rule, key)
            if expected is not None and expected != actual:
                findings.append({"code": f"layer_{key}", **location, "expected": expected, "actual": actual})
        minimum = dict(rule.minimum_counts)
        if rule.associative_hatches:
            minimum.setdefault("HATCH", 1)
        for etype, required in minimum.items():
            if counts[etype] < required:
                findings.append({"code": "native_count_below_minimum", **location, "entity_type": etype,
                                 "expected_minimum": required, "actual": counts[etype],
                                 "observed_types": dict(counts)})
        for entity in entities:
            if rule.allowed_types and entity.dxftype() not in rule.allowed_types:
                findings.append({"code": "unexpected_entity_type", "layout": layout.name, **_location(entity),
                                 "allowed_types": rule.allowed_types})
            if rule.associative_hatches and entity.dxftype() == "HATCH":
                findings.extend(_hatch_findings(doc, entity, layout.name))

    for rule in rules.viewports:
        layout = layouts.get(rule.layout.casefold())
        selection = rule.model_dump(exclude_none=True)
        if layout is None or not layout.is_any_paperspace:
            findings.append({"code": "paperspace_layout_missing", "selector": selection})
            continue
        matched = False
        for viewport in layout.query("VIEWPORT"):
            vid = viewport.dxf.id
            if vid < 2 or (rule.viewport_id is not None and rule.viewport_id != vid):
                continue
            if rule.layer and viewport.dxf.layer.casefold() != rule.layer.casefold():
                continue
            matched = True
            try:
                actual_scale = float(viewport.get_scale())
                if not isfinite(actual_scale) or actual_scale <= 0:
                    actual_scale = None
            except (ArithmeticError, TypeError, ValueError):
                actual_scale = None
            actual_locked = bool(viewport.dxf.flags & const.VSF_VIEWPORT_ZOOM_LOCKING)
            location = {"layout": layout.name, "viewport_id": vid, **_location(viewport)}
            if observations is not None:
                observations["viewports"].append({**location, "scale": actual_scale, "locked": actual_locked})
            if rule.scale is not None and (actual_scale is None or not isclose(actual_scale, rule.scale, rel_tol=1e-8)):
                findings.append({"code": "viewport_scale", **location, "expected": rule.scale, "actual": actual_scale})
            if rule.locked is not None and rule.locked != actual_locked:
                findings.append({"code": "viewport_lock", **location, "expected": rule.locked, "actual": actual_locked})
        if not matched:
            findings.append({"code": "viewport_missing", "selector": selection})

    for layout in layouts.values():
        layer_kinds: dict[str, set[str]] = {}
        for rule in rules.layers:
            if rule.layout.casefold() == layout.name.casefold() and rule.forbidden_objects:
                layer_kinds.setdefault(rule.layer.casefold(), set()).update(rule.forbidden_objects)
        if layer_kinds or rules.forbidden_objects:
            findings.extend(_reference_findings(doc, layout, rules.forbidden_objects, layer_kinds))
    return findings


def project_editability_check(rules: EditabilityRules, binding: dict[str, Any],
                              dwg_entry: dict[str, Any] | None, *, libredwg_only: bool | None = None,
                              _required_reader: str | None = None,
                              _native_driver: dict[str, Any] | None = None) -> dict[str, Any]:
    """An unbound check uses the file reader. Only explicit native acceptance can opt out."""
    from cad_skill_core.cad_drivers.delivery_evidence import OFFLINE_ENGINE_DRIVERS

    evidence: dict[str, Any] = {"rules_sha256": binding["sha256"], "findings": [], "observations": {}}
    # Independent checks can recover with an alternate. Replaying delivery
    # evidence explicitly pins the exact previous reader.
    check = {
        "id": "project_editability", "title_zh": "项目 DWG 可编辑性规则",
        "category": "native_delivery", "required_for_tier": True, "applicable": True,
        "status": "pending_confirmation", "summary_zh": "待提供交付 DWG 和可验证的 DWG 回读。",
        "evidence": evidence, "missing_evidence": ["verified_dwg_readback"],
    }
    if dwg_entry is None:
        return check
    try:
        if libredwg_only is False and _native_driver is None:
            raise ValueError("Native readback requires a live, verified console selection")
        if _required_reader is not None:
            if (not libredwg_only or not isinstance(_required_reader, str)
                    or _required_reader not in OFFLINE_ENGINE_DRIVERS):
                raise ValueError("Invalid required DWG readback driver")
            evidence["required_readback_driver"] = OFFLINE_ENGINE_DRIVERS[_required_reader]
            evidence["required_readback_engine"] = _required_reader
        if not isinstance(dwg_entry, dict) or not dwg_entry.get("path") or not dwg_entry.get("sha256"):
            raise ValueError("delivered_dwg:invalid_binding")
        dwg = Path(dwg_entry["path"]).expanduser().resolve(strict=True)
        if dwg.suffix.lower() != ".dwg":
            raise ValueError("delivered_dwg:invalid_extension")
        current_rules, current_binding = load_project_rules(Path(binding["path"]))
        if current_binding["sha256"] != binding["sha256"] or current_rules != rules:
            raise ValueError("editability_rules:sha256_changed")
        with tempfile.TemporaryDirectory(prefix="cad-project-readback-") as temp:
            stage = Path(temp)
            snapshot = stage / "delivery.dwg"
            shutil.copyfile(dwg, snapshot)
            evidence["dwg_version"] = _validate_dwg_header(snapshot)
            digest = sha256_file(snapshot)
            if digest != str(dwg_entry["sha256"]).lower():
                raise ValueError("delivered_dwg:sha256_changed")
            evidence["delivered_dwg_sha256"] = digest
            out_dir = stage / "readback"
            options: dict[str, Any] = {} if libredwg_only is None else {"libredwg_only": libredwg_only}
            if _required_reader is not None:
                options["_required_reader"] = _required_reader
            if _native_driver is not None:
                from cad_skill_core.cad_drivers.delivery_evidence import readback_via_selected_console

                if libredwg_only is not False or _required_reader is not None:
                    raise ValueError("Conflicting readback drivers")
                evidence["native_console_driver"] = _native_driver.get("driver_id")
                result = readback_via_selected_console(snapshot, out_dir, _native_driver)
            else:
                result = convert_dwg_to_dxf_verified(snapshot, out_dir, **options)
            if not isinstance(result, dict):
                raise ValueError("Invalid DWG readback result")
            evidence["readback_driver"] = result.get("driver_id")
            if result.get("status") == "unavailable":
                evidence["error"] = result.get("message_zh") or result.get("error_code")
                return check
            driver = result.get("driver_id")
            engine = result.get("engine_id", driver)
            evidence["readback_engine"] = engine
            if (libredwg_only and result.get("status") == "succeeded"
                    and (not isinstance(engine, str) or engine not in OFFLINE_ENGINE_DRIVERS
                         or OFFLINE_ENGINE_DRIVERS[engine] != driver)):
                raise ValueError("Unexpected offline DWG readback driver or engine")
            if (_required_reader is not None and result.get("status") == "succeeded"
                    and (driver != evidence["required_readback_driver"] or engine != _required_reader)):
                raise ValueError("Unexpected DWG readback driver or engine for this delivery")
            if (result.get("status") != "succeeded" or not isinstance(driver, str)
                    or driver.strip().lower() in {"", "dxf-passthrough"} or not result.get("dxf_path")):
                raise ValueError(result.get("message_zh") or "DWG readback failed")
            readback = Path(result["dxf_path"]).resolve(strict=True)
            if readback.suffix.lower() != ".dxf" or not readback.is_relative_to(stage.resolve() / "readback"):
                raise ValueError("DWG readback must be a DXF inside the isolated readback directory")
            evidence["readback_dxf_sha256"] = sha256_file(readback)
            if _native_driver is not None and (
                driver != evidence["native_console_driver"] or result.get("readback_dwg_sha256") != digest
                or result.get("readback_dxf_sha256") != evidence["readback_dxf_sha256"]
            ):
                raise ValueError("Native readback binding changed")
            evidence["findings"] = inspect_editability(safe_readfile(readback), rules,
                                                        observations=evidence["observations"])
            if sha256_file(readback) != evidence["readback_dxf_sha256"]:
                raise ValueError("readback_dxf:sha256_changed")
            if sha256_file(dwg) != digest or sha256_file(snapshot) != digest:
                raise ValueError("delivered_dwg:sha256_changed")
            if sha256_file(Path(binding["path"])) != binding["sha256"]:
                raise ValueError("editability_rules:sha256_changed")
    except (OSError, TypeError, ValueError, KeyError, RuntimeError, ezdxf.DXFError) as exc:
        evidence["error"] = str(exc)
        check.update(status="failed", summary_zh="项目规则、DWG 文件绑定或回读核验失败。")
        return check
    issues = evidence["findings"]
    check.update(status="failed" if issues else "passed",
                 summary_zh=f"交付 DWG 回读检出 {len(issues)} 项项目规则违规。",
                 missing_evidence=["project_editability_conformance"] if issues else [])
    return check
