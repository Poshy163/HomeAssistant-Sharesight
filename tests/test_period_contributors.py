"""Coverage for the daily and weekly holding contributors in portfolio summaries."""

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest

from custom_components.sharesight import services


def test_summary_uses_each_periods_total_gain_and_preserves_existing_movers(monkeypatch):
    asx = {"id": 1, "symbol": "ABC", "market": "ASX", "capital_gain": 500}
    nyse = {"id": 2, "instrument": {"code": "ABC", "market_code": "NYSE", "currency_code": "USD"}}
    day = {
        "start_date": "2026-12-03",
        "end_date": "2026-12-03",
        "currency": {"code": "AUD"},
        "holdings": [
            {**asx, "total_gain": 0, "total_gain_percent": 0},
            {**nyse, "total_gain": "3.50", "total_gain_percent": "0.75"},
        ],
    }
    week = {
        "start_date": "2026-11-30",
        "end_date": "2026-12-03",
        "holdings": [{**asx, "total_gain": -2}, {**nyse, "total_gain": -23}],
    }
    coordinator = SimpleNamespace(
        current_date=date(2026, 12, 3),
        portfolio_currency="AUD",
        data={"holdings": {"holdings": [asx]}, "one-day": day, "one-week": week},
    )
    monkeypatch.setattr(services, "_resolve_coordinator", lambda *_: coordinator)
    summary = asyncio.run(services._get_portfolio_summary(None, SimpleNamespace(data={})))
    assert summary["top_mover"]["amount"] == summary["worst_mover"]["amount"] == 500
    assert summary["contributors"]["day"] == {
        "start_date": "2026-12-03",
        "end_date": "2026-12-03",
        "currency": "AUD",
        "holding_count": 2,
        "ranked_count": 2,
        "top": {
            "holding_key": "holding:2",
            "symbol": "ABC",
            "market": "NYSE",
            "total_gain": 3.5,
            "total_gain_percent": 0.75,
        },
        "bottom": {
            "holding_key": "holding:1",
            "symbol": "ABC",
            "market": "ASX",
            "total_gain": 0,
            "total_gain_percent": 0,
        },
    }
    weekly = summary["contributors"]["week"]
    assert (weekly["start_date"], weekly["end_date"]) == ("2026-11-30", "2026-12-03")
    assert weekly["currency"] == "AUD"
    assert weekly["top"]["total_gain"] == -2
    assert weekly["bottom"]["total_gain"] == -23
    assert weekly["bottom"]["total_gain_percent"] is None


def test_contributors_rank_only_identifiable_rows_with_finite_amounts():
    rows = [
        {"symbol": "B", "market": "ASX", "total_gain": 0},
        {"symbol": "A", "market": "NYSE", "total_gain": 0},
        {"symbol": "C", "total_gain": "NaN"},
        {"symbol": "D", "total_gain": True},
        {"symbol": "E"},
        {"total_gain": 50},
        {"instrument": "malformed", "total_gain": -200},
    ]
    report = {"start_date": "missing", "holdings": rows}
    result = services._period_contributors({"report": report}, None)
    assert result["start_date"] is result["end_date"] is result["currency"] is None
    assert (result["holding_count"], result["ranked_count"]) == (7, 2)
    assert result["top"]["holding_key"] == "ASX:B"
    assert result["bottom"]["holding_key"] == "NYSE:A"
    rows.reverse()
    assert services._period_contributors(report, None) == result


@pytest.mark.parametrize("report", [None, {"error": "unavailable"}, {}, {"holdings": None}])
def test_missing_report_is_distinct_from_an_empty_holdings_list(report):
    assert services._period_contributors(report, "AUD") is None
    empty = services._period_contributors({"holdings": []}, "AUD")
    assert empty["ranked_count"] == empty["holding_count"] == 0
    assert empty["top"] is empty["bottom"] is None
