<div align="center">

<h1>CAD Operations Skill</h1>

<p><b>Mechanical, civil, environmental and electrical CAD drafting and revision</b></p>

<p>
  <a href="README_ZH.md"><b>简体中文</b></a> ·
  <a href="README.md"><b>English</b></a> ·
  <a href="#quick-start"><b>Quick Start ↓</b></a> ·
  <a href="#launch-local-studio"><b>How to Launch Studio ↓</b></a>
</p>

</div>

<!-- Four Equal-Weight Discipline Engineering Catalog Cards (Blue / Ochre / Green / Purple Thin Rules, Shared Text-Free White CAD Crops) -->
<table>
  <tr>
    <td width="50%" valign="top">
      <a href="#mechanical-drafting"><img src="assets/showcase/zone-mechanical-cover.png" alt="Mechanical Drafting cover: 3D drilling jig solid silhouette" width="100%"/></a><br/>
      <b>⚙️ Mechanical Drafting</b><br/>
      Draft part and assembly drawings, build watertight 3D models, and revise targets from comments.<br/>
      <a href="#mechanical-drafting"><b>See Flange Hole Revision ↓</b></a>
    </td>
    <td width="50%" valign="top">
      <a href="#civil-engineering"><img src="assets/showcase/zone-civil-cover.png" alt="Civil Engineering cover: Highway T-girder and crowned bridge deck cross-section" width="100%"/></a><br/>
      <b>🌉 Civil Engineering</b><br/>
      Run highway T-girder bridge checks &amp; 22-sheet CAD albums, and draw layered road pavement sections.<br/>
      <a href="#civil-engineering"><b>See Bridge CAD Album ↓</b></a>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <a href="#environmental-science"><img src="assets/showcase/zone-environmental-cover.png" alt="Environmental Science cover: Adjacent WWTP treatment units, water line, and water-level elevation" width="100%"/></a><br/>
      <b>💧 Environmental Science</b><br/>
      Inspect the WWTP hydraulic &amp; sludge elevation sample and see how process &amp; piping sheets are built per project.<br/>
      <a href="#environmental-science"><b>See WWTP Elevation Sheet ↓</b></a>
    </td>
    <td width="50%" valign="top">
      <a href="#electrical-engineering"><img src="assets/showcase/zone-electrical-cover.png" alt="Electrical Engineering cover: Busbar, main transformer, and downstream feeder branches" width="100%"/></a><br/>
      <b>⚡ Electrical Engineering</b><br/>
      Generate and verify substation main single-line diagrams from busbar and equipment schedules.<br/>
      <a href="#electrical-engineering"><b>See Substation Main SLD ↓</b></a>
    </td>
  </tr>
</table>

---

## Mechanical Drafting

Generate mechanical engineering drawings, build watertight 3D models, or revise targeted objects from project briefs, dimension tables, or existing baselines.

| Capability | What It Does |
| --- | --- |
| **2D Part &amp; Assembly Drawings** | Draft orthographic and sectioned views of flanges, shafts, gears, and fixtures with dimensions, technical notes, title blocks, and BOM tables. |
| **3D Modeling &amp; 2D Projection** | Export STEP, STL, and GLB solids plus projected 2D views from supported part parameters. Native SolidWorks files are rebuilt and saved via a local installation. |
| **Surgical Local Revision** | Click or marquee-select targets to resize holes, chamfer/fillet corners, or move annotations, then inspect the Red/Green overlay diff and scope verification. |

**From drawing to redline · 4 × Ø12 → Ø18 mm**

![From drawing to redline](assets/showcase/flange-redline.gif)

In local Studio, open the mechanical 2D tab and choose **法兰制图与圈改**. Replay the drawing, mark one hole and review the four proposed targets. Deselect individual holes before applying and downloading the revised DXF.

