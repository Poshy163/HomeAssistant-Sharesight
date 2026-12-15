"""Portfolio event transitions, payout windows, and all-day calendar ranges."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from homeassistant.const import ATTR_RESTORED, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import State
from homeassistant.util import dt as dt_util
import pytest

from custom_components.sharesight import device_trigger
from custom_components.sharesight.binary_sensor import SharesightDividendImminent
from custom_components.sharesight.calendar import SharesightDividendCalendar
from custom_components.sharesight.const import CONF_ENABLE_CUSTOM_INVESTMENT_MATURITY
from custom_components.sharesight.event import SharesightActivityEvent

from . import fixtures as F
from .test_coordinator import TODAY, make_coordinator


def _activity(coordinator, **blocks):
    snapshot = F.coordinator_data() | blocks
    coordinator._post_process(snapshot, TODAY)
    coordinator.data = snapshot
    return snapshot["activity_events"]


def test_trade_confirmation_fires_only_on_confirmed_state():
    coordinator = make_coordinator()
    _activity(coordinator, trades={"trades": []})
    row = dict(F.TRADES[0], confirmed=True, state="unconfirmed")
    assert "trade_confirmed" not in _activity(coordinator, trades={"trades": [row]})
    row["state"] = "rejected"
    assert "trade_confirmed" not in _activity(coordinator, trades={"trades": [row]})
    row["state"] = "confirmed"
    assert len(_activity(coordinator, trades={"trades": [row, row]})["trade_confirmed"]) == 1
    assert "trade_confirmed" not in _activity(coordinator, trades={"trades": [row]})


def test_holding_events_survive_the_limit_and_keep_holding_identity():
    coordinator = make_coordinator()

    def report(rows):
        return dict(F.performance_report(), holdings=rows)

    _activity(coordinator, report=report([]))
    rows = [dict(F.OPEN_HOLDINGS[0], id=i + 1) for i in range(25)]
    first = _activity(coordinator, report=report(rows))
    second = _activity(coordinator, report=report([]))
    third = _activity(coordinator, report=report([]))
    opened = first["holding_opened"] + second["holding_opened"]
    closed = second["holding_closed"] + third["holding_closed"]
    assert len(first["holding_opened"]) == len(second["holding_closed"]) == 20
    assert (
        {row["holding_id"] for row in opened}
        == {row["holding_id"] for row in closed}
        == set(range(1, 26))
    )
    assert all(row["symbol"] and row["market"] for row in closed)


@pytest.mark.parametrize(
    "bad_row", [None, {}, {"symbol": "AAA"}, {"id": 9, "instrument": "broken"}]
)
def test_partial_holding_rows_never_publish_a_sale(bad_row):
    coordinator = make_coordinator()
    _activity(coordinator)
    previous = coordinator.data["holdings"]
    events = _activity(coordinator, report=dict(F.performance_report(), holdings=[bad_row]))
    assert coordinator.data["holdings"] == previous
    assert coordinator.data["report"]["holdings"] == previous["holdings"]
    assert "holding_closed" not in events
    assert "holding_opened" not in _activity(coordinator)
    assert "holding_closed" in _activity(
        coordinator, report=dict(F.performance_report(), holdings=[])
    )


def test_daily_rollover_requires_a_forward_report_date_and_real_value():
    coordinator = make_coordinator()
    yesterday = (TODAY - timedelta(days=1)).isoformat()
    older = (TODAY - timedelta(days=2)).isoformat()
    gains = {"total_gain": 2, "total_gain_percent": 20}
    _activity(coordinator, **{"one-day": dict(gains, end_date=yesterday, value=10)})
    for day in [
        {},
        dict(gains, end_date="invalid", value=20),
        dict(gains, end_date=older, value=5),
        dict(gains, end_date=TODAY.isoformat(), value=None),
        {"end_date": TODAY.isoformat(), "value": 12},
    ]:
        assert "daily_close" not in _activity(coordinator, **{"one-day": day})
    result = _activity(
        coordinator, **{"one-day": dict(gains, end_date=TODAY.isoformat(), value=12)}
    )
    assert result["daily_close"][0]["date"] == TODAY.isoformat()
    assert result["daily_close"][0]["value"] == 12
    assert "daily_close" not in _activity(
        coordinator, **{"one-day": dict(gains, end_date=TODAY.isoformat(), value=13)}
    )


def test_forward_queries_merge_overlaps_and_keep_payment_after_ex_date():
    coordinator = make_coordinator()
    by_key = {e.key: e for e in coordinator._optional_endpoints(TODAY)}
    assert by_key["upcoming_payouts"].params["use_date"] == "ex_date"
    assert by_key["upcoming_payments"].params["use_date"] == "paid_on"
    assert by_key["upcoming_payouts"].refresh_every == by_key["upcoming_payments"].refresh_every
    after_ex = dict(
        F.UPCOMING_PAYOUTS[0], id=54, goes_ex_on=(TODAY - timedelta(days=1)).isoformat()
    )
    ex_only = dict(F.UPCOMING_PAYOUTS[1], paid_on=None)
    both = F.UPCOMING_PAYOUTS[0]
    _activity(
        coordinator,
        upcoming_payouts={"payouts": [ex_only, both]},
        upcoming_payments={"payouts": [both, after_ex]},
    )
    income = coordinator.data["income_report"]
    assert income["upcoming_payouts"] == [ex_only, both, after_ex]
    assert income["upcoming_payments_available"] and income["upcoming_ex_dates_available"]
    _activity(
        coordinator, upcoming_payouts={"payouts": [ex_only]}, upcoming_payments={"invalid": []}
    )
    income = coordinator.data["income_report"]
    assert income["upcoming_payouts_available"] and not income["upcoming_payments_available"]


@pytest.mark.parametrize("missing", ["upcoming_payments", "upcoming_payouts"])
def test_partial_future_payouts_cannot_establish_a_count_or_cash_forecast(missing):
    coordinator = make_coordinator()
    forward = {"upcoming_payments": {"payouts": []}, "upcoming_payouts": {"payouts": []}}
    forward[missing] = {"payouts": [None]}
    _activity(coordinator, **forward)
    income = coordinator.data["income_report"]
    assert income["upcoming_payouts_available"] and not income["upcoming_payouts_complete"]
    assert income["announced_income"] is None
    assert income["income_30d"] is None
    assert income["forward_annual_income"] is None


def test_ex_date_sensor_only_excludes_imminent_events_with_ex_date_coverage():
    coordinator = make_coordinator()
    entity = object.__new__(SharesightDividendImminent)
    entity.coordinator = coordinator
    next_ex = dict(F.UPCOMING_PAYOUTS[0], goes_ex_on=TODAY.isoformat())
    _activity(coordinator, upcoming_payouts=None, upcoming_payments={"payouts": []})
    assert not entity.available and entity.is_on is None
    _activity(coordinator, upcoming_payouts=None, upcoming_payments={"payouts": [next_ex]})
    assert entity.available and entity.is_on is True
    _activity(coordinator, upcoming_payouts={"payouts": []}, upcoming_payments=None)
    assert entity.available and entity.is_on is False


def test_maturities_are_opt_in_and_calendar_filters_all_day_events():
    coordinator = make_coordinator()
    assert all(e.key != "custom_investments" for e in coordinator._optional_endpoints(TODAY))
    coordinator = make_coordinator(options={CONF_ENABLE_CUSTOM_INVESTMENT_MATURITY: True})
    source = next(
        e for e in coordinator._optional_endpoints(TODAY) if e.key == "custom_investments"
    )
    assert source.params == {"portfolio_id": str(F.PORTFOLIO_ID)}
    assert source.refresh_every > 1
    row = {
        "portfolio": {"id": F.PORTFOLIO_ID},
        "id": 12,
        "name": "Term deposit",
        "maturity_date": "2026-08-27",
    }
    _activity(
        coordinator,
        payouts={},
        upcoming_payouts={},
        upcoming_payments={},
        custom_investments={"custom_investments": [row, dict(row, portfolio={"id": 998})]},
    )
    calendar = object.__new__(SharesightDividendCalendar)
    calendar.coordinator = coordinator
    calendar._resource_id = str(F.PORTFOLIO_ID)
    assert calendar.available
    assert len(calendar._build_events()) == 1
    assert calendar._build_events()[0].summary == "Term deposit matures"
    timezone = ZoneInfo("Australia/Adelaide")
    day = datetime(2026, 8, 27, tzinfo=timezone)

    def get(start, end):
        return asyncio.run(calendar.async_get_events(None, start, end))

    with patch.object(dt_util, "DEFAULT_TIME_ZONE", timezone):
        assert len(get(day + timedelta(hours=12), day + timedelta(hours=18))) == 1
        assert len(get(day - timedelta(days=1), day + timedelta(hours=1))) == 1
        assert not get(day - timedelta(days=1), day)
        assert not get(day + timedelta(days=1), day + timedelta(days=2))


def test_event_entity_publishes_availability_without_replaying_cached_records():
    entity = object.__new__(SharesightActivityEvent)
    entity._last_fired_seq = None
    entity._was_unavailable = False
    entity._trigger_event = Mock()
    record = {"symbol": "TEST"}
    entity.coordinator = SimpleNamespace(
        last_update_success=True,
        data={"activity_events_seq": 1, "activity_events": {"trade_confirmed": [record]}},
    )
    entity.async_write_ha_state = Mock()
    entity._handle_coordinator_update()
    entity.coordinator.last_update_success = False
    entity._handle_coordinator_update()
    entity.coordinator.last_update_success = True
    entity._handle_coordinator_update()
    assert entity.async_write_ha_state.call_count == 3
    assert entity._trigger_event.call_count == 1


def test_device_activity_trigger_ignores_restore_and_attribute_only_changes(monkeypatch):
    callback = Mock()
    hass = Mock()

    def track(_hass, _entities, handler):
        callback.side_effect = handler
        return Mock()

    monkeypatch.setattr(device_trigger, "_portfolio_id_for_device", lambda *_: "123")
    monkeypatch.setattr(
        device_trigger.er,
        "async_get",
        lambda _: Mock(async_get_entity_id=lambda *_: "event.sample"),
    )
    monkeypatch.setattr(device_trigger, "async_track_state_change_event", track)

    async def action(*args):
        pass

    asyncio.run(
        device_trigger._attach_event_trigger(
            hass, {"type": "dividend_paid", "device_id": "abc"}, action, {"trigger_data": {}}
        )
    )

    def state(value, **attributes):
        return State("event.sample", value, {"event_type": "dividend_paid", **attributes})

    event = state(datetime.now(UTC).isoformat())
    for old, new in [
        (None, event),
        (state(STATE_UNAVAILABLE), event),
        (state(STATE_UNKNOWN), state(event.state, **{ATTR_RESTORED: True})),
        (event, event),
        (event, state(STATE_UNAVAILABLE)),
    ]:
        callback(SimpleNamespace(data={"old_state": old, "new_state": new}))
    hass.async_run_hass_job.assert_not_called()
    callback(SimpleNamespace(data={"old_state": state(STATE_UNKNOWN), "new_state": event}))
    hass.async_run_hass_job.assert_called_once()
