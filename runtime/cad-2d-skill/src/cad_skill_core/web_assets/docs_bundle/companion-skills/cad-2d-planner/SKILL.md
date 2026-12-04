---
name: cad-2d-planner
description: Use when project briefs, manuals, tables, or sample drawings must be turned into a validated 2D mechanical drawing plan or DrawingSpec before drafting (机械制图前期规划：项目书/任务书解析、尺寸三分类预检、缺失配合尺寸追问、主俯左三视图与剖视图方案规划). Do not use for 3D modeling or direct entity editing.
---

# CAD 2D Planner (`v2.14.1`)

Turn project documents or user requests into a traceable `drawing-spec.json` **before** any 2D mechanical geometry is generated. For revisions of an existing CAD file, plan a targeted local change against the authoritative drawing rather than reconstructing a full specification. Scope is strictly 2D mechanical planning (GB/T or ISO, millimetre, first-angle projection)—never introduce 3D modeling here.

## Companion reference resolution (portable across Repo, `~/.agents/skills`, and `~/.codex/skills`)

When resolving shared design docs, check the sibling `../cad-operations/references/` directory first (installed global layout) and fall back to `../../references/` (in-repository layout):
- Mechanical revision & comment planning: `../cad-operations/references/mechanical-revision-design.md` (or `../../references/mechanical-revision-design.md`)
- Comment ledger tracking: `../cad-operations/references/comment-ledger.md` (or `../../references/comment-ledger.md`)

## Planning contract for new or specification-driven drawings

1. Locate every supplied project brief, drawing manual, CSV/DOCX/PDF parameter table, sample drawing, and note relevant to the deliverable.
2. Run `cad_skill_core.documents.extract_sources` (or `cad-skill compile-spec <path> --out work/drawing-spec.json --json`) and retain each fragment's `id`, resolved `file`, `locator`, and `confidence`. Treat OCR text as lower-confidence evidence.
3. Classify every dimension into the runtime's 3-bucket provenance model (`Dimension.origin`):
   - `user_specified`: Explicitly stated in user documents or confirmed answers.
   - `derived`: Deterministically computed from standard formulas (e.g., gear pitch diameter $d = m \cdot z$).
   - `system_assumed`: Non-critical layout/envelope defaults disclosed transparently; **never** silently assume critical mating dimensions (bore diameter, keyway, bolt circle `PCD`, fit tolerance).
4. Populate `DrawingSpec` fields strictly from traced fragments:
   - `requirements.material` and every `technical_notes` entry must be a `SourcedText` object (`{"text": "45钢", "source_id": "src-mat"}`).
   - Every `parts_list` item requires a valid `source_id`. Bare strings are rejected by schema validation.
   - Plan the appropriate multi-view set in `requirements.views` (e.g., `["front"]` for thin symmetrical plates, `["front", "left"]` or `["section_front", "left"]` for rotational shafts/flanges/gears/caps, `["front", "top", "left"]` for brackets/housings/assemblies).
5. Classify unresolved critical facts in `validation.missing`, contradictory values in `validation.conflicts`, and non-critical defaults in `validation.assumptions`.
6. **Planning gate**: When critical or mating geometry is missing or conflicting, stop before drafting and ask the user once with the exact missing list. Never invent typical values or emit preliminary geometry while waiting.
7. Validate the saved `drawing-spec.json` before handing off to `cad-2d-geometry`:

```bash
cad-skill validate-spec path/to/drawing-spec.json
```

## Revision and editability planning

1. Use the user's designated or latest user-edited CAD file as the baseline (recording its SHA-256 hash), preserving all untouched entities, annotations, and layouts.
2. Missing upstream spec fields unrelated to the requested local edit do **not** block local revision. Only resolve ambiguities affecting the target geometry.
3. Record baseline hash, target handles/regions, acceptance post-conditions, and superseded comments in the revision ledger (`comment-ledger.md`). Hand off execution to `cad-revision-and-acceptance` or `cad-2d-geometry`.

## Example: Gating missing mating dimensions before drafting

Given `input/project.md`, line 3: `"圆柱齿轮零件图：模数 m=3，齿数 z=24；轮毂键槽与轴孔待定。"`:
- Derived: pitch diameter `d = 72 mm`, addendum diameter `da = 78 mm`.
- Missing mating dimensions: `bore_diameter_mm`, `face_width_mm`.

```json
{
  "schema_version": "1.0",
  "project": {"name": "圆柱齿轮", "drawing_type": "part"},
  "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
  "sheet": {"size": "A3", "orientation": "landscape", "scale": "1:1", "title_block_language": "zh"},
  "requirements": {"views": ["section_front", "left"]},
  "geometry": {
    "parameters": {"module_mm": 3.0, "teeth": 24, "pitch_diameter_mm": 72.0}
  },
  "dimensions": [
    {"kind": "outer_diameter", "value": 78.0, "orientation": "diameter", "origin": "derived", "source_id": "src-project-3"}
  ],
  "provenance": [{"id": "src-project-3", "file": "input/project.md", "locator": "lines 3-3", "confidence": 1.0}],
  "validation": {
    "missing": ["geometry.parameters.face_width_mm", "geometry.parameters.bore_diameter_mm"],
    "conflicts": [],
    "assumptions": ["A3 横幅、1:1 比例及主全剖+左视图采用项目默认配置"]
  }
}
```
