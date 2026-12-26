---
name: cad-2d-planner
description: Use when project briefs, legacy `.doc` / `.docx` specifications (including OMML equations), PDFs, CSV/TSV tables, or sample drawings must be turned into a validated 2D mechanical drawing plan or DrawingSpec, or when solving GB/T 1800 hole-shaft tolerance fits, 1D tolerance stack-ups, and DFM manufacturability audits before drafting (机械制图前期规划与公差工艺校核：项目书/DOC与DOCX公式表格解析、尺寸三分类预检、缺失配合尺寸追问、GB/T 1800 孔轴公差配合查表、一维尺寸链极值/均方根校核与阶梯轴退刀槽/盲孔 DFM 审查). Do not use for 3D solid modeling, direct DXF entity editing, or civil/HVAC/electrical/WWTP domain drafting.
---

# CAD 2D Planner (`v2.17.0`)

**正式出图前询问时间。** 每次新发起的 DWG / DXF 出图或正式修订，先在聊天里合并询问本次图纸的创建时间与累计绘制时长，等用户回答后再出图。两项可分别指定或选自动，未说明时区按本机时间。只问本次尚未说明的项，不沿用上次的值。多图可一次分图询问。同一任务的试绘、检查、重试和预览不重复问。

把此次回答用于当前出图任务。CLI 用 `--created-at "YYYY-MM-DD HH:MM:SS"`（可带 `+08:00`）和 `--drawing-duration "H:MM:SS"`，自动的单项可省略，全自动用 `--auto-time`。Python 用 `from cad_skill_core.drawing_time import drawing_time` 和 `with drawing_time(created_at=..., drawing_duration=...):` 包住该次出图，自动项传 `None`。自定义时用 `cad-skill drawing-time 成品.dwg` 加相同时间参数核对实际文件。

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
