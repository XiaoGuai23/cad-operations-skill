# CAD Operations Skill 差距分析与通用能力沉淀报告

- **验证基准项目**：某综合楼供暖工程全套施工图设计（[cases/hvac-comprehensive-building/](cases/hvac-comprehensive-building)）
- **核心代码库路径**：[runtime/cad-2d-skill/src/cad_skill_core/](runtime/cad-2d-skill/src/cad_skill_core)
- **自动化测试报告**：[pytest_results.txt](cases/hvac-comprehensive-building/validation/pytest_results.txt)（**165 passed in 2.80s, 0 failed**）

---

## 一、架构隔离与工程泛化原则核查

本次改造严格执行**通用底层能力（`cad_skill_core`）与单项目数据脚本（`cases/hvac-comprehensive-building/`）物理分离**：
1. `runtime/cad-2d-skill/src/cad_skill_core/` 中**零硬编码**任何本项目的房间号、开间尺寸（`59.0m`/`57.6m`）、片数（`2049`）或立管坐标；所有绘图与审图函数均由结构化 `HeatingNetworkModel` 数据模型驱动，并在单元测试中通过合成 2 跨 2 层小楼模型的泛化验证（修复了早期轴测图假设至少 8 跨的索引越界隐患）。
2. 原始输入文件全程保持只读（`chmod a-w`），`.gitignore` 已新增 `cases/*/input/` 规则防止误提交用户私密图纸，未向任何远程仓库执行推送。

---

## 二、真实工程暴露的 7 项核心短板、根因及通用化增强方案

### 短板 1：二进制 `.doc` 任务书无法读取，DOCX 内嵌示意图与公式丢失
- **表象与根因**：`cad_skill_core/documents/extract.py` 原仅注册 `.docx/.pdf/.md/.txt/.csv` 后缀，传入高校与设计院常见的旧版 `.doc` 直接抛出 `UnsupportedSourceError`；同时 `_extract_docx` 仅遍历 `<w:t>` 文本节点，忽略了 `<m:oMath>` 公式节点及 `word/media/*` 内嵌系统图/草图。
- **通用化沉淀**：修改 [extract.py](runtime/cad-2d-skill/src/cad_skill_core/documents/extract.py)：
  - 新增 `_extract_doc`：自动探测 macOS `/usr/bin/textutil` 或跨平台 LibreOffice `soffice --headless --convert-to docx` 在临时沙箱无损转换提取，并将返回 `SourceFragment.file` 精确重绑回原 `.doc` 路径以保证溯源一致。
  - 升级 `_extract_docx`：支持 `<m:oMath>` 数学公式文本提取，并自动扫描文档内嵌图片输出像素尺寸元数据及可选 `OcrFn` 识别文本。

### 短板 2：天正建筑（T20/TArch）`PROXYGRAPHICS=0` 图纸在非天正环境下墙体门窗全部消失
- **表象与根因**：国内建筑底图普遍由天正建筑绘制。当原图保存时未开启代理图形（`PROXYGRAPHICS=0`，DXF 组码 `310` 代理图形区仅含 `0800000000000000` 8 字节空头），无论是 LibreDWG、ODA 还是非天正 AutoCAD 打开，全部 `TCH_WALL`、`TCH_OPENING`、`TCH_COLUMN`、`TCH_RECTSTAIR`、`TCH_TEXT` 均退化为空白代理实体——这也是原课程设计计算书作者被迫在 1.7 节手工简化建筑尺寸的直接原因。
- **通用化沉淀**：新增 [tianzheng_proxy.py](runtime/cad-2d-skill/src/cad_skill_core/hvac/tianzheng_proxy.py) 与 CLI 子命令 `cad-skill reconstruct-tianzheng`：
  - 解析天正 `ACAD_PROXY_ENTITY` 实体二进制位流（组码 `93` + 第二个 `310` 段）：解码 `0x5B` 字节异或掩码保护的 IEEE-754 双精度三维墙中线端点与墙厚，自动偏移生成双线墙体（`ARCH-WALL`）；解码门窗洞口编号、宽深及开启方向（`ARCH-WINDOW`）；解码天正矩形柱（`ARCH-COLUMN`）、双跑楼梯踏步（`ARCH-STAIR`）及 GBK 房间/图名文本（`ARCH-TEXT`）。
  - 在 `generate_hvac_floor_plan_sheet` 中引入 `_build_clean_plan_doc_from_base`（基于 `ezdxf.addons.Importer`），将还原后的洁净二维图元与引用图块导入全新 `R2010` 文档，彻底消除残留 `TCH_*` 类表与畸形 `ACAD_LAYOUT` 导致 `dxf2dwg -> dwg2dxf` 往返校验报错 `'DXFLayout' object has no attribute 'dxf'` 的隐患。

