# CAD Operations Skill 更新记录

## v2.18.2 · 可编辑工程图与大图性能

[一键下载 Windows x64 整合包](https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.18.2/CAD-Skill-2.18.2-Win64.exe) · [SHA256SUMS.txt](https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.18.2/SHA256SUMS.txt)

- 按传统 CAD 工程图出图。默认随层配色，总平面按建筑、道路、绿化、文字和标注线分层。新增 `check-drawing-style`，在验收与实际 DWG 回读中检查底图、OLE、嵌套块、全幅填充、宽线和可编辑性。彩色表现须明确指定用途。[检查范围与限制](references/drawing-workflow.md#engineering-style)
- 多页 PDF/PPTX 转绘逐页核对视图分配和显著几何缺失。每个视图须有可打印的主体。装配与零件合订图整体漏标时阻止交付。导出的 PNG 和 PDF 不再附加区域标签，并保留多行文字遮罩。
- DWG 回读比对椭圆、样条、旧式多段线的几何定义及透明度，覆盖图元数量不变但形状、位置或连通关系改变的情况。转绘检查纳入较大的独立曲线，标题检查纳入已放置的可见常量属性。
- 独立 cad-cn 命令以 UTF-8 输出 JSON，修复中文文件名和尺寸符号受 Windows 代码页影响的问题。命令退出时恢复原输出流编码。
- 分别统计弧长与大半径折弯原生标注。当前无法自动核实这两类量值，会列出图元句柄并阻止自动交付，保留原标注供人工复核。
- 无模板新图按图层配色，包括自定义图层上的新图元。保留原图和自定义层颜色。正式交付要求源图和 DWG 回读都有与本次制图模式相符的验收记录。
- Windows 升级增加 2.17.6、2.18.0、2.18.1 历史启动组件核验，安装诊断报告单线图加速模块状态。
- 整合工程符号显示修复。Windows 包内附带校验过的 GNU Unifont 16.0.04 备用字体，仅在私有绘图环境中使用，无需注册系统字体。
- 优化雨水调蓄、六零件公差运动、两类 P&ID 管网、大图中文 PDF、批量签验和 1,500 回路单线图。修复反向闭合壳体在运动复算中漏报干涉的问题。保留原性能限值、签名验证和图纸完整性检查。
- Windows 包内置从对应源码编译的电气加速模块。通用 Python wheel 可独立运行，纯 Python 回退速度与整合包不同。
- 组合公差仿真复用固定种子的拉丁超立方采样表，保留全部角点、间隙计算和干涉检查。表格不可用时按原算法生成。
- 包含 SOLIDWORKS 桥接和新版 SLDPRT 校验修复。SOLIDWORKS 2026 桌面生成、重开、修改孔径并重建的实机验收仍未完成。[实测说明](scripts/windows_bundle/SOLIDWORKS-2026.md)

## v2.18.1 · 优先离线转换与 Studio 状态提示

[一键下载 Windows x64 整合包](https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.18.1/CAD-Skill-2.18.1-Win64.exe) · [SHA256SUMS.txt](https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.18.1/SHA256SUMS.txt)

- 整合包优先使用随包校验的 LibreDWG，遇到转换器缺失、异常退出、超时或回读失败时尝试备用程序和 ACadSharp。未通过校验的 DWG 不会覆盖原有文件。
- Windows 上的独立 Python 版可识别默认安装目录中的兼容整合包，按本版本的校验清单复用转换工具。不会导入另一套 Python 或更改系统 PATH。
- Studio 分别显示导入、导出与回读能力。整合包内不再提示另行下载 LibreDWG。缺件时显示备用状态或修复建议，保留原图和失败记录。
- 保留新图检查与历史证据复核的区别。复核交付记录时仍使用原记录指定的读取器。

## v2.18.0 · Studio AI 改图与启动修复

[一键下载 Windows x64 整合包](https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.18.0/CAD-Skill-2.18.0-Win64.exe) · [SHA256SUMS.txt](https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.18.0/SHA256SUMS.txt)

- 在本机 Studio 选择图元，通过 Codex 的 MCP 连接或自选兼容接口生成改图方案，也可以粘贴模型返回的 JSON。预演后手动确认，写入独立副本。六种操作的范围和限制见[接入说明](scripts/windows_bundle/README.md)。
- 修复本地导览页启动按钮只切换命令的问题。安装完成页可以重新打开已经启动的工作台，浏览器启动失败时显示访问地址。新增作者抖音号及复制入口。
- 细化参数面板、任务状态和复制反馈。尊重减少动态效果设置，保持图纸画布和打印样式不变。

## v2.17.6 · 安装入口、绘图验收和 DWG 容错

[一键下载 Windows x64 整合包](https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.17.6/CAD-Skill-2.17.6-Win64.exe) · [SHA256SUMS.txt](https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.17.6/SHA256SUMS.txt) · [安装与诊断](scripts/windows_bundle/README.md)

- 整合包以私有 Python 和统一启动器运行。增加 `--runtime-info`、`--doctor --json`、独立 Shell、已识别客户端命令的迁移与回滚。保留用户自定义设置、其他虚拟环境和系统 PATH。
- [绘图与交付流程](references/drawing-workflow.md)把规约核验、绘图、评分、样图比较和正式验收连在一起。外部图纸保留来源。未完成、未确认和失败结果不能作为正式成果下载。
- 增加图框越界、视图重叠、几何退化、尺寸碰撞、结构和投影复核。任务重跑保留已绑定的尺寸、结构和要求。加入[重建的减速器箱体回归样例](runtime/cad-2d-skill/tests/fixtures/reducer_housing/README.md)。
- 离线转换优先使用 LibreDWG，故障时尝试同库备用命令和独立的 ACadSharp。逐次记录超时、崩溃、写入和回读结果。原生 CAD 回读单列证据，继续要求可信的本机程序。
- 正式 DWG、PDF 经同一轮必要检查并核对文件摘要后发布。工作副本、独立转换与实际交付分开记录。跨设备请重新验收。
- 修正三维投影副本与原任务关联、预览缓存影响正式复核的问题。首次验收失败后仍保留必要条件，换输出目录不能跳过先前的工程要求。
- 修正电气接地说明误判为箱体图名、桥梁外纸边误判越界、不同视图比例下的尺寸核验以及分段间距等式判读。
- PDF、PPTX 整图转绘保留纸面比例、页码、源文件摘要及草稿身份，原始提取结果仅供复核。正式重建时检查原件和复核清单。
- 整合一键修复并更新。重复技能、全局调用指引、启动器和客户端命令进入同一套备份和回退检查。

## v2.17.5 · 一键修复并更新

[保留的原始发布和安装包校验值](https://github.com/XiaoGuai23/cad-operations-skill/releases/tag/v2.17.5)

- 在 Windows 安装器中选择修复时，先备份再停用已核实的重复旧入口，保留个人文件和无法识别的目录。
- 更新当前 Codex 全局指引的 CAD 专用段落，支持自定义 CODEX_HOME、重复运行和还原。普通安装和更新不改动全局指引。

## v2.17.4 · PDF 和 PPTX 机械图转绘

[一键下载 Windows x64 整合包](https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.17.4/CAD-Skill-2.17.4-Win64.exe) · [SHA256SUMS.txt](https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.17.4/SHA256SUMS.txt) · [安装与升级说明](README_ZH.md#快速开始)

- 修复中文用户目录中 LibreDWG 转换工具处理临时文件路径时可能导致安装校验失败的问题。

- Windows 整合包增加 PDF 和 PPTX 可编辑草稿提取。扫描轮廓单独分层，需核对模型比例、尺寸和遮挡。
- 完整转绘可用独立清单核对视图映射、尺寸数量和剖视文字。安装包构建后使用私有解释器运行专项测试。

## v2.17.3 · 齿轮零件图与减速器装配图的剖视检查

[一键下载 Windows x64 整合包](https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.17.3/CAD-Skill-2.17.3-Win64.exe) · [SHA256SUMS.txt](https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.17.3/SHA256SUMS.txt) · [安装与升级说明](README_ZH.md#快速开始)

- 齿轮零件的轴向剖视补齐轮缘凹口、轴孔和腹板孔的可见端边。剖到的材料与孔内空白分开处理，按本张图的尺寸、孔位和剖切方向绘制。
- 减速器总装按轴身和相邻齿轮的遮挡绘制可见边。支持直通轴上的单轮和一对平行轴外啮合齿轮，保留齿宽不等时露出的部分。
- 新绘、转绘、修订和交付时默认逐轮检查，分别核对 DXF 和回读的 DWG。漏线和穿轴问题报告剖视编号及端点。缺少预期剖视或遮挡难以判断时提示复核。
- 对两轮齿顶实线在啮合区重叠、轴孔不对称但缺少键槽后缘投影的情况，提示核对前后顺序与端视图，保留原图。
- 可用 `cad-skill check-gears 总装图.dwg --expect-sections 2 --json` 只读检查至少两处剖视。自动识别主要覆盖模型空间内水平或竖直的圆柱齿轮轴向剖视。详见[图例对应的画法与验收说明](references/gear-sections.md)。

## v2.17.2 · 自动规划工时、默认交付检查与原生尺寸

[一键下载 Windows x64 整合包](https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.17.2/CAD-Skill-2.17.2-Win64.exe) · [SHA256SUMS.txt](https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.17.2/SHA256SUMS.txt) · [安装与升级说明](README_ZH.md#快速开始)

- 新绘和改图不再强制询问创建时间与累计绘制时长。`drawing_time_plan` 报告按图幅、视图、几何图元、标注与细节工作量估算工时区间。可用 `cad-skill plan-time` 提前估算或只读评估已有图纸。估算值仅供排期，保留实际计时和历史记录。
- 继续支持 `--auto-time`。仅在用户明确提供时间或时长时使用 `--created-at` 或 `--drawing-duration`。
- 默认对新绘、转绘和改图的 DXF / DWG 执行交付检查。已有文件只读核对，必要时另存交付副本。保留工程数据、真实时间、后台任务和原始记录。
- 原生标注区分自动读数、覆盖文字和隐藏读数。新绘机械尺寸在标注定义点、比例、显示格式和可见值一致时恢复自动读数，保留孔数和直径、半径符号。已有图纸的清理副本保留原标注文字。
- 新绘机械图的原生线性、对齐、半径和直径尺寸按定义点填写距离缓存。中文出图时回读核对，避免仅读取缓存的工具把有效尺寸显示为零。
- 在各图层中核对两端带箭头的独立线段与读数，排除原生标注自身的显示图元。之前的开源交付报告若缺少写入字段检查，需复核后再交付。

## v2.17.1 · 交付副本（本地构建）

- 新增 `clean-copy` 命令，可只检查软件写入字段，或在新目录生成一份经过回读的同名图纸。已有图纸无需重新指定时间，没有可清理项时按原始字节复制。
- 统一中文出图、Studio 与正式交付的 DWG 写入规则。保留图框、可编辑尺寸、功能性数据和项目属性。该操作只限交付文件，保留原件及任务记录。
- Windows 整合包升级测试增加从 2.17.0 更新和回退的场景。

## v2.17.0 · 中文转绘、工作树与 Windows 一键整合包

Windows 用户可[下载一键整合包](https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.17.0/CAD-Skill-2.17.0-Win64.exe)，双击安装或更新。该文件未签名，可对照 [SHA256SUMS.txt](https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.17.0/SHA256SUMS.txt) 校验 EXE 和两个 Python 安装包。已有 Python 环境请按 [README](README_ZH.md) 选择同名包升级，避免在同一环境混装。

- **图纸验收**　检查模型、布局和嵌套块中的外部底图，单独统计图框。识别疑似散线尺寸、文字损坏、标注样式及重建后的异常。转绘完整性仍需逐项对照原图，图元数不能替代这一步。
- **图框和配色**　优先采用当次上传的图框。新绘和转绘机械图使用八个中文常用层，允许同色。核对线型、视口、默认对象色及尺寸线、延伸线和文字随层设置。见[中文出图](references/local-drawing.md)。
- **三维建模**　提供可编辑的 `.swmodel.json` 工作树和离线重建，成对沉孔随底孔联动。旧版关系含糊或孔位错开时要求核对。原生 `.SLDPRT` 需另有已授权的 SOLIDWORKS 环境和显式调用。见[工作树](references/solidworks-mcp.md)。
- **版本与安装**　整合包提供私有运行环境、LibreDWG、Studio 和十个技能。`--bundle-info` 显示实际运行版本和技能状态。两个 Python 包包含相同的运行模块与 `cad-cn` 命令，另需配置外部 DWG 转换器。整合包的构建脚本和依赖清单见[构建说明](scripts/windows_bundle/README.md)。
- **桌面 CAD**　日常检查和开源转换默认不探测桌面软件。保留显式原生验收的身份校验。安装和更新不替换 CAD 文件，不更改许可或激活状态。
- **稳定性**　减少重复解析大图，维护内容变更校验。并发发布输出目录时明确报告冲突，保留已发布文件。

## v2.16.1 · 从 v2.15 直接升级

本版支持 Python 3.11 及以上版本，可从 v2.15.0 直接升级。无需安装 CATIA。附件提供两个通用 Python 安装包和 SHA-256 校验清单。

### 升级方法

在原来的 Python 3.11+ 环境中运行 `python -m pip show cad-operations-skill cad-2d-skill`。按已安装的包名**只选一条**升级命令。两个包共用 `cad-skill` 命令和运行模块，请勿在同一环境中混装。

```powershell
# 原来安装的是 cad-operations-skill
python -m pip install --upgrade "https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.16.1/cad_operations_skill-2.16.1-py3-none-any.whl"

# 原来安装的是 cad-2d-skill
python -m pip install --upgrade "https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.16.1/cad_2d_skill-2.16.1-py3-none-any.whl"
```

用 `cad-skill --version` 确认输出包含 `2.16.1`，然后重启正在使用的 MCP 服务或 Studio。原来的图纸和项目目录无需移动。可编辑安装用户请在干净的源码副本切换至 `v2.16.1`，在原安装目录重新执行 `python -m pip install -e .`。使用 uvx 可直接运行 `uvx --from git+https://github.com/XiaoGuai23/cad-operations-skill.git@v2.16.1 cad-skill --version`。

如果还单独安装了智能体技能指引，请先备份自定义内容，再用原安装工具更新。使用仓库同步脚本时，从新版本源码根目录先运行 `python scripts/sync_agent_skills.py --report --dest "<原技能目录>"`，确认清单后去掉 `--report` 再运行。 从 v2.15.0 更新指引时，优先使用带有本地 `v2.15.0` 标签的原 Git 仓库。若预览显示 `unverified_legacy`（例如使用源码压缩包）或有冲突，请暂停原地同步，先同步到新的空目录并比对自定义内容。更新后检查 `cad-operations/skill-version.json` 中的版本是否为 `2.16.1`。

### 本版主要变化

- 机械制图增加轴段直径复核。通过 `project-3d --review-shaft-diameter` 选择性补标，有歧义的部位保留人工复核。
- CATPart 增加实体与独立平面片的分离审图。使用 `project-3d --action review-solid-and-fills` 保留两份 STEP 和审图记录，二维图只表示实体。CATProduct 装配投影仍需配套 STEP。
- 三视图按外轮廓对正，重新打开 DXF 后检查尺寸依据、中心位置和投影偏移。改进中文、工程符号、图层与标注检查。
- 支持按项目规则验收、框选修订预演、双栏 PDF 比图，并改进大图重复查询和交付文件复核。命令行、MCP 和 Studio 共享运行时。

### 适用范围

原生三维读取仍需相应的本地读取器和几何依赖。安装包不含商业 CAD、外部转换工具和可选 C++ 加速模块。三维投影保留审图提示，制造尺寸、公差及装配位置需要复核。此前文件级验证未覆盖桌面 CAD 实机验收。纯 Python 大型单线图冷读、调蓄计算与首次字体扫描仍可能超过本地耗时目标。

[完整改动](https://github.com/XiaoGuai23/cad-operations-skill/compare/v2.15.0...v2.16.1) · [CATIA 与 STEP 使用说明](https://github.com/XiaoGuai23/cad-operations-skill/blob/v2.16.1/references/catia-v5-and-step.md) · [English upgrade guide](https://github.com/XiaoGuai23/cad-operations-skill/blob/v2.16.1/README.md#upgrade-from-v215-to-v2161)
