# SOLIDWORKS 2026 法兰实测

**2.18.2-rc.1 是免安装的法兰实测包。** 它包含本次修复、独立的 Python 和桥接程序。它不注册技能，不改系统 PATH，也不会更新现有 CAD Skill。2.18.2 正式整合包已包含桥接修复，SOLIDWORKS 2026 桌面实机验收尚未完成。请勿把测试工具、离线自检或模拟记录用于正式零件交付。

## 在实测电脑上运行

1. 从本次 GitHub 预发布下载名称含 `SW-Probe-Win64` 的 ZIP 和 `SHA256SUMS.txt`。工具未做代码签名。请先用 PowerShell 的 `Get-FileHash` 核对 ZIP 的 SHA-256，遵守本机安全要求。
2. 完整解压到可写的本地短路径。避开网络盘、同步目录、目录联接、符号链接和带分号的路径。Windows x64 需要 .NET Framework 4.8。
3. 手动打开已授权的 SOLIDWORKS 2026 经典桌面版，配置空白零件模板。先保存现有工作，优先使用无其他文档的会话。程序与 SOLIDWORKS 应使用同一用户和权限。
4. 双击 `SW2026\SW-Probe.exe`。读完文件名和操作说明后，选择“是”开始。选择“否”会在连接桌面程序前取消。版本不符会在新建前停止。
5. 等到结果出现。期间请勿切换文档或强制退出。创建标注时程序可能暂时关闭“创建尺寸时输入数值”，结束后会恢复并读回。若收到恢复失败提醒，请按原值核对该选项。
6. 每次实测在 `SW2026\runs\` 下新建独立目录。请在本机保留零件、工作树、计划和详细报告。反馈时只需提供检查过的 `feedback.json`，程序不会自动上传文件。

只做离线检查时，在解压后的 `SW2026` 目录运行 `.\SW-Probe.exe --self-check`。此命令核对随包文件、解释器、桥接摘要和法兰模型，不连接 SOLIDWORKS。

## 怎么看结果

| 结果 | 含义 |
| --- | --- |
| `verified` | 本次法兰通过软件版本检查、保存、两次重开、可编辑性和几何回读。请再按下表查看本机结果。 |
| `self_check_passed` | 只完成离线检查，仍待实机验证。 |
| `cancelled` | 在连接 SOLIDWORKS 前取消。 |
| `unavailable` | 会话不可用或版本不符。检查是否已打开 2026 桌面版及两边权限是否一致。 |
| `failed` | 查看 `stage`、`phase` 和本机 `sw-report.json`。未通过的文件请勿用于正式交付。 |

| 本机复核项 | 预期结果 |
| --- | --- |
| 工作树 | 最终打开的零件保留 6 个建模特征及对应子草图。核对 24 个驱动尺寸、20 个固定圆心和 8 组同轴配对孔。 |
| 试改 | 暂存件先试改主厚度并恢复。随后将首个配对通孔从 12 mm 缩至 11.9 mm，重建并确认体积增加、配对位置不变，再恢复 12 mm 和原体积。试改不写回磁盘。 |
| 成品 | `document_types` 为 `[1, 1, 1]`，最终文件名与摘要、特征顺序、驱动尺寸、体积和外形检查一致。查看报告中的警告及偏好恢复记录。 |

`feedback.json` 只包含限定的状态、版本、摘要和数值字段，方便定位失败阶段。它不能单独证明零件合格。完整报告可能包含本机路径或错误详情，请留在本机核对。

## 修复依据和边界

- 感谢 [PR #5](https://github.com/XiaoGuai23/cad-operations-skill/pull/5) 提供故障复现及解决思路。原记录使用不同构建，本候选提交需单独实测。
- 桥接程序通过 [InvokeMember](https://learn.microsoft.com/en-us/dotnet/api/system.type.invokemember?view=netframework-4.8.1) 调用 [IDispatch](https://learn.microsoft.com/en-us/windows/win32/api/oaidl/nf-oaidl-idispatch-invoke)。CLR 管理参数内存，按引用回写错误码、警告和坐标。实体列表使用 [IDispatch 对象数组](https://help.solidworks.com/2016/english/api/sldworksapiprogguide/overview/idispatch_object_arrays_as_input_in_.net.htm)。
- 文件检查兼容[旧式复合文档](https://learn.microsoft.com/en-us/openspecs/windows_protocols/ms-cfb/05060311-bfce-4b12-874d-71fd4ce63aea)和在[公开历史样本](https://github.com/thorsted/PRONOM_Research/tree/84b13403b756536c6380720401f2e3c7c9f2109d/Submissions/SolidWorks/Samples)及[公开装配项目](https://github.com/ntnu-arl/uw-quadruped-cad/tree/632f9e23d38e6657e8f3dc09a1050e88e34201da)中观察到的新版容器。容器结构用于初筛。新建和两次重开还会调用 [IModelDoc2.GetType](https://help.solidworks.com/2026/English/api/sldworksapi/SOLIDWORKS.Interop.sldworks~SOLIDWORKS.Interop.sldworks.IModelDoc2~GetType.html) 排除装配体和工程图。
- [CloseDoc](https://help.solidworks.com/2026/english/api/sldworksapi/SOLIDWORKS.Interop.sldworks~SOLIDWORKS.Interop.sldworks.ISldWorks~CloseDoc.html) 可能连带关闭非活动的隐藏文档。工具会在新建和每次关闭前检查打开的文档。发现隐藏文档会停止并保留现场。

## 维护者复验

使用干净的 Windows x64 源码检出、Python 3.12、.NET Framework 4.8 和已按锁文件准备的离线缓存。从仓库根目录运行以下命令，工作目录和输出目录须位于仓库外，并使用新路径。

```powershell
python -I -B -X utf8 -m unittest discover -s scripts/windows_bundle/tests -p "test_*.py"
python -B -X utf8 -m pytest runtime/cad-2d-skill/tests/integration/test_sw_native_bridge.py runtime/cad-2d-skill/tests/unit/test_sw_workflow.py runtime/cad-2d-skill/tests/unit/test_sw_pairs.py -q
$sha = (git rev-parse HEAD).Trim()
python -I -B -X utf8 scripts/windows_bundle/build_sw_probe.py --cache ..\windows-cache --work ..\sw-work --out ..\sw-out --commit $sha
```

构建过程使用随包解释器生成五个示例计划，运行 Windows 进程内 COM 测试和模拟建模测试，检查独立启动、篡改拦截及 ZIP 内容。只有干净的指定提交才能输出候选 ZIP。包内 `runtime/probe.json` 记录候选号、源码基线版本、提交及输入文件摘要。用于测试的 COM 对象只在测试进程内创建，不注册组件，也不进入发行目录。
