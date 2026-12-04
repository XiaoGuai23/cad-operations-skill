# 某综合楼供暖工程施工图：图纸质量与视觉闭环审查报告

- **工程名称**：某综合楼供暖工程（地上五层办公综合楼，无地下室）
- **制图执行标准**：《暖通空调制图标准》（GB/T 50114-2010）、《房屋建筑制图统一标准》（GB/T 50001-2017）
- **自动审图结果文件**：[hvac_audit_report.json](cases/hvac-comprehensive-building/validation/hvac_audit_report.json)（`overall_passed: true`, `error_count: 0`, `warning_count: 0`, 全套文字重叠数 `0`）

---

## 一、全套交付施工图清单与多格式核验汇总

| 图号 | 图纸名称 | 图幅 / 比例 | 可编辑 DXF | 可编辑 DWG (`AC1032` 回读验证) | 打印版矢量 PDF | 视觉审查状态（含黑白打印模式） |
| --- | --- | --- | --- | --- | --- | --- |
| `暖施-01` | 首层供暖平面图 | A1 / `1:100` | [暖施-01_首层供暖平面图.dxf](cases/hvac-comprehensive-building/output/dxf/暖施-01_首层供暖平面图.dxf) | [暖施-01_首层供暖平面图.dwg](cases/hvac-comprehensive-building/output/dwg/暖施-01_首层供暖平面图.dwg) (`verified`) | [暖施-01_首层供暖平面图.pdf](cases/hvac-comprehensive-building/output/pdf/暖施-01_首层供暖平面图.pdf) | 通过（`0` 重叠，西侧热力入口避开竖向尺寸链） |
| `暖施-02` | 二至四层供暖平面图 | A1 / `1:100` | [暖施-02_二至四层供暖平面图.dxf](cases/hvac-comprehensive-building/output/dxf/暖施-02_二至四层供暖平面图.dxf) | [暖施-02_二至四层供暖平面图.dwg](cases/hvac-comprehensive-building/output/dwg/暖施-02_二至四层供暖平面图.dwg) (`verified`) | [暖施-02_二至四层供暖平面图.pdf](cases/hvac-comprehensive-building/output/pdf/暖施-02_二至四层供暖平面图.pdf) | 通过（`0` 重叠，明确标注 `2～4F` 各层组数片数及 2F 挑空注记） |
| `暖施-03` | 五层供暖平面图 | A1 / `1:100` | [暖施-03_五层供暖平面图.dxf](cases/hvac-comprehensive-building/output/dxf/暖施-03_五层供暖平面图.dxf) | [暖施-03_五层供暖平面图.dwg](cases/hvac-comprehensive-building/output/dwg/暖施-03_五层供暖平面图.dwg) (`verified`) | [暖施-03_五层供暖平面图.pdf](cases/hvac-comprehensive-building/output/pdf/暖施-03_五层供暖平面图.pdf) | 通过（`0` 重叠，屋顶膨胀水箱与供水干管坡度清晰避开柱网尺寸） |
| `暖施-04` | 供暖系统轴测图（正面斜二测） | A0 / 轴测示意 | [暖施-04_供暖系统轴测图.dxf](cases/hvac-comprehensive-building/output/dxf/暖施-04_供暖系统轴测图.dxf) | [暖施-04_供暖系统轴测图.dwg](cases/hvac-comprehensive-building/output/dwg/暖施-04_供暖系统轴测图.dwg) (`verified`) | [暖施-04_供暖系统轴测图.pdf](cases/hvac-comprehensive-building/output/pdf/暖施-04_供暖系统轴测图.pdf) | 通过（`0` 重叠，完整绘出全部 `L1～L16` 双管立管及 `155` 组 / `2049` 片散热器） |
| `暖施-05` | 设计说明及设备材料表 | A1 / 无比例 | [暖施-05_设计说明及设备材料表.dxf](cases/hvac-comprehensive-building/output/dxf/暖施-05_设计说明及设备材料表.dxf) | [暖施-05_设计说明及设备材料表.dwg](cases/hvac-comprehensive-building/output/dwg/暖施-05_设计说明及设备材料表.dwg) (`verified`) | [暖施-05_设计说明及设备材料表.pdf](cases/hvac-comprehensive-building/output/pdf/暖施-05_设计说明及设备材料表.pdf) | 通过（`0` 重叠，三栏排版均衡、中英编号无拆词折行） |
| 合并图册 | 全套供暖施工图打印图册（5 页） | A1 / A0 矢量 | — | — | [某综合楼供暖工程施工图册_全套合并.pdf](cases/hvac-comprehensive-building/output/pdf/某综合楼供暖工程施工图册_全套合并.pdf) | 5 页完整合并、黑白打印线型与主次层次清晰 |

