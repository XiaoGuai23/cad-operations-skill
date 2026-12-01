---
name: cad-civil-bridge-road
description: Use when computing highway T-girder bridge ULS/SLS checks, cross-checking Dr.Bridge/Midas FEM tables, generating multi-sheet A3 bridge CAD albums and Word calculation reports, or drafting layered road pavement cross-sections (土木与道路桥梁制图：公路T梁桥结构验算、桥梁博士/Midas电算复核、22/18张A3施工图册、Word论文与道路路面分层断面图).
---

# Civil Bridge & Road Pavement CAD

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
   - Cross-check external Dr.Bridge / Midas Civil results via `cad-skill bridge-calc --mode fem-compare --fem-results <file>` or single-bar provenance via `cad-skill bridge-calc --mode lookup-bar --bar-id EB1`.
2. **Road Pavement Layered Cross-Sections**:
   - Generate native `HATCH` + `DIMENSION` pavement structure sheets from layer material/thickness JSON (or default arterial asphalt spec when `--spec` is omitted):
     `cad-skill generate-pavement --spec <pavement_spec.json> --out output/pavement`

## References

- [Civil Bridge Engineering Workflow](../../references/civil-bridge-engineering.md)
- [Road Pavement Structure CAD](../../references/pavement-structure-cad.md)
- [Standalone 3×30m Bridge Example](../../examples/bridge_3x30m_spec.json)
