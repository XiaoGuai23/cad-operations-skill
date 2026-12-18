# 在已有 CAD 上执行可核验的局部修订

`inventory` 读取现有 DXF 的文件哈希、单位、模型空间句柄、稳定 ID 与关键几何；
`revise` 执行绑定该文件的 JSON 修改计划。每步保存、重开并检查，全部通过后才向新目录
发布 `drawing.dxf`、`revision-plan.json`、`revision-report.json`。源文件不被覆盖。
这套工具补充现有 CAD 原生编辑路径，不需要把已有图纸重建为 `DrawingSpec`。

新增 `delete_entities`、`replace_outline`、`dimension_remeasure`、`dimension_drive` 也由同一修订工作流执行，
其严格字段、分段后追踪和保存核验见 [常用修改](edit-operations.md)。
用 `python -m cad_skill_core operations --json` 查看当前支持的操作，不猜接口。

## 使用入口

### 两版比图与修订验收

先保留原件，使用 `cad-skill vector-diff before.dxf after.dxf --json` 或 `cad_vector_diff` 读取两份 DXF。HTTP 入口是 `POST /api/v1/tasks/vector-diff`，参数为 `before_dxf_path`、`after_dxf_path` 和可选的 `tolerance`（默认 0.0001，图纸坐标单位，须大于 0 且不超过 1）。结果中的原始增删改和句柄供追溯，`geometry_comparison` 另列原坐标下的几何、文字、尺寸、图层与布局差异。换号候选、重叠对象和不支持的图元须人工复核。

若两版整体移动，可另加 `--include-registration` 或 `include_registration=true`。在 `registration_evidence` 查看平移、旋转、比例、地标和剩余差异。限单位一致的小型平面图，每份不超过 2 MiB，模型空间最多 64 个对象。保留原图和原始差异，配准结果仅供复核，不扩大改图范围。

- 句柄集合稳定时，至少需要 4 个分布充分的地标，支持等比缩放。检查完整地标和拟合后保留的地标，遇到对称歧义时停止估计。
- 两版对象全部换号且发生整体平移或旋转时，`rigid_geometry_candidates` 可提供 `handle_pairs` 供人工核对。要求对象数量相等，至少有 6 个可比的圆心、弧心或直线中点，距离关系足以唯一对应。除一处圆心小幅移动或半径改变外，其余模型对象均需与变换后的原图对应。保留严格比图中整批新增和删除的记录。
- 部分换号、增删数量不等、对应不唯一或资料不全时，变换估计为 `pending_confirmation`。仅换号且几何未变时，直接查看 `geometry_comparison.reidentified` 的原坐标匹配候选。

用 `cad_inventory_dxf` 筛选时，区域命中表示候选包围框相交。例如圆心附近的小窗口仍可能命中空心圆。弧段、样条、文字或嵌套块请再按几何复核。复杂多行文字、未解析外参等边界不确定的对象保留为候选，查看 `region_review` 的数量和示例句柄。候选不授予改图权限。

同一工作区重复读取已授权的文件时，分页与区域查询可以复用一份最多 32 MiB 的只读清单。每次重新检查文件访问范围和内容，原文件、单位或检查限额有变化时会重新核对。外参、缺块或清单超限时不保留索引。换版后重新选取句柄。

修订预演返回当次基线的 `baseline_sha256`。回放前核对版本，若同时传入 `expected_sha256`，两者都须与原图相符。预选列表约束对象选择，`authorized_handles` 和 `planned_additions` 列出计划内原对象与新增对象的类型、图层和数量。同步尺寸、填充等关联变化须在执行前纳入计划。检查 `unresolved_layer_linetypes`，旧图若引用缺失的线型定义，需要另行确认显示效果。

