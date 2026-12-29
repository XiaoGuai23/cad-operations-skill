# Local CAD Environment & Zero-Config DWG Converter

## 1. Zero-Config `DWG ↔ DXF` Converter Setup (Studio 1-Click or CLI)

The Windows bundle includes pinned LibreDWG and ACadSharp tools. It tries a second LibreDWG command pair and then the independent ACadSharp engine on tool failures, timeouts and failed readback. Every export must pass its checks before use. See the [drawing workflow](drawing-workflow.md). Use the setup options below for separate Python installations that need LibreDWG. The normal workflow runs without desktop CAD. If conversion fails, keep the source DXF and report the outstanding DWG checks.

1. **Inside Web Studio (`/studio`)** the revision panel probes offline capabilities without starting desktop CAD. It shows the available readers and writers. A bundle offers a recheck or repair guidance. An optional download is available only to standalone installations that lack tools and have permission to install them. Desktop diagnostics remain an explicit action.
2. **Via CLI**:
   ```bash
   # Check the file converters without installing anything.
   cad-skill setup-dwg --check-only --json
   # Optional installation, only on request.
   cad-skill setup-dwg
   ```
   - **Windows (x64)**: Automatically downloads and SHA-256-verifies the official standalone GNU LibreDWG `0.15` tools (`dwg2dxf.exe` & `dxf2dwg.exe`) into `~/.cad-operations/tools/libredwg/` (invoked strictly as an external subprocess CLI so the MIT repository stays lightweight and license-clean).
   - **macOS / Linux**: Uses `brew install libredwg` on macOS or `sudo apt-get install -y libredwg-tools` on Ubuntu/Debian.
3. **Keep conversion separate from desktop acceptance.** The normal importer, exporter and open-source delivery checks do not switch to ODA File Converter or a desktop CAD console.

Studio reports import and verified export readiness separately. Editing requires a full DWG-to-DXF conversion that passes the DXF audit. Export reopens the new DWG and compares its drawing structure, units and common editable geometry with the source. Verification may use a different reader. A saved acceptance receipt still pins its recorded reader.

On Windows x64, the selected portable or installed runtime takes precedence. A standalone 2.18.1 client can reuse the verified tools of a compatible bundle in `%LOCALAPPDATA%\CAD-Skill`. It checks the committed installation records and validates binary hashes from the client itself. It never imports Python files from the detected installation. Set `CAD_DISABLE_USER_TOOLS=1` to disable user-level discovery in standalone clients. Only standalone environments without a selected bundle can install separate tools. A damaged bundle requires repair, even with `setup-dwg --force`.

## 2. Configure local native CAD paths (Optional)

These settings apply to explicit diagnostics and native acceptance of a separate copy. Code generates the drawing, preview and delivery artifacts. Fix any defect in the source parameters or drawing code and regenerate the files.

This skill is portable. Configure machine-specific CAD paths with environment variables instead of hard-coding them in the skill:

```powershell
$env:AUTOCAD_EXE = "C:\Program Files\Autodesk\AutoCAD 2025\acad.exe"
$env:ACCORECONSOLE_EXE = "C:\Program Files\Autodesk\AutoCAD 2025\accoreconsole.exe"
$env:SOLIDWORKS_MCP_HOME = "$env:USERPROFILE\.codex\mcp\SolidworksMCP-python"
```

If your AutoCAD is installed under another drive or product folder, point `AUTOCAD_EXE` and `ACCORECONSOLE_EXE` to those executables.

## MCP status checks

The following legacy connector notes are for compatibility only. Ordinary modeling, projection, revision and preview use files. Leave any unavailable desktop checks unverified.

A local SolidWorks MCP project can be started manually when installed:

```powershell
Set-Location -LiteralPath $env:SOLIDWORKS_MCP_HOME
& ".\.venv\Scripts\python.exe" -m solidworks_mcp.server
```

Example Codex MCP config shape:

```toml
[mcp_servers.solidworks]
command = 'C:\Users\<you>\.codex\mcp\SolidworksMCP-python\.venv\Scripts\python.exe'
args = ['-m', 'solidworks_mcp.server']
startup_timeout_sec = 120
```

Expected SolidWorks MCP startup markers:

- `Platform: Windows`
- `SolidWorks COM interface is available`
- `Registered ... SolidWorks tools`
- `Connected to SolidWorks`

## General dependency checks

Use these probes before diagnosing script failures:

```powershell
python -c "import ezdxf; print('ezdxf OK')"
python -c "import reportlab; print('reportlab OK')"
python -c "import pypdf; print('pypdf OK')"
```

For SolidWorks COM fallback:

```powershell
& "$env:SOLIDWORKS_MCP_HOME\.venv\Scripts\python.exe" -c "import win32com.client; print('win32com OK')"
```

## 本机技能升级

先在仓库根目录检查打包镜像和文档链接。可在独立目录预演安装，不影响其他项目或全局 Skill。每条命令单独执行。

```powershell
python scripts/sync_agent_skills.py --check
python scripts/sync_agent_skills.py --report --dest output/skill-review
python scripts/sync_agent_skills.py --dest output/skill-review
python scripts/sync_agent_skills.py --report --dest output/skill-review
```

`--dest` 只更新指定的安装目录，生成主 Skill 和九个同级专业 Skill。不要指定仓库根、源 Skill 目录、重叠目标或链接目录。程序在安装前核对基线和本地文件，保留本地定制和有记录的本地删除。清单损坏、复制过程中发生外部改动或校验失败时，检查报错和备份目录，再重新生成报告。

仅在确实需要更新全局 Skill 时使用以下命令。第一条只读比较上次安装清单、两处本机技能目录和当前源码。第二条会写入仓库镜像及全局 Skill 目录。

```powershell
python scripts/sync_agent_skills.py --global --report
python scripts/sync_agent_skills.py --global
```

报告的 `updates` 是可更新项，`preserved` 是保留项，`local_deletions` 是本地已删除的路径，`conflicts` 表示本地和新版都改过同一路径。首次迁移优先以本地版本标签还原旧清单。无法核实旧版内容时，查看 `baseline` 和保留项，再决定如何合并。

## Workspace history

Prior generated drawings, render crops, and patch scripts can be useful as examples, but treat them as provenance for one project rather than generic source of truth for new CAD tasks. For new work, start from an explicit JSON spec or CAD source file and regenerate outputs in the active workspace.
