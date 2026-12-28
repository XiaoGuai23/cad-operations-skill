"""Hash-bound, incremental DXF revision with verified atomic publication."""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import errno
import hashlib
import json
import os
from pathlib import Path
import tempfile

from cad_skill_core.dxf_safety import read_dxf_private

from .common import (RevisionError, compare_untouched, save_revision_candidate, sha256_file,
                     snapshot_modelspace, stable_id, validate_tolerance)
from .edits import EDITS

CONSTRAINTS = {'align', 'contact', 'resize_fixed_edge', 'set_length'}
ANNOTATIONS = {'dimension_move', 'dimension_text_mode', 'leader_move', 'link_callout'}
UNITS = {'unitless': 0, 'in': 1, 'ft': 2, 'mm': 4, 'cm': 5, 'm': 6}
META = {'id', 'comment', 'source', 'supersedes'}


def _json(value) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
    except (TypeError, ValueError, OverflowError) as error:
        raise RevisionError(f'plan/report must contain finite JSON values: {error}') from error


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise RevisionError(f'duplicate JSON key: {key}')
        result[key] = value
    return result


def load_revision_plan(path: Path) -> dict:
    def invalid_constant(value):
        raise RevisionError(f'non-finite JSON constant: {value}')
    return json.loads(Path(path).read_text(encoding='utf-8-sig'), object_pairs_hook=_pairs,
                      parse_constant=invalid_constant)


def _source(path: Path, *, inventory: bool = False, inventory_bytes: bytes | None = None):
    path = Path(path).expanduser().resolve(strict=True)
    if not path.is_file() or path.suffix.lower() != '.dxf':
        raise RevisionError('this incremental backend accepts DXF; edit DWG through native CAD tools or an explicitly verified exchange copy')
    # Audit may repair a drawing. Never let it mutate the shared inspection
    # object, even when an upload request already parsed the same source.
    if inventory and inventory_bytes is not None:
        from cad_skill_core.dxf_safety import decode_r12_labels, parse_dxf_bytes

        digest = hashlib.sha256(inventory_bytes).hexdigest()
        doc = decode_r12_labels(parse_dxf_bytes(inventory_bytes))
    else:
        digest = sha256_file(path)
        doc = read_dxf_private(path, copy_from_scope=inventory)
    audit = doc.audit()
    if audit.has_errors or audit.has_fixes:
        raise RevisionError('baseline DXF audit failed; repair a copy before revision')
    return path, digest, doc


def _inventory_polyline_box(entity):
    """Bound bulged edges in WCS, including shallow arcs dropped by path conversion."""
    from math import hypot
    from ezdxf.math import BoundingBox

    ocs = entity.ocs()
    vertices = list(entity.vertices_in_wcs())
    box = BoundingBox(vertices)
    if not entity.has_arc:
        return box
    low, high = list(box.extmin), list(box.extmax)
    for i in range(len(vertices) if entity.closed else len(vertices) - 1):
        bulge = float(entity[i][4])
        if not bulge:
            continue
        start, end = vertices[i], vertices[(i + 1) % len(vertices)]
        chord = end - start
        normal = ocs.uz.cross(chord)
        if bulge < 0:
            normal = -normal
        b = abs(bulge)
        mid = (start + end) * .5
        for axis in range(3):
            # Project the chord and its in-plane perpendicular onto each axis.
            # Only include the supporting circle's extremum if it lies on the
            # bulged side of the chord. Factor center +/- radius before
            # dividing by b to avoid subtracting huge near-equal distances.
            c, n = chord[axis], normal[axis]
            length = hypot(c, n)
            if not length:
                continue
            for sign in (-1, 1):
                q = sign * n
                plus = length + q if q >= 0 else c * c / (length - q)
                minus = length - q if q <= 0 else c * c / (length + q)
                if plus <= b * b * minus:
                    value = mid[axis] + sign * (plus / b + b * minus) * .25
                    low[axis] = min(low[axis], value)
                    high[axis] = max(high[axis], value)
    return BoundingBox([low, high])


