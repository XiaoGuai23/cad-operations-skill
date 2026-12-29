# 统一分级验收与正式 DWG/PDF 交付证据指南

本文档说明 `cad-unified-acceptance/v1` 统一分级验收入口、`cad-delivery-evidence/v1` 正式交付四项文件证据，以及 `examples/public-regressions/` 公开可复现反例集。

使用 Windows 2.18.1 整合包时，在选定安装目录打开 PowerShell，运行 `.\cad-skill.exe --doctor --json` 或 `.\cad-skill.exe --bundle-info`。核对 `bundle_id`、`active`、`runtime`、`python_isolated`、`launcher_integrity` 和 `conversion.offline_engines`。遇到旧指引或客户端入口时查看 `registration`、`bindings` 和 `path_resolution`。在开始菜单的 **CAD Skill Shell** 或同一目录的 `CAD Shell.exe` 中进入项目目录，运行下文示例。专用 PATH 只影响该窗口及子进程。

`cad-skill convert` 生成工作副本，实际文件见 `output_path`。检查 `engine_attempts`、`engine_id`、`readback_engine_id` 和 `roundtrip_verified`。导出 DWG 必须通过回读，单向导入 DXF 时 `roundtrip_verified=false`。即使往返成功，`artifact_role="working_copy"` 的副本仍为 `delivery_allowed=false`。正式放行须检查与最终文件对应的统一报告，确认 `tier="delivery"`、`status="passed"` 和 `delivery_allowed=true`。

正式交付采用 `opensource`。整合包优先尝试 LibreDWG，可换用同组 `dwgwrite`、`dwgread` 或独立的 ACadSharp。转换与回读可走不同程序。另用两个独立绘图引擎比较 PDF。缺少读写工具时保留可用的 PDF，DWG 相关证据标为 `pending_confirmation`。可用路线均转换失败或回读不一致时报告失败。此流程不会自动切换到桌面 CAD。

只有在用户要求原生验收时，才用指定 CAD 检查独立副本。记录实际打开的成品、文件哈希、软件版本和检查项。桌面 CAD 另存或重打的文件只作核对。发现问题后修改代码或参数，重新生成文件并验收。开源验证通过不能证明桌面 CAD 的显示、夹点操作或关联更新已经通过。

---

## 1. 统一分级验收入口（CLI / MCP / Studio 同源报告）

CLI、MCP、HTTP API 与 Studio 使用 `run_unified_acceptance` 的统一报告（`cad-unified-acceptance/v1`）。报告逐项标注 `passed`、`failed` 或 `pending_confirmation`，并列出 `missing_evidence`。项目规则和视觉检查按参数加入。

| 检查项 ID | 核验内容 | `light`（日常改图） | `delivery`（正式交付） |
| :--- | :--- | :---: | :---: |
| `artifact_hash_freshness` | 校验当前 DXF/DWG/PDF 的 SHA-256 与同目录 `revision-report.json`、`comment-ledger.json`、`delivery-evidence.json`、`acceptance-report.json` 是否一致，杜绝改图后沿用过期验收结论 | 必选 | 必选 |
| `geometry_and_dimension_truth` | 重开 DXF 执行结构审计，并交叉核对 `DIMENSION` / 直径引线显示数值与真实定义点距离、同心圆孔直径，拦截篡改文字与炸开假标注 | 必选 | 必选 |
| `modification_scope_untouched` | 基于 `compare_untouched` 与局部邻域审查，确保改图仅触碰授权句柄/框选范围，范围外图元零误伤 | 有基线时必选 | 有基线时必选 |
| `cross_drawing_set_consistency` | 基于 `cad-drawing-set/v1` 清单跨图纸实测配合孔轴、螺栓孔距等真实物理几何尺寸 | 有清单时必选 | 有清单时必选 |
| `comment_ledger_verification` | 校验哈希绑定批注账本（`cad-comment-ledger/v1`）；含未核销 `manual_checks` 时自动标记 `pending_confirmation` 并列出待人工确认项 | 有账本时必选 | 有账本时必选 |
| `formal_dwg_pdf_delivery` | DWG 重开、隔离副本代表性对象可编辑、DXF 回读结构等价、单/多页 PDF 独立重打逐页比对。默认 `--driver opensource`，可另外指定桌面 CAD 验收。 | 标记 `pending_confirmation`（列出待补证据） | **必选**（缺任何一项交付证据均不放行 `passed`） |
| `dimension_provenance_and_assumptions` | 尺寸来源三分类溯源（`user_specified` / `derived` / `system_assumed`）与 DXF 特征/BOM 数量回读核验；若存在未确认的装配配合默认尺寸（`schematic_only`），自动标记 `pending_confirmation` | 绑定 `drawing-spec.json` 时必选 | 绑定 `drawing-spec.json` 时必选 |
| `project_editability` | 按项目规则检查已交付 DWG 的图层状态、对象数量和类型、边界关联及视口 | 不接受项目规则 | 指定规则时必选 |
| `visual_containment_gate` | 检查图框、标题栏、文字和符号冲突，可产生红线定位图 | 可选 | 可选 |
| `drawing_quality` | 按项目文件复核标注、文字、图层、边界、轮廓与交付要求 | 指定规则时必选 | 指定规则时必选 |

