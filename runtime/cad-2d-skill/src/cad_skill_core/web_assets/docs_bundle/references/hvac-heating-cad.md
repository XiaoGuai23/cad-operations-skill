# HVAC Hot-Water Heating CAD & Tianzheng Proxy Reconstruction (`GB/T 50114-2010`)

Generate multi-story building hot-water heating construction drawing sets (`暖施-01` through `暖施-05`) from a single validated `HeatingNetworkModel`, and reconstruct real-world Tianzheng (`TArch` / `T20` `TCH_*` / `TDb*`) `ACAD_PROXY_ENTITY` architectural base maps saved with `PROXYGRAPHICS=0` without requiring commercial Tianzheng plugins.

---

## 1. Unified Topological Model (`HeatingNetworkModel` / `hvac-network-model/v1`)

All floor plans, oblique axonometric system diagrams, and equipment/radiator schedules consume one `HeatingNetworkModel` JSON (`cad_skill_core.hvac.models`) so riser IDs, radiator counts, pipe diameters, elevations, slopes, and valve counts never drift across sheets:

- **`RiserGroupNode` (`risers`)**: Vertical double-pipe supply + return riser pairs (`L1..Ln`), storing `side` (`north | south | west_end | east_end`), `bay_index`, `x_mm`/`y_mm` relative to `building_origin_mm`, `floors_served`, `heat_load_w`, `flow_kg_h`, `sections_by_floor`, `diameters_by_segment`, and `balancing_valve_dn`.
- **`RadiatorGroupNode` (`radiators`)**: Per-floor room or corridor radiator stations (`node_id`, `floor`, `room_id`, `riser_id`, `model`, `total_sections`, `group_sections` series split tuple, `x_mm`, `y_mm`, `z_floor_m`, `branch_dn`, `is_corridor`).
- **`PipeSegmentEdge` (`pipe_segments`)**: Directed 3D segments across `entrance_supply_riser`, `supply_main`, `return_main`, `total_return_main` (reverse-return loop `Z1`), `riser_supply`, `riser_return`, `branch_supply`, `branch_return`, and `expansion_pipe` with `dn`, `start_xyz_mm`, `end_xyz_mm`, `nominal_length_m`, `flow_kg_h`, `slope`, `from_node`, and `to_node`.
- **`SpecialtyDeviceNode` (`devices`)**: `thermal_entrance`, `circulating_pump`, `expansion_tank`, `square_compensator`, `fixed_anchor`, `air_vent`, `drain_valve`, `balancing_valve`, and `gate_valve`—used by the drafter to derive equipment callouts, flow/head specs, and tank elevations dynamically without project hardcoding.
- **`ScheduleEntry` (`schedule_entries`)**, **`design_notes`**, and **`discrepancy_notes`**: Populate the 3-column GB/T 50114 specification, legend, and material schedule sheet (`暖施-05`).
- **`validate_heating_network_model(model)`**: Verifies riser existence, radiator-to-riser ownership, `sum(group_sections) == total_sections`, supply/return branch completeness, whole-building section/group conservation, and supply-to-return loop short-circuit prevention (ignoring empty node strings `""` while catching non-radiator `branch_supply.to_node` / `branch_return.from_node` bypasses).

---

## 2. Tianzheng (`T20` / `TArch`) Dynamic Proxy Reconstruction (`tianzheng_proxy.py`)

When an architectural `.dwg` / `.dxf` is saved in Tianzheng with `PROXYGRAPHICS=0` (8-byte empty proxy header), standard CAD tools lose walls, doors, windows, columns, stairs, and room labels. `reconstruct_tianzheng_entities_in_doc` restores editable CAD geometry onto muted `ARCH-*` layers:

1. **Dynamic `doc.classes` Dispatch (`class_by_id`)**: Maps `500 + idx` (and explicit `class_id` attributes) to `(dxf_class_name, cpp_class_name)` so `TCH_WALL`/`TDbWall`, `TCH_OPENING`/`TDbOpening`, `TCH_RECTSTAIR`/`TDbRectStair`, `TCH_COLUMN`/`TDbColumn`, and `TCH_TEXT`/`TCH_MTEXT` dispatch accurately regardless of DWG class table ordering—falling back to `WALL`, `DOOR`/`WINDOW`/`A-*`, `STAIR`, `COLUMN`, and `*TEXT*` layers only when `cid` is absent from `doc.classes`, and never misclassifying known unsupported classes (`TCH_DIMENSION2`, `TCH_AXIS_LABEL`, `TCH_CURTAIN_WALL`).
2. **Zero & Non-Zero Elevation Wall Decoding**: Decodes XOR-masked IEEE-754 `<6d` `(x1, y1, z1, x2, y2, z2)` wall centerlines across both `z1 == z2 == 0` and non-zero story elevations (`z1 == z2 != 0`) by inferring candidate XOR masks from mantissa zero bytes and exponent high bytes, then generating double-line `ARCH-WALL` segments cleanly interrupted at door/window jambs (`ARCH-WINDOW`, `ARCH-DOOR`).
3. **Wide Coordinate Bounds & Selective Proxy Retention**: Estimates bounds from `LINE`, `INSERT`, `LWPOLYLINE`, `POLYLINE`, `CIRCLE`, `ARC`, and `$EXTMIN`/`$EXTMAX` (defaulting to `±1e11 mm` for CGCS2000 coordinates). With `remove_proxies=True` (default), **only `reconstructed_handles` are deleted**, preserving unsupported Tianzheng dimension/axis proxies intact unless `remove_all_proxies=True` is explicitly passed.
4. **DoS & Bitstream Hardening**: Enforces a `64 KiB` per-entity group-code `310` cap, an `8 MiB` document proxy budget, graceful malformed-hex handling, and byte-level `_shift_bytes` window scanning.

