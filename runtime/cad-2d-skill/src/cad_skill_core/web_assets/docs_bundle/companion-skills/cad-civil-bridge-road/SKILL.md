---
name: cad-civil-bridge-road
description: Use when computing highway T-girder bridge ULS/SLS checks, cross-checking Dr.Bridge/Midas FEM tables, generating multi-sheet A3 bridge CAD albums and Word calculation reports, or drafting layered road pavement cross-sections (土木与道路桥梁制图：公路T梁桥结构验算、桥梁博士/Midas电算复核、22/18张A3施工图册、Word论文与道路路面分层断面图).
---

# Civil Bridge & Road Pavement CAD

Generate reproducible highway bridge structural checks, multi-sheet A3 construction
drawings, calculation books, and layered road pavement sections.

> **Engineering Disclaimer**: All structural calculations, prestress/rebar estimates,
> and pile lengths produced by this skill are for preliminary scheme sizing, academic/thesis
> defense, and independent cross-checking only. They are **not** stamped construction design
> documents and must be verified and sealed by a licensed structural engineer before engineering use.

## Workflows

1. **Custom Parameterized Bridge Suite (Any Span / Girder Count / Deck Width)**:
   - Run any custom bridge configuration decoupled from built-in presets:
     `python scripts/run_bridge_suite.py --preset custom --params examples/bridge_3x30m_spec.json --out output/bridge_3x30m`
   - Run full 22-sheet A3 album + Word `.docx` thesis + 300-DPI figures:
     `python scripts/run_bridge_suite.py --out output/bridge_album`
   - Cross-check external Dr.Bridge / Midas Civil results via `--fem-results <file>` or single-bar provenance via `--lookup-bar EB1`.
2. **Road Pavement Layered Cross-Sections**:
   - Generate native `HATCH` + `DIMENSION` pavement structure sheets from layer material/thickness JSON:
     `python scripts/generate_pavement_cad_ezdxf.py examples/pavement_structure_spec.json --out output/pavement`

## References

- [Civil Bridge Engineering Workflow](../../references/civil-bridge-engineering.md)
- [Road Pavement Structure CAD](../../references/pavement-structure-cad.md)
- [Standalone 3×30m Bridge Example](../../examples/bridge_3x30m_spec.json)
