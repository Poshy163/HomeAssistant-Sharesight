"""Portfolio targeting through Home Assistant's scoped device helper."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, ServiceCall
from homeassistant.exceptions import ServiceValidationError, Unauthorized, UnknownUser
import pytest

from custom_components.sharesight import services
from custom_components.sharesight.const import DOMAIN


def _entry(*, state=ConfigEntryState.LOADED, runtime=True):
    return SimpleNamespace(
        state=state,
        runtime_data=SimpleNamespace(coordinator=object()) if runtime else None,
    )


def test_device_target_uses_the_helper_resolved_config_entry(monkeypatch):
    """The helper handles both current IDs and pre-migration composite IDs."""
    entry = _entry()
    device = SimpleNamespace(config_entry_id="owning-entry")
    lookup = Mock(return_value=(device, entry))
    monkeypatch.setattr(services.dr, "async_get_device_and_config_entry_for_domain", lookup)
    monkeypatch.setattr(services, "_loaded_entries", lambda _hass: [])
    hass = object()
    call = SimpleNamespace(data={"device_id": "stored-composite-or-current-id"})

    assert services._resolve_coordinator(hass, call) is entry.runtime_data.coordinator
    lookup.assert_called_once_with(hass, "stored-composite-or-current-id", domain=DOMAIN)


@pytest.mark.parametrize(
    ("device", "entry", "reason"),
    [
        (None, None, "no_such_device"),
        (object(), None, "device_not_portfolio"),
        (object(), _entry(state=ConfigEntryState.SETUP_RETRY), "device_not_portfolio"),
        (object(), _entry(runtime=False), "device_not_portfolio"),
    ],
)
def test_missing_foreign_or_unloaded_device_target_is_rejected(monkeypatch, device, entry, reason):
    monkeypatch.setattr(
        services.dr,
        "async_get_device_and_config_entry_for_domain",
        lambda *_args, **_kw: (device, entry),
    )
    monkeypatch.setattr(services, "_loaded_entries", lambda _hass: [])
    with pytest.raises(ServiceValidationError) as raised:
        services._resolve_coordinator(object(), SimpleNamespace(data={"device_id": "target"}))
    assert raised.value.translation_key == reason


@pytest.mark.parametrize(
    ("readable", "consolidated", "allowed"),
    [
        ({"sensor.a", "sensor.b"}, False, True),
        ({"sensor.a"}, False, False),
        ({"sensor.a", "sensor.b"}, True, False),
    ],
)
def test_portfolio_reads_require_full_target_visibility(
    monkeypatch, readable, consolidated, allowed
):
    user = SimpleNamespace(
        is_admin=False,
        permissions=SimpleNamespace(check_entity=lambda entity_id, _policy: entity_id in readable),
    )
    hass = SimpleNamespace(auth=SimpleNamespace(async_get_user=AsyncMock(return_value=user)))
    call = SimpleNamespace(context=Context(user_id="someone"), data={"consolidated": consolidated})
    monkeypatch.setattr(
        services, "_resolve_entry", lambda *_: SimpleNamespace(entry_id="portfolio")
    )
    monkeypatch.setattr(services.er, "async_get", lambda _: object())
    monkeypatch.setattr(
        services.er,
        "async_entries_for_config_entry",
        lambda *_: [SimpleNamespace(entity_id="sensor.a"), SimpleNamespace(entity_id="sensor.b")],
    )
    handler = AsyncMock(return_value={"verified": True})
    if allowed:
        assert asyncio.run(services._run_portfolio_action(hass, handler, call)) == {
            "verified": True
        }
    else:
        with pytest.raises(Unauthorized):
            asyncio.run(services._run_portfolio_action(hass, handler, call))
        handler.assert_not_called()


def test_private_actions_require_admin_even_with_ordinary_portfolio_read_access():
    handlers = {}

    class Registry:
        def has_service(self, domain, name):
            return False

        def async_register(self, domain, name, handler, *args, **kwargs):
            handlers[name] = handler

    hass = SimpleNamespace(
        services=Registry(),
        auth=SimpleNamespace(
            async_get_user=AsyncMock(return_value=SimpleNamespace(is_admin=False))
        ),
    )
    services.async_setup_services(hass)
    for action in (services.SERVICE_GET_LOGIN_LINK, services.SERVICE_EXPORT_RAW_SNAPSHOT):
        call = ServiceCall(hass, DOMAIN, action, {}, context=Context(user_id="regular"))
        with pytest.raises(Unauthorized):
            asyncio.run(handlers[action](call))


def test_an_internal_call_keeps_automation_access_but_an_unknown_user_is_refused():
    hass = SimpleNamespace(auth=SimpleNamespace(async_get_user=AsyncMock(return_value=None)))
    handler = AsyncMock(return_value={"ok": True})
    assert asyncio.run(
        services._run_portfolio_action(hass, handler, SimpleNamespace(context=Context()))
    ) == {"ok": True}
    with pytest.raises(UnknownUser):
        asyncio.run(
            services._run_portfolio_action(
                hass, handler, SimpleNamespace(context=Context(user_id="missing"))
            )
        )
