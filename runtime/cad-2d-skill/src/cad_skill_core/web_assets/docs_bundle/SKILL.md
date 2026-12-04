---
name: cad-operations
description: Multi-discipline 2D/3D CAD drafting, coupled engineering change & surgical revision router skill (多专业 CAD 从零制图、三维装配联动与受控精改总路由：国标机械零件/装配三视图与剖视图、非标特征组合板件、三维 STEP/GLB、外部 STEP 布尔运算与消隐三视图、夹具连续工程变更联动、公路桥梁 22/18 张 A3 施工图册与道路断面、污水厂水力高程、变电主接线，以及存量 DXF/DWG 外参预检、Studio 捕捉测量与红绿叠图精改).
---

# CAD Operations (Drafting, 3D Modeling & Revision Router)

Generate audited 2D/3D CAD deliverables **from scratch** or revise authoritative existing drawings locally, routing each task to the narrowest specialized companion skill so scopes stay clean and verifiable.

## 1. What Can Be Drafted From Scratch vs. Revised

- **Mechanical 2D From-Scratch Drafting**:
  - **6 Parametric Part Families + Assemblies**: Flanges, stepped shafts, spur gears, bearing caps, slotted brackets, ribbed brackets, and sectioned multi-part assemblies with leader balloons and bottom-up GB/T BOM tables.
  - **Composable Non-Standard Parts (`FeatureGraphSpec`)**: `rect / polygon / stadium` outer profiles + per-vertex fillets/chamfers + circular holes, hole grids, `PCD` bolt circles, rectangular cutouts, and slots -> automatic first-angle (`长对正、高平齐、宽相等`) 3-view projection, collision-free dimensions, `Ra`, `[A]/[B]` datums, GD&T, and step-by-step replay / live AutoCAD re-draw.
