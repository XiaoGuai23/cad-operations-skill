---
name: cad-operations
description: Unified local CAD operations skill for creating, editing, validating, and exporting CAD deliverables. Use when the user asks for CAD/DWG/DXF/PDF/SVG/PNG drafting, AutoCAD/Core Console, FreeCAD/FreeCAD MCP, SolidWorks/SolidWorks MCP/COM/VBA/C# automation, SLDPRT/SLDASM/STEP/STL files, electrical main single-line diagrams/电气主接线图/一次接线图/SLD, pavement structure drawings/路面结构图, civil & highway bridge engineering calculations and drawings/桥梁总体布置图/T梁构造图/预应力钢束图/桥墩桥台构造图/影响线与内力包络图, or any local CAD workflow that should use installed CAD tools, scripts, and MCP assets.
---

# CAD Operations

Use the narrowest reproducible workflow for the requested CAD task. For revisions,
edit the current authoritative drawing; for new drawings use a validated spec.

## Create a drawing or model

| Requested deliverable | Workflow |
| --- | --- |
| Mechanical 2D part or assembly drawing from a brief or dimensions | Use the companion [2D mechanical skill](companion-skills/cad-2d-geometry/SKILL.md) for orthographic views, sections, dimensions and parts lists. For a new DXF, follow its [specification-driven workflow](companion-skills/cad-2d-geometry/references/new-drawing-workflow.md). For custom plates, see `custom-profile` / `FeatureGraphSpec` in the [runtime guide](references/mcp-server-guide.md). |
| 3D model, projected views or native SolidWorks deliverable | Use [3D generation commands](references/command-examples.md) for supported parametric models and STEP, STL or GLB exports. For native parts, assemblies, drawings and rebuild checks, use the [SolidWorks workflow](references/solidworks-mcp.md). |
| Electrical single-line diagram | Use voltage levels, bus arrangements and feeders to [draw and audit an SLD](references/electrical-main-sld.md). |
| Road pavement section | Use layer materials and thicknesses to [draw the pavement section](references/pavement-structure-cad.md). |
| Highway bridge calculation, drawing set or report | Use the [bridge workflow](references/civil-bridge-engineering.md) for T-girder calculations, FEM comparisons, tendon checks, change-impact reports, the 22-sheet A3 set, Word report and figures. |

## Revise, verify or learn from existing files

| Requested outcome | Workflow |
| --- | --- |
| Apply comments to the current drawing | Use the [revision method](references/mechanical-revision-design.md) and [edit commands](references/revision-tools.md) for annotations, splitting and targeted changes. Use [contour and dimension operations](references/circular-and-dimension-link.md) for arcs, closed profiles or explicit dimension driving and sync. Track active requirements across revisions with the [comment ledger](references/comment-ledger.md). |
| Inspect or compare drawings | For legacy DXF audit and cleanup, use the [runtime guide](references/mcp-server-guide.md). For baseline and result views use [local review](references/review-and-environment.md). For sample comparisons and shared dimensions across a drawing set, use [comparison tools](references/drawing-comparison-and-edits.md). |
| Verify a delivery | Use [tiered acceptance](references/unified-acceptance-and-delivery.md) for routine revision checks or formal DWG/PDF evidence covering reopen, editability, DXF readback and independent PDF replot. |
| Reuse a project convention, template or correction | Use [project learning](references/learning-and-preferences.md) for scoped preferences and regression cases. Use [template commands](references/command-examples.md) to extract DXF or Word styles. |

## Run or integrate the workflow

Use the [command examples](references/command-examples.md) or the scripts in `scripts/` for local execution. For agent integration over stdio or HTTP and interactive selection in Web Studio, read the [MCP and Studio guide](references/mcp-server-guide.md). For native editing, conversion or plotting, check the [AutoCAD / FreeCAD workflow](references/autocad-freecad.md) and [local driver and MCP setup](references/local-cad-environment.md).

## Preserve the baseline

- Select the user's designated/latest edited CAD or the last verified delivery;
  check its relation to comments instead of selecting by timestamp alone.
- Preserve a copy and hash. Edit locally and export from that revision; an old
  generator must not overwrite newer geometry or layout. Mark stale specs.
- Prefer native DWG editing. Use DXF interchange when appropriate and verify
  conversion preservation. Keep native SolidWorks formats when requested.
- Write task inputs, generated files and progress in the active workspace.
  Keep originals recoverable, including when in-place editing was requested.
- Before compiling or drafting a recurring part family, read confirmed project
  preferences in `.cad-memory/project-preferences.json`; let explicit current-task
  instructions override them and keep single-drawing feedback (`这张`/`本次`) local
  to the current revision. Before revising an existing DXF, query promoted cases in
  `.cad-memory/regressions` for the same part family and operation type; see
  [learning & experience reuse](references/learning-and-preferences.md).

## Check the affected work

- At first use or after an environment change, run `doctor` with a task-local
  cache. Native failure evidence may be reused while unchanged; do not repeatedly
  retry the same blocked installation. Continue independent available work.
- After local geometry/annotation edits, run `review` on the baseline and result
  for changed neighborhoods, then inspect its paired views. Candidates include
  straight/circular gaps and overlaps, detached hatch boundaries and text collisions.
  Review intent and coverage limits before accepting or repairing a finding.
- Reopen final CAD; check active comments and untouched/neighboring content.
  Inspect final previews when appearance matters. Native grip behavior and
  geometric associativity require separate representative checks.
- Confirm requested output files exist and are nonempty. DXF syntax or a script's
  exit code alone does not establish visual or engineering correctness. Native
  SolidWorks requires real rebuild/status evidence; mock results are not proof.
- Report actual output paths, validation scope and unresolved assumptions.
  Retain the existing delivery/status contracts; do not silently mark native
  checks passed when only structural checks were performed.