def _inventory_insert_box(entity, block_boxes, depth=0):
    """Bound each local definition once. Never open xrefs or explode a block tree."""
    from math import ulp
    from ezdxf import bbox
    from ezdxf.math import BoundingBox, Vec3

    block = entity.block()
    if (depth >= 32 or block is None or entity.attribs
            or block.block.is_xref or block.block.is_xref_overlay):
        return None
    key = block.block_record_handle
    if key not in block_boxes:
        # A cycle or an unsupported child makes the whole instance uncertain.
        block_boxes[key] = None
        local = BoundingBox()
        for child in block:
            if child.dxftype() == "INSERT":
                part = _inventory_insert_box(child, block_boxes, depth + 1)
            elif (child.dxftype() in {"LINE", "CIRCLE", "ARC", "LWPOLYLINE"}
                  and not child.dxf.thickness and not getattr(child, "has_width", False)):
                part = (_inventory_polyline_box(child) if child.dxftype() == "LWPOLYLINE"
                        else bbox.extents([child], fast=True))
            else:
                return None
            if part is None or not part.has_data:
                return None
            local.extend(part)
        block_boxes[key] = local
    local = block_boxes[key]
    if local is None or not local.has_data:
        return None
    box = BoundingBox(entity.matrix44().transform_vertices(local.cube_vertices()))
    # Offsets may cancel nearly all of a rotated coordinate. Measure roundoff
    # before cancellation at each level, so it propagates through nested blocks.
    dxf = entity.dxf
    scale = max(abs(dxf.xscale), abs(dxf.yscale), abs(dxf.zscale))
    magnitude = max(dxf.insert.magnitude, scale * max(local.extmin.magnitude, local.extmax.magnitude,
                                                    block.block.dxf.base_point.magnitude))
    if entity.mcount > 1:
        # Grid spacing rotates in OCS but is not scaled by the insert.
        # The four extreme copies cover even very large arrays.
        ocs = entity.ocs()
        original = (box.extmin, box.extmax)
        for x in (0, (dxf.column_count - 1) * dxf.column_spacing):
            for y in (0, (dxf.row_count - 1) * dxf.row_spacing):
                delta = ocs.to_wcs(Vec3(x, y).rotate_deg(dxf.rotation))
                magnitude = max(magnitude, delta.magnitude)
                box.extend(corner + delta for corner in original)
    box.grow(8 * ulp(magnitude))
    return box


def _inventory_extent(entity, block_boxes):
    """Conservative XY candidates only. Never use these to authorize an edit."""
    from math import isfinite, ulp
    from ezdxf import bbox
    from ezdxf.math import BoundingBox
    from ezdxf.lldxf.const import DXFError
    from ..inspection.legacy_audit import _analytic_entity_extents_2d

    kind = entity.dxftype()
    try:
        if kind in {"CIRCLE", "ARC", "LWPOLYLINE"}:
            if entity.dxf.thickness or (kind == "LWPOLYLINE" and entity.has_width):
                return None
            if kind != "LWPOLYLINE" and entity.dxf.extrusion.xyz == (0, 0, 1):
                analytic = _analytic_entity_extents_2d(entity)
                if analytic is not None and all(isfinite(v) for v in analytic):
                    x0, y0, x1, y1 = analytic
                    pad = 8 * ulp(max(1.0, entity.dxf.radius, *map(abs, analytic)))
                    return (x0 - pad, y0 - pad, x1 + pad, y1 + pad)
        if kind == "INSERT":
            box = _inventory_insert_box(entity, block_boxes)
        elif kind == "SPLINE":
            # Positive-weight rational and non-rational splines lie within
            # their control hull. A flattened approximation can miss extrema.
            if (entity.dxf.degree > 10 or len(entity.fit_points) > 1024
                    or any(not isfinite(w) or w <= 0 for w in entity.weights)):
                return None
            box = BoundingBox(entity.construction_tool().control_points)
        elif kind == "LWPOLYLINE":
            box = _inventory_polyline_box(entity)
        elif kind in {"ARC", "CIRCLE", "POINT", "ELLIPSE"}:
            box = bbox.extents([entity], fast=True)
        elif kind in {"TEXT", "MTEXT"} and entity.dxf.extrusion.xyz == (0, 0, 1):
            # Wide glyphs extend beyond the nominal advance. A wrapped line
            # or embedded formatting can also defeat the font-based estimate.
            dxf = entity.dxf
            if kind == "MTEXT" and (entity.has_columns or dxf.width or "\\" in entity.text
                                    or "\n" in entity.text or "\r" in entity.text):
                return None
            if kind == "TEXT" and (dxf.thickness or dxf.halign in (3, 5) or dxf.oblique):
                return None
            analytic = _analytic_entity_extents_2d(entity)
            if analytic is None:
                return None
            try:
                box = bbox.extents([entity], fast=True)
            except (OSError, RuntimeError, LookupError):
                return None
            if not box.has_data:
                return None
            box.extend([analytic[:2], analytic[2:]])
            # Account for side bearings and tails when using font advances.
            height = dxf.char_height if kind == "MTEXT" else dxf.height * max(1, abs(dxf.width))
            box.grow(abs(height) * .5)
        else:
            return None
        if box is not None and box.has_data:
            values = (box.extmin.x, box.extmin.y, box.extmax.x, box.extmax.y)
            if all(isfinite(v) for v in values):
                # Round outward at transformed boundaries, e.g. cos(90°) != 0.
                pad = 8 * ulp(max(1.0, *map(abs, values)))
                x0, y0, x1, y1 = values
                return (x0 - pad, y0 - pad, x1 + pad, y1 + pad)
    except (DXFError, ArithmeticError, ValueError, TypeError, AttributeError, IndexError):
        # Retain uncertain candidates for review rather than guessing a box.
        return None
    return None


