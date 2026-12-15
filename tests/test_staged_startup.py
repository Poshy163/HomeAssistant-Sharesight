"""Exercise real coordinator stages with only the network replaced."""

from __future__ import annotations

import asyncio
from datetime import date
import logging
from unittest.mock import AsyncMock, Mock

from homeassistant.helpers import update_coordinator
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
import pytest
from SharesightAPI import SharesightRateLimitError

from custom_components.sharesight.api import SharesightApiError
from custom_components.sharesight.const import (
    CONF_ENABLE_BROKER_ALLOCATION,
    CONF_ENABLE_EXTENDED_PERFORMANCE,
    CONF_ENABLE_INDEX_COMPARISON,
    SLOW_PERIOD_REFRESH_EVERY,
)

from . import fixtures as F
from .test_poll import PID, StubClient, build, poll, run


def staged(**options):
    coordinator = build(options=options)
    coordinator.startup_pending = True
    coordinator.async_update_listeners = Mock()
    coordinator.portfolio_today = lambda: date(2026, 12, 14)  # Monday
    return coordinator


async def first(coordinator):
    await coordinator._async_setup()
    return await coordinator._async_update_data()


def test_bootstrap_does_not_wait_for_reports_or_duplicate_their_requests():
    coordinator = staged(**{CONF_ENABLE_EXTENDED_PERFORMANCE: True})
    baseline = run(first(coordinator))
    stamp = coordinator.data_timestamp
    assert len(coordinator.sharesight.requests) == 3
    assert {path for _, path, _ in coordinator.sharesight.requests} == {
        f"portfolios/{PID}",
        "portfolios",
        f"portfolios/{PID}/performance",
    }
    assert coordinator.fresh_sources == {"portfolios", "report"}
    assert "trades" not in baseline
    assert "one-day" not in baseline
    assert "value_series" not in baseline
    assert baseline["report"]["value"] == F.PORTFOLIO_VALUE
    assert baseline["holdings"]["holdings"] == F.OPEN_HOLDINGS
    assert baseline["income_report"]["total_income"] is None
    assert baseline["activity_events"] == {}
    assert coordinator.startup_pending
    run(coordinator.async_finish_startup())
    assert not coordinator.startup_pending
    assert coordinator._poll_count == 1
    assert coordinator.data_timestamp == stamp
    assert coordinator.data["activity_events"] == {}
    assert "value_series" in coordinator.data
    assert "trades" in coordinator.source_ages
    assert not coordinator.stale_sources
    assert coordinator.data["one-day"] == coordinator.data["one-week"]
    assert coordinator.data["financial-year"] == coordinator.data["ytd"]
    calls = coordinator.sharesight.requests
    assert len(calls) == len({(version, path, repr(params)) for version, path, params in calls})
    assert set(coordinator.startup_timings) >= {
        "portfolio_detail",
        "critical_reads",
        "background_reads",
    }
    coordinator.async_update_listeners.assert_called_once_with()
    run(coordinator.async_finish_startup())
    coordinator.async_update_listeners.assert_called_once_with()
    assert poll(coordinator)["activity_events"] == {}


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"report": {}},
        {"report": {"value": 12}},
        {"report": {"value": False, "holdings": []}},
        {"report": {"value": "NaN", "holdings": []}},
        {"report": {"value": 7, "holdings": [{}]}},
        {"report": {"value": 7, "holdings": [], "portfolio_id": 42}},
        {"report": {"value": 7, "holdings": [], "sub_totals": [False]}},
    ],
)
def test_malformed_http_success_never_looks_like_a_fresh_portfolio(payload):
    coordinator = staged()
    original = coordinator.sharesight._respond

    def malformed(version, path, params):
        if (params or {}).get("report_combined"):
            return payload
        return original(version, path, params)

    coordinator.sharesight._respond = malformed
    with pytest.raises(UpdateFailed):
        run(first(coordinator))
    assert coordinator.data_timestamp is None
    assert "report" not in coordinator._carry_forward
    coordinator.sharesight._respond = original
    good = poll(coordinator)
    stamp = coordinator.data_timestamp
    coordinator.sharesight._respond = malformed
    assert poll(coordinator) is good
    assert coordinator.is_degraded
    assert coordinator.data_timestamp == stamp
    assert coordinator._poll_count == 1
    assert not coordinator.fresh_device_families
    assert not coordinator.fresh_sources


