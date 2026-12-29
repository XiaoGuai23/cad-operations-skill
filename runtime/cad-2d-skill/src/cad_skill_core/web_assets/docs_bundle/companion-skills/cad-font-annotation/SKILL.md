---
name: cad-font-annotation
description: Use when CAD text or annotations involve SHX/TTF fonts, BigFont pairing (gbenor.shx + gbcbig.shx), FangSong, Chinese/Unicode garbled text or question marks (???), AutoCAD control codes (%%c/%%d/%%p), diameter symbol disambiguation (⌀ U+2300 vs Φ U+03A6 vs Ø U+00D8), or font licensing boundaries (CAD 字体与符号专项：中文乱码问号排查、SHX 大字体配对、仿宋映射、直径公差符号转义与本地/分发授权核验). Do not use for geometric modeling, tolerance calculation, or layout routing.
---

# CAD Font & Engineering Symbol Annotation (`v2.18.1`)

**默认交付检查。** 每次交付新绘、转绘或修改的 DXF / DWG，自动检查可选写入字段。没有本次结果时用 `cad-skill clean-copy 成图.dwg --check-only --json`，存在待处理字段时用 `--out 新交付目录` 生成副本并重新核验。无需用户另提要求。核对原生尺寸数量、自动读数和文字覆盖，保留原件、图纸时间和审计记录。

**自动规划工时。** 每次新绘、转绘、套框或修订时直接开始，默认不询问创建时间或累计绘制时长。按本次图幅、视图、主体几何、尺寸和复杂细节估算工时，局改按修改项评估。多图逐张估算后汇总，重试不重复累计。缺少图幅等信息时注明估算依据，不因工时信息不全而暂停绘图。

使用本次报告中的 `drawing_time_plan`。需要提前规划时用 `cad-skill plan-time --sheet A3 --views 3 --geometry 80 --dimensions 12 --details 2 --json`，按已知条件替换示例值。报告未提供工时计划时，自动对各张最终图运行 `cad-skill plan-time 图纸.dxf --json`，同一图纸的 DXF 和 DWG 只计一次。估算仅供排期，不写入图纸的实际编辑时长。默认保留文件真实时间，仅在用户明确指定时对本次工作副本使用 `--created-at` 或 `--drawing-duration`。

Keep requested Unicode text unchanged, prevent garbled CJK or `???` missing-glyph boxes across both headless TTF renderers and native AutoCAD/ZWCAD/GstarCAD SHX engines, and separate **local drawing delivery** from **font file redistribution/bundling**.

## 1. Practical CAD font, SHX BigFont & symbol rules

### A. SHX Simplex + BigFont (`gbenor.shx` + `gbcbig.shx`) vs TrueType (`FangSong` / `msyh.ttc`)
- **Native AutoCAD / ZWCAD / GstarCAD SHX pairing**: GB/T CAD templates pair a single-byte Roman/engineering SHX font in DXF `STYLE` group code `3` (`gbenor.shx` upright or `gbeitc.shx` italic per `GB/T 14691`) with a Chinese BigFont in DXF `STYLE` group code `4` (`gbcbig.shx` or `hztxt.shx`):
  ```python
  doc.styles.add("GB_SHX", font="gbenor.shx", dxfattribs={"bigfont": "gbcbig.shx", "width": 0.70})
  ```
  Because `.shx` shape files have no Unicode `cmap` table inspectable by `fontTools`, `FontFace.is_shx` is `True` and `requires_render_verification` remains `True` until verified by native CAD plot/readback or paired with a verified TTF preview map (`build_auto_style_font_map`).
- **Headless SVG/PNG/PDF rendering & GB/T 长仿宋 TTF**: Headless `ezdxf` + `matplotlib` preview rendering requires a local `.ttf`/`.ttc`/`.otf` font with verified `cmap` coverage. The project policy (`knowledge/drawing-rules/font-policy.yaml`) orders `Arial Unicode MS` → `FangSong` (`simfang.ttf`, GB/T 长仿宋) → `STFangsong` → `Microsoft YaHei` (`msyh.ttc`, covers superscripts `⁴³`) → `SimSun` → `gbcbig` / `gbenor`.

For vector PDF and electrical bundles, verify the original characters in the exported document. If the native faces lack engineering symbols, the renderer can use GNU Unifont from trusted font directories. For a supported CFF font it converts the requested glyphs in memory for PDF embedding. Check both search results and printed strokes, especially `⌀`, `Ø`, `∅` and `Φ`. Keep the paper size fixed when checking rotated labels and long lines.

### B. Engineering symbol & AutoCAD control-code disambiguation (Critical!)
Never confuse look-alike diameter characters or mix raw control codes blindly across backends:

