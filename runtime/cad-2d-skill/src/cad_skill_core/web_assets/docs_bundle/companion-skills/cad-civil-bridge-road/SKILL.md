---
name: cad-civil-bridge-road
description: Use when computing highway T-girder or continuous small box-girder bridge ULS/SLS envelopes, curved/skewed bridge stakeouts, JTG E1/E2 seismic ductility & 3D tendon collision checks, cross-checking Dr.Bridge/Midas FEM tables, generating multi-sheet A3 bridge CAD albums and Word calculation reports, or drafting layered road pavement cross-sections (土木与道路桥梁制图：公路简支T梁与先简支后连续小箱梁/现浇箱梁验算、平曲线弯桥/斜交桥坐标放样、JTG E1/E2 抗震延性验算、预应力钢束三维防碰撞、22/18张A3施工图册、Word论文与沥青混凝土路面分层断面图). Do not use for mechanical part drafting, building HVAC heating, substation SLDs, or WWTP profiles.
---

# Civil Bridge & Road Pavement CAD

**正式出图前询问时间。** 每次新发起的 DWG / DXF 出图或正式修订，先在聊天里合并询问本次图纸的创建时间与累计绘制时长，等用户回答后再出图。两项可分别指定或选自动，未说明时区按本机时间。只问本次尚未说明的项，不沿用上次的值。多图可一次分图询问。同一任务的试绘、检查、重试和预览不重复问。

把此次回答用于当前出图任务。CLI 用 `--created-at "YYYY-MM-DD HH:MM:SS"`（可带 `+08:00`）和 `--drawing-duration "H:MM:SS"`，自动的单项可省略，全自动用 `--auto-time`。Python 用 `from cad_skill_core.drawing_time import drawing_time` 和 `with drawing_time(created_at=..., drawing_duration=...):` 包住该次出图，自动项传 `None`。自定义时用 `cad-skill drawing-time 成品.dwg` 加相同时间参数核对实际文件。

Generate reproducible highway bridge structural checks, multi-sheet A3 construction
drawings, calculation books, and layered road pavement sections from **any working directory**.

> **Engineering Disclaimer**: All structural calculations, prestress/rebar estimates,
> and pile lengths produced by this skill are for preliminary scheme sizing, academic/thesis
> defense, and independent cross-checking only. They are **not** stamped construction design
> documents and must be verified and sealed by a licensed structural engineer before engineering use.

## Workflows (CWD-Independent Global CLI & MCP)

1. **Custom Parameterized Bridge Suite (Any Span / Girder Count / Deck Width)**:
   - Run any custom bridge configuration from any project directory:
     `cad-skill bridge-suite --preset custom --params <bridge_spec.json> --out output/bridge_custom --with-thesis`
   - Run default `4×25m` T-girder full A3 album + calculation book + 300-DPI figures + Word `.docx`:
     `cad-skill bridge-suite --out output/bridge_album --with-thesis`
   - For revised sheets, check the new origin, scale, title, annotation margins and reserved areas. Repeated previews can reuse viewport positions when paper geometry matches. Review the current `packed_sheet_plan` for collisions and overflow on each sheet.
   - Cross-check external Dr.Bridge / Midas Civil results via `cad-skill bridge-calc --mode fem-compare --fem-results <file>` or single-bar provenance via `cad-skill bridge-calc --mode lookup-bar --bar-id EB1`.
   - **Continuous Box-Girder, Curved/Skewed & E1/E2 Seismic Modes (`cad_civil_bridge_calc`)**: Run `mode="box_girder_section"`, `mode="continuous_superstructure"` (`precast_then_continuous` 先简支后连续 or `full_continuous`), `mode="curved_skew_layout"`, `mode="seismic_e1_e2"` (`JTG/T 2231-01-2020`), and `mode="tendon_3d_clash"` (3D spatial duct clearance & cover check).
2. **Road Pavement Layered Cross-Sections**:
   - Generate native `HATCH` + `DIMENSION` pavement structure sheets from layer material/thickness JSON (or default arterial asphalt spec when `--spec` is omitted):
     `cad-skill generate-pavement --spec <pavement_spec.json> --out output/pavement`

## Scope & Negative Trigger Boundaries (`Do not use for...`)

- **Do not use for**: Cable-stayed, suspension, or arch bridge design; mechanical part/assembly drafting (`cad-2d-geometry`); building HVAC & Tianzheng base maps (`cad-hvac-heating`); electrical SLDs (`cad-electrical-sld`); or WWTP process profiles (`cad-environmental-water`).

## References

> Flat install (`.agents/skills/` or `~/.agents/skills/`): run `python scripts/sync_agent_skills.py --dest .agents/skills` (or `--global`) so `../../references/` & `../../examples/` rewrite to `../cad-operations/...`, or read packaged copies under `cad_skill_core/web_assets/docs_bundle/`.

- [Civil Bridge Engineering Workflow](../../references/civil-bridge-engineering.md)
- [Road Pavement Structure CAD](../../references/pavement-structure-cad.md)
- [Standalone 3×30m Bridge Example](../../examples/bridge_3x30m_spec.json)
