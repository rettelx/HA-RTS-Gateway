"""RX handler for RTS frames received through native RF receivers.

The gateway exposes a ``radio_frequency`` receiver entity (HA 2026.12+):
every raw RF burst it captures is forwarded to Home Assistant, decoded here
with ``protocols.decode_timings`` and dispatched to every cover whose
address matches, including covers linked to a physical remote address.
"""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from functools import partial
from typing import Any

from homeassistant.components.radio_frequency import RadioFrequencyReceivedSignal
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_registry import (
    EVENT_ENTITY_REGISTRY_UPDATED,
    EventEntityRegistryUpdatedData,
)
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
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

# Minimum on-air duration of a real RTS burst: a 56-bit frame without the
# wakeup preamble is ~92 ms, ~191 ms with it. Shorter bursts are noise and
# are dropped before the full decode runs in the event loop.
MIN_RTS_BURST_US = 50_000

# Safety-net re-sync of the receiver subscriptions
RESYNC_INTERVAL = timedelta(seconds=30)


class SomfyRTSRxHandler:
    """Dispatches received RTS frames to cover entities."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the handler."""
        self._hass = hass
        self._unsubscribe: list[Any] = []
        self._subscriptions: dict[str, CALLBACK_TYPE] = {}
        self._unsub_states: CALLBACK_TYPE | None = None
        self._warned_no_receiver = False
        self._last_frames: dict[tuple[int, int], float] = {}
        self._press_counts: dict[tuple[int, int], int] = {}
        self._seen: dict[int, dict[str, Any]] = {}
        self._cleaned_up = False

    @callback
    def async_setup(self) -> None:
        """Subscribe to compatible RF receivers, now and as they appear.

        A gateway that connects after Home Assistant started must not be
        missed, so subscriptions are re-synced on entity registry changes,
        on state changes of known receivers (an ESPHome entry reload
        recreates the entity objects with the same entity IDs and fires no
        registry event) and periodically as a safety net.
        """

        self._sync_subscriptions()
        self._unsubscribe.append(
            self._hass.bus.async_listen(
                EVENT_ENTITY_REGISTRY_UPDATED, self._handle_registry_updated
            )
        )
        self._unsubscribe.append(
            async_track_time_interval(
                self._hass, self._handle_resync_interval, RESYNC_INTERVAL
            )
        )

    @callback
    def _handle_registry_updated(
        self, event: Event[EventEntityRegistryUpdatedData]
    ) -> None:
        """Re-sync receiver subscriptions when the entity registry changes."""

        # The registry event fires before the new entity joins the
        # radio_frequency component: sync now and once more, deferred.
        self._sync_subscriptions()
        self._schedule_sync()

    @callback
    def _handle_resync_interval(self, now: Any) -> None:
        """Periodic safety net for missed subscriptions."""

        self._sync_subscriptions()

    @callback
    def _handle_receiver_state_change(
        self, event: Event[EventStateChangedData]
    ) -> None:
        """Resubscribe a receiver that (re)appeared.

        An ESPHome entry reload destroys and recreates the entity objects
        with the same entity IDs without any registry event; the state
        written when the new entity is added is the only signal.
        """

        if self._cleaned_up or event.data.get("new_state") is None:
            return
        entity_id = event.data["entity_id"]
        old = self._subscriptions.pop(entity_id, None)
        if entity_id not in rf.get_receivers(self._hass):
            # No longer a compatible receiver: drop the subscription
            # instead of resubscribing to a dead entity.
            if old is not None:
                old()
            return
        if old is not None:
            old()
        self._subscribe(entity_id)

    def _schedule_sync(self) -> None:
        """Defer a subscription sync to the next loop iteration if possible."""

        loop = getattr(self._hass, "loop", None)
        if loop is not None:
            loop.call_soon(self._sync_subscriptions)
        else:
            self._sync_subscriptions()

    @callback
    def _sync_subscriptions(self) -> None:
        """Subscribe to every compatible receiver, drop the vanished ones."""

        if self._cleaned_up:
            # A call_soon deferred sync can fire after async_cleanup.
            return
        current = set(rf.get_receivers(self._hass))
        for receiver_id in list(self._subscriptions):
            if receiver_id not in current:
                self._subscriptions.pop(receiver_id)()
        for receiver_id in current:
            if receiver_id not in self._subscriptions:
                self._subscribe(receiver_id)
        self._track_receiver_states()
        if current:
            self._warned_no_receiver = False
            _LOGGER.debug(
                "Listening for RF signals on receivers: %s", ", ".join(sorted(current))
            )
        elif not self._warned_no_receiver:
            self._warned_no_receiver = True
            _LOGGER.warning(
                "No compatible radio_frequency receiver found (needs HA 2026.12+ "
                "and an ESPHome ir_rf_proxy entity with remote_receiver_id): "
                "physical remote tracking is off until one appears"
            )

    def _subscribe(self, receiver_id: str) -> None:
        """Subscribe to one receiver, tolerating registry races."""

        try:
            self._subscriptions[receiver_id] = rf.subscribe_receiver(
                self._hass,
                receiver_id,
                partial(self._handle_signal, receiver_id),
            )
        except HomeAssistantError as err:
            _LOGGER.debug("Could not subscribe to receiver %s: %s", receiver_id, err)

    def _track_receiver_states(self) -> None:
        """Watch state changes of the known receivers to catch reloads."""

        if self._unsub_states is not None:
            self._unsub_states()
            self._unsub_states = None
        entity_ids = sorted(self._subscriptions)
        if entity_ids:
            self._unsub_states = async_track_state_change_event(
                self._hass, entity_ids, self._handle_receiver_state_change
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

        self._cleaned_up = True
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe.clear()
        if self._unsub_states is not None:
            self._unsub_states()
            self._unsub_states = None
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
            # Sliding window: a long press (frames spanning more than
            # RX_DUPLICATE_TTL on air) must not be re-counted as a new
            # press. Safe: the key contains the rolling code, which
            # changes on every new press.
            self._last_frames[key] = now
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

        timings = list(signal.timings)
        if sum(abs(t) for t in timings) < MIN_RTS_BURST_US:
            return
        frame = decode_timings(timings)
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
