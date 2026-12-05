# Electrical Main SLD CAD

## Use this workflow for

电气主接线图、一次接线图、单线图、变电站主接线、配电系统图, SLD/one-line diagrams, bus arrangements, transformers, feeders, PT/CT, disconnectors, circuit breakers, earthing switches, reactors, capacitors, and title-block CAD/PDF deliverables.

## Standards and style basis

Use these as drafting references, not copied standard text:

- Symbol style: GB/T 4728 / IEC 60617.
- Documentation rules: GB/T 6988.1 / IEC 61082-1.
- Sheet/title block style: GB/T 14689 and GB/T 10609.1 when formal Chinese drafting style is requested.
- Default visual style: black lines, single-line conductors, open switch contacts, transformer circles, horizontal busbars, lower-right Chinese title block.

## Generation command

```powershell
python scripts/make_main_sld.py examples/electrical_sld_spec.json --outdir output/sld --stem main_sld
```

CLI options verified:

- `spec` positional JSON specification.
- `--outdir OUTDIR`
- `--stem STEM`
- `--no-dxf`, `--no-pdf`, `--no-svg`

Minimal spec:

```json
{
  "title": "电气主接线图",
  "sheet": {"width_mm": 440, "height_mm": 317},
  "title_block": {"专业": "电气", "比例": "示意", "日期": "2026-05-28"},
  "voltage_levels": [
    {"name": "110kV", "bus": "单母线", "feeders": ["出线1", "出线2", "出线3"], "transformers": ["1#主变", "2#主变"]},
    {"name": "35kV", "bus": "单母分段", "feeders": ["出线1", "出线2", "出线3", "出线4"], "pt": 2, "reactors": 2, "capacitors": 2}
  ]
}
```

## Requirement extraction

Capture or infer explicitly:

- Voltage levels: up to 3 voltage levels per sheet, e.g. `220kV/110kV/35kV` or `110kV/35kV`.
- Supported bus arrangements per voltage (`BusTopology` enum): `single` (`单母线`), `sectionalized` (`单母线分段` / `单母分段`), `double` (`双母线`), `inner_bridge` (`内桥` / `内桥接线`), `outer_bridge` (`外桥` / `外桥接线`), and `one_and_half` (`3/2断路器` / `3/2接线` / `一台半断路器`).
- Unknown or unimplemented topologies (`ring` / `环形接线`, `double_bus_bypass` / `双母线带旁路`) are strictly rejected with a field-named validation error rather than silently falling back to single bus.
- Bays: incoming lines, outgoing feeders, bus coupler/section, main transformers, reactors, capacitors, PT/VT, grounding switches.
- Labels: bay names, equipment numbers, bus conductor specs such as `35kV TMY-125×10`, title-block fields.
- Deliverables: DXF, PDF, SVG, PNG preview, or all.

Ask only when a missing value changes topology or engineering meaning. Otherwise proceed with visible assumptions.

## Supported topology patterns

- **Single bus / 单母线 (`single`)**: one horizontal bus, simple feeder bays.
- **Single bus sectionalized / 单母线分段 (`sectionalized`)**: two bus sections with section/coupler bay; split feeders and PT/reactive devices per section.
- **Double bus / 双母线 (`double`)**: two parallel busbars (`I母` / `II母`) with bus-tie breaker (`母联`) and dual selector disconnectors per bay; use for 110kV/220kV+ when flexibility matters.
- **Inner bridge / 内桥接线 (`inner_bridge`)**: two circuits linked on the transformer (inner) side via bridge breaker (`内桥QF`), circuit breakers (`QF`) in incoming line bays, and disconnector-only HV main transformer branches (3 HV breakers for 2 lines + 2 transformers).
- **Outer bridge / 外桥接线 (`outer_bridge`)**: two circuits linked on the incoming-line (outer) side via bridge breaker (`外桥QF`), disconnector-only incoming line bays, and circuit breakers (`QF`) in HV main transformer branches (3 HV breakers for 2 lines + 2 transformers).
- **3/2 breaker / 3/2断路器接线 (`one_and_half`)**: two parallel busbars (`I母` / `II母`) linked by shared 3-breaker strings, with every two circuits (lines/transformers) sharing one 3-breaker string (e.g. 2 lines + 2 transformers = 2 strings = 6 breakers).
- **Transformer-linked multi-voltage**: highest voltage at top, transformers in transition area, lower-voltage buses below.

> Unsupported topologies (`环形接线 / ring`, `双母线带旁路 / double_bus_bypass`) return an explicit error naming the field (`voltage_levels[i].bus` or `topology`) so callers never receive a different wiring scheme silently.

Bay order heuristics: line bays left-to-right, transformers near center, PT near bus ends/sections, capacitors/reactors under 35kV buses, coupler near section split.

## Symbol conventions

- Busbar: horizontal line, thicker than branch conductors.
- Feeder/line: single vertical or horizontal conductor with terminal arrow/label.
- Circuit breaker: consistent contact/rectangle in series.
- Disconnector/isolator: open knife contact in series.
- Earthing switch: contact to ground symbol.
- Transformer: two/three overlapping circles, labelled `1#主变`, `2#主变`.
- PT/VT: transformer/circle symbol connected to bus, labelled `PT` or `母线PT`.
- Reactor: coil/zigzag/repeated loop marks.
- Capacitor bank: capacitor plate/stacked group.
- Surge arrester: arrester to ground if required.

## Connection audit checklist

Run after every non-trivial generation or coordinate edit:

- Bay counts exactly match the requirement.
- Every tap lands on the intended bus section, not in the physical sectionalizing gap or beyond bus endpoints.
- Different voltage levels are not directly wired except through intended transformer paths.
- Every intentional bus tap and branch join has an explicit conductor and visible junction dot.
- No junction dot appears where conductors only visually cross.
- Accidental non-connection crossings are removed or clearly bridged.
- Labels render in Chinese without raw newline squares, mojibake, or overlaps.
- If title/title block is removed, keep the right-bottom area intentionally blank or relayout deliberately.

## Delivery checklist

- DXF opens or is syntactically valid with `ezdxf.readfile`.
- PDF exists and page size matches the requested/assumed sheet.
- SVG/PNG preview exists when useful for visual review.
- Preview shows border, title block if requested, bus labels, bay labels, transformers/equipment, and no major overlaps.
- Assumptions about voltage levels, bay counts, topology, conductor specs, or title fields are stated.
