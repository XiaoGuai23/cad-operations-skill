---
name: cad-gb-standard
description: Use when a 2D mechanical drawing needs GB/T sheet sizes, frame borders/margins, first-angle projection, 2:1 thick/thin lineweights, GB/T 14665 layer colors, 180×56 title block, preferred scale series, Chang-FangSong text rules, or portable enterprise institute standard packs `.cad-pack` with custom ATTRIB title blocks, countersignature bars, `.ctb` plot styles, and standard BLOCK symbol libraries (GB/T 机械制图国标与企业院标包配置：A0–A4 图幅留边、2:1 粗细线宽、图层颜色、180×56 标题栏、自定义属性块图框/会签栏/.ctb 样式表与标准件 BLOCK 符号库 `.cad-pack` 热插拔). Do not use for civil/architectural/HVAC GB/T 50114 layer profiles or direct geometry editing.
---

# CAD GB/T Standard Profile (`v2.18.1`)

**齿轮零件与总装。** 新绘、转绘、改图及导出前，默认按[齿轮剖视与漏线检查](../../references/gear-sections.md)逐轮核对。零件保留轮缘凹部和孔口的可见投影，总装按轴身及邻件遮挡裁剪。使用共用剖视生成器，有轴向剖视时对最终 DXF 与 DWG 分别执行 `check-gears`，根据剖切方案自动带上 `--expect-sections` 和正整数。单独的端视或外观不传 0。发现漏线在工作副本上按源图补齐并重验。未能辨认的剖视列为待复核。

**默认交付检查。** 每次交付新绘、转绘或修改的 DXF / DWG，自动检查可选写入字段。没有本次结果时用 `cad-skill clean-copy 成图.dwg --check-only --json`，存在待处理字段时用 `--out 新交付目录` 生成副本并重新核验。无需用户另提要求。核对原生尺寸数量、自动读数和文字覆盖，保留原件、图纸时间和审计记录。

**自动规划工时。** 每次新绘、转绘、套框或修订时直接开始，默认不询问创建时间或累计绘制时长。按本次图幅、视图、主体几何、尺寸和复杂细节估算工时，局改按修改项评估。多图逐张估算后汇总，重试不重复累计。缺少图幅等信息时注明估算依据，不因工时信息不全而暂停绘图。

使用本次报告中的 `drawing_time_plan`。需要提前规划时用 `cad-skill plan-time --sheet A3 --views 3 --geometry 80 --dimensions 12 --details 2 --json`，按已知条件替换示例值。报告未提供工时计划时，自动对各张最终图运行 `cad-skill plan-time 图纸.dxf --json`，同一图纸的 DXF 和 DWG 只计一次。估算仅供排期，不写入图纸的实际编辑时长。默认保留文件真实时间，仅在用户明确指定时对本次工作副本使用 `--created-at` 或 `--drawing-duration`。

Configure 2D mechanical drawings from the validated project profile (`gb-mechanical.yaml`) backed by verified Chinese national drafting standards references (`GB/T 14689-2008`, `GB/T 10609.1-2008`, `GB/T 14690-1993`, `GB/T 14691-1993`, `GB/T 4457.4-2002`, and `GB/T 14665-2012`). The YAML profile is a configurable automation preset, not a reproduction of copyrighted standards text.

> **Negative Trigger Boundary (`Do not use for...`)**: Do **not** use `gb-mechanical.yaml` for civil/bridge (`JTG`), architectural (`GB/T 50001` `ARCH-*`), or HVAC heating (`GB/T 50114-2010` `HVAC-*`) drawings—those disciplines use dedicated multi-linetype layer tables (`cad-civil-bridge-road`, `cad-hvac-heating`, `cad-electrical-sld`, `cad-environmental-water`). Do not use for SHX glyph debugging (`cad-font-annotation`) or surgical entity edits (`cad-revision-and-acceptance`).

## 1. Portable loading workflow (works from ANY working directory)

Never hardcode a fragile CWD-dependent path without resolver support. Always load via `resolve_standard_profile_path("gb-mechanical")` (or pass `"gb-mechanical"` directly to `load_standard`):

