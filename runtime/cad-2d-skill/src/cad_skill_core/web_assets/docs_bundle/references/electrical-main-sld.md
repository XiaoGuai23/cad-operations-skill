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

The script accepts UTF-8 JSON with or without a byte order mark. Use a file stem without a path. It refuses existing output names and renders the requested formats in a temporary directory before publication. If a second job claims a name during publication, review any files listed in the error and retry with a fresh stem. The DXF journal is published last. Check its SHA-256 against the delivered DXF.

Read generation and audit output with a JSON parser. A legacy Windows pipe can carry escaped Unicode. The decoded paths, Chinese text and diagnostic fields keep their original characters.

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

- For a large sheet, report whether the optional C++17 extensions were available. Build from source with `CAD_SKILL_BUILD_SLD=1` to enable both kernels. The default package uses Python. Complex records and older code pages follow the standard reader when a fast decoder cannot verify their format.
- Keep a cold disk audit separate from revision export timing. Verify the native entity handles, title-block XDATA and Chinese labels again after changing the schedule, font or layers. Report a labels-only result as partial verification.

Run after every non-trivial generation or coordinate edit:

- Bay counts exactly match the requirement.
- On compact single-level sheets, check the title block below terminal transformer branches. Where there is sufficient headroom, the layout uses the area above the title block. Verify that transformer labels clear nearby windings and PT leads, and that the taps remain on their assigned sections in the requested order. The layout estimates label widths and retains the previous placement method when the clear spans are too short. Always review dense sheets with the intended font.
- Check both sides of each feeder breaker and PT disconnector where collinear WIRE leads meet the outer symbol ports. A small gap or overlap can be hidden by the plotted lineweight. The generator now derives those endpoints from the symbol scale and centre. Check legacy drawings separately. Preserve open contacts, equipment graphics and jumpers when reviewing gap warnings.
- Every tap lands on the intended bus section, not in the physical sectionalizing gap or beyond bus endpoints.
- Different voltage levels are not directly wired except through intended transformer paths.
- Every intentional bus tap and branch join has an explicit conductor and visible junction dot.
- No junction dot appears where conductors only visually cross.
- Accidental non-connection crossings are removed or clearly bridged.
- Review `OPEN_CONTOUR_GAP` findings against the schematic and run `cad-skill audit-sld <drawing.dxf> --json` on the source and readback. Keep intentional openings in disconnectors and equipment symbols. Never snap every nearby endpoint on a schematic. Check blank title cells against the requested title fields before release.
- Labels render in Chinese without raw newline squares, mojibake, or overlaps.
- Check the plotted clearance between adjacent horizontal feeder labels and the margins of the title, drawing number and date cells. The generator estimates glyph advances relative to the DXF capital-letter height. Font substitutions can change the actual widths, so inspect the printed sheet after a font change.
- Check the inside frame, the sloping arrow wings and the first digits of each bus voltage on both plots. The horizontal divider above the drawing number ends at the central column. It must leave the four metadata rows on the left intact. Text outlines on a replot may prevent extraction even when the glyphs are visible.
- If title/title block is removed, keep the right-bottom area intentionally blank or relayout deliberately.

## Delivery checklist

- For a dense sheet, compare the incoming transformer taps with the outgoing feeders on each bus section. A feeder must be distinguishable from the transformer connection. The generator reserves nearby space for rotated labels, arrowheads and the transformer windings. Verify the printed cap height against the project's scale and legibility requirements.
- After the connectivity audit, inspect `connectivity_checks.bus_band_counts` in `audit_electrical_sld` or under `sld_audit` in the bundle audit. Entries follow horizontal bus bands from top to bottom. Compare `section_feeder_counts` from left to right with the specified circuit schedule. Check `feeder_branch_count` and `feeder_breaker_branch_count` against the intended topology. These counts come from recognized geometry. An empty list gives no branch count evidence.
- For output containing ⌀, Ø or ∅, check `symbol_font` in the generator script's JSON or the bundle's `audit.json`. Both paths require one font covering all printed characters. Confirm the same characters in DXF, SVG and PDF. The viewing workstation needs the matching face. Direct low-level DXF and SVG exporter calls retain legacy Φ substitution unless supplied with a verified Unicode font.
- Bus captions are placed after the wire routes are known. Review the `bus-captions` drafting stage. Enable the visual gate to flag conductors on WIRE or BUS crossing labels on TEXT (`TEXT_WIRE_OVERLAP`). Review the redline handles and the rendered sheet for crowded bays, arrows and clearances.
- Check nominal TEXT heights at the intended plot scale. On 1:1 sheets, small horizontal feeder, PT and compact transformer captions below 1.5 mm can grow to 1.8 mm when space allows. Tight margins or bay spacing can leave smaller text. Review the plotted characters and clearances against the project lettering requirements. These placement values do not certify a minimum printed size.
- DXF opens or is syntactically valid with `ezdxf.readfile`.
- PDF exists and page size matches the requested/assumed sheet.
- SVG/PNG preview exists when useful for visual review.
- Preview shows border, title block if requested, bus labels, bay labels, transformers/equipment, and no major overlaps.
- Assumptions about voltage levels, bay counts, topology, conductor specs, or title fields are stated.
