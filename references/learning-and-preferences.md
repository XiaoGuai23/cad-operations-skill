# 项目偏好学习、单图例外与改图经验迁移规范

本文档定义 CAD Skill 学习与复用能力的落地契约：**用户纠正一次后，下一张同类图少改一次；本次任务有明确要求时，严格按本次要求出图且不污染长期记忆。** 所有验收均以重新打开落盘 `.dxf` 的实测几何与标注为准。

---

## 1. 反馈作用域识别与样图内容去重

用 `learn-template` 或 `learn_standard_from_dxf` 识别 DXF 图框时，模型空间的图幅、页边距、字高与标题栏尺寸按图形单位换算成毫米。以 0.594 × 0.420 米绘制的 A2 图框与 594 × 420 毫米图框应得到相同的纸面尺寸。中文“图框”“标题栏”与英文 FRAME、TITLE 等图层可提供边框证据。只有零件外轮廓时，请另给图框样图。

单位不明时保留默认长度设置。旧模板若标为米、闭合图框却精确匹配以毫米表示的标准纸幅，程序会提示单位冲突，并将该模板暂按毫米解析。采用模板前核对原图单位、纸幅和保护区。

教学入口（`preferences teach` / `cad_manage_preferences`）与局部改图入口（`cad_revise_by_nl`）按语义自动区分三类反馈范围：

| 用户反馈示例 | 识别范围 | 本次处理 | 后续复用策略 |
| :--- | :--- | :--- | :--- |
| 「这张法兰的引线改到左边。」 / 「这张合并标注。」 | `single_drawing`（单图临时） | 修改当前图或覆盖当前规约，重开 DXF 核验 | **不写入** `.cad-memory/project-preferences.json`，仅保留在本轮修订记录或任务归因中 |
| 「以后这个项目的法兰，引线统一放右边。」 / 「本项目法兰孔组分开标节圆。」 | `project`（项目长期） | 记录用户原话、零件族与偏好值，状态标为 `confirmed` | 同项目新同类零件自动采用；若新任务显式要求相反方式，单次覆盖且不改动项目记忆 |
| 「以后我点一个孔就只改一个。」 / 「以后点一个安装孔默认整组一起改。」 | `project`（项目选区习惯） | 写入 `hole_revision_scope`（`picked_only` / `same_bolt_circle`），绝不保存具体孔径数值 | 新图模糊点选 1 个孔时首次预览直接按已学范围高亮；显式说「这次把同组安装孔都改到 Ø15」时按整组执行且排除异节圆干扰孔 |
| 「以后本项目污水厂高程图水位标注统一保留两位小数。」 | `project`（跨专业高程精度） | 写入 `wwtp_water_level_decimals = 2` | 同项目新污水厂高程图自动格式化为 `+5.10` / `±0.00`，各构筑物实际水位严格取自当次输入 |
| 「参考这张法兰图，学一下孔组标注。」 | 样图习惯提取（`learn-sample`） | 只读提取孔组标注方式与引线侧向（绝不复制样图尺寸数值） | 记录样图文件名与 `SHA-256`；**同一份样图改名或复制后再导入仅计为 1 份证据**，满 2 份独立样图或人工确认后晋升 `confirmed` |

### 透明归因（`preference_resolution`）

每次编译 `DrawingSpec`（`compile-spec` / `cad_compile_spec`）时，`geometry.parameters.preference_resolution` 与 `validation.assumptions` 会明确记录：
- `applied_preferences`：本次采用了哪条已确认的项目偏好及来源样图/指令；
- `overridden_preferences`：哪条项目偏好被本次任务的明确要求（如「这张合并标注」）临时覆盖；
- `explicit_task_requirements`：本次任务显式指定的标注或引线侧向要求。

---

## 2. 修图经验迁移与双图验证晋升（`.cad-memory/regressions`）

代表性改图纠错（例如：**将孔组改为合并标注 `N×⌀d 均布于⌀PCD` 后，图面残留旧的独立节圆直径 `DIMENSION` 或误删 `CENTER` 节圆几何**）通过回归案例库沉淀三项可迁移信息：

