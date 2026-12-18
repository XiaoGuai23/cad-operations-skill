"""Redline closeout accepts only independently checked steps, even with a misleading edit log."""

import json
import os
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.revision import redline_pdf as redline
from cad_skill_core.revision.common import sha256_file


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("CAD_SKILL_LLM_API_KEY", raising=False)


def _sheet(root, *, kind="circle", steps=1):
    doc = ezdxf.new("R2018", units=4)
    doc.layers.add("FRAME")
    model = doc.modelspace()
    model.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "FRAME"})
    if kind == "block":
        doc.blocks.new("PIN").add_circle((0, 0), 4)
        holes = [model.add_blockref("PIN", (x, 150)) for x in (60, 160)]
    else:
        holes = [model.add_circle((x, 150), 4) for x in (60, 160)]
        if kind == "hatch":
            model.add_hatch().paths.add_edge_path().add_arc((60, 150), 4, 0, 360)
    src, pdf = root / "drawing.dxf", root / "review.pdf"
    doc.saveas(src)
    redline.create_redline_pdf_from_dxf(src, pdf, [
        {"bounds_cad": [50, 140, 70, 160], "text": "改为 Ø12"},
        {"bounds_cad": [150, 140, 170, 160], "text": "改为 Ø14"},
    ][:steps])
    return src, pdf, [e.dxf.handle for e in holes]


@pytest.mark.parametrize("fault,reason", [
    ("neighbor", "模型空间"), ("addition", "新增图元"), ("paper", "paperspace_entities_changed"),
    ("empty_scope", "模型空间"), ("missing_scope", "authorized_handles"), ("missing_plan", "planned_additions"),
    ("baseline", "baseline_sha256"), ("candidate", "new_sha256"),
])
def test_bad_step_cannot_grant_itself_authority_or_pollute_the_next_step(tmp_path, monkeypatch, fault, reason):
    src, pdf, (a, b) = _sheet(tmp_path, steps=2)
    original = src.read_bytes()
    execute = redline.execute_nl_region_revision

    def corrupt(*args, **kwargs):
        result = execute(*args, **kwargs)
        if kwargs["candidate_handles"] != [a]:
            return result
        target = Path(result["output_path"])
        doc = ezdxf.readfile(target)
        if fault == "neighbor":
            doc.entitydb[b].dxf.color = 1
            result["modified_handles"].append(b)
        elif fault == "addition":
            result["modified_handles"].append(doc.modelspace().add_line((0, 0), (10, 20)).dxf.handle)
        elif fault == "paper":
            doc.paperspace().add_line((0, 0), (10, 20))
        elif fault == "empty_scope":
            result["authorized_handles"] = []
        elif fault == "missing_scope":
            del result["authorized_handles"]
        elif fault == "missing_plan":
            del result["planned_additions"]
        elif fault == "baseline":
            result["baseline_sha256"] = "0" * 64
        doc.saveas(target)
        result["new_sha256"] = "0" * 64 if fault == "candidate" else sha256_file(target)
        return result

    monkeypatch.setattr(redline, "execute_nl_region_revision", corrupt)
    result = redline.run_redline_pdf_to_closeout(src, pdf, tmp_path / "out")
    failed, passed = result["execution_records"]
    assert failed["status"] == "pending_manual_review" and reason in failed["reason"]
    assert passed["executed"] and result["executed_count"] == 1
    assert result["artifact_neighbor_verification"]["verified_target_handles"] == [b]
    revised = ezdxf.readfile(result["revised_dxf"])
    assert revised.entitydb[a].dxf.radius == 4 and revised.entitydb[b].dxf.radius == 7
    assert revised.entitydb[b].dxf.color == 256
    assert not revised.paperspace().query("LINE") and not revised.modelspace().query("LINE")
    assert src.read_bytes() == original


def test_later_step_cannot_reuse_an_earlier_authorization(tmp_path, monkeypatch):
    src, pdf, (a, b) = _sheet(tmp_path, steps=2)
    execute = redline.execute_nl_region_revision

    def corrupt(*args, **kwargs):
        result = execute(*args, **kwargs)
        if kwargs["candidate_handles"] == [b]:
            target = Path(result["output_path"])
            doc = ezdxf.readfile(target)
            doc.entitydb[a].dxf.color = 1
            doc.saveas(target)
            result["new_sha256"] = sha256_file(target)
        return result

    monkeypatch.setattr(redline, "execute_nl_region_revision", corrupt)
    result = redline.run_redline_pdf_to_closeout(src, pdf, tmp_path / "out")
    assert [r["executed"] for r in result["execution_records"]] == [True, False]
    revised = ezdxf.readfile(result["revised_dxf"])
    assert revised.entitydb[a].dxf.radius == 6 and revised.entitydb[a].dxf.color == 256
    assert revised.entitydb[b].dxf.radius == 4


