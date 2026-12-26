# CAD Operations Skill 更新记录

## v2.17.0 · 中文转绘、工作树与 Windows 一键整合包

Windows 用户可[下载一键整合包](https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.17.0/CAD-Skill-2.17.0-Win64.exe)，双击安装或更新。该文件未签名，可对照 [SHA256SUMS.txt](https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.17.0/SHA256SUMS.txt) 校验 EXE 和两个 Python 安装包。已有 Python 环境请按 [README](README_ZH.md) 选择同名包升级，避免在同一环境混装。

- **图纸验收**　检查模型、布局和嵌套块中的外部底图，单独统计图框。识别疑似散线尺寸、文字损坏、标注样式及重建后的异常。转绘完整性仍需逐项对照原图，图元数不能替代这一步。
- **图框和配色**　优先采用当次上传的图框。新绘和转绘机械图使用八个中文常用层，允许同色。核对线型、视口、默认对象色及尺寸线、延伸线和文字随层设置。见[中文出图](references/local-drawing.md)。
- **三维建模**　提供可编辑的 `.swmodel.json` 工作树和离线重建，成对沉孔随底孔联动。旧版关系含糊或孔位错开时要求核对。原生 `.SLDPRT` 需另有已授权的 SOLIDWORKS 环境和显式调用。见[工作树](references/solidworks-mcp.md)。
- **版本与安装**　整合包提供私有运行环境、LibreDWG、Studio 和十个技能。`--bundle-info` 显示实际运行版本和技能状态。两个 Python 包包含相同的运行模块与 `cad-cn` 命令，另需配置外部 DWG 转换器。整合包的构建脚本和依赖清单见[构建说明](scripts/windows_bundle/README.md)。
- **桌面 CAD**　日常检查和开源转换默认不探测桌面软件。保留显式原生验收的身份校验。安装和更新不替换 CAD 文件，不更改许可或激活状态。
- **稳定性**　减少重复解析大图，维护内容变更校验。并发发布输出目录时明确报告冲突，保留已发布文件。

## v2.16.1 · 从 v2.15 直接升级

本版支持 Python 3.11 及以上版本，可从 v2.15.0 直接升级。无需安装 CATIA。附件提供两个通用 Python 安装包和 SHA-256 校验清单。

### 升级方法

在原来的 Python 3.11+ 环境中运行 `python -m pip show cad-operations-skill cad-2d-skill`。按已安装的包名**只选一条**升级命令。两个包共用 `cad-skill` 命令和运行模块，请勿在同一环境中混装。

```powershell
# 原来安装的是 cad-operations-skill
python -m pip install --upgrade "https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.16.1/cad_operations_skill-2.16.1-py3-none-any.whl"

# 原来安装的是 cad-2d-skill
python -m pip install --upgrade "https://github.com/XiaoGuai23/cad-operations-skill/releases/download/v2.16.1/cad_2d_skill-2.16.1-py3-none-any.whl"
```

用 `cad-skill --version` 确认输出包含 `2.16.1`，然后重启正在使用的 MCP 服务或 Studio。原来的图纸和项目目录无需移动。可编辑安装用户请在干净的源码副本切换至 `v2.16.1`，在原安装目录重新执行 `python -m pip install -e .`。使用 uvx 可直接运行 `uvx --from git+https://github.com/XiaoGuai23/cad-operations-skill.git@v2.16.1 cad-skill --version`。

如果还单独安装了智能体技能指引，请先备份自定义内容，再用原安装工具更新。使用仓库同步脚本时，从新版本源码根目录先运行 `python scripts/sync_agent_skills.py --report --dest "<原技能目录>"`，确认清单后去掉 `--report` 再运行。 从 v2.15.0 更新指引时，优先使用带有本地 `v2.15.0` 标签的原 Git 仓库。若预览显示 `unverified_legacy`（例如使用源码压缩包）或有冲突，请暂停原地同步，先同步到新的空目录并比对自定义内容。更新后检查 `cad-operations/skill-version.json` 中的版本是否为 `2.16.1`。

### 本版主要变化

- 机械制图增加轴段直径复核。通过 `project-3d --review-shaft-diameter` 选择性补标，有歧义的部位保留人工复核。
- CATPart 增加实体与独立平面片的分离审图。使用 `project-3d --action review-solid-and-fills` 保留两份 STEP 和审图记录，二维图只表示实体。CATProduct 装配投影仍需配套 STEP。
- 三视图按外轮廓对正，重新打开 DXF 后检查尺寸依据、中心位置和投影偏移。改进中文、工程符号、图层与标注检查。
- 支持按项目规则验收、框选修订预演、双栏 PDF 比图，并改进大图重复查询和交付文件复核。命令行、MCP 和 Studio 共享运行时。

### 适用范围

原生三维读取仍需相应的本地读取器和几何依赖。安装包不含商业 CAD、外部转换工具和可选 C++ 加速模块。三维投影保留审图提示，制造尺寸、公差及装配位置需要复核。此前文件级验证未覆盖桌面 CAD 实机验收。纯 Python 大型单线图冷读、调蓄计算与首次字体扫描仍可能超过本地耗时目标。

[完整改动](https://github.com/XiaoGuai23/cad-operations-skill/compare/v2.15.0...v2.16.1) · [CATIA 与 STEP 使用说明](https://github.com/XiaoGuai23/cad-operations-skill/blob/v2.16.1/references/catia-v5-and-step.md) · [English upgrade guide](https://github.com/XiaoGuai23/cad-operations-skill/blob/v2.16.1/README.md#upgrade-from-v215-to-v2161)
