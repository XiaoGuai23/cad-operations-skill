"""Publication and per-operation authority for the cad-revision/v1 entry point."""
from concurrent.futures import ThreadPoolExecutor
import errno
import json
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.revision import constraints, workflow
from cad_skill_core.revision.common import RevisionError, sha256_file


@pytest.fixture
def drawing(tmp_path):
    doc = ezdxf.new('R2013', units=4)
    line = doc.modelspace().add_line((0, 0), (10, 0)).dxf.handle
    neighbor = doc.modelspace().add_circle((50, 50), 5).dxf.handle
    path = tmp_path / 'input.dxf'
    doc.saveas(path)
    plan = {'schema': 'cad-revision/v1', 'units': 'mm', 'tolerance': 1e-7,
            'baseline_sha256': sha256_file(path), 'operations': [
                {'type': 'set_length', 'id': 'length', 'target': {'handle': line}, 'fixed': 'start', 'length': 20},
            ]}
    return path, plan, line, neighbor


@pytest.mark.parametrize('dry', [False, True])
@pytest.mark.parametrize('fault', ['neighbor', 'new', 'paper', 'candidate'])
def test_mutator_log_and_writer_cannot_grant_permissions(drawing, tmp_path, monkeypatch, dry, fault):
    source, plan, _, neighbor = drawing
    target = tmp_path / 'out'
    apply = constraints.apply_constraint
    save = workflow.save_revision_candidate
    read = workflow.read_dxf_private

    def rogue(doc, operation, tolerance):
        result = apply(doc, operation, tolerance)
        if fault == 'neighbor':
            doc.entitydb[neighbor].dxf.radius = 9
            result['touched_handles'].append(neighbor)
        elif fault == 'new':
            result['created_handles'].append(doc.modelspace().add_circle((90, 90), 3).dxf.handle)
        return result

    def writer(doc, path):
        if fault == 'paper':
            doc.paperspace().add_line((1, 2), (3, 4))
        save(doc, path)

    def race(path, **kwargs):
        doc = read(path, **kwargs)
        if fault == 'candidate' and path.name.startswith('step-'):
            path.write_bytes(path.read_bytes() + b'\n')
        return doc

    monkeypatch.setattr(constraints, 'apply_constraint', rogue)
    monkeypatch.setattr(workflow, 'save_revision_candidate', writer)
    monkeypatch.setattr(workflow, 'read_dxf_private', race)
    with pytest.raises(RevisionError, match='unexpected|candidate changed'):
        workflow.apply_revision(source, plan, target, dry_run=dry)
    assert not target.exists()
    assert sha256_file(source) == plan['baseline_sha256']


def test_existing_reports_reuse_only_the_local_verified_drawing(drawing, tmp_path):
    source, plan, line, _ = drawing
    out = tmp_path / 'out'
    preview = workflow.apply_revision(source, plan, out, dry_run=True)
    assert preview['new_sha256'] == plan['baseline_sha256']
    assert not out.exists()
    result = workflow.apply_revision(source, plan, out)
    assert sha256_file(Path(result['output_path'])) == result['new_sha256'] == result['output_sha256']
    reused = workflow.apply_revision(source, plan, out)
    for report in preview, result, reused:
        assert report['authorized_handles'] == [line]
        assert report['planned_additions'] == []
    assert reused['reused']
    for key in ('authorized_handles', 'planned_additions', 'new_sha256'):
        result.pop(key)
    result['output_path'] = str(source)
    (out / 'revision-report.json').write_text(json.dumps(result), encoding='utf-8')
    legacy = workflow.apply_revision(source, plan, out)
    assert legacy['reused'] and 'authorized_handles' not in legacy
    assert Path(legacy['output_path']) == out / 'drawing.dxf'


@pytest.mark.parametrize('missing', ['authorized_handles', 'planned_additions', 'new_sha256'])
def test_partial_scope_is_not_a_legacy_report(drawing, tmp_path, missing):
    source, plan, _, _ = drawing
    out = tmp_path / 'out'
    report = workflow.apply_revision(source, plan, out)
    report.pop(missing)
    (out / 'revision-report.json').write_text(json.dumps(report), encoding='utf-8')
    with pytest.raises(RevisionError, match='incomplete'):
        workflow.apply_revision(source, plan, out)


def test_reuse_rechecks_source_after_reading_existing_output(drawing, tmp_path, monkeypatch):
    source, plan, _, _ = drawing
    out = tmp_path / 'out'
    report = workflow.apply_revision(source, plan, out)

    def concurrent_edit(path):
        if path == out / 'drawing.dxf':
            source.write_bytes(source.read_bytes() + b'\n')
        return sha256_file(path)

    monkeypatch.setattr(workflow, 'sha256_file', concurrent_edit)
    with pytest.raises(RevisionError, match='baseline changed'):
        workflow.apply_revision(source, plan, out)
    assert sha256_file(out / 'drawing.dxf') == report['new_sha256']


