"""Minimum evidence for full-sheet mechanical redraws, independent of generated geometry."""
import re
import unicodedata
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class ReferenceChecklist(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    source: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    location: str = Field(min_length=1)
    visual_review: Literal["reviewed", "pending"]
    views: list[str] = Field(min_length=1)
    section_labels: list[str]
    minimum_dimensions: int = Field(ge=0)
    unresolved: list[str]


def _normalize(text):
    text = unicodedata.normalize("NFKC", text).upper()
    return re.sub(r"\s*[-‐‑–—−]\s*", "-", text).strip()


def _labels(space):
    for entity in space.query("TEXT MTEXT"):
        yield _normalize(entity.plain_text())


def _contains(labels, name):
    pattern = rf"(?<![A-Z0-9]){re.escape(_normalize(name))}(?![A-Z0-9])"
    return any(re.search(pattern, line) for line in labels)


def review_reference(payload, sources, spec, drawing, *, read_dxf):
    """Check the frozen output. A clean result does not prove geometric similarity."""
    try:
        ref = ReferenceChecklist.model_validate_json(payload)
    except ValidationError as error:
        return [f"Invalid reconstruction.json: {error.errors(include_input=False)[0]['loc']}"]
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
        original = read_dxf(source[1]).modelspace()
        minimum = max(minimum, len(original.query("DIMENSION")))
        for line in _labels(original):
            required.update(match[0] for match in re.finditer(
                r"(?<![A-Z0-9])([A-Z])-\1(?![A-Z0-9])", line
            ))
    output = drawing.modelspace()
    actual = len(output.query("DIMENSION"))
    if actual < minimum:
        errors.append(f"Native DIMENSION count {actual} below reference minimum {minimum}")
    labels = tuple(_labels(output))
    for name in sorted(required):
        if not _contains(labels, name):
            errors.append(f"Missing section label: {name}")
    return errors
