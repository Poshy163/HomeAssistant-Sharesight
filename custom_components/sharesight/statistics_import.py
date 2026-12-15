"""Long-term statistics backfill for Sharesight value-based sensors.

On startup this fetches the full inception-to-today daily portfolio value
series from Sharesight and imports it into the ``Portfolio value`` sensor. It
also replays up to 30 days of supported trends from the separate,
detailed trailing value series, so HA history/statistics cards show useful data
instead of only the days since the integration was installed.

Design notes / safety:
- Imports into the sensor's OWN statistic_id, resolved from the entity
  registry by unique_id, via ``async_import_statistics`` so the history
  lands on the real entity even if the user has renamed it - not on a
  separate external statistic.
- Only imports days strictly BEFORE today and only hours that do not already
  exist, so it never replaces recorder's time-weighted live statistics.
- Idempotent: existing metadata is checked for an exact contract match and
  existing hourly rows are skipped on every run.
- Defensive: the ``portfolio_value_data.json`` endpoint is V3 "mobile"-scoped
  and may 403 for standard API tokens; on any failure this simply logs and
  returns, leaving the rest of the integration untouched.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
import logging
import math
from typing import Any

from homeassistant.components.sensor import (
    SensorEntityCapabilityAttribute,
    SensorStateClass,
)
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from . import analytics
from .const import (
    APP_VERSION,
    CONF_ACCOUNT_TYPE,
    CONF_PORTFOLIO_ID,
    DEFAULT_ACCOUNT_TYPE,
    portfolio_resource_id,
)
from .data import SharesightConfigEntry
from .registry import async_resolve_sensor, value_sensor_unique_ids

_LOGGER = logging.getLogger(__name__)

_COUNT_UNIT_METADATA_MIGRATIONS = {
    "effective_number_of_holdings": "holdings",
    "stale_price_count": "instruments",
}


async def async_migrate_statistics_metadata(hass: HomeAssistant, entry: Any) -> None:
    """Migrate known-safe recorder metadata without deleting history.

    ``holding_franking_ttm`` used to be declared TOTAL even though it is a
    moving 365-day measurement. Numeric entities migrate automatically on the
    next recorder cycle, but an Unknown entity with legacy sum metadata would
    otherwise retain a permanent ``mean_type_changed`` repair. Importing no
    rows while supplying the new metadata updates that exact series in place;
    existing rows and statistic IDs are preserved.

    Two measurement counts also gained descriptive units after initially
    recording as unitless. HA treats their old ``None`` unit as a convertible
    ratio before it consults integration-provided unit equivalence, so these
    exact metadata labels are migrated here without changing numeric rows.
    """
    if "recorder" not in hass.config.components:
        return

    try:
        from homeassistant.components.recorder.models import (
            StatisticMeanType,
        )
        from homeassistant.components.recorder.statistics import (
            async_import_statistics,
            async_list_statistic_ids,
        )
    except ImportError:
        return

    registry = er.async_get(hass)
    candidates: dict[str, tuple[str, str]] = {}
    for registry_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        if not registry_entry.entity_id.startswith("sensor."):
            continue
        translation_key = registry_entry.translation_key
        is_franking = translation_key == "holding_franking_ttm"
        expected_count_unit = _COUNT_UNIT_METADATA_MIGRATIONS.get(translation_key)
        if not is_franking and expected_count_unit is None:
            continue
        state = hass.states.get(registry_entry.entity_id)
        if (
            state is None
            or state.attributes.get(SensorEntityCapabilityAttribute.STATE_CLASS)
            != SensorStateClass.MEASUREMENT
        ):
            continue
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if not isinstance(unit, str):
            continue
        if expected_count_unit is not None and unit != expected_count_unit:
            continue
        candidates[registry_entry.entity_id] = (translation_key, unit)

    if not candidates:
        return

    try:
        existing_rows = await async_list_statistic_ids(hass, set(candidates))
    except (HomeAssistantError, RuntimeError, TypeError, ValueError) as err:
        _LOGGER.warning(
            "Cannot inspect legacy franking statistics metadata; leaving it unchanged: %s",
            err,
        )
        return
    existing_by_id = {row.get("statistic_id"): row for row in existing_rows}

    for entity_id, (translation_key, unit) in candidates.items():
        existing = existing_by_id.get(entity_id)
        if existing is None:
            # No history exists; recorder will create correct metadata with
            # the first numeric state.
            continue
        existing_mean_type = existing.get("mean_type")
        already_current = (
            existing.get("source") == "recorder"
            and existing.get("statistics_unit_of_measurement") == unit
            and existing.get("unit_class") is None
            and existing_mean_type == StatisticMeanType.ARITHMETIC
            and existing.get("has_sum") is False
        )
        if already_current:
            continue
        if translation_key == "holding_franking_ttm":
            safe_legacy = (
                existing.get("source") == "recorder"
                and existing.get("statistics_unit_of_measurement") == unit
                and existing.get("unit_class") is None
                and existing_mean_type in (None, StatisticMeanType.NONE)
                and existing.get("has_sum") is True
            )
            legacy_contract = "franking TOTAL"
        else:
            safe_legacy = (
                existing.get("source") == "recorder"
                and existing.get("statistics_unit_of_measurement") is None
                and existing.get("unit_class") in (None, "unitless")
                and existing_mean_type == StatisticMeanType.ARITHMETIC
                and existing.get("has_sum") is False
            )
            legacy_contract = "unitless count"
        if not safe_legacy:
            _LOGGER.warning(
                "Not migrating statistic %s because its existing "
                "metadata (%r, mean=%r, sum=%r) is not the audited legacy "
                "%s contract; history was left unchanged",
                entity_id,
                existing.get("statistics_unit_of_measurement"),
                existing_mean_type,
                existing.get("has_sum"),
                legacy_contract,
            )
            continue
        try:
            async_import_statistics(
                hass,
                {
                    "has_sum": False,
                    "mean_type": StatisticMeanType.ARITHMETIC,
                    "name": None,
                    "source": "recorder",
                    "statistic_id": entity_id,
                    "unit_class": None,
                    "unit_of_measurement": unit,
                },
                (),
            )
        except (HomeAssistantError, TypeError, ValueError) as err:
            _LOGGER.warning(
                "Recorder rejected the metadata migration for %s; its "
                "history was left unchanged: %s",
                entity_id,
                err,
            )


def _extract_points(
    response: Any,
    start_of_day: Callable[[date], datetime] | None = None,
) -> list[tuple[datetime, float]]:
    """Pull (aware-datetime, value) points from the value-data response.

    Tolerates the documented shape (``chart.data[]``) and the wrapper/example
    variants, plus ``date`` vs ``timestamp`` key naming.
    """
    if isinstance(response, dict) and "error" in response:
        return []

    # Use the same envelopes as the live trend sensors. Keep exact timestamps
    # until after conversion to portfolio dates and Recorder's UTC-hour buckets.
    data = analytics.value_series_data(response)
    if isinstance(data, dict):
        if "error" in data:
            return []
        data = [
            {"date": day, "value": value.get("value") if isinstance(value, dict) else value}
            for day, value in data.items()
        ]
    if not isinstance(data, list):
        return []

    date_start = start_of_day or dt_util.start_of_local_day
    points: list[tuple[datetime, float]] = []
    for point in data:
        if not isinstance(point, dict):
            continue
        raw = point.get("date") or point.get("timestamp") or point.get("on") or point.get("as_at")
        value = point.get("value")
        if value is None and isinstance(converted := point.get("in_portfolio_currency"), dict):
            value = converted.get("value")
        if value is None:
            value = point.get("close")
        if raw is None or value is None or isinstance(value, bool):
            continue

        raw_text = str(raw).strip()
        # HA's parse_datetime accepts a bare YYYY-MM-DD as a naive midnight,
        # so test the exact date form first. Sharesight's documented daily
        # value series belongs to the portfolio calendar, not UTC or HA's
        # configured timezone.
        day = dt_util.parse_date(raw_text)
        date_only = day is not None
        if date_only:
            parsed = date_start(day)
        else:
            parsed = dt_util.parse_datetime(raw_text)
            if parsed is None:
                continue
        if parsed.tzinfo is None:
            # Treat an offset-less source timestamp in the same portfolio
            # timezone as date-only source values.
            parsed = parsed.replace(tzinfo=date_start(parsed.date()).tzinfo)
        parsed = dt_util.as_utc(parsed)
        if date_only and (parsed.minute or parsed.second or parsed.microsecond):
            # Recorder accepts hourly rows on UTC hour boundaries. In a
            # half-hour/quarter-hour portfolio timezone, use the first UTC
            # hour that still falls on the source calendar day (00:30/00:45
            # portfolio time), rather than flooring into the previous day.
            parsed = (parsed + timedelta(hours=1)).replace(
                minute=0,
                second=0,
                microsecond=0,
            )

        try:
            fval = float(value)
        except TypeError, ValueError, OverflowError:
            continue
        if not math.isfinite(fval):
            continue
        points.append((parsed, fval))
    return points


def _value_sensor_entity_id(hass: HomeAssistant, entry: Any, portfolio_id: Any) -> str | None:
    """The live entity_id of this portfolio's value sensor.

    Resolved from the entity registry by unique_id rather than reconstructed
    from the display name.  The recorder renames a statistic_id along with its
    entity, so a user who renamed the sensor (or a second portfolio whose
    entity_id got a ``_2`` suffix) had every backfill land on a statistic_id
    that belonged to nothing.
    """
    resource_id = portfolio_resource_id(
        portfolio_id,
        entry.data.get(CONF_ACCOUNT_TYPE, DEFAULT_ACCOUNT_TYPE),
    )
    return async_resolve_sensor(hass, entry.entry_id, *value_sensor_unique_ids(resource_id))


def _value_derived_sensor_entity_id(
    hass: HomeAssistant,
    entry: Any,
    portfolio_id: Any,
    sub_key: str,
    key: str,
) -> str | None:
    """Resolve a value-series-derived sensor from its stable unique ID."""
    resource_id = portfolio_resource_id(
        portfolio_id,
        entry.data.get(CONF_ACCOUNT_TYPE, DEFAULT_ACCOUNT_TYPE),
    )
    unique_id = f"{resource_id}_{sub_key}_{key}_{APP_VERSION}"
    return async_resolve_sensor(hass, entry.entry_id, unique_id)


_VALUE_DERIVED_STATISTICS = (
    ("value_trend", "change_7d_percent"),
    ("value_trend", "change_30d_percent"),
)

_VALUE_TREND_BACKFILL_LOOKBACKS = {
    "change_7d_percent": 7,
    "change_30d_percent": 30,
}


def _measurement_unit_class(unit: str) -> str | None:
    """Match the recorder's metadata class for our non-device-class units."""
    # These sensors intentionally have no HA device class, but Recorder still
    # assigns semantic metadata for their displayed units.  Supplying ``None``
    # would try to relabel already-recorded history and is therefore rejected.
    if unit == "%":
        return "unitless"
    if unit == "d":
        return "duration"
    return None


