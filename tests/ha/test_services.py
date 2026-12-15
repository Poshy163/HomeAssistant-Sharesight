"""New response actions through a real HA service registry and coordinator."""

from datetime import date

from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import device_registry as dr
import pytest
from SharesightAPI import SharesightAPIError, SharesightResponse

from custom_components.sharesight import services
from custom_components.sharesight.const import DOMAIN

from .conftest import wait_for_reports

pytestmark = pytest.mark.usefixtures("mock_api", "credential")


@pytest.mark.parametrize(
    "action", ["get_login_link", "export_raw_snapshot", "get_portfolio_summary"]
)
async def test_unprivileged_user_cannot_read_a_private_portfolio(
    hass, hass_owner_user, mock_config_entry, mock_api, action
):
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    user = await hass.auth.async_create_user("No portfolio permissions", group_ids=[])
    assert not user.is_admin
    mock_api.reset_mock()
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            action,
            {},
            context=Context(user_id=user.id),
            blocking=True,
            return_response=True,
        )
    mock_api.assert_not_awaited()


async def test_public_reporting_actions_through_service_registry(hass, mock_config_entry, mock_api):
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await wait_for_reports(hass, mock_config_entry)
    pid = mock_config_entry.runtime_data.portfolio_id
    mock_api.reset_mock()
    mock_api.side_effect = None
    day = "2026-01-15"
    dates = {"start_date": day, "end_date": day}
    cases = [
        (
            "get_groups",
            {},
            {"groups": [{"id": "7", "name": "Retirement", "custom": True, "portfolio_ids": [pid]}]},
            {"groups": [{"id": "7", "name": "Retirement"}]},
        ),
        (
            "get_performance_index",
            dates,
            {"performance_index_chart": {"dates": [], "lines": []}},
            {"dates": [], "lines": []},
        ),
        ("get_historical_valuation", {"balance_date": day}, {"holdings": []}, {"holdings": []}),
        ("get_historical_diversity", {"date": day}, {"groups": []}, {"groups": []}),
        ("get_investment_maturities", {}, {"custom_investments": []}, {"maturities": []}),
        (
            "generate_performance_report",
            {**dates, "labels": ["Red", "A&B"], "benchmark_code": "SPY.NYSE"},
            {"report": {"value": 0}},
            {"value": 0},
        ),
    ]
    for action, inputs, body, expected in cases:
        mock_api.return_value = SharesightResponse(body, 200, {}, "https://example.test")
        result = await hass.services.async_call(
            DOMAIN,
            action,
            {**inputs, "config_entry_id": mock_config_entry.entry_id},
            blocking=True,
            return_response=True,
        )
        assert result == expected
    assert mock_api.await_count == len(cases)
    assert mock_api.await_args.args[0][2]["labels[]"] == ["Red", "A&B"]


@pytest.mark.parametrize(
    ("label", "path_suffix"), [(None, ""), ("Income / Growth", "/Income%20%2F%20Growth")]
)
async def test_public_labels_action_routes_a_device_and_preserves_metadata(
    hass, mock_config_entry, mock_api, label, path_suffix
):
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await wait_for_reports(hass, mock_config_entry)
    hub = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, f"{mock_config_entry.unique_id}_portfolio"), mock_config_entry.entry_id
    )
    assert hub is not None
    response = {
        **({"labels": []} if label is None else {"label": {"id": 7, "name": label}}),
        "api_transaction": {"id": 123},
        "links": {"self": "https://example.test/labels"},
    }
    mock_api.reset_mock()
    mock_api.return_value = SharesightResponse(response, 200, {}, "https://example.test")
    mock_api.side_effect = None
    data = {"device_id": hub.id, "consolidated": False}
    if label is not None:
        data["label"] = label

    result = await hass.services.async_call(
        DOMAIN, "get_labels", data, blocking=True, return_response=True
    )

    assert result == response
    mock_api.assert_awaited_once()
    endpoint = mock_api.await_args.args[0]
    assert endpoint[0] == "v3"
    assert endpoint[1] == f"portfolios/{mock_config_entry.unique_id}/labels{path_suffix}"
    assert endpoint[2] == {"consolidated": "false"}


