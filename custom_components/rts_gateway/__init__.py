"""Custom integration for RTS covers.

Sends RTS commands through the native ``radio_frequency`` transmitter
entity (exposed by an ESPHome gateway with a CC1101), and updates cover
state from RTS frames received on the gateway's ``radio_frequency``
receiver entity (HA 2026.12+) and decoded here in Python.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from . import rf
from .const import (
    CONF_ADDRESS,
    CONF_DEVICES,
    CONF_ENABLE_RX,
    CONF_SENSORS,
    CONF_TRANSMITTER_ID,
    DEFAULT_ENABLE_RX,
    DOMAIN,
    PLATFORMS,
)
from .rolling_code import RollingCodeStore
from .rx_handler import SomfyRTSRxHandler
from .services import async_setup_services, async_unload_services

_LOGGER = logging.getLogger(__name__)

# Repair issue raised when the configured transmitter entity no
# longer exists: the user must reconfigure or remove the entry.
ISSUE_TRANSMITTER_MISSING = "transmitter_missing"


def transmitter_missing_issue_id(transmitter_id: Any) -> str:
    """Return the repair issue id of a transmitter."""
    return f"{ISSUE_TRANSMITTER_MISSING}_{transmitter_id or 'unknown'}"


@callback
def _entity_registered(hass: HomeAssistant, transmitter_id: Any) -> bool:
    """Return whether the transmitter entity exists in the registry.

    The entity registry is loaded before config entries set up, so
    an existing entity is registered even while its state is still
    unavailable (the gateway is still connecting).
    """
    if not transmitter_id:
        return False
    return er.async_get(hass).async_get(str(transmitter_id)) is not None


@dataclass
class SomfyRTSRuntimeData:
    """Runtime state of a loaded RTS config entry."""

    entities: dict[str, Any] = field(default_factory=dict)
    sensors: dict[Any, Any] = field(default_factory=dict)
    my_sensors: dict[str, Any] = field(default_factory=dict)
    my_numbers: dict[str, Any] = field(default_factory=dict)
    options_snapshot: dict[str, Any] = field(default_factory=dict)
    reload_requested: bool = False


@callback
def request_entry_reload(entry: ConfigEntry) -> None:
    """Mark a structural data change for the next update listener."""
    runtime = getattr(entry, "runtime_data", None)
    if runtime is not None:
        runtime.reload_requested = True


def _rx_enabled(entry: ConfigEntry) -> bool:
    """Return whether RX is enabled for an entry (options override data)."""
    return bool(
        entry.options.get(
            CONF_ENABLE_RX, entry.data.get(CONF_ENABLE_RX, DEFAULT_ENABLE_RX)
        )
    )


def _ensure_rx_handler(hass: HomeAssistant) -> None:
    """Start the global RX handler if not already running."""
    if "rx_handler" in hass.data[DOMAIN]:
        return
    handler = SomfyRTSRxHandler(hass)
    handler.async_setup()
    hass.data[DOMAIN]["rx_handler"] = handler


async def async_setup(hass: HomeAssistant, config: dict[str, Any] | None) -> bool:
    """Set up the RTS domain."""
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].setdefault("rolling_codes", RollingCodeStore(hass))
    await async_setup_services(hass)
    return True


@callback
def _remove_stale_devices(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop registry devices whose RTS address left the entry data.

    The options flow edits the entry, which reloads it; devices of
    removed addresses are not re-created by the platforms, and their
    registry entries would linger as disabled entities. Removing a
    device also removes its entities: the entity registry listens
    for device removals.
    """
    identifiers: set[str] = {
        str(device.get(CONF_ADDRESS)) for device in entry.data.get(CONF_DEVICES, [])
    }
    identifiers.update(
        f"sensor_{sensor.get(CONF_ADDRESS)!s}"
        for sensor in entry.data.get(CONF_SENSORS, [])
    )
    registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        if any(
            domain == DOMAIN and identifier not in identifiers
            for domain, identifier in device.identifiers
        ):
            registry.async_remove_device(device.id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up RTS from a config entry."""
    if DOMAIN not in hass.data or "rolling_codes" not in hass.data[DOMAIN]:
        # async_setup runs before the first entry, but stay defensive.
        await async_setup(hass, None)
    else:
        # async_setup runs once per HA session: re-register the services
        # in case a previous unload of the last entry removed them.
        await async_setup_services(hass)

    transmitter_id = entry.data.get(CONF_TRANSMITTER_ID)
    if transmitter_id not in rf.get_transmitters(hass):
        # Raise a repair when the transmitter is gone from the registry
        # (gateway removed or renamed) or online but no longer RTS
        # compatible (retuned): a silent retry would never recover.
        # Registered but unavailable means the gateway is still
        # connecting: keep the silent retry.
        state = hass.states.get(str(transmitter_id)) if transmitter_id else None
        gone = not _entity_registered(hass, transmitter_id)
        online_incompatible = state is not None and state.state not in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        )
        if gone or online_incompatible:
            ir.async_create_issue(
                hass,
                DOMAIN,
                transmitter_missing_issue_id(transmitter_id),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_TRANSMITTER_MISSING,
                translation_placeholders={
                    "transmitter": str(transmitter_id or "unknown"),
                },
            )
        raise ConfigEntryNotReady("RF transmitter not available yet")

    # The transmitter is back: clear any missing-transmitter repair.
    ir.async_delete_issue(
        hass, DOMAIN, transmitter_missing_issue_id(transmitter_id)
    )

    # Per-entry runtime data lives on the entry itself; Home Assistant
    # clears it automatically when the entry is unloaded.
    entry.runtime_data = SomfyRTSRuntimeData(
        options_snapshot=dict(entry.options)
    )
    hass.data[DOMAIN].setdefault("loaded_entries", set()).add(
        entry.entry_id
    )

    if _rx_enabled(entry):
        _ensure_rx_handler(hass)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    _remove_stale_devices(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload for options changes and marked structural data changes only."""
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        await hass.config_entries.async_reload(entry.entry_id)
        return

    options_snapshot = getattr(runtime, "options_snapshot", None)
    options_changed = options_snapshot is None or entry.options != options_snapshot
    reload_requested = bool(getattr(runtime, "reload_requested", False))
    if options_changed or reload_requested:
        await hass.config_entries.async_reload(entry.entry_id)
    runtime.options_snapshot = dict(entry.options)
    runtime.reload_requested = False


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a RTS config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unload_ok:
        return False

    hass.data[DOMAIN].get("loaded_entries", set()).discard(entry.entry_id)

    # Stop the RX handler and services when no loaded entry remains.
    # The entry being unloaded (or removed) is still returned by
    # async_entries during this call, so loaded entries are told
    # apart by their data in hass.data.
    loaded = [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.entry_id in hass.data[DOMAIN].get("loaded_entries", set())
    ]
    if not any(_rx_enabled(e) for e in loaded):
        handler = hass.data[DOMAIN].pop("rx_handler", None)
        if handler is not None:
            handler.async_cleanup()

    if not loaded:
        await async_unload_services(hass)
        # tx_air/recent_tx are intentionally kept: an in-flight send may
        # still hold the per-transmitter lock, and the absolute loopback
        # deadlines must survive a reload (recent_tx self-prunes).

    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the missing-transmitter repair issue together with the entry."""

    ir.async_delete_issue(
        hass,
        DOMAIN,
        transmitter_missing_issue_id(entry.data.get(CONF_TRANSMITTER_ID)),
    )
