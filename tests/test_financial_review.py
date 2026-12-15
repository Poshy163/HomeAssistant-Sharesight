"""Regression cases for Sharesight amounts, reporting windows and source coverage."""

from datetime import date, timedelta

import pytest

from custom_components.sharesight import analytics
from custom_components.sharesight.enum import BENCHMARK_SENSOR_DESCRIPTIONS, SENSOR_DESCRIPTIONS

from .test_coordinator import post_processed
from .test_entity_regressions import _coordinator, _entry, _sensor
from .test_entity_regressions import stub_device_info as stub_device_info

TODAY = date(2026, 11, 19)


def sensor_for(key, sub_key, data):
    description = next(d for d in SENSOR_DESCRIPTIONS if (d.key, d.sub_key) == (key, sub_key))
    coordinator = _coordinator(data=data)
    coordinator.current_date = TODAY
    return _sensor(description, _entry(), coordinator)


@pytest.mark.parametrize("rate,expected", [(0.5, 20), (None, None)])
@pytest.mark.parametrize(
    "key",
    [
        "dividends_30d",
        "dividends_ytd",
        "dividends_ttm",
        "dividend_yield_ttm_percent",
        "largest_dividend_amount",
        "next_dividend_amount",
    ],
)
def test_foreign_payout_uses_report_currency(key, rate, expected, stub_device_info):
    payout = {
        "amount": 10,
        "currency": "USD",
        "exchange_rate": rate,
        "paid_on": TODAY.isoformat(),
        "goes_ex_on": (TODAY - timedelta(days=3)).isoformat(),
    }
    entity = sensor_for(
        key,
        "income_report",
        {
            "report": {"value": 100},
            "income_report": {"payouts": [payout], "upcoming_payouts": [payout]},
        },
    )
    assert entity.native_value == expected


@pytest.mark.parametrize("source", ["one-week", "report"])
def test_opening_balance_requires_observed_value(source, stub_device_info):
    data = {source: {"value": 1500, "total_gain": 0}}
    entity = sensor_for("start_value", source, data)
    assert entity.native_value is None
    data[source]["start_value"] = 1000
    assert entity.native_value == 1000


def test_all_foreign_holdings_and_missing_dividend_feed():
    holdings = [{"id": 1, "instrument_code": "ABC", "currency_code": "USD", "value": 100}]
    unknown = analytics.build_portfolio_analytics(holdings, {}, {}, TODAY, None, "AUD")
    assert unknown["fx_exposure_percent"] == 100
    assert unknown["weighted_yield"] is None
    assert unknown["yield_coverage_percent"] == 0
    empty = analytics.build_portfolio_analytics(holdings, {}, {}, TODAY, {}, "AUD")
    assert empty["weighted_yield"] == 0
    assert empty["yield_coverage_percent"] == 100


def test_missing_foreign_fx_is_unknown_for_ttm_and_projection():
    holdings = [{"id": 1, "instrument_code": "ABC", "currency_code": "USD", "value": 100}]
    payouts = [{"holding_id": 1, "amount": 10, "currency": "USD", "paid_on": TODAY.isoformat()}]
    income = analytics.build_holding_income(payouts, holdings, TODAY, portfolio_currency="AUD")
    assert income["ABC"]["last_dividend_amount"] is None
    assert income["ABC"]["ttm_income"] is None
    report = analytics.build_portfolio_analytics(holdings, {}, {}, TODAY, income, "AUD")
    assert report["weighted_yield"] is None
    assert report["yield_coverage_percent"] == 0
    forecast = analytics.build_income_forecast([], income, 100, TODAY)
    assert forecast["forward_annual_income"] is None
    assert forecast["announced_income"] == 0


def test_forecast_subtracts_only_announcements_in_each_window():
    payouts = [
        {"symbol": "ABC", "amount": 50, "paid_on": (TODAY + timedelta(days=102)).isoformat()}
    ]
    forecast = analytics.build_income_forecast(payouts, {"ABC": {"ttm_income": 365}}, 1000, TODAY)
    assert forecast["income_30d"] == 30
    assert forecast["income_90d"] == 90
    assert forecast["forward_annual_income"] == 365
    assert analytics.build_income_forecast(None, {}, 1000, TODAY)["announced_income"] is None


