# Installed CAD revision tools

The original `cad-operations` and `cad-2d-geometry` skills use the reviewed
`inventory` and `revise` implementation. Read the [complete operation guide](revision-tools-api.md)
before constructing a plan. It defines selectors, baseline hashes, units, supported
geometry, native annotations and saved-file verification.

Use `Python >=3.11` (3.11 or 3.12+) from the environment created by the repository README.
The installed source and required styles/templates are bundled at
`runtime/cad-2d-skill`.
Runtime use does not depend on the development worktree. Keep the bundled runtime
with this skill: the existing generation and export paths also need its
`knowledge` and `templates` directories.

```text
python -m cad_skill_core inventory BASELINE.dxf --json
python -m cad_skill_core revise BASELINE.dxf PLAN.json --out NEW_OUTPUT --dry-run --json
python -m cad_skill_core revise BASELINE.dxf PLAN.json --out NEW_OUTPUT --json
```

From the repository root, install the bundled runtime with:

```powershell
python -m pip install -e './runtime/cad-2d-skill'
```

The [synthetic example](../examples/revision-tools/README.md) creates disposable
inputs for the original nine operations. Run `python -m cad_skill_core operations --json`
for the complete current operation list. Put generated examples in the active task's
output directory. Its values are test fixtures, not manufacturing dimensions.

This backend executes deterministic revisions on DXF modelspace, paired with an automated `DWG ↔ DXF` (`AC1015`–`AC1032`) conversion closed-loop in Web Studio (`/studio`), `/api/v1/uploads`, `cad-skill setup-dwg` (portable LibreDWG), ODA File Converter, or signature-verified AutoCAD/ZWCAD/GstarCAD (`convert_dwg_to_dxf` + `convert_dxf_to_dwg_verified`). Keep native DIMENSION/MULTILEADER. A passed structural DXF report does not establish interactive grip behavior or full native associativity; formal DWG/PDF sign-off uses `cad-skill acceptance --tier delivery` (native CAD console or `--driver opensource` `.ctb` dual-engine vector PDF + round-trip audit).

After local edits, use [neighbor review and environment checks](review-and-environment.md).

批注逐条核验和跨轮次自动重查已接入工具，见 [批注台账](comment-ledger.md)。

## Report-only DXF audit

Use this when the user wants findings on an existing drawing, not a new drawing or a repaired copy.

```bash
cad-skill audit-dxf "incoming.dxf" --json
```

The command writes the JSON report to stdout. It does not write a drawing or a report file. Use a separate path if you save the report. It reuses the legacy auditor for dimension overrides, exploded dimension candidates, contour gaps, duplicate or degenerate entities, and text collisions. Findings include handles and, when available, measured vs displayed values. Report the source SHA-256 and INSUNITS; do not assume millimetres for unitless drawings.

Read `review_status` independently of the underlying health grade: `no_findings` (exit 0) means the scoped checks found nothing to flag; `findings` or `unverified` (exit 1) means findings or an empty modelspace; invalid, unreadable or changed inputs return exit 2. Geometry checks cover modelspace, not paper plots, external reference contents, native DWG editability, or formal delivery. For DWG review use an independently verified DXF working copy or disclose that the requested format remains unverified.

For MCP, start `cad-skill mcp-stdio --workspace <review-dir> --read-only --domain revision` and use `cad_audit_legacy_drawing` with `auto_clean=false`. Keep full tool discovery if the audit tool needs to be listed. `--domain revision` is optional; it is not a write restriction. Use a scoped working directory that already contains the drawing or a read-only review copy.

The inspect/audit split was inspired by [Maiyulao CAD v10.0.1](https://github.com/daugf2527/maiyulao-cad/tree/v10.0.1). This route does not install or invoke its Rust engine, and does not add a native DWG reader.

## External references and paper layouts

Run `cad-skill inventory host.dxf --json` on the host drawing or the DXF working copy of a DWG. Under `drawing_structure.blocks`, match the block name to its owning layout or parent block, INSERT handles, rotation and scales. The `xref` entry gives the stored path and attachment/overlay mode. A `dynamic` entry records evidence of a dynamic definition or a link to one. Use `paper_layouts` to identify the viewport, its model view, scale and frozen layers before interpreting an apparent omission.

To inspect one known external reference in context, supply its local DXF explicitly and choose a new output path.

```sh
cad-skill xref-preview host.dxf --block FLOOR --reference supplied-floor.dxf --out review/floor-preview.dxf --json
```

The preview embeds reference modelspace at the host's existing placements. It preserves the reference base point and the scale already set on each INSERT. A reference with further placed external references needs a self-contained copy. Use the authoritative host for revisions and keep the preview for inspection. Verify dynamic block behavior, paper plots and native DWG delivery separately when the task requires them.

## Measuring and moving dimensions in Studio

In the 2D canvas, choose **测距** and pick two displayed endpoints, polyline vertices or centers. For **测角**, pick a point on the first leg, the angle vertex, then a point on the second leg. Read the distance in the drawing's units. Esc leaves measurement mode. Studio rounds preview coordinates for display geometry; use native entity data for tolerance decisions.

Hold **Alt** and drag a native linear or aligned dimension line to relocate it. The edit uses the displayed file's hash and the selected entity handle and creates a revised DXF. Check the result in the version history or download it. For a preview marked as truncated, inspect the DXF inventory to locate geometry outside the displayed set.
