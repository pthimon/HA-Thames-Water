"""Platform for sensor integration."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import logging

from .thameswater import (
    Measurement,
    MeterUsage,
    ThamesWater,
    meter_usage_lines_to_timeseries,
)

from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMetaData,
    StatisticMeanType,
)
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME, UnitOfVolume
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_track_time_change
from homeassistant.util.unit_conversion import VolumeConverter

from .const import DEFAULT_COST_PER_CUBIC_METRE, DOMAIN

_LOGGER = logging.getLogger(__name__)
UPDATE_HOURS = [12, 0]

_DEVICE_INFO = DeviceInfo(
    identifiers={(DOMAIN, "thames_water")},
    manufacturer="Thames Water",
    model="Thames Water",
    name="Thames Water Meter",
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities
) -> bool:
    """Set up the Thames Water sensor platform."""
    sensor = ThamesWaterSensor(hass, entry)
    async_add_entities([sensor], update_before_add=True)

    async_track_time_change(
        hass,
        sensor.async_update_callback,
        hour=UPDATE_HOURS,
        minute=0,
        second=0,
    )
    return True


def _statistic_from_measurement(
    measurement: Measurement, initial_reading: float
) -> StatisticData:
    """Store a reading under the hour that ends at its label.

    A line labelled "13:00" is the meter reading at 13:00, and its Usage is
    what was used from 12:00 to 13:00: Thames Water's own daily totals run
    from one day's 0:00 reading to the next day's. Statistics are keyed by
    the start of the hour they cover, so that is an hour before the label.
    The subtraction is done in UTC so it stays correct across clock changes.
    """
    reading_time = measurement.hour_start.astimezone(timezone.utc)
    return StatisticData(
        start=reading_time - timedelta(hours=1),
        state=measurement.usage,
        sum=measurement.total - initial_reading,
    )


def _generate_statistics_from_meter_usage(
    start: date, meter_usage: MeterUsage, initial_reading: float
) -> list[StatisticData]:
    """Convert meter usage lines into StatisticData entries."""
    return [
        _statistic_from_measurement(measurement, initial_reading)
        for measurement in meter_usage_lines_to_timeseries(start, meter_usage.Lines)
    ]


def _statistics_for_day(
    day: date, meter_usage: MeterUsage, initial_reading: float
) -> list[StatisticData]:
    """Build statistics for a response to a single-day request.

    Lines only carry an hour label, so the date has to come from the request.
    Anything the conversion places on another day is dropped rather than
    stored under a guessed date.
    """
    measurements = meter_usage_lines_to_timeseries(
        datetime.combine(day, time.min), meter_usage.Lines
    )
    kept = [m for m in measurements if m.hour_start.date() == day]
    if len(kept) != len(measurements):
        _LOGGER.warning(
            "Dropped %d readings outside %s from a single-day response",
            len(measurements) - len(kept),
            day,
        )
    return [_statistic_from_measurement(m, initial_reading) for m in kept]


def _usage_from_sums(stats: list[StatisticData]) -> list[StatisticData]:
    """Set each hour's usage to the change in meter reading since the last one.

    The API's Usage field is unreliable after a gap in the meter's data (a
    single-day request after a missed day reports ~100,000 L for the first
    hour), whereas Read is the meter's own cumulative reading. The first
    entry keeps its reported Usage, as there is nothing to compare it with.
    """
    for prev, cur in zip(stats, stats[1:]):
        cur["state"] = cur["sum"] - prev["sum"]
    return stats


async def fetch_daily_usage(
    thames_water: ThamesWater, meter_id, start_day: date, end_day: date
) -> list[tuple[date, MeterUsage]]:
    """Fetch hourly usage one day at a time, from start_day to end_day inclusive.

    Multi-day requests can't be trusted: when the meter misses part of a day,
    the remaining lines of two days look like one, and every later day in the
    response would be dated a day early.
    """
    results = []
    day = start_day
    while day <= end_day:
        dt = datetime.combine(day, time.min)
        try:
            meter_usage = await thames_water.get_meter_usage(meter_id, dt, dt)
        except Exception:
            _LOGGER.exception("Failed to fetch Thames Water data for %s", day)
        else:
            if meter_usage.Lines:
                results.append((day, meter_usage))
        day += timedelta(days=1)
    return results


def statistics_from_daily_usage(
    daily_usage: list[tuple[date, MeterUsage]], initial_reading: float
) -> list[StatisticData]:
    """Convert per-day responses into one continuous list of statistics."""
    by_start: dict[datetime, StatisticData] = {}
    for day, meter_usage in daily_usage:
        for stat in _statistics_for_day(day, meter_usage, initial_reading):
            # On the spring clock change Thames Water pads the 23-hour day by
            # repeating "2:00"; both map to the same hour. Read is cumulative,
            # so the later line wins.
            by_start[stat["start"]] = stat
    return _usage_from_sums(sorted(by_start.values(), key=lambda s: s["start"]))


def inject_statistics(hass: HomeAssistant, stats: list[StatisticData]) -> None:
    """Inject consumption and cost statistics into the recorder."""
    async_add_external_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name="Thames Water Consumption",
            source=DOMAIN,
            statistic_id=f"{DOMAIN}:thameswater_consumption",
            unit_of_measurement=UnitOfVolume.LITERS,
            unit_class=VolumeConverter.UNIT_CLASS,
        ),
        stats,
    )

    cost_per_litre = (
        hass.data[DOMAIN].get("cost_per_cubic_metre", DEFAULT_COST_PER_CUBIC_METRE)
        / 1000
    )
    async_add_external_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name="Thames Water Cost",
            source=DOMAIN,
            statistic_id=f"{DOMAIN}:thameswater_cost",
            unit_of_measurement="£",
            unit_class=None,
        ),
        [
            StatisticData(
                start=s["start"],
                state=s["state"] * cost_per_litre,
                sum=s["sum"] * cost_per_litre,
            )
            for s in stats
        ],
    )


class ThamesWaterSensor(SensorEntity):
    """Thames Water Sensor class."""

    _attr_state_class = SensorStateClass.TOTAL
    _attr_device_class = SensorDeviceClass.WATER
    _attr_native_unit_of_measurement = UnitOfVolume.LITERS
    _attr_should_poll = False
    _attr_device_info = _DEVICE_INFO

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the sensor."""
        self._hass = hass
        self._attr_unique_id = f"water_usage_{entry.data['meter_id']}"
        self._attr_name = entry.data.get(CONF_NAME, "Thames Water Sensor")
        self._username = entry.data["username"]
        self._password = entry.data["password"]
        self._account_number = entry.data["account_number"]
        self._meter_id = entry.data["meter_id"]

    @callback
    async def async_update_callback(self, ts) -> None:
        """Callback triggered by time change to update the sensor."""
        await self.async_update()
        self.async_write_ha_state()

    async def async_update(self):
        """Fetch data, build hourly statistics, and inject external statistics."""
        end_day = (datetime.now() - timedelta(days=3)).date()
        start_day = end_day - timedelta(days=3)

        thames_water = ThamesWater(
            email=self._username,
            password=self._password,
            account_number=self._account_number,
        )
        daily_usage = await fetch_daily_usage(
            thames_water, self._meter_id, start_day, end_day
        )
        _LOGGER.info(
            "Fetched %d hourly entries over %d days",
            sum(len(u.Lines) for _, u in daily_usage),
            len(daily_usage),
        )

        if not daily_usage:
            return

        initial_reading = self._hass.data[DOMAIN].get("initial_reading")
        if initial_reading is None:
            _LOGGER.warning(
                "Initial meter reading not set — skipping statistics update"
            )
            return

        stats = statistics_from_daily_usage(daily_usage, initial_reading)
        if not stats:
            return
        self._attr_native_value = stats[-1]["sum"]

        inject_statistics(self._hass, stats)