def inventory_drawing(path: Path, *, _visit=None, _source_bytes: bytes | None = None) -> dict:
    """Audit once. A private visitor can consume rows without retaining a second whole drawing."""
    from ..inspection.drawing_structure import inspect_drawing_structure
    from ..inspection.legacy_audit import _analytic_entity_extents_2d

    path, digest, doc = _source(path, inventory=True, inventory_bytes=_source_bytes)
    entities = []
    block_boxes = {}
    counts = Counter()
    for e in doc.modelspace():
        kind = e.dxftype()
        counts[kind] += 1
        if kind == 'LINE' and e.dxf.hasattr('start') and e.dxf.hasattr('end'):
            geometry = {'start': list(e.dxf.start), 'end': list(e.dxf.end)}
        else:
            attrs = e.dxfattribs()
            geometry = {}
            for key in ('start', 'end', 'center', 'insert', 'defpoint', 'defpoint2', 'defpoint3', 'text_midpoint'):
                if key in attrs:
                    geometry[key] = list(attrs[key])
            for key in ('radius', 'start_angle', 'end_angle', 'angle', 'text'):
                if key in attrs:
                    geometry[key] = attrs[key]
        if kind == 'LWPOLYLINE':
            geometry['vertices'] = [list(v) for v in e.get_points()]
            geometry['closed'] = e.closed
        if kind == 'MTEXT':
            geometry['text'] = e.text
        if kind == 'MULTILEADER' and e.context.mtext is not None:
            geometry['text'] = e.context.mtext.default_content
            geometry['text_position'] = list(e.context.mtext.insert)
        row = {'handle': e.dxf.handle, 'id': stable_id(e), 'type': kind, 'layer': e.dxf.layer, 'geometry': geometry}
        if _visit is None:
            entities.append(row)
        else:
            if kind == 'LINE':
                extent = None if e.dxf.get('thickness') else _analytic_entity_extents_2d(e)
            else:
                extent = _inventory_extent(e, block_boxes)
            _visit(row, extent)
    return {'schema': 'cad-inventory/v1', 'path': str(path), 'sha256': digest,
            'units': next((k for k, v in UNITS.items() if v == doc.units), f'code:{doc.units}'),
            'drawing_structure': inspect_drawing_structure(doc),
            'entity_counts': dict(counts), 'entities': entities}


