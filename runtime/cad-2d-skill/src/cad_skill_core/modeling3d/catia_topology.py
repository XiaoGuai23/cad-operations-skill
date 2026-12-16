"""Checks on the native model before any offline CATPart repair is considered."""

from __future__ import annotations

from collections import defaultdict
import math

import numpy as np


def require(condition) -> None:
    if not condition:
        raise ValueError("Unproven CATPart carrier or topology")


def xyz(point: dict) -> np.ndarray:
    v = np.array([point[k] for k in "xyz"], dtype=float)
    require(v.shape == (3,) and np.isfinite(v).all())
    return v


def axis(vec: dict) -> np.ndarray:
    direction = xyz(vec)
    require(abs(np.linalg.norm(direction) - 1.0) < 1e-9)
    return direction


def frame(surface: dict) -> np.ndarray:
    z, x = axis(surface["axis"]), axis(surface["ref_direction"])
    require(abs(x @ z) < 1e-9)
    return np.array([x, np.cross(z, x), z]).T


def sense(item: dict) -> int:
    return {"forward": 1, "reversed": -1}[item["sense"]]


# The report counts CAD documents' bodies. A V5 body can own several disjoint
# solid regions. Each region must have its own closed shell and STEP solid.
STEP_COUNTS = {
    "regions": "MANIFOLD_SOLID_BREP", "shells": "CLOSED_SHELL", "faces": "ADVANCED_FACE",
    "loops": "EDGE_LOOP", "coedges": "ORIENTED_EDGE", "edges": "EDGE_CURVE", "vertices": "VERTEX_POINT",
}