def _historical_value_derived_points(
    points: list[tuple[datetime, float]],
    portfolio_timezone: Any,
    today: date,
) -> dict[tuple[str, str], list[tuple[datetime, float]]]:
    """Calculate only fully-supported live trend metrics for source days.

    The detailed response starts 45 days before today. That is not enough to
    recreate a prior day's full 45-day drawdown, high-water mark, days-since-
    high, or volatility window, so those risk metrics deliberately have no
    historical import. A trend row is emitted only when the response contains
    a real point on or before its required 7/30-day baseline.
    """
    daily_points: dict[date, tuple[datetime, float]] = {}
    for when, value in points:
        daily_points[when.astimezone(portfolio_timezone).date()] = (when, value)

    result: dict[tuple[str, str], list[tuple[datetime, float]]] = {
        spec: [] for spec in _VALUE_DERIVED_STATISTICS
    }
    start_day = today - timedelta(days=30)
    for day, (when, _) in sorted(daily_points.items()):
        if day < start_day or day >= today:
            continue
        window_payload = {
            "data": [
                {"date": source_day.isoformat(), "value": source_value}
                for source_day, (_, source_value) in sorted(daily_points.items())
                if source_day <= day
            ]
        }
        value_trend = analytics.build_value_trend(window_payload)
        for sub_key, key in _VALUE_DERIVED_STATISTICS:
            lookback = _VALUE_TREND_BACKFILL_LOOKBACKS[key]
            if not any(source_day <= day - timedelta(days=lookback) for source_day in daily_points):
                continue
            raw_value = value_trend.get(key)
            if isinstance(raw_value, bool):
                continue
            try:
                value = float(raw_value)
            except TypeError, ValueError:
                continue
            if math.isfinite(value):
                result[(sub_key, key)].append((when, value))
    return result


