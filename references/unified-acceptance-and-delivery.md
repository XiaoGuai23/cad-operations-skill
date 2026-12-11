# 统一分级验收与正式 DWG/PDF 交付证据指南

本文档说明 `cad-unified-acceptance/v1` 统一分级验收入口、`cad-delivery-evidence/v1` 正式交付四项原生证据链，以及 `examples/public-regressions/` 公开可复现反例集。

---

## 1. 统一分级验收入口（CLI / MCP / Studio 同源报告）

系统将分散在各模块的七项核心核验统一收敛至 `run_unified_acceptance`，在 **CLI**、**MCP**、**HTTP API** 与 **Studio 2.0（`/studio`）** 输出完全一致的结构化报告（`cad-unified-acceptance/v1`），逐项明确标注 `passed`（通过）、`failed`（失败）或 `pending_confirmation`（待确认）及 `missing_evidence`（缺失证据列表）：

| 检查项 ID | 核验内容 | `light`（日常改图） | `delivery`（正式交付） |
| :--- | :--- | :---: | :---: |
| `artifact_hash_freshness` | 校验当前 DXF/DWG/PDF 的 SHA-256 与同目录 `revision-report.json`、`comment-ledger.json`、`delivery-evidence.json`、`acceptance-report.json` 是否一致，杜绝改图后沿用过期验收结论 | 必选 | 必选 |
| `geometry_and_dimension_truth` | 重开 DXF 执行结构审计，并交叉核对 `DIMENSION` / 直径引线显示数值与真实定义点距离、同心圆孔直径，拦截篡改文字与炸开假标注 | 必选 | 必选 |
| `modification_scope_untouched` | 基于 `compare_untouched` 与局部邻域审查，确保改图仅触碰授权句柄/框选范围，范围外图元零误伤 | 有基线时必选 | 有基线时必选 |
| `cross_drawing_set_consistency` | 基于 `cad-drawing-set/v1` 清单跨图纸实测配合孔轴、螺栓孔距等真实物理几何尺寸 | 有清单时必选 | 有清单时必选 |
| `comment_ledger_verification` | 校验哈希绑定批注账本（`cad-comment-ledger/v1`）；含未核销 `manual_checks` 时自动标记 `pending_confirmation` 并列出待人工确认项 | 有账本时必选 | 有账本时必选 |
| `formal_dwg_pdf_delivery` | 原生 CAD 保存后重开、隔离副本代表性对象可编辑、DXF 回读结构等价、单/多页 PDF 独立重打逐页比对（支持 `--driver autocad/zwcad/gstarcad` 或 `--driver opensource` `.ctb` 双引擎矢量闭环） | 标记 `pending_confirmation`（列出待补证据） | **必选**（缺任何一项交付证据均不放行 `passed`） |
| `dimension_provenance_and_assumptions` | 尺寸来源三分类溯源（`user_specified` / `derived` / `system_assumed`）与 DXF 特征/BOM 数量回读核验；若存在未确认的装配配合默认尺寸（`schematic_only`），自动标记 `pending_confirmation` | 绑定 `drawing-spec.json` 时必选 | 绑定 `drawing-spec.json` 时必选 |

### 三端统一调用方式

1. **CLI**：
   ```bash
   # 日常改图轻量核验
   python -m cad_skill_core.cli acceptance path/to/drawing.dxf --tier light --json

   # 正式交付核验（自动调用本机 AutoCAD 2023+ Core Console 执行四项原生证据核验；若无原生环境且需严格阻断可加 --fail-on-pending）
   python -m cad_skill_core.cli acceptance path/to/drawing.dxf --tier delivery --driver autocad --fail-on-pending --out output/acceptance-report.json --json
   ```
2. **MCP**：
   - 调用 `cad_score_drawing(dxf_path=..., include_unified_acceptance=true, acceptance_tier="light"|"delivery")`；
   - 或直接读取任务资源 `cad://tasks/{task_id}/acceptance`。
3. **HTTP & Web Studio (`/studio`)**：
   - `POST /api/v1/tasks/acceptance` / `GET /api/v1/tasks/{task_id}/acceptance`；
   - 在 `/studio` 顶部工具栏点击 **「🛡️ 分级验收」** 切换 `light` / `delivery` 档位并查看每项证据状态。

---

## 2. 正式 DWG/PDF 交付四项证据链 (`cad-delivery-evidence/v1`)

针对正式出图交付，`cad_skill_core.cad_drivers.delivery_evidence.run_formal_delivery_verification`（默认优先使用 Windows AutoCAD Core Console，兼容 2021–2026 及中望/浩辰控制台）将以下四项证据与交付文件的 SHA-256 强绑定写入 `delivery-evidence.json`：

1. **保存后重开 (`dwg_reopen_audit`)**：在独立控制台进程中重新打开已落盘的 `.dwg` 执行 `_.AUDIT _Yes`，确认 0 错误且存在成功哨兵。
2. **代表性对象可编辑 (`representative_object_editability`)**：将已发布的 `.dwg` 拷贝至临时隔离沙箱（**绝不原位修改已发布 DWG，全程校验已发布 `.dwg` 的 SHA-256 零变动**），对代表性原生对象执行平移变换、`_.REGENALL`、重存与 `_.DXFOUT` 回验，确认原生标注/引线/多段线未炸开且几何坐标响应编辑。
3. **DXF 回读 (`dxf_readback_equivalence`)**：从交付 `.dwg` 原生导出 `readback.dxf`，通过 `verify_dxf_structural_equivalence` 比对源 DXF 与回读 DXF 的图层、图块、布局、样式、图元数量与包围盒范围。
4. **多页 PDF 独立重打并逐页比较 (`pdf_independent_replot_compare`)**：支持单布局或多布局多页合并出图，并在**第二个独立控制台进程**中重新打印全部布局生成对照 PDF，逐页比对页数、`MediaBox`/`CropBox` 尺寸、旋转角、矢量绘制算子签名、提取文本及可选光栅像素差异。

---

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
