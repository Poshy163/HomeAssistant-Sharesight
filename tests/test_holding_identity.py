"""Regression coverage for listing identity, registry migration and sell/rebuy."""

from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components import sharesight
from custom_components.sharesight import analytics, sensor
from custom_components.sharesight.const import DOMAIN
from custom_components.sharesight.data import SharesightRuntimeData


def test_equal_tickers_have_separate_balances_income_and_trades():
    a = {"id": 41, "code": "DUP", "market": "ASX", "value": 50}
    b = {"id": 53, "code": "DUP", "market": "LSE", "value": 120}
    for holdings in ([a, b], [b, a]):
        coordinator = SimpleNamespace(data={"holdings": {"holdings": holdings}})
        lookup = sensor._holding_index(coordinator)
        assert lookup["holding:41"] == a and lookup["holding:53"] == b
        assert "DUP" not in lookup
        assert sensor._holding_index(coordinator) is lookup
        rows = [
            {"holding_id": 41, "symbol": "DUP", "paid_on": "2026-05-01", "amount": 7},
            {"holding_id": 53, "symbol": "DUP", "paid_on": "2026-05-01", "amount": 11},
        ]
        income = analytics.build_holding_income(rows, holdings, date(2026, 5, 8))
        assert income["holding:41"]["ttm_income"] == 7
        assert income["LSE:DUP"]["ttm_income"] == 11
        trades = analytics.build_holding_trades([*rows, rows[0]], holdings)
        assert trades["ASX:DUP"]["count"] == 2
        assert trades["holding:53"]["count"] == 1
        assert "DUP" not in trades and "DUP" not in income


def test_unambiguous_registry_migration_preserves_entity_and_device_ids(monkeypatch):
    device = SimpleNamespace(
        id="old_device",
        identifiers={(DOMAIN, "1_holding_A")},
        config_entry_id="entry",
        is_composite_device=False,
    )
    row = SimpleNamespace(
        platform=DOMAIN,
        config_entry_id="entry",
        entity_id="sensor.user_name",
        unique_id="1_holding_A_value_holdings_list_v2",
    )
    devices = Mock()
    devices.async_get_device_by_identifier.side_effect = [device, None]
    entities = Mock()
    entities.async_get_entity_id.return_value = None
    monkeypatch.setattr(sensor.dr, "async_get", lambda hass: devices)
    monkeypatch.setattr(sensor.er, "async_get", lambda hass: entities)
    monkeypatch.setattr(sensor.er, "async_entries_for_device", lambda *a, **kw: [row])
    sensor._migrate_holding_registry(
        object(), SimpleNamespace(entry_id="entry"), "1", "A", "holding:2"
    )
    entities.async_update_entity.assert_called_once_with(
        "sensor.user_name", new_unique_id="1_holding_holding:2_value_holdings_list_v2"
    )
    devices.async_update_device.assert_called_once_with(
        "old_device", new_identifiers={(DOMAIN, "1_holding_holding:2")}
    )


@pytest.mark.parametrize("family", ["holding_", "market_", "cash_"])
def test_cleanup_requires_fresh_lists_and_releases_only_removed_device(monkeypatch, family):
    item = "holding:2" if family == "holding_" else "Old"
    identifier = f"1_{family}{item}"
    device = SimpleNamespace(
        id="gone",
        identifiers={(DOMAIN, identifier)},
        name="Sold",
        name_by_user=None,
        is_composite_device=False,
        config_entry_id="entry",
    )
    registry = Mock()
    monkeypatch.setattr(sharesight.dr, "async_get", lambda hass: registry)
    monkeypatch.setattr(sharesight.dr, "async_entries_for_config_entry", lambda *_: [device])
    coord = SimpleNamespace(
        last_update_success=True,
        is_degraded=False,
        _poll_count=1,
        fresh_device_families={family},
        data={
            "holdings": {"holdings": [{"id": 1, "code": "NEW"}]},
            "report": {"sub_totals": [{"group_name": "NEW"}], "cash_accounts": [{"name": "NEW"}]},
        },
    )
    runtime = SharesightRuntimeData(coordinator=coord, client=None, portfolio_id="1", edge=False)
    entry = SimpleNamespace(runtime_data=runtime, entry_id="entry", data={"portfolio_id": "1"})
    runtime.device_sensor_claims[identifier] = {"sold_uid": "Old value"}
    runtime.claimed_sensor_unique_ids.update({"sold_uid", "another_uid"})
    runtime.created_unique_ids.add("Old value")
    runtime.discovered_holdings.add(item)
    sharesight._async_prune_stale_devices(None, entry)
    coord.is_degraded = True
    for _ in range(2):
        sharesight._async_prune_stale_devices(None, entry)
    coord.is_degraded = False
    coord._poll_count += 1
    coord.fresh_device_families.clear()
    sharesight._async_prune_stale_devices(None, entry)
    assert runtime.stale_device_strikes == {"gone": 1}
    registry.async_remove_device.assert_not_called()
    coord.fresh_device_families.add(family)
    for _ in range(2):
        coord._poll_count += 1
        sharesight._async_prune_stale_devices(None, entry)
    registry.async_remove_device.assert_called_once_with("gone")
    assert runtime.claimed_sensor_unique_ids == {"another_uid"}
    assert "Old value" not in runtime.created_unique_ids
    if family == "holding_":
        assert item not in runtime.discovered_holdings