---

## 二、GB/T 50114-2010 制图规范与工程表达核查

### 1. 图层、线型、颜色与黑白打印线宽等级
- **建筑底图弱化（灰显细线）**：天正二进制还原后的墙体（`ARCH-WALL`）、柱（`ARCH-COLUMN`）、门窗（`ARCH-WINDOW`）、楼梯（`ARCH-STAIR`）、洁具（`ARCH-FIXTURE`）、轴线（`ARCH-AXIS`，细点划线 `0.13mm`）及建筑尺寸（`ARCH-DIM`，`0.13mm`）统一采用浅灰 ACI 8/9 及 `0.13～0.18mm` 细线宽；在黑白打印模式下自动退居浅灰背景，丝毫不喧宾夺主。
- **供暖系统强主次对比**：
  - `HVAC-PIPE-SUPP`（供水干管 `g1～g8`）：红色粗实线 `Continuous`，线宽 `0.50mm`；黑白打印下为鲜明实黑粗线。
  - `HVAC-PIPE-RETN`（回水干管 `h1～h8`）：蓝色粗虚线 `HVAC_DASHED`，线宽 `0.50mm`；黑白打印下凭粗虚线即可与供水实线一眼区分，绝不依赖彩色识别。
  - `HVAC-PIPE-RETN-TOTAL`（同程折返总回水管 `Z1`）：青色粗点划线 `HVAC_DASHDOT`，线宽 `0.50mm`，在首层走廊地沟及轴测图底部清晰展现同程式折返回路。
  - `HVAC-BRANCH-SUPP` / `HVAC-BRANCH-RETN`（散热器供回水支管 `DN15`）：中粗实线/虚线 `0.35mm`。
  - `HVAC-RADIATOR`（`TZ4-6-5` 散热器）、`HVAC-VALVE`（温控阀、锁闭阀、自力式平衡阀、自动排气阀、闸阀）、`HVAC-EQUIP`（热力入口、循环水泵、高位膨胀水箱、方形补偿器、固定支架）：全部采用可复用 CAD `BLOCK` 图块与多段线矢量绘制，无任何静态位图充数。

### 2. 中文字体与工程特殊符号防乱码核查
- **可编辑 CAD 原生文字**：全套 5 张图纸共含 **855 处**原生可编辑 `TEXT` / `ATTRIB` / `DIMENSION` 文字实体，**零炸碎轮廓线文字**。
- **双端兼容字体策略**：DXF/DWG 内文字样式（`HVAC_TEXT`、`HVAC_TITLE`、`ARCH_STYLE`）默认绑定国标工程单线字体 `gbenor.shx + gbcbig.shx`（宽度因子 `0.78`，Windows AutoCAD / 天正打开原生美观），在 PDF/PNG 离线渲染与审图阶段自动通过 `resolve_style_font_map` 映射至通过逐字符 `cmap` 校验的 `STHeiti Light.ttc` / `Arial Unicode.ttf`。
- **特殊符号 100% 实测覆盖**：`75/50℃`、`-3.4℃`、`Ve=0.15m³`、`3927.6m²`、`±0.000`、`Δp=21.63kPa`、`λ=0.045W/(m·K)`、`δ=40mm`、`L1～L16`、`700×700×600` 在彩色与黑白打印图及 PDF 中全部清晰锐利，零 `?` 或 `□`。

### 3. 全系统拓扑与数量守恒核查（平面 ↔ 轴测 ↔ 材料表 100% 闭环）
- **立管完整性**：首层、二至四层、五层平面图及系统轴测图均完整绘出 **`L1～L16` 全部 16 组垂直双管立管**（北排办公 `L1～L6`、南排办公 `L7～L12`、东西卫生间 `L13～L16`），变径段（4～5 层 `DN20`、1～3 层 `DN15`）与计算书表 4-2 完全一致。
- **散热器分组与片数守恒**：
  - 首层：`31` 组 / `441` 片（房间 `423` 片 + 走廊 `3×6=18` 片）
  - 二层、三层、四层：每层各 `31` 组 / `389` 片（房间 `371` 片 + 走廊 `3×6=18` 片）
  - 五层：`31` 组 / `441` 片（房间 `423` 片 + 走廊 `3×6=18` 片）
  - 全楼总计：**`95` 处安装节点 = `155` 组（单组 >20 片处分 2 组串联）= `2049` 片**，三张平面图、系统轴测图及 `暖施-05` 表四/表五逐项严格吻合。