def test_explicit_empty_lists_are_valid_but_missing_or_invalid_plans_are_not(tmp_path):
    src, _, (a, b) = _sheet(tmp_path)
    doc = ezdxf.readfile(src)
    stamp = sha256_file(src)
    scope = dict(authorized_handles=[], planned_additions=[], baseline_sha256=stamp, new_sha256=stamp)
    _, permitted, added = redline._verify_redline_step(doc, src, src, scope, {a, b}, stamp)
    assert permitted == added == set()
    for invalid in (
        {"authorized_handles": a}, {"authorized_handles": [None]}, {"authorized_handles": ["FFFF"]},
        {"planned_additions": {}}, {"planned_additions": [{"dxftype": "CIRCLE", "layer": "0", "count": True}]},
    ):
        with pytest.raises(ValueError):
            redline._verify_redline_step(doc, src, src, scope | invalid, {a, b}, stamp)


@pytest.mark.parametrize("kind", ["block", "hatch"])
def test_legitimate_dependencies_and_exploded_radius_checks_do_not_need_edit_logs(tmp_path, monkeypatch, kind):
    src, pdf, (a, b) = _sheet(tmp_path, kind=kind)
    execute = redline.execute_nl_region_revision

    def omit_log(*args, **kwargs):
        result = execute(*args, **kwargs)
        return dict(result, modified_handles=[b], added_handles=[])

    monkeypatch.setattr(redline, "execute_nl_region_revision", omit_log)
    result = redline.run_redline_pdf_to_closeout(src, pdf, tmp_path / "out")
    assert result["checks_passed"], result["execution_records"]
    revised = ezdxf.readfile(result["revised_dxf"])
    verified = set(result["artifact_neighbor_verification"]["verified_target_handles"])
    if kind == "hatch":
        hatch, = revised.modelspace().query("HATCH")
        assert hatch.paths[0].edges[0].radius == 6 and verified == {a, hatch.dxf.handle}
    else:
        assert verified == {a} and revised.entitydb[b].dxftype() == "INSERT"
        circle, = revised.modelspace().query("CIRCLE")
        assert circle.dxf.radius == 6
        ledger = json.loads(Path(result["comment_ledger_path"]).read_text(encoding="utf-8"))
        assert {"type": "property", "target": {"handle": circle.dxf.handle}, "attribute": "radius", "value": 6} in (
            ledger["comments"][0]["checks"]
        )


@pytest.mark.parametrize("entry", ["drawing.dxf", "working_baseline.dxf", "comment_review/peer.txt"])
def test_existing_outputs_are_preserved_before_the_first_write(tmp_path, entry):
    src, pdf, _ = _sheet(tmp_path)
    out = tmp_path / "out"
    existing = out / entry
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"peer")
    with pytest.raises(ValueError, match="已存在"):
        redline.run_redline_pdf_to_closeout(src, pdf, out)
    assert existing.read_bytes() == b"peer"
    assert not (out / "initial-comment-ledger.json").exists()


def test_dangling_output_is_not_followed_or_replaced(tmp_path):
    src, pdf, _ = _sheet(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    target, missing = out / "drawing.dxf", tmp_path / "missing"
    try:
        target.symlink_to(missing)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        # A dangling directory junction also exercises lexists without symlink privilege.
        import _winapi

        missing.mkdir()
        _winapi.CreateJunction(str(missing), str(target))
        missing.rename(tmp_path / "moved")
    assert os.path.lexists(target) and not target.exists()
    with pytest.raises(ValueError, match="已存在"):
        redline.run_redline_pdf_to_closeout(src, pdf, out)
    assert os.path.lexists(target) and not missing.exists()
    assert not (out / "initial-comment-ledger.json").exists()


@pytest.mark.parametrize("race,reason", [
    ("peer", "已存在"), ("candidate", "new_sha256"), ("source", "baseline_sha256"),
])
def test_publish_rechecks_versions_and_never_replaces_a_peer(tmp_path, race, reason):
    src, pdf, _ = _sheet(tmp_path)
    out = tmp_path / "out"
    target = out / "drawing.dxf"

    def at_step(event):
        assert event["record"]["executed"]
        if race == "peer":
            target.write_bytes(b"peer")
        else:
            changed = src if race == "source" else Path(event["after_dxf"])
            changed.write_bytes(changed.read_bytes() + b"\n")

    with pytest.raises(ValueError, match=reason):
        redline.run_redline_pdf_to_closeout(src, pdf, out, step_callback=at_step)
    if race == "peer":
        assert target.read_bytes() == b"peer"
    else:
        assert not target.exists()


def test_cancellation_does_not_remove_a_concurrent_output(tmp_path):
    src, pdf, _ = _sheet(tmp_path)
    out = tmp_path / "out"
    peer = out / "drawing.dxf"
    token = redline.CancellationToken()

    def cancel(event):
        assert event["record"]["executed"]
        peer.write_bytes(b"peer")
        token.cancel()

    with pytest.raises(redline.RedlineCancelledError):
        redline.run_redline_pdf_to_closeout(src, pdf, out, step_callback=cancel, cancel_token=token)
    assert peer.read_bytes() == b"peer"
    assert not (out / "working_baseline.dxf").exists()
