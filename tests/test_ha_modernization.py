"""Portable regressions for HA registry, Recorder, system health and calendar contracts."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.components import recorder
from homeassistant.components.recorder import statistics
from homeassistant.components.sensor import SensorStateClass
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT
import pytest

from custom_components.sharesight import (
    calendar,
    device_trigger,
    registry,
    system_health,
)
from custom_components.sharesight import (
    statistics_import as history,
)
from custom_components.sharesight.button import SharesightRebuildValueHistoryButton
from custom_components.sharesight.const import API_URL_BASE


@pytest.mark.parametrize(
    "payload",
    [
        [{"date": "2026-03-01", "value": 100}],
        {"values": [{"timestamp": "2026-03-01", "value": "100"}]},
        {"portfolio_value_data": [{"on": "2026-03-01", "close": 100}]},
        {"portfolio_value_data": {"chart": {"data": [{"date": "2026-03-01", "value": 100}]}}},
        {"values": {"values": [{"as_at": "2026-03-01", "in_portfolio_currency": {"value": 100}}]}},
        {"2026-03-01": 100},
        {"2026-03-01": {"value": 100}},
    ],
)
def test_backfill_accepts_each_supported_series_envelope(payload):
    assert history._extract_points(
        payload, lambda day: datetime.combine(day, time.min, tzinfo=UTC)
    ) == [(datetime(2026, 3, 1, tzinfo=UTC), 100.0)]


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {"error": "not available", "data": [{"date": "2026-01-01", "value": 1}]},
        {"portfolio_value_data": {"error": True}},
        {"2026-01-01": True},
        [{"date": "2026-01-01", "value": "nan"}],
        {"values": [{"date": "invalid", "value": 100}]},
    ],
)
def test_backfill_ignores_unusable_series(payload):
    assert history._extract_points(payload) == []


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ({"1_value_v2": ("mine", None)}, "sensor.renamed"),
        ({"1_report_value_v2": ("mine", None)}, "sensor.legacy"),
        ({"1_value_v2": ("other", None)}, None),
        ({"1_value_v2": ("mine", "user"), "1_report_value_v2": ("mine", None)}, None),
        ({"1_report_value_v2": ("other", None)}, None),
        ({}, None),
    ],
)
def test_threshold_trigger_and_backfill_use_same_enabled_sensor(monkeypatch, rows, expected):
    entity_ids = {"1_value_v2": "sensor.renamed", "1_report_value_v2": "sensor.legacy"}
    entities = {
        entity_ids[uid]: SimpleNamespace(config_entry_id=owner, disabled_by=disabled)
        for uid, (owner, disabled) in rows.items()
    }
    entity_registry = SimpleNamespace(
        async_get_entity_id=lambda domain, platform, uid: (
            entity_ids.get(uid) if uid in rows else None
        ),
        async_get=entities.get,
    )
    device = SimpleNamespace(config_entry_id="mine", identifiers={("sharesight", "1_portfolio")})
    monkeypatch.setattr(registry.er, "async_get", lambda _: entity_registry)
    monkeypatch.setattr(
        device_trigger.dr, "async_get", lambda _: SimpleNamespace(async_get=lambda _: device)
    )
    entry = SimpleNamespace(data={}, entry_id="mine")
    assert history._value_sensor_entity_id(None, entry, 1) == expected
    assert device_trigger._numeric_target(None, "dev", "1", "portfolio_value") == expected
    triggers = asyncio.run(device_trigger.async_get_triggers(None, "dev"))
    assert [item["type"] for item in triggers] == (["portfolio_value"] if expected else [])


def test_background_history_import_coalesces_then_allows_a_new_manual_job(monkeypatch):
    async def run():
        gate = asyncio.Event()
        jobs = []

        def schedule(_hass, coro, name):
            jobs.append(name)
            return asyncio.create_task(coro)

        async def backfill(*_args):
            await gate.wait()

        monkeypatch.setattr(history, "async_backfill_value_statistics", backfill)
        runtime = SimpleNamespace(backfill_task=None)
        entry = SimpleNamespace(runtime_data=runtime, async_create_background_task=schedule)
        coordinator = SimpleNamespace(entry=entry)
        button = object.__new__(SharesightRebuildValueHistoryButton)
        button.coordinator = coordinator
        button.hass = object()
        first = history.async_schedule_value_statistics(button.hass, entry, coordinator)
        await button.async_press()
        assert runtime.backfill_task is first
        assert jobs == ["sharesight_lts_backfill"]
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert runtime.backfill_task is None
        await button.async_press()
        gate.set()
        await runtime.backfill_task
        assert runtime.backfill_task is None
        assert jobs == ["sharesight_lts_backfill", "sharesight_lts_rebuild"]

    asyncio.run(run())


def test_trends_share_a_recorder_read_and_preserve_existing_hours(monkeypatch):
    today = date(2026, 9, 1)
    coordinator = SimpleNamespace(
        current_date=today,
        portfolio_start_of_day=lambda day: datetime.combine(day, time.min, tzinfo=UTC),
        data={
            "value_series": [
                {"date": (today - timedelta(days=n)).isoformat(), "value": 100 + n}
                for n in range(45, -1, -1)
            ]
        },
    )
    entry = SimpleNamespace(data={"portfolio_id": "123"})
    ids = {"sensor.change_7d_percent", "sensor.change_30d_percent"}
    live = SimpleNamespace(
        attributes={ATTR_UNIT_OF_MEASUREMENT: "%", "state_class": SensorStateClass.MEASUREMENT}
    )
    hass = SimpleNamespace(
        config=SimpleNamespace(components={"recorder"}),
        states=SimpleNamespace(get=lambda _: live),
    )
    existing = datetime(2026, 8, 31, tzinfo=UTC)
    read = AsyncMock(return_value={key: [{"start": existing.timestamp()}] for key in ids})
    metadata = AsyncMock(return_value=[])
    write = Mock()
    monkeypatch.setattr(
        history, "_value_derived_sensor_entity_id", lambda *args: f"sensor.{args[-1]}"
    )
    monkeypatch.setattr(
        recorder, "get_instance", lambda _: SimpleNamespace(async_add_executor_job=read)
    )
    monkeypatch.setattr(statistics, "async_list_statistic_ids", metadata)
    monkeypatch.setattr(statistics, "async_import_statistics", write)
    asyncio.run(history.async_backfill_value_derived_statistics(hass, entry, coordinator))
    metadata.assert_awaited_once_with(hass, ids)
    read.assert_awaited_once()
    assert read.await_args.args[0] is statistics.statistics_during_period
    assert read.await_args.args[4] == ids
    assert {call.args[1]["statistic_id"] for call in write.call_args_list} == ids
    for call in write.call_args_list:
        assert all(row["start"] < existing for row in call.args[2])


def test_calendar_reuses_equivalent_snapshots_and_invalidates_when_values_change():
    payout = {"id": 2, "symbol": "AAA", "paid_on": "2026-08-02", "amount": 23}
    data = {
        "income_report": {
            "payouts": [payout, dict(payout, id=3, state="rejected")],
            "upcoming_payouts": [dict(payout, amount=25)],
        },
        "investment_maturities": [{"id": 1, "maturity_date": "bad"}],
    }
    coordinator = SimpleNamespace(data=data, portfolio_currency="AUD")
    entity = object.__new__(calendar.SharesightDividendCalendar)
    entity._resource_id = "123"
    entity.coordinator = coordinator
    with patch.object(
        calendar.analytics,
        "monetary_amount_details",
        wraps=calendar.analytics.monetary_amount_details,
    ) as amounts:
        events = entity._build_events()
        assert len(events) == 1
        assert events[0].uid == "123_pay_2_2026-08-02"
        original_calls = amounts.call_count
        coordinator.data = {
            "income_report": dict(data["income_report"]),
            "investment_maturities": data["investment_maturities"],
        }
        assert entity._build_events() is events
        assert amounts.call_count == original_calls
        coordinator.data = {"income_report": {"payouts": [dict(payout, amount=37)]}}
        assert entity._build_events()[0].summary == "AAA dividend 37.00 AUD"
        assert amounts.call_count == original_calls + 1


def test_system_health_checks_only_active_environments_and_no_account_details(monkeypatch):
    now = datetime(2026, 12, 10, tzinfo=UTC)

    def make_entry(account_type, *, stale=False, disabled=False):
        return SimpleNamespace(
            data={"account_type": account_type, "portfolio_id": "private"},
            disabled_by="user" if disabled else None,
            runtime_data=SimpleNamespace(
                coordinator=SimpleNamespace(
                    is_degraded=stale,
                    last_update_success=True,
                    lockout_seconds_remaining=0,
                    data_timestamp=now if not stale else now - timedelta(minutes=12),
                )
            ),
        )

    entries = [
        make_entry("standard"),
        make_entry("standard", stale=True),
        make_entry("developer", disabled=True),
    ]
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_entries=lambda domain, include_ignore: entries,
            async_loaded_entries=lambda domain: entries[:2],
        )
    )
    check = Mock(return_value="ok")
    monkeypatch.setattr(system_health.system_health, "async_check_can_reach_url", check)
    registration = Mock()
    system_health.async_register(hass, registration)
    info = asyncio.run(registration.async_register_info.call_args.args[0](hass))
    assert info == {
        "configured_portfolios": 3,
        "loaded_portfolios": 2,
        "degraded_portfolios": 1,
        "last_successful_update": now,
        "can_reach_api": "ok",
    }
    check.assert_called_once_with(hass, API_URL_BASE["standard"])