修改后验收会对照原图和目标两个版本。模型空间和图纸空间均检查尺寸的显示块及其箭头。轻量比较可从绑定两个版本的新版修订报告中读取事前计划，空的 `authorized_handles` 表示未授权改动原图元。旧报告只有在版本匹配时才可作历史对照。正式交付时请独立提供授权范围。框选区域与已绑定的事前计划同时存在时，修改须同时满足两者。

同时传入原图元名单和框选范围时，两者都有效，即使不附修订报告也会检查。对象编号应按列表传递，选区应包含四个有限坐标。请把验收报告放在能覆盖相关交付件的项目目录内。例如图纸在 `sheet/`、交付证据在 `products/` 时，可把报告放在两者共同的项目目录。另存到无关目录后，复查可能因 `delivery_evidence:unsafe_path` 而无法确认交付记录。

几何核验的 `evidence.legacy_audit_status` 和 `evidence.legacy_issue_counts` 分别记录旧图审计状态与各类问题数量。DXF 结构审计无错误时，仍可能有未声明单位、空白文字或端点间隙。发现 `UNITLESS_DRAWING` 时，先确认图纸单位和导入比例。发现 `OPEN_CONTOUR_GAP` 时，按用途检查轮廓。接线图可用 `cad-skill audit-sld <图纸.dxf> --json` 对照设备和母线连接，保留开关符号的设计断口。切割轮廓须逐处确认闭合。报告会保留原有提示，程序不会自动吸附这些端点。

### 项目图纸质量规则

在轻量检查和正式交付前，都可以用 `--quality-rules` 指定项目质量文件。未提供时保留既有验收条件。项目文件只增加约束，不能放宽原检查。规则须有 `"schema": "cad-drawing-quality/v1"` 和至少一项检查。遇到未知字段、重复 JSON 键、非有限值或无效边框时，先修正规则再运行。

[示例规则](../examples/drawing-quality.json)对应公开板件的 DIM 和 OUTLINE 层。进入项目根目录，使用已安装的命令行工具执行以下两次检查。给每份报告选用新文件名。

```text
cad-skill acceptance examples/public-regressions/case-01-fake-dim-wrong-geometry/inputs/fixed-mm.dxf --quality-rules examples/drawing-quality.json --out check-fixed.json --fail-on-pending --json
cad-skill acceptance examples/public-regressions/case-01-fake-dim-wrong-geometry/inputs/faulty_plate.dxf --quality-rules examples/drawing-quality.json --out check-faulty.json --fail-on-pending --json
```

第一份的两个标注有几何依据，`drawing_quality` 应通过。第二份有一处标注 100 而实测为 85，可按句柄定位。该目录同时含有故意设置配合错误的 `drawing-set.json`。直接运行这两条命令时，跨图检查会使两份总报告都失败。要单独演示单图验收，可把两份示例 DXF 复制到全新空目录，保留原示例及清单，再对副本运行检查。正式项目保留实际关联清单。

示例中的绝对偏差 0.01 mm 仅适用于该演示。采用其他订单前，请根据项目要求调整以下内容。

尺寸先按图形单位换算，再按每个标注的 `DIMLFAC` 复核。项目绝对偏差同时约束图上几何和换算后的毫米读数。以毫米图为例，50 mm 的图上线段按 1∶2 标为 100 mm，绝对偏差 0.01 mm、相对偏差 0 时，显示 100.015 mm 会失败。记录中的 `absolute_tolerance_drawing` 和 `absolute_tolerance_display` 分别保留两种限值。自动标注按尺寸样式核对显示舍入。明确的直径与半径混淆、孔数或公差冲突会在报告中指出，缺少可核对的可见文字时保留待确认。