---

## 3. Standard 5-Sheet Deliverable Set & `GB/T 50114-2010` Layering

| Sheet No. | Drafter Entrypoint | Scale / Paper | Primary Layers & Content |
| --- | --- | --- | --- |
| `暖施-01` | `generate_hvac_floor_plan_sheet(..., plan_mode="ground_1f")` | `1:100` (A1) | Reconstructed `ARCH-*` gray base + trench `return_main` (`HVAC-PIPE-RETN`, thick dashed `0.60 mm`), reverse-return `total_return_main` (`HVAC-PIPE-RETN-TOTAL`, thick dash-dot `0.60 mm`), thermal entrance & pumps, risers, ground-floor radiators |
| `暖施-02` | `generate_hvac_floor_plan_sheet(..., plan_mode="standard_2_4f")` | `1:100` (A1) | Standard intermediate floor radiators, series-paired callouts, `HVAC_VALVE_TRV` / `HVAC_VALVE_LOCK` branches, collision-free `SmartLabelPlacer` riser & section tags |
| `暖施-03` | `generate_hvac_floor_plan_sheet(..., plan_mode="top_5f")` | `1:100` (A1) | Overhead `supply_main` (`HVAC-PIPE-SUPP`, thick solid `0.60 mm`), square compensators, fixed anchors, roof expansion tank, top-floor radiators |
| `暖施-04` | `generate_hvac_axonometric_sheet` | Schematic (A0) | Calibrated `正面斜二测` (45° oblique Y depth) full-system diagram showing dynamic floor elevation lines, all double-pipe risers, all room & corridor radiators, balancing/air-vent/drain valves, thermal entrance, and roof expansion tank |
| `暖施-05` | `generate_hvac_notes_and_schedule_sheet` | NTS (A1) | 3-column layout: Design Notes & Principal Parameters Table, Vector `GB/T 50114-2010` Graphical Legend & Riser/Floor Section Matrix, Equipment/Material Schedule & Review Notes |

Every DXF write uses same-directory `NamedTemporaryFile` + deterministic metadata (`save_dxf_deterministic`) + `doc.audit()` + `os.replace`.

---

## 4. CLI Subcommands & MCP Tools (`--domain hvac`)

### CLI (`cad-skill`, CWD-Independent)

```bash
# 1. Reconstruct Tianzheng T20/TArch binary proxy walls/doors/windows/columns/stairs/texts
cad-skill reconstruct-tianzheng arch_base.dwg --out output/hvac/arch_clean.dxf --json

# 2. Generate all 5 GB/T 50114-2010 HVAC construction sheets (暖施-01 .. 暖施-05)
cad-skill generate-hvac \
  --model path/to/heating_network_model.json \
  --base-dxf output/hvac/arch_clean.dxf \
  --out output/hvac/dxf \
  --json

# 3. Audit single HVAC DXF or full 5-sheet set (topology, risers, dynamic DNs, TEXT/MTEXT glyphs & 0 overlaps)
cad-skill audit-hvac path/to/heating_network_model.json --dxf-dir output/hvac/dxf --json
```

### MCP Tools

- **`cad_reconstruct_tianzheng`**: Converts `.dwg`/`.dxf` Tianzheng proxy baselines into clean editable `ARCH-*` DXF layers and returns reconstruction/preservation counts.
- **`cad_generate_hvac`**: Validates `HeatingNetworkModel` and generates `暖施-01`..`暖施-05` DXF sheets (plus optional PDF/PNG previews).
- **`cad_audit_hvac`**: Runs `audit_hvac_drawing_set` or `audit_single_hvac_dxf` (fails with `EMPTY_DRAWING_SET` when no sheets are supplied, scans `TEXT`/`MTEXT`/`ATTRIB`, checks dynamic `model.pipe_segments` `DN*` callouts, B&W linetype distinction, Unicode glyph coverage, and horizontal label overlaps).
