from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

import ezdxf
from PIL import Image, ImageDraw
from reportlab.pdfgen.canvas import Canvas

from cad_skill_core.mechanical_trace import reconstruct


def scan():
    image = Image.new("L", (400, 300), 255)
    draw = ImageDraw.Draw(image)
    for r in (40, 70):
        draw.ellipse((200-r, 100-r, 200+r, 100+r), outline=0, width=3)
    draw.line((30, 220, 380, 220), fill=0, width=3)
    draw.line((280, 190, 280, 270), fill=0, width=3)
    return image


class MechanicalTraceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pdf = self.root / "input.pdf"
        self.pptx = self.root / "input.pptx"
        self.out = self.root / "out"

    def read(self, source, page=1):
        result = reconstruct(source, page, self.out)
        self.assertEqual(result["status"], "needs_visual_review")
        self.assertFalse(set(result["entities"]) & {"IMAGE", "PDFUNDERLAY", "OLE2FRAME"})
        return ezdxf.readfile(self.out / "draft.dxf").modelspace()

    def test_pdf_nested_bearing_and_hatch(self):
        c = Canvas(str(self.pdf), pagesize=(720, 720))
        c.showPage()
        c.beginForm("bearing")
        for r in (10, 20, 30):
            c.circle(40, 40, r)
        c.rect(0, 0, 80, 80)
        c.setDash(4, 2)
        c.line(0, 40, 80, 40)
        c.endForm()
        c.translate(144, 72)
        c.scale(2, 2)
        c.doForm("bearing")
        for i in range(10):
            c.line(i*3, 90, i*3+10, 100)
        c.save()
        space = self.read(self.pdf, 2)
        self.assertEqual(len(space.query("CIRCLE")), 3)
        self.assertEqual(len(space.query("LINE")), 15)
        self.assertEqual(len(space.query('LINE[layer=="DASHED_SOURCE"]')), 1)
        circle = space.query("CIRCLE")[0].dxf
        self.assertAlmostEqual(circle.center.x, 224*25.4/72, places=3)
        self.assertAlmostEqual(circle.center.y, 152*25.4/72, places=3)
        self.assertAlmostEqual(circle.radius, 20*25.4/72, places=3)

    def test_pdf_spline_and_round_corner(self):
        c = Canvas(str(self.pdf))
        c.arc(0, 0, 100, 100, 0, 90)
        c.bezier(100, 0, 132, 25, 167, -30, 200, 0)
        c.save()
        space = self.read(self.pdf)
        self.assertEqual(len(space.query("SPLINE")), 1)
        self.assertAlmostEqual(space.query("ARC")[0].dxf.radius, 50*25.4/72, places=2)

    def test_pdf_scan(self):
        c = Canvas(str(self.pdf))
        image = self.root / "scan.png"
        scan().save(image)
        c.drawImage(str(image), 10, 20, 400, 300)
        c.save()
        space = self.read(self.pdf)
        self.assertEqual(len(space.query("CIRCLE")), 2)
        self.assertGreaterEqual(len(space.query("LINE")), 4)
        self.assertTrue(all(e.dxf.layer == "SCAN_ESTIMATE" for e in space))
        for e in space.query("CIRCLE"):
            self.assertAlmostEqual(e.dxf.center.y, 220*25.4/72, delta=.4)

    def test_pdf_inline(self):
        c = Canvas(str(self.pdf))
        c.drawInlineImage(scan(), 0, 0, 400, 300)
        c.save()
        self.assertEqual(len(self.read(self.pdf).query("CIRCLE")), 2)

    def test_empty_page_and_no_overwrite(self):
        c = Canvas(str(self.pdf))
        c.drawString(10, 10, "not a diagram")
        c.save()
        self.assertEqual(reconstruct(self.pdf, 1, self.out)["status"], "no_geometry")
        self.assertFalse((self.out / "draft.dxf").exists())
        with self.assertRaises(FileExistsError):
            reconstruct(self.pdf, 1, self.out)

    def make_slides(self, contents):
        ns = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
        with ZipFile(self.pptx, "w") as z:
            z.writestr("ppt/presentation.xml", f'''<presentation {ns}>
                <sldIdLst><sldId r:id="r7"/></sldIdLst><sldSz cx="7200000" cy="3600000"/>
                </presentation>''')
            z.writestr("ppt/_rels/presentation.xml.rels",
                       '<Relationships><Relationship Id="r7" Target="slides/slide7.xml"/></Relationships>')
            z.writestr("ppt/slides/slide7.xml", f'<sld {ns}><cSld><spTree>{contents}</spTree></cSld></sld>')
            z.writestr("ppt/slides/_rels/slide7.xml.rels",
                       '<Relationships><Relationship Id="img" Target="../media/scan.png"/></Relationships>')
            buf = BytesIO()
            scan().save(buf, format="PNG")
            z.writestr("ppt/media/scan.png", buf.getvalue())

    def test_pptx_group_rotation_and_scale(self):
        self.make_slides('''<grpSp><grpSpPr><xfrm rot="5400000">
            <off x="360000" y="360000"/><ext cx="720000" cy="720000"/>
            <chOff x="0" y="0"/><chExt cx="100" cy="100"/></xfrm></grpSpPr>
            <sp><spPr><xfrm><off x="0" y="0"/><ext cx="50" cy="50"/></xfrm>
            <prstGeom prst="ellipse"/></spPr></sp>
            <cxnSp><spPr><xfrm><off x="0" y="0"/><ext cx="100" cy="0"/></xfrm>
            <prstGeom prst="line"/></spPr></cxnSp></grpSp>''')
        space = self.read(self.pptx)
        circle = space.query("CIRCLE")[0].dxf
        self.assertAlmostEqual(circle.radius, 5)
        self.assertAlmostEqual(circle.center.x, 25)
        self.assertAlmostEqual(circle.center.y, 85)
        self.assertAlmostEqual(space.query("LINE")[0].dxf.end.y, 70)

    def test_pptx_freeform(self):
        self.make_slides('''<sp><spPr><xfrm><off x="0" y="0"/><ext cx="360000" cy="360000"/></xfrm>
            <custGeom><pathLst><path w="100" h="100"><moveTo><pt x="0" y="0"/></moveTo>
            <lnTo><pt x="50" y="0"/></lnTo><arcTo wR="50" hR="50" stAng="-5400000" swAng="5400000"/>
            <lnTo><pt x="100" y="100"/></lnTo><close/></path></pathLst></custGeom></spPr></sp>''')
        space = self.read(self.pptx)
        self.assertAlmostEqual(space.query("ARC")[0].dxf.radius, 5)
        self.assertEqual(len(space.query("LINE")), 3)

    def test_pptx_crop(self):
        self.make_slides('''<pic><blipFill><blip r:embed="img"/><srcRect l="25000" r="25000"/></blipFill>
            <spPr><xfrm><off x="0" y="0"/><ext cx="720000" cy="1080000"/></xfrm></spPr></pic>''')
        space = self.read(self.pptx)
        self.assertEqual(len(space.query("CIRCLE")), 2)
        for circle in space.query("CIRCLE"):
            self.assertAlmostEqual(circle.dxf.center.x, 10, delta=.15)
            self.assertAlmostEqual(circle.dxf.center.y, 90, delta=.15)