复用报告前，检查图纸摘要、绑定文件和图纸哈希核验记录。三者指向不同版本时重新验收。不能只替换报告里的图名或摘要。

| 要检查的内容 | 规则与证据 |
| --- | --- |
| 原生尺寸 | 用 `dimensions.absolute_mm` 和 `dimensions.relative` 同时指定绝对、相对容差，用 `minimum_count` 设置模型空间最少尺寸数。结合原文、可见标注块、比例、定义点和实际几何复核。单位不明、几何无法唯一关联时保留待确认。 |
| 文字、图签 | `reject_damaged_text` 检查损坏文本。`require_glyph_coverage` 另查可解析字体的字形，缺少可用字库证据时留待复核。`required_title_fields` 可指定 `label`、`value`、`layout` 和 `layer`。图号空白、占位值、隐藏字段不能满足要求。 |
| 图面 | 用 `visual_gate` 检查重叠等图面问题。指定 `model_inner_border_mm` 或 `model_titleblock_zone_mm` 会同时启用图面检查。范围是模型空间的毫米坐标 `[xmin, ymin, xmax, ymax]`。图签字段按定位点核对，另看文字边界和打印预览。 |
| 图层、视口和轮廓 | `require_declared_layers` 和 `reject_duplicate_handles` 检查图层声明和重复句柄。`layers`、`viewports` 使用下节同名选择条件检查源 DXF。只将有约束的模型图层列入 `reject_duplicates_on`、`reject_gaps_on`。后者复用旧图审计的近端点间隙检测。切割前仍需确认完整轮廓和净面积，保留接线符号的设计断口。 |
| 交付 | `pdf_page_count` 比对已经验证并绑定的 PDF 页数。缺少正式交付证据时保留待确认。另用 `--editability-rules` 指定 DWG 回读要求。 |

同时请求自动图面检查（含输出红线）并指定项目边界时，系统分别核对自动识别的图框和项目范围。在 `checks_by_id` 下查看 `visual_containment_gate` 与 `project_visual_containment_gate`。任一检查失败都会阻止交付。红线文件只标记首先发现问题的那组范围，另一组的坐标和冲突见报告。未识别到图框时，自动检查不能证明图元均在框内。

`reject_duplicates_on` 还可识别同层整条重合的圆弧、椭圆和普通二维多段线，包括闭合轮廓换起点和反向绘制。遇到样条、块参照等尚不能可靠判定的对象，查看 `unverified_duplicate_geometry` 中的句柄。局部重合、不同分段和等效曲线需要进一步复核。修订前后还会比较布局中标注显示块及嵌套引用的变化，布局上的真实长度仍需结合视口比例单独复查。

检查同心圆标注时，按完整直径计算偏差。两个引出端各偏 0.008 mm 可能造成直径偏差 0.016 mm。隐藏、冻结、不打印或完全透明的圆和圆弧不能作为可见孔数与直径的依据。即使缺口仅出现在内部图块中，也要看父级图块的可见性。

项目规定的最小尺寸数独立生效。圆轴可能用一个直径替代两个相同的径向跨度。若只有外径和总长，不能据此推断台阶长度、槽深、横孔、配合或公差已经核对。请按零件图要求补齐有依据的特征尺寸，避免重复标数来满足条数。

MCP 的 `cad_run_acceptance` 和 HTTP 的 `POST /api/v1/tasks/acceptance` 接收授权目录内的 `quality_rules_path`。在 `checks_by_id.drawing_quality.evidence` 查看实际采用的规则、源图与规则文件的 SHA-256、测量值、`findings` 和 `pending`。普通 HTTP 请求兼容已有的评分入口。若白名单只允许验收，则直接走验收入口。显式请求图面检查或红线输出需要验收权限。只读模式下可通过评分入口做轻量复核。

使用 `cad_score_drawing` 或 `POST /api/v1/tasks/score` 时同时传入 `include_unified_acceptance=true`。从 `unified_acceptance.status` 读取验收结论，证据位于 `unified_acceptance.checks_by_id.drawing_quality.evidence`。顶层 `status=scored` 表示评分已完成。换版后重新验收。批量任务可用 `--fail-on-pending` 阻止证据不足的图纸进入交付。

