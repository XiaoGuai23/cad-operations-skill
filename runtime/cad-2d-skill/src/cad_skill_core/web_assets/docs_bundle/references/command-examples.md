# Local command examples (CWD-independent `cad-skill` CLI)

All commands below work from **any working directory** once `cad-2d-skill` (`2.16.0`) is installed (via `pip install` wheel or editable install).

## Quick domain commands

HVAC heating drawing set & Tianzheng T20/TArch binary proxy reconstruction (`GB/T 50114-2010`, available via both `cad-skill` CLI and MCP tools `cad_reconstruct_tianzheng` / `cad_generate_hvac` / `cad_audit_hvac`):

```powershell
cad-skill reconstruct-tianzheng arch_base.dwg --out output/hvac/arch_clean.dxf --json
cad-skill generate-hvac --model heating_network_model.json --base-dxf output/hvac/arch_clean.dxf --out output/hvac/dxf --json
cad-skill audit-hvac heating_network_model.json --dxf-dir output/hvac/dxf --json
```

Electrical SLD (supports `single` / `单母线`, `sectionalized` / `单母线分段`, `double` / `双母线`, `inner_bridge` / `内桥`, `outer_bridge` / `外桥`, and `one_and_half` / `3/2断路器接线`):

```powershell
# Using built-in 110kV/35kV template from any directory:
cad-skill generate-sld --out output/sld --stem main_sld --json

# Or with a custom spec JSON and full label + EQUIP + connectivity audit:
cad-skill generate-sld --spec path/to/electrical_sld_spec.json --out output/sld --stem main_sld --json
cad-skill audit-sld output/sld/main_sld.dxf --expect 110kV=3 --expect 35kV=6 --expect 主变=2 --json
```

Pavement structure cross-section DXF + preview + audit:

```powershell
# Using built-in asphalt pavement template from any directory:
cad-skill generate-pavement --out output/pavement --json

# Or with a custom spec JSON:
cad-skill generate-pavement --spec path/to/pavement_structure_spec.json --out output/pavement --json
```

WWTP hydraulic profiles, yard piping and storm analysis

```powershell
cad-skill generate-wwtp --out output/wwtp --stem wwtp_hydraulic_elevation --json
cad-skill generate-wwtp --mode yard-piping --spec path/to/wwtp_yard_spec.json --out output/before --json
cad-skill generate-wwtp --mode auto-route-yard --spec path/to/wwtp_yard_spec.json --out output/proposal --json
cad-skill generate-wwtp --mode valve-vault --dn-mm 800 --out output/vault --json
cad-skill generate-wwtp --mode lp-inverts --spec path/to/pipes.json --json
cad-skill generate-wwtp --mode storm-routing --spec path/to/storm.json --json
cad-skill generate-wwtp --mode optimize-storm --spec path/to/storm-design.json --json
```

The [yard example](../examples/wwtp_yard_spec.json) deliberately crosses a tank. The first yard check exits with code 1 and marks C01. Compare the rerouted drawing with the supplied coordinates. For a storm simulation, inspect `overall_passed` and `first_overflow` even when the command succeeds.

Civil & highway bridge CAD sheet / full 18-sheet or 22-sheet A3 suite:

```powershell
cad-skill generate-civil full_set --spec path/to/bridge_3x30m_spec.json --out output/civil_sheets --with-previews --json
cad-skill bridge-suite --preset custom --params path/to/bridge_3x30m_spec.json --out output/bridge_suite --with-thesis --json
```

Open a generated CAD file in AutoCAD when configured:

```powershell
& $env:AUTOCAD_EXE "output\pavement\pavement_structure.dxf"
```

Start a local SolidWorks MCP server for diagnostics when installed:

```powershell
Set-Location -LiteralPath $env:SOLIDWORKS_MCP_HOME
& ".\.venv\Scripts\python.exe" -m solidworks_mcp.server
```

## Unified `cad-skill` commands (2D, 3D, Revision, Acceptance, Drivers, MCP & Web Studio)

Compile an engineering brief / table into a validated `DrawingSpec` and learn standards from a sample DXF:

```powershell
cad-skill compile-spec path/to/project_brief.md --out output/drawing-spec.json --json
cad-skill validate-spec output/drawing-spec.json --json
cad-skill learn-standard sample.dxf --out output/custom-standard.yaml --json
```

Validate a 3D spec and generate watertight 3D models (`.step`/`.stl`/`.obj`/`.glb`/`model3d.dxf`/`iso.png`) + coupled GB/T 2D multi-view engineering sheet:

```powershell
cad-skill validate-3d-spec model3d-spec.json --json
cad-skill generate-3d model3d-spec.json --out output/part3d --with-2d-sheet --json
```

### External STEP models

Install the optional backend in the environment that provides `cad-skill`. From a repository checkout:

```sh
python -m pip install '.[step-hlr]'
cad-skill boolean-step base.step tool.step --op cut --out review/part.step --json
cad-skill project-step review/part.step --out review/views.dxf --chord-tolerance 0.05 --json
```

Use `boolean-step` for two solid models in the same coordinate system. Choose `cut` for base minus tool, `fuse` for their union, or `common` for their intersection. The command reopens its STEP output and compares the solid count and volumes in mm³. To project an existing part, run `project-step` directly on that file.

The front view looks from −Y, with +Z up. The top view sits below the front view and the left view to its right. Each view has separate visible and hidden layers. Lines, circles and circular arcs remain native DXF entities. Other projected curves use polylines with a requested deflection in millimetres. The output is an undimensioned three-view drawing.

Probe local AutoCAD (2021–2026), domestic CAD drivers (中望 ZWCAD / 浩辰 GstarCAD / CAXA / ODA), and portable LibreDWG, score drawings on the 100-point rubric, archive regressions, or run tiered acceptance:

```powershell
cad-skill drivers --json
cad-skill setup-dwg --check-only --json
cad-skill setup-dwg --json
cad-skill verify-roundtrip before.dxf after.dxf --json
cad-skill score-drawing output/drawing.dxf --json
cad-skill benchmark-cad1k --out output/cad1k-eval --json
cad-skill record-regression output/revised/drawing.dxf --case-id REG-001 --title "Flange hole resize" --prompt "把孔径改为 Ø16" --json
cad-skill acceptance output/drawing.dxf --tier light --json
```

Start the MCP Server (`stdio`) or Web Auto-Drafting Studio (`http://127.0.0.1:8765/studio`):

```powershell
cad-skill mcp-stdio --workspace output/mcp_workspace
cad-skill mcp-http --host 127.0.0.1 --port 8765 --workspace output/mcp_workspace
```
