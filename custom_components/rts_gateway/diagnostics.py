"""Diagnostics support for the RTS integration."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_TRANSMITTER_ID, DOMAIN


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a RTS config entry.

    Includes the device configuration (addresses, travel times, options).
    Rolling codes are redacted: address + rolling code is enough to
    replay frames accepted by the motor's anti-replay window, and
    diagnostics files are routinely attached to public bug reports.
    """
    data: dict[str, Any] = {
        "version": "2.0.0",
        "transmitter": entry.data.get(CONF_TRANSMITTER_ID),
        "options": dict(entry.options),
        "devices": [dict(d) for d in entry.data.get("devices", [])],
        "sensors": [dict(s) for s in entry.data.get("sensors", [])],
    }
    store = hass.data.get(DOMAIN, {}).get("rolling_codes")
    count = store.stored_address_count() if store is not None else 0
    data["rolling_codes"] = (
        f"redacted ({count} address{'es' if count != 1 else ''})"
        if store is not None
        else "absent"
    )
    entities: dict[str, str] = {}
    runtime = getattr(entry, "runtime_data", None)
    for entity_id, entity in (
        (runtime.entities if runtime is not None else {}).items()
    ):
        entities[entity_id] = type(entity).__name__
    data["entities"] = entities
    return data
