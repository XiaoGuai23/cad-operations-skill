# Pavement Structure CAD

## Use this workflow for

路面结构图, pavement cross-section diagrams, road layer drawings, CAD/DWG/DXF road structure details, layered cross-sections, thickness labels, dimensions, hatching, and title notes.

## Ground rules

- Treat all dimensions as millimeters unless the user says otherwise.
- Preserve true layer thickness in labels even when vertical exaggeration is used for readability.
- Generate files in the active workspace, not in the skill directory.
- For Chinese road drawings, use Chinese labels by default and include material + thickness, e.g. `AC-13C 细粒式沥青混凝土 4cm`.
- If requirements are incomplete, make explicit assumptions and keep them editable in the JSON spec.

## DXF-first workflow

Set the optional JSON field `font` to a font filename agreed with the recipient. The A3 generator uses it for FANGSONG. The model-space script uses it for CNSTYLE in both R2010 and R12 and rejects paths and control characters. Both generators preserve an explicit filename even if the font is missing locally. The file reference does not install or embed a font in the DXF.

When `font` is omitted, the project checks the characters used in new R2010 pavement drawings before saving. If the default FANGSONG or CNSTYLE lacks glyphs and a local font covers the full set, the new style uses that font's filename. A standalone script without the project font tools and the standard-library R12 writer cannot verify coverage.

Check the chosen font on the recipient's CAD workstation, especially for ⌀, Ø, ∅, ± and °. Compare the drawing number and thickness values in both the main PDF and the DWG replot at print size. Different font widths can move a label even when the source text and insertion point match. If a project requires a particular font, retain it and resolve any printing differences in a separate proof.

1. Extract road type, width, layer order top-to-bottom, material names, thicknesses, slope/crown, base/subbase/subgrade notes, drawing scale, and title block text.
2. Create a JSON spec in the workspace, e.g. `路面结构图_spec.json`.
3. Generate the A3 drawing, PNG preview and audit in a new output directory.

```powershell
cad-skill generate-pavement --spec 路面结构图_spec.json --out output/pavement-01 --json
```

4. Reopen the DXF, check dimensions against the JSON and inspect the PDF at print size. Use a trusted CAD installation for interactive checks. Record the reader and any missing evidence.
5. For revisions, update the JSON and regenerate to a fresh path. Material leaders, standalone totals and hatch boundaries are independent objects. Editing one dimension does not rebuild the section.

The source checkout also provides two Python scripts. `scripts/generate_pavement_cad_ezdxf.py` creates the A3 DXF. `scripts/generate_pavement_cad.py` draws in model millimetres and supports the optional crown sketch. The following options apply to those scripts only.

- `spec` positional JSON file.
- `--out OUT`
- `--open`
- `--acad ACAD`

## JSON schema

All physical dimensions default to millimetres. The top-level `units` sets the default for explicit `width` and `layers[].thickness`. Override them with `width_unit` or `layers[].unit`. Supported values are `mm`, `cm` and `m`. When `width` is absent the keys `width_m`, `width_cm` and `width_mm` are checked in that order. Paper coordinates always use millimetres.

```json
{
  "title": "路面结构图",
  "project": "工程名称",
  "designer": "设计",
  "reviewer": "复核",
  "date": "2026-05-14",
  "drawing_no": "LM-01",
  "output_basename": "pavement_structure",
  "units": "mm",
  "width": 10000,
  "vertical_exaggeration": 5,
  "scale_note": "竖向放大5倍示意，结构层厚度和路面宽度以标注为准",
  "centerline": true,
  "surface_slope_percent": 1.5,
  "layers": [
    {"name": "细粒式沥青混凝土", "material": "AC-13C", "thickness": 40, "color": 1, "hatch": "diagonal", "note": "上面层"}
  ],
  "annotations": ["未注明单位均为 mm", "结构层厚度以施工图为准"]
}
```

Common defaults:

- `width`: `10000`
- `vertical_exaggeration` defaults to `5` in the model script. The A3 workflow uses 0.10 paper mm per mm of thickness if both scale settings are omitted. With explicit exaggeration E the A3 factor is `0.01 * E`, or `paper_vscale * E / 10` if a custom paper scale is supplied. Paper width fits the nominated span independently.
- `output_basename`: derived from `title`
- The model script declares layer colours from `layers[].color` or cycles through AutoCAD colour indexes.
- `hatch`: `diagonal`
- `units`: `mm`
- `centerline`: `true`

## Editable dimensions and compatibility

The ezdxf outputs use native DIMENSION and HATCH. The dimension style stores the conversion factor (DIMLFAC). The dimension text contains a live measurement token with the unit, such as `<>cm`. Multiply the definition-point distance by the effective DIMLFAC to obtain the nominal value in the displayed unit. At fivefold exaggeration, a 40 mm layer spans 2 mm on the default A3 sheet or 200 mm in the model. Both display 4 cm. Verify the value again after reopening DWG and regenerating the dimension.

The generated measurement styles use six decimal places, suppress trailing zeros and set DIMRND to 0.000001 in the displayed unit. This keeps fractional measurements such as 21.5 mm and 10.5 m intact when ezdxf reloads a saved style and regenerates the dimension. Compare the rendered label, the effective style and the definition points after conversion. A cached label can look correct even when the scale has changed.

Without ezdxf the standalone script falls back to R12 LINE and TEXT with code page 936 and Unicode escapes. Keep the millimetre convention in the accompanying spec because R12 has no reliable drawing-unit header. Require HATCH and DIMENSION in project rules when those native objects are part of delivery. The fallback cannot meet those requirements.

For an R12 PDF, the file reader and the preloaded drawing interface decode the same printable Unicode escapes in TEXT, ATTRIB and ATTDEF. A preloaded drawing retains unsaved changes for this plot. The renderer works on a private copy if decoding is necessary. A formal delivery still uses the saved source file. Check ⌀12, Ø and ∅ on both the main PDF and the independently rendered copy before handoff.

## Layer examples

Asphalt pavement:

```json
"layers": [
  {"name": "细粒式沥青混凝土", "material": "AC-13C", "thickness": 40},
  {"name": "中粒式沥青混凝土", "material": "AC-20C", "thickness": 60},
  {"name": "粗粒式沥青混凝土", "material": "AC-25C", "thickness": 80},
  {"name": "水泥稳定碎石基层", "material": "5% 水泥稳定碎石", "thickness": 200},
  {"name": "级配碎石底基层", "material": "级配碎石", "thickness": 180}
]
```

Cement concrete pavement:

```json
"layers": [
  {"name": "水泥混凝土面板", "material": "C35 水泥混凝土", "thickness": 260},
  {"name": "水泥稳定碎石基层", "material": "5% 水泥稳定碎石", "thickness": 180},
  {"name": "级配碎石底基层", "material": "级配碎石", "thickness": 150}
]
```

## Quality checklist

- Layer order is top-to-bottom.
- Thickness labels match the source requirements.
- Total structural thickness is shown if requested or useful.
- Width dimension is shown.
- Vertical exaggeration note is present when not 1:1.
- DXF exists, is non-empty, and opens in AutoCAD/FreeCAD/viewer.