- **Mechanical 3D Solids, Assembly Mates & Coupled Change Propagation**:
  - For two external solids already positioned in a common coordinate system, use `cad-skill boolean-step` to cut, fuse or intersect them and verify the STEP readback. For an external STEP/STP model, use `cad-skill project-step` with the optional OpenCASCADE backend for first-angle front, top and left DXF views. Use the source model’s axes to identify the front of the part. See [external STEP commands](references/command-examples.md#external-step-models).
  - Watertight manifold `.step` / `.glb` / `.stl` solids (`Box`, `Cylinder`, `ExtrudePolygon`, involute `SpurGear` with keyway, `BearingCap`, `RibbedBracket`, multi-boss/counterbore `CompoundSolid3D`), projected 2D views, optional local SolidWorks / AutoCAD rebuild, and **declarative coupled assembly change propagation (`AssemblyMateSpec` / `cad_propagate_fixture_change`)** across `drilling_jig`, `flange_bolted_joint`, and `bearing_cap_assembly` (dependency DAGs, coaxial/planar mates, `GB/T 70.1` & `GB/T 5782` fastener sizing, 2D `A-A` sectioned DXFs, dimensions, BOM tables, and interactive engineer confirmation options; see [public benchmark evidence](references/public-benchmark-evidence.md)).
- **Civil, HVAC, Electrical & Environmental From-Scratch Suites (CWD-Independent `cad-skill` CLI & MCP)**:
  - **Civil Bridge & Road**: `cad-skill bridge-suite` (22/18-sheet A3 highway T-girder bridge albums + calc book + figures + `.docx` thesis) and `cad-skill generate-pavement` (layered road pavement cross-sections).
  - **HVAC & Tianzheng Proxy Reconstruction**: `cad-skill reconstruct-tianzheng` (decodes T20/TArch `ACAD_PROXY_ENTITY` walls, openings, columns, stairs, and GBK labels into clean `ARCH-*` layers when `PROXYGRAPHICS=0`), `cad-skill generate-hvac`, and `cad-skill audit-hvac` (GB/T 50114-2010 floor plans, `正面斜二测` system axonometric diagrams, and equipment/radiator schedules driven by a unified `HeatingNetworkModel`).
  - **Electrical**: `cad-skill generate-sld` & `cad-skill audit-sld` (single-, sectionalized-, and double-busbar substation main single-line diagrams + bay/crossover checks).
  - **Environmental**: `cad-skill generate-wwtp` (parametric A3 WWTP hydraulic & sludge elevation sheets + steady-state gravity head-loss & flood clearance checks).
- **Surgical Local Revision & Legacy Audit (`.dxf` & `.dwg`)**:
  - For drawings with external references, anonymous blocks or multiple layouts, inventory the converted DXF first. Use the reported block owner, insert handle and paper viewport to identify which object the user sees. Open an explicitly supplied reference in a separate [xref preview](references/revision-tools.md#external-references-and-paper-layouts).
  - Point-click, marquee, or `modify_where` batch edits on existing `DXF` or `DWG` baselines (with 1-click portable `LibreDWG` provisioning via `cad-skill setup-dwg` / Studio UI alongside AutoCAD / ZWCAD / GstarCAD / ODA)—including multi-part local hole-group attribution, **`INSERT` block-hole scope confirmation (`single_instance` vs `block_definition`), in-place `ATTRIB` title/tag editing, `$DIMLFAC` scaled-modelspace dimensions**, Red/Green Vector Diff, `.cad-checkpoints` rollback, 1-click `.dwg` re-export, and wild DXF micro-gap cleanup.

## 2. Route by Discipline & Task (8 Companion Skills)

| Target Domain / Task | Specialized Companion Skill | Detailed Reference |
| --- | --- | --- |
| **2D Mechanical Spec Planning & Missing-Dimension Gate** (项目书/手册解析、`drawing-spec.json` 三分类溯源、缺失配合尺寸追问) | [cad-2d-planner](companion-skills/cad-2d-planner/SKILL.md) | [Project Learning](references/learning-and-preferences.md) |
| **2D Mechanical From-Scratch Drafting & Feature Graph** (机械从零出图：标准件/非标特征组合主俯左三视图、全剖/半剖、BOM 明细表与 DXF 生成) | [cad-2d-geometry](companion-skills/cad-2d-geometry/SKILL.md) | [New 2D Workflow](companion-skills/cad-2d-geometry/references/new-drawing-workflow.md) |
| **GB/T Sheet, Layer, 2:1 Lineweight & Title Block Rules** (国标图幅留边、2:1 粗细线宽、图层颜色、180×56 标题栏、比例与长仿宋配置) | [cad-gb-standard](companion-skills/cad-gb-standard/SKILL.md) | [Review & Environment](references/review-and-environment.md) |
| **CAD Fonts, SHX BigFont, Symbols & Garbled-Text Fix** (SHX 大字体 `gbenor/gbcbig`、中文乱码/问号排查、`%%c` 与 `⌀/Φ/Ø` 符号区分、字体授权边界) | [cad-font-annotation](companion-skills/cad-font-annotation/SKILL.md) | [Local CAD Drivers](references/local-cad-environment.md) |
| **Surgical Revision, Checkpoints & Tiered Acceptance** (存量图纸框选扩孔倒角、多零件孔组归属、`modify_where` 批改、红绿叠图、快照回滚与 DWG/PDF 验收) | [cad-revision-and-acceptance](companion-skills/cad-revision-and-acceptance/SKILL.md) | [Revision Tools](references/revision-tools.md) · [Tiered Acceptance](references/unified-acceptance-and-delivery.md) |
| **3D Watertight Modeling & SolidWorks Rebuild** (三维齿轮/透盖/支座/组合体 `.step/.glb/.stl`、3D→2D 投影、本机 SolidWorks 重建) | Handled here + [3D & SolidWorks](references/solidworks-mcp.md) | [Command Examples](references/command-examples.md) |
| **Civil Bridge & Road Pavement** (公路 T 梁桥结构验算、电算复核、22/18 张 A3 施工图册、Word 论文、道路路面分层断面) | [cad-civil-bridge-road](companion-skills/cad-civil-bridge-road/SKILL.md) | [Bridge Suite](references/civil-bridge-engineering.md) · [Pavement CAD](references/pavement-structure-cad.md) |
| **Electrical Substation Main SLD** (变电站单母线/分段/双母线一次主接线图、设备符号与间隔跨线核对) | [cad-electrical-sld](companion-skills/cad-electrical-sld/SKILL.md) | [Electrical Main SLD](references/electrical-main-sld.md) |
| **Environmental Water & WWTP** (污水处理厂参数化水力及污泥高程图、防倒坡水力审计、厂区管网底图修订) | [cad-environmental-water](companion-skills/cad-environmental-water/SKILL.md) | [Review & Environment](references/review-and-environment.md) |

## 3. Honest Drafting Boundaries & Delivery Rules

- **Drafting & simulation boundaries**: 2D/3D mechanical generation covers parametric parts, assemblies, 2.5D `FeatureGraphSpec` profiles/cutouts, and orthogonal coaxial/face-contact fixture mates—not arbitrary freeform cast-housing cavities, general 6-DOF linkage solvers, or AutoCAD parametric block constraints. Environmental auto-drafting performs steady-state design water-level checks (`DYNAMIC_HYDRAULIC_MODEL_REQUIRED` directs dynamic storm-surge/overflow routing to EPA SWMM); electrical covers primary main SLDs; civil covers simply-supported T-girder bridges & pavement sections. Full out-of-sample metrics & limitations are published in [public-benchmark-evidence.md](references/public-benchmark-evidence.md).
- **Disclose dimension origins before drafting**: Separate `user_specified`, `derived`, and `system_assumed` dimensions; surface unconfirmed mating dimensions before first drafting so the user only answers once.
- **Preserve existing baselines when revising**: When editing an authoritative CAD file, hash and snapshot (`.cad-checkpoints`) before mutating, never overwrite newer user edits with an older spec generator, and keep unverified native DWG/PDF checks marked `pending_confirmation`.
- **Engineering calculation disclaimer**: Civil/structural calculation outputs are for preliminary scheme sizing, teaching/defense, and cross-checking only, never a substitute for licensed engineer review and seal.
- **Ambiguous revision instructions**: When a phrase such as “move that one” could refer to several objects, use Studio selection to identify handles on the current baseline. For compound requests with known targets and values, pass the ordered operations via `structured_ir` to `cad_revise_by_nl`. Carry unresolved targets or units back to the user before applying the affected operation.
- **Dense annotation layouts**: Review remaining collisions on the final rendered sheet after the repair iterations. For a linear or aligned dimension, use Studio’s Alt-drag on the dimension line, then reopen the result and check its measurement and placement.
