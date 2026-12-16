"""Tests for sensor statistics generation logic.

Mocks all Home Assistant imports so tests can run without HA installed.
"""

import asyncio
import datetime
import sys
import zoneinfo
from types import ModuleType
from unittest.mock import MagicMock

# Mock all homeassistant modules before importing our code
_HA_MODULES = [
    "homeassistant",
    "homeassistant.components",
    "homeassistant.components.number",
    "homeassistant.components.recorder",
    "homeassistant.components.recorder.models",
    "homeassistant.components.recorder.statistics",
    "homeassistant.components.sensor",
    "homeassistant.config_entries",
    "homeassistant.const",
    "homeassistant.core",
    "homeassistant.helpers",
    "homeassistant.helpers.config_validation",
    "homeassistant.helpers.entity",
    "homeassistant.helpers.entity_platform",
    "homeassistant.helpers.event",
    "homeassistant.helpers.restore_state",
    "homeassistant.util",
    "homeassistant.util.unit_conversion",
    "voluptuous",
]

_mocks = {}
for mod_name in _HA_MODULES:
    if mod_name not in sys.modules:
        _mocks[mod_name] = MagicMock()
        sys.modules[mod_name] = _mocks[mod_name]


# Make StatisticData behave like a TypedDict (dict-like access)
class FakeStatisticData(dict):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)


sys.modules["homeassistant.components.recorder.models"].StatisticData = FakeStatisticData
sys.modules["homeassistant.components.recorder.models"].StatisticMetaData = MagicMock
sys.modules["homeassistant.components.recorder.models"].StatisticMeanType = MagicMock()

# Now we can import our modules
from custom_components.thames_water.thameswater import (
    Line,
    MeterUsage,
    meter_usage_lines_to_timeseries,
)
from custom_components.thames_water.sensor import (
    _generate_statistics_from_meter_usage,
    fetch_daily_usage,
    statistics_from_daily_usage,
)


def _make_line(label: str, usage: float, read: float) -> Line:
    return Line(
        Label=label,
        Usage=usage,
        Read=read,
        IsEstimated=False,
        MeterSerialNumberHis="TEST123",
    )


def _make_meter_usage(lines: list[Line]) -> MeterUsage:
    return MeterUsage(
        IsError=False,
        IsDataAvailable=True,
        IsConsumptionAvailable=True,
        TargetUsage=0,
        AverageUsage=0,
        ActualUsage=0,
        MyUsage="0",
        AverageUsagePerPerson=0,
        IsMO365Customer=False,
        IsMOPartialCustomer=False,
        IsMOCompleteCustomer=False,
        IsExtraMonthConsumptionMessage=False,
        Lines=lines,
    )


LONDON = zoneinfo.ZoneInfo("Europe/London")


def _local(dt):
    """A statistic's start as naive Europe/London wall-clock time."""
    return dt.astimezone(LONDON).replace(tzinfo=None)


def _reading_day(st):
    """The date of the reading a statistic came from (the end of its hour)."""
    return (st["start"] + datetime.timedelta(hours=1)).astimezone(LONDON).date()


class TestGenerateStatistics:
    def test_basic_statistics(self):
        """Stats should have usage as state and total-initial as sum."""
        lines = [
            _make_line("0:00", 2, 1002),
            _make_line("1:00", 3, 1005),
            _make_line("2:00", 1, 1006),
        ]
        meter_usage = _make_meter_usage(lines)
        start = datetime.datetime(2024, 6, 15)
        initial_reading = 1000.0

        stats = _generate_statistics_from_meter_usage(start, meter_usage, initial_reading)

        assert len(stats) == 3
        assert stats[0]["state"] == 2
        assert stats[0]["sum"] == 1002 - 1000  # total - initial
        assert stats[1]["state"] == 3
        assert stats[1]["sum"] == 1005 - 1000
        assert stats[2]["state"] == 1
        assert stats[2]["sum"] == 1006 - 1000

    def test_initial_reading_offset(self):
        """Different initial readings should shift all sums."""
        lines = [_make_line("5:00", 10, 500)]
        meter_usage = _make_meter_usage(lines)
        start = datetime.datetime(2024, 6, 15)

        stats_a = _generate_statistics_from_meter_usage(start, meter_usage, 0)
        stats_b = _generate_statistics_from_meter_usage(start, meter_usage, 400)

        assert stats_a[0]["sum"] == 500
        assert stats_b[0]["sum"] == 100

    def test_empty_lines(self):
        meter_usage = _make_meter_usage([])
        start = datetime.datetime(2024, 6, 15)
        stats = _generate_statistics_from_meter_usage(start, meter_usage, 0)
        assert stats == []

    def test_stats_have_start_times(self):
        """Each stat should have a timezone-aware start time."""
        lines = [
            _make_line("10:00", 5, 200),
            _make_line("11:00", 3, 203),
        ]
        meter_usage = _make_meter_usage(lines)
        start = datetime.datetime(2024, 6, 15)

        stats = _generate_statistics_from_meter_usage(start, meter_usage, 0)

        # A reading labelled 10:00 covers 9:00-10:00 (BST on this date).
        assert _local(stats[0]["start"]) == datetime.datetime(2024, 6, 15, 9)
        assert _local(stats[1]["start"]) == datetime.datetime(2024, 6, 15, 10)
        assert stats[0]["start"].tzinfo is not None


def _day_lines(first_hour: int, last_hour: int, start_read: float, per_hour: float = 10):
    """Lines for one day, as a single-day request returns them."""
    lines, read = [], start_read
    for h in range(first_hour, last_hour + 1):
        read += per_hour
        lines.append(_make_line(f"{h}:00", per_hour, read))
    return lines


