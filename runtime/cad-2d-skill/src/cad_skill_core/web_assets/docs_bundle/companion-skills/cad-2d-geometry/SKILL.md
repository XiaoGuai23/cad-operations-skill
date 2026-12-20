---
name: cad-2d-geometry
description: Use when generating new 2D mechanical CAD drawings from scratch or verifying 2D mechanical geometry—parametric parts (flanges, shafts, gears, bearing caps, brackets), composable non-standard FeatureGraphSpec plates/cutouts, orthographic 3-views (front/top/left), full/half sectional views with HATCH, native tolerance dimensions, Ra/GD&T symbols, and BOM tables (机械二维从零制图：标准件与非标特征组合三视图、全剖/半剖视图、尺寸公差标注、粗糙度形位公差、装配明细表与确定性 DXF 出图). Do not use for spec preflight/missing-dimension gating (use cad-2d-planner), existing-drawing surgical edits (use cad-revision-and-acceptance), or 3D/civil/HVAC/electrical/WWTP suites.
---

# CAD 2D Geometry (`v2.16.1`)

**正式出图前询问时间。** 每次新发起的 DWG / DXF 出图或正式修订，先在聊天里合并询问本次图纸的创建时间与累计绘制时长，等用户回答后再出图。两项可分别指定或选自动，未说明时区按本机时间。只问本次尚未说明的项，不沿用上次的值。多图可一次分图询问。同一任务的试绘、检查、重试和预览不重复问。

把此次回答用于当前出图任务。CLI 用 `--created-at "YYYY-MM-DD HH:MM:SS"`（可带 `+08:00`）和 `--drawing-duration "H:MM:SS"`，自动的单项可省略，全自动用 `--auto-time`。Python 用 `from cad_skill_core.drawing_time import drawing_time` 和 `with drawing_time(created_at=..., drawing_duration=...):` 包住该次出图，自动项传 `None`。自定义时用 `cad-skill drawing-time 成品.dwg` 加相同时间参数核对实际文件。

Generate deterministic, collision-free 2D mechanical CAD drawings **from scratch** (`DrawingSpec` or composable `FeatureGraphSpec`) across standard rotational/bracket parts, non-standard 2.5D plates/cutouts, and sectioned multi-part assemblies—or coordinate local geometry updates when an existing baseline is supplied.

## Choose the route (portable companion paths)

For a supplied 3D file, use the primary `cad-operations` workflow in `references/catia-v5-and-step.md`. Preserve the distinction between CATIA native import, a supplied STEP and an independent reference. Retain the review flag for native conversions and derived views.

Resolve shared references from `../cad-operations/references/` when installed flat (`.agents/skills` / `~/.agents/skills`), `../../references/` inside the Git repository, or packaged `cad_skill_core/web_assets/docs_bundle/references/`:

- **New 2D mechanical drawing from scratch (parametric family, `FeatureGraphSpec`, multi-view, or sectional):** read [new-drawing workflow](references/new-drawing-workflow.md) for current runtime APIs (`run_task`, `compile_spec_from_feature_graph`, `write_dxf`, `save_dxf_deterministic`), step-by-step process journals, and multi-view `GeometryDeliveryEvidence`.
- **Existing drawing surgical or batch (`modify_where`) revision:** preserve the baseline below and route through `../cad-revision-and-acceptance/SKILL.md` plus `../cad-operations/references/revision-tools.md` (repo: `../../references/revision-tools.md`).
- **GB/T sheet borders, 2:1 lineweights, ACI colors & `180×56` title block:** activate `../cad-gb-standard/SKILL.md`.
- **SHX BigFont (`gbenor`/`gbcbig`), `FangSong`, `%%c`, `⌀/Φ/Ø` & glyph verification:** activate `../cad-font-annotation/SKILL.md`.
- **Environment, round-trip & neighboring-change checks:** read `../cad-operations/references/review-and-environment.md` (repo: `../../references/review-and-environment.md`) and `../cad-operations/references/drawing-comparison-and-edits.md` (repo: `../../references/drawing-comparison-and-edits.md`).

## Supported from-scratch 2D capabilities

Query `cad_skill_core` (`cad_skill_core.__version__`, `Dimension.model_fields`, `DrawingSpec.model_fields`) when unsure:
- **6 Parametric Mechanical Families + Assemblies**: `flange`, `shaft` (stepped shaft with keyways/chamfers), `gear` (spur gear sectional + pitch view), `bearing-cap`, `bracket` (slotted bracket), `ribbed-bracket`, and multi-part sectioned assemblies with leader balloons and bottom-up BOM (`parts_list`).
- **Composable Non-Standard Parts (`FeatureGraphSpec`)**: `rect | polygon | stadium` base contours + per-corner `fillet | chamfer` + `circle_hole | hole_grid | bolt_circle | rect_cutout | slot_cutout` -> automatic first-angle projection (`长对正、高平齐、宽相等`), hidden lines, centerlines, and feature-bound dimensions (`cad_generate_feature_graph`).
- **Rich Native GB/T & ISO Annotations + Global Constraint Solver**: `Dimension` (`horizontal`, `vertical`, `aligned`, `diameter`, `radius`, `prefix`/`suffix`, symmetric/asymmetric tolerances, `GB/T 1800` synchronized fit callouts, 3-bucket `origin`), `GB/T 4458.4` interval-graph staggered linear tracks (`小尺寸在内、大尺寸在外`) + global `ezdxf`-bbox collision solver, vector `surface_finishes` (`Ra`), `datums` (`[A]/[B]`), `gdt_frames`, `HatchEntity` (`ANSI31`), and `180×56 mm` or enterprise `.cad-pack` title blocks.

## When an authoritative baseline DXF already exists

1. Copy and SHA-256 hash the designated CAD file (with `.cad-checkpoints`) before mutating anything; never overwrite newer user geometry by re-running a from-scratch generator.
2. Modify only authorized target handles or `modify_where` predicates, preserving native `DIMENSION`, `LEADER`, and `HATCH` semantics and `compare_untouched` out-of-scope guarantees.
3. Re-open the saved DXF, run `doc.audit()`, and verify post-conditions via `cad-skill acceptance`.

## Honest drafting & negative trigger boundaries (`Do not use for...`)

- **Do not use for**: Early brief/table parsing or missing-dimension preflight (`cad-2d-planner`), standalone GB/T frame/`.cad-pack` setup (`cad-gb-standard`), SHX/CJK font troubleshooting (`cad-font-annotation`), surgical edits on existing CAD files (`cad-revision-and-acceptance`), 3D solid modeling (`cad-operations`), or non-mechanical domains (`cad-civil-bridge-road`, `cad-hvac-heating`, `cad-electrical-sld`, `cad-environmental-water`).
- Covers parametric rotational/bracket parts, assemblies, and 2.5D `FeatureGraphSpec` profiles/cutouts; does **not** claim general freeform cast-housing cavity synthesis, oblique auxiliary views, or AutoCAD parametric block (`PARAMETERS`) constraints.
- Never invent missing mating dimensions, fits, tolerances, or materials; gate through `cad-2d-planner` before first drafting when critical parameters are absent.
- Structural DXF checks verify reopenable geometry and zero collisions; native AutoCAD/ZWCAD grip associativity and DWG/PDF plot fidelity remain `pending_confirmation` until `delivery`-tier native checks run.