<p align="center">
  <a href="assets/showcase/demo-mechanical-revise-result.png"><img src="assets/showcase/demo-mechanical-revise-result.png" alt="Mechanical revision result: right bolt hole resized from Φ12 to Φ16 with Red/Green overlay diff and measured verification" width="96%"/></a><br/>
  <sub><b>Result: Connecting Flange Single-Hole Resize (<code>Φ12 → Φ16 mm</code>)</b> — Solid green marks the measured new hole, dashed red marks the prior contour, with 0 collateral edits across the other 5 holes and outer rim. See also <a href="assets/showcase/jig-assembly-3d.png">3D Jig Assembly</a>, <a href="assets/showcase/jig-assembly-2d.png">2D Sectioned Assembly</a> &amp; <a href="assets/showcase/cam-toolpath-3d.png">CAM Toolpath</a>.</sub>
</p>

- **Required Inputs**: Part dimensions, required views, and tolerance rules; local revision also takes the current `DXF` baseline plus comments.
- **Deliverables**: Editable part `DXF`, 3D `STEP/GLB`, 2D `PNG/SVG` previews, `revised.dxf` Red/Green diff, and `acceptance-report.json`.

<details>
<summary><b>▶ View the Φ12 → Φ16 Hole Revision Process (6–9s Animated GIF)</b> · <a href="assets/showcase/demo-mechanical-revise-result.png">Open Full-Size Diff</a></summary>
<br/>
<p align="center">
  <img src="assets/showcase/demo-mechanical-revise.gif" alt="Mechanical surgical revision animation: selecting the Φ12 hole, resizing to Φ16, and reading the live acceptance report" width="96%"/>
</p>
</details>

**Next Steps**　[Sample Input (`project_brief.md`)](examples/project_brief.md) · [2D Drafting Guide](companion-skills/cad-2d-geometry/references/new-drawing-workflow.md) · [3D &amp; SolidWorks Guide](references/solidworks-mcp.md) · [Revision Tools Guide](references/revision-tools.md)

---

## Civil Engineering

Covers highway T-girder bridges and road pavement structures from design parameters to multi-sheet CAD albums, calculation reports, and cross-section drawings.

| Capability | What It Does |
| --- | --- |
| **Highway Bridge Analysis &amp; Cross-Check** | Compute structural envelopes and 3D tendon checks from span and section inputs; compare item by item when independent Dr.Bridge/Midas FEM results are supplied. |
| **Construction CAD Album &amp; Thesis** | For the supported T-girder workflow, output 22 A3 CAD sheets, a bookmarked combined PDF, calculation book, Word report, and 300-DPI figures. |
| **Road Pavement Cross-Sections** | Draw layered DXF cross-sections from road materials, layer thicknesses, and cross-slope with distinct hatching and actual thickness callouts. |

<p align="center">
  <a href="assets/showcase/bridge-05-cross-section-2d.png"><img src="assets/showcase/bridge-05-cross-section-2d.png" alt="Civil Engineering result: Sheet 05 standard T-girder deck cross-section with 2% bidirectional crown" width="96%"/></a><br/>
  <sub><b>Result: 4×25 m Precast PC T-Girder Standard Cross-Section (Sheet 05)</b> — 5 C50 T-girders, 2% crowned deck pavement, and crash barriers synchronized across the 22-sheet A3 construction album.</sub>
</p>

- **Required Inputs**: Bridge span, girder count, section, and pier/abutment pile lengths (optional FEM tables), or road width, cross-slope, and layer materials/thicknesses. Includes both a standalone [`3×30m` river-crossing T-girder spec (`bridge_3x30m_spec.json`)](examples/bridge_3x30m_spec.json) and the full `4×25m` 22-sheet reference suite.
- **Deliverables**: 22 A3 bridge `DXF` sheets, bookmarked combined `PDF`, Word report `.docx`, 300-DPI calculation figures, and pavement `DXF`.

> [!WARNING]
> **Engineering Calculation Disclaimer**: All bridge hydraulic, load-distribution, internal-force envelope, and ULS/SLS reinforcement checks generated by this repository are intended **solely for educational demonstration, graduation thesis workflows, and preliminary cross-checking** — **never as a formal construction design basis**. Production construction drawings must be independently verified and stamped by a licensed structural engineer using certified commercial FEM software (e.g., Midas Civil / Dr.Bridge).

<details>
<summary><b>▶ View the Sheet 03 → 05 → 15 Album Tour Process (Animated GIF &amp; Full Album Samples)</b> · <a href="assets/showcase/bridge-05-cross-section-2d.png">Open Full-Size Cross-Section</a></summary>
<br/>
<p align="center">
  <img src="assets/showcase/demo-civil-album.gif" alt="Civil bridge album tour animation stepping through Sheet 03 Elevation, Sheet 05 Cross-Section, and Sheet 15 Pier" width="96%"/>
