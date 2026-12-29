# CAD Operations Skill — MCP Server 与自动出图 Web 网关指南

本文档说明如何启动和接入 `cad_skill_core.mcp` 提供的标准 **MCP（Model Context Protocol）Server** 与 **自动出图网站 FastAPI HTTP 网关**。

用资源 `cad://tools/search?q=暖通` 或 `cad://tools/search?q=hvac` 可查找同一组暖通工具。按完整名称查询时，例如 `cad://tools/search?q=cad_generate_hvac`，只返回当前会话可见的对应工具。以 `cad_` 开头的名称按全名匹配，查找一组生成工具可使用关键词 `generate`。只读模式、专业域和白名单继续生效。搜索仅列出工具和参数。

日常建模、投影、改图和预览都在文件上完成。工作台启动时不探测桌面 CAD。Windows 整合包优先用 LibreDWG，主程序不可用时可尝试同组 `dwgwrite`、`dwgread` 或独立的 ACadSharp。包内转换失败时保留原件和报告，不从外部 PATH 借用程序。仅在用户要求原生验收时，用指定 CAD 检查单独的成品副本。下文的实时会话和重画接口为旧客户端保留。

`cad-skill convert` 生成工作副本。核对 `output_path`、`engine_attempts`、`engine_id` 和 `readback_engine_id`。导出 DWG 要求 `roundtrip_verified=true`，单向导入 DXF 时该值为 `false`。工作副本的 `delivery_allowed=false`，正式出图另做[分级验收](unified-acceptance-and-delivery.md)。

> **组件版本与兼容边界说明**
> - **运行时与技能包版本 (`cad-2d-skill` / `cad-operations` 10 技能)**：`2.18.1`（标识 CLI 命令、二维/三维/多专业出图与存量精改引擎版本，含 1 个根路由技能 + 9 个配套子技能）。
> - **MCP 服务端版本** `serverInfo.version` 与运行时一致，本版为 `2.18.1`。`/mcp` 使用 JSON-RPC 2.0，提供 42 项工具，可通过 `--domain` 按专业裁剪。初始化默认协商 MCP `2025-06-18`，也支持 `2025-03-26` 和 `2024-11-05`。

---

## 1. 本地 AI 客户端接入（`stdio` 模式）

可连接 Claude Desktop、Cursor、Codex、Antigravity 等支持上述 MCP 版本及 `stdio` 的客户端。协议兼容范围与安装器可自动更新的客户端范围不同。

在准备使用的 2.18.1 安装目录打开 PowerShell，运行 `.\cad-skill.exe --doctor --json` 或 `.\cad-skill.exe --bundle-info`。两者返回同一份报告。核对 `bundle_id`、`active`、`runtime`、`python_isolated` 和 `launcher_integrity`。检查 `registration`、`guide_differences`、`bindings` 和 `path_resolution`，处理旧指引或入口冲突。普通终端的 PATH 和其他 Python 环境保持原样，客户端应直接调用本包的绝对路径。

### `mcpServers` 配置示例

首次接入时，核对安装目录中的 `mcp-example.json`，仅合并所需服务。下面的两个占位符均须换成实际绝对路径。Windows 路径在 JSON 中应写双反斜杠。每个项目使用独立的 `--workspace`，保留客户端原有权限和其他服务。Codex 使用 `config.toml` 的 `mcp_servers` 表，按相同的 `command` 和 `args` 填写。

```json
{
  "mcpServers": {
    "cad-operations-skill": {
      "command": "<当前安装目录中 cad-skill.exe 的绝对路径>",
      "args": ["mcp-stdio", "--workspace", "<项目工作目录的绝对路径>"]
    }
  }
}
```

### 安装、更新与还原

