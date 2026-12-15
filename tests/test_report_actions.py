"""Contract checks for the public reporting actions and optional filters."""

import asyncio
from datetime import date
from types import SimpleNamespace

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
import pytest
from SharesightAPI import SharesightAPIError
import voluptuous as vol
from yarl import URL

from custom_components.sharesight import reports, services

from .test_labels import labels_coordinator


def test_groups_are_scoped_to_available_portfolio_ids():
    response = {
        "groups": [
            {"id": "7", "name": "Retirement", "custom": "true", "portfolio_ids": [1, 2]},
            {"id": "8", "name": "Private", "custom": True, "portfolio_ids": [3]},
            {"id": "market", "name": "Market", "custom": False},
        ]
    }
    assert reports.portfolio_groups(response, "2") == {
        "groups": [{"id": "7", "name": "Retirement"}]
    }


def test_incomplete_ownership_is_an_error_instead_of_an_empty_portfolio():
    assert "error" in reports.portfolio_groups({"groups": [{"id": 2, "name": "Unknown"}]}, 2)
    response = {"custom_investments": [{"id": 7, "maturity_date": "2027-04-01"}]}
    assert "error" in reports.investment_maturities(response, 2)


def test_index_requires_identifiable_lines_and_handles_large_integer_points():
    line = {"label": "Portfolio", "line_type": "PORTFOLIO", "values": [10**350]}
    chart = {"dates": ["2026-01-01"], "lines": [line]}
    assert reports.performance_index(chart) == chart
    del line["label"]
    assert "error" in reports.performance_index(chart)


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("async_get_groups", ()),
        ("async_get_investment_maturities", ()),
        ("async_get_historical_breakdown", ("valuation", {"balance_date": "2026-01-01"})),
        ("async_get_historical_breakdown", ("diversity", {"date": "2026-01-01"})),
        ("async_get_performance_index", ({"start_date": "2026-01-01", "end_date": "2026-01-02"},)),
        ("async_generate_performance_report", ("2026-01-01", "2026-01-02")),
    ],
)
def test_new_reads_keep_entitlement_failures_distinct_from_empty_data(method, args):
    coordinator = labels_coordinator({}, error=SharesightAPIError(403, "Subscription required"))
    result = asyncio.run(getattr(coordinator, method)(*args))
    assert result["status"] == 403
    assert "error" in result
    assert len(coordinator.sharesight.requests) == 1
    assert not coordinator._fallback_routes


@pytest.mark.parametrize("wrapped", [True, False])
def test_performance_index_handles_both_documented_shapes(wrapped):
    key = "line_type" if wrapped else "type"
    chart = {
        "dates": ["2026-02-01", "2026-02-02"],
        "lines": [{"label": "Portfolio", key: "PORTFOLIO", "values": [0, None]}],
    }
    result = reports.performance_index({"performance_index_chart": chart} if wrapped else chart)
    assert result == {
        "dates": chart["dates"],
        "lines": [{"label": "Portfolio", "line_type": "PORTFOLIO", "values": [0, None]}],
    }


@pytest.mark.parametrize(
    "chart",
    [
        {},
        {"dates": [], "lines": [{"values": [1]}]},
        {"dates": ["invalid"], "lines": []},
        {"dates": ["2026-02-01"], "lines": [{"values": [False]}]},
    ],
)
def test_performance_index_distinguishes_malformed_payloads_from_empty_charts(chart):
    assert "error" in reports.performance_index(chart)
    assert reports.performance_index({"dates": [], "lines": []}) == {"dates": [], "lines": []}


def test_maturities_include_only_dated_investments_in_the_selected_portfolio():
    base = {"portfolio": {"id": 4}, "name": "Bond", "code": "BOND"}
    response = {
        "custom_investments": [
            {**base, "id": 6, "maturity_date": "2028-04-01"},
            {**base, "id": 5, "maturity_date": "2027-04-01"},
            {**base, "id": 7, "maturity_date": None},
            {**base, "id": 8, "maturity_date": "2026-08-01", "portfolio": {"id": 8}},
        ]
    }
    assert reports.investment_maturities(response, "4") == {
        "maturities": [
            {"id": n, "name": "Bond", "code": "BOND", "maturity_date": d}
            for n, d in ((5, "2027-04-01"), (6, "2028-04-01"))
        ]
    }


