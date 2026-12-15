"""Isolated Windows STA for tests with substitute CAD objects."""
import subprocess
import time

import pytest


@pytest.fixture
def run_sta_worker(tmp_path):
    from cad_skill_core.cad_drivers.live_session import _minimal_powershell_env, _resolve_windows_powershell

    exe = _resolve_windows_powershell()
    if exe is None:
        pytest.skip("requires Windows PowerShell and OLE")

    def run(script):
        # Refuse to run a fixture if a generated COM lookup was not replaced.
        assert "getactiveobject" not in script.lower() and "-comobject" not in script.lower()
        script = script.replace("\r\n", "\n")
        installed = "$cadFilter.Install()\ntry {\n"
        assert script.count(installed) == 1
        signal = "[IO.File]::WriteAllText([IO.Path]::Combine($PSScriptRoot, 'ready'), '1')\n"
        worker, ready = tmp_path / "worker.ps1", tmp_path / "ready"
        worker.write_bytes(script.replace(installed, installed + signal).encode("utf-8-sig"))
        args = [str(exe), "-STA", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(worker)]
        log = tmp_path / "worker.log"
        # Wait on the worker itself, not on EOF from any inherited compiler pipes.
        with log.open("xb") as output, subprocess.Popen(
            args, cwd=tmp_path, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
            env=_minimal_powershell_env(tmp_path, ps_exe=exe),
        ) as proc:
            phase = "PowerShell startup, Add-Type and OLE registration"
            deadline = time.monotonic() + 30
            try:
                while proc.poll() is None and not ready.is_file():
                    if time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(args, 30)
                    time.sleep(0.05)
                phase = "dispatch and OLE restoration"
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired as exc:
                proc.kill()
                pytest.fail(f"{phase} exceeded {exc.timeout}s")
        text = log.read_text(encoding="utf-8-sig", errors="replace")
        assert proc.returncode == 0 and ready.is_file(), text
        return text

    return run