### 按项目验收可编辑对象

已有 DWG 可以直接只读检查。下面的 JSON 示例要求模型空间 DIM 层至少有一个原生尺寸，FILL 层有可追溯到有效边界的关联填充，出图布局 VP 层的视口锁定为 1:50（纸面与模型采用相同单位时比例为 0.02）。将图层、布局和数量改成项目要求，保存为 `project-rules.json`。

```json
{
  "schema": "cad-project-editability/v1",
  "layers": [
    {"layer": "DIM", "allowed_types": ["DIMENSION"], "minimum_counts": {"DIMENSION": 1},
     "locked": false, "visible": true, "plottable": true, "color_aci": 3, "lineweight": 35},
    {"layer": "FILL", "associative_hatches": true}
  ],
  "viewports": [{"layout": "出图", "layer": "VP", "scale": 0.02, "locked": true}]
}
```

```text
cad-skill check-dwg-editability delivered.dwg --rules project-rules.json --json
cad-skill acceptance source.dxf --tier delivery --editability-rules project-rules.json --json
```

直接检查的退出码 0 表示通过，1 表示失败，2 表示输入无效或待补证据。正式验收报告将此项列为 `checks_by_id.project_editability`。两种入口都在临时副本上回读交付 DWG，记录规则、DWG 和回读 DXF 的 SHA-256。发现项按适用情况给出图层、对象句柄、布局、期望值和实测值。

项目需要限制底图或代理对象时，可在规则顶层或指定图层增加 `forbidden_objects`，可选值为 `proxy`、`underlay`、`image`、`xref`。天正旧图可按专业约定保留代理对象。检查结果针对所记录的转换器回读内容；转换丢失视口时会报缺失，需用原生 CAD 核对。

规则采用 UTF-8 JSON，可带 BOM。重复键、未知字段、矛盾的必需类型与允许类型都会拒绝。图层规则默认统计 `Model` 中的直接对象，可另填 `layout`。报告给出类型计数及至多 20 个样例句柄。关联填充至少要求一个 HATCH，并核对其边界句柄和反向关联。

- `visible` 表示图层打开且未全局冻结，`plottable` 表示允许打印。视口局部冻结和打印样式效果仍需检查成图。
- `color_aci` 使用 1 至 255 的索引色。`lineweight` 使用 DXF 组码 370 的整数，35 对应 0.35 mm，-3 表示默认值。PDF 的实际线宽还取决于 CTB。
- 视口规则排除纸面整体视口 1。可用 `viewport_id` 精确指定编号，所有匹配视口均需符合比例和锁定要求，找不到匹配项也会报错。

正式交付时，即使没有项目规则，DWG 回读也会核对同名图层的打印、开关、冻结、锁定、线宽、索引色、真彩色和线型。此检查包含 0 层，排除 CAD 固有的不打印层 Defpoints。`checks.dxf_readback_equivalence.layer_state_check` 给出源层数、比对层数及变化明细。

项目固定的 LibreDWG 0.15 Win64 发行包在写入 DWG 时可能把禁打层改为可打印。若源图明确设置了禁打层，且同目录的转换程序和库文件摘要均匹配，工具会在隔离进程中对临时 DWG 写回这些图层的打印位。写回前后会比较解码对象，随后再次从 DWG 独立导出 DXF 并核对图层及几何。写入或核对失败会阻止发布。其他版本和平台沿用原转换流程，仍需通过同样的回读检查。核对交付件时，请确认禁打对象保留在 DWG 中，并分别查看主 PDF 与复绘 PDF。

源 DXF 和 DWG 回读 DXF 在对象合并前分别检查原始记录。重复句柄会触发 `DXF_DUPLICATE_HANDLE`，即使模型图元数量和图面看似正常，也要检查指定的记录种类与句柄。转换 R12 时，在专用转换副本里避免把线型记录的句柄再次写进线型图案。保留线段长度和间隔，无法确认来源的线型句柄冲突会中止转换。

计算可编辑几何摘要时，点坐标、圆弧半径和文字高度等长度仍按六位小数记录。转换器可能把 `127.27668750000001` 写成 `127.2766875`。数值刚好在舍入中点附近时，仅在相距不超过 4 个浮点间隔且绝对差不超过 `1e-12` 图形单位的范围内，先还原为同一中点再舍入。该处理只用于摘要，源图、回读坐标和项目尺寸公差保持原样。