安装器只检查受支持的当前用户配置。Codex 使用 `%CODEX_HOME%\config.toml`，未设置时用 `%USERPROFILE%\.codex\config.toml`。另检查 Claude Code 的 `%USERPROFILE%\.claude.json`、Claude Desktop 的 `%APPDATA%\Claude\claude_desktop_config.json` 和 Cursor 的 `%USERPROFILE%\.cursor\mcp.json`。

对可识别且参数受支持的既有 `cad-skill mcp-stdio` 服务，安装器只更新 `command`，保留工作目录、参数和其他设置。不会新建或启用服务。项目级配置、自定义脚本、虚拟环境入口、特殊参数和归属不清的项目留给用户核对。安装后重启相关客户端，通过 `bindings` 和安装目录 `logs` 中的 `BINDING` 记录检查结果。

更新时仅备份 MCP 的原命令片段和校验信息。要撤销最近一次有效更新，关闭工作台和客户端，使用安装时相同的 `CODEX_HOME`，在 `history` 对应记录目录运行 `.\restore.cmd`，核对提示后确认。该操作还会还原同次变更的受管入口，其他 MCP 字段保留。若受管命令已被修改，先检查冲突。

---

## 2. 自动出图网站与远程 Agent 接入（HTTP 模式）

从开始菜单打开 **CAD Skill Shell**，或双击已核对安装目录的 `CAD Shell.exe`。切换到项目目录后运行下列命令。该窗口使用包内私有 Python，专用 PATH 仅作用于该窗口和子进程。

```text
cad-skill mcp-http --host 127.0.0.1 --port 8765 --workspace ".\output\mcp_workspace"
```

### 核心 HTTP 端点

