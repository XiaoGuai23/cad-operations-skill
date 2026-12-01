---
name: cad-environmental-water
description: Use when drafting wastewater treatment plant (WWTP / 污水处理厂) hydraulic and sludge elevation profiles, auditing gravity head-loss and flood clearance, or revising water/wastewater process flow and yard piping DXF drawings.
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
2. **Yard Piping & Tank Plan/Section Local Revision**:
   - Import existing `.dxf` baselines into `cad-revision-and-acceptance` (`cad_inventory_dxf`, `cad_revise_by_nl`, `cad_apply_revision_ir`) for manhole/pipe invert updates, Red/Green diffing, and tiered acceptance.

## References

- [Parametric WWTP Example (`wwtp_hydraulic_spec.json`)](../../examples/wwtp_hydraulic_spec.json)
- [Revision Tools](../../references/revision-tools.md)
- [Review & Environment Guide](../../references/review-and-environment.md)
