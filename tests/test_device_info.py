"""Portable coverage for supported mapping and class-based DeviceInfo APIs."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import TypedDict
from unittest.mock import Mock

from homeassistant.helpers.device_registry import DeviceEntryType
from homeassistant.helpers.device_registry import DeviceInfo as HADeviceInfo
from homeassistant.helpers.typing import UNDEFINED
import pytest

from custom_components.sharesight import entity as entity_module
from custom_components.sharesight.const import DOMAIN
from custom_components.sharesight.entity import SharesightBaseEntity

_PORTFOLIO_ID = "123"
_ENTRY_ID = "entry-for-this-portfolio"


@dataclass(slots=True, kw_only=True)
class _ClassDeviceInfo:
    """Model the new attribute-only API and its omitted-field sentinel."""

    entry_type: DeviceEntryType
    identifiers: set[tuple[str, str]]
    configuration_url: str
    model: str
    name: str
    via_device_id: str | object = UNDEFINED


class _ModernDeviceInfo(TypedDict, total=False):
    """Keep the supported mapping interface covered on future class-based cores."""

    entry_type: DeviceEntryType
    identifiers: set[tuple[str, str]]
    configuration_url: str
    model: str
    name: str
    via_device_id: str


_DEVICE_INFO_TYPES = [HADeviceInfo, _ModernDeviceInfo, _ClassDeviceInfo]
_DEVICE_INFO_IDS = ["installed-ha", "modern-api", "class-api"]


@pytest.fixture(params=_DEVICE_INFO_TYPES, ids=_DEVICE_INFO_IDS)
def device_info_type(monkeypatch, request):
    """Exercise the installed type plus modern mapping and strict class shapes."""
    monkeypatch.setattr(entity_module, "DeviceInfo", request.param)
    return request.param


def _entity(*, edge: bool) -> SharesightBaseEntity:
    coordinator = SimpleNamespace(
        hass=object(),
        entry=SimpleNamespace(entry_id=_ENTRY_ID),
    )
    return SharesightBaseEntity(coordinator, _PORTFOLIO_ID, edge)


def _field(device_info, field):
    """Normalize test assertions while preserving omitted versus None values."""
    if isinstance(device_info, dict):
        return device_info.get(field, UNDEFINED)
    return getattr(device_info, field, UNDEFINED)


def _assert_metadata(device_info, *, edge: bool, group: str) -> None:
    resource_id = f"developer_{_PORTFOLIO_ID}" if edge else _PORTFOLIO_ID
    infix = " Edge " if edge else " "
    host_prefix = "edge-" if edge else ""
    expected = {
        "entry_type": DeviceEntryType.SERVICE,
        "identifiers": {(DOMAIN, f"{resource_id}_{group}")},
        "configuration_url": (
            f"https://{host_prefix}portfolio.sharesight.com/portfolios/{_PORTFOLIO_ID}"
        ),
        "model": f"Sharesight{infix}API - {group.title()}",
        "name": f"Sharesight{infix}{group.title()}",
    }
    assert {field: _field(device_info, field) for field in expected} == expected


@pytest.mark.parametrize("edge", [False, True], ids=["standard", "developer"])
def test_portfolio_root_preserves_metadata_without_registry_lookup(
    monkeypatch, device_info_type, edge
) -> None:
    """The hub cannot link to itself or require a registry lookup."""
    registry_lookup = Mock(side_effect=AssertionError("Root must not query the registry"))
    monkeypatch.setattr(entity_module.dr, "async_get", registry_lookup)
    entity = _entity(edge=edge)

    device_info = entity._service_device_info("portfolio", "Portfolio", "Portfolio")

    _assert_metadata(device_info, edge=edge, group="portfolio")
    assert _field(device_info, "via_device_id") is UNDEFINED
    assert _field(device_info, "via_device") is UNDEFINED
    registry_lookup.assert_not_called()


@pytest.mark.parametrize("edge", [False, True], ids=["standard", "developer"])
def test_child_links_to_the_hub_in_its_own_config_entry(
    monkeypatch, device_info_type, edge
) -> None:
    """A same-identifier hub from another config entry must never be selected."""
    entity = _entity(edge=edge)
    registry = Mock()
    registry.async_get_device_by_identifier.return_value = SimpleNamespace(id="scoped-hub-id")
    registry_lookup = Mock(return_value=registry)
    monkeypatch.setattr(entity_module.dr, "async_get", registry_lookup)

    device_info = entity._service_device_info("performance", "Performance", "Performance")

    resource_id = f"developer_{_PORTFOLIO_ID}" if edge else _PORTFOLIO_ID
    _assert_metadata(device_info, edge=edge, group="performance")
    registry_lookup.assert_called_once_with(entity.coordinator.hass)
    registry.async_get_device_by_identifier.assert_called_once_with(
        (DOMAIN, f"{resource_id}_portfolio"), _ENTRY_ID
    )
    assert _field(device_info, "via_device_id") == "scoped-hub-id"
    assert _field(device_info, "via_device") is UNDEFINED


@pytest.mark.parametrize("edge", [False, True], ids=["standard", "developer"])
def test_missing_hub_omits_link_instead_of_clearing_it(monkeypatch, device_info_type, edge) -> None:
    """An absent hub must leave the relationship undefined, never explicit None."""
    entity = _entity(edge=edge)
    registry = Mock()
    registry.async_get_device_by_identifier.return_value = None
    monkeypatch.setattr(entity_module.dr, "async_get", Mock(return_value=registry))

    device_info = entity._service_device_info("performance", "Performance", "Performance")

    _assert_metadata(device_info, edge=edge, group="performance")
    assert _field(device_info, "via_device_id") is UNDEFINED
    assert _field(device_info, "via_device") is UNDEFINED
