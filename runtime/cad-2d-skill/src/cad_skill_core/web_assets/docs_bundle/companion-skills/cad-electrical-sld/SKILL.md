---
name: cad-electrical-sld
description: Use when generating or auditing electrical substation main single-line diagrams (电气主接线图 / 一次接线图 / SLD) with single, sectionalized, or double busbars, transformers, breakers, disconnectors, PTs, and feeder bays.
---

# Electrical Substation Main SLD

Generate layered, editable DXF, vector PDF, and lossless SVG substation main
single-line diagrams from voltage levels, busbar schemes, and bay schedules, paired
with automated feeder/equipment count verification.

## Workflow

1. **Prepare or Edit Bay Schedule JSON**:
   - Start from [examples/electrical_sld_spec.json](../../examples/electrical_sld_spec.json) (supports single bus, sectionalized single bus, and double bus with bus-tie bay).
2. **Generate Multi-Format SLD (`DXF` + `SVG` + `PDF`)**:
   - CLI: `python scripts/make_main_sld.py examples/electrical_sld_spec.json --outdir output/sld --stem main_sld`
   - MCP: `cad_generate_electrical_sld`
3. **Verify Equipment & Voltage Counts + Visual Crossovers**:
   - Run `python scripts/audit_sld.py output/sld/main_sld.dxf --expect-text 110kV=3 --expect-text 35kV=6 --expect-text 主变=2`
   - Distinguish automated bay/text count checks from visual review of wire junctions and crossovers.

## References

- [Electrical Main SLD Guide](../../references/electrical-main-sld.md)
