"""Drawing-process visibility: step journals, check markers, progress events and stage snapshots.

The modules in this package make a CAD generation *observable* instead of a one-shot
file drop:

- :mod:`journal` records (or infers) ordered drafting stages and the DXF handles each
  stage created (``cad-process-journal/v1``).
- :mod:`checks` turns geometric heuristics and audit results into markers pinned to
  drawing coordinates, and lists what was *not* checked.
- :mod:`progress` carries stage/progress events from a generator to SSE streams and
  MCP ``notifications/progress`` without coupling generators to transports.
- :mod:`snapshots` writes partial DXF files / PNG frames "up to stage k" for replay,
  watched-DXF live sessions and chat clients that can only show images.
"""

from .checks import build_check_markers
from .journal import (
    CHECKS_SUFFIX,
    JOURNAL_SCHEMA,
    JOURNAL_SUFFIX,
    build_process_journal,
    find_task_process_files,
    infer_journal_from_dxf,
    load_task_process,
    write_json_atomic,
)
from .progress import (
    emit_progress,
    emit_stage_event,
    progress_emitter,
    stage_event_sink,
)
from .snapshots import render_stage_snapshot, write_partial_dxf

__all__ = [
    "CHECKS_SUFFIX",
    "JOURNAL_SCHEMA",
    "JOURNAL_SUFFIX",
    "build_check_markers",
    "build_process_journal",
    "emit_progress",
    "emit_stage_event",
    "find_task_process_files",
    "infer_journal_from_dxf",
    "load_task_process",
    "progress_emitter",
    "render_stage_snapshot",
    "stage_event_sink",
    "write_json_atomic",
    "write_partial_dxf",
]
