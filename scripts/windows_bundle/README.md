# Windows 一键整合包

## 给绘图人员

选择 **一键修复并更新** 可在安装或升级时检查当前用户的 `.agents/skills` 和 `CODEX_HOME/skills`（默认 `.codex/skills`）。两个标准安装位置都保留。对根目录下其他文件夹中能通过模板摘要或仓库版本记录确认的同名旧副本，先备份再移除 SKILL.md 入口。保留其他文件、来源不明的入口、较新副本及项目内技能。普通更新不执行此清理。

修复模式在 CODEX_HOME 生效的 AGENTS.override.md 或 AGENTS.md 中更新带标记的 CAD 优先调用说明。保留标记外内容，不改模型、权限和项目配置。损坏的标记或不支持的编码会停止更新。重启 Codex 并新建会话后生效。该指引不能覆盖项目或用户的明确要求。备份在安装目录的 history 下，可用对应 restore.cmd 撤销。

在 Windows 10 或 11 的 64 位电脑上，双击 `CAD-Skill-2.17.5-Win64.exe`，点“一键安装”或“一键更新”。更新前先保存项目并关闭之前的工作台。完成后重新打开 Codex 并新建对话，或者点“打开 CAD Studio”使用本地工作台。工作树已并入这个整合包，无需另装 SW1。

- 只需要这一个文件。安装时无需下载依赖、安装 Python、运行命令或启动 AutoCAD。Windows 需具备 .NET Framework 4.8。整合包使用当前用户权限。
- 包含十个技能、单独的 Python、DXF 和 DWG 工具、PDF 处理、Web Studio、MCP 入口、Manifold 实体建模内核和 SOLIDWORKS 接口。商业 CAD、字体和授权须另行提供。安装过程不改动已安装的 CAD、授权、系统 PATH 或其他客户端配置。
- 在工作台选择 **SOLIDWORKS 工作树**，或在安装目录双击 `CAD SolidWorks.exe`。建模、编辑、重建和交换格式导出可离线使用。按[原生建模说明](../../references/solidworks-mcp.md)可在已打开的 SOLIDWORKS 桌面版中新建零件并核验特征树。原生操作仅在显式请求时发起。
- 本次指定图框优先。无模板的新绘和重绘机械图使用八个中文图层并保留原配色。中文出图检查会复核文字、尺寸和随层颜色。缺少字形时需按提示复核。
- 绘制齿轮零件和减速器总装图时，默认逐轮检查剖视轮廓。已有两处轴向剖视的图纸可用 `.\cad-skill.exe check-gears 总装图.dwg --expect-sections 2` 只读检查。数字按实际剖切方案填写。斜剖、复杂遮挡或数量不足时应对照源图复核。详见[齿轮剖视与漏线检查](../../references/gear-sections.md)。
- 安装器首先检查文件完整性，再用独立测试图读写 DWG，核对双轮啮合剖视、原生尺寸和随层颜色。桌面 CAD 的显示和交互需另行验收。
- 标准目录为 `%LOCALAPPDATA%\CAD-Skill`。安装后可在该目录双击 `CAD Studio.exe`。停止工作台请关闭相应窗口。需要命令行时，在此目录运行 `.\cad-skill.exe --help` 或 `.\cad-cn.exe --help`。其他客户端接入示例见 `mcp-example.json`。
- 交付图纸时默认处理软件可选写入字段，无需另提要求。要检查已有图纸的原生尺寸、自动读数和文字覆盖，可运行 `.\cad-skill.exe clean-copy 工件.dwg --check-only`。支持文本 DXF 和 AC1032 DWG，保留原图与后台记录，详见[交付副本说明](../../references/local-drawing.md)。
- 更新兼容 2.17.4、2.17.2、2.17.1、2.17.0、2.16.1 普通版和 SW1。程序会保留自定义指引，日志中的 `KEEP` 记录保留项。若任一技能的主指引、齿轮剖视指引、工作树指引、中文图层规则或版本记录需要合并，安装窗口会单独提示。对照日志中的 `MERGE` 行或下方命令列出的参考文件，手工合并自己的改动，再重启 Codex。自定义内容可能仍指向旧版工具。
- 若本地有自定义转绘脚本，它会保留在原处。`cad-cn.exe` 使用随包提供的版本。核对自定义脚本后，可在安装目录运行 `.\python-cad.exe "脚本完整路径" --help` 查看用法。
- 最近的更改可通过 `history\<时间与编号>\restore.cmd` 撤销。在关闭相关程序后，核对提示并输入 `YES`。如曾临时设置 `CODEX_HOME`，请在相同设置的终端中运行该命令。安装后另行修改过的文件会阻止还原，先备份和合并这些更改。回退不会删除工作区和历史备份。
- 若安装未完成，查看 `logs` 中最近一条记录。遇到文件占用，保存并关闭相关程序后重试。目录链接或清单格式异常时请先核对原目录。不要关闭安全防护，也不要替换 CAD 文件。

## 确认使用的是整合包

