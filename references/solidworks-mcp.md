# SOLIDWORKS 零件建模与工作树

## 用图形界面建模

安装 Windows 2.18.1 一键整合包后，打开 **CAD Studio → SOLIDWORKS 工作树**。也可双击安装目录中的 `CAD SolidWorks.exe`。离线建模、预览及交换文件导出均无需启动桌面 CAD。

若入口仍指向旧版本，在选定安装目录打开 PowerShell，运行 `.\cad-skill.exe --doctor --json` 或 `.\cad-skill.exe --bundle-info`。核对 `bundle_id`、`active`、`runtime`、`python_isolated`、`launcher_integrity` 和 `bindings`。安装器可修复已确认归属的旧快捷方式，保留自定义目标和特殊参数。`path_resolution` 只反映外部 PATH 的静态检查结果。

1. 选择“新建”中的示例，或导入 `.swmodel.json`。旧版三维参数 `model-3d-spec.json` 可在导入时转换。
2. 在左侧展开特征和草图，在右侧改尺寸。可增加凸台、切除或孔组，调整顺序、压缩某步、回滚查看中间状态。父特征被压缩或排到子特征之后时，先修复子特征的起始参考。
3. 做沉孔时，在相应的圆形盲切中设置“沉孔配对”，选择需要跟随的通孔。改位置、角度、分布圆、数量或行列间距时只改通孔。重建到末尾，检查包围盒、孔数、方向与台阶，再选择“保存工作树”。把下载的工程放入项目目录，以便重开和后续修改。
4. STEP 为 AP214 分面实体。STL 和 GLB 为网格。交换文件不包含本工作树，圆弧有离散误差。需要原生圆弧和特征历史时，另行生成 `.SLDPRT`。

## 用技能建模

先确认用户要求的几何、单位、关键配合与交付格式。保留原始资料，草图由用户的尺寸驱动。没有依据的形状或配合值需明确指出。不要把示例参数当成客户输入。仅做零件建模时不计二维出图工时。

- 编辑 `.swmodel.json` 时保留原有的 `id` 和引用关系。输出到新目录。先检查重建结果及每步的材料变化，再报告完成情况。
- 原有 `generate-3d` 与 `cad_generate_3d` 对参数齐全、校验通过且可转换的零件额外输出 `part.swmodel.json`。`feature_tree.status` 为 `compiled` 时只校验了参数与引用，`rebuilt` 表示还经过几何对比，`skipped` 时检查 `reason`。这些状态均不代表 SOLIDWORKS 实机验收。
- 支持旧参数结构中的方块、圆柱、法兰、阶梯轴、长槽支架、组合体和多边形拉伸。以实际输入校验结果为准。对网格、照片、STEP 或任意已有 SLDPRT，不声称可由导入自动恢复原始设计历史。
- 用户要求原生建模或交付 SLDPRT 时，使用 `--native`。两个 Python 包均提供离线工作树入口，支持的平台默认安装三维组件。原生组件随 Windows 整合包提供。常规检查和其他 CAD 任务不运行此组件。

从开始菜单打开 **CAD Skill Shell**，或双击相同目录的 `CAD Shell.exe`，进入项目目录。专用窗口使用私有 Python 和进程内 PATH。下面两条命令可离线运行。

```text
cad-skill solidworks --example flange --out ".\法兰示例" --json
cad-skill solidworks ".\法兰示例\part.swmodel.json" --out ".\法兰复核" --json
```

仅在明确要求原生零件、已打开 SOLIDWORKS 且满足下文实机验收条件时运行第三条命令。

```text
cad-skill solidworks ".\法兰复核\part.swmodel.json" --out ".\法兰原生件" --native --json
```

`--example` 可选 `flange`、`shaft`、`fixture`、`slot`、`bracket`。`--out` 必须是尚不存在的目录。默认写入可编辑工程、STEP、STL、GLB 和 `result.json`。指定原生输出时另有 `sw-plan.json` 和 `sw-report.json`。退出码 0 为请求成功，1 为已生成离线文件但原生步骤未通过，2 为输入、重建或写入错误。

若项目另有二维 DWG 图纸，`cad-skill convert` 生成工作副本。LibreDWG 和 ACadSharp 的 DWG 回读只核对二维转换。二维成品另做[正式交付验收](unified-acceptance-and-delivery.md)，原生 SLDPRT 须单独核对下文的特征树和实机回读。

## 毫米制工作树格式

下面是一个可直接保存为 `part.swmodel.json` 的示例。修改基盘厚度后，引用基盘的轮毂起点会随之改变。

