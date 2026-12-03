"""RX handler for RTS frames received through native RF receivers.

The gateway exposes a ``radio_frequency`` receiver entity (HA 2026.12+):
every raw RF burst it captures is forwarded to Home Assistant, decoded here
with ``protocols.decode_timings`` and dispatched to every cover whose
address matches, including covers linked to a physical remote address.
"""

from __future__ import annotations

import logging
import time
from functools import partial
from typing import Any

from homeassistant.components.radio_frequency import RadioFrequencyReceivedSignal
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.entity_registry import (
    EVENT_ENTITY_REGISTRY_UPDATED,
    EventEntityRegistryUpdatedData,
)

from . import rf
from .const import (
    DOMAIN,
    EVENT_FRAME,
    RX_DUPLICATE_TTL,
    SomfyCommand,
)
from .protocols import decode_timings

_LOGGER = logging.getLogger(__name__)

# How long a remotely seen address stays discoverable in the UI
RECENT_FRAME_TTL_S = 120.0


class SomfyRTSRxHandler:
    """Dispatches received RTS frames to cover entities."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the handler."""
        self._hass = hass
        self._unsubscribe: list[Any] = []
        self._subscriptions: dict[str, CALLBACK_TYPE] = {}
        self._last_frames: dict[tuple[int, int], float] = {}
        self._press_counts: dict[tuple[int, int], int] = {}
        self._seen: dict[int, dict[str, Any]] = {}

    @callback
    def async_setup(self) -> None:
        """Subscribe to compatible RF receivers, now and as they appear.

        A gateway that connects after Home Assistant started (or reconnects
        and recreates its entities) must not be missed, so the entity
        registry is watched and the receiver list re-synced on every change.
        """

        self._sync_subscriptions()
        self._unsubscribe.append(
            self._hass.bus.async_listen(
                EVENT_ENTITY_REGISTRY_UPDATED, self._handle_registry_updated
            )
        )

    @callback
    def _handle_registry_updated(
        self, event: Event[EventEntityRegistryUpdatedData]
    ) -> None:
        """Re-sync receiver subscriptions when the entity registry changes."""

        self._sync_subscriptions()

    @callback
    def _sync_subscriptions(self) -> None:
        """Subscribe to every compatible receiver, drop the vanished ones."""

        current = set(rf.get_receivers(self._hass))
        for receiver_id in list(self._subscriptions):
            if receiver_id not in current:
                self._subscriptions.pop(receiver_id)()
        for receiver_id in current:
            if receiver_id not in self._subscriptions:
                self._subscriptions[receiver_id] = rf.subscribe_receiver(
                    self._hass,
                    receiver_id,
                    partial(self._handle_signal, receiver_id),
                )
        if current:
            _LOGGER.debug(
                "Listening for RF signals on receivers: %s", ", ".join(sorted(current))
            )
        else:
            _LOGGER.warning(
                "No compatible radio_frequency receiver found (needs HA 2026.12+ "
                "and an ESPHome ir_rf_proxy entity with remote_receiver_id): "
                "physical remote tracking is off until one appears"
            )


    @callback
    def recent_addresses(
        self, max_age_s: float = RECENT_FRAME_TTL_S
    ) -> list[dict[str, Any]]:
        """Return remote addresses recently heard on air.

        Used by the options flow to let the user pick a remote by pressing
        its buttons instead of typing its address. Gateway loopback frames
        are not tracked.
        """
        now = time.monotonic()
        self._seen = {
            address: info
            for address, info in self._seen.items()
            if now - info["time"] <= max_age_s
        }
        result = [
            {
                "address": address,
                "command": info["command"],
                "age": round(now - info["time"], 1),
            }
            for address, info in self._seen.items()
        ]
        result.sort(key=lambda item: item["age"])
        return result

    @callback
    def async_cleanup(self) -> None:
        """Stop listening."""

        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe.clear()
        for unsubscribe in self._subscriptions.values():
            unsubscribe()
        self._subscriptions.clear()


    @callback
    def _dispatch(
        self,
        address: int,
        command: SomfyCommand | None,
        rolling_code: int,
        device: str | None,
        step: int,
        bits: int = 56,
        command_code: int = 0,
    ) -> None:
        """Forward a frame to all matching covers and fire an event."""
        now = time.monotonic()

        # Every RTS press is repeated on air several times with the same
        # rolling code. The first frame fires the event; the repeats are
        # only forwarded to the covers, with their count (long-press
        # detection on timed tilt motors).
        key = (address, rolling_code)
        last = self._last_frames.get(key)
        if last is not None and now - last < RX_DUPLICATE_TTL:
            repeat = self._press_counts.get(key, 1) + 1
            self._press_counts[key] = repeat
        else:
            self._last_frames[key] = now
            self._press_counts.pop(key, None)
            repeat = 1
            if len(self._last_frames) > 256:
                self._last_frames = {
                    k: t for k, t in self._last_frames.items() if now - t < RX_DUPLICATE_TTL
                }
                self._press_counts = {
                    k: c for k, c in self._press_counts.items() if k in self._last_frames
                }

        recent_tx = self._hass.data.get(DOMAIN, {}).get("recent_tx", {})
        if len(recent_tx) > 256:
            for k, until in list(recent_tx.items()):
                if now >= until:
                    del recent_tx[k]

        # Loopback of our own transmissions (the gateway's CC1101 hears
        # the frames Home Assistant sends): the frame is reported once per
        # press like a remote frame, but never forwarded to the entities.
        # recent_tx values are absolute loopback deadlines (stamped by
        # rf.async_send_command as now + air_time + TX_LOOPBACK_MARGIN_S).
        sent_until = recent_tx.get(key)
        is_loopback = sent_until is not None and now < sent_until

        if repeat == 1:
            self._fire_frame_event(
                address, command, rolling_code, device, step, bits,
                command_code, source="gateway" if is_loopback else "remote",
            )
        if is_loopback:
            return
        if repeat == 1:
            self._seen[address] = {
                "time": now,
                "command": command.value if command is not None else "?",
            }

        matched = False
        for entry in self._hass.config_entries.async_entries(DOMAIN):
            runtime = getattr(entry, "runtime_data", None)
            if runtime is None:
                continue
            for entity in runtime.entities.values():
                if address in entity.linked_remote_addresses_int or (
                    address == entity._address_int
                ):
                    if command == SomfyCommand.SENSOR:
                        # A linked sun/wind sensor frame: update the alarm
                        # attributes of covers, not the position estimate.
                        update_sensor = getattr(
                            entity, "async_update_sensor_state", None
                        )
                        if update_sensor is not None:
                            update_sensor(rolling_code, device)
                    else:
                        entity.async_update_from_rx(
                            command, rolling_code, device, step, repeat
                        )
                    matched = True
            for sensor in runtime.sensors.values():
                if sensor._address_int == address and command == SomfyCommand.SENSOR:
                    sensor.async_update_from_rx(rolling_code, device)
                    matched = True
        if not matched:
            _LOGGER.debug(
                "RTS frame from unlinked address %d (command=%s)",
                address,
                command.value if command else "?",
            )

    def _fire_frame_event(
        self,
        address: int,
        command: SomfyCommand | None,
        rolling_code: int,
        device: str | None,
        step: int,
        bits: int,
        command_code: int,
        source: str,
    ) -> None:
        """Fire a rts_gateway_frame event on the HA event bus."""
        self._hass.bus.async_fire(
            EVENT_FRAME,
            {
                "address": address,
                "command": command.value if command is not None else None,
                "command_code": command_code,
                "rolling_code": rolling_code,
                "device": device,
                "step": step,
                "bits": bits,
                "source": source,
            },
        )

    @callback
    def _handle_signal(
        self, receiver_id: str, signal: RadioFrequencyReceivedSignal
    ) -> None:
        """Decode a raw RF burst and dispatch it when it is an RTS frame."""

        frame = decode_timings(list(signal.timings))
        if frame is None:
            return
        self._dispatch(
            frame.address,
            frame.command,
            frame.rolling_code,
            receiver_id,
            frame.step,
            frame.bits,
            frame.command_code,
        )
