"""Minimum evidence for full-sheet mechanical redraws, independent of generated geometry."""
import hashlib
import json
import re
import unicodedata
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError


TRACE_APPID = "CAD_SKILL_REFERENCE_TRACE"


def is_trace_draft(drawing):
    """Detect the persistent marker and unmarked 2.17.4 trace-only exports."""
    if TRACE_APPID in drawing.appids:
        return True
    layers = {"VECTOR", "DASHED_SOURCE", "SCAN_ESTIMATE"}
    return (all(name in drawing.layers for name in layers) and "SOURCE_DASH" in drawing.linetypes
            and any(e.dxf.layer.upper() in layers and e.dxftype() in {"ARC", "CIRCLE", "LINE", "SPLINE"}
                    for e in drawing.modelspace()))


class ReferenceChecklist(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    source: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    location: str = Field(min_length=1)
    visual_review: Literal["reviewed", "pending"]
    page_views: dict[str, list[str]] | None = None
    views: list[str] = Field(min_length=1)
    section_labels: list[str]
    minimum_dimensions: int = Field(ge=0)
    unresolved: list[str]


def _normalize(text):
    text = unicodedata.normalize("NFKC", text).upper()
    return re.sub(r"\s*[-‐‑–—−]\s*", "-", text).strip()


def plot_filter(drawing):
    """Check top-level output and dimension text against a single layer snapshot."""
    # DXF permits entities on undeclared layers with default display settings.
    # Locked layers still plot. Layer 0 in a dimension block inherits its owner.
    hidden = {"defpoints"}
    hidden.update(layer.dxf.name.casefold() for layer in drawing.layers
                  if layer.is_off() or layer.is_frozen() or not layer.dxf.plot or layer.transparency >= 1)

    def visible(entity, parent="0"):
        layer = entity.dxf.layer
        return ((parent if layer == "0" else layer).casefold() not in hidden
                and not entity.dxf.get("invisible", 0) and entity.transparency < 1)

    def printable(entity, parent="0"):
        if not visible(entity, parent):
            return False
        if entity.dxftype() not in {"DIMENSION", "ARC_DIMENSION", "LARGE_RADIAL_DIMENSION"}:
            return True
        # A whitespace override suppresses the label even if a stale display
        # block still contains text. An empty override requests the actual size.
        override = entity.dxf.get("text", "")
        if override and not override.strip():
            return False
        block = drawing.blocks.get(entity.dxf.get("geometry", "") or "")
        return block is not None and any(
            child.dxftype() in {"TEXT", "MTEXT"} and visible(child, entity.dxf.layer)
            and child.plain_text().strip() for child in block
        )

    return printable


def _labels(space, printable=None):
    for entity in space.query("TEXT MTEXT"):
        if printable is None or printable(entity):
            yield _normalize(entity.plain_text())


def _contains(labels, name):
    pattern = rf"(?<![A-Z0-9]){re.escape(_normalize(name))}(?![A-Z0-9])"
    return any(re.search(pattern, line) for line in labels)


def parse_checklist(payload):
    def unique(pairs):
        result = {}
        for field, value in pairs:
            if field in result:
                raise ValueError("Duplicate checklist property")
            result[field] = value
        return result

    return ReferenceChecklist.model_validate(json.loads(payload, object_pairs_hook=unique))


def checklist_scope(ref, pages=None):
    """Bind specific drawing obligations without storing names or unresolved notes."""
    items = [("view", item) for item in ref.views]
    items.extend(("page_view", (page, view)) for page, views in (ref.page_views or {}).items() for view in views)
    items.extend(("section", _normalize(label)) for label in ref.section_labels)
    # Keep the declared views, sections and dimension count even on a
    # failed upload. Only a verified original may pin the source and page.
    if pages is not None:
        items.extend(("page", page) for page in pages)
    if pages == []:
        items.append(("location", ref.location))
    return {
        "required": True,
        **({"source_sha256": ref.sha256} if pages is not None else {}),
        "minimum_dimensions": ref.minimum_dimensions,
        "minimum_counts": {hashlib.sha256(json.dumps(item).encode()).hexdigest(): 1 for item in items},
    }


def review_reference(payload, sources, spec, drawing, *, read_dxf):
    """Check the frozen output. A clean result does not prove geometric similarity."""
    try:
        ref = parse_checklist(payload)
    except ValidationError as error:
        return [f"Invalid reconstruction.json: {error.errors(include_input=False)[0]['loc']}"]
    except (TypeError, ValueError, RecursionError):
        return ["Invalid reconstruction.json"]
    source = sources.get(ref.source)
    if source is None or source[0] != ref.sha256:
        return ["Reference file missing or SHA-256 changed. Rebuild the source checklist."]
    errors = []
    if ref.visual_review != "reviewed" or ref.unresolved:
        errors.append("Source review incomplete: " + ", ".join(ref.unresolved))
    for view in ref.views:
        if (not view.strip() or view not in spec.requirements.views
                or not spec.geometry.view_entity_indices.get(view)):
            errors.append(f"Missing view or entity mapping: {view}")
    minimum = ref.minimum_dimensions
    required = {_normalize(label) for label in ref.section_labels}
    if "" in required:
        errors.append("Empty section label")
        required.discard("")
    if ref.source.lower().endswith(".dxf"):
        document = read_dxf(source[1])
        if is_trace_draft(document):
            errors.append("A paper trace cannot replace the original reference file")
        original = document.modelspace()
        # The source sets a floor even if its author hid some layers.
        minimum = max(minimum, len(original.query("DIMENSION")))
        for line in _labels(original):
            required.update(match[0] for match in re.finditer(
                r"(?<![A-Z0-9])([A-Z])-\1(?![A-Z0-9])", line
            ))
    if drawing is None:
        return errors
    output = drawing.modelspace()
    printable = plot_filter(drawing)
    entities = list(output)
    for view in ref.views:
        indices = spec.geometry.view_entity_indices.get(view, ())
        if any(not 0 <= i < len(entities) or not printable(entities[i]) for i in indices):
            errors.append(f"Missing or non-printing entity in view: {view}")
    actual = sum(1 for entity in output.query("DIMENSION") if printable(entity))
    if actual < minimum:
        errors.append(f"Native DIMENSION count {actual} below reference minimum {minimum}")
    labels = tuple(_labels(output, printable))
    for name in sorted(required):
        if not _contains(labels, name):
            errors.append(f"Missing section label: {name}")
    return errors