def _validate(plan: dict, digest: str, doc) -> float:
    if not isinstance(plan, dict) or set(plan) - {'schema', 'baseline_sha256', 'units', 'tolerance', 'operations', 'checks', 'note'}:
        raise RevisionError('unknown revision plan fields')
    if plan.get('schema') != 'cad-revision/v1':
        raise RevisionError('unsupported revision plan schema')
    if not isinstance(plan.get('baseline_sha256'), str) or plan['baseline_sha256'].lower() != digest:
        raise RevisionError('baseline hash mismatch; inspect the current CAD and rebase the plan')
    if not isinstance(plan.get('units'), str) or plan['units'] not in UNITS or UNITS[plan['units']] != doc.units:
        raise RevisionError('plan units do not match baseline $INSUNITS; no implicit conversion')
    tolerance = validate_tolerance(plan.get('tolerance'))
    operations = plan.get('operations')
    if not isinstance(operations, list) or not operations:
        raise RevisionError('operations must be a nonempty list')
    known = set()
    for index, op in enumerate(operations):
        if not isinstance(op, dict) or not isinstance(op.get('type'), str) or op['type'] not in CONSTRAINTS | ANNOTATIONS | EDITS | {'split_intersections'}:
            raise RevisionError('unsupported revision operation')
        identity = op.get('id')
        if not isinstance(identity, str) or not identity.strip() or identity in known:
            raise RevisionError('each operation requires a unique nonempty id')
        supersedes = op.get('supersedes', [])
        if not isinstance(supersedes, list) or any(not isinstance(s, str) or s not in known for s in supersedes):
            raise RevisionError('supersedes must refer to earlier operation ids')
        known.add(identity)
        if op['type'] == 'split_intersections':
            if index != len(operations) - 1:
                raise RevisionError('split_intersections must be last; use its mapping in a subsequent revision')
            if set(op) - (META | {'type', 'targets', 'include_annotation_intersections'}):
                raise RevisionError('unknown split_intersections fields')
            if not isinstance(op.get('include_annotation_intersections', False), bool):
                raise RevisionError('include_annotation_intersections must be boolean')
    checks = plan.get('checks', [])
    if not isinstance(checks, list) or any(not isinstance(c, dict) or not isinstance(c.get('type'), str) or c['type'] not in CONSTRAINTS | ANNOTATIONS | EDITS for c in checks):
        raise RevisionError('checks must be geometric/annotation postcondition operations')
    _json(plan)
    return tolerance


def _check(doc, op, tolerance):
    if op['type'] in EDITS:
        from .edits import check_edit
        return check_edit(doc, op, tolerance)
    if op['type'] in CONSTRAINTS:
        from .constraints import check_constraint
        return check_constraint(doc, op, tolerance)
    from .annotations import check_annotation
    return check_annotation(doc, op, tolerance)


def _active_checks(doc, entries, tolerance, *, only_edits=False):
    superseded = {s for entry in entries for s in entry['supersedes']}
    results = []
    for index, entry in enumerate(entries):
        if entry['id'] in superseded or entry['operation']['type'] == 'split_intersections':
            continue
        if only_edits and entry['operation']['type'] not in EDITS:
            continue
        verification = deepcopy(entry['verification'])
        later_handles = {h for later in entries[index + 1:]
                         for h in later['result'].get('touched_handles', [])}
        if (set(entry['result'].get('touched_handles', [])) |
                set(entry['result'].get('created_handles', []))) & later_handles:
            # Each step's fixed/original geometry was already checked after save.
            # When later authorized edits affect it, recheck the active predicate.
            if entry['operation']['type'] in {'dimension_remeasure', 'dimension_drive'}:
                # A later native move/mode operation may change placement and
                # text movement, while endpoints, labels and tolerances remain
                # protected by the remeasurement requirement.
                later_types = {later['operation']['type'] for later in entries[index + 1:]
                               if set(entry['result'].get('touched_handles', [])) & set(later['result'].get('touched_handles', []))}
                if 'dimension_move' in later_types:
                    verification.get('expected', {}).pop('line_point', None)
                    verification.pop('cache', None)
                if 'dimension_text_mode' in later_types:
                    verification.get('expected', {}).pop('text_mode', None)
                    verification.get('expected', {}).get('overrides', {}).pop('dimtmove', None)
                    verification.pop('cache', None)
            elif entry['operation']['type'] not in EDITS:
                verification.pop('expected_geometry', None)
                verification.pop('expected', None)
        result = _check(doc, verification, tolerance)
        results.append({'id': entry['id'], 'result': result})
        if result['status'] != 'passed':
            raise RevisionError(f'active requirement no longer holds: {entry["id"]}')
    return results


