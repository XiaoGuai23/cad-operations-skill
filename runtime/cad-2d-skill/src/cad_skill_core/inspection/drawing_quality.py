"""Opt-in drawing checks on the same read-only DXF used by unified acceptance."""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import re
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator, model_validator

from cad_skill_core.cad_drivers.roundtrip import _duplicate_handle_issue
from cad_skill_core.fonts.dxf_text import dxf_text_issues, visible_dxf_text
from cad_skill_core.inspection.legacy_audit import LegacyAuditIssue, _DOC_UNIT_TO_MM
from cad_skill_core.inspection.project_editability import (
    EditabilityRules, LayerRule, Name, Rule, ViewportRule, _layer, inspect_editability, read_bound_rules,
)


class DimensionRules(Rule):
    absolute_mm: Annotated[float, Field(ge=0)]
    relative: Annotated[float, Field(ge=0)]
    minimum_count: Annotated[int, Field(ge=0)] = 0


_PLACEHOLDER = re.compile(r"^(?:[-—–_?？…./\s]+|待定|待填|未填写|暂无|N/?A|TBD)$", re.I)


class TitleField(Rule):
    label: Name
    value: Name | None = None
    layout: Name = "Model"
    layer: Name | None = None

    @field_validator("value")
    @classmethod
    def require_real_value(cls, value):
        if value and _PLACEHOLDER.fullmatch(value):
            raise ValueError("An expected title field value cannot be a placeholder")
        return value


Box = Annotated[list[float], Field(min_length=4, max_length=4)]


class DrawingQualityRules(Rule):
    schema_id: Literal["cad-drawing-quality/v1"] = Field(alias="schema")
    dimensions: DimensionRules | None = None
    require_declared_layers: bool = False
    reject_duplicate_handles: bool = False
    reject_damaged_text: bool = False
    require_glyph_coverage: bool = False
    layers: list[LayerRule] = Field(default_factory=list)
    viewports: list[ViewportRule] = Field(default_factory=list)
    reject_duplicates_on: list[Name] = Field(default_factory=list)
    reject_gaps_on: list[Name] = Field(default_factory=list)
    inner_border_mm: Box | None = Field(default=None, alias="model_inner_border_mm")
    titleblock_zone_mm: Box | None = Field(default=None, alias="model_titleblock_zone_mm")
    visual_gate: bool = False
    required_title_fields: list[TitleField] = Field(default_factory=list)
    pdf_page_count: Annotated[int, Field(ge=1)] | None = None

    @field_validator("inner_border_mm", "titleblock_zone_mm")
    @classmethod
    def require_positive_area(cls, box):
        if box is not None and (box[0] >= box[2] or box[1] >= box[3]):
            raise ValueError("Expected [xmin, ymin, xmax, ymax] with positive area")
        return box

    @model_validator(mode="after")
    def require_check(self):
        if not any(v for k, v in self if k != "schema_id"):
            raise ValueError("Specify at least one drawing quality rule")
        return self

    @property
    def needs_visual_gate(self) -> bool:
        return bool(self.visual_gate or self.inner_border_mm or self.titleblock_zone_mm)


def load_quality_rules(path: Path) -> tuple[DrawingQualityRules, dict[str, Any]]:
    payload, binding = read_bound_rules(path, label="Drawing quality rules")
    return DrawingQualityRules.model_validate(payload), binding


def _check_model_topology(doc, rules, issues, findings, pending, observations):
    selections = {
        "DUPLICATE_OVERLAPPING_ENTITY": {name.casefold() for name in rules.reject_duplicates_on},
        "OPEN_CONTOUR_GAP": {name.casefold() for name in rules.reject_gaps_on},
    }
    requested = set.union(*selections.values())
    if not requested:
        return
    counts = Counter(_layer(e).casefold() for e in doc.modelspace())
    observations["model_layer_counts"] = {k: counts[k] for k in sorted(requested)}
    for name in sorted(requested):
        if name not in doc.layers or not counts[name]:
            findings.append({"code": "missing_model_geometry_layer", "layout": "Model", "layer": name})
    for issue in issues:
        if not selections.get(issue.code):
            continue
        entities = [doc.entitydb.get(h) for h in issue.handles]
        layers = sorted({_layer(e) for e in entities if e is not None})
        # A connection to a different trade is not proof of a gap in a cutting contour.
        if layers and all(k.casefold() in selections[issue.code] for k in layers):
            findings.append({**issue.to_dict(), "layout": "Model", "layers": layers})
    if rules.reject_duplicates_on:
        from cad_skill_core.inspection.duplicate_contours import check_duplicate_contours

        check_duplicate_contours(doc.modelspace(), selections["DUPLICATE_OVERLAPPING_ENTITY"], findings, pending)


