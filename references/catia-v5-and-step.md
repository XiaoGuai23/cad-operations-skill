# CATIA V5 与 STEP 离线审图

Read native parts and flat assembly records locally. Keep the original files, the returned review status and the source of each geometry separate. A successful file round trip does not establish CATIA compatibility or design intent.

## 选择输入

| 手头的文件 | 第一步 | 可以核对的内容 |
| --- | --- | --- |
| 单个 CATPart | `inspect-catpart` | 容器和文档标识。可选读取器还能报告几何类型、面、边和转换风险 |
| 带独立平面填充的 CATPart | `convert-step --include-planar-fills` | 检查实体、受支持的独立平面片及辅助曲线，导出混合几何审图件 |
| 单个 CATProduct | `read-xcaf-bom` | 在支持的记录中识别装配名、候选零件、实例名、引用及位置记录 |
| CATProduct 及各 CATPart | 预检时逐个指定 `--component` | 文档标识、零件名、使用次数、遗漏和多余文件 |
| 上述原生装配及同版毫米 STL | 预检后用 `convert-step` | 检查平级装配的零件形状和摆放位置，导出并回读装配 STEP |
| STEP 或 STP | `project-hlr` | 带图框的消隐投影、剖视、尺寸和支持的装配明细 |
| 原生文件及同版 STEP | 依目的选择 `--reference-step` 或 `--companion-step` | 前者仅比对单件，后者直接提供出图几何。二者互斥 |

默认使用本地代码。无需安装、启动或连接 CATIA。只读显式选择的文件，不枚举相邻目录，也不打开模型中提到的外部路径。保留原图和先前的交付文件。以 JSON 返回的实际路径为准，重复任务可能生成带序号的文件或新目录。

## 环境和边界