同一检查下的 `edit_geometry_check` 以 `cad-edit-geometry/v1` 记录源图与回读图的单位和可编辑对象摘要。摘要按布局或图块组织，允许转换器重排对象和重新编号。即使图元数量和外框一致，以下变化也可能触发 `ROUNDTRIP_EDIT_GEOMETRY_CHANGED`。

- 对象的几何位置、隐藏标志、线宽、颜色或线型覆盖，TEXT 和 MTEXT 的样式名、位置及排版参数变化。
- DIMENSION 的有效比例因子、精度、舍入增量、零抑制、十进制分隔符、线性单位格式、前后缀或匿名尺寸块中的显示文字变化。尺寸值需同时核对图面显示和重新生成后的实测值。
- HATCH 的填充角度、比例、边界几何、关联状态或关联对象的类型、图层、所属空间及反向引用变化。

- 有内容的图纸空间发生纸宽、纸高、方向、单位、边距、打印原点、比例或打印范围变化，或浮动视口的观察方向、目标点、扭转角发生变化。

严格回读还会检查已引用的文字样式。`edit_geometry_check.text_styles` 单列两边使用的样式数和变化字段。检查覆盖普通文字、多行文字、属性、块定义、标注重生时的文字样式和尺寸块中的文字。若同名样式的字体、大字体、固定字高、字宽因子、倾角或文字生成标志变化，会报告 `ROUNDTRIP_TEXT_STYLE_CHANGED`。文件名的大小写和路径分隔符按等价处理。此检查读取图内声明，不会按图内路径打开字体。接收端是否安装相同字库、内联富文本和实际纸面效果仍需另行核对。

旧记录缺少图层、可编辑几何或文字样式定义比对，或只有未标版本的几何摘要时，状态为 `pending_confirmation`。即使几何摘要标为 v1，仍应确认 `text_styles` 存在。缺少该记录时会提示 `text_style_check`，请在新目录重新验收。已记录但内容无效或前后不一致的证据不能通过。摘要不证明字体文件一致、同层同类对象之间的关联唯一，也无法证明原生 CAD 中的夹点编辑效果。请按项目规则和成图补验。

发现 `ROUNDTRIP_LAYER_STATE_CHANGED` 时，请检查明细中的图层和变化字段。例如，LibreDWG 0.15 曾将某张图纸中视口层的 `plottable` 从 `false` 改成了 `true`。PDF 仍可能隐藏该边框。遇到这种情况应保留源图和规则，换用能保留设置的可信转换器重新验收，并在 CAD 打印预览中复核。

若图纸空间只有浮动视口，LibreDWG 路径会在转换副本中补建主视口，避免首个浮动视口变成纸面整体视口。回读核对浮动视口的图层、中心、比例及锁定状态。转换器可能重新编号，只有项目指定 `viewport_id` 时才按原编号匹配。

若要求固定图幅，先在图纸副本中设置纸张和视口，再用 `--layout` 指定该布局并检查两份 PDF 的实际页面尺寸。对于按纸面毫米绘制的图框，可使用 1∶1 锁定视口。示例路面图为 420 × 297 mm，暖通说明表为 841 × 594 mm。直接打印 Model 默认在内容四周各加 6 mm，超大或极小图形还会自动调整比例。不要从图框文字推断成品纸张尺寸。

`ROUNDTRIP_PAPERSPACE_SETUP_DRIFT` 会列出布局名称、变化字段和两份设置。空白占位布局、等价比例、同尺寸纸张的名称和打印机名称不参与这一比对。`ROUNDTRIP_PAPERSPACE_VIEWPORT_DRIFT` 表示视口状态或几何变化。检查完整 DWG 时也会核对本次未打印的布局。

旧版 R12 图纸按源代码页读取。检查和预览会将文字中不可用本地编码表示的可打印 Unicode 转义还原为字符，例如 `\U+2300` 对应 ⌀。LibreDWG 编码前在独立副本中转存为 R2010，仍与原始图纸核对文字、几何、单位和图层状态。R12 的线段及文字可通过这些检查。若项目需要原生填充或尺寸，请显式配置 `HATCH` 和 `DIMENSION` 最低数量。

