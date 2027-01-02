# CAD Skill 2.18.2 · Windows x64 一键整合包

在 Windows 10 或 11 x64 上使用 `CAD-Skill-2.18.2-Win64.exe`。电脑需有 .NET Framework 4.8。整合包自带私有 Python、十个技能、DXF/DWG 转换工具、PDF 处理、CAD Studio 和 SOLIDWORKS 工作树。安装可离线完成，无需另装 Python、.NET SDK 或桌面 CAD。

## 安装或更新

1. 从可信发布页取得 EXE。在下载目录打开 PowerShell，用下面的命令计算 SHA-256，与同一版本的发布记录逐位比对。
2. 保存工作，关闭旧工作台、CAD Skill Shell 和正在使用技能的客户端。双击 EXE，选择“一键安装”或“一键更新”。安装程序以当前用户权限运行，用独立样图测试转换、尺寸和齿轮剖视。
3. 完成后重新打开 Codex 并新建会话，或点“打开 CAD Studio”。如窗口有保留项提示，先核对下文的启动入口和安装日志。

选择 **一键修复并更新** 可检查当前用户的 `.agents/skills` 和 `CODEX_HOME/skills`（默认 `.codex/skills`）。保留两个标准安装位置。检查其他同名副本时，整合包指引须匹配已知模板摘要，早期仓库副本按其版本及来源记录核对。先备份再移除已识别的旧 `SKILL.md` 入口，其他文件、较新版本及项目内技能保留。普通更新不执行此清理。

修复模式在 CODEX_HOME 生效的 AGENTS.override.md 或 AGENTS.md 中更新带标记的 CAD 优先调用说明。保留标记外内容，不改模型、权限和项目配置。损坏的标记或不支持的编码会停止更新。重启 Codex 并新建会话后生效。该指引不能覆盖项目或用户的明确要求。备份在安装目录的 history 下，可用对应 restore.cmd 撤销。

```powershell
Get-FileHash -LiteralPath '.\CAD-Skill-2.18.2-Win64.exe' -Algorithm SHA256
```

**安装器未签名。** Windows 可能显示未知发布者。SHA-256 可以确认文件是否与发布记录一致，无法证明发布者身份。来源不明确或摘要不符时停止运行。保留系统安全防护。安装器不替换 AutoCAD 文件，不更改桌面 CAD 的签名或授权，也不更改 `.dwg`、`.py` 文件关联。商业软件、授权和项目所需字体由用户提供。

## 怎样打开正确版本

在资源管理器地址栏输入 `%LOCALAPPDATA%\CAD-Skill`，或在安装完成窗口选择“打开安装目录”。使用其他经核验的独立副本时，以下所有命令都使用该副本的同一个根目录。不要手工挑选 `v` 下的旧版本。

| 要做的事 | 入口 |
| --- | --- |
| 浏览器工作台 | 开始菜单 → CAD Skill → CAD Studio，或双击 `CAD Studio.exe`。保持服务窗口打开，结束时按 Ctrl+C。 |
| 零件工作树 | 打开 `CAD SolidWorks.exe`，或在工作台选择“SOLIDWORKS 工作树”。 |
| 专用命令行 | 开始菜单 → CAD Skill → CAD Skill Shell，或双击 `CAD Shell.exe`。 |
| 绘图、转换和 MCP | `cad-skill.exe`。客户端接入示例在 `mcp-example.json`。 |
| 中文图层、图框、文字及尺寸检查 | `cad-cn.exe` 使用包内模块。 |
| 运行已核对的绘图脚本 | `python-cad.exe` 使用包内解释器。 |

