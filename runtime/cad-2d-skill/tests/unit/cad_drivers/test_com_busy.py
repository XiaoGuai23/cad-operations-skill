"""Exercise the same STA worker and dispatch filter used to drive a CAD GUI."""

import subprocess

import ezdxf
import pytest

from cad_skill_core.cad_drivers.com_retry import with_com_retry
from cad_skill_core.cad_drivers.live_draw import build_com_replay_script
from cad_skill_core.cad_drivers.live_session import _minimal_powershell_env, _resolve_windows_powershell


def test_rejected_call_retry_and_single_write(tmp_path):
    exe = _resolve_windows_powershell()
    if exe is None:
        pytest.skip("requires Windows PowerShell and OLE")
    worker = tmp_path / "worker.ps1"
    # Exercise actual registration/restoration in an STA without opening a user drawing.
    script = with_com_retry("""
foreach ($reason in @(1, 2)) {
    if ($cadFilter.RetryRejectedCall([IntPtr]::Zero, 500, $reason) -ne 200) { throw 'no retry' }
    if ($cadFilter.RetryRejectedCall([IntPtr]::Zero, 4000, $reason) -ne -1) { throw 'unbounded retry' }
}
if ($cadFilter.RetryRejectedCall([IntPtr]::Zero, 0, 9) -ne -1) { throw 'unexpected retry' }
$script:writes += 1
throw 'later property failure'
""")
    worker.write_text(
        "$script:writes = 0\ntry {\n" + script
        + "} catch { if ($_.Exception.Message -ne 'later property failure') { throw } }\n"
        + "if ($script:writes -ne 1) { throw 'duplicated or lost write' }",
        encoding="utf-8-sig",
    )
    proc = subprocess.run(
        [str(exe), "-STA", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(worker)],
        capture_output=True, timeout=20, env=_minimal_powershell_env(tmp_path, ps_exe=exe),
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")


def test_borrowed_session_keeps_unsaved_document(tmp_path):
    exe = _resolve_windows_powershell()
    if exe is None:
        pytest.skip("requires Windows PowerShell and OLE")
    fixture = ezdxf.new()
    line = fixture.modelspace().add_line((0, 0), (1, 1))
    path = tmp_path / "one-line.dxf"
    fixture.saveas(path)
    stages = [{"index": 0, "title": "Outline", "handles": [line.dxf.handle]}]
    replay = build_com_replay_script(path, {"stages": stages}, pace_ms=0)["script"]
    # A borrowed session contains an unsaved drawing. The mock exposes no Save,
    # Close or Quit methods, and only the new document is allowed to accept writes.
    setup = """
$ErrorActionPreference = 'Stop'
$script:writes = 0
$original = [pscustomobject]@{Saved=$false; Name='existing.dwg'}
$layers = New-Object psobject
$layers | Add-Member ScriptMethod Add { param($name) }
$model = New-Object psobject
$model | Add-Member ScriptMethod AddLine {
    param($from, $to)
    $script:writes += 1
    return [pscustomobject]@{Layer='0'}
}
$created = [pscustomobject]@{Layers=$layers; ModelSpace=$model}
$docs = New-Object psobject
$docs | Add-Member ScriptMethod Add { return $created }
$borrowed = [pscustomobject]@{Documents=$docs; ActiveDocument=$original; Visible=$true}
$borrowed | Add-Member ScriptMethod ZoomExtents {}
"""
    worker = tmp_path / "borrowed.ps1"
    worker.write_text(
        setup + replay.replace("[Runtime.InteropServices.Marshal]::GetActiveObject('AutoCAD.Application')", "$borrowed")
        + "if ($script:writes -ne 1 -or $original.Saved) { throw 'borrowed document changed or write count wrong' }",
        encoding="utf-8-sig",
    )
    proc = subprocess.run(
        [str(exe), "-STA", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(worker)],
        capture_output=True, timeout=20, env=_minimal_powershell_env(tmp_path, ps_exe=exe),
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
