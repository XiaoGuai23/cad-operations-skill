"""Resolve periodic surface orientation and pole singularities in a cadmpeg STEP.

Each group of loops sharing edges has two possible windings. Signed areas on
classified planar faces select one. On a regular torus split into two sectors, the
directions of its parallels and its face normal then determine which way the
shared meridians run. A sphere is invariant under rotations about its centre.
All original vertices, edge supports, pcurves and face memberships are retained.
"""

from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import numpy as np


def _require(condition) -> None:
    if not condition:
        raise ValueError("Ambiguous STEP boundary orientation")


def _sign(value: float) -> int:
    _require(math.isfinite(value) and abs(value) > 1e-10)
    return 1 if value > 0 else -1


class _Shell:
    """Accept only the numbered, one-record-per-line subset emitted by the pinned reader."""

    def __init__(self, raw: bytes, count: int):
        self.rows = raw.decode("ascii").splitlines(keepends=True)
        self.kind, self.refs, self.rhs = {}, {}, {}
        self.ids = defaultdict(set)
        self.lines = {}
        data = next(i for i, line in enumerate(self.rows) if line.strip() == "DATA;")
        previous = 0
        for i in range(data + 1, len(self.rows)):
            line = self.rows[i].rstrip("\r\n")
            if line == "ENDSEC;":
                self.end = i
                break
            # An independently verified unused auxiliary support can have
            # been omitted upstream. Never renumber or reuse its identifier.
            number = int(line.partition(" = ")[0].removeprefix("#"))
            prefix = f"#{number} = "
            _require(line.startswith(prefix) and line.endswith(";") and previous < number <= 100_000)
            previous = number
            rhs = line[len(prefix):-1]
            self.rhs[number] = rhs
            self.lines[number] = i
            self.kind[number] = rhs.partition("(")[0]
            self.ids[self.kind[number]].add(number)
            self.refs[number] = tuple(int(n) for n in re.findall(r"#(\d+)", rhs))
        else:
            raise ValueError("Missing STEP data terminator")
        _require(all(n in self.rhs for refs in self.refs.values() for n in refs))

        solid, = self.ids["MANIFOLD_SOLID_BREP"]
        shell, = self.ids["CLOSED_SHELL"]
        faces = self.refs[shell]
        _require(self.refs[solid] == (shell,) and count == len(faces)
                 and set(faces) == self.ids["ADVANCED_FACE"] and len(set(faces)) == count)
        self.uses = defaultdict(list)
        self.chains, self.owner = {}, {}
        self.neighbours = defaultdict(set)
        edge_bounds = defaultdict(list)
        self.outer = {}
        self.surface = {}
        self.bounds = set()
        loops, oriented = set(), set()
        for face in faces:
            *bounds, surface = self.refs[face]
            _require(bounds and sum(self.kind[b] == "FACE_OUTER_BOUND" for b in bounds) <= 1)
            self.surface[face] = surface
            for b in bounds:
                _require(b not in self.bounds and self.sense(b) == 1
                         and self.kind[b] in {"FACE_OUTER_BOUND", "FACE_BOUND"})
                self.bounds.add(b)
                loop, = self.refs[b]
                _require(loop not in loops and self.kind[loop] == "EDGE_LOOP" and len(self.refs[loop]) >= 2)
                loops.add(loop)
                chain = []
                for oe in self.refs[loop]:
                    _require(oe not in oriented and self.kind[oe] == "ORIENTED_EDGE")
                    oriented.add(oe)
                    edge, = self.refs[oe]
                    _require(self.kind[edge] == "EDGE_CURVE" and self.sense(edge) == 1)
                    v, w, _ = self.refs[edge]
                    direction = self.sense(oe)
                    if direction < 0:
                        v, w = w, v
                    _require(v != w and (not chain or v == chain[-1][1]))
                    self.uses[edge].append((face, direction))
                    edge_bounds[edge].append(b)
                    chain.append((v, w, edge, direction))
                _require(chain[0][0] == chain[-1][1])
                self.chains[b], self.owner[b] = chain, face
                if self.kind[b] == "FACE_OUTER_BOUND":
                    self.outer[face] = chain
        _require(self.bounds == self.ids["FACE_BOUND"] | self.ids["FACE_OUTER_BOUND"]
                 and loops == self.ids["EDGE_LOOP"] and oriented == self.ids["ORIENTED_EDGE"]
                 and self.uses.keys() == self.ids["EDGE_CURVE"])
        graph = defaultdict(set)
        for a, b in edge_bounds.values():
            self.neighbours[a].add(b)
            self.neighbours[b].add(a)
        for (a, first), (b, second) in self.uses.values():
            _require(a != b and first == -second)
            graph[a].add(b)
            graph[b].add(a)
        visited, pending = set(), {faces[0]}
        while pending:
            face = pending.pop()
            visited.add(face)
            pending.update(graph[face] - visited)
        _require(visited == set(faces))

    def sense(self, key):
        return {".T.)": 1, ".F.)": -1}[self.rhs[key][-4:]]

    def vector(self, key, kind):
        _require(self.kind[key] == kind)
        xyz = np.array(self.rhs[key].split(",(")[1][:-2].split(","), dtype=float)
        _require(xyz.shape == (3,) and np.isfinite(xyz).all())
        return xyz

    def position(self, key):
        point, axis, _ = self.refs[self.refs[key][0]]
        z = self.vector(axis, "DIRECTION")
        _require(abs(np.linalg.norm(z) - 1) < 1e-8)
        return self.vector(point, "CARTESIAN_POINT"), z

    def vertex(self, key):
        _require(self.kind[key] == "VERTEX_POINT")
        pt, = self.refs[key]
        return self.vector(pt, "CARTESIAN_POINT")

    def curve(self, edge):
        key = self.refs[edge][-1]
        return self.refs[key][0] if self.kind[key] == "SURFACE_CURVE" else key

    def anchors(self):
        """Use signed planar area including the circular segments between chord and arc."""
        anchors = {}
        for bound, chain in self.chains.items():
            face = self.owner[bound]
            surface = self.surface[face]
            if self.kind[surface] != "PLANE" or face not in self.outer:
                continue
            origin, normal = self.position(surface)
            normal *= self.sense(face)
            area = 0.0
            for start, end, edge, direction in chain:
                a, b = self.vertex(start), self.vertex(end)
                area += normal @ np.cross(a - origin, b - origin)
                support = self.curve(edge)
                if self.kind[support] == "CIRCLE":
                    c, z = self.position(support)
                    radius = float(self.rhs[support][:-1].split(",")[-1])
                    _require(radius > 0 and abs(z @ normal) > 1 - 1e-9)
                    angle = math.atan2(direction * z @ np.cross(a - c, b - c), (a - c) @ (b - c)) % math.tau
                    _require(angle > 0)
                    area += direction * (normal @ z) * radius**2 * (angle - math.sin(angle))
                elif self.kind[support] != "LINE":
                    break  # No orientation inference from a spline's end points.
            else:
                anchors[bound] = _sign(area) * (1 if self.kind[bound] == "FACE_OUTER_BOUND" else -1)
        _require(len(anchors) >= 2)
        return anchors

    def _transverse_hole(self, component):
        """Two cylindrical half-faces trimmed by opposite ends of a transverse bore."""
        _require(len(component) == 4 and all(
            self.kind[self.surface[self.owner[b]]] == "CYLINDRICAL_SURFACE" for b in component))
        sides = [b for b in component if self.kind[b] == "FACE_OUTER_BOUND"]
        _require(len(sides) == 2)
        votes = set()
        for b in sides:
            face = self.owner[b]
            origin, axis = self.position(self.surface[face])
            chain = self.chains[b]
            _require(len(chain) == 4)
            # In the unwrapped (angle, height) chart, two rulings run
            # vertically. Each clamped spline follows a single half turn.
            arcs = []
            for i, (a, end, edge, direction) in enumerate(chain):
                curve = self.curve(edge)
                if self.kind[curve] == "LINE":
                    continue
                _require(self.kind[curve] == "B_SPLINE_CURVE_WITH_KNOTS")
                p, q, following, _ = chain[(i + 1) % 4]
                _require(self.kind[self.curve(following)] == "LINE")
                dz = self.vertex(q) - self.vertex(p)
                _require(np.linalg.norm(np.cross(dz, axis)) < 1e-6)
                poles = np.array([self.vector(k, "CARTESIAN_POINT") for k in self.refs[curve]])[::direction]
                _require(np.linalg.norm(poles[0] - self.vertex(a)) < 1e-5
                         and np.linalg.norm(poles[-1] - self.vertex(end)) < 1e-5)
                radial = poles - origin
                _require(np.linalg.norm(np.cross(radial[0] + radial[-1], axis)) < 1e-5)
                # All interior control points lie strictly on one side of
                # the diameter. By convexity the spline cannot leave it.
                turns = np.cross(radial[0], radial[1:-1]) @ axis
                turn, = {_sign(value) for value in turns}
                votes.add(turn * _sign(axis @ dz) * self.sense(face))
                arcs.append(turn)
            _require(sorted(arcs) == [-1, 1])
        return votes

    def windings(self, anchors):
        """Disconnected loops on one face can belong to differently oriented features."""
        remaining = set(self.bounds)
        winding, groups = {}, 0
        while remaining:
            component, pending = set(), {next(iter(remaining))}
            while pending:
                bound = pending.pop()
                component.add(bound)
                pending.update(self.neighbours[bound] - component)
            # Require at least one unambiguous anchor in *each* component.
            # All constraints on the same component must independently agree.
            signs = {anchors[b] for b in component if b in anchors}
            sign, = signs or self._transverse_hole(component)
            winding.update(dict.fromkeys(component, sign))
            remaining -= component
            groups += 1
        return winding, groups

    def meridians(self, winding):
        """Closed rectangular UV trims on ring tori only, allowing split parallels."""
        decisions = defaultdict(list)
        for face, sid in self.surface.items():
            if self.kind[sid] != "TOROIDAL_SURFACE" or face not in self.outer or len(self.refs[face]) != 2:
                continue
            center, axis = self.position(sid)
            major, minor = map(float, self.rhs[sid][:-1].split(",")[-2:])
            _require(major > minor > 0)
            arcs = []
            for start, end, edge, direction in self.outer[face]:
                curve = self.curve(edge)
                if self.kind[curve] != "CIRCLE":
                    break
                c, n = self.position(curve)
                radius = float(self.rhs[curve][:-1].split(",")[-1])
                if abs(axis @ n) > 1 - 1e-9:
                    if (np.linalg.norm(np.cross(c - center, axis)) > 1e-6
                            or abs(math.hypot(radius - major, (c - center) @ axis) - minor) > 1e-6):
                        break
                    arcs.append(("u", direction * _sign(axis @ n), edge))
                else:
                    # A meridian seam must be shared by the two sectors
                    # of the *same* torus, never a torus/cylinder fillet.
                    adjacent = next(f for f, _ in self.uses[edge] if f != face)
                    other = self.surface[adjacent]
                    if self.kind[other] != "TOROIDAL_SURFACE":
                        break
                    other_c, other_z = self.position(other)
                    other_r, other_m = map(float, self.rhs[other][:-1].split(",")[-2:])
                    if (np.linalg.norm(other_c - center) > 1e-9 or abs(other_z @ axis) < 1 - 1e-9
                            or abs(major - other_r) > 1e-9 or abs(minor - other_m) > 1e-9):
                        break
                    radial = (c - center) / major
                    if (abs(radius - minor) > 1e-6 or abs(np.linalg.norm(c - center) - major) > 1e-6
                            or abs((c - center) @ axis) > 1e-6):
                        break
                    for v in (start, end):
                        delta = self.vertex(v) - c
                        _require(abs(np.linalg.norm(delta) - minor) < 1e-6 and abs(delta @ n) < 1e-6)
                    # For increasing v the circle normal is radial x axis.
                    orientation = n @ np.cross(radial, axis)
                    _require(abs(abs(orientation) - 1) < 1e-6)
                    arcs.append(("v", direction * _sign(orientation), edge))
            else:
                seams = [i for i, (kind, _, _) in enumerate(arcs) if kind == "v"]
                if len(seams) != 2:
                    continue
                _require(len({f for i in seams for f, _ in self.uses[arcs[i][2]]}) == 2)
                votes = set()
                for i in seams:
                    _, dv, edge = arcs[i]
                    before, du, _ = arcs[i - 1]
                    after, du2, _ = arcs[(i + 1) % len(arcs)]
                    # du then dv must turn counterclockwise on a forward
                    # surface. Both neighbouring parallels must agree.
                    _require(before == after == "u" and du == -du2)
                    vote = du * dv * self.sense(face) * winding[self.refs[face][0]]
                    votes.add(vote)
                    decisions[edge].append(vote)
                _require(len(votes) == 1)
        flipped = set()
        for edge, pair in decisions.items():
            _require(len(pair) == 2 and pair[0] == pair[1])
            if pair[0] < 0:
                flipped.add(edge)
        return flipped

    def sphere_frames(self, source: Path, winding: dict):
        """Move an artificial parameter pole out of a three-arc spherical corner.

        A 3D master curve is authoritative. Keep even the original parameter
        surface for its UV references. The new support reuses the *same*
        centre reference and radius token, with a right-handed local frame.
        """
        if not self.ids["SPHERICAL_SURFACE"]:
            return []
        invalid = None
        frames, extra = [], []
        for face, sid in self.surface.items():
            if (self.kind[sid] != "SPHERICAL_SURFACE" or len(self.refs[face]) != 2
                    or len(self.outer.get(face, ())) != 3):
                continue
            center, pole = self.position(sid)
            token = self.rhs[sid][:-1].split(",")[-1]
            radius = float(token)
            _require(math.isfinite(radius) and radius > 0)
            if winding[self.refs[face][0]] > 0:
                if invalid is None:
                    invalid = _invalid_spheres(source)
                if (*center, radius) not in invalid:
                    continue
            chain = self.outer[face]
            points = np.array([self.vertex(v) - center for v, _, _, _ in chain])
            # Only a near-pole trim needs a new chart. An exact pole is left
            # alone. These are selection conditions, never welding tolerances.
            distances = np.linalg.norm(np.cross(points, pole), axis=1)
            if not 0 < distances.min() < 1e-5 * radius:
                continue
            mean = points.mean(axis=0)
            if (np.max(np.abs(np.linalg.norm(points, axis=1) - radius)) > 1e-5
                    or np.min(points @ mean) <= 0):
                continue
            for a, b, edge, direction in chain:
                support = self.refs[edge][-1]
                curve = self.curve(edge)
                if (self.kind[curve] != "CIRCLE" or self.kind[support] != "SURFACE_CURVE"
                        or not self.rhs[support].endswith(",.CURVE_3D.)")):
                    break
                c, n = self.position(curve)
                r = float(self.rhs[curve][:-1].split(",")[-1])
                # All three short great-circle arcs must stay in the open
                # hemisphere facing the mean, opposite the new seam.
                if (np.linalg.norm(c - center) > 1e-5 or abs(radius - r) > 1e-5
                        or direction * np.cross(self.vertex(a) - c, self.vertex(b) - c) @ n <= 0):
                    break
            else:
                x = -mean / np.linalg.norm(mean)
                z = np.cross(mean, pole)
                z /= np.linalg.norm(z)
                _require(abs(z @ x) < 1e-10)
                k = max(self.rhs) + len(extra) + 1
                for i, vector in enumerate((z, x)):
                    ratios = ",".join(repr(float(v)).upper() for v in vector)
                    extra.append(f"#{k+i} = DIRECTION('',({ratios}));\n")
                location = self.refs[self.refs[sid][0]][0]
                extra.append(f"#{k+2} = AXIS2_PLACEMENT_3D('',#{location},#{k},#{k+1});\n")
                extra.append(f"#{k+3} = SPHERICAL_SURFACE('',#{k+2},{token});\n")
                row = self.lines[face]
                _require(self.rows[row].count(f"),#{sid},") == 1)
                self.rows[row] = self.rows[row].replace(f"),#{sid},", f"),#{k+3},")
                frames.append(face)
        self.rows[self.end:self.end] = extra
        return frames

    def candidate(self, source: Path):
        anchors = self.anchors()
        winding, groups = self.windings(anchors)
        arcs = self.meridians(winding)
        bounds = {b for b, direction in winding.items() if direction < 0}
        frames = self.sphere_frames(source, winding)
        _require(bounds or arcs or frames)
        for key in bounds | arcs:
            i = self.lines[key]
            _require(self.rows[i].count(",.T.);") == 1)
            self.rows[i] = self.rows[i].replace(",.T.);", ",.F.);")
        return "".join(self.rows).encode("ascii"), {
            "method": "closed_shell_periodic_orientation", "planar_anchor_count": len(anchors),
            "bound_components": groups, "paired_edge_count": len(self.uses), "reversed_bound_count": len(bounds),
            "reversed_meridian_edges": sorted(arcs), "reparameterized_spherical_faces": frames,
            "geometry_equivalence_verified": False,
        }