启动器核对 `active.txt`、安装状态、启动器及关键运行文件后，使用 `v\<当前编号>\py` 下的 CPython 3.12.10。仅给子进程设置专用 PATH，并清理继承的 Python、虚拟环境和 Conda 变量。系统 PATH、用户 PATH 和其他项目保持原状。**在普通终端中直接输入 `cad-skill` 或 `python` 仍可能调用其他安装。** 请打开 CAD Skill Shell，或在安装目录的 PowerShell 使用 `.\` 前缀。

### 只核对所选运行目录

本次已核准的绝对安装目录用 `$cadHome`。自定义路径应在本次 PowerShell 会话中明确指定，例如在已核准的安装目录打开新窗口并运行 `$cadHome = (Get-Location).Path`。以下命令只在没有指定目录时使用默认位置，切换到图纸目录仍调用相同入口。

```powershell
if (-not (Test-Path -LiteralPath Variable:cadHome)) {
    $cadHome = Join-Path $env:LOCALAPPDATA 'CAD-Skill'
}
if ([string]$cadHome -notmatch '^[A-Za-z]:[\\/]') { throw '需要使用已核准的本地绝对目录' }
& (Join-Path $cadHome 'cad-skill.exe') --runtime-info
```

`--runtime-info` 只读所选整合包，不检查用户技能注册、MCP 客户端配置、快捷方式、外部 PATH 或桌面 CAD。它用包内 Python 核对实际加载的运行代码、版本记录及三个命令启动器。成功时退出码为 0，并输出一行 JSON。加 `--json` 结果相同。

核对 `version` 为 `2.18.2`、`bundle_id` 为 `CAD-Skill-2.18.2-Win64`、`command` 为所选根目录下的 `cad-skill.exe`。`runtime` 应指向同一目录下的 `v\<active>`，`python` 和 `core` 分别指向其中的 `py\python.exe` 和 `py\pkgs\cad_skill_core\__init__.py`，并且 `python_isolated` 为 `true`。非零退出、无法解析 JSON 或路径不符时停止。保留报告，核对当前版本，不自动切到默认目录、旧版、PATH 或其他项目环境。

### 核对用户注册、绑定和转换能力

```powershell
.\cad-skill.exe --doctor --json
.\cad-skill.exe --bundle-info
& '.\CAD Shell.exe' --check
```

前两条返回相同的整合包诊断报告，运行一条即可。第三条实际检查专用窗口中的命令版本与中文工具入口。另可运行 `.\cad-skill.exe doctor --skip-native --json` 检查代码依赖，或用 `.\cad-skill.exe setup-dwg --check-only --json` 检查转换工具。以上检查不启动桌面 CAD。

| 报告字段 | 如何判断 |
| --- | --- |
| `bundle_id`、`active`、`runtime`、`python` | `bundle_id` 应为 `CAD-Skill-2.18.2-Win64`。运行目录末级对应 `active`，解释器位于该目录的 `py` 下。 |
| `python_isolated`、`launcher_integrity` | 前者应为 `true`，后者列出的六个入口均应为 `true`。 |
| `skill_roots`、`registration`、`guide_differences` | 核对实际技能目录及清单。差异项的 `file` 是本机文件，`reference` 是随包参考文件。另有独立 `cad-delivery-copy` 指引时，核对它是否仍会选择旧版便携目录。 |
| `bindings`、`path_resolution` | 查看快捷方式和客户端状态，以及外部 PATH 的静态命中结果。检查会跳过部分位置，不能判断 PowerShell 函数和别名。 |
| `conversion.offline_engines`、`conversion.available_engines` | 分别显示各程序的读写能力和可用路径。完整安装有两个引擎、三组程序。 |
| `CONVERSION_DEGRADED`、`CONVERSION_UNAVAILABLE` | 只缺一个读取或写入程序也会提示降级。缺少完整的写入和回读路径时，禁止交付 DWG。 |
| `sld_acceleration` | 电气单线图加速模块的文件检查。完整安装时 `metadata_valid`、`modules._sld_ascii`、`modules._sld_graph` 和 `notices_valid` 均为 `true`。只读诊断不加载原生模块，`import_checked` 固定为 `false`。 |
| `SLD_ACCELERATION_UNVERIFIED`、`SLD_NOTICE_MISMATCH` | 分别表示单线图加速模块或许可资料未通过核验。请用已核对摘要的当前安装包修复。加速模块缺失时仍可使用纯 Python 路径，处理大图可能变慢。 |

`status` 为 `review` 时按 `issues` 逐项核对。`degraded` 表示存在入口不匹配或转换能力不可用。启动器会先核对关键文件，包括 `licenses\SLD\build.json`。启动时直接报 `BUNDLE_STARTUP_FAILED`，请检查安装记录并重跑可信的当前版本安装包。不要为消除提示去替换系统 Python 或桌面 CAD。

## 离线转换和绘图

在 CAD Skill Shell 运行 `cad-skill trace-reference "D:\图纸\原图.pdf" 1 "D:\图纸\复核第1页" --json`。也支持 PPTX。页码从 1 开始，目标目录须为新目录。按[整图转绘流程](../../references/drawing-workflow.md#整图转绘)核对原件、纸面比例和扫描估算线，重建并验证原生尺寸。`draft.dxf` 仅供复核。

在 **CAD Skill Shell** 使用实际图纸路径运行。第二条命令的输入应使用第一条返回的 `output_path`。若目标已存在，工具会为新文件追加 `-v01` 等编号。

```bat
cad-skill convert "D:\图纸\轴套.dxf" --output-dir "D:\图纸\输出" --output-stem "轴套" --json
cad-skill convert "D:\图纸\输出\轴套.dwg" --output-dir "D:\图纸\回读" --json
```

<a id="offline-dwg"></a>

**离线 DWG 自查**

优先使用 LibreDWG 的 `dxf2dwg` 和 `dwg2dxf`。转换失败、工具缺失或校验不通过时自动尝试 `dwgwrite`、`dwgread` 以及独立的 ACadSharp。读写可以由不同程序完成。若全部失败，保留原图和现有目标，不能将未校验的 DWG 视为交付件。

1. 从当前安装目录打开 `CAD Studio.exe`，在局部改图面板查看离线状态。只有手动选择驱动诊断时才检查桌面 CAD。若已显示可读写，直接导入最新 DXF 并导出 DWG 工作副本。
2. 若遇到下载超时、旧命令或缺件，在同一个目录用 PowerShell 运行 `.\cad-skill.exe --runtime-info` 和 `.\cad-skill.exe setup-dwg --check-only --json`。核对版本、`bundled`、`available_engines`、`import_ready` 和 `export_ready`。实际导出以 `engine_attempts` 与 `roundtrip_verified` 为准。
3. 2.18.2 的独立 Python 客户端可复用默认目录中通过校验的兼容整合包转换器。自选目录请直接使用其中的启动器。旧版命令和第三方脚本无法自动更新，重新打开 Codex 后使用新入口。整合包安装记录冲突或组件损坏时，用已校验的安装包修复。无需修改系统 PATH、重装 CAD 或另下 LibreDWG。
4. 专项属性与时间核验仍需已校验的 `dwgread.exe`。工作副本的转换校验不能替代正式交付验收。

连续生成不含 DWG 的清单时，私有解释器通过已验证的双向组件判断能否导出。仅在本地固定磁盘上，程序可在 125 毫秒内复用仍受 Windows 变更通知保护的核验结果。只观察包内 ACadSharp 目录及其五个组件。收到变更通知、目录身份变化或无法订阅时重新核验。正在使用的运行目录请勿手工换名或替换文件。实际转换仍校验所选程序，图纸和签名逐份核验。

用 `engine_attempts` 查看尝试顺序，`engine_id` 和 `readback_engine_id` 分别标识转换和回读程序。DXF 导出 DWG 时，只有回读核对通过才发布文件，`roundtrip_verified` 应为 `true`。DWG 单向导入 DXF 时该字段为 `false`。`convert` 生成工作副本，正式交付需另行验收。

- 本次上传的图框优先。无模板的新绘或重绘机械图采用八个中文图层，保留原配色。对象颜色设为 ByLayer，选中对象并更改其图层才会影响已有线条。部分图层同色。
- 按[中文出图与交付规则](../../references/local-drawing.md)核对文字和原生尺寸。用 `cad-skill clean-copy "D:\图纸\轴套.dwg" --check-only` 只读检查。已有问号或散线尺寸需要对照原始资料。自动读数和几何关联应分别核验。
- 齿轮零件与总装图默认逐轮核对漏线。两处轴向剖视可用 `cad-skill check-gears "D:\图纸\总装.dwg" --expect-sections 2`，数量按图纸调整。详见[齿轮剖视检查](../../references/gear-sections.md)。
- 工作树建模、重建及交换格式导出可离线运行。按[原生建模说明](../../references/solidworks-mcp.md)显式请求生成 SLDPRT 时才使用已打开的 SOLIDWORKS 并验证特征树。开源回读只验证文件层面的结果，商业 CAD 显示和交互需单独验收。

## 更新会修改哪些内容

**用户目录。** 安装和还原前，分别核对 `USERPROFILE`、`LOCALAPPDATA` 与 Windows 当前用户的已知目录。支持重定向到其他本地位置。目录不匹配时停止写入，请从当前用户的资源管理器重新启动安装包。

**技能目录。** 更新当前用户的 `%USERPROFILE%\.agents\skills` 和 `%USERPROFILE%\.codex\skills`。设置了 `CODEX_HOME` 时，后者改用 `%CODEX_HOME%\skills`。请使用本地绝对路径。两个目录相同则只处理一次。安装器对照原清单、现有内容与新版，保留自定义指引、脚本和其他未受管文件。`cad-cn.exe` 固定使用随包脚本。日志中的 `KEEP` 标明保留项，`MERGE` 给出参考路径。

**快捷方式。** 默认在当前用户开始菜单的 `CAD Skill` 目录提供三个入口。仅核对该目录和用户桌面、开始菜单“程序”根目录中规定名称的产品快捷方式。桌面和“程序”根目录仅修复可识别的旧 `CAD Studio.lnk`、`CAD SolidWorks.lnk`，不新增桌面图标。支持工作台的 `--no-browser`。自定义参数、图标、工作目录、其他产品入口及超长或无法判定的链接保留。

**用户级 MCP。** 仅检查已有配置中的受支持 CAD 服务。安装器可将可识别的 `cad-skill` 或 `cad-skill.exe` 加 `mcp-stdio` 启动命令绑定到当前安装目录。只替换 `command`，保留参数、其他服务和无关设置。不会新增服务或启用已停用的服务。

| 客户端 | 检查位置 |
| --- | --- |
| Codex | `%CODEX_HOME%\config.toml`，未设置时用 `%USERPROFILE%\.codex\config.toml` |
| Claude Code | `%USERPROFILE%\.claude.json` |
| Claude Desktop | `%APPDATA%\Claude\claude_desktop_config.json` |
| Cursor | `%USERPROFILE%\.cursor\mcp.json` |

可识别的服务名包括 `cad`、`cad-skill`、`cad-operations`、`cad-operations-skill` 和 `cad-2d-skill`。首个参数须为 `mcp-stdio`，其余参数限于支持的 `--workspace`、`--read-only`、`--compact-tools`、`--allow-tool` 和 `--domain` 形式。

项目级配置、自定义服务名、虚拟环境或脚本包装器、特殊参数、环境或权限设置，以及用户目录外的客户端配置均保留。日志中 `BINDING` 的 `CREATED`、`UPDATED`、`CURRENT`、`SKIP` 和 `REVIEW` 分别表示新建、修复、已匹配、跳过和需人工核对。安装后重启使用这些配置的客户端。

## 诊断和还原

- 查看 `%LOCALAPPDATA%\CAD-Skill\logs` 中最近的安装日志。文件被占用时保存并关闭相关程序后重试。目录链接、旧指引或清单异常时按提示核对，保留原文件。报告与日志含本机路径，对外分享前请脱敏。
- 发生实际变更时，安装器先在 `history\<时间与编号>` 记录变更与备份，再替换文件、切换入口并实测。写入或启动验证失败时尝试回滚。MCP 备份仅含原启动命令片段和校验信息，不复制整份客户端配置。
- 撤销最近一次有效更新前，先关闭工作台和相关客户端。找到对应记录，双击 `restore.cmd`，核对提示后输入 `YES` 并回车。若安装时设过 `CODEX_HOME`，请在使用相同设置的终端进入该记录目录，执行 `.\restore.cmd`。
- 还原会保留后续无关的 MCP 编辑。受管文件、目标命令或绑定范围已变化，或原运行目录缺失、损坏时，程序会停止还原。保留 `v`、`active.txt`、`.cad-skill-state.json` 与 `history`。还原不会删除 `workspace` 里的图纸。不要删除安装记录或运行旧安装包来强行降级。

## 维护者构建和验收

SOLIDWORKS 2026 互操作修复有单独的[法兰实测包和验收说明](SOLIDWORKS-2026.md)。实测包解压运行，保留现有整合包和安装记录。

构建机使用 Windows x64、完整的 x64 CPython 3.12（含 `include/Python.h` 和 `libs/python312.lib`）、.NET Framework 4.8 及其 64 位 C# 编译器。构建 ACadSharp 还需要 x64 .NET SDK 8 或更新版本。用户安装整合包无需另装这些工具。在仓库根目录用已核对的构建 Python 执行以下命令。

```powershell
python -I -B -X utf8 scripts/windows_bundle/build.py
```

也可双击 `scripts\windows_bundle\build.cmd`。首次构建从固定上游取得 CPython、PyPI 依赖、LibreDWG、MSYS2 源码及 ACadSharp、CSUtilities、NuGet 库和许可证，逐项核对 SHA-256。缓存默认为 `build\windows-cache`。缓存完整后可离线构建。

构建时从同一工作树的 C++17 源码编译两个电气单线图加速模块。离线缓存须包括 `ziglang-0.14.1-py3-none-win_amd64.whl`，构建脚本会核对其 SHA-256。编译器仅用于构建，安装时不会编译或修改系统 PATH。安装包的 `licenses\SLD` 目录包含 Zig、mingw-w64、libc++、libc++abi 和 libunwind 的许可声明。`build.json` 记录工具链、源码、模块及许可文件摘要。单独安装的通用 Python wheel 使用纯 Python 回退路径，其大图性能与 Windows 整合包有差异。

```powershell
python -I -B -X utf8 scripts/windows_bundle/build.py --offline
```

`--cache` 和 `--out` 可指定缓存与输出目录。`--work` 请指定新的空目录。`--stage-only` 需同时提供 `--work`，仍会编译并验证单线图加速模块，但不会生成发布用 EXE。默认成品是 `dist\CAD-Skill-2.18.2-Win64.exe`。

`dependencies.lock.json` 锁定 Python 依赖，`build_converter.py` 从固定源码构建 ACadSharp 3.8.67，并记录兼容性改动和组件摘要。许可资料位于版本目录下的 `licenses`。技能由 `sync_agent_skills.py` 平铺生成，`overlay` 仅提供兼容入口。不要把个人配置、图纸或定制文件摘要写入公开素材和 `legacy.json`。

完整构建会检查语法、运行安装模块单测与工作树桥接模拟测试，再用 `smoke.py` 在独立临时目录执行新装、DWG 回读、齿轮漏线、工作树、再次安装及回退检查。测试还会让 `CODEX_HOME` 暂时无效，确认 `--runtime-info` 仍能返回所选目录，并验证它会拒绝错误的包版本记录。通过后才复制到成品目录。以下命令可分别复测，双引擎故障和旧版升级验收需另行运行。

```powershell
$exe = '.\dist\CAD-Skill-2.18.2-Win64.exe'
python -I -B -X utf8 -m unittest discover -s scripts/windows_bundle/tests -p 'test_*.py'
python -I -B -X utf8 scripts/windows_bundle/smoke.py $exe
python -I -B -X utf8 scripts/windows_bundle/tests/verify_engines.py $exe
```

`verify_engines.py` 在带 `.cad-test` 标记的临时 `--sandbox` 副本内测试主程序、跨程序回读、备用程序、仅 ACadSharp、全部缺失与全部损坏的情形。它还通过独立客户端核对旧 PATH 冲突、禁止联网、中文、八层配色、ByLayer、原生尺寸和同名文件保护。只使用可信的本地安装包。

复测减速器箱体时，把发布页取得并核实的 `SHA256SUMS.txt` 放在同一 `dist` 目录。测试会从可信摘要表中取出整合包对应的一行，校验本地文件后才会在临时用户目录安装。它通过实际启动器运行三视图、9 个原生尺寸、DWG/PDF 交付、来源和四种非就绪状态检查，最后删除测试规约中的一个尺寸，验证旧审批失效且旧成果未被覆盖。

```powershell
$entries = @(Get-Content -LiteralPath '.\dist\SHA256SUMS.txt' | Where-Object {
    $_ -match '^[0-9a-f]{64}\s+\*?CAD-Skill-2\.18\.2-Win64\.exe$'
})
if ($entries.Count -ne 1) { throw '未找到唯一的包摘要' }
python -I -B -X utf8 scripts/windows_bundle/tests/verify_workflow.py $exe --sha256 ($entries[0].Substring(0,64))
```

另准备经过核验的 2.17.5 和 2.18.1 原始安装包，按本机文件位置调整下列路径。

```powershell
$exe = '.\dist\CAD-Skill-2.18.2-Win64.exe'
$old = '.\dist\CAD-Skill-2.17.5-Win64.exe'
$previous = '.\dist\CAD-Skill-2.18.1-Win64.exe'
python -I -B -X utf8 scripts/windows_bundle/tests/verify_bindings.py $exe $old
python -I -B -X utf8 scripts/windows_bundle/smoke.py $exe --previous $old --previous $previous
```

`verify_bindings.py` 检查外部 Python 和 PATH 冲突、用户级 MCP 与快捷方式、重复安装、旧运行目录损坏拦截及还原。`smoke.py` 可重复添加 `--previous`，支持脚本中已登记摘要的 2.18.1、2.18.0、2.17.6、2.17.5、2.17.4、2.17.3、2.17.2、2.17.1、2.17.0 和 2.16.1 普通版、SW1。测试不安装到实际用户目录，也不调用桌面 CAD。

请在与构建一致的源码工作树中复测。`smoke.py` 会在新装和各次升级后，用当前选中的包内 Python 实测两个单线图模块的导入、DXF 解码与图形连通计算，并逐项比对源码、模块和许可文件的摘要。还原时，安装器也会核对上述已登记版本的启动文件，避免把升级前就已损坏的入口恢复为活动版本。

构建脚本打印整包 SHA-256，不签名或发布。分发前复核文件清单、依赖和许可。若另行签名，应重新计算最终 EXE 的 SHA-256，并在发布页提供对应摘要。

## Studio AI

在本机打开 CAD Studio，导入 DXF 或 DWG，进入模型空间后点选或框选 1 至 64 个图元。选择左侧「AI 改图」，填入具体要求，例如「把选中的孔从直径 12 改为 16，孔心保持不变」。图纸单位、目标和数值需自行核对。

- **Codex · MCP**　将窗口显示的本机地址作为 Streamable HTTP MCP 服务连接到客户端，路径为 `/api/studio/ai/mcp`。在 Studio 创建任务，把任务指令复制给 Codex。服务只提供 `cad_studio_get_task` 和 `cad_studio_submit_plan`，凭任务编号读写方案。没有访问文件或直接落图的工具。任务保存于当前服务内存中，15 分钟后失效，重启后需重新连接当前地址。已有的通用 `/mcp` 服务仍可独立使用。
- **独立模型 · API**　选择接口协议，核对基础地址和模型 ID，然后按需填写模型密钥。支持 OpenAI Chat Completions、Responses、Anthropic Messages、Gemini generateContent 和 Ollama chat 的非流式 JSON 文本回复。第三方网关需兼容所选协议。允许公网 HTTPS 和本机回环地址，默认不跟随重定向。密钥只用于本次请求。顶部访问密钥只用于 Studio 本身。
- **手动交换**　不支持上述协议的模型，可复制提示词，再粘贴模型生成的 JSON 方案。不要求模型直接访问电脑。

点击发送后，指定模型会收到指令、选中图元编号及可用单位。文件路径、图纸内容和基线摘要不会自动发送。指令内请勿填写密钥或涉密图纸信息。外部服务可能计费。工作台只在本机允许改图时启用 AI 接口。

仅支持改孔径、改长度、平移、修改普通文字、倒角和圆角。模型每次最多提议 16 步。核对操作清单和红绿预演，点击确认才会生成新副本。选区或源文件变化要重新预演。原有交付要求继续生效。复杂代理对象、未开放接口的服务及无法返回规定格式的模型无法保证兼容。

**English**  Select geometry, open AI revision and use the current local MCP endpoint with Codex, provide a compatible API endpoint and model ID, or paste a JSON plan. Only the instruction, selected handles and available units go to the model. Verify the destination and costs first. Check the visual preview before confirming a new copy.

### Private engineering font fallback

The Windows bundle includes the unchanged, SHA-256-pinned GNU Unifont 16.0.04 (SIL OFL 1.1) in its isolated Python runtime. It is used only as a fallback for missing glyph coverage and is not installed system-wide. License and attribution are shipped under `licenses/Unifont/`. Existing native CAD fonts retain priority; the private fallback is not a guarantee of font availability on another CAD installation.
