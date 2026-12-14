"""Run the real Windows STA worker against controlled substitutes for the CAD objects."""
import subprocess

import ezdxf
import pytest

from cad_skill_core.cad_drivers.live_draw import build_com_replay_script
from cad_skill_core.cad_drivers.live_session import _minimal_powershell_env, _resolve_windows_powershell


def _plan(root):
    doc = ezdxf.new("R2018")
    m = doc.modelspace()
    doc.layers.add("检修", color=3, lineweight=35, plot=False)
    doc.layers.get("检修").lock()
    doc.styles.add("工图", font=r"Z:\invalid\unknown.ttf")
    label = m.add_text("孔径 ⌀20 ±0.1", height=3.5, dxfattribs={"style": "工图", "layer": "检修", "width": 0.8})
    note = m.add_mtext(r"角度 30°\PΦ Ø ∅", dxfattribs={"style": "工图", "layer": "检修", "char_height": 3.5})
    doc.saveas(root / "labels.dxf")
    journal = {"stages": [{"title": "工图注记", "handles": [label.dxf.handle]},
                          {"title": "工程符号", "handles": [note.dxf.handle]}]}
    return build_com_replay_script(root / "labels.dxf", journal, target="active_document", pace_ms=0,
                                   expected_document=("当前.dwg", r"D:\工图\当前.dwg"))


def test_style_and_layer_plan_never_changes_existing_resources(tmp_path):
    plan = _plan(tmp_path)
    script = plan["script"]
    assert "unknown.ttf" not in script and "ActiveTextStyle" not in script
    assert "$o.ScaleFactor = 0.8" in script
    assert ".Plottable = $false" in script
    assert script.index(".Lock = $true") > script.index(".AddMText(")
    if plan["text_fonts"]:
        assert plan["text_fonts"]["工图"]["family"]
        assert ".SetFont(" in script and ".FontFile =" in script
        assert script.count("$o.StyleName =") == 2 and "$doc.Regen(" in script
        assert not plan["font_warnings"]
    else:
        assert "工图" in " ".join(plan["font_warnings"])


def test_missing_font_is_disclosed_and_never_loaded_from_the_drawing(tmp_path, monkeypatch):
    from cad_skill_core.fonts import style_map
    monkeypatch.setattr(style_map, "build_auto_style_font_map_for_doc", lambda doc: {"工图": "Z:/invalid/unknown.ttf"})
    plan = _plan(tmp_path)
    assert not plan["text_fonts"] and plan["font_warnings"]
    assert "unknown.ttf" not in plan["script"]


@pytest.mark.parametrize("scenario", ["normal", "switch", "property"])
def test_sta_chinese_text_styles_and_stop_on_changed_document(tmp_path, scenario):
    exe = _resolve_windows_powershell()
    if exe is None:
        pytest.skip("requires Windows PowerShell and OLE")
    plan = _plan(tmp_path)
    script = plan["script"].replace("[Runtime.InteropServices.Marshal]::GetActiveObject('AutoCAD.Application')", "$borrowed")
    assert "GetActiveObject(" not in script
    setup = r"""
$ErrorActionPreference = 'Stop'
$script:added = [Collections.ArrayList]::new()
$script:layer = [pscustomobject]@{Name='检修'; Color=0; Lineweight=0; Plottable=$true; Lock=$false}
$layers = New-Object psobject
$layers | Add-Member ScriptMethod Add { param($name) return $script:layer }
$styles = New-Object psobject
$styles | Add-Member ScriptMethod Add {
    param($name)
    if ($name -eq '工图' -or $name -eq 'Standard') { throw 'overwrote a style' }
    $newStyle = [pscustomobject]@{Name=$name; FontFile=''; Family=''}
    $newStyle | Add-Member ScriptMethod SetFont { param($family,$b,$i,$cs,$pf) $this.Family=$family }
    return $newStyle
}
$model = New-Object psobject
$model | Add-Member ScriptMethod AddText {
    param($text, $ins, $h)
    if ($text -ne '孔径 ⌀20 ±0.1' -or $ins -isnot [double[]]) { throw 'bad text or point' }
    $entity=[pscustomobject]@{Layer='0'; StyleName=''; ScaleFactor=1.0}
    $null=$script:added.Add($entity)
    if ($scenario -eq 'property') { $entity.psobject.Properties.Remove('Layer') }
    return $entity
}
$model | Add-Member ScriptMethod AddMText {
    param($ins, $w, $text)
    if ($text -ne '角度 30°\PΦ Ø ∅' -or $script:layer.Lock) { throw 'bad mtext or lock' }
    $entity=[pscustomobject]@{Layer='0'; StyleName=''; Height=0}
    $null=$script:added.Add($entity)
    return $entity
}
$current = [pscustomobject]@{Name='当前.dwg'; FullName='D:\工图\当前.dwg'; Layers=$layers; TextStyles=$styles; ModelSpace=$model}
$current | Add-Member ScriptMethod Regen {param($v)}
$borrowed = [pscustomobject]@{ActiveDocument=$current;Visible=$true}
$borrowed | Add-Member ScriptMethod ZoomExtents {
    if ($scenario -eq 'switch') { $this.ActiveDocument = [pscustomobject]@{Name='其他.dwg';FullName=''} }
}
$failed = ''
try {
"""
    checks = r"""
} catch { $failed=$_.Exception.Message }
if ($scenario -eq 'normal') {
    if ($failed -or $script:added.Count -ne 2 -or $script:layer.Plottable -or !$script:layer.Lock) { throw "wrong drawing: $failed" }
    if ($requireFont -and (!$script:added[0].StyleName -or $script:added[0].StyleName -ne $script:added[1].StyleName)) { throw 'style mismatch' }
} else {
    if (!$failed -or $script:added.Count -ne 1) { throw "unexpected failure state: $failed $($script:added.Count)" }
    if ($scenario -eq 'switch' -and $failed -notmatch 'Active CAD document changed') { throw $failed }
}
"""
    prefix = f"$scenario='{scenario}'\n$requireFont=$" + str(bool(plan["text_fonts"])).lower() + "\n"
    worker = tmp_path / "worker.ps1"
    worker.write_bytes((prefix + setup + script + checks).encode("utf-8-sig"))
    proc = subprocess.run(
        [str(exe), "-STA", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(worker)],
        capture_output=True, timeout=30, env=_minimal_powershell_env(tmp_path, ps_exe=exe),
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    stdout = proc.stdout.decode("utf-8", errors="replace")
    assert ("DONE" in stdout) == (scenario == "normal")
    assert ("STAGE 1/2 工图注记" in stdout) == (scenario != "property")