| Meaning | Canonical Unicode | AutoCAD Control Code | Font Coverage Pitfall on Windows / CAD |
| --- | --- | --- | --- |
| **Engineering Diameter Sign** | `⌀` (`U+2300`) | `%%c` (in `TEXT` / `DIMENSION`) | Missing in Windows `simfang.ttf`, `simhei.ttf`, `simsun.ttc`, and `msyh.ttc`! Present in `Arial Unicode MS` / `DejaVu Sans` / `Unifont`. |
| **GB/T Common Diameter / Steel Grade** | `Φ` (`U+03A6`, Greek Capital Phi) | `\U+03A6` or literal `Φ` | **Supported in almost all Chinese TTFs** (`simfang.ttf`, `msyh.ttc`, `simsun.ttc`, `simhei.ttf`) and `gbcbig.shx`. Safe for headless CJK rendering when `U+2300` is absent in a chosen CJK font. |
| **Nordic Vowel (DO NOT USE as ⌀!)** | `Ø` (`U+00D8`, Latin Capital O with Stroke) | — | **A Scandinavian letter, NOT a diameter symbol!** Missing in `simfang.ttf` (`FangSong`) and `gbcbig.shx` (renders as `?`), and has wrong stroke slant/metrics. |
| **Math Empty Set (DO NOT USE as ⌀!)** | `∅` (`U+2205`) | — | Mathematical empty set; often missing or mis-proportioned in CAD fonts. |
| **Plus-Minus & Degree** | `±` (`U+00B1`), `°` (`U+00B0`) | `%%p` (`±`), `%%d` (`°`) | `ezdxf` translates `%%c`/`%%p`/`%%d` in `TEXT`/`DIMENSION`, whereas raw `MTEXT` prefers literal Unicode (`±`, `°`, `Φ`/`⌀`). |
| **Superscripts (`10⁴ m³/d`)** | `⁴` (`U+2074`), `³` (`U+00B3`) | `{\H0.7x;\S4^;}` in `MTEXT` | Missing in `simhei.ttf`! Always prefer `msyh.ttc` (`Microsoft YaHei`) or `Arial Unicode MS` when rendering Unicode superscripts. |

## 2. Resolution & verification contract

For order-specific acceptance, enable `reject_damaged_text` and, when required, `require_glyph_coverage` in `cad-drawing-quality/v1`. Keep the original DXF strings and verify their decoded characters, including legacy escapes and diameter codes. Inspect the actual rendered text as well. Missing SHX evidence or an unresolved font remains pending. A local fallback font only demonstrates the tested render path.

1. Preserve the exact requested Unicode string and its ordered `U+XXXX` code points unless the user explicitly authorizes a symbol normalization (recorded separately via `substitution_authorized`).
2. Build search roots with `cad_skill_core.fonts.build_font_search_roots(autocad_roots=..., windows_roots=...)` (keeping AutoCAD `Fonts/` ahead of `C:\Windows\Fonts`), then call `discover_fonts(roots)` and `load_font_policy` (via `cad_skill_core.web_assets.resolve_knowledge_dir() / "drawing-rules/font-policy.yaml"`).
3. Call `resolve_font(exact_text, inventory, policy)`. If `MissingGlyphError` is raised, report every missing character, `U+XXXX` code point, and `attempted_fonts`—never silently drop glyphs or emit `.notdef` / `□` / `?`.
4. **Separate Local Delivery vs Font Redistribution/Bundling Rights**:
   - **Local CAD / PDF / PNG drawing delivery (`release_allowed` / `local_delivery_allowed`)**: Requires `local_use_authorized: true`, `inventory_coverage: "complete"`, zero `missing_glyphs`, and all five render-evidence booleans `true` (`dxf_reopened`, `preview_rendered`, `published_outputs_reopened`, `glyphs_verified`, `backend_exact`). Locally licensed OS/AutoCAD fonts (`msyh.ttc`, `simfang.ttf`, `ARIALUNI.ttf`) **ARE allowed** to produce verified local drawings/previews without redistributing the `.ttf` file!
   - **Packaging or redistributing font files (`font_bundling_authorized`)**: `true` **only** when every selected font explicitly carries `redistribution_authorized: true` AND `bundling_authorized: true` (e.g., OFL/Apache/GPL+FE fonts such as Noto Sans CJK, DejaVu Sans, GNU Unifont). **Never copy or bundle proprietary Windows or AutoCAD `.ttf`/`.ttc`/`.shx` files into a Git repo or wheel.**

## 3. Authoritative machine-readable handoff (`FontVerificationDecision/v2`)

When downstream automation requests a strict JSON handoff (`FontVerificationDecision/v2`), follow the complete field schema and cross-field invariants in [Font Verification Schema](../../references/font-verification-schema.md) (flat install `.agents/skills` / `~/.agents/skills`: `../cad-operations/references/font-verification-schema.md`, or packaged `cad_skill_core/web_assets/docs_bundle/references/font-verification-schema.md`).

## 4. Scope & negative trigger boundaries (`Do not use for...`)

- **Do not use for**: Creating 2D/3D part geometry (`cad-2d-geometry` / `cad-operations`), solving `GB/T 1800` fits (`cad-2d-planner`), configuring sheet borders/lineweights (`cad-gb-standard`), or applying geometric revisions (`cad-revision-and-acceptance`).
