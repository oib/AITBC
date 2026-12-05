"""
Time utilities for AITBC
Provides timestamp helpers, duration helpers, timezone handling, and deadline calculations
"""

import math
import random
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from aitbc.aitbc_logging import get_logger

logger = get_logger(__name__)


def get_utc_now() -> datetime:
    """Get current UTC datetime"""
    return datetime.now(UTC)


def get_timestamp_utc() -> float:
    """Get current UTC timestamp"""
    return time.time()


def format_iso8601(dt: datetime | None = None) -> str:
    """Format datetime as ISO 8601 string in UTC"""
    if dt is None:
        dt = get_utc_now()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.isoformat()


def parse_iso8601(iso_string: str) -> datetime:
    """Parse ISO 8601 string to datetime"""
    dt = datetime.fromisoformat(iso_string)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def timestamp_to_iso(timestamp: float) -> str:
    """Convert timestamp to ISO 8601 string"""
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


def iso_to_timestamp(iso_string: str) -> float:
    """Convert ISO 8601 string to timestamp"""
    dt = parse_iso8601(iso_string)
    return dt.timestamp()


def format_duration(seconds: int | float) -> str:
    """Format duration in seconds to human-readable string"""
    if seconds < 60:
        return f"{int(seconds)}s"
    elif seconds < 3600:
        minutes = int(seconds / 60)
        return f"{minutes}m"
    elif seconds < 86400:
        hours = int(seconds / 3600)
        return f"{hours}h"
    else:
        days = int(seconds / 86400)
        return f"{days}d"


