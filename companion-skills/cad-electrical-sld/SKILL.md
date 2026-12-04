---
name: cad-electrical-sld
description: Use when generating or auditing electrical substation main single-line diagrams (电气主接线图 / 一次接线图 / SLD) with single, sectionalized, or double busbars, transformers, breakers, disconnectors, PTs, and feeder bays.
---

# Electrical Substation Main SLD

Generate layered, editable DXF, vector PDF, and lossless SVG substation main
single-line diagrams from voltage levels, busbar schemes, and bay schedules from
**any working directory**, paired with automated feeder/equipment count verification.

## Workflow (CWD-Independent Global CLI & MCP)

1. **Prepare or Edit Bay Schedule JSON**:
   - Start from [electrical_sld_spec.json](../../examples/electrical_sld_spec.json) (supports single bus, sectionalized single bus, and double bus with bus-tie bay; omitting `--spec` uses the built-in 110kV/35kV dual-transformer template).
2. **Generate Multi-Format SLD (`DXF` + `SVG` + `PDF` + `PNG` + Process Journal)**:
   - CLI: `cad-skill generate-sld --spec <electrical_sld_spec.json> --out output/sld --stem main_sld`
   - MCP: `cad_generate_electrical_sld`
3. **Verify Labels, `EQUIP` Equipment Geometry & Bus Connectivity**:
   - CLI: `cad-skill audit-sld output/sld/main_sld.dxf --expect 110kV=3 --expect 35kV=6 --expect 主变=2 --json`
   - Reports `label_checks`, `equipment_checks` (`EQUIP` entity & transformer winding circle counts), and `connectivity_checks` (busbar segments & bay tap landings) separately; pass `--labels-only` only when checking text labels alone (`status="labels_passed_equipment_unverified"`, `"标签通过、设备未核验"`).

## References

- [Electrical Main SLD Guide](../../references/electrical-main-sld.md)
