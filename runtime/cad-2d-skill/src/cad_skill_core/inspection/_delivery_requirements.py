"""Carry forward checks that a previous delivery of this same drawing required."""
from __future__ import annotations

from collections import Counter, OrderedDict
import hashlib
import json
import os
from pathlib import Path
import re
from threading import Lock
import time

from cad_skill_core.autocad.models import _reject_reparse_components
from cad_skill_core.revision.common import sha256_file

_recent_rules: OrderedDict[tuple[Path, Path, str], dict] = OrderedDict()
_cache_lock = Lock()
_POLICY_DOMAIN = "cad-local-project-requirements/v1"
_REQUIREMENTS = {
    "quality_rules": "图纸质量规则", "editability_rules": "可编辑性规则",
    "drawing_spec": "绘图规约", "sheet_frame": "图框", "dimension_baseline": "尺寸基线",
    "baseline_dxf": "修改基线", "reference_mapping": "样图对照表", "reference_dxf": "对照样图",
    "acceptance_checks": "交付附加检查", "discipline_checks": "专业图纸检查",
    "redraw_checklist": "整图转绘清单", "redraw_source": "整图转绘原件",
}


def _fingerprint(value, field=""):
    """Keep only comparison keys, check switches, minima and tolerances. No drawing labels."""
    if isinstance(value, dict):
        if field == "minimum_counts":
            return {_fingerprint(k): v for k, v in value.items()}
        return {k: _fingerprint(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_fingerprint(v, field) for v in value]
    if type(value) is bool or field in ("absolute_mm", "relative", "minimum_count"):
        return value
    return hashlib.sha256(json.dumps(value, allow_nan=False).encode("utf-8")).hexdigest()


def _spec_constraints(spec, inspection):
    """Retain engineering obligations, not the title, readiness or customer data."""
    def obj(value):
        return value if isinstance(value, dict) else {}

    quantities = Counter()

    def add(kind, item, count=1):
        token = json.dumps([kind, item], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        quantities[hashlib.sha256(token.encode("utf-8")).hexdigest()] += count

    raw = obj(spec)
    geometry = obj(raw.get("geometry"))
    params = obj(geometry.get("parameters"))
    contract = obj(params.get("sheet_contract", raw.get("sheet_contract")))
    requirements = obj(raw.get("requirements"))
    project = obj(raw.get("project"))
    for group, fields in (
        (raw, ("dimensions", "datums", "gdt_frames", "surface_finishes", "parts_list", "annotations")),
        (requirements, ("views", "technical_notes")),
        (geometry, ("entities", "profiles", "holes", "centerlines", "sections")),
        (params, ("feature_expectations",)), (contract, ("required_measurements",)),
    ):
        for key in fields:
            if isinstance(group.get(key), list):
                for item in group[key]:
                    add(key, item)
    if params.get("feature_expectations"):
        for key in ("width_mm", "height_mm", "thickness_mm", "origin_offset_mm"):
            if key in params:
                add(key, params[key])
    if params.get("projected_from_3d_file"):
        add("projection_from_model", params.get("section_mode", "none"))
    if params.get("reference_redraw"):
        add("reference_redraw", True)
    for key, mapping in (("indices", geometry.get("view_entity_indices")), ("handles", contract.get("views"))):
        for view, values in obj(mapping).items():
            if isinstance(values, list):
                for value in values:
                    add(key, (view, value))
    if isinstance(contract.get("features"), list):
        for feature in contract["features"]:
            if isinstance(feature, dict) and feature.get("kind"):
                count = feature.get("count", 1)
                if type(count) is int and count > 0:
                    add("feature", {k: v for k, v in feature.items() if k not in ("count", "id")}, count)
    for key, value in (
        ("border", contract.get("border")), ("projection", obj(raw.get("standard")).get("projection")),
        ("discipline", project.get("discipline", raw.get("discipline"))),
        ("drawing_type", project.get("drawing_type", raw.get("drawing_type"))),
        ("scale", obj(raw.get("sheet")).get("scale")), ("family", params.get("part_family")),
        ("material", requirements.get("material")),
    ):
        if value is not None:
            add(key, value)
    # A corrected wall value is checked by DFM. Deleting the parameter
    # or changing the drawing scope must not make the failure disappear.
    for group in (raw, params):
        for key in ("wall_thickness", "wall_thickness_mm"):
            if group.get(key) is not None:
                add("wall_input", True)
        for key in ("expected_topology", "expected_transformer_count", "voltage_levels"):
            if group.get(key) is not None:
                add(key, group[key])
        if group.get("verify_pid_netlist") is True:
            add("verify_pid_netlist", True)
    if inspection.get("housing"):
        add("housing", True)
    if obj(inspection.get("dfm")).get("status") in {"passed", "warnings", "failed", "pending_confirmation"}:
        add("mechanical_dfm", True)
    minimum, score = contract.get("minimum_dimensions"), contract.get("minimum_score")
    return {
        "minimum_counts": dict(quantities),
        "minimum_dimensions": minimum if type(minimum) is int and minimum >= 0 else 0,
        "minimum_score": score if type(score) in (int, float) and 0 <= score <= 100 else 0,
        "orthographic_check": params.get("orthographic_check") is not False,
    }


def _reference_requirements(workflow):
    """Pin the sample and comparison criteria, allowing a newly bound DXF revision."""
    from .workflow_records import read_object

    ref = workflow.get("reference", {})
    inputs = workflow.get("bindings", {})
    current = {}
    redraw = ref.get("reconstruction")
    if redraw:
        current["redraw_checklist"] = {
            "sha256": inputs.get("redraw_checklist", {}).get("sha256", hashlib.sha256(b"missing").hexdigest()),
            "constraints": redraw["constraints"],
        }
        if "redraw_source" in inputs and redraw["constraints"].get("source_sha256"):
            current["redraw_source"] = {"sha256": inputs["redraw_source"]["sha256"]}
    if ref.get("mapping_status", ref.get("status")) in (None, "not_applicable"):
        return current
    if "reference_dxf" in inputs:
        current["reference_dxf"] = {"sha256": inputs["reference_dxf"]["sha256"]}
    mapping = inputs.get("reference_mapping")
    # Even an incomplete request with a missing sample must still require
    # a comparison next time. No filename from an old report is opened.
    digest = hashlib.sha256(b"unresolved-reference").hexdigest()
    counts = Counter()
    if mapping:
        digest = mapping["sha256"]
        path = Path(mapping["path"])
        try:
            data = read_object(path)
            if sha256_file(path) != digest:
                raise ValueError("Reference mapping changed")
        except (OSError, ValueError, RuntimeError, RecursionError):
            data = {}  # review_drawing has already blocked invalid mappings
        for key, value in data.items():
            if key in ("current_sha256", "reference_sha256"):
                continue
            rows = value if key in ("parameters", "regions") and isinstance(value, list) else [value]
            for row in rows:
                text = json.dumps((key, row), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                counts[hashlib.sha256(text.encode("utf-8")).hexdigest()] += 1
    current["reference_mapping"] = {"sha256": digest, "constraints": {"minimum_counts": dict(counts)}}
    return current


def acceptance_controls(checks, *, gear_sections, post_conditions, visual, ledger,
                        revision_tolerance=None, region=None):
    """Keep explicit acceptance duties even when the first evaluation has no product."""
    rows = {row["id"]: row for row in checks}
    selected = {}
    counts = Counter()

    def retain(kind, value):
        text = json.dumps([kind, value], allow_nan=False, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
        counts[hashlib.sha256(text.encode("utf8")).hexdigest()] += 1

    if gear_sections is not None:
        selected["gear_sections"] = {"minimum_count": gear_sections}
    if visual:
        selected["visual_gate"] = True
    if revision_tolerance is not None:
        selected["modification_scope"] = {"absolute_mm": revision_tolerance}
    if region is not None:
        retain("authorized_region", list(region))
    for assertion in post_conditions:
        retain("post_condition", assertion.model_dump(mode="json", exclude={"label"}))

    drawing_set = rows["cross_drawing_set_consistency"]
    if drawing_set["required_for_tier"]:
        selected["require_drawing_set"] = True
        # Bind the requested measurement and its participants, not observed values
        # or drawing digests. Repairing a part should not change the design target.
        for param in drawing_set["evidence"].get("parameters", []):
            for member in param["members"]:
                retain("cross_drawing", (param["id"], param["expected"], param["tolerance"],
                                          member["drawing"], member["measure"], member["selector"]))
    if rows["comment_ledger_verification"]["required_for_tier"]:
        selected["require_comment_ledger"] = True
        if isinstance(ledger, dict) and isinstance(ledger.get("comments"), list):
            for comment in ledger["comments"]:
                if isinstance(comment, dict) and comment.get("id"):
                    retain("comment", (comment["id"], comment.get("checks"), comment.get("targets"),
                                       comment.get("manual_checks")))
    if counts:
        selected["minimum_counts"] = dict(counts)
    return selected


def requirement_scope(bindings, quality, project, *, spec=None, workflow=None, controls=None):
    current = {role: {"sha256": bindings[role]["sha256"]} for role in _REQUIREMENTS if role in bindings}
    workflow = workflow or {}
    current.update(_reference_requirements(workflow))
    # External drawings can have no spec. Keep the selected checks themselves
    # across revisions, never the prior pass/fail result or measured counts.
    disciplines = workflow.get("inspection", {}).get("disciplines") or {}
    if disciplines:
        scope = {name: True for name in disciplines}
        text = json.dumps(scope, sort_keys=True, separators=(",", ":"))
        current["discipline_checks"] = {
            "sha256": hashlib.sha256(text.encode("utf8")).hexdigest(), "constraints": scope,
        }
    if controls:
        text = json.dumps(controls, sort_keys=True, allow_nan=False, separators=(",", ":"))
        current["acceptance_checks"] = {
            "sha256": hashlib.sha256(text.encode("utf8")).hexdigest(), "constraints": controls,
        }
    if "drawing_spec" in current:
        current["drawing_spec"]["constraints"] = _spec_constraints(spec, workflow.get("inspection", {}))
    for role, rules in (("quality_rules", quality), ("editability_rules", project)):
        if rules is not None:
            settings = rules.model_dump(mode="json", by_alias=True, exclude_none=True)
            current[role]["constraints"] = _fingerprint(settings)
    return current


def _retains(old, new, name=""):
    """Allow added coverage and tighter tolerances. Never relax a bound check on a retry."""
    if name == "minimum_counts":
        return isinstance(new, dict) and all(new.get(k, 0) >= count for k, count in old.items())
    if name in ("minimum_count", "minimum_dimensions", "minimum_score"):
        return new >= old
    if name in ("relative", "absolute_mm"):
        return new <= old
    if isinstance(old, dict):
        # A new viewport selector must not narrow an old all-viewports condition.
        if name == "viewports" and any(old.get(k) != new.get(k) for k in ("layer", "layout", "viewport_id")):
            return False
        return isinstance(new, dict) and all(k in new and _retains(v, new[k], k) for k, v in old.items())
    if isinstance(old, list):
        if not isinstance(new, list):
            return False
        if name == "allowed_types":
            return set(new) <= set(old)
        if name in ("model_inner_border_mm", "model_titleblock_zone_mm"):
            return old == new
        return all(any(_retains(a, b, name) for b in new) for a in old)
    if isinstance(old, bool) and name not in ("locked", "visible", "plottable"):
        return not old or new is True
    return old == new


def _project_key(target: Path) -> str:
    """Track the source inside its project, not the replaceable DXF or export folder."""
    source = target.resolve(strict=True)
    directory = source.parent
    if directory.name.casefold() == "output":
        directory = directory.parent
        # run_task gives each retry a new, immutable filename inside the same
        # project. Only its reserved filename series shares a rule history.
        if re.fullmatch(r"drawing(?:-v[0-9]+)?\.dxf", source.name, flags=re.IGNORECASE):
            source = source.with_name("drawing.dxf")
            inputs = directory / "input"
            if os.path.lexists(inputs / "mcp-spec-binding.json"):
                # MCP regenerates the task directory too. Only the verified
                # local snapshot may group tasks from a common source spec.
                from .workflow_records import verified_source_snapshot

                scope, _ = verified_source_snapshot(inputs)
                return hashlib.sha256(("cad-mcp-delivery/v1/" + scope).encode("ascii")).hexdigest()
    st = directory.stat()
    created = getattr(st, "st_birthtime_ns", st.st_ctime_ns if os.name == "nt" else 0)
    identity = [os.path.normcase(str(source)), st.st_dev, st.st_ino, created]
    return hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()


def _project_history(key: str) -> dict:
    """Read signed, append-only constraints. No record is allowed to grant approval."""
    from cad_skill_core.cad_drivers.delivery_evidence import _record_status
    from .drawing_log import _directory
    from .workflow_records import read_object

    try:
        folder = _directory("project-rules", key[:2], create=False)
    except FileNotFoundError:
        return {}
    history = []
    for file in folder.iterdir():
        if not file.name.startswith(key[:32] + "-"):
            continue
        item = read_object(file)
        stamp = item.pop("stamp", None)
        if (item.get("project") != key or _record_status(item, stamp, domain=_POLICY_DOMAIN) != "valid"):
            raise ValueError("Invalid project rule history")
        history.append(item)
    required = {}
    for item in sorted(history, key=lambda r: r["time_ns"]):
        for role, selected in item["rules"].items():
            previous = required.get(role)
            if previous and previous != selected and not _retains(previous["constraints"], selected["constraints"]):
                # Concurrent reviewers cannot overwrite each other's stricter checks.
                if _retains(selected["constraints"], previous["constraints"]):
                    continue
                raise ValueError("Conflicting project rules")
            required[role] = selected
    return required


def _register_project_rules(key: str, rules: dict) -> None:
    """Publish one atomic record per distinct order, even when its first drawing fails."""
    from cad_skill_core.cad_drivers.delivery_evidence import _local_record
    from .drawing_log import _directory, _write

    item = {"project": key, "rules": rules, "time_ns": time.time_ns()}
    stamp = _local_record(item, domain=_POLICY_DOMAIN, create=True)
    if not stamp:
        raise ValueError("Cannot bind project rules to this profile")
    folder = _directory("project-rules", key[:2], create=True)
    tmp = _write(folder, "pending", dict(item, stamp=stamp))
    try:
        # Short Windows filenames. The full project digest and tag are
        # authenticated inside the record, never inferred from its filename.
        os.replace(tmp, folder / f"{key[:32]}-{stamp['payload_sha256'][:24]}.json")
    finally:
        tmp.unlink(missing_ok=True)


def current_project_rules(target: Path, requirements: dict) -> bool:
    """A newer order also invalidates downloads from an earlier acceptance task."""
    history = _project_history(_project_key(target))
    return history == requirements


def _prior(path, target, schema, untrusted):
    """Only read a nominated report, never a path embedded in its JSON."""
    if path is None:
        return {}
    path = Path(path).expanduser()
    try:
        _reject_reparse_components(path, "prior_requirements")
        if not path.is_file() or path.suffix.lower() != ".json":
            return {}
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if data.get("schema") == schema and data.get("tier") == "delivery":
            bound = data["bound_artifacts"]
            source = bound["target_dxf"]
            if Path(source["path"]) != target:
                return {}
            if data.get("delivery_allowed") is True or "local_acceptance_receipt" in data:
                from .unified_acceptance import _ACCEPTANCE_DOMAIN, _approval_body, _record_status
                try:
                    state = _record_status(_approval_body(data), data.get("local_acceptance_receipt"),
                                           domain=_ACCEPTANCE_DOMAIN)
                except (TypeError, ValueError, KeyError, AttributeError):
                    state = "invalid"
                if state in ("invalid", "changed", "missing"):
                    untrusted.append(path.name)
            previous = {k: {"sha256": bound[k]["sha256"]} for k in _REQUIREMENTS if k in bound}
            # Keep the original obligations even if the latest attempt omitted them.
            stored = data["checks_by_id"]["artifact_hash_freshness"]["evidence"].get("delivery_requirements", {})
        elif "bound_files" in data and ("local_delivery_receipt" in data or "delivery_requirements" in data
                                        or data.get("delivery_allowed") is True):
            source = data["bound_files"]["source_dxf"]
            if Path(source["path"]) != target:
                return {}
            from cad_skill_core.cad_drivers.delivery_evidence import _delivery_record_status

            if _delivery_record_status(data) in ("invalid", "changed", "missing"):
                untrusted.append(path.name)
            if data.get("delivery_allowed") is not True or data.get("artifact_role") != "formal_delivery":
                return {}
            previous = {}
            stored = data.get("delivery_requirements", {})
        else:
            return {}
        for role, item in stored.items():
            if role in _REQUIREMENTS and isinstance(item, dict) and re.fullmatch("[0-9a-f]{64}", str(item.get("sha256"))):
                previous[role] = item
        return previous
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError, RecursionError):
        # Invalid evidence is handled by the main freshness check. It never grants permission.
        return {}


def newest_receipt(target: Path, initial: Path) -> Path:
    """Resolve this drawing's own collision-safe replacements without opening unrelated files."""
    directory = initial.parent
    tag = hashlib.sha256(str(target).encode("utf-8")).hexdigest()[:8]
    stem = re.escape(f"{target.stem}-{tag}")
    pattern = re.compile(rf"(?:{stem}(?:-\d+)?\.delivery-evidence|delivery-evidence-v\d+)\.json", re.I)
    try:
        _reject_reparse_components(directory, "receipt_directory")
        if not directory.is_dir():
            return initial
        candidates = []
        for file in directory.iterdir():
            if pattern.fullmatch(file.name) and file.is_file() and not file.is_symlink():
                candidates.append((file.stat().st_mtime_ns, file))
    except (OSError, ValueError):
        return initial
    for _, file in sorted(candidates, reverse=True):
        try:
            _reject_reparse_components(file, "replacement_receipt")
            receipt = json.loads(file.read_text(encoding="utf-8-sig"))
            if (receipt.get("delivery_allowed") is True and receipt.get("artifact_role") == "formal_delivery"
                    and Path(receipt["bound_files"]["source_dxf"]["path"]) == target):
                return file
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            continue
    return initial


def remember_rule_files(target: Path, receipt: Path, digest: str, bindings: dict) -> None:
    """Only remember actual caller-approved paths, never the contents of private files."""
    files = {role: (Path(bindings[role]["path"]), bindings[role]["sha256"])
             for role in ("quality_rules", "editability_rules") if role in bindings}
    if files:
        with _cache_lock:
            _recent_rules[(target, receipt, digest)] = files
            while len(_recent_rules) > 64:
                _recent_rules.popitem(last=False)


def saved_rule_files(target: Path, receipt: Path | str) -> dict:
    """Saved JSON paths never authorize filesystem reads, even if a ruleset was renamed."""
    path = Path(receipt).expanduser()
    try:
        _reject_reparse_components(path, "saved_receipt")
        key = (target, path.resolve(strict=True), sha256_file(path))
    except (OSError, ValueError, RuntimeError):
        return {}
    with _cache_lock:
        candidates = _recent_rules.get(key, {})
    files = {}
    for role, (original, digest) in candidates.items():
        try:
            _reject_reparse_components(original, "saved_rule")
            if original.is_file() and sha256_file(original) == digest:
                files[role] = original
        except (OSError, ValueError, RuntimeError):
            continue
    return files


def enforce_requirements(*, target, bindings, quality, project, checks, records, schema, supersede, renewing,
                         spec=None, workflow=None, controls=None):
    """Bind the current run and refuse to forget checks merely by re-exporting a file."""
    current = requirement_scope(bindings, quality, project, spec=spec, workflow=workflow, controls=controls)
    row = next(c for c in checks if c["id"] == "artifact_hash_freshness")
    if controls:
        row["evidence"]["acceptance_controls"] = controls
    required = dict(current)
    changes = []
    untrusted = []
    prior = [(Path(path).name, _prior(path, target, schema, untrusted))
             for path in dict.fromkeys(records) if path is not None]
    try:
        key = _project_key(target)
        history = _project_history(key)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        history = {}
        key = None
    if history:
        prior.append(("project_rules", history))
    for record, previous in prior:
        for role, old in previous.items():
            new = current.get(role, {})
            if old["sha256"] == new.get("sha256"):
                continue
            if any(r["role"] == role and r["prior_sha256"] == old["sha256"] for r in changes):
                continue
            reason = "replacement" if new else "omitted"
            if new:
                try:
                    # A replacement baseline or frame has no independently
                    # proven equivalence. Keep the original reference bytes.
                    if not old.get("constraints") or not _retains(old["constraints"], new["constraints"]):
                        reason = "weakened_or_unverified"
                except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
                    reason = "weakened_or_unverified"
            allowed = reason == "replacement" and supersede
            changes.append({"role": role, "record": record, "prior_sha256": old["sha256"],
                            "current_sha256": new.get("sha256"), "change": reason, "allowed": bool(allowed)})
            if not allowed:
                required[role] = old
    row["evidence"]["delivery_requirements"] = required
    if key and not untrusted:
        # Retain a new independent duty even if this attempt already fails
        # a different obligation. Only an approved replacement may supersede
        # a previously selected rule of the same kind.
        blocked = {item["role"] for item in changes if not item["allowed"]}
        selected = {**history, **{name: rule for name, rule in current.items() if name not in blocked}}
        if selected and selected != history:
            try:
                _register_project_rules(key, selected)
                if _project_history(key) != selected:
                    key = None
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
                key = None
    if not key:
        row["status"] = "failed"
        row["missing_evidence"].append("intact_project_rule_history")
        row["summary_zh"] += " 无法核实本工程原有检查要求，已停止正式交付。"
    if renewing and untrusted:
        # Replacing the drawing is permitted. Silently replacing the previous
        # decision's rule set with an edited JSON assertion is not.
        row["status"] = "failed"
        row["evidence"]["untrusted_prior_receipts"] = untrusted
        row["missing_evidence"].append("intact_prior_requirements")
        row["summary_zh"] += " 上次验收凭据本身已更改，无法确认原项目约束。请核对原记录再重新验收。"
    if changes:
        row["evidence"]["requirement_changes"] = changes
        for item in changes:
            new_sha = (item["current_sha256"] or "未提供")[:12]
            row["summary_zh"] += f" {_REQUIREMENTS[item['role']]}摘要已变（{item['prior_sha256'][:12]} → {new_sha}）。"
            if not item["allowed"]:
                row["status"] = "failed"
                row["missing_evidence"].append("retained_requirement:" + item["role"])
        if not all(item["allowed"] for item in changes):
            row["summary_zh"] += " 请保留原有必检项。更换输入后须显式重新验收，不得省略或放宽原规则。"
    return required