### 短板 3：缺少暖通专业统一拓扑数据模型与跨图一致性守恒校验
- **表象与根因**：若分别独立绘制首层、标准层、顶层平面图与系统轴测图，极易出现立管编号遗漏、管径前后矛盾或平面片数之和与材料表不一致。
- **通用化沉淀**：新增 [models.py](runtime/cad-2d-skill/src/cad_skill_core/hvac/models.py)：
  - 定义通用数据模型 `HeatingNetworkModel`（聚合 `RiserGroupNode`、`RadiatorGroupNode`、`PipeSegmentEdge`、`SpecialtyDeviceNode`、`ScheduleEntry`）。
  - 实现 `validate_heating_network_model`：自动验证立管 `L1..Ln` 连续性、散热器与立管归属关系、供回水节点防短接、分层片数累加与总表守恒。

### 短板 4：缺少 GB/T 50114-2010 暖通专业图层、图块与智能避让标注器
- **表象与根因**：暖通平面图空间紧凑，外墙窗下同时聚集墙线、柱、门窗、散热器、温控阀/锁闭阀、双管立管圆圈、卫生间洁具及房间名，固定偏移标注必然产生碰撞压盖。
- **通用化沉淀**：新增 [symbols.py](runtime/cad-2d-skill/src/cad_skill_core/hvac/symbols.py) 并增强 [civil/symbols.py](runtime/cad-2d-skill/src/cad_skill_core/civil/symbols.py)：
  - 建立完整的 `GB/T 50114-2010` 图层线型线宽规范及 8 种参数化暖通 CAD 图块（`HVAC_VALVE_GATE`、`HVAC_VALVE_TRV`、`HVAC_VALVE_LOCK`、`HVAC_VALVE_BAL`、`HVAC_AIR_VENT`、`HVAC_STRAINER`、`HVAC_SQUARE_COMP`、`HVAC_ANCHOR_FIXED`）与串联分组散热器图元生成器。
  - 实现通用二维障碍物网格惩罚场 `SmartLabelPlacer`：支持注册建筑文字、尺寸链、轴号圈、墙线、管道与洁具图块，从候选方位集中自动优选零碰撞落位并按阈值自动补画细引出线。
  - 在 `civil/symbols.py` 的 `draw_axis_bubble` 中新增横向轴线引线参数 `stem_to_x`。

### 短板 5：缺少 GB/T 50114 正面斜二测多楼层双管系统轴测图生成器
- **表象与根因**：原有 `modeling3d` 仅面向机械零件正等轴测投影，无法生成暖通施工图要求的“正面斜等轴测 / 正面斜二测”全楼双管水力系统图。
- **通用化沉淀**：在 [drafter.py](runtime/cad-2d-skill/src/cad_skill_core/hvac/drafter.py) 中实现通用 `generate_hvac_axonometric_sheet`：
  - 采用校准后的 45° 斜投影系数，使北排立管斜向右上自然落入南排立管柱跨净空通道，同跨并列立管自动横向错开，双管供回间距恒定清晰，完整呈现任意跨数、任意层数的全部立管、散热器、干管坡度、补偿器、排气泄水及定压入口装置。

### 短板 6：大坐标 1:100 建筑图幅导出与双模式（彩色 + 黑白打印）审图渲染缺失
- **表象与根因**：原有 `export_civil_a3_print_pdf_png` 针对纸面毫米坐标设计（跨度 >5000mm 时回退），而 1:100 建筑底图在模型空间跨度达 `84,100 × 59,400 mm`。
- **通用化沉淀**：在 [auditor.py](runtime/cad-2d-skill/src/cad_skill_core/hvac/auditor.py) 中实现 `export_hvac_sheet_pdf_png` 与 `merge_pdf_sheets`，支持任意模型空间视口精确缩放至标准图幅，支持 `color` 与 `monochrome`（按真实工程线宽区分主次及灰显底图）双模式输出及局部高倍率裁切检查。

