"""Entry setup, migration and unload against a real Home Assistant core."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ImplementationUnavailableError,
    OAuth2TokenRequestConnectionError,
    UnknownImplementationError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.recorder import async_initialize_recorder
from homeassistant.setup import async_setup_component
import pytest

from custom_components.sharesight import _LAST_OPTIONS, async_setup_entry
from custom_components.sharesight.const import (
    ACCOUNT_STANDARD,
    CONF_ACCOUNT_TYPE,
    CONF_ENABLE_HOLDING_ENTITIES,
    CONF_ENABLE_LTS_BACKFILL,
    CONF_PORTFOLIO_ID,
    CONF_USE_EDGE,
    DOMAIN,
)

from .plugin import MockConfigEntry

pytestmark = pytest.mark.usefixtures("mock_api", "credential")


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> bool:
    entry.add_to_hass(hass)
    result = await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return result


async def test_entry_sets_up_and_creates_entities(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    assert await setup_entry(hass, mock_config_entry)
    assert mock_config_entry.state is ConfigEntryState.LOADED

    coordinator = mock_config_entry.runtime_data.coordinator
    assert coordinator.portfolio_currency == "AUD"
    assert coordinator.data["report"]["value"] == 22000.0

    states = hass.states.async_all("sensor")
    assert states, "no sensors were created"
    value = hass.states.get(f"sensor.portfolio_value_{mock_config_entry.unique_id}")
    assert value is not None
    assert float(value.state) == 22000.0
    assert value.attributes["unit_of_measurement"] == "AUD"
    # Pre-3.2 entries retain the historical per-holding default explicitly.
    assert mock_config_entry.minor_version == 3
    assert mock_config_entry.options[CONF_ENABLE_HOLDING_ENTITIES] is True
    assert mock_config_entry.options["enable_extended_performance"] is True


async def test_setup_uses_config_entry_scoped_device_lookup(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, monkeypatch
) -> None:
    """Device nesting must not use HA's deprecated ambiguous registry lookup."""

    def fail_deprecated_lookup(*_args, **_kwargs):
        raise AssertionError("async_get_device must not be used")

    monkeypatch.setattr(dr.DeviceRegistry, "async_get_device", fail_deprecated_lookup)

    assert await setup_entry(hass, mock_config_entry)


async def test_per_holding_entities_can_be_switched_off(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry, options={"enable_holding_entities": False}
    )
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    holding_states = [
        state
        for state in hass.states.async_all("sensor")
        if state.entity_id.startswith("sensor.aaa_")
    ]
    assert holding_states == []


async def test_unload_removes_entities(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    assert await setup_entry(hass, mock_config_entry)
    assert mock_config_entry.entry_id in _LAST_OPTIONS
    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.NOT_LOADED
    assert mock_config_entry.entry_id not in _LAST_OPTIONS


async def test_migration_from_version_two(hass: HomeAssistant, token, tmp_path) -> None:
    """The v1.4 portfolio's upgraded entity retains its recorded history."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="424242",
        options={CONF_ENABLE_LTS_BACKFILL: False},
        data={
            "auth_implementation": DOMAIN,
            CONF_PORTFOLIO_ID: "424242",
            CONF_USE_EDGE: True,
            "token": token,
        },
    )
    entry.add_to_hass(hass)
    old_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "424242_portfolio")}
    )
    registry = er.async_get(hass)
    old_sensor = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "424242_value_v2",
        suggested_object_id="my_investments",
        config_entry=entry,
        device_id=old_device.id,
    )
    async_initialize_recorder(hass)
    assert await async_setup_component(
        hass,
        "recorder",
        {
            "recorder": {
                "db_url": f"sqlite:///{tmp_path / 'history.db'}",
                "commit_interval": 0,
                "include": {"entities": [old_sensor.entity_id]},
            }
        },
    )
    recorder = get_instance(hass)
    start = datetime.now(UTC) - timedelta(seconds=1)
    hass.states.async_set(old_sensor.entity_id, "12345.0")
    await recorder.async_block_till_done()
    # An upgrade restarts Core, releasing the active state while keeping the
    # registry entry and its recorder metadata for the next platform setup.
    hass.states.async_remove(old_sensor.entity_id)
    await recorder.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get_entity_id("sensor", DOMAIN, "424242_value_v2") == old_sensor.entity_id
    assert registry.async_get(old_sensor.entity_id).device_id == old_device.id
    assert float(hass.states.get(old_sensor.entity_id).state) == 22000.0
    await recorder.async_block_till_done()
    history = await recorder.async_add_executor_job(
        get_significant_states, hass, start, None, [old_sensor.entity_id]
    )
    states = [state.state for state in history[old_sensor.entity_id]]
    assert states[0] == "12345.0"
    assert states[-1] == "22000.0"
    assert entry.version == 3
    assert entry.data[CONF_ACCOUNT_TYPE] == ACCOUNT_STANDARD
    assert CONF_USE_EDGE not in entry.data
    assert entry.data["token"] == token
    assert entry.minor_version == 3
    assert entry.options[CONF_ENABLE_HOLDING_ENTITIES] is True


async def test_missing_application_credential_creates_repair(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """A deleted credential keeps Repairs guidance and HA's reauth decision."""
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry,
        data={**mock_config_entry.data, "auth_implementation": "deleted-credential"},
    )

    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert mock_config_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert any(flow["context"]["source"] == "reauth" for flow in flows)
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"missing_application_credential_{mock_config_entry.entry_id}"
    )
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.ERROR
    if (MAJOR_VERSION, MINOR_VERSION) >= (2026, 11):
        assert issue.config_entry_id == mock_config_entry.entry_id


