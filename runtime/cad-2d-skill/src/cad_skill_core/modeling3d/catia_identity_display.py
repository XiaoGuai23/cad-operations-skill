"""Supplemental, exact CATPart display vs. STL check. Never supplies a placement."""

from __future__ import annotations

import struct

import numpy as np

from . import catia_cgr as cgr


def _display_packet(data):
    """Read the bounded graphic packet only. The CGR topology gate is separate."""
    if not (64 <= len(data) <= cgr._MAX_PART and cgr._PART_TAG in data and cgr._PRODUCT_TAG not in data):
        raise ValueError("Expected one CATPart")
    _, scene, _ = cgr._cgr_streams(data)
    tag, reader = cgr._mesh_body(scene)
    _, visible = cgr._container(data, "CATSeeBodyCont")
    ids = cgr._Reader(visible)
    count, = ids.unpack("<I")
    if not 0 < count <= 4096 or ids.unpack(f"<{count}I").count(tag) != 1:
        raise ValueError("Unbound display body")
    xyz, _ = cgr._positions(reader)
    faces, normals = cgr._facets(reader)
    lines, vertices = cgr._polylines(reader)
    triangles = np.vstack(faces)
    if (any(line.min() < 0 or line.max() >= len(xyz) for line in lines)
            or not np.isfinite(vertices).all() or any(n and not np.isfinite(n).all() for n in normals)):
        raise ValueError("Invalid display packet")
    return tag, xyz, triangles


class IdentityDisplay:
    """Hold at most one untransformed display body, only for this preflight."""

    def __init__(self, item):
        self.item = item
        self.mesh = None

    @classmethod
    def for_product(cls, report):
        # no_position_attribute is emitted only after the product reader
        # binds all three external links to one document and instance owner.
        rows = report["instances"]
        missing = [i for i in rows if i["link_status"] != "position_record"]
        if len(missing) != 1:
            return None
        item = missing[0]
        doc = item["reference_document_id"]
        if (item["link_status"] != "no_position_attribute" or item["position_offset"] is not None
                or not item.get("name_record_evidence") or not item.get("link_evidence") or not doc
                or sum(i["reference_document_id"] == doc for i in rows) != 1):
            return None
        return cls(item)

    def observe(self, part, data):
        if part["document_id"] != self.item["reference_document_id"]:
            return
        try:
            try:
                graph, arrays = cgr.parse_cgr(data)
                tag, xyz, triangles = graph["body_tag"], arrays["xyz"], arrays["triangles"]
                topology = "checked"
            except ValueError as exc:
                # Only the observed one-sided CGR edge case admits a separate
                # draw-packet check. Unknown reader failures yield no evidence.
                if exc.args != ("unbound or one-sided edge",):
                    return
                tag, xyz, triangles = _display_packet(data)
                topology = "unverified"
            if triangles.min() < 0 or triangles.max() >= len(xyz) or not np.isfinite(xyz).all():
                return
            self.mesh = xyz[triangles]
        except (ValueError, ArithmeticError, LookupError, TypeError, struct.error):
            return
        self.summary = dict(body_tag=tag, cgr_topology=topology, catpart_sha256=part["source_sha256"])

    def compare(self, row, local, segments, sources, assembly):
        if (self.mesh is None or row["evidence"] != "stl_identity_only" or row["conflict"]
                or row["instance_name"] != self.item["name"] or row["link_status"] != "no_position_attribute"
                or row["reference_document_id"] != self.item["reference_document_id"]
                or row["link_evidence"] != self.item["link_evidence"] or row["native_offset"] is not None
                or row["native_world_transform_4x4"] is not None or "local_trim_check" in row):
            return None
        # Triangle count is a conservative ambiguity veto, never an assignment.
        # Require the exact original vertex order and winding in all three inputs.
        n = len(self.mesh)
        ref, index = row["reference_name"], row["segment_index"]
        if (sum(len(t) == n for t in local.values()) != 1 or sum(len(t) == n for _, t in segments) != 1
                or not np.array_equal(self.mesh, local[ref]) or not np.array_equal(self.mesh, segments[index][1])):
            return None
        return dict(self.summary, scope="cached_display_only", status="exact_ordered_match",
                    reference_document_id=row["reference_document_id"], link_evidence=row["link_evidence"].copy(),
                    segment_index=index, triangles=n, local_stl_sha256=sources[ref]["sha256"],
                    assembly_stl_sha256=assembly["sha256"], native_position_verified=False,
                    analytic_geometry_verified=False, shared_tessellation_possible=True, review_required=True)