@pytest.mark.parametrize("fallback", [False, True])
async def test_custom_group_performance_action_preserves_id_through_registry(
    hass, mock_config_entry, mock_api, fallback
):
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await wait_for_reports(hass, mock_config_entry)
    mock_api.reset_mock()

    async def response(endpoint, _token):
        version, _, params, _ = endpoint
        if version == "v3" and fallback:
            raise SharesightAPIError(406, "Version not supported")
        report = {"grouping": params["grouping"], "custom_group_id": params["custom_group_id"]}
        return SharesightResponse(
            {"report": report} if version == "v3" else report,
            200,
            {},
            "https://example.test",
        )

    mock_api.side_effect = response
    data = {
        "start_date": "2026-08-01",
        "end_date": "2026-08-31",
        "grouping": "custom_group",
        "custom_group_id": 123,
    }
    result = await hass.services.async_call(
        DOMAIN, "generate_performance_report", data, blocking=True, return_response=True
    )
    assert result == {"grouping": "custom_group", "custom_group_id": 123}
    calls = mock_api.await_args_list
    assert [call.args[0][0] for call in calls] == (["v3", "v2"] if fallback else ["v3"])
    assert all(call.args[0][2] == data for call in calls)

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "generate_performance_report",
            {key: value for key, value in data.items() if key != "custom_group_id"},
            blocking=True,
            return_response=True,
        )
    assert mock_api.await_count == (2 if fallback else 1)


async def test_history_actions_dispatch_through_coordinator_and_unload(
    hass, mock_config_entry, mock_api
):
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await wait_for_reports(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator
    coordinator.current_date = date(2026, 9, 7)
    coordinator.data["holdings"] = {
        "holdings": [{"id": 123, "instrument": {"id": 456, "code": "TEST", "currency_code": "USD"}}]
    }
    requests_before = len(coordinator._request_gate.request_times)
    mock_api.reset_mock()

    async def response(endpoint, _token):
        path = endpoint[1]
        if path.endswith("holding_value_data.json"):
            body = {"chart": {"data": [{"timestamp": "2026-08-02", "value": 12}]}}
        elif path.endswith("prices.json"):
            body = {"prices": [{"date": "2026-08-02", "close": 7}]}
        else:
            body = {"portfolio_value": {"value": 123}}
        return SharesightResponse(
            body,
            200,
            {"X-MinuteRate-Limit": "360", "X-MinuteRate-Remaining": "250"},
            "https://example.test",
        )

    mock_api.side_effect = response
    data = {"symbol": "TEST", "start_date": "2026-08-01", "end_date": "2026-08-31"}
    value = await hass.services.async_call(
        DOMAIN, "get_holding_value_history", data, blocking=True, return_response=True
    )
    prices = await hass.services.async_call(
        DOMAIN, "get_instrument_price_history", data, blocking=True, return_response=True
    )
    balance = await hass.services.async_call(
        DOMAIN, "get_portfolio_value", {}, blocking=True, return_response=True
    )
    assert value["points"] == [{"date": "2026-08-02", "value": 12}]
    assert prices["prices"] == [{"date": "2026-08-02", "close": 7}]
    assert balance == {"portfolio_value": {"value": 123}}
    assert mock_api.await_count == 3
    assert len(coordinator._request_gate.request_times) == requests_before + 3
    assert coordinator._request_gate.minute_remaining == 250

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "get_instrument_price_history",
            {**data, "end_date": "2026-01-01"},
            blocking=True,
            return_response=True,
        )
    assert mock_api.await_count == 3
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    # HA's action-setup contract keeps services registered for the process
    # lifetime. An unloaded portfolio must be rejected before any request.
    assert all(hass.services.has_service(DOMAIN, name) for name in services._SERVICES)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "get_portfolio_value", {}, blocking=True, return_response=True
        )
    assert mock_api.await_count == 3
