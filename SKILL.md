---
name: cad-operations
description: Top-level CAD operations router skill for DWG/DXF/STEP/PDF/SVG drafting, local CAD revision, and tiered delivery verification across mechanical, civil, environmental, and electrical engineering.
---

# CAD Operations (Router)

Route each CAD request to the narrowest specialized companion skill below, while
enforcing shared baseline preservation and honest verification boundaries.

## 1. Route by Discipline & Task

| Target Domain / Task | Specialized Companion Skill | Detailed Reference |
| --- | --- | --- |
| **Mechanical 2D & 3D Drafting** (orthographic/section views, BOM, STEP/STL/GLB, SolidWorks, preflight dimension provenance) | [cad-2d-geometry](companion-skills/cad-2d-geometry/SKILL.md) | [New 2D Workflow](companion-skills/cad-2d-geometry/references/new-drawing-workflow.md) · [3D & SolidWorks](references/solidworks-mcp.md) |
| **Surgical Revision, Checkpoints & Tiered Acceptance** (`modify_where` batch edits, comment ledgers, live CAD session, DWG/PDF sign-off) | [cad-revision-and-acceptance](companion-skills/cad-revision-and-acceptance/SKILL.md) | [Revision Tools](references/revision-tools.md) · [Tiered Acceptance](references/unified-acceptance-and-delivery.md) |
| **Civil Bridge & Road Pavement** (T-girder ULS/SLS checks, FEM cross-check, 22-sheet A3 album, Word report, pavement sections) | [cad-civil-bridge-road](companion-skills/cad-civil-bridge-road/SKILL.md) | [Bridge Suite](references/civil-bridge-engineering.md) · [Pavement CAD](references/pavement-structure-cad.md) |
| **Electrical Substation Main SLD** (single/split/double busbar layout, breaker/PT/capacitor symbols, bay count audit) | [cad-electrical-sld](companion-skills/cad-electrical-sld/SKILL.md) | [Electrical Main SLD](references/electrical-main-sld.md) |
| **Environmental Water & WWTP** (parametric WWTP hydraulic & sludge elevation sheets, gravity head-loss audit, yard piping revision) | [cad-environmental-water](companion-skills/cad-environmental-water/SKILL.md) | [Review & Environment](references/review-and-environment.md) |

## 2. Shared Integration & Runtime Entrypoints

- **CLI (`cad-skill`)**: Installed via `pip install -e .` or run zero-install via `uvx --from git+https://github.com/XiaoGuai23/cad-operations-skill cad-skill ...`; see [command examples](references/command-examples.md).
- **MCP & Web Studio**: Connect over `stdio` / HTTP (`--read-only`, `--allow-tool`, `--compact-tools`) or launch `/studio`; see [MCP & Studio guide](references/mcp-server-guide.md) and [local CAD drivers](references/local-cad-environment.md).
- **Project Memory (`.cad-memory`)**: Reuse confirmed sample DXF/Word styles and promoted regression cases via [project learning](references/learning-and-preferences.md).

## 3. Non-Negotiable Baseline & Delivery Rules

- **Preserve the baseline**: Copy and hash the authoritative CAD file before editing; create or keep `.cad-checkpoints` snapshots; never overwrite newer user geometry with an older generator.
- **Disclose dimension origins before drafting**: Separate `user_specified`, `derived`, and `system_assumed` dimensions; surface unconfirmed mating dimensions before first drafting so the user only needs to answer once.
- **Honest verification boundaries**: Structural DXF checks do not prove native AutoCAD/ZWCAD/SolidWorks rebuild or multi-page plot fidelity—keep unverified native checks marked `pending_confirmation`.
- **Engineering calculation disclaimer**: Civil/structural calculation outputs are for preliminary scheme sizing, teaching/defense, and cross-checking only, never a substitute for licensed engineer review and seal.
