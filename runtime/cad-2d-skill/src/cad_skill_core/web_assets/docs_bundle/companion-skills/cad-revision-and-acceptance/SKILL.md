---
name: cad-revision-and-acceptance
description: Use when revising existing DXF/DWG drawings, relocating dimension/leader grips (`cad_grip_edit`), ingesting review-center Redline PDFs (`cad_redline_closeout`) to auto-revise and publish closeout reply sheets, running conditional batch edits (`modify_where`), auditing P&ID process pipe netlists (`cad_get_drawing_process` with `verify_pid_netlist=true`), or verifying light vs formal DWG / `.ctb` opensource dual-engine vector PDF delivery acceptance (存量图纸精改、红线批注 PDF 自动销项、P&ID 工艺管网拓扑审查与分级验收：框选口语空间极值扩孔、动态块单实例物化、标注夹点微调、红线云线 PDF 配准自动改图销项、P&ID 悬空管端/流向冲突审查及未识别零管网 `unverified` 门禁、以及原生 DWG 或无 AutoCAD 环境 `.ctb` 开源双引擎矢量 PDF 正式交付验收). Do not use for drafting brand-new drawings from scratch without an existing CAD baseline.
---

# CAD Surgical Revision & Tiered Acceptance

**齿轮零件与总装。** 新绘、转绘、改图及导出前，默认按[齿轮剖视与漏线检查](../../references/gear-sections.md)逐轮核对。零件保留轮缘凹部和孔口的可见投影，总装按轴身及邻件遮挡裁剪。使用共用剖视生成器，有轴向剖视时对最终 DXF 与 DWG 分别执行 `check-gears`，根据剖切方案自动带上 `--expect-sections` 和正整数。单独的端视或外观不传 0。发现漏线在工作副本上按源图补齐并重验。未能辨认的剖视列为待复核。

**默认交付检查。** 每次交付新绘、转绘或修改的 DXF / DWG，自动检查可选写入字段。没有本次结果时用 `cad-skill clean-copy 成图.dwg --check-only --json`，存在待处理字段时用 `--out 新交付目录` 生成副本并重新核验。无需用户另提要求。核对原生尺寸数量、自动读数和文字覆盖，保留原件、图纸时间和审计记录。

**自动规划工时。** 每次新绘、转绘、套框或修订时直接开始，默认不询问创建时间或累计绘制时长。按本次图幅、视图、主体几何、尺寸和复杂细节估算工时，局改按修改项评估。多图逐张估算后汇总，重试不重复累计。缺少图幅等信息时注明估算依据，不因工时信息不全而暂停绘图。

使用本次报告中的 `drawing_time_plan`。需要提前规划时用 `cad-skill plan-time --sheet A3 --views 3 --geometry 80 --dimensions 12 --details 2 --json`，按已知条件替换示例值。报告未提供工时计划时，自动对各张最终图运行 `cad-skill plan-time 图纸.dxf --json`，同一图纸的 DXF 和 DWG 只计一次。估算仅供排期，不写入图纸的实际编辑时长。默认保留文件真实时间，仅在用户明确指定时对本次工作副本使用 `--created-at` 或 `--drawing-duration`。

Keep the original drawing read-only. Use code to revise and annotate a working copy, render previews and generate deliverables in a separate directory. Compare changed handles against the approved scope and verify the checkpoint and drawing hash before delivery.

## Workflow