| 端点 | 方法 | 用途 |
| :--- | :--- | :--- |
| `/` 或 `/showcase` | `GET` | 内置 **四区工程样图与实证门户（Showcase Portal）**（机械/土木桥梁/环境水务/电气暖通案例一键载入 Studio） |
| `/studio` | `GET` | 内置中文 **CAD 智能自动出图与精改工作台（Web Studio 2.0）**（支持二维矢量点选/框选、红绿叠图 Diff、三维拖拽检视与步骤回放） |
| `/mcp` | `POST` | 标准 MCP Streamable HTTP JSON-RPC 2.0 接口 |
| `/api/v1/health` | `GET` | 服务状态、协议版本、已注册工具数、鉴权开启状态与沙箱路径 |
| `/api/v1/drivers` | `GET` | 按需探测本机 AutoCAD（2021–2026）、中望、浩辰、CAXA 及转换器。包内离线转换能力另见 `--bundle-info` 的 `conversion.offline_engines` |
| `/api/v1/standards` | `GET` | 列出内置 4 套多行业制图标准预设包（机械精加工 / 重工夹具 / 市政土建 / ISO 国际蓝图） |
| `/api/v1/standards/enterprise-pack` | `POST` | 创建、检视或套用企业院标包（`.cad-pack.zip`，封装 `INSERT+ATTRIB` 属性图框、`.ctb` 与标准件 `BLOCK` 符号库） |
| `/api/v1/uploads` | `POST` | 上传本地 `.dxf` / `.dwg` / `.step` / `.docx` / `.doc` / `.pdf` / `.cad-pack.zip` / `.ctb` 至受控沙箱 |
| `/api/v1/tasks/compile` | `POST` | 从项目书 Markdown / Word / PDF 参数表编译 `DrawingSpec` |
| `/api/v1/tasks/generate` | `POST` | 同步生成二维/三维图纸（支持 `standard_profile` 标准切换并自动返回 `rubric_score`） |
| `/api/v1/tasks/revise` | `POST` | 基于图元 Handle 与 SHA-256 指纹执行原子局部改图 |
| `/api/v1/tasks/revise-nl` | `POST` | 基于蓝色虚线框选坐标（或图元 Handle）执行口语化自然语言直接改图并联动刷新画布 |
| `/api/v1/tasks/redline-closeout` | `POST` | 审图红线批注 PDF（支持单页/多页按页图纸关联与总数核验）自动改图并生成逐条销项回复单 PDF |
| `/api/v1/tasks/score` | `POST` | 对任务图纸或任意 DXF 执行 100 分制五维工程审图打分（兼容 `cad-1000-hours` `rubrics.json`） |
| `/api/v1/tasks/acceptance` | `POST` | 统一分级验收入口（`light` / `delivery`，支持本机 CAD 或 `driver_preference="opensource"` + `.ctb` 双引擎矢量 PDF 交付核验） |
| `/api/v1/tasks/{task_id}/acceptance` | `GET` | 读取指定任务的哈希绑定统一分级验收报告（与 CLI、MCP 同源） |
| `/api/v1/mechanical/tolerance-dfm` | `POST` | `GB/T 1800` / `ISO 286` 孔轴公差配合解算、一维极值/RSS 尺寸链与机械 DFM 审查 |
| `/api/v1/civil/calc` | `POST` | 公路桥梁水文、截面（T 梁/单箱多室箱梁）、连续多跨包络、弯斜桥放样、`E1/E2` 抗震、三维钢束防碰撞与 Word 毕设论文生成 |
| `/api/v1/civil/generate` | `POST` | 生成土木与桥梁审计级 CAD 图纸（总体布置、横断面、钢束布置、桥墩桥台及支座、力学影响线与包络图） |
| `/api/v1/env/generate` | `POST` | 污水处理厂水力高程剖面、厂区总平管综交叉/共线净距防碰撞、阀门井大样与暴雨非恒定流调蓄路由 |
| `/api/v1/electrical/analysis` | `POST` | `IEC 60909` 三相短路电流与断路器动热稳定校验、主接线拓扑审计及直流防跳二次原理图 DXF 生成 |
| `/api/v1/hvac/generate` | `POST` | 天正建筑 `ACAD_PROXY_ENTITY` 无损底图重建、`GB/T 50114` 多层/高层供暖轴测图与材料表生成及分层审查 |
| `/api/v1/benchmark/cad1k` | `POST` | 运行免视频 `cad-1000-hours` 离线工程基准评测套件并返回成绩单 |
| `/api/v1/tasks/{task_id}` | `GET` | 查询任务状态、审计摘要与产物清单 |
| `/api/v1/tasks/{task_id}/artifacts/{filename}` | `GET` | 安全下载 `.dxf` / `.svg` / `.png` / `.pdf` / `.step` / `.stl` / `.obj` / `.glb` / `audit.json` |
| `/api/v1/jobs` | `POST` / `GET` | 提交或列出 **独立子进程隔离的异步出图任务**（`queued` → `running` → `completed`） |
| `/api/v1/jobs/{job_id}` | `GET` | 查询异步任务实时状态、耗时与结果 |
| `/api/v1/jobs/{job_id}/cancel` | `POST` | 安全取消排队中或运行中的异步任务 |
| `/api/v1/tasks/generate-stream` | `POST` | **边画边看**：生成并以 SSE 逐阶段推送（`start` → `stage`* → `process` → `result` → `done`）；参数同 `generate`，另加 `pace_ms` 观看节奏（不拖慢生成本身） |
| `/api/v1/tasks/{task_id}/process` | `GET` | 读取任务图纸的制图步骤日志（`cad-process-journal/v1`）与坐标化检查结果（`cad-process-checks/v1`） |
| `/api/v1/process` | `POST` | 同上，按 `task_id` 或沙箱内 `dxf_path` 读取 |
| `/api/v1/live-draw` | `POST` | 按步骤把图纸重画进运行中的 AutoCAD/中望/浩辰（Windows COM，默认新建文档）、监听 DXF，或只生成 `live_draw.ps1` 脚本 |

### 生产部署安全环境变量（可选）