1. **出错条件（`error_condition`）**：按 `part_family` + `operation_type`（如 `flange` + `merge_hole_pcd_callout`）标记触发场景；
2. **修复动作（`remediation_step`）**：更新合并标注文本的同时清理关联同一节圆的独立 `DIMENSION`，保留 `CENTER` 节圆几何；
3. **无参物理核验（`transferable_checks`）**：不绑定原图句柄、孔数或孔径数值，重开 DXF 自动核验：
   - `no_duplicate_pcd_dimension`：核验合并标注与实测孔数/孔径/节圆一致，且不存在残留独立节圆 `DIMENSION`；
   - `pitch_circle_geometry_preserved`：核验 `CENTER` 图层节圆圆及 `OUTLINE` 均布孔组完整保留；
   - `leader_side_matches`：核验径向标注/引线相对所属视图轮廓中心位于指定侧（`left` / `right`）；
   - `resized_circle_dimensions_synced`：局部改圆孔（含二次不等径混合孔组如 `[18, 12, 12, 12] -> 16`）后重开 DXF，逐一核验目标圆孔直径、零圆心漂移、关联直径/半径 `DIMENSION` 实测值与文字同步以及未选孔零误改。

### 选区纠偏与撤销账本（`.cad-memory/selection-feedback.jsonl`）

Studio 与 `cad_revise_by_nl` 在局部改图时完整保留：
- `original_prompt`（用户原始输入，不被界面改写覆盖）、`picked_handles`（原始框选/点选）、`proposed_handles`（系统首次建议范围）、`confirmed_handles`（用户最终确认范围）、`manual_adjustment_count`（人工增删选次数）与 `undone`（是否点击撤销）；
- 单次取消勾选（如 4 孔只留 1 孔）默认记为 `single_drawing`，不写入长期偏好；若当轮改图随后被用户点击「撤销」，账本自动标记 `undone = true` 并将该轮写入的偏好降级为 `candidate`，防止误操作沉淀为项目习惯。
- **多零件图纸孔组归属与防偏见保护**：同一张图纸含多个相似零件（如左右双法兰、换位或任意角度旋转法兰、同底板双安装孔阵）且共用同一孔图层时，系统从所点孔或所点法兰轮廓出发，结合局部包络轮廓、`CENTER` 节圆与圆周等角排布唯一锁定所属零件孔组（画布 `#scopeChoices` 与后端 `propose-scope` / `nl_revise` 共用同一份 `candidate_group_handles`）。若历史或外部调用出现跨零件冗余选孔被人工剔除，账本标记 `correction_category = "cross_part_attribution_fix"`，绝不误学为「偏爱左侧」或单孔偏好。

### 双图验证晋升门禁（`recorded` → `promoted`）

新记录的回归案例初始为 `recorded` 状态。必须通过双图验证（`run-regressions --promote-case <id> --transfer-dxf <other.dxf>` 或 MCP `cad_manage_regressions(action="promote")`）才会晋升为 `promoted`：
1. 在原案例 `baseline.dxf` 上回放通过（若附带 `faulty.dxf`，还须证明检查项能拦截该错图）；
2. 在一张**哈希、孔数/孔径及图元句柄均不相同**的同类新图上执行改图并重开 DXF 通过全部 `transferable_checks`；
3. 晋升后，后续同工作区内的同类局部改图会自动加载并执行 `promoted` 检查项（记录于返回结果的 `applied_experience_checks`）。

---

## 3. 成对出图验收与连续三步交付标准

使用未参与学习的测试图纸集，分别在关闭记忆（`memory_off`）与开启记忆（`memory_on`）下成对出图并重开 `.dxf` 统计剩余人工纠错次数：

```bash
PYTHONPATH=runtime/cad-2d-skill/src python -B -m cad_skill_core.cli preferences evaluate --out output/learning-eval --json
```

成对验收同时强制检查四项指标：
1. **同项目同类图正确复用**（`same_project_reused`）；
2. **单图例外得到执行且不污染记忆**（`single_drawing_exception_honored`）；
3. **其他项目完全不受影响**（`other_project_isolated`）；
4. **孔数、孔径与节圆同本次输入完全一致**（`geometry_parameters_exact`）。