使用结构化修订 `cad_apply_revision_ir` 或 `POST /api/v1/tasks/revise-ir` 时，回放须传回完整的预演 `ir`，包括可选的 `replay_context`。它记录框选、候选顺序、已解析的目标句柄与孔心。执行时会在基线上重新解析，选区或孔心不一致、指定参考孔已删除时停止。旧预演若未保存选区，请携带原选区和候选重新预演。

传统 `cad-skill revise --dry-run` 和 `cad_revise_dxf` 使用基于 JSON 文件的修订计划。`cad_revise_dxf` 的预演记录位于 `revision_result`，请核对其中的 `baseline_sha256` 和 `authorized_handles`，继续沿用原计划格式。

结构化修订和自然语言修订使用新输出路径。红线流程逐步重读，失败步骤保留复核记录。已有同名终稿时选择另一个输出位置。使用修订任务的 `task_id` 调用 `cad_run_acceptance` 或统一评分会核对原图、修订副本和记录的范围。传入更窄授权可再限制允许的变更。验收时不要用实际差异填充授权清单。

### 双栏差异复核图

用 `cad-skill review before.dxf after.dxf --out review-001 --pdf --json` 生成一份审图副本。输出目录须为新目录。可以重复使用 `--box xmin ymin xmax ymax` 指定最多 30 个窗口。MCP 使用 `cad_preview_and_diff` 并传入 `dxf_path`、`after_dxf_path` 和 `pdf=true`，HTTP 对应 `POST /api/v1/tasks/diff`。多窗口使用 `regions`，顺序与提交时一致。

- 每个窗口左右两侧使用原图坐标和相同比例。`comparison.pdf` 列出编号、句柄、图层、旧新值和页码。跨窗口移动时，按页码查看对应位置。`before.pdf` 和 `after.pdf` 保留未加框的局部图。没有模型空间窗口时只输出复核摘要。
- 若有换号候选，可在 PDF 的对应表核对新旧句柄，点击带链接的页码定位两侧对象。JSON 中的 `review_pdf.candidate_pairs` 保存候选配对。配对不能代替改图授权，仍须复核原始增删记录。
- `review-report.json` 记录原件摘要、窗口范围、图元清单、结构差异及 PDF 哈希。PDF 模式会附上独立的变换估计。变换只用于解释整体移动，红框及原始比较仍在各自的原坐标。已截断、不能唯一匹配、图纸空间变化或未覆盖对象请回原图复核。
- 复核图供人工审阅，不应作为改图指令或交付合格证明。图纸单位不一致时，先确认换算关系。缺少字形证据时核对 `--font-map` 与使用的字库。未指定 `--pdf` 时仍输出原有 HTML、PNG 和 JSON。

### 旧版 R12 图纸的局部修订

- 先用 `inventory` 读取基准。AC1009 文件可能不保存句柄，读取器会临时分配。修订副本会启用 `$HANDLING` 并写入这些句柄。换了底图须重新盘点、核对单位和授权范围。单位为 `unitless` 时不推断毫米比例。
- 盘点审计和修订均使用独立对象。对比只归一化 R12 在加载时分配的模型空间所属记录号。端点、文字、图层、扩展数据及被增删的实体仍参与核对。
- 对 R12 的 `TEXT`、`ATTRIB`、`ATTDEF` 读取可打印的非 ASCII Unicode 转义。写回时保留原代码页，无法表示的字符使用 DXF 的 `\U+hhhh` 转义，补充平面字符使用 UTF-16 代理对。输入中原有的双反斜线字面量保持原样。字符紧跟反斜线导致转义含义不明确时停止写入，需复核原始文字。
- 修改后重开输出副本，按授权句柄复核其余实体，再核对实际出图字体与符号。读回相同字符不能证明客户端字体可显示该字符。

### 命令行

在本仓库根目录安装到所选 `Python >=3.11`（3.11 或 3.12+）环境：`python -m pip install -e .`。
随后可从任意工作目录使用 `cad-skill`，或使用同一环境的模块入口：

