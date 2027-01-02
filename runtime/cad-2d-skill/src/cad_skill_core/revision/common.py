"""Shared identity and evidence helpers for local CAD operations."""
from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import time

from cad_skill_core.dxf_metadata import save_dxf
from ezdxf.entities import Dimension
from ezdxf.lldxf.tagwriter import TagCollector


_LOCK_REGISTRY_GUARD = threading.Lock()
_PATH_RLOCKS: dict[str, threading.RLock] = {}


def _stable_lock_key(path: Path | str) -> str:
    """Canonicalize `path` via its deepest existing ancestor directory so concurrent `os.replace`
    on the leaf file never triggers Win32 `_getfinalpathname` (`ERROR_ACCESS_DENIED`) key drift."""
    raw = Path(os.path.abspath(os.path.expanduser(str(path))))
    probe = raw.parent
    tail_parts: list[str] = [raw.name]
    while not probe.exists() and probe.parent != probe:
        tail_parts.append(probe.name)
        probe = probe.parent
    try:
        resolved_base = Path(os.path.realpath(str(probe)))
    except OSError:
        resolved_base = probe
    full = resolved_base.joinpath(*reversed(tail_parts))
    return os.path.normcase(str(full))


def get_path_rlock(path: Path | str) -> threading.RLock:
    """Return a process-wide reentrant lock keyed by normalized resolved file/directory path."""
    key = _stable_lock_key(path)
    with _LOCK_REGISTRY_GUARD:
        lock = _PATH_RLOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_RLOCKS[key] = lock
        return lock


def atomic_write_text(path: Path | str, content: str, *, encoding: str = "utf-8") -> Path:
    """Write text atomically via a unique same-directory temporary file and `os.replace`."""
    dest = Path(path).expanduser().resolve()
    with get_path_rlock(dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding=encoding,
            dir=dest.parent,
            prefix=f".{dest.stem}-",
            suffix=dest.suffix or ".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(content)
            tf.flush()
        try:
            for attempt in range(10):
                try:
                    os.replace(tmp_path, dest)
                    break
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.008 * (attempt + 1))
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
    return dest


def _entity_elevation_z(entity) -> float:
    if entity is None:
        return 0.0
    dt = entity.dxftype()
    if dt == "LWPOLYLINE":
        return float(entity.dxf.get("elevation", 0.0) or 0.0)
    if dt in {"CIRCLE", "ARC"} and entity.dxf.hasattr("center"):
        return float(entity.dxf.center.z)
    if entity.dxf.hasattr("insert"):
        return float(entity.dxf.insert.z)
    return 0.0


def ocs_to_wcs_2d(entity, point_or_x, y: float | None = None) -> tuple[float, float]:
    """Convert an entity's 2D OCS coordinate `(x, y)` into WCS `(x, y)`."""
    if y is None:
        px, py = float(point_or_x[0]), float(point_or_x[1])
        pz = float(point_or_x[2]) if len(point_or_x) >= 3 else _entity_elevation_z(entity)
    else:
        px, py = float(point_or_x), float(y)
        pz = _entity_elevation_z(entity)
    if entity is None:
        return px, py
    try:
        ocs = entity.ocs()
        if not ocs.transform:
            return px, py
        w = ocs.to_wcs((px, py, pz))
        return float(w.x), float(w.y)
    except Exception:
        return px, py


def wcs_to_ocs_2d(entity, point_or_x, y: float | None = None) -> tuple[float, float]:
    """Convert a WCS `(x, y)` coordinate into `entity`'s 2D OCS `(x, y)`."""
    if y is None:
        wx, wy = float(point_or_x[0]), float(point_or_x[1])
        has_z = len(point_or_x) >= 3
        wz = float(point_or_x[2]) if has_z else 0.0
    else:
        wx, wy = float(point_or_x), float(y)
        has_z = False
        wz = 0.0
    if entity is None:
        return wx, wy
    try:
        ocs = entity.ocs()
        if not ocs.transform:
            return wx, wy
        if not has_z:
            w_origin = ocs.to_wcs((0.0, 0.0, _entity_elevation_z(entity)))
            wz = float(w_origin.z)
        o = ocs.from_wcs((wx, wy, wz))
        return float(o.x), float(o.y)
    except Exception:
        return wx, wy


