"""Read-only interpretation of a strict modelspace diff, in original drawing coordinates."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any

from cad_skill_core.cad_drivers.roundtrip import _dimension_display, _duplicate_handle_issue
from cad_skill_core.inspection.revision_scope import document_changes
from cad_skill_core.revision.common import values_close


_DETAIL_LIMIT = 32
_GROUP_LIMIT = 12
_TEXT_LIMIT = 160
_MATCH_TYPES = {"LINE", "ARC", "CIRCLE", "LWPOLYLINE", "TEXT", "MTEXT", "DIMENSION"}


@dataclass
class DrawingView:
    path: Path
    doc: Any
    entities: dict[str, Any]
    snapshots: dict[str, list]
    block_cache: dict[str, list]

    def comparable_tags(self, h):
        entity = self.entities[h]
        # Drop only the root identity and modelspace ownership. Other links
        # (including reactor IDs and XDATA references) remain significant.
        return [
            (code, value) for code, value in self.snapshots[h]
            if not (code == 5 and value == entity.dxf.handle)
            and not (code == 330 and value in (entity.dxf.owner, "*MODEL_SPACE"))
        ]

    def signature(self, h, block_signature):
        """Preserve all coordinates, properties and referenced geometry."""
        entity = self.entities[h]
        payload = [self.comparable_tags(h), block_signature(self.doc, entity, self.block_cache)]
        if entity.dxftype() == "DIMENSION":
            payload.append(_dimension_display(entity, set()))
        encoded = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("ascii")
        return hashlib.sha256(encoded).digest()

    def groups(self, pending, block_signature):
        groups = defaultdict(list)
        for h in sorted(pending):
            if self.entities[h].dxftype() in _MATCH_TYPES:
                groups[self.signature(h, block_signature)].append(h)
        return groups

    def include_coincident(self, pending, keys, groups, block_signature):
        """An untouched duplicate also prevents a unique match between changed IDs."""
        if not keys or len(pending) == len(self.entities):
            return

        def hint(h):
            # Fast rejection only. A match always requires the full signature.
            return self.entities[h].dxftype(), next((str(v) for c, v in self.snapshots[h] if c == 10), None)

        hints = {hint(groups[key][0]) for key in keys}
        for h in self.entities:
            if h not in pending and hint(h) in hints:
                key = self.signature(h, block_signature)
                if key in keys:
                    groups[key].append(h)


def _reidentify(before, after, added, deleted, modified, block_signature):
    # Same-handle edits alone (e.g. translated regular arrays) are never reinterpreted.
    if not (added or deleted) or before.doc.units != after.doc.units:
        return {}, []
    left_pending, right_pending = deleted | modified, added | modified
    if not left_pending or not right_pending:
        return {}, []
    source = before.groups(left_pending, block_signature)
    target = after.groups(right_pending, block_signature)
    common = source.keys() & target.keys()
    before.include_coincident(left_pending, common, source, block_signature)
    after.include_coincident(right_pending, common, target, block_signature)
    pairs = {}
    ambiguous = []
    for key, left in source.items():
        right = target.get(key)
        if not right:
            continue
        if len(left) == len(right) == 1:
            pairs[left[0]] = right[0]
        else:
            ambiguous.append({
                "before_count": len(left), "after_count": len(right),
                "before_handles": left[:_GROUP_LIMIT], "after_handles": right[:_GROUP_LIMIT],
                "truncated": max(len(left), len(right)) > _GROUP_LIMIT,
            })

    # A deleted record may shift every subsequent ID. Follow only chains
    # anchored at a missing/new handle. Closed cycles can be genuine moves.
    reverse = {v: k for k, v in pairs.items()}
    matches = {}
    for h in deleted:
        while h in pairs:
            matches[h] = pairs[h]
            h = pairs[h]
    for h in added:
        while h in reverse:
            matches[reverse[h]] = h
            h = reverse[h]
    return matches, ambiguous


def _structural_changes(before, after, tolerance):
    records = document_changes(before, after, tolerance=tolerance)
    pages = {}
    changes = []
    for item in records:
        if item["code"] == "dimstyle_changed":
            fields = [name for name in item["fields"] if name.startswith("dim")]
            if fields:
                for side, drawing in (("before", before), ("after", after)):
                    style = drawing.dimstyles.get(item["style"])
                    item[side] = {name: style.dxf.get_default(name) for name in fields}
        if "layout" not in item:
            changes.append(item)
            continue
        # A first entity on an empty sheet can also make its plot setup available.
        # Report both observations, with one count per affected layout.
        name = item["layout"]
        page = pages.setdefault(name, {"code": "paperspace_changed", "layout": name, "signals": []})
        page["signals"].append(item["code"])
        if "change" in item:
            page["change"] = item["change"]
        if "handles" in item:
            page["handle_count"] = len(item["handles"])
            page["handles"] = item["handles"][:_GROUP_LIMIT]
            page["truncated"] = len(item["handles"]) > _GROUP_LIMIT
    changes.extend(pages.values())

    return changes


def _details(entity):
    """Use a representative WCS point, retaining the drawing's original units."""
    kind, dxf = entity.dxftype(), entity.dxf
    data = {"handle": dxf.handle.upper(), "dxftype": kind, "layer": str(dxf.layer)}
    if kind in {"CIRCLE", "ARC"}:
        data.update(position=list(entity.ocs().to_wcs(dxf.center)), radius=float(dxf.radius))
    elif kind == "LINE":
        data.update(position=list(dxf.start), end=list(dxf.end))
    elif kind == "LWPOLYLINE" and len(entity):
        data["position"] = list(next(iter(entity.vertices_in_wcs())))
    elif kind in {"TEXT", "MTEXT", "INSERT", "ATTRIB", "ATTDEF"}:
        data["position"] = list(dxf.insert if kind == "MTEXT" else entity.ocs().to_wcs(dxf.insert))
    elif kind == "DIMENSION":
        data["position"] = list(dxf.defpoint)
        data["style"] = dxf.dimstyle
        try:
            data["measurement"] = float(entity.get_measurement())
        except (TypeError, ValueError, AttributeError, ArithmeticError):
            data["measurement"] = None
    if kind in {"TEXT", "MTEXT", "DIMENSION", "ATTRIB", "ATTDEF"}:
        text = str(entity.text if kind == "MTEXT" else dxf.text)
        data["text"] = text[:_TEXT_LIMIT]
        if len(text) > _TEXT_LIMIT:
            data["truncated"] = True
            data["text_sha256"] = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
        if kind != "DIMENSION":
            data["style"] = dxf.style
    return data


