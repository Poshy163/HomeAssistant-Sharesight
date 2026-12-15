"""Exercise optional reports through real coordinator, HA platform and action routing."""

import asyncio

from homeassistant.helpers import entity_registry as er
from SharesightAPI import SharesightResponse

from custom_components.sharesight.const import DOMAIN

from .conftest import api_response


async def test_optional_reports_are_discovered_after_first_state(
    hass, mock_api, credential, mock_config_entry
):
    """Verify a slow report never blocks setup or synthesises a firm return."""
    entry = mock_config_entry
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry,
        options={
            "enable_index_comparison": True,
            "enable_broker_allocation": True,
            "enable_custom_investment_maturity": True,
            "enable_lts_backfill": False,
        },
    )
    release = asyncio.Event()
    started = asyncio.Event()
    observed = []

    async def response(endpoint, _token=None):
        _, path, params, _ = endpoint
        params = params or {}
        observed.append(path)
        if path.endswith("/performance_index_chart"):
            started.set()
            await release.wait()
            day = params["end_date"]
            assert params["grouping"] == "ungrouped"
            assert params["benchmark_code"] == "IDX.ASX"
            body = {
                "dates": [day],
                "end_date": day,
                "lines": [
                    {"label": "Portfolio", "type": "PORTFOLIO", "values": [10032]},
                    {"label": "Index", "type": "BENCHMARK", "values": [10012]},
                ],
            }
        elif path.endswith("/performance") and params.get("grouping") == "broker":
            body = {
                "report": {
                    "grouping": "broker",
                    "value": 400,
                    "end_date": params["end_date"],
                    "sub_totals": [{"group_name": "Example", "group_id": 1, "value": 300}],
                }
            }
        elif path == "custom_investments":
            body = {
                "custom_investments": [
                    {
                        "portfolio": {"id": entry.unique_id},
                        "code": "BOND",
                        "id": 15,
                        "maturity_date": "2029-01-01",
                    }
                ]
            }
        elif path.endswith("/coupon_rates"):
            body = {"coupon_rates": [{"date": "2026-01-01", "interest_rate": 4.5}]}
        else:
            body = api_response(endpoint)
        return SharesightResponse(body, 200, {}, "https://example.test")

    mock_api.side_effect = response
    try:
        async with asyncio.timeout(10):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await started.wait()
        coord = entry.runtime_data.coordinator
        assert coord.startup_pending
        assert coord.data["report"]["value"] == 22000
        assert "index_comparison" not in coord.data
        async with asyncio.timeout(10):
            while "normal_ready" not in coord.startup_timings:
                await asyncio.sleep(0.01)
        assert coord.startup_pending
        assert "trades" in coord.data
        assert "index_comparison" not in coord.data
        assert coord.data["broker_allocation"][0]["value"] == 300
        assert observed[0].endswith(str(entry.unique_id))
        assert len([p for p in observed if p.endswith("/performance_index_chart")]) == 1
    finally:
        release.set()
    async with asyncio.timeout(10):
        while coord.startup_pending:
            await asyncio.sleep(0.01)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    by_key = {
        r.translation_key: r for r in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    for key, expected in (
        ("portfolio_index", 10032),
        ("benchmark_index", 10012),
        ("index_difference", 20),
        ("broker_weight_percent", 75),
        ("broker_value", 300),
    ):
        state = hass.states.get(by_key[key].entity_id)
        assert state is not None and float(state.state) == expected
    assert by_key["next_investment_maturity"].disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert coord.data["investment_maturities"][0]["maturity_date"] == "2029-01-01"
    assert coord._poll_count == 1
    result = await hass.services.async_call(
        DOMAIN,
        "get_coupon_rates",
        {"investment_code": "BOND", "config_entry_id": entry.entry_id},
        blocking=True,
        return_response=True,
    )
    assert result["coupon_rates"] == [{"date": "2026-01-01", "interest_rate": 4.5}]
    assert observed[-1] == "custom_investments/15/coupon_rates"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_openings_use_one_dated_valuation_for_matching_windows(
    hass, mock_api, credential, mock_config_entry
):
    entry = mock_config_entry
    entry.add_to_hass(hass)
    calls = []
    completed = asyncio.Event()

    async def response(endpoint, _token=None):
        _, path, params, _ = endpoint
        params = params or {}
        body = api_response(endpoint)
        if path.endswith("/performance") and params.get("include_sales") == "true":
            report = body["report"]
            report.update(
                start_date=params["end_date"],
                end_date=params["end_date"],
                include_sales=True,
                currency={"code": "AUD"},
                portfolio_id=entry.unique_id,
            )
            report.pop("start_value", None)
        if path.endswith("/valuation.json"):
            calls.append(params["balance_date"])
            body = {
                "balance_date": calls[-1],
                "portfolio_id": entry.unique_id,
                "holdings": [],
                "value": 122.5,
            }
            completed.set()
        if "portfolio_value_data" in path:
            body = {"chart": {"data": []}}
        return SharesightResponse(body, 200, {}, "https://example.test")

    mock_api.side_effect = response
    async with asyncio.timeout(20):
        assert await hass.config_entries.async_setup(entry.entry_id)
        coord = entry.runtime_data.coordinator
        await completed.wait()
        while coord.opening_values_pending:
            await asyncio.sleep(0.01)
    await hass.async_block_till_done()
    assert coord.data["opening_values"]["one-day"] == 122.5
    assert coord.data["opening_values"]["one-week"] == 122.5
    registry = er.async_get(hass)
    daily = next(
        row
        for row in er.async_entries_for_config_entry(registry, entry.entry_id)
        if row.translation_key == "daily_start_value"
    )
    assert float(hass.states.get(daily.entity_id).state) == 122.5
    coord.async_update_listeners()
    await hass.async_block_till_done()
    assert len(calls) == 1
    assert coord._poll_count == 1
    assert await hass.config_entries.async_unload(entry.entry_id)
