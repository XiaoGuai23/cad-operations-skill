<div align="center">

<h1>CAD Operations Skill</h1>

<p><b>机械、土木、环保与电气 CAD 出图和改图</b></p>

<p>
  <a href="README_ZH.md"><b>简体中文</b></a> ·
  <a href="README.md"><b>English</b></a> ·
  <a href="#%E5%BF%AB%E9%80%9F%E5%BC%80%E5%A7%8B"><b>快速开始 ↓</b></a> ·
  <a href="#%E5%90%AF%E5%8A%A8%E6%9C%AC%E5%9C%B0-studio"><b>如何启动工作台 ↓</b></a>
</p>

</div>

<!-- 首屏四张等权专业样图目录卡（蓝·赭·绿·紫细线标记，白底工程图局部，共用无字图像） -->
<table>
  <tr>
    <td width="50%" valign="top">
      <a href="#%E6%9C%BA%E6%A2%B0%E5%88%B6%E5%9B%BE"><img src="assets/showcase/zone-mechanical-cover.png" alt="机械制图封面：夹具三维实体轮廓" width="100%"/></a><br/>
      <b>⚙️ 机械制图</b><br/>
      画零件和装配图、建三维水密模型、按批注点选或框选局部改图。<br/>
      <a href="#%E6%9C%BA%E6%A2%B0%E5%88%B6%E5%9B%BE"><b>看法兰改孔 ↓</b></a>
    </td>
    <td width="50%" valign="top">
      <a href="#%E5%9C%9F%E6%9C%A8%E5%B7%A5%E7%A8%8B"><img src="assets/showcase/zone-civil-cover.png" alt="土木工程封面：T梁与桥面横断面构造" width="100%"/></a><br/>
      <b>🌉 土木工程</b><br/>
      做公路 T 梁桥结构验算与 22 张施工图册，绘制道路路面分层断面。<br/>
      <a href="#%E5%9C%9F%E6%9C%A8%E5%B7%A5%E7%A8%8B"><b>看桥梁图册 ↓</b></a>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <a href="#%E7%8E%AF%E5%A2%83%E7%A7%91%E5%AD%A6"><img src="assets/showcase/zone-environmental-cover.png" alt="环境科学封面：污水厂相邻构筑物、主水线与水位标高" width="100%"/></a><br/>
      <b>💧 环境科学</b><br/>
      查看污水厂水力及污泥高程样图，了解工艺与给排水图纸如何按项目定制。<br/>
      <a href="#%E7%8E%AF%E5%A2%83%E7%A7%91%E5%AD%A6"><b>看污水厂高程图 ↓</b></a>
    </td>
    <td width="50%" valign="top">
      <a href="#%E7%94%B5%E6%B0%94%E5%B7%A5%E7%A8%8B"><img src="assets/showcase/zone-electrical-cover.png" alt="电气工程封面：母线、主变及下游出线支路" width="100%"/></a><br/>
      <b>⚡ 电气工程</b><br/>
      按电压等级、母线形式和设备清单自动绘制并核对变电站主接线图。<br/>
      <a href="#%E7%94%B5%E6%B0%94%E5%B7%A5%E7%A8%8B"><b>看变电站主接线图 ↓</b></a>
    </td>
  </tr>
</table>

---

## 机械制图

根据项目书、尺寸表或现有底图，生成机械工程图、构建三维模型，也能按批注修订指定对象。

| 功能 | 面向读者的介绍 |
| --- | --- |
| **二维零件图与装配图** | 绘制法兰、轴、齿轮等零件的正投影和剖视图，按要求添加尺寸、技术要求、图框和装配明细。 |
| **三维建模与二维投影** | 按支持的零件参数输出 STEP、STL、GLB 和对应的二维投影。原生 SolidWorks 文件由本机环境重建并保存。 |
| **局部改图** | 点选或框选目标，执行改孔、倒角、移标注等修订，查看新旧图元的叠图和核验结果。 |

**从制图到圈改 · 4 × Ø12 → Ø18 mm**

![从制图到圈改](assets/showcase/flange-redline.gif)

本地 Studio → 机械制图 → **法兰制图与圈改**。回放法兰的绘制步骤，点选一个安装孔，在图上核对四个目标。可逐孔取消，再应用并下载修订 DXF。