def test_sold_ticker_does_not_offset_a_different_holdings_run_rate():
    live = {"holding_key": "holding:7", "ttm_income": 365}
    income = {"holding:7": live, "ABC": live}
    payout = {"symbol": "ABC", "holding_id": 6, "amount": 50, "paid_on": TODAY.isoformat()}
    forecast = analytics.build_income_forecast([payout], income, 1000, TODAY, {"holding:7"})
    assert forecast["forward_annual_income"] == 415


def test_cash_contributions_keep_native_currency_and_source_coverage(stub_device_info):
    data = {"report": {"value": 1000}}
    entity = sensor_for("net_investment_gain", "contributions", data)
    assert entity.native_value is None
    transactions = {"cash_account_transactions": []}
    data["cash_account_transactions"] = transactions
    data["contributions"] = analytics.build_contributions_summary(transactions, "AUD")
    assert data["contributions"]["net_contributions"] == 0
    assert entity.native_value is None
    tx = {"type_name": "DEPOSIT", "amount": 100, "currency_code": "USD"}
    transactions["cash_account_transactions"].append(tx)
    data["contributions"] = analytics.build_contributions_summary(transactions, "AUD")
    assert data["contributions"]["contribution_count"] == 1
    assert entity.native_value is None
    tx["exchange_rate"] = 0.5
    data["contributions"] = analytics.build_contributions_summary(transactions, "AUD")
    assert entity.native_value == 800


def test_labels_include_cash_in_the_weight_and_preserve_unknown_valuation():
    holdings = [{"value": 50, "labels": ["Invested"]}]
    assert analytics.build_label_allocation(holdings, portfolio_value=100)[0]["percentage"] == 50
    assert analytics.build_label_allocation(holdings, portfolio_value=None)[0]["percentage"] is None
    holdings.append({"value": None, "labels": ["Invested"]})
    allocation = analytics.build_label_allocation(holdings, portfolio_value=100)[0]
    assert allocation == {
        "label": "Invested",
        "value": None,
        "percentage": None,
        "holding_count": 2,
    }


def test_coordinator_cash_and_dividend_coverage_reaches_sensors(stub_device_info):
    data = post_processed(
        payouts=None,
        upcoming_payouts={"payouts": []},
        upcoming_payments={"payouts": []},
        cash_account_transactions={
            "cash_account_transactions": [
                {"type_name": "DEPOSIT", "amount": 100, "currency_code": "USD"},
            ]
        },
    )
    assert data["contributions"]["net_contributions"] is None
    assert data["portfolio_analytics"]["weighted_yield"] is None
    assert data["income_report"]["announced_income"] == 0
    assert data["income_report"]["forward_annual_income"] is None
    assert sensor_for("dividends_ytd", "income_report", data).available is False
    assert sensor_for("net_investment_gain", "contributions", data).native_value is None


@pytest.mark.parametrize(
    "lifetime_changes,expected",
    [
        ({}, 2.5),
        ({"include_sales": False}, None),
        ({"start_date": "2025-01-02"}, None),
        ({"end_date": "2026-11-18"}, None),
        ({"percentages_annualised": False}, None),
        ({"interest_method": "compound"}, None),
    ],
)
def test_excess_return_compares_matching_lifetime_reports(
    lifetime_changes, expected, stub_device_info
):
    period = {
        "start_date": "2025-01-01",
        "end_date": TODAY.isoformat(),
        "percentages_annualised": True,
        "interest_method": "simple",
    }
    data = {
        "report": {**period, "total_gain_percent": 50},
        "all_time": {
            **period,
            "total_gain_percent": 12.5,
            "include_sales": True,
            **lifetime_changes,
        },
        "benchmark": {**period, "total_gain_percent": 10},
    }
    description = next(
        d for d in BENCHMARK_SENSOR_DESCRIPTIONS if d.key == "benchmark_excess_return_percent"
    )
    entity = _sensor(description, _entry(), _coordinator(data=data))
    assert entity.native_value == expected
