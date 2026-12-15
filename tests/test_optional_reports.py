"""Realistic V3 report contracts, HA exception boundaries and opt-in request costs."""

import asyncio
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import pytest
import voluptuous as vol

from custom_components.sharesight import reports, services

TODAY = date(2026, 12, 15)
BENCHMARK = {"instrument": {"code": "DEMO", "market_code": "ASX"}}


def test_no_new_default_calls_and_opt_in_respects_cadence():
    entry = SimpleNamespace(options={})
    assert reports.optional_endpoints(entry, 7, TODAY) == []
    assert reports.comparison_endpoint(entry, 7, TODAY, BENCHMARK) is None
    entry.options = {"enable_index_comparison": True, "enable_broker_allocation": True}
    (broker,) = reports.optional_endpoints(entry, 7, TODAY)
    assert broker.params["grouping"] == "broker"
    assert broker.heavy and broker.refresh_every == 12
    for bench in (None, {}, {"instrument": {"code": "TEST"}}):
        assert reports.comparison_endpoint(entry, 7, TODAY, bench) is None
    index = reports.comparison_endpoint(entry, 7, TODAY, BENCHMARK)
    assert index.heavy and index.refresh_every == 12
    assert index.params == {
        "grouping": "ungrouped",
        "benchmark_code": "DEMO.ASX",
        "start_date": "2026-11-16",
        "end_date": "2026-12-15",
    }


def _chart():
    return {
        "portfolio_id": "7",
        "end_date": TODAY.isoformat(),
        "dates": ["2026-12-13", "2026-12-14", "2026-12-15"],
        "lines": [
            {"type": "PORTFOLIO", "values": [10000, 10150, 10250], "label": "Portfolio"},
            {"line_type": "BENCHMARK", "values": [10000, 10100, None], "label": "Demo"},
        ],
    }


def test_index_pairs_the_latest_common_observation():
    data = {"comparison_chart": {"performance_index_chart": _chart()}}
    reports.add_optional_reports(data, 7, TODAY)
    assert data["index_comparison"] == {
        "portfolio_index": 10150,
        "benchmark_index": 10100,
        "index_difference": 50,
        "date": "2026-12-14",
    }


@pytest.mark.parametrize(
    "failure",
    ["wrong_portfolio", "expired", "duplicate", "unordered", "group", "missing", "overflow"],
)
def test_index_never_invents_a_missing_comparison(failure):
    chart = _chart()
    if failure == "wrong_portfolio":
        chart["portfolio_id"] = 8
    elif failure == "expired":
        chart["end_date"] = "2026-12-14"
    elif failure == "duplicate":
        chart["lines"].append(chart["lines"][0])
    elif failure == "unordered":
        chart["dates"].reverse()
    elif failure == "group":
        chart["lines"][1]["line_type"] = "GROUP"
    else:
        chart["lines"][1]["values"] = [None if failure == "missing" else 10**350] * 3
    data = {"comparison_chart": chart, "index_comparison": {"date": "yesterday"}}
    reports.add_optional_reports(data, 7, TODAY)
    assert "index_comparison" not in data


def _broker():
    return {
        "grouping": "broker",
        "value": 400,
        "portfolio_id": 7,
        "sub_totals": [
            {"group_id": 0, "group_name": "Other", "value": 0},
            {"group_id": 8, "group_name": "Demo", "value": 100},
        ],
    }


def test_broker_subtotals_use_whole_report_not_holdings_total():
    report = _broker()
    data = {"broker_report": {"report": report}}
    reports.add_optional_reports(data, 7, TODAY)
    assert data["broker_allocation"] == [
        {"id": "0", "name": "Other", "value": 0, "weight_percent": 0},
        {"id": "8", "name": "Demo", "value": 100, "weight_percent": 25},
    ]
    report["value"] = 0
    reports.add_optional_reports(data, 7, TODAY)
    assert data["broker_allocation"][0]["weight_percent"] is None


@pytest.mark.parametrize(
    "change",
    [
        {"grouping": "market"},
        {"portfolio_id": 8},
        {"end_date": "2026-12-14"},
        {"sub_totals": None},
        {"sub_totals": [{}]},
        {"sub_totals": [None]},
        {"sub_totals": [{"group_id": 0, "group_name": "Test"}] * 2},
    ],
)
def test_invalid_broker_group_never_replaces_another_portfolio_or_market(change):
    data = {"broker_report": {**_broker(), **change}}
    reports.add_optional_reports(data, 7, TODAY)
    assert "broker_allocation" not in data


