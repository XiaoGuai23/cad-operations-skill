"""Build a separate DXF preview by binding one explicitly supplied reference in memory."""
from __future__ import annotations

from collections import Counter
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import ezdxf
from ezdxf import xref
from ezdxf.document import Drawing
from ezdxf.lldxf import const

from cad_skill_core.revision.common import sha256_file


def _placed_xrefs(doc: Drawing, roots, *, require_resolved: bool) -> dict[str, list[str]]:
    """Follow local INSERT definitions once. Stop at every external reference."""
    pending = list(roots)
    seen = set()
    placements: dict[str, list[str]] = {}
    while pending:
        container = pending.pop()
        for insert in container.query("INSERT"):
            name = insert.dxf.name
            target = doc.blocks.get(name)
            if target is None:
                if require_resolved:
                    raise ValueError(f"reference drawing has an unresolved INSERT: {name}")
                continue
            if target.block.is_xref or target.block.is_xref_overlay:
                placements.setdefault(target.name, []).append(insert.dxf.handle)
            elif target.block_record_handle not in seen:
                seen.add(target.block_record_handle)
                pending.append(target)
    return placements


def create_xref_preview(host: Path, block_name: str, reference: Path, output: Path) -> dict:
    host = Path(host).expanduser().resolve(strict=True)
    reference = Path(reference).expanduser().resolve(strict=True)
    output = Path(output).expanduser().absolute()
    if any(path.suffix.lower() != ".dxf" for path in (host, reference, output)):
        raise ValueError("host, reference, and preview must be DXF files")
    if host.samefile(reference):
        raise ValueError("host and reference must be different drawings")
    if os.path.lexists(output):
        raise FileExistsError(f"preview output already exists: {output}")

    host_hash, reference_hash = sha256_file(host), sha256_file(reference)
    doc = ezdxf.readfile(host)
    block = doc.blocks.get(block_name)
    if block is None or not (block.block.is_xref or block.block.is_xref_overlay):
        raise ValueError(f"{block_name!r} is not an xref attachment or overlay in the host DXF")
    insert_handles = _placed_xrefs(doc, doc.layouts, require_resolved=False).get(block.name)
    if not insert_handles:
        raise ValueError(f"xref {block.name!r} has no INSERT reachable from a host layout")

    source = ezdxf.readfile(reference)
    if source.dxfversion > doc.dxfversion:
        raise ValueError("reference DXF version exceeds host DXF version")
    nested = _placed_xrefs(source, [source.modelspace()], require_resolved=True)
    if nested:
        raise ValueError(f"nested xrefs {sorted(nested)}; supply a self-contained reference DXF")
    contents = Counter(entity.dxftype() for entity in source.modelspace())
    if not contents:
        raise ValueError("reference modelspace is empty")

    # Use the already-open explicitly named source. xref.embed() instead searches
    # the filesystem for the path stored by the CAD author.
    original_path = block.block.dxf.get("xref_path", "")
    block.delete_all_entities()  # discard any cached representation in the preview
    loader = xref.Loader(source, doc, conflict_policy=xref.ConflictPolicy.XREF_PREFIX)
    loader.load_modelspace(block)
    loader.execute(xref_prefix=block.name)
    block.block.set_flag_state(const.BLK_XREF | const.BLK_XREF_OVERLAY | const.BLK_EXTERNAL
                               | const.BLK_RESOLVED | const.BLK_REFERENCED, state=False)
    block.block.dxf.discard("xref_path")
    block.block.dxf.base_point = source.header.get("$INSBASE", (0.0, 0.0, 0.0))

    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".xref-preview-", dir=output.parent) as scratch:
        candidate = Path(scratch) / "preview.dxf"
        doc.saveas(candidate)
        reopened = ezdxf.readfile(candidate)
        embedded = reopened.blocks.get(block.name)
        if (embedded is None or embedded.block.is_xref or embedded.block.is_xref_overlay
                or Counter(entity.dxftype() for entity in embedded) != contents):
            raise ValueError("preview read-back failed to retain the reference's modelspace entity types and counts")
        if sha256_file(host) != host_hash or sha256_file(reference) != reference_hash:
            raise ValueError("input drawing changed during preview generation")
        # Publish only a finished file, including when two previews race for the same name.
        os.link(candidate, output)

    return {
        "status": "rendered",
        "output_path": str(output),
        "block_name": block.name,
        "insert_handles": insert_handles,
        "stored_xref_path": original_path,
        "reference_path": str(reference),
        "host_sha256": host_hash,
        "reference_sha256": reference_hash,
        "host_insunits": int(doc.units),
        "reference_insunits": int(source.units),
        "reference_entity_counts": dict(contents),
        "scale_source": "existing_host_insert_transforms",
    }