<p align="center">
  <a href="assets/showcase/demo-mechanical-revise-result.png"><img src="assets/showcase/demo-mechanical-revise-result.png" alt="机械制图结果图：连接法兰右侧螺栓孔由Φ12改为Φ16后的红绿叠图与实测核验" width="96%"/></a><br/>
  <sub><b>案例结果：连接法兰单孔扩孔（<code>Φ12 → Φ16 mm</code>）</b> — 绿实线为修订后实测新孔，红虚线为旧孔轮廓，其余 5 孔与外圆 0 误改。另可查看 <a href="assets/showcase/jig-assembly-3d.png">三维夹具总装</a>、<a href="assets/showcase/jig-assembly-2d.png">二维剖视装配图</a> 与 <a href="assets/showcase/cam-toolpath-3d.png">下游 CAM 刀路</a>。</sub>
</p>

- **输入资料**：零件尺寸、视图与标注要求；局部改图另需当前 `DXF` 底图及修改批注。
- **交付文件**：可编辑零件 `DXF`、三维 `STEP/GLB`、二维预览 `PNG/SVG`、`revised.dxf` 红绿叠图与 `acceptance-report.json`。

<details>
<summary><b>▶ 查看 Φ12 改为 Φ16 的改孔过程（6–9 秒实录动图）</b> · <a href="assets/showcase/demo-mechanical-revise-result.png">打开原尺寸叠图</a></summary>
<br/>
<p align="center">
  <img src="assets/showcase/demo-mechanical-revise.gif" alt="机械制图局部改图动图：选中Φ12螺栓孔改为Φ16并展示红绿叠图与实测验收" width="96%"/>
</p>
</details>

**案例出口**　[查看示例输入 (`project_brief.md`)](examples/project_brief.md) · [二维出图指南](companion-skills/cad-2d-geometry/references/new-drawing-workflow.md) · [三维与 SolidWorks 指南](references/solidworks-mcp.md) · [局部修订指南](references/revision-tools.md)

---

## 土木工程

面向公路 T 梁桥和道路路面结构，展示从设计参数到图册、计算成果及断面图的完整输出。

| 功能 | 面向读者的介绍 |
| --- | --- |
| **公路桥梁计算与复核** | 根据跨径、截面等参数生成计算成果。提供独立电算结果时，按构件和工况逐项对照。 |
| **施工图册与说明书** | 支持的 T 梁桥工作流输出 22 张 A3 图纸、带书签的合并 PDF、计算书、Word 说明书和计算插图。 |
| **道路路面断面** | 按道路材料、层厚和横坡绘制分层 DXF，用填充区分结构层并标示实际厚度。 |

<p align="center">
  <a href="assets/showcase/bridge-05-cross-section-2d.png"><img src="assets/showcase/bridge-05-cross-section-2d.png" alt="土木工程结果图：图05 主梁标准横断面及2%双向横坡桥面铺装构造" width="96%"/></a><br/>
  <sub><b>案例结果：4×25 m 预应力混凝土 T 梁桥标准横断面（图 05）</b> — 5 片预制 C50 T 梁、2% 双向横坡桥面铺装与防撞护栏构造，与全套 22 张 A3 施工图共用同一组结构参数。</sub>
</p>

- **输入资料**：桥梁跨径、梁片数、截面与墩台桩长参数（可附独立电算表），或路宽、横坡与各结构层材料厚度。内置独立 [`3×30m` 跨河 T 梁桥输入算例 (`bridge_3x30m_spec.json`)](examples/bridge_3x30m_spec.json) 与 `4×25m` 完整 22 张图册算例。
- **交付文件**：22 张 A3 桥梁施工图 `DXF`、带书签合并 `PDF`、Word 说明书 `.docx`、300 DPI 计算插图及路面结构 `DXF`。

> [!WARNING]
> **工程计算免责声明**：本仓库内置的公路桥梁水文、荷载横向分布、内力包络与配筋验算仅用于教学演示、毕业设计或方案阶段初估对账，**不可直接作为正式工程施工图设计依据**。正式施工出图须经持证注册结构工程师采用独立商业有限元软件（如 Midas Civil / 桥梁博士）复核并签章确认。

