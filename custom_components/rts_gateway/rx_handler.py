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
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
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

PressCommand = SomfyCommand | int


class SomfyRTSRxHandler:
    """Dispatches received RTS frames to cover entities."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the handler."""
        self._hass = hass
        self._unsubscribe: list[Any] = []
        self._subscriptions: dict[str, CALLBACK_TYPE] = {}
        self._unsub_states: CALLBACK_TYPE | None = None
        self._warned_no_receiver = False
        # The logical command is part of the press identity. Raw synonyms
        # (for example UP and MY+UP) have already been collapsed by the
        # decoder, while distinct commands with the same rolling code must
        # not suppress one another. Loopback uses a separate (address, code)
        # key because recent_tx is stamped without command information.
        self._last_frames: dict[tuple[int, int, PressCommand], float] = {}
        self._press_counts: dict[tuple[int, int, PressCommand], int] = {}
        self._receiver_last_frames: dict[
            tuple[int, int, PressCommand, str], float
        ] = {}
        self._receiver_press_counts: dict[
            tuple[int, int, PressCommand, str], int
        ] = {}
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
        """Re-sync subscriptions for radio_frequency registry changes only."""
        entity_id = event.data.get("entity_id")
        if entity_id is not None and not entity_id.startswith("radio_frequency."):
            return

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
        """Update a subscription only when the receiver lifecycle changes.

        Timestamp and attribute updates happen for every received frame;
        they must not churn the subscription. Appearance and a return from
        unavailable/unknown are the relevant transitions. A removal is left
        to the periodic sync so a same-id re-creation remains observable.
        """
        if self._cleaned_up:
            return
        entity_id = event.data["entity_id"]
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        if new_state is None:
            # Keep the tracker until a sync confirms that the receiver
            # vanished: ESPHome reloads remove then recreate the same id.
            return

        appeared = old_state is None
        returned = (
            old_state is not None
            and old_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            and new_state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
        )
        if not (appeared or returned):
            return

        self._remove_subscription(entity_id)
        if entity_id in rf.get_receivers(self._hass):
            self._subscribe(entity_id)
        self._track_receiver_states()

    def _remove_subscription(self, receiver_id: str) -> None:
        """Remove one receiver subscription if present."""
        unsubscribe = self._subscriptions.pop(receiver_id, None)
        if unsubscribe is not None:
            unsubscribe()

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
                self._remove_subscription(receiver_id)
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


    def _is_known_address(self, address: int) -> bool:
        """Return whether an address belongs to a configured device or remote."""
        for entry in self._hass.config_entries.async_entries(DOMAIN):
            runtime = getattr(entry, "runtime_data", None)
            if runtime is None:
                continue
            for entity in runtime.entities.values():
                if address in entity.linked_remote_addresses_int or (
                    address == entity._address_int
                ):
                    return True
            for sensor in runtime.sensors.values():
                if sensor._address_int == address:
                    return True
        return False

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
        enc_key: int = 0,
    ) -> bool:
        """Dispatch a frame and return whether Home Assistant recognizes it.

        Recognition depends on the address or an intentional own loopback,
        not on event firing or whether entity forwarding is filtered.
        """
        now = time.monotonic()

        # Every RTS press is repeated on air several times with the same
        # rolling code. Count repeats per receiver, then expose only the
        # logical maximum: simultaneous copies must not inflate a long
        # press or cause another logical action.
        # Unknown commands use their raw code as identity; known commands
        # use the logical value so decoder synonyms still share a press.
        command_key: PressCommand = (
            command if command is not None else command_code
        )
        key = (address, rolling_code, command_key)
        receiver_key = (address, rolling_code, command_key, device or "")
        last = self._last_frames.get(key)
        new_press = last is None or now - last >= RX_DUPLICATE_TTL
        previous_repeat = 0 if new_press else self._press_counts.get(key, 1)

        if new_press:
            receiver_repeat = 1
        else:
            receiver_last = self._receiver_last_frames.get(receiver_key)
            if (
                receiver_last is not None
                and now - receiver_last < RX_DUPLICATE_TTL
            ):
                receiver_repeat = (
                    self._receiver_press_counts.get(receiver_key, 1) + 1
                )
            else:
                receiver_repeat = 1

        # Sliding windows: a long press spanning more than the TTL must
        # not be re-counted as a new press. The rolling code changes on
        # every new press.
        self._last_frames[key] = now
        self._receiver_last_frames[receiver_key] = now
        self._receiver_press_counts[receiver_key] = receiver_repeat
        repeat = max(previous_repeat, receiver_repeat)
        self._press_counts[key] = repeat
        forward_to_entities = new_press or repeat > previous_repeat

        if (
            len(self._last_frames) > 256
            or len(self._press_counts) > 256
            or len(self._receiver_last_frames) > 256
            or len(self._receiver_press_counts) > 256
        ):
            self._last_frames = {
                k: t
                for k, t in self._last_frames.items()
                if now - t < RX_DUPLICATE_TTL
            }
            self._press_counts = {
                k: c
                for k, c in self._press_counts.items()
                if k in self._last_frames
            }
            self._receiver_last_frames = {
                k: t
                for k, t in self._receiver_last_frames.items()
                if now - t < RX_DUPLICATE_TTL
            }
            self._receiver_press_counts = {
                k: c
                for k, c in self._receiver_press_counts.items()
                if k in self._receiver_last_frames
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
        # Deliberately do not include the logical command here: recent_tx
        # is keyed by (address, rolling_code) in rf.async_send_command.
        sent_until = recent_tx.get((address, rolling_code))
        is_loopback = sent_until is not None and now < sent_until
        recognized = is_loopback or self._is_known_address(address)

        if new_press:
            self._fire_frame_event(
                address, command, rolling_code, device, step, bits,
                command_code, source="gateway" if is_loopback else "remote",
                enc_key=enc_key,
            )
        if is_loopback or not forward_to_entities:
            return recognized
        if command is None:
            # Keep unknown frames observable on the event bus, but never
            # pass None into entity logic where it could be misinterpreted.
            _LOGGER.debug(
                "Ignoring unsupported RTS command code=%s key=%s address=%d",
                command_code,
                enc_key,
                address,
            )
            return recognized
        if new_press:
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
        return recognized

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
        enc_key: int = 0,
    ) -> None:
        """Fire a rts_gateway_frame event on the HA event bus."""
        self._hass.bus.async_fire(
            EVENT_FRAME,
            {
                "address": address,
                "command": command.value if command is not None else None,
                "command_code": command_code,
                "enc_key": enc_key,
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
    ) -> bool:
        """Decode and dispatch an RTS burst, returning HA recognition.

        Known addresses and intentional own loopback are recognized even
        when duplicate or loopback filtering prevents entity updates.
        Unknown addresses still produce events, and supported commands
        feed discovery, but return False so they do not update the HA
        receiver timestamp. Noise and undecodable bursts are not recognized.
        """

        timings = list(signal.timings)
        if sum(abs(t) for t in timings) < MIN_RTS_BURST_US:
            return False
        frame = decode_timings(timings)
        if frame is None:
            return False
        return self._dispatch(
            frame.address,
            frame.command,
            frame.rolling_code,
            receiver_id,
            frame.step,
            frame.bits,
            frame.command_code,
            enc_key=frame.enc_key,
        )