async def _async_compatible_units(hass: HomeAssistant, units: dict[str, str]) -> dict[str, str]:
    """Read metadata once per batch and never relabel an incompatible series."""
    from homeassistant.components.recorder.models import StatisticMeanType
    from homeassistant.components.recorder.statistics import async_list_statistic_ids

    if not units:
        return {}
    try:
        existing_rows = await async_list_statistic_ids(hass, set(units))
    except (HomeAssistantError, RuntimeError, TypeError, ValueError) as err:
        _LOGGER.warning("Cannot check Sharesight recorder metadata, skipping backfill: %s", err)
        return {}
    existing_by_id = {row["statistic_id"]: row for row in existing_rows}
    compatible: dict[str, str] = {}
    for statistic_id, unit in units.items():
        existing = existing_by_id.get(statistic_id)
        if existing is not None and not (
            existing.get("source") == "recorder"
            and existing.get("statistics_unit_of_measurement") == unit
            and existing.get("unit_class") == _measurement_unit_class(unit)
            and existing.get("has_sum") is False
            and existing.get("mean_type") == StatisticMeanType.ARITHMETIC
        ):
            _LOGGER.warning(
                "Skipping Sharesight backfill for %s because Recorder metadata differs from "
                "the live measurement contract. Existing history was left unchanged",
                statistic_id,
            )
            continue
        compatible[statistic_id] = unit
    return compatible