1. **Inventory, DWG Auto-Conversion & Checkpoint**:
   - For DXF, hash the original and work from a copy. For binary DWG (`AC1015`–`AC1032`), use **LibreDWG** by default. Keep the original hash and the converted DXF baseline hash separate. Use `dwg2dxf` for input and `dxf2dwg` for export. If the required tool is missing, request DXF input or deliver the available DXF, report the missing or unverified DWG step and stop that conversion. Setup via Studio (`/studio`) or `cad-skill setup-dwg` is a separate installation step. Do not switch to desktop CAD automatically.
   - Run `cad-skill inventory <file.dxf> --json` (or MCP `cad_inventory_dxf`) to inspect entity handles, layers, `$INSUNITS`, and baseline SHA-256.
   - For an external reference or a block repeated across layouts, use `drawing_structure` in the inventory to locate its definition, placements and viewport settings. If the local reference DXF is available, make a separate [external reference preview](../../references/revision-tools.md#external-references-and-paper-layouts) before choosing a revision target.
   - After moving a drawing set, reopen the copy and check each resolved Xref path, including nested sheets. The preview binds geometry to the bytes it inspected. Refresh after saving a reference and check model and paper space again. R12 text escapes are decoded for display without changing the source file.
   - If two references share a filename, match their resolved paths and verify layer colors and plot flags separately. The preview numbers duplicate layer prefixes and shares a prefix across repeated inserts of the same file.
   - Keep handles for blank text and short gaps in the audit. Check title blocks, tables and legends for reserved fields. Confirm the intended circuit at device terminals before connecting or moving endpoints.
   - When an explicit open-source delivery uses LibreDWG, verify project rules by reopening a separate copy of the delivered DWG with LibreDWG. Select `opensource` again when reusing saved delivery evidence. Check that `readback_driver` matches `required_readback_driver` when recorded. An unavailable reader leaves this check pending.
   - In `checks.dwg_reopen_audit`, `conversion_reused` indicates that a previous DWG and its readback were reused. In `checks.pdf_independent_replot_compare`, `primary_render_reused` and `replot_render_reused` identify reused PDF bytes for each engine. Review the new comparison and the current file hashes on every run.
   - Create a pre-edit snapshot via `cad-skill checkpoint create --dxf <working-copy.dxf>` (automatic in `cad_apply_revision_ir`). Before `cad-skill checkpoint rollback --id <cp_id>`, verify the checkpoint targets the working copy and preserves any newer edits.
   - Legacy interfaces include `cad-skill live-session --snapshot`, `cad_list_drivers(include_live_session=True, capture_live_screenshot=True)` and `cad_live_draw`. Keep these out of the revision workflow. Do not connect to, capture or edit the user's active drawing. Use file previews and the recorded drawing steps.
2. **Apply Scoped or Batch Revisions**:
   - Keep the original file and plan. Pass the preview's `baseline_sha256` on replay, use a new output path, and resolve conflicts before writing. Candidates limit selection. Freeze the authorized originals and the type, layer and count of planned additions before modifying a copy. Retain unresolved layer linetype names for review.
   - Compare the two DXFs with `cad_vector_diff` or `cad-skill vector-diff before.dxf after.dxf --json`. Only request `include_registration` or `--include-registration` for separate alignment evidence. Keep the raw differences and review ambiguous matches. A fitted transform grants no editing permission.
   - **Single/Multi-Feature IR (`cad_apply_revision_ir`)**: Use `add_circle_hole`, `add_bolt_circle`, `chamfer_corner`, `fillet_corner`, `mirror_entities`, or **`modify_where`** (batch filter by `dxftype`, `layer`, `color`, `diameter_eq/min/max`, `text_regex`, `within_box` -> batch update layer/color/linetype/diameter/text or delete).
   - **Natural-Language Marquee & Spatial Superlative Edit (`cad_revise_by_nl`)**: Pass `region_box` / `candidate_handles` + prompt (supports spatial/size superlatives like `"最左边的孔扩大 4mm"`, `"最小的圆"`, and single-instance Dynamic Block `*U...` materialization).
   - **Annotation Grip Micro-Relocation (`cad_grip_edit`)**: Relocate a `DIMENSION`, `LEADER`, `TEXT`, or `MTEXT` handle to `[x, y]` while preserving exact nominal measurement and zero untouched-entity drift.
   - **Redline PDF closeout** (`cad_redline_closeout` / `cad-skill redline-closeout`) — register the page to the DXF and compare native annotations with visible callouts. If a region has conflicting instructions or its stated source dimension disagrees with the drawing, keep that item pending and report the reason. Verify each applied item against the latest drawing and retain the ledger and `redline-closeout-reply.pdf`.
   - **Policy Guardrails**: Launch read-only inspection sessions with `--read-only` (`CAD_MCP_READ_ONLY=1`), `--domain revision`, or `--allow-tool` allowlists.
3. **Verify Scope & Acceptance (`cad-skill acceptance` / MCP `cad_run_acceptance`)**:
   - Use `--quality-rules` or `quality_rules_path` with the project's `cad-drawing-quality/v1` file. Check the measured values and missing evidence in `checks_by_id.drawing_quality`. Use `--editability-rules` independently for the reopened delivery DWG. The sample `examples/drawing-quality.json` targets the public plate drawing only.
   - Run `tier="light"` for daily revisions (`artifact_hash_freshness`, `geometry_and_dimension_truth`, `modification_scope_untouched`, `cross_drawing_set_consistency`, `comment_ledger_verification`, `dimension_provenance_and_assumptions`).
   - Use `--tier delivery --driver opensource` or MCP `tier="delivery", driver_preference="opensource"` for file delivery. Verify the LibreDWG round trip and compare the two vector PDF renders with the requested layouts and `.ctb` styles. With `--no-native` and no saved evidence, missing delivery checks remain `pending_confirmation`.
   - Only when requested, use the specified desktop CAD to verify a separate copy of the finished file. Record its hash, software version, checks and findings. A successful open-source round trip cannot establish native CAD compatibility, grip editing or associative updates. Fix defects in the code, parameters or revision operations, regenerate the files and verify a fresh copy.
4. **Audit P&ID Process Piping & Instrumentation Netlists (`cad_get_drawing_process` with `verify_pid_netlist=true` / `POST /api/v1/process`)**:
   - **Entry Point**: Call MCP `cad_get_drawing_process(dxf_path="<pid.dxf>", verify_pid_netlist=True)` (or `task_id=...`, or HTTP `POST /api/v1/process` with `{"dxf_path": "...", "verify_pid_netlist": true}`) to extract `pid_netlist` (`cad-pid-netlist/v1`) and `pid_verification` (`cad-pid-verification/v1`).
   - **Recognized Entities & Conventions**: Continuous process pipelines (`LINE`, `LWPOLYLINE` including bulge/arc crossover jumpers, `POLYLINE`, `ARC`, `SPLINE` on process/pipe layers; dashed `SIGNAL` lines and frame/title/dimension layers are excluded from pipe conductors), equipment/vessel/pump/tank blocks or closed outlines paired with equipment tags (`TK-101`, `P-101`, `V-201`, `E-101`), directional check valves (`CHECK_VALVE`), instrument bubbles (`PI`/`TI`/`FI`/`LI`), and stream line tags (`P-101-DN100`, `CW-201-DN100`). Checks `DANGLING_NET_END`, `UNLABELLED_STREAM`, `CHECK_VALVE_DIRECTION_CONFLICT`, and `UNINTENDED_CROSS_CONNECTION`.
   - **Unrecognized / Zero-Network Handling (`"unverified"`)**: When `verify_pid_netlist=true` is requested and the drawing yields **0 process pipe lines (`conductor_count == 0`) or 0 verifiable networks (`net_count == 0`)** (including drawings that contain only tagged equipment blocks or title text), `pid_verification` returns `status="unverified"`, `verified=false`, `passed=false` together with `recognized_counts` (`equipment_and_component_count`, `pipe_line_count`, `network_count`, `node_count`)—never reporting a vacuous `passed`.

## Scope & Negative Trigger Boundaries (`Do not use for...`)

- **Do not use for**: Generating brand-new 2D/3D mechanical parts from scratch (`cad-2d-planner` / `cad-2d-geometry` / `cad-operations`), or synthesizing new domain suites from scratch (`cad-civil-bridge-road`, `cad-hvac-heating`, `cad-electrical-sld`, `cad-environmental-water`).

## References

> Flat install (`.agents/skills/` or `~/.agents/skills/`): run `python scripts/sync_agent_skills.py --dest .agents/skills` (or `--global`) so `../../references/` links rewrite to `../cad-operations/references/...`, or read packaged copies under `cad_skill_core/web_assets/docs_bundle/`.

- [Mechanical Revision Design](../../references/mechanical-revision-design.md)
- [Revision Tools & Operations](../../references/revision-tools.md)
- [Comment Ledger](../../references/comment-ledger.md)
- [Unified Acceptance & Formal Delivery](../../references/unified-acceptance-and-delivery.md)