<details>
<summary><b>▶ 查看 03 总体立面 → 05 横断面 → 15 桥墩的图册导览过程（动图与完整图册样图）</b> · <a href="assets/showcase/bridge-05-cross-section-2d.png">打开原尺寸横断面</a></summary>
<br/>
<p align="center">
  <img src="assets/showcase/demo-civil-album.gif" alt="土木工程图册导览动图：依次浏览03总体立面、05标准横断面和15双柱式桥墩" width="96%"/>
</p>

<table>
  <tr>
    <td width="33%" align="center">
      <a href="assets/showcase/bridge-03-elevation-2d.png"><img src="assets/showcase/bridge-03-elevation-2d.png" alt="图03 桥型总体立面图" width="100%"/></a><br/>
      <sub><b>图 03 · 总体立面（1:400）</b></sub>
    </td>
    <td width="33%" align="center">
      <a href="assets/showcase/bridge-09-tendon-coords-2d.png"><img src="assets/showcase/bridge-09-tendon-coords-2d.png" alt="图09 预应力钢束三维坐标图" width="100%"/></a><br/>
      <sub><b>图 09 · 三维钢束坐标</b></sub>
    </td>
    <td width="33%" align="center">
      <a href="assets/showcase/bridge-15-pier-general-2d.png"><img src="assets/showcase/bridge-15-pier-general-2d.png" alt="图15 双柱式桥墩构造图" width="100%"/></a><br/>
      <sub><b>图 15 · 双柱式桥墩</b></sub>
    </td>
  </tr>
</table>

<p align="center">
  <a href="assets/showcase/bridge-calc-figures-grid.png"><img src="assets/showcase/bridge-calc-figures-grid.png" alt="300 DPI 计算插图四宫格" width="96%"/></a><br/>
  <sub><b>说明书与答辩 300 DPI 计算插图</b>（三桥型比选、弯剪组合包络、有效预应力曲线与桩基分层剖面）。另有 <a href="assets/showcase/bridge-19-1-tie-beam-2d.png">图 19-1 桩顶系梁详图</a> 与 <a href="assets/showcase/bridge-web-studio-ui.png">Web Studio 桥梁验算台</a>。</sub>
</p>
</details>

**案例出口**　[查看 3×30m 独立桥梁输入 (`bridge_3x30m_spec.json`)](examples/bridge_3x30m_spec.json) · [查看路面示例输入 (`pavement_structure_spec.json`)](examples/pavement_structure_spec.json) · [桥梁计算与图册指南](references/civil-bridge-engineering.md) · [道路路面操作指南](references/pavement-structure-cad.md)

---

## 环境科学

聚焦污水处理厂与给排水工程：既提供参数化全厂水力及污泥高程 `DXF` 生成器（含重力流防倒坡与受纳水体洪水位雍水校核）及公开样图导览，也将厂区综合管网与单体池体施工平剖面清晰标注为「项目定制」。

| 功能 | 面向读者的介绍 |
| --- | --- |
| **水力及污泥流程高程图** · 已有样图 + 参数化生成 | 支持按处理规模、各构筑物进出水位与洪水位参数化生成 A3 分层 `DXF` 并自动校核水头跌落（见 [`wwtp_hydraulic_spec.json`](examples/wwtp_hydraulic_spec.json)），同时保留 `1.3×10⁴ m³/d` 公开样图导览。 |
| **工艺流程图** · 项目定制 | 根据确认的构筑物与连接清单，绘制处理顺序、流向、污泥线及回流关系。 |
| **总平面、厂区管网与单体图** · 项目定制 | 根据现有底图、管井和管线数据，以及给定的构筑物尺寸绘制或修订厂区管网与单体平剖面。 |

<p align="center">
  <a href="assets/showcase/municipal-elevation-2d.png"><img src="assets/showcase/municipal-elevation-2d.png" alt="环境科学结果样图：1.3×10⁴ m³/d 污水处理厂全厂水力及污泥流程高程图" width="96%"/></a><br/>
  <sub><b>案例样图：1.3×10⁴ m³/d 污水处理厂全厂水力及污泥流程高程图（已有样图 + 支持参数化出图）</b> — 同图表达粗细格栅、曝气沉砂池、生化反应池、深度过滤消毒及污泥浓缩脱水构筑物与设计水位标高。</sub>
</p>