@pytest.mark.parametrize('drive', [False, True])
def test_circular_link_authorizes_geometry_only_when_driven(tmp_path, drive):
    doc = ezdxf.new('R2013', units=4)
    model = doc.modelspace()
    circle = model.add_circle((0, 0), 5 if drive else 8)
    builder = model.add_diameter_dim(center=(0, 0), radius=5, angle=90)
    builder.render()
    dim = builder.dimension.dxf.handle
    source = tmp_path / 'in.dxf'
    doc.saveas(source)
    operation = {'id': 'sync', 'type': 'dimension_remeasure', 'mode': 'diameter',
                 'target': {'handle': dim}, 'geometry': [{'handle': circle.dxf.handle}]}
    if drive:
        operation.update(type='dimension_drive', value=16)
    plan = {'schema': 'cad-revision/v1', 'units': 'mm', 'tolerance': 1e-7,
            'baseline_sha256': sha256_file(source), 'operations': [operation]}
    result = workflow.apply_revision(source, plan, tmp_path / 'out')
    expected = sorted([circle.dxf.handle, dim]) if drive else [dim]
    assert result['authorized_handles'] == expected
    assert result['planned_additions'] == []
    saved = ezdxf.readfile(result['output_path'])
    assert saved.entitydb[dim].get_measurement() == pytest.approx(16)
    assert saved.entitydb[circle.dxf.handle].dxf.radius == pytest.approx(8)


def test_handleless_r12_length_then_split_preserves_linetype_and_uncut_line(tmp_path):
    doc = ezdxf.new('R12')
    doc.header['$HANDLING'] = 0
    doc.linetypes.add('PIPE', pattern=[3, 2, -1])
    model = doc.modelspace()
    model.add_line((0, 0), (4, 0), dxfattribs={'linetype': 'PIPE'})
    model.add_line((5, -5), (5, 5))
    model.add_line((15, 1), (20, 1))
    source = tmp_path / 'in.dxf'
    doc.saveas(source)
    left, crossing, neighbor = [e.dxf.handle for e in ezdxf.readfile(source).modelspace()]
    plan = {'schema': 'cad-revision/v1', 'units': 'unitless', 'tolerance': 1e-7,
            'baseline_sha256': sha256_file(source), 'operations': [
                {'type': 'set_length', 'id': 'extend', 'target': {'handle': left}, 'fixed': 'start', 'length': 10},
                {'type': 'split_intersections', 'id': 'split'},
            ]}
    result = workflow.apply_revision(source, plan, tmp_path / 'out')
    assert result['authorized_handles'] == sorted([left, crossing])
    assert result['planned_additions'] == [{'dxftype': 'LINE', 'layer': '0', 'count': 4}]
    saved = ezdxf.readfile(result['output_path'])
    assert saved.dxfversion == 'AC1009' and saved.entitydb[neighbor].dxf.end == (20, 1, 0)
    assert sum(e.dxf.linetype == 'PIPE' for e in saved.modelspace()) == 2
    assert [t.value for t in saved.linetypes.get('PIPE').pattern_tags.tags if t.code == 49] == [2, -1]


def test_replace_then_split_reports_only_final_pieces(tmp_path):
    doc = ezdxf.new('R2013', units=4)
    left = doc.modelspace().add_line((0, 0), (3, 0)).dxf.handle
    crossing = doc.modelspace().add_line((5, -5), (5, 5)).dxf.handle
    doc.modelspace().add_line((100, 0), (105, 0))
    source = tmp_path / 'in.dxf'
    doc.saveas(source)
    plan = {'schema': 'cad-revision/v1', 'units': 'mm', 'tolerance': 1e-7,
            'baseline_sha256': sha256_file(source), 'operations': [
                {'type': 'replace_outline', 'id': 'replace', 'targets': [{'handle': left}],
                 'replacements': [{'type': 'LINE', 'id': 'edge', 'source': {'handle': left},
                                   'start': [0, 0], 'end': [10, 0]}]},
                {'type': 'split_intersections', 'id': 'split'},
            ]}
    result = workflow.apply_revision(source, plan, tmp_path / 'out')
    assert result['authorized_handles'] == sorted([left, crossing])
    assert result['planned_additions'] == [{'dxftype': 'LINE', 'layer': '0', 'count': 4}]
    assert len(ezdxf.readfile(result['output_path']).modelspace()) == 5


def test_peer_output_is_never_replaced(drawing, tmp_path):
    source, plan, _, _ = drawing
    target = tmp_path / 'same'

    def attempt(length):
        operation = dict(plan['operations'][0], length=length)
        try:
            return workflow.apply_revision(source, dict(plan, operations=[operation]), target)
        except RevisionError as exc:
            assert 'output' in str(exc)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [item for item in pool.map(attempt, [30, 50]) if item]
    assert len(results) == 1
    assert sha256_file(target / 'drawing.dxf') == results[0]['new_sha256']


@pytest.mark.parametrize('code', [errno.ENOTEMPTY, errno.EEXIST])
def test_peer_commits_during_rename(drawing, tmp_path, monkeypatch, code):
    source, plan, _, _ = drawing
    target = tmp_path / 'concurrent'
    rename = workflow.os.rename

    def publish_peer(stage, dest, *args, **kwargs):
        if Path(dest) == target:
            target.mkdir()
            (target / 'drawing.dxf').write_bytes(b'peer')
            raise OSError(code, 'output exists')
        return rename(stage, dest, *args, **kwargs)

    monkeypatch.setattr(workflow.os, 'rename', publish_peer)
    with pytest.raises(RevisionError, match='output'):
        workflow.apply_revision(source, plan, target)
    assert (target / 'drawing.dxf').read_bytes() == b'peer'
    assert not (target / 'revision-report.json').exists()