class NativeTopology:
    """A single pass over the native rings, without sewing, reordering or snapping."""

    def __init__(self, model: dict, counts: dict, *, allowed_unknown_surfaces: frozenset[str] = frozenset()):
        require(model["ir_version"] == "11" and model["fragment"] is False and model["scope"]["model"] is True)
        require(model["units"]["length"] == "millimeter" and model["units"]["angle"] == "radian")
        primary = model["source"]["identity"]["dialects"]["primary"]
        require(primary["dialect"] == "catia:standard-nested" and primary["admission"]["kind"] == "admitted")
        geo = model["geometry"]

        def table(name: str) -> dict:
            items = geo[name]
            result = {item["id"]: item for item in items}
            require(type(counts[name]) is int and len(result) == len(items) == counts[name] > 0)
            return result

        bodies, regions, shells = table("bodies"), table("regions"), table("shells")
        require(all(b["kind"] == "solid" for b in bodies.values()))
        require({r["body"] for r in regions.values()} == bodies.keys())
        require(len(regions) == len(shells))
        require(not any(s.get("members") for s in shells.values()))
        for region in regions.values():
            only, = region["shells"]
            require(shells[only]["region"] == region["id"])
        self.faces, self.loops, self.uses = table("faces"), table("loops"), table("coedges")
        require({f["shell"] for f in self.faces.values()} == shells.keys())
        self.edges = table("edges")
        points, vertices = table("points"), table("vertices")
        self.vertices = {k: xyz(points[v["point"]]["position"]) for k, v in vertices.items()}
        self.curves, self.surfaces = table("curves"), table("surfaces")
        require(all(item["geometry"]["kind"] == "solved"
                    for arena in (self.curves, self.surfaces) for item in arena.values()))
        unresolved = {key for key, item in self.surfaces.items() if item["geometry"]["value"]["kind"] == "unknown"}
        require(unresolved == allowed_unknown_surfaces)
        self.sides = defaultdict(list)
        self._winding, self._anchors = {}, {}
        self.shell_inferences = 0
        self._check_rings()

    def surface(self, face: dict) -> dict:
        return self.surfaces[face["surface"]]["geometry"]["value"]

    def curve(self, edge: dict) -> dict:
        return self.curves[edge["carrier"]["curve"]]["geometry"]["value"]

    def endpoints(self, edge: dict) -> np.ndarray:
        return np.array([self.vertices[edge["ends"][key]] for key in ("start", "end")])

    def ring(self, loop_id: str):
        boundary = self.loops[loop_id]["boundary"]
        require(boundary["kind"] == "ring" and boundary["coedges"])
        for key in boundary["coedges"]:
            use = self.uses[key]
            yield use, self.edges[use["edge"]]

    def _check_rings(self) -> None:
        loops, uses = set(), set()
        for face in self.faces.values():
            self.surface(face)
            sense(face)
            decl = face["loops"]
            if decl["kind"] == "classified":
                ids = [decl["outer"], *decl["inner"]]
            else:
                require(decl["kind"] == "unspecified")
                ids = decl["loops"]
            require(ids)
            for key in ids:
                require(key not in loops and self.loops[key]["face"] == face["id"])
                loops.add(key)
                chain = []
                for use, edge in self.ring(key):
                    require(use["id"] not in uses and use["owner_loop"] == key)
                    uses.add(use["id"])
                    self.curve(edge)
                    p, q = (edge["ends"][k] for k in ("start", "end"))
                    require(p in self.vertices and q in self.vertices)
                    chain.append((p, q) if sense(use) == 1 else (q, p))
                    self.sides[edge["id"]].append((face, use))
                require(all(a[1] == b[0] for a, b in zip(chain, chain[1:] + chain[:1])))
        require(loops == self.loops.keys() and uses == self.uses.keys() and self.sides.keys() == self.edges.keys())
        for (first, a), (second, b) in self.sides.values():
            require(first["shell"] == second["shell"] and sense(a) == -sense(b))
            require(a["radial_next"] == b["id"] and b["radial_next"] == a["id"])

    def winding(self, loop: str) -> int:
        """Prove the sense of directed rings relative to the oriented shell.

        The reader can reverse every ring of a shell together. A seam's two
        ends alone cannot distinguish the two semicircles. Use only closed
        straight polygons and complete planar circles as independent anchors.
        """
        if loop not in self._winding:
            # Inner and outer boundaries of the same face can belong to
            # independently oriented features. Follow paired uses only.
            pending, connected = [loop], set()
            while pending:
                key = pending.pop()
                if key not in connected:
                    connected.add(key)
                    pending.extend(self.uses[use["radial_next"]]["owner_loop"] for use, _ in self.ring(key))
            shell = self.faces[self.loops[loop]["face"]]["shell"]
            anchors = self._planar_anchors(shell)
            local = {anchors[key] for key in connected if key in anchors}
            sign, = local or set(anchors.values())
            if not local:
                self.shell_inferences += 1
            self._winding.update(dict.fromkeys(connected, sign))
        return self._winding[loop]

    def _planar_anchors(self, shell):
        if shell not in self._anchors:
            signs = {}
            for face in self.faces.values():
                plane = self.surface(face)
                if face["shell"] != shell or plane["kind"] != "plane" or "outer" not in face["loops"]:
                    continue
                outer = face["loops"]["outer"]
                boundary = list(self.ring(outer))
                kinds = {self.curve(edge)["kind"] for _, edge in boundary}
                normal = axis(plane["normal"]) * sense(face)
                if kinds == {"line"}:
                    pts = np.array([self.endpoints(edge)[0 if sense(use) == 1 else 1] for use, edge in boundary])
                    pts -= xyz(plane["origin"])
                    require(np.max(abs(pts @ normal)) < 1e-4)
                    area = np.cross(pts, np.roll(pts, -1, axis=0)).sum(axis=0) @ normal
                    require(abs(area) > 1e-10)
                    direction = int(np.sign(area))
                elif kinds == {"circle"}:
                    direction = _circle_winding(self, boundary, normal)
                else:
                    continue
                if direction:
                    signs[outer] = direction
            self._anchors[shell] = signs
        return self._anchors[shell]


def _circle_winding(topo: NativeTopology, boundary: list, normal: np.ndarray) -> int:
    circles, sweep = set(), 0.0
    for use, edge in boundary:
        circle = topo.curve(edge)
        center, radius = xyz(circle["center"]), circle["radius"]
        circles.add((*center, radius))
        basis = frame(circle)
        start, end = edge["carrier"]["param_range"]
        theta = np.array([start, end])[:, None]
        expected = center + radius * (np.cos(theta) * basis[:, 0] + np.sin(theta) * basis[:, 1])
        if np.max(abs(expected - topo.endpoints(edge))) > 1e-5:
            return 0
        sweep += (end - start) * (basis[:, 2] @ normal) * sense(use)
    if len(circles) == 1 and abs(abs(sweep) - math.tau) < 1e-6:
        return int(np.sign(sweep))
    return 0