class FakeClient:
    """Answers single-day requests from a {date: [Line]} map."""

    def __init__(self, days, fail=()):
        self.days, self.fail, self.calls = days, set(fail), []

    async def get_meter_usage(self, meter, start, end):
        self.calls.append((start, end))
        if start.date() in self.fail:
            raise RuntimeError("boom")
        return _make_meter_usage(self.days.get(start.date(), []))


D = datetime.date


class TestFetchDailyUsage:
    def test_requests_one_day_at_a_time(self):
        client = FakeClient({D(2026, 11, 22): _day_lines(0, 23, 0)})
        result = asyncio.run(fetch_daily_usage(client, "m", D(2026, 11, 22), D(2026, 11, 24)))
        assert [(s.date(), e.date()) for s, e in client.calls] == [
            (D(2026, 11, 22), D(2026, 11, 22)),
            (D(2026, 11, 23), D(2026, 11, 23)),
            (D(2026, 11, 24), D(2026, 11, 24)),
        ]
        # Empty days are left out.
        assert [day for day, _ in result] == [D(2026, 11, 22)]

    def test_failed_day_is_skipped(self):
        client = FakeClient(
            {D(2026, 11, 22): _day_lines(0, 23, 0), D(2026, 11, 23): _day_lines(0, 23, 240)},
            fail={D(2026, 11, 22)},
        )
        result = asyncio.run(fetch_daily_usage(client, "m", D(2026, 11, 22), D(2026, 11, 23)))
        assert [day for day, _ in result] == [D(2026, 11, 23)]


class TestStatisticsFromDailyUsage:
    def test_partial_days_keep_their_dates(self):
        """The 23/24 Nov 2026 gap: 23rd has only 0:00, 24th starts at 1:00.

        Together they make 24 lines, which a multi-day request mistook for a
        single day, dating every later day one day early.
        """
        day22 = _day_lines(0, 23, 123640)  # ends at 123880, as the real 22nd did
        day23 = [_make_line("0:00", 12, 123892)]
        # First hour after the gap: Read jumps 287 L, Usage is nonsense.
        day24 = [_make_line("1:00", 100011.48, 124179)] + _day_lines(2, 23, 124179)
        day25 = _day_lines(0, 23, day24[-1].Read)
        daily = [
            (D(2026, 11, 22), _make_meter_usage(day22)),
            (D(2026, 11, 23), _make_meter_usage(day23)),
            (D(2026, 11, 24), _make_meter_usage(day24)),
            (D(2026, 11, 25), _make_meter_usage(day25)),
        ]
        stats = statistics_from_daily_usage(daily, 0)

        by_day = {}
        for st in stats:
            by_day.setdefault(_reading_day(st), []).append(st)
        assert {d: len(v) for d, v in by_day.items()} == {
            D(2026, 11, 22): 24, D(2026, 11, 23): 1, D(2026, 11, 24): 23, D(2026, 11, 25): 24,
        }
        # The 25th's 0:00 reading covers 23:00-0:00 on the 24th.
        assert _local(by_day[D(2026, 11, 25)][0]["start"]) == datetime.datetime(2026, 11, 24, 23)

        # Sums follow the meter and never go backwards.
        sums = [st["sum"] for st in stats]
        assert sums == sorted(sums)
        # Usage after the gap comes from the reading, not the bogus Usage field.
        assert by_day[D(2026, 11, 24)][0]["state"] == 124179 - 123892
        assert all(st["state"] == b["sum"] - a["sum"] for a, b, st in zip(stats, stats[1:], stats[1:]))

    def test_lines_spilling_past_the_day_are_dropped(self):
        lines = _day_lines(22, 23, 0) + _day_lines(0, 1, 20)  # wraps into the next day
        stats = statistics_from_daily_usage([(D(2026, 11, 22), _make_meter_usage(lines))], 0)
        assert [_local(st["start"]).hour for st in stats] == [21, 22]
        assert all(_reading_day(st) == D(2026, 11, 22) for st in stats)

    def test_day_total_runs_midnight_to_midnight(self):
        """Matches Thames Water's site: next day's 0:00 Read minus this day's.

        Real 21/22 Nov 2026 figures: 0:00 reads 123369 and 123658, so the
        21st used 289 L, including the 14 L logged at 0:00 on the 22nd.
        """
        day21 = (
            [_make_line("0:00", 0, 123369)]
            + _day_lines(1, 22, 123369)  # 10 L an hour, up to 123589
            + [_make_line("23:00", 55, 123644)]
        )
        day22 = [_make_line("0:00", 14, 123658)] + _day_lines(1, 23, 123658)
        stats = statistics_from_daily_usage(
            [(D(2026, 11, 21), _make_meter_usage(day21)), (D(2026, 11, 22), _make_meter_usage(day22))], 0
        )
        on_21st = [st for st in stats if _local(st["start"]).date() == D(2026, 11, 21)]
        # Hours starting 0:00-23:00 on the 21st: readings 1:00 on the 21st to 0:00 on the 22nd.
        assert len(on_21st) == 24
        assert on_21st[-1]["sum"] - 123369 == 289

    def test_empty(self):
        assert statistics_from_daily_usage([], 0) == []

    def test_spring_clock_change_repeated_label(self):
        """29 Mar 2026: Thames Water sends 24 lines for a 23-hour day, with 2:00 twice."""
        lines = [_make_line("0:00", 9, 50028), _make_line("2:00", 0, 50028), _make_line("2:00", 0, 50028)]
        lines += _day_lines(3, 23, 50028)
        stats = statistics_from_daily_usage([(D(2026, 3, 29), _make_meter_usage(lines))], 0)
        starts = [st["start"] for st in stats]
        assert len(starts) == len(set(starts)) == 23
        assert starts == sorted(starts)
        assert stats[-1]["sum"] == lines[-1].Read
