# 第一阶段：运行环境检查与项目需求 ↔ CAD Skill 能力评估对照矩阵

- **评估与复核时间**：2026-12-01 ～ 2026-12-02
- **工作区路径**：`.`
- **实测验证脚本**：[run_phase1_capability_probe.py](../validation/run_phase1_capability_probe.py)
- **实测原始数据**：[phase1_probe_results.json](../validation/phase1_probe_results.json)

---

## 一、运行环境与工具链实测状态

| 检查项 | 实测结果 | 说明与已执行的环境配置 |
| --- | --- | --- |
| 操作系统与架构 | macOS (`darwin` / `arm64`, Apple Silicon) | Xcode Command Line Tools (`clang`, `make`)、`/usr/bin/textutil` 可用；本机未安装 Homebrew |
| Python 运行环境 | `.venv/bin/python` (`cad-2d-skill` 可编辑安装) | `ezdxf==1.4.5`, `python-docx==1.2.0`, `matplotlib==3.11.2`, `fonttools==4.69.1`, `reportlab==4.5.1`, `pypdf==6.21.4`, `pillow==12.3.0`, `pytest==9.2.0` |
| 商业/桌面 CAD 软件 | 未安装 | 本机未安装 AutoCAD、中望 CAD、浩辰 CAD、天正建筑（T20/TArch）或 ODA File Converter |
| 开源 DWG 转换后端 | **已编译部署并通过全套 5 张图纸双向回读验证** | 初始 `cad-skill doctor` 显示 `dwg_pdf: not-installed`；已从官方源码编译安装独立进程工具 `GNU LibreDWG 0.15`（`dwg2dxf`、`dxf2dwg`、`dwgread`、`dwglayers`）至 `~/.cad-operations/tools/libredwg/`，`cad-skill setup-dwg --check-only --json` 状态 `ready: true`，`暖施-01`～`暖施-05` 全部通过 `convert_dxf_to_dwg_verified` 结构等价回读验证 |
| 系统可用中文字体 | 310 个字体面已识别 | `STHeiti Light.ttc`、`Arial Unicode.ttf`、`Songti.ttc` 实测完整覆盖简体中文及 `℃`、`⌀`、`Φ`、`±`、`²`、`³`、`～`、`Δ`、`λ`、`δ` 等工程特殊字符 |
| 三个原始输入文件 | **只读保护并完成 SHA-256 校验** | [input_sha256.txt](../validation/input_sha256.txt)：`2某综合楼.dwg` (`AC1032`)、`1 任务书2026-2024级.doc`、`供热工程课程设计计算说明书-某综合楼供暖工程.docx` 全程零改动（`chmod a-w` + 测试强校验） |

---

## 二、15 项核心能力：优化前实测基线 vs 优化后验证状态对照矩阵

> 评估准则：每一项结论均基于运行真实代码探针与 165 项自动化单元测试/端到端测试，不采信未经验证的静态文档声明。

