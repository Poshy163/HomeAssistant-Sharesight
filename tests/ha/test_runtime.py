"""Exercise reload and registry continuity in an isolated running HA core."""

from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.sharesight.const import (
    CONF_AUTO_REMOVE_STALE_DEVICES,
    CONF_ENABLE_HOLDING_ENTITIES,
    DOMAIN,
    STALE_DEVICE_POLL_CONFIRMATIONS,
)

from .conftest import wait_for_reports

pytestmark = pytest.mark.usefixtures("mock_api", "credential")


async def test_reload_preserves_entity_ids_and_user_customisation(hass, mock_config_entry):
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{mock_config_entry.unique_id}_value_v2"
    )
    assert entity_id is not None
    registry.async_update_entity(entity_id, name="My investment value", icon="mdi:chart-line")
    before = {
        row.unique_id: row.entity_id
        for row in er.async_entries_for_config_entry(registry, mock_config_entry.entry_id)
    }

    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert before == {
        row.unique_id: row.entity_id
        for row in er.async_entries_for_config_entry(registry, mock_config_entry.entry_id)
    }
    row = registry.async_get(entity_id)
    assert row.name == "My investment value"
    assert row.icon == "mdi:chart-line"
    assert hass.states.get(entity_id).state == "22000.0"


async def test_two_listings_remain_distinct_through_sell_and_rebuy(hass, mock_config_entry):
    """Verify discovery, deletion and later rediscovery through the real HA platform."""
    entry = mock_config_entry
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            CONF_ENABLE_HOLDING_ENTITIES: True,
            CONF_AUTO_REMOVE_STALE_DEVICES: True,
        },
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.coordinator
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    first = coordinator.data["holdings"]["holdings"][0]
    second = {
        **first,
        "id": 999777,
        "value": 423,
        "instrument": {**first["instrument"], "market_code": "LSE"},
    }
    await _publish_holdings(hass, coordinator, [first, second])
    prefix = f"{entry.unique_id}_holding_holding:"
    a = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{prefix}{first['id']}_value_holdings_list_v2"
    )
    b = registry.async_get_entity_id("sensor", DOMAIN, f"{prefix}999777_value_holdings_list_v2")
    assert a and b and a != b
    assert float(hass.states.get(b).state) == 423
    assert float(hass.states.get(a).state) == first["value"]
    assert registry.async_get(a).device_id != registry.async_get(b).device_id

    for _ in range(STALE_DEVICE_POLL_CONFIRMATIONS):
        await _publish_holdings(hass, coordinator, [first])
    assert (
        devices.async_get_device_by_identifier((DOMAIN, f"{prefix}999777"), entry.entry_id) is None
    )
    await _publish_holdings(hass, coordinator, [second, first])
    assert float(hass.states.get(a).state) == first["value"]
    assert float(hass.states.get(b).state) == 423


async def _publish_holdings(hass, coordinator, rows):
    coordinator._poll_count += 1
    coordinator.fresh_device_families = {"holding_"}
    coordinator.async_set_updated_data({**coordinator.data, "holdings": {"holdings": rows}})
    await hass.async_block_till_done()


async def test_watchlist_upgrade_retains_renamed_entity_when_second_listing_appears(
    hass, mock_config_entry
):
    entry = mock_config_entry
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    prefix = f"{entry.unique_id}_watchlist_"
    suffix = "_watchlist_instrument_price_v2"
    old = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{prefix}WLA{suffix}",
        config_entry=entry,
        suggested_object_id="my_watched_price",
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await wait_for_reports(hass, entry)
    assert (
        registry.async_get_entity_id("sensor", DOMAIN, f"{prefix}instrument:24025{suffix}")
        == old.entity_id
    )
    coordinator = entry.runtime_data.coordinator
    first = coordinator.data["watchlist"]["watchlist"][0]
    second = {
        "instrument": {"code": "WLA", "market_code": "ASX"},
        "price": {"value": 33, "currency": {"code": "AUD"}},
    }
    coordinator.async_set_updated_data(
        {**coordinator.data, "watchlist": {"watchlist": [second, first]}}
    )
    await wait_for_reports(hass, entry)
    second_id = registry.async_get_entity_id("sensor", DOMAIN, f"{prefix}ASX:WLA{suffix}")
    assert second_id != old.entity_id
    assert float(hass.states.get(second_id).state) == 33
    assert hass.states.get(second_id).attributes["unit_of_measurement"] == "AUD"
    assert hass.states.get(old.entity_id).attributes["unit_of_measurement"] == "USD"