def test_valid_empty_portfolio_is_distinct_from_missing_membership():
    coordinator = staged()
    original = coordinator.sharesight._respond

    def empty(version, path, params):
        if (params or {}).get("report_combined"):
            return {"report": {"value": 0, "holdings": [], "cash_accounts": [], "sub_totals": []}}
        return original(version, path, params)

    coordinator.sharesight._respond = empty
    assert run(first(coordinator))["holdings"] == {"holdings": [], "value": 0}
    coordinator.sharesight._respond = lambda v, p, q: (
        {"portfolios": [{"id": "different"}]} if p == "portfolios" else empty(v, p, q)
    )
    poll(coordinator)
    assert coordinator.is_degraded


def test_failed_day_and_week_cannot_replay_before_rollover():
    coordinator = staged()
    run(first(coordinator))
    run(coordinator.async_finish_startup())
    assert "one-day" in coordinator.data

    def missing_date(version, path, params):
        if (params or {}).get("start_date") == "2026-12-14":
            raise SharesightApiError(status=503, reason="temporary failure")
        return StubClient._respond(version, path, params)

    coordinator.sharesight._respond = missing_date
    assert "one-day" in poll(coordinator)
    assert {"one-day", "one-week"} <= coordinator.stale_sources
    coordinator.portfolio_today = lambda: date(2026, 12, 15)
    data = poll(coordinator)
    assert "one-week" not in data
    assert "one-week" not in coordinator.source_ages
    assert "one-day" in data
    assert not coordinator.stale_sources


def test_scheduled_carry_is_distinct_from_failure_and_recovery():
    coordinator = build()
    run(first(coordinator))
    poll(coordinator)
    assert "watchlist" in coordinator.source_ages
    assert "watchlist" not in coordinator.fresh_sources
    assert "watchlist" not in coordinator.stale_sources
    coordinator._poll_count = SLOW_PERIOD_REFRESH_EVERY
    coordinator.sharesight.failures["watchlist"] = SharesightApiError(status=503, reason="busy")
    poll(coordinator)
    assert "watchlist" in coordinator.stale_sources
    poll(coordinator)
    assert "watchlist" in coordinator.stale_sources
    coordinator.sharesight.failures.clear()
    coordinator._poll_count = SLOW_PERIOD_REFRESH_EVERY * 2
    poll(coordinator)
    assert "watchlist" not in coordinator.stale_sources
    assert "watchlist" in coordinator.fresh_sources


def test_critical_cooldown_advises_ha_and_does_not_repeat_warnings(caplog):
    coordinator = staged()
    coordinator.sharesight.failures["performance"] = SharesightRateLimitError(retry_after=120)
    with caplog.at_level(logging.WARNING), pytest.raises(UpdateFailed) as failure:
        run(first(coordinator))
    assert 115 <= failure.value.retry_after <= 120
    count = len(coordinator.sharesight.requests)
    with pytest.raises(UpdateFailed):
        poll(coordinator)
    assert count == len(coordinator.sharesight.requests)
    assert len([r for r in caplog.records if "cooldown active" in r.message]) == 1


@pytest.mark.parametrize("route", [f"portfolios/{PID}", "performance"])
def test_unreachable_setup_or_poll_uses_ha_transport_failure(route):
    coordinator = staged()
    coordinator.sharesight.failures[route] = TimeoutError()
    failure = getattr(update_coordinator, "UpdateFailedUnreachable", UpdateFailed)
    with pytest.raises(failure):
        run(first(coordinator))


