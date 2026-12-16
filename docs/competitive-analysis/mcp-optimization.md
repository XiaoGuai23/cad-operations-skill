# MCP 工具分层、发现与调用可靠性

**建议保留 42 个公开名称，在调用前按任务筛选工具。** 首先修复目录字符预算失败、中文检索和完整名称检索。随后试行只读审图、机械出图、结构化修订三种工作流。五层用于组织职责，专业域和白名单继续限定权限，本轮仅做评估，保留现有接口。

本方基线为 `a01c52f16af5e9d2a7acf92013289b1ad4f47292`，从仓库加载的服务器版本为 `2.16.0`。对方采用 Maiyulao CAD [v11.3.1 对应提交](https://github.com/daugf2527/maiyulao-cad/tree/0c55ded89f69f20978193671eb2115bf30c89e97)，实际握手返回 `11.3.1-pure-rust-acadrust-0.6.9`。本节比较工具目录、输入约束和结果传输。图形计算耗时、模型选工具的命中率及计费 token 均需另测。

## 1. 两边的客户端实际看见什么

双方均以 `2025-06-18` 握手后执行 `tools/list`。表内字节按 `result.tools` 数组统一排序对象键、去 JSON 分隔空格、保留 Unicode 后编码为 UTF-8，保留工具顺序和全部元数据。字段按每项 `inputSchema.properties` 的顶层键累加，同名字段逐工具计数。末列用现成离线词表对同一文本分词，仅供相对比较，具体口径见末节。

| 项目与启动选项 | 工具 | 字段 | required 项 | UTF-8 字节 | 离线参考 token |
|---|---:|---:|---:|---:|---:|
| CAD Operations 默认 full | 42 | 330 | 14 | 54,151 | 13,574 |
| CAD Operations compact | 6 | 65 | 1 | 10,104 | 2,434 |
| CAD Operations 只读 | 13 | 97 | 2 | 15,941 | 3,913 |
| CAD Operations 只读且 compact | 3 | 29 | 0 | 4,402 | 1,082 |
| Maiyulao 默认与 core，两次清单相同 | 7 | 146 | 9 | 26,209 | 6,436 |
| Maiyulao aec | 10 | 166 | 12 | 29,515 | 7,248 |
| Maiyulao mcad | 8 | 151 | 10 | 27,129 | 6,666 |
| Maiyulao full | 17 | 245 | 25 | 39,561 | 9,668 |
| Maiyulao extended | 21 | 270 | 29 | 43,787 | 10,710 |

本方 compact 的初始目录比 full 小 **81.34%**。两家默认清单覆盖不同任务。Maiyulao 默认工具虽少，单个 `cad_render` 就暴露 32 个字段，涵盖文件、裁切、字体、瓦片、坐标及输出选项。把所有任务合到一个带大量可选项的工具中，仍会增加参数选择难度。

### Maiyulao 的七个入口

| 工具 | 字段数及部分参数约束 | 本方可复用与缺口 |
|---|---|---|
| `cad_inspect` | 16，必填 `file`，支持 `fields`、`max_texts`、`budget_tokens` | `cad_inventory_dxf` 含结构与句柄，仍需更轻量的概览及按需取回 |
| `cad_query` | 25，必填 `file`，支持 `bbox`、`text`、`instances`、`snapshot_version` | 已有按层、类型、框过滤，缺跨页版本校验和等价的文本、实例检索 |
| `cad_measure` | 26，必填 `file`，按轮廓、实例、单位及比例分支 | 专业计算器按学科划分，通用长度、面积及实例汇总仍有缺口 |
| `cad_render` | 32，必填 `file`、`out` | 已有局部预览和前后图，未证明支持同等瓦片及坐标输出 |
| `cad_audit` | 18，必填 `file`，含专业规则、异常数量上限 | 旧图、暖通、评分与交付分开，宜共享问题证据 |
| `cad_diff` | 14，必填 `file_a`、`file_b`，含 `tol`、`auto_align` | 句柄差异和预览可作基础，跨文件配准另需验证 |
| `cad_annotate` | 15，顶层只强制 `out`，三个执行分支有各自约束 | 可借鉴分支校验，保留计划、IR、红线和回滚各自的约束 |

**值得借鉴的设计**

- [CommandSpec::to_mcp_tool_json](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/crates/cad-plugin-api/src/command_spec.rs#L340) 跳过 CLI 专属参数，[generate_mcp_tools_list](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/crates/cad-plugin-api/src/command_spec.rs#L1696) 以七项为基础追加领域或兼容工具并去重。[verify_cli_mcp_flag_parity](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/crates/cad-plugin-api/src/command_spec.rs#L1910) 与[配置测试](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/crates/cad-plugin-api/tests/plugin_api_suite.rs#L980)校验目录。部分路径如 [execute_diff、execute_annotate](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/command_dispatch.rs#L223) 共享执行函数。对方 Rust 测试本次仅查阅源码。
- 查询[前后校验快照](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio.rs#L1301)，测量[拒绝互斥模式](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio.rs#L1695)，批注[显式约束 create 与 edit 所用键](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio.rs#L2636)。概览[按字节估算预算](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/inspect_engine.rs#L2962)，非零预算取 `max(1024, 4 × budget_tokens)` 字节，并[列出裁减项及取回提示](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/inspect_engine.rs#L3376)。这里的系数只是一种启发式估算。
- [请求队列](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio/runtime.rs#L12)限制 64 个作业和 128 个回复，可[按请求取消](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio/runtime.rs#L279)。[输出预算](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio/output.rs#L16)约束并发序列化占用。[工具结果](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio/output.rs#L104)含文本、可选图片和 `isError`，错误 JSON 携带 `error_code`。本方宜保留已有 `structuredContent`，补充结果大小控制与机器可读错误分类。

**发现范围与权限**　[CLI 帮助](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/bin/cadpeek_rs.rs#L1202)仍出现“15 legacy”，实测 full 为七个基础工具加十个兼容工具，extended 再加四个专业工具。对照 [is_known_mcp_tool](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio.rs#L562) 和 [dispatch_tool](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio.rs#L718)，可见 22 个分派名称，多出的 `cad_match_symbol` 也由 `cad_query` 的相似匹配路径使用。`profile` 用于发现，[调用路径](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio.rs#L500)没有按该列表再做权限检查。此处是静态核对。21 个已发布 schema 均未在顶层显式关闭额外键，[参数检查](https://github.com/daugf2527/maiyulao-cad/blob/0c55ded89f69f20978193671eb2115bf30c89e97/rust/cadpeek_rs/src/mcp_stdio.rs#L663)侧重已知字段和分支条件。本方应继续执行独立的域、白名单、只读和路径约束。

## 2. 本方 42 个工具的唯一主归属

实测 `tools/list` 返回 42 个不同的名称，顺序与 [TOOLS](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L5169) 相同。按主要产物分层，跨层功能以模式说明。环境探测、标准和偏好归入输入准备，专业计算归入几何处理。权限仍由服务端策略和具体动作决定。

下表的字段数来自实际返回的 schema。必填栏只列顶层 `required`，横线表示还需检查运行时条件。只读栏表示进入 [READ_ONLY_SAFE_TOOLS](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L5532) 后有资格继续校验。末两列链接到同一 `registry.py` 里的参数类和处理函数首行。

### 第一层　文件读取与输入准备（8）

| 工具 | 字段 | 必填键 | 主要职责及选择条件 | 只读 | 参数行 | 处理行 |
|---|---:|---|---|:---:|---:|---:|
| `cad_doctor` | 2 | — | 依赖、字体及三维能力探测，`skip_native` 默认开 | 是 | [116](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L116) | [1336](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1336) |
| `cad_list_drivers` | 4 | — | 驱动与会话探测，按 `include_live_session` 选择 | 是 | [361](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L361) | [2228](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2228) |
| `cad_inventory_dxf` | 9 | — | 图层、类型、空间框过滤，返回句柄与哈希 | 是 | [220](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L220) | [1788](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1788) |
| `cad_app_load_scene` | 4 | — | 按 `layout_name` 加载画布，标记为仅供 App | 是 | [397](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L397) | [2313](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2313) |
| `cad_get_drawing_process` | 5 | — | 过程和检查记录，可按 `include_handles` 附句柄 | 是 | [410](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L410) | [1171](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1171) |
| `cad_learn_standard` | 5 | — | 从样图、目录或文档提取标准，可能保存偏好 | 否 | [156](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L156) | [1430](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1430) |
| `cad_manage_preferences` | 6 | — | 按 `action` 管理偏好，只读限 `list` | 是 | [591](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L591) | [2952](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2952) |
| `cad_manage_enterprise_pack` | 12 | — | 按 `action` 建包、检查或应用企业标准包 | 否 | [910](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L910) | [4082](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L4082) |

### 第二层　几何处理、渲染和专业计算（7）

| 工具 | 字段 | 必填键 | 主要职责及选择条件 | 只读 | 参数行 | 处理行 |
|---|---:|---|---|:---:|---:|---:|
| `cad_open_viewer` | 2 | — | 返回交互查看器 URI 和任务线索 | 是 | [386](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L386) | [2298](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2298) |
| `cad_preview_and_diff` | 6 | `dxf_path` | 单图裁切或传 `after_dxf_path` 做前后图审阅 | 否 | [270](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L270) | [1931](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1931) |
| `cad_project_3d_to_2d` | 4 | — | 将 Model3DSpec 投影到二维 DrawingSpec | 否 | [354](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L354) | [2194](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2194) |
| `cad_project_external_3d` | 17 | `model_path` | 按 `action` 投影、读物料清单或处理外部模型 | 否 | [801](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L801) | [3587](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L3587) |
| `cad_civil_bridge_calc` | 5 | — | 按 `mode` 计算截面、荷载或复核表格 | 否 | [666](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L666) | [3241](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L3241) |
| `cad_tolerance_and_dfm` | 11 | — | 配合、公差链及可制造性，修复模式另控写入 | 否 | [871](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L871) | [3956](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L3956) |
| `cad_electrical_analysis` | 5 | — | 按 `mode` 计算、核查接线或生成二次原理图 | 否 | [925](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L925) | [4155](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L4155) |

### 第三层　绘图生成（11）

| 工具 | 字段 | 必填键 | 主要职责及选择条件 | 只读 | 参数行 | 处理行 |
|---|---:|---|---|:---:|---:|---:|
| `cad_compile_spec` | 6 | — | 将 `markdown_text` 或 `input_paths` 编为二维规格 | 否 | [124](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L124) | [1349](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1349) |
| `cad_compile_3d_spec` | 5 | — | 接受文档或文字，输出三维规格和待确认参数 | 否 | [331](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L331) | [2070](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2070) |
| `cad_generate_mechanical_2d` | 11 | — | 从规格或简报出图，`require_fit_ready` 可拦截缺参 | 否 | [164](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L164) | [1518](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1518) |
| `cad_generate_feature_graph` | 8 | — | 从 `feature_graph` 或简报生成组合轮廓图 | 否 | [612](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L612) | [3007](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L3007) |
| `cad_generate_3d` | 11 | — | 生成模型，可用 `with_2d_sheet` 联动出图 | 否 | [293](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L293) | [2126](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2126) |
| `cad_generate_electrical_sld` | 5 | `spec` | 按电气拓扑规格生成一次接线图 | 否 | [202](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L202) | [1691](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1691) |
| `cad_generate_civil_bridge` | 5 | `drawing_type` | 按桥梁图种枚举生成专业图纸 | 否 | [719](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L719) | [3416](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L3416) |
| `cad_generate_pavement` | 2 | `spec` | 生成路面结构横断面 | 否 | [215](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L215) | [1725](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1725) |
| `cad_generate_wwtp` | 5 | — | 按 `mode` 生成污水处理专业成果 | 否 | [844](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L844) | [3778](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L3778) |
| `cad_generate_hvac` | 19 | — | 按 `model`、底图和 `sheets` 生成暖通图组 | 否 | [977](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L977) | [4639](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L4639) |
| `cad_live_draw` | 8 | — | 按 `mode` 回放到 CAD、受监控 DXF 或脚本 | 否 | [421](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L421) | [1208](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1208) |

### 第四层　图纸修改与差异（8）

| 工具 | 字段 | 必填键 | 主要职责及选择条件 | 只读 | 参数行 | 处理行 |
|---|---:|---|---|:---:|---:|---:|
| `cad_revise_dxf` | 6 | `plan` | 应用哈希绑定计划，支持 `dry_run` | 否 | [255](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L255) | [1849](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1849) |
| `cad_revise_by_nl` | 14 | `prompt_text` | 以自然语言定位、提问或修订，可传确认句柄 | 否 | [489](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L489) | [2527](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2527) |
| `cad_apply_revision_ir` | 11 | — | 执行结构化 IR，或用 `rollback_checkpoint_id` 恢复 | 否 | [558](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L558) | [2725](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2725) |
| `cad_grip_edit` | 6 | `handle`、`target_xy` | 单个标注夹点移位，可传 `expected_sha256` | 否 | [835](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L835) | [3752](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L3752) |
| `cad_vector_diff` | 3 | `before_dxf_path`、`after_dxf_path` | 两图矢量叠加差异，`tolerance` 控制容差 | 是 | [585](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L585) | [2944](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2944) |
| `cad_redline_closeout` | 7 | `redline_pdf_path` | PDF 意见与图纸对应，`auto_execute` 默认开 | 否 | [855](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L855) | [3805](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L3805) |
| `cad_propagate_fixture_change` | 7 | — | 按装配基线和变更参数传播关联修改 | 否 | [743](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L743) | [1266](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1266) |
| `cad_reconstruct_tianzheng` | 8 | — | 重建代理图元，可选 `inspect_only` | 否 | [944](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L944) | [4247](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L4247) |

### 第五层　质量验收（8）

| 工具 | 字段 | 必填键 | 主要职责及选择条件 | 只读 | 参数行 | 处理行 |
|---|---:|---|---|:---:|---:|---:|
| `cad_validate_spec` | 2 | — | 以 `spec` 或 `spec_path` 校验二维规格 | 是 | [151](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L151) | [1406](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1406) |
| `cad_verify_roundtrip` | 3 | `before_dxf_path`、`after_dxf_path` | 核对两份 DXF 的结构并保存报告 | 否 | [380](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L380) | [2264](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2264) |
| `cad_score_drawing` | 18 | — | 评分，可用 `include_unified_acceptance` 联查 | 是 | [445](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L445) | [2400](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2400) |
| `cad_audit_legacy_drawing` | 6 | — | 审查旧图，只读时须关闭 `auto_clean` | 是 | [536](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L536) | [2685](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2685) |
| `cad_audit_hvac` | 10 | — | 按模型、单图、图组或任务核对暖通成果 | 是 | [1038](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1038) | [5038](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L5038) |
| `cad_run_acceptance` | 19 | — | 按 `tier` 执行日常或交付验收，写证据 | 否 | [776](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L776) | [3461](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L3461) |
| `cad_run_cad1k_eval` | 2 | — | 按 `bundle_dirs` 执行离线测评套件 | 否 | [478](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L478) | [2487](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2487) |
| `cad_manage_regressions` | 26 | — | 记录和回放用例，只读限 `list`、`query` | 是 | [629](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L629) | [3055](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L3055) |

## 3. 为什么需要按任务筛选

[命令行](../../runtime/cad-2d-skill/src/cad_skill_core/cli.py#L123)已支持 `--compact-tools`、`--domain`、`--allow-tool` 和 `--read-only`。实际执行顺序可从 [MCPWorkspaceSandbox](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/sandbox.py#L102)、[list_mcp_tools](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L5914) 和 [call_mcp_tool](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L6006) 查看。

1. 多个专业域取并集，再同显式白名单、只读允许集取交集。九个域的并集覆盖全部 42 个名称。各域的重叠用于共享通用工具。
2. `compact` 在这之后仅把目录收窄到 `cad_doctor`、`cad_inventory_dxf`、`cad_revise_by_nl`、`cad_apply_revision_ir`、`cad_generate_mechanical_2d` 和 `cad_score_drawing` 的交集。单独使用 compact 时，未列出的 `cad_vector_diff` 仍可成功调用。只处理 `tools/list` 的客户端则可能完全找不到它。
3. [搜索资源](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L6199)使用相同权限池，可查 compact 以外的工具。它通过 `resources/read` 调用，URI 形如 `cad://tools/search?q=hvac`。[常量](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L5896)中出现的 `cad_search_tools`、`cad_get_tool_schema` 均未注册，实际 `tools/call` 返回 `-32602`。

| 域 | core | mechanical | 3d | civil | electrical | environmental | hvac | revision | standards |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 单域 full 工具数 | 6 | 10 | 6 | 6 | 5 | 4 | 6 | 15 | 6 |
| 单域 compact 工具数 | 1 | 3 | 1 | 2 | 1 | 1 | 1 | 5 | 1 |

六个域与 compact 叠加后仅列出 `cad_doctor`。另一个容易误用的配置是只指定 `mechanical` 后尝试 `cad_run_acceptance`。该工具属于 `revision` 域，须明确配置允许调用的集合。白名单不能扩充域权限。详见[域与精简名单定义](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L5550)。

### 复现搜索失准

下表使用无专业域限制的 compact。第二列是匹配数，第三列与首表口径一致。第四列保留资源的内嵌 JSON 文本及转义，并规范化外层 JSON-RPC 响应，固定 `id=3`。两种体积分别反映目录本身和读取资源的开销。

| 检索词 | 匹配工具 | 工具数组字节 | 响应字节 |
|---|---:|---:|---:|
| `暖通` | 0 | 2 | 196 |
| `hvac` | 2 | 4,317 | 7,378 |
| `inventory` | 1 | 1,331 | 2,587 |
| `audit` | 13 | 17,670 | 29,696 |
| `cad_generate_hvac` | 42 | 54,151 | 92,798 |
| 空查询 | 42 | 54,151 | 92,764 |

[search_mcp_tools](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L5930) 把下划线和短横线替换为空格，只要一个词在名称或描述中出现就纳入结果。公共前缀 `cad` 因而匹配全表。中文术语缺乏对应词。建议在**现有客户端适配层**先做精确名称匹配，随后查中英文别名，如“暖通”到 `hvac`，再按剩余关键词评分。只把最高相关的少量名称和用途交给模型，选定后才注入完整 schema。单项 `[cad_generate_hvac]` 数组实测 2,601 字节。保留旧 URI 的返回结构和匹配语义，服务端增强可另加显式可选查询参数。

### 用现有白名单试算任务目录

只给每个工具贴一层标签，全量目录仍为 54,151 字节。五层分别单独开放时，实测为 8,130、8,197、14,982、10,734、12,112 字节。实际任务通常横跨多层，适合按下一步要完成的工作组合。下表逐行用独立 `allowed_tools` 配置运行 `tools/list`，无域限制、无 compact。旧图审查另开只读。工具名在此表省略公共 `cad_` 前缀。

| 建议任务 | 本次实测的允许集合 | 字节 | 相对 full 减少 | 参考 token |
|---|---|---:|---:|---:|
| 旧图审查 | `inventory_dxf`、`audit_legacy_drawing`、`score_drawing` | 5,000 | 90.77% | 1,251 |
| 已有 IR 的修订与验收 | `inventory_dxf`、`apply_revision_ir`、`vector_diff`、`run_acceptance` | 5,833 | 89.23% | 1,471 |
| 机械二维出图 | `compile_spec`、`validate_spec`、`generate_mechanical_2d`、`run_acceptance` | 5,592 | 89.67% | 1,328 |
| 暖通图组 | `reconstruct_tianzheng`、`generate_hvac`、`audit_hvac` | 5,696 | 89.48% | 1,474 |
| 三维规格及投影 | `compile_3d_spec`、`generate_3d`、`project_3d_to_2d` | 3,685 | 93.19% | 949 |

这里只量了目录，尚未检验这些最小集合是否足以覆盖实际项目。试验中白名单是真实权限边界。部署时，优先让宿主在已有授权范围内挑选模型可见项。仅能读列表的客户端可用固定配置启动，维持会话内目录稳定。[initialize](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/protocol.py#L204) 声明 `tools.listChanged=false`，且[非空目录游标会被拒绝](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/protocol.py#L182)。不要在旧连接中静默切换集合。选择专业工具也只减少模型看到的描述，[注册模块](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L43)仍在顶层导入多个专业包。启动时间和内存收益需要另外测量。

## 4. 合并哪些重复工作

| 存在交叉的工具 | 建议合并到内部的处理 | 保留独立入口的理由 |
|---|---|---|
| `compile_spec`、`compile_3d_spec`、生成器的 `markdown_brief` | 文档读取、来源、缺参和配合尺寸确认。编译完成后直接传规格 | 二维与三维目标模型不同。需要先审参数时才单独编译。已有合格规格可直接生成 |
| `generate_mechanical_2d`、`generate_feature_graph`、各专业生成器 | 纸张、字形、工件清单、通用质量检查 | 特征图、桥梁图种、接线拓扑和暖通模型的有效输入不同 |
| `project_3d_to_2d`、`project_external_3d`、`generate_3d` 的带图选项 | 共用视图、比例和产物元数据 | 内部规格投影、外部几何读取和一次性联动出图各有输入。已有联动图时可跳过重复投影 |
| `inventory_dxf`、`app_load_scene`、`get_drawing_process` | 在绑定哈希的单次任务内复用文档和结构摘要 | 句柄、画布数据、过程记录服务于三类消费者，App 专用接口不应进入常规模型候选 |
| `revise_dxf`、`revise_by_nl`、`apply_revision_ir`、`grip_edit`、`redline_closeout` | 共用源文件解析、范围授权、版本核验、输出和差异检查 | 外部计划、自然语言歧义、类型化操作、夹点与批注台账的确认条件不同 |
| `preview_and_diff`、`vector_diff`、`verify_roundtrip` | 共用有序版本对、单位、容差和可复用几何数据 | 第一项生成图像，第二项比较矢量，第三项校验结构。结构相同仍可能存在局部图形变化 |
| `score_drawing`、`audit_legacy_drawing`、`audit_hvac`、`run_acceptance` | 汇总同一哈希下的检查证据和未检查项，复用已满足同档次、同规则的验收结果 | 分数、缺陷、专业完整性和交付签核分别作答。单项高分不能作为交付结论 |

**建议增加轻量的内部任务路由器。** 由宿主把意图、专业、输入种类、产物、权限和已有证据映射到上述候选集合。所有执行仍走 `tools/call`。先使用确定性规则，以日志记录命中原因和缺失参数，歧义时返回待确认项。暂缓对外新增 `cad_plan`、`cad_measure` 或一个接收任意操作名和自由对象的总入口。通用计量先通过标准样本验证单位、闭合、块实例和误差，再评估公开接口。

例如，已有结构化修订请求时先用 `cad_inventory_dxf` 取得哈希、单位和句柄。固定这些证据，向 `cad_apply_revision_ir` 传 `ir`、`expected_sha256`、候选范围及 `dry_run=true`。获准执行后再按相同基线生成新版本。已返回足够差异证据即可跳过单独比对。最后将基线、修改后工件和允许变更的范围交给 `cad_run_acceptance`。哈希失效就重新取证，发现越界立即停止交付。工作流中共四种工具，调用次数取决于模拟、确认和复查。

## 5. 从参数到结果的防错措施

[StrictInputModel](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L112) 设置 `extra="forbid"`。实际 42 个 schema 均有 `additionalProperties=false`，只有 11 个工具列出顶层必填键，共 14 项。比较原始 Pydantic schema 和 [压缩后的声明](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L5738)，顶层字段集合及必填集合逐工具一致。163 个字段原有显式 `anyOf` 空值分支，在发现结果中不再显式列出。省略字段和显式传入 `null` 需要分别测试。

| 本次测试或源码证据 | 调用方应做什么 |
|---|---|
| 实测未知名称、数组形式的 `arguments`、非空 `tools/list.cursor` 均返回 JSON-RPC `-32602`。清单的 `limti` 拼写错误、`limit=0` 和三项 `region_box` 返回 `isError=true`、`ValidationError` | 分两层处理[协议错误](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/protocol.py#L163)和[工具错误](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L6038)。校验失败指出字段、期望类型和范围，拒绝原样重试 |
| `cad_inventory_dxf` 的 `dxf_path` 与 `task_id` 同时缺失或同时提供均得 `ValueError`。`source_path` 加字符串 `"5"` 作为 `limit` 与规范参数结果相同。显式 `limit=null` 也与省略一致 | [来源二选一](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1107)等条件须预检。规范调用只传原生键和类型，保留[历史别名转换](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L5955)。`spec`、`ir` 等自由对象按需读[已有完整 schema 资源](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L6108) |
| 只读模式实测阻止 `run_acceptance`、偏好教学、回归记录、交付评分和旧图清洗。暖通域与限定白名单交集外的两次调用均被拒，搜索也未返回受限清单 | `readOnlyHint` 供客户端参考。旧图审查、偏好管理、回归管理三个工具的提示为假但存在只读分支。按动作检查，建议在[旧图扫描](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2688)前拒绝只读清洗，节约失败请求开销 |
| [评分](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2455)用 `acceptance_tier`、`authorized_region_box`，[独立验收](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L3483)用 `tier`、`authorized_box`。对 [_delivery_override](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2390) 独立实测，省略驱动返回 `None`，显式 `opensource` 返回 `True`，同时显式 `run_native_delivery=false` 返回 `False` | 统一内部字段映射，保留调用者是否显式赋值的标记。把所有默认值回填可能触发额外交付验证。该探针只测分支选择，未启动外部 CAD |
| [二维](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L179)和[三维](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L308)的 `require_fit_ready` 默认关。[三维待确认分支](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2141)返回 `needs_mating_confirmation`、空产物、`isError=false` | 对需要配合精度的任务显式启用参数确认。成功判据同时读取 `status`、检查结论、产物和哈希。缺资料时暂停后续出图或交付 |
| [计划修改](../../runtime/cad-2d-skill/src/cad_skill_core/revision/workflow.py#L91)要求基线哈希和单位。[IR](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L558) 的 `expected_sha256` 可选、`dry_run` 默认关，正式执行默认[创建检查点](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2822)。[回滚](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L2728)优先处理恢复分支，写入新版本 | 新路由器要求修改前固定版本和范围，拒绝同时给出 IR 与回滚指令。红线评审初次调用显式 `auto_execute=false`。模拟可能[创建任务和临时副本](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1849)，不能用来代替只读策略 |

[stdio](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/stdio_server.py#L18)单行上限为 16 MiB。[可读文件解析](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/sandbox.py#L449)检查根目录、链接、文件种类、32 MiB 上限和 DXF 安全扫描，默认 [max_dxf_entities](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/sandbox.py#L95) 为 100,000。大图压测须区分入口限制、引擎失败和结果过大，分别统计，不应为性能试验移除现有保护。

### 回传体积同样影响上下文

[清单构造](../../runtime/cad-2d-skill/src/cad_skill_core/revision/workflow.py#L61)先遍历模型空间，[处理函数](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L1788)再过滤和分页。`limit` 可省略，指定时为 1 至 50,000。`cursor` 是实体偏移量。[文本与结构化结果](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L6057)通常对场景作摘要，清单工具仍在两份结果中提供实体。按需图片已有[长边上限](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L5868)。

在仓库[旧图样本](../../examples/public-regressions/case-01-fake-dim-wrong-geometry/inputs/faulty_plate.dxf)（58,271 字节、四个模型空间实体）上，用只读 stdio 测得以下结果。均取 `include_vertices=false`，完整响应按与资源读取相同的外层规则测量，使用两位数字请求 ID。绝对文件路径长度会影响字节数。

| 取数方式 | 返回实体 | next_cursor | 响应字节 |
|---|---:|---:|---:|
| 一次读取 | 4 | null | 8,671 |
| `limit=2` 第一页 | 2 | 2 | 7,119 |
| `limit=2, cursor=2` 第二页 | 2 | null | 7,844 |
| `limit=2, cursor=4` 空页 | 0 | null | 6,296 |

两页实体拼接与一次读取完全一致，输入哈希未变。两页共 **14,963 字节**，原因包括重复 `drawing_structure`、路径、计数和双份结果。小图可一次取回，大图优先按类型、图层、范围筛选，再分批取需要的字段。客户端只把一份摘要交给模型。后续可增加可选 `fields` 和版本绑定游标，保留现有整数偏移量。未实现索引前，减小响应体积并不能证明解析耗时下降。

## 6. 分阶段实施与回滚

1. **P0，修复当前预算失败，难度低。** [现有门槛](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/schema_parity.py#L811)使用 `len(json.dumps(tools, ensure_ascii=False))`，单位是带默认空格的字符。实测 full 为 **57,015**，要求严格小于 57,000，至少须减少 16 个字符。compact 为 10,661，满足小于 11,500。原始检查仅报 `FULL_SCHEMA_BUDGET_EXCEEDED`。对返回列表副本的模拟中，把 [ir 字段](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L562)重复的原语清单缩为一句，保留[工具说明](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L5354)中的完整清单，得到 56,842 字符。再从[桥梁工具的展示说明](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/registry.py#L5405)去掉已在 `drawing_type.enum` 列出的 11 个名称，得到 **56,651 字符**。保持搜索索引覆盖原关键词，继续核验枚举、默认值、`_meta`、权限提示与旧调用。此次没有更改源码或预算。
2. **P0，改进发现与防错，难度低至中。** 在宿主侧用已有目录和 [schema_parity.py](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/schema_parity.py#L517) 清单生成任务映射。加精确命中、中英文同义词、动作限制和参数互斥测试。对 full、compact、九域、只读、白名单交叉验证。断言五层无遗漏和重复、无越权调用、中文暖通与 `hvac` 对应、完整名称只取一条。旧客户端保留原始目录、顺序、URI、输入和错误结构。
3. **P1，试点路由与按需结果，难度中。** 复用 [stdio](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/stdio_server.py#L92) 和 [HTTP](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/http_app.py#L1445) 现有分派器，在宿主层并行记录原选择和建议选择。写操作只执行一次。用 T07 至 T12 比较首次选择正确率、参数校验失败率、整任务往返数、总字节、目标模型 token 与 P95 耗时。交付判定、哈希和许可范围须与对照一致，缺失关键检查或增加误写立即停用。
4. **P2，根据压测决定是否引入并发预算和取消，难度中至高。** 先测队列、序列化峰值及大图超限，再决定是否调整 [task_queue.py](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/task_queue.py) 和传输层。保持现有资源、提示词、进度通知和结构化结果。上述工作均可先在 Python 和宿主中完成。

拟变更点为宿主的工具选择逻辑、`mcp/registry.py` 的展示与搜索、`mcp/schema_parity.py` 和相关测试。若后续采用服务端可选资源参数，再评估 `mcp/protocol.py` 与 `mcp/http_app.py`。每阶段分别发布。撤回时停用路由和精简回传，恢复上一个版本的目录描述、客户端配置及缓存版本，保留原域、白名单和只读策略。重建会话后重放固定请求，核对旧工具名称、字段、错误、结果和任务工件。已有工件独立保存，不随路由回滚而改写。

## 7. 复测方法和证据范围

环境为 Windows、Python 3.12.4、Pydantic 2.7.3、ezdxf 1.4.4。分词使用本机 `anthropic 0.28.0` 所附 `tokenizer.json`，SHA-256 为 `c241737df24b4e7f7c9af4fdcee29a0ca903dcb288a8b753bc346a3092911767`，由 `tokenizers 0.23.1` 离线编码，`add_special_tokens=False`。该词表未校准到 Codex。客户端可能重排、缓存、挑选或重复注入 schema，实际消耗需要目标会话用量记录。

本方直接用 [serve_stdio](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/stdio_server.py#L92) 的内存输入输出运行 JSON-RPC 请求，逐一核验三种[受支持版本](../../runtime/cad-2d-skill/src/cad_skill_core/mcp/protocol.py#L22)的 full 数组相同。对方读取固定版本可执行文件的实际 stdout 响应，分别启动 `mcp` 及 `mcp --profile core|full|aec|mcad|extended`，每次先发送 `initialize`，再发送 `tools/list`，取 `id=2` 响应中的 `result.tools`。对方调用权限和参数分支仅按源码分析，详见[架构审查](maiyulao-architecture.md)。本节未运行本机 CAD、未执行正式交付、未验证外部客户端能否调用未列出的工具。

在仓库根目录并使用已满足运行依赖的环境，可按以下最小片段复测本方目录和搜索。仅在新的临时目录中创建工作区，不启动常驻服务。测试时清除进程内 `CAD_MCP_DOMAINS`、`CAD_MCP_ALLOWED_TOOLS` 等筛选变量，或直接使用无预设的独立进程。

```python
import io, json, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path("runtime/cad-2d-skill/src").resolve()))
from cad_skill_core.mcp.stdio_server import serve_stdio

def size(obj):
    s = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return len(s.encode("utf-8"))

def probe(**options):
    requests = [
        {"jsonrpc":"2.0","id":1,"method":"initialize","params":{
            "protocolVersion":"2025-06-18","capabilities":{},
            "clientInfo":{"name":"local-study","version":"1"}}},
        {"jsonrpc":"2.0","method":"notifications/initialized"},
        {"jsonrpc":"2.0","id":2,"method":"tools/list"},
        {"jsonrpc":"2.0","id":3,"method":"resources/read",
         "params":{"uri":"cad://tools/search?q=cad_generate_hvac"}}]
    raw = "".join(json.dumps(x) + "\n" for x in requests)
    buf = io.StringIO()
    with tempfile.TemporaryDirectory() as tmp:
        serve_stdio(workspace_root=Path(tmp), stdin=io.BytesIO(raw.encode()),
                    stdout=buf, stderr=io.StringIO(), **options)
    _, listing, search = map(json.loads, buf.getvalue().splitlines())
    tools = listing["result"]["tools"]
    assert len(tools) == len({t["name"] for t in tools})
    print(len(tools), size(tools), len(json.dumps(tools, ensure_ascii=False)),
          json.loads(search["result"]["contents"][0]["text"])["match_count"],
          size(search))

probe(tool_discovery_mode="full")
probe(tool_discovery_mode="compact")
probe(tool_discovery_mode="compact", domains=["hvac"])
probe(allowed_tools=["cad_inventory_dxf", "cad_audit_legacy_drawing",
                     "cad_score_drawing"], read_only=True)
```

仓库定向测试共 **23 通过、1 失败、1 排除**。范围包括[协议与工作区](../../runtime/cad-2d-skill/tests/unit/mcp/test_mcp_protocol_and_sandbox.py#L10)（排除生成与预览用例 `test_mcp_validate_spec_and_dry_run_revision_and_single_preview`）、[发现兼容性](../../runtime/cad-2d-skill/tests/unit/test_mcp_discovery_compat.py#L10)、[验收驱动默认值](../../runtime/cad-2d-skill/tests/unit/mcp/test_acceptance_driver_defaults.py#L16)，以及 [Wave12m 全量绑定与预算测试](../../runtime/cad-2d-skill/tests/integration/test_wave12m_42_surface_schema_parity_and_shared_acceptance_ctx.py#L16) 的第一个用例。唯一失败停在预算断言，后续负例未执行。对其他 Pydantic 版本、全部集成测试和真实 CAD 会话不作通过推断。