在 PowerShell 执行以下只读命令。使用完整路径可以避开此前单独安装的 Python 命令。

```powershell
$cad = Join-Path $env:LOCALAPPDATA 'CAD-Skill'
& "$cad\cad-skill.exe" --bundle-info
& "$cad\cad-skill.exe" doctor --skip-native --json
& "$cad\cad-skill.exe" setup-dwg --check-only --json
```

`bundle_id` 应为 `CAD-Skill-2.17.5-Win64`。`runtime`、`python` 和 `modeling_kernel` 指向当前用户的私有运行目录。`modeling_kernel_version` 显示内核版本。`offline_components` 列出中文检查、DWG 双向转换、工作树、交换格式导出和工作台的文件位置。这里只检查组件是否存在，实际读写和重建由安装时的独立样图测试确认。

`skill_roots` 指向当前环境正在检查的技能目录。`guide_differences` 对比十个技能的主指引、齿轮剖视、中文出图、工作树及版本记录，列出有差异的文件和随包参考路径。空数组表示这些指引一致。此命令不启动桌面 CAD。报告含本机路径，分享前请脱敏。

新版本会拒绝覆盖版本号更高的技能或程序。为阻止意外降级，2.16.1 普通版和 SW1 安装器遇到新的安装记录时也会停止，旧界面可能显示“目录中已有其他软件的安装记录”。请保留安装记录，确需回退时使用本次更新对应的 `restore.cmd`。

## 给维护者

在 Windows x64 上使用 Python 3.11 或更高版本、系统 .NET Framework 4.8 的 C# 编译器及一份经过检查的项目源码。双击本目录的 `build.cmd`。首次构建从 Python、PyPI、LibreDWG 和 MSYS2 的上游地址取回固定的归档文件并验证 SHA-256。构建缓存位于仓库的 `build/windows-cache`。缓存完整后可断网重建。

```powershell
python -I -B -X utf8 scripts/windows_bundle/build.py --offline
```

可用 `--cache <目录>` 指向一份现有缓存，`--out <目录>` 另选成品位置。默认输出为 `dist/CAD-Skill-<版本>-Win64.exe`。构建结束时显示整包 SHA-256。程序和索引校验用于发现损坏，不能证明发布者身份。构建脚本不签名、不推送代码、不执行在线发布。对外分发前应复核文件清单、依赖和许可，使用自己的发布流程签名并重新计算成品哈希。

### 构建内容

- `build.py` 只从项目和本目录的 `overlay` 读取技能内容，使用仓库的同步器生成十个平铺目录。避免将测试资料、个人图纸、密钥或机器配置放进项目的公开示例、技能及资源目录。
- `dependencies.lock.json` 固定 Win64、CPython 3.12 的 Python 依赖版本、上游地址和校验值。升级解释器或依赖时应复核 ABI、依赖关系和许可证。LibreDWG 及库文件还要与运行时的固定校验值匹配。对应源码包和许可资料随整合包保存在 `licenses` 下。
- `references/local-drawing.md` 统一维护中文出图规则。打包时只为缺少该规则的技能补充 `preferences.json` 中的说明。`cad-cn.exe` 运行 `cad_skill_core.cad_cn`，`overlay/scripts` 只保留旧脚本入口。`legacy.json` 中的摘要仅应来自核实过的历史模板，不得加入个人定制内容。
- `Setup.cs` 验证内嵌归档与逐文件摘要。`install.py` 核对受管路径，以原清单、磁盘文件和新版本做三方比较。先备份所有待覆盖的文件，再分文件替换并最后切换入口。写入异常时会尝试恢复。程序只更新当前用户的 `.agents\skills` 和 `.codex\skills`，设置了 `CODEX_HOME` 时后者使用 `CODEX_HOME\skills`。
- `build.py` 使用包内解释器生成五个工作树的建模计划，并单独编译 `tests/BridgeTests.cs` 模拟原生协议。模拟程序及测试文件留在临时目录。安装包只含生产用的 `sw-bridge.exe`，不附带 SOLIDWORKS 软件。
- `tests/test_install.py` 检查安装事务、变更冲突、降级拦截和回退。`smoke.py` 在临时用户目录里执行新装、验图、齿轮漏线拦截、工作树重建、交换文件导出、隔离依赖、特殊字符传参、再次安装、自定义指引保留和独立回退。测试通过后才复制到成品目录。测试不会安装到实际用户配置目录，也不会调用桌面 CAD。
- 可用 `python -I -B -X utf8 scripts/windows_bundle/smoke.py <安装包路径>` 复检。另有经过核验的 2.17.2、2.17.1、2.17.0、2.16.1 普通版或 SW1 时，可重复添加 `--previous <旧安装包路径>`，在独立测试目录检查升级、阻止误装旧包和回退后旧版可用性。未知旧安装包会被拒绝。

发布时可把通过验收的单个 EXE 附到对应版本，并在发布页提供最终哈希。只有附件已实际上传后，才把下载入口指向对应文件。