class RevisionError(ValueError):
    """A plan cannot be safely applied or its result could not be verified."""


def validate_tolerance(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RevisionError('tolerance must be a finite positive number')
    try:
        number = float(value)
    except OverflowError as error:
        raise RevisionError('tolerance must be a finite positive number') from error
    if not math.isfinite(number) or number <= 0:
        raise RevisionError('tolerance must be a finite positive number')
    return number


def stable_id(entity) -> str | None:
    if entity.has_xdata('CAD_SKILL_ID'):
        tags = entity.get_xdata('CAD_SKILL_ID')
        if tags and tags[0].code == 1000 and tags[0].value:
            return str(tags[0].value)
    return None


def resolve_entity(doc, selector: dict):
    if not isinstance(selector, dict) or set(selector) not in ({'handle'}, {'id'}):
        raise RevisionError('selector requires exactly one handle or id')
    key = next(iter(selector))
    value = selector[key]
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise RevisionError('selector value must be a nonempty string')
    if key == 'handle':
        if not re.fullmatch(r'[0-9a-fA-F]+', value):
            raise RevisionError('invalid entity handle')
        matches = [e for e in doc.modelspace() if e.is_alive and e.dxf.handle == value.upper()]
    else:
        matches = [e for e in doc.modelspace() if e.is_alive and stable_id(e) == value]
    if len(matches) != 1:
        raise RevisionError(f'selector must resolve to one live modelspace entity: {selector}; matched {len(matches)}')
    return matches[0]


def resolve_entities(doc, selectors: list[dict]) -> list:
    if not isinstance(selectors, list) or not selectors:
        raise RevisionError('targets must be a nonempty selector list')
    entities = [resolve_entity(doc, s) for s in selectors]
    handles = [e.dxf.handle for e in entities]
    if len(handles) != len(set(handles)):
        raise RevisionError('duplicate target entities')
    return entities


def sha256_file(path: Path) -> str:
    # Every call reads through EOF, including on short reads. A file descriptor
    # avoids allocating a separate buffered reader per small drawing.
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        first = os.read(fd, 32768)
        digest = hashlib.sha256(first)
        next_size = 1 if len(first) < 32768 else 262144
        while chunk := os.read(fd, next_size):
            digest.update(chunk)
            next_size = 262144
        return digest.hexdigest()
    finally:
        os.close(fd)


def _plain(value):
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    if isinstance(value, float):
        return value
    if isinstance(value, bytes):
        return value.hex()
    try:
        return [_plain(x) for x in value]
    except TypeError:
        return str(value)


def _snapshot_virtual_geometry(entity, *, depth: int = 0, max_depth: int = 256) -> list:
    """Expand nested inserts and stored dimension pictures under their owner."""
    if depth >= max_depth:
        return []
    out: list = []
    try:
        v_ents = list(entity.virtual_entities())
    except Exception:
        return out
    for ve in v_ents:
        vtype = ve.dxftype()
        # The reference carries its own layer and visibility. Expanding only
        # its children would miss a hidden arrow in an otherwise identical block.
        tags = [
            [tag.code, _plain(tag.value)]
            for tag in TagCollector.dxftags(ve)
            if tag.code not in (5, 330)
        ]
        if vtype == 'INSERT' or isinstance(ve, Dimension):
            tags.append([-1, _snapshot_virtual_geometry(ve, depth=depth + 1, max_depth=max_depth)])
        out.append([vtype, tags])
    return out


def snapshot_modelspace(doc) -> dict:
    """Capture full entity tags, including hatch paths, text, XDATA, and recursive INSERT virtual geometry."""
    return snapshot_layout(doc.modelspace())


def snapshot_layout(layout) -> dict:
    """Capture one named space, keeping the real handles of every top-level entity."""
    snap: dict = {}
    # AC1009 has no stored BLOCK_RECORD owner. The default tag collector
    # projects to a newer format and injects a new ID after each R12 read.
    owner = layout.block_record_handle if getattr(layout.doc, "dxfversion", None) == "AC1009" else None
    for e in layout:
        if not e.is_alive:
            continue
        tags = [[tag.code, _plain(tag.value)] for tag in TagCollector.dxftags(e)]
        if owner and e.dxf.owner == owner:
            # R12 gives the parent and its SEQEND the model owner. ATTRIB
            # and VERTEX refer to the actual parent and must stay comparable.
            model_owned = False
            for i, (code, value) in enumerate(tags):
                if code == 0:
                    model_owned = i == 0 or value == "SEQEND"
                elif model_owned and code == 100 and value == "AcDbEntity":
                    if tags[i - 1] == [330, owner]:
                        tags[i - 1] = [330, "*MODEL_SPACE" if layout.is_modelspace else "*PAPER_SPACE"]
                    model_owned = False
        # A dimension's *D picture can change independently of its definition
        # points, block name and "<>" text in both Model and Paper space.
        if e.dxftype() == 'INSERT' or isinstance(e, Dimension):
            tags.append([-1, _snapshot_virtual_geometry(e)])
        snap[e.dxf.handle] = tags
    return snap


def _r12_label_for_save(text: str, encoding: str) -> str:
    """Escape only characters unavailable in this drawing's legacy code page."""
    try:
        text.encode(encoding, errors="surrogateescape")
        return text
    except UnicodeEncodeError:
        pass
    parts = []
    for char in text:
        try:
            char.encode(encoding, errors="surrogateescape")
        except UnicodeEncodeError as exc:
            # An escaped backslash immediately before a Unicode token makes
            # that token literal. Do not silently publish a different label.
            if not char.isprintable() or (parts and parts[-1] == "\\"):
                raise RevisionError(f"cannot safely encode R12 text U+{ord(char):04X}") from exc
            units = char.encode("utf-16-be")
            parts.extend("\\U+" + units[i:i + 2].hex().upper() for i in range(0, len(units), 2))
        else:
            parts.append(char)
    return "".join(parts)


def save_revision_candidate(doc, path: Path) -> None:
    """Write a private candidate, preserving R12 handles and editable label values."""
    if doc.dxfversion != "AC1009":
        save_dxf(doc, path)
        return
    # A reader assigns handles to handle-less R12s. Keep them stable even
    # if subsequent operations add/remove records before a selected entity.
    doc.header["$HANDLING"] = 1
    encoding = doc.output_encoding
    restore = []
    try:
        for entity in doc.entitydb.values():
            if entity.dxftype() not in {"TEXT", "ATTRIB", "ATTDEF"}:
                continue
            value = entity.dxf.get("text", "")
            if not value:
                continue
            # ezdxf's default codec writes Python \xNN for e.g. Ø in GBK.
            encoded = _r12_label_for_save(value, encoding)
            if encoded != value:
                restore.append((entity, value))
                entity.dxf.text = encoded
        save_dxf(doc, path)
    finally:
        for entity, value in restore:
            entity.dxf.text = value


def values_close(a, b, tolerance: float) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, int) and isinstance(b, int):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isfinite(a) and math.isfinite(b) and abs(a - b) <= tolerance
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(values_close(x, y, tolerance) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(values_close(a[k], b[k], tolerance) for k in a)
    return a == b


def compare_untouched(before: dict, after: dict, allowed_handles: set[str], tolerance: float) -> list[str]:
    """Find unexplained creations/deletions or changes in serialized entities."""
    return sorted(h for h in before.keys() | after.keys()
                  if h not in allowed_handles and
                  (h not in before or h not in after or not values_close(before[h], after[h], tolerance)))
