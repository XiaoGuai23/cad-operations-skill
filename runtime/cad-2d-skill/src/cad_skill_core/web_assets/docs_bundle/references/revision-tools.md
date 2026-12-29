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

Work from a read-only source and revise a separate DXF. Use the selected bundle’s launcher for `cad-skill setup-dwg --check-only --json`. Studio and the CLI try LibreDWG, alternate LibreDWG utilities and ACadSharp when available. A verified DWG needs a successful write and readback, which can use different tools. If all attempts fail, preserve existing files and report the failed stages.

Keep native DIMENSION and MULTILEADER objects. Run `cad-skill acceptance drawing.dxf --tier delivery` for file readback and independent PDF comparison. Interactive grips, font substitution and native associativity require separate checks in the requested desktop CAD application on a copy of the final file. Return any defects to the code that made the drawing.

After local edits, use [neighbor review and environment checks](review-and-environment.md).

批注逐条核验和跨轮次自动重查已接入工具，见 [批注台账](comment-ledger.md)。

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