def _reuse(output: Path, digest: str, plan_hash: str, ledger_hash=None):
    report_path = output / 'revision-report.json'
    if not output.is_dir() or not report_path.is_file() or report_path.is_symlink():
        raise RevisionError('output directory already exists and is not a matching verified revision')
    report = load_revision_plan(report_path)
    drawing = output / 'drawing.dxf'
    if (not isinstance(report, dict) or report.get('status') != 'passed' or report.get('dry_run')
            or report.get('baseline_sha256') != digest or report.get('plan_sha256') != plan_hash):
        raise RevisionError('existing output does not match this baseline and plan')
    # These fields were introduced together. Never infer a missing scope
    # from changed_handles, which can include intermediate entities.
    scope_fields = {'authorized_handles', 'planned_additions', 'new_sha256'}
    if scope_fields.intersection(report) and (
            not scope_fields.issubset(report) or not isinstance(report['authorized_handles'], list)
            or not isinstance(report['planned_additions'], list)):
        raise RevisionError('existing revision report has incomplete scope information')
    if (not drawing.is_file() or drawing.is_symlink() or sha256_file(drawing) != report.get('output_sha256')
            or report.get('new_sha256', report.get('output_sha256')) != report.get('output_sha256')):
        raise RevisionError('verified output changed: output hash mismatch; inspect before continuing')
    if report.get('ledger_sha256') != ledger_hash:
        raise RevisionError('existing output does not match this comment ledger')
    for name, expected in report.get('comment_artifacts', {}).items():
        artifact = (output / name).resolve()
        if not artifact.is_relative_to(output.resolve()) or not artifact.is_file() or sha256_file(artifact) != expected:
            raise RevisionError('comment evidence changed; refusing output reuse')
    # A moved revision directory must never redirect consumers via a stale report path.
    report['output_path'] = str(drawing)
    report['reused'] = True
    return report