暖通图纸和机械图纸生成时用 `CAD_TITLEBLOCK` 扩展数据标记生成的标题栏字段或内部网格。审核时仍应检查其他文字、穿过标题栏边界的线条，以及材料引线与尺寸文字的相互遮挡。

用[机械板示例规则](../examples/project-editability.json)可在仓库根目录复核[毫米样图](../examples/public-regressions/case-01-fake-dim-wrong-geometry/inputs/fixed-mm.dxf)。为每次执行指定独立目录，复查 `acceptance.json`、Markdown 摘要、DWG、PDF、证据 JSON 及清单。

```text
cad-skill acceptance examples/public-regressions/case-01-fake-dim-wrong-geometry/inputs/fixed-mm.dxf --tier delivery --driver opensource --layout Model --editability-rules examples/project-editability.json --visual-gate --merkle-manifest --out output/plate-check/acceptance.json --delivery-dir output/plate-check/products --json
```

### 三端统一调用方式

1. **CLI**：
   ```bash
   # 日常改图轻量核验
   cad-skill acceptance path/to/drawing.dxf --tier light --json

   # 正式交付核验，待补证据时返回非零退出码
   cad-skill acceptance path/to/drawing.dxf --tier delivery --driver opensource --fail-on-pending --out output/acceptance-report.json --delivery-dir output/products --json
   ```
2. **MCP**：
   - `cad_run_acceptance` 使用 `tier="delivery"` 和 `driver_preference="opensource"`。`cad_score_drawing` 需要 `include_unified_acceptance=true` 和 `acceptance_tier="delivery"`。二者均可传 `editability_rules_path` 和 `plot_layouts`，规则文件需位于允许读取的目录。
   - 读取任务资源 `cad://tasks/{task_id}/acceptance`。
3. **HTTP & Web Studio (`/studio`)**：
   - `POST /api/v1/tasks/acceptance` / `GET /api/v1/tasks/{task_id}/acceptance`；
   - 在 `/studio` 顶部工具栏点击 **「🛡️ 分级验收」** 切换 `light` / `delivery` 档位并查看每项证据状态。

---

## 2. 正式 DWG/PDF 交付四项证据链 (`cad-delivery-evidence/v1`)

`cad_skill_core.cad_drivers.delivery_evidence.run_formal_delivery_verification` 将四项检查与文件 SHA-256 一起写入 `delivery-evidence.json`。默认流程审计从实际 DWG 回读的 DXF，复制并移动其中的代表性对象，核对原件未变，再比较图层、可编辑几何和两份独立绘制的 PDF。

另行指定 `--driver autocad`、`--driver zwcad` 或 `--driver gstarcad` 可调用原生控制台验收。以下四项描述原生验收的执行方式。比较报告时请以实际运行的驱动为准。

1. **保存后重开 (`dwg_reopen_audit`)**：在独立控制台进程中重新打开已落盘的 `.dwg` 执行 `_.AUDIT _Yes`，确认 0 错误且存在成功哨兵。
2. **代表性对象可编辑 (`representative_object_editability`)**：将已发布的 `.dwg` 拷贝至临时隔离沙箱（**绝不原位修改已发布 DWG，全程校验已发布 `.dwg` 的 SHA-256 零变动**），对代表性原生对象执行平移变换、`_.REGENALL`、重存与 `_.DXFOUT` 回验，确认原生标注/引线/多段线未炸开且几何坐标响应编辑。
3. **DXF 回读 (`dxf_readback_equivalence`)**：从交付 `.dwg` 原生导出 `readback.dxf`，通过 `verify_dxf_structural_equivalence` 比对源 DXF 与回读 DXF 的图层、图块、布局、样式、图元数量与包围盒范围。
4. **多页 PDF 独立重打并逐页比较 (`pdf_independent_replot_compare`)**：支持单布局或多布局多页合并出图，并在**第二个独立控制台进程**中重新打印全部布局生成对照 PDF，逐页比对页数、`MediaBox`/`CropBox` 尺寸、旋转角、矢量绘制算子签名、提取文本及可选光栅像素差异。

---

### 布局、文字与证据复用