def format_duration_precise(seconds: int | float) -> str:
    """Format duration with precise breakdown"""
    days = int(seconds // 86400)
    hours = int((seconds % 86400) // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)

    parts = []
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0:
        parts.append(f"{minutes}m")
    if secs > 0 or not parts:
        parts.append(f"{secs}s")

    return " ".join(parts)


def parse_duration(duration_str: str) -> float:
    """Parse duration string to seconds"""
    duration_str = duration_str.strip().lower()

    if duration_str.endswith("s"):
        return float(duration_str[:-1])
    elif duration_str.endswith("m"):
        return float(duration_str[:-1]) * 60
    elif duration_str.endswith("h"):
        return float(duration_str[:-1]) * 3600
    elif duration_str.endswith("d"):
        return float(duration_str[:-1]) * 86400
    else:
        return float(duration_str)


def add_duration(dt: datetime, duration: str | timedelta) -> datetime:
    """Add duration to datetime"""
    if isinstance(duration, str):
        duration = timedelta(seconds=parse_duration(duration))
    return dt + duration


def subtract_duration(dt: datetime, duration: str | timedelta) -> datetime:
    """Subtract duration from datetime"""
    if isinstance(duration, str):
        duration = timedelta(seconds=parse_duration(duration))
    return dt - duration


def _as_utc(dt: datetime) -> datetime:
    """Return ``dt`` as an aware UTC datetime.

    Naive datetimes are interpreted as UTC, matching the module convention
    used by ``format_iso8601``/``parse_iso8601``/``to_timezone``. This keeps
    comparison helpers from raising ``TypeError`` on naive inputs (e.g. a
    ``DateTime`` column loaded from SQLite).
    """
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def get_time_until(dt: datetime) -> timedelta:
    """Get time until a future datetime"""
    now = get_utc_now()
    return _as_utc(dt) - now


def get_time_since(dt: datetime) -> timedelta:
    """Get time since a past datetime"""
    now = get_utc_now()
    return now - _as_utc(dt)


def calculate_deadline(duration: str | timedelta, from_dt: datetime | None = None) -> datetime:
    """Calculate deadline from duration"""
    if from_dt is None:
        from_dt = get_utc_now()
    return add_duration(from_dt, duration)


def is_deadline_passed(deadline: datetime) -> bool:
    """Check if deadline has passed"""
    return get_utc_now() >= _as_utc(deadline)


def get_deadline_remaining(deadline: datetime) -> float:
    """Get remaining seconds until deadline"""
    delta = _as_utc(deadline) - get_utc_now()
    return max(0, delta.total_seconds())


def format_time_ago(dt: datetime) -> str:
    """Format datetime as "time ago" string"""
    delta = get_time_since(dt)
    seconds = delta.total_seconds()

    if seconds < 60:
        return "just now"
    elif seconds < 3600:
        minutes = int(seconds / 60)
        return f"{minutes} minute{'s' if minutes > 1 else ''} ago"
    elif seconds < 86400:
        hours = int(seconds / 3600)
        return f"{hours} hour{'s' if hours > 1 else ''} ago"
    elif seconds < 604800:
        days = int(seconds / 86400)
        return f"{days} day{'s' if days > 1 else ''} ago"
    else:
        weeks = int(seconds / 604800)
        return f"{weeks} week{'s' if weeks > 1 else ''} ago"


def format_time_in(dt: datetime) -> str:
    """Format datetime as "time in" string"""
    delta = get_time_until(dt)
    seconds = delta.total_seconds()

    if seconds < 0:
        return format_time_ago(dt)

    if seconds < 60:
        return "in a moment"
    elif seconds < 3600:
        minutes = int(seconds / 60)
        return f"in {minutes} minute{'s' if minutes > 1 else ''}"
    elif seconds < 86400:
        hours = int(seconds / 3600)
        return f"in {hours} hour{'s' if hours > 1 else ''}"
    elif seconds < 604800:
        days = int(seconds / 86400)
        return f"in {days} day{'s' if days > 1 else ''}"
    else:
        weeks = int(seconds / 604800)
        return f"in {weeks} week{'s' if weeks > 1 else ''}"


def to_timezone(dt: datetime, tz_name: str) -> datetime:
    """Convert datetime to specific timezone"""
    try:
        import pytz

        tz = pytz.timezone(tz_name)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(tz)
    except ImportError:
        raise ImportError("pytz is required for timezone conversion. Install with: pip install pytz") from None
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError) as e:
        raise ValueError(f"Failed to convert timezone: {e}") from e


def get_timezone_offset(tz_name: str) -> timedelta:
    """Get timezone offset from UTC"""
    try:
        import pytz

        tz = pytz.timezone(tz_name)
        now = datetime.now(UTC)
        offset = tz.utcoffset(now)
        return offset if offset else timedelta(0)
    except ImportError:
        raise ImportError("pytz is required for timezone operations. Install with: pip install pytz") from None


def is_business_hours(dt: datetime | None = None, start_hour: int = 9, end_hour: int = 17, timezone: str = "UTC") -> bool:
    """Check if datetime is within business hours"""
    if dt is None:
        dt = get_utc_now()

    try:
        import pytz

        tz = pytz.timezone(timezone)
        dt_local = dt.astimezone(tz)
        return start_hour <= dt_local.hour < end_hour
    except ImportError:
        raise ImportError("pytz is required for business hours check. Install with: pip install pytz") from None


def get_start_of_day(dt: datetime | None = None) -> datetime:
    """Get start of day (00:00:00) for given datetime"""
    if dt is None:
        dt = get_utc_now()
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


def get_end_of_day(dt: datetime | None = None) -> datetime:
    """Get end of day (23:59:59) for given datetime"""
    if dt is None:
        dt = get_utc_now()
    return dt.replace(hour=23, minute=59, second=59, microsecond=999999)


def get_start_of_week(dt: datetime | None = None) -> datetime:
    """Get start of week (Monday 00:00:00) for given datetime"""
    if dt is None:
        dt = get_utc_now()
    monday = dt - timedelta(days=dt.weekday())
    return get_start_of_day(monday)


def get_end_of_week(dt: datetime | None = None) -> datetime:
    """Get end of week (Sunday 23:59:59.999999) for given datetime"""
    if dt is None:
        dt = get_utc_now()
    sunday = dt + timedelta(days=(6 - dt.weekday()))
    return get_end_of_day(sunday)


def get_start_of_month(dt: datetime | None = None) -> datetime:
    """Get start of month for given datetime"""
    if dt is None:
        dt = get_utc_now()
    return dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def get_end_of_month(dt: datetime | None = None) -> datetime:
    """Get end of month for given datetime"""
    if dt is None:
        dt = get_utc_now()
    next_month = dt.replace(year=dt.year + 1, month=1, day=1) if dt.month == 12 else dt.replace(month=dt.month + 1, day=1)
    return next_month - timedelta(seconds=1)


def sleep_until(dt: datetime) -> None:
    """Sleep until a specific datetime"""
    now = get_utc_now()
    target = _as_utc(dt)
    if target > now:
        sleep_seconds = (target - now).total_seconds()
        time.sleep(sleep_seconds)


def retry_until_deadline(func: Callable[[], bool], deadline: datetime, interval: float = 1.0) -> bool:
    """Retry a function until deadline is reached"""
    while not is_deadline_passed(deadline):
        try:
            result = func()
            if result:
                return True
        # func is a caller-supplied callable; the retry loop must retry on any failure
        except Exception as e:  # noqa: BLE001
            logger.warning("retry_until_deadline: function failed, retrying: %s", e)
        time.sleep(interval)
    return False


class Timer:
    """Simple timer context manager for measuring execution time"""

    def __init__(self) -> None:
        """Initialize timer"""
        self.start_time: float | None = None
        self.end_time: float | None = None
        self.elapsed: float | None = None

    def __enter__(self) -> "Timer":
        """Start timer"""
        self.start_time = time.time()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Stop timer"""
        self.end_time = time.time()
        if self.start_time is not None:
            self.elapsed = self.end_time - self.start_time

    def get_elapsed(self) -> float | None:
        """Get elapsed time in seconds"""
        if self.elapsed is not None:
            return self.elapsed
        elif self.start_time is not None:
            return time.time() - self.start_time
        return None


class ExponentialBackoff:
    """Stateful exponential backoff with jitter for long-running retry loops.

    Unlike ``aitbc.network.retry_policy.RetryPolicy`` (which bounds a single
    request's attempts), this helper is for daemon reconnect/poll loops that
    must keep running while a remote peer is down: the delay grows
    exponentially up to ``max_delay`` and is jittered so a fleet of nodes
    does not retry in lockstep. Call ``reset()`` after a success.

    Usage::

        backoff = ExponentialBackoff(base_delay=1.0, max_delay=60.0)
        while running:
            try:
                await connect()
                backoff.reset()
            except Exception:
                await asyncio.sleep(backoff.next_delay())
    """

    def __init__(
        self,
        base_delay: float = 1.0,
        max_delay: float = 60.0,
        factor: float = 2.0,
        jitter: float = 0.5,
    ) -> None:
        """Initialize the backoff.

        Args:
            base_delay: Delay before the first retry (seconds).
            max_delay: Upper bound on any single delay (seconds) — this is
                the "cap total retry time" knob for loops that never give up.
            factor: Multiplier applied per consecutive failure.
            jitter: Fraction of the computed delay randomized uniformly in
                ``[1 - jitter, 1 + jitter]``; 0 disables jitter.
        """
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.factor = factor
        self.jitter = jitter
        self.attempts = 0

    def _raw_delay(self) -> float:
        """``base_delay * factor**attempts`` before the max_delay cap.

        ``factor ** attempts`` raises ``OverflowError`` once the exponent
        outgrows the float range (factor=2 at attempt 1024) — long after
        the delay is pinned at ``max_delay``, so saturating at ``inf``
        keeps ``min(..., max_delay)`` exact (#3109).
        """
        try:
            return self.base_delay * (self.factor**self.attempts)
        except OverflowError:
            return math.inf

    def next_delay(self) -> float:
        """Return the delay for the next retry and advance the attempt count."""
        delay = min(self._raw_delay(), self.max_delay)
        self.attempts += 1
        if self.jitter > 0:
            delay *= random.uniform(1.0 - self.jitter, 1.0 + self.jitter)
        return max(0.0, delay)

    def reset(self) -> None:
        """Reset the attempt count after a success."""
        self.attempts = 0

    def current_delay(self) -> float:
        """Delay that ``next_delay()`` would return, without advancing."""
        delay = min(self._raw_delay(), self.max_delay)
        if self.jitter > 0:
            delay *= random.uniform(1.0 - self.jitter, 1.0 + self.jitter)
        return max(0.0, delay)
