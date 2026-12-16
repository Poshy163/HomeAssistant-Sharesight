"""Resolve portfolio opening balances and track revisions to yesterday's close."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, timedelta
import logging
import math
from time import monotonic
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from . import analytics
from .data import SharesightConfigEntry

_LOGGER = logging.getLogger(__name__)

_RECHECK_SECONDS = 3600

# Whole-life performance excludes sales and has no verified pre-inception close.
_PERIODS = {
    "daily_start_value": "one-day",
    "weekly_start_value": "one-week",
    "monthly_start_value": "one-month",
    "financial_year_start_value": "financial-year",
    "ytd_start_value": "ytd",
}


def _targets(data: dict, today: date, portfolio_id: str, currency: str) -> dict[str, str]:
    """Reconcile yesterday even when a sampled chart already includes that date."""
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
        # Charts refresh more slowly and can still show a provisional close.
        # For older periods, an exact chart point avoids an extra dated read.
        series = None if start == today else data.get("value_series")
        if analytics.opening_valuation(report, series, today, currency) is None:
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


@dataclass(slots=True)
class _CloseSchedule:
    """One confirmation on the next successful poll, then at most hourly."""

    last_poll: int | None = None
    next_check: float = 0.0
    attempts: int = 0
    verified: int = 0
    revisions: int = 0

    def due_for_poll(self, poll: int) -> bool:
        """Evaluate once per successful poll, even if listeners fire again later."""
        if poll == self.last_poll:
            return False
        self.last_poll = poll
        return monotonic() >= self.next_check

    def start(self) -> None:
        self.attempts += 1
        # Failed or malformed reads also wait a full interval before retrying.
        self.next_check = monotonic() + _RECHECK_SECONDS

    def accept(self, changed: bool) -> None:
        self.verified += 1
        self.revisions += int(changed)
        if self.attempts == 1:
            self.next_check = 0.0

    def summary(self) -> dict[str, int]:
        return {"attempts": self.attempts, "verified": self.verified, "revisions": self.revisions}


@callback
def async_track_openings(hass: HomeAssistant, entry: SharesightConfigEntry) -> None:
    """Share opening reads without blocking setup or advancing the regular poll."""
    coord = entry.runtime_data.coordinator
    pid = str(coord.portfolio_id)
    cache: dict[str, float] = {}
    attempted: set[str] = set()
    context = None
    running: asyncio.Task | None = None
    schedule = _CloseSchedule()

    def current_context() -> tuple[date, str, str | None]:
        return (coord.current_date, coord.portfolio_currency, coord._timezone_name)

    def healthy() -> bool:
        return (
            coord.last_update_success
            and not coord.is_degraded
            and not getattr(coord, "_shutdown_requested", False)
            and coord.portfolio_today() == coord.current_date
        )

    async def resolve(dates: list[str], yesterday: str, cycle: _CloseSchedule) -> None:
        nonlocal running
        started = monotonic()
        changed = False
        try:
            for day in dates:
                if (
                    cycle is not schedule
                    or context != current_context()
                    or not healthy()
                    or coord.lockout_seconds_remaining
                ):
                    break
                recent = day == yesterday
                if recent:
                    cycle.start()
                    coord.previous_close_checks = cycle.summary()
                else:
                    attempted.add(day)
                try:
                    response = await coord.async_get_historical_breakdown(
                        "valuation", {"balance_date": day}
                    )
                except (HomeAssistantError, OSError, aiohttp.ClientError) as err:
                    _LOGGER.debug("Opening valuation unavailable (%s)", type(err).__name__)
                    break
                if cycle is not schedule or context != current_context() or not healthy():
                    break
                if isinstance(response, dict) and "error" in response:
                    # An unavailable entitlement should not be probed every hour.
                    if response.get("status") in (403, 406) and not coord.lockout_seconds_remaining:
                        cycle.next_check = math.inf
                        attempted.update(dates)
                    break
                value = _closing_value(response, pid, day, coord.portfolio_currency)
                if value is None:
                    continue
                if recent:
                    cycle.accept(day in cache and cache[day] != value)
                    coord.previous_close_checks = cycle.summary()
                if cache.get(day) != value:
                    cache[day] = value
                    changed = True
        finally:
            running = None
            coord.opening_values_pending = False
        if cycle is schedule and context == current_context() and healthy():
            if coord._poll_count == 1:
                coord.startup_timings["opening_reads"] = round(monotonic() - started, 3)
            if changed:
                # Never advance the poll clock or rewrite historical samples.
                coord.async_update_listeners()

    @callback
    def refresh() -> None:
        nonlocal context, running, schedule
        if not coord.data or not healthy():
            return
        generation = current_context()
        if generation != context:
            context = generation
            cache.clear()
            attempted.clear()
            schedule = _CloseSchedule()
            coord.previous_close_checks = schedule.summary()
        targets = _targets(coord.data, generation[0], pid, generation[1])
        coord.data["opening_values"] = {
            key: cache[day] for key, day in targets.items() if day in cache
        }
        if running is not None or coord.lockout_seconds_remaining:
            return
        yesterday = (generation[0] - timedelta(days=1)).isoformat()
        due = set(targets.values()) - attempted
        if not due:
            return
        enabled = {
            _PERIODS[row.translation_key]
            for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
            if row.translation_key in _PERIODS and row.disabled_by is None
        }
        dates = list(
            dict.fromkeys(day for key, day in targets.items() if key in enabled and day in due)
        )
        if yesterday in dates and not schedule.due_for_poll(coord._poll_count):
            dates.remove(yesterday)
        if dates:
            coord.opening_values_pending = True
            running = entry.async_create_background_task(
                hass,
                resolve(dates, yesterday, schedule),
                "sharesight_opening_values",
                eager_start=False,
            )

    entry.async_on_unload(coord.async_add_listener(refresh))
