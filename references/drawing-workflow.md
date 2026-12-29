# 绘图、复核和正式交付

本流程适用于 2.18.1 的二维出图和文件验收。机械任务可从 DrawingSpec 开始。电气、建筑、暖通、道路桥梁和给排水沿用各自的绘制入口与专业规则，再对要交付的文件运行统一验收。机械零件的壁厚和三视图要求有适用范围。

## 选定本次安装

Windows 整合包默认位于当前用户的本地应用目录。在 PowerShell 或调用方脚本中，沿用本次已核准的绝对安装根 `$cadHome`。只有未指定时才选默认安装。使用独立副本或在不同用户目录的沙箱内运行时，应先明确设置 `$cadHome`。已完成下列核验时直接使用本次的 `$cad`，无需重新选目录。

```powershell
if (-not (Test-Path -LiteralPath Variable:cadHome)) {
    if ($env:CAD_SKILL_SANDBOX -eq '1' -or -not $env:LOCALAPPDATA) { throw '请先指定本次核准的安装根目录' }
    $cadHome = Join-Path $env:LOCALAPPDATA 'CAD-Skill'
}
if ([string]$cadHome -notmatch '^[A-Za-z]:[\\/]') { throw '需要使用已核准的本地绝对目录' }
$cad = Join-Path $cadHome 'cad-skill.exe'
$cadInfo = & $cad --runtime-info | ConvertFrom-Json -ErrorAction Stop
if ($LASTEXITCODE -ne 0 -or $cadInfo.command -ne $cad -or
    $cadInfo.bundle_id -ne 'CAD-Skill-2.18.1-Win64' -or $cadInfo.version -ne '2.18.1' -or
    $cadInfo.active -notmatch '^r[0-9a-f]{12}$' -or
    $cadInfo.runtime -ne (Join-Path $cadHome "v\$($cadInfo.active)") -or
    $cadInfo.python_isolated -ne $true -or
    $cadInfo.python -ne (Join-Path $cadInfo.runtime 'py\python.exe') -or
    $cadInfo.core -ne (Join-Path $cadInfo.runtime 'py\pkgs\cad_skill_core\__init__.py')) {
    throw '本次安装、版本或私有解释器不匹配，已停止'
}
```

`--runtime-info` 仅读取所选整合包。若核验失败，保留原图和工作目录，先修复选定入口。不自动切换到其他目录、旧整合包或系统 Python。仅在要检查用户注册、客户端、命令解析和转换工具时，另用 `& $cad --doctor --json`。需要专用命令窗口时打开同一根目录的 `CAD Shell.exe`。不需要卸载旧 Python、修改系统 PATH 或替换 CAD 文件。

## 整图转绘

把原始文件保留在 `job\input`。先查看实际页面，使用已核实的启动器从原件提取每个相关页。支持 PDF 和 PPTX，页码从 1 开始。每次指定新的输出目录。

```powershell
& $cad trace-reference ".\job\input\法兰.pdf" 1 ".\job\work\第1页" --json
Get-FileHash -LiteralPath ".\job\input\法兰.pdf" -Algorithm SHA256
```

`draft.dxf` 使用纸面毫米。`VECTOR` 是矢量图形，`DASHED_SOURCE` 是源虚线，`SCAN_ESTIMATE` 是扫描中心线估计。`review.json` 记录原件和草稿摘要、页码、图层及警告。`no_geometry` 表示未得到可复核轮廓。`needs_visual_review` 表示已生成草稿。两个状态都不可直接交付。虚线、细小圆、遮挡和带文字的扫描件要逐项复核。扫描估算不会自动生成原生标注。

整图重建须从原件独立编制 `input/reconstruction.json`。示例中的摘要须替换为原件真实的小写 SHA-256，视图键和数量按本次图纸填写。使用 `p. 1`、`第 1 页` 或 `1,3-5` 等页码。模板借用、仅参考风格或局部修改无需这份整图清单。

```json
{
  "source": "法兰.pdf",
  "sha256": "<64 lowercase hex characters>",
  "location": "p. 1",
  "visual_review": "pending",
  "views": ["front", "left"],
  "section_labels": ["A-A"],
  "minimum_dimensions": 6,
  "unresolved": ["复核 A-A 剖视和隐藏线"]
}
```

在 `drawing-spec.json` 设置 `geometry.parameters.reference_redraw` 为 `true`，按实际视图填写 `requirements.views` 和 `geometry.view_entity_indices`。先依据已知尺寸校准模型比例，再按原件重建文字、轮廓、剖视和原生尺寸。逐项确认后才将 `visual_review` 改为 `reviewed` 并清空 `unresolved`。不要把生成图反制为原件。核验失败应补图或更正输入，不得删除要求。

检查会绑定原件和清单、验证页码及视图映射、核对模型空间顶层尺寸下限和剖视标记。程序无法仅凭数量证明所有轮廓、配合、文字、嵌套块和尺寸值均与原件一致，仍需叠图复核。带有转绘草稿标记的副本即使改名也会被拦截。

## 一张图的处理顺序

1. 保留原图、图框、批准的尺寸基准和项目规则。把机械规约放在任务的 `input/drawing-spec.json` 或 `work/drawing-spec.json`，只保留一个权威版本。`validate-spec` 和实际生成都会核验就绪状态、缺失项、冲突及待确认的配合参数。
2. `run` 调用 `run_task`，按规约绘制 DXF、布置视图、生成标注、检查成图和记录实际调用。默认离线生成的工作副本可以显示 `partial`。`output/audit.json`、`audit-report.md` 和 `pipeline-owned.json` 同图纸一起保留。重跑时已有文件保持不变，按本次返回的路径选图。
3. 对最终文件检查来源、规约、结构和尺寸，执行与 `score-drawing` 相同的评分。有参考映射时实际调用 `compare-reference` 使用的比较器。评分和轻量检查均不授权交付。
4. `acceptance --tier delivery` 复核所有适用要求。必检项通过后才发布正式文件。检查报告**顶层**的 `tier=delivery`、`status=passed` 和 `delivery_allowed=true`。应保留与文件匹配的报告和转换证据。改动图纸、规约、样图、项目规则或审批记录后要重新验收。

