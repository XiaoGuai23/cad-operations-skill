"""The local review PDF must be traceable to the exact compared drawings."""
import json
from pathlib import Path

import ezdxf
from fastapi.testclient import TestClient
from pypdf import PdfReader
import pytest

from cad_skill_core.cli import main
from cad_skill_core.mcp import create_mcp_http_app, registry
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
from cad_skill_core.revision.common import RevisionError, sha256_file
from cad_skill_core.revision.local_review import review_files


@pytest.fixture
def pair(tmp_path):
    a, b = tmp_path / "前.dxf", tmp_path / "后.dxf"
    d = ezdxf.new("R2010", units=4)
    d.layers.add("GEOM", color=3)
    for i, center in enumerate(((12, 14), (70, 10), (25, 60), (80, 55), (50, 35), (33, 30))):
        d.modelspace().add_circle(center, i + 1, dxfattribs={"layer": "GEOM"})
    d.saveas(a)
    list(d.modelspace())[1].translate(3, 0, 0)
    d.saveas(b)
    return a, b


def test_numbered_cli_review_reopens_as_a_vector_pdf(pair, tmp_path, capsys):
    target = tmp_path / "review"
    baseline = [sha256_file(p) for p in pair]
    assert main(["review", *map(str, pair), "--pdf", "--out", str(target), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    report = json.loads((target / "review-report.json").read_bytes())
    assert payload["review_pdf"] == report["review_pdf"]
    info = report["review_pdf"]
    assert info["manual_visual_review_required"]
    assert info["pages"][0]["before"] == info["pages"][0]["after"] == ["D01"]
    assert info["records"][0]["kind"] == "位置"
    assert "(70, 10)" in info["records"][0]["before"]
    assert "(73, 10)" in info["records"][0]["after"]
    assert report["registration_evidence"]["residual_count"] == 1
    assert report["artifacts"]["comparison.pdf"] == sha256_file(target / "comparison.pdf")
    pdf = PdfReader(str(target / info["file"]))
    assert len(pdf.pages) == info["page_count"] == 1
    assert not pdf.pages[0].images
    assert "D01" in pdf.pages[0].extract_text()
    assert [sha256_file(p) for p in pair] == baseline
    with pytest.raises(RevisionError, match="new directory"):
        review_files(*pair, target, pdf=True)


@pytest.mark.parametrize("case", ["same", "paper", "layer"])
def test_model_only_unchanged_still_produces_a_truthful_summary(pair, tmp_path, case):
    a, b = pair
    doc = ezdxf.readfile(a)
    if case == "paper":
        doc.layout().add_line((0, 0), (20, 20))
    if case == "layer":
        doc.layers.get("GEOM").dxf.color = 5
    doc.saveas(b)
    target = tmp_path / "out"
    report = review_files(a, b, target, pdf=True)
    info = report["review_pdf"]
    assert info["page_count"] == 1
    assert len(PdfReader(str(target / info["file"])).pages) == 1
    assert report["strict_summary"]["total_changed"] == 0
    assert bool(info["records"]) == (case != "same")
    if case == "layer":
        assert "color_aci=3" in info["records"][0]["before"]
        assert "color_aci=5" in info["records"][0]["after"]
    if case == "paper":
        assert "Layout1" in info["records"][0]["after"]


def test_review_links_separated_regions_and_keeps_original_motion(pair, tmp_path):
    a, b = pair
    doc = ezdxf.readfile(b)
    for e in doc.modelspace():
        e.translate(147, 253, 0)
    doc.saveas(b)
    report = review_files(a, b, tmp_path / "out", pdf=True, padding=55)
    assert report["strict_summary"]["modified"] == 6
    assert report["registration_evidence"]["residual_count"] == 1
    pages = report["review_pdf"]["pages"]
    assert len(pages) == 4
    assert pages[0]["after_pages"] == [3]
    assert pages[2]["before_pages"] == [1]
    assert pages[2]["items"] == pages[0]["items"]


@pytest.mark.parametrize("shift", [False, True])
def test_renumbered_review_labels_candidate_handles_without_replacing_the_strict_diff(pair, tmp_path, shift):
    a, b = pair
    doc = ezdxf.readfile(b if shift else a)
    pairs = {}
    for e in reversed(list(doc.modelspace())):
        old = e.dxf.handle
        if shift:
            e.translate(147, 253, 0)
        new = doc.entitydb.next_handle()
        assert doc.entitydb.reset_handle(e, new)
        pairs[old] = new
    doc.saveas(b)
    dest = tmp_path / "review"
    report = review_files(a, b, dest, pdf=True, padding=55)
    assert report["strict_summary"]["added"] == report["strict_summary"]["deleted"] == 6
    assert report["strict_summary"]["modified"] == 0
    info = report["review_pdf"]
    assert {c["before_handle"]: c["after_handle"] for c in info["candidate_pairs"]} == pairs
    assert not report["geometry_comparison"]["registration"]["applied"]
    assert len(info["records"]) == (12 if shift else 0)
    text = " ".join(p.extract_text() for p in PdfReader(str(dest / "comparison.pdf")).pages)
    assert all(f"#{h}" in text for h in (*pairs, *pairs.values()))
    if shift:
        assert {r["candidate_handle"] for r in info["records"]} == {*pairs, *pairs.values()}
        assert report["registration_evidence"]["residual_count"] == 1
        pages = PdfReader(str(dest / "comparison.pdf")).pages
        assert info["pages"][0]["after_pages"] and info["pages"][-1]["before_pages"]
        for row in info["records"]:
            peer = info["pages"][row["candidate_page"] - 1]
            assert row["candidate_item"] in peer["before"] + peer["after"]
        for page, data in zip(pages, info["pages"]):
            # Internal destinations only, no external file or web actions.
            links = [obj.get_object() for obj in page["/Annots"]]
            assert len(links) == len(data["items"])
            assert all(obj["/Subtype"] == "/Link" and "/A" not in obj for obj in links)
            linked = [obj["/Dest"][0].get_object().indirect_reference.idnum for obj in links]
            want = [pages[i - 1].indirect_reference.idnum
                    for i in data.get("before_pages", []) + data.get("after_pages", [])]
            assert set(linked) == set(want)
    else:
        assert report["registration_evidence"]["status"] == "pending_confirmation"


def test_review_pdf_opt_in_is_shared_by_mcp_and_http(pair, tmp_path):
    a, b = pair
    params = {"dxf_path": str(a), "after_dxf_path": str(b)}
    plain = registry.call_mcp_tool(MCPWorkspaceSandbox(tmp_path), "cad_preview_and_diff", params)
    assert not plain["isError"]
    assert "review_pdf" not in plain["structuredContent"]
    assert not any(row["name"].endswith(".pdf") for row in plain["structuredContent"]["artifacts"])
    with TestClient(create_mcp_http_app(tmp_path)) as client:
        crops = [[5, 5, 35, 35], [60, 0, 85, 21]]
        result = client.post("/api/v1/tasks/diff", json=dict(params, pdf=True, regions=crops))
        assert result.status_code == 200, result.text[:500]
        payload = result.json()
        assert payload["review_pdf"]["page_count"] == 2
        assert payload["review_pdf"]["pages"][0]["items"] == []
        assert payload["review_pdf"]["pages"][1]["after"] == ["D01"]
        pdf, = [a for a in payload["artifacts"] if a["name"] == "comparison.pdf"]
        assert pdf["sha256"] == sha256_file(Path(pdf["path"]))


def test_invalid_second_region_cannot_be_ignored(pair, tmp_path):
    target = tmp_path / "unpublished"
    with pytest.raises(RevisionError, match="positive area"):
        review_files(*pair, target, bounds=[[0, 0, 10, 10], [0, 0, -5, 2]], pdf=True)
    assert not target.exists()


def test_failed_pdf_never_publishes_a_partial_review(pair, tmp_path, monkeypatch):
    from cad_skill_core.revision import diff_review_pdf

    dest = tmp_path / "failed"
    original = [sha256_file(p) for p in pair]

    def fail(*args, **kwargs):
        raise RevisionError("render stopped")

    monkeypatch.setattr(diff_review_pdf, "write_diff_review", fail)
    with pytest.raises(RevisionError, match="render stopped"):
        review_files(*pair, dest, pdf=True)
    assert not dest.exists()
    assert original == [sha256_file(p) for p in pair]