async def _async_import_missing(
    hass: HomeAssistant,
    units: dict[str, str],
    series: dict[str, dict[datetime, float]],
) -> None:
    """Read existing hours together on Recorder's pool, then only queue gaps."""
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.models import StatisticData, StatisticMeanType
    from homeassistant.components.recorder.statistics import (
        async_import_statistics,
        statistics_during_period,
    )

    ids = {key for key in units if series.get(key)}
    if not ids:
        return
    first_hour = min(min(series[key]) for key in ids)
    last_hour = max(max(series[key]) for key in ids)
    try:
        existing_rows = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            first_hour,
            last_hour + timedelta(hours=1),
            ids,
            "hour",
            None,
            {"mean", "min", "max"},
        )
    except (HomeAssistantError, RuntimeError, TypeError, ValueError) as err:
        _LOGGER.warning("Cannot inspect existing Sharesight rows, skipping backfill: %s", err)
        return

    for statistic_id in sorted(ids):
        unit = units[statistic_id]
        # The provider request and database query can span an entity rename,
        # disable, or change of reporting currency. Never write to the old ID.
        state = hass.states.get(statistic_id)
        if state is None or state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) != unit:
            continue
        try:
            existing_hours = {
                datetime.fromtimestamp(float(row["start"]), tz=UTC)
                for row in existing_rows.get(statistic_id, [])
            }
        except (KeyError, TypeError, ValueError, OverflowError, OSError) as err:
            _LOGGER.warning("Cannot verify recorded hours for %s, skipping: %s", statistic_id, err)
            continue
        rows = [
            StatisticData(start=hour, mean=value, min=value, max=value)
            for hour, value in sorted(series[statistic_id].items())
            if hour not in existing_hours
        ]
        if not rows:
            continue
        try:
            async_import_statistics(
                hass,
                {
                    "has_sum": False,
                    "mean_type": StatisticMeanType.ARITHMETIC,
                    "name": None,
                    "source": "recorder",
                    "statistic_id": statistic_id,
                    "unit_class": _measurement_unit_class(unit),
                    "unit_of_measurement": unit,
                },
                rows,
            )
        except (HomeAssistantError, TypeError, ValueError) as err:
            _LOGGER.warning(
                "Recorder rejected the Sharesight backfill for %s: %s", statistic_id, err
            )
            continue
        _LOGGER.info("Queued %s historical points for %s", len(rows), statistic_id)


