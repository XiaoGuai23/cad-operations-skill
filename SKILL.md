---
name: cad-operations
description: Top-level multi-discipline CAD router skill (多专业 CAD 总路由：三维建模 STEP/GLB/SolidWorks、土木桥梁与路面、污水厂高程、变电主接线、MCP/Web Studio 工作台与本机 AutoCAD/中望/浩辰驱动). Routes pure 2D mechanical planning, drafting, GB/T sheet configuration, and font/symbol issues to dedicated companion skills instead of duplicating them.
---

# CAD Operations (Multi-Discipline Router)

Route each CAD request to the narrowest specialized companion skill below so domain scopes never overlap, while enforcing shared baseline preservation and honest verification boundaries.

## 1. Route by Discipline & Task (Non-Overlapping Boundaries)

| Target Domain / Task | Specialized Companion Skill | Detailed Reference |
| --- | --- | --- |
| **2D Mechanical Spec Planning & Missing-Dimension Gate** (项目书/手册解析、`drawing-spec.json` 参数溯源、缺失配合尺寸追问) | [cad-2d-planner](companion-skills/cad-2d-planner/SKILL.md) | [Project Learning](references/learning-and-preferences.md) |
| **2D Mechanical Multi-View & Sectional Drafting** (机械制图：零件/装配三视图、全剖/半剖视图、BOM 明细表、确定性 DXF 生成) | [cad-2d-geometry](companion-skills/cad-2d-geometry/SKILL.md) | [New 2D Workflow](companion-skills/cad-2d-geometry/references/new-drawing-workflow.md) |
| **GB/T Sheet, Layer, 2:1 Lineweight & Title Block Rules** (国标图幅留边、2:1 粗细线宽、图层颜色、180×56 标题栏、比例与长仿宋配置) | [cad-gb-standard](companion-skills/cad-gb-standard/SKILL.md) | [Review & Environment](references/review-and-environment.md) |
| **CAD Fonts, SHX BigFont, Symbols & Garbled-Text Fix** (SHX 大字体 `gbenor/gbcbig`、中文乱码/问号排查、`%%c` 与 `⌀/Φ/Ø` 符号区分、字体授权边界) | [cad-font-annotation](companion-skills/cad-font-annotation/SKILL.md) | [Local CAD Drivers](references/local-cad-environment.md) |
| **Surgical Revision, Checkpoints & Tiered Acceptance** (`modify_where` 批量改图、红绿叠图 Diff、`.cad-checkpoints` 回滚、DWG/PDF 分级验收) | [cad-revision-and-acceptance](companion-skills/cad-revision-and-acceptance/SKILL.md) | [Revision Tools](references/revision-tools.md) · [Tiered Acceptance](references/unified-acceptance-and-delivery.md) |
| **3D Watertight Modeling & SolidWorks Rebuild** (三维齿轮/透盖/支座 `.step/.glb/.stl`、3D→2D 投影、本机 SolidWorks 重建) | Handled here + [3D & SolidWorks](references/solidworks-mcp.md) | [Command Examples](references/command-examples.md) |
| **Civil Bridge & Road Pavement** (公路 T 梁桥计算、电算复核、22/18 张 A3 施工图册、Word 论文、道路路面分层断面) | [cad-civil-bridge-road](companion-skills/cad-civil-bridge-road/SKILL.md) | [Bridge Suite](references/civil-bridge-engineering.md) · [Pavement CAD](references/pavement-structure-cad.md) |
| **Electrical Substation Main SLD** (变电站单母线/分段/双母线主接线图、设备符号与间隔数量核对) | [cad-electrical-sld](companion-skills/cad-electrical-sld/SKILL.md) | [Electrical Main SLD](references/electrical-main-sld.md) |
| **Environmental Water & WWTP** (污水处理厂参数化水力及污泥高程图、防倒坡水力审计、厂区管网修订) | [cad-environmental-water](companion-skills/cad-environmental-water/SKILL.md) | [Review & Environment](references/review-and-environment.md) |

## 2. Shared Integration & Runtime Entrypoints (`v2.14.0`)

- **CLI (`cad-skill`)**: Installed via `pip install -e .` or run zero-install via `uvx --from git+https://github.com/XiaoGuai23/cad-operations-skill cad-skill ...`; see [command examples](references/command-examples.md).
- **30-Tool MCP & Web Studio**: Connect over `stdio` / HTTP (`--read-only`, `--allow-tool`, `--compact-tools`) or launch `/studio`; see [MCP & Studio guide](references/mcp-server-guide.md) and [local CAD drivers](references/local-cad-environment.md).
- **Project Memory & Skill Sync (`.cad-memory` / `sync_agent_skills.py`)**: Reuse sample `.dxf`/`.docx` templates via [project learning](references/learning-and-preferences.md), and run `python scripts/sync_agent_skills.py` to keep `~/.agents/skills` and `~/.codex/skills` synchronized with this single Git source of truth.

## 3. Non-Negotiable Baseline & Delivery Rules

- **Preserve the baseline**: Copy and hash the authoritative CAD file before editing; create or keep `.cad-checkpoints` snapshots; never overwrite newer user geometry with an older generator.
- **Disclose dimension origins before drafting**: Separate `user_specified`, `derived`, and `system_assumed` dimensions; surface unconfirmed mating dimensions before first drafting so the user only needs to answer once.
- **Honest verification boundaries**: Structural DXF checks do not prove native AutoCAD/ZWCAD/SolidWorks rebuild or multi-page plot fidelity—keep unverified native checks marked `pending_confirmation`.
- **Engineering calculation disclaimer**: Civil/structural calculation outputs are for preliminary scheme sizing, teaching/defense, and cross-checking only, never a substitute for licensed engineer review and seal.
