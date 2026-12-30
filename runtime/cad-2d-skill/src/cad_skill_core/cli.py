"""Stable command-line interface for CAD task validation and execution."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, TYPE_CHECKING, Sequence

from .drawing_effort import combined_plan, plan_summary

if TYPE_CHECKING:
    from .pipeline import PipelineResult


def _parser() -> argparse.ArgumentParser:
    from . import __version__

    parser = argparse.ArgumentParser(prog="cad-skill")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    from .drawing_modes import PRESENTATIONS
    validate = commands.add_parser("validate-spec", help="validate one drawing specification")
    validate.add_argument("path", type=Path)
    validate.add_argument("--json", action="store_true", dest="as_json")

    trace = commands.add_parser("trace-reference", help="extract a PDF page or PPTX slide as a review-only DXF")
    trace.add_argument("source", type=Path)
    trace.add_argument("page", type=int, help="1-based page or slide")
    trace.add_argument("new_directory", type=Path)
    trace.add_argument("--json", action="store_true", dest="as_json")

    inventory = commands.add_parser("inventory", help="list editable modelspace objects and the current DXF hash")
    inventory.add_argument("source", type=Path)
    inventory.add_argument("--json", action="store_true", dest="as_json")

    mount = commands.add_parser("xref-preview", help="bind one explicitly supplied local DXF xref into a separate preview")
    mount.add_argument("source", type=Path)
    mount.add_argument("--block", required=True, help="xref block name in the host drawing")
    mount.add_argument("--reference", type=Path, required=True, help="local DXF representing the xref")
    mount.add_argument("--out", type=Path, required=True, help="new preview DXF path")
    mount.add_argument("--json", action="store_true", dest="as_json")

    revise = commands.add_parser("revise", help="apply a verified incremental DXF revision plan")
    revise.add_argument("source", type=Path)
    revise.add_argument("plan", type=Path)
    revise.add_argument("--out", type=Path, required=True, dest="output_dir")
    revise.add_argument("--dry-run", action="store_true")
    revise.add_argument("--ledger", type=Path)
    revise.add_argument("--font-map", type=Path)
    revise.add_argument("--json", action="store_true", dest="as_json")

    review = commands.add_parser("review", help="read-only neighboring-change checks and matched before/after views")
    review.add_argument("before", type=Path)
    review.add_argument("after", type=Path)
    review.add_argument("--out", type=Path, required=True, dest="output_dir")
    review.add_argument("--box", nargs=4, type=float, action="append", dest="bounds")
    review.add_argument("--padding", type=float, default=5.)
    review.add_argument("--tolerance", type=float, default=1e-6)
    review.add_argument("--font-map", type=Path)
    review.add_argument("--pdf", action="store_true", help="include a numbered side-by-side vector comparison PDF")
    review.add_argument("--json", action="store_true", dest="as_json")

    doctor = commands.add_parser("doctor", help="check code dependencies and resources without desktop CAD by default")
    doctor.add_argument("--cache", type=Path, help="optional cache for explicitly requested desktop checks only")
    doctor.add_argument("--autocad-path", type=Path, help="request a desktop check at this installation")
    doctor.add_argument("--refresh", action="store_true", help="refresh requested checks without enabling desktop discovery")
    mode = doctor.add_mutually_exclusive_group()
    mode.add_argument("--native", action="store_false", dest="skip_native", help="also verify desktop CAD installation identities")
    mode.add_argument("--skip-native", action="store_true", help="skip desktop discovery even with a configured path")
    doctor.set_defaults(skip_native=None)
    doctor.add_argument("--json", action="store_true", dest="as_json")

    comments = commands.add_parser('check-comments', help='check all active comments and render per-comment evidence')
    comments.add_argument('before', type=Path)
    comments.add_argument('after', type=Path)
    comments.add_argument('ledger', type=Path)
    comments.add_argument('--out', type=Path, required=True, dest='output_dir')
    comments.add_argument('--font-map', type=Path)
    comments.add_argument('--json', action='store_true', dest='as_json')

    related = commands.add_parser('check-drawing-set', help='read-only checks of explicit cross-drawing parameters')
    related.add_argument('manifest', type=Path)
    related.add_argument('--json', action='store_true', dest='as_json')

    reference = commands.add_parser('compare-reference', help='compare explicit sample features without changing either drawing')
    reference.add_argument('current', type=Path)
    reference.add_argument('reference', type=Path)
    reference.add_argument('mapping', type=Path)
    reference.add_argument('--out', type=Path, required=True, dest='output_dir')
    reference.add_argument('--json', action='store_true', dest='as_json')

    diff = commands.add_parser('vector-diff', help='compare two DXFs without modifying the drawings')
    diff.add_argument('before_dxf_path', type=Path)
    diff.add_argument('after_dxf_path', type=Path)
    diff.add_argument('--tolerance', type=float, default=1e-4)
    diff.add_argument('--include-registration', action='store_true',
                      help='also estimate a transform for review, preserving the original coordinate changes')
    diff.add_argument('--json', action='store_true', dest='as_json')

    preview = commands.add_parser('preview', help='render DXF review images and an optional independent vector PDF')
    preview.add_argument('source', type=Path)
    preview.add_argument('--out', type=Path, required=True, dest='output_dir')
    preview.add_argument('--box', nargs=4, type=float, action='append', dest='regions')
    preview.add_argument('--font-map', type=Path)
    preview.add_argument('--pdf', action='store_true')
    preview.add_argument('--cache', type=Path)
    preview.add_argument('--json', action='store_true', dest='as_json')

    operations = commands.add_parser('operations', help='discover supported revision operations and required fields')
    operations.add_argument('--json', action='store_true', dest='as_json')

    compile_cmd = commands.add_parser('compile-spec', help='compile engineering documents/tables into a validated DrawingSpec')
    compile_cmd.add_argument('inputs', nargs='+', type=Path)
    compile_cmd.add_argument('--out', type=Path, required=True, dest='output_path')
    compile_cmd.add_argument(
        '--part-family',
        choices=(
            'auto',
            'flange',
            'stepped-shaft',
            'slotted-bracket',
            'rounded-rect',
            'spur-gear',
            'gear-section',
            'bearing-cap',
            'ribbed-bracket',
            'custom-profile',
        ),
        default='auto',
    )
    compile_cmd.add_argument('--lang', choices=('auto', 'en', 'zh'), default='auto')
    compile_cmd.add_argument('--supplement', default=None, dest='supplemental_text', help='One-shot follow-up answer supplying missing mating dimensions.')
    compile_cmd.add_argument('--confirm', action='append', default=[], dest='confirmed_pairs', help='Confirmed parameter key=value pair (repeatable).')
    compile_cmd.add_argument('--json', action='store_true', dest='as_json')

    learn_cmd = commands.add_parser('learn-standard', help='extract a validated DrawingStandard YAML profile from a sample DXF')
    learn_cmd.add_argument('sample', type=Path)
    learn_cmd.add_argument('--out', type=Path, required=True, dest='output_path')
    learn_cmd.add_argument('--name', default=None, dest='profile_name')
    learn_cmd.add_argument('--json', action='store_true', dest='as_json')

    mcp_stdio = commands.add_parser('mcp-stdio', help='run standards-compliant MCP JSON-RPC server over stdio')
    mcp_stdio.add_argument('--workspace', type=Path, default=None, dest='workspace_root')
    mcp_stdio.add_argument('--read-only', action='store_true', default=None, dest='read_only', help='Enforce READ_ONLY policy blocking all mutating/drafting tools.')
    mcp_stdio.add_argument('--allow-tool', action='append', default=None, dest='allowed_tools', help='Restrict exposed MCP tools to an explicit allowlist (repeatable).')
    mcp_stdio.add_argument('--domain', action='append', default=None, dest='domains', choices=('core', 'mechanical', '3d', 'civil', 'electrical', 'environmental', 'hvac', 'revision', 'standards'), help='Scope exposed MCP tools by discipline domain (repeatable).')
    mcp_stdio.add_argument('--compact-tools', action='store_true', dest='compact_tools', help='Expose 6 core tools upfront and serve full tool-catalog discovery via cad://tools/search.')

    mcp_http = commands.add_parser('mcp-http', help='run Streamable HTTP MCP server and Web Auto-Drafting FastAPI gateway')
    mcp_http.add_argument('--host', default='127.0.0.1')
    mcp_http.add_argument('--port', type=int, default=8765)
    mcp_http.add_argument('--workspace', type=Path, default=None, dest='workspace_root')
    mcp_http.add_argument('--read-only', action='store_true', default=None, dest='read_only', help='Enforce READ_ONLY policy blocking mutating tools and endpoints.')
    mcp_http.add_argument('--allow-tool', action='append', default=None, dest='allowed_tools', help='Restrict exposed MCP tools to an explicit allowlist (repeatable).')
    mcp_http.add_argument('--domain', action='append', default=None, dest='domains', choices=('core', 'mechanical', '3d', 'civil', 'electrical', 'environmental', 'hvac', 'revision', 'standards'), help='Scope exposed MCP tools by discipline domain (repeatable).')
    mcp_http.add_argument('--compact-tools', action='store_true', dest='compact_tools', help='Expose 6 core tools upfront and serve full tool-catalog discovery via cad://tools/search.')

    rl_cmd = commands.add_parser('redline-closeout', help='ingest Redline review PDF, register to DXF coordinates, execute revisions, and publish closeout reply PDF')
    rl_cmd.add_argument('source_dxf', type=Path)
    rl_cmd.add_argument('redline_pdf', type=Path)
    rl_cmd.add_argument('--out', type=Path, required=True, dest='output_dir')
    rl_cmd.add_argument('--no-execute', action='store_true', dest='no_execute')
    rl_cmd.add_argument('--json', action='store_true', dest='as_json')

    tol_cmd = commands.add_parser('tolerance-dfm', help='solve GB/T 1800 fits, 1D tolerance stack-ups, DXF fit/GD&T audits, or mechanical DFM manufacturability audits')
    tol_cmd.add_argument(
        '--mode',
        choices=(
            'iso-fit',
            'iso_fit',
            'stackup-1d',
            'stackup_1d',
            'fit-gdt-audit',
            'fit_gdt_audit',
            'dfm-audit',
            'dfm_audit',
            'brep-dfm',
            'brep_dfm',
            'apply-remediation',
            'apply_remediation',
            'certify-mates-v2',
            'certify_mates_v2',
        ),
        default='iso-fit',
    )
    tol_cmd.add_argument('--callout', default=None, help="Fit callout e.g. 'Ø40 H7/g6'")
    tol_cmd.add_argument('--nominal-mm', type=float, default=None, dest='nominal_mm')
    tol_cmd.add_argument('--hole-zone', default='H7', dest='hole_zone')
    tol_cmd.add_argument('--shaft-zone', default='g6', dest='shaft_zone')
    tol_cmd.add_argument('--chain', default=None, dest='chain_input', help='JSON file path or inline JSON array of 1D stack-up contributors')
    tol_cmd.add_argument('--target-min', type=float, default=None, dest='target_min_mm')
    tol_cmd.add_argument('--target-max', type=float, default=None, dest='target_max_mm')
    tol_cmd.add_argument('--dxf', type=Path, default=None, dest='dxf_path')
    tol_cmd.add_argument('--step', type=Path, default=None, dest='step_path')
    tol_cmd.add_argument('--spec', type=Path, default=None, dest='spec_path')
    tol_cmd.add_argument('--out', type=Path, default=None, dest='output_path')
    tol_cmd.add_argument('--json', action='store_true', dest='as_json')

    pack_cmd = commands.add_parser('enterprise-pack', help='create, inspect, or apply portable enterprise .cad-pack standard & BLOCK symbol packs')
    pack_cmd.add_argument('action', choices=('create', 'inspect', 'apply'))
    pack_cmd.add_argument('--pack', type=Path, required=True, dest='pack_path')
    pack_cmd.add_argument('--pack-id', default='enterprise-std-v1')
    pack_cmd.add_argument('--org', default='标准设计研究院', dest='organization_name')
    pack_cmd.add_argument('--org-code', default='INST')
    pack_cmd.add_argument('--sample-dxf', type=Path, default=None)
    pack_cmd.add_argument('--ctb', type=Path, default=None, dest='ctb_path')
    pack_cmd.add_argument('--dxf', type=Path, default=None, dest='source_dxf')
    pack_cmd.add_argument('--out', type=Path, default=None, dest='output_dxf')
    pack_cmd.add_argument('--json', action='store_true', dest='as_json')

    seval_cmd = commands.add_parser('skill-eval', help='run deterministic 9-skill trigger, toolchain routing, and domain token reduction benchmark')
    seval_cmd.add_argument('--json', action='store_true', dest='as_json')

    cp_cmd = commands.add_parser('checkpoint', help='create, list, or atomically roll back DXF revision checkpoints (.cad-checkpoints)')
    cp_cmd.add_argument('action', choices=('create', 'list', 'rollback'))
    cp_cmd.add_argument('--dxf', type=Path, default=None, dest='dxf_path')
    cp_cmd.add_argument('--id', default=None, dest='checkpoint_id')
    cp_cmd.add_argument('--store', type=Path, default=Path('.cad-checkpoints'), dest='store_dir')
    cp_cmd.add_argument('--label', default='', dest='label')
    cp_cmd.add_argument('--json', action='store_true', dest='as_json')

    live_cmd = commands.add_parser('live-session', help='inspect or capture a live active CAD session (AutoCAD/ZWCAD/GstarCAD COM or watched DXF)')
    live_cmd.add_argument('--live-dxf', type=Path, default=None, dest='live_dxf_path')
    live_cmd.add_argument('--driver', choices=('auto', 'autocad', 'zwcad', 'gstarcad'), default='auto', dest='driver_preference')
    live_cmd.add_argument('--snapshot', action='store_true', help='Export active session DXF and render a high-DPI PNG screenshot.')
    live_cmd.add_argument('--out', type=Path, default=Path('output/live_session'), dest='output_dir')
    live_cmd.add_argument('--json', action='store_true', dest='as_json')

    step = commands.add_parser('project-step', help='project external STEP geometry into first-angle DXF views with OpenCASCADE')
    step.add_argument('source', type=Path)
    step.add_argument('--out', required=True, type=Path, dest='output_path')
    step.add_argument('--chord-tolerance', type=float, default=0.05, metavar='MM', help='deflection for approximating non-circular curves in mm (default 0.05)')
    step.add_argument('--json', action='store_true', dest='as_json')

    boolean = commands.add_parser('boolean-step', help='apply a solid boolean operation to two STEP models at their existing placements')
    boolean.add_argument('base', type=Path)
    boolean.add_argument('tool', type=Path)
    boolean.add_argument('--op', required=True, choices=('cut', 'fuse', 'common'))
    boolean.add_argument('--out', required=True, type=Path, dest='output_path')
    boolean.add_argument('--json', action='store_true', dest='as_json')

    val3d = commands.add_parser('validate-3d-spec', help='validate one 3D mechanical modeling specification')
    val3d.add_argument('path', type=Path)
    val3d.add_argument('--json', action='store_true', dest='as_json')

    sw = commands.add_parser("solidworks", help="rebuild an editable single-part feature tree, optionally create a native SLDPRT")
    sw.add_argument("path", type=Path, nargs="?", help="a .swmodel.json project or supported model-3d-spec.json")
    sw.add_argument("--example", choices=("flange", "shaft", "fixture", "slot", "bracket"))
    sw.add_argument("--out", type=Path, required=True, dest="output_dir", help="a NEW output directory")
    sw.add_argument("--native", action="store_true", help="also create and verify a new part in an already running SOLIDWORKS (Windows bundle)")
    sw.add_argument("--json", action="store_true", dest="as_json")

    gen3d = commands.add_parser('generate-3d', help='generate and verify watertight 3D CAD models (.stl/.obj/.glb/.dxf) and optional 2D sheet')
    gen3d.add_argument('spec_path', type=Path)
    gen3d.add_argument('--out', type=Path, required=True, dest='output_dir')
    gen3d.add_argument('--with-2d-sheet', action='store_true', dest='with_2d_sheet')
    gen3d.add_argument('--run-native-cad', action='store_true', dest='run_native_cad')
    gen3d.add_argument('--driver', choices=('auto', 'autocad', 'zwcad', 'gstarcad'), default='auto', dest='driver_preference')
    gen3d.add_argument('--segments', type=int, default=64)
    gen3d.add_argument('--json', action='store_true', dest='as_json')

    proj3d = commands.add_parser(
        'project-3d',
        help='project an external 3D model (STEP/STP, CATPart/CATProduct with an offline reader or companion STEP, STL or GLB) into orthographic DXF views',
    )
    proj3d.add_argument('model_path', type=Path, help='Source .step, .stp, .CATPart, .CATProduct, .stl or .glb file.')
    proj3d.add_argument('--companion-step', type=Path, dest='companion_step_path',
                        help='Explicit STEP/STP geometry for a CATPart or CATProduct (project-hlr only). Use the complete assembly export for a CATProduct.')
    proj3d.add_argument('--reference-step', type=Path, dest='reference_step_path',
                        help='Independently compare native CATPart geometry to this STEP/STP file during projection or conversion. Mutually exclusive with --companion-step.')
    proj3d.add_argument('--include-planar-fills', action='store_true',
                        help='CATPart convert-step only. Preserve verified separate planar fills in a mixed review STEP.')
    proj3d.add_argument('--component', type=Path, dest='component_paths', action='append', default=[],
                        help='Explicit CATPart for a CATProduct. Repeat for each component (maximum 256).')
    proj3d.add_argument('--assembly-stl-mm', type=Path, dest='assembly_stl_mm_path',
                        help='Assembly STL exported in mm. Supply together with --part-stl-mm.')
    proj3d.add_argument('--part-stl-mm', type=Path, dest='part_stl_mm_paths', action='append', default=[],
                        help='Local part STL exported in mm. Repeat for each part (maximum 256).')
    proj3d.add_argument('--action', choices=('project-hlr', 'read-xcaf-bom', 'inspect-catpart', 'project-analytic-hlr', 'convert-step', 'review-solid-and-fills'), default='project-hlr',
                        help='Preflight CATPart with inspect-catpart or CATProduct with read-xcaf-bom. '
                             'review-solid-and-fills publishes a review ZIP from one native CATPart. '
                             'convert-step publishes a separate STEP for review. CATProduct conversion requires '
                             '--component, --assembly-stl-mm and --part-stl-mm.')
    proj3d.add_argument('--views', nargs='+', choices=('front', 'top', 'left', 'right', 'iso'), default=None, dest='views')
    proj3d.add_argument('--out', type=Path, default=None, dest='output_dir')
    proj3d.add_argument('--section', choices=('none', 'full', 'half'), default='none', dest='section_mode')
    proj3d.add_argument('--y-plane', type=float, help='Front section Y in model coordinates (mm). Defaults to the bounding box midpoint.')
    proj3d.add_argument('--sheet-size', choices=('A0', 'A1', 'A2', 'A3', 'A4'), help='Sheet size for projection or CATPart review (default A3).')
    proj3d.add_argument('--scale', default='auto', dest='scale', help='Sheet scale. Analytic DXF is full-size (auto or 1:1).')
    proj3d.add_argument('--title', default=None, dest='title')
    proj3d.add_argument('--drawing-number', default='HLR-3D-01', dest='drawing_number')
    proj3d.add_argument('--review-shaft-diameter', action='store_true',
                        help='Try one local solid-section diameter on a STEP or CATPart with only length and rim. Review only.')
    proj3d.add_argument('--json', action='store_true', dest='as_json')

    drivers_cmd = commands.add_parser('drivers', help='probe multi-version AutoCAD (2021-2026) and domestic CAD (ZWCAD/GstarCAD/CAXA/ODA) drivers')
    drivers_cmd.add_argument('--autocad-path', type=Path, default=None)
    drivers_cmd.add_argument('--zwcad-path', type=Path, default=None)
    drivers_cmd.add_argument('--gstarcad-path', type=Path, default=None)
    drivers_cmd.add_argument('--caxa-path', type=Path, default=None)
    drivers_cmd.add_argument('--oda-path', type=Path, default=None)
    drivers_cmd.add_argument('--json', action='store_true', dest='as_json')

    setup_dwg_cmd = commands.add_parser('setup-dwg', help='check bundled offline DWG engines or configure LibreDWG for a standalone installation')
    setup_dwg_cmd.add_argument('--force', action='store_true', help='Reinstall standalone LibreDWG. Bundled tools are only checked, never downloaded.')
    setup_dwg_cmd.add_argument('--check-only', action='store_true', dest='check_only', help='Probe local DWG converter readiness without downloading or installing.')
    setup_dwg_cmd.add_argument('--json', action='store_true', dest='as_json')

    convert = commands.add_parser("convert", help="离线转换 DXF ↔ DWG，自动切换可用引擎并校验输出")
    convert.add_argument("source", type=Path, help="原始 DXF 或 DWG 文件")
    convert.add_argument("--output-dir", type=Path, required=True, help="输出目录，已有文件会保留")
    convert.add_argument("--output-stem", help="输出文件名，不含路径和扩展名，默认沿用原图名称")
    convert.add_argument("--timeout", type=float, default=120.0, help="转换进程单次超时秒数，默认 120")
    convert.add_argument("--expect-sections", type=int, help="至少应识别的齿轮轴向剖视数，须为正整数")
    convert.add_argument("--json", action="store_true", dest="as_json")

    rt_cmd = commands.add_parser('verify-roundtrip', help='verify lossless DWG <-> DXF structural equivalence across layers, blocks, layouts, styles, and entities')
    rt_cmd.add_argument('before', type=Path)
    rt_cmd.add_argument('after', type=Path)
    rt_cmd.add_argument('--out', type=Path, default=None, dest='output_report')
    rt_cmd.add_argument('--tolerance', type=float, default=0.5, dest='bbox_tolerance')
    rt_cmd.add_argument('--json', action='store_true', dest='as_json')

    score_cmd = commands.add_parser('score-drawing', help='evaluate a DXF drawing on the 100-point engineering rubric (and optional cad-1000-hours rubrics.json)')
    score_cmd.add_argument('source', type=Path)
    score_cmd.add_argument('--audit-json', type=Path, default=None, dest='audit_json')
    score_cmd.add_argument('--rubrics', type=Path, default=None, dest='rubrics_path')
    score_cmd.add_argument('--json', action='store_true', dest='as_json')

    cad1k_cmd = commands.add_parser('benchmark-cad1k', help='run video-free cad-1000-hours offline engineering benchmark and 100-point rubric evaluation')
    cad1k_cmd.add_argument('--out', type=Path, default=Path('cad1k-eval-output'), dest='output_dir')
    cad1k_cmd.add_argument('--bundle', type=Path, action='append', default=None, dest='bundle_dirs')
    cad1k_cmd.add_argument('--standard-profile', default='gb-mechanical', dest='standard_profile')
    cad1k_cmd.add_argument('--json', action='store_true', dest='as_json')

    learn_tpl = commands.add_parser('learn-template', help='automatically learn Word (.docx) thesis formatting and/or CAD (.dxf) album styles into .cad-memory')
    learn_tpl.add_argument('--docx', type=Path, default=None, dest='docx_path', help='Reference .docx specification/thesis file.')
    learn_tpl.add_argument('--dxf', type=Path, default=None, dest='dxf_path', help='Reference .dxf file or directory of .dxf sheets.')
    learn_tpl.add_argument('--out', type=Path, default=Path('.cad-memory'), dest='output_dir', help='Output directory for learned profiles (default: .cad-memory).')
    learn_tpl.add_argument('--name', default=None, dest='profile_name')
    learn_tpl.add_argument('--candidate-only', action='store_true', dest='candidate_only')
    learn_tpl.add_argument('--json', action='store_true', dest='as_json')

    pref_cmd = commands.add_parser('preferences', help='list, teach, learn, confirm, or paired-evaluate project-level drafting preferences')
    pref_cmd.add_argument('action', choices=('list', 'teach', 'learn-sample', 'confirm', 'reject', 'evaluate'))
    pref_cmd.add_argument('--memory', type=Path, default=Path('.cad-memory/project-preferences.json'), dest='memory_path')
    pref_cmd.add_argument('--text', default=None)
    pref_cmd.add_argument('--sample', type=Path, default=None)
    pref_cmd.add_argument('--pref-id', default=None, dest='pref_id')
    pref_cmd.add_argument('--part-family', default='auto', dest='part_family')
    pref_cmd.add_argument('--out', type=Path, default=Path('output/learning-eval'), dest='eval_out_dir')
    pref_cmd.add_argument('--json', action='store_true', dest='as_json')

    rec_reg = commands.add_parser('record-regression', help='archive a DXF revision case + post-conditions into the permanent regression vault')
    rec_reg.add_argument('source', type=Path)
    rec_reg.add_argument('--case-id', required=True, dest='case_id')
    rec_reg.add_argument('--title', required=True)
    rec_reg.add_argument('--prompt', required=True)
    rec_reg.add_argument('--vault', type=Path, default=Path('tests/regressions'), dest='vault_dir')
    rec_reg.add_argument('--part-family', default='*', dest='part_family')
    rec_reg.add_argument('--operation-type', default='general_revision', dest='operation_type')
    rec_reg.add_argument('--error-condition', default='', dest='error_condition')
    rec_reg.add_argument('--remediation-step', default='', dest='remediation_step')
    rec_reg.add_argument('--faulty-dxf', type=Path, default=None, dest='faulty_dxf_path')
    rec_reg.add_argument('--transferable-check', action='append', default=[], dest='transferable_checks')
    rec_reg.add_argument('--must-reject', action='store_true', dest='must_reject')
    rec_reg.add_argument('--json', action='store_true', dest='as_json')

    run_reg = commands.add_parser('run-regressions', help='replay, query, or promote recorded regression cases and verify post-conditions')
    run_reg.add_argument('--vault', type=Path, default=Path('tests/regressions'), dest='vault_dir')
    run_reg.add_argument('--query', action='store_true', dest='query_only')
    run_reg.add_argument('--part-family', default='*', dest='part_family')
    run_reg.add_argument('--operation-type', default=None, dest='operation_type')
    run_reg.add_argument('--promoted-only', action='store_true', dest='promoted_only')
    run_reg.add_argument('--promote-case', default=None, dest='promote_case_id')
    run_reg.add_argument('--transfer-dxf', type=Path, default=None, dest='transfer_dxf_path')
    run_reg.add_argument('--transfer-prompt', default=None, dest='transfer_prompt')
    run_reg.add_argument('--json', action='store_true', dest='as_json')

    edit_check = commands.add_parser("check-dwg-editability", help="check project rules on a readback of an existing DWG")
    edit_check.add_argument("dwg", type=Path)
    edit_check.add_argument("--rules", type=Path, required=True)
    edit_check.add_argument("--json", action="store_true", dest="as_json")

    acc_cmd = commands.add_parser(
        'acceptance',
        help='unified tiered acceptance (light daily revision vs formal DWG/PDF delivery) across scope, drawing-set, ledger, and native CAD checks',
    )
    acc_cmd.add_argument('target', type=Path, help='Target .dxf file or task directory.')
    acc_cmd.add_argument('--tier', choices=('light', 'delivery'), default='light')
    acc_cmd.add_argument('--spec', '--drawing-spec', type=Path, default=None, dest='drawing_spec_path',
                         help='Authoritative DrawingSpec or external drawing requirements JSON.')
    acc_cmd.add_argument('--baseline', type=Path, default=None, dest='baseline_dxf')
    acc_cmd.add_argument('--frame', type=Path, help='Original frame DXF/DWG supplied for this drawing.')
    acc_cmd.add_argument('--dimension-baseline', type=Path,
                         help='Independently approved DXF/DWG with the expected native dimensions.')
    scope = acc_cmd.add_mutually_exclusive_group()
    scope.add_argument('--authorized-handle', action='append', default=None, dest='authorized_handles')
    scope.add_argument('--no-authorized-handles', action='store_const', const=[], dest='authorized_handles',
                       help='Allow no changes to existing entities.')
    acc_cmd.add_argument('--authorized-box', nargs=4, type=float, default=None, dest='authorized_box')
    acc_cmd.add_argument('--manifest', type=Path, default=None, dest='drawing_set_manifest')
    acc_cmd.add_argument('--ledger', type=Path, default=None, dest='comment_ledger')
    acc_cmd.add_argument('--prior-acceptance', type=Path, default=None, dest='prior_acceptance')
    acc_cmd.add_argument('--delivery-evidence', type=Path, default=None, dest='delivery_evidence')
    acc_native = acc_cmd.add_mutually_exclusive_group()
    acc_native.add_argument('--run-native', action='store_true', default=None, dest='run_native_delivery')
    acc_native.add_argument('--no-native', action='store_false', dest='run_native_delivery')
    acc_cmd.add_argument('--driver', choices=('auto', 'autocad', 'zwcad', 'gstarcad', 'opensource'), default='opensource', dest='driver_preference')
    acc_cmd.add_argument('--layout', action='append', default=None, dest='plot_layouts',
                         help="Plot a layout by name, repeat in page order, or select auto/all.")
    acc_cmd.add_argument('--supersede-stale', action='store_true', dest='supersede_stale')
    acc_cmd.add_argument('--fail-on-pending', action='store_true', dest='fail_on_pending')
    acc_cmd.add_argument('--allow-pending', action='store_true', dest='allow_pending',
                         help="兼容旧脚本。待确认的交付级验收仍返回非零状态。")
    acc_cmd.add_argument('--delivery-dir', type=Path, default=None, dest='delivery_output_dir', help='Persistent directory for formal DWG/PDF delivery artifacts.')
    acc_cmd.add_argument('--editability-rules', type=Path, help='Project editability rules JSON for the saved delivery DWG (--tier delivery).')
    acc_cmd.add_argument('--quality-rules', type=Path, help='Drawing quality JSON (cad-drawing-quality/v1) for light or delivery acceptance.')
    acc_cmd.add_argument('--expect-sections', type=int, help='本次图纸至少应识别的齿轮轴向剖视数')
    acc_cmd.add_argument('--record-regression-dir', type=Path, default=None, dest='record_regression_dir')
    acc_cmd.add_argument('--case-id', default=None, dest='regression_case_id')
    acc_cmd.add_argument('--visual-gate', action='store_true', dest='visual_gate')
    acc_cmd.add_argument('--emit-redline-dxf', type=Path, default=None, dest='emit_redline_dxf')
    acc_cmd.add_argument('--emit-redline-png', type=Path, default=None, dest='emit_redline_png')
    acc_cmd.add_argument('--merkle-manifest', action='store_true', dest='merkle_manifest')
    acc_cmd.add_argument('--out', type=Path, default=None, dest='output_report')
    acc_cmd.add_argument('--json', action='store_true', dest='as_json')

    bcalc = commands.add_parser('bridge-calc', help='run zero-dependency highway bridge calculations, ULS/SLS checks, calc book, thesis docx, figures, FEM cross-check, or change impact')
    bcalc.add_argument(
        '--mode',
        choices=(
            'full',
            'wenchang',
            'calc-book',
            'thesis-docx',
            'calc-figures',
            'fem-compare',
            'change-impact',
            'cross-check',
            'lookup-bar',
            'survey-ingest',
            'hydrology',
            'section',
            'lateral',
            'envelopes',
            'prestress',
            'cap-beam',
            'consistency',
            'table-audit',
            'optimize-section',
            'optimize-design',
        ),
        default='full',
    )
    bcalc.add_argument('--params', type=Path, default=None, dest='params_path')
    bcalc.add_argument('--survey', type=Path, default=None, dest='survey_path')
    bcalc.add_argument('--fem-results', type=Path, default=None, dest='fem_results_path')
    bcalc.add_argument('--baseline', type=Path, default=None, dest='baseline_path')
    bcalc.add_argument('--bar-id', default=None, dest='bar_id')
    bcalc.add_argument('--calc-book', type=Path, default=None, dest='calc_book_path')
    bcalc.add_argument('--thesis-template', type=Path, default=None, dest='thesis_template_path')
    bcalc.add_argument('--template-dir', type=Path, default=None, dest='template_dir')
    bcalc.add_argument('--table', type=Path, default=None, dest='table_path')
    bcalc.add_argument('--strict', action='store_true', dest='strict_checks', help='Return exit code 1 when any structural limit-state check fails.')
    bcalc.add_argument('--out', type=Path, default=None, dest='output_path')
    bcalc.add_argument('--json', action='store_true', dest='as_json')

    gcivil = commands.add_parser('generate-civil', help='generate audited Civil & Bridge CAD sheets or full 18-sheet A3 suite')
    gcivil.add_argument(
        'drawing_type',
        choices=(
            'bridge_elevation',
            'bridge_plan_section',
            't_girder_section',
            't_girder_general',
            'tendon_layout',
            'rebar_detail',
            'bearing_layout',
            'deck_ancillary',
            'pier_and_abutment',
            'notes_and_boq',
            'mechanics_diagrams',
            'full_set',
        ),
    )
    gcivil.add_argument('--spec', type=Path, default=None, dest='spec_path')
    gcivil.add_argument('--survey', type=Path, default=None, dest='survey_path')
    gcivil.add_argument('--out', type=Path, required=True, dest='output_dir')
    gcivil.add_argument('--stem', default=None)
    gcivil.add_argument('--memory', type=Path, default=None, dest='memory_path')
    gcivil.add_argument('--template-dir', type=Path, default=None, dest='template_dir')
    gcivil.add_argument('--optimize-design', action='store_true', dest='optimize_design')
    gcivil.add_argument('--with-previews', action='store_true', dest='with_previews')
    gcivil.add_argument('--json', action='store_true', dest='as_json')

    fchg = commands.add_parser(
        'fixture-change',
        help='propagate coupled 3D/2D/mate/fastener/BOM assembly engineering changes or run 3-round acceptance',
    )
    fchg.add_argument(
        '--mode',
        choices=('propagate', 'three-round-eval', 'public-evidence'),
        default='propagate',
    )
    fchg.add_argument(
        '--family',
        choices=('drilling_jig', 'flange_bolted_joint', 'bearing_cap_assembly'),
        default=None,
        dest='assembly_family',
    )
    fchg.add_argument('--baseline-state', type=Path, default=None, dest='baseline_state_path')
    fchg.add_argument('--prompt', default='', dest='change_prompt')
    fchg.add_argument('--set', action='append', default=[], dest='param_pairs', help='key=value override (repeatable)')
    fchg.add_argument('--out', type=Path, required=True, dest='output_dir')
    fchg.add_argument('--json', action='store_true', dest='as_json')

    gsld = commands.add_parser('generate-sld', help='generate electrical substation main SLD (DXF/SVG/PDF/PNG + audit) from any CWD')
    gsld.add_argument('--spec', type=Path, default=None, dest='spec_path')
    gsld.add_argument('--out', type=Path, required=True, dest='output_dir')
    gsld.add_argument('--stem', default='main_sld')
    gsld.add_argument('--expect', action='append', default=[], dest='expect_pairs', help='PATTERN=COUNT text check (repeatable)')
    gsld.add_argument('--auto-size-from-fault', action='store_true', dest='auto_size_from_fault')
    gsld.add_argument('--tcc-plot', action='store_true', dest='tcc_plot')
    gsld.add_argument('--json', action='store_true', dest='as_json')

    asld = commands.add_parser('audit-sld', help='audit electrical main SLD DXF labels, EQUIP geometry, and bus connectivity')
    asld.add_argument('source', type=Path)
    asld.add_argument('--expect', action='append', default=[], dest='expect_pairs', help='PATTERN=COUNT text check (repeatable)')
    asld.add_argument('--labels-only', action='store_true', dest='labels_only', help='Only check text label counts and mark equipment unverified')
    asld.add_argument('--json', action='store_true', dest='as_json')

    gpav = commands.add_parser('generate-pavement', help='generate layered road pavement cross-section DXF/PNG + audit from any CWD')
    gpav.add_argument('--spec', type=Path, default=None, dest='spec_path')
    gpav.add_argument('--out', type=Path, required=True, dest='output_dir')
    gpav.add_argument('--json', action='store_true', dest='as_json')

    gwwtp = commands.add_parser('generate-wwtp', help='draft WWTP elevations, yard plans or valve vaults, or run invert and storm analyses')
    gwwtp.add_argument(
        '--mode', default='hydraulic-profile',
        choices=('hydraulic-profile', 'yard-piping', 'auto-route-yard', 'valve-vault',
                 'storm-routing', 'lp-inverts', 'optimize-storm'),
    )
    gwwtp.add_argument('--spec', type=Path, default=None, dest='spec_path')
    gwwtp.add_argument('--out', type=Path, default=None, dest='output_dir', help='Required for drawing modes')
    gwwtp.add_argument('--stem', help='Output filename stem (defaults to a mode-specific name)')
    gwwtp.add_argument('--dn-mm', type=int, default=None, help='Valve vault nominal diameter in mm (50–3000, default 600)')
    gwwtp.add_argument('--notes', default=None, dest='notes', help='Optional scenario/hydraulic analysis notes')
    gwwtp.add_argument('--memory', type=Path, default=None, dest='memory_path')
    gwwtp.add_argument('--json', action='store_true', dest='as_json')

    bsuite = commands.add_parser('bridge-suite', help='run CWD-independent highway T-girder bridge ULS/SLS checks + full A3 CAD album + calc book + thesis')
    bsuite.add_argument('--preset', choices=('wenchang', 'custom', 'none'), default=None)
    bsuite.add_argument('--sheet-scheme', choices=('wenchang_22', 'ql_18'), default=None, dest='sheet_scheme')
    bsuite.add_argument('--params', '--spec', type=Path, default=None, dest='params_path')
    bsuite.add_argument('--calc-only', action='store_true', dest='calc_only')
    bsuite.add_argument('--survey', type=Path, default=None, dest='survey_path')
    bsuite.add_argument('--drbridge-new-txt', '--drbridge-tendon-model', type=Path, default=None, dest='drbridge_new_txt_path')
    bsuite.add_argument('--fem-results', type=Path, default=None, dest='fem_results_path')
    bsuite.add_argument('--substructure-fem', type=Path, default=None, dest='sub_fem_results_path')
    bsuite.add_argument('--fem-solver', choices=('none', 'builtin_frame_fem'), default='none', dest='fem_solver')
    bsuite.add_argument('--baseline', type=Path, default=None, dest='baseline_path')
    bsuite.add_argument('--student-info', type=Path, default=None, dest='student_info_path')
    bsuite.add_argument('--learn-docx', type=Path, default=None, dest='learn_docx_path')
    bsuite.add_argument('--learn-dxf', type=Path, default=None, dest='learn_dxf_path')
    bsuite.add_argument('--template-dir', type=Path, default=None, dest='template_dir')
    bsuite.add_argument('--lookup-bar', default=None, dest='lookup_bar')
    bsuite.add_argument('--out', type=Path, default=Path('output/wenchang_22_sheets'), dest='output_dir')
    bsuite.add_argument('--with-thesis', action='store_true', dest='with_thesis')
    bsuite.add_argument('--with-previews', action='store_true', dest='with_previews')
    bsuite.add_argument('--no-previews', action='store_true', dest='no_previews')
    bsuite.add_argument('--json', action='store_true', dest='as_json')

    rtz = commands.add_parser('reconstruct-tianzheng', help='decode Tianzheng T20/TArch custom proxy entities into editable standard DXF layers')
    rtz.add_argument('source', type=Path, help='input .dwg or .dxf containing Tianzheng proxy objects')
    rtz.add_argument('--out', type=Path, required=True, dest='output_dxf')
    rtz.add_argument('--bim-graph', action='store_true', dest='bim_graph')
    rtz.add_argument('--json', action='store_true', dest='as_json')

    ghvac = commands.add_parser('generate-hvac', help='generate GB/T 50114-2010 HVAC floor plans, oblique axonometric, and schedule sheets from a unified HeatingNetworkModel JSON')
    ghvac.add_argument('--model', type=Path, default=None, dest='model_path')
    ghvac.add_argument('--base-dxf', type=Path, required=True, dest='base_dxf_path')
    ghvac.add_argument('--out', type=Path, required=True, dest='output_dir')
    ghvac.add_argument('--auto-size', action='store_true', dest='auto_size')
    ghvac.add_argument('--bim-graph', action='store_true', dest='bim_graph')
    ghvac.add_argument('--json', action='store_true', dest='as_json')

    ahvac = commands.add_parser('audit-hvac', help='audit a single HVAC DXF sheet or full HVAC drawing set against GB/T 50114-2010')
    ahvac.add_argument('source', type=Path, help='HVAC .dxf file or HeatingNetworkModel .json')
    ahvac.add_argument('--dxf-dir', type=Path, default=None, dest='dxf_dir', help='optional directory of generated HVAC DXF sheets when source is a HeatingNetworkModel .json')
    ahvac.add_argument('--json', action='store_true', dest='as_json')

    for name, help_text in (
        ("generate", "generate and audit core DXF and previews"),
        ("inspect", "run a fresh zero-repair inspection generation"),
        ("run", "run the end-to-end task pipeline"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("task_dir", type=Path)
        command.add_argument("--json", action="store_true", dest="as_json")
        command.add_argument("--max-repair-iterations", type=int, default=(0 if name == "inspect" else 3))
        command.add_argument("--standard-profile", default=None, dest="standard_profile")
        command.add_argument("--presentation", choices=PRESENTATIONS, help="仅限用户明确指定的彩色表现用途")
        command.add_argument("--enterprise-pack", type=Path, default=None, dest="enterprise_pack_path")
        if name == "run":
            autocad = command.add_mutually_exclusive_group()
            autocad.add_argument("--autocad", action="store_true", dest="run_autocad")
            autocad.add_argument("--no-autocad", action="store_false", dest="run_autocad")
            command.set_defaults(run_autocad=False)
            command.add_argument("--autocad-path", type=Path)
    acc_cmd.add_argument("--presentation", choices=PRESENTATIONS, help="仅限用户明确指定的彩色表现用途")
    gears = commands.add_parser("check-gears", help="只读核对齿轮零件或装配剖视的可见轮廓")
    gears.add_argument("source", type=Path, help="DXF 或 DWG 图纸")
    gears.add_argument("--json", action="store_true", dest="as_json")
    copy = commands.add_parser("clean-copy", help="检查交付字段、齿轮轮廓或生成独立交付副本")
    style = commands.add_parser("check-drawing-style", help="只读检查图层、实体、填充覆盖范围和可编辑性")
    style.add_argument("source", type=Path, help="DXF 或 DWG 图纸")
    style.add_argument("--json", action="store_true", dest="as_json")
    for cmd in (style, copy):
        cmd.add_argument("--presentation", choices=PRESENTATIONS, help="仅限用户明确指定的彩色表现用途")
    for cmd in (gears, copy):
        cmd.add_argument("--expect-sections", type=int, help="至少应识别的齿轮轴向剖视数，按当次图纸核对")
    copy.add_argument("source", type=Path, help="文本 DXF 或 AC1032 DWG")
    target = copy.add_mutually_exclusive_group(required=True)
    target.add_argument("--out", type=Path, help="尚不存在的交付目录，保留原文件名")
    target.add_argument("--check-only", action="store_true", help="只检查，不生成副本")
    copy.add_argument("--json", action="store_true", dest="as_json")
    from .drawing_time_cli import add_time_options
    add_time_options(commands)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Execute one CLI command and return its documented process exit code."""

    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", None) or "").lower()
        if hasattr(stream, "reconfigure") and not enc.startswith("utf"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    try:
        arguments = _parser().parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        if exc.code in (None, 0):
            return 0
        raise
    if not hasattr(arguments, "auto_time"):
        return _dispatch(arguments)

    from .drawing_time import drawing_time
    from .drawing_time_cli import cli_choice

    try:
        created, duration = cli_choice(arguments)
        with drawing_time(created_at=created, drawing_duration=duration) as requested:
            if arguments.command == "drawing-time":
                from .drawing_time_io import check_times, prepare_checked_dxf

                if arguments.out:
                    _, result = prepare_checked_dxf(
                        arguments.source, arguments.out, requested, arguments.compensate_from,
                        auto_time=arguments.auto_time,
                    )
                else:
                    result = check_times(arguments.source, requested)
                print(_stable_json(result) if arguments.as_json else
                      json.dumps(result, ensure_ascii=False, indent=2))
                return 1 if result["mismatch"] else 0
            return _dispatch(arguments)
    except (ValueError, OSError, OverflowError) as exc:
        _write_error(str(exc), arguments.as_json)
        return 2


def _dispatch(arguments: argparse.Namespace) -> int:
    if arguments.command == "plan-time":
        from .drawing_time_cli import time_plan

        try:
            plan = time_plan(arguments)
        except (ValueError, OSError, OverflowError) as error:
            _write_error(str(error), arguments.as_json)
            return 2
        if arguments.as_json:
            print(_stable_json({"command": "plan-time", "status": "ok", "drawing_time_plan": plan}))
        else:
            print(plan_summary(plan))
        return 0
    if arguments.command == "check-drawing-style":
        from .delivery_copy import check_drawing_style
        try:
            result = check_drawing_style(arguments.source, presentation=arguments.presentation)
        except (ValueError, OSError, OverflowError) as exc:
            _write_error(str(exc), arguments.as_json)
            return 2
        if arguments.as_json:
            print(_stable_json(result))
        else:
            print("制图检查通过" if result["status"] == "passed" else "制图检查未通过")
            for finding in [*result["issues"], *result["warnings"]]:
                print(f"{finding['code']}  {finding['message']}")
            if not result["native_editability"]["passed"]:
                print("原生图元或主体几何检查未通过，请核对引用和可编辑性")
        return 0 if result["status"] == "passed" else 1
    if arguments.command in {"check-gears", "clean-copy"}:
        from .delivery_copy import check_gear_file, delivery_copy
        from .inspection.gear_review import describe_issue, gear_summary

        try:
            if arguments.command == "check-gears":
                result = check_gear_file(arguments.source, expected_count=arguments.expect_sections)
            else:
                result = delivery_copy(arguments.source, arguments.out, expected_count=arguments.expect_sections,
                                       presentation=arguments.presentation)
        except (ValueError, OSError, OverflowError) as exc:
            _write_error(str(exc), arguments.as_json)
            return 2
        if arguments.as_json:
            print(_stable_json(result))
        elif arguments.command == "clean-copy":
            fields = "、".join(result["writer_fields_detected"]) or "无"
            print(plan_summary(result["drawing_time_plan"]))
            print(f"可清理的写入字段为 {fields}")
            dims = result["native_dimensions"]
            print(f"原生尺寸 {dims['count']} 个，自动读数 {dims['measured']} 个，"
                  f"文字覆盖 {dims['overridden']} 个，隐藏读数 {dims['suppressed']} 个。"
                  "未验证轮廓联动。")
            if result.get("output_path"):
                action = "原样复制" if result["byte_identical"] else "已清理并核对"
                print(f"{action}，交付副本位于 {result['output_path']}")
            print("原图和后台记录保持不变。")
            for problem in result["engineering_style"]["issues"]:
                print(problem["message"])
        review = result["gear_contours"]
        if not arguments.as_json and review["status"] != "not_applicable":
            print(gear_summary(review))
            for issue in review["issues"]:
                print(f"{issue['code']}  {describe_issue(issue)}")
        return 0 if result["verified"] else (1 if result["status"] == "failed" else 2)
    if arguments.command == "validate-spec":
        return _validate_spec(arguments.path, arguments.as_json)
    if arguments.command == "trace-reference":
        from .mechanical_trace import trace_command
        return trace_command(arguments)
    if arguments.command in {"doctor", "review", "check-comments"}:
        return _diagnostic_command(arguments)
    if arguments.command in {"inventory", "revise"}:
        return _revision_command(arguments)
    if arguments.command in {'check-drawing-set', 'compare-reference', 'vector-diff', 'preview', 'xref-preview', 'operations'}:
        return _upgrade_command(arguments)
    if arguments.command in {'compile-spec', 'learn-standard'}:
        return _phase2_command(arguments)
    if arguments.command in {'mcp-stdio', 'mcp-http'}:
        return _mcp_command(arguments)
    if arguments.command in {'checkpoint', 'live-session'}:
        return _session_and_checkpoint_command(arguments)
    if arguments.command == "solidworks":
        from .modeling3d.sw_delivery import run_command
        try:
            result = run_command(arguments)
        except (OSError, ValueError, OverflowError, RuntimeError) as exc:
            _write_error(str(exc), arguments.as_json)
            return 2
        print(_stable_json(result) if arguments.as_json else json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["status"] == "passed" else 1
    if arguments.command in {'validate-3d-spec', 'generate-3d', 'project-step', 'boolean-step', 'project-3d'}:
        return _phase3_command(arguments)
    if arguments.command == "convert":
        return _convert_command(arguments)
    if arguments.command in {'drivers', 'setup-dwg', 'verify-roundtrip'}:
        return _phase4_command(arguments)
    if arguments.command in {'score-drawing', 'benchmark-cad1k'}:
        return _cad1k_command(arguments)
    if arguments.command in {'learn-template', 'preferences', 'record-regression', 'run-regressions'}:
        return _learning_command(arguments)
    if arguments.command == "check-dwg-editability":
        from .inspection.project_editability import load_project_rules, project_editability_check
        from .revision.common import sha256_file

        try:
            rules, binding = load_project_rules(arguments.rules)
            entry = {"path": str(arguments.dwg), "sha256": sha256_file(arguments.dwg)}
            result = project_editability_check(rules, binding, entry, libredwg_only=True)
        except (ValueError, OSError) as error:
            _write_error(str(error), arguments.as_json)
            return 2
        print(_stable_json(result) if arguments.as_json else json.dumps(result, ensure_ascii=False, indent=2))
        return {"passed": 0, "failed": 1, "pending_confirmation": 2}[result["status"]]

    if arguments.command == 'acceptance':
        return _acceptance_command(arguments)
    if arguments.command in {'bridge-calc', 'generate-civil'}:
        return _civil_command(arguments)
    if arguments.command == 'fixture-change':
        return _fixture_change_command(arguments)
    if arguments.command in {'generate-sld', 'audit-sld', 'generate-pavement', 'generate-wwtp', 'bridge-suite', 'reconstruct-tianzheng', 'generate-hvac', 'audit-hvac'}:
        return _industry_and_suite_command(arguments)
    if arguments.command in {'redline-closeout', 'tolerance-dfm', 'enterprise-pack', 'skill-eval'}:
        return _platform_upgrade_command(arguments)

    from .pipeline import PipelineInputError, PipelineOptions, run_task
    try:
        max_iterations = max(0, int(arguments.max_repair_iterations))
        ent_pack = getattr(arguments, "enterprise_pack_path", None)
        options = PipelineOptions(
            run_autocad=getattr(arguments, "run_autocad", False),
            max_repair_iterations=max_iterations,
            autocad_path=getattr(arguments, "autocad_path", None),
            standard_profile=getattr(arguments, "standard_profile", None),
            enterprise_pack_path=ent_pack,
            strict_by_construction=bool(ent_pack),
            presentation=arguments.presentation,
        )
        result = run_task(arguments.task_dir, options)
    except (PipelineInputError, TypeError, ValueError) as error:
        _write_error(f"user/validation error: {error}", arguments.as_json)
        return 2
    except Exception as error:
        _write_error(
            f"generation/audit failure: {type(error).__name__}: {error}",
            arguments.as_json,
        )
        return 1

    _write_result(arguments.command, result, arguments.as_json)
    return 1 if result.status == "failed" else 0


def _upgrade_command(arguments):
    from ezdxf.lldxf.const import DXFError
    try:
        if arguments.command == 'check-drawing-set':
            from .revision.drawing_set import check_drawing_set
            result = check_drawing_set(arguments.manifest)
        elif arguments.command == 'compare-reference':
            from .revision.reference import compare_reference
            result = compare_reference(arguments.current, arguments.reference, arguments.mapping, arguments.output_dir)
        elif arguments.command == 'vector-diff':
            from .rendering.vector_scene import compute_dxf_vector_diff
            if not 0 < arguments.tolerance <= 1:
                raise ValueError('tolerance must be greater than 0 and at most 1')
            result = compute_dxf_vector_diff(
                arguments.before_dxf_path, arguments.after_dxf_path, tolerance=arguments.tolerance,
                include_registration=arguments.include_registration,
            )
        elif arguments.command == 'xref-preview':
            from .inspection.xref_preview import create_xref_preview
            result = create_xref_preview(arguments.source, arguments.block, arguments.reference, arguments.out)
        elif arguments.command == 'preview':
            from .revision.preview import preview_file
            from .revision.workflow import load_revision_plan
            font_map = load_revision_plan(arguments.font_map) if arguments.font_map else None
            result = preview_file(arguments.source, arguments.output_dir, regions=arguments.regions,
                                  font_map=font_map, pdf=arguments.pdf, cache=arguments.cache)
        else:
            from .revision.operations import operation_catalog
            result = operation_catalog()
    except (ValueError, TypeError, OSError, DXFError) as error:
        _write_error(f'user/validation error: {error}', arguments.as_json)
        return 2
    except Exception as error:
        _write_error(f'CAD comparison/render failure: {type(error).__name__}: {error}', arguments.as_json)
        return 1
    print(_stable_json({'command': arguments.command, **result}) if arguments.as_json
          else json.dumps(result, ensure_ascii=False, indent=2))
    if arguments.command == 'vector-diff':
        return 1 if result['geometry_comparison']['status'] == 'unverified' else 0
    return 0 if result['status'] in {'checked', 'rendered', 'available'} else 1


def _revision_command(arguments: argparse.Namespace) -> int:
    from ezdxf.lldxf.const import DXFError

    from .revision.workflow import apply_revision, inventory_drawing

    try:
        if arguments.command == "inventory":
            result = inventory_drawing(arguments.source)
        else:
            from .revision.workflow import load_revision_plan
            font_map = load_revision_plan(arguments.font_map) if getattr(arguments, "font_map", None) else None
            result = apply_revision(arguments.source, arguments.plan, arguments.output_dir,
                                    dry_run=arguments.dry_run, ledger=arguments.ledger, font_map=font_map)
    except (OSError, UnicodeError, DXFError, TypeError, ValueError) as error:
        _write_error(f"user/validation error: {error}", arguments.as_json)
        return 2
    except Exception as error:
        _write_error(f"revision failure: {type(error).__name__}: {error}", arguments.as_json)
        return 1

    if arguments.as_json:
        print(_stable_json({"command": arguments.command, **result}))
    elif arguments.command == "inventory":
        print(f"source: {result['path']}")
        print(f"sha256: {result['sha256']}")
        print(f"units: {result['units']}")
        for entity in result["entities"]:
            print(f"{entity['handle']} {entity['type']} layer={entity['layer']} "
                  f"id={entity['id']} {_stable_json(entity['geometry'])}")
    else:
        print(f"status: {result['status']}")
        if result.get("drawing_time_plan"):
            print(plan_summary(result["drawing_time_plan"]))
        review = result.get("gear_contours")
        if review and review["status"] != "not_applicable":
            from .inspection.gear_review import describe_issue, gear_summary

            print(gear_summary(review))
            for issue in review["issues"]:
                print(describe_issue(issue))
        if result.get("blocked_before_export"):
            print("未交付修订图，原文件保持不变。")
        elif result["dry_run"]:
            print("dry run: verified; no output published")
        else:
            print(f"output: {result['output_path']}")
            print(f"report: {Path(result['output_path']).parent / 'revision-report.json'}")
            print(f"reused: {result['reused']}")
    if result.get("blocked_before_export"):
        return 1 if result["status"] == "failed" else 2
    return 0


def _diagnostic_command(arguments):
    try:
        if arguments.command == "doctor":
            from .environment import check_environment
            result = check_environment(cache=arguments.cache, autocad_path=arguments.autocad_path,
                                       refresh=arguments.refresh, skip_native=arguments.skip_native)
        elif arguments.command == 'check-comments':
            from .revision.ledger import publish_comment_review
            from .revision.workflow import load_revision_plan
            font_map = load_revision_plan(arguments.font_map) if getattr(arguments, 'font_map', None) else None
            result = publish_comment_review(arguments.before, arguments.after, arguments.ledger, arguments.output_dir, font_map=font_map)
        else:
            from .revision.local_review import review_files
            from .revision.workflow import load_revision_plan
            font_map = load_revision_plan(arguments.font_map) if getattr(arguments, 'font_map', None) else None
            result = review_files(arguments.before, arguments.after, arguments.output_dir,
                                  bounds=arguments.bounds, padding=arguments.padding,
                                  tolerance=arguments.tolerance, font_map=font_map, pdf=arguments.pdf)
    except (ValueError, TypeError, OSError) as error:
        _write_error(str(error), arguments.as_json)
        return 2
    except Exception as error:
        _write_error(f'diagnostic failure: {type(error).__name__}: {error}', arguments.as_json)
        return 1
    print(_stable_json({'command': arguments.command, **result}) if arguments.as_json
          else json.dumps(result, ensure_ascii=False, indent=2))
    if arguments.command == 'check-comments':
        return 1 if result.get('status') == 'failed' else 0
    if arguments.command == 'doctor':
        if result.get('status') in {'unavailable', 'failed', 'error'}:
            return 1
        if (result.get('resources') or {}).get('missing'):
            return 1
        if (result.get('native_discovery') or {}).get('status') in {'blocked', 'unavailable', 'failed'}:
            return 1
        return 0
    if arguments.command == 'review':
        if result.get('status') in {'failed', 'blocked', 'error'}:
            return 1
        if any(
            isinstance(iss, dict) and (iss.get('severity') in {'error', 'blocking', 'critical'} or iss.get('blocking') is True)
            for iss in (result.get('issues') or [])
        ):
            return 1
        return 0
    return 0


def _phase2_command(arguments: argparse.Namespace) -> int:
    from ezdxf.lldxf.const import DXFError

    try:
        if arguments.command == "compile-spec":
            from .documents.spec_compiler import compile_spec_from_files

            confirmed_map: dict[str, float] = {}
            for raw_kv in getattr(arguments, "confirmed_pairs", []) or []:
                if "=" not in raw_kv:
                    raise ValueError(f"invalid --confirm pair {raw_kv!r}; expected key=value")
                ck, cv = raw_kv.split("=", 1)
                confirmed_map[ck.strip()] = float(cv.strip())

            spec = compile_spec_from_files(
                arguments.inputs,
                part_family=arguments.part_family,
                title_block_language=arguments.lang,
                supplemental_text=getattr(arguments, "supplemental_text", None),
                confirmed_parameters=(confirmed_map or None),
                output_path=arguments.output_path,
            )
            from .inspection.workflow import preflight
            gate = preflight(spec)
            has_blocking = not gate["draft_allowed"]
            payload = {
                "command": "compile-spec",
                "preflight": gate,
                "delivery_allowed": False,
                "output_path": str(arguments.output_path.resolve()),
                "status": "incomplete" if has_blocking else "compiled",
                "readiness": spec.validation.readiness,
                "preflight_message_zh": spec.validation.preflight_message_zh,
                "preflight_message_en": spec.validation.preflight_message_en,
                "unconfirmed_mating_params": list(spec.validation.unconfirmed_mating_params),
                "parameter_provenance": [p.model_dump(mode="json") for p in spec.validation.parameter_provenance],
                "preference_resolution": spec.geometry.parameters.get("preference_resolution"),
                "missing": spec.validation.missing,
                "conflicts": spec.validation.conflicts,
                "assumptions": spec.validation.assumptions,
            }
            print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
            return 1 if has_blocking else 0

        from .standards.sample_learner import learn_standard_from_dxf, save_standard_yaml

        learned = learn_standard_from_dxf(
            arguments.sample,
            profile_name=arguments.profile_name,
        )
        saved = save_standard_yaml(learned.standard, arguments.output_path)
        payload = {
            "command": "learn-standard",
            "output_path": str(saved.resolve()),
            "status": "learned",
            "profile_name": learned.standard.name,
            "detected_sheet": learned.detected_sheet,
            "matched_layers": learned.matched_layers,
        }
        print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, TypeError, OSError, DXFError) as error:
        _write_error(f"user/validation error: {error}", arguments.as_json)
        return 2
    except Exception as error:
        _write_error(f"phase2 command failure: {type(error).__name__}: {error}", arguments.as_json)
        return 1


def _phase3_command(arguments: argparse.Namespace) -> int:
    try:
        if arguments.command == 'boolean-step':
            from .modeling3d.step_brep import boolean_step
            from .modeling3d.step_hlr import validate_step_operands

            validate_step_operands(arguments.base, arguments.tool)
            result = boolean_step(arguments.base, arguments.tool, arguments.op, arguments.output_path)
            payload = {'command': 'boolean-step', **result}
            print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        if arguments.command == 'project-step':
            from .modeling3d.step_hlr import project_step

            result = project_step(arguments.source, arguments.output_path, arguments.chord_tolerance)
            payload = {'command': 'project-step', **result}
            print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        if arguments.command == 'project-3d':
            act_3d = getattr(arguments, 'action', 'project-hlr')
            source_options = {}
            if (arguments.include_planar_fills or arguments.companion_step_path is not None or arguments.reference_step_path is not None
                    or arguments.component_paths or arguments.assembly_stl_mm_path is not None
                    or arguments.part_stl_mm_paths or arguments.review_shaft_diameter
                    or act_3d in {"convert-step", "inspect-catpart", "review-solid-and-fills"}):
                from .modeling3d.catia_options import resolve_catia_assembly_options, validate_catia_step_options

                validate_catia_step_options(
                    arguments.model_path, act_3d.replace("-", "_"),
                    companion_step_path=arguments.companion_step_path,
                    reference_step_path=arguments.reference_step_path,
                    include_planar_fills=arguments.include_planar_fills,
                    component_paths=arguments.component_paths, assembly_stl_mm_path=arguments.assembly_stl_mm_path,
                    part_stl_mm_paths=arguments.part_stl_mm_paths,
                    section_mode=arguments.section_mode, y_plane=arguments.y_plane,
                    views=arguments.views or ("front", "top", "left"),
                    review_shaft_diameter=arguments.review_shaft_diameter,
                )

                def readable_assembly_file(value: str | Path) -> Path:
                    local = Path(value).expanduser()
                    if not local.is_file():
                        raise ValueError(f"Assembly input file not found: {local}")
                    return local

                source_options = resolve_catia_assembly_options(
                    arguments.component_paths, arguments.assembly_stl_mm_path, arguments.part_stl_mm_paths,
                    readable_assembly_file,
                )
                if arguments.include_planar_fills:
                    source_options["include_planar_fills"] = True
                for option in ("reference_step_path", "companion_step_path"):
                    path = getattr(arguments, option)
                    if path is not None:
                        path = path.expanduser()
                        if not path.is_file():
                            flag = option.removesuffix("_path").replace("_", "-")
                            raise ValueError(f"--{flag} file not found: {path}")
                        source_options[option] = path
            if act_3d == 'inspect-catpart':
                from .modeling3d.catia_part_probe import inspect_catia_part

                result = inspect_catia_part(arguments.model_path, stage_parent=arguments.output_dir)
                payload = {"command": "project-3d", "action": act_3d, **result}
                print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
                return 0 if result.get("status") in {"passed", "partial"} else 1
            if act_3d == 'read-xcaf-bom':
                if source_options:
                    from .modeling3d.catia_assembly import inspect_catia_assembly

                    res_bom = inspect_catia_assembly(arguments.model_path, **source_options)
                else:
                    from .modeling3d.step_xcaf import read_step_xcaf_assembly

                    res_bom = read_step_xcaf_assembly(arguments.model_path)
                payload_bom = {'command': 'project-3d', 'action': 'read-xcaf-bom', **res_bom}
                print(_stable_json(payload_bom) if arguments.as_json else json.dumps(payload_bom, ensure_ascii=False, indent=2))
                return 0 if res_bom.get('status') in {'passed', 'partial'} else 1
            if arguments.output_dir is None:
                raise ValueError("--out is required for 'project-3d'")
            if act_3d == 'review-solid-and-fills':
                from .modeling3d.catia_options import review_bundle_artifact
                from .modeling3d.catia_review import review_solid_and_fills

                out_dir = arguments.output_dir.expanduser()
                result = review_solid_and_fills(
                    arguments.model_path.expanduser(), out_dir,
                    project_name=arguments.title, drawing_number=arguments.drawing_number,
                    sheet_size=arguments.sheet_size or "A3", scale=arguments.scale,
                )
                bundle = review_bundle_artifact(result, out_dir.resolve())
                payload = {**result, "command": "project-3d", "action": act_3d, "output_bundle_path": bundle["path"]}
                print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
                return 0
            if act_3d == 'convert-step':
                if arguments.model_path.suffix.lower() == ".catproduct":
                    from .modeling3d.catia_assembly import convert_catia_assembly_to_step

                    conversion = convert_catia_assembly_to_step(arguments.model_path, arguments.output_dir, **source_options)
                else:
                    from .modeling3d.catia_input import convert_catia_part_to_step

                    conversion = convert_catia_part_to_step(arguments.model_path, arguments.output_dir, **source_options)
                payload_step = {'command': 'project-3d', 'action': act_3d, **conversion}
                print(_stable_json(payload_step) if arguments.as_json else json.dumps(payload_step, ensure_ascii=False, indent=2))
                return 0 if conversion.get("status") in {"passed", "partial"} else 1
            if act_3d == 'project-analytic-hlr':
                from .modeling3d.hlr_projector import project_step_analytic_views

                views_arg = tuple(arguments.views) if getattr(arguments, "views", None) else ("front", "top", "left")
                res_an = project_step_analytic_views(
                    arguments.model_path,
                    views=views_arg,
                    section_mode=arguments.section_mode,
                    y_plane=arguments.y_plane,
                    scale=arguments.scale,
                    sheet_size=arguments.sheet_size,
                    project_name=arguments.title,
                    drawing_number=arguments.drawing_number,
                    output_dxf_path=arguments.output_dir.expanduser() / "analytic_views.dxf",
                    **source_options,
                )
                payload_an = {'command': 'project-3d', 'action': 'project-analytic-hlr', **res_an}
                print(_stable_json(payload_an) if arguments.as_json else json.dumps(payload_an, ensure_ascii=False, indent=2))
                return 0 if res_an.get('status') != 'failed' else 1
            from .modeling3d.hlr_projector import project_external_3d_file_to_2d

            hlr_kwargs: dict[str, Any] = {
                "project_name": arguments.title,
                "drawing_number": arguments.drawing_number,
                "section_mode": arguments.section_mode,
                "y_plane": arguments.y_plane,
                "sheet_size": arguments.sheet_size or "A3",
                "scale": arguments.scale,
            }
            if getattr(arguments, "views", None):
                hlr_kwargs["views"] = tuple(arguments.views)
            if getattr(arguments, 'review_shaft_diameter', False):
                hlr_kwargs["review_shaft_diameter"] = True
            res_hlr = project_external_3d_file_to_2d(
                arguments.model_path,
                arguments.output_dir,
                **hlr_kwargs,
                **source_options,
            )
            payload_hlr = {'command': 'project-3d', **res_hlr}
            print(_stable_json(payload_hlr) if arguments.as_json else json.dumps(payload_hlr, ensure_ascii=False, indent=2))
            ok_hlr = (
                res_hlr.get('status') in {'passed', 'partial'}
                and res_hlr.get('task_status') in {'passed', 'partial'}
            )
            return 0 if ok_hlr else 1

        from .modeling3d import load_model3d_spec, run_3d_task

        if arguments.command == "validate-3d-spec":
            resolved = arguments.path.expanduser().resolve(strict=True)
            spec_3d = load_model3d_spec(resolved)
            payload = {
                "command": "validate-3d-spec",
                "path": str(resolved),
                "status": "valid",
                "body_kind": spec_3d.body.kind,
            }
            print(_stable_json(payload) if arguments.as_json else f"valid 3d spec ({spec_3d.body.kind}): {resolved}")
            return 0

        resolved_spec = arguments.spec_path.expanduser().resolve(strict=True)
        spec_3d = load_model3d_spec(resolved_spec)
        result = run_3d_task(
            spec_3d,
            arguments.output_dir,
            with_2d_sheet=arguments.with_2d_sheet,
            circle_segments=arguments.segments,
            run_native_cad=arguments.run_native_cad,
            driver_preference=arguments.driver_preference,
        )
        result.pop("iso_png_path", None)
        payload = {"command": "generate-3d", **result}
        print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if result["status"] in {"passed", "partial"} else 1
    except (ValueError, TypeError, OSError) as error:
        _write_error(f"user/validation error: {error}", arguments.as_json)
        return 2
    except Exception as error:
        _write_error(f"3D generation/audit failure: {type(error).__name__}: {error}", arguments.as_json)
        return 1


def _convert_offline(args: argparse.Namespace) -> dict:
    """Convert a private snapshot. Publish only a checked output from this invocation."""
    from math import isfinite
    from tempfile import TemporaryDirectory

    from .autocad.models import _reject_reparse_components
    from .cad_drivers import native_ops
    from .delivery_copy import _checked_source, _snapshot
    from .dimension_labels import dimension_summary
    from .dxf_safety import inspect_dxf_safety_limits, safe_readfile
    from .inspection.gear_review import can_deliver, gear_summary, needs_gear_review, review_gears
    from .revision.common import sha256_file

    if not isfinite(args.timeout) or args.timeout <= 0:
        raise ValueError("--timeout 须为有限正数")
    if args.expect_sections is not None and args.expect_sections < 1:
        raise ValueError("--expect-sections 须为正整数")
    source = _checked_source(args.source)
    stem = source.stem if args.output_stem is None else args.output_stem
    native_ops._checked_output_stem(stem)
    if args.output_stem is not None and stem.lower().endswith((".dwg", ".dxf")):
        raise ValueError("--output-stem 请填写不含 DXF 或 DWG 扩展名的文件名")
    writing_dwg = source.suffix.lower() == ".dxf"
    ext = ".dwg" if writing_dwg else ".dxf"
    out = args.output_dir.expanduser()
    _reject_reparse_components(out, "output_dir")
    if out.exists() and not out.is_dir():
        raise ValueError("--output-dir 须为目录，不能与输入文件相同")
    destination = out.resolve() / (stem + ext)
    _reject_reparse_components(destination, "output")
    if destination.exists() and (not destination.is_file() or destination.samefile(source)):
        raise ValueError("输出文件不能是原图或目录")
    expected = args.expect_sections
    if expected is None and (needs_gear_review(source.stem) or needs_gear_review(stem)):
        expected = 1
    with TemporaryDirectory(prefix="cad-") as temp:
        folder = Path(temp).resolve()
        snapshot, source_sha = _snapshot(source, folder)
        products = folder / "out"
        if writing_dwg:
            inspect_dxf_safety_limits(snapshot)
            result = native_ops.convert_dxf_to_dwg_verified(
                snapshot, products, output_stem=stem, timeout_seconds=args.timeout,
                preserve_default_color=True, expected_gear_sections=expected,
            )
        else:
            result = native_ops.convert_dwg_to_dxf_verified(
                snapshot, products, output_stem=stem, timeout_seconds=args.timeout,
            )
        key = "dwg_path" if writing_dwg else "dxf_path"
        result = {"command": "convert", "source_sha256": source_sha,
                  "source_format": source.suffix[1:].lower(), "output_format": ext[1:],
                  "driver_id": None, "engine_id": None, "native_dimensions": None,
                  "readback_driver_id": None, "readback_engine_id": None, "roundtrip_verified": False,
                  "engine_attempts": [], "fallback_used": False, **result,
                  "artifact_role": "working_copy", "delivery_allowed": False}
        candidate = result.pop(key, None)
        if result["status"] != "succeeded":
            return result
        try:
            path = products / destination.name
            _reject_reparse_components(path, "converted_file")
            if not candidate or Path(candidate).resolve() != path.resolve() or not path.is_file():
                raise ValueError("未找到本次转换产生的目标图纸")
            digest = sha256_file(path)
            if writing_dwg:
                if result.get("roundtrip_verified") is not True:
                    raise ValueError("DWG 尚未通过回读校验")
                native_ops._validate_dwg_header(path)
            else:
                doc = safe_readfile(path)
                result["native_dimensions"] = dimension_summary(doc)
                result["roundtrip_verified"] = False  # This is a one-way source import.
                review = review_gears(doc, name=source.name, expected_count=expected)
                result["gear_contours"] = review
                if not can_deliver(review):
                    return {**result, "status": "failed", "error_code": "gear-contour-review",
                            "message_zh": gear_summary(review)}
            if sha256_file(source) != source_sha or sha256_file(snapshot) != source_sha:
                raise ValueError("转换期间原始图纸发生变化")
            published = native_ops._publish_output_safe(path, destination, expected_sha256=digest)
        except Exception:
            return {**result, "status": "failed", "error_code": "output-invalid",
                    "message_zh": "转换结果未发布，请核对原图、回读校验结果和输出目录。"}
        from .inspection.drawing_log import record_export
        record_export(Path(published), operation="convert", origin="external_conversion",
                      source_sha256=source_sha, engine_attempts=result["engine_attempts"],
                      roundtrip_verified=result["roundtrip_verified"])
        return {**result, key: str(published), "output_path": str(published), "output_sha256": digest}


def _convert_command(arguments: argparse.Namespace) -> int:
    from ezdxf.lldxf.const import DXFError

    try:
        result = _convert_offline(arguments)
    except (ValueError, OSError, OverflowError, DXFError) as error:
        _write_error(str(error), arguments.as_json)
        return 2
    except Exception as error:
        _write_error(f"离线转换失败，{error}", arguments.as_json)
        return 1
    ok = result["status"] == "succeeded"
    if arguments.as_json:
        print(_stable_json(result))
    elif ok:
        engine = result.get("engine_id") or result.get("driver_id")
        note = "（已自动切换）" if result.get("fallback_used") else ""
        print(f"已用 {engine}{note} 转换，输出文件为 {result['output_path']}")
        print("输出为工作副本。正式交付需通过交付级验收。")
        if result.get("roundtrip_verified"):
            reader = result.get("readback_engine_id") or result.get("readback_driver_id") or engine
            print(f"已用 {reader} 回读并核对 DWG。")
        else:
            print("DXF 已可读取，原始 DWG 的等价性仍需核对。")
    else:
        print(result.get("message_zh") or "离线转换未通过校验，未发布目标文件。", file=sys.stderr)
    return 0 if ok else 1


def _phase4_command(arguments: argparse.Namespace) -> int:
    try:
        if arguments.command == "drivers":
            from .cad_drivers.registry import probe_all_cad_drivers

            matrix = probe_all_cad_drivers(
                autocad_path=arguments.autocad_path,
                zwcad_path=arguments.zwcad_path,
                gstarcad_path=arguments.gstarcad_path,
                caxa_path=arguments.caxa_path,
                oda_path=arguments.oda_path,
            )
            payload = {"command": "drivers", **matrix}
            print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        if arguments.command == "setup-dwg":
            from .cad_drivers.native_ops import probe_dwg_converter_status, setup_libredwg_converter

            if getattr(arguments, "check_only", False):
                status = probe_dwg_converter_status(libredwg_only=True)
                res = {
                    "status": "ready" if status.get("ready") else "not_ready",
                    "check_only": True,
                    **status,
                }
            else:
                res = setup_libredwg_converter(force=arguments.force)
            payload = {"command": "setup-dwg", **res}
            print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
            return 0 if res.get("ready") else 1

        from .cad_drivers.roundtrip import verify_dxf_structural_equivalence

        report = verify_dxf_structural_equivalence(
            arguments.before,
            arguments.after,
            bbox_tolerance_mm=arguments.bbox_tolerance,
            output_report_path=arguments.output_report,
        )
        payload = {"command": "verify-roundtrip", **report.to_dict()}
        print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if report.status == "passed" else 1
    except (ValueError, TypeError, OSError) as error:
        _write_error(f"user/validation error: {error}", arguments.as_json)
        return 2
    except Exception as error:
        _write_error(f"CAD driver/roundtrip failure: {type(error).__name__}: {error}", arguments.as_json)
        return 1


def _cad1k_command(arguments: argparse.Namespace) -> int:
    try:
        if arguments.command == "score-drawing":
            from .inspection.rubric_scorer import score_dxf_drawing

            custom_rubric = None
            if arguments.rubrics_path is not None:
                custom_rubric = json.loads(arguments.rubrics_path.read_text(encoding="utf-8-sig"))
            report = score_dxf_drawing(
                arguments.source,
                audit_json_path=arguments.audit_json,
                custom_rubric=custom_rubric,
            )
            report_dict = report.to_dict()
            report_passed = (
                bool(report.passed)
                if hasattr(report, "passed")
                else (
                    report.grade in {"S", "A", "B"}
                    and report.entity_count > 0
                    and all(c.passed for c in report.custom_criteria)
                )
            )
            report_dict.setdefault("passed", report_passed)
            payload = {"command": "score-drawing", **report_dict,
                       "artifact_role": "diagnostic", "delivery_allowed": False}
            print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
            return 0 if report_passed else 1

        from .benchmark.cad1k_harness import run_cad1k_benchmark

        summary = run_cad1k_benchmark(
            arguments.output_dir,
            external_bundle_dirs=arguments.bundle_dirs,
            standard_profile=arguments.standard_profile,
        )
        payload = {"command": "benchmark-cad1k", **summary}
        print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if summary["passed_count"] == summary["task_count"] else 1
    except (ValueError, TypeError, OSError) as error:
        _write_error(f"user/validation error: {error}", arguments.as_json)
        return 2
    except Exception as error:
        _write_error(f"rubric/benchmark failure: {type(error).__name__}: {error}", arguments.as_json)
        return 1


def _learning_command(arguments: argparse.Namespace) -> int:
    try:
        if arguments.command == "learn-template":
            if arguments.docx_path is None and arguments.dxf_path is None:
                raise ValueError("at least one of --docx or --dxf is required for 'learn-template'")
            from .standards.template_learner import learn_template_styles

            learned = learn_template_styles(
                docx_path=arguments.docx_path,
                dxf_path_or_dir=arguments.dxf_path,
                output_dir=arguments.output_dir,
                profile_name=arguments.profile_name,
                confirm_preferences=not bool(arguments.candidate_only),
            )
            payload = {"command": "learn-template", **learned}
            print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        if arguments.command == "preferences":
            from .standards.preference_memory import (
                learn_preferences_from_sample_dxf,
                load_preference_store,
                set_preference_status,
                teach_preferences_with_scope_report,
            )

            mem = arguments.memory_path
            if arguments.action == "list":
                store = load_preference_store(mem)
                payload = {"command": "preferences", "action": "list", **store.model_dump(mode="json")}
            elif arguments.action == "evaluate":
                from .benchmark.learning_eval import run_paired_preference_evaluation

                eval_kwargs = {"teaching_instruction": arguments.text} if arguments.text else {}
                rep_eval = run_paired_preference_evaluation(arguments.eval_out_dir, **eval_kwargs)
                payload = {"command": "preferences", "action": "evaluate", **rep_eval}
                print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
                return 0 if rep_eval["passed"] else 1
            elif arguments.action == "teach":
                if not arguments.text:
                    raise ValueError("--text is required for 'preferences teach'")
                scope_rep = teach_preferences_with_scope_report(mem, arguments.text, part_family=arguments.part_family)
                payload = {
                    "command": "preferences",
                    "action": "teach",
                    "scope": scope_rep["scope"],
                    "persisted_to_project_memory": scope_rep["persisted_to_project_memory"],
                    "recorded": [e.model_dump(mode="json") for e in scope_rep["entries"]],
                    "ephemeral_overrides": scope_rep["ephemeral_overrides"],
                }
            elif arguments.action == "learn-sample":
                if arguments.sample is None:
                    raise ValueError("--sample is required for 'preferences learn-sample'")
                items = learn_preferences_from_sample_dxf(arguments.sample, mem, part_family=arguments.part_family)
                payload = {
                    "command": "preferences",
                    "action": "learn-sample",
                    "recorded": [e.model_dump(mode="json") for e in items],
                }
            else:
                if not arguments.pref_id:
                    raise ValueError("--pref-id is required for 'confirm' / 'reject'")
                target_st = "confirmed" if arguments.action == "confirm" else "rejected"
                updated = set_preference_status(mem, arguments.pref_id, target_st)
                payload = {"command": "preferences", "action": arguments.action, "entry": updated.model_dump(mode="json")}
            print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        from .benchmark.regression_flywheel import (
            query_similar_regression_cases,
            record_regression_case,
            replay_regression_vault,
            verify_and_promote_regression_case,
        )

        if arguments.command == "record-regression":
            parsed_tchecks = [json.loads(raw_c) for raw_c in arguments.transferable_checks]
            res = record_regression_case(
                arguments.vault_dir,
                case_id=arguments.case_id,
                title=arguments.title,
                source_dxf_path=arguments.source,
                prompt=arguments.prompt,
                part_family=arguments.part_family,
                operation_type=arguments.operation_type,
                error_condition=arguments.error_condition,
                remediation_step=arguments.remediation_step,
                faulty_dxf_path=arguments.faulty_dxf_path,
                transferable_checks=parsed_tchecks,
                must_reject=arguments.must_reject,
            )
            payload = {"command": "record-regression", **res}
            print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        if arguments.query_only:
            cases = query_similar_regression_cases(
                arguments.vault_dir,
                part_family=arguments.part_family,
                operation_type=arguments.operation_type,
                promoted_only=arguments.promoted_only,
            )
            payload = {"command": "run-regressions", "mode": "query", "cases": cases}
            print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        if arguments.promote_case_id:
            import re
            from .path_guard import resolve_safe_child_path

            raw_cid = str(arguments.promote_case_id).strip()
            if (
                not raw_cid
                or raw_cid in {".", ".."}
                or ".." in raw_cid
                or not re.fullmatch(r"^[A-Za-z0-9._-]+$", raw_cid)
            ):
                raise ValueError(
                    f"invalid --promote-case identifier {raw_cid!r}: only [A-Za-z0-9._-] without '..' is allowed"
                )
            if arguments.vault_dir.expanduser().is_symlink():
                raise ValueError(f"symlinks are not permitted for --vault: {str(arguments.vault_dir)!r}")
            vault_root = arguments.vault_dir.expanduser().resolve()
            cand_case = vault_root / raw_cid
            if cand_case.is_symlink():
                raise ValueError(f"symlinks are not permitted for --promote-case: {raw_cid!r}")
            case_dir = resolve_safe_child_path(vault_root, raw_cid, label="promote_case_id")
            if case_dir == vault_root:
                raise ValueError(f"invalid --promote-case identifier {raw_cid!r}")
            case_dir.relative_to(vault_root)
            if arguments.transfer_dxf_path is None:
                raise ValueError("--transfer-dxf is required when using --promote-case")
            prom = verify_and_promote_regression_case(
                case_dir,
                transfer_dxf_path=arguments.transfer_dxf_path,
                transfer_prompt=arguments.transfer_prompt,
            )
            payload = {"command": "run-regressions", "mode": "promote", **prom}
            print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
            return 0 if prom["promoted"] else 1

        rep = replay_regression_vault(arguments.vault_dir)
        payload = {"command": "run-regressions", **rep}
        print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if rep["all_passed"] else 1
    except (ValueError, KeyError, FileNotFoundError, FileExistsError, TypeError, OSError) as error:
        _write_error(f"user/validation error: {error}", arguments.as_json)
        return 2
    except Exception as error:
        _write_error(f"learning/regression failure: {type(error).__name__}: {error}", arguments.as_json)
        return 1


def _civil_command(arguments: argparse.Namespace) -> int:
    try:
        if arguments.command == "bridge-calc":
            from .civil.bridge_calc import (
                audit_bridge_design_consistency,
                compute_hydrology_and_span,
                compute_lateral_distribution,
                compute_prestress_estimation_and_loss,
                compute_superstructure_envelopes,
                compute_t_girder_section,
                ingest_and_audit_calc_table,
                ingest_bridge_survey_data,
                run_full_bridge_calculation,
                solve_continuous_cap_beam_1d,
            )
            from .civil.bridge_calc_book import (
                compute_independent_hand_cross_check,
                generate_bridge_calculation_book_markdown,
            )
            from .civil.bridge_checks import lookup_bar_or_tendon

            params = (
                json.loads(arguments.params_path.read_text(encoding="utf-8-sig"))
                if arguments.params_path is not None
                else {}
            )
            if arguments.survey_path is not None:
                params["survey_data"] = json.loads(arguments.survey_path.read_text(encoding="utf-8-sig"))
            if arguments.fem_results_path is not None:
                params["independent_fem_results"] = str(arguments.fem_results_path.resolve())
            if arguments.template_dir is not None:
                params["template_memory_dir"] = str(arguments.template_dir.resolve())
            if arguments.thesis_template_path is not None:
                params["thesis_template"] = str(arguments.thesis_template_path.resolve())

            mode = arguments.mode
            full_calc_for_book: dict[str, Any] | None = None
            if mode == "full":
                res = run_full_bridge_calculation(params)
                full_calc_for_book = res
            elif mode == "wenchang":
                res = run_full_bridge_calculation({"preset": "wenchang", **params})
                full_calc_for_book = res
            elif mode == "calc-book":
                base_p = {"preset": "wenchang", **params} if not params else params
                full_calc_for_book = run_full_bridge_calculation(base_p)
                md_book = generate_bridge_calculation_book_markdown(
                    full_calc_for_book,
                    output_path=arguments.calc_book_path or arguments.output_path,
                )
                res = {
                    "calculation_status": full_calc_for_book["calculation_status"],
                    "graduation_readiness_status": full_calc_for_book["graduation_readiness_status"],
                    "independent_cross_check": full_calc_for_book["independent_cross_check"],
                    "defense_verification_table": full_calc_for_book["defense_verification_table"],
                    "markdown_length_chars": len(md_book),
                    "calc_book_path": str((arguments.calc_book_path or arguments.output_path).resolve())
                    if (arguments.calc_book_path or arguments.output_path) is not None
                    else None,
                    "markdown": md_book if (arguments.calc_book_path is None and arguments.output_path is None) else None,
                }
            elif mode == "thesis-docx":
                from .civil.bridge_figures import generate_bridge_calculation_figures
                from .civil.bridge_thesis_docx import generate_college_graduation_thesis_docx

                out_docx = arguments.output_path or Path("output/graduation_thesis.docx")
                base_p = {"preset": "wenchang", **params} if not params else params
                full_calc_for_book = run_full_bridge_calculation(base_p)
                figs = generate_bridge_calculation_figures(full_calc_for_book, out_docx.resolve().parent / "figures")
                res = generate_college_graduation_thesis_docx(
                    full_calc_for_book,
                    out_docx,
                    figures_summary=figs,
                    student_metadata=params.get("student_metadata"),
                    thesis_template=arguments.thesis_template_path or arguments.template_dir or params.get("thesis_template"),
                )
            elif mode == "calc-figures":
                from .civil.bridge_figures import generate_bridge_calculation_figures

                out_fig_dir = arguments.output_path or Path("output/figures")
                base_p = {"preset": "wenchang", **params} if not params else params
                full_calc_for_book = run_full_bridge_calculation(base_p)
                res = generate_bridge_calculation_figures(full_calc_for_book, out_fig_dir)
            elif mode == "fem-compare":
                base_p = {"preset": "wenchang", **params} if "preset" not in params and len(params) <= 1 else params
                full_calc_for_book = run_full_bridge_calculation(base_p)
                res = full_calc_for_book["defense_verification_table"]
            elif mode == "change-impact":
                from .civil.bridge_change_impact import compute_design_change_impact

                base_prev = (
                    json.loads(arguments.baseline_path.read_text(encoding="utf-8-sig"))
                    if arguments.baseline_path is not None
                    else run_full_bridge_calculation({"preset": "wenchang"})
                )
                base_p = {"preset": "wenchang", **params} if "preset" not in params else params
                full_calc_for_book = run_full_bridge_calculation(base_p)
                res = compute_design_change_impact(base_prev, full_calc_for_book)
            elif mode == "cross-check":
                base_p = {"preset": "wenchang", **params} if not params else params
                full_calc_for_book = run_full_bridge_calculation(base_p)
                res = compute_independent_hand_cross_check(full_calc_for_book)
            elif mode == "lookup-bar":
                target_id = arguments.bar_id or params.get("bar_id")
                if not target_id:
                    raise ValueError("--bar-id or params['bar_id'] is required for --mode lookup-bar")
                base_p = {k: v for k, v in params.items() if k != "bar_id"}
                if not base_p:
                    base_p = {"preset": "wenchang"}
                full_calc_for_book = run_full_bridge_calculation(base_p)
                try:
                    res = lookup_bar_or_tendon(full_calc_for_book, str(target_id))
                except KeyError as exc:
                    res = {"found": False, "item_id": str(target_id), "error": str(exc)}
            elif mode == "survey-ingest":
                raw_sd = params.get("survey_data", params)
                res = ingest_bridge_survey_data(raw_sd)
            elif mode == "hydrology":
                res = compute_hydrology_and_span(**params)
            elif mode == "section":
                res = compute_t_girder_section(**params)
            elif mode == "lateral":
                res = compute_lateral_distribution(**params)
            elif mode == "envelopes":
                res = compute_superstructure_envelopes(**params)
            elif mode == "prestress":
                res = compute_prestress_estimation_and_loss(**params)
            elif mode == "cap-beam":
                res = solve_continuous_cap_beam_1d(**params)
            elif mode == "consistency":
                res = audit_bridge_design_consistency(params)
            elif mode == "optimize-section":
                from .civil.bridge_calc import optimize_bridge_section

                span_v = float(params.get("span_m", params.get("standard_span_m", 30.0)))
                rest_opt = {k: v for k, v in params.items() if k not in {"span_m", "standard_span_m"}}
                res = optimize_bridge_section(span_v, **rest_opt)
            elif mode == "optimize-design":
                from .civil.bridge_calc import optimize_bridge_design

                res = optimize_bridge_design(params)
            else:
                if arguments.table_path is None and "table_text" not in params:
                    raise ValueError("--table or params['table_text'] is required for --mode table-audit")
                res = ingest_and_audit_calc_table(
                    table_text=params.get("table_text"),
                    file_path=arguments.table_path,
                )

            if arguments.calc_book_path is not None and full_calc_for_book is not None and mode != "calc-book":
                generate_bridge_calculation_book_markdown(full_calc_for_book, output_path=arguments.calc_book_path)

            payload = {"command": "bridge-calc", "mode": mode, "result": res}
            if arguments.output_path is not None and mode not in {"calc-book", "thesis-docx", "calc-figures"}:
                arguments.output_path.parent.mkdir(parents=True, exist_ok=True)
                arguments.output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
            strict_flag = bool(getattr(arguments, "strict_checks", False))
            calc_failed = (
                isinstance(res, dict)
                and (
                    res.get("status") == "failed"
                    or res.get("calculation_status") == "failed"
                    or (strict_flag and res.get("graduation_readiness_status") == "failed")
                    or res.get("external_fem_status") == "failed"
                    or res.get("found") is False
                    or (isinstance(res.get("consistency_audit"), dict) and res["consistency_audit"].get("status") == "failed")
                )
            ) or (
                isinstance(full_calc_for_book, dict)
                and (
                    full_calc_for_book.get("status") == "failed"
                    or full_calc_for_book.get("calculation_status") == "failed"
                )
                and mode in {"calc-book", "thesis-docx", "calc-figures"}
            )
            return 1 if calc_failed else 0

        from .civil.bridge_drawings import generate_civil_bridge_bundle, generate_full_bridge_drawing_set
        from .path_guard import validate_safe_single_name
        import shutil

        spec_obj = (
            json.loads(arguments.spec_path.read_text(encoding="utf-8-sig"))
            if arguments.spec_path is not None
            else {}
        )
        if arguments.survey_path is not None:
            spec_obj["survey_data"] = json.loads(arguments.survey_path.read_text(encoding="utf-8-sig"))
        if arguments.memory_path is not None:
            spec_obj.setdefault("preference_memory_path", str(arguments.memory_path))
        if arguments.template_dir is not None:
            spec_obj.setdefault("template_memory_dir", str(arguments.template_dir))
        if getattr(arguments, "optimize_design", False):
            from .civil.bridge_calc import optimize_bridge_design

            opt_c = optimize_bridge_design(spec_obj)
            best_c = opt_c.get("optimal_design") or {}
            sup_c = best_c.get("superstructure") if isinstance(best_c.get("superstructure"), dict) else best_c
            sub_c = best_c.get("substructure") if isinstance(best_c.get("substructure"), dict) else {}
            if isinstance(sup_c, dict):
                if sup_c.get("girder_height_mm"):
                    spec_obj.setdefault("girder_height_mm", sup_c["girder_height_mm"])
                if sup_c.get("n_tendons"):
                    spec_obj.setdefault("n_tendons", sup_c["n_tendons"])
            if isinstance(sub_c, dict) and sub_c.get("n_columns"):
                spec_obj.setdefault("n_columns", sub_c["n_columns"])
        clean_stem = validate_safe_single_name(arguments.stem, label="stem") if arguments.stem else None
        if arguments.drawing_type == "full_set":
            if clean_stem:
                spec_obj.setdefault("project_stem", clean_stem)
            full_res = generate_full_bridge_drawing_set(
                spec_obj or {"preset": "wenchang"},
                arguments.output_dir,
                render_png=bool(arguments.with_previews),
                preference_memory_path=arguments.memory_path,
                template_memory_dir=arguments.template_dir,
            )
            if clean_stem:
                full_res["stem"] = clean_stem
                alb_p = full_res.get("print_album_pdf_path")
                if alb_p and Path(str(alb_p)).is_file():
                    stemmed_pdf = Path(arguments.output_dir).expanduser().resolve() / f"{clean_stem}.pdf"
                    if Path(str(alb_p)).resolve() != stemmed_pdf:
                        shutil.copy2(alb_p, stemmed_pdf)
                    full_res["print_album_pdf_path"] = str(stemmed_pdf)
                    full_res["merged_pdf_album_path"] = str(stemmed_pdf)
            full_res.pop("calculation_report", None)
            payload = {"command": "generate-civil", "drawing_type": "full_set", **full_res}
            print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
            return 0 if full_res["status"] == "passed" else 1

        bundle = generate_civil_bridge_bundle(
            arguments.drawing_type,
            spec_obj,
            arguments.output_dir,
            stem=clean_stem,
        )
        dxf_art = next(
            (a for a in bundle.get("artifacts", []) if str(a.get("name", "")).lower().endswith(".dxf")),
            None,
        )
        if dxf_art is not None and dxf_art.get("path"):
            bundle.setdefault("dxf_path", str(Path(str(dxf_art["path"])).resolve()))
        raw_png = bundle.pop("preview_png_path", None)
        if arguments.with_previews and raw_png is not None and Path(raw_png).is_file():
            bundle["preview_png_path"] = str(Path(raw_png).resolve())
        else:
            if raw_png is not None:
                Path(raw_png).unlink(missing_ok=True)
                bundle["artifacts"] = [
                    a
                    for a in bundle.get("artifacts", [])
                    if Path(str(a.get("path", ""))).resolve() != Path(raw_png).resolve()
                ]
            bundle["preview_png_path"] = None
        payload = {"command": "generate-civil", **bundle}
        print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if bundle["status"] == "passed" else 1
    except (ValueError, KeyError, FileNotFoundError, TypeError, OSError) as error:
        _write_error(f"user/validation error: {error}", arguments.as_json)
        return 2
    except Exception as error:
        _write_error(f"civil calculation/generation failure: {type(error).__name__}: {error}", arguments.as_json)
        return 1


def _acceptance_directory_target(root: Path) -> Path:
    """Never fall back to an older drawing or a work-stage file after a failed rerun."""
    import re
    from .inspection.workflow_records import read_object, regular
    from .revision.common import sha256_file

    folder = root / "output" if (root / "output").is_dir() else root
    if folder.resolve(strict=True) != folder:
        raise ValueError("验收输出目录不能经过链接。")
    markers = {}
    for path in folder.glob("pipeline-owned*.json"):
        match = re.fullmatch(r"pipeline-owned(?:-v([1-9]\d{0,8}))?\.json", path.name)
        if match:
            markers[int(match.group(1) or 1)] = path
    if markers:
        version = max(markers)
        marker = markers[version]
        data = read_object(marker)
        name = f"drawing-v{version}.dxf" if version > 1 else "drawing.dxf"
        target = folder / name
        items = [item for item in data.get("artifacts", []) if isinstance(item, dict)
                 and item.get("type") == "dxf" and item.get("path") == "output/" + name]
        if (data.get("commit_marker") is not True or len(items) != 1 or not regular(target)
                or sha256_file(target) != items[0].get("sha256")):
            raise ValueError("最近一次任务没有可验证的 DXF，未选取旧版本。")
        return target
    choices = [p for p in folder.iterdir() if p.suffix.lower() == ".dxf"
               and p.name.lower() != "model3d.dxf" and regular(p)]
    if len(choices) != 1:
        raise ValueError("目录中没有唯一的二维成图，请指定需验收的 DXF。")
    return choices[0]


def _acceptance_command(arguments: argparse.Namespace) -> int:
    import os
    from ezdxf.lldxf.const import DXFError

    from .inspection.unified_acceptance import run_unified_acceptance

    try:
        raw_target = arguments.target.expanduser().resolve(strict=True)
        dxf_target = _acceptance_directory_target(raw_target) if raw_target.is_dir() else raw_target

        will_run_delivery = (
            bool(arguments.run_native_delivery)
            if arguments.run_native_delivery is not None
            else (arguments.tier == "delivery")
        )
        eff_delivery_dir: Path | None = None
        if getattr(arguments, "delivery_output_dir", None) is not None:
            eff_delivery_dir = arguments.delivery_output_dir.expanduser().resolve()
        elif will_run_delivery:
            if raw_target.is_file() and os.access(dxf_target.parent, os.W_OK):
                eff_delivery_dir = dxf_target.parent / f"{dxf_target.stem}_delivery"
            elif os.access(dxf_target.parent, os.W_OK):
                eff_delivery_dir = dxf_target.parent

        eff_run_native = arguments.run_native_delivery
        if (
            eff_run_native is None
            and getattr(arguments, "delivery_output_dir", None) is not None
            and arguments.delivery_evidence is None
            and arguments.tier == "delivery"
        ):
            eff_run_native = True

        report = run_unified_acceptance(
            dxf_target,
            tier=arguments.tier,
            presentation=arguments.presentation,
            drawing_spec_path=getattr(arguments, "drawing_spec_path", None),
            baseline_dxf=arguments.baseline_dxf,
            frame=getattr(arguments, "frame", None),
            dimension_baseline=getattr(arguments, "dimension_baseline", None),
            authorized_handles=arguments.authorized_handles,
            authorized_region_box=arguments.authorized_box,
            drawing_set_manifest=arguments.drawing_set_manifest,
            comment_ledger=arguments.comment_ledger,
            prior_acceptance_report=arguments.prior_acceptance,
            delivery_evidence_path=arguments.delivery_evidence,
            run_native_delivery=eff_run_native,
            driver_preference=arguments.driver_preference,
            plot_layouts=(arguments.plot_layouts[0] if arguments.plot_layouts in (["auto"], ["all"])
                          else arguments.plot_layouts or "auto"),
            supersede_stale_acceptance=arguments.supersede_stale,
            output_report_path=arguments.output_report,
            delivery_output_dir=eff_delivery_dir,
            editability_rules=arguments.editability_rules,
            quality_rules=arguments.quality_rules,
            expected_gear_sections=arguments.expect_sections,
            visual_gate=bool(getattr(arguments, "visual_gate", False)),
            emit_redline_dxf_path=getattr(arguments, "emit_redline_dxf", None),
            emit_redline_png_path=getattr(arguments, "emit_redline_png", None),
            merkle_manifest=bool(getattr(arguments, "merkle_manifest", False)),
        )
        approved = (arguments.tier == "delivery" and report.get("status") == "passed"
                    and report.get("delivery_allowed") is True)
        if (not approved and arguments.tier == "delivery" and arguments.run_native_delivery is True
                and getattr(arguments, "delivery_output_dir", None) is None and arguments.delivery_evidence is None
                and eff_delivery_dir is not None and eff_delivery_dir != dxf_target.parent):
            from .inspection._delivery_release import publish_diagnostic

            publish_diagnostic(report, dxf_target.parent / "delivery-evidence.json")
        if approved and eff_delivery_dir is not None and eff_delivery_dir.is_dir():
            report["delivery_output_dir"] = str(eff_delivery_dir)
            from .cad_drivers.delivery_evidence import publish_companion_evidence
            binding = report.get("bound_artifacts", {}).get("delivery_evidence")
            if (
                getattr(arguments, "delivery_output_dir", None) is None
                and eff_delivery_dir != dxf_target.parent
                and binding and Path(binding["path"]).parent == eff_delivery_dir
                and arguments.delivery_evidence is None
                and "freshness" not in report["checks_by_id"]["formal_dwg_pdf_delivery"]["evidence"]
                and os.access(dxf_target.parent, os.W_OK)
            ):
                ev_in_deliv = Path(binding["path"])
                publish_companion_evidence(ev_in_deliv, dxf_target.with_suffix(".delivery-evidence.json"), binding["sha256"])
                if arguments.run_native_delivery is True:
                    publish_companion_evidence(ev_in_deliv, dxf_target.parent / "delivery-evidence.json", binding["sha256"])
        if arguments.record_regression_dir is not None and report["status"] == "failed":
            from .benchmark.regression_flywheel import export_acceptance_issue_to_regression_bundle

            cid = arguments.regression_case_id or f"acc-{dxf_target.stem}"
            exported = export_acceptance_issue_to_regression_bundle(
                arguments.record_regression_dir,
                case_id=cid,
                title=f"Unified Acceptance Regression: {dxf_target.name}",
                faulty_dxf_path=dxf_target,
                tier=arguments.tier,
                baseline_dxf_path=arguments.baseline_dxf,
                authorized_handles=arguments.authorized_handles,
                drawing_set_manifest_path=arguments.drawing_set_manifest,
                comment_ledger_path=arguments.comment_ledger,
                prior_acceptance_report_path=arguments.prior_acceptance,
                quality_rules_path=arguments.quality_rules,
            )
            report["exported_regression_bundle"] = {
                "case_id": exported["case_id"],
                "bundle_dir": exported["bundle_dir"],
                "passed": exported["passed"],
            }
    except (ValueError, TypeError, OSError, DXFError) as error:
        _write_error(f"user/validation error: {error}", arguments.as_json)
        return 2
    except Exception as error:
        _write_error(f"acceptance failure: {type(error).__name__}: {error}", arguments.as_json)
        return 1

    payload = {"command": "acceptance", **report}
    if arguments.as_json:
        print(_stable_json(payload))
    else:
        print(report["markdown_summary"])
    if report["status"] == "failed":
        return 1
    if arguments.fail_on_pending and report["status"] != "passed":
        return 1
    if arguments.tier == "delivery" and not approved:
        return 1
    return 0


def _session_and_checkpoint_command(arguments: argparse.Namespace) -> int:
    try:
        if arguments.command == "checkpoint":
            from .revision.checkpoints import (
                create_dxf_checkpoint,
                list_dxf_checkpoints,
                rollback_dxf_checkpoint,
            )

            if arguments.action == "list":
                res = list_dxf_checkpoints(arguments.store_dir, dxf_path=arguments.dxf_path)
            elif arguments.action == "create":
                if arguments.dxf_path is None:
                    raise ValueError("--dxf is required for 'checkpoint create'")
                res = create_dxf_checkpoint(arguments.dxf_path, arguments.store_dir, label=arguments.label)
            else:
                if not arguments.checkpoint_id:
                    raise ValueError("--id is required for 'checkpoint rollback'")
                res = rollback_dxf_checkpoint(
                    arguments.store_dir,
                    arguments.checkpoint_id,
                    target_dxf_path=arguments.dxf_path,
                )
            payload = {"command": "checkpoint", "action": arguments.action, **res}
            print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        from .cad_drivers.live_session import capture_live_session_snapshot, probe_live_cad_session

        if arguments.snapshot:
            res_live = capture_live_session_snapshot(
                arguments.output_dir,
                live_dxf_path=arguments.live_dxf_path,
                driver_preference=arguments.driver_preference,
            )
        else:
            res_live = probe_live_cad_session(
                live_dxf_path=arguments.live_dxf_path,
                driver_preference=arguments.driver_preference,
            )
        payload = {"command": "live-session", **res_live}
        print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
        if arguments.snapshot and res_live.get("status") != "captured":
            return 1
        return 0
    except (ValueError, KeyError, FileNotFoundError, TypeError, OSError) as error:
        _write_error(f"user/validation error: {error}", arguments.as_json)
        return 2
    except Exception as error:
        _write_error(f"checkpoint/live-session failure: {type(error).__name__}: {error}", arguments.as_json)
        return 1


def _fixture_change_command(arguments: argparse.Namespace) -> int:
    try:
        if arguments.mode == "public-evidence":
            from .benchmark.public_evidence import run_public_out_of_sample_evidence_suite

            rep = run_public_out_of_sample_evidence_suite(arguments.output_dir)
            payload = {"command": "fixture-change", "mode": arguments.mode, **rep}
            print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
            return 0 if rep["passed"] else 1

        from .modeling3d.fixture_change_engine import (
            propagate_fixture_engineering_change,
            run_three_round_fixture_change_acceptance,
        )

        if arguments.mode == "three-round-eval":
            rep3 = run_three_round_fixture_change_acceptance(arguments.output_dir)
            payload3 = {"command": "fixture-change", "mode": arguments.mode, **rep3}
            print(_stable_json(payload3) if arguments.as_json else json.dumps(payload3, ensure_ascii=False, indent=2))
            return 0 if rep3["passed"] else 1

        import re as _re

        base_cfg = None
        state_family: str | None = None
        if arguments.baseline_state_path is not None:
            raw_st = json.loads(arguments.baseline_state_path.expanduser().resolve(strict=True).read_text(encoding="utf-8-sig"))
            if isinstance(raw_st, dict) and raw_st.get("assembly_family"):
                state_family = str(raw_st["assembly_family"])
            base_cfg = raw_st.get("config", raw_st) if isinstance(raw_st, dict) else raw_st

        explicit_family = getattr(arguments, "assembly_family", None)
        if explicit_family is not None and state_family is not None and explicit_family != state_family:
            raise ValueError(
                f"--family {explicit_family!r} conflicts with baseline state assembly_family={state_family!r}"
            )
        eff_family = explicit_family or state_family or "drilling_jig"

        updates: dict[str, object] = {}
        for pair in arguments.param_pairs:
            if "=" not in pair:
                raise ValueError(f"expected key=value in --set, got {pair!r}")
            k, v_raw = pair.split("=", 1)
            k = k.strip()
            v_raw = v_raw.strip()
            if _re.fullmatch(r"[+-]?\d+", v_raw):
                updates[k] = int(v_raw)
            else:
                try:
                    updates[k] = float(v_raw)
                except ValueError:
                    updates[k] = v_raw

        res = propagate_fixture_engineering_change(
            arguments.output_dir,
            assembly_family=eff_family,
            baseline_config=base_cfg,
            change_prompt=arguments.change_prompt,
            parameter_updates=updates or None,
        )
        payload_p = {"command": "fixture-change", "mode": arguments.mode, **res}
        print(_stable_json(payload_p) if arguments.as_json else json.dumps(payload_p, ensure_ascii=False, indent=2))
        return 0 if res["status"] == "passed" else 1
    except (ValueError, KeyError, FileNotFoundError, TypeError, OSError) as error:
        _write_error(f"user/validation error: {error}", arguments.as_json)
        return 2
    except Exception as error:
        _write_error(f"fixture-change failure: {type(error).__name__}: {error}", arguments.as_json)
        return 1


def _parse_expect_pairs(pairs: Sequence[str]) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for raw in pairs:
        if "=" not in raw:
            raise ValueError(f"expected PATTERN=COUNT in --expect, got {raw!r}")
        pat, cnt_s = raw.rsplit("=", 1)
        pat = pat.strip()
        if not pat:
            raise ValueError("empty text pattern in --expect")
        out.append((pat, int(cnt_s.strip())))
    return out


def _industry_and_suite_command(arguments: argparse.Namespace) -> int:
    try:
        if arguments.command == "generate-sld":
            from .electrical.sld import generate_electrical_sld_bundle

            if arguments.spec_path is not None:
                spec = json.loads(arguments.spec_path.expanduser().resolve(strict=True).read_text(encoding="utf-8-sig"))
            else:
                spec = {
                    "title": "110kV/35kV 变电站电气主接线图",
                    "sheet": {"width_mm": 440, "height_mm": 317},
                    "title_block": {"专业": "电气", "比例": "示意", "图号": "SLD-01"},
                    "voltage_levels": [
                        {
                            "name": "110kV",
                            "bus": "双母线",
                            "feeders": ["110kV进线1", "110kV进线2"],
                            "transformers": ["1#主变", "2#主变"],
                            "pt": 2,
                        },
                        {
                            "name": "35kV",
                            "bus": "单母分段",
                            "feeders": ["35kV出线1", "35kV出线2", "35kV出线3", "35kV出线4"],
                            "pt": 2,
                            "capacitors": 2,
                        },
                    ],
                }
            expects = _parse_expect_pairs(arguments.expect_pairs)
            out_sld = arguments.output_dir.expanduser().resolve()
            if getattr(arguments, "tcc_plot", False):
                from .electrical.short_circuit_and_secondary import export_tcc_coordination_plot

                out_sld.mkdir(parents=True, exist_ok=True)
                tcc_res = export_tcc_coordination_plot(
                    spec,
                    output_dxf_path=out_sld / f"{arguments.stem}_tcc.dxf",
                    output_svg_path=out_sld / f"{arguments.stem}_tcc.svg",
                )
                payload_tcc = {"command": "generate-sld", "mode": "tcc-plot", **tcc_res}
                print(_stable_json(payload_tcc) if arguments.as_json else json.dumps(payload_tcc, ensure_ascii=False, indent=2))
                return 0 if tcc_res.get("status") != "failed" else 1
            bundle = generate_electrical_sld_bundle(
                spec,
                out_sld,
                stem=arguments.stem,
                expect_text=expects or None,
                fault_spec=spec.get("fault_spec") if isinstance(spec.get("fault_spec"), dict) else None,
                auto_size_from_fault=bool(getattr(arguments, "auto_size_from_fault", False)),
            )
            payload = {
                "command": "generate-sld",
                "status": bundle["status"],
                "drawing_time_plan": bundle.get("drawing_time_plan"),
                "artifacts": bundle["artifacts"],
                "audit_summary": bundle["audit_summary"],
                "process": bundle["process"],
            }
            print(_stable_json(payload) if arguments.as_json else json.dumps(payload, ensure_ascii=False, indent=2))
            return 0 if bundle["status"] == "passed" else 1

        if arguments.command == "audit-sld":
            from .electrical.sld import audit_electrical_sld

            dxf_p = arguments.source.expanduser().resolve(strict=True)
            expects = _parse_expect_pairs(arguments.expect_pairs)
            rep = audit_electrical_sld(
                dxf_p,
                expects,
                40,
                labels_only=bool(getattr(arguments, "labels_only", False)),
            )
            payload_a = {
                "command": "audit-sld",
                **rep,
            }
            print(_stable_json(payload_a) if arguments.as_json else json.dumps(payload_a, ensure_ascii=False, indent=2))
            return 0 if rep["status"] in {"passed", "labels_passed_equipment_unverified"} else 1

        if arguments.command == "generate-pavement":
            from .civil.pavement import generate_pavement_bundle

            if arguments.spec_path is not None:
                spec_p = json.loads(arguments.spec_path.expanduser().resolve(strict=True).read_text(encoding="utf-8-sig"))
            else:
                spec_p = {
                    "title": "主干路沥青混凝土路面结构图",
                    "width": 10000,
                    "vertical_exaggeration": 5,
                    "scale_note": "水平按实际尺寸，竖向放大5倍示意",
                    "layers": [
                        {"name": "上面层", "material": "细粒式改性沥青混凝土 AC-13C", "thickness": 40},
                        {"name": "中面层", "material": "中粒式沥青混凝土 AC-20C", "thickness": 60},
                        {"name": "下面层", "material": "粗粒式沥青混凝土 AC-25C", "thickness": 80},
                        {"name": "基层", "material": "5%水泥稳定碎石", "thickness": 360},
                        {"name": "底基层", "material": "级配碎石", "thickness": 200},
                    ],
                    "annotations": ["未注明单位均为 mm", "压实度及弯沉指标按 JTG D50 执行"],
                }
            out_p = arguments.output_dir.expanduser().resolve()
            bundle_p = generate_pavement_bundle(spec_p, out_p)
            payload_pv = {
                "command": "generate-pavement",
                "status": bundle_p["status"],
                "drawing_time_plan": bundle_p.get("drawing_time_plan"),
                "artifacts": bundle_p["artifacts"],
                "audit_summary": bundle_p["audit_summary"],
            }
            print(_stable_json(payload_pv) if arguments.as_json else json.dumps(payload_pv, ensure_ascii=False, indent=2))
            return 0 if bundle_p["status"] == "passed" else 1

        if arguments.command == "generate-wwtp":
            from .environmental.workflows import run_wwtp_workflow, wwtp_task_succeeded

            spec_w = (
                json.loads(arguments.spec_path.expanduser().resolve(strict=True).read_text(encoding="utf-8-sig"))
                if arguments.spec_path is not None
                else {}
            )
            if not isinstance(spec_w, dict):
                raise ValueError("WWTP --spec must be a JSON object")
            mode = arguments.mode.replace("-", "_")
            if mode != "hydraulic_profile" and (arguments.notes is not None or arguments.memory_path is not None):
                raise ValueError("--notes and --memory apply only to hydraulic-profile")
            if mode != "valve_vault" and arguments.dn_mm is not None:
                raise ValueError("--dn-mm applies only to valve-vault")
            if arguments.notes:
                spec_w["notes"] = arguments.notes
            stem = arguments.stem
            if stem is None:
                stem = "wwtp_hydraulic_elevation" if mode == "hydraulic_profile" else f"wwtp_{mode}"
            result = run_wwtp_workflow(
                mode, spec_w, arguments.output_dir, stem=stem,
                dn_mm=arguments.dn_mm if arguments.dn_mm is not None else 600,
                preference_memory_path=arguments.memory_path,
            )
            payload_w = {"command": "generate-wwtp", "mode": arguments.mode, **result}
            print(_stable_json(payload_w) if arguments.as_json else json.dumps(payload_w, ensure_ascii=False, indent=2))
            return 0 if wwtp_task_succeeded(mode, result) else 1

        if arguments.command == "reconstruct-tianzheng":
            from .hvac.tianzheng_proxy import TianzhengAuditError, reconstruct_tianzheng_file

            try:
                stats_tz = reconstruct_tianzheng_file(arguments.source, arguments.output_dxf, remove_proxies=True)
            except TianzhengAuditError as aud_err:
                payload_err = {
                    "command": "reconstruct-tianzheng",
                    "status": "failed",
                    "audit_error_count": len(aud_err.audit_errors),
                    "error": str(aud_err),
                    **aud_err.stats,
                }
                print(_stable_json(payload_err) if arguments.as_json else json.dumps(payload_err, ensure_ascii=False, indent=2))
                return 1
            payload_tz: dict[str, object] = {"command": "reconstruct-tianzheng", "status": "succeeded", **stats_tz}
            if getattr(arguments, "bim_graph", False):
                from .hvac.tianzheng_graph import build_tianzheng_bim_graph

                payload_tz["bim_graph"] = build_tianzheng_bim_graph(
                    arguments.source if arguments.source.suffix.lower() == ".dxf" else arguments.output_dxf
                )
            print(_stable_json(payload_tz) if arguments.as_json else json.dumps(payload_tz, ensure_ascii=False, indent=2))
            return 0

        if arguments.command == "audit-hvac":
            from .hvac.auditor import audit_hvac_drawing_set, audit_single_hvac_dxf, collect_hvac_sheets_in_dir
            from .hvac.models import HeatingNetworkModel, validate_heating_network_model

            src_h = arguments.source.expanduser().resolve(strict=True)
            if src_h.suffix.lower() == ".json":
                h_model = HeatingNetworkModel.load_json(src_h)
                if arguments.dxf_dir is not None:
                    d_dir = arguments.dxf_dir.expanduser().resolve(strict=True)
                    s_map = collect_hvac_sheets_in_dir(d_dir, model=h_model)
                    rep_set = audit_hvac_drawing_set(h_model, s_map)
                    payload_ah = {"command": "audit-hvac", **rep_set}
                    print(_stable_json(payload_ah) if arguments.as_json else json.dumps(payload_ah, ensure_ascii=False, indent=2))
                    return 0 if rep_set["overall_passed"] else 1
                topo_rep = validate_heating_network_model(h_model)
                payload_ah = {"command": "audit-hvac", "passed": bool(topo_rep["valid"]), **topo_rep}
                print(_stable_json(payload_ah) if arguments.as_json else json.dumps(payload_ah, ensure_ascii=False, indent=2))
                return 0 if topo_rep["valid"] else 1
            rep_h = audit_single_hvac_dxf(src_h)
            payload_ah = {"command": "audit-hvac", **rep_h}
            print(_stable_json(payload_ah) if arguments.as_json else json.dumps(payload_ah, ensure_ascii=False, indent=2))
            return 0 if rep_h["passed"] else 1

        if arguments.command == "generate-hvac":
            from .hvac.auditor import audit_hvac_drawing_set
            from .hvac.drafter import (
                generate_hvac_axonometric_sheet,
                generate_hvac_floor_plan_sheet,
                generate_hvac_notes_and_schedule_sheet,
            )
            from .hvac.models import (
                HeatingNetworkModel,
                build_hvac_load_model_from_bim_graph,
                plan_hvac_sheet_specs_for_model,
                validate_heating_network_model,
            )

            base_p = arguments.base_dxf_path.expanduser().resolve(strict=True)
            auto_sz = bool(getattr(arguments, "auto_size", False))
            if arguments.model_path is not None:
                h_model = HeatingNetworkModel.load_json(arguments.model_path.expanduser().resolve(strict=True))
            elif getattr(arguments, "bim_graph", False):
                bim_rep = build_hvac_load_model_from_bim_graph(base_p, auto_size=auto_sz)
                h_model = bim_rep["model"] if isinstance(bim_rep, dict) and "model" in bim_rep else bim_rep
            else:
                raise ValueError("--model or --bim-graph is required for 'generate-hvac'")
            topo_pre = validate_heating_network_model(h_model)
            sizable_codes = {"HVAC_HYDRAULIC_LIMIT_EXCEEDED", "RISER_DIAMETER_TAPER_INVERSION", "HVAC_LOOP_HYDRAULIC_IMBALANCE"}
            blocking_pre_errors = [
                iss
                for iss in topo_pre.get("issues", ())
                if iss.get("severity") == "error" and (not auto_sz or iss.get("code") not in sizable_codes)
            ]
            if blocking_pre_errors:
                payload_bad = {
                    "command": "generate-hvac",
                    "status": "failed",
                    "stage": "model_validation",
                    "topology_validation": topo_pre,
                }
                print(_stable_json(payload_bad) if arguments.as_json else json.dumps(payload_bad, ensure_ascii=False, indent=2))
                return 1
            out_h = arguments.output_dir.expanduser().resolve()
            out_h.mkdir(parents=True, exist_ok=True)
            planned_specs = plan_hvac_sheet_specs_for_model(h_model)
            sheets_out: list[dict[str, object]] = []
            sheet_dxf_map: dict[str, Path] = {}
            active_m = h_model
            for spec in planned_specs:
                sk = str(spec["sheet_key"])
                dwg_no = str(spec["drawing_no"])
                title = str(spec["sheet_title"])
                out_p = out_h / str(spec["filename"])
                pm = str(spec["plan_mode"])
                if spec.get("is_plan"):
                    s_meta = dict(
                        generate_hvac_floor_plan_sheet(
                            h_model,
                            base_p,
                            out_p,
                            plan_mode=pm,  # type: ignore[arg-type]
                            drawing_no=dwg_no,
                            sheet_title=title,
                            target_floors=spec["floors"],
                            auto_size=auto_sz,
                        )
                    )
                elif pm == "axonometric":
                    s_meta = dict(generate_hvac_axonometric_sheet(h_model, out_p, drawing_no=dwg_no, auto_size=auto_sz))
                else:
                    s_meta = dict(
                        generate_hvac_notes_and_schedule_sheet(h_model, out_p, drawing_no=dwg_no, auto_size=auto_sz)
                    )
                om = s_meta.pop("optimized_model", None)
                if om is not None:
                    active_m = om
                sheets_out.append({"sheet_key": sk, **s_meta})
                sheet_dxf_map[sk] = out_p
            topo_post = validate_heating_network_model(active_m)
            audit_post = audit_hvac_drawing_set(
                active_m,
                sheet_dxf_map,
                require_balancing_audit=auto_sz,
            )
            ok_gh = bool(audit_post.get("overall_passed")) and int(audit_post.get("error_count", 0)) == 0
            payload_gh = {
                "command": "generate-hvac",
                "status": "succeeded" if ok_gh else "failed",
                "sheets": sheets_out,
                "drawing_time_plan": combined_plan({
                    s["sheet_key"]: s["drawing_time_plan"] for s in sheets_out if s.get("drawing_time_plan")
                }),
                "topology_validation": topo_post,
                "audit_summary": {
                    "overall_passed": audit_post.get("overall_passed"),
                    "error_count": audit_post.get("error_count"),
                    "warning_count": audit_post.get("warning_count"),
                },
            }
            print(_stable_json(payload_gh) if arguments.as_json else json.dumps(payload_gh, ensure_ascii=False, indent=2))
            return 0 if ok_gh else 1

        # bridge-suite: CWD-independent calculation + full A3 CAD album + calc book + optional thesis docx
        from .civil.bridge_calc import ingest_bridge_survey_data, run_full_bridge_calculation
        from .civil.bridge_calc_book import generate_bridge_calculation_book_markdown
        from .civil.bridge_checks import lookup_bar_or_tendon
        from .civil.bridge_drawings import generate_full_bridge_drawing_set
        from .standards.template_learner import learn_template_styles

        params: dict[str, object] = {}
        if arguments.params_path is not None:
            params.update(json.loads(arguments.params_path.expanduser().resolve(strict=True).read_text(encoding="utf-8-sig")))
        if arguments.preset is not None:
            p_clean = str(arguments.preset).strip()
            params["preset"] = "" if p_clean.lower() in {"", "none", "custom", "off"} else p_clean
        elif arguments.params_path is None and "preset" not in params:
            params["preset"] = "wenchang"
        if getattr(arguments, "sheet_scheme", None):
            params["sheet_scheme"] = arguments.sheet_scheme
        if arguments.survey_path is not None:
            surv = json.loads(arguments.survey_path.expanduser().resolve(strict=True).read_text(encoding="utf-8-sig"))
            params = {**params, **ingest_bridge_survey_data(surv)["merged_bridge_params"]}
        if getattr(arguments, "drbridge_new_txt_path", None) is not None:
            params["drbridge_new_txt"] = str(arguments.drbridge_new_txt_path.expanduser().resolve(strict=True))
        if arguments.fem_results_path is not None:
            params["independent_fem_results"] = str(arguments.fem_results_path.expanduser().resolve(strict=True))
        if getattr(arguments, "sub_fem_results_path", None) is not None:
            params["substructure_fem_results"] = str(arguments.sub_fem_results_path.expanduser().resolve(strict=True))
        if getattr(arguments, "fem_solver", "none") != "none":
            params["fem_solver"] = arguments.fem_solver
        student_meta = (
            json.loads(arguments.student_info_path.expanduser().resolve(strict=True).read_text(encoding="utf-8-sig"))
            if getattr(arguments, "student_info_path", None) is not None
            else None
        )

        if getattr(arguments, "lookup_bar", None):
            calc_lb = run_full_bridge_calculation(params)
            try:
                traced = lookup_bar_or_tendon(calc_lb, str(arguments.lookup_bar))
            except KeyError as exc:
                traced = {"found": False, "item_id": str(arguments.lookup_bar), "error": str(exc)}
            payload_lb = {"command": "bridge-suite", "mode": "lookup-bar", **traced}
            print(_stable_json(payload_lb) if arguments.as_json else json.dumps(payload_lb, ensure_ascii=False, indent=2))
            return 0 if traced.get("found") is not False else 1

        out_b = arguments.output_dir.expanduser().resolve()
        out_b.mkdir(parents=True, exist_ok=True)

        if getattr(arguments, "calc_only", False):
            calc_co = run_full_bridge_calculation(params)
            rep_json = out_b / "bridge_calculation_report.json"
            book_md = out_b / "bridge_calculation_book.md"
            rep_json.write_text(json.dumps(calc_co, ensure_ascii=False, indent=2), encoding="utf-8")
            generate_bridge_calculation_book_markdown(calc_co, output_path=book_md)
            ok_co = calc_co.get("calculation_status") == "passed"
            payload_co = {
                "command": "bridge-suite",
                "mode": "calc-only",
                "status": "passed" if ok_co else "failed",
                "calculation_status": calc_co.get("calculation_status"),
                "calculation_json_path": str(rep_json),
                "calculation_book_path": str(book_md),
                "graduation_readiness_status": calc_co.get("graduation_readiness_status"),
                "independent_cross_check": calc_co.get("independent_cross_check"),
            }
            print(_stable_json(payload_co) if arguments.as_json else json.dumps(payload_co, ensure_ascii=False, indent=2))
            return 0 if ok_co else 1

        learned_template_summary: dict[str, object] | None = None
        eff_template_dir = getattr(arguments, "template_dir", None)
        learn_docx = getattr(arguments, "learn_docx_path", None)
        learn_dxf = getattr(arguments, "learn_dxf_path", None)
        if learn_docx is not None or learn_dxf is not None:
            eff_template_dir = eff_template_dir or (out_b / ".cad-memory")
            learned_template_summary = learn_template_styles(
                docx_path=learn_docx,
                dxf_path_or_dir=learn_dxf,
                output_dir=eff_template_dir,
                confirm_preferences=True,
            )

        render_previews = bool(getattr(arguments, "with_previews", False) and not getattr(arguments, "no_previews", False))
        suite_res = generate_full_bridge_drawing_set(
            params,
            out_b,
            render_png=render_previews,
            template_memory_dir=eff_template_dir,
            preference_memory_path=(eff_template_dir / "project-preferences.json") if eff_template_dir else None,
            baseline_report=getattr(arguments, "baseline_path", None),
            generate_figures=True,
            generate_thesis_docx=bool(arguments.with_thesis or student_meta is not None or learn_docx is not None),
            student_metadata=student_meta,
        )

        ok = suite_res.get("status") == "passed" and suite_res.get("calculation_status") != "failed"
        payload_b: dict[str, object] = {
            "command": "bridge-suite",
            "status": "passed" if ok else "failed",
            "calculation_status": suite_res.get("calculation_status"),
            "drawing_count": len(suite_res.get("sheets", [])),
            "drawing_time_plan": suite_res.get("drawing_time_plan"),
            "calculation_json_path": suite_res.get("calculation_report_path"),
            "calculation_book_path": suite_res.get("calculation_book_path"),
            "manifest_path": suite_res.get("manifest_path"),
            "thesis_docx_path": suite_res.get("graduation_thesis_docx_path"),
            "independent_cross_check": suite_res.get("independent_cross_check"),
        }
        if learned_template_summary is not None:
            payload_b["learned_template_summary"] = {
                "output_dir": learned_template_summary["output_dir"],
                "thesis_template_path": learned_template_summary["thesis_template_path"],
                "album_template_path": learned_template_summary["album_template_path"],
            }
        print(_stable_json(payload_b) if arguments.as_json else json.dumps(payload_b, ensure_ascii=False, indent=2))
        return 0 if ok else 1
    except (ValueError, KeyError, FileNotFoundError, TypeError, OSError) as error:
        _write_error(f"user/validation error: {error}", arguments.as_json)
        return 2
    except Exception as error:
        _write_error(f"{arguments.command} failure: {type(error).__name__}: {error}", arguments.as_json)
        return 1


def _platform_upgrade_command(arguments: argparse.Namespace) -> int:
    try:
        if arguments.command == 'redline-closeout':
            from .revision.redline_pdf import run_redline_pdf_to_closeout

            res = run_redline_pdf_to_closeout(
                arguments.source_dxf,
                arguments.redline_pdf,
                arguments.output_dir,
                auto_execute=not getattr(arguments, 'no_execute', False),
            )
        elif arguments.command == 'tolerance-dfm':
            from .inspection.tolerance_and_dfm import (
                analyze_tolerance_stackup_1d,
                audit_fit_and_gdt_on_dxf,
                audit_mechanical_dfm,
                solve_iso_fit,
            )

            norm_mode = str(arguments.mode).replace('_', '-')
            if norm_mode == 'iso-fit':
                if not arguments.callout and getattr(arguments, 'nominal_mm', None) is None:
                    raise ValueError("--callout or --nominal-mm is required when --mode iso-fit (e.g. 'Ø40 H7/g6')")
                res = solve_iso_fit(
                    callout=arguments.callout,
                    nominal_mm=getattr(arguments, 'nominal_mm', None),
                    hole_zone=getattr(arguments, 'hole_zone', 'H7'),
                    shaft_zone=getattr(arguments, 'shaft_zone', 'g6'),
                )
            elif norm_mode == 'stackup-1d':
                if not getattr(arguments, 'chain_input', None):
                    raise ValueError("--chain (JSON file path or inline JSON array) is required when --mode stackup-1d")
                raw_chain = str(arguments.chain_input).strip()
                chain_cand = Path(raw_chain).expanduser()
                if chain_cand.is_file():
                    parsed_chain = json.loads(chain_cand.read_text(encoding='utf-8-sig'))
                else:
                    parsed_chain = json.loads(raw_chain.lstrip('\ufeff'))
                if isinstance(parsed_chain, dict) and 'chain' in parsed_chain:
                    chain_list = parsed_chain['chain']
                    tmin = (
                        arguments.target_min_mm
                        if arguments.target_min_mm is not None
                        else parsed_chain.get('target_min_mm')
                    )
                    tmax = (
                        arguments.target_max_mm
                        if arguments.target_max_mm is not None
                        else parsed_chain.get('target_max_mm')
                    )
                else:
                    chain_list = parsed_chain
                    tmin = arguments.target_min_mm
                    tmax = arguments.target_max_mm
                if not isinstance(chain_list, list) or not chain_list:
                    raise ValueError("--chain must provide a non-empty list of 1D stack-up contributors")
                norm_chain = [
                    ({**c, "direction": c["sign"]} if isinstance(c, dict) and "direction" not in c and "sign" in c else c)
                    for c in chain_list
                ]
                res = analyze_tolerance_stackup_1d(norm_chain, target_min_mm=tmin, target_max_mm=tmax)
            elif norm_mode == 'fit-gdt-audit':
                if arguments.dxf_path is None:
                    raise ValueError("--dxf is required when --mode fit-gdt-audit")
                res = audit_fit_and_gdt_on_dxf(arguments.dxf_path.expanduser().resolve(strict=True))
            elif norm_mode == 'brep-dfm':
                from .inspection.brep_dfm import analyze_brep_dfm

                step_p = getattr(arguments, 'step_path', None)
                spec_p = getattr(arguments, 'spec_path', None)
                if step_p is None and spec_p is None:
                    raise ValueError("--step or --spec is required when --mode brep-dfm")
                target_b = (
                    step_p.expanduser().resolve(strict=True)
                    if step_p is not None
                    else json.loads(spec_p.expanduser().resolve(strict=True).read_text(encoding='utf-8-sig'))
                )
                res = analyze_brep_dfm(target_b)
            elif norm_mode == 'apply-remediation':
                from .inspection.tolerance_and_dfm import apply_dfm_remediation_patches

                spec_p = getattr(arguments, 'spec_path', None)
                cfg_r = (
                    json.loads(spec_p.expanduser().resolve(strict=True).read_text(encoding='utf-8-sig'))
                    if spec_p is not None
                    else {}
                )
                patches_r = cfg_r.get('patches') if isinstance(cfg_r, dict) else cfg_r
                target_r = (
                    arguments.dxf_path.expanduser().resolve(strict=True)
                    if arguments.dxf_path is not None
                    else (
                        arguments.step_path.expanduser().resolve(strict=True)
                        if getattr(arguments, 'step_path', None) is not None
                        else (cfg_r.get('target') if isinstance(cfg_r, dict) else None)
                    )
                )
                if target_r is None:
                    raise ValueError("--dxf, --step, or --spec['target'] is required when --mode apply-remediation")
                res = apply_dfm_remediation_patches(
                    target_r,
                    patches_r or [],
                    output_path=getattr(arguments, 'output_path', None),
                )
            elif norm_mode == 'certify-mates-v2':
                from .modeling3d.assembly_mates import certify_assembly_mates_with_tolerances

                spec_p = getattr(arguments, 'spec_path', None)
                if spec_p is None:
                    raise ValueError("--spec is required when --mode certify-mates-v2")
                cfg_m = json.loads(spec_p.expanduser().resolve(strict=True).read_text(encoding='utf-8-sig'))
                res = certify_assembly_mates_with_tolerances(
                    cfg_m.get('mates_spec') or cfg_m.get('mates') or [],
                    cfg_m.get('part_meshes') or {},
                    cfg_m.get('tolerance_links'),
                    schema_version='cad-mate-tolerance-certificate/v2',
                    perturb_6dof=True,
                    required_min_clearance_mm=float(cfg_m.get('required_min_clearance_mm', 0.0)),
                )
            else:
                if arguments.dxf_path is None and getattr(arguments, 'spec_path', None) is None:
                    raise ValueError("--dxf or --spec is required when --mode dfm-audit")
                spec_d = (
                    json.loads(arguments.spec_path.expanduser().resolve(strict=True).read_text(encoding='utf-8-sig'))
                    if getattr(arguments, 'spec_path', None) is not None
                    else None
                )
                res = audit_mechanical_dfm(
                    dxf_path=arguments.dxf_path.expanduser().resolve(strict=True) if arguments.dxf_path is not None else None,
                    spec_dict=spec_d,
                )
        elif arguments.command == 'enterprise-pack':
            from .standards.enterprise_pack import (
                apply_enterprise_pack_to_dxf,
                create_enterprise_pack,
                load_enterprise_pack,
            )

            if arguments.action == 'create':
                res = create_enterprise_pack(
                    arguments.pack_path,
                    pack_id=arguments.pack_id,
                    organization_name=arguments.organization_name,
                    org_code=arguments.org_code,
                    sample_dxf_path=arguments.sample_dxf,
                    ctb_path=arguments.ctb_path,
                )
            elif arguments.action == 'inspect':
                man, std = load_enterprise_pack(arguments.pack_path)
                res = {"manifest": man.model_dump(), "standard_name": std.name}
            else:
                if arguments.source_dxf is None or arguments.output_dxf is None:
                    raise ValueError("--dxf and --out are required when action='apply'")
                res = apply_enterprise_pack_to_dxf(arguments.source_dxf, arguments.pack_path, arguments.output_dxf)
        else:
            from .benchmark.skill_routing_eval import run_skill_routing_evaluation

            res = run_skill_routing_evaluation()
    except Exception as error:
        _write_error(f"{arguments.command} failure: {error}", getattr(arguments, 'as_json', False))
        return 1

    print(_stable_json(res) if getattr(arguments, 'as_json', False) else json.dumps(res, ensure_ascii=False, indent=2))
    return 1 if res.get("status") == "failed" else 0


def _mcp_command(arguments: argparse.Namespace) -> int:
    from .path_guard import MCPSandboxError

    tool_mode = "compact" if getattr(arguments, "compact_tools", False) else None
    try:
        if arguments.command == "mcp-stdio":
            from .mcp.stdio_server import serve_stdio

            return serve_stdio(
                workspace_root=arguments.workspace_root,
                read_only=getattr(arguments, "read_only", None),
                allowed_tools=getattr(arguments, "allowed_tools", None),
                tool_discovery_mode=tool_mode,
                domains=getattr(arguments, "domains", None),
            )

        import uvicorn
        from .mcp.http_app import create_mcp_http_app

        app = create_mcp_http_app(
            arguments.workspace_root,
            read_only=getattr(arguments, "read_only", None),
            allowed_tools=getattr(arguments, "allowed_tools", None),
            tool_discovery_mode=tool_mode,
            domains=getattr(arguments, "domains", None),
        )
        uvicorn.run(app, host=arguments.host, port=arguments.port, log_level="info")
        return 0
    except (MCPSandboxError, ValueError) as error:
        _write_error(f"{arguments.command} configuration/sandbox error: {error}", False)
        return 2
    except OSError as error:
        _write_error(f"{arguments.command} I/O or network bind error: {error}", False)
        return 1


def _validate_spec(path: Path, as_json: bool) -> int:
    try:
        from cad_skill_core.inspection.workflow import preflight
        from cad_skill_core.schema.io import load_spec
        resolved = path.expanduser().resolve(strict=True)
        from cad_skill_core.redraw_evidence import check_reconstruction, source_directory
        spec = load_spec(resolved)
        gate = preflight(spec)
        check_reconstruction(source_directory(resolved), spec).apply(gate)
        from cad_skill_core.comparison_inputs import prepare_comparison
        prepare_comparison(resolved, resolved, None, spec).apply(gate, "comparison")
    except Exception as error:
        _write_error(f"invalid drawing specification: {path}: {error}", as_json)
        return 2
    payload = {
        "command": "validate-spec",
        "path": str(resolved),
        "status": "valid" if gate["draft_allowed"] else "blocked_by_spec_validation",
    }
    # Keep the original machine-readable success envelope for existing clients.
    if gate["status"] != "passed":
        payload.update(readiness=gate["readiness"], preflight=gate, delivery_allowed=False)
    if as_json:
        print(_stable_json(payload))
    else:
        print(f"{payload['status']}: {resolved} ({gate['readiness']})")
        for item in gate["issues"]:
            print(f"{item['code']} {item['message']}")
    return 0 if gate["draft_allowed"] else 1


def _write_result(command: str, result: PipelineResult, as_json: bool) -> None:
    payload = {
        "audit_path": str(result.audit_path),
        "command": command,
        "outputs": [str(path) for path in result.outputs],
        "status": result.status,
        "task_dir": str(result.task_dir),
        "artifact_role": getattr(result, "artifact_role", "working_copy" if result.status != "failed" else "diagnostic"),
        "delivery_allowed": False,
        "workflow": getattr(result, "workflow", None),
    }
    plan = getattr(result, "drawing_time_plan", None)
    if plan is not None:
        payload["drawing_time_plan"] = plan
    gears = getattr(result, "gear_contours", None)
    if gears:
        payload["gear_contours"] = gears
    if as_json:
        print(_stable_json(payload))
        return
    print(f"status: {result.status}")
    if payload["artifact_role"] == "working_copy":
        print("当前为审阅用工作副本。正式交付需单独完成交付级验收。")
    if plan is not None:
        print(plan_summary(plan))
    if gears:
        from .inspection.gear_review import gear_summary
        print(gear_summary(gears))
    print(f"task: {result.task_dir}")
    print(f"audit: {result.audit_path}")
    for path in result.outputs:
        print(f"output: {path}")


def _write_error(message: str, as_json: bool) -> None:
    if as_json:
        print(_stable_json({"error": message, "status": "error"}), file=sys.stderr)
    else:
        print(f"error: {message}", file=sys.stderr)


def _stable_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


if __name__ == "__main__":
    raise SystemExit(main())
