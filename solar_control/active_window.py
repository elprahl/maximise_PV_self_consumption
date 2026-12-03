from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo


def _parse_hhmm(value: str) -> time:
    try:
        return datetime.strptime(value, "%H:%M").time()
    except ValueError:
        raise ValueError(f"Invalid time '{value}', expected HH:MM") from None


class ActiveWindow:
    """Daily operating window [active_from, active_until) in the plant's local time.

    A window whose start is later than its end spans midnight (e.g. 22:00–04:00).
    """

    def __init__(self, active_from: str, active_until: str, timezone_name: str):
        self.start = _parse_hhmm(active_from)
        self.end = _parse_hhmm(active_until)
        if self.start == self.end:
            raise ValueError("active_from and active_until must differ")
        self._tz = ZoneInfo(timezone_name)

    def is_active(self, now: datetime) -> bool:
        t = now.astimezone(self._tz).time()
        if self.start < self.end:
            return self.start <= t < self.end
        return t >= self.start or t < self.end

    def _next_occurrence(self, now: datetime, at: time) -> datetime:
        local = now.astimezone(self._tz)
        candidate = datetime.combine(local.date(), at, tzinfo=self._tz)
        if candidate <= local:
            candidate = datetime.combine(local.date() + timedelta(days=1), at, tzinfo=self._tz)
        return candidate

    def next_start(self, now: datetime) -> datetime:
        return self._next_occurrence(now, self.start)

    def next_end(self, now: datetime) -> datetime:
        return self._next_occurrence(now, self.end)