async def _async_backfill_portfolio_value_statistics(
    hass: HomeAssistant,
    entry: Any,
    coordinator: Any,
) -> None:
    """Backfill portfolio value only after checking live and recorded currency."""
    if "recorder" not in hass.config.components:
        return

    statistic_id = _value_sensor_entity_id(hass, entry, entry.data.get(CONF_PORTFOLIO_ID))
    if statistic_id is None:
        return
    try:
        currency = coordinator.portfolio_currency
    except (AttributeError, TypeError, ValueError) as err:
        _LOGGER.warning("Cannot determine the reporting currency for %s: %s", statistic_id, err)
        return
    state = hass.states.get(statistic_id)
    if not currency or state is None or state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) != currency:
        return
    units = await _async_compatible_units(hass, {statistic_id: currency})
    if not units:
        return

    try:
        response = await coordinator.async_get_value_history()
    except Exception as err:
        _LOGGER.debug("Portfolio value history unavailable: %s", type(err).__name__)
        return
    points = _extract_points(response, coordinator.portfolio_start_of_day)
    if not points:
        return
    today = coordinator.current_date
    portfolio_timezone = coordinator.portfolio_start_of_day(today).tzinfo
    # Last observation per hour wins. Never replace today's live values.
    series = {
        when.replace(minute=0, second=0, microsecond=0): value
        for when, value in sorted(points, key=lambda item: item[0])
        if when.astimezone(portfolio_timezone).date() < today
    }
    await _async_import_missing(hass, units, {statistic_id: series})


async def async_backfill_value_derived_statistics(
    hass: HomeAssistant,
    entry: Any,
    coordinator: Any,
) -> None:
    """Backfill supported trends from the detailed recent series in one batch."""
    if "recorder" not in hass.config.components:
        return
    recent_series = (getattr(coordinator, "data", None) or {}).get("value_series")
    if not recent_series:
        return
    today = coordinator.current_date
    portfolio_timezone = coordinator.portfolio_start_of_day(today).tzinfo
    points = _extract_points(recent_series, coordinator.portfolio_start_of_day)
    if not points:
        return
    metric_points = _historical_value_derived_points(points, portfolio_timezone, today)
    portfolio_id = entry.data.get(CONF_PORTFOLIO_ID)
    units: dict[str, str] = {}
    series: dict[str, dict[datetime, float]] = {}
    for (sub_key, key), values in metric_points.items():
        if not values:
            continue
        statistic_id = _value_derived_sensor_entity_id(hass, entry, portfolio_id, sub_key, key)
        if statistic_id is None or (state := hass.states.get(statistic_id)) is None:
            continue
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if (
            unit != "%"
            or state.attributes.get(SensorEntityCapabilityAttribute.STATE_CLASS)
            != SensorStateClass.MEASUREMENT
        ):
            continue
        units[statistic_id] = unit
        series[statistic_id] = {
            when.replace(minute=0, second=0, microsecond=0): value for when, value in values
        }
    compatible = await _async_compatible_units(hass, units)
    await _async_import_missing(hass, compatible, series)


async def async_backfill_value_statistics(
    hass: HomeAssistant,
    entry: Any,
    coordinator: Any,
) -> None:
    """Import direct values, then recent trends even if history is not entitled."""
    await _async_backfill_portfolio_value_statistics(hass, entry, coordinator)
    await async_backfill_value_derived_statistics(hass, entry, coordinator)


@callback
def async_schedule_value_statistics(
    hass: HomeAssistant,
    entry: SharesightConfigEntry,
    coordinator: Any,
    *,
    manual: bool = False,
) -> asyncio.Task[None]:
    """Share one history request and Recorder import between startup and the button."""
    runtime = entry.runtime_data
    running = runtime.backfill_task
    if running is not None and not running.done():
        return running

    task = entry.async_create_background_task(
        hass,
        async_backfill_value_statistics(hass, entry, coordinator),
        "sharesight_lts_rebuild" if manual else "sharesight_lts_backfill",
    )
    runtime.backfill_task = task

    @callback
    def clear_task(done: asyncio.Task[None]) -> None:
        if runtime.backfill_task is done:
            runtime.backfill_task = None

    task.add_done_callback(clear_task)
    return task
