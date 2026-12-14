"""Conservative scheduling: only explicitly future episodes are deferred."""
from collections import OrderedDict
from datetime import date, timedelta
from threading import Lock
from time import monotonic


def calendar_date(value):
    if isinstance(value, date):
        return date.fromisoformat(value.isoformat()[:10])
    try:
        text = str(value or '').strip()
        if len(text) != 10:
            return None
        return date.fromisoformat(text)
    except ValueError:
        return None


def episode_dates(episodes):
    dates, ambiguous = {}, set()
    for item in episodes or []:
        read = item.get if isinstance(item, dict) else lambda key: getattr(item, key, None)
        try:
            number = int(read('episode_number') or 0)
        except (ValueError, TypeError):
            continue
        air = calendar_date(read('air_date'))
        if number <= 0 or air is None:
            continue
        if number in dates and dates[number] != air.isoformat():
            ambiguous.add(number)
        dates[number] = air.isoformat()
    return {number: air for number, air in dates.items() if number not in ambiguous}


def split_targets(targets, dates, today):
    """Unknown dates stay eligible. Future dates never imply completion."""
    eligible, future = set(), {}
    for target in targets:
        air = calendar_date(dates.get(target) or dates.get(str(target)))
        if air and air > today:
            future[target] = air
        else:
            eligible.add(target)
    return sorted(eligible), future


def next_recheck(future, today):
    """Revalidate dates at least daily so rescheduled releases are not lost."""
    return min(min(future.values()), today + timedelta(days=1)) if future else None


def cooldown_hours(value):
    try:
        return max(1, min(24, int(value)))
    except (ValueError, TypeError, OverflowError):
        return 3


class SearchCooldowns:
    """Bounded process-local automatic attempt timestamps; manual attempts bypass it."""
    def __init__(self, clock=monotonic, capacity=4096):
        self._clock = clock
        self._capacity = capacity
        self._lock = Lock()
        self._last = OrderedDict()

    def due(self, key, hours):
        with self._lock:
            last = self._last.get(key)
            return last is None or self._clock() - last >= cooldown_hours(hours) * 3600

    def mark(self, key):
        with self._lock:
            self._last[key] = self._clock()
            self._last.move_to_end(key)
            while len(self._last) > self._capacity:
                self._last.popitem(last=False)
