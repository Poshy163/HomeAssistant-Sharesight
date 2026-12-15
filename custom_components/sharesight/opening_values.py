"""Fill missing opening values using dated, portfolio-scoped closing balances."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
import logging
import math
from time import monotonic
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from . import analytics
from .data import SharesightConfigEntry

_LOGGER = logging.getLogger(__name__)

# Whole-life performance excludes sales and has no verified pre-inception close.
_PERIODS = {
    "daily_start_value": "one-day",
    "weekly_start_value": "one-week",
    "monthly_start_value": "one-month",
    "financial_year_start_value": "financial-year",
    "ytd_start_value": "ytd",
}


def _targets(data: dict, today: date, portfolio_id: str, currency: str) -> dict[str, str]:
    """Find exact missing dates for eligible whole-portfolio periods only."""
    detail = data.get("portfolio_detail") or {}
    if detail.get("consolidated"):
        return {}
    inception = detail.get("inception_date")
    result = {}
    for key in _PERIODS.values():
        report = data.get(key)
        if (
            not isinstance(report, dict)
            or str(report.get("portfolio_id")) != portfolio_id
            or report.get("end_date") != today.isoformat()
            or report.get("include_sales") is not True
            or report.get("labels")
            or report.get("consolidated")
            or analytics.record_currency_code(report) != currency
            or analytics.opening_valuation(report, data.get("value_series"), today, currency)
            is not None
        ):
            continue
        try:
            start = date.fromisoformat(report["start_date"])
            if start > today or start == date.min:
                continue
            prior = start - timedelta(days=1)
            if inception and prior < date.fromisoformat(inception):
                continue
        except KeyError, ValueError, TypeError:
            continue
        result[key] = prior.isoformat()
    return result


def _closing_value(response: Any, pid: str, day: str, currency: str) -> float | None:
    """The V2 valuation uses the portfolio currency and can omit the currency label."""
    if not isinstance(response, dict) or "error" in response:
        return None
    report = response.get("portfolio_valuation", response)
    if (
        not isinstance(report, dict)
        or str(report.get("portfolio_id")) != pid
        or report.get("balance_date") != day
        or report.get("consolidated")
        or report.get("labels")
        or analytics.record_currency_code(report) not in (None, currency)
        or not isinstance(report.get("holdings"), list)
    ):
        return None
    value = report.get("value")
    if type(value) not in (int, float):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


@callback
def async_track_openings(hass: HomeAssistant, entry: SharesightConfigEntry) -> None:
    """Share dated reads across windows, outside setup and scheduled refreshes."""
    coord = entry.runtime_data.coordinator
    pid = str(coord.portfolio_id)
    cache: dict[str, float] = {}
    attempted: set[str] = set()
    context = None
    running: asyncio.Task | None = None

    def current_context():
        return (coord.current_date, coord.portfolio_currency, coord._timezone_name)

    async def resolve(dates: list[str], generation: tuple) -> None:
        nonlocal running
        started = monotonic()
        try:
            # One at a time, through the same application-wide report gate.
            for day in dates:
                if (
                    generation != current_context()
                    or coord.portfolio_today() != generation[0]
                    or coord.is_degraded
                    or not coord.last_update_success
                    or coord.lockout_seconds_remaining
                ):
                    return
                attempted.add(day)
                response = await coord.async_get_historical_breakdown(
                    "valuation", {"balance_date": day}
                )
                if generation != current_context() or coord.portfolio_today() != generation[0]:
                    return
                if isinstance(response, dict) and "error" in response:
                    # Avoid repeatedly probing an unavailable report or entitlement.
                    attempted.update(dates)
                    break
                value = _closing_value(response, pid, day, generation[1])
                if value is not None:
                    cache[day] = value
        except (HomeAssistantError, OSError) as err:
            attempted.update(dates)
            _LOGGER.debug("Opening valuations unavailable (%s)", type(err).__name__)
        finally:
            running = None
            coord.opening_values_pending = False
        if (
            generation == current_context()
            and coord.portfolio_today() == generation[0]
            and not coord.is_degraded
            and coord.last_update_success
        ):
            if coord._poll_count == 1:
                coord.startup_timings["opening_reads"] = round(monotonic() - started, 3)
            if cache:
                # No poll, activity generation, history rewrite or timer reset.
                coord.async_update_listeners()

    @callback
    def refresh() -> None:
        nonlocal context, running
        if coord.is_degraded or not coord.last_update_success or not coord.data:
            return
        generation = current_context()
        if generation != context:
            context = generation
            cache.clear()
            attempted.clear()
        targets = _targets(coord.data, generation[0], pid, generation[1])
        coord.data["opening_values"] = {
            key: cache[day] for key, day in targets.items() if day in cache
        }
        if running is not None or not set(targets.values()) - attempted:
            return
        enabled = {
            _PERIODS[row.translation_key]
            for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
            if row.translation_key in _PERIODS and row.disabled_by is None
        }
        dates = list(
            dict.fromkeys(
                day for key, day in targets.items() if key in enabled and day not in attempted
            )
        )
        if dates and not coord.lockout_seconds_remaining:
            coord.opening_values_pending = True
            running = entry.async_create_background_task(
                hass, resolve(dates, generation), "sharesight_opening_values"
            )

    entry.async_on_unload(coord.async_add_listener(refresh))