- 支持部分原生 `V5_CFV2` 文件。仅识别已验证记录，遇到不支持的目录、编码或记录布局时停止或保留未解析状态。单件预检和装配预检的主文件上限各为 64 MiB，单个原生零件转换上限 256 MiB，配套或导出的 STEP 上限 512 MiB。Studio 的上传限制单独生效。
- CATProduct 记录解析使用内置代码。CATPart 只读预检在没有可信读取器时仍可返回容器信息。读取器报告的面数或体数不保证实体闭合。
- 原生 CATPart 几何路线使用 [cadmpeg 0.7.8](https://github.com/cadmpeg/cadmpeg/releases/tag/v0.7.8) Windows CLI 及本项目的 `step-hlr` 可选依赖（OpenCASCADE）。参阅 [上游支持范围](https://github.com/cadmpeg/cadmpeg/blob/main/docs/format-support.md#catia-v5-catpart)。这些组件与图纸分开部署，项目不从用户文件夹或 PATH 搜索读取器。
- 只认已核对的 `cadmpeg.exe`，其 SHA-256 为 `30b6f5bb9c7b944d08cce61fcfc34db73b9cf648600abc796989345589ab19bf`。在源码仓库中可放置于 `output/tools/cad-operations/cadmpeg-0.7.8/cadmpeg.exe`。已打包运行时由启动进程显式给出 `CAD_SKILL_CADMPEG_EXE` 绝对路径。无需更改注册表、系统环境或全局设置。读取器和第三方样例均未随 Python 包分发。
- 只处理可信的本地设计数据。原生读取器有超时和大小限制。OpenCASCADE 在生成三角网格时的内存占用仍与模型复杂度有关。

## 原生零件

```powershell
cad-skill project-3d part.CATPart --action inspect-catpart --json
cad-skill project-3d part.CATPart --action convert-step --out review/part --json
cad-skill project-3d part.CATPart --action convert-step --reference-step same-revision.stp --out review/checked --json
cad-skill project-3d part.CATPart --action convert-step --include-planar-fills --out review/mixed --json
cad-skill project-3d part.CATPart --views front top left --section half --out review/views --json
```

1. 先看 `reader_status`、`entity_counts`、`geometry_counts` 与 `blocking_reasons`。`checked` 表示已收到诊断。`conversion_status` 的 `not_verified` 表示尚需转档实测，`blocked` 表示已发现问题，`unknown` 表示证据不足。未读出的计数保持未知。读取器明确返回未知曲线或曲面时，`warnings` 会提示可能缺面或轮廓不闭合。混有两种文档类型记录的容器不在支持范围。
2. 转换在临时目录进行。检查读取器报告、导出文件指纹、实体和面数、单位、拓扑、自相交、体积及包围盒。已知缺面、无效实体或未解析的关键几何会阻止发布。请保留返回的 `source_import`，其中包含材料、建模历史及 PMI 等转移限制。
3. `--reference-step` 只针对原生单件转换、投影和解析投影。独立比较实体数、包围盒、质心、体积、表面积及双向表面采样。原生转换失败时不会用参考件替换。参考件应处于同一单位、坐标系和设计版本。
4. 若只需用配套几何出图，显式指定 `--companion-step`。检查 `method=explicit_companion_step` 和 `native_geometry_read=false`。单件与配套 STEP 的同版关系仍需人工确认。

### 判断恢复结果

预检的 `native_recovery_attempted=false` 表示尚未执行恢复。原始阻断原因会保留。对只有未解载体的单实体或仅保留游离顶点且边界记录缺失的特定输入，预检会提示用 `convert-step` 实测。预检被读取器拒绝时，转换状态仍是 `unknown`。任何预检结果都不能代替 STEP 实体回读。

原始导出有损时，程序仅对受支持的诊断组合尝试第二次解析。临时 CADIR 上限为 160 MiB。保留 `source_import.conversion` 下的初读损失、原始导出遗漏或拒绝信息、修复方法和文件指纹。按 `repairs` 逐项检查以下证据。

- 相贯线、球面与周期接缝、直纹面、滚动球圆角、偏置面及旋转面需要可追溯的支撑面、参数或边界。存在样条近似、裁剪延伸或端点差时，查看对应采样记录和 `warnings`。采样最大值不代表连续误差上界。
- 单个原生文档实体可以包含多个互不相交的实体区域。恢复后按区域检查面、非退化边和顶点数，并检查区域是否重叠。一个区域的多余面不能补偿另一区域的缺面。
- `native_cgm_cgr_boundary_graph` 只处理已识别的单体边界缺失。要求 CGM 曲面、顶点和边参数与内嵌 CGR 的标识及有向边界一致，逐边验证两侧使用方向，重新导出解析面或样条面。显示三角网格只供核对。此路径的原文件上限为 128 MiB，CGR 和 STEP 的筛查网格分别最多 20 万、50 万片，每块最多 10 万片。检查体积、面积、包围盒和双向距离，距离限值 0.04 mm。该缓存与零件同源，不能代替独立参考。
- 只接受完整的严格导出和回读。未能唯一绑定载体、边界相互矛盾、丢面或实体自交时，不发布候选件。转换仍保持 `partial`，真实 CATIA 验收待验证。

### 带独立平面的审图件

默认要求实体闭合，已解码的混合模型不会被静默删面。如果读取器只交付实体，但原生对象图另有 Fill 声明，报告会标记 `geometry_scope=solid_only_unresolved_native_fills` 和 `unresolved_native_fills=true`。此时只核实了实体范围。目录中出现类名不能证明存在片面。

如需核对片面，在单个原生 CATPart 的 `convert-step` 中显式使用 `--include-planar-fills`。不能同时指定参考 STEP、配套 STEP 或装配参数。普通实体仍按原流程导出。检查 `source_import.conversion.native_fill_inventory`：

- `retained` 表示解码时已有片体，已用草图、端点、边和环逐一核对。当前支持一个填充特征的两条独立三角轮廓。
- `reconstructed_for_review` 表示已从原生草图或 CGM 数据恢复片面。核对 `repairs[].profiles` 及 `reconstructed_sheet_count`。支持经过验证的双三角片、矩形、圆片和圆环记录。圆环仅包含最终裁切结果。不会把裁切前的整圆片叠加到圆环上。补充片面时原实体 STEP 和混合 STEP 上限均为 16 MiB。
- `unresolved` 表示缺少完整证据。显式要求片面时，无法唯一核对对应边界的文件会拒绝发布。保留原文件供复核。

混合结果 `review-with-fills.step` 标记为 `solid_only=false` 和 `geometry_scope=solid_and_planar_fills`。`face_count` 包括独立平面片。体积、包围盒和质心仅计实体。自交检查分别针对实体与每个面片。检查 `sheets[].distance_to_solid_mm`。重建圆片或圆环时，`sheet_within_solid_tolerance=true` 表示最小距离不超过 0.000001 mm。零距离可能对应贴合、内含或穿过，辅助线和面片不参与组合布尔验证。片面的显隐、抑制状态、历史特征及全模型等价性均待验证。混合件仅供审图，禁止作为纯实体投影或装配输入。

## 平级装配

```powershell
cad-skill project-3d fixture.CATProduct --action read-xcaf-bom --json
cad-skill project-3d fixture.CATProduct --action read-xcaf-bom --component base.CATPart --component pin.CATPart --json

$parts = @('--component','base.CATPart','--component','pin.CATPart',
           '--assembly-stl-mm','fixture.stl','--part-stl-mm','base.stl','--part-stl-mm','pin.stl')
cad-skill project-3d fixture.CATProduct --action read-xcaf-bom @parts --json
cad-skill project-3d fixture.CATProduct --action convert-step @parts --out review/assembly --json
```

- 每个被引用文档提供一个明确版本。同一零件使用四次，只提供一个文件。每类输入列表最多 256 个文件。文档 ID 一致不能证明版本一致。检查 `component_check` 下的未匹配实例、名称冲突和多余文件。
- 总装和各零件均需同版、命名的二进制 STL。总装按组件保留独立段，零件使用局部坐标，三角形和顶点顺序须一一对应。STL 自身无单位，只有确认是毫米后才能使用这些参数。网格仅用于独立核对，导出的实体几何来自原生 CATPart。
- `position_record_link_count` 是已关联到实例的原生位置记录数。`placement_check.native_link_match_count` 是与网格逐点相符的记录数。原生变换逐点误差不得超过 0.0001 mm。缺失位置属性时，仅允许独立网格逐点证实的单位变换。它单独计入预检的 `identity_only_count` 和导出报告的 `stl_identity_count`。同一路径、硬链接或同内容副本不能用来证明自身位置。
- 仅有一个实例缺少原生位置时，若零件文档和实例链唯一、无别名歧义，程序还会按原坐标核对 CATPart 缓存的显示三角面、零件 STL 和总装 STL 的对应分段。仅在三份网格的顶点顺序、朝向和坐标完全一致时，才在该实例的 `display_mesh_check` 记录 `exact_ordered_match`。可分别查看预检的 `placement_check.placements` 和转换报告的 `occurrences`。
- 显示网格与 STL 可能同源。`cgr_topology=unverified` 时仅确认显示数据相符，未核实显示网格拓扑。即使为 `checked`，也不能据此证明解析曲面或原生位置。该实例仍标为 `stl_identity_only`，需要人工核对。没有附加记录时，不推断网格相同或不同。
- 零件名与 STL 标签不同，必须唯一对应原生文档标识、明确给出的零件文件和 STL 文件名。核对零件实体、壳、双向表面采样与所有实例的原生位置后，才允许在 `verified_stl_aliases` 中记录别名，装配仍使用原生名称。禁止仅按名称或文件顺序分配。
- 按连通壳核对网格数量与朝向。内外壳并存时逐壳核对边界与方向。相邻面分段不一致仅在同一条原生裁剪边提供唯一证据时核对，不吸附网格。规则圆柱内接棱柱的弦差修正仅用于体积筛查，保留未修正的差值。无法核实的开口、位置冲突、缺件和不支持的嵌套记录均阻止导出。
- `placement_check.requires_native_trim_check=true` 表示网格预检没有足够证据。可用相同输入执行 `convert-step`，以原生裁剪边核查网格接缝。正式转换仍需要逐项通过几何和位置检查。检查 `unresolved_fill_components` 中只导出了实体的零件。
- 输出前再次检查原件指纹。STEP 回读核对共享定义、名称、实例、各实例变换、实体数和体积。投影时按零件定义汇总数量，使用 XCAF 时逐实例核对名称、位置和独立实体数。一个多实体零件仍计作一个实例。
- 有同版装配 STEP 时也可以直接出图。配套检查会筛查名称冲突。若两边都是平级结构且原生链接齐全，还会逐一核对分组和数量。名称或数量匹配不能证明几何和摆放位置一致。
- 对于唯一同名且有独立原生位置记录的平级实例，`structure_check.translation_comparison` 会假设坐标系一致、单位为毫米，比较三个平移分量。相差超过 0.0001 mm 时提示复核，记录从零开始的 STEP 实例下标。改变导出原点或单位也会触发提示。此项不确认旋转、身份或摆放，不会修改原始位姿。缺少位置记录的实例归入未比较项。

## 投影和验收

带图框的线性外形尺寸优先使用与网格六个边界坐标均相符的 STEP 实体范围，见 `dimension_metadata.envelope`。若 STEP 解析不可用或范围不符，则保留网格量测来源。请单独核对直径、孔组和轮廓，不要将外形尺寸的来源套用到全部标注。

当 STEP 实体与离散网格的外形跨度会显示成不同的两位小数时，带图框的非装配主、俯、左三视图会尝试从实体重新消隐。仅对已核实边界、未剖切的完整三视图启用。程序核对六个边界、各视图跨度和实际标注方向的舍入值。沿模型轴的几何校核限值为 0.001 mm。圆和圆弧保留原生对象，其他复杂曲线可以采用折线近似。

查看 `dimension_metadata.envelope.reprojection` 判断是否触发。状态为 `corroborated` 时可查各视图的跨度和最大偏差。若超出计算上限、曲线不支持或无法相互验证，程序保留网格路径并提示复测。整体结果可能为 `partial` 或 `failed`。原有原生文件和装配复核要求继续生效。

同一视图内，重叠直线和同圆弧段优先保留可见部分。程序按整条采样路径核实重复隐线，保留真实断口。没有独立圆边支持的球形轮廓不能据此认定孔或螺纹。对短尺寸文字，原排布发生碰撞后可以向外换道，重开文件后仍须检查文字、线条与视图间距。

核对外形尺寸时只取实体并集。单独的辅助轴线可能非常长。`project-step` 对含实体的模型会过滤独立点和线，并在发生过滤时返回 `auxiliary_geometry_omitted=true`。对解析消隐的空结果或不完整面集，程序保持原曲面和相机不变，仅复制拓扑重试一次，在对应视图记录 `hlr_retry`。重试后仍缺可见线的视图不会作为成功图纸发布。复查圆弧的方向和长度，尤其是零度附近的极短弧。

带尺寸的小零件和小型装配使用自动比例时，会先按文字高度和纸面可用空间选择标准放大比例，再交给布局检查。返回值 `scale` 取实际出图比例。原尺寸解析投影保持 1∶1。图幅不足时请核对返回的比例和尺寸读数，避免拿纸面长度当作零件长度。

外部模型的主、俯、左视图按共用投影轴成组排布。标题栏或明细表挡住左视图时，先尝试整体移动，放不下再由既有比例选择流程处理。对带有视图映射的完整投影，出图审计会从写出的 DXF 重读可见轮廓，比较主俯视图的左右边界、主左视图的上下边界及俯左视图的深度。差值超过纸面 0.01 mm 时记录 `LAYOUT_PROJECTION_ALIGNMENT`。这是排版检查，不能当作制造公差。剖切图和无映射的独立 DXF 不套用该检查。

径向尺寸排布时要给文字留出可见轮廓和隐线以外的空间。请同时检查 `task_status`、出图审计和标注引线。对仅有 STEP 的投影，即使出图成功，也需要核对 STEP 来源、辅助几何和原生模型版本。

隐藏线投影生成的外形尺寸标为 `origin=derived`。水平、垂直尺寸沿标注方向测量，定义点取相应视图可见轮廓上的极值点。原生尺寸保留测量值，按图纸精度显示，例如厚度 3.0378 mm 在两位小数下显示为 3.04 mm。用[项目图纸质量规则](unified-acceptance-and-delivery.md#项目图纸质量规则)复核时可以分别检查尺寸定义点、测量值与显示值。0.01 mm 等验收阈值只适用于本次图纸核对，不能据此推导源模型的设计公差、装配定位精度或加工许可。

```powershell
cad-skill project-3d fixture.CATProduct --companion-step review/assembly/assembly.step --out review/sheet --json
cad-skill project-3d fixture.step --action read-xcaf-bom --json
cad-skill project-3d part.step --section full --y-plane 0 --sheet-size A3 --scale 1:2 --out review/section --json
cad-skill project-3d fixture.step --action project-analytic-hlr --out review/model-space --json
```

带图框的 `project-hlr` 采用第一角画法。可选主视图全剖或半剖。未指定 Y 时取包围盒中点。检查可见线和隐藏线交接、剖面线、中文与直径符号，并在回读后核对 `DIMENSION` 的测量值与 `DIMLFAC`。图上孔径来自已识别几何，不能据此补写配合、公差或螺纹。装配明细按定义汇总，完整表见 CSV 和 JSON。缺少可信位置依据时不生成序号引线。

可提取 STEP 圆边时，`dimension_metadata.circle_edge_check` 逐个核对正投影视图的可见整圆。只合并同一深度、同圆心、同半径的共面圆弧，按角度覆盖范围判断是否完整。圆心坐标以模型原点为基准，沿该视图水平、竖直方向计量，单位为毫米。分量匹配上限为 0.0003 mm。多个深度的整圆可能投影到同一个位置。匹配数不能代替孔数、深度、通盲孔或 PMI 判定。剖切的主视图和轴测图不参与核对，缺失、超限和未匹配的记录均待复核。

投影图审查中的 `dfm_audit.basis=projected_2d_screening` 表示仅按二维轮廓筛查。沉孔、台阶、不同深度的同心圆在投影中可能重合。图上孔边距和薄壁警告仍需在三维实体上复核。

原尺寸 `project-analytic-hlr` 面向 STEP 或支持的原生单件。使用装配时直接选择已核对的装配 STEP。检查返回的 `engine` 和剖视元数据，半剖等路线可能使用网格。几何核验与交付文件检查分别记录。下游对 STEP 或 DXF 的 `passed` 不能取消上游原生转换的 `partial` 或 `review_required`。

表面复核是错件筛查。在统一坐标中，原生转换与参考 STEP 的包围盒和质心分量差限值为 0.02 mm，体积和表面积相对差限值为 0.0001。与零件 STL 比较时，包围盒差限值为 0.1 mm，体积相对差限值为 0.005。双向抽样各至多 4096 个点，STEP 与 STEP 的距离限值为 0.04 mm，STEP 与 STL 为 0.1 mm。这些限值不代表加工精度。抽样无法排除采样点之间的差异，`geometry_equivalence_verified` 仍为 `false`。

## 分开复核实体与独立平面片

需要保留独立平面片，同时查看实体的三视图时，显式选择此操作。默认投影和原有 STEP 导出的行为保持不变。

```powershell
cad-skill project-3d part.CATPart --action review-solid-and-fills --out review/split --json
```

只读一份原生 CATPart。须能核实单个实体，并追溯所有独立平面片。没有平面片、仍有未解析的特征或实体回读不符时停止。保留未剖切的主、俯、左视图。可指定图号、图幅和比例。请勿同时指定配套或参考 STEP、装配输入、布尔运算、剖切、`--include-planar-fills` 或 `--review-shaft-diameter`。

按 `output_bundle_path` 获取本次生成的 ZIP，核对 `bundle_sha256`。包内四个文件须一起保留。

| 文件 | 复核内容 |
|---|---|
| `with-fills.step` | 检查实体和独立平面片，核对是否与源文件的设计意图相符。 |
| `solid-only.step` | 仅保留一件实体，不含独立平面片。文件仍可能含辅助曲线。程序重新核对实体的拓扑、包围盒、质心、表面积和体积。 |
| `solid-only.dxf` | 仅投影上述实体，图上注明排除的平面片数。三条原生线性尺寸分别核对宽、高、深。 |
| `review.json` | 核对源文件摘要、三个制品的摘要、修复记录、`excluded_sheets` 及 `summary` 中未进入二维投影的辅助曲线数。 |

例如，在所列测试版本的 FTC07 中应保留 304 个实体面，另有 2 张独立平面片和 17 条辅助曲线未进入二维图。平面片可能接触实体或伸出外轮廓。上述三条尺寸只描述实体，不能当作整个模型的最大外形。程序未判定片面相交关系、可见性、几何等价性及 PMI。成功结果仍为 `partial`、`review_required=true`，仅供审图，禁止用于加工。

MCP 和 HTTP 请求使用 `{"model_path":"part.CATPart","action":"review_solid_and_fills"}`。任务只发布一个 ZIP。应核对返回的制品和摘要，勿按推测的临时文件名读取。

## 可选的杆段直径复核

仅在需要核对台阶轴时启用。默认关闭。对单件 `.step`、`.stp` 或 `.CATPart` 保留未剖切的主、俯、左三视图。

```powershell
cad-skill project-3d shaft.CATPart --review-shaft-diameter --out review/shaft --json
```

已有轴向总长和端面外径两条核实尺寸时，最多补一条杆段直径。程序要求单个实体和连续的同轴外圆柱面，在候选段的 20%、50%、80% 位置检查实心圆截面，再核对两个侧向投影中相对的可见轮廓及其端点。相邻台阶可能引起歧义时，箭头直接指向被测段中部。以 `⌀<>` 写入原生线性尺寸，按图纸比例折算。图面显示最多两位小数，保留三个截面的测量记录。

- 查看 `dimension_metadata.shaft_review`。`measured_for_review` 包含 `diameter_mm`、`sections`、`side_views` 和实际测量的 `step_sha256`。提供配套 STEP 时，应按 `source_import.method` 区分几何来源。
- `skipped` 时按 `reason` 复查。截面无法确认、轮廓有歧义、读数处于舍入边界或版面拥挤时保留原尺寸。若为 `shaft_layout_overflow`，可换更大图幅或放大视图重试。
- 装配体、剖视或缺少视图的请求会被拒绝。成功出图仍为 `partial`，必须对照模型审图。没有读取 PMI，也未推断配合、公差或加工要求。
- 重新排版时保留测量来源、截面记录和审图说明。若更大的相邻端部遮挡测量方向，箭头必须落在测量段内。丢失依据或比例过小会阻止输出。
- MCP `cad_project_external_3d` 和 HTTP `POST /api/v1/tasks/project-3d` 在 `project_hlr` 下使用布尔参数 `review_shaft_diameter`。例如 `{"model_path":"shaft.step","review_shaft_diameter":true}`。

## 服务与自动化

保留平面片时将 `action` 设为 `convert_step`，将 `include_planar_fills` 设为布尔值 `true`。默认值为 `false`。仅使用单个原生零件，参数互斥规则与命令行一致。

MCP 工具 `cad_project_external_3d` 和 HTTP `POST /api/v1/tasks/project-3d` 使用 `model_path` 和 `action`。操作名为 `inspect_catpart`、`read_xcaf_bom`、`convert_step`、`review_solid_and_fills`、`project_hlr`、`project_analytic_hlr`。文件参数分别为 `component_paths`、`assembly_stl_mm_path`、`part_stl_mm_paths`、`reference_step_path`、`companion_step_path`。所有输入都受服务的读取范围限制。仅通过当前任务的下载链接获取制品。Studio 可预检原生文件并选择配套 STEP，完整装配转换使用命令行或服务参数。

预留的 `CATIAV5COMAdapter.read_acceptance_snapshot()` 仅定义只读验收数据，包括文档、边界、体积、组件路径和根坐标变换。未注册 COM 实现，不探测注册表，不启动或连接 CATIA。`catia_v5_com` 保持 `disabled` 和 `unverified`。CATIA 实机回读、装配约束、设计历史、语义 PMI 和制造公差均待验证。

## 可复核的公开样例

- [NIST 的测试件、使用说明与配套 STEP](https://www.nist.gov/ctl/smart-connected-systems-division/smart-connected-manufacturing-systems-group/mbe-pmi-0) 允许使用测试案例、模型及 STEP。保存原始版本号，选同一版本对照。NIST 不为本项目背书。
- [Vaibhavsingh Mohane 的装配样例](https://github.com/mohanevs/solid-modeling-catia-v6/tree/b4e517b73b9d212d93d607a94324bfe31e8efa11/Assembly) 包含原生装配、零件和 STL。保留随附的 [MIT 版权及许可声明](https://github.com/mohanevs/solid-modeling-catia-v6/blob/b4e517b73b9d212d93d607a94324bfe31e8efa11/LICENSE)。样例所在仓库名不能代替文件格式或 CATIA 安装版本证明。

仓库提供可选实件回归 `runtime/cad-2d-skill/tests/integration/test_catia_public_samples.py`。在测试进程中将 `CAD_SKILL_TEST_CATIA_SAMPLES` 设为专用样例根目录。未设置时跳过实件测试，不联网下载。该目录有两个子目录，文件名和内容会在测试前后校验。

- `nist/` 包含 NIST FTC/CTC 包中的 `nist_ftc_07_asme1_rd_ct5290_ra.CATPart` 和 `nist_ftc_09_asme1_rd_ct5290_ra.CATPart`，STEP 包中的 `nist_ftc_09_asme1_rd.stp` 及 HTC v2 包中的 `nist_htc_V56R2023_20240530.CATPart`。
- `press/` 保持上述 MIT 仓库的 `Assembly/5.press tool/` 内部结构，含 1 个 CATProduct、4 个 CATPart 和 `stl/` 内的 5 个 STL。保留 MIT 许可。试件只用于验证，测试写入独立临时目录。

扩展实件回归位于 `runtime/cad-2d-skill/tests/integration/test_catia_recovery_public.py`。仅在测试进程中指定 `CAD_SKILL_TEST_CATIA_RECOVERY`。该目录下的 `nist2023/`、`nist-native/`、`screw-jack-mit/` 和 `mit-products/` 需要匹配测试文件内的显式相对路径和 SHA-256 清单。样例不随软件包分发。覆盖 40 个曾经拒绝的文件和 7 套平级装配。39 件应通过纯实体检查，FTC07 应默认拒绝并在显式开启混合模式时保留 304 个实体面、2 个独立平面和 17 条辅助线。预期值只适用于这些固定版本。

其中 STC07、STC08、CTC02、CTC04 和 FTC08 还单独验证了混合审图模式。不同参考导出可能排除某些片面或同时包含历史中间面。例如 FTC08 原生记录保留矩形片，但其两份公开 STEP 都不含该片。核对时记录文件版本和几何范围，不以参考文件补造原生几何。
