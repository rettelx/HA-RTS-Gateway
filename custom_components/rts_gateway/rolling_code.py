"""Persistent rolling code storage for RTS virtual remotes.

A RTS receiver only accepts rolling codes close to the last one it
saw (window of a few hundred codes). Losing the counter would desynchronize
the virtual remote and require re-pairing every motor, so counters are
persisted in HA storage and incremented on every transmission.

Addresses are unique across config entries, so a single store keyed by
address is used.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_KEY = "rts_gateway.rolling_codes"
DEFAULT_STARTING_COUNTER = 1
ROLLING_CODE_MODULUS = 0x10000
ROLLING_CODE_MAX = ROLLING_CODE_MODULUS - 1



def _normalize_stored_counter(value: Any) -> int:
    """Return a safe 16-bit counter from possibly corrupted storage.

    Positive integer values wrap explicitly modulo 2^16. Malformed and
    negative values fall back to the initial counter instead of being
    emitted as an arbitrary code. The next value persisted after a
    consumption is wrapped by the caller.
    """
    if isinstance(value, bool):
        return DEFAULT_STARTING_COUNTER
    if isinstance(value, float) and not value.is_integer():
        return DEFAULT_STARTING_COUNTER
    try:
        counter = int(value)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_STARTING_COUNTER
    if counter < 0:
        return DEFAULT_STARTING_COUNTER
    return counter % ROLLING_CODE_MODULUS


class RollingCodeStore:
    """Persistent per-address rolling code store."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the store."""
        self._hass = hass
        self._store = Store[dict[str, Any]](hass, STORAGE_VERSION, STORAGE_KEY)
        self._data: dict[str, Any] | None = None
        # Mutations (consume / set / remove) are serialized: two
        # concurrent transmissions on the same address must never
        # consume the same rolling code.
        self._lock = asyncio.Lock()

    async def _async_load(self) -> dict[str, Any]:
        """Load storage data once and repair its top-level shape."""
        if self._data is None:
            stored = await self._store.async_load()
            data = stored if isinstance(stored, dict) else {}
            if not isinstance(data.get("devices"), dict):
                data["devices"] = {}
            self._data = data
        return self._data

    @callback
    def stored_address_count(self) -> int:
        """Return how many addresses have a stored rolling code."""

        if self._data is None:
            return 0
        devices = self._data.get("devices", {})
        return len(devices) if isinstance(devices, dict) else 0

    @staticmethod
    def _device_counter(data: dict[str, Any], address: int) -> int:
        """Read and normalize one address counter."""
        device = data["devices"].get(str(address), {})
        if not isinstance(device, dict):
            return DEFAULT_STARTING_COUNTER
        return _normalize_stored_counter(
            device.get("counter", DEFAULT_STARTING_COUNTER)
        )

    async def async_get(self, address: int) -> int:
        """Get the next rolling code for an address without consuming it."""
        data = await self._async_load()
        return self._device_counter(data, address)

    async def async_get_next(self, address: int) -> int:
        """Consume and persist the next rolling code for an address."""
        async with self._lock:
            data = await self._async_load()
            counter = self._device_counter(data, address)
            next_counter = (counter + 1) % ROLLING_CODE_MODULUS
            data["devices"][str(address)] = {"counter": next_counter}
            await self._store.async_save(data)
        _LOGGER.debug("Rolling code %d consumed for address %d", counter, address)
        return counter

    async def async_set(self, address: int, counter: int) -> None:
        """Force a valid 16-bit counter for an address (e.g. re-pairing)."""
        if (
            isinstance(counter, bool)
            or not isinstance(counter, int)
            or not 0 <= counter <= ROLLING_CODE_MAX
        ):
            raise ValueError(
                f"Rolling code {counter!r} out of 16-bit range"
            )
        async with self._lock:
            data = await self._async_load()
            data["devices"][str(address)] = {"counter": counter}
            await self._store.async_save(data)

    async def async_remove(self, address: int) -> None:
        """Forget an address."""
        async with self._lock:
            data = await self._async_load()
            data["devices"].pop(str(address), None)
            await self._store.async_save(data)
