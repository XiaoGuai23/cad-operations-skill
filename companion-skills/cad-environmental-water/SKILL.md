---
name: cad-environmental-water
description: Draft or review wastewater treatment plant (WWTP) drawings and run basin storm simulations. 用于污水处理厂水力及污泥高程图、厂区给排水管综碰撞审查与自动避让、检查井坐标表、管底标高优化、阀门井大样、暴雨溢流与调蓄分析。
---

# 污水厂制图与复核

**正式出图前询问时间。** 每次新发起的 DWG / DXF 出图或正式修订，先在聊天里合并询问本次图纸的创建时间与累计绘制时长，等用户回答后再出图。两项可分别指定或选自动，未说明时区按本机时间。只问本次尚未说明的项，不沿用上次的值。多图可一次分图询问。同一任务的试绘、检查、重试和预览不重复问。

把此次回答用于当前出图任务。CLI 用 `--created-at "YYYY-MM-DD HH:MM:SS"`（可带 `+08:00`）和 `--drawing-duration "H:MM:SS"`，自动的单项可省略，全自动用 `--auto-time`。Python 用 `from cad_skill_core.drawing_time import drawing_time` 和 `with drawing_time(created_at=..., drawing_duration=...):` 包住该次出图，自动项传 `None`。自定义时用 `cad-skill drawing-time 成品.dwg` 加相同时间参数核对实际文件。

先区分已有图纸和新方案。已有 DXF 或 DWG 需局部改管、改井或改标注时，按 [存量图修订与验收](../cad-revision-and-acceptance/SKILL.md) 建立基线、圈定对象、对照改前改后。给定参数从零出图或做方案比较时，按下表选择模式。室内热水供暖和天正建筑底图转到 [暖通](../cad-hvac-heating/SKILL.md)。

## 选择任务

运行 `cad-skill generate-wwtp --mode <模式> --spec <项目.json> --json`。前四种出图模式还需要 `--out <目录>`。MCP 使用 `cad_generate_wwtp`，HTTP 使用 `POST /api/v1/environmental/generate`，两者都把模式中的短横线换成下划线，并把项目参数放在 `spec` 中。

| 目标 | CLI 模式 | 重点核对 |
| --- | --- | --- |
| 水力与污泥流程高程图 | `hydraulic-profile`（默认） | [高程参数样例](../../examples/wwtp_hydraulic_spec.json)中的规模、工艺单元、水位、池底、提升点与受纳洪水位。输出 DXF、PNG 和水力审查报告。 |
| 厂区管综平面与检查井表 | `yard-piping` | [管综样例](../../examples/wwtp_yard_spec.json)中的构筑物、管线起终点、管底标高与管径。将图上 `CLASH` 层编号与 `clash_audit.issues[].marker` 对照。 |
| 绕开障碍物并复核 | `auto-route-yard` | 比较 `before_clash_count`、`after_clash_count`、新增弯井和 `resolved_pipes`，核对端点与坡度后再采用方案。 |
| 阀门井平剖面 | `valve-vault` | 用 `--dn-mm 800` 指定公称直径。MCP 和 HTTP 使用顶层 `dn_mm`。 |
| 求解管底标高 | `lp-inverts` | 检查覆土上下限、固定端点标高、坡度及交叉关系。只有求解通过的表格才能作为优化结果引用。 |
| 暴雨调蓄演算 | `storm-routing` | 输入进水过程 `inflow_m3_s`、外水位 `receiving_stage_m` 和时间步长 `time_step_min`。分别报告首次溢流和超高不足的池体。 |
| 比较调蓄和排放方案 | `optimize-storm` | 核对暴雨、潮位及候选方案边界。无可行方案时说明限制条件，区分备选结果与可行设计。 |

## 从碰撞审查到避让建议

用同一份管综参数分别运行两次，保留两张图。样例故意让 DN500 污水管穿过水池。第一次应返回 1，并在图上标记 C01。第二次从原端点绕行，检查两端井位和复核结果。

```sh
cad-skill generate-wwtp --mode yard-piping --spec examples/wwtp_yard_spec.json --out output/before --json
cad-skill generate-wwtp --mode auto-route-yard --spec examples/wwtp_yard_spec.json --out output/proposal --json
```

- 坐标、管底标高和池体尺寸用米，公称直径 `dn_mm` 用毫米。矩形水池以左下角为基点。每段管线要有唯一编号，按流向填写 `x1_m/y1_m/z1_invert_m` 和 `x2_m/y2_m/z2_invert_m`。
- 保持两端平面坐标时设 `preserve_endpoint_xy: true`。若标高也固定，设 `elevation_solver: "lp"`，在管段填写 `fixed_z1_m`、`fixed_z2_m`。无法满足条件时保留问题清单，避免替用户放宽约束。
- 模板参数仅供演示。项目交付应标明未确认的水位、覆土、净距或降雨边界。水位显示精度可按[项目偏好](../../references/learning-and-preferences.md)复用，单图要求可用 `--notes "这次水位保留三位小数"`，不改变输入水位。

## 判断结果

- 分开报告稳态校核 `steady_state_status` 和交付包 `status`。出现 `failed`、`partial`、`infeasible` 或 `pending_confirmation` 时列出原因，生成的图仅供复核。
- 演算完成仍可能发生溢流或超高不足。查看 `overall_passed`、`first_overflow` 和 `freeboard_warnings`。串联池体演算的适用范围限于给定边界。全城排水管网、地表积水和节点回水问题需另建水动力模型。
