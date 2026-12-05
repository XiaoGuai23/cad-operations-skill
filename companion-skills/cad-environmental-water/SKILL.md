---
name: cad-environmental-water
description: Use when drafting wastewater treatment plant (WWTP / 污水处理厂) hydraulic and sludge elevation profiles, generating A3 yard piping 3D crossing vertical-clearance clash & manhole schedules, standard valve vault details, coupled dynamic storm-surge overflow routing, or revising water/wastewater DXF drawings. Do not use for indoor building radiator heating (use cad-hvac-heating) or mechanical/civil/electrical drafting.
---

# Environmental Water & WWTP CAD

Generate parametric A3 WWTP hydraulic & sludge elevation sheets from custom treatment
unit schedules from **any working directory**, or revise existing water/wastewater and yard piping DXF baselines.

## Workflows (CWD-Independent Global CLI & MCP)

1. **Parametric WWTP Hydraulic & Sludge Elevation Sheet (`.dxf` + `.png` + Steady-State Hydraulic Audit)**:
   - Supply plant capacity (`capacity_m3_d`), process type (`A2/O`, `SBR`, `Oxidation Ditch`), ground elevation, receiving flood level, and unit water/bottom elevations (`units` & `sludge_units`), e.g. [wwtp_hydraulic_spec.json](../../examples/wwtp_hydraulic_spec.json).
   - Run from any directory:
     `cad-skill generate-wwtp --spec <wwtp_hydraulic_spec.json> --out output/wwtp`
   - Automatically verifies positive steady-state gravity head drop (`Δh > 0`) downstream of lift pumps and outlet freeboard above design flood level; dynamic storm-surge backwater or network overflow routing emits `DYNAMIC_HYDRAULIC_MODEL_REQUIRED` directing engineers to EPA SWMM.
2. **A3 Yard Piping Clash Schedule, Valve Vault Detail & Coupled Storm Routing (`cad_generate_wwtp`)**:
   - `cad_generate_wwtp(mode="yard_piping")`: generates treatment tank plan + yard pipelines + numbered `J-01..J-N` manhole coordinate/invert schedule and verifies 3D crossing vertical clear spacing (`>= 0.15 m` per GB 50014).
   - `cad_generate_wwtp(mode="valve_vault")`: generates standard A3 reinforced-concrete valve vault plan/section detail DXFs.
   - `cad_generate_wwtp(mode="storm_routing")`: runs coupled time-stepping level-pool / Villemonte drowned-weir storm inflow + tidal tailwater routing to pinpoint peak basin levels and first-overflow basins.
3. **Yard Piping & Tank Plan/Section Local Revision**:
   - Import existing `.dxf` baselines into `cad-revision-and-acceptance` (`cad_inventory_dxf`, `cad_revise_by_nl`, `cad_apply_revision_ir`) for manhole/pipe invert updates, Red/Green diffing, and tiered acceptance.

## Scope & Negative Trigger Boundaries (`Do not use for...`)

- **Do not use for**: Indoor building hot-water radiator heating or Tianzheng architectural base reconstruction (`cad-hvac-heating`), full urban sewer network EPA SWMM hydrodynamic simulation, mechanical parts (`cad-2d-geometry`), bridges (`cad-civil-bridge-road`), or substation SLDs (`cad-electrical-sld`).

## References

> Flat install (`.agents/skills/` or `~/.agents/skills/`): run `python scripts/sync_agent_skills.py --dest .agents/skills` (or `--global`) so `../../references/` & `../../examples/` rewrite to `../cad-operations/...`, or read packaged copies under `cad_skill_core/web_assets/docs_bundle/`.

- [Parametric WWTP Example (`wwtp_hydraulic_spec.json`)](../../examples/wwtp_hydraulic_spec.json)
- [Revision Tools](../../references/revision-tools.md)
- [Review & Environment Guide](../../references/review-and-environment.md)
