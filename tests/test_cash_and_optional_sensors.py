"""Financial integrity and opt-in discovery without real portfolio traffic."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.sharesight import analytics, sensor
from custom_components.sharesight.const import (
    CONF_ENABLE_BROKER_ALLOCATION,
    CONF_ENABLE_CUSTOM_INVESTMENT_MATURITY,
    CONF_ENABLE_INDEX_COMPARISON,
    DOMAIN,
)
from custom_components.sharesight.data import SharesightRuntimeData
from custom_components.sharesight.enum import (
    ALL_HOLDING_DESCRIPTIONS,
    ANALYTICS_SENSOR_DESCRIPTIONS,
    BROKER_SENSOR_DESCRIPTIONS,
    CASH_SENSOR_DESCRIPTIONS,
    INDEX_SENSOR_DESCRIPTIONS,
    MATURITY_SENSOR_DESCRIPTIONS,
    SENSOR_DESCRIPTIONS,
)

from .test_entity_regressions import TODAY, _coordinator, _entry, _sensor
from .test_entity_regressions import stub_device_info as stub_device_info

pytestmark = pytest.mark.usefixtures("stub_device_info")


def metric(key, coordinator, *, group=SENSOR_DESCRIPTIONS, local_name=""):
    description = next(d for d in group if d.key == key or d.translation_key == key)
    return _sensor(description, _entry(), coordinator, local_name=local_name)


def test_same_name_accounts_can_be_reordered_and_renamed():
    first = {"id": 7, "name": "Cash", "value": 100, "payout_gain": 0}
    second = {"id": 8, "name": "Cash", "value": 200, "payout_gain": 11}
    report = {"cash_accounts": [first, second, first]}
    coordinator = _coordinator(data={"report": report})
    entities = [
        metric("cash_income", coordinator, group=CASH_SENSOR_DESCRIPTIONS, local_name=key)
        for key in ("id:7", "id:8")
    ]
    assert len({entity.unique_id for entity in entities}) == 2
    assert [entity.native_value for entity in entities] == [0, 11]
    assert all(not entity.entity_registry_enabled_default for entity in entities)
    assert analytics.cash_summary(report) == {"cash_accounts_count": 2, "total_cash_value": 300}
    report["cash_accounts"] = [second, {**first, "name": "Renamed"}]
    assert [entity.native_value for entity in entities] == [0, 11]
    report["cash_accounts"] = [second]
    assert not entities[0].available and entities[1].available
    assert analytics.cash_identity({"name": "Old"}) == "Old"
    assert analytics.cash_identity(None) is None


def test_migrate_cash_device_without_recreating_entities(monkeypatch):
    device = SimpleNamespace(
        id="old",
        identifiers={(DOMAIN, "123_cash_Deposit")},
        config_entry_id="entry-1",
        is_composite_device=False,
    )
    row = SimpleNamespace(
        platform=DOMAIN,
        entity_id="sensor.user_chosen",
        config_entry_id="entry-1",
        unique_id="123_Deposit_value_cash_accounts_v2",
    )
    devices = Mock()
    devices.async_get_device_by_identifier.side_effect = [device, None]
    entities = Mock()
    entities.async_get_entity_id.return_value = None
    monkeypatch.setattr(sensor.dr, "async_get", lambda hass: devices)
    monkeypatch.setattr(sensor.er, "async_get", lambda hass: entities)
    monkeypatch.setattr(sensor.er, "async_entries_for_device", lambda *a, **kw: [row])
    sensor._migrate_item_registry(object(), _entry(), "123", "cash", "Deposit", "id:90")
    entities.async_update_entity.assert_called_once_with(
        "sensor.user_chosen", new_unique_id="123_id:90_value_cash_accounts_v2"
    )
    devices.async_update_device.assert_called_once_with(
        "old", new_identifiers={(DOMAIN, "123_cash_id:90")}
    )


@pytest.mark.parametrize(
    ("report", "count", "value"),
    [
        ({}, None, None),
        ({"cash_accounts": []}, 0, 0),
        ({"cash_accounts": [{"id": 1, "value": None}, {"id": 2, "value": 9}]}, 2, None),
        ({"cash_accounts": [None]}, None, None),
    ],
)
def test_only_complete_cash_sources_make_totals(report, count, value):
    assert analytics.cash_summary(report) == {
        "cash_accounts_count": count,
        "total_cash_value": value,
    }
    coord = _coordinator(data={"report": report})
    assert metric("total_cash_value", coord).native_value == value
    assert metric("cash_accounts_count", coord).native_value == count


def test_rejected_and_pending_trades_do_not_change_booked_metrics():
    trade = {"holding_id": 1, "transaction_type": "BUY", "quantity": 2, "price": 7, "value": 14}
    rows = [
        {**trade, "state": "confirmed", "confirmed": False},
        {**trade, "state": "rejected", "confirmed": True},
        {**trade, "state": "unconfirmed"},
        {**trade, "confirmed": False},
        trade,
    ]
    envelope = {"trades": rows}
    assert len(analytics.filtered_trades(envelope)["trades"]) == 4
    assert len(envelope["trades"]) == 5
    assert analytics.build_holding_trades(rows, [])["holding:1"]["net_shares"] == 4
    coord = _coordinator(data={"trades": envelope})
    assert metric("total_buy_value", coord).native_value == 28
    assert metric("total_trades", coord).native_value == 2
    coord.data = {"trades": {"trades": [{**trade, "value": None}]}}
    assert metric("total_buy_value", coord).native_value is None
    assert metric("last_trade_value", coord).native_value is None
    coord.data = {"trades": {"trades": []}}
    assert metric("total_buy_value", coord).native_value == 0


@pytest.mark.parametrize("rate", [None, 0, -1, "n/a", float("inf")])
def test_missing_fx_does_not_make_foreign_or_partial_brokerage_look_domestic(rate):
    holdings = [{"id": 1, "code": "A", "currency_code": "USD"}]
    rows = [
        {"holding_id": 1, "brokerage_currency_code": "AUD", "brokerage": 5},
        {"holding_id": 1, "brokerage_currency_code": "USD", "brokerage": 10, "exchange_rate": rate},
    ]
    coord = _coordinator(
        data={
            "holdings": {"holdings": holdings},
            "trades": {"trades": rows},
            "holding_trades": analytics.build_holding_trades(rows, holdings, "AUD"),
        }
    )
    portfolio = metric("total_brokerage", coord)
    holding = metric(
        "holding_brokerage_paid", coord, group=ALL_HOLDING_DESCRIPTIONS, local_name="holding:1"
    )
    assert portfolio.native_value is None and holding.native_value is None
    rows[1]["exchange_rate"] = 0.5
    coord.data["holding_trades"] = analytics.build_holding_trades(rows, holdings, "AUD")
    assert portfolio.native_value == holding.native_value == 25


def test_sold_position_brokerage_uses_exact_all_time_id_and_instrument_currency():
    sold = {"id": 77, "code": "A", "instrument_currency": {"code": "USD"}}
    fee = {
        "holding_id": "77",
        "state": "confirmed",
        "brokerage": 10,
        "brokerage_currency_code": "USD",
        "exchange_rate": 0.5,
    }
    report = {"portfolio_id": 123, "include_sales": True, "holdings": [sold, sold]}
    coord = _coordinator(
        data={
            "holdings": {"holdings": [{"id": 1, "code": "A", "currency_code": "EUR"}]},
            "trades": {"trades": [fee, {"brokerage": 4, "brokerage_currency_code": "AUD"}]},
            "all_time": report,
        }
    )
    total = metric("total_brokerage", coord)
    assert total.native_value == 24
    fee["exchange_rate"] = None
    assert total.native_value is None
    fee["exchange_rate"] = 0.5
    fee["brokerage_currency_code"] = "GBP"
    assert total.native_value is None
    fee["brokerage_currency_code"] = "USD"
    for invalid in (
        {"portfolio_id": 999},
        {"include_sales": False},
        {"error": "incomplete"},
        {"holdings": [None, {**sold, "id": 78}]},
        {"holdings": [{**sold, "holding_id": 78}]},
        {"holdings": [{**sold, "instrument_currency": None, "currency_code": "USD"}]},
        {"holdings": [sold, {**sold, "instrument_currency": {"code": "EUR"}}, sold]},
    ):
        coord.data["all_time"] = {**report, **invalid}
        assert total.native_value is None


def test_opening_fallback_matches_period_and_preserves_verified_zero():
    prior = (TODAY - timedelta(days=1)).isoformat()
    report = {"start_date": TODAY.isoformat(), "include_sales": True}
    coord = _coordinator(data={"one-week": report, "opening_values": {"one-day": 88}})
    value = metric("weekly_start_value", coord)
    assert value.native_value is None
    coord.data["opening_values"]["one-week"] = 42
    assert value.native_value == 42
    coord.data["value_series"] = {"values": {prior: 0}}
    assert value.native_value == 42
    coord.data["value_series"] = {"values": {prior: 71}}
    assert value.native_value == 42
    coord.data["opening_values"]["one-week"] = 0
    assert value.native_value == 0
    coord.data["opening_values"].clear()
    assert value.native_value == 71
    coord.data["opening_values"]["one-week"] = 42
    report["start_value"] = 0
    assert value.native_value == 0


def test_verified_opening_close_and_no_interpolation_or_guessing():
    prior = (TODAY - timedelta(days=1)).isoformat()
    report = {"start_date": TODAY.isoformat(), "include_sales": True, "portfolio_id": 1}

    def opening(series):
        return analytics.opening_valuation(report, series, TODAY, "AUD")

    assert opening({"chart": {"data": [{"timestamp": prior, "value": 100}]}}) == 100
    assert opening({"values": {prior: 0}}) == 0
    assert opening([{"date": prior, "in_portfolio_currency": {"value": 4, "currency": "AUD"}}]) == 4
    assert opening([{"date": TODAY.isoformat(), "value": 100}]) is None
    assert opening([{"timestamp": prior + "T13:00:00Z", "value": 100}]) is None
    assert opening([{"date": prior, "value": 1}, {"date": prior, "value": 2}]) is None
    assert opening({"currency_code": "USD", "values": {prior: 1}}) is None
    assert opening({"portfolio_id": 2, "values": {prior: 1}}) is None
    report["include_sales"] = False
    assert opening({"values": {prior: 100}}) is None
    report["start_value"] = 0
    assert opening({"values": {prior: 100}}) == 0


def test_new_entities_distinguish_startup_zero_and_missing_data():
    coord = _coordinator(
        data={"report": {}, "portfolio_analytics": {"price_timestamp_coverage_percent": 0}}
    )
    coord.startup_pending = True
    coverage = metric("price_timestamp_coverage", coord, group=ANALYTICS_SENSOR_DESCRIPTIONS)
    index = metric("portfolio_index", coord, group=INDEX_SENSOR_DESCRIPTIONS)
    broker = metric(
        "broker_weight_percent", coord, group=BROKER_SENSOR_DESCRIPTIONS, local_name="42"
    )
    maturity = metric("next_investment_maturity", coord, group=MATURITY_SENSOR_DESCRIPTIONS)
    for entity in (coverage, index, broker, maturity, metric("total_trades", coord)):
        assert not entity.available
        assert entity.native_value is None
    coord.startup_pending = False
    coord.data.update(
        {
            "broker_allocation": [{"id": 42, "name": "Broker", "value": 40, "weight_percent": 0}],
            "index_comparison": {"portfolio_index": 10100, "date": TODAY.isoformat()},
            "investment_maturities": [],
        }
    )
    assert coverage.native_value == 0
    assert index.available and index.native_value == 10100
    assert index.extra_state_attributes == {"observation_date": TODAY.isoformat()}
    assert broker.available and broker.native_value == 0
    assert maturity.available and maturity.native_value is None
    coord.data["broker_allocation"] = []
    assert not broker.available
    coord.data["investment_maturities"] = [
        {"maturity_date": (TODAY + timedelta(days=offset)).isoformat()}
        for offset in (-3, 0, 30, 31, 90, 91)
    ]
    assert maturity.native_value == TODAY
    assert (
        metric("upcoming_maturities_30d", coord, group=MATURITY_SENSOR_DESCRIPTIONS).native_value
        == 2
    )
    assert (
        metric("upcoming_maturities_90d", coord, group=MATURITY_SENSOR_DESCRIPTIONS).native_value
        == 4
    )


def test_plan_limited_rows_preserve_unknown_transaction_counts():
    rows = [
        {"id": 1, "limited": False, "number_of_unconfirmed_transactions": "2"},
        {"id": 2, "limited": True},
    ]
    coord = _coordinator(data={"report": {"holdings": rows}, "holdings": {"holdings": rows}})
    assert metric("limited_holdings_count", coord).native_value == 1
    assert metric("unconfirmed_transactions", coord).native_value is None
    assert (
        metric(
            "holding_unconfirmed_transactions",
            coord,
            group=ALL_HOLDING_DESCRIPTIONS,
            local_name="holding:1",
        ).native_value
        == 2
    )
    rows[1]["number_of_unconfirmed_transactions"] = 0
    assert metric("unconfirmed_transactions", coord).native_value == 2


@pytest.mark.parametrize("enabled", [False, True])
def test_discovery_uses_opt_ins_and_never_duplicates_brokers_or_cash(monkeypatch, enabled):
    coord = _coordinator(
        data={
            "report": {
                "cash_accounts": [
                    {"id": 1, "name": "Cash", "value": 2},
                    {"id": 2, "name": "Cash", "value": 3},
                ]
            }
        }
    )
    callbacks = []
    coord.async_add_listener = callbacks.append
    entry = _entry()
    entry.options = dict.fromkeys(
        (
            CONF_ENABLE_BROKER_ALLOCATION,
            CONF_ENABLE_INDEX_COMPARISON,
            CONF_ENABLE_CUSTOM_INVESTMENT_MATURITY,
        ),
        enabled,
    )
    entry.async_on_unload = Mock()
    entry.runtime_data = SharesightRuntimeData(coord, None, "123", False)
    entities = []
    asyncio.run(sensor.async_setup_entry(None, entry, entities.extend))
    assert len([e for e in entities if e._device_group == "cash"]) == 10
    assert len([e for e in entities if e._sub_key == "investment_maturities"]) == (
        3 if enabled else 0
    )
    assert len([e for e in entities if e._sub_key == "index_comparison"]) == (3 if enabled else 0)
    coord.data["broker_allocation"] = [
        {"id": 2, "name": "North", "value": 22, "weight_percent": 10}
    ]
    callbacks[0]()
    callbacks[0]()
    brokers = [e for e in entities if e._sub_key == "broker_allocation"]
    assert len(brokers) == (2 if enabled else 0)
    assert len({entity.unique_id for entity in entities}) == len(entities)
    if enabled:
        assert brokers[0].translation_placeholders == {"broker": "North"}
        assert [entity.native_value for entity in brokers] == [22, 10]


def test_metadata_is_always_scoped_to_the_selected_portfolio():
    coord = _coordinator(
        data={
            "portfolios": [
                {"id": 9, "user_id": 101, "name": "Other"},
                {"id": 123, "user_id": 102, "name": "Selected"},
            ]
        }
    )
    assert metric("user_id", coord).native_value == 102
    assert metric("portfolio_name", coord).native_value == "Selected"
    coord.data["portfolios"].pop()
    assert metric("portfolio_name", coord).native_value is None