```python
from cad_skill_core.standards import load_standard, resolve_standard_profile_path

profile_path = resolve_standard_profile_path("gb-mechanical")
profile = load_standard(profile_path)
```

*(Note: `load_standard("gb-mechanical")` and `load_standard(Path("knowledge/standards/gb-mechanical.yaml"))` also resolve automatically against the packaged `knowledge/` directory regardless of current working directory.)*

## 2. Verified GB/T mechanical configuration tables

### A. Layers, Linetypes, Strict `2:1` Lineweights & Screen Colors (`GB/T 4457.4-2002` & `GB/T 14665-2012` 表 1 / 表 2)
Mechanical drawings use **two lineweight tiers** with a strict **thick : thin = `2 : 1`** ratio:
- **Group 4 (Project Default in `gb-mechanical.yaml`)**: Thick `d = 0.70 mm`, Thin `d/2 = 0.35 mm`.
- **Group 5 (Compact A3/A4 alternative)**: Thick `d = 0.50 mm`, Thin `d/2 = 0.25 mm`.
- **Never** mix `0.70 / 0.35 / 0.25 / 0.18 mm` across the same mechanical profile.

| Layer | GB/T Line Role (`GB/T 4457.4`) | Linetype | Group 4 (`mm`) | Group 5 (`mm`) | ACI Color (`GB/T 14665` 表 2) |
| --- | --- | --- | ---: | ---: | --- |
| `OUTLINE` | 粗实线（可见轮廓线、可见过渡线、齿顶圆） | `CONTINUOUS` | `0.70` | `0.50` | `7`（白/黑自适应） |
| `FRAME` | 图框线与标题栏外框粗实线 | `CONTINUOUS` | `0.70` | `0.50` | `7`（白/黑自适应） |
| `THIN` | 细实线 / 波浪线 / 双折线（过渡线、牙底线、断裂边界） | `CONTINUOUS` | `0.35` | `0.25` | `3`（绿色） |
| `DIM` | 尺寸线、尺寸界线、指引线与基准线（细实线） | `CONTINUOUS` | `0.35` | `0.25` | `3`（绿色） |
| `HATCH` | 剖面线（细实线，`ANSI31` 45° 金属剖面） | `CONTINUOUS` | `0.35` | `0.25` | `3`（绿色） |
| `HIDDEN` | 细虚线（不可见轮廓线、不可见棱边线） | `HIDDEN` | `0.35` | `0.25` | `2`（黄色） |
| `CENTER` | 细点画线（轴线、对称中心线、分度圆、孔系节圆） | `CENTER` | `0.35` | `0.25` | `1`（红色） |
| `TEXT` | 技术要求、尺寸与标题栏文字 | `CONTINUOUS` | `0.35` | `0.25` | `7`（白/黑自适应） |

*(Optional auxiliary layers per `GB/T 14665-2012` 表 2: **细双点画线 `PHANTOM`** for adjacent auxiliary parts / extreme positions → thin `0.35/0.25 mm`, ACI `6` 粉红/品红; **粗点画线** for surface-treatment zones → thick `0.70/0.50 mm`, brown.)*

### B. Sheet Sizes & Frame Border Margins (`GB/T 14689-2008` 表 1 & 表 2)
First-angle projection (`first-angle`), units `mm`:

| Sheet | Cut Size $B \times L$ (`mm`) | Unbound Margin $e$ (不留装订边, 四周等宽) | Bound Filing Margin $a$ + Other 3 Sides $c$ (留装订边) |
| --- | --- | --- | --- |
| `A0` | `841 × 1189` (landscape `1189 × 841`) | `e = 20 mm` | `a = 25 mm`, `c = 10 mm` |
| `A1` | `594 × 841` (landscape `841 × 594`) | `e = 20 mm` | `a = 25 mm`, `c = 10 mm` |
| `A2` | `420 × 594` (landscape `594 × 420`) | `e = 10 mm` | `a = 25 mm`, `c = 10 mm` |
| `A3` | `297 × 420` (landscape `420 × 297`) | `e = 10 mm` | `a = 25 mm`, `c = 5 mm` |
| `A4` | `210 × 297` (landscape `297 × 210`) | `e = 10 mm` | `a = 25 mm`, `c = 5 mm` |

