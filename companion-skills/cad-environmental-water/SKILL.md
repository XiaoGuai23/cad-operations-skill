---
name: cad-environmental-water
description: Use when drafting wastewater treatment plant (WWTP / 污水处理厂) hydraulic and sludge elevation profiles, auditing gravity head-loss and flood clearance, or revising water/wastewater process flow and yard piping DXF drawings.
---

# Environmental Water & WWTP CAD

Generate parametric A3 WWTP hydraulic & sludge elevation sheets from custom treatment
unit schedules, or revise existing water/wastewater and yard piping DXF baselines.

## Workflows

1. **Parametric WWTP Hydraulic & Sludge Elevation Sheet (`.dxf` + `.png` + Hydraulic Audit)**:
   - Supply plant capacity (`capacity_m3_d`), process type (`A2/O`, `SBR`, `Oxidation Ditch`), ground elevation, receiving flood level, and unit water/bottom elevations (`units` & `sludge_units`), e.g. [examples/wwtp_hydraulic_spec.json](../../examples/wwtp_hydraulic_spec.json).
   - Run:
     `python scripts/generate_wwtp_elevation.py examples/wwtp_hydraulic_spec.json --out output/wwtp`
   - Automatically verifies positive gravity head drop (`Δh > 0`) downstream of lift pumps and checks outlet freeboard above design flood level (`HYDRAULIC_BACKFLOW_ERROR` / `OUTLET_BELOW_FLOOD_LEVEL`).
2. **Yard Piping & Tank Plan/Section Local Revision**:
   - Import existing `.dxf` baselines into `cad-revision-and-acceptance` (`cad_inventory_dxf`, `cad_revise_by_nl`, `cad_apply_revision_ir`) for manhole/pipe invert updates, Red/Green diffing, and tiered acceptance.

## References

- [Parametric WWTP Example (`wwtp_hydraulic_spec.json`)](../../examples/wwtp_hydraulic_spec.json)
- [Revision Tools](../../references/revision-tools.md)
- [Review & Environment Guide](../../references/review-and-environment.md)
