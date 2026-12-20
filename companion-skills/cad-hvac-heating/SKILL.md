---
name: cad-hvac-heating
description: Use when reconstructing Tianzheng (`T20`/`TArch` `TCH_*` / `TDb*`) `ACAD_PROXY_ENTITY` architectural base drawings saved with `PROXYGRAPHICS=0`, modeling multi-story hot-water radiator heating networks (`HeatingNetworkModel`), generating GB/T 50114-2010 HVAC floor plans (`暖施-01~03`), oblique axonometric (`正面斜二测`) system diagrams (`暖施-04`), and equipment/radiator schedules (`暖施-05`), or running HVAC topological and CAD collision audits (`cad_reconstruct_tianzheng`, `cad_generate_hvac`, `cad_audit_hvac`; 天正建筑 PROXYGRAPHICS=0 代理墙柱门窗底图还原、GB/T 50114 综合楼供暖平面图、正面斜二测系统轴测图、设备材料表与暖通审图). Do not use for mechanical part/assembly drafting (use cad-2d-geometry), mechanical GB/T 14689 sheet rules (use cad-gb-standard), bridges/pavements (use cad-civil-bridge-road), electrical substation SLDs (use cad-electrical-sld), WWTP hydraulic profiles (use cad-environmental-water), or surgical edits on general non-HVAC baselines (use cad-revision-and-acceptance).
---

# HVAC Hot-Water Heating & Tianzheng Proxy Reconstruction

**正式出图前询问时间。** 每次新发起的 DWG / DXF 出图或正式修订，先在聊天里合并询问本次图纸的创建时间与累计绘制时长，等用户回答后再出图。两项可分别指定或选自动，未说明时区按本机时间。只问本次尚未说明的项，不沿用上次的值。多图可一次分图询问。同一任务的试绘、检查、重试和预览不重复问。

把此次回答用于当前出图任务。CLI 用 `--created-at "YYYY-MM-DD HH:MM:SS"`（可带 `+08:00`）和 `--drawing-duration "H:MM:SS"`，自动的单项可省略，全自动用 `--auto-time`。Python 用 `from cad_skill_core.drawing_time import drawing_time` 和 `with drawing_time(created_at=..., drawing_duration=...):` 包住该次出图，自动项传 `None`。自定义时用 `cad-skill drawing-time 成品.dwg` 加相同时间参数核对实际文件。

Reconstruct Tianzheng (`T20` / `TArch`) binary proxy architectural base maps into editable `ARCH-*` CAD geometry and generate 100% consistent `GB/T 50114-2010` hot-water heating construction drawing sets dynamically adapted to the building's floor count (`1F..NF` floor plans + `正面斜二测` axonometric + notes/material schedule) from a single `HeatingNetworkModel`.

## Portable Companion Reference Resolution

Resolve shared documentation from `../cad-operations/references/` when installed flat (`.agents/skills` / `~/.agents/skills` / `~/.codex/skills` via `python scripts/sync_agent_skills.py --dest .agents/skills` or `--global`), `../../references/` inside the Git repository, or packaged `cad_skill_core/web_assets/docs_bundle/references/`:
- [HVAC Heating CAD & Tianzheng Proxy Guide](../../references/hvac-heating-cad.md)
- [Command Examples](../../references/command-examples.md)
- [Local CAD & LibreDWG Setup](../../references/local-cad-environment.md)

## Workflow (CWD-Independent Global CLI & MCP)

1. **Reconstruct Tianzheng Architectural Base (`cad-skill reconstruct-tianzheng` / MCP `cad_reconstruct_tianzheng`)**:
   - Decodes `ACAD_PROXY_ENTITY` bitstreams (`PROXYGRAPHICS=0`) dynamically via `doc.classes` (`TCH_WALL`/`TDbWall` zero & non-zero elevation XOR endpoints, `TCH_OPENING`/`TDbOpening` doors & windows, `TCH_RECTSTAIR`/`TDbRectStair`, `TCH_COLUMN`/`TDbColumn`, `TCH_TEXT`/`TCH_MTEXT`) onto gray `ARCH-*` layers.
   - Preserves original `.dwg` input files untouched and deletes only `reconstructed_handles` by default so unsupported Tianzheng dimension/axis proxies are never silently lost:
     `cad-skill reconstruct-tianzheng arch_base.dwg --out output/hvac/arch_clean.dxf --json`
2. **Validate Unified Network Model (`HeatingNetworkModel`)**:
   - Capture risers (`L1..Ln`), floor/corridor radiators, directed 3D pipe segments (`supply_main`, `return_main`, `total_return_main`, `riser_*`, `branch_*`), and specialty devices (`thermal_entrance`, `circulating_pump`, `expansion_tank`, `square_compensator`, `balancing_valve`, `air_vent`, `drain_valve`) in one `hvac-network-model/v1` JSON.
   - Verify per-radiator directed supply/return reachability from `THERMAL_ENTRANCE`, nodal/trunk mass-flow conservation, and zero supply-return short circuits via `cad-skill audit-hvac heating_network_model.json --json`.
3. **Generate Dynamic Multi-Sheet `GB/T 50114-2010` Set (`cad-skill generate-hvac` / MCP `cad_generate_hvac`)**:
   - Dynamically groups floor plans from `model` floors (e.g., 2-story -> 4 sheets `暖施-01..04`; 5-story -> 5 sheets `暖施-01` 1F plan, `暖施-02` standard floors plan, `暖施-03` top floor plan, `暖施-04` A0 `正面斜二测` full-system axonometric, and `暖施-05` A1 notes, vector legend & material schedules) atomically with deterministic DXF headers:
     `cad-skill generate-hvac --model heating_network_model.json --base-dxf output/hvac/arch_clean.dxf --out output/hvac/dxf --json`
4. **Closed-Loop HVAC Audit (`cad-skill audit-hvac` / MCP `cad_audit_hvac`)**:
   - Checks `HVAC-PIPE-SUPP` (solid) vs `HVAC-PIPE-RETN` (dashed) B&W print distinction, riser & dynamic `DN*` callout completeness across `TEXT`/`MTEXT`/`ATTRIB`, Unicode glyph coverage (`℃`, `m³`, `Δ`, `～`), zero horizontal `HVAC-TEXT` overlaps, and original DWG SHA-256 integrity:
     `cad-skill audit-hvac heating_network_model.json --dxf-dir output/hvac/dxf --json`

## Scope & Negative Trigger Boundaries (`Do not use for...`)

- **Do not use for**: HVAC air-duct CFD simulation, VAV psychrometric air-handling plant design, chilled-water BIM clash modeling, mechanical part/assembly drafting (`cad-2d-geometry`), mechanical `GB/T 14689` layer presets (`cad-gb-standard`), bridges/pavements (`cad-civil-bridge-road`), substation SLDs (`cad-electrical-sld`), or WWTP process profiles (`cad-environmental-water`).
