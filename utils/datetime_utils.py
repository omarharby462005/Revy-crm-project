from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo


CAIRO = ZoneInfo("Africa/Cairo")


ACTION_OVERDUE_AFTER = timedelta(hours=1)


def utc_now() -> datetime:
    return datetime.now(UTC)


def to_utc_storage(value: datetime) -> datetime:
    """Convert an aware timestamp to a naive UTC value for MySQL DATETIME."""
    if value.utcoffset() is None:
        raise ValueError("Expected a timestamp with a UTC offset")
    return value.astimezone(UTC).replace(tzinfo=None)


def from_utc_storage(value: datetime) -> datetime:
    """Convert a naive UTC value read from MySQL to an aware Cairo timestamp."""
    if value.tzinfo is not None:
        raise ValueError("Expected a naive UTC database timestamp")
    return value.replace(tzinfo=UTC).astimezone(CAIRO)


def cairo_day_start(day: date) -> datetime:
    """Return the UTC storage boundary of a Cairo date, including midnight gaps."""
    return to_utc_storage(datetime.combine(day, time.min, CAIRO))


def cairo_wall_time(value: datetime) -> datetime:
    """Interpret naive Cairo input and reject DST gaps and repeated times."""
    if value.tzinfo is not None:
        raise ValueError("Expected a naive Cairo wall time")

    first = value.replace(tzinfo=CAIRO, fold=0)
    second = value.replace(tzinfo=CAIRO, fold=1)
    if first.astimezone(UTC).astimezone(CAIRO).replace(tzinfo=None) != value:
        raise ValueError("This Cairo wall time does not exist")
    if first.utcoffset() != second.utcoffset():
        raise ValueError("This Cairo wall time is ambiguous")
    return first
