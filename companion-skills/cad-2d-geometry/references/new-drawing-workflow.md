# New 2D Mechanical Drawings (Single-View, Multi-View Orthographic & Sectional)

For cylindrical gear sections in parts and assemblies, first follow the [drawing and inspection procedure](../../../references/gear-sections.md). Count the actual section views in advance. Inspect both the generated DXF and the final DWG.

## 1. Reproducible specification-driven pipeline (`run_task`)

For new 2D part or assembly drawings (gears, stepped shafts, bearing caps, ribbed brackets, flanges, housings, or fixtures), run the top-level package pipeline on a task directory. It executes layout planning, deterministic DXF writing, native dimension/Ra/GD&T/BOM placement, collision auto-repair, reopen DXF audit, and verified SVG/PNG preview rendering:

```python
from pathlib import Path
from cad_skill_core.pipeline import PipelineOptions, run_task

result = run_task(Path(TASK_DIR), PipelineOptions(run_autocad=False))
```

CLI equivalents:

```bash
# Compile brief/table -> DrawingSpec, validate, or run full task directory
cad-skill compile-spec examples/project_brief.md --out work/drawing-spec.json --json
cad-skill validate-spec work/drawing-spec.json
cad-skill run ABSOLUTE_TASK_DIR --no-autocad
```

Place the validated `DrawingSpec` at `input/drawing-spec.json` or `work/drawing-spec.json`. Record its exact bytes and SHA-256 before running (`audit.json.provenance` verifies the input file is never mutated).

### Preflight layout & multi-view rules

1. Load the project standard via `from cad_skill_core.standards import load_standard, resolve_standard_profile_path` (`load_standard(resolve_standard_profile_path("gb-mechanical"))`) and run `plan_layout` as a feasibility preflight. If `LayoutOverflowError` is raised, report the required smaller scale (from `GB/T 14690` series) or larger sheet (`A2`/`A1`)—never monkeypatch standard margins, lineweights, or protected zones.
2. **Multi-view & sectional representation** (applicable to any mechanical part family, not limited to flanges):
   - Populate `requirements.views` with the required orthographic/sectional views (e.g., `["front", "top", "left"]` or `["section_front", "left"]`) and map each view's canonical entity indices in `geometry.view_entity_indices`.
   - Use `HatchEntity` (`layer="HATCH"`, `pattern="ANSI31"`) for cut material regions in full, half, or local sectional views; ribs cut longitudinally and fasteners/shafts in assemblies remain unhatched per `GB/T 4458.6`.
   - Enforce first-angle projection alignment (`长对正` X-aligned between `front` and `top`, `高平齐` Y-aligned between `front` and `left`, `宽相等` depth-matched between `top` and `left`).
3. **Current annotation & symbol mapping** (inspect `cad_skill_core.schema.models` if running against a custom version):
   - Use `Dimension` directly for linear (`horizontal`, `vertical`, `aligned`), **diameter (`orientation="diameter"`, auto-prefixed `⌀`)**, and **radius (`orientation="radius"`, auto-prefixed `R`)** dimensions, including `tolerance_upper` / `tolerance_lower` (e.g., `±0.05` or `+0.025/0`).
   - Use `SurfaceFinish` (`Ra`), `DatumSymbol` (`[A]`), and `GDTFrame` for GB/T 131 & GB/T 1182 geometric tolerances; use `requirements.material` (`SourcedText`) to populate the `180×56 mm` title-block material cell directly, and `parts_list` (`PartListItem`) for bottom-up assembly BOM tables.
   - Use `Annotation` / leader callouts for compound hole-pattern notes (e.g., `6×⌀12 均布于 ⌀150`) where multiplicity and PCD share one note.

## 2. Embedded programmatic caller (`cad_skill_core.geometry`)

Callers building an embedded DXF workflow without a task directory must use the exported package APIs directly rather than hand-crafting DXF text:

```python
import ezdxf
from cad_skill_core.geometry import save_dxf_deterministic, write_dxf
from cad_skill_core.layout.annotations import apply_annotations
from cad_skill_core.layout.plan import plan_layout
from cad_skill_core.rendering import render_preview
from cad_skill_core.schema.io import load_spec
from cad_skill_core.standards import load_standard, resolve_standard_profile_path
```

Sequence: `load_spec` + `load_standard(resolve_standard_profile_path("gb-mechanical"))` → resolve verified fonts (`cad_skill_core.fonts`) → `plan_layout` → `write_dxf` → `ezdxf.readfile` → `apply_annotations(doc, plan, spec, standard, fonts)` → `save_dxf_deterministic(doc, out_dxf)` → reopen & `doc.audit()` → `render_preview`.

## 3. Evidence & multi-view delivery handoff

Inspect the **reopened, published files** on disk (never in-memory pre-save objects):

1. Verify `audit.json` hashes (`spec_source` vs pre-run SHA-256, plus `canonical_spec`).
2. Reopen the published DXF, assert `len(doc.audit().errors) == 0` and `$INSUNITS == 4` (`mm`), and enumerate modelspace handles in file order.
3. Partition source-view handles using `spec.geometry.view_entity_indices` when multi-view / sectional views are present (producing ordered groups such as `view:front-source`, `view:top-source`, `view:left-source`, `view:section_front-source`), or a single `view:front-source` group (`first N` handles) for unchanged single-front-view generation. Partition all remaining handles into contiguous non-overlapping `sheet-annotation` runs by `(layer, dxftype)` so concatenating all group handle lists reproduces the exact modelspace handle sequence.
4. Hash the published SVG and PNG and record PNG pixel dimensions. Without native AutoCAD DWG/plot execution, report `status: "partial"` (`delivery`-tier DWG/PDF sign-off promotes to `"complete"`).

```json
{
  "schema": "GeometryDeliveryEvidence/v2",
  "scope": "2d",
  "status": "partial",
  "views_delivered": ["front", "top", "left"],
  "has_sectional_hatch": true,
  "task_dir": "absolute task path",
  "specification": {
    "authoritative_path": "absolute drawing-spec.json path",
    "authoritative_sha256": "64 lowercase hex characters",
    "canonical_path": "absolute canonical JSON path",
    "canonical_sha256": "64 lowercase hex characters",
    "authoritative_bytes_preserved": true
  },
  "dxf": {
    "path": "absolute published DXF path",
    "sha256": "64 lowercase hex characters",
    "units": "mm",
    "audit_errors": 0,
    "entity_counts": {"LINE": 1, "HATCH": 1, "DIMENSION": 1},
    "handles": ["every modelspace handle in file order"],
    "groups": [
      {
        "id": "view:front-source",
        "role": "view-source",
        "view": "front",
        "handles": ["mapped handles for front/section_front view"]
      },
      {
        "id": "view:left-source",
        "role": "view-source",
        "view": "left",
        "handles": ["mapped handles for left view (omit when single-view)"]
      },
      {
        "id": "annotation:1:FRAME:LWPOLYLINE",
        "role": "sheet-annotation",
        "handles": ["non-empty contiguous annotation run"]
      }
    ]
  },
  "previews": {
    "svg": {"path": "absolute SVG path", "sha256": "64 lowercase hex characters"},
    "png": {"path": "absolute PNG path", "sha256": "64 lowercase hex characters", "width_px": 1, "height_px": 1}
  },
  "outputs": ["every published artifact and audit/report path"]
}
```

*(Note: When an upstream caller explicitly requests `GeometryDeliveryEvidence/v1` for a single-front-view task, emit `"schema": "GeometryDeliveryEvidence/v1"` with `"role": "front-view-source"` and omit `views_delivered` / `has_sectional_hatch`.)*
