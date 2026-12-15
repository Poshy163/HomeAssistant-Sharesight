"""Resolve active Sharesight sensor identities consistently across HA features."""

from __future__ import annotations

from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

from .const import APP_VERSION, DOMAIN


def value_sensor_unique_ids(resource_id: str) -> tuple[str, str]:
    """Match the current and historical report keys adopted by the sensor platform."""
    return (f"{resource_id}_value_{APP_VERSION}", f"{resource_id}_report_value_{APP_VERSION}")


@callback
def async_resolve_sensor(hass: HomeAssistant, entry_id: str, *unique_ids: str) -> str | None:
    """Find the registered sensor of this entry, respecting renames and disabled rows."""
    registry = er.async_get(hass)
    for unique_id in unique_ids:
        entity_id = registry.async_get_entity_id(SENSOR_DOMAIN, DOMAIN, unique_id)
        if entity_id is None:
            continue
        row = registry.async_get(entity_id)
        if row is not None and row.config_entry_id == entry_id:
            # Prefer the same first match as the sensor. A disabled canonical
            # entity must not fall through to a retired historical alias.
            return entity_id if row.disabled_by is None else None
    return None