def _invalid_spheres(source: Path) -> set:
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.GeomAbs import GeomAbs_Sphere
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS
    from .step_brep import read_step

    shape = read_step(source)
    check = BRepCheck_Analyzer(shape)
    faces = TopExp_Explorer(shape, TopAbs_FACE)
    invalid = set()
    while faces.More():
        face = TopoDS.Face_s(faces.Current())
        if not check.IsValid(face):
            surface = BRepAdaptor_Surface(face)
            if surface.GetType() == GeomAbs_Sphere:
                sphere = surface.Sphere()
                invalid.add((*sphere.Location().Coord(), sphere.Radius()))
        faces.Next()
    return invalid


def _verify_counts(step: Path, shell: _Shell) -> None:
    from OCP.BRep import BRep_Tool
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_SOLID, TopAbs_VERTEX
    from OCP.TopExp import TopExp, TopExp_Explorer
    from OCP.TopTools import TopTools_IndexedMapOfShape
    from OCP.TopoDS import TopoDS
    from .step_brep import read_step

    solid = TopExp_Explorer(read_step(step), TopAbs_SOLID).Current()
    vertices, edges = TopTools_IndexedMapOfShape(), TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(solid, TopAbs_VERTEX, vertices)
    TopExp.MapShapes_s(solid, TopAbs_EDGE, edges)
    # OCC represents a spherical or conical pole with a zero-length seam.
    count = sum(not BRep_Tool.Degenerated_s(TopoDS.Edge_s(edges.FindKey(i)))
                for i in range(1, edges.Extent() + 1))
    _require(count == len(shell.uses) and vertices.Extent() == len(shell.ids["VERTEX_POINT"]))