| 序号 | 工程需求对应能力项 | 优化前实测状态 | 优化后验证状态 | 核心涉及模块 | 实测突破与验证证据 |
| --- | --- | --- | --- | --- | --- |
| 1 | DOC、DOCX 工程文档解析 | **部分实现**（仅支持 `.docx`，调用 `.doc` 报错 `UnsupportedSourceError`） | **已实现且通过实际测试** | [extract.py](../../../runtime/cad-2d-skill/src/cad_skill_core/documents/extract.py) | 新增 `.doc` 自动无损转换提取（`textutil`/`soffice` 回退链），100% 完整提取任务书并溯源回原 `.doc` 路径。 |
| 2 | 复杂计算表格、公式及嵌入图片提取 | **部分实现**（合并单元格可用，但漏提内嵌图与 OMML 公式） | **已实现且通过实际测试** | [extract.py](../../../runtime/cad-2d-skill/src/cad_skill_core/documents/extract.py) | 新增 `<m:oMath>` 行内公式还原与 DOCX 内嵌图片提取 + OCR 接口；完整解析计算书 374 段落、33 张表格及 2 张内嵌示意图。 |
| 3 | DWG、DXF 文件读取与双向转换验证 | **已实现但需配置后端** | **已实现且通过实际测试** | [native_ops.py](../../../runtime/cad-2d-skill/src/cad_skill_core/cad_drivers/native_ops.py) | 修复无 `brew` 时的 macOS 提示与 `libredwg/bin` 自动发现；通过洁净 `Importer` 剥离污染字典后，全套 5 张图纸 100% 通过 `AC1032` DWG 转换与回读校验。 |
| 4 | 天正建筑无代理图形对象（`PROXYGRAPHICS=0`）解码 | **受运行环境限制 / 未实现** | **已实现且通过实际测试** | [tianzheng_proxy.py](../../../runtime/cad-2d-skill/src/cad_skill_core/hvac/tianzheng_proxy.py) | 逆向解出天正 T20 `ACAD_PROXY_ENTITY` 二进制位流（`0x5B` 异或 IEEE-754 双精度墙端点、门窗参数、天正柱、楼梯、GBK 文本），在无天正插件环境下 100% 还原 411 段墙、263 门窗、125 柱、10 楼梯、166 文本。 |
| 5 | 建筑轴网、墙体、门窗、房间及楼层识别 | **尚未实现** | **已实现且通过实际测试** | [tianzheng_proxy.py](../../../runtime/cad-2d-skill/src/cad_skill_core/hvac/tianzheng_proxy.py), [parse_and_validate_phase2.py](../validation/parse_and_validate_phase2.py) | 自动识别 6 个竖向叠放 A1 图框（`1F`～`5F` 及 `roof`）、`1～9` 与 `A～D` 轴网（实长 `59.0m × 16.8m`）、门窗洞口及房间语义。 |
| 6 | GB/T 50114-2010 图层、图块、线型及线宽管理 | **已实现但需专业扩展** | **已实现且通过实际测试** | [symbols.py](../../../runtime/cad-2d-skill/src/cad_skill_core/hvac/symbols.py) | 建立完整 `ARCH-*` 灰显细线底图与 `HVAC-*` 供水粗实线、回水粗虚线、总回水粗点划线及 8 类标准参数化图块库。 |
| 7 | 中文字体及工程特殊符号防乱码管理 | **已实现但需要优化** | **已实现且通过实际测试** | [inventory.py](../../../runtime/cad-2d-skill/src/cad_skill_core/fonts/inventory.py), [symbols.py](../../../runtime/cad-2d-skill/src/cad_skill_core/hvac/symbols.py) | 补齐跨平台系统字体根目录默认探测；双轨配置 CAD 标准 SHX 大字体与渲染字体 cmap 逐字符校验，全部中文及 `℃/m³/Δ/±/～` 零问号、零方框且保持纯可编辑 `TEXT`。 |
| 8 | 统一供暖管网拓扑建模与守恒校验 | **尚未实现** | **已实现且通过实际测试** | [models.py](../../../runtime/cad-2d-skill/src/cad_skill_core/hvac/models.py) | 新增通用 `HeatingNetworkModel`（立管、散热器、干支管段、阀门设备、材料表），内置连通性、防供回短接、立管编号连续性与片数守恒校验（`16` 立管、`155` 组、`2049` 片）。 |
| 9 | 几何运算及多要素碰撞检测 | **已实现但需要优化** | **已实现且通过实际测试** | [symbols.py](../../../runtime/cad-2d-skill/src/cad_skill_core/hvac/symbols.py), [auditor.py](../../../runtime/cad-2d-skill/src/cad_skill_core/hvac/auditor.py) | 新增 `SmartLabelPlacer` 障碍场评分器（综合避让墙线、尺寸链、轴号圈、洁具图块、管道及已有文字）与 `HVAC_TEXT_OVERLAP` 自动检测，全套 5 张图纸实现 **0 处文字重叠**。 |
| 10 | 供暖平面自动布线与设备排布优化 | **尚未实现** | **已实现且通过实际测试** | [drafter.py](../../../runtime/cad-2d-skill/src/cad_skill_core/hvac/drafter.py) | 实现窗下散热器居中布置、同侧上进下出 `DN15` L 形正交支管、走廊上供下回同程折返干管、热力入口与屋顶膨胀水箱无遮挡排布。 |
| 11 | 1:100 建筑与暖通尺寸及不拆词文字标注 | **已实现但需要优化** | **已实现且通过实际测试** | [symbols.py](../../../runtime/cad-2d-skill/src/cad_skill_core/civil/symbols.py), [drafter.py](../../../runtime/cad-2d-skill/src/cad_skill_core/hvac/drafter.py) | 新增 `draw_axis_bubble(..., stem_to_x=...)` 横向轴线引线、1:100 真实毫米级两道尺寸链、引出线标注及中英混合防拆词换行器 `_wrap_cjk_preserving_ascii`。 |
| 12 | GB/T 50114 正面斜二测全系统轴测图生成 | **尚未实现** | **已实现且通过实际测试** | [drafter.py](../../../runtime/cad-2d-skill/src/cad_skill_core/hvac/drafter.py) | 实现 `generate_hvac_axonometric_sheet`：X 轴水平、Z 轴竖直、Y 轴 45° 斜投影错位排布，北排与南排共 **16 根双管立管、95 处散热器节点（155 组 / 2049 片）** 零省略完整呈现。 |
| 13 | 1:100 大坐标 CAD 彩色与黑白打印双模式渲染 | **已实现但受 5000mm 视口限制** | **已实现且通过实际测试** | [auditor.py](../../../runtime/cad-2d-skill/src/cad_skill_core/hvac/auditor.py) | 新增 `export_hvac_sheet_pdf_png`，支持任意建筑毫米级图框精确映射至 A1/A0 纸张，同时输出 CAD 彩色预览与工程黑白线宽等级打印图（灰显底图 + 黑粗管线）。 |
| 14 | 全套 DWG、DXF、单页及合并 PDF 图册导出 | **已实现且通过实际测试** | **已实现且通过实际测试** | [auditor.py](../../../runtime/cad-2d-skill/src/cad_skill_core/hvac/auditor.py), [native_ops.py](../../../runtime/cad-2d-skill/src/cad_skill_core/cad_drivers/native_ops.py) | 完整交付 5 份 `.dwg`、5 份 `.dxf`、5 份单张 `.pdf`、1 份合并全套图册 `.pdf` 及 13 张全局/局部 `.png` 预览图。 |
| 15 | 暖通工程闭环自动审图与 CLI 集成 | **部分实现** | **已实现且通过实际测试** | [auditor.py](../../../runtime/cad-2d-skill/src/cad_skill_core/hvac/auditor.py), [cli.py](../../../runtime/cad-2d-skill/src/cad_skill_core/cli.py) | 新增 `reconstruct-tianzheng`、`generate-hvac`、`audit-hvac` 三个独立 CLI 子命令，自动核查原始底图 SHA-256 零修改、立管/管径/片数跨图一致性、字体覆盖与文字零重叠。 |
