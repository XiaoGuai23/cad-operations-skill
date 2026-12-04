---
name: cad-revision-and-acceptance
description: Use when revising existing DXF/DWG drawings, running conditional batch entity edits (modify_where), managing checkpoints/rollbacks, inspecting live open CAD sessions, tracking comment ledgers, or verifying light vs formal DWG/PDF delivery acceptance (存量图纸局部改图与分级验收：框选扩孔倒角、modify_where 批量筛选改图、红绿叠图对比、快照回滚与 DWG/PDF 正式交付核验).
---

# CAD Surgical Revision & Tiered Acceptance

Edit existing authoritative CAD drawings locally with zero collateral entity mutations,
verifiable checkpoints, and hash-bound acceptance reports.

## Workflow

1. **Inventory, DWG Auto-Conversion & Checkpoint**:
   - Supports both `.dxf` and binary `.dwg` (`AC1015`–`AC1032`) drawings: Studio (`/studio`) and `/api/v1/uploads` automatically convert `.dwg ↔ .dxf` via trusted AutoCAD/ZWCAD/GstarCAD, ODA File Converter, or portable **LibreDWG** (1-click setup inside Studio or via `cad-skill setup-dwg`).
   - Run `cad-skill inventory <file.dxf> --json` (or MCP `cad_inventory_dxf`) to inspect entity handles, layers, `$INSUNITS`, and baseline SHA-256.
   - For an external reference or a block repeated across layouts, use `drawing_structure` in the inventory to locate its definition, placements and viewport settings. If the local reference DXF is available, make a separate [external reference preview](../../references/revision-tools.md#external-references-and-paper-layouts) before choosing a revision target.
   - Create a pre-edit snapshot via `cad-skill checkpoint create --dxf <file.dxf>` (automatic in `cad_apply_revision_ir`). Roll back anytime with `cad-skill checkpoint rollback --id <cp_id>`.
   - If the user has AutoCAD / ZWCAD / GstarCAD open (or a watched DXF), inspect or screenshot the active session via `cad-skill live-session --snapshot` or `cad_list_drivers(include_live_session=True, capture_live_screenshot=True)`.
2. **Apply Scoped or Batch Revisions**:
   - **Single/Multi-Feature IR (`cad_apply_revision_ir`)**: Use `add_circle_hole`, `add_bolt_circle`, `chamfer_corner`, `fillet_corner`, `mirror_entities`, or **`modify_where`** (batch filter by `dxftype`, `layer`, `color`, `diameter_eq/min/max`, `text_regex`, `within_box` -> batch update layer/color/linetype/diameter/text or delete).
   - **Natural-Language Marquee Edit (`cad_revise_by_nl`)**: Pass `region_box` / `candidate_handles` + prompt. On multi-part sheets (e.g. multiple flanges sharing one layer), local part attribution combines nearby enclosing contours, `CENTER` pitch circles, and bolt-circle angular regularity so `"这组孔改到 Ø18"` isolates ONLY the clicked part's hole group in both Studio and CLI/MCP.
   - **Policy Guardrails**: Launch read-only inspection sessions with `--read-only` (`CAD_MCP_READ_ONLY=1`) or `--allow-tool` allowlists.
3. **Verify Scope & Acceptance (`cad-skill acceptance`)**:
   - Run `tier="light"` for daily revisions (`artifact_hash_freshness`, `geometry_and_dimension_truth`, `modification_scope_untouched`, `cross_drawing_set_consistency`, `comment_ledger_verification`, `dimension_provenance_and_assumptions`).
   - Run `tier="delivery"` for formal sign-off (`dwg_reopen_audit`, `representative_object_editability`, `dxf_readback_equivalence`, `pdf_independent_replot_compare`).

## References

- [Mechanical Revision Design](../../references/mechanical-revision-design.md)
- [Revision Tools & Operations](../../references/revision-tools.md)
- [Comment Ledger](../../references/comment-ledger.md)
- [Unified Acceptance & Formal Delivery](../../references/unified-acceptance-and-delivery.md)