---

## 三、首轮自动渲染后的视觉缺陷发现与闭环修复记录

在首次生成全套图纸后，通过执行渲染预览 + 局部高倍率裁切人工与自动联合审图（Section 9.5 闭环），共发现并彻底修复 **5 项真实图面与转换问题**：

| 问题编号 | 首次生成发现的问题 | 根因定位 | 闭环修复措施 | 修复后复核结果 |
| --- | --- | --- | --- | --- |
| `QA-01` | `暖施-01～03` 转换 DWG 时报错 `'DXFLayout' object has no attribute 'dxf'` | 直接在 `2某综合楼_converted.dxf` 上删改实体会残留天正私有 `CLASSES` (`TCH_*`) 与畸形 `ACAD_LAYOUT` 字典，经 `dxf2dwg -> dwg2dxf` 往返后触发 `ezdxf` 布局解析异常 | 新增 `_build_clean_plan_doc_from_base`：在内存中完成天正代理还原后，用 `ezdxf.addons.Importer` 仅将洁净二维图元与引用图块导入全新 `ezdxf.new("R2010", setup=True)` 文档 | **5/5 张图纸全部通过 `AC1032` DWG 生成与结构等价回读校验** |
| `QA-02` | `暖施-01` 西侧热力入口框及 `暖施-03` 高位膨胀水箱压盖左侧 `16800 / 2400 / 7200` 竖向尺寸链 | 西侧设备原定位在 `bx0 - 3800..bx0 - 650`，恰好落入左侧两道竖向建筑尺寸线与 `A～D` 轴号圈区间 | 将两道尺寸链与轴号圈注册为 `SmartLabelPlacer` 强障碍区，并将西侧热力入口与屋顶水箱外移至轴号圈西侧净空区（`bx0 - 9100..bx0 - 5200`），同时统一 `1F` 与 `5F` 供水总立管坐标于 `(bx0+450, y_supp_main)` | 竖向尺寸链、轴号圈与西侧设备 100% 零遮挡、层次清爽 |
| `QA-03` | 平面图中 `L1(DN20)` 与 `[507]16+16片` 贴近，且卫生间散热器标注在黑白打印下与蹲位隔断线重叠 | 立管引出高度（`±780mm`）与散热器内侧标注高度（`±620mm`）过近；未将卫生间 `ARCH-FIXTURE` 洁具块纳入避让场 | 将 `ARCH-FIXTURE` 纳入障碍场，卫生间标注自动移至南外墙外侧净空区（`-1050mm`）配细引线；办公区散热器标注置于 `±800mm`、立管标注置于 `±1850mm`；走廊散热器标注统一置于走廊北墙上方（`+620mm`）；五层坡度标注居中于 4～5 轴柱跨净空 | 彩色与黑白打印下全部文字底景干净，立管与片数间距 >1.0m |
| `QA-04` | `暖施-04` 系统轴测图存在 3 处文字重叠（`g3`/`g7` 与 `方形补偿器`、`h3` 与首层片数）及左侧双竖管文字贴靠 | 45° 正面斜二测下走廊平面（`y=8.4m`）产生 `+27.3mm` 纵向斜移，原 `z=-0.55m` 回水干管投影高度落入首层南排散热器区；补偿器与管段中点重合 | 将首层地沟回水干管/总回水管示意高度下移至 `1F ±0.000` 基准线下方净空带（`z_vis=-1.38m/-1.82m`），补偿器移至跨长 `30%` 处并将标签置于下方，左侧膨胀管左移 `9.5mm` 并错位排布竖向标高说明 | `audit_hvac_drawing_set` 实测 `axonometric` 文字重叠数由 `3` 降至 **`0`** |
| `QA-05` | `暖施-05` 设计说明第 4 条出现 `DN1` / `5` 跨行拆词 | 原固定 42 字符切分未识别连续英文数字工程词元 | 新增 `_wrap_cjk_preserving_ascii` 按中日韩与 ASCII 视觉字宽切分并完整保留 `DN15`、`GB 50736-2012`、`-3.4℃` 等词元 | 说明与审查记录排版整齐美观，无任何断词或越界 |
