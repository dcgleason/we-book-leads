"""One place for 'now', so the whole flow can be replayed on a simulated clock (WBL_NOW)."""
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from wbl import config

ET = ZoneInfo(config.TZ)


def now() -> datetime:
    """Current time, timezone-aware in Eastern. WBL_NOW (ISO, Eastern if no offset) overrides it."""
    override = os.environ.get("WBL_NOW")
    if override:
        dt = datetime.fromisoformat(override)
        return dt.replace(tzinfo=ET) if dt.tzinfo is None else dt.astimezone(ET)
    return datetime.now(timezone.utc).astimezone(ET)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt.replace(tzinfo=ET) if dt.tzinfo is None else dt.astimezone(ET)


def in_send_window(dt: datetime) -> bool:
    dt = dt.astimezone(ET)
    if dt.weekday() == config.NO_SEND_WEEKDAY:
        return False
    return config.SEND_WINDOW_START_HOUR <= dt.hour < config.SEND_WINDOW_END_HOUR


def next_window_open(dt: datetime) -> datetime:
    """The earliest moment at or after dt that is inside the send window."""
    dt = dt.astimezone(ET)
    if in_send_window(dt):
        return dt
    candidate = dt
    if dt.hour >= config.SEND_WINDOW_END_HOUR or dt.weekday() == config.NO_SEND_WEEKDAY:
        candidate = (dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    candidate = candidate.replace(hour=config.SEND_WINDOW_START_HOUR, minute=0, second=0, microsecond=0)
    while candidate.weekday() == config.NO_SEND_WEEKDAY:
        candidate += timedelta(days=1)
    return candidate


def et_date(dt: datetime) -> str:
    return dt.astimezone(ET).date().isoformat()


def slot_label(start: datetime, end: datetime) -> str:
    s, e = start.astimezone(ET), end.astimezone(ET)

    def hm(d):
        return d.strftime("%I:%M %p").lstrip("0").replace(":00 ", " ")

    return f"{s.strftime('%a %b')} {s.day}, {hm(s)}-{hm(e)}"