- **输入资料**：确认的工艺流程、构筑物编号、水位与池底/管底标高表（示例：[`examples/wwtp_hydraulic_spec.json`](examples/wwtp_hydraulic_spec.json)）；总平厂区管网与单体图（**项目定制**）另需底图与管井、管线数据。
- **交付与可查看成果**：参数化生成的 A3 水力及污泥高程 `DXF/PNG` + 水头防倒坡校核报告、公开 [全厂高程样图](assets/showcase/municipal-elevation-2d.png) 读图导览，以及既有给排水 `DXF` 底图局部修订与分级验收。

<details>
<summary><b>▶ 查看主水线高亮 → 污泥线切换 → SBR 标高放大的样图导览过程（6–9 秒动图）</b> · <a href="assets/showcase/municipal-elevation-2d.png">打开原尺寸高程全图</a></summary>
<br/>
<p align="center">
  <img src="assets/showcase/demo-environmental-tour.gif" alt="环境科学样图导览动图：依次高亮主水线、切换污泥线并局部放大SBR设计水位标高" width="96%"/>
</p>
</details>

**案例出口**　[查看参数化污水厂输入 (`wwtp_hydraulic_spec.json`)](examples/wwtp_hydraulic_spec.json) · [打开原尺寸高程样图](assets/showcase/municipal-elevation-2d.png) · [环境给排水子技能](companion-skills/cad-environmental-water/SKILL.md) · [查看底图局部修订指南](references/revision-tools.md) · [查看审图与本机环境指南](references/review-and-environment.md)

---

## 电气工程

围绕变电站主接线图展示从电压等级、母线形式、主变和进出线清单到出图与核对的过程。

| 功能 | 面向读者的介绍 |
| --- | --- |
| **主接线图生成** | 支持单母线、单母线分段、双母线等已有示例，自动排布母线、主变和进出线间隔。 |
| **设备符号与标注** | 按输入绘制并标明断路器、隔离开关、电压互感器、无功补偿电容器等设备，附图框和标题栏。 |
| **接线核对与导出** | 对照各级进出线和主变数量，展示 DXF、PDF、SVG 成果；在案例中区分自动数量核对与接点、跨线的图面复核。 |

<p align="center">
  <a href="assets/showcase/electrical-sld-2d.png"><img src="assets/showcase/electrical-sld-2d.png" alt="电气工程结果图：110kV/35kV 变电站电气主接线图" width="96%"/></a><br/>
  <sub><b>案例结果：110kV/35kV 变电站电气主接线图</b> — 由参数清单实际生成的 2 台双绕组主变、35kV 单母线分段、进出线回路及并联电容器组单线图。</sub>
</p>

- **输入资料**：电压等级、母线形式、主变台数、进出线与无功补偿间隔名称及数量。
- **交付文件**：分层可编辑 `DXF`、矢量打印 `PDF`、网页无损 `SVG` 及 `audit_sld` 自动数量核对报告。

<details>
<summary><b>▶ 查看从间隔清单生成单线图并放大接点的过程（6–9 秒动图）</b> · <a href="assets/showcase/electrical-sld-2d.png">打开原尺寸主接线图</a></summary>
<br/>
<p align="center">
  <img src="assets/showcase/demo-electrical-sld.gif" alt="电气主接线图动图：从母线间隔清单到单线图生成并放大断路器与母线接点" width="96%"/>
</p>
</details>

**案例出口**　[查看示例输入 (`electrical_sld_spec.json`)](examples/electrical_sld_spec.json) · [查看电气主接线操作指南](references/electrical-main-sld.md)

---

## 通用能力与接入

仓库采用「轻量总路由 + 五大专业子技能」按需加载架构：[cad-operations](SKILL.md) 负责任务识别、安全门禁与路由分发；按专业拆分的五个配套子技能分别为 [cad-2d-geometry](companion-skills/cad-2d-geometry/SKILL.md)（机械出图与三维投影）、[cad-revision-and-acceptance](companion-skills/cad-revision-and-acceptance/SKILL.md)（`modify_where` 批量改图、`.cad-checkpoints` 快照回滚与分级验收）、[cad-civil-bridge-road](companion-skills/cad-civil-bridge-road/SKILL.md)（公路桥梁与道路断面）、[cad-electrical-sld](companion-skills/cad-electrical-sld/SKILL.md)（变电主接线）及 [cad-environmental-water](companion-skills/cad-environmental-water/SKILL.md)（污水厂高程与给排水修订）。

