"""The user chooses these values per delivery, never per save or per process."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import io
import json
import sys
import threading
from types import SimpleNamespace

import ezdxf
import pytest

from cad_skill_core import cli
from cad_skill_core.drawing_time import (
    DrawingTime, cad_date, current_drawing_time, drawing_time, parse_created_at, parse_duration,
)
from cad_skill_core.drawing_time_io import check_times, prepare_dxf, read_times
from cad_skill_core.dxf_metadata import save_dxf
from cad_skill_core.geometry.dxf_writer import save_dxf_deterministic

DATE = "2024-02-29 00:00:01+08:00"
EXPECTED = datetime(2024, 2, 28, 16, 0, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize("value,expected", [
    ("自动", None), ("", None), (None, None), ("0", 0), ("00:07:42", 462),
    ("7分42秒", 462), ("1小时 15分钟", 4500), ("90m", 5400), ("25:05:01", 90301),
    ("10h5m1s", 36301), ("34:01", 122460),
])
def test_duration(value, expected):
    assert parse_duration(value) == expected


@pytest.mark.parametrize("value", ["-5s", "2:75:20", "00:11:60", "76", "1e3", "9" * 76 + "h"])
def test_bad_duration(value):
    with pytest.raises(ValueError):
        parse_duration(value)


@pytest.mark.parametrize("value", ["2023-02-29 00:00:00", "2024-06-10", "2026-01-01 24:30",
                                    "2025-03-01 10:20+09:61", "tomorrow"])
def test_bad_date(value):
    with pytest.raises(ValueError):
        parse_created_at(value)


@pytest.mark.parametrize("version", ["R12", "R2013", "R2018"])
def test_round_trip_and_second_save(tmp_path, version):
    assert parse_created_at(DATE) == EXPECTED
    doc = ezdxf.new(version)
    doc.modelspace().add_circle((7, 8), 9)
    with drawing_time(created_at=DATE, drawing_duration="25:05:01") as target:
        for i in range(2):
            p = tmp_path / f"stage{i}.dxf"
            save_dxf(doc, p)
            assert read_times(p) == target
            assert b"EZDXF" not in p.read_bytes().upper()
            doc = ezdxf.readfile(p)
            assert doc.modelspace()[0].dxf.radius == 9
    assert current_drawing_time() == DrawingTime()


def test_omitted_values_preserve_existing_history(tmp_path):
    p = tmp_path / "a.dxf"
    q = tmp_path / "b.dxf"
    with drawing_time(created_at=DATE, drawing_duration="2h"):
        save_dxf_deterministic(ezdxf.new(), p)
    with drawing_time(drawing_duration="0"):
        save_dxf_deterministic(ezdxf.readfile(p), q)
    assert read_times(q) == DrawingTime(EXPECTED, 0)
    with drawing_time(created_at="2025-02-18 12:00:00Z") as chosen:
        save_dxf_deterministic(ezdxf.readfile(p), q)
    assert read_times(q) == DrawingTime(chosen.created_utc, 7200)
    assert read_times(p) == DrawingTime(EXPECTED, 7200)


@pytest.mark.parametrize("offset_minutes", [-210, 0, 345, 480, 840])
def test_foreign_wall_clock_does_not_override_utc(tmp_path, offset_minutes):
    p = tmp_path / "export.dxf"
    wall_clock = EXPECTED + timedelta(minutes=offset_minutes)
    p.write_text(
        f"0\nSECTION\n2\nHEADER\n9\n$TDCREATE\n40\n{cad_date(wall_clock)}\n"
        f"9\n$TDUCREATE\n40\n{cad_date(EXPECTED)}\n0\nENDSEC\n0\nEOF\n",
        encoding="ascii",
    )
    assert read_times(p) == DrawingTime(EXPECTED, None)


def test_reject_inconsistent_header_dates(tmp_path):
    p = tmp_path / "corrupt.dxf"
    p.write_text(
        "0\nSECTION\n2\nHEADER\n9\n$TDCREATE\n40\n2460000\n"
        "9\n$TDUCREATE\n40\n2460005\n0\nENDSEC\n0\nEOF\n",
        encoding="ascii",
    )
    with pytest.raises(ValueError, match="UTC"):
        read_times(p)


def test_reader_does_not_run_an_unverified_dwg_tool(monkeypatch, tmp_path):
    from cad_skill_core.cad_drivers import native_ops

    monkeypatch.setattr(native_ops, "_find_libredwg_cli", lambda _: tmp_path / "dxf2dwg.exe")
    with pytest.raises(ValueError, match="Win64"):
        read_times(tmp_path / "unknown.dwg")


def test_no_cross_job_defaults_on_error_or_concurrent_jobs(tmp_path):
    barrier = threading.Barrier(2)
    def job(n):
        out = tmp_path / f"{n}.dxf"
        with drawing_time(drawing_duration=f"{n}s"):
            with pytest.raises(RuntimeError):
                with drawing_time(drawing_duration="0"):
                    raise RuntimeError("cancelled")
            barrier.wait(timeout=15)
            save_dxf(ezdxf.new(), out)
        assert current_drawing_time() == DrawingTime()
        return read_times(out).duration_seconds
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(job, [25, 36])) == [25, 36]


def test_explicit_delivery_time_overrides_build_clock_for_one_job(tmp_path, monkeypatch):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1704067200")
    with drawing_time(created_at=DATE, drawing_duration="01:15:00") as requested:
        save_dxf(ezdxf.new("R2018"), tmp_path / "custom.dxf")
    save_dxf(ezdxf.new("R2018"), tmp_path / "next.dxf")
    assert read_times(tmp_path / "custom.dxf") == requested
    assert read_times(tmp_path / "next.dxf").created_utc == datetime(2024, 1, 1, tzinfo=timezone.utc)


class Tty(io.StringIO):
    def isatty(self):
        return True


def _invoke(monkeypatch, command, answers):
    err = Tty()
    monkeypatch.setattr(sys, "argv", ["cad-skill", *command])
    monkeypatch.setattr(sys, "stdin", Tty(answers))
    monkeypatch.setattr(sys, "stderr", err)
    return cli.main(), err.getvalue()


def test_interactive_retries_and_reprompts(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "_dispatch", lambda args: calls.append(current_drawing_time()) or 0)
    rc, text = _invoke(monkeypatch, ["generate", "one"], f"bad\n{DATE}\n-2s\n7分42秒\n")
    assert rc == 0 and "创建时间无效" in text and "绘制时长无效" in text
    assert calls == [DrawingTime(EXPECTED, 462)]
    rc, text = _invoke(monkeypatch, ["generate", "two"], "\n\n")
    assert rc == 0 and text.count("本次图纸时间") == 1
    assert calls[-1] == DrawingTime()
    for value in ("q\n", "", "\n取消\n"):
        assert _invoke(monkeypatch, ["run", "stop"], value)[0] == 2
    assert len(calls) == 2


@pytest.mark.parametrize("args", [
    ["generate", "task", "--json"], ["run", "task", "--auto-time"],
    ["run", "task", "--drawing-duration", "0"], ["inspect", "task"],
    ["revise", "a", "b", "--out", "c", "--dry-run"],
    ["generate-wwtp", "--mode", "lp-inverts"],
    ["enterprise-pack", "inspect", "--pack", "p"], ["bridge-suite", "--calc-only"],
    ["inventory", "a.dxf"], ["mcp-stdio"],
])
def test_no_read_on_unattended_or_read_only_calls(monkeypatch, args):
    monkeypatch.setattr(cli, "_dispatch", lambda args: 0)
    assert _invoke(monkeypatch, args, "") == (0, "")


def test_invalid_args_fail_before_output(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_dispatch", lambda args: pytest.fail("unexpected drawing"))
    for args in (["--drawing-duration", "-1"], ["--created-at", "bad"],
                 ["--drawing-duration", "00:00:00", "--auto-time"]):
        assert cli.main(["generate", ".", "--json", *args]) == 2
        assert json.loads(capsys.readouterr().err)["status"] == "error"


def test_header_only_candidate_and_readback(tmp_path, capsys):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    doc = ezdxf.new()
    doc.modelspace().add_text("time $TDCREATE")
    save_dxf(doc, a)
    original = a.read_bytes()
    assert cli.main(["drawing-time", str(a), "--out", str(b), "--created-at", DATE,
                     "--drawing-duration", "7分42秒", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["duration_seconds"] == 462
    assert a.read_bytes() == original
    assert b.read_bytes().split(b"ENDSEC", 1)[1] == original.split(b"ENDSEC", 1)[1]
    assert read_times(b) == DrawingTime(EXPECTED, 462)
    assert cli.main(["drawing-time", str(b), "--drawing-duration", "463s", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["mismatch"] == ["drawing_duration"]
    with pytest.raises(FileExistsError):
        prepare_dxf(a, b, DrawingTime())
    with pytest.raises(FileExistsError):
        prepare_dxf(a, a, DrawingTime())


@pytest.fixture
def template_dates(tmp_path, monkeypatch):
    """Raw ezdxf export with a foreign local clock and template UTC values."""
    path = tmp_path / "template.dxf"
    doc = ezdxf.new("R2018")
    doc.modelspace().add_text("leave $TDUCREATE alone")
    doc.modelspace().add_circle((10, 10), 5)
    update = doc._update_metadata

    def save_at_known_times():
        update()
        local = EXPECTED + timedelta(minutes=345)
        doc.header["$TDCREATE"] = cad_date(local)
        doc.header["$TDUPDATE"] = cad_date(local + timedelta(hours=1))
        doc.header["$TDINDWG"] = 0.25
        meta = doc.ezdxf_metadata()
        meta["CREATED_BY_EZDXF"] = "1.4.4 @ 2024-02-28T16:00:01.008000+00:00"
        meta["WRITTEN_BY_EZDXF"] = "1.4.4 @ 2024-02-28T17:00:01.700000+00:00"

    monkeypatch.setattr(doc, "_update_metadata", save_at_known_times)
    doc.saveas(path)
    return path


def test_auto_time_repairs_only_confirmed_template_utc_fields(template_dates, tmp_path, capsys):
    src, out = template_dates, tmp_path / "timed.dxf"
    original = src.read_bytes()
    assert cli.main(["drawing-time", str(src), "--out", str(out), "--auto-time", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["time_corrections"] == {
        "$TDUCREATE": "CREATED_BY_EZDXF", "$TDUUPDATE": "WRITTEN_BY_EZDXF",
    }
    assert result["status"] == "ok" and result["mismatch"] == []
    assert result["created_utc"] == EXPECTED.isoformat()
    assert read_times(out) == DrawingTime(EXPECTED, 21600)
    assert src.read_bytes() == original
    before, after = original.splitlines(keepends=True), out.read_bytes().splitlines(keepends=True)
    assert len(before) == len(after)
    changes = {before[i - 2].strip(): float(b) for i, (a, b) in enumerate(zip(before, after)) if a != b}
    assert changes == {
        b"$TDUCREATE": cad_date(EXPECTED),
        b"$TDUUPDATE": cad_date(EXPECTED + timedelta(hours=1)),
    }
    second = tmp_path / "verified.dxf"
    assert cli.main(["drawing-time", str(out), "--out", str(second), "--auto-time", "--json"]) == 0
    assert not json.loads(capsys.readouterr().out).get("time_corrections")
    assert second.read_bytes() == out.read_bytes()


def test_template_one_second_tick_uses_the_other_verified_clock(template_dates, tmp_path, capsys):
    raw = template_dates.read_bytes().replace(b"16:00:01.008000", b"16:00:00.800000")
    template_dates.write_bytes(raw)
    out = tmp_path / "timed.dxf"
    assert cli.main(["drawing-time", str(template_dates), "--out", str(out), "--auto-time", "--json"]) == 0
    evidence = json.loads(capsys.readouterr().out)["time_corrections"]["$TDUCREATE"]
    assert "$TDCREATE" in evidence and "WRITTEN_BY_EZDXF" in evidence
    assert read_times(out) == DrawingTime(EXPECTED, 21600)
    assert template_dates.read_bytes() == raw


@pytest.mark.parametrize("options", [[], ["--auto-time"], ["--out"], ["--drawing-duration", "1h", "--out"]])
def test_stale_dates_need_explicit_auto_time_and_a_new_copy(template_dates, tmp_path, capsys, options):
    out = tmp_path / "failed.dxf"
    original = template_dates.read_bytes()
    args = [*options, str(out)] if "--out" in options else options
    assert cli.main(["drawing-time", str(template_dates), "--json", *args]) == 2
    assert "UTC" in json.loads(capsys.readouterr().err)["error"]
    assert not out.exists() and template_dates.read_bytes() == original


@pytest.mark.parametrize("old,new", [
    (b"2024-02-28T16:00:01", b"2024-02-28T16:00:03"),
    (b"2024-02-28T16:00:01", b"2024-02-28T16:01:01"),
    (b"WRITTEN_BY_EZDXF", b"MISSING_BY_EZDXF"),
    (b"2458532.153996898", b"2458534.153996898"),
])
def test_auto_time_refuses_unconfirmed_dates(template_dates, tmp_path, capsys, old, new):
    original = template_dates.read_bytes()
    assert old in original
    template_dates.write_bytes(original.replace(old, new))
    out = tmp_path / "failed.dxf"
    assert cli.main(["drawing-time", str(template_dates), "--out", str(out), "--auto-time", "--json"]) == 2
    assert "UTC" in json.loads(capsys.readouterr().err)["error"]
    assert not out.exists()


def test_failed_copy_does_not_leave_a_candidate_or_overwrite_an_existing_file(tmp_path, monkeypatch):
    src, out = tmp_path / "a.dxf", tmp_path / "b.dxf"
    save_dxf(ezdxf.new(), src)
    original = src.read_bytes()

    def fail(*args):
        raise OSError("write failed")

    monkeypatch.setattr("cad_skill_core.drawing_time_io.shutil.copyfileobj", fail)
    with pytest.raises(OSError, match="write failed"):
        prepare_dxf(src, out, DrawingTime())
    assert not out.exists()
    out.write_bytes(b"existing")
    with pytest.raises(FileExistsError):
        prepare_dxf(src, out, DrawingTime())
    assert out.read_bytes() == b"existing" and src.read_bytes() == original


def test_failed_readback_removes_only_the_new_candidate(tmp_path, monkeypatch):
    src, out = tmp_path / "a.dxf", tmp_path / "b.dxf"
    save_dxf(ezdxf.new(), src)
    original = src.read_bytes()

    def mismatch(path, requested):
        assert path == out and out.is_file()
        return {"mismatch": ["created_at"]}

    monkeypatch.setattr("cad_skill_core.drawing_time_io.check_times", mismatch)
    with pytest.raises(ValueError, match="不一致"):
        prepare_dxf(src, out, DrawingTime(EXPECTED, 1))
    assert not out.exists() and src.read_bytes() == original


def test_generated_sheet_keeps_author_times_and_respects_custom_values(template_dates, tmp_path, monkeypatch):
    from cad_skill_core import cad_cn

    monkeypatch.delenv("SOURCE_DATE_EPOCH", raising=False)
    original = template_dates.read_bytes()
    args = SimpleNamespace(input=template_dates, out=tmp_path / "sheet", generated=True,
                           dwg=False, frame=None, minimum=0, require=[])
    report = cad_cn.run(args)
    assert not report["errors"]
    assert report["source_time_corrections"]["$TDUCREATE"] == "CREATED_BY_EZDXF"
    assert read_times(args.out / "sheet.dxf") == DrawingTime(EXPECTED, 21600)
    args.out = tmp_path / "custom"
    with drawing_time(created_at="2023-01-01 11:23:00Z", drawing_duration="7分42秒") as requested:
        assert not cad_cn.run(args)["errors"]
    assert read_times(args.out / "sheet.dxf") == requested
    args.out = tmp_path / "duration"
    with drawing_time(drawing_duration="25:05:01"):
        assert not cad_cn.run(args)["errors"]
    assert read_times(args.out / "sheet.dxf") == DrawingTime(EXPECTED, 90301)
    assert template_dates.read_bytes() == original


def test_unconfirmed_sheet_times_require_review_without_guessing(template_dates, tmp_path, monkeypatch):
    from cad_skill_core import cad_cn

    monkeypatch.delenv("SOURCE_DATE_EPOCH", raising=False)
    original = template_dates.read_bytes().replace(b"CREATED_BY_EZDXF", b"MISSING_BY_EZDXF")
    template_dates.write_bytes(original)
    args = SimpleNamespace(input=template_dates, out=tmp_path / "sheet", generated=True,
                           dwg=False, frame=None, minimum=0, require=[])
    report = cad_cn.run(args)
    assert report["status"] == "review" and "source_time_corrections" not in report
    assert any("时间无法核实" in item for item in report["pending"])
    with pytest.raises(ValueError, match="UTC"):
        read_times(args.out / "sheet.dxf")
    assert template_dates.read_bytes() == original


def test_writing_dwg_uses_time_checked_copy_but_audit_does_not(template_dates, tmp_path, monkeypatch):
    from cad_skill_core import cad_cn

    args = SimpleNamespace(input=template_dates, out=None, generated=False,
                           dwg=False, frame=None, minimum=0, require=[])
    original = template_dates.read_bytes()
    assert "source_time_corrections" not in cad_cn.run(args)
    converted = []

    def inspect_input(source, folder, *, libredwg_only):
        assert source != template_dates and libredwg_only
        converted.append(read_times(source))
        return {"status": "failed", "message_zh": "conversion stopped by test"}

    monkeypatch.setattr(cad_cn, "convert_dxf_to_dwg_verified", inspect_input)
    args.out, args.dwg = tmp_path / "dwg", True
    result = cad_cn.run(args)
    assert result["errors"] == ["conversion stopped by test"]
    assert converted == [DrawingTime(EXPECTED, 21600)]
    assert not (args.out / "sheet.dwg").exists()
    assert template_dates.read_bytes() == original


def test_converter_overhead_is_measured_not_assumed(tmp_path, monkeypatch):
    a, b = tmp_path / "a.dxf", tmp_path / "b.dxf"
    with drawing_time(created_at=DATE, drawing_duration="462s") as target:
        save_dxf(ezdxf.new(), a)
    monkeypatch.setattr("cad_skill_core.drawing_time_io._read_dwg",
                        lambda p: DrawingTime(EXPECTED, 465))
    assert check_times(tmp_path / "a.dwg", target)["mismatch"] == ["drawing_duration"]
    adjusted = prepare_dxf(a, b, target, tmp_path / "a.dwg")
    assert read_times(b) == adjusted == DrawingTime(EXPECTED, 459)
    with pytest.raises(ValueError):
        prepare_dxf(a, tmp_path / "c.dxf", DrawingTime(EXPECTED, 1), tmp_path / "a.dwg")
    assert not (tmp_path / "c.dxf").exists()


def test_empty_summary_uses_header_but_conflicting_dates_fail():
    from cad_skill_core.drawing_time_io import _decode_dwg

    header = {"TDUCREATE": [2460370, 23136000], "TDINDWG": [1, 4062000]}
    summary = {"TDCREATE": [0, 0], "TDINDWG": [0, 0], "TDUPDATE": [0, 0]}
    data = {"HEADER": header, "SummaryInfo": summary}
    assert _decode_dwg(data) == DrawingTime.parse("2024-02-29 06:25:36Z", "25:07:42")
    summary["TDCREATE"] = [2460370, 23135000]
    with pytest.raises(ValueError):
        _decode_dwg(data)


@pytest.mark.parametrize(("date", "duration"), [
    ("2024-02-29 14:25:36+08:00", "25:07:42"),
    ("2025-01-01 00:00:00Z", "0"), ("2023-11-14 08:10:57", "7分42秒"),
    ("2024-08-21 00:00:01Z", "1s"),
])
def test_millisecond_truncation_on_export(date, duration):
    target = DrawingTime.parse(date, duration)
    values = target.header_values()
    for name, expected in (("$TDUCREATE", target.created_utc),
                           ("$TDCREATE", target.created_utc.astimezone())):
        day = float(f"{values[name]:.14f}")
        assert int((day - int(day)) * 86400000) == (
            expected.hour * 3600 + expected.minute * 60 + expected.second
        ) * 1000
    elapsed = float(f"{values['$TDINDWG']:.14f}")
    assert int(elapsed * 86400000) == target.duration_seconds * 1000