def apply_revision(source: Path, plan: dict | Path, output_dir: Path, *, dry_run: bool = False, ledger=None, font_map=None) -> dict:
    """Publish a verified revision; never overwrite source or unrelated outputs."""
    from .legacy_scope import addition_plan, prepare_step

    if isinstance(plan, (Path, str)):
        plan = load_revision_plan(Path(plan))
    else:
        plan = deepcopy(plan)
    source, digest, doc = _source(source)
    from ..inspection.gear_review import can_deliver, gear_summary, review_gears

    original_gears = review_gears(doc, name=source.name)

    def gear_review(candidate_doc, report):
        # Preserve unrelated content. An edit can meet its local constraints
        # and still leave a gear incomplete. Never publish that as approved.
        check = review_gears(candidate_doc, name=source.name, expected_count=original_gears["detected"] or None)
        report["gear_contours"] = check
        if not can_deliver(check):
            report.update(status=check["status"], checks_passed=False, message_zh=gear_summary(check),
                          candidate_sha256=report.get("output_sha256"), new_sha256=digest,
                          output_path=None, output_sha256=None, blocked_before_export=True)
            return False
        return True

    if sha256_file(source) != digest:
        raise RevisionError('baseline changed while reading the drawing')
    tolerance = _validate(plan, digest, doc)
    from .ledger import carried_ledger
    previous_ledger = carried_ledger(source, digest, doc)
    if ledger is None and previous_ledger is not None:
        ledger = previous_ledger
    ledger_hash = None
    if ledger is not None:
        from .ledger import load_ledger, check_ledger, write_evidence, next_ledger
        ledger, ledger_hash = load_ledger(ledger, digest, doc)
        if previous_ledger is not None and ledger['comments'][:len(previous_ledger['comments'])] != previous_ledger['comments']:
            raise RevisionError('preserve previous comments; append new comments with explicit supersedes')
    plan_text = _json(plan)
    plan_hash = hashlib.sha256(plan_text.encode('utf-8')).hexdigest()
    output = Path(output_dir).expanduser().absolute()
    output = output.parent.resolve() / output.name
    if not dry_run and (output.is_symlink() or getattr(output, 'is_junction', lambda: False)()):
        raise RevisionError('output must not be a symbolic link or junction')
    if os.path.lexists(output) and not dry_run:
        reused = _reuse(output, digest, plan_hash, ledger_hash)
        gear_review(read_dxf_private(output / "drawing.dxf"), reused)
        if sha256_file(source) != digest:
            raise RevisionError('baseline changed while verifying the existing revision')
        return reused
    if not dry_run:
        output.parent.mkdir(parents=True, exist_ok=True)
    original = snapshot_modelspace(doc)
    entries = []
    allowed = set()
    authorized = set()
    additions = {}
    active = []
    # Only a newly allocated directory is ever cleaned. The user source/output
    # directories are not deleted or recursively rewritten on any failure.
    with tempfile.TemporaryDirectory(prefix='.cad-revision-', dir=output.parent if not dry_run else None) as temp:
        stage = Path(temp)
        publish = stage / 'publish'
        publish.mkdir()
        candidate, candidate_sha = source, digest
        for number, requested in enumerate(plan['operations']):
            op = deepcopy({k: v for k, v in requested.items() if k not in META})
            before_path = candidate
            before_doc = deepcopy(doc)
            scope = prepare_step(before_doc, op, tolerance)
            authorized.update(scope.handles & original.keys())
            if op['type'] == 'split_intersections':
                active = _active_checks(doc, entries, tolerance)
                from .segments import split_intersections, verify_split
                result = split_intersections(doc, op.get('targets'), tolerance,
                    include_annotation_intersections=op.get('include_annotation_intersections', False))
                verification = op
            elif op['type'] in CONSTRAINTS:
                from .constraints import apply_constraint
                result = apply_constraint(doc, op, tolerance)
                verification = result.get('verification_operation', result.get('verification', op))
            elif op['type'] in EDITS:
                from .edits import apply_edit
                result = apply_edit(doc, op, tolerance)
                verification = result['verification']
            else:
                from .annotations import apply_annotation
                result = apply_annotation(doc, op, tolerance)
                verification = result.get('verification_operation', result.get('verification', op))
            if result['status'] != 'passed':
                raise RevisionError(f'operation {requested["id"]} is not fully supported/verified: {_json(result)}')
            candidate = stage / f'step-{number}.dxf'
            save_revision_candidate(doc, candidate)
            candidate_sha = sha256_file(candidate)
            doc = read_dxf_private(candidate)
            audit = doc.audit()
            if audit.has_errors or audit.has_fixes:
                raise RevisionError(f'saved candidate requires DXF audit repair at {requested["id"]}')
            if op['type'] == 'split_intersections':
                check = verify_split(before_doc, doc, result, tolerance)
            else:
                check = _check(doc, verification, tolerance)
            if check['status'] != 'passed':
                raise RevisionError(f'post-save verification failed for {requested["id"]}: {_json(check)}')
            if op['type'] == 'split_intersections':
                from .edits import remap_after_split
                remap_after_split(doc, entries, result)
            created = scope.verify(before_doc, doc, before_path, candidate, result, tolerance)
            if sha256_file(candidate) != candidate_sha:
                raise RevisionError('candidate changed during revision verification')
            for handle in scope.deleted:
                additions.pop(handle, None)
            additions.update(created)
            # Keep historical change evidence (including intermediate handles)
            # separate from the authorization used for preservation.
            allowed.update(result.get('touched_handles', []))
            allowed.update(created)
            allowed.update(scope.deleted)
            entries.append({'id': requested['id'], 'comment': requested.get('comment'), 'operation': op,
                            'supersedes': requested.get('supersedes', []), 'result': result,
                            'verification': verification, 'saved_file_check': check})
        if entries[-1]['operation']['type'] != 'split_intersections':
            active = _active_checks(doc, entries, tolerance)
        else:
            edit_checks = _active_checks(doc, entries, tolerance, only_edits=True)
            active = [check for check in active if check['id'] not in {e['id'] for e in edit_checks}] + edit_checks
        from .edits import bind_replacement_check, replacement_verifications
        edit_verifications = replacement_verifications(entries)
        explicit = [_check(doc, bind_replacement_check(check, edit_verifications), tolerance)
                    for check in plan.get('checks', [])]
        if any(c['status'] != 'passed' for c in explicit):
            raise RevisionError('a final/preserved requirement failed')
        comment_checks = check_ledger(doc, ledger, before=read_dxf_private(source),
                                     edit_verifications=edit_verifications) if ledger is not None else None
        if comment_checks is not None and comment_checks['status'] == 'failed':
            failed = [c['id'] for c in comment_checks['comments'] if c['status'] == 'failed']
            raise RevisionError(f'active comment requirements failed: {failed}')
        unexpected = compare_untouched(original, snapshot_modelspace(doc), authorized | additions.keys(), tolerance)
        if unexpected:
            raise RevisionError(f'unchanged-content verification failed: {unexpected}')
        if sha256_file(source) != digest:
            raise RevisionError('baseline changed while revision was running')
        # Publish the already-reopened bytes, avoiding an extra unverified save.
        final = publish / 'drawing.dxf'
        final.write_bytes(candidate.read_bytes())
        if sha256_file(final) != candidate_sha:
            raise RevisionError('candidate changed after revision verification')
        report = {'schema': 'cad-revision-report/v1', 'status': 'passed', 'dry_run': dry_run, 'reused': False,
                  'source_path': str(source), 'baseline_sha256': digest, 'plan_sha256': plan_hash,
                  'output_path': str(output / 'drawing.dxf') if not dry_run else None,
                  'output_sha256': candidate_sha, 'new_sha256': digest if dry_run else candidate_sha,
                  'authorized_handles': sorted(authorized), 'planned_additions': addition_plan(additions.values()),
                  'units': plan['units'], 'tolerance': tolerance,
                  'operations': entries, 'active_requirements': active, 'final_checks': explicit,
                  'checks_passed': True, 'preservation': {'unexpected_handles': [], 'changed_handles': sorted(allowed)},
                  'entity_counts': dict(Counter(e.dxftype() for e in doc.modelspace())),
                  'native_interaction_tested': False}
        from ..drawing_effort import drawing_plan
        report["drawing_time_plan"] = drawing_plan(doc, changes=len(entries))
        if not gear_review(doc, report):
            return report
        if ledger is not None:
            report.update(ledger_sha256=ledger_hash, comment_checks=comment_checks)
            if not dry_run:
                comment_checks.update(before_path=str(source), after_path=str(output / 'drawing.dxf'),
                                      before_sha256=digest, after_sha256=report['output_sha256'], ledger_sha256=ledger_hash)
                write_evidence(read_dxf_private(source), doc, ledger, comment_checks, publish / 'comments', font_map=font_map)
                (publish / 'comment-ledger.json').write_text(_json(next_ledger(
                    ledger, report['output_sha256'], edit_verifications=edit_verifications)), encoding='utf-8')
                report['comment_artifacts'] = {p.relative_to(publish).as_posix(): sha256_file(p)
                    for p in publish.rglob('*') if p.is_file() and p != final}
        (publish / 'revision-plan.json').write_text(plan_text, encoding='utf-8')
        (publish / 'revision-report.json').write_text(_json(report), encoding='utf-8')
        if not dry_run:
            if sha256_file(source) != digest:
                raise RevisionError('baseline changed while evidence was being generated')
            if sha256_file(final) != candidate_sha:
                raise RevisionError('candidate changed while evidence was being generated')
            if os.path.lexists(output):
                raise RevisionError('output appeared during revision; refusing to overwrite')
            try:
                os.rename(publish, output)
            except OSError as exc:
                # Linux can report ENOTEMPTY when a peer commits between the
                # existence check and rename. Preserve unrelated I/O failures.
                if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY) and not os.path.lexists(output):
                    raise
                raise RevisionError('output appeared during revision; refusing to overwrite') from exc
        return report
