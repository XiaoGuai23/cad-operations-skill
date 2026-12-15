"""Layer flag corrections apply only to private candidates from a supported encoder."""
import json
from pathlib import Path
import subprocess

import ezdxf
import pytest

from cad_skill_core.cad_drivers import _libredwg_plot as worker
from cad_skill_core.cad_drivers import libredwg


def test_select_only_explicit_nonplot_layers(tmp_path, monkeypatch):
    doc = ezdxf.new("R2018")
    doc.layers.add("OFF").off()
    doc.layers.add("FROZEN").freeze()
    doc.layers.add("LOCKED").lock()
    writer = tmp_path / "dxf2dwg.exe"
    probes = []
    monkeypatch.setattr(worker, "supported", lambda p: probes.append(p) or True)
    assert libredwg.nonplot_layers_for_writer(doc, writer) == ()
    assert probes == []  # Defpoints is built in.
    doc.layers.add("不出图", plot=False)
    doc.layers.get("0").dxf.plot = 0
    assert set(libredwg.nonplot_layers_for_writer(doc, writer)) == {"0", "不出图"}
    assert probes == [writer]
    monkeypatch.setattr(worker, "supported", lambda _: False)
    assert libredwg.nonplot_layers_for_writer(doc, writer) == ()


def test_unknown_layer_writer_is_not_loaded(tmp_path):
    writer = tmp_path / "dxf2dwg.exe"
    assert not worker.supported(writer)
    for name in worker._BUNDLE:
        (tmp_path / name).write_bytes(b"not the pinned release")
    assert not worker.supported(writer)


@pytest.mark.parametrize("failure", ["exit", "empty", "zero", "timeout", "ok", "existing"])
def test_worker_failure_never_publishes_the_unadjusted_dwg(tmp_path, monkeypatch, failure):
    writer = tmp_path / "dxf2dwg.exe"
    writer.write_bytes(b"test only")
    src = tmp_path / "原图.dxf"
    src.write_bytes(b"input")
    target = tmp_path / "candidate.dwg"
    if failure == "existing":
        target.write_bytes(b"preserved")
    calls = []

    def convert(args, **kw):
        assert kw["env"] == {"TEMP": str(tmp_path)}
        assert kw["timeout"] == 35
        calls.append(args)
        if args[0] == str(writer):
            assert Path(args[-1]) == src
            Path(args[args.index("-o") + 1]).write_bytes(b"before")
        else:
            assert "-I" in args and "-S" in args and "-B" in args
            assert json.loads(kw["input"]) == ["中文层", "X"]
            stage = Path(kw["cwd"])
            assert stage.parent == tmp_path and (stage / "input.dwg").read_bytes() == b"before"
            if failure == "timeout":
                raise subprocess.TimeoutExpired(args, 35)
            if failure != "empty":
                (stage / "output.dwg").write_bytes(b"" if failure == "zero" else b"checked")
            if failure == "exit":
                return subprocess.CompletedProcess(args, 1)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", convert)

    def encode():
        libredwg.encode_dwg(writer, src, target, env={"TEMP": str(tmp_path)}, timeout=35, nonplot=("中文层", "X"))

    if failure == "ok":
        encode()
        assert target.read_bytes() == b"checked"
    elif failure == "existing":
        with pytest.raises(FileExistsError):
            encode()
        assert target.read_bytes() == b"preserved"
    else:
        with pytest.raises(subprocess.TimeoutExpired if failure == "timeout" else ValueError):
            encode()
        assert not target.exists()
    assert len(calls) == 2 and src.read_bytes() == b"input"
    assert not list(tmp_path.glob("layer-plot-*"))


def _objects(monkeypatch, *, flag, duplicate=False, text="图签", original=False, other=112):
    layer = {"object": "LAYER", "name": "视口", "flag0": flag, "linewt": 3}
    payload = {
        "FILEHEADER": {"version": "AC1032", "thumbnail_address": 384 if original else 416},
        "R2004_Header": {"crc32": 1 if original else 2},
        "OBJECTS": [
            layer, {"object": "LAYER", "name": "轮廓", "flag0": other},
            {"entity": "TEXT", "text_value": text, "size": 7 if original else 9, "bitsize": 58},
        ],
    }
    if duplicate:
        payload["OBJECTS"].append(layer)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(
        a, 0, stdout=json.dumps(payload).encode("utf-8")))
    return worker._content(Path("tools"), "input.dwg", {"视口"}, original=original)


def test_only_requested_plot_bit_can_change(monkeypatch):
    expected = _objects(monkeypatch, flag=120, original=True)
    assert expected == _objects(monkeypatch, flag=104)
    assert expected != _objects(monkeypatch, flag=96)  # Lost lock bit.
    assert expected != _objects(monkeypatch, flag=104, text="图?")
    assert expected != _objects(monkeypatch, flag=104, other=96)
    with pytest.raises(ValueError, match="still prints"):
        _objects(monkeypatch, flag=120)
    with pytest.raises(ValueError, match="Duplicate"):
        _objects(monkeypatch, flag=104, duplicate=True)


def test_reader_comparison_does_not_lose_repeated_type_field():
    def read(x):
        return json.loads(x, object_pairs_hook=worker._fields)

    ref = read('{"object":"MLEADERSTYLE","type":506,"type":1}')
    assert ref != read('{"object":"MLEADERSTYLE","type":506,"type":0}')
    assert ref != read('{"object":"MLEADERSTYLE","type":666,"type":1}')