def _title_value(field, text, tag):
    if tag:
        from cad_skill_core.fonts.dxf_text import decode_dxf_text

        return text.strip() if decode_dxf_text(tag).casefold() == field.label.casefold() else None
    match = re.fullmatch(re.escape(field.label) + r"(?:\s*[:：]\s*|\s+)(.*)", text.strip(), re.I | re.S)
    return match.group(1).strip() if match else None


def _inspect_labels_and_layers(doc, rules, findings, pending, observations):
    from cad_skill_core.inspection.sheet_labels import iter_sheet_entities, title_anchors_mm

    fields = rules.required_title_fields
    audit_all = rules.require_declared_layers or rules.reject_damaged_text
    if not (audit_all or fields):
        return
    matches: list[list[dict[str, Any]]] = [[] for _ in fields]
    excluded: list[list[dict[str, Any]]] = [[] for _ in fields]
    layouts = {field.layout.casefold() for field in fields}
    for entity, at, matrix in iter_sheet_entities(doc, title_layouts=layouts, audit_all=audit_all):
        layer = at["layer"]
        if rules.require_declared_layers and layer not in doc.layers:
            findings.append({"code": "undeclared_layer", **at})
        kind = entity.dxftype()
        if kind not in {"TEXT", "MTEXT", "ATTRIB", "ATTDEF", "DIMENSION"}:
            continue
        layout = at["layout"].casefold()
        title_candidate = layout in layouts and kind != "DIMENSION"
        if kind == "ATTDEF":
            # A definition is only printed as a value when constant and placed in a block.
            title_candidate = title_candidate and entity.is_const and len(at["instance_path"]) > 1
        if not (rules.reject_damaged_text or title_candidate):
            continue
        text = visible_dxf_text(entity)
        if rules.reject_damaged_text:
            for code in dxf_text_issues(entity):
                bucket = pending if code.startswith("ambiguous_") else findings
                bucket.append({"code": code, **at, "text": text[:120].encode("utf8", "replace").decode("utf8")})
        if not title_candidate:
            continue
        tag = str(entity.dxf.tag) if kind in {"ATTRIB", "ATTDEF"} else ""
        for i, field in enumerate(fields):
            if field.layout.casefold() != layout or (field.layer and field.layer.casefold() != layer.casefold()):
                continue
            value = _title_value(field, text, tag)
            if value is None:
                continue
            if matrix is None:
                excluded[i].append({**at, "reason": "not_plottable_title"})
                continue
            hit = {**at, "value": value}
            if layout == "model" and rules.titleblock_zone_mm:
                factor = _DOC_UNIT_TO_MM.get(int(doc.units))
                if factor is None:
                    excluded[i].append({**at, "reason": "unknown_drawing_units"})
                    continue
                anchors = title_anchors_mm(entity, matrix, factor)
                hit["anchors_mm"] = anchors
                x0, y0, x1, y1 = rules.titleblock_zone_mm
                if not all(x0 <= x <= x1 and y0 <= y <= y1 for x, y in anchors):
                    excluded[i].append({**hit, "reason": "outside_titleblock_zone"})
                    continue
            matches[i].append(hit)
    if fields:
        observations["title_fields"] = []
    for field, hits, rejected in zip(fields, matches, excluded):
        row = {"selector": field.model_dump(exclude_none=True), "matches": hits}
        if rejected:
            row["excluded"] = rejected
        observations["title_fields"].append(row)
        if any(r["reason"] == "unknown_drawing_units" for r in rejected):
            pending.append({"code": "unknown_drawing_units", **row})
        elif not hits or any(not h["value"] or _PLACEHOLDER.fullmatch(h["value"]) for h in hits):
            findings.append({"code": "missing_title_field_value", **row})
        elif field.value is not None and any(h["value"] != field.value for h in hits):
            findings.append({"code": "unexpected_title_field_value", **row})
        elif len({h["value"] for h in hits}) != 1:
            pending.append({"code": "ambiguous_title_field", **row})