| 通用模块 | 作用与入口 |
| --- | --- |
| **统一分级审图、批量筛选改图与检查点回滚** | 连接出图前尺寸三分类溯源（已指定 / 公式推导 / 待确认配合默认）、`modify_where` 条件批量改图、`.cad-checkpoints` 自动快照与 `oplog.jsonl` 操作审计账本，在 CLI、MCP 和 Studio 输出同一份验收报告（`light` 日常改图 / `delivery` 正式 DWG+PDF 四项原生证据）。[分级验收指南](references/unified-acceptance-and-delivery.md) · [3 组公开反例集](examples/public-regressions/README.md) |
| **样图学习、模板与经验复用** | 从参考 DXF 样图及 Word 模板提取图层线宽、字高、孔组标法与三线表版式存入 `.cad-memory/`，自动区分「这张」单图例外与「以后」项目约定，并将审图纠错沉淀为回归检查。[学习与复用](references/learning-and-preferences.md) · [存量体检](references/review-and-environment.md) |
| **CLI · Web Studio · 30-Tool MCP（含只读/按需检索/实时会话）** | 支持 `--read-only` 安全审图模式、`--allow-tool` 白名单、`--compact-tools`（精简暴露核心工具并通过 `cad://tools/search?q=...` 检索全部工具）以及本机 AutoCAD/ZWCAD/中望活动窗口或监听 DXF 的实时截图联动（`cad-skill live-session`）。[Studio 与 MCP 指南](references/mcp-server-guide.md) · [命令示例](references/command-examples.md) · [本机 CAD 环境](references/local-cad-environment.md) |

---

## 快速开始

<p>
  <a href="https://github.com/XiaoGuai23/cad-operations-skill/actions/workflows/smoke-test.yml"><img src="https://github.com/XiaoGuai23/cad-operations-skill/actions/workflows/smoke-test.yml/badge.svg" alt="CI Tests"></a>
  <a href="https://github.com/XiaoGuai23/cad-operations-skill/releases"><img src="assets/badges/release.svg" alt="Release"></a>
  <img src="assets/badges/tests.svg" alt="Tests Passed">
  <img src="assets/badges/python.svg" alt="Python 3.11+">
  <a href="references/mcp-server-guide.md"><img src="assets/badges/mcp-tools.svg" alt="MCP 30 Tools"></a>
  <a href="LICENSE"><img src="assets/badges/license.svg" alt="MIT License"></a><br/>
  <img src="assets/badges/formats-zh.svg" alt="交付格式">
  <img src="assets/badges/drivers-zh.svg" alt="驱动兼容">
</p>

### 0. 一行安装 Skill 或免克隆运行（推荐）

```bash
# 一行将主技能与 5 个专业子技能安装到 Claude Code / Cursor / Codex / Antigravity
npx skills add XiaoGuai23/cad-operations-skill

# 免克隆直接通过 uvx 启动本地交互 Studio 或执行 CLI（Python 3.11+）
uvx --from git+https://github.com/XiaoGuai23/cad-operations-skill cad-skill doctor --json
uvx --from git+https://github.com/XiaoGuai23/cad-operations-skill cad-skill mcp-http --port 8765
```

### 1. 本地源码安装与复现示例（Python 3.11+，无需手动配置 `PYTHONPATH`）

**macOS / Linux (`bash` / `zsh`)**

```bash
git clone https://github.com/XiaoGuai23/cad-operations-skill.git
cd cad-operations-skill
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -e ".[dev]"

# 运行电气/路面/污水厂冒烟验证与 3 组公开审图反例复现
python tests/smoke_test.py
python scripts/generate_wwtp_elevation.py examples/wwtp_hydraulic_spec.json --out output/wwtp
python examples/public-regressions/build_and_verify_cases.py --verify-only
```

**Windows (`PowerShell`)**

```powershell
git clone https://github.com/XiaoGuai23/cad-operations-skill.git
cd cad-operations-skill
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt -e ".[dev]"

python tests/smoke_test.py
python scripts/generate_wwtp_elevation.py examples/wwtp_hydraulic_spec.json --out output/wwtp
python examples/public-regressions/build_and_verify_cases.py --verify-only
```