def test_timezone_lookup_runs_once_off_loop_and_refreshes_on_change(monkeypatch):
    coordinator = staged()
    zone_loader = AsyncMock(wraps=dt_util.async_get_time_zone)
    monkeypatch.setattr(dt_util, "async_get_time_zone", zone_loader)
    run(first(coordinator))
    run(coordinator.async_finish_startup())
    zone_loader.assert_awaited_once_with("Australia/Sydney")
    run(coordinator._async_prepare_timezone({"tz_name": "Australia/Adelaide"}))
    assert zone_loader.await_count == 2
    boundary = coordinator.portfolio_start_of_day(date(2026, 12, 15))
    assert boundary.utcoffset().total_seconds() == 10.5 * 3600


def test_cash_and_comparison_do_not_wait_for_trade_history():
    async def simulate():
        coordinator = staged(**{CONF_ENABLE_INDEX_COMPARISON: True})
        await first(coordinator)
        release = asyncio.Event()
        cash_started = asyncio.Event()
        chart_started = asyncio.Event()
        original = coordinator.sharesight.get_api_request

        async def blocked(endpoint, access_token=None):
            path = endpoint[1]
            if path.endswith("trades.json"):
                await release.wait()
            if "cash_account_transactions" in path:
                cash_started.set()
            if path.endswith("performance_index_chart"):
                chart_started.set()
                return {"lines": [], "dates": []}
            return await original(endpoint, access_token)

        coordinator.sharesight.get_api_request = blocked
        worker = asyncio.create_task(coordinator.async_finish_startup())
        try:
            async with asyncio.timeout(2):
                await asyncio.gather(cash_started.wait(), chart_started.wait())
            assert not worker.done()
            assert "trades" not in coordinator.data
        finally:
            release.set()
            await worker
        assert "trades" in coordinator.data
        cash_started.clear()
        release.clear()
        warm = asyncio.create_task(coordinator._async_update_data())
        try:
            async with asyncio.timeout(2):
                await cash_started.wait()
            assert not warm.done()
        finally:
            release.set()
            await warm

    run(simulate())


@pytest.mark.parametrize("action", ["cancel", "replace", "refresh"])
def test_slow_enrichment_cannot_overwrite_newer_data_or_outlive_unload(action):
    async def simulate():
        coordinator = staged()
        original = await first(coordinator)
        waiting, release = asyncio.Event(), asyncio.Event()
        previous = coordinator.sharesight.get_api_request

        async def blocked(endpoint, access_token=None):
            if endpoint[1].endswith("trades.json"):
                waiting.set()
                await release.wait()
            return await previous(endpoint, access_token)

        coordinator.sharesight.get_api_request = blocked
        worker = asyncio.create_task(coordinator.async_finish_startup())
        async with asyncio.timeout(2):
            await waiting.wait()
        if action == "cancel":
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
            assert coordinator.data is original
            coordinator.async_update_listeners.assert_not_called()
        elif action == "replace":
            replacement = {**original, "revision": 2}
            coordinator.data = replacement
            release.set()
            await worker
            assert coordinator.data is replacement
            coordinator.async_update_listeners.assert_not_called()
        else:
            second = asyncio.create_task(coordinator._async_update_data())
            await asyncio.sleep(0)
            assert not second.done()
            release.set()
            await asyncio.gather(worker, second)
            assert coordinator._poll_count == 2
            assert coordinator.data is second.result()
            assert not coordinator.data["activity_events"]
        assert not coordinator.startup_pending
        if action != "refresh":
            assert set(coordinator._carry_forward) == {"report", "portfolios"}
            assert set(coordinator._raw_responses) == {"report", "portfolios"}
            assert coordinator.fresh_sources == {"report", "portfolios"}
            assert not coordinator._cash_transactions_by_account
            assert coordinator._slow_window_fy_bounds is None

    run(simulate())