</p>

<table>
  <tr>
    <td width="33%" align="center">
      <a href="assets/showcase/bridge-03-elevation-2d.png"><img src="assets/showcase/bridge-03-elevation-2d.png" alt="Sheet 03 General Elevation" width="100%"/></a><br/>
      <sub><b>Sheet 03 · General Elevation (1:400)</b></sub>
    </td>
    <td width="33%" align="center">
      <a href="assets/showcase/bridge-09-tendon-coords-2d.png"><img src="assets/showcase/bridge-09-tendon-coords-2d.png" alt="Sheet 09 3D Tendon Coordinates" width="100%"/></a><br/>
      <sub><b>Sheet 09 · 3D Tendon Coordinates</b></sub>
    </td>
    <td width="33%" align="center">
      <a href="assets/showcase/bridge-15-pier-general-2d.png"><img src="assets/showcase/bridge-15-pier-general-2d.png" alt="Sheet 15 Double-Column Pier" width="100%"/></a><br/>
      <sub><b>Sheet 15 · Double-Column Pier</b></sub>
    </td>
  </tr>
</table>

<p align="center">
  <a href="assets/showcase/bridge-calc-figures-grid.png"><img src="assets/showcase/bridge-calc-figures-grid.png" alt="300-DPI Calculation Figures Grid" width="96%"/></a><br/>
  <sub><b>Auto-Generated 300-DPI Thesis &amp; Defense Figures</b> (3-scheme comparison, M/V envelopes, effective prestress curve, and pile-soil profiles). Additional sheets: <a href="assets/showcase/bridge-19-1-tie-beam-2d.png">Sheet 19-1 Tie-Beam Joint</a> &amp; <a href="assets/showcase/bridge-web-studio-ui.png">Web Studio Bridge Workbench</a>.</sub>
</p>
</details>

**Next Steps**　[Standalone 3×30m Bridge Spec (`bridge_3x30m_spec.json`)](examples/bridge_3x30m_spec.json) · [Pavement Sample Input (`pavement_structure_spec.json`)](examples/pavement_structure_spec.json) · [Bridge Album Guide](references/civil-bridge-engineering.md) · [Road Pavement Guide](references/pavement-structure-cad.md)

---

## Environmental Science

Focuses on wastewater treatment plants (WWTP) and water/sludge engineering: provides both a **parametric A3 WWTP hydraulic &amp; sludge elevation DXF generator** (with automated gravity-flow backwater and 50-year flood checks) alongside the published sample sheet, while marking yard piping and tank plans as **Custom by Project**.

| Capability | What It Does |
| --- | --- |
| **Hydraulic &amp; Sludge Elevation Sheet** · Sample Available + Parametric | Generate layered A3 WWTP elevation `DXF/PNG` sheets from plant capacity, unit water levels, and receiving flood stage with backwater audits ([`wwtp_hydraulic_spec.json`](examples/wwtp_hydraulic_spec.json)), or explore the published `1.3×10⁴ m³/d` sample. |
| **Process Flow Diagrams** · Custom by Project | Draft treatment sequences, flow directions, sludge lines, and recycle loops from confirmed unit and connection schedules. |
| **Site Plans, Yard Piping &amp; Unit Sections** · Custom by Project | Draft or revise yard piping networks and unit plans/sections from base drawings, manhole/pipe schedules, and confirmed tank dimensions. |

<p align="center">
  <a href="assets/showcase/municipal-elevation-2d.png"><img src="assets/showcase/municipal-elevation-2d.png" alt="Environmental Science sample sheet: 1.3×10⁴ m³/d WWTP hydraulic and sludge elevation layout" width="96%"/></a><br/>
  <sub><b>Published Sample &amp; Parametric Sheet: WWTP Hydraulic &amp; Sludge Elevation (Sample Available + Parametric DXF)</b> — Coordinates bar screens, grit chamber, biological basins, filtration/UV disinfection, and sludge thickening/dewatering elevations on one sheet.</sub>
