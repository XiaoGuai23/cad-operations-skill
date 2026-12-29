---
name: cad-2d-geometry
description: Use when generating new 2D mechanical CAD drawings from scratch or verifying 2D mechanical geometry—parametric parts (flanges, shafts, gears, bearing caps, brackets), composable non-standard FeatureGraphSpec plates/cutouts, orthographic 3-views (front/top/left), full/half sectional views with HATCH, native tolerance dimensions, Ra/GD&T symbols, and BOM tables (机械二维从零制图：标准件与非标特征组合三视图、全剖/半剖视图、尺寸公差标注、粗糙度形位公差、装配明细表与确定性 DXF 出图). Do not use for spec preflight/missing-dimension gating (use cad-2d-planner), existing-drawing surgical edits (use cad-revision-and-acceptance), or 3D/civil/HVAC/electrical/WWTP suites.
---

# CAD 2D Geometry (`v2.18.1`)

**齿轮零件与总装。** 新绘、转绘、改图及导出前，默认按[齿轮剖视与漏线检查](../../references/gear-sections.md)逐轮核对。零件保留轮缘凹部和孔口的可见投影，总装按轴身及邻件遮挡裁剪。使用共用剖视生成器，有轴向剖视时对最终 DXF 与 DWG 分别执行 `check-gears`，根据剖切方案自动带上 `--expect-sections` 和正整数。单独的端视或外观不传 0。发现漏线在工作副本上按源图补齐并重验。未能辨认的剖视列为待复核。

**默认交付检查。** 每次交付新绘、转绘或修改的 DXF / DWG，自动检查可选写入字段。没有本次结果时用 `cad-skill clean-copy 成图.dwg --check-only --json`，存在待处理字段时用 `--out 新交付目录` 生成副本并重新核验。无需用户另提要求。核对原生尺寸数量、自动读数和文字覆盖，保留原件、图纸时间和审计记录。

**自动规划工时。** 每次新绘、转绘、套框或修订时直接开始，默认不询问创建时间或累计绘制时长。按本次图幅、视图、主体几何、尺寸和复杂细节估算工时，局改按修改项评估。多图逐张估算后汇总，重试不重复累计。缺少图幅等信息时注明估算依据，不因工时信息不全而暂停绘图。

使用本次报告中的 `drawing_time_plan`。需要提前规划时用 `cad-skill plan-time --sheet A3 --views 3 --geometry 80 --dimensions 12 --details 2 --json`，按已知条件替换示例值。报告未提供工时计划时，自动对各张最终图运行 `cad-skill plan-time 图纸.dxf --json`，同一图纸的 DXF 和 DWG 只计一次。估算仅供排期，不写入图纸的实际编辑时长。默认保留文件真实时间，仅在用户明确指定时对本次工作副本使用 `--created-at` 或 `--drawing-duration`。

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