def _categories(left, right, tolerance):
    if left["dxftype"] != right["dxftype"]:
        return ["entity_type"]
    labels = []
    if left["layer"] != right["layer"]:
        labels.append("layer")
    if not values_close(left.get("position"), right.get("position"), tolerance):
        labels.append("position")
    dimension = left["dxftype"] == "DIMENSION"
    if (left.get("text"), left.get("text_sha256")) != (right.get("text"), right.get("text_sha256")) or (
        dimension and not values_close(left.get("measurement"), right.get("measurement"), tolerance)
    ):
        labels.append("dimension_value" if dimension else "text")
    if left.get("style") != right.get("style"):
        labels.append("dimension_style" if dimension else "text_style")
    if not values_close(left.get("radius"), right.get("radius"), tolerance):
        labels.append("radius")
    if "end" in left and not values_close(left["end"], right["end"], tolerance) and "position" not in labels:
        labels.append("geometry")
    return labels or ["geometry_or_attributes"]


def compare_original_geometry(
    before: DrawingView, after: DrawingView, *, added, deleted, modified, tolerance, block_signature,
) -> dict[str, Any]:
    """An advisory view only. Strict handle lists and overlays remain authoritative."""
    added, deleted, modified = set(added), set(deleted), set(modified)
    structural = _structural_changes(before.doc, after.doc, tolerance)
    pairs, ambiguous = _reidentify(before, after, added, deleted, modified, block_signature)
    if pairs:
        # Only tentative cross-handle correspondence requires checking raw IDs
        # that an importer might have silently repaired or discarded.
        for side, drawing in (("before", before), ("after", after)):
            issue = _duplicate_handle_issue(drawing.path)
            if issue is not None:
                structural.append({"code": issue.code, "source": side, **issue.details})
                pairs = {}
    remaining_before = (deleted | modified) - pairs.keys()
    remaining_after = (added | modified) - set(pairs.values())
    changed = remaining_before & remaining_after
    removed, created = remaining_before - changed, remaining_after - changed
    total = len(changed) + len(removed) + len(created)
    changes = []
    for status, handles in (("modified", changed), ("deleted", removed), ("added", created)):
        for h in sorted(handles)[:_DETAIL_LIMIT - len(changes)]:
            left = _details(before.entities[h]) if status != "added" else None
            right = _details(after.entities[h]) if status != "deleted" else None
            categories = _categories(left, right, tolerance) if left and right else [status]
            changes.append({"status": status, "categories": categories, "before": left, "after": right})

    return {
        "status": "ambiguous" if ambiguous else "compared",
        "registration": {"applied": False, "method": "original_coordinates"},
        "matching": "unique_exact_tags",
        "summary": {
            "added": len(created), "deleted": len(removed), "modified": len(changed),
            "untouched": len(before.entities) - len(remaining_before), "reidentified": len(pairs),
            "ambiguous_groups": len(ambiguous), "structural": len(structural),
            "total_changed": total + len(structural),
        },
        "reidentified": [
            {"before_handle": h, "after_handle": pairs[h], "dxftype": before.entities[h].dxftype()}
            for h in sorted(pairs)[:_DETAIL_LIMIT]
        ],
        "structural_changes": structural[:_DETAIL_LIMIT],
        "ambiguous_groups": ambiguous[:_DETAIL_LIMIT],
        "changes": changes,
        "detail_limit": _DETAIL_LIMIT,
        "truncated": (
            max(total, len(pairs), len(ambiguous), len(structural)) > _DETAIL_LIMIT
            or any(item.get("truncated") for item in ambiguous + structural)
            or any((change[side] or {}).get("truncated") for change in changes for side in ("before", "after"))
        ),
    }