</p>

- **Required Inputs**: Confirmed process sequence, unit IDs, and water/invert elevation tables (see [`examples/wwtp_hydraulic_spec.json`](examples/wwtp_hydraulic_spec.json)); site yard piping and tank plans (**Custom by Project**) also require base drawings and manhole/pipe schedules.
- **Inspectable Sample &amp; Deliverables**: Parametric A3 WWTP elevation `DXF/PNG` + hydraulic head-loss audit report, guided [Full WWTP Hydraulic Elevation Sheet](assets/showcase/municipal-elevation-2d.png) tour, and local revision + tiered acceptance on existing water/wastewater `DXF` baselines.

<details>
<summary><b>▶ View the Main Water Line → Sludge Line → SBR Elevation Zoom Tour (6–9s Animated GIF)</b> · <a href="assets/showcase/municipal-elevation-2d.png">Open Full-Size Elevation Sheet</a></summary>
<br/>
<p align="center">
  <img src="assets/showcase/demo-environmental-tour.gif" alt="Environmental WWTP elevation tour highlighting main water line, sludge line, and zoomed SBR design water levels" width="96%"/>
</p>
</details>

**Next Steps**　[Parametric WWTP Spec (`wwtp_hydraulic_spec.json`)](examples/wwtp_hydraulic_spec.json) · [Open Full-Size WWTP Sample](assets/showcase/municipal-elevation-2d.png) · [Env Companion Skill](companion-skills/cad-environmental-water/SKILL.md) · [Local Revision Guide](references/revision-tools.md) · [Review &amp; Environment Guide](references/review-and-environment.md)

---

## Electrical Engineering

Demonstrates substation main single-line diagrams (SLD) from voltage levels, busbar schemes, main transformers, and feeder lists through drafting and verification.

| Capability | What It Does |
| --- | --- |
| **Main SLD Generation** | Supports single-bus, sectionalized single-bus, and double-bus examples, laying out busbars, main transformers, and HV/LV feeder bays. |
| **Equipment Symbols &amp; Labels** | Draws and labels circuit breakers, disconnectors, voltage transformers, and capacitor banks complete with borders and title blocks. |
| **Connectivity Check &amp; Export** | Cross-checks feeder and transformer counts across voltage levels and exports DXF, PDF, and SVG while distinguishing automated count checks from visual junction/crossover review. |

<p align="center">
  <a href="assets/showcase/electrical-sld-2d.png"><img src="assets/showcase/electrical-sld-2d.png" alt="Electrical Engineering result: 110kV/35kV substation main single-line diagram" width="96%"/></a><br/>
  <sub><b>Result: 110kV/35kV Substation Main Single-Line Diagram</b> — Generated directly from the JSON bay schedule with 2 two-winding main transformers, sectionalized 35kV busbar, HV/LV feeders, PTs, and shunt capacitor banks.</sub>
</p>

- **Required Inputs**: Voltage levels, busbar arrangement, transformer count, and feeder/capacitor bay names and counts.
- **Deliverables**: Editable layered `DXF`, printable vector `PDF`, lossless `SVG`, and `audit_sld` count verification report.

<details>
<summary><b>▶ View the Bay Schedule → SLD Generation &amp; Junction Zoom Process (6–9s Animated GIF)</b> · <a href="assets/showcase/electrical-sld-2d.png">Open Full-Size SLD Sheet</a></summary>
<br/>
<p align="center">
  <img src="assets/showcase/demo-electrical-sld.gif" alt="Electrical substation SLD animation from bay schedule to full single-line diagram and magnified breaker/bus junction" width="96%"/>
</p>
</details>

**Next Steps**　[Sample Input (`electrical_sld_spec.json`)](examples/electrical_sld_spec.json) · [Electrical Main SLD Guide](references/electrical-main-sld.md)

---

## Shared Capabilities &amp; Access

Uses a modular **Router + 5 Discipline Companion Skills** architecture for low-token progressive loading: [cad-operations](SKILL.md) handles intent routing and safety guardrails, delegating domain specifics to [cad-2d-geometry](companion-skills/cad-2d-geometry/SKILL.md), [cad-revision-and-acceptance](companion-skills/cad-revision-and-acceptance/SKILL.md), [cad-civil-bridge-road](companion-skills/cad-civil-bridge-road/SKILL.md), [cad-electrical-sld](companion-skills/cad-electrical-sld/SKILL.md), and [cad-environmental-water](companion-skills/cad-environmental-water/SKILL.md).