- `CAD_API_KEY`：设置后自动对 `/mcp` 与 `/api/v1/*` 启用常量时间 `Bearer <token>` / `X-API-Key` 鉴权（未设置时保持本地开发免密模式）。
- `CAD_CORS_ORIGINS`：逗号分隔的允许跨域前端源列表（如 `http://localhost:3000`）。

---

## 3. 已暴露的 MCP Tools（当前 42 个，以 `tools/list` / `/api/v1/health` 返回为准；支持 `--domain core|mechanical|3d|civil|hvac|electrical|environmental|revision|standards` 按 9 个专业域动态挂载）

1. `cad_doctor` 检查代码环境、Python 渲染栈、本机中文字体覆盖率和三维内核能力。默认跳过桌面 CAD 探测。整合包启动绑定另用 `cad-skill.exe --doctor --json` 核对。
2. `cad_compile_spec`：解析项目书/手册/CSV/DOCX/PDF，编译 `DrawingSpec`（自动融合已确认的项目制图偏好记忆）并拦截缺失尺寸与冲突参数。
3. `cad_validate_spec`：严格校验 `DrawingSpec` 结构、尺寸锚点与溯源完整性。
4. `cad_learn_standard`：从参考样图 `.dxf`、施工图册文件夹（多张 `.dxf`）及学院参考说明书 `.docx` 自动反向提取图层、线宽、字高、`DIMSTYLE`、图号前缀习惯以及 Word 页边距/封面栏标签/三级标题字号/三线表样式，沉淀至 `.cad-memory/`（自动剥离样本学生个人信息）。
5. `cad_generate_mechanical_2d`：生成国标/ISO 三视图零件与装配图（支持 `standard_profile` 标准预设切换、自动避让修复与实时 `rubric_score`）。
6. `cad_generate_electrical_sld`：生成单母/分段/双母电气主接线图（DXF/SVG/PDF/PNG + 交叉审计 + 制图步骤日志 `*.journal.json` + 坐标化检查 `*.checks.json`；调用带 `_meta.progressToken` 时逐阶段发送 `notifications/progress`）。
7. `cad_generate_pavement`：生成道路路面结构设计图（原生 `HATCH` + `DIMENSION` 审计级 DXF + PNG）。
8. `cad_inventory_dxf`：列出 DXF 可编辑图元句柄（Handle）、坐标与当前 SHA-256。
9. `cad_revise_dxf`：执行带 `DocumentCheckpoint` 回滚保护的局部原子改图（支持 `dry_run`）。
10. `cad_revise_by_nl`：基于框选区域或图元句柄执行多子句自然语言直接改图，写盘后自动重读 DXF 逐项核对物理尺寸（`PostConditionVerifier`）。
11. `cad_preview_and_diff`：渲染局部放大 PNG 区域图或改图前后对比图；传 `process_stage=k` 时渲染“画到第 k 步”的图纸（返回 `next_stage_index`，可逐步给聊天用户看图）。
12. `cad_generate_3d`：生成并独立回测水密流形三维模型（`model.step` AP214 / `.stl` / `.obj` / `.glb` / `model3d.dxf` / `iso.png` / `audit-3d.json`）。
13. `cad_project_3d_to_2d`：将三维规约 `Model3DSpec` 正交/剖视投影为多视图二维 `DrawingSpec`。
14. `cad_list_drivers`：只读探测本机安装的 AutoCAD（2021–2026）、中望 CAD（ZWCAD）、浩辰 CAD（GstarCAD）、CAXA 电子图板及 ODA 转换器矩阵。
15. `cad_verify_roundtrip` 比较 DWG 与 DXF 往返前后的图层、块、布局、样式、图元数与总包围盒。结构比较不能代替正式交付验收或实际打印预览。
16. `cad_compile_3d_spec`：将中英文口语化描述或项目书文档编译为三维 `Model3DSpec`。
17. `cad_open_viewer`：打开 MCP App 常驻交互式蓝图与三维审图台。
18. `cad_app_load_scene`：供 MCP App 画布内部加载二维矢量图元与三维棱线网格（默认附带 `process`：步骤日志与检查标记）。
19. `cad_score_drawing`：执行 100 分制五维工程审图打分（评定 `S/A/B/C/D` 级，兼容 `cad-1000-hours` `rubrics.json`），并可通过 `include_unified_acceptance=true` 执行统一分级验收（`light` / `delivery`）。
20. `cad_run_cad1k_eval`：运行免视频 `cad-1000-hours` 离线工程基准评测套件。
21. `cad_audit_legacy_drawing`：对任意外部/历史存量 DXF 执行六维体检与确定性自动清洗（按 `$INSUNITS` 换算接缝容差并保留三维高程几何）。
22. `cad_apply_revision_ir`：执行统一结构化改图中间表示（`cad-revision-ir/v2.3`，覆盖 10 种几何增删改特征原语 + 事后重开 DXF 逐项物理核验）。
23. `cad_vector_diff`：计算改图前后句柄级与图块引用级红绿矢量叠加差异。
24. `cad_manage_preferences`：查询、带作用域识别的口语教学（自动区分「这张」单图临时要求与「以后/本项目」长期偏好）、样图内容哈希去重提取、确认/停用及成对出图验收（`evaluate_paired`）。
25. `cad_generate_feature_graph`：基于自由轮廓 + 可组合特征图谱（`cad-feature-graph/v1`：多边形/T 型板/圆角倒角/阵列孔/腰形槽/矩形方槽）生成非标异形件国标三视图。
26. `cad_manage_regressions`：沉淀错题或审图修正案例（含出错条件、修复动作、无参可迁移检查 `transferable_checks`，以及统一验收反例包 `capture_acceptance` / `replay_acceptance_bundle`），支持按零件族/操作类型检索（`query`）、异参新图双图验证晋升（`promote`）与一键回放核验（`replay`）。
27. `cad_civil_bridge_calc`：零外部软件依赖的公路桥梁结构计算与跨图一致性/电算表超限校核引擎（`JTG D60-2015` / `JTG 3362-2018`）。
28. `cad_generate_civil_bridge`：生成 5 类公路桥梁与结构力学审计级 CAD 图纸（原生 `ARCHTICK` 建筑斜线标注、圆柱桩 S 折断符、地面线、100 分制审图评分）。
29. `cad_get_drawing_process`：说明一张图是怎么画出来的——按顺序的制图阶段（生成时实录，或按图层推断并明确标注）及每步依据参数，加上按坐标标注的检查发现、已通过项与未检查项（只读）。
30. `cad_live_draw` 支持 Windows COM 新文档、监听 DXF 和仅生成脚本。用 `entities_planned`、`entities_drawn`、`skipped_by_type` 和 `font_warnings` 区分计划、确认写入、未支持对象及待核实字体。
31. `cad_propagate_fixture_change`：声明式三维/二维装配联动工程变更引擎（支持 `drilling_jig`、`flange_bolted_joint`、`bearing_cap_assembly` 多体 STEP/GLB 贴合面与同轴度实测校核、`GB/T 70.1` / `5782` 紧固件自动选型、二维全剖视图与 BOM 明细表同步及工程师决策一键重算）。
32. `cad_run_acceptance` 默认执行 `light` 文件检查。正式交付用 `tier="delivery"` 和 `driver_preference="opensource"`，要求回读实际 DWG 并比较两份独立绘制的 PDF。仅做轻量检查时省略驱动字段，或传 `run_native_delivery=false`。为兼容旧客户端，显式传 `driver_preference="opensource"` 且未指定运行开关会触发交付验证。
33. `cad_project_external_3d` 支持 STEP、STL、GLB 的消隐投影和剖视。用 `inspect_catpart` 预检原生单件，`read_xcaf_bom` 查看装配记录，`convert_step` 导出待复核的 STEP。显式指定的 `companion_step_path` 提供出图几何，`reference_step_path` 仅作原生零件几何对照。详见 [CATIA 输入和结果判读](catia-v5-and-step.md)。
    单件 STEP 或 CATPart 需补查杆径时，使用 `project_hlr`、未剖切三视图和布尔值 `review_shaft_diameter=true`。核对 `dimension_metadata.shaft_review`，成功出图仍为 `partial`，仅用于审图。
    原生单件中有可追溯的独立平面片时可用 `{"model_path":"part.CATPart","action":"review_solid_and_fills"}`。下载本次 ZIP 并核对 `bundle_sha256`。包内保留混合 STEP、独立实体 STEP、三视图和复核记录。图上只标实体宽、高、深，排除的片面可能伸出轮廓。结果为 `partial`，不可用于加工。
    对原生 CATPart 单件，`convert_step` 可单独指定 `include_planar_fills=true` 保留可核对的独立平面片。该布尔选项默认关闭，与配套、参考及装配输入互斥。若返回 `unresolved_native_fills=true`，仅核实了实体。`solid_only=false` 的混合 STEP 仅供审图。请记录 `source_import.conversion.native_fill_inventory`、`repairs` 和 `warnings`，并复核片面的显隐与抑制状态。
