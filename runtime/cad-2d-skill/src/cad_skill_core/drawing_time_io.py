"""Read actual on-disk CAD dates and prepare a new, header-only DXF candidate."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from .drawing_time import DrawingTime, cad_date, date_from_cad, format_duration

_FIELD = re.compile(
    rb"(?m)^ *9\r?\n(\$TDU?CREATE|\$TDU?UPDATE|\$TDINDWG)\r?\n *40\r?\n"
    rb" *([+\-0-9.eE]+) *(?=\r?$)"
)
_UTC_MARKERS = {"$TDUCREATE": "CREATED_BY_EZDXF", "$TDUUPDATE": "WRITTEN_BY_EZDXF"}


def _header(stream):
    # Only the HEADER section is changed. Preserve the original encoding, including
    # non-UTF-8 text, and leave all entity, block, table and XDATA bytes untouched.
    data = stream.read(1024 * 1024)
    if data.startswith(b"AutoCAD Binary DXF"):
        raise ValueError("请先导出 ASCII DXF 副本。")
    start = re.search(rb"(?m)^ *0\r?\nSECTION\r?\n *2\r?\nHEADER\r?$", data)
    end = re.search(rb"(?m)^ *0\r?\nENDSEC\r?$", data)
    if not start or not end or end.start() < start.end():
        raise ValueError("未找到完整的 DXF HEADER。")
    fields = {}
    for m in _FIELD.finditer(data, start.end(), end.start()):
        name = m[1].decode("ascii")
        if name in fields or not math.isfinite(float(m[2])):
            raise ValueError(f"DXF 时间字段重复或值无效 {name}")
        fields[name] = m
    return data, fields


def _matching_zone(wall: datetime, utc: datetime) -> bool:
    # The author's zone need not be the reader's zone.
    offset = wall - utc.replace(tzinfo=None)
    return abs(offset) <= timedelta(hours=14) and not offset % timedelta(minutes=1)


def _decode_dxf(h: dict[str, float]) -> DrawingTime:
    if "$TDUCREATE" in h and h["$TDUCREATE"] > 0:
        utc = date_from_cad(h["$TDUCREATE"]).replace(tzinfo=timezone.utc)
    elif h.get("$TDCREATE", 0) > 0:
        utc = date_from_cad(h["$TDCREATE"]).astimezone(timezone.utc)
    else:
        utc = None
    if h.get("$TDCREATE", 0) > 0 and h.get("$TDUCREATE", 0) > 0:
        wall = date_from_cad(h["$TDCREATE"])
        if not _matching_zone(wall, utc):
            raise ValueError("DXF 的本地时间与 UTC 记录不一致，请检查文件时区。")
    seconds = round(h["$TDINDWG"] * 86400) if "$TDINDWG" in h else None
    return DrawingTime(utc, seconds)


def _read_dxf(path: Path) -> DrawingTime:
    with path.open("rb") as stream:
        _, fields = _header(stream)
    return _decode_dxf({k: float(v[2]) for k, v in fields.items()})


def _recover_template_dates(source: Path, h: dict[str, float]) -> dict[str, tuple[float, str]]:
    """Recover only a demonstrably stale ezdxf template pair from author metadata."""
    if not all(h.get(k, 0) > 0 for k in ("$TDCREATE", "$TDUPDATE", *_UTC_MARKERS)):
        return {}
    if _matching_zone(date_from_cad(h["$TDCREATE"]), date_from_cad(h["$TDUCREATE"])):
        return {}
    from ezdxf import DXFError
    from ezdxf.sections.headervars import HEADER_VAR_MAP
    from .dxf_safety import read_dxf_private

    if any(h[key] != HEADER_VAR_MAP[key].default for key in _UTC_MARKERS):
        return {}
    # ezdxf resets TDCREATE on load. Use the original header for both local
    # wall times and the embedded, offset-aware markers for the UTC instants.
    stamps = {}
    walls = {}
    try:
        meta = read_dxf_private(source).ezdxf_metadata()
        for key, marker in _UTC_MARKERS.items():
            stamp = datetime.fromisoformat(meta.get(marker, "").partition(" @ ")[2])
            if stamp.tzinfo is None:
                return {}
            stamps[key] = stamp.astimezone(timezone.utc).replace(tzinfo=None, microsecond=0)
            walls[key] = date_from_cad(h[key.replace("TDU", "TD")])
    except (DXFError, ValueError, OverflowError):
        return {}
    if stamps["$TDUUPDATE"] < stamps["$TDUCREATE"] or walls["$TDUUPDATE"] < walls["$TDUCREATE"]:
        return {}
    # The authoring library samples the header and metadata clocks separately.
    # Permit a one-second tick only when the other pair proves the exact zone.
    exact = [k for k in stamps if _matching_zone(walls[k], stamps[k])]
    if not exact:
        return {}
    reference = exact[0]
    offset = walls[reference] - stamps[reference]
    recovered = {}
    for key, stamp in stamps.items():
        aligned = walls[key] - offset
        if abs(aligned - stamp) > timedelta(seconds=1):
            return {}
        evidence = _UTC_MARKERS[key]
        if aligned != stamp:
            evidence = f"{key.replace('TDU', 'TD')} + timezone from {_UTC_MARKERS[reference]}"
        recovered[key] = (cad_date(aligned), evidence)
    return recovered


def _read_dwg(path: Path) -> DrawingTime:
    # DXFOUT adds the current editing session. Read DWG values directly instead.
    from .cad_drivers._libredwg_plot import verified_cli
    from .cad_drivers.native_ops import _find_libredwg_cli, _minimal_cli_tool_env

    reader = _find_libredwg_cli("dwgread")
    if reader is None or reader.name.lower() != "dwgread.exe" or not verified_cli(reader):
        raise ValueError("核验 DWG 时间需要已验证的 LibreDWG 0.15 Win64 工具 dwgread.exe。请用整合包修复后重试。仍可核验 ASCII DXF。")
    with tempfile.TemporaryDirectory(prefix="cad-time-") as folder:
        tmp = Path(folder)
        # Isolate the tool and avoid passing a user-controlled command option.
        shutil.copyfile(path, tmp / "check.dwg")
        try:
            with (tmp / "data.json").open("wb") as output:
                subprocess.run(
                    [str(reader), "-O", "JSON", "check.dwg"], env=_minimal_cli_tool_env(tmp, reader),
                    cwd=tmp, stdout=output, stderr=subprocess.PIPE, timeout=90, check=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            if not verified_cli(reader):
                raise ValueError("DWG 时间读取工具或其依赖已变化")
            with (tmp / "data.json").open("rb") as stream:
                data = json.load(stream)
        except (subprocess.SubprocessError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("无法读取 DWG 时间，请检查文件是否完整。") from exc
    return _decode_dwg(data)


def _decode_dwg(data: dict) -> DrawingTime:
    header = data.get("HEADER", {})
    summary = data.get("SummaryInfo", {})
    # LibreDWG 0.15 may emit an empty SummaryInfo. AutoCAD TIME reads HEADER.
    # A populated and conflicting summary is a real discrepancy.
    if all(summary.get(k, [0, 0]) == [0, 0] for k in ("TDCREATE", "TDUPDATE", "TDINDWG")):
        summary = {}
    for key, other in (("TDUCREATE", "TDCREATE"), ("TDINDWG", "TDINDWG")):
        val = header.get(key)
        if (not isinstance(val, list) or len(val) != 2
                or not all(isinstance(v, int) and v >= 0 for v in val)
                or val[1] >= 86400000 or summary.get(other, val) != val):
            raise ValueError(f"DWG 时间字段缺失或头部与摘要不一致 {key}")
    day, millis = header["TDUCREATE"]
    utc = date_from_cad(day).replace(tzinfo=timezone.utc) + timedelta(seconds=millis // 1000)
    days, millis = header["TDINDWG"]
    return DrawingTime(utc, days * 86400 + millis // 1000)


def read_times(path: Path) -> DrawingTime:
    suffix = path.suffix.lower()
    if suffix == ".dwg":
        return _read_dwg(path)
    if suffix == ".dxf":
        return _read_dxf(path)
    raise ValueError("仅支持 .dwg 或 .dxf 图纸。")


def prepare_dxf(source: Path, target: Path, choice: DrawingTime,
                measured_dwg: Path | None = None, *, auto_time: bool = False) -> DrawingTime:
    expected, _ = prepare_checked_dxf(source, target, choice, measured_dwg, auto_time=auto_time)
    return expected


def prepare_checked_dxf(source: Path, target: Path, choice: DrawingTime,
                        measured_dwg: Path | None = None, *, auto_time: bool = False
                        ) -> tuple[DrawingTime, dict]:
    """Use a new file for each pass. Never change the source or overwrite output."""
    if any(p.suffix.lower() != ".dxf" for p in (source, target)):
        raise ValueError("写入时间需要 ASCII DXF 原件和新的 .dxf 输出路径。")
    if auto_time and choice != DrawingTime():
        raise ValueError("--auto-time 不能和自定义时间一起使用。")
    if measured_dwg is not None:
        if measured_dwg.suffix.lower() != ".dwg" or choice.duration_seconds is None:
            raise ValueError("校正需要上一轮转换的 DWG 和目标绘制时长。")
        prior = read_times(source).duration_seconds
        measured = read_times(measured_dwg).duration_seconds
        if prior is None or measured is None or measured < prior:
            raise ValueError("上一轮输入与输出计时不符，无法计算保存增量。")
        adjusted = choice.duration_seconds - (measured - prior)
        if adjusted < 0:
            raise ValueError("CAD 保存用时超过指定时长，当前方式无法精确达到该值。")
        choice = replace(choice, duration_seconds=adjusted)
    with source.open("rb") as src:
        data, fields = _header(src)
        original = {k: float(v[2]) for k, v in fields.items()}
        corrections = _recover_template_dates(source, original) if auto_time else {}
        updates = choice.header_values()
        updates.update({key: value for key, (value, _) in corrections.items()})
        if "$TDUCREATE" not in fields and b"AC1009" in data[:2048]:
            updates.pop("$TDUCREATE", None)
        for name, value in updates.items():
            if name not in fields:
                raise ValueError(f"DXF 头部缺少字段 {name}")
        candidate = _decode_dxf(original | updates)
        if corrections:
            choice = candidate
        for name in sorted(updates, key=lambda k: fields[k].start(2), reverse=True):
            a, b = fields[name].span(2)
            data = data[:a] + f"{updates[name]:.14f}".encode("ascii") + data[b:]
        # Only clean up after exclusive creation succeeds. Never unlink an
        # existing target (including the source itself) on FileExistsError.
        dst = target.open("xb")
        try:
            with dst:
                dst.write(data)
                shutil.copyfileobj(src, dst)
            report = check_times(target, choice)
            if report["mismatch"]:
                raise ValueError("新 DXF 的时间与目标值不一致。")
        except BaseException:
            target.unlink(missing_ok=True)
            raise
    if corrections:
        report["time_corrections"] = {key: evidence for key, (_, evidence) in corrections.items()}
    return choice, report


def check_times(path: Path, requested: DrawingTime) -> dict:
    actual = read_times(path)
    mismatch = []
    if requested.created_utc is not None and requested.created_utc != actual.created_utc:
        mismatch.append("created_at")
    if requested.duration_seconds is not None and requested.duration_seconds != actual.duration_seconds:
        mismatch.append("drawing_duration")
    stamp = actual.created_utc
    seconds = actual.duration_seconds
    return dict(status="mismatch" if mismatch else "ok", path=str(path),
                created_at=stamp.astimezone().isoformat() if stamp else None,
                created_utc=stamp.isoformat() if stamp else None,
                drawing_duration=format_duration(seconds) if seconds is not None else None,
                duration_seconds=seconds, mismatch=mismatch)
