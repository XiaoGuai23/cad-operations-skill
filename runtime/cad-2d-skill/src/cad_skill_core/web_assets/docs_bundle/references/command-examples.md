# Local command examples (CWD-independent `cad-skill` CLI)

All commands below work from **any working directory** once `cad-2d-skill` (`2.14.1`) is installed (via `pip install` wheel or editable install).

## Quick domain commands

Electrical SLD (supports `single` / `单母线`, `sectionalized` / `单母线分段`, `double` / `双母线`):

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

WWTP hydraulic & sludge elevation sheet + steady-state / dynamic-scope audit:

```powershell
cad-skill generate-wwtp --out output/wwtp --stem wwtp_hydraulic_elevation --json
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

Generate watertight 3D models (`.step`/`.stl`/`.obj`/`.glb`/`model3d.dxf`/`iso.png`) + coupled GB/T 2D multi-view engineering sheet:

```powershell
cad-skill generate-3d model3d-spec.json --out output/part3d --with-2d-sheet --json
```

Probe local AutoCAD (2021–2026), domestic CAD drivers (中望 ZWCAD / 浩辰 GstarCAD / CAXA / ODA), and portable LibreDWG, or run tiered acceptance:

```powershell
cad-skill drivers --json
cad-skill setup-dwg --json
cad-skill verify-roundtrip before.dxf after.dxf --json
cad-skill acceptance output/drawing.dxf --tier light --json
```

Start the MCP Server (`stdio`) or Web Auto-Drafting Studio (`http://127.0.0.1:8765/studio`):

```powershell
cad-skill mcp-stdio --workspace output/mcp_workspace
cad-skill mcp-http --host 127.0.0.1 --port 8765 --workspace output/mcp_workspace
```
