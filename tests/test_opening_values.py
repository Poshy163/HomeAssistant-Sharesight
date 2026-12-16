"""A screened historical close is safer than deriving one from a return."""

import asyncio
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.sharesight import opening_values as openings
from custom_components.sharesight.opening_values import _closing_value, _targets

TODAY = date(2026, 12, 15)
REPORT = {
    "portfolio_id": 101,
    "currency": {"code": "AUD"},
    "include_sales": True,
    "start_date": TODAY.isoformat(),
    "end_date": TODAY.isoformat(),
}
BALANCE = {
    "portfolio_id": 101,
    "balance_date": "2026-12-14",
    "holdings": [],
    "value": 0,
}


@pytest.mark.parametrize(
    "override",
    [
        {"portfolio_id": 102},
        {"balance_date": "2026-12-13"},
        {"value": False},
        {"value": float("nan")},
        {"value": 10**500},
        {"holdings": None},
        {"currency_code": "USD"},
        {"labels": ["filtered"]},
        {"consolidated": True},
        {"error": "not authorised"},
    ],
)
def test_unsafe_balance_not_published(override):
    assert _closing_value({**BALANCE, **override}, "101", "2026-12-14", "AUD") is None


def test_zero_and_negative_balance_are_valid():
    assert _closing_value(BALANCE, "101", "2026-12-14", "AUD") == 0
    assert (
        _closing_value(
            {"portfolio_valuation": {**BALANCE, "value": -4}}, "101", "2026-12-14", "AUD"
        )
        == -4
    )


@pytest.mark.parametrize(
    "override",
    [
        {"portfolio_id": 102},
        {"end_date": "2026-12-13"},
        {"start_value": 0},
        {"start_date": "bad"},
        {"start_date": "0001-01-01"},
        {"start_date": "2026-12-16"},
        {"include_sales": False},
        {"labels": ["filtered"]},
        {"consolidated": True},
        {"currency": {"code": "USD"}},
        {"currency": None},
    ],
)
def test_invalid_or_satisfied_window_does_not_request_valuation(override):
    assert not _targets({"one-day": {**REPORT, **override}}, TODAY, "101", "AUD")


def test_reconcile_yesterday_even_with_a_chart_point_but_skip_pre_inception_dates():
    data = {"one-day": REPORT, "report": REPORT, "one-week": REPORT}
    assert _targets(data, TODAY, "101", "AUD") == {
        "one-day": "2026-12-14",
        "one-week": "2026-12-14",
    }
    data["portfolio_detail"] = {"inception_date": TODAY.isoformat()}
    assert not _targets(data, TODAY, "101", "AUD")
    data["portfolio_detail"] = {"consolidated": True}
    assert not _targets(data, TODAY, "101", "AUD")
    data.pop("portfolio_detail")
    data["value_series"] = {"chart": {"data": [{"timestamp": "2026-12-14", "value": 0}]}}
    assert _targets(data, TODAY, "101", "AUD") == {
        "one-day": "2026-12-14",
        "one-week": "2026-12-14",
    }
    data["one-week"] = {**REPORT, "start_date": "2026-12-14"}
    data["value_series"]["chart"]["data"].append({"timestamp": "2026-12-13", "value": 0})
    assert _targets(data, TODAY, "101", "AUD") == {"one-day": "2026-12-14"}


