"""Transport-neutral progress and stage event channels (context-local).

Generators call :func:`emit_progress` / :func:`emit_stage_event`; transports (SSE
streams, MCP stdio ``notifications/progress``) install receivers with the context
managers below. Without a receiver every emit is a cheap no-op, so generators never
depend on a transport and never fail because a receiver failed.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator

ProgressFn = Callable[[float, "float | None", "str | None"], None]
StageSinkFn = Callable[[dict[str, Any]], None]

_PROGRESS: ContextVar[ProgressFn | None] = ContextVar("cad_progress_emitter", default=None)
_STAGE_SINK: ContextVar[StageSinkFn | None] = ContextVar("cad_stage_event_sink", default=None)


@contextmanager
def progress_emitter(fn: ProgressFn | None) -> Iterator[None]:
    token = _PROGRESS.set(fn)
    try:
        yield
    finally:
        _PROGRESS.reset(token)


@contextmanager
def stage_event_sink(fn: StageSinkFn | None) -> Iterator[None]:
    token = _STAGE_SINK.set(fn)
    try:
        yield
    finally:
        _STAGE_SINK.reset(token)


def has_stage_sink() -> bool:
    return _STAGE_SINK.get() is not None


def emit_progress(progress: float, total: float | None = None, message: str | None = None) -> None:
    fn = _PROGRESS.get()
    if fn is None:
        return
    try:
        fn(progress, total, message)
    except Exception:
        # A broken receiver must never break drawing generation.
        pass


def emit_stage_event(event: dict[str, Any]) -> None:
    fn = _STAGE_SINK.get()
    if fn is None:
        return
    try:
        fn(event)
    except Exception:
        pass