- 开源复绘处理块、标注或图纸空间时，可能将文字转换为轮廓。复绘程序按图中实际用字检查缺字，在绘图上下文里临时绑定覆盖该样式全部字符的本地字库。`checks.pdf_independent_replot_compare.outline_font_replacements` 列出相关布局、样式、声明字体和选用字体，源 DXF 样式保留。可见文字缺字且无法完成复绘时，本次独立 PDF 验证失败。新生成的暖通图会对程序管理的默认文字样式核对字符覆盖。
- 轮廓页无法直接提取文字。按相同纸面坐标对照主图和复绘，逐项查看 ⌀、Ø、∅、±、° 和 ²。字体替换会引起字宽和字距差异，保留字体选择记录。仅凭页幅、图像相似度或存在笔画都不能证明文字正确。

- 重复 `--layout` 指定页序。`auto` 优先使用有内容的图纸空间布局，没有时使用 Model。`all` 包括 Model 和所有图纸空间布局。中文布局可用开源出图路径，原生控制台不能安全表示名称时会拒绝，避免漏页。
- `--driver opensource` 以磁盘上保存的 DXF 为准。查看 `delivery-evidence.json` 中的 `driver.engine_attempts`、`driver.engine_id`、`driver.readback_engine_id` 和 `driver.fallback_used`，确认实际采用的程序。所有尺寸的图纸都解析 DWG 回读数据。`checks.dwg_reopen_audit` 记录 `readback_dxf_sha256` 和 `conversion_reused`。后者为真时复用同一源图和工具版本的转换文件，每次仍在独立副本上检查对象并重打。主 PDF 由 ReportLab 按 CTB 输出，对照 PDF 由 Matplotlib 绘制。
- 对照 PDF 按回读图中的图层线宽和实体覆盖值重打，将毫米换算成 PDF 点，线宽不随模型单位改变。自定义 CTB 的改色和线宽请以主 PDF 的打印样式检查为准。中心线应在 DXF 图层或实体上显式指定 `CENTER` 或 `DASHDOT`。如果只将图层命名为 `CENTER` 并保留连续线型，主图按图层用途绘制的点划线可能在独立重打时变为实线。
- 开源矢量出图对普通文字按所用字体的大写字母高度换算 PDF 字号。复核 `TEXT` 的宽度因子、`MTEXT` 的行距和旋转后的锚点。`MTEXT.width` 是换行框宽度，不能当作字宽倍数。启用可编辑几何比对时会检查多行文字的行距因子与行距样式。复杂行内格式、自动换行、替代字体和转轮廓的文字需要在两份 PDF 中放大复核。
- 按模型内容自适应纸幅时会为实际排字宽度留出空间。已有图纸空间仍按指定纸幅和视口打印。升级出图程序或更换字体后重新出图和验收，抽查数字字高、中文标题、工程符号和相邻标注的净距，不沿用旧预览作新图证据。
- `checks.representative_object_editability.probe` 记录从未锁定、未冻结图层选取的回读对象。开源检查复制一个 LINE、CIRCLE、ARC、LWPOLYLINE、TEXT 或 MTEXT，核实副本位移、移除副本并检查原件未移动。没有合适对象时保留 `pending_confirmation`。项目要求的标注、关联填充和视口请另配 `--editability-rules`。原生界面中的夹点、关联更新及指定打印机效果仍待单独验证。
- 需要核对已渲染尺寸文字、定义点测量值、单位及比例。双引擎比对还会核对可提取的中文字形及工程符号。`PDF_PAGE_SOURCE_TEXT_MISMATCH` 表示与源图标注不符，不能用 Φ 直接代替 ⌀、Ø 或 ∅。重打页面的文字可能是轮廓，应同时检查实际 PDF 和放大预览。
- `--visual-gate` 可配合 `--emit-redline-dxf` 与 `--emit-redline-png` 定位冲突。为图框和标题栏提供可识别的边界，报告未识别的区域应另行人工复核。
- 复用已有证据时可指定 `--no-native --delivery-evidence <证据文件>`，并传入相同的布局页序与规则。旧开源证据缺少回读哈希或对象编辑记录时保留 `pending_confirmation`。请在新目录用 `--tier delivery --run-native --driver opensource` 重新生成证据。这里的 `--run-native` 是兼容旧版的验收执行开关。配合 `--driver opensource` 时仍用离线引擎，无需启动桌面 CAD。
- 归档源 DXF、交付物、规则和证据原件。即使未指定项目规则，复核已通过的交付报告时也会核对独立证据、DWG 和 PDF 的 SHA-256、页数、逐页结论和开源 CTB 页序。文件哈希相符但报告缺少转换复用标记时仍需补证。原生控制台使用相同引擎重打，两个文件可逐字节相同。
- 更改源文件、规则、交付文件或页序后重新验收。DWG、PDF 同名时交付程序分配版本后缀，以报告的实际路径为准。结构回读比较使用已保存的文件。启用可编辑几何比对时，也核对文字位置、方向、字高、宽度及对象隐藏和线宽设置。外框范围相同的图纸仍可能存在这些差异。