@pytest.mark.parametrize("labels", [[], [""], ["   "], "one", [14]])
def test_report_labels_schema_preserves_names_and_rejects_empty_filters(labels):
    bounds = {"start_date": "2026-01-01", "end_date": "2026-01-02"}
    with pytest.raises(vol.Invalid):
        services.GENERATE_PERFORMANCE_REPORT_SCHEMA({**bounds, "labels": labels})
    assert services.GENERATE_PERFORMANCE_REPORT_SCHEMA({**bounds, "labels": ["  one ", "A&B"]})[
        "labels"
    ] == ["  one ", "A&B"]


def test_report_dates_reject_reversed_range():
    with pytest.raises(ServiceValidationError):
        services._report_dates(
            SimpleNamespace(data={"start_date": "2026-03-01", "end_date": "2026-02-01"})
        )


def test_historical_report_uses_today_in_the_portfolio_between_polls(monkeypatch):
    coord = labels_coordinator({"groups": []})
    coord.current_date = date(2026, 1, 1)
    monkeypatch.setattr(coord, "portfolio_today", lambda: date(2026, 1, 2))
    monkeypatch.setattr(services, "_resolve_coordinator", lambda *_: coord)
    call = SimpleNamespace(data={"date": "2026-01-02"}, service="get_historical_diversity")
    assert asyncio.run(services._get_historical_breakdown(None, call)) == {"groups": []}
    call.data["date"] = "2026-01-03"
    with pytest.raises(ServiceValidationError):
        asyncio.run(services._get_historical_breakdown(None, call))
    assert len(coord.sharesight.requests) == 1


def test_v3_filters_survive_a_cached_v2_fallback():
    coord = labels_coordinator({"report": {"value": 0}})
    coord._fallback_routes.add("v3/portfolios/424242/performance->v2")
    assert asyncio.run(
        coord.async_generate_performance_report(
            "2026-01-01", "2026-01-03", labels=["Growth & safe", "A/B"], benchmark_code="SPY.NYSE"
        )
    ) == {"value": 0}
    version, _, params = coord.sharesight.requests[0]
    assert version == "v3"
    assert URL("https://test.invalid").with_query(params).query.getall("labels[]") == [
        "Growth & safe",
        "A/B",
    ]
    assert params["benchmark_code"] == "SPY.NYSE"


@pytest.mark.parametrize(
    ("service", "payload", "api_request", "result"),
    [
        ("get_groups", {"groups": []}, ("v2", "groups.json", None), {"groups": []}),
        (
            "get_investment_maturities",
            {"custom_investments": []},
            ("v3", "custom_investments", {"portfolio_id": "424242"}),
            {"maturities": []},
        ),
        (
            "get_performance_index",
            {"dates": [], "lines": []},
            (
                "v3",
                "portfolios/424242/performance_index_chart",
                {
                    "start_date": "2026-01-01",
                    "end_date": "2026-01-02",
                    "benchmark_code": "SPY.NYSE",
                    "grouping": "ungrouped",
                    "consolidated": "false",
                },
            ),
            {"dates": [], "lines": []},
        ),
        (
            "get_historical_valuation",
            {"portfolio_valuation": {"value": 0}},
            (
                "v2",
                "portfolios/424242/valuation.json",
                {"balance_date": "2026-01-02", "include_sales": "false"},
            ),
            {"portfolio_valuation": {"value": 0}},
        ),
        (
            "get_historical_diversity",
            {"groups": []},
            (
                "v2",
                "portfolios/424242/diversity.json",
                {"date": "2026-01-02", "grouping": "custom_group", "custom_group_id": "7"},
            ),
            {"groups": []},
        ),
    ],
)
def test_action_reaches_typed_transport_on_shared_gate(
    monkeypatch, tmp_path, service, payload, api_request, result
):
    coord = labels_coordinator(payload)
    coord.current_date = date(2026, 11, 19)
    monkeypatch.setattr(services, "_resolve_coordinator", lambda *_: coord)
    params = dict(api_request[2] or {})
    params.pop("portfolio_id", None)
    if service == "get_performance_index":
        # Explicit benchmark requests must select ungrouped when no grouping is provided.
        params.pop("grouping", None)
    for key in ("include_sales", "consolidated"):
        if key in params:
            params[key] = False

    async def call():
        hass = HomeAssistant(str(tmp_path))
        services.async_setup_services(hass)
        return await hass.services.async_call(
            "sharesight", service, params, blocking=True, return_response=True
        )

    assert asyncio.run(call()) == result
    assert coord.sharesight.requests == [api_request]
    assert len(coord._request_gate.request_times) == 1