| Shared Capability | Scope &amp; Entrypoint |
| --- | --- |
| **Unified Acceptance, Batch `modify_where` &amp; Checkpoints** | Connects 3-bucket dimension provenance (`user_specified` / `derived` / `system_assumed`), conditional batch entity edits (`modify_where`), `.cad-checkpoints` atomic snapshots + `oplog.jsonl`, and tiered `light` / `delivery` sign-off into one report across CLI, MCP, and Studio. [Acceptance Guide](references/unified-acceptance-and-delivery.md) · [3 Public Regressions](examples/public-regressions/README.md) |
| **Template Learning &amp; Experience Reuse** | Extracts layers, lineweights, text heights, hole-callout habits, and Word 3-line table formatting from reference `.dxf` and `.docx` files into `.cad-memory/`, distinguishing single-drawing exceptions from project-wide preferences and promoting verified revision checks. [Learning Guide](references/learning-and-preferences.md) · [Local Review](references/review-and-environment.md) |
| **CLI · Web Studio · 30-Tool MCP (`--read-only` / `--compact-tools` / Live Session)** | Supports `--read-only` zero-write audit mode, `--allow-tool` allowlists, `--compact-tools` progressive tool search (`cad://tools/search?q=...`), and active AutoCAD/ZWCAD/GstarCAD or watched-DXF live viewport snapshots (`cad-skill live-session`). [Studio &amp; MCP Guide](references/mcp-server-guide.md) · [Command Examples](references/command-examples.md) · [Local CAD Setup](references/local-cad-environment.md) |

---

## Quick Start

<p>
  <a href="https://github.com/XiaoGuai23/cad-operations-skill/actions/workflows/smoke-test.yml"><img src="https://github.com/XiaoGuai23/cad-operations-skill/actions/workflows/smoke-test.yml/badge.svg" alt="CI Tests"></a>
  <a href="https://github.com/XiaoGuai23/cad-operations-skill/releases"><img src="assets/badges/release.svg" alt="Release"></a>
  <img src="assets/badges/tests.svg" alt="Tests Passed">
  <img src="assets/badges/python.svg" alt="Python 3.11+">
  <a href="references/mcp-server-guide.md"><img src="assets/badges/mcp-tools.svg" alt="MCP 30 Tools"></a>
  <a href="LICENSE"><img src="assets/badges/license.svg" alt="MIT License"></a><br/>
  <img src="assets/badges/formats.svg" alt="Supported Formats">
  <img src="assets/badges/drivers.svg" alt="CAD Drivers">
</p>

### 0. One-Line Skill Install or Zero-Clone `uvx` Run (Recommended)

```bash
# Install the router skill + 5 discipline companion skills into Claude Code / Cursor / Codex / Antigravity
npx skills add XiaoGuai23/cad-operations-skill

# Or run CLI / Web Studio directly without cloning via uvx (Python 3.11+)
uvx --from git+https://github.com/XiaoGuai23/cad-operations-skill cad-skill doctor --json
uvx --from git+https://github.com/XiaoGuai23/cad-operations-skill cad-skill mcp-http --port 8765
```

### 1. Local Editable Install &amp; Reproduce Examples (Python 3.11+, No Manual `PYTHONPATH`)

**macOS / Linux (`bash` / `zsh`)**

```bash
git clone https://github.com/XiaoGuai23/cad-operations-skill.git
cd cad-operations-skill
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -e ".[dev]"

# Run electrical/pavement/WWTP smoke checks & verify all 3 public regression counterexamples
python tests/smoke_test.py
python scripts/generate_wwtp_elevation.py examples/wwtp_hydraulic_spec.json --out output/wwtp
python examples/public-regressions/build_and_verify_cases.py --verify-only
```

**Windows (`PowerShell`)**

