import json
import unittest
from types import SimpleNamespace

import ezdxf

from cad_skill_core.reference_review import review_reference


class ReferenceReviewTests(unittest.TestCase):
    def setUp(self):
        self.original = ezdxf.new()
        self.output = ezdxf.new()
        self.spec = SimpleNamespace(
            requirements=SimpleNamespace(views=["front"]),
            geometry=SimpleNamespace(view_entity_indices={"front": [0]}),
        )
        self.ref = dict(source="source.pdf", sha256="a"*64, location="page 1",
                        visual_review="reviewed", views=["front"], section_labels=["C-C"],
                        minimum_dimensions=1, unresolved=[])

    def review(self):
        return review_reference(json.dumps(self.ref), {self.ref["source"]: ("a"*64, None)},
                                self.spec, self.output, read_dxf=lambda _: self.original)

    def test_gearbox_omissions(self):
        self.ref.update(source="gearbox.dxf", minimum_dimensions=0, section_labels=[])
        space = self.original.modelspace()
        space.add_text("C-C")
        for i in range(9):
            space.add_linear_dim(base=(0, 3), p1=(0, 0), p2=(i+1, 0)).render()
        self.output.modelspace().add_text("A-A")
        self.assertEqual(self.review(), ["Native DIMENSION count 0 below reference minimum 9",
                                         "Missing section label: C-C"])

    def test_reviewed(self):
        space = self.output.modelspace()
        space.add_mtext("C — C")
        space.add_linear_dim(base=(0, 3), p1=(0, 0), p2=(5, 0)).render()
        self.assertEqual(self.review(), [])

    def test_wrong_label(self):
        self.output.modelspace().add_text("AC-CA")
        self.assertIn("Missing section label: C-C", self.review())

    def test_no_mapping(self):
        self.spec.geometry.view_entity_indices.clear()
        self.assertIn("Missing view or entity mapping: front", self.review())

    def test_stale_source(self):
        self.ref["sha256"] = "b"*64
        self.assertIn("SHA-256", self.review()[0])

    def test_pending_slides(self):
        self.ref.update(source="slides.pptx", visual_review="pending")
        self.assertIn("incomplete", self.review()[0])

    def test_invalid_manifest(self):
        self.ref["minimum_dimensions"] = -1
        self.assertIn("Invalid", self.review()[0])