def try_repair_periodic_step(source_step: Path, output_step: Path, report: dict) -> dict | None:
    """Run after the ordinary check fails. Never publish a failed or unproven candidate."""
    from .catia_input import _solid_evidence, _validate_step

    if output_step.exists() or output_step.is_symlink():
        raise FileExistsError(output_step)
    try:
        _require(report["reported_body_count"] == 1 and source_step.stat().st_size <= 16 * 1024**2)
        original = _validate_step(source_step)
        raw = source_step.read_bytes()
        _require(sha256(raw).hexdigest() == original and b"CAD model exported by cadmpeg" in raw[:256])
        with np.errstate(all="raise"):
            shell = _Shell(raw, report["reported_face_count"])
            candidate, repair = shell.candidate(source_step)
        with TemporaryDirectory(prefix=".orientation-", dir=output_step.parent) as tmp:
            stage = Path(tmp) / "candidate.step"
            with stage.open("xb") as stream:
                stream.write(candidate)
            geometry = _solid_evidence(stage, report)
            _verify_counts(stage, shell)
            _require(_validate_step(stage) == sha256(candidate).hexdigest()
                     and _validate_step(source_step) == original)
    except (ArithmeticError, IndexError, KeyError, StopIteration, TypeError, ValueError):
        return None
    with output_step.open("xb") as stream:
        stream.write(candidate)
    return {"geometry": geometry, "repair": {**repair, "original_step_sha256": original}}
