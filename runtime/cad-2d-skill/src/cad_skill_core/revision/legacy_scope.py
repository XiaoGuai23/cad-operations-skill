"""Resolve each cad-revision/v1 step against its input, before running the edit."""

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass

from .common import RevisionError, compare_untouched, resolve_entities, resolve_entity, snapshot_modelspace


def addition_plan(kinds):
    return [
        {'dxftype': kind, 'layer': layer, 'count': count}
        for (kind, layer), count in sorted(Counter(kinds).items())
    ]


@dataclass(frozen=True)
class StepScope:
    handles: frozenset[str]
    deleted: frozenset[str] = frozenset()
    additions: tuple[tuple[str, str], ...] = ()

    def verify(self, before, after, before_path, candidate, result, tolerance):
        from cad_skill_core.inspection.revision_scope import match_planned_additions, structural_changes

        created, errors = match_planned_additions(before, after, addition_plan(self.additions))
        if errors or created != set(result.get('created_handles', [])):
            raise RevisionError(f'unexpected revision additions: {errors}')
        left, right = snapshot_modelspace(before), snapshot_modelspace(after)
        if left.keys() - right.keys() != self.deleted or set(result.get('deleted_handles', [])) != self.deleted:
            raise RevisionError('unexpected revision deletions')
        if not set(result.get('touched_handles', [])) <= self.handles:
            raise RevisionError('unexpected touched handles outside the requested revision scope')
        unexpected = compare_untouched(left, right, self.handles | created, tolerance)
        if unexpected:
            raise RevisionError(f'unexpected entities changed: {unexpected}')
        changes = structural_changes(before, after, before_path, candidate, tolerance=tolerance,
                                     permitted_additions=created, permitted_changes=set(self.handles))
        if changes:
            raise RevisionError(f'unexpected drawing structure changes: {changes}')
        return {h: (after.entitydb[h].dxftype(), after.entitydb[h].dxf.layer) for h in created}


def prepare_step(doc, op, tolerance):
    kind = op['type']
    if kind == 'split_intersections':
        from .segments import PROTECTED, split_intersections

        selectors = op.get('targets')
        selected = (resolve_entities(doc, selectors) if selectors is not None else
                    [e for e in doc.modelspace() if e.dxftype() not in PROTECTED])
        eligible = {e.dxf.handle for e in selected}
        # A selected curve with no interior cut remains protected. Counts depend
        # on the exact current geometry, including earlier replacement outputs.
        probe = deepcopy(doc)
        split_intersections(probe, deepcopy(selectors), tolerance,
                            include_annotation_intersections=op.get('include_annotation_intersections', False))
        removed = frozenset(eligible.difference(e.dxf.handle for e in probe.modelspace()))
        added = tuple((e.dxftype(), e.dxf.layer) for e in probe.modelspace() if e.dxf.handle not in doc.entitydb)
        return StepScope(removed, removed, added)
    if kind == 'link_callout':
        text = resolve_entity(doc, op.get('text'))
        lines = resolve_entities(doc, op.get('lines'))
        handles = frozenset(e.dxf.handle for e in [text, *lines])
        return StepScope(handles, handles, (('MULTILEADER', text.dxf.layer),))
    if kind in {'align', 'contact', 'resize_fixed_edge', 'delete_entities', 'replace_outline'}:
        handles = frozenset(e.dxf.handle for e in resolve_entities(doc, op.get('targets')))
        if kind == 'delete_entities':
            return StepScope(handles, handles)
        if kind == 'replace_outline':
            from .edits import _geometry

            specs = op.get('replacements')
            if not isinstance(specs, list) or not specs:
                raise RevisionError('replacements must be a nonempty list')
            additions = []
            for spec in specs:
                primitive = _geometry(spec, tolerance)
                source = resolve_entity(doc, spec.get('source'))
                additions.append((primitive.dxftype(), source.dxf.layer))
            return StepScope(handles, handles, tuple(additions))
        return StepScope(handles)
    # The geometry of a remeasurement and the reference of an alignment are read-only.
    targets = [resolve_entity(doc, op.get('target'))]
    if kind == 'dimension_drive':
        targets.extend(resolve_entities(doc, op.get('geometry')))
    return StepScope(frozenset(e.dxf.handle for e in targets))