@pytest.fixture
def tracking(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(openings, "monotonic", lambda: clock[0])
    row = SimpleNamespace(translation_key="daily_start_value", disabled_by=None)
    weekly = SimpleNamespace(translation_key="weekly_start_value", disabled_by=None)
    monkeypatch.setattr(openings.er, "async_get", lambda _: None)
    monkeypatch.setattr(openings.er, "async_entries_for_config_entry", lambda *_: [row, weekly])
    calls = []
    coord = SimpleNamespace(
        data={"one-day": REPORT.copy()},
        portfolio_id=101,
        portfolio_currency="AUD",
        current_date=TODAY,
        last_update_success=True,
        is_degraded=False,
        lockout_seconds_remaining=0,
        _timezone_name="Australia/Sydney",
        _poll_count=1,
        startup_timings={},
        async_get_historical_breakdown=AsyncMock(return_value=BALANCE),
        async_add_listener=Mock(),
        async_update_listeners=Mock(),
    )
    coord.portfolio_today = lambda: coord.current_date

    def submit(_hass, coro, _name, *, eager_start):
        assert eager_start is False
        task = asyncio.create_task(coro)
        calls.append(task)
        return task

    entry = SimpleNamespace(
        runtime_data=SimpleNamespace(coordinator=coord),
        entry_id="fixture",
        async_on_unload=Mock(),
        async_create_background_task=submit,
    )
    openings.async_track_openings(None, entry)
    refresh = coord.async_add_listener.call_args.args[0]
    coord.async_update_listeners.side_effect = refresh
    return coord, refresh, clock, calls, row


def test_revise_only_yesterday_and_do_not_republish_unchanged_checks(tracking):
    coord, refresh, clock, tasks, _ = tracking
    coord.data["one-week"] = {**REPORT, "start_date": "2026-12-10"}
    coord.async_get_historical_breakdown.side_effect = [
        BALANCE,
        {**BALANCE, "balance_date": "2026-12-09", "value": 8},
        {**BALANCE, "value": 9},
        {**BALANCE, "value": 9},
    ]

    async def scenario():
        refresh()
        refresh()
        await tasks[-1]
        assert len(tasks) == 1
        assert coord.data["opening_values"] == {"one-day": 0, "one-week": 8}
        coord._poll_count += 1
        clock[0] = 300
        refresh()
        await tasks[-1]
        assert coord.data["opening_values"] == {"one-day": 9, "one-week": 8}
        clock[0] += 3599
        coord._poll_count += 1
        refresh()
        assert len(tasks) == 2
        clock[0] += 1
        coord._poll_count += 1
        refresh()
        await tasks[-1]
        assert coord.previous_close_checks == {"attempts": 3, "verified": 3, "revisions": 1}
        assert coord.async_get_historical_breakdown.await_count == 4
        assert coord.async_update_listeners.call_count == 2
        assert not coord.opening_values_pending

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "failure",
    [
        OSError(),
        {"error": "busy", "status": 503},
        {**BALANCE, "balance_date": "2026-12-12"},
        {**BALANCE, "currency": "USD"},
    ],
)
def test_failed_recheck_keeps_last_close_and_backs_off(tracking, failure):
    coord, refresh, clock, tasks, _ = tracking
    coord.async_get_historical_breakdown.side_effect = [BALANCE, failure, {**BALANCE, "value": 45}]

    async def scenario():
        refresh()
        await tasks[-1]
        coord._poll_count = 2
        refresh()
        await tasks[-1]
        coord._poll_count = 3
        clock[0] = 3599
        refresh()
        assert coord.data["opening_values"] == {"one-day": 0}
        assert len(tasks) == 2
        clock[0] += 1
        coord._poll_count = 4
        refresh()
        await tasks[-1]
        assert coord.data["opening_values"] == {"one-day": 45}

    asyncio.run(scenario())


def test_gates_and_permanent_denial(tracking):
    coord, refresh, clock, tasks, row = tracking
    coord.async_get_historical_breakdown.return_value = {"error": "rejected", "status": 406}

    async def scenario():
        row.disabled_by = "user"
        refresh()
        row.disabled_by = None
        coord.is_degraded = True
        refresh()
        coord.is_degraded = False
        coord.lockout_seconds_remaining = 120
        refresh()
        coord.lockout_seconds_remaining = 0
        assert not tasks
        refresh()
        await tasks[-1]
        coord._poll_count = 2
        clock[0] += 8000
        refresh()
        assert len(tasks) == 1

    asyncio.run(scenario())


def test_midnight_during_read_cannot_publish_an_old_close(tracking):
    coord, refresh, _, tasks, _ = tracking

    async def rollover(*args):
        coord.current_date += timedelta(days=1)
        return BALANCE

    coord.async_get_historical_breakdown.side_effect = rollover

    async def scenario():
        refresh()
        await tasks[-1]
        assert not coord.data["opening_values"]
        coord.data["one-day"].update(start_date="2026-12-16", end_date="2026-12-16")
        coord._poll_count += 1
        coord.async_get_historical_breakdown.side_effect = None
        coord.async_get_historical_breakdown.return_value = {
            **BALANCE,
            "balance_date": "2026-12-15",
            "value": 10,
        }
        refresh()
        await tasks[-1]
        assert coord.data["opening_values"] == {"one-day": 10}
        assert coord.previous_close_checks["verified"] == 1

    asyncio.run(scenario())
