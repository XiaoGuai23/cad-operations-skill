# CAD Operations 架构审查

审查基线为 `a01c52f16af5e9d2a7acf92013289b1ad4f47292`，版本 `2.16.0`，日期为 2026-12-16。本文按仓库内的源码和调用结果判断能力。行号基于该提交，未执行的功能标为源码核对或待验证。与另一项目共用的测试见[统一基准](benchmark-plan.md)。

**当前系统适合有明确参数、模板和验收条件的多步骤任务。** 机械二维、受限三维、专业计算和局部修订已有独立执行路径。影响复杂项目交付的首要问题是同一张图在不同路径上检查的对象不同。例如，轻量验收认为图层改色前后完全一致，已有的严格结构比对却能报出具体变化。建议先统一检查范围和证据，再决定哪些耗时运算值得换用其他实现。

## 1. 从请求到文件

[主入口](../../SKILL.md#L8)规定默认由代码出图，原图只读，桌面核验单列。[任务表](../../SKILL.md#L53)给出 9 份专业指引，三维直接由主入口分派。指引供助手选择流程，运行时由 Python 入口和参数决定具体执行路径。

| 路径 | 真实调用关系及边界 |
| --- | --- |
| 命令行 | [包入口](../../pyproject.toml#L46)注册 `cad-skill`。[cli.main](../../runtime/cad-2d-skill/src/cad_skill_core/cli.py#L565) 根据子命令分派。编译项目书、生成机械图、三维投影、局部修订、专业套图和验收各有分支。CLI 可以直接调用核心函数。 |
| MCP 与网页 | [serve_stdio](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/stdio_server.py#L92) 和 [create_mcp_http_app](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/http_app.py#L1423) 接入 [MCPDispatcher](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/protocol.py#L54)。[call_mcp_tool](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L6006) 检查专业域、工具白名单、只读权限，再校验输入模型和调用处理函数。网页还有独立的上传、Studio、任务接口。[异步任务](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/task_queue.py#L182)可在子进程执行。 |
| 机械新图 | [compile_spec_from_files](../../runtime/cad-2d-skill/src/cad_skill_core/documents/spec_compiler.py#L185) 生成规格。[run_task](../../runtime/cad-2d-skill/src/cad_skill_core/pipeline.py#L198) 从任务目录找规格，校验后进入 [_run_staged_pipeline](../../runtime/cad-2d-skill/src/cad_skill_core/pipeline.py#L507)。[run_repair_loop](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/repair.py#L81) 写基础 DXF，重开后排版、标注、检查和预览，普通路径最多 3 轮。[发布事务](../../runtime/cad-2d-skill/src/cad_skill_core/pipeline.py#L1147)与[回滚](../../runtime/cad-2d-skill/src/cad_skill_core/pipeline.py#L1393)处理已核对的产物。 |
| 三维与专业任务 | [run_3d_task](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/pipeline3d.py#L34) 消费独立的 `Model3DSpec`，可再生成二维图。桥梁、暖通、电气、给排水走自己的数据结构和出图函数。[绘图日志](../../runtime/cad-2d-skill/src/cad_skill_core/process/journal.py#L83)与[事后推断日志](../../runtime/cad-2d-skill/src/cad_skill_core/process/journal.py#L190)有不同来源，推断顺序不足以证明真实操作历史。 |
| 已有图纸 | DWG 先转换为工作 DXF。[inventory_drawing](../../runtime/cad-2d-skill/src/cad_skill_core/revision/workflow.py#L61) 记录哈希、单位、句柄和结构。按修订计划、自然语言或结构化操作处理，再由 [run_unified_acceptance](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/unified_acceptance.py#L1526) 核验。原 DWG、工作 DXF、修订后 DXF、最终回读文件应分别记录哈希。 |

仓库根[项目配置](../../pyproject.toml#L46)与 [runtime 子项目](../../runtime/cad-2d-skill/pyproject.toml#L48)均注册同一命令，运行代码位于 `runtime/cad-2d-skill/src/cad_skill_core/`。[prepare_task](../../runtime/cad-2d-skill/src/cad_skill_core/task.py#L72) 和 [validate_output_identity](../../runtime/cad-2d-skill/src/cad_skill_core/task.py#L139) 校验任务目录和输出身份。统计 `git ls-files` 中 [cad_skill_core](../../runtime/cad-2d-skill/src/cad_skill_core/__init__.py#L1) 下 228 个 Python 文件，剔除整个 `web_assets/` 后为 220 个、221,731 个物理行，含注释和空行。三维 54 个文件、修订 24 个、检查 13 个。统计不含外部脚本和打包的资源副本，不能据此估算算法复杂度。

### 九份专业指引逐一核对

下表给出指引对应的生产代码。具体试验集中在第 4 至 7 节，其余路径只做静态核对。

| 指引 | 对应实现 | 分派时需保留的限制 |
| --- | --- | --- |
| [cad-2d-planner](../../companion-skills/cad-2d-planner/SKILL.md#L16) | [compile_spec_from_fragments](../../runtime/cad-2d-skill/src/cad_skill_core/documents/spec_compiler.py#L265)、[ParameterProvenance](../../runtime/cad-2d-skill/src/cad_skill_core/schema/models.py#L171)、[_spec_validation_issues](../../runtime/cad-2d-skill/src/cad_skill_core/pipeline.py#L834) | 新图缺项与冲突进入校验。局部编辑只需确认相关目标、单位和变更条件。 |
| [cad-2d-geometry](../../companion-skills/cad-2d-geometry/SKILL.md#L22) | [build_flange_geometry](../../runtime/cad-2d-skill/src/cad_skill_core/geometry/parametric.py#L201) 等六类机械件、[build_feature_graph_geometry](../../runtime/cad-2d-skill/src/cad_skill_core/geometry/feature_graph.py#L541)、[write_dxf](../../runtime/cad-2d-skill/src/cad_skill_core/geometry/dxf_writer.py#L77) | 组合图支持给定轮廓、厚度、孔阵列和切口。任意曲面件的多视图仍须另行建模。 |
| [cad-gb-standard](../../companion-skills/cad-gb-standard/SKILL.md#L12) | [load_standard](../../runtime/cad-2d-skill/src/cad_skill_core/standards/profile.py#L122)、[audit_against_enterprise_pack](../../runtime/cad-2d-skill/src/cad_skill_core/standards/enterprise_pack.py#L1988)、[construct_enterprise_pack_on_document](../../runtime/cad-2d-skill/src/cad_skill_core/standards/enterprise_pack.py#L2403) | 图层、标题栏、图号与企业包有可执行规则。每个专业和项目仍需指定适用版本及例外。 |
| [cad-font-annotation](../../companion-skills/cad-font-annotation/SKILL.md#L34) | [discover_fonts](../../runtime/cad-2d-skill/src/cad_skill_core/fonts/inventory.py#L106)、[resolve_font](../../runtime/cad-2d-skill/src/cad_skill_core/fonts/resolve.py#L19)、[normalize_shx_font_pair](../../runtime/cad-2d-skill/src/cad_skill_core/fonts/style_map.py#L161) | 字体文件可找到、字符可覆盖、最终页面可见是三个不同检查。 |
| [cad-revision-and-acceptance](../../companion-skills/cad-revision-and-acceptance/SKILL.md#L10) | [execute_revision_ir](../../runtime/cad-2d-skill/src/cad_skill_core/revision/ir_engine.py#L776)、[run_redline_pdf_to_closeout](../../runtime/cad-2d-skill/src/cad_skill_core/revision/redline_pdf.py#L2543)、[verify_pid_netlist](../../runtime/cad-2d-skill/src/cad_skill_core/process/netlist.py#L5409) | 修订、审查意见销项、流程管网验证和正式交付各有证据。明确未识别的对象和未执行的步骤。 |
| [cad-civil-bridge-road](../../companion-skills/cad-civil-bridge-road/SKILL.md#L16) | [run_full_bridge_calculation](../../runtime/cad-2d-skill/src/cad_skill_core/civil/bridge_calc.py#L2974)、[solve_independent_frame_fem](../../runtime/cad-2d-skill/src/cad_skill_core/civil/bridge_fem_solver.py#L350)、[generate_full_bridge_drawing_set](../../runtime/cad-2d-skill/src/cad_skill_core/civil/bridge_drawings.py#L5066)、[generate_pavement_bundle](../../runtime/cad-2d-skill/src/cad_skill_core/civil/pavement.py#L284) | 桥梁方案计算、杆系校核和路面断面各有入口。复杂非线性分析及项目设计审定待专业复核。 |
| [cad-hvac-heating](../../companion-skills/cad-hvac-heating/SKILL.md#L17) | [reconstruct_tianzheng_entities_in_doc](../../runtime/cad-2d-skill/src/cad_skill_core/hvac/tianzheng_proxy.py#L3125)、[validate_heating_network_model](../../runtime/cad-2d-skill/src/cad_skill_core/hvac/models.py#L1231)、[平面出图](../../runtime/cad-2d-skill/src/cad_skill_core/hvac/drafter.py#L665)、[成套检查](../../runtime/cad-2d-skill/src/cad_skill_core/hvac/auditor.py#L1730) | 已识别的天正对象和供暖管网可继续处理。未知代理对象及未核验支路需单列。 |
| [cad-electrical-sld](../../companion-skills/cad-electrical-sld/SKILL.md#L12) | [generate_electrical_sld_bundle](../../runtime/cad-2d-skill/src/cad_skill_core/electrical/sld.py#L7473)、[audit_electrical_sld](../../runtime/cad-2d-skill/src/cad_skill_core/electrical/sld.py#L6836)、[短路及开关校核](../../runtime/cad-2d-skill/src/cad_skill_core/electrical/short_circuit_and_secondary.py#L130) | 面向给定母线拓扑、间隔表和分析参数。不能将绘图连通性通过解释为全部保护配合通过。 |
| [cad-environmental-water](../../companion-skills/cad-environmental-water/SKILL.md#L10) | [run_wwtp_workflow](../../runtime/cad-2d-skill/src/cad_skill_core/environmental/workflows.py#L33) 分发七种模式，含[管综避让](../../runtime/cad-2d-skill/src/cad_skill_core/environmental/wwtp_yard_and_storm.py#L2060)和[暴雨调蓄](../../runtime/cad-2d-skill/src/cad_skill_core/environmental/wwtp_yard_and_storm.py#L3701) | 区分稳态、碰撞、优化可行性、调蓄边界和出图结果。需保留原始设计条件。 |

## 2. 十二项能力的完成程度

“已有流程”表示已找到能处理给定范围输入并产生结果的代码路径。“局部实现”表示有可复用部件，通用任务还缺关键步骤。两者都不代表所有专业或现场通过验收。

| 能力 | 判定 | 可以直接复用的内容和还缺的环节 |
| --- | --- | --- |
| 1 工程项目书理解 | 局部实现 | [extract_sources](../../runtime/cad-2d-skill/src/cad_skill_core/documents/extract.py#L532) 提取文本、表格、DOCX 和 PDF，保留来源和定位。[OMML 处理](../../runtime/cad-2d-skill/src/cad_skill_core/documents/extract.py#L173)能把部分公式序列化。跨章节条件、图表关联及责任边界仍需确认。 |
| 2 绘图参考手册理解 | 局部实现 | 可读取手册片段和已整理的 [DrawingStandard](../../runtime/cad-2d-skill/src/cad_skill_core/standards/profile.py#L71)。未找到从完整手册自动建立条文版本、适用条件、例外和可执行规则的通用路径。 |
| 3 样图结构分析 | 已有流程 | [inspect_drawing_structure](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/drawing_structure.py#L34) 列出块定义、所在容器、实例变换、外参和纸空间视口。直接引用边数与实际展开后出现的构件数量需分开统计。 |
| 4 工程参数提取 | 已有流程 | [分段匹配](../../runtime/cad-2d-skill/src/cad_skill_core/documents/spec_compiler.py#L333)与[口语归一化](../../runtime/cad-2d-skill/src/cad_skill_core/documents/semantic_parser.py#L240)支持限定零件族。[Dimension](../../runtime/cad-2d-skill/src/cad_skill_core/schema/models.py#L75) 保留输入、推导与假设来源。跨专业术语歧义及手册约束待补。 |
| 5 智能绘图规划 | 局部实现 | [plan_layout](../../runtime/cad-2d-skill/src/cad_skill_core/layout/plan.py#L30) 安排图幅和视图，[solve_global_annotation_layout](../../runtime/cad-2d-skill/src/cad_skill_core/layout/constraint_solver.py#L340) 搜索标注位置。通用的多专业依赖、失败回退和任务重排尚需调度。 |
| 6 二维自动生成 | 已有流程 | 参数族含法兰、阶梯轴、直齿轮、轴承盖、槽支架、肋板支架。[compile_contour](../../runtime/cad-2d-skill/src/cad_skill_core/geometry/contours.py#L31) 保留真圆弧并查闭合、自交，[apply_annotations](../../runtime/cad-2d-skill/src/cad_skill_core/layout/annotations.py#L43) 落标注。密集图须复核最终页面。 |
| 7 三维参数化建模 | 已有流程 | [Model3DSpec](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/models.py#L859)、[build_solid_mesh](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/mesh_kernel.py#L78) 和[装配变更传播](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/assembly_mates.py#L3871)支持限定实体与装配关系。不同 STEP 路径详见第 3 节。 |
| 8 工程计算与几何分析 | 分专业已有流程 | [配合求解](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/tolerance_and_dfm.py#L527)、[一维公差链](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/tolerance_and_dfm.py#L1399)、[可制造性检查](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/tolerance_and_dfm.py#L2775)及专业计算可复用。任意存量图按块层级、单位和孔洞去重的工程量汇总仍缺统一入口。 |
| 9 图纸自动审查 | 已有流程 | [旧图审计](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/legacy_audit.py#L983)、[尺寸和几何关联](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/unified_acceptance.py#L299)、[视觉检查](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/visual_gate.py#L1443)及专业审查并存。规则适用范围和未检查项需合并呈现。 |
| 10 修改与版本管理 | 已有流程 | [按计划编辑](../../runtime/cad-2d-skill/src/cad_skill_core/revision/workflow.py#L198)、[检查点](../../runtime/cad-2d-skill/src/cad_skill_core/revision/checkpoints.py#L151)、[PDF 到 DXF 配准](../../runtime/cad-2d-skill/src/cad_skill_core/revision/redline_pdf.py#L951)。跨版本 DXF 的几何自动配准和换号匹配仍缺口，见第 4 节。 |
| 11 自动质量检测 | 局部实现 | [新图检查](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/checks.py#L55)和统一验收有结果及证据。重复实体、开放轮廓等何时阻止交付需按任务用途定义。 |
| 12 工程文件交付 | 有条件可用 | [正式交付核验](../../runtime/cad-2d-skill/src/cad_skill_core/cad_drivers/delivery_evidence.py#L2675)、[证据时效](../../runtime/cad-2d-skill/src/cad_skill_core/cad_drivers/delivery_evidence.py#L3610)以及[项目可编辑性](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/project_editability.py#L187)已有实现。需记录转换器、布局和实际执行的核验项。 |

## 3. 能否脱离桌面 CAD

| 条件 | 可执行的任务 | 需要另取的证据 |
| --- | --- | --- |
| Python 及项目基础依赖 | 文本和表格提取、规格编译、二维 DXF、预览、结构检查、修订、三维网格与分面 STEP。在已装相应字体时可输出矢量 PDF。 | [旧版 DOC](../../runtime/cad-2d-skill/src/cad_skill_core/documents/extract.py#L709) 依赖外部文档转换器。[扫描 PDF](../../runtime/cad-2d-skill/src/cad_skill_core/documents/extract.py#L845)要有栅格化能力和 OCR 回调。[可选语言模型补充](../../runtime/cad-2d-skill/src/cad_skill_core/documents/semantic_parser.py#L498)依赖显式配置，本次未启用。 |
| 本地转换器和字库 | [DWG 导入](../../runtime/cad-2d-skill/src/cad_skill_core/cad_drivers/native_ops.py#L1260)默认仅走 LibreDWG，[写出](../../runtime/cad-2d-skill/src/cad_skill_core/cad_drivers/native_ops.py#L1400)和回读分别需要可用的写、读工具。[开源交付](../../runtime/cad-2d-skill/src/cad_skill_core/cad_drivers/vector_pdf_delivery.py#L4228)结合 CTB、ReportLab 和 Matplotlib 复绘。 | 逐一检查 DWG 生成、独立副本回读、对象编辑记录和 PDF 页面。[转换复用](../../runtime/cad-2d-skill/src/cad_skill_core/cad_drivers/vector_pdf_delivery.py#L5218)及[两路渲染复用](../../runtime/cad-2d-skill/src/cad_skill_core/cad_drivers/vector_pdf_delivery.py#L5263)各有标志。缺少工具时保留未核验项。 |
| 附加几何库或读取器 | [read_step](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/step_brep.py#L11) 使用 OCP 导入全部根，支持[布尔运算](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/step_brep.py#L68)与[消隐投影](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/step_hlr.py#L146)。[原生 CATPart 转换](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/catia_input.py#L31)需要外部读取器。[装配转换](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/catia_assembly.py#L271)另有显式零件和定位检查。 | [resolve_catia_source](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/catia_input.py#L423) 区分配套 STEP、原生转换与独立参考。配套件保留 `native_geometry_read=false`，原生转换保留复核要求。 |
| 指定的桌面 CAD | [可选 AutoCAD 出图分支](../../runtime/cad-2d-skill/src/cad_skill_core/pipeline.py#L594)、[商业驱动交付](../../runtime/cad-2d-skill/src/cad_skill_core/cad_drivers/delivery_evidence.py#L2735)、[原生三维作业](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/pipeline3d.py#L124)以及活动会话操作须有相应安装与权限。 | 本次没有连接桌面 CAD。[CATIA COM](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/adapters.py#L57) 是预留协议，FreeCAD 分支可发现程序。均不能凭环境探测认定原生编辑通过。 |

**三维要核对几何来源。** [默认生成路径](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/pipeline3d.py#L61)先构网格，再用 [export_step](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/exporters.py#L354) 写 `FACETED_BREP` 和 `CLOSED_SHELL`。[verify_3d_artifacts](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/verify.py#L116) 从 STL 回读网格检查边、体积和包围盒。[_verify_step_on_disk](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/verify.py#L342) 查 STEP 文件头、引用、标记和面数。这些结果不能单独证明解析圆柱面的保真度。[probe_brep_backend](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/brep_kernel.py#L35) 可探测 build123d，但未发现默认导出路径据此切换。[依赖图变更闭包](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/assembly_mates.py#L171)和[导出装配配合复核](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/assembly_mates.py#L2045)是可以保留的工程逻辑。

**桌面驱动的实际选择需要记录。** [商业驱动选择分支](../../runtime/cad-2d-skill/src/cad_skill_core/cad_drivers/delivery_evidence.py#L2742)在找不到指定 AutoCAD 时会尝试自动选择其他可用安装。用户要求特定软件时应核对实际软件和版本，另列兼容性待验证项。开源路径在进入此分支前已经返回。以上仅核对了代码。

**交付状态要按入口解读。** [机械生成状态](../../runtime/cad-2d-skill/src/cad_skill_core/pipeline.py#L652)在核心通过、未运行 AutoCAD 时为 `partial`。[统一验收](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/unified_acceptance.py#L2838)按失败数和当前级别必需的待确认项汇总。轻量验收可在正式交付项待确认时通过。两个字段不能合并成单一的“出图成功”。

## 4. 一组图纸在不同检查入口的结果

本节和下一节使用独立目录新建的 R2010 DXF。除特别说明外单位为毫米。只读 MCP 仅允许 `cad_inventory_dxf`、`cad_vector_diff`，其余探针直接调用表中 Python 函数，逐件复核输入哈希。所有 `run_unified_acceptance` 探针均关闭交付驱动，不签署、不发布。此处只比较 DXF 文件，没有执行 DWG 转换或桌面验收。

### 4.1 修订范围和结构一致性

基线含 `PART` 层上一个半径 4 的圆和一条线。各变体分别只改变一项。轻量检查提供独立基线，不提供授权句柄或修订计划。严格检查直接对相同的两份 DXF 调用 [verify_dxf_structural_equivalence](../../runtime/cad-2d-skill/src/cad_skill_core/cad_drivers/roundtrip.py#L724)，设 `compare_edit_geometry=True`。

| 变体 | [cad_vector_diff](../../runtime/cad-2d-skill/src/cad_skill_core/rendering/vector_scene.py#L2844) | [light 修订范围](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/unified_acceptance.py#L2019) | 严格结构比对 |
| --- | --- | --- | --- |
| 原句柄圆心向右 1 mm | 修改 1，未变 1 | 发现 1 项，待确认 | 失败，几何和边界变化 |
| 几何不变，句柄 30、31 换为 36、37 | 新增 2，删除 2 | 发现 4 项，待确认 | 通过 |
| 仅改 `PART` 层颜色，ACI 从 1 到 3 | 变化 0 | 通过，报告完全一致 | 失败，`ROUNDTRIP_LAYER_STATE_CHANGED` |
| 仅在纸空间加线 | 变化 0 | 通过，报告完全一致 | 失败，含 `ROUNDTRIP_PAPERSPACE_ENTITIES_CHANGED` |

后两例轻量总状态也为 `passed`。切到 `delivery` 且无旧证据、关闭驱动时，总状态都为 `pending_confirmation`。把同一路径同时当作基线和成品也只得到待确认。默认宽松结构检查对改色给出 `ROUNDTRIP_LAYER_STYLE_DRIFT` 警告且整体通过。

原因可以追到 [snapshot_modelspace](../../runtime/cad-2d-skill/src/cad_skill_core/revision/common.py#L230) 和 [句柄集合比较](../../runtime/cad-2d-skill/src/cad_skill_core/rendering/vector_scene.py#L2868)。前者保留模型空间标签和递归块几何，后者补充引用块定义签名。独立的[图层状态](../../runtime/cad-2d-skill/src/cad_skill_core/cad_drivers/roundtrip.py#L836)与[纸空间设置和实体数量](../../runtime/cad-2d-skill/src/cad_skill_core/cad_drivers/roundtrip.py#L970)已有可用逻辑。正式转换时的[严格比较](../../runtime/cad-2d-skill/src/cad_skill_core/cad_drivers/vector_pdf_delivery.py#L4982)针对交付源和回读件，无法替代从原始基线到修订件的授权核对。

建议给修订范围报告增加模型、图层表、布局和块定义的分项状态，先复用严格比较中的摘要。授权修改应先按对象和属性剔除，防止把预期改动一并判失败。换号时另列几何对应关系、未匹配和歧义，继续保留原句柄审计。PDF 红线配准的输入和目标不同，不宜直接套用。

### 4.2 质量检查中的阻止条件

| 独立样图 | 检测结果 | 轻量总状态 |
| --- | --- | --- |
| 100 mm 直线，关联线性尺寸显示 `<>` | 未检出尺寸错误 | `passed` |
| 同样直线，显示文字改为 85 | 含 `TAMPERED_DIMENSION_TEXT`，一个尺寸触发两条发现 | `failed` |
| 两条完全重合的 100 mm 直线 | `DUPLICATE_OVERLAPPING_ENTITY` 1 条 | `passed` |
| 四条线围成 100 × 60 矩形，末端留 0.5 mm 缝 | `OPEN_CONTOUR_GAP` 1 条 | `passed` |

[审计摘要](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/unified_acceptance.py#L1483)挑出改写和炸开尺寸问题，[真值检查](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/unified_acceptance.py#L1745)合并关联错误和后置断言。[间隙提示](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/unified_acceptance.py#L1804)特意保留电气符号可能需要的断点。建议按切割轮廓、电气符号、一般制图分别定义阻止条件，并同时报告受影响的唯一对象数和规则命中数。[visual_gate](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/unified_acceptance.py#L1550) 默认关闭，未执行时不应声称排版检查已通过。

### 4.3 区域查询、深层块和曲线显示

[清单序列化](../../runtime/cad-2d-skill/src/cad_skill_core/revision/workflow.py#L65)只摘取部分实体字段，[_inventory_entity_bounds](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1752) 按可用点、半径和顶点求框。下列 6 次查询的窗口均为以给定坐标为中心的 1 × 1 正方形，判据为真实几何的轴对齐包围盒相交。

| 几何及检查点 | 实测 |
| --- | --- |
| 圆心 (0, 0)、半径 10、0° 到 90° 圆弧，查 (0, 10) 和 (−10, 0) | 两处都命中。第二处在真实弧框外，误报 1 次。 |
| 从 (20, 0) 到 (40, 0) 的 `LWPOLYLINE`，首点 bulge 为 1，查 (30, −10) | 漏报。仅用顶点范围时看不到弧顶。 |
| 插入点 (60, 0)，块内线落于 x 为 65 到 75，查 (70, 0) | 漏报。插入点无法代表实例范围。 |
| x 为 100 到 120 的水平线，查 (110, 0) | 命中。 |
| 样条通过 (140, 0)、(145, 3)、(150, 0)，查中间拟合点 | 漏报。清单没有样条几何范围。 |

这 6 个定向探针有 2 个符合预期、3 个漏报、1 个误报，不能外推到图纸总体。[排版弧段极值](../../runtime/cad-2d-skill/src/cad_skill_core/layout/plan.py#L448)与[轮廓 bulge 边界](../../runtime/cad-2d-skill/src/cad_skill_core/layout/plan.py#L471)已有精确计算。建议先统一坐标系和包围盒，再建索引，避免索引沿用漏项。框查询仅适合召回候选，修改前仍须定位授权句柄。

另建 1、4、5、6 层 `INSERT` 链，最内层仅一条线，分别比较长度 10 和 12。四组清单都列全直接引用，差异都报根对象修改 1。第 1、4 层能生成对应线段，第 5、6 层的场景图元数与改前、改后叠图图元数均为 0，`preview_truncated` 仍为 `false`。[场景展开](../../runtime/cad-2d-skill/src/cad_skill_core/rendering/vector_scene.py#L391)在深度大于 4 时返回，[几何关联](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/unified_acceptance.py#L234)和[修订快照](../../runtime/cad-2d-skill/src/cad_skill_core/revision/common.py#L207)各有其他深度限制。应保留资源上限，同时报告遗漏的对象和原因。

[交互场景](../../runtime/cad-2d-skill/src/cad_skill_core/rendering/vector_scene.py#L784)把样条按 `flattening(0.5)` 展平，椭圆取 36 个参数点，坐标保留三位小数。该输出适合预览。面积、长度和审图应依据原曲线及明确的图纸单位、弦误差和孔洞关系计算。

## 5. 字体和样图学习

[字体解析](../../runtime/cad-2d-skill/src/cad_skill_core/fonts/resolve.py#L47)找不到可用字符时抛出 `MissingGlyphError`。SHX 候选允许先选用，再将 `requires_render_verification` 设为真。[转义解码](../../runtime/cad-2d-skill/src/cad_skill_core/rendering/vector_scene.py#L308)、[SHX 与大字体配对](../../runtime/cad-2d-skill/src/cad_skill_core/fonts/style_map.py#L161)、[回读新增问号和替换字符检查](../../runtime/cad-2d-skill/src/cad_skill_core/cad_drivers/roundtrip.py#L777)分别处理不同问题。仅检查问号数量无法识别所有可显示但含义已变的汉字。建议保留原始码点、样式和实体句柄，另存 PDF 的实际字符和可见字形检查结果。定向单测覆盖模拟字库及临时测试字体，未验证商业 CAD 的字体替换。

模板学习有三条独立路径。

- [单图学习](../../runtime/cad-2d-skill/src/cad_skill_core/standards/sample_learner.py#L61)按别名匹配图层，提取颜色、线宽、部分线型、字宽、字高和优先选取的尺寸样式。[线型白名单](../../runtime/cad-2d-skill/src/cad_skill_core/standards/sample_learner.py#L104)只保留 `CONTINUOUS`、`CENTER` 和 `HIDDEN`。未命中时继承基础配置，普通文字字体也沿用基础配置。
- [图册学习](../../runtime/cad-2d-skill/src/cad_skill_core/standards/template_learner.py#L648)对一组 DXF 的样式和图幅等投票。[DOCX 模板](../../runtime/cad-2d-skill/src/cad_skill_core/standards/template_learner.py#L368)学习论文版式。两者解决表达习惯，设计条件仍需从项目资料取得。
- [反馈范围](../../runtime/cad-2d-skill/src/cad_skill_core/standards/preference_memory.py#L456)区分单图、项目和候选。[从样图记录偏好](../../runtime/cad-2d-skill/src/cad_skill_core/standards/preference_memory.py#L1060)默认阈值为 2，[去重与冲突处理](../../runtime/cad-2d-skill/src/cad_skill_core/standards/preference_memory.py#L259)依据来源哈希等字段。[应用偏好](../../runtime/cad-2d-skill/src/cad_skill_core/standards/preference_memory.py#L1225)保留本次覆盖。两次不同保存可能来自同一图纸，建议引入来源图号与版本关系。

**实测同一个 A2 图框。** 在模型空间用两条闭合多段线表示 594 × 420 mm 图框及右下角 190 × 66 mm 标题栏。分别更换层名及单位，其余几何按实长保持一致。

| 图层和单位 | 学到的图幅 | 学到的标题栏 | 判断 |
| --- | --- | --- | --- |
| `FRAME`，毫米 | A2 | 190 × 66 mm | 符合预期 |
| `图框`，毫米 | A2 | 180 × 56 mm | 图层映射命中，标题栏回落到默认值 |
| `FRAME`，米 | 无，记录范围为 0.59 × 0.42 mm | 180 × 56 mm | 原始坐标被当作毫米 |

[图层别名](../../runtime/cad-2d-skill/src/cad_skill_core/standards/sample_learner.py#L28)包含中文，[标题栏检测](../../runtime/cad-2d-skill/src/cad_skill_core/standards/sample_learner.py#L237)仅接受四个英文层名并检查闭合多段线。[纸型推断](../../runtime/cad-2d-skill/src/cad_skill_core/standards/sample_learner.py#L167)直接读取模型范围。建议统一单位和别名解析，并给每个值标记实测、继承或未识别。现有[中文样图测试](../../runtime/cad-2d-skill/tests/unit/standards/test_sample_learner.py#L17)核对了图幅、图层和几个样式参数，没有断言返回的标题栏尺寸。

## 6. 性能、重复实现和接口风险

### 6.1 查询成本

Windows、Python 3.12.4、ezdxf 1.4.4。在同一进程调用 `call_mcp_tool`，关闭附带界面内容。每张图仅含直线 (i, 0) 至 (i, 1)，i 从 0 开始。首条传 `limit=1`，单框另传 `region_box=[-0.25,0.1,0.25,0.9]`，全清单不传筛选和分页。三种方式轮换顺序，各预热一次后取三次墙钟中位数。含输入预检和 MCP 文本结果构造，不含进程启动及网络传输。

| LINE 数量 | DXF 字节 | 首条 ms | 单框一条 ms | 全清单 ms | 峰值工作集 MiB，首条 / 单框 / 全量 |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 500 | 84,887 | 51.44 | 54.45 | 59.57 | 164.07 / 164.27 / 165.12 |
| 5,000 | 696,843 | 397.16 | 396.03 | 475.49 | 171.40 / 172.55 / 183.05 |
| 15,000 | 2,076,841 | 1,322.98 | 1,339.45 | 1,550.95 | 189.74 / 189.48 / 215.49 |

三档文件均读取成功，清单总数与输入一致。峰值另开进程每格测一次，取 Windows `PeakWorkingSetSize`，含解释器和模块导入，调用前峰值约 164 MiB。并行负载和系统缓存可能影响时延。样本最大约 2 MiB，未验证超大图吞吐，也不能从本组计算其他语言的加速比。

在 15,000 条线下，首条仍耗全量时间的约 85%。[_source](../../runtime/cad-2d-skill/src/cad_skill_core/revision/workflow.py#L47) 先计算哈希、读私有对象并审计，[_handle_inventory_dxf](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1788) 生成清单后才筛选并分页。[MCP 文件入口](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/sandbox.py#L469)有 32 MiB 限制和[默认 100,000 实体上限](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/sandbox.py#L95)，不能将其推广成所有 CLI 和 Python 接口的上限。

[DXF 入口预检](../../runtime/cad-2d-skill/src/cad_skill_core/dxf_safety.py#L454)对文本和二进制标签、[块引用与虚拟展开规模](../../runtime/cad-2d-skill/src/cad_skill_core/dxf_safety.py#L92)应用限制。这一步只控制读入风险，实体仍交由 ezdxf 建立对象。已有优化值得保留。[只读解析缓存](../../runtime/cad-2d-skill/src/cad_skill_core/dxf_safety.py#L632)校验文件内容，[场景缓存](../../runtime/cad-2d-skill/src/cad_skill_core/rendering/vector_scene.py#L35)和[增量补丁](../../runtime/cad-2d-skill/src/cad_skill_core/rendering/vector_scene.py#L2969)减少重复传输，[管网网格](../../runtime/cad-2d-skill/src/cad_skill_core/process/netlist.py#L216)、[视觉空间哈希](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/visual_gate.py#L92)及 [Studio 网格](../../runtime/cad-2d-skill/src/cad_skill_core/web_assets/assets/studio/spatial_index.js#L69)各有专门用途。建议先按内容哈希、布局、单位、外参版本缓存只读对象范围，分页只构造命中对象，保留私有副本执行会修改对象的审计。

另外三处值得单独计时。

1. [轮廓自交](../../runtime/cad-2d-skill/src/cad_skill_core/geometry/contours.py#L89)枚举所有边对。半径 100 的规则凸多边形，100、200、400、800 边的 `compile_contour` 中位时间分别为 6.53、24.05、95.68、754.83 ms，均保留全部顶点。每档预热一次，计时三次。800 边需检查 319,600 对，末档另受机器负载影响。可先筛除包围盒不相交的边，保留圆弧相切和端点判定。
2. [尺寸投影匹配](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/unified_acceptance.py#L462)、[圆孔匹配](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/unified_acceptance.py#L633)和[线段匹配](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/unified_acceptance.py#L738)可能为多个尺寸反复遍历候选。耗时占比待在密集标注样本测量。
3. [样图习惯提取](../../runtime/cad-2d-skill/src/cad_skill_core/standards/sample_learner.py#L219)又调用 [readfile](../../runtime/cad-2d-skill/src/cad_skill_core/standards/preference_memory.py#L925)。写入偏好时还可能再提取一次。建议先验证一次读取后的结果一致性，再共享只读对象。

### 6.2 哪些实现可以共用

扫描 220 份源码，对函数起止行差至少 10 的函数去掉文档字符串，比较保留标识符的函数体语法树。跨文件完全相同的函数体有 5 组。此法不含改名、近似逻辑或等价代数表达式。

| 重复点 | 证据及建议 |
| --- | --- |
| 线段和矩形相交 | [电气](../../runtime/cad-2d-skill/src/cad_skill_core/electrical/sld.py#L1088)与[视觉检查](../../runtime/cad-2d-skill/src/cad_skill_core/inspection/visual_gate.py#L573)的 `_segment_intersects_open_rect` 函数体相同。实测沿 0 到 10 正方形下边界行进均返回真，外部平行线均为假。抽取前应锁定触边含义。 |
| PDF 仿射矩阵乘法 | [_ctm_mul](../../runtime/cad-2d-skill/src/cad_skill_core/cad_drivers/vector_pdf_delivery.py#L1052) 与 [_mat_mul](../../runtime/cad-2d-skill/src/cad_skill_core/revision/redline_pdf.py#L142) 相同。可共享乘法，分别保留页面旋转和单位换算。 |
| 任务和文件辅助函数 | [网页查图](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/http_app.py#L1074)与[注册表查图](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1121)，[网页下载链接](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/http_app.py#L1000)与[队列下载链接](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/task_queue.py#L27)，[高程图文件名](../../runtime/cad-2d-skill/src/cad_skill_core/environmental/wwtp_drawings.py#L29)与[管综文件名](../../runtime/cad-2d-skill/src/cad_skill_core/environmental/wwtp_yard_and_storm.py#L176)各成一组。 |
| 相似但语义不同 | [零件](../../runtime/cad-2d-skill/src/cad_skill_core/geometry/feature_graph.py#L459)、[消隐](../../runtime/cad-2d-skill/src/cad_skill_core/modeling3d/hlr_projector.py#L1060)、[天正](../../runtime/cad-2d-skill/src/cad_skill_core/hvac/tianzheng_graph.py#L2678)都用射线法判断点在多边形内外。对 0 到 100 的正方形，(103, 50) 前两者为假，天正含 5 mm 边界容差为真。统一时必须显式传入容差和边界规则。 |

### 6.3 42 个 MCP 工具的职责

运行 `list_mcp_tools()` 得 42 项。[工具发现](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L5914)已有按域、权限和精简列表筛选，[接口一致性检查](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/schema_parity.py#L575)可用于防止参数漂移。保留现有名称，以路由提示和共享内部实现减少误用，详见 [MCP 优化](mcp-optimization.md)。

- [cad_generate_feature_graph](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L3007) 最终转给 [cad_generate_mechanical_2d](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1518)。后者自身也能编译项目说明。缺参时优先 `cad_compile_spec`，已确认规格可直接生成，避免重复编译。
- [cad_revise_dxf](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1849) 接受修订计划，[cad_revise_by_nl](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2527) 处理意图与选区，[cad_apply_revision_ir](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2725) 处理结构化操作及回滚。三者可统一单位、基线和回执，保留输入差异与写入权限。
- [cad_preview_and_diff](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1931) 生成局部审查文件，[cad_vector_diff](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2944) 返回句柄与矢量叠图，[cad_verify_roundtrip](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2264) 比较两份 DXF 的结构，未显式启用严格几何参数。路由需按用户要验证的对象选择。
- [cad_score_drawing](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2455) 可附加统一验收，[cad_run_acceptance](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L3461) 独立发布验收证据。[_delivery_override](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2390) 对显式选择 `opensource` 和省略该参数有区别。应显示将执行的级别及副作用，避免把评分当成交付结论。

### 6.4 文件保护要区分调用入口

[修订计划](../../runtime/cad-2d-skill/src/cad_skill_core/revision/workflow.py#L91)检查基线哈希和单位，[发布前](../../runtime/cad-2d-skill/src/cad_skill_core/revision/workflow.py#L296)复查未授权对象和来源。[MCP 结构化编辑](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2822)为输出分配任务目录，非试算时[默认建检查点](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L574)，[回滚](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2751)写入新版本。[保护对象](../../runtime/cad-2d-skill/src/cad_skill_core/revision/ir_engine.py#L840)和[回读后置断言](../../runtime/cad-2d-skill/src/cad_skill_core/revision/ir_engine.py#L1532)应保留。

直接调用 [execute_revision_ir](../../runtime/cad-2d-skill/src/cad_skill_core/revision/ir_engine.py#L787) 时预期哈希可选，[输出路径分支](../../runtime/cad-2d-skill/src/cad_skill_core/revision/ir_engine.py#L1513)可接收具体 DXF 并使用替换发布。[CLI 回滚](../../runtime/cad-2d-skill/src/cad_skill_core/cli.py#L1670)将可选目标交给 [rollback_dxf_checkpoint](../../runtime/cad-2d-skill/src/cad_skill_core/revision/checkpoints.py#L290)，省略目标时回到记录的来源路径。记录此前哈希与阻止覆盖新版本是两种不同操作。本次只核对源码，未进行覆盖试验。建议补充来源与目标同路径、目标已更新、并发替换时的拒绝测试，保证已有副本和基线不受影响。

## 7. 测试证据、空白及下一步

[持续集成](../../.github/workflows/smoke-test.yml#L10)在 Windows 和 Ubuntu 配置 Python 3.12，准备测试字库，执行 [smoke_test.py](../../tests/smoke_test.py#L38) 和排除 `autocad` 标记的 pytest。[CAD1K](../../runtime/cad-2d-skill/src/cad_skill_core/benchmark/cad1k_harness.py#L227) 和[回归案例晋级](../../runtime/cad-2d-skill/src/cad_skill_core/benchmark/regression_flywheel.py#L409)另有入口。当前测试树下 144 份单元测试文件含 1,197 个测试函数定义，137 份集成测试文件含 849 个定义。统计口径为 `test_*.py` 中名为 `test_*` 的函数，未展开参数化用例，也没有测量行覆盖率。

**本次隔离复跑 94 项通过，1 项取消选择。** 只选下列六组，禁用自动加载插件和可选联网补充，临时文件放在独立输出目录。未执行完整流水线测试 `synthesizes_complete_flange`，未运行全套 CI。

| 选取文件或函数 | 通过项 | 证明范围 |
| --- | ---: | --- |
| [test_contours.py](../../runtime/cad-2d-skill/tests/unit/geometry/test_contours.py#L36) | 62 | 圆弧与多段线写回、自交、相切、极限容差和排版范围 |
| [test_resolve.py](../../runtime/cad-2d-skill/tests/unit/fonts/test_resolve.py#L103) | 11 | 字库选择、混合文字、缺字与 SHX 待渲染标记 |
| [test_spec_compiler.py](../../runtime/cad-2d-skill/tests/unit/documents/test_spec_compiler.py#L19)，排除上项完整流水线 | 8 | 表格与合并单元格、规格冲突、参数缺失、约束和 BOM |
| [test_common.py](../../runtime/cad-2d-skill/tests/unit/revision/test_common.py#L37) | 6 | 句柄与稳定标识、文字和填充快照、回读及容差 |
| [test_sample_learner.py](../../runtime/cad-2d-skill/tests/unit/standards/test_sample_learner.py#L17) | 6 | 图幅、样式、配置保存和 CLI |
| [引用块内部变化](../../runtime/cad-2d-skill/tests/integration/test_v2_2_1_review_fixes.py#L214) | 1 | 修改块定义中的圆后，根实例被标记为修改 |

[内置路由评估](../../runtime/cad-2d-skill/src/cad_skill_core/benchmark/skill_routing_eval.py#L265)另运行 20 个预设场景，首选指引和预期域工具集合均命中 20 个。它用关键词打分及注册表检查，未实际执行 20 个工程任务。[字符数估计](../../runtime/cad-2d-skill/src/cad_skill_core/benchmark/skill_routing_eval.py#L326)给每个工具增加固定开销，不能当作实际模型 Token 数据。

本次未发现以下组合得到充分回归保护，建议先把复现输入固定下来。

1. 将[已有清单分页测试](../../runtime/cad-2d-skill/tests/unit/mcp/test_mcp_audit_hardening.py#L626)扩展到弧顶、样条、块实例与旋转缩放。对 4 层和 5 层同时断言几何数、预览遗漏提示和差异叠图。
2. 用同一基线核对授权编辑、图层表、纸空间、重编号和重复几何。确保轻量范围检查不会超出已核验的对象范围作结论。
3. 增加中文别名、米制图框、块属性标题栏和同一图纸多次保存的学习对照。断言学到的数值及其来源。
4. 独立记录解析 STEP 的几何误差、真实 DWG 转换矩阵、SHX 实际出图及桌面可编辑性。大文件还需多布局、外参、异常中止、冷启动与热缓存数据。这些项目在本次定向检查中均待验证。

本地证据位于 `output/maiyulao-study-261216/own/`。源码统计为 `source-audit.json`，路由为 `routing.json`，定向测试为 `qa.xml`。查询及差异、内存、范围对照、深层块、模板与质量分别见 `probes.json`、`peaks.json`、`scope-controls.json`、`nested.json`、`template-quality.json`。同名探针脚本和合成样图只作本地核对，复跑使用新的独立目录。表中列出了关键输入、对照和失败结果，无需依赖本地文件才能判断结论。

**建议先统一对象范围、单位和验收证据**，再按基准优化空间查询和精确判定。保留现有专业计算、参数溯源、修订与交付路径。只有在这些分项都能说明输入版本、所查对象、失败原因和未验证边界后，跨专业规划才有可靠的执行反馈。