```text
python -m cad_skill_core inventory BASELINE.dxf --json
python -m cad_skill_core revise BASELINE.dxf PLAN.json --out NEW_OUTPUT --dry-run --json
python -m cad_skill_core revise BASELINE.dxf PLAN.json --out NEW_OUTPUT --json
```

`--dry-run` 在临时副本上真实执行和核验，不发布输出。正式执行只接受新目录，或完全匹配
基准／计划／结果哈希的既有成功目录；后者返回 `reused: true`，不会再次累计移动。
失败时不发布半成品。修图前仍须判断基准与用户批注的版本关系，不能仅取时间最新的文件。

## 从批注到明确条件

工具不猜测自由文本的零件、方向或工程数值。先根据 CAD 和批注确认对象，再登记条件。
选择器只能是 `{"handle":"2F"}` 或 `{"id":"screw.top"}`；句柄来自当前文件，稳定 ID
来自实体 `CAD_SKILL_ID` XDATA。查不到、重复或有歧义会失败，不能用“最近对象”替代。

| 用户要求 | 操作及需要明确的条件 |
|---|---|
| 与左边平齐 | `align`：目标集合 `targets`、`anchor`，加 `reference` 与 `reference_anchor`，或明确 `coordinate`；可设 `offset` |
| 下移至接触下边缘 | `contact`：明确两个有限直边及其 `min_y/max_y` 等边界，偏移必须为零；工具检查真实边段重叠，不只比较包围框 |
| 底部不动，头部向上延伸 | `resize_fixed_edge`：`axis: "y"`、`fixed: "min"`、最终 `size`；只改变外侧移动边界，中间顶点和固定边保持 |
| 恢复原长 | `set_length`：明确 LINE、从实际旧版核定的 `length`、固定 `start` 或 `end`；不从截图猜长度 |
| 尺寸线外移 | `dimension_move`：原生尺寸 `target` 与位于新尺寸线的 `position: [x,y]`；测量原点和文字语义保持 |
| 尺寸文字联动移动 | `dimension_text_mode`：原生尺寸 `target`，`mode` 为 0、1 或 2；0 随文字移动尺寸线，1 加引线，2 自由文字位置；交互仍须原生 CAD 抽查 |
| 移动引线文字，箭头不动 | `leader_move`：原生 MULTILEADER 与文字新位置；箭头目标和已有折点保持 |
| 把分开的说明与引线连起来 | `link_callout`：明确 TEXT/MTEXT、连接的 `lines` 和 `arrow_target`；仅 LINE 链时必须提供 `arrow_name`、`arrow_size` |
| 交点处分段，剖面线除外 | `split_intersections`：显式目标或省略以检查全部可支持轮廓；必须放在计划最后，保留 HATCH 和原生标注 |

`anchor` 可为 `min_x/max_x/center_x/min_y/max_y/center_y`。
接触要求存在长度超过容差的边段重叠，不把一个孤立相切点视为边接触。
`resize_fixed_edge` 的 `size` 是沿该轴的最终跨度，不是增加量。
标注的 `position` 为 WCS XY 坐标。引线链接保留完整数量、直径、公差和文字样式；
不会把第一个数字替换为测量占位符。已有 LEADER 的箭头形状、比例和禁用状态可继承。

## 计划与续作

```json
{
  "schema": "cad-revision/v1",
  "baseline_sha256": "填写 inventory 返回的实际 SHA-256",
  "units": "mm",
  "tolerance": 0.0000001,
  "operations": [
    {
      "id": "comment-1",
      "comment": "底部不动，头部延伸至已核定高度",
      "type": "resize_fixed_edge",
      "targets": [{"id": "screw.head"}],
      "axis": "y",
      "fixed": "min",
      "size": 9
    }
  ],
  "checks": []
}
```