34. `cad_grip_edit`：零漂移单句柄微调 `DIMENSION` / `LEADER` / `TEXT` / `MTEXT` 夹点坐标（严格锁定公称测量值与未改图元）。
35. `cad_generate_wwtp` 支持水力高程图 `hydraulic_profile`、管综审查 `yard_piping`、自动避让 `auto_route_yard`、阀门井 `valve_vault`、管底标高优化 `lp_inverts`、暴雨演算 `storm_routing` 和调蓄比选 `optimize_storm`。详见[污水厂示例](command-examples.md)。
36. `cad_redline_closeout`：审图中心红线批注 PDF（`/Annots` 或红色云线矢量框 + 中文批注）配准、生成哈希锁 `CommentLedger`、自动逐条局部改图并输出销项回复单 PDF。
37. `cad_tolerance_and_dfm`：`GB/T 1800` / `ISO 286` 孔轴公差配合解算（如 `Ø40 H7/g6`）、一维尺寸链极值/均方根（RSS）校核与机械 DFM 工艺防呆审查（只读安全工具）。
38. `cad_manage_enterprise_pack`：创建、检视或套用可移植企业院标包（`.cad-pack.zip`，封装自定义 `INSERT+ATTRIB` 属性图框、会签栏、`.ctb` 样式表与标准件 `BLOCK` 符号库）。
39. `cad_electrical_analysis`：`IEC 60909` 三相短路电流与断路器动热稳定校验、独立主接线拓扑连通性审计及直流控制防跳回路 + 端子排二次原理图出图。
40. `cad_reconstruct_tianzheng`：动态解析 `doc.classes` 中天正建筑（`T20`/`TArch` `TCH_*`/`TDb*`）`ACAD_PROXY_ENTITY` 二进制墙体、门窗洞口、构造柱、楼梯与 GBK 标注并重建为标准 `ARCH-*` 图层原生图元（对无法识别的代理实体原样保留并列出 `unrecognized_proxies`，严禁误删或覆盖原文件）。
41. `cad_generate_hvac`：基于统一热网模型 `HeatingNetworkModel` 与建筑条件底图 DXF，一键生成全套 5 张 `GB/T 50114-2010` 热水供暖施工图（`暖施-01`..`暖施-05`：首层/标准层/顶层平面图、正面斜二测系统轴测图、设计说明及设备材料表，原子确定性落盘）并执行图集一致性校核。
42. `cad_audit_hvac`：只读审计单张暖通 DXF、全套 `暖施-01`..`暖施-05` 施工图集或 `HeatingNetworkModel` 拓扑（核验必出图号齐全性、干管/立管/散热器/表格实绘图元数量、总回水管 `Z1` 管径/长度/坡度参数一致性、`MTEXT`/`TEXT` 图例与零文字重叠）。