def drawing_quality_check(
    doc, rules: DrawingQualityRules, binding: dict[str, Any], target: dict[str, Any],
    *, issues: tuple[LegacyAuditIssue, ...], dimension_observations: list[dict[str, Any]],
    dimension_issues: list[dict[str, Any]], unverifiable: list[dict[str, Any]],
    visual: dict[str, Any] | None, formal: dict[str, Any],
    visual_check_id: str = "visual_containment_gate",
) -> dict[str, Any]:
    """Keep order-specific failures separate from legacy defaults and unavailable evidence."""
    findings: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    observations: dict[str, Any] = {"insunits": int(doc.units)}
    if rules.dimensions:
        observations["dimensions"] = dimension_observations
        required = rules.dimensions.minimum_count
        if len(dimension_observations) < required:
            findings.append({"code": "native_dimension_count_below_minimum", "layout": "Model",
                             "minimum": required, "actual": len(dimension_observations)})
        if doc.units not in _DOC_UNIT_TO_MM:
            pending.append({"code": "unknown_drawing_units"})
        findings.extend({"layout": "Model", **item} for item in dimension_issues)
        for dim in dimension_observations:
            if "label_conflict" in dim:
                findings.append({"code": "dimension_label_conflict", "layout": "Model", "handle": dim["handle"],
                                 "text_handles": dim["text_handles"], **dim["label_conflict"]})
        pending.extend({"layout": "Model", **item} for item in unverifiable)
    if rules.reject_duplicate_handles:
        duplicate = _duplicate_handle_issue(Path(target["path"]))
        if duplicate is not None:
            findings.append({"code": duplicate.code, **duplicate.details})
    if rules.layers or rules.viewports:
        selectors = EditabilityRules(schema="cad-project-editability/v1", layers=rules.layers, viewports=rules.viewports)
        findings.extend(inspect_editability(doc, selectors, observations=observations))
    _check_model_topology(doc, rules, issues, findings, pending, observations)
    _inspect_labels_and_layers(doc, rules, findings, pending, observations)
    if rules.require_glyph_coverage:
        from cad_skill_core.fonts.style_map import inspect_glyph_coverage

        coverage = inspect_glyph_coverage(doc)
        observations["font_styles"] = coverage["observations"]
        findings.extend(coverage["findings"])
        pending.extend(coverage["pending"])
    if rules.needs_visual_gate:
        if not visual:
            pending.append({"code": "visual_gate_unavailable"})
        else:
            observations["visual_gate"] = {
                key: visual.get(key) for key in ("passed", "violation_count", "inner_border_mm", "titleblock_zone_mm")
            }
            if not visual.get("passed"):
                findings.append({"code": "visual_containment_violations", "check_id": visual_check_id})
    if rules.pdf_page_count is not None:
        files = formal["evidence"].get("bound_files") or {}
        actual = (files.get("delivered_pdf") or {}).get("page_count")
        if formal["status"] != "passed" or type(actual) is not int:
            pending.append({"code": "verified_pdf_page_count"})
        else:
            observations["pdf_page_count"] = actual
            if rules.pdf_page_count != actual:
                findings.append({"code": "pdf_page_count", "expected": rules.pdf_page_count, "actual": actual})
    status = "failed" if findings else ("pending_confirmation" if pending else "passed")
    missing = (["project_quality_compliance"] if findings else []) + list(dict.fromkeys(p["code"] for p in pending))
    return {
        "id": "drawing_quality", "category": "drawing_quality", "title_zh": "项目图纸质量规则",
        "required_for_tier": True, "applicable": True, "status": status,
        "summary_zh": f"项目规则检查发现 {len(findings)} 项不符，{len(pending)} 项待确认。",
        "evidence": {
            "rules_sha256": binding["sha256"], "target_sha256": target["sha256"],
            "rules": rules.model_dump(by_alias=True, exclude_defaults=True, exclude_none=True),
            "findings": findings, "pending": pending, "observations": observations,
        },
        "missing_evidence": missing,
    }
