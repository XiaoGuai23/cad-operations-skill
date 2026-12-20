"""Per-export drawing times. No defaults are stored between jobs."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from typing import Iterator

_SECONDS_PER_DAY = 86400
_DAY_OFFSET = 1721425
_AUTO = {"", "auto", "自动", "自动记录"}
_DATE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2})?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?"
)
_CLOCK = re.compile(r"([0-9]+):([0-5][0-9])(?::([0-5][0-9]))?")
_UNITS = re.compile(
    r"(?:([0-9]+)\s*(?:小时|时|h)\s*)?"
    r"(?:([0-9]+)\s*(?:分钟|分|m)\s*)?"
    r"(?:([0-9]+)\s*(?:秒钟|秒|s))?"
)


def parse_created_at(text: str | None) -> datetime | None:
    """Interpret a wall time in the host time zone unless an offset is supplied."""
    value = (text or "").strip()
    if value.lower() in _AUTO:
        return None
    try:
        if _DATE.fullmatch(value):
            stamp = datetime.fromisoformat(value)
            utc = stamp.astimezone(timezone.utc)
            local = utc.astimezone()
            if stamp.tzinfo is None and local.replace(tzinfo=None) != stamp:
                raise ValueError("nonexistent local time")
            return utc
    except (ValueError, OSError, OverflowError):
        pass
    raise ValueError("创建时间无效，请输入 YYYY-MM-DD HH:MM:SS，可带时区偏移，如 +08:00。")


def parse_duration(text: str | None) -> int | None:
    """Parse whole seconds. Hours may exceed 23. '0' is distinct from auto."""
    value = (text or "").strip().lower()
    if value in _AUTO:
        return None
    if value == "0":
        return 0
    if len(value) <= 64:
        match = _CLOCK.fullmatch(value) or _UNITS.fullmatch(value)
        if match:
            hours, minutes, seconds = (int(v or 0) for v in match.groups())
            total = 3600 * hours + 60 * minutes + seconds
            if total // _SECONDS_PER_DAY < 2**31:
                return total
    raise ValueError("绘制时长无效，请输入 时:分:秒 或带单位的时长，如 00:07:42、7分42秒。")


def _cad_days(seconds: int) -> float:
    # LibreDWG truncates fractions to integer milliseconds. A binary fraction
    # just below an exact second would display a second early in AutoCAD.
    # Stay within the same millisecond for both truncating and rounding readers.
    days, remainder = divmod(seconds, _SECONDS_PER_DAY)
    return days + (remainder + 0.0002) / _SECONDS_PER_DAY if remainder else float(days)


def cad_date(value: datetime) -> float:
    """CAD dates use an integer Julian day and a fraction measured from midnight."""
    sec = value.hour * 3600 + value.minute * 60 + value.second
    return value.toordinal() + _DAY_OFFSET + _cad_days(sec)


def date_from_cad(value: float) -> datetime:
    day = int(value)
    return datetime.fromordinal(day - _DAY_OFFSET) + timedelta(
        seconds=round((value - day) * _SECONDS_PER_DAY)
    )


def format_duration(total: int) -> str:
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"


@dataclass(frozen=True, slots=True)
class DrawingTime:
    created_utc: datetime | None = None
    duration_seconds: int | None = None

    @classmethod
    def parse(cls, created_at: str | None, drawing_duration: str | None) -> DrawingTime:
        return cls(parse_created_at(created_at), parse_duration(drawing_duration))

    def header_values(self) -> dict[str, float]:
        result = {}
        if self.created_utc is not None:
            result["$TDCREATE"] = cad_date(self.created_utc.astimezone())
            result["$TDUCREATE"] = cad_date(self.created_utc)
        if self.duration_seconds is not None:
            result["$TDINDWG"] = _cad_days(self.duration_seconds)
        return result


_CURRENT: ContextVar[DrawingTime] = ContextVar("cad_drawing_time", default=DrawingTime())


def current_drawing_time() -> DrawingTime:
    return _CURRENT.get()


@contextmanager
def drawing_time(
    *, created_at: str | None = None, drawing_duration: str | None = None
) -> Iterator[DrawingTime]:
    """Scope explicit values to one export, including its repair passes."""
    choice = DrawingTime.parse(created_at, drawing_duration)
    token = _CURRENT.set(choice)
    try:
        yield choice
    finally:
        _CURRENT.reset(token)