上例仅展示字段；`size`、对象 ID 和容差都必须按实际任务确定。
单位只接受 `unitless/in/ft/mm/cm/m`，须与 `$INSUNITS` 一致，工具不自动换算。
每项 `id` 唯一，`comment/source` 可记录依据。后续要求确实取代同计划前项时才填写
`supersedes: ["较早操作 ID"]`；否则原要求继续核验。`checks` 用于额外的最终条件，
字段是可检查的几何或标注操作，不带 `id/comment` 元信息。
分段会生成新句柄和子 ID；后续轮次用报告中的 `mapping/source_ids` 重新定位，
不能继续套用已删除父实体的句柄。最终 `checks` 一般不能引用被分段删除的实体；
与本次 `replace_outline` 完全相同的检查可绑定已核验的最终子段证据，详见常用修改文档。

完整可执行样例在 [examples/revision-tools](../examples/revision-tools/README.md)。
它生成输入副本和匹配哈希的计划，覆盖全部操作，不使用用户交付图纸。

## 支持边界与验收

- `inventory` / `revise` 底层算子面向 DXF 模型空间做确定性读写（直接向 `revise` 子命令传 `.dwg` 需先转成 `.dxf` 工作副本）；但上层工作流完整支持 `.dwg ↔ .dxf`（`AC1015`–`AC1032`）双向转换闭环：Web Studio（`/studio`）、`/api/v1/uploads` 及 `convert_dwg_to_dxf` / `convert_dxf_to_dwg_verified` 可调用本机受信任 AutoCAD/中望/浩辰、ODA File Converter 或 `cad-skill setup-dwg` 免安装配置的开源 LibreDWG 自动完成导入转换与重导出后的结构回读核验（见 [本机 CAD 与 DWG 转换环境](local-cad-environment.md)）。确需原生动态块关联或正式签章级 DWG/PDF 交付时，配合 `cad-skill acceptance --tier delivery` 执行四项交付证据核验。
- 对齐支持平面 LINE、零宽且无弧段 LWPOLYLINE、ARC、CIRCLE；接触和固定边延伸要求
  真实直线边界；恢复长度只支持 LINE。非平面、非标准挤出、厚度或不支持的宽度／弧段拒绝。
- 分段支持可表达的平面直线、圆弧、圆和零宽多段线（含弧段），处理交叉、T 接点、相切和
  重合端点。保留属性、记录源到子段映射，核对空间覆盖与残余交点。
  默认扫描发现不支持的轮廓返回不完整结果，文件工作流不会把它发布为成功；显式选中不支持
  对象则在修改前拒绝。`include_annotation_intersections: true` 可只读原生标注显示几何作切点参考。
- 原生标注编辑目前面向 XY 平面的线性／对齐 DIMENSION 和 MTEXT 内容的 MULTILEADER。
  不支持的尺寸类型、斜伸线、手动放置尺寸文字、断开的引线链等会拒绝；不要以拆散或普通块替代。
  链接时若源文字或引线携带无法保留的自定义 XDATA、扩展字典、反应器等附加记录，会先拒绝转换，
  不会删除记录后报告成功。最终检查同样拒绝未知字段和缺失的位置参数。
- 修改核验检查对象类型、测量／文字／箭头目标、选定几何关系、分段覆盖和未授权模型空间变化。
  它不自动修复相邻填充，不证明几何关联、不证明全部布局或第三方对象可无损往返，
  也不替代工程设计验证。报告 `native_interaction_tested: false` 如实保留。
- 原生 DIMENSION 的匿名显示块属于尺寸内部结构，不等于把整条标注打成普通 INSERT。
  有夹点移动要求时，在独立副本中抽查实际操作；最终 CAD 重开检查与 PDF 局部外观检查仍须完成。
- 本命令只发布 DXF 和证据 JSON。DWG／PDF 用现有 AutoCAD 导出边界从此次结果生成并核对，
  不能用旧 PDF 配新 CAD，不能把 `status: passed` 等同于所有请求格式已交付。
