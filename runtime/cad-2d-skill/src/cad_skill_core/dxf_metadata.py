"""Keep real drawing dates and omit automatic writer tags in CAD exports."""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import re
from typing import TextIO

from ezdxf.document import Drawing
from ezdxf.tools.juliandate import juliandate

from .drawing_time import current_drawing_time

_KEYS = ("CREATED_BY_EZDXF", "WRITTEN_BY_EZDXF")


def _original_date(doc: Drawing) -> float | None:
    """ezdxf 1.4 resets local TDCREATE on load. Read only the ASCII header."""
    if not doc.filename:
        return None
    try:
        src = Path(doc.filename)
        if src.suffix.lower() != ".dxf" or not src.is_file():
            return None
        with src.open("rb") as stream:
            header = stream.read(65536).partition(b"ENDSEC")[0]
    except OSError:
        return None
    match = re.search(rb"(?m)^\$TDCREATE\r?\n *40\r?\n *([0-9]+(?:\.[0-9]+)?)\r?$", header)
    if match:
        return float(match[1])
    return None


def _strip_writer_tags(doc: Drawing) -> None:
    # ezdxf 1.4 creates the APPID and metadata again during every save.
    if doc.header.get("$LASTSAVEDBY", "") == "ezdxf":
        doc.header["$LASTSAVEDBY"] = ""
    # A model-space block can retain its R12 extension after an upgrade.
    block = doc.modelspace().block_record.block
    if block.has_xdata("EZDXF"):
        tags = block.get_xdata("EZDXF")
        if len(tags) % 2 == 0 and all(t.code == 1000 for t in tags):
            keep = [
                tag
                for i in range(0, len(tags), 2)
                if tags[i].value not in _KEYS
                for tag in tags[i:i + 2]
            ]
            if keep:
                block.set_xdata("EZDXF", keep)
            else:
                block.discard_xdata("EZDXF")
    if doc.dxfversion != "AC1009":
        meta = doc.rootdict.get("EZDXF_META")
        if meta is not None:
            # Removing from a hard-owner dictionary destroys the object immediately.
            # Check ownership and aliases before removing either value.
            for key in _KEYS:
                if key in meta:
                    obj = meta[key]
                    if (obj.dxftype() != "DICTIONARYVAR" or obj.dxf.owner != meta.dxf.handle
                            or sum(value is obj for _, value in meta.items()) != 1):
                        raise ValueError(f"{key} 的所有者或共享引用不明确")
            for key in _KEYS:
                if key in meta:
                    obj = meta[key]
                    meta.remove(key)
                    if obj.is_alive and obj.dxf.owner == meta.dxf.handle:
                        doc.objects.delete_entity(obj)
            if not len(meta):
                doc.rootdict.remove("EZDXF_META")
                if meta.is_alive:
                    doc.objects.delete_entity(meta)
    # Leave registered applications used by real extended entity data intact.
    if "EZDXF" in doc.appids and not any(
        entity.has_xdata("EZDXF") for entity in doc.entitydb.values()
    ):
        doc.appids.remove("EZDXF")


def save_dxf(doc: Drawing, path: str | Path | TextIO) -> None:
    """Apply the export policy only for this save, without global ezdxf options.

    SOURCE_DATE_EPOCH opts in to reproducible builds. Normally preserve existing
    creation and editing history, and time new drawings from their creation.
    """
    epoch = os.environ.get("SOURCE_DATE_EPOCH")
    fixed = datetime.fromtimestamp(int(epoch), timezone.utc) if epoch else None
    original_date = _original_date(doc) if not fixed else None
    created = None
    if not doc.filename and not fixed:
        # New drawings have a valid local date but a stale template UTC date.
        # A loaded drawing (including a stream) may have real historical dates.
        marker = doc.ezdxf_metadata().get(_KEYS[0], "")
        if " @ " in marker:
            try:
                ts = datetime.fromisoformat(marker.partition(" @ ")[2])
                if ts.tzinfo is not None:
                    local = juliandate(ts.astimezone().replace(tzinfo=None))
                    if abs(local - doc.header.get("$TDCREATE", 0)) < 2 / 86400:
                        created = ts.astimezone(timezone.utc)
            except (ValueError, OverflowError, OSError):
                pass

    previous = vars(doc).get("_update_metadata")
    update = doc._update_metadata

    def finalize() -> None:
        update()
        h = doc.header
        if fixed is not None:
            stamp = juliandate(fixed.replace(tzinfo=None))
            for key in ("$TDCREATE", "$TDUCREATE", "$TDUPDATE", "$TDUUPDATE"):
                h[key] = stamp
            for key in ("$FINGERPRINTGUID", "$VERSIONGUID"):
                h[key] = "{00000000-0000-0000-0000-000000000000}"
        else:
            now = datetime.now(timezone.utc)
            if original_date is not None:
                h["$TDCREATE"] = original_date
            h["$TDUPDATE"] = juliandate(now.astimezone().replace(tzinfo=None))
            h["$TDUUPDATE"] = juliandate(now.replace(tzinfo=None))
            if created is not None:
                h["$TDUCREATE"] = juliandate(created.replace(tzinfo=None))
                if not h.get("$TDINDWG", 0):
                    h["$TDINDWG"] = max(0, (now - created).total_seconds()) / 86400
        # Explicit per-export values override defaults. Never derive editing
        # duration from the requested wall time, even across repair passes.
        for key, value in current_drawing_time().header_values().items():
            h[key] = value
        _strip_writer_tags(doc)

    doc._update_metadata = finalize
    try:
        if isinstance(path, (str, os.PathLike)):
            doc.saveas(path)
            # The serializer can register application data after the in-memory
            # update. Verify the bytes before callers publish or hash the DXF.
            from .writer_copy import check_writer_fields
            check_writer_fields(Path(path))
            from .inspection.drawing_log import record_export
            record_export(Path(path), operation="save_dxf", origin="library_export",
                          modelspace_entities=len(doc.modelspace()))
        else:
            doc.write(path)
    finally:
        if previous is None:
            del doc._update_metadata
        else:
            doc._update_metadata = previous
