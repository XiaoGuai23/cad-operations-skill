---
name: cad-electrical-sld
description: Use when generating or auditing electrical substation main single-line diagrams (电气主接线图 / 一次接线图 / SLD) across single, sectionalized, double, inner-bridge (内桥), outer-bridge (外桥), and 3/2 breaker (二分之三) topologies, computing IEC 60909 3-phase short-circuit & breaker dynamic/thermal stability checks, or drafting DC breaker anti-pumping secondary control and terminal strip DXF schematics. Do not use for PCB layout, indoor architectural lighting plans, or mechanical/civil/HVAC/WWTP drafting.
---

# Electrical Substation Main SLD

Generate layered, editable DXF, vector PDF, and lossless SVG substation main
single-line diagrams from voltage levels, busbar schemes, and bay schedules from
**any working directory**, paired with automated feeder/equipment count verification.

## Workflow (CWD-Independent Global CLI & MCP)

1. **Prepare or Edit Bay Schedule JSON**:
   - Start from [electrical_sld_spec.json](../../examples/electrical_sld_spec.json) (supports `single` 单母线, `sectionalized` 单母分段, `double` 双母线, `inner_bridge` 内桥接线, `outer_bridge` 外桥接线, and `one_and_half` 3/2断路器接线; omitting `--spec` uses the built-in 110kV/35kV dual-transformer template).
2. **Generate Multi-Format SLD (`DXF` + `SVG` + `PDF` + `PNG` + Process Journal)**:
   - CLI: `cad-skill generate-sld --spec <electrical_sld_spec.json> --out output/sld --stem main_sld`
   - MCP: `cad_generate_electrical_sld`
3. **Verify Labels, `EQUIP` Equipment Geometry & Bus Connectivity**:
   - For title-only revisions of large diagrams, inspect the new title fields and compare the retained bay geometry with the schedule. Reopen the saved DXF for the independent check. The optional C++17 reader and topology kernels retain the Python audit rules.
   - CLI: `cad-skill audit-sld output/sld/main_sld.dxf --expect 110kV=3 --expect 35kV=6 --expect 主变=2 --json`
   - Reports `label_checks`, `equipment_checks` (`EQUIP` entity & transformer winding circle counts), and `connectivity_checks` (busbar segments & bay tap landings) separately; pass `--labels-only` only when checking text labels alone (`status="labels_passed_equipment_unverified"`, `"标签通过、设备未核验"`).
   - Compare the exported DXF, SVG and PDF labels with the bay schedule, including rotation and the exact diameter character. Check dense feeder labels and the drawing frame on the final page. Review open ends at device symbols against the intended connection before editing any wire.
4. **IEC 60909 Short-Circuit Stability & DC Secondary Control Schematics (`cad_electrical_analysis`)**:
   - Run `cad_electrical_analysis(mode="short_circuit")` for 3-phase symmetrical `Ik''`, peak `ip`, thermal `Ith^2*t`, and HV/LV breaker checks, or `mode="secondary_schematic"` for audited A3 DC110V/220V trip/close anti-pumping (`TBJ`) + `1XD` terminal strip DXFs.

## Scope & Negative Trigger Boundaries (`Do not use for...`)

- **Do not use for**: Ring-bus (`环形接线`) topologies (explicitly rejected by schema validation), PCB routing, building floor-plan lighting layouts, mechanical/3D parts (`cad-2d-geometry`), bridges (`cad-civil-bridge-road`), HVAC heating (`cad-hvac-heating`), or WWTP hydraulics (`cad-environmental-water`).

## References

> Flat install (`.agents/skills/` or `~/.agents/skills/`): run `python scripts/sync_agent_skills.py --dest .agents/skills` (or `--global`) so `../../references/` & `../../examples/` rewrite to `../cad-operations/...`, or read packaged copies under `cad_skill_core/web_assets/docs_bundle/`.

- [Electrical Main SLD Guide](../../references/electrical-main-sld.md)