## 4. MCP Resources 与 Prompts

- **Resources**：
  - `ui://cad-operations/viewer.html`
  - `cad://standards/gb-mechanical`
  - `cad://standards/presets`
  - `cad://schemas/drawing-spec`
  - `cad://schemas/model-3d-spec`
  - `cad://revision/operations`
  - `cad://tasks/{task_id}/audit`
  - `cad://tasks/{task_id}/acceptance`
  - `cad://tasks/{task_id}/process`（制图步骤日志 + 坐标化检查结果）
- **Prompts**：
  - `draft-from-brief`
  - `safe-dxf-revision`

## 5. 制图过程可视化（步骤日志 · 回放 · 检查上图 · 实时推送 · CAD 逐步重画）

| 能力 | 入口 | 说明 |
| :--- | :--- | :--- |
| 步骤日志 | `<stem>.journal.json`（`cad-process-journal/v1`） | 每个阶段记录标题、依据参数 `basis`、新增图元句柄、范围框和耗时。主接线图由生成器边画边记（`inferred: false`）；其它图纸按图层常规顺序推断（`inferred: true`，界面标为“按图层推断”）。DXF 被修改后哈希不符，自动改回推断，不会拿旧日志冒充。 |
| Studio 回放 | `/studio` 画布底部时间轴 | ▶ 回放 / 上一步 / 下一步 / 拖动进度条；当前阶段橙色高亮并框出范围，标出依据参数；“步骤与检查”面板可点选任一步。 |
| 检查上图 | `<stem>.checks.json`（`cad-process-checks/v1`） | 无接点的线路交叉、文字重叠等发现按图纸坐标标在图上，并随所属阶段出现；同时列出“已检查通过”和“没有检查的内容”，干净的画布不等于工程审批通过。 |
| 实时推送 | `POST /api/v1/tasks/generate-stream`、MCP `notifications/progress` | Studio “🎬 边画边看”逐阶段画到画布；主接线图为生成时直播（临时句柄 `~n`，完成后换成正式 DXF 句柄），其它领域为成图后按日志回放（`replay: true`）。 |
| CAD 逐步重画 | `POST /api/v1/live-draw`、Studio “🖥️ CAD 重画” | Windows COM 默认新建文档。明确指定 `target=active_document` 才写入当前文档。回放不会保存或关闭用户图纸。`watched_dxf` 每轮需指定全新路径，发现外部改写即停止。`script_only` 只生成脚本。详见[回放边界](review-and-environment.md)。 |

> MCP 入口：`cad_get_drawing_process`（只读，读取步骤与检查）、`cad_live_draw`（按步骤重画，READ_ONLY 模式下禁用）、`cad_preview_and_diff` 的 `process_stage`、`cad_app_load_scene` 的 `process` 字段，以及 `cad://tasks/{task_id}/process` 资源。

### 项目交付规则和布局

`cad_run_acceptance` 和 `POST /api/v1/tasks/acceptance` 接受以下字段。请替换路径，并确保图纸和规则位于本机服务允许的目录。

```json
{
  "dxf_path": "project/sheet.dxf",
  "tier": "delivery",
  "driver_preference": "opensource",
  "editability_rules_path": "project/rules.json",
  "plot_layouts": ["一层平面", "二层平面"],
  "visual_gate": true,
  "merkle_manifest": true
}
```

打分接口使用 `include_unified_acceptance=true` 和 `acceptance_tier="delivery"` 启用同一套[项目规则](unified-acceptance-and-delivery.md)。`plot_layouts` 也接受字符串 `auto` 或 `all`。下载结果时只按任务公布的文件清单取件，核对哈希，规则原件和内部回读副本不随任务发布。