### 启动本地 Studio

```bash
# macOS / Linux / Windows 通用（pip install -e . 后直接运行 cad-skill）
cad-skill mcp-http --host 127.0.0.1 --port 8765 --workspace output/mcp_workspace

# 浏览器打开 http://127.0.0.1:8765/        -> 四区交互样图目录与分级验收演练门户（同 /showcase）
# 浏览器打开 http://127.0.0.1:8765/studio  -> 框选改图、图层切换与多专业参数出图工作台
```

<p align="center">
  <a href="docs/index.html"><img src="assets/showcase/four-zones-portal-ui.png" alt="本地网页门户与实时蓝图图层视窗预览" width="96%"/></a><br/>
  <sub><b>本地四区网页门户（<code>/</code> 与 <code>/showcase</code>）及制图工作台（<code>/studio</code>）</b> — 支持实时蓝图图层开关、框选改图、红绿叠图对比及四专业参数化出图。</sub>
</p>

### 配置 MCP

```json
{
  "mcpServers": {
    "cad-operations": {
      "command": "uvx",
      "args": [
        "--from", "git+https://github.com/XiaoGuai23/cad-operations-skill",
        "cad-skill", "mcp-stdio",
        "--workspace", "./output/mcp_workspace"
      ]
    }
  }
}
```

> 若已在本地虚拟环境执行 `pip install -e .`，也可直接将 `"command"` 设为 `.venv/bin/cad-skill`（Windows 为 `.venv\\Scripts\\cad-skill.exe`），附加 `--read-only` 可开启零写入安全审图模式，附加 `--compact-tools` 可开启低 Token 按需检索模式。

<details>
<summary><b>🛠️ 展开查看：CLI 常用出图、快照回滚与验收命令速查表</b></summary>

```bash
# 1) 机械项目书编译（含尺寸三分类预检）& 学习参考样图(.dxf)/说明书(.docx)样式
cad-skill compile-spec examples/project_brief.md --out output/drawing-spec.json --json
cad-skill learn-template --docx ref_thesis.docx --dxf ref_dxf_dir --out .cad-memory --json

# 2) 三维水密建模 (.step/.glb/.stl) + 二维投影工程图联动
cad-skill generate-3d model3d-spec.json --out output/part3d --with-2d-sheet --json

# 3) 变电站主接线、道路断面、污水厂参数化高程 & 3×30m 独立桥梁 / 22 张图册
python scripts/make_main_sld.py examples/electrical_sld_spec.json --outdir output/sld --stem demo_sld
python scripts/generate_pavement_cad_ezdxf.py examples/pavement_structure_spec.json --out output/pavement
python scripts/generate_wwtp_elevation.py examples/wwtp_hydraulic_spec.json --out output/wwtp
python scripts/run_bridge_suite.py --spec examples/bridge_3x30m_spec.json --out output/bridge_3x30m

# 4) 检查点快照回滚、活动 CAD 会话截图与统一分级审图验收
cad-skill checkpoint create --dxf output/sld/demo_sld.dxf --label before-edit --json
cad-skill live-session --live-dxf output/sld/demo_sld.dxf --snapshot --out output/live_session --json
cad-skill acceptance output/sld/demo_sld.dxf --tier light --json
```
</details>

---

<p align="center">
  <b>下一步动手入口：</b>
  <a href="examples/public-regressions/README.md"><b>复现示例</b></a> ·
  <a href="#%E5%90%AF%E5%8A%A8%E6%9C%AC%E5%9C%B0-studio"><b>启动 Studio</b></a> ·
  <a href="references/mcp-server-guide.md"><b>配置 MCP</b></a>
</p>

---

## 许可证与致谢

本项目采用 [MIT 许可证](LICENSE) 开源。原始技能基础源自 [2836048681/cad-operations-skill](https://github.com/2836048681/cad-operations-skill)，运行库中改编自 `ezdxf` 的渲染辅助代码版权声明详见 [THIRD_PARTY_NOTICES.md](runtime/cad-2d-skill/THIRD_PARTY_NOTICES.md)。原生 `.dwg` 转换与 ACIS 实体脚本依赖本机已安装且通过数字签名校验的 CAD 软件，仓库本身不包含任何商业 CAD 程序或商业字体文件。