```powershell
git clone https://github.com/XiaoGuai23/cad-operations-skill.git
cd cad-operations-skill
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt -e ".[dev]"

python tests/smoke_test.py
python scripts/generate_wwtp_elevation.py examples/wwtp_hydraulic_spec.json --out output/wwtp
python examples/public-regressions/build_and_verify_cases.py --verify-only
```

### Launch Local Studio

```bash
# Works identically on macOS, Linux, and Windows after `pip install -e .`
cad-skill mcp-http --host 127.0.0.1 --port 8765 --workspace output/mcp_workspace

# Open http://127.0.0.1:8765/        -> 4-Zone Engineering Sample Catalog & Acceptance Portal (same as /showcase)
# Open http://127.0.0.1:8765/studio  -> Dedicated Interactive Marquee Revision, Layer & Drafting Workbench
```

<p align="center">
  <a href="docs/index.html"><img src="assets/showcase/four-zones-portal-ui.png" alt="Local 4-Zone Web Portal and Live Blueprint Layer HUD" width="96%"/></a><br/>
  <sub><b>Local 4-Zone Web Portal (<code>/</code> &amp; <code>/showcase</code>) and Drafting Studio (<code>/studio</code>)</b> — Interactive layer toggles, marquee revision, Red/Green vector diff, and multi-discipline drafting forms.</sub>
</p>

### Configure MCP

```json
{
  "mcpServers": {
    "cad-operations": {
      "command": "uvx",
      "args": [
        "--from", "git+https://github.com/XiaoGuai23/cad-operations-skill",
        "cad-skill", "mcp-stdio",
        "--workspace", "./output/mcp_workspace"
      ]
    }
  }
}
```

> If installed locally via `pip install -e .`, point `"command"` to `.venv/bin/cad-skill` (`.venv\\Scripts\\cad-skill.exe` on Windows). Pass `--read-only` for zero-write review mode or `--compact-tools` for progressive tool search.

<details>
<summary><b>🛠️ Expand: CLI Drafting, Checkpoints &amp; Acceptance Cheatsheet</b></summary>

```bash
# 1) Compile mechanical brief (with 3-bucket dimension preflight) & learn .docx + .dxf styles
cad-skill compile-spec examples/project_brief.md --out output/drawing-spec.json --json
cad-skill learn-template --docx ref_thesis.docx --dxf ref_dxf_dir --out .cad-memory --json

# 2) Generate watertight 3D model (.step/.glb/.stl) + projected 2D sheet
cad-skill generate-3d model3d-spec.json --out output/part3d --with-2d-sheet --json

# 3) Substation SLD, road pavement, parametric WWTP elevation & standalone 3x30m bridge
python scripts/make_main_sld.py examples/electrical_sld_spec.json --outdir output/sld --stem demo_sld
python scripts/generate_pavement_cad_ezdxf.py examples/pavement_structure_spec.json --out output/pavement
python scripts/generate_wwtp_elevation.py examples/wwtp_hydraulic_spec.json --out output/wwtp
python scripts/run_bridge_suite.py --spec examples/bridge_3x30m_spec.json --out output/bridge_3x30m

# 4) Atomic checkpoints, live CAD viewport snapshot & unified tiered acceptance
cad-skill checkpoint create --dxf output/sld/demo_sld.dxf --label before-edit --json
cad-skill live-session --live-dxf output/sld/demo_sld.dxf --snapshot --out output/live_session --json
cad-skill acceptance output/sld/demo_sld.dxf --tier light --json
```
</details>

---

<p align="center">
  <b>Get Hands-On:</b>
  <a href="examples/public-regressions/README.md"><b>Reproduce Examples</b></a> ·
  <a href="#launch-local-studio"><b>Launch Studio</b></a> ·
  <a href="references/mcp-server-guide.md"><b>Configure MCP</b></a>
</p>

---

## License &amp; Credits

Released under the [MIT License](LICENSE). Originally evolved from [2836048681/cad-operations-skill](https://github.com/2836048681/cad-operations-skill); third-party notices for adapted `ezdxf` rendering utilities are documented in [THIRD_PARTY_NOTICES.md](runtime/cad-2d-skill/THIRD_PARTY_NOTICES.md). Native `.dwg` conversion and ACIS solid execution invoke locally installed, signature-verified CAD consoles and do not bundle proprietary CAD binaries or fonts.
