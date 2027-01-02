"""Regression: reviewed metadata and a DXF roundtrip cannot prove drawing detail."""
import hashlib
import json
from types import SimpleNamespace

import ezdxf
import pytest
from reportlab.pdfgen.canvas import Canvas

from cad_skill_core.redraw_evidence import check_reconstruction


def evaluate(folder, sizes, drawn, mapping=None, *, detail=None, dxf_source=False, paper=None):
    pdf = folder / "source.pdf"
    canvas = Canvas(str(pdf), pagesize=(800, 800))
    for count in sizes:
        for y in range(count):
            canvas.line(10, y + 1, 500, y + 1)
        canvas.showPage()
    canvas.save()
    doc = ezdxf.new()
    space = doc.modelspace()
    doc.layers.add("hidden").off()
    ids = {}
    for i, count in enumerate(drawn):
        name = f"view{i}"
        ids[name] = list(range(len(space), len(space) + count))
        for y in range(count):
            space.add_line((i, y), (500, y))
    if detail is not None:
        start = len(space)
        detail(doc, space)
        ids["detail"] = list(range(start, len(space)))
    for y in range(300):
        space.add_line((0, 400+y), (500, 400+y), dxfattribs={"layer": "hidden"})
        space.add_line((0, 0), (500, 0))
        space.add_text(str(y))
    source = paper or pdf
    if dxf_source:
        source = folder / "source.dxf"
        original = ezdxf.new()
        original.modelspace().add_circle((900, 0), 0.5)
        original.saveas(source)
    ref = dict(source=source.name, sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
               location="model" if dxf_source else f"1-{len(sizes)}", visual_review="reviewed", views=list(ids),
               minimum_dimensions=0, section_labels=[], unresolved=[])
    if mapping is not None:
        ref["page_views"] = mapping
    (folder / "reconstruction.json").write_text(json.dumps(ref))
    spec = SimpleNamespace(geometry=SimpleNamespace(parameters={"reference_redraw": True},
                           view_entity_indices=ids), requirements=SimpleNamespace(views=list(ids)))
    return check_reconstruction(folder, spec, doc).errors


def test_schematic_cannot_pass_with_hidden_or_duplicate_padding(tmp_path):
    assert any("第 1 页" in e for e in evaluate(tmp_path, [300], [5]))


def test_missing_page_is_not_masked_by_dense_first_page(tmp_path):
    assert any("第 2 页" in e for e in evaluate(tmp_path, [300, 300], [300, 2],
                                               {"1": ["view0"], "2": ["view1"]}))


def test_independent_page_drawings(tmp_path):
    assert not evaluate(tmp_path, [300, 300], [300, 300], {"1": ["view0"], "2": ["view1"]})


def test_missing_mapping(tmp_path):
    assert evaluate(tmp_path, [300, 300], [300, 300])


def test_simple_drawing(tmp_path):
    assert not evaluate(tmp_path, [4], [4])


@pytest.mark.parametrize("kind", ["text", "mtext", "dimension", "hidden_block", "border"])
def test_dense_view_cannot_cover_an_empty_detail(tmp_path, kind):
    def add_detail(doc, space):
        if kind == "text":
            space.add_text("detail")
        elif kind == "mtext":
            space.add_mtext("detail")
        elif kind == "dimension":
            space.add_linear_dim(base=(900, 5), p1=(900, 0), p2=(910, 0)).render()
        elif kind == "hidden_block":
            block = doc.blocks.new("detail")
            block.add_line((0, 0), (3, 0), dxfattribs={"layer": "hidden"})
            space.add_blockref(block.name, (900, 0))
        else:
            doc.layers.add("FRAME")
            space.add_line((900, 0), (920, 0), dxfattribs={"layer": "FRAME"})

    errors = evaluate(tmp_path, [300], [300], detail=add_detail)
    assert any("detail" in e and "可见" in e for e in errors)


def test_dxf_source_still_requires_a_drawn_view(tmp_path):
    errors = evaluate(tmp_path, [4], [4], detail=lambda _, space: space.add_text("detail"), dxf_source=True)
    assert any("detail" in e and "可见" in e for e in errors)


def test_single_small_visible_hole_is_a_valid_detail(tmp_path):
    def add_detail(doc, space):
        space.add_text("detail")
        space.add_circle((900, 0), 0.5)

    assert not evaluate(tmp_path, [300, 5], [300, 5], {"1": ["view0"], "2": ["view1", "detail"]},
                        detail=add_detail)


def test_page_density_still_counts_a_repeated_edge_only_once(tmp_path):
    def repeat(doc, space):
        for y in range(25):
            space.add_line((500, y), (0, y))

    errors = evaluate(tmp_path, [300], [25], detail=repeat)
    assert any("仅有 25 条" in e for e in errors)


@pytest.mark.parametrize("kind", ["pptx_ellipse", "pptx_polyline", "pdf_spline"])
def test_curve_only_pages_cannot_be_replaced_by_a_single_line(tmp_path, kind):
    if kind == "pdf_spline":
        source = tmp_path / "curves.pdf"
        canvas = Canvas(str(source), pagesize=(600, 800))
        for n in range(120):
            x, y = 10 + n % 10 * 56, 10 + n // 10 * 52
            canvas.bezier(x, y, x + 12, y + 36, x + 32, y - 8, x + 44, y + 16)
        canvas.showPage()
        canvas.save()
    else:
        from tests.unit.test_pptx_trace_recovery import deck

        shape = '<a:prstGeom prst="ellipse"/>'
        if kind == "pptx_polyline":
            # The slide reader approximates a half-ellipse as 90 short chords.
            shape = """<a:custGeom><a:pathLst><a:path w="540000" h="216000">
                <a:moveTo><a:pt x="540000" y="0"/></a:moveTo>
                <a:arcTo wR="270000" hR="216000" stAng="0" swAng="10800000"/>
            </a:path></a:pathLst></a:custGeom>"""
        source = deck(tmp_path, "".join(
            f"""<p:sp><p:spPr><a:xfrm><a:off x="{n % 12 * 576000}" y="{n // 12 * 324000}"/>
                <a:ext cx="540000" cy="216000"/></a:xfrm>{shape}</p:spPr></p:sp>"""
            for n in range(120)
        ))
    errors = evaluate(tmp_path, [1], [1], paper=source)
    assert any("120 条" in e and "仅有 1 条" in e for e in errors), errors
    assert not evaluate(tmp_path, [1], [20], paper=source)


def test_paper_curves_ignore_small_outlines_metadata_and_reverse_duplicates():
    from cad_skill_core.source_detail import page_detail

    doc = ezdxf.new()
    space = doc.modelspace()
    doc.layers.add("off").off()
    for layer in ("FRAME", "标题栏", "明细表", "TABLE", "文字", "off"):
        space.add_ellipse((0, 0), (40, 0), 0.5, dxfattribs={"layer": layer})
    space.add_ellipse((0, 0), (4, 0), 0.5)
    space.add_open_spline([(0, 0), (1, 1), (2, -1), (3, 0)])
    space.add_lwpolyline([(0, 0), (4, 1), (7, 0)])
    assert page_detail(space) == 0
    for sign in (1, -1):
        space.add_ellipse((1, 1), (10 * sign, 0), 0.5)
        space.add_lwpolyline([(0, 0), (5, 6), (12, 0)][::sign])
        space.add_open_spline([(0, 0), (4, 3), (6, -4), (15, 0)][::sign])
    assert page_detail(space) == 3
