"""Bounded, process-local intermediate results for repeated large-sheet delivery.

Snapshots contain objects parsed or drawn in this process and may include
validated source records. No serialized Python object is accepted from a
request, a file or a disk cache.
An audit, reversible edit, or renderer always gets its own mutable object graph.
"""
from __future__ import annotations

import hashlib
import io
import pickle
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal

from cad_skill_core.dxf_safety import BINARY_DXF_SENTINEL, decode_r12_labels, parse_dxf_bytes as _full_parse

if TYPE_CHECKING:
    from ._plot_sheet import PlainSnapshot

_SLOT_LIMIT = 16 * 1024 * 1024
_MIN_BYTES = 512 * 1024
Role = Literal["source", "readback"]
Engine = Literal["reportlab", "matplotlib"]


class _Snapshot:
    __slots__ = ("__payload",)

    def __init__(self, value: Any) -> None:
        self.__payload = pickle.dumps(value, protocol=5)

    def copy(self) -> Any:
        return pickle.loads(self.__payload)  # Only our own in-memory snapshot.

    def __len__(self) -> int:
        return len(self.__payload)


_LOCK = threading.Lock()
_drawings: dict[Role, tuple[str, _Snapshot | PlainSnapshot]] = {}
_plots: dict[Engine, tuple[tuple[Any, ...], bytes, _Snapshot]] = {}
_COPY_ERRORS = (pickle.PickleError, AttributeError, TypeError, ValueError, RecursionError)


def large_dxf(path: Path) -> bool:
    return _MIN_BYTES <= path.stat().st_size <= _SLOT_LIMIT


def _standalone(doc: Any) -> bool:
    # Keep references that depend on a file's location or another drawing out.
    return 4096 <= len(doc.entitydb) <= 100_000 and all(
        block.block is not None and not (int(block.block.dxf.get("flags", 0)) & 12)
        for block in doc.blocks
    ) and all(e.dxftype() in {
        "LINE", "LWPOLYLINE", "ARC", "CIRCLE", "HATCH", "TEXT", "MTEXT",
    } for e in doc.modelspace())


def parse_dxf_bytes(payload: bytes, *, readback: bool = False) -> tuple[Any, PlainSnapshot | None]:
    """Parse only these hash-bound bytes, selecting the profile for their role."""
    from ._plot_sheet import prepare_plain_model

    prepared = prepare_plain_model(payload, readback=readback)
    return (_full_parse(payload), None) if prepared is None else prepared


class _PreparedReadback:
    """A detached copy of a cached readback, consumed once by its exact slot."""

    __slots__ = ("__entry", "__doc")

    def __init__(self, entry: tuple[str, _Snapshot | PlainSnapshot]) -> None:
        self.__entry = entry
        self.__doc = entry[1].copy()

    def take(self, current: tuple[str, _Snapshot | PlainSnapshot]) -> Any | None:
        with _LOCK:
            doc, self.__doc = self.__doc, None
        return doc if self.__entry is current else None


def prepare_readback() -> _PreparedReadback | None:
    """Use idle converter time to detach a possible repeat readback.

    No path, conversion result, audit or publication is authorized here.
    The actual reopened file must still match the cached snapshot in private_copy.
    """
    with _LOCK:
        entry = _drawings.get("readback")
    if entry is not None:
        try:
            return _PreparedReadback(entry)
        except _COPY_ERRORS:
            pass
    return None


def private_copy(
    path: Path, digest: str, role: Role, read: Callable[[Path], Any],
    check: Callable[[Path, str], None], *, prepared: _PreparedReadback | None = None,
) -> Any:
    """Reopen the bytes at *path*, keeping source and converter output separate."""
    if not large_dxf(path):
        return read(path)
    with _LOCK:
        cached = _drawings.get(role)
    if cached is not None and cached[0] == digest:
        check(path, digest)
        try:
            doc = prepared.take(cached) if role == "readback" and type(prepared) is _PreparedReadback else None
            if doc is None:
                doc = cached[1].copy()
        except _COPY_ERRORS:
            pass
        else:
            doc.filename = str(path)
            check(path, digest)
            return doc
    # Hash and parse a single bounded read. Two path checks around readfile()
    # alone cannot detect a temporary replacement reverted before the second.
    with path.open("rb") as stream:
        payload = stream.read(_SLOT_LIMIT + 1)
    if len(payload) > _SLOT_LIMIT or hashlib.sha256(payload).hexdigest() != digest:
        raise ValueError(f"File changed during delivery verification: {path.name}")
    if not payload.startswith(BINARY_DXF_SENTINEL):
        from ezdxf.lldxf.validator import is_dxf_stream

        with io.TextIOWrapper(io.BytesIO(payload), encoding="utf-8", errors="ignore") as header:
            if not is_dxf_stream(header):
                raise OSError(f"File '{path}' is not a DXF file.")
    doc, seed = parse_dxf_bytes(payload) if role == "source" else parse_dxf_bytes(payload, readback=True)
    doc = decode_r12_labels(doc)
    doc.filename = str(path)
    del payload
    check(path, digest)
    if _standalone(doc):
        try:
            image = seed if seed is not None else _Snapshot(doc)
        except _COPY_ERRORS:
            return doc
        if len(image) <= _SLOT_LIMIT:
            with _LOCK:
                _drawings[role] = digest, image
    return doc


def has_snapshot(role: Role, digest: str) -> bool:
    with _LOCK:
        entry = _drawings.get(role)
        return entry is not None and entry[0] == digest


_plot_input: ContextVar[tuple[Any, str, Role] | None] = ContextVar("verified_plot_input", default=None)


@contextmanager
def plotting(doc: Any, digest: str | None, role: Role) -> Iterator[None]:
    """Only the verification pipeline can bind a freshly opened plot document."""
    binding = (doc, digest, role) if digest and has_snapshot(role, digest) else None
    token = _plot_input.set(binding)
    try:
        yield
    finally:
        _plot_input.reset(token)


def plot_digest(doc: Any, role: Role) -> str | None:
    binding = _plot_input.get()
    return binding[1] if binding and binding[0] is doc and binding[2] == role else None


def previous_plot(engine: Engine, key: tuple[Any, ...] | None) -> tuple[bytes, Any] | None:
    if key is not None:
        with _LOCK:
            entry = _plots.get(engine)
        if entry is not None and entry[0] == key:
            try:
                return entry[1], entry[2].copy()
            except _COPY_ERRORS:
                pass
    return None


def remember_plot(engine: Engine, key: tuple[Any, ...] | None, pdf: bytes, metadata: Any) -> None:
    # Store neither paths nor pass/fail decisions. New outputs must still be
    # written, verified and compared, even on byte-for-byte identical input.
    if key is None or len(pdf) > _SLOT_LIMIT:
        return
    try:
        image = _Snapshot(metadata)
    except _COPY_ERRORS:
        return
    if len(pdf) + len(image) <= _SLOT_LIMIT:
        with _LOCK:
            _plots[engine] = key, pdf, image