```json
{
  "schema": "cad-skill.sw/1",
  "units": "mm",
  "name": "法兰",
  "features": [
    {"id":"f1","name":"基盘","op":"boss","profile":"circle","diameter":140,"depth":15},
    {"id":"f2","name":"轮毂","op":"boss","profile":"circle","diameter":72,"depth":18,"support":"f1"},
    {"id":"f3","name":"中心孔","op":"cut","profile":"circle","diameter":40,"through":true},
    {"id":"f4","name":"安装孔组","op":"cut","profile":"circle","diameter":12,"through":true,
     "pattern":{"kind":"polar","count":6,"pcd":108,"angle":0}},
    {"id":"f5","name":"安装沉孔","op":"cut","profile":"circle","diameter":20,
     "support":"f1","depth":6,"counterbore_of":"f4"}
  ]
}
```

- 支持 1 至 64 个有序特征，最多 256 个轮廓。`id` 用字母开头的英文标识，最多 32 位，可含数字、下划线和短横线。零件及特征名称限 36 个汉字、字母、数字、空格、点、下划线或短横线。特征标识和名称各自唯一。
- 第一项是有效的 `boss`。所有草图平行于 XY 平面，`x`、`y` 默认为原点。凸台从基准面或 `support` 所指前置凸台的顶面向 +Z 拉伸 `depth`。贯穿 `cut` 用 `through:true`，省略深度与起始面。盲切同时给出 `support` 和 `depth`，沿 −Z 切除。
- `circle` 需要 `diameter`。`rect` 需要 `width`、`height`，可用 `radius` 表示轮廓圆角。`slot` 需要沿 X 方向的总长 `width` 和槽宽 `height`。`polygon` 使用 3 至 128 个逆时针顶点 `points`，相对草图中心，不重复首点。
- 圆周孔组见示例，`pcd` 为分布圆直径，`angle` 单位为度。矩形孔组可写 `"pattern":{"kind":"grid","nx":2,"ny":2,"pitch_x":80,"pitch_y":50}`。一组圆在原生零件中形成一个多轮廓草图和一个特征。阵列数量及间距可在工程里调整后重新生成。
- `suppressed:true` 保留在工程中。生成原生件时仅创建有效步骤。各步须形成一个连通实体，切除必须移除材料。工作树编辑器覆盖上述单零件拉伸建模，不含任意三维曲面、跨平面草图、原生装配配合或工程图生成。

## 配对沉孔与 SW1 工程迁移

- `counterbore_of` 引用前面的圆形通孔。配对沉孔只指定直径、深度和起始面，不再另填 `x`、`y` 或 `pattern`。沉孔直径须大于底孔直径。孔距过小、通孔被封、台阶不完整、起始面不合适时应修正后再导出。
- 独立盲孔可以自行设置位置和阵列。把已配对的孔切换到“独立盲孔”会保留当前孔位，后续改通孔时不再跟随。压缩通孔时同时压缩依赖的沉孔。
- 导入旧版带颈法兰、定位底座或旧版组合体转换器中能识别的沉孔组合时，系统只在孔位相符时自动配对。旧孔位不一致会阻止导出。请按实际设计选择“按通孔修正并联动”或“保留原位置，作为独立盲孔”，另存工作副本。命令行遇到冲突会报告具体特征，保留原文件。若手工改名、调整过顺序或自行建模，请逐组确认配对关系。工作台不会只凭孔位相近就推断设计意图。
- 导入只接受 UTF-8 JSON，工作树单位为 `mm`，最大 256 KiB。浏览器和命令行均拒绝重复字段、非法数值及冲突参数。若发现两个 `depth` 或 `count`，请核对原图再保留正确值。
- 可用内置带颈法兰复核。在“螺栓通孔组”把起始角从 22.5° 改为 0°，重建后八个沉孔与通孔应保持同轴。另存工作树并重新打开，再检查“沉孔组”仍跟随“螺栓通孔组”。

## 原生零件实机验收

打开已授权的 SOLIDWORKS 经典桌面版，配置空白零件模板，在同一用户和权限下运行。程序检查内部版本号至少为 25。版本条件只用于选择接口，兼容性以实机回读为准。整合包不包含 SOLIDWORKS 或其许可证。

- 点击 **生成 SLDPRT** 后在本机确认。原生动作只在本机整合包工作台或显式命令中开放。普通远程服务不能发起该操作。
- 程序只在已运行的 SOLIDWORKS 中新建零件。请先保存工作，优先使用无其他文档的会话。检测到后台隐藏文档时会停止，以免关闭暂存件时连带关闭其他文件。建模期间请勿切换文档。创建尺寸时可能临时关闭尺寸值输入提示，随后恢复并复核。若报告提示恢复失败，请检查“创建尺寸时输入数值”选项。
- 新建、重开暂存件、重开成品时都要确认文档类型为零件。`document_types` 应为 `[1, 1, 1]`。旧式复合文档和新版容器均需通过文件结构、摘要、特征树、子草图、驱动尺寸、固定圆心、体积和外形检查。
- 暂存件会试改主厚度并恢复。含配对沉孔时还会缩小第一组配对通孔中首个孔的驱动直径，重建后核对体积增加、各孔圆心和沉孔参数，再恢复并重建。试改不写回磁盘。`edit_probe` 和 `diameter_probe` 分别记录两次试改，`counterbore_links` 列出配对关系。部分草图仍可能欠定义。调整整组孔参数时，请改工作树工程后重新生成，原生文件与工程不会双向同步。
- 只有 `native.status` 为 `verified` 且有对应原生文件时才报告原生成功。检查 `sw-report.json` 的 `warnings`、`readback`、`preferences` 和 `phase`。如失败，保留可编辑工程、交换文件和错误信息。不要冒充实机成功，不要覆盖已有零件。
- 建议用法兰先验收。在左侧特征树中展开“法兰盘”，修改拉伸厚度 18 到 20 mm，重建后应得到总高 52 mm 的零件。检查中心孔贯穿及八个沉孔的位置，再恢复 18 mm。未实际执行时应说明仍待实机验收。

