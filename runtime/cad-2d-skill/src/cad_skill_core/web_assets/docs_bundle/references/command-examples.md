# Local command examples (CWD-independent `cad-skill` CLI)

## Choose the 2.18.1 launcher

On Windows, open PowerShell in the installation directory you intend to use. Both commands below produce the same bundle report without starting desktop CAD.

```powershell
.\cad-skill.exe --doctor --json
.\cad-skill.exe --bundle-info
```

Check `bundle_id` (`CAD-Skill-2.18.1-Win64`), `active`, `runtime`, `python`, `python_isolated` and `launcher_integrity`. Review `registration`, `guide_differences`, `bindings` and `path_resolution` if a client opens another version. The PATH check is static and cannot see shell aliases or functions. Resolve any mismatch before continuing.

Run the CAD commands in **CAD Skill Shell** from the Start menu or open `CAD Shell.exe` in that same directory. Change into your project directory for relative paths. The launchers use private Python and a process-local PATH. In a regular terminal, use the verified absolute paths to `cad-skill.exe`, `cad-cn.exe` and `python-cad.exe`. For a separate wheel or editable install, use the matching project environment. Bundle flags and bundled engines apply to the Windows package.

## Convert a working copy

Keep source files read-only. Use separate working and output directories. Use code for drafting, projection, revisions, annotations, previews and delivery.

```text
cad-skill convert "plate.dxf" --output-dir "output/work" --output-stem "plate" --json
cad-skill convert "incoming.dwg" --output-dir "output/import" --output-stem "incoming" --json
```

The offline bundle prefers LibreDWG (`dxf2dwg` or `dwg2dxf`), can retry with `dwgwrite` or `dwgread` from the same family, and includes ACadSharp as an independent fallback. It never searches external PATH for replacement tools or starts desktop CAD. Check `conversion.offline_engines` in the bundle report. If no route can complete the requested step, keep the source and report the missing evidence.

Read `output_path` because collisions produce numbered files. Check `engine_attempts`, `engine_id` and `readback_engine_id`. A successful DWG export requires `roundtrip_verified=true`. Single-pass DWG import reports `false`. Converted files have `artifact_role="working_copy"` and `delivery_allowed=false`. Use [delivery acceptance](unified-acceptance-and-delivery.md) on the reviewed drawing before release.

## Default delivery checks

Check every final drawing automatically. The DXF and DWG writers handle optional library fields during export. For an external file without current results, run the first command and use the second only if fields remain or a separate copy was requested. Read the native dimension counts separately from text overrides. Geometry association needs independent testing.

```text
cad-skill clean-copy "drawing.dxf" --check-only --json
cad-skill clean-copy "drawing.dwg" --out "new-delivery" --json
```

Use a new directory for each copy. The command preserves the original file and keeps the same filename. It handles standard ezdxf writer fields in ASCII DXF or AC1032 DWG up to 32 MiB. DWG requires the verified Windows bundle. Check the new file separately before formal delivery. Task records and audit logs stay unchanged.

## Mechanical sheets and approved references

Run `cad-cn` on a new, template-free sheet to prepare the eight Chinese layers. Use the actual source dimensions and labels for the job. When a frame was supplied, draw on its copy and preserve its layer, viewport and plot conventions.

```powershell
cad-cn plate.dxf --generated --out prepared --minimum 3
cad-skill acceptance framed-plate.dxf --frame this-job-frame.dxf --dimension-baseline approved.dxf --tier delivery --driver opensource --delivery-dir delivery --json
```

Omit `--dimension-baseline` if the input has no approved native dimensions. `--minimum` alone checks a lower bound. `--frame` verifies the template already used to draw the sheet. Keep the source and references independent of the output directory. See [Chinese drawing and template checks](local-drawing.md). Treat a drawing as pending if the requested source comparison cannot be completed.

## Quick domain commands

HVAC heating drawing set & Tianzheng T20/TArch binary proxy reconstruction (`GB/T 50114-2010`, available via both `cad-skill` CLI and MCP tools `cad_reconstruct_tianzheng` / `cad_generate_hvac` / `cad_audit_hvac`):

