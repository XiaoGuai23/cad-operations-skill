"""Independent readback of revision boundaries outside modelspace handle diffs."""
from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from cad_skill_core.cad_drivers.roundtrip import (
    _duplicate_handle_issue, _layer_states, _paper_plot_setup, _used_text_styles,
)
from cad_skill_core.revision.common import compare_untouched, snapshot_layout, values_close


def match_planned_additions(
    before, after, planned: Sequence[dict[str, Any]],
) -> tuple[set[str], list[dict[str, Any]]]:
    """Accept new handles only if the independent readback matches the full plan."""
    expected: Counter[tuple[str, str]] = Counter()
    for item in planned:
        if not isinstance(item, dict) or set(item) != {"dxftype", "layer", "count"}:
            raise ValueError("Planned additions support only dxftype, layer and count")
        count = item.get("count")
        if (type(count) is not int or count < 1
                or not all(isinstance(item[k], str) and item[k].strip() for k in ("dxftype", "layer"))):
            raise ValueError("Invalid planned revision additions")
        expected[str(item["dxftype"]).upper(), str(item["layer"]).casefold()] += count
    added: dict[str, tuple[str, str]] = {}
    for entity in after.modelspace():
        handle = entity.dxf.handle.upper()
        # Reusing an existing table, layout or block handle is not an addition.
        if handle not in before.entitydb:
            added[handle] = (entity.dxftype(), entity.dxf.layer.casefold())
    actual = Counter(added.values())
    differences = [
        {"code": "unexpected_addition_count", "dxftype": kind, "layer": layer,
         "expected": expected[kind, layer], "actual": actual[kind, layer]}
        for kind, layer in sorted(expected.keys() | actual.keys()) if expected[kind, layer] != actual[kind, layer]
    ]
    return (set() if differences else set(added)), differences


def _paperspace_changes(before, after, tolerance):
    old = {layout.name: layout for layout in before.layouts if layout.is_any_paperspace}
    new = {layout.name: layout for layout in after.layouts if layout.is_any_paperspace}
    for name in sorted(old.keys() | new.keys()):
        if name not in old or name not in new:
            yield {"code": "paperspace_layout_changed", "layout": name, "change": "added" if name in new else "deleted"}
            continue
        left, right = old[name], new[name]
        changes = compare_untouched(snapshot_layout(left), snapshot_layout(right), set(), tolerance)
        if changes:
            yield {"code": "paperspace_entities_changed", "layout": name, "handles": changes}
        if not values_close(_paper_plot_setup(left), _paper_plot_setup(right), tolerance):
            yield {"code": "paper_plot_settings_changed", "layout": name}


def _pattern_tags(style, *, normalize_r12_handle: bool):
    tags = style.pattern_tags.tags
    # On first save of a handle-less AC1009 drawing, ezdxf exposes the newly
    # serialized LTYPE record id as the first pattern tag. It is not a dash.
    # Never discard a reference to another record or any pattern parameter.
    if (normalize_r12_handle and tags and tags[0].code == 5
            and tags[0].value == style.dxf.handle):
        return tags[1:]
    return tags


def _shared_style_changes(before, after, new_layer_linetypes: set[str]):
    normalize_r12 = (before.dxfversion == after.dxfversion == "AC1009"
                     and before.header.get("$HANDLING", 0) != after.header.get("$HANDLING", 0))
    for field in ("$LTSCALE", "$CELTSCALE", "$PSLTSCALE", "$DIMLFAC", "$DIMSCALE", "$DIMTXT"):
        old, new = before.header.get(field), after.header.get(field)
        if old != new:
            yield {"code": "drawing_scale_changed", "variable": field, "before": old, "after": new}
    for table in ("dimstyles", "linetypes"):
        left = {e.dxf.name.casefold(): e for e in getattr(before, table)}
        right = {e.dxf.name.casefold(): e for e in getattr(after, table)}
        for name in sorted(left.keys() | right.keys()):
            a, b = left.get(name), right.get(name)
            if table == "linetypes" and a is None and name in new_layer_linetypes:
                continue
            fields = []
            if a is None or b is None:
                fields.append("added" if a is None else "deleted")
            elif table == "linetypes":
                if (_pattern_tags(a, normalize_r12_handle=normalize_r12)
                        != _pattern_tags(b, normalize_r12_handle=normalize_r12)):
                    fields.append("pattern")
            else:
                # Read the effective values. DXF may omit an attribute that is
                # exactly its default, or expand that default during a save.
                keys = a.dxfattribs().keys() | b.dxfattribs().keys()
                for k in sorted(keys):
                    if not k.startswith("dim") or k.endswith("_handle"):
                        continue
                    old_value, new_value = a.dxf.get_default(k), b.dxf.get_default(k)
                    if old_value == new_value:
                        continue
                    if k in ("dimblk", "dimblk1", "dimblk2", "dimldrblk") and old_value and not new_value:
                        from ezdxf.render.arrows import ARROWS

                        # Match the established save fallback only for an already
                        # dangling custom block. A real arrow must stay unchanged.
                        if old_value not in before.blocks and not ARROWS.is_acad_arrow(old_value):
                            continue
                    fields.append(k)
            if fields:
                yield {"code": "dimstyle_changed" if table == "dimstyles" else "linetype_changed",
                       "style": name, "fields": fields}


def structural_changes(
    before, after, baseline: Path, target: Path, *, tolerance: float, permitted_additions: set[str],
    permitted_changes: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Entity selection in Model never authorizes changing global settings or sheets."""
    changes = []
    for role, path in (("baseline", baseline), ("target", target)):
        duplicate = _duplicate_handle_issue(path)
        if duplicate is not None:
            changes.append({"code": duplicate.code, "source": role, **duplicate.details})
    changes.extend(document_changes(before, after, tolerance=tolerance, permitted_additions=permitted_additions,
                                    permitted_changes=permitted_changes))
    return changes


def document_changes(
    before, after, *, tolerance: float, permitted_additions: set[str] | None = None,
    permitted_changes: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Compare sheets and shared tables in two already loaded drawings."""
    changes = []
    if before.units != after.units:
        changes.append({"code": "drawing_units_changed", "before": before.units, "after": after.units})
    old, new = _layer_states(before), _layer_states(after)
    # A requested new hole may need a fresh OUTLINE or CENTER layer. A global
    # change to an existing layer, even an empty one, affects future edits.
    new_uses: set[str] = set()
    if new.keys() - old.keys():
        permitted = (permitted_additions or set()) | {h.upper() for h in (permitted_changes or ())}
        new_uses = {e.dxf.layer.upper() for e in after.modelspace() if e.dxf.handle.upper() in permitted}
    new_types = {new[k]["linetype"].casefold() for k in (new.keys() - old.keys()) & new_uses}
    changes.extend(_shared_style_changes(before, after, new_types))
    for key in sorted(old.keys() | new.keys()):
        if key not in old and key in new_uses:
            continue
        if old.get(key) != new.get(key):
            changes.append({"code": "layer_state_changed", "layer": key, "before": old.get(key), "after": new.get(key)})
    old_styles = _used_text_styles(before, {s.dxf.name.casefold() for s in before.styles})
    new_styles = _used_text_styles(after, {s.dxf.name.casefold() for s in after.styles})
    for key in sorted(old_styles.keys() | new_styles.keys()):
        if old_styles.get(key) != new_styles.get(key):
            changes.append({"code": "text_style_changed", "style": key,
                            "before": old_styles.get(key), "after": new_styles.get(key)})
    changes.extend(_paperspace_changes(before, after, tolerance))
    return changes