## 其他已配置的 SOLIDWORKS 工作流

以下内容仅供单独配置的外部工具使用。只有用户明确需要相应桌面操作且已具备该工具时才使用。整合包的单零件工作树无需下列 MCP 服务器或 pywin32。装配与工程图的验收单独记录。

### Runtime setup

For a separately installed server such as `SolidworksMCP-python`, open a separate PowerShell window in its verified checkout. Use its own virtual environment. These settings apply only to that session. For the bundled CAD server, follow the [MCP setup guide](mcp-server-guide.md).

```powershell
$env:SOLIDWORKS_MCP_HOME = (Get-Location).Path
& ".\.venv\Scripts\python.exe" -m solidworks_mcp.server
```

Use the installed bridge for supported parts. Only use a separate COM or macro workflow when the user requests it and the relevant tools are available.

### Default design loop

1. Clarify or infer units; use millimeters unless the user specifies otherwise.
2. For an explicitly requested live operation, inspect the running SolidWorks session. MCP server status/capabilities if available, active document, document type, path, rebuild status.
3. Plan small reversible steps: part/assembly/drawing, sketches, features, mates, materials, outputs.
4. Execute one stage at a time through MCP or a generated macro/script.
5. Rebuild after each major feature group and inspect errors/warnings.
6. Verify decisive geometry: dimensions, feature tree, mass properties, bounding box, faces/edges, mates/interference where applicable.
7. Save native files to an explicit path, preferably current workspace.
8. Export requested neutral formats after native save: STEP for CAD exchange, STL for printing/mesh, DXF/PDF for drawings.
9. Report exact paths and validation results.

### Tool categories

When using `SolidworksMCP-python`, open only the relevant catalog under:

`$env:SOLIDWORKS_MCP_HOME\docs\user-guide\tool-catalog\`

Typical catalog files:

- `modeling.md` — parts, features, assemblies.
- `sketching.md` — sketch geometry, constraints, dimensions.
- `drawing.md` — sheets, views, annotations.
- `analysis.md` — mass properties, interference/validation.
- `export.md` — STEP/IGES/STL/PDF/DWG/image export.
- `automation.md`, `vba-generation.md`, `macro-recording.md` — repeatable workflows and macro fallbacks.
- `docs-discovery.md` — discover/search installed SolidWorks API docs when method names drift.

Treat mock adapter output as simulated; only live COM/SolidWorks results prove CAD correctness.

### Related specialist assets

If the SolidWorks MCP checkout contains these local files, load them only when the task specifically matches:

- `.github\skills\feature-tree-reconstruction\SKILL.md` — reverse engineering/reconstructing an existing SolidWorks model from real feature-tree evidence.
- `.github\skills\printer-profile-tolerancing\SKILL.md` — 3D-printable parts, build-volume checks, clearances, tolerances, snap fits, clips, hinges, and material/nozzle/layer-height tradeoffs.
- `.github\skills\extract-and-test\SKILL.md` — modifying the MCP project's own `pywin32_adapter.py` implementation and tests.
- `.github\agents\solidworks-part-reconstructor.agent.md` — additional reconstruction runbook.
- `.github\agents\solidworks-print-architect.agent.md` — additional additive-manufacturing runbook.

### Separate Windows automation workflows

Use Windows-native automation; do not use WSL for direct SolidWorks COM.

1. Generate a small PowerShell/Python/VBA/C# script in the workspace.
2. Run it from Windows PowerShell with a Python environment that has `pywin32`.
3. Rebuild and verify in SolidWorks.
4. Export requested formats.

Probe COM support:

```powershell
& "$env:SOLIDWORKS_MCP_HOME\.venv\Scripts\python.exe" -c "import win32com.client; print('win32com OK')"
```

### Verification checklist

For parts:

- Active document is a part.
- Rebuild succeeds or errors are reported.
- Key dimensions match the request.
- `.sldprt` exists and requested exports exist.

For assemblies:

- Active document is an assembly.
- Components resolve; no missing references.
- Mates/interference status checked when relevant.
- `.sldasm` exists and requested exports exist.

For drawings:

- Sheet size/template confirmed.
- Views and annotations generated.
- PDF/DXF export exists when requested.
