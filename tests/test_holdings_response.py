"""The holdings action exposes portfolio-currency returns from the cached report."""

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.sharesight import services


def get_holdings(monkeypatch, report, holdings, **options):
    coordinator = SimpleNamespace(
        data={"report": report, "holdings": {"holdings": holdings}},
        portfolio_currency="AUD",
    )
    monkeypatch.setattr(services, "_resolve_coordinator", lambda *_: coordinator)
    call = SimpleNamespace(data=services.GET_HOLDINGS_SCHEMA(options))
    return asyncio.run(services._get_holdings(None, call))


def test_holding_return_breakdown_preserves_zero_and_portfolio_currency(monkeypatch):
    holding = {
        "symbol": "ABC",
        "instrument_currency": {"code": "USD"},
        "market": "NASDAQ",
        "value": 300,
        "quantity": 50,
        "capital_gain": 10,
        "capital_gain_percent": 4,
        "payout_gain": 0,
        "payout_gain_percent": 0,
        "currency_gain": "-2.5",
        "currency_gain_percent": -1,
        "total_gain": 7.5,
        "total_gain_percent": 3,
        "number_of_unconfirmed_transactions": "0",
    }
    result = get_holdings(monkeypatch, {"value": 400, "cash_accounts": [{"value": 100}]}, [holding])
    row = result["holdings"][0]
    assert result["count"] == 1
    assert row["symbol"] == "ABC"
    assert row["currency"] == "AUD"
    assert row["instrument_currency"] == "USD"
    assert row["quantity"] == 50
    assert row["capital_gain"] == 10
    assert row["capital_gain_percent"] == 4
    assert row["payout_gain"] == row["payout_gain_percent"] == 0
    assert row["currency_gain"] == -2.5
    assert row["currency_gain_percent"] == -1
    assert row["total_gain"] == 7.5
    assert row["total_gain_percent"] == 3
    assert row["weight_percent"] == 75
    assert row["unconfirmed_transactions"] == 0


@pytest.mark.parametrize("report", [None, {}, {"value": 0}])
def test_missing_amounts_and_invalid_counts_stay_unknown(monkeypatch, report):
    holdings = [
        {"symbol": "A", "value": 0, "total_gain": "NaN", "currency_gain": False},
        {"symbol": "B", "number_of_unconfirmed_transactions": 1.5},
        {"symbol": "C", "number_of_unconfirmed_transactions": -1},
    ]
    for row in get_holdings(monkeypatch, report, holdings)["holdings"]:
        assert row["weight_percent"] is None
        assert row["currency_gain"] is None
        assert row["total_gain"] is None
        assert row["payout_gain"] is None
        assert row["unconfirmed_transactions"] is None


def test_holding_currency_accepts_flat_codes_and_missing_instrument_metadata(monkeypatch):
    result = get_holdings(
        monkeypatch,
        {},
        [
            {"symbol": "A", "instrument_currency": "usd", "instrument": "incomplete"},
            {"symbol": "B", "instrument_currency": [], "currency_code": "GBP", "instrument": []},
            {"instrument": ["incomplete"]},
        ],
        sort_by="symbol",
    )
    assert [(row["symbol"], row["instrument_currency"]) for row in result["holdings"]] == [
        ("", None),
        ("A", "USD"),
        ("B", "GBP"),
    ]


@pytest.mark.parametrize(
    ("field", "source", "values"),
    [
        ("total_gain", "total_gain", [-2, 0, -10]),
        ("total_gain_percent", "total_gain_percent", [-2, 0, -10]),
        ("currency_gain", "currency_gain", [-2, 0, -10]),
        ("currency_gain_percent", "currency_gain_percent", [-2, 0, -10]),
        ("payout_gain", "payout_gain", ["2", "10", "0"]),
        ("payout_gain_percent", "payout_gain_percent", ["2", "10", "0"]),
        ("unconfirmed_transactions", "number_of_unconfirmed_transactions", ["2", "10", "0"]),
        ("weight_percent", "value", [20, 50, 0]),
    ],
)
def test_new_sort_keys_rank_numerically_and_keep_unknown_last(monkeypatch, field, source, values):
    holdings = [{"symbol": "MISSING"}]
    holdings.extend(
        {"symbol": symbol, source: value} for symbol, value in zip("ABC", values, strict=True)
    )
    result = get_holdings(monkeypatch, {"value": 100}, holdings, sort_by=field, limit=3)
    assert [row["symbol"] for row in result["holdings"]] == ["B", "A", "C"]
    assert result["count"] == 3