```powershell
cad-skill reconstruct-tianzheng arch_base.dxf --out output/hvac/arch_clean.dxf --json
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

For [CATIA V5 files](catia-v5-and-step.md), run a preflight before conversion. Keep the returned review status with the STEP, assembly BOM and projected sheet.

```powershell
cad-skill project-3d part.CATPart --action inspect-catpart --json
cad-skill project-3d product.CATProduct --action read-xcaf-bom --json
cad-skill project-3d part.CATPart --action convert-step --reference-step independent.stp --out output/checked --json
cad-skill project-3d part.CATPart --action convert-step --include-planar-fills --out output/mixed-review --json
cad-skill project-3d product.CATProduct --companion-step verified-assembly.step --out output/assembly-sheet --json
```

Check `source_import.conversion.repairs` and `native_fill_inventory` for recovery evidence. A result with `unresolved_native_fills=true` covers solid geometry only. For separate review of supported triangles, rectangles, discs or annuli, use `--include-planar-fills` on a single native part without a reference or companion STEP. Keep a result marked `solid_only=false` separate from solid projections and assembly inputs. Visibility and suppression remain unverified.

For a projected sheet with previews, use the code-based projection path. Check the section metadata and verify hole diameters, locations and key dimensions against the model before release. A generated `.scr` is a static file and should not be executed for this workflow.

```powershell
cad-skill project-3d part.step --views front top left --section half --out output/projected --json
```

For a source checkout only, install the optional backend inside a dedicated project virtual environment. Run the following command from the checkout with that environment active. Leave the bundle’s private Python and other projects untouched.

```sh
python -m pip install '.[step-hlr]'
```

With the backend available, use the matching launcher.

```text
cad-skill boolean-step base.step tool.step --op cut --out review/part.step --json
cad-skill project-step review/part.step --out review/views.dxf --chord-tolerance 0.05 --json
```

Use `boolean-step` for two solid models in the same coordinate system. Choose `cut` for base minus tool, `fuse` for their union, or `common` for their intersection. The command reopens its STEP output and compares the solid count and volumes in mm³. To project an existing part, run `project-step` directly on that file.

The front view looks from −Y, with +Z up. The top view sits below the front view and the left view to its right. Each view has separate visible and hidden layers. Lines, circles and circular arcs remain native DXF entities. Other projected curves use polylines with a requested deflection in millimetres. The output is an undimensioned three-view drawing.

### Code-based checks and delivery

Choose the commands needed for the task. Use `--driver opensource` explicitly for formal delivery. Open-source checks establish file-level results only. Report commercial CAD compatibility separately.

```powershell
cad-skill doctor --skip-native --json
cad-skill verify-roundtrip before.dxf after.dxf --json
cad-skill score-drawing output/drawing.dxf --json
cad-skill benchmark-cad1k --out output/cad1k-eval --json
cad-skill record-regression output/revised/drawing.dxf --case-id REG-001 --title "Flange hole resize" --prompt "把孔径改为 Ø16" --json
cad-skill acceptance output/drawing.dxf --tier light --json
cad-skill acceptance output/drawing.dxf --tier delivery --driver opensource --delivery-dir output/products --out output/acceptance.json --json
```

For [MCP setup](mcp-server-guide.md), merge only the required entry from `mcp-example.json` and verify its absolute launcher and workspace paths. The installer can update an existing recognized user-level command. It does not enable new services. Start either the MCP server (`stdio`) or Web Auto-Drafting Studio (`http://127.0.0.1:8765/studio`) from the project directory.

```powershell
cad-skill mcp-stdio --workspace output/mcp_workspace
cad-skill mcp-http --host 127.0.0.1 --port 8765 --workspace output/mcp_workspace
```

### Optional diagnostics and legacy interfaces

Use `cad-skill setup-dwg --check-only --json` to check converter readiness. Repair a damaged offline bundle by rerunning the verified installer. Only when a standalone Python installation has no selected bundle and installation is expressly requested, `cad-skill setup-dwg --json` can download and configure LibreDWG. Neither command is required for DXF drafting.

Only when the user requests desktop CAD verification, follow the [finished-copy checks](review-and-environment.md#用户要求桌面-cad-验收时). For explicit environment diagnostics, `cad-skill drivers --json` probes AutoCAD (2021–2026), ZWCAD, GstarCAD, CAXA and ODA. Correct defects in code and regenerate the files before repeating the checks.

Legacy installations may use `$env:AUTOCAD_EXE` or run the Python module `solidworks_mcp.server` from `$env:SOLIDWORKS_MCP_HOME`. Keep these separate from the bundle. Do not attach to an active CAD session for ordinary drafting. For a requested native SLDPRT, follow the [SOLIDWORKS feature-tree workflow](solidworks-mcp.md).