def test_failed_supplemental_group_preserves_data_and_retries():
    coordinator = staged()
    run(first(coordinator))
    original = coordinator._fetch_cash_transactions
    coordinator._fetch_cash_transactions = AsyncMock(side_effect=ValueError("bad cash"))
    run(coordinator.async_finish_startup())
    assert coordinator.data["report"]["value"] == F.PORTFOLIO_VALUE
    assert coordinator._slow_window_fy_bounds is None
    coordinator._fetch_cash_transactions = original
    assert "cash_account_transactions" in poll(coordinator)
    assert coordinator._slow_window_fy_bounds is not None


@pytest.mark.parametrize("slow", ["chart", "broker", "both", "cancel", "replace", "fail"])
def test_normal_reports_publish_before_slow_opt_ins_without_another_poll(slow):
    async def simulate():
        coordinator = staged(
            **{CONF_ENABLE_BROKER_ALLOCATION: True, CONF_ENABLE_INDEX_COMPARISON: True}
        )
        coordinator.startup_timings["setup"] = 4.17
        await first(coordinator)
        stamp = coordinator.data_timestamp
        release, published = asyncio.Event(), asyncio.Event()
        coordinator.async_update_listeners.side_effect = published.set
        previous = coordinator.sharesight.get_api_request
        calls = []

        async def blocked(endpoint, access_token=None):
            _, path, params, _ = endpoint
            if path.endswith("/performance_index_chart"):
                calls.append("chart")
                if slow != "broker":
                    await release.wait()
                if slow == "fail":
                    raise TimeoutError()
                return {
                    "dates": [params["end_date"]],
                    "lines": [
                        {"label": "Portfolio", "type": "PORTFOLIO", "values": [10032]},
                        {"label": "Index", "type": "BENCHMARK", "values": [10012]},
                    ],
                }
            if (params or {}).get("grouping") == "broker":
                calls.append("broker")
                if slow in {"broker", "both"}:
                    await release.wait()
                return {
                    "report": {
                        "grouping": "broker",
                        "value": 400,
                        "sub_totals": [{"group_name": "Example", "group_id": 1, "value": 300}],
                    }
                }
            return await previous(endpoint, access_token)

        coordinator.sharesight.get_api_request = blocked
        worker = asyncio.create_task(coordinator.async_finish_startup())
        try:
            async with asyncio.timeout(2):
                await published.wait()
            assert coordinator.startup_pending
            assert coordinator.startup_timings["normal_ready"] >= 4.17
            ordinary = coordinator.data
            assert {
                "value_series",
                "trades",
                "one-day",
                "one-week",
                "cash_account_transactions",
            } <= ordinary.keys()
            assert ("index_comparison" in ordinary) == (slow == "broker")
            assert ("broker_allocation" in ordinary) == (slow not in {"broker", "both"})
            assert not ordinary["activity_events"]
            assert not worker.done()
            if slow == "cancel":
                worker.cancel()
            elif slow == "replace":
                coordinator.data = {**ordinary, "revision": 2}
        finally:
            release.set()
            if slow == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await worker
            else:
                await worker
        assert sorted(calls) == ["broker", "chart"]
        assert not coordinator.startup_pending
        assert coordinator._poll_count == 1
        assert coordinator.data_timestamp == stamp
        assert coordinator.data["activity_events_seq"] == ordinary["activity_events_seq"]
        assert (
            sum(
                bool((params or {}).get("report_combined"))
                for _, _, params in coordinator.sharesight.requests
            )
            == 1
        )
        if slow in {"cancel", "replace"}:
            assert coordinator.async_update_listeners.call_count == 1
            assert "comparison_chart" not in coordinator._carry_forward
            assert "comparison_chart" not in coordinator._raw_responses
            if slow == "replace":
                assert coordinator.data["revision"] == 2
            return
        assert coordinator.async_update_listeners.call_count == 2
        assert coordinator.data["broker_allocation"][0]["weight_percent"] == 75
        if slow == "fail":
            assert "index_comparison" not in coordinator.data
            assert any(
                key.endswith("#comparison_chart") for key in coordinator._optional_retry_keys
            )
        else:
            assert coordinator.data["index_comparison"]["index_difference"] == 20

    run(simulate())