def _coupon_call(monkeypatch, rows, source=None):
    read = AsyncMock(side_effect=[{"custom_investments": rows}, source])
    coord = SimpleNamespace(_one_shot=read, portfolio_id=7, lockout_seconds_remaining=0)
    monkeypatch.setattr(services, "_resolve_coordinator", lambda *_: coord)
    call = SimpleNamespace(data=services.GET_COUPON_RATES_SCHEMA({"investment_code": " demo "}))
    return read, services._get_coupon_rates(None, call)


def test_coupon_schedule_scopes_and_orders_rates(monkeypatch):
    rows = [
        {"id": 99, "portfolio": {"id": 8}, "code": "DEMO"},
        {"id": 9, "portfolio": {"id": 7}, "code": "DEMO"},
    ]
    rates = [
        {"date": "2027-01-01", "interest_rate": 3.5},
        {"date": "2026-01-01", "interest_rate": 0},
    ]
    read, call = _coupon_call(monkeypatch, rows, {"coupon_rates": rates})
    assert asyncio.run(call) == {"investment_code": "DEMO", "coupon_rates": list(reversed(rates))}
    assert [c.args[0].path for c in read.await_args_list] == [
        "custom_investments",
        "custom_investments/9/coupon_rates",
    ]
    assert read.await_args_list[0].args[0].params == {"portfolio_id": "7"}


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"id": 5, "portfolio": {"id": 8}, "code": "DEMO"}],
        [{"id": 5, "portfolio": {"id": 7}, "code": "DEMO"}] * 2,
    ],
)
def test_coupon_rate_scope_rejected_before_child_read(monkeypatch, rows):
    read, call = _coupon_call(monkeypatch, rows)
    with pytest.raises(ServiceValidationError):
        asyncio.run(call)
    assert read.await_count == 1


@pytest.mark.parametrize("value", [" ", 2, None])
def test_empty_custom_code_is_not_a_request(value):
    with pytest.raises(vol.Invalid):
        services.GET_COUPON_RATES_SCHEMA({"investment_code": value})


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"coupon_rates": [None]},
        {"coupon_rates": [{"date": "bad"}]},
        {"coupon_rates": [{"date": "2026-12-01", "interest_rate": False}]},
    ],
)
def test_malformed_schedule_rejected(bad):
    assert reports.coupon_rates(bad) is None
    assert reports.coupon_rates({"coupon_rates": []}) == []


@pytest.mark.parametrize(
    ("result", "error"),
    [
        ({"status": 403, "error": "private detail"}, "report_forbidden"),
        ({"error": "private detail"}, "report_failed"),
        (None, "report_failed"),
        ({"sharechecker": {"error": "private detail"}}, "report_failed"),
    ],
)
def test_total_failure_raises_translated_error_without_raw_data(result, error):
    with pytest.raises(HomeAssistantError) as exc:
        asyncio.run(services._execute_response(None, AsyncMock(return_value=result), None))
    assert exc.value.translation_key == error
    assert not exc.value.translation_placeholders
    assert "private detail" not in repr(exc.value.args)


def test_partial_result_and_cache_age_are_explicit():
    result = {"cost_base": 0, "sharechecker": {"error": "unavailable"}}
    assert (
        asyncio.run(services._execute_response(None, AsyncMock(return_value=result), None))
        == result
    )
    coord = SimpleNamespace(
        last_update_success=True,
        data_timestamp=datetime(2026, 12, 1, tzinfo=UTC),
        is_degraded=True,
        stale_sources={"report", "watchlist"},
        source_ages={"report": 90, "watchlist": 30},
    )
    meta = services._freshness(coord, ("report",))
    assert meta["stale_sources"] == ["report"] and meta["degraded"]
    assert meta["source_age_seconds"] == {"report": 90}
    assert meta["as_of"] == "2026-12-01T00:00:00+00:00"
    coord.last_update_success = False
    with pytest.raises(HomeAssistantError) as exc:
        services._freshness(coord, ("report",))
    assert exc.value.translation_key == "expired_snapshot"
