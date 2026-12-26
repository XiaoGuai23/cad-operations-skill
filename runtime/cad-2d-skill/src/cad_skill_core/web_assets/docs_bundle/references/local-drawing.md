# 本机图框、图层和可编辑标注

## 先识别本次图框

按用户本次明确指定、当次上传的对应图框、专业默认模板的次序选用。逐张按图号、专业、图幅和横竖向匹配，多份模板确实无法区分时再问。不得把上次附件直接用于新任务。原文件只读，保存哈希。已有图的局部修订默认保留原图框。

- 对 DWG 使用 `convert_dwg_to_dxf_verified(..., libredwg_only=True)` 读取完整工作副本。对 DXF 原件复制后读取。先核对单位、模型空间与布局、视口、实际边框、可用绘图区、属性块、标题栏、纸幅和打印设置。可用 `cad-skill learn-template --dxf 图框副本.dxf --out 独立目录 --candidate-only --json` 辅助检查。提取规则后仍应在实际图框副本上制图。
- 保留模板的外框、图签、块定义、图层、已有样式、比例约定、CTB 和布局。只填本次明确的数据，未提供的人员签字不能代填。按可用区域排图，调整视口或出图比例，不拉伸图框或偷偷改实物尺寸。禁用绘图器自动添加的另一套图框。需分图时按对应模板逐张检查。外参缺失、代理对象未识别或模板不兼容时保留原件和差异说明。
- 仅上传 PDF 或图片图框时依已知图幅和尺寸校准后复建，说明重建范围和未核准项。尺寸无依据时请用户补齐，不能直接换默认框。

## 机械图默认层和样式

仅对无指定模板的新机械图和重新转绘的机械图使用以下映射。存量局改保留范围外内容。程序内部可继续按英文角色运算，交付层名用中文。保留 0、Defpoints 和专业自定义层。图层名与线型名分别处理。

|内部角色|中文图层|ACI|线型|
|---|---|---:|---|
|OUTLINE|粗实线|7|CONTINUOUS|
|THIN|细实线|3|CONTINUOUS|
|DIM|标注线|3|CONTINUOUS|
|CENTER|中心线|1|CENTER|
|HIDDEN|虚线|2|HIDDEN|
|HATCH|剖面线|3|CONTINUOUS|
|TEXT|文字|7|CONTINUOUS|
|FRAME|图框|7|CONTINUOUS|

不为区分图层而改打印色或线宽。新画对象设颜色 ByLayer，清除对象级真彩色与色簿名覆盖，填充创建和设图案两步均用 color=256。另核对 CECOLOR 和 DIMCLRD、DIMCLRE、DIMCLRT、标注覆写及显示块。保留有意设置的模板内块继承关系。选择现有对象换层和只切换当前层是两种操作。检查时把副本中一条白色粗实线移到红色中心线层，再移回。细实线和标注线同为绿色。

## 防止问号和散线尺寸

1. 以原文和目标几何列出尺寸清单、数量、布局、文字及符号。按文件声明的码页读旧 DXF，在工作副本转成 R2010 或以上 UTF-8，再写 DWG。原文已是问号、替换字符或错码时，从原图、PDF、原始参数恢复，不能靠猜或换字体修复。检查普通文字、多行文字、属性、尺寸前后缀与显示块。检查实际字形及接收端字体。中文 SHX 要核对大字体配对，TTF 按字符覆盖选用，勿随图分发字体。保留 ⌀、Φ、Ø、∅ 的原意。
2. 按几何创建原生 DIMENSION，线性、对齐、直径、半径和角度使用相应类型并 render()。一般用 <>，特殊前后缀保留占位符，核对比例、单位、精度和公差。无依据的固定读数或散线必须另列。核对定义点后重建，禁止凭独立文字自动认定几何。不能把尺寸块内部的图元当成散线。新图用 DIMASSOC=2。是否与几何关联更新须在可信原生 CAD 副本内另测。
3. 无模板的新机械图先完成内部英文层的布局和质量检查，再执行中文出图检查。对本次上传图框的图，先在实际模板副本上完成绘制，新对象按模板图层或上述中文层创建。`--frame` 核验已套用的图框。数量 3 和原文仅作示例，按清单替换，未确定数量则省略。

### Windows 一键整合包

在图纸所在目录打开 PowerShell。下列命令使用随包安装的独立环境。

```powershell
$tool = Join-Path $env:LOCALAPPDATA 'CAD-Skill\cad-cn.exe'
& $tool 新机械图.dxf --generated --out 独立新目录 --minimum 3 --require 中文原文 --dwg
& $tool 已套图.dxf --frame 当次图框.dxf --out 另一新目录 --minimum 3 --dwg
& $tool 成图.dxf --frame 当次图框.dxf --dimension-baseline 已核准尺寸图.dxf --out 复核目录 --dwg
& $tool 现有图.dwg --minimum 3
```