示例使用新建任务 `job`，假设已有完整的输入文件。每步成功后再执行下一步。命令适用于 PowerShell。

```powershell
& $cad validate-spec .\job\input\drawing-spec.json --json
& $cad run .\job --no-autocad --json
& $cad acceptance .\job\output\drawing.dxf --tier delivery --driver opensource --delivery-dir .\job\release --out .\job\acceptance.json --json
```

`incomplete`、`blocked`、`failed`、`pending_confirmation` 都会阻止正式交付。`schematic_only` 可以生成供核对的草图。不能用 `--allow-pending` 强行通过正式验收。修复时保留必要特征、视图、尺寸、配合、公差和门槛，回到原始需求处理缺失和冲突。

## 外部图纸和箱体检查

正式验收会重新打开磁盘上的 DXF。预览中临时修正的图元不会代替原文件。三维投影导出的 `projected_2d.dxf` 需要与同目录的 `hlr_task` 一起保留。系统核对原工作图、投影副本、规约快照和审计记录后才能确认来源。离开原任务的副本按外部文件重新核查。

外部 Python、ezdxf 或其他 CAD 生成的图纸记作 `external`。相邻的自述 JSON、库写入字段和文件名不能证明来自受控任务。请将原始规约放在目标 DXF 同目录的 `drawing-spec.json`，或保留完整任务目录。原任务丢失审计或已绑定输入发生变化时，先恢复完整记录或按核定的输入重新出图。用 `--frame`、`--dimension-baseline` 和 `--baseline` 指定适用的原件。

减速器箱体按原规约检查结构、原生尺寸、图框、几何异常、碰撞和三视图投影。已有图纸也可以在规约里提供 `sheet_contract`。示例仅展示字段，实际视图需要填入真实图元句柄，特征坐标使用目标图纸坐标。

```json
{
  "validation": {"readiness": "fit_ready"},
  "project": {"name": "减速器箱体", "drawing_type": "part"},
  "sheet_contract": {
    "minimum_dimensions": 9,
    "minimum_score": 80,
    "required_measurements": [176, 72, 112, 36, 26],
    "views": {"front": ["A1", "A2"], "top": ["B1"], "left": ["C1"]},
    "features": [{"id": "bearing-1", "kind": "circle", "center": [85, 100], "diameter": 36}]
  }
}
```

完整的新绘 DrawingSpec 把附加约束放在 `geometry.parameters.sheet_contract`。已知的零件特征和尺寸必须有可验证依据。无法核实某个孔、轮廓或标注时，保留问题清单。二维投影筛查不能证明三维各深度都满足制造要求。

## 参考图和证据

- 将 `reference-map.json` 与 `reference.dxf` 放在规约旁。没有规约时放在目标旁。也可用 `geometry.parameters.reference_comparison` 指定同目录的 `mapping`、`reference`、`approval` 文件名。自动复核使用同目录的本地字体文件。未提供映射时明确记录 `not_applicable`。
- 参考图参数超出公差时先修图。需要人工确认时，审批文件须记录 `status=approved`、非空 `reviewer`，以及与当前图、参考图和映射分别匹配的 `current_sha256`、`reference_sha256` 和 `mapping_sha256`。审批只用于对应的视觉复核。
- `convert` 和独立导出生成工作副本。Windows 包优先使用 LibreDWG，必要时尝试备用命令和独立的 ACadSharp，记录程序退出状态、回读路径和核对结果。开源回读与商业 CAD 实测分别报告。要求签名可信的原生 CAD 时，只有在指定驱动上真实回读成功才能报告该项通过。
- 受控出图在任务内保存调用顺序、文件摘要和结果。个人目录 `~/.cad-operations/evidence` 保留本地校验密钥、工作副本摘要和来源索引。独立文件导出记录操作、版本、时间和摘要。收据用于本机一致性检查，不能证明第三方身份。跨机器或账户时重新验收。不要提交密钥、客户图纸或含本机路径的报告。

## 重跑和修正

第一次读取有效结构的规约时，即使因未就绪而未出图，也会保留原任务的尺寸、孔槽、视图和最低验收要求。正式验收还保留项目规则、图框、基线和样图比对要求。指定的齿轮剖视数量、跨图配合、审图批注、几何断言和视觉检查也随任务保留。

同一任务的 `output/drawing.dxf` 和 `output/drawing-v2.dxf` 等重跑版本共用验收要求。失败后更换输出目录或另开验收任务不能取消这些约束。补全缺失信息后按原要求复测。经批准的独立新设计使用新任务目录。

`~/.cad-operations/evidence/task-inputs` 和 `project-rules` 保存本机任务摘要及约束记录。它们只用于约束复核，不能单独批准交付。发生记录缺失、损坏或输入被更改的提示时，保留原件和审计资料，核对后从可信的原任务重新验收。不要把本机校验密钥随图纸分发。

桥梁图按视图比例和单位核对原生尺寸。对于 `20×100=2000` 这样的线性尺寸，乘积和实际总长都要成立。直接写入数字也受所示小数位数限制。图框检查允许与内框匹配的标准外纸边，其余图元依旧以可绘区为准。

另见[统一验收](unified-acceptance-and-delivery.md)、[命令示例](command-examples.md)和[齿轮剖视](gear-sections.md)。
