"""System health info for the Sharesight integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components import system_health
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import (
    ACCOUNT_DEVELOPER,
    ACCOUNT_STANDARD,
    API_URL_BASE,
    CONF_ACCOUNT_TYPE,
    DEFAULT_ACCOUNT_TYPE,
    DOMAIN,
)


@callback
def async_register(hass: HomeAssistant, register: system_health.SystemHealthRegistration) -> None:
    """Register system health info."""
    register.async_register_info(_system_health_info)


async def _system_health_info(hass: HomeAssistant) -> dict[str, Any]:
    """Report health without exposing account identifiers or financial data."""
    configured = hass.config_entries.async_entries(DOMAIN, include_ignore=False)
    coordinators = [
        entry.runtime_data.coordinator
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
        if getattr(entry, "runtime_data", None) is not None
    ]
    info: dict[str, Any] = {
        "configured_portfolios": len(configured),
        "loaded_portfolios": len(coordinators),
        "degraded_portfolios": sum(
            not coordinator.last_update_success
            or coordinator.is_degraded
            or coordinator.lockout_seconds_remaining > 0
            for coordinator in coordinators
        ),
    }
    # The health panel runs these reachability probes asynchronously. Avoid
    # contacting the developer sandbox for ordinary production installations.
    environments = {
        entry.data.get(CONF_ACCOUNT_TYPE, DEFAULT_ACCOUNT_TYPE)
        for entry in configured
        if not entry.disabled_by
    }
    for environment, key in (
        (ACCOUNT_STANDARD, "can_reach_api"),
        (ACCOUNT_DEVELOPER, "can_reach_edge_api"),
    ):
        if environment in environments:
            info[key] = system_health.async_check_can_reach_url(hass, API_URL_BASE[environment])
    # Serving cached data advances last_update_success_time but not data_timestamp.
    last_update = max(
        (c.data_timestamp for c in coordinators if c.data_timestamp is not None),
        default=None,
    )
    if last_update is not None:
        info["last_successful_update"] = dt_util.as_utc(last_update)
    return info
