"""Repeated values may share decoding work, never omit operators or positions."""
import json

import numpy as np
import pytest

from cad_skill_core.cad_drivers import delivery_evidence as de


@pytest.mark.parametrize("extra", [
    b" 0.005 1.125 m 1234.5 42 l S", b" 107 512 m -0.0 33.5 l S",
    b" 1.1 2.1 m 3.4 0.0 l S", b" 1 2 m 3 l S", b" 1.2.3 2 m 4 5 l S",
    b" " + b"9" * 500 + b" 2 m 4 5 l S",
])
def test_repeated_axes_have_identical_bounds_samples_and_operators(monkeypatch, extra):
    data = b"".join(f"{i % 47} {i % 35} m {i % 19}.125 {i % 7}.995 l S\n".encode("ascii")
                    for i in range(8700)) + extra
    optimized = de._fast_scan_pure_vector_stream(data)
    monkeypatch.setattr(de, "_repeat_axes", lambda *_: None)
    reference = de._fast_scan_pure_vector_stream(data)
    assert json.dumps(optimized) == json.dumps(reference)


def test_axis_cache_only_reduces_repeated_tail_numbers():
    tokens = [str(i % 23).encode() for i in range(48_000)]
    xs, ys = de._repeat_axes(tokens)
    assert list(xs[:1024]) == list(map(float, tokens[:2048:2]))
    assert list(ys[:1024]) == list(map(float, tokens[1:2048:2]))
    assert len(xs) == len(ys) == 1024 + 23
    assert de._repeat_axes(tokens[:-1]) is None
    assert de._repeat_axes(tokens * 12) is None
    assert de._repeat_axes([str(i).encode() for i in range(48_000)]) is None
    tokens[-1] = b"-0.00"
    assert de._repeat_axes(tokens) is None
    tokens[-1] = b"9" * 500
    assert not np.isfinite(de._repeat_axes(tokens)[1]).all()


def test_text_reuse_respects_font_switches_and_graphics_state(monkeypatch):
    a = (1, {65: "轴", 66: "B"})
    b = (1, {65: "孔", 66: "B"})
    calls = []
    decode = de._decode_bytes_with_cmap

    def observe(raw, cmap, **kwargs):
        calls.append((raw, cmap))
        return decode(raw, cmap, **kwargs)

    monkeypatch.setattr(de, "_decode_bytes_with_cmap", observe)
    raw = (b"BT /F1 10 Tf 1 0 0 1 10 10 Tm (A) Tj 1 0 0 1 20 30 Tm (A) Tj "
           b"q /F2 20 Tf 1 0 0 1 30 50 Tm (A) Tj [(A) -7 (B)] TJ "
           b"Q 1 0 0 1 50 60 Tm (A) Tj ET")
    runs, total, ops, _ = de._fast_scan_text_stream_runs(raw, {}, {b"/F1": a, b"/F2": b})
    assert [r["text"] for r in runs] == ["轴", "轴", "孔", "孔B", "轴"]
    assert [r["font_size_pt"] for r in runs] == [10, 10, 20, 20, 10]
    assert runs[0]["bbox_pt"] != runs[1]["bbox_pt"]
    assert total == 7 and ops["Tm"] == 4 and ops["Tj"] == 4 and ops["TJ"] == 1
    assert calls == [(b"A", a), (b"A", b), (b"B", b), (b"A", a)]


def test_hex_and_literal_decodes_are_distinct_and_long_operands_not_retained(monkeypatch):
    cmap = (1, {65: "轮"})
    observed = []
    original = de._decode_bytes_with_cmap

    def decode(raw, cmap, *, is_hex):
        observed.append((len(raw), is_hex))
        return original(raw, cmap, is_hex=is_hex)

    monkeypatch.setattr(de, "_decode_bytes_with_cmap", decode)
    raw = b"BT /S 12 Tf 1 0 0 1 10 10 Tm [(A) <41> (A) <41>] TJ " + (b"(" + b"A" * 260 + b") Tj ") * 2 + b"ET"
    runs, _, ops, _ = de._fast_scan_text_stream_runs(raw, {}, {b"/S": cmap})
    assert [item["text"] for item in runs] == ["轮" * 4, "轮" * 260, "轮" * 260]
    assert observed == [(1, False), (1, True), (260, False), (260, False)]
    assert ops["Tj"] == 2 and ops["TJ"] == 1