async def test_holding_limit_header_creates_and_clears_repair(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    assert await setup_entry(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator
    issue_id = f"holding_limit_{mock_config_entry.entry_id}"

    coordinator._observe_response_headers(
        {"X-HoldingLimit-Limit": "20", "X-HoldingLimit-Total": "25"}
    )
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders == {"limit": "20", "total": "25"}
    if (MAJOR_VERSION, MINOR_VERSION) >= (2026, 11):
        assert issue.config_entry_id == mock_config_entry.entry_id
    assert coordinator.holding_limit == {"limit": 20, "total": 25}

    coordinator._observe_response_headers(
        {"X-HoldingLimit-Limit": "30", "X-HoldingLimit-Total": "25"}
    )
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_migration_from_version_one_asks_for_reauth(
    hass: HomeAssistant,
) -> None:
    """A pre-OAuth entry used to die on a KeyError instead of prompting."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        unique_id="424242",
        data={
            CONF_PORTFOLIO_ID: "424242",
            "client_id": "legacy",
            "client_secret": "legacy-secret",
            "authorization_code": "legacy-code",
        },
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.version == 3
    # The stale credentials are gone rather than lingering in .storage.
    assert "client_secret" not in entry.data
    assert entry.data[CONF_PORTFOLIO_ID] == "424242"
    assert entry.state is ConfigEntryState.SETUP_ERROR

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow for flow in flows if flow["context"]["source"] == "reauth"]


async def test_transient_token_failure_is_retried_not_fatal(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """An unguarded failure here used to park the entry in SETUP_ERROR."""
    mock_config_entry.add_to_hass(hass)
    with patch(
        "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session.async_ensure_token_valid",
        side_effect=OAuth2TokenRequestConnectionError(domain=DOMAIN),
    ):
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.parametrize("error_type", [ImplementationUnavailableError, UnknownImplementationError])
async def test_setup_preserves_oauth_implementation_exception(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, error_type
) -> None:
    """Adding Repairs guidance must not discard core's translated exception."""
    mock_config_entry.add_to_hass(hass)
    error = error_type()
    with (
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.async_get_config_entry_implementation",
            side_effect=error,
        ),
        pytest.raises(error_type) as raised,
    ):
        await async_setup_entry(hass, mock_config_entry)
    assert raised.value is error
    assert raised.value.translation_domain == "homeassistant"
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, f"missing_application_credential_{mock_config_entry.entry_id}"
        )
        is not None
    )


async def test_setup_preserves_translated_oauth_connection_error(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    mock_config_entry.add_to_hass(hass)
    error = OAuth2TokenRequestConnectionError(domain=DOMAIN)
    with (
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session.async_ensure_token_valid",
            side_effect=error,
        ),
        pytest.raises(OAuth2TokenRequestConnectionError) as raised,
    ):
        await async_setup_entry(hass, mock_config_entry)
    assert raised.value is error
    assert raised.value.translation_domain == "homeassistant"
    assert raised.value.translation_key == "oauth2_helper_refresh_transient"


async def test_options_change_reloads_the_entry(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    assert await setup_entry(hass, mock_config_entry)
    first = mock_config_entry.runtime_data.coordinator

    hass.config_entries.async_update_entry(mock_config_entry, options={"scan_interval": 900})
    await hass.async_block_till_done()

    second = mock_config_entry.runtime_data.coordinator
    assert second is not first
    assert second.update_interval.total_seconds() == 900


async def test_token_refresh_does_not_reload_the_entry(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    """OAuth2Session rewrites entry.data periodically; that must not reload."""
    assert await setup_entry(hass, mock_config_entry)
    first = mock_config_entry.runtime_data.coordinator

    hass.config_entries.async_update_entry(
        mock_config_entry,
        data={**mock_config_entry.data, "token": {"access_token": "rotated"}},
    )
    await hass.async_block_till_done()

    assert mock_config_entry.runtime_data.coordinator is first
