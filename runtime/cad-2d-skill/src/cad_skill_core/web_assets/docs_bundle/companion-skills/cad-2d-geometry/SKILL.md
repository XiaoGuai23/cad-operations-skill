---
name: cad-2d-geometry
description: Use when generating or verifying 2D mechanical CAD drawings—orthographic multi-views (front/top/left), full/half/local sectional views with HATCH, native linear/diameter/radius/tolerance dimensions, Ra/GD&T symbols, BOM tables, and deterministic DXF output (机械制图二维几何生成：主俯左三视图、剖视图剖面线、尺寸公差标注、粗糙度形位公差、装配明细表与 DXF 核验). Route pure spec planning to cad-2d-planner, GB/T layer/sheet rules to cad-gb-standard, font/symbol garbling to cad-font-annotation, and 3D/civil/electrical/WWTP tasks to cad-operations.
---

# CAD 2D Geometry (`v2.14.0`)

Build and verify explicit 2D mechanical CAD deliverables (single-view plates, rotational shaft/gear/cap section views, 3-view brackets/housings, and multi-part assemblies with BOM tables). Revise authoritative existing CAD drawings locally by default; generate new drawings only from a validated `DrawingSpec` or `FeatureGraphSpec`.

## Choose the route (portable companion paths)

Resolve shared references from `../cad-operations/references/` when installed globally (`~/.agents/skills`) or `../../references/` inside the Git repository:

- **New 2D mechanical drawing (single-view, multi-view orthographic, or sectional):** read [new-drawing workflow](references/new-drawing-workflow.md) for current runtime APIs (`run_task`, `write_dxf`, `save_dxf_deterministic`), runtime capability discovery, and multi-view `GeometryDeliveryEvidence` handoff.
- **Existing drawing surgical or batch (`modify_where`) revision:** follow the preservation contract below and coordinate with `../cad-revision-and-acceptance/SKILL.md` plus `../cad-operations/references/revision-tools.md` (repo: `../../references/revision-tools.md`).
- **GB/T sheet borders, 2:1 lineweights, ACI colors & `180×56` title block:** activate `../cad-gb-standard/SKILL.md`.
- **SHX BigFont (`gbenor`/`gbcbig`), `FangSong`, `%%c`, `⌀/Φ/Ø` & glyph verification:** activate `../cad-font-annotation/SKILL.md`.
- **Environment, round-trip & neighboring-change checks:** read `../cad-operations/references/review-and-environment.md` (repo: `../../references/review-and-environment.md`) and `../cad-operations/references/drawing-comparison-and-edits.md` (repo: `../../references/drawing-comparison-and-edits.md`).

## Runtime capability check (prevent doc/runtime drift)

Never hardcode assumptions from older runtime versions. Query the installed `cad_skill_core` package (`cad_skill_core.__version__`, `Dimension.model_fields`, `DrawingSpec.model_fields`) when unsure:
- **Supported in `cad_skill_core >= 2.14.0`**:
  - Package-level exports: `from cad_skill_core.geometry import write_dxf, save_dxf_deterministic, Bounds, GenerationResult`.
  - Multi-view & sectional geometry: `requirements.views` (`front`, `top`, `left`, `right`, `section_front`, etc.), `geometry.sections`, `HatchEntity` (`ANSI31` section hatching), and `geometry.view_entity_indices` mapping each view name to its canonical entity indices while enforcing first-angle projection alignment (`长对正、高平齐、宽相等`).
  - Rich native annotations: `Dimension` supports `orientation` in `{"horizontal", "vertical", "aligned", "diameter", "radius"}`, `prefix`/`suffix`, symmetric/asymmetric `tolerance_upper` & `tolerance_lower`, and 3-bucket `origin`; `DrawingSpec` also supports vector `surface_finishes` (`Ra`), `datums` (`[A]/[B]`), `gdt_frames`, `parts_list` BOM tables, and gridded `180×56 mm` title blocks with material cells.
  - Multiplicity callouts (e.g., `6×⌀12 EQ SP ON ⌀150 PCD`) remain best represented via dedicated hole-leader callouts / `Annotation` records so PCD and hole count stay explicitly linked.

## Existing drawing: preserve the authoritative baseline

1. Start from the user's designated or latest user-edited CAD file, recording its SHA-256 hash and `.cad-checkpoints` snapshot before mutating anything.
2. Modify only authorized target handles or `modify_where` predicates. Never overwrite newer user geometry or layout by re-running an older spec generator.
3. Preserve native `DIMENSION`, `LEADER`, and `HATCH` semantics when resizing or translating features; enforce `compare_untouched` so out-of-scope entities have zero drift.
4. Re-open the saved DXF, run `doc.audit()`, render matched before/after previews (`preview`), and verify post-conditions (`cad-skill acceptance` / `cad_score_drawing`).

## Boundaries

- Strictly 2D mechanical geometry—delegate 3D `.step`/`.glb` modeling and 3D→2D projection to `cad-operations`.
- Never invent missing mating dimensions, fits, tolerances, or materials; gate through `cad-2d-planner` when critical parameters are absent.
- Structural DXF verification proves reopenable geometry and zero collisions, whereas native AutoCAD/ZWCAD grip associativity and DWG/PDF plot sign-off require `delivery`-tier native verification (`pending_confirmation` until run).
