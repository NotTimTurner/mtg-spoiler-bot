"""Test-only: some Python installs (Windows without the `tzdata` package) have no
time-zone database, so ZoneInfo("America/New_York") fails. If so, stand in fixed
US Eastern rules (DST since 2007) and UTC so the tests run anywhere. Does nothing
where the real database exists, as on GitHub's runners."""
import zoneinfo
from datetime import datetime, timedelta, tzinfo

_ZERO, _HOUR = timedelta(0), timedelta(hours=1)


def _first_sunday_on_or_after(dt):
    return dt + timedelta(days=(6 - dt.weekday()) % 7)


class _Eastern(tzinfo):
    key = "America/New_York"

    def _dst(self, dt):
        if dt is None:
            return False
        start = _first_sunday_on_or_after(datetime(dt.year, 3, 8, 2))
        end = _first_sunday_on_or_after(datetime(dt.year, 11, 1, 1))
        return start <= dt.replace(tzinfo=None) < end

    def utcoffset(self, dt):
        return timedelta(hours=-4) if self._dst(dt) else timedelta(hours=-5)

    def dst(self, dt):
        return _HOUR if self._dst(dt) else _ZERO

    def tzname(self, dt):
        return "EDT" if self._dst(dt) else "EST"

    def fromutc(self, dt):
        std = dt + timedelta(hours=-5)
        return std + _HOUR if self._dst(std.replace(tzinfo=None)) else std


class _UTC(tzinfo):
    key = "UTC"

    def utcoffset(self, dt):
        return _ZERO

    def dst(self, dt):
        return _ZERO

    def tzname(self, dt):
        return "UTC"


def install():
    try:
        zoneinfo.ZoneInfo("America/New_York")
        return False
    except zoneinfo.ZoneInfoNotFoundError:
        zones = {"America/New_York": _Eastern(), "UTC": _UTC()}
        zoneinfo.ZoneInfo = lambda key: zones[key]
        return True
