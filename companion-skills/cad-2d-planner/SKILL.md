---
name: cad-2d-planner
description: Use when project briefs, legacy `.doc` / `.docx` specifications (including OMML equations), PDFs, CSV/TSV tables, or sample drawings must be turned into a validated 2D mechanical drawing plan or DrawingSpec, or when solving GB/T 1800 hole-shaft tolerance fits, 1D tolerance stack-ups, and DFM manufacturability audits before drafting (机械制图前期规划与公差工艺校核：项目书/DOC与DOCX公式表格解析、尺寸三分类预检、缺失配合尺寸追问、GB/T 1800 孔轴公差配合查表、一维尺寸链极值/均方根校核与阶梯轴退刀槽/盲孔 DFM 审查). Do not use for 3D solid modeling, direct DXF entity editing, or civil/HVAC/electrical/WWTP domain drafting.
---

# CAD 2D Planner (`v2.18.1`)

**齿轮零件与总装。** 新绘、转绘、改图及导出前，默认按[齿轮剖视与漏线检查](../../references/gear-sections.md)逐轮核对。零件保留轮缘凹部和孔口的可见投影，总装按轴身及邻件遮挡裁剪。使用共用剖视生成器，有轴向剖视时对最终 DXF 与 DWG 分别执行 `check-gears`，根据剖切方案自动带上 `--expect-sections` 和正整数。单独的端视或外观不传 0。发现漏线在工作副本上按源图补齐并重验。未能辨认的剖视列为待复核。

**默认交付检查。** 每次交付新绘、转绘或修改的 DXF / DWG，自动检查可选写入字段。没有本次结果时用 `cad-skill clean-copy 成图.dwg --check-only --json`，存在待处理字段时用 `--out 新交付目录` 生成副本并重新核验。无需用户另提要求。核对原生尺寸数量、自动读数和文字覆盖，保留原件、图纸时间和审计记录。

**自动规划工时。** 每次新绘、转绘、套框或修订时直接开始，默认不询问创建时间或累计绘制时长。按本次图幅、视图、主体几何、尺寸和复杂细节估算工时，局改按修改项评估。多图逐张估算后汇总，重试不重复累计。缺少图幅等信息时注明估算依据，不因工时信息不全而暂停绘图。

使用本次报告中的 `drawing_time_plan`。需要提前规划时用 `cad-skill plan-time --sheet A3 --views 3 --geometry 80 --dimensions 12 --details 2 --json`，按已知条件替换示例值。报告未提供工时计划时，自动对各张最终图运行 `cad-skill plan-time 图纸.dxf --json`，同一图纸的 DXF 和 DWG 只计一次。估算仅供排期，不写入图纸的实际编辑时长。默认保留文件真实时间，仅在用户明确指定时对本次工作副本使用 `--created-at` 或 `--drawing-duration`。

Turn project documents or user requests into a traceable `drawing-spec.json` **before** any 2D mechanical geometry is generated. For revisions of an existing CAD file, plan a targeted local change against the authoritative drawing rather than reconstructing a full specification. Scope is strictly 2D mechanical planning (GB/T or ISO, millimetre, first-angle projection)—never introduce 3D modeling here.

## Companion reference resolution (portable across Repo, `~/.agents/skills`, and `~/.codex/skills`)

When resolving shared design docs, check the sibling `../cad-operations/references/` directory first (flat `.agents/skills` / `~/.agents/skills` layout), fall back to `../../references/` (in-repository layout), or read packaged `cad_skill_core/web_assets/docs_bundle/references/`:
- Mechanical revision & comment planning: `../cad-operations/references/mechanical-revision-design.md` (or `../../references/mechanical-revision-design.md`)
- Comment ledger tracking: `../cad-operations/references/comment-ledger.md` (or `../../references/comment-ledger.md`)

## Planning contract for new or specification-driven drawings

1. Locate every supplied project brief, legacy `.doc` / `.docx` specification, CSV/TSV/PDF parameter table, sample drawing, and note relevant to the deliverable.
2. Run `cad_skill_core.documents.extract_sources` (or `cad-skill compile-spec <path> --out work/drawing-spec.json --json`) and retain each fragment's `id`, resolved `file`, `locator`, and `confidence`:
   - **Word `.doc` / `.docx` & OMML Math**: Automatically pre-validates `.docx` ZIP/XML/image safety (`validate_safe_docx_archive`), converts legacy binary `.doc` files in an isolated sandbox (`textutil` / `soffice` `-env:UserInstallation`), and recursively serializes inline & table-cell OMML (`<m:oMath>`) fractions `(num)/(den)`, superscripts `base^{sup}`, subscripts `base_{sub}`, radicals `sqrt(...)`, and delimiters while skipping tracked deletions (`<w:del>`) and `<mc:Fallback>` duplicates.
   - **Embedded Images & OCR**: Extracts `word/media/*` metadata and optional OCR text (capped at `0.7` confidence).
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
7. **Limits & Fits (`GB/T 1800` / `ISO 286`), 1D Tolerance Stack-Up & DFM Preflight (`cad_tolerance_and_dfm`)**:
   - Resolve fit callouts such as `Ø40 H7/g6` via `cad-skill tolerance-dfm --mode iso-fit --callout "Ø40 H7/g6"` (or MCP `cad_tolerance_and_dfm(mode="iso_fit")`) to lock synchronized assembly + hole + shaft deviations.
   - Verify multi-part closing gaps via `cad_tolerance_and_dfm(mode="stackup_1d")` (Worst-Case & 3-sigma RSS) and audit blind-hole drill tips, shaft grinding relief grooves, wrench clearance, and thin walls via `mode="dfm_audit"`.
8. Validate the saved `drawing-spec.json` before handing off to `cad-2d-geometry`:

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