### 命令行安装

安装 Python 包后可运行 `cad-cn 现有图.dwg --minimum 3`，或用 `python -m cad_skill_core.cad_cn` 加相同参数。DWG 转换需要可用的 LibreDWG 读写工具。只用 DXF 时省略 `--dwg`。

`--generated` 只适用于本次可统一样式的新绘机械图。禁止用于原图、已套模板的图或局改。它按八个角色整理图层、线型、对象色、默认色和标注样式，核对纯数字线性标注是否等值后再恢复占位符。缺字回退后复核文本宽度、标注和边界。仅审核时不改文件。输出目录须不存在。退出码 0 表示本次检查通过，2 表示有待复核项，1 表示阻断。先查报告，禁止把暂存文件当合格成品。

## 检查范围和交付

正式交付可用同一套图框和尺寸基准核对成图 DXF 与最终 DWG。单独安装 Python 包时将下方命令入口换成 `cad-skill`。沿用当次实际用过的图框。没有已核准的原生尺寸图时省略 `--dimension-baseline`，另列缺少的依据。

```powershell
& "$env:LOCALAPPDATA\CAD-Skill\cad-skill.exe" acceptance 成图.dxf --frame 当次图框.dxf --dimension-baseline 已核准尺寸图.dxf --tier delivery --driver opensource --delivery-dir 交付目录 --json
```

核对 `sheet_references`、`delivered_sheet_references` 和 `formal_dwg_pdf_delivery` 的结果。前两项仅在提供相应依据、具备核验条件时出现。纸空间打印预览还应检查视口内容和视口边框的打印开关。复杂裁剪、特殊投影与未声明的视口图层需人工核对。

如源图明确要求自动时间而建图工具留下模板时间，用 `cad-skill drawing-time 输入.dxf --out 时间复核副本.dxf --auto-time --json`。只有元数据能印证时才校正，检查 `time_corrections` 和最终文件。不要把估计值作为已核实的原始记录。

- `--minimum` 只核对布局顶层原生尺寸的数量下限。使用独立的已核准 DXF 或 DWG 作为 `--dimension-baseline`，按布局、类型、定义点、测量值、显示文字及出现次数逐项核对。没有原生尺寸的底稿只可核几何，不能当作尺寸基准。图幅、出图位置或设计尺寸经批准改变时，应按新要求更新基准。块内尺寸需另查。
- 检查会识别跨图层的独立数字与成对箭线、尺寸前后缀和显示块损坏，核对简单十进制线性标注的显示与前后缀。复杂引线、特殊公差和缺少箭头的散线仍需人工核对。`--require` 可重复传入，未插入的块定义不能证明文字已出现在图纸上。
- `--frame` 核验在本次图框副本上完成的绘制。它按同源句柄比较布局、打印设置、原层、固定对象、视口目标与比例，检查重复边框和新增几何能否进入基本矩形视口。允许按任务填写 ATTRIB 值。异形裁剪、特殊投影和曲线的边界判断仍需复核实际打印预览。需变更视口时，先按本次授权制作并核准新的同源模板副本。
- 图框、图签、图片、PDF 底图和外部引用不能证明已完成原生转绘。若需保留底图，单独标为参考文件。对照原稿核实轮廓、孔、剖面和尺寸，并逐页复查实际输出，报告中的 `source_geometry_coverage` 为未自动判定。
- 使用整合包中的 LibreDWG 导出时，中文命令和开源正式验收均保护明确指定的随层颜色。若要完整验收，在新的目录运行 `cad-skill acceptance 成图.dxf --tier delivery --driver opensource --delivery-dir 正式交付 --out 正式报告.json --json`。有图框和尺寸基准时附上 `--frame 当次图框.dxf --dimension-baseline 已核准尺寸图.dxf`。整合包用户请用同目录的 `cad-skill.exe`。对正式目录里的最终 DWG 再运行 `cad-cn` 只读复核，核对文件哈希、中文、图层、编辑性、测量值、各布局打印预览和出图时间。保留与交付文件对应的报告，避免用另一次导出的文件覆盖它。

## 本机验签

常规优化、预览和转绘用代码和 LibreDWG，不运行 `drivers`、`live-session`、`native_regression` 或系统验签。`doctor` 和 `doctor --refresh` 默认均只检查代码环境。用 `cad-skill setup-dwg --check-only --json` 核对转换器。不要把历史验签结果当作本次优化失败。需运行环境自检又不查本机原生 CAD 时用 `cad-skill doctor --skip-native --json`。用户要求原生验收或排查签名时单独复查 `cad-skill doctor --native --refresh --json`，区分 acad.exe、accoreconsole.exe、插件、图纸证书和图签。HashMismatch 指程序文件内容与签名摘要不一致，保留拒绝启动，不绕过校验。不要沿用上次验签结论。原生未实测须如实说明。