### 短板 7：跨平台字体发现与无 Homebrew macOS 环境的 DWG 驱动探测细节
- **表象与根因**：`build_font_search_roots()` 原需显式传参且默认不含系统字体目录；`native_ops.py` 在无 `brew` 的 macOS 上提示信息不够直观，且未扫描 `~/.cad-operations/tools/libredwg/bin/` 子目录。
- **通用化沉淀**：更新 [inventory.py](runtime/cad-2d-skill/src/cad_skill_core/fonts/inventory.py)（支持默认空元组参数与 `include_system_roots: bool = False`）及 [native_ops.py](runtime/cad-2d-skill/src/cad_skill_core/cad_drivers/native_ops.py)（支持 `libredwg/bin` 自动发现与源码编译指引）。

---

## 三、新增模块、公共 API 与 CLI 子命令清单

| 模块 / 入口 | 新增关键类 / 函数 / 命令 | 用途说明 |
| --- | --- | --- |
| `cad_skill_core.hvac.tianzheng_proxy` | `analyze_tianzheng_proxies`, `reconstruct_tianzheng_entities_in_doc` | 天正 T20/TArch 无代理图形二进制实体诊断与标准图层几何重建 |
| `cad_skill_core.hvac.models` | `HeatingNetworkModel`, `validate_heating_network_model` | 供暖管网统一拓扑模型 JSON 序列化与工程连通性/守恒验证 |
| `cad_skill_core.hvac.symbols` | `ensure_hvac_linetypes_layers_and_styles`, `SmartLabelPlacer`, `draw_radiator_plan_symbol` | GB/T 50114 图层线型图块初始化、智能避让引线标注器、串联散热器符号 |
| `cad_skill_core.hvac.drafter` | `generate_hvac_floor_plan_sheet`, `generate_hvac_axonometric_sheet`, `generate_hvac_notes_and_schedule_sheet` | 首层/标准层/顶层供暖平面图、正面斜二测系统轴测图、说明图例材料表生成 |
| `cad_skill_core.hvac.auditor` | `audit_single_hvac_dxf`, `audit_hvac_drawing_set`, `export_hvac_sheet_pdf_png`, `merge_pdf_sheets` | 单图与全套供暖图纸工程审计、文字碰撞检测、双模式 PDF/PNG 渲染与合册 |
| `cad-skill` CLI (`cli.py`) | `reconstruct-tianzheng`, `generate-hvac`, `audit-hvac` | 跨工作目录（CWD-independent）命令行一键调用 |

---

## 四、单元测试、集成测试与回归测试验证结果

执行命令见 [reproduction_and_usage_guide.md](cases/hvac-comprehensive-building/reports/reproduction_and_usage_guide.md)，完整日志见 [pytest_results.txt](cases/hvac-comprehensive-building/validation/pytest_results.txt)：
- **新增核心单元测试**（[test_hvac_and_tianzheng.py](runtime/cad-2d-skill/tests/unit/hvac/test_hvac_and_tianzheng.py)，5 项）：覆盖 `.doc` 转换、DOCX 内嵌图 + OCR、系统字体根目录与横向轴号、拓扑短接/片数失配拦截、2 跨合成模型轴测图与说明表生成审计、天正 `0x5B` 异或墙体代理重建 —— **全部通过**。
- **端到端工程验收测试**（[test_case_end_to_end.py](cases/hvac-comprehensive-building/tests/test_case_end_to_end.py)，4 项）：覆盖 3 个原始输入文件 SHA-256 零修改、天正 411 墙/263 门窗解码与 5 项差异记录、`16` 立管 / `155` 组 / `2049` 片分层守恒、全套 5 张 DWG/DXF/PDF/PNG 完整性及 `0` 错误 `0` 警告 `0` 文字重叠 —— **全部通过**。
- **既有模块回归测试**（`documents`, `fonts`, `cad_drivers`, `standards`, `layout` 共 156 项）：**全部通过，零回归破坏**（总计 **165 passed, 0 failed**）。