### C. Title Block (`GB/T 10609.1-2008`) & Enterprise `.cad-pack` Bundles (`cad_manage_enterprise_pack`)
- Standard outer dimensions: **`180 mm × 56 mm`** (8 rows × `7 mm` = `56 mm`), docked flush to the bottom-right corner of the inner frame (`anchor: bottom-right`, `protected_zones["title_block"].margin_mm == 0.0`).
- Assembly parts list / BOM (`GB/T 10609.2-2009`): `180 mm` wide, stacked directly above the title block and populated **bottom-up** (`序号 1` immediately above the header row).
- **Enterprise Institute Packs (`.cad-pack.zip`)**: Bundle custom `INSERT + ATTRIB` title blocks, left-margin countersignature bars (`会签栏`), drawing-number encoders, `.ctb` plot styles, and standard-part `BLOCK` libraries (`hex_bolt_m12`, `bearing_6205`, `o_ring_seal`, `gate_valve`, etc.) via `cad-skill enterprise-pack create|inspect|apply` or MCP `cad_manage_enterprise_pack`.

### D. Preferred Drawing Scales (`GB/T 14690-1993` 表 1)
- **Natural scale (原值比例)**: `1:1`
- **Preferred enlargement (放大比例)**: `5:1`, `2:1`, `5×10ⁿ:1`, `2×10ⁿ:1`, `1×10ⁿ:1`
- **Preferred reduction (缩小比例)**: `1:2`, `1:5`, `1:10`, `1:2×10ⁿ`, `1:5×10ⁿ`, `1:1×10ⁿ` *(Permitted secondary series when required: `1:1.5`, `1:2.5`, `1:3`, `1:4`, `1:6`; `2.5:1`, `4:1`)*
- Scale and sheet orientation are selected per drawing spec (or recorded explicitly in `validation.assumptions`), never silently fabricated as profile constants. Dimension numbers always display **true physical part dimensions in `mm`** regardless of view scale.

### E. Typography — 长仿宋体 & Alphanumerics (`GB/T 14691-1993`)
- **Standard character height series ($1:\sqrt{2}$)**: `1.8, 2.5, 3.5, 5, 7, 10, 14, 20 mm`.
- **Chinese characters**: **长仿宋体** (`FangSong` / `gbcbig.shx`), height **`h ≥ 3.5 mm`** (`normal: 3.5 mm`, `title: 5.0 mm`). Native AutoCAD SHX styles (`gbenor.shx` + `gbcbig.shx`) set `width = 0.70` ($1/\sqrt{2} \approx 0.70$), whereas headless TrueType (`gb-mechanical.yaml`) keeps `width_factor: 1.0` so `ezdxf` + `matplotlib` bounding boxes match rendered SVG/PNG glyph widths 1:1.
- **Latin letters & digits**: Type B (`d = h/10`) or Type A (`d = h/14`), upright or `75°` right-slanted (`15°` italic, `gbenor.shx` / `gbeitc.shx`).

## 3. Exact CWD-independent verification snippet

```python
from cad_skill_core.standards import load_standard, resolve_standard_profile_path

profile = load_standard(resolve_standard_profile_path("gb-mechanical"))
required = {"OUTLINE", "THIN", "CENTER", "HIDDEN", "DIM", "TEXT", "HATCH", "FRAME"}
assert profile.units == "mm" and profile.projection == "first-angle"
assert profile.sheets["A3"].model_dump() == {"width_mm": 420.0, "height_mm": 297.0}
assert required <= set(profile.layers)
assert profile.layers["OUTLINE"].lineweight_mm == 0.70
assert profile.layers["THIN"].lineweight_mm == 0.35
assert profile.layers["CENTER"].color == 1 and profile.layers["HIDDEN"].color == 2 and profile.layers["DIM"].color == 3
assert profile.protected_zones["title_block"].width_mm == 180.0
assert profile.protected_zones["title_block"].height_mm == 56.0
assert profile.protected_zones["title_block"].margin_mm == 0.0
```