### Windows 上的交付文件保护

机械二维任务和 Core Console 输出先在交付目录写完临时文件。Windows 拒绝创建硬链接或卷不支持该操作时，仅对系统错误 1、5、50 尝试同目录改名。程序通过同一个文件句柄核对文件身份和 SHA-256，改名时禁止替换已有文件。若同名图纸在交付期间出现，任务报错并保留那份图纸。外部参照预览也会拒绝覆盖同名 DXF。

机械二维任务最后写入 `pipeline-owned*.json`。交付失败时只回滚身份和内容都与本次记录一致的文件。遇到文件占用、校验失败或报告列出遗留文件时，请保留原件，检查当前输出与失败记录后在新目录重试。不能凭目录内存在 DWG、PDF 或预览图判定交付成功。

## 3. 公开可复现反例与审图沉淀飞轮

仓库在 [`examples/public-regressions/`](../examples/public-regressions/README.md) 提供了三组带公开输入、固定命令、预期结论与检查报告的标准反例：
- `case-01-fake-dim-wrong-geometry`：标注数字正确但实际几何错误；
- `case-02-collateral-entity-damage`：局部修改误伤其他图元；
- `case-03-stale-acceptance-after-edit`：图纸改了却沿用旧验收结果。

在审图过程中发现的新问题可通过 `--record-regression-dir`、`cad_manage_regressions(action="capture_acceptance")` 或 Studio 验收面板一键沉淀为同构回归包。

---

## 4. P&ID 工艺管道及仪表流程图拓扑网表核验 (`verify_pid_netlist`)

针对工艺管道及仪表流程图（P&ID），可通过过程检查入口显式开启拓扑网表提取（`cad-pid-netlist/v1`）与连通/流向校核（`cad-pid-verification/v1`）：

1. **调用入口**：
   - **MCP**：`cad_get_drawing_process(dxf_path="path/to/pid.dxf", verify_pid_netlist=true)`（或传入 `task_id`）；
   - **HTTP**：`POST /api/v1/process`，请求体 `{"dxf_path": "path/to/pid.dxf", "verify_pid_netlist": true}`。
2. **适用图元与识别规则**：
   - **工艺管线导体**：连续实线图层上的 `LINE`、`LWPOLYLINE`（支持半圆跨线跳线 `bulge` / `ARC` 绝缘桥接）、`POLYLINE`、`ARC`、`SPLINE`（自动排除虚线仪表信号线 `SIGNAL` 及图框、标题栏、尺寸标注图层）；
   - **设备、阀门、仪表与管线号**：带位号标注（如 `TK-101`、`P-101`、`V-201`、`E-101`）的设备图块 `INSERT` 或闭合轮廓、单向止回阀图块（`CHECK_VALVE` 方向三角/图块）、仪表圆泡（`PI`/`TI`/`FI`/`LI`）及管段流股编号（如 `P-101-DN100`、`CW-201-DN100`）；
   - **四类拓扑缺陷校核**：悬空断管端（`DANGLING_NET_END`）、未标注管线流股（`UNLABELLED_STREAM`）、同支路串联止回阀流向冲突（`CHECK_VALVE_DIRECTION_CONFLICT`）、不同介质管线号无隔离串接（`UNINTENDED_CROSS_CONNECTION`）。
3. **“未识别拓扑 / 零可验管网”门禁规则（`status="unverified"`）**：
   - 当显式请求 `verify_pid_netlist=true`，但图纸中识别出 **0 条工艺管线（`conductor_count == 0`）或 0 个可验证网络（`net_count == 0`）** 时（例如仅识别出带位号设备而无连接管线、或仅有标题文字的 DXF），`pid_verification` 绝不按“0 条违规”放行 `passed`，而是返回 `status="unverified"`、`verified=false`、`passed=false`、`unverified_reason`，并在 `recognized_counts` / `netlist_summary` 中附带实际识别到的设备/元件数、管线数、节点数与网络数。
