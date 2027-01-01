"""Cover platform for the RTS integration."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from homeassistant.components.cover import (
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.restore_state import RestoreEntity

from . import rf
from .availability import TransmitterAvailabilityMixin
from .const import (
    CONF_ADDRESS,
    CONF_CLOSE_TIME_MS,
    CONF_DEVICE_TYPE,
    CONF_DEVICES,
    CONF_GROUP,
    CONF_GROUP_ADDRESSES,
    CONF_INVERT,
    CONF_INVERT_POSITION,
    CONF_LINKED_REMOTE_ADDRESSES,
    CONF_MY_POSITION,
    CONF_NAME,
    CONF_OPEN_TIME_MS,
    CONF_PROTOCOL,
    CONF_SIMULATE_MY,
    CONF_STEP_SIZE,
    CONF_STOP_METHOD,
    CONF_TILT,
    CONF_TILT_STEP_PERCENT,
    CONF_TILT_TIME_MS,
    CONF_TOGGLE_COMMAND,
    CONF_TRANSMITTER_ID,
    COVER_DEVICE_TYPES,
    DEFAULT_CLOSE_TIME_MS,
    DEFAULT_FRAME_REPEATS,
    DEFAULT_OPEN_TIME_MS,
    DEFAULT_STEP_SIZE,
    DEFAULT_TILT_STEP_PERCENT,
    DEFAULT_TILT_TIME_MS,
    DEVICE_TYPE_MAPPING,
    DEVICE_TYPE_TO_DEVICE_CLASS,
    DOMAIN,
    LONG_PRESS_MIN_S,
    ONE_BUTTON_DEVICE_TYPES,
    SENSOR_SUN_BIT,
    SENSOR_WIND_BIT,
    SETMY_REPEATS,
    STOP_METHOD_PULSE,
    TILT_PRESS_END_S,
    TILT_PRESS_REPEATS,
    TILT_STEP_INTERVAL_S,
    SomfyCommand,
    SomfyDeviceType,
    SomfyProtocol,
    device_type_label,
)
from .protocols import (
    validate_address,
    validate_command,
    validate_frame_repeats,
    validate_step_size,
)

# Radio actions are serialized per entity to avoid overlapping bursts.
PARALLEL_UPDATES = 1
_LOGGER = logging.getLogger(__name__)

# Display refresh cadence while moving. The position is a
# live-computed property, so the tick only pushes it to the state
# machine; 0.25 s keeps the UI close to the real movement instead of
# jumping in 1 s steps (~5 % per step on a 20 s travel).
DISPLAY_UPDATE_INTERVAL = timedelta(seconds=0.25)
# Safety-net cadence of the movement tick. The precise stop timer
# fires at the exact estimated target time; this tick only retries a
# late/failed stop frame, shrinking the residual overshoot.
SAFETY_TICK_INTERVAL = timedelta(seconds=0.25)
# Breathing room between the radio bursts of a group's member
# commands: back-to-back bursts flap the CC1101 between RX and TX
# and frames get lost (see the warning in esphome.yaml). Spacing
# the direction presses also staggers each member's stop frame.
GROUP_MEMBER_FRAME_GAP_S = 0.2
# Direction presses of a group command use a single repeat (the
# encoder sends the burst repeat_count+1 times): ~1.05 s on air, like a
# physical remote.
GROUP_MEMBER_FRAME_REPEATS = 1
# Max attempts of the group radio stop frame before giving up
GROUP_STOP_MAX_RETRIES = 5
# Update cadence of the timed tilt estimate (56-bit tilt motors)
_TILT_TIMED_TICK_S = 0.25
# Poll cadence while waiting for a remote press to end
_PRESS_POLL_S = 0.1

# Command swap applied when the motor is mounted upside down: HA "open"
# must drive the motor's DOWN, and vice versa, on both TX and RX.
_INVERT_COMMANDS = {
    SomfyCommand.UP: SomfyCommand.DOWN,
    SomfyCommand.DOWN: SomfyCommand.UP,
    SomfyCommand.STEP_UP: SomfyCommand.STEP_DOWN,
    SomfyCommand.STEP_DOWN: SomfyCommand.STEP_UP,
}

# Physical button emitted for each cycle of a one-button cover. MY is the
# reference-compatible default; UP/DOWN accommodate receivers whose single
# button is wired to one of those commands. No unvalidated 80-bit Toggle
# encoding is introduced here.
_ONE_BUTTON_COMMANDS = {
    SomfyCommand.MY.value: SomfyCommand.MY,
    SomfyCommand.UP.value: SomfyCommand.UP,
    SomfyCommand.DOWN.value: SomfyCommand.DOWN,
}


def _clamp(value: int, low: int = 0, high: int = 100) -> int:
    return min(high, max(low, value))


class PositionEstimator:
    """Estimates the cover position from movement time."""

    def __init__(self, open_time_ms: int, close_time_ms: int) -> None:
        """Initialize the estimator."""
        self._open_time_ms = max(open_time_ms, 100)
        self._close_time_ms = max(close_time_ms, 100)
        self._position = 100
        self._start_position = 100
        self._direction: str | None = None
        self._target: int | None = None
        self._started_at: float | None = None
        # True while the motor stops itself at the target (native MY):
        # the estimate is frozen on the target without any stop frame.
        self._self_stopping = False

    @property
    def position(self) -> int:
        """Current estimated position (0-100)."""
        if not self.is_moving:
            return self._position
        elapsed_ms = (time.monotonic() - (self._started_at or 0.0)) * 1000
        if self._direction == "up":
            position = self._start_position + elapsed_ms / self._open_time_ms * 100
        else:
            position = self._start_position - elapsed_ms / self._close_time_ms * 100
        return int(_clamp(int(position)))

    @property
    def open_time_ms(self) -> int:
        """Full-travel time of an upward move."""
        return self._open_time_ms

    @property
    def close_time_ms(self) -> int:
        """Full-travel time of a downward move."""
        return self._close_time_ms

    def set_travel_times(self, open_time_ms: int, close_time_ms: int) -> None:
        """Change the travel times (a group derives them from members)."""
        self._open_time_ms = max(open_time_ms, 100)
        self._close_time_ms = max(close_time_ms, 100)

    @property
    def is_moving(self) -> bool:
        """Return whether a movement is being tracked."""
        return self._direction is not None

    @property
    def direction(self) -> str | None:
        """Return the current movement direction, if any."""
        return self._direction

    @property
    def target(self) -> int | None:
        """Return the position target, if any."""
        return self._target

    @property
    def started_at(self) -> float | None:
        """Monotonic start time of the current movement (generation token)."""
        return self._started_at

    @property
    def self_stopping(self) -> bool:
        """Whether the motor stops itself at the target (native MY)."""
        return self._self_stopping

    @property
    def start_position(self) -> int:
        """Frozen position at which the current movement started."""
        return self._start_position

    def reached_target(self) -> bool:
        """Return whether the movement has reached its target or end stop."""
        if not self.is_moving:
            return True
        position = self.position
        if self._direction == "up" and position >= (self._target or 100):
            return True
        return bool(
            self._direction == "down" and position <= (self._target or 0)
        )

    def restore(self, position: int) -> None:
        """Restore a previously persisted position."""
        self._position = _clamp(position)
        self._start_position = self._position
        self._direction = None
        self._target = None
        self._started_at = None
        self._self_stopping = False

    def start(
        self,
        direction: str,
        target: int | None = None,
        self_stopping: bool = False,
    ) -> None:
        """Start tracking a movement.

        ``self_stopping`` marks a movement the motor completes on its
        own (native MY): the estimate is frozen on the target when
        reached, without any radio stop frame.
        """
        self._position = self.position
        self._start_position = self._position
        self._direction = direction
        self._target = target
        self._started_at = time.monotonic()
        self._self_stopping = self_stopping

    def stop(self) -> None:
        """Stop tracking movement at the current estimated position."""
        self._position = self.position
        self._start_position = self._position
        self._direction = None
        self._target = None
        self._started_at = None
        self._self_stopping = False

    def stop_at(self, target: int) -> None:
        """Stop tracking and snap to an intermediate target.

        The last safety tick may have overshot the target; freezing on
        the overshoot would make the next goto start from the wrong
        position and reverse the motor (alternating positions).
        """
        self._position = _clamp(int(target))
        self._start_position = self._position
        self._direction = None
        self._target = None
        self._started_at = None
        self._self_stopping = False


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up RTS covers from a config entry."""
    devices = entry.data.get("devices", [])
    entities = [
        SomfyRTSCover(hass, entry, device)
        for device in devices
        if SomfyDeviceType(device.get(CONF_DEVICE_TYPE)) in COVER_DEVICE_TYPES
    ]
    async_add_entities(entities)


class SomfyRTSCover(TransmitterAvailabilityMixin, CoverEntity, RestoreEntity):
    """Representation of a RTS cover."""

    _attr_has_entity_name = True

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        device_config: dict[str, Any],
    ) -> None:
        """Initialize the cover."""
        self._hass = hass
        self._entry = entry
        self._device_config = device_config

        self._address = str(device_config[CONF_ADDRESS])
        self._address_int = int(self._address)
        self._device_type = SomfyDeviceType(device_config[CONF_DEVICE_TYPE])
        self._is_one_button = self._device_type in ONE_BUTTON_DEVICE_TYPES
        self._toggle_command = _ONE_BUTTON_COMMANDS.get(
            str(device_config.get(CONF_TOGGLE_COMMAND, SomfyCommand.MY.value)),
            SomfyCommand.MY,
        )
        self._last_one_button_direction: str | None = None
        self._transmitter_id = device_config[CONF_TRANSMITTER_ID]
        self._protocol = SomfyProtocol(
            device_config.get(CONF_PROTOCOL, SomfyProtocol.RTS_56BIT)
        )
        self._is_group = bool(device_config.get(CONF_GROUP, False))
        self._invert = bool(device_config.get(CONF_INVERT, False))
        self._invert_position = bool(
            device_config.get(CONF_INVERT_POSITION, False)
        )
        my_position = device_config.get(CONF_MY_POSITION)
        self._my_position = (
            _clamp(int(my_position))
            if my_position is not None and not self._is_one_button
            else None
        )
        self._linked_remote_addresses = [
            str(a) for a in device_config.get(CONF_LINKED_REMOTE_ADDRESSES, [])
        ]
        # RTS groups this cover is paired to (group addresses).
        self._group_addresses = [
            str(a) for a in device_config.get(CONF_GROUP_ADDRESSES, [])
        ]
        self._group_cycle_warning_logged = False

        self._attr_unique_id = f"{DOMAIN}_{self._address}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._address)},
            name=device_config.get(CONF_NAME, f"RTS {self._address}"),
            model=device_type_label(self._hass, self._device_type),
        )
        self._attr_device_class = DEVICE_TYPE_TO_DEVICE_CLASS.get(self._device_type)
        self._attr_icon = DEVICE_TYPE_MAPPING.get(self._device_type, {}).get("icon")

        self._position_estimator = PositionEstimator(
            open_time_ms=device_config.get(CONF_OPEN_TIME_MS, DEFAULT_OPEN_TIME_MS),
            close_time_ms=device_config.get(CONF_CLOSE_TIME_MS, DEFAULT_CLOSE_TIME_MS),
        )

        # Tilt uses step frames on 80-bit devices; 56-bit drives a
        # separate tilt motor with timed Up/Down commands. The wizard
        # only offers the option for slat devices, but existing entries
        # keep working regardless of the device type.
        self._tilt_supported = bool(device_config.get(CONF_TILT, False))
        self._tilt_timed = self._protocol != SomfyProtocol.RTS_80BIT
        self._tilt_time_ms = int(
            device_config.get(CONF_TILT_TIME_MS, DEFAULT_TILT_TIME_MS)
        )
        self._tilt_step_percent = int(
            device_config.get(CONF_TILT_STEP_PERCENT, DEFAULT_TILT_STEP_PERCENT)
        )
        self._step_size = int(device_config.get(CONF_STEP_SIZE, DEFAULT_STEP_SIZE))
        self._tilt = 0
        self._tilt_task: asyncio.Task[None] | None = None
        # Some motors ignore the MY button: they are stopped with a
        # brief press of the opposite direction instead.
        self._stop_method = str(
            device_config.get(CONF_STOP_METHOD, "my")
        )
        # Native motors go to their own memorized favorite on MY;
        # otherwise the favorite position is simulated by HA.
        self._simulate_my = bool(device_config.get(CONF_SIMULATE_MY, True))
        self._recal_task: asyncio.Task[None] | None = None
        # True while this member mirrors a group command: the motor
        # already stopped with the group, never send radio for it.
        self._shadow_tracking = False
        self._press: dict[str, Any] | None = None
        self._press_task: asyncio.Task[None] | None = None
        self._tilt_track: dict[str, Any] | None = None
        self._tilt_track_task: asyncio.Task[None] | None = None

        features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE | CoverEntityFeature.STOP
        if not self._is_one_button:
            features |= CoverEntityFeature.SET_POSITION
        if self._tilt_supported:
            features |= (
                CoverEntityFeature.OPEN_TILT
                | CoverEntityFeature.CLOSE_TILT
                | CoverEntityFeature.STOP_TILT
                | CoverEntityFeature.SET_TILT_POSITION
            )
        self._attr_supported_features = features

        self._last_command: SomfyCommand | None = None
        self._last_rx_rolling_code: int | None = None
        self._last_rx_device: str | None = None
        self._last_rx_step: int | None = None
        self._wind: bool | None = None
        self._sun: bool | None = None
        self._cancel_timer: Callable[[], None] | None = None
        self._safety_cancel_timer: Callable[[], None] | None = None
        # Precise timer for the radio stop frame on an intermediate
        # target (the safety tick is only a net).
        self._stop_timer: Callable[[], None] | None = None
        self._group_stop_retries = 0
        self._stop_in_flight = False  # a stop frame is already being sent
        # Set on removal: an in-flight timer callback must not send radio
        # or write state afterwards.
        self._removed = False
        self._goto_task: asyncio.Task[None] | None = None

    def _current_cover_position(self, visited: set[int]) -> int:
        """Return the position without revisiting cyclic group members."""
        average = self._group_member_average(visited)
        if average is not None:
            return 100 - average if self._invert_position else average
        if self._invert_position:
            return 100 - self._position_estimator.position
        return self._position_estimator.position

    @property
    def current_cover_position(self) -> int:
        """Return the current estimated position (HA convention: 100 open).

        A group reports the average of its members: moving one member
        on its own shifts the group position accordingly.
        With invert_position, the reported scale is flipped: the fully
        open cover reads 0 and the fully closed cover reads 100.
        """
        return self._current_cover_position(set())

    @property
    def current_cover_tilt_position(self) -> int | None:
        """Return the current estimated tilt position."""
        if not self._tilt_supported:
            return None
        return self._tilt

    def _is_closed(self, visited: set[int]) -> bool:
        """Return the closed state without revisiting cyclic members."""
        if id(self) in visited:
            self._log_group_cycle()
            return self._position_estimator.position == 0
        if self._is_group:
            next_visited = visited | {id(self)}
            members = self._group_members_for_traversal(next_visited)
            if members:
                # A group is closed only when every member is.
                return all(member._is_closed(next_visited) for member in members)
        return self._position_estimator.position == 0

    @property
    def is_closed(self) -> bool:
        """Return whether the cover is closed."""
        return self._is_closed(set())

    def _is_closing(self, visited: set[int]) -> bool | None:
        """Return the closing state without revisiting cyclic members."""
        if id(self) in visited:
            self._log_group_cycle()
            return None
        if self._is_group:
            next_visited = visited | {id(self)}
            members = self._group_members_for_traversal(next_visited)
            if members:
                closing = any(
                    member._is_closing(next_visited) for member in members
                )
                return closing if closing else None
        if not self._position_estimator.is_moving:
            return None
        return self._position_estimator.direction == "down"

    @property
    def is_closing(self) -> bool | None:
        """Return whether the cover is closing."""
        return self._is_closing(set())

    def _is_opening(self, visited: set[int]) -> bool | None:
        """Return the opening state without revisiting cyclic members."""
        if id(self) in visited:
            self._log_group_cycle()
            return None
        if self._is_group:
            next_visited = visited | {id(self)}
            members = self._group_members_for_traversal(next_visited)
            if members:
                opening = any(
                    member._is_opening(next_visited) for member in members
                )
                return opening if opening else None
        if not self._position_estimator.is_moving:
            return None
        return self._position_estimator.direction == "up"

    @property
    def is_opening(self) -> bool | None:
        """Return whether the cover is opening."""
        return self._is_opening(set())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return state attributes."""
        return {
            "address": self._address,
            "device_type": self._device_type.value,
            "protocol": self._protocol.value,
            "transmitter_id": self._transmitter_id,
            "is_group": self._is_group,
            "group_addresses": self._group_addresses,
            "members": self._group_member_ids(),
            "invert": self._invert,
            "invert_position": self._invert_position,
            "my_position": self._my_position,
            "one_button": self._is_one_button,
            "toggle_command": self._toggle_command.value,
            "last_one_button_direction": self._last_one_button_direction,
            "last_command": self._last_command.value if self._last_command else None,
            "linked_remote_addresses": self._linked_remote_addresses,
            "last_rx_rolling_code": self._last_rx_rolling_code,
            "last_rx_device": self._last_rx_device,
            "last_rx_step": self._last_rx_step,
            "wind_alarm": self._wind,
            "sun_alarm": self._sun,
        }

    async def async_added_to_hass(self) -> None:
        """Register the entity and restore its last known position."""
        await super().async_added_to_hass()

        registry = self._entry.runtime_data.entities
        registry[self.entity_id] = self

        last_state = await self.async_get_last_state()
        if last_state is not None:
            position = last_state.attributes.get("current_position")
            if isinstance(position, (int, float)):
                stored = int(position)
                if self._invert_position:
                    stored = 100 - stored  # stored value is on the flipped scale
                self._position_estimator.restore(stored)
            tilt = last_state.attributes.get("current_tilt_position")
            if self._tilt_supported and isinstance(tilt, (int, float)):
                self._tilt = _clamp(int(tilt))
            direction = last_state.attributes.get("last_one_button_direction")
            if self._is_one_button and direction in ("up", "down"):
                self._last_one_button_direction = direction

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Re-key the runtime registry after an in-place entity ID change."""
        super().async_entity_id_changed(old_entity_id)
        registry = self._entry.runtime_data.entities
        if registry.get(old_entity_id) is self:
            registry.pop(old_entity_id)
        registry[self.entity_id] = self

    async def async_will_remove_from_hass(self) -> None:
        """Unregister the entity."""
        self._removed = True  # in-flight callbacks stop at their next await
        registry = self._entry.runtime_data.entities
        registry.pop(self.entity_id, None)
        self._cancel_tilt_task()
        self._cancel_tilt_tracking()
        self._cancel_press()
        if self._recal_task is not None and not self._recal_task.done():
            self._recal_task.cancel()
        self._recal_task = None
        if self._goto_task is not None and not self._goto_task.done():
            self._goto_task.cancel()
        self._goto_task = None
        self._stop_tracking()
        await super().async_will_remove_from_hass()

    async def _async_send_command(
        self, command: SomfyCommand, frame_repeats: int = DEFAULT_FRAME_REPEATS
    ) -> None:
        """Send a logical command through the RF transmitter."""
        # Any new radio command supersedes a pending precise stop frame,
        # and a direct command ends any group-mirror shadow tracking.
        self._cancel_stop_timer()
        self._shadow_tracking = False
        if self._invert:
            command = _INVERT_COMMANDS.get(command, command)
        await self._async_transmit(command, frame_repeats)
        self._last_command = command

    async def async_send_raw_command(
        self,
        command: SomfyCommand,
        frame_repeats: int = DEFAULT_FRAME_REPEATS,
        step_size: int | None = None,
    ) -> None:
        """Send a raw radio command (bypasses the invert mapping)."""
        await self._async_transmit(command, frame_repeats, step_size)

    async def _async_transmit(
        self,
        command: SomfyCommand,
        frame_repeats: int,
        step_size: int | None = None,
    ) -> None:
        """Transmit a radio command and register it for loopback filtering."""
        step_size_value = step_size if step_size is not None else self._step_size
        validate_address(self._address_int)
        validate_command(command, self._protocol)
        validate_frame_repeats(frame_repeats)
        validate_step_size(step_size_value)
        # No rolling code passed: rf draws it inside the per-transmitter
        # lock, so the air order always matches the rolling-code order.
        rolling_code = await rf.async_send_command(
            self._hass,
            self._transmitter_id,
            self._address_int,
            command,
            protocol=self._protocol,
            frame_repeats=frame_repeats,
            step_size=step_size_value,
        )
        # rf.async_send_command stamps recent_tx at air start so the RX
        # handler ignores the loopback (the gateway hears our bursts).
        _LOGGER.debug(
            "Sent %s to %s (protocol %s, rolling code %d)",
            command.value,
            self._address,
            self._protocol.value,
            rolling_code,
        )

    # =====================================================================
    # Position (time-based estimate)
    # =====================================================================
    async def _async_group_tick(self, members: list[SomfyRTSCover]) -> None:
        """Drive a group movement from its members.

        End stops: the motors run their full course, the movement
        completes when the slowest member reaches the end. An
        intermediate target from set_position: the stop frame goes out
        once every member estimate reached its target, then the member
        estimates freeze with the group. A self-stopping movement
        (native MY): every motor stops itself at its own favorite, the
        estimates freeze on their targets and no stop frame is sent.
        """
        if self._removed:
            return
        started = self._position_estimator.started_at
        if not all(
            member._position_estimator.reached_target()
            for member in members
        ):
            return  # the display tick refreshes the state
        target = self._position_estimator.target
        if self._position_estimator.self_stopping:
            # Native group MY: each member motor stops itself at its own
            # memorized favorite. Freeze the estimates on their targets;
            # no radio stop frame: STOP is the MY button on the air, and
            # a MY heard while stopped re-launches the motors toward
            # their favorites.
            if self._removed or self._position_estimator.started_at != started:
                return
            if target is not None:
                self._position_estimator.stop_at(target)
            else:
                self._position_estimator.stop()
            self._stop_members_tracking()
        elif target not in (None, 0, 100):
            # Intermediate target: the motors must be stopped on the air.
            try:
                await self._async_stop_at_target()
            except HomeAssistantError as err:
                if self._removed or self._position_estimator.started_at != started:
                    return  # superseded while sending: leave the new budget alone
                self._group_stop_retries += 1
                if self._group_stop_retries >= GROUP_STOP_MAX_RETRIES:
                    _LOGGER.warning(
                        "Failed to stop %s after %d attempts: %s",
                        self.entity_id,
                        self._group_stop_retries,
                        err,
                    )
                    if self._removed or self._position_estimator.started_at != started:
                        return  # superseded while the stop was sending
                    # Give up at the target, not the overshoot.
                    self._position_estimator.stop_at(target)
                    self._stop_members_tracking()
                    self._stop_tracking()
                    self.async_write_ha_state()
                    self._notify_parent_groups()
                    return
                _LOGGER.warning(
                    "Failed to stop %s (attempt %d/%d): %s",
                    self.entity_id,
                    self._group_stop_retries,
                    GROUP_STOP_MAX_RETRIES,
                    err,
                )
                self.async_write_ha_state()
                return  # retry the stop frame on the next tick
            if self._removed or self._position_estimator.started_at != started:
                return  # a newer movement superseded this tick
            self._stop_members_tracking()
            # Snap to the target: the last tick may have overshot it.
            self._position_estimator.stop_at(target)
        else:
            if self._removed or self._position_estimator.started_at != started:
                return
            self._position_estimator.stop()
        self._stop_tracking()
        self.async_write_ha_state()
        self._notify_parent_groups()

    def _start_tracking(self) -> None:
        """Start the display and safety timers while moving."""
        self._group_stop_retries = 0  # new movement: fresh retry budget
        self._cancel_stop_timer()  # a new movement supersedes a pending stop
        if self._cancel_timer is not None:
            return
        self._cancel_timer = async_track_time_interval(
            self._hass, self._async_display_tick, DISPLAY_UPDATE_INTERVAL
        )
        self._safety_cancel_timer = async_track_time_interval(
            self._hass, self._async_movement_tick, SAFETY_TICK_INTERVAL
        )

    @callback
    def _async_display_tick(self, now: datetime) -> None:
        """Refresh the displayed position while moving (UI only)."""
        if self._removed or not self._position_estimator.is_moving:
            return  # removed, or the safety tick owns the stop
        self.async_write_ha_state()
        self._notify_parent_groups()

    def _stop_tracking(self) -> None:
        """Stop the display and safety timers."""
        self._cancel_stop_timer()
        if self._cancel_timer is not None:
            self._cancel_timer()
            self._cancel_timer = None
        if self._safety_cancel_timer is not None:
            self._safety_cancel_timer()
            self._safety_cancel_timer = None

    def _cancel_stop_timer(self) -> None:
        """Cancel the pending precise radio stop, if any."""
        if self._stop_timer is not None:
            self._stop_timer()
            self._stop_timer = None

    def _schedule_stop_timer(
        self, frame_repeats: int, queue_delay_s: float = 0.0
    ) -> None:
        """Schedule the radio stop at the exact estimated target time.

        The safety tick is only a net: a target close to
        an end stop (e.g. 99 %) is reached in a fraction of a second,
        and waiting for the next tick overshoots it by up to
        SAFETY_TICK_INTERVAL of travel. The stop frame must go out when the estimate
        reaches the target, and never while the direction burst is
        still on air."""
        self._cancel_stop_timer()
        estimator = self._position_estimator
        if estimator.self_stopping:
            # Native MY: the motor stops itself at its memorized
            # favorite; no stop frame is ever scheduled for it.
            return
        if not estimator.is_moving or estimator.target in (None, 0, 100):
            return
        travel_ms = (
            estimator.open_time_ms
            if estimator.direction == "up"
            else estimator.close_time_ms
        )
        remaining_s = (
            abs(estimator.target - estimator.start_position)
            / 100.0
            * travel_ms
            / 1000.0
        )
        direction_command = (
            SomfyCommand.UP if estimator.direction == "up" else SomfyCommand.DOWN
        )
        # The per-transmitter lock holds the air TX_GAP_S past the burst:
        # align the snap with the moment the stop frame actually airs.
        min_air_s = (
            rf.press_air_time_s(
                self._hass,
                self._transmitter_id,
                direction_command,
                self._protocol,
                frame_repeats,
            )
            + rf.TX_GAP_S
        )
        started_at = estimator.started_at
        self._stop_timer = async_call_later(
            self._hass,
            # queue_delay_s: bursts queued ahead of this stop on the shared
            # transmitter lock (group member commands) delay the moment the
            # stop frame can actually air.
            max(remaining_s, min_air_s + queue_delay_s),
            partial(self._async_stop_timer_fired, started_at=started_at),
        )

    async def _async_stop_timer_fired(
        self, now: datetime, started_at: float | None = None
    ) -> None:
        """Send the stop frame when the estimate reaches the target.

        ``started_at`` is the movement generation token captured at
        schedule time; a newer movement supersedes this stop.
        """
        self._stop_timer = None
        if self._removed:
            return  # removed while this timer was in flight
        estimator = self._position_estimator
        if not estimator.is_moving or estimator.target in (None, 0, 100):
            return
        target = estimator.target
        if started_at is None:
            started_at = estimator.started_at
        if estimator.started_at != started_at:
            return  # a newer movement superseded this stop before it aired
        if self._is_group:
            # A group stop frame halts EVERY member motor: only send it
            # once every member estimate reached its own target, like
            # _async_group_tick does. Otherwise a slow member gets cut
            # mid-course; the safety tick retries.
            members = self._group_members()
            if members and not all(
                m._position_estimator.reached_target() for m in members
            ):
                return
        try:
            await self._async_stop_at_target()
        except HomeAssistantError as err:
            # Keep the movement tracked: the safety tick retries the stop.
            _LOGGER.warning("Failed to stop %s: %s", self.entity_id, err)
            return
        if self._removed or estimator.started_at != started_at:
            return  # removed, or a newer movement superseded this stop
        # The stop frame landed: snap to the target.
        estimator.stop_at(target)
        if self._is_group:
            # The radio stop halts every member motor: freeze
            # the member estimates with the group.
            self._stop_members_tracking()
        self._stop_tracking()
        self.async_write_ha_state()
        self._notify_parent_groups()

    async def _async_stop_at_target(self) -> None:
        """Stop the motor at an intermediate position.

        The stop timer and the safety tick can both reach this point
        for the same movement: the flag makes the second one a no-op
        instead of sending a duplicate STOP frame.
        """
        if self._stop_in_flight:
            return
        self._stop_in_flight = True
        try:
            if (
                self._stop_method == STOP_METHOD_PULSE
                and self._position_estimator.direction == "down"
            ):
                # Motors without MY support: a brief press of the opposite
                # direction stops the movement (standard RTS behavior).
                await self._async_send_command(SomfyCommand.UP)
            elif self._stop_method == STOP_METHOD_PULSE:
                await self._async_send_command(SomfyCommand.DOWN)
            else:
                await self._async_send_command(SomfyCommand.STOP)
        finally:
            self._stop_in_flight = False

    async def _async_movement_tick(self, now: datetime) -> None:
        """Safety tick: stop the movement when the target is reached.

        The precise stop timer fires at the exact target time; this
        tick is only a net for a late/failed timer. The display tick
        owns the periodic state refresh."""
        if self._removed:
            return  # removed while this tick was in flight
        estimator = self._position_estimator
        if not estimator.is_moving:
            self._stop_tracking()
            return
        started = estimator.started_at
        if self._is_group:
            members = self._group_members()
            if members:
                await self._async_group_tick(members)
                return
        if self._shadow_tracking and self._position_estimator.reached_target():
            # Mirrored from a group command: the motor stopped with the
            # group, no radio from this member.
            if estimator.self_stopping and estimator.target is not None:
                # Native MY member: the motor stopped at its own
                # memorized favorite, snap the estimate on it.
                estimator.stop_at(estimator.target)
            else:
                estimator.stop()
            self._shadow_tracking = False
            self._stop_tracking()
            self.async_write_ha_state()
            self._notify_parent_groups()
        elif self._position_estimator.reached_target():
            target = self._position_estimator.target
            if estimator.self_stopping:
                # Native MY: the motor stops itself at its memorized
                # favorite. Freeze the estimate on the target; never
                # send a stop frame here: STOP is the MY button on the
                # air, and a MY heard while the motor is stopped
                # re-launches it toward the favorite.
                if self._removed or estimator.started_at != started:
                    return
                if target is not None:
                    estimator.stop_at(target)
                else:
                    estimator.stop()
            elif target not in (None, 0, 100):
                # Intermediate target: the motor must be stopped explicitly.
                try:
                    await self._async_stop_at_target()
                except HomeAssistantError as err:
                    if self._removed or estimator.started_at != started:
                        return  # superseded while sending: leave the new budget alone
                    self._group_stop_retries += 1
                    if self._group_stop_retries < GROUP_STOP_MAX_RETRIES:
                        _LOGGER.warning(
                            "Failed to stop %s (attempt %d/%d): %s",
                            self.entity_id,
                            self._group_stop_retries,
                            GROUP_STOP_MAX_RETRIES,
                            err,
                        )
                        return  # retry the stop frame on the next tick
                    _LOGGER.warning(
                        "Failed to stop %s after %d attempts: %s",
                        self.entity_id,
                        self._group_stop_retries,
                        err,
                    )
                if self._removed or estimator.started_at != started:
                    return  # removed, or superseded while the stop was sending
                # Snap to the target either way: the last tick may have
                # overshot it, and freezing past the target would make
                # the next goto start from the wrong position.
                self._position_estimator.stop_at(target)
                if self._is_group:
                    # The radio stop halts every member motor: freeze
                    # the member estimates with the group.
                    self._stop_members_tracking()
            else:
                if self._removed or estimator.started_at != started:
                    return
                # End-stop targets need no stop frame: the motors run their
                # full course, so mirrored members keep their own pace (their
                # shadow tick stops them at their end stop). Freezing them
                # here would cut their estimates mid-course.
                self._position_estimator.stop()
            self._stop_tracking()
            self.async_write_ha_state()
            self._notify_parent_groups()

    def _reject_one_button_unsupported(self) -> None:
        """Reject operations that cannot be inferred from one button."""
        if self._is_one_button:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="not_supported",
                translation_placeholders={"entity_id": self.entity_id},
            )

    def _one_button_cycle_target(self) -> tuple[str, int] | None:
        """Return the next (direction, target), or None to stop moving."""
        estimator = self._position_estimator
        if estimator.is_moving:
            return None
        # A group anchor must not erase a movement already in progress.
        self._anchor_group_estimate()
        position = estimator.position
        if position >= 100:
            return "down", 0
        if position <= 0:
            return "up", 100
        # Match the reference one-button behavior at an intermediate
        # position: reverse the last direction, defaulting to up/open.
        if self._last_one_button_direction == "up":
            return "down", 0
        # Down or no history: the reference opens.
        return "up", 100

    def _apply_one_button_cycle(self) -> None:
        """Apply one logical one-button press to the position estimate."""
        if self._is_group:
            # Each motor has its own cycle state; a group direction cannot
            # be inferred safely. Legacy group entries fail closed on RX.
            _LOGGER.warning(
                "Ignoring one-button group frame for %s: unsupported group state",
                self.entity_id,
            )
            return
        target = self._one_button_cycle_target()
        if target is None:
            self._freeze_movement()
        else:
            direction, position = target
            self._last_one_button_direction = direction
            self._position_estimator.start(direction, position)
            self._start_tracking()
        self.async_write_ha_state()
        self._notify_parent_groups()

    async def _async_one_button_toggle(self) -> None:
        """Emit the configured physical button and apply one cycle."""
        if self._is_group:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="not_supported",
                translation_placeholders={"entity_id": self.entity_id},
            )
        await self._async_send_command(self._toggle_command)
        if self._removed:
            return  # unloaded while the burst was queued
        self._apply_one_button_cycle()

    async def async_open_cover(self, **kwargs: Any) -> None:
        """Open the cover, or cycle a one-button cover."""
        if self._is_one_button:
            await self._async_one_button_toggle()
            return
        await self._async_send_command(SomfyCommand.UP)
        if self._removed:
            return  # unloaded while the burst was queued
        self._anchor_group_estimate()
        self._position_estimator.start("up", 100)
        self._start_tracking()
        if self._is_group:
            self._track_members_movement("up", 100)
        self.async_write_ha_state()
        self._notify_parent_groups()

    async def async_close_cover(self, **kwargs: Any) -> None:
        """Close the cover, or cycle a one-button cover."""
        if self._is_one_button:
            await self._async_one_button_toggle()
            return
        await self._async_send_command(SomfyCommand.DOWN)
        if self._removed:
            return  # unloaded while the burst was queued
        self._anchor_group_estimate()
        self._position_estimator.start("down", 0)
        self._start_tracking()
        if self._is_group:
            self._track_members_movement("down", 0)
        self.async_write_ha_state()
        self._notify_parent_groups()

    async def async_stop_cover(self, **kwargs: Any) -> None:
        """Stop the cover without starting an idle one-button motor."""
        if self._is_one_button:
            if self._position_estimator.is_moving:
                await self._async_one_button_toggle()
            else:
                self._freeze_movement()
                self.async_write_ha_state()
                self._notify_parent_groups()
            return
        if self._position_estimator.is_moving:
            await self._async_stop_at_target()
        else:
            await self._async_send_command(SomfyCommand.STOP)
        if self._removed:
            return  # unloaded while the burst was queued
        self._position_estimator.stop()
        self._stop_tracking()
        if self._is_group:
            self._stop_members_tracking()
        self.async_write_ha_state()
        self._notify_parent_groups()

    async def async_set_cover_position(
        self,
        frame_repeats: int | None = None,
        queue_delay_s: float = 0.0,
        **kwargs: Any,
    ) -> None:
        """Move the cover to a specific position."""
        self._reject_one_button_unsupported()
        target = int(kwargs["position"])
        if self._invert_position:
            target = 100 - target  # the user thinks in "% closed"
        if self._is_group:
            if target in (0, 100):
                # End stop: one group-address burst reaches every
                # motor and each one cuts at its own end stop, no
                # per-member stop frame needed (same as open/close).
                # Always transmitted, even if the group estimate is
                # already at the target: a resync, at the cost of one
                # burst.
                if target == 100:
                    await self.async_open_cover()
                else:
                    await self.async_close_cover()
                return
            members = self._group_members()
            if members:
                # A single group-address burst cannot land every
                # motor on the same intermediate position: all the
                # motors would hear the same stop frame and stop
                # wherever each one happens to be. Command every
                # member individually (Home Assistant CoverGroup /
                # ESPSomfyRTS semantics for group positions).
                # (member, display, direction slot, stop slot)
                pending: list[tuple[SomfyRTSCover, int, float, float]] = []
                for member in members:
                    display = (
                        100 - target
                        if member._invert_position
                        else target
                    )
                    if (
                        not member._is_group
                        and not member._position_estimator.is_moving
                        and display == member.current_cover_position
                    ):
                        continue  # already there: no frame, no inter-burst wait
                    slot = (
                        rf.press_air_time_s(
                            member._hass,
                            member._transmitter_id,
                            SomfyCommand.UP,
                            member._protocol,
                            GROUP_MEMBER_FRAME_REPEATS,
                        )
                        + GROUP_MEMBER_FRAME_GAP_S
                    )
                    # One stop burst per member follows on the same
                    # transmitter once it reaches its target.
                    stop_slot = (
                        rf.press_air_time_s(
                            member._hass,
                            member._transmitter_id,
                            SomfyCommand.STOP,
                            member._protocol,
                            DEFAULT_FRAME_REPEATS,
                        )
                        + rf.TX_GAP_S
                    )
                    pending.append((member, display, slot, stop_slot))
                # A member's stop frame queues on its transmitter lock
                # behind the direction bursts of the members commanded
                # after it AND behind the stop frames of the members
                # commanded before it: hand each member its queue depth
                # so its stop timer fires when the air is actually free.
                # Only same-transmitter members share the lock. An outer
                # group threads its own queue_delay_s in as the base.
                for index, (member, display, slot, _stop_slot) in enumerate(
                    pending
                ):
                    # The outer group's queue delay only shares the air
                    # lock with members on the same transmitter.
                    queue_delay = (
                        queue_delay_s
                        if member._transmitter_id == self._transmitter_id
                        else 0.0
                    )
                    for j in range(index + 1, len(pending)):
                        if (
                            pending[j][0]._transmitter_id
                            == member._transmitter_id
                        ):
                            queue_delay += pending[j][2]
                    for j in range(index):
                        if (
                            pending[j][0]._transmitter_id
                            == member._transmitter_id
                        ):
                            queue_delay += pending[j][3]
                    try:
                        await member.async_set_cover_position(
                            position=display,
                            frame_repeats=GROUP_MEMBER_FRAME_REPEATS,
                            queue_delay_s=queue_delay,
                        )
                    except HomeAssistantError as err:
                        # One member failing (e.g. its gateway is down) must
                        # not abort the whole group: the remaining members
                        # still get their direction frame.
                        _LOGGER.warning(
                            "Failed to command group member %s: %s",
                            member.entity_id,
                            err,
                        )
                        continue
                    if index < len(pending) - 1:
                        # Hold out for the burst to clear the air
                        # before queuing the next member.
                        await asyncio.sleep(slot)
                if self._removed:
                    return  # unloaded while the member bursts were queued
                self.async_write_ha_state()
                self._notify_parent_groups()
                return
        current = self._position_estimator.position
        if target == current:
            if self._position_estimator.is_moving:
                # Asked for the position the cover is passing through:
                # stop here instead of running on to the old target.
                await self._async_stop_at_target()
                if self._removed:
                    return
                self._position_estimator.stop_at(target)
                self._stop_tracking()
                if self._is_group:
                    self._stop_members_tracking()
                self.async_write_ha_state()
                self._notify_parent_groups()
            return
        direction = "up" if target > current else "down"
        repeats = frame_repeats or DEFAULT_FRAME_REPEATS
        await self._async_send_command(
            SomfyCommand.UP if direction == "up" else SomfyCommand.DOWN,
            frame_repeats=repeats,
        )
        if self._removed:
            return  # unloaded while the burst was queued
        self._position_estimator.start(direction, target)
        self._start_tracking()
        self._schedule_stop_timer(repeats, queue_delay_s)
        self.async_write_ha_state()
        self._notify_parent_groups()

    # =====================================================================
    # Tilt (80-bit step wheel)
    # =====================================================================
    @property
    def linked_remote_addresses_int(self) -> list[int]:
        """Return linked remote addresses as integers."""
        return [int(a) for a in self._linked_remote_addresses]

    def async_update_linked_remotes(self, addresses: list[str]) -> None:
        """Update the linked remote addresses."""
        self._linked_remote_addresses = [str(a) for a in addresses]
        self._device_config[CONF_LINKED_REMOTE_ADDRESSES] = self._linked_remote_addresses
        self.async_write_ha_state()

    def async_update_group_addresses(self, addresses: list[str]) -> None:
        """Update the RTS group addresses this cover belongs to."""
        self._group_addresses = [str(a) for a in addresses]
        self._device_config[CONF_GROUP_ADDRESSES] = self._group_addresses
        self.async_write_ha_state()

    def _group_member_ids(self) -> list[str]:
        """Return the entity ids paired to this group address."""
        if not self._is_group:
            return []
        members: list[str] = []
        for entry in self._hass.config_entries.async_entries(DOMAIN):
            runtime = getattr(entry, "runtime_data", None)
            if runtime is None:
                continue
            for entity_id, entity in runtime.entities.items():
                if entity is self:
                    continue
                if self._address in getattr(entity, "_group_addresses", []):
                    members.append(str(entity_id))
        return sorted(members)

    # =====================================================================
    # Group propagation: the member motors hear the group frames, their
    # estimates must follow (mirror mode, no radio from the members).
    # =====================================================================
    def _group_members(self) -> list[SomfyRTSCover]:
        """Live member entities paired to this group's address."""
        if not self._is_group:
            return []
        members: list[SomfyRTSCover] = []
        for entry in self._hass.config_entries.async_entries(DOMAIN):
            runtime = getattr(entry, "runtime_data", None)
            if runtime is None:
                continue
            for entity in runtime.entities.values():
                if entity is self or not isinstance(entity, SomfyRTSCover):
                    continue
                if self._address in entity._group_addresses:
                    members.append(entity)
        return members

    def _log_group_cycle(self) -> None:
        """Log a cyclic group configuration once per entity."""
        if not self._group_cycle_warning_logged:
            self._group_cycle_warning_logged = True
            _LOGGER.warning(
                "Group cycle detected at %s; cyclic members are ignored",
                self.entity_id,
            )

    def _group_members_for_traversal(
        self, visited: set[int]
    ) -> list[SomfyRTSCover]:
        """Return members outside the current group traversal path."""
        members: list[SomfyRTSCover] = []
        for member in self._group_members():
            if id(member) in visited:
                self._log_group_cycle()
                continue
            members.append(member)
        return members

    def _would_create_group_cycle(self, member: SomfyRTSCover) -> bool:
        """Return whether adding member to this group would close a cycle."""
        pending = [self]
        visited: set[int] = set()
        while pending:
            current = pending.pop()
            if current is member:
                return True
            marker = id(current)
            if marker in visited:
                continue
            visited.add(marker)
            pending.extend(current._parent_groups())
        return False

    def _group_member_average(self, visited: set[int] | None = None) -> int | None:
        """Average position of live members outside the traversal path."""
        visited = visited if visited is not None else set()
        if id(self) in visited:
            self._log_group_cycle()
            return None
        if not self._is_group:
            return None
        next_visited = visited | {id(self)}
        members = self._group_members_for_traversal(next_visited)
        if not members:
            return None
        return round(
            sum(
                member._current_cover_position(next_visited) for member in members
            )
            / len(members)
        )

    def _anchor_group_estimate(self) -> None:
        """Anchor the group's own estimate on the members' average.

        Member-level moves update the group's displayed position (the
        average) but never its internal estimator, so a group command
        starting from that stale value would reach its target
        immediately and freeze the member estimates mid-course.

        A group has no travel times of its own: they are derived
        from the slowest live member, so the group paces its
        estimate (and its radio stop on intermediate targets) like
        the member that needs the longest run.
        """
        if not self._is_group:
            return
        members = self._group_members()
        if not members:
            return
        estimator = self._position_estimator
        estimator.set_travel_times(
            max(m._position_estimator.open_time_ms for m in members),
            max(m._position_estimator.close_time_ms for m in members),
        )
        average = self._group_member_average()
        if average is None:
            return
        logical = 100 - average if self._invert_position else average
        estimator.restore(logical)

    def _parent_groups(self) -> list[SomfyRTSCover]:
        """Live group entities this cover is a member of."""
        if not self._group_addresses:
            return []
        groups: list[SomfyRTSCover] = []
        for entry in self._hass.config_entries.async_entries(DOMAIN):
            runtime = getattr(entry, "runtime_data", None)
            if runtime is None:
                continue
            for entity in runtime.entities.values():
                if entity is self or not isinstance(entity, SomfyRTSCover):
                    continue
                if entity._is_group and entity._address in self._group_addresses:
                    groups.append(entity)
        return groups

    def _notify_parent_groups(self) -> None:
        """Refresh the parent group states after this member moved."""
        for group in self._parent_groups():
            group.async_write_ha_state()

    def _track_members_movement(self, direction: str, target: int) -> None:
        """Move the member estimates with the group (logical target)."""
        for member in self._group_members():
            member.async_track_group_movement(direction, target)

    def _stop_members_tracking(self) -> None:
        """Freeze the member estimates when the group stops."""
        for member in self._group_members():
            member.async_stop_group_tracking()

    def _restore_members_position(self, position: int) -> None:
        """Anchor the member estimates (logical scale)."""
        for member in self._group_members():
            member.async_track_group_restore(position)

    def _track_members_native_my(self) -> None:
        """Members head to their own MY position on a native group MY."""
        for member in self._group_members():
            member.async_track_group_native_my()

    def _track_members_tilt_step(self, up: bool, step: int = 0) -> None:
        """Apply one tilt step to the member estimates.

        ``step`` is the received wheel value on RX. Local TX group
        mirroring leaves it at zero and therefore uses each member's
        configured estimate unchanged.
        """
        for member in self._group_members():
            member._apply_rx_step(up, step)

    def _track_members_tilt_snap(self, target: int) -> None:
        """Snap the member tilt estimates after a group tilt movement."""
        for member in self._group_members():
            member.async_track_group_tilt_snap(target)

    def async_track_group_movement(self, direction: str, target: int) -> None:
        """Mirror a group movement on this member (no radio, logical target)."""
        self._position_estimator.start(direction, _clamp(int(target)))
        self._shadow_tracking = True
        self._start_tracking()
        self.async_write_ha_state()

    def async_stop_group_tracking(self) -> None:
        """Freeze the mirrored group movement on this member."""
        self._shadow_tracking = False
        estimator = self._position_estimator
        if (
            estimator.self_stopping
            and estimator.target is not None
            and estimator.reached_target()
        ):
            # Native MY member frozen by its group: the motor stopped at
            # its own memorized favorite, snap the estimate on it.
            estimator.stop_at(estimator.target)
        else:
            estimator.stop()
        self._stop_tracking()
        self.async_write_ha_state()

    def async_track_group_restore(self, position: int) -> None:
        """Anchor the member estimate after a group cycle (logical scale)."""
        self._shadow_tracking = False
        self._position_estimator.restore(_clamp(int(position)))
        self._stop_tracking()
        self.async_write_ha_state()

    def async_track_group_native_my(self) -> None:
        """Mirror a native group MY press toward this member's own MY.

        The member motor stops itself at its own memorized favorite:
        the movement is self-stopping, no stop frame is ever sent.
        """
        if self._my_position is None:
            return
        if self._my_position == self.current_cover_position:
            return
        logical = (
            100 - self._my_position if self._invert_position else self._my_position
        )
        current = self._position_estimator.position
        self._position_estimator.start(
            "up" if logical > current else "down", logical, self_stopping=True
        )
        self._shadow_tracking = True
        self._start_tracking()
        self.async_write_ha_state()

    def async_track_group_tilt_snap(self, target: int) -> None:
        """Snap the member tilt estimate after a group tilt movement."""
        self._cancel_tilt_task()
        self._cancel_tilt_tracking()
        self._tilt = _clamp(int(target))
        self.async_write_ha_state()

    def _cancel_tilt_task(self) -> None:
        """Cancel a running tilt movement."""
        if self._tilt_task is not None and not self._tilt_task.done():
            self._tilt_task.cancel()
        self._tilt_task = None

    async def _async_tilt_to_target(self, target: int) -> None:
        """Move the tilt to the target (protocol-dependent mechanism)."""
        if self._tilt_timed:
            await self._async_tilt_to_target_timed(target)
            return
        await self._async_tilt_to_target_step(target)

    async def _async_tilt_to_target_timed(self, target: int) -> None:
        """Drive a 56-bit tilt motor with timed Up/Down commands.

        The tilt motor runs while the button is held; the travel time
        (tilt_time_ms, full sweep) sets how long to wait before
        stopping with MY.
        """
        delta = target - self._tilt
        if delta == 0:
            return
        await self._async_send_command(
            SomfyCommand.UP if delta > 0 else SomfyCommand.DOWN,
            frame_repeats=TILT_PRESS_REPEATS,
        )
        start = self._tilt
        duration = abs(delta) / 100.0 * self._tilt_time_ms / 1000.0
        elapsed = 0.0
        while elapsed < duration:
            tick = min(_TILT_TIMED_TICK_S, duration - elapsed)
            await asyncio.sleep(tick)
            elapsed += tick
            self._tilt = _clamp(round(start + delta * (elapsed / duration)))
            self.async_write_ha_state()
        self._tilt = _clamp(target)
        self.async_write_ha_state()
        # The tilt motor has no position target of its own: stop it.
        try:
            await self._async_send_command(SomfyCommand.STOP)
        except HomeAssistantError as err:
            _LOGGER.warning("Failed to stop tilt on %s: %s", self.entity_id, err)

    async def _async_tilt_to_target_step(self, target: int) -> None:
        """Send step commands until the tilt target is reached."""
        delta = target - self._tilt
        if delta == 0:
            return
        command = SomfyCommand.STEP_UP if delta > 0 else SomfyCommand.STEP_DOWN
        step = self._tilt_step_percent
        count = max(1, round(abs(delta) / step))
        # Cancellation (stop) keeps the last partial estimate: the snap
        # below only runs once every step frame has been sent.
        for _ in range(count):
            await self._async_send_command(command)
            self._tilt = _clamp(self._tilt + (step if delta > 0 else -step))
            if self._is_group:
                self._track_members_tilt_step(delta > 0)
            self.async_write_ha_state()
            await asyncio.sleep(TILT_STEP_INTERVAL_S)
        # Snap to the exact target on completion
        self._tilt = _clamp(target)
        if self._is_group:
            self._track_members_tilt_snap(target)
        self.async_write_ha_state()

    def _async_start_tilt(self, target: int) -> None:
        """Start (or restart) a tilt movement toward the target."""
        self._cancel_tilt_task()
        self._cancel_tilt_tracking()
        self._tilt_task = self._hass.async_create_task(
            self._async_tilt_to_target(target)
        )
        if self._is_group and self._tilt_timed:
            # Timed tilt motors follow the group frames: mirror the
            # interpolation on the members (their own tilt time).
            for member in self._group_members():
                member._start_tilt_tracking(_clamp(target))

    async def async_open_cover_tilt(self, **kwargs: Any) -> None:
        """Tilt the cover fully open."""
        self._async_start_tilt(100)

    async def async_close_cover_tilt(self, **kwargs: Any) -> None:
        """Tilt the cover fully closed."""
        self._async_start_tilt(0)

    async def async_stop_cover_tilt(self, **kwargs: Any) -> None:
        """Stop an ongoing tilt movement."""
        timed_active = self._tilt_timed and (
            (self._tilt_task is not None and not self._tilt_task.done())
            or self._tilt_track_task is not None
        )
        self._cancel_tilt_task()
        self._cancel_tilt_tracking()
        self._cancel_press()
        if self._is_group:
            for member in self._group_members():
                member._cancel_tilt_task()
                member._cancel_tilt_tracking()
                member._cancel_press()
        if timed_active:
            # A timed tilt motor keeps running until it hears MY.
            try:
                await self._async_send_command(SomfyCommand.STOP)
            except HomeAssistantError as err:
                _LOGGER.warning("Failed to stop tilt on %s: %s", self.entity_id, err)
        if self._removed:
            return  # unloaded while the burst was queued
        self.async_write_ha_state()

    async def async_set_cover_tilt_position(self, **kwargs: Any) -> None:
        """Tilt the cover to a specific position."""
        self._async_start_tilt(_clamp(int(kwargs["tilt_position"])))

    async def async_goto_my_position(self) -> None:
        """Move the cover to its configured My (favorite) position."""
        self._reject_one_button_unsupported()
        if self._my_position is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="my_position_not_set",
                translation_placeholders={"entity_id": self.entity_id},
            )
        if not self._simulate_my:
            # Native mode: the motor goes to its own memorized
            # favorite position when it hears MY.
            await self._async_send_command(SomfyCommand.MY)
            if self._removed:
                return  # unloaded while the burst was queued
            self._native_my_tracking()
            self.async_write_ha_state()
            self._notify_parent_groups()
            return
        await self.async_set_cover_position(position=self._my_position)

    def async_set_my_position(self, position: int) -> None:
        """Store a new My (favorite) position (display scale)."""
        self._reject_one_button_unsupported()
        self._my_position = _clamp(int(position))
        # Do NOT write self._device_config[CONF_MY_POSITION] here: the device
        # dict lives inside entry.data, and mutating it in place makes the
        # async_update_entry call in async_set_my_position_persisted see no
        # change, so nothing is saved to storage and the value reverts to the
        # persisted one on restart. Persisting is the caller's job.
        self._notify_my_position_entities()
        self.async_write_ha_state()

    def async_set_my_position_persisted(self, position: int) -> None:
        """Store the My position and persist it on the config entry."""
        self.async_set_my_position(position)
        devices = [dict(d) for d in self._entry.data.get(CONF_DEVICES, [])]
        for device in devices:
            if str(device.get(CONF_ADDRESS)) == self._address:
                device[CONF_MY_POSITION] = self._my_position
        self._hass.config_entries.async_update_entry(
            self._entry, data={**self._entry.data, CONF_DEVICES: devices}
        )

    def _notify_my_position_entities(self) -> None:
        """Refresh the My-position sensor and slider attached to this device."""
        runtime = getattr(self._entry, "runtime_data", None)
        if runtime is None:
            return
        for entity in (
            *getattr(runtime, "my_sensors", {}).values(),
            *getattr(runtime, "my_numbers", {}).values(),
        ):
            if getattr(entity, "_address", None) == self._address:
                entity.async_write_ha_state()

    def async_set_current_position(self, position: int) -> None:
        """Realign the position estimate without moving the motor."""
        display = _clamp(int(position))
        logical = 100 - display if self._invert_position else display
        self._position_estimator.restore(logical)
        self._stop_tracking()
        if self._is_group:
            self._restore_members_position(logical)
        self.async_write_ha_state()
        self._notify_parent_groups()

    def async_set_current_tilt_position(self, tilt: int) -> None:
        """Realign the tilt estimate without moving the motor."""
        self._cancel_tilt_task()
        self._cancel_tilt_tracking()
        self._tilt = _clamp(int(tilt))
        if self._is_group:
            self._track_members_tilt_snap(_clamp(int(tilt)))
        self.async_write_ha_state()

    def _native_my_tracking(self) -> None:
        """Track the estimate toward the native favorite position.

        The motor stops itself at its memorized favorite: no stop frame
        is ever sent for this movement. STOP shares the MY button on the
        air (protocols/rts.py), and a MY heard while the motor is
        stopped re-launches it toward the favorite; the safety tick
        only freezes the estimate on the target.
        """
        if self._my_position is None:
            return
        target = self._my_position  # display scale
        if target == self.current_cover_position:
            return
        logical = 100 - target if self._invert_position else target
        self._anchor_group_estimate()
        current = self._position_estimator.position
        self._position_estimator.start(
            "up" if logical > current else "down", logical, self_stopping=True
        )
        self._start_tracking()
        if self._is_group:
            self._track_members_native_my()

    def _memorize_my_position_from_rx(self, position: int) -> None:
        """Record the given position as the My favorite (long MY press
        received from a remote).

        The motor memorizes its physical position when the press started
        (a long MY stops a moving motor first, then memorizes); HA
        captures the estimate at press start. Persisted on the entry.
        """
        self.async_set_my_position_persisted(position)
        # Memorizing does not move the motor: re-anchor the estimate on
        # the position captured when the press started.
        logical = 100 - position if self._invert_position else position
        self._position_estimator.restore(logical)
        self._stop_tracking()
        if self._is_group:
            self._stop_members_tracking()

    async def async_memorize_my_position(self) -> None:
        """Send the long MY press that memorizes the current position.

        Only meaningful for native motors (simulate_my disabled): the
        motor stores its current physical position as the favorite.
        """
        self._reject_one_button_unsupported()
        await self._async_send_command(
            SomfyCommand.MY, frame_repeats=SETMY_REPEATS
        )

    def async_recalibrate(self) -> None:
        """Start a cycle to the nearest end stop to re-anchor the estimate."""
        self._reject_one_button_unsupported()
        if self._recal_task is not None and not self._recal_task.done():
            return
        self._recal_task = self._hass.async_create_task(
            self._async_recalibrate_cycle()
        )

    async def _async_recalibrate_cycle(self) -> None:
        """Travel to the nearest end stop, then back to the start.

        One anchor is enough: from a verified end, extrapolation with
        the configured travel times is exact, and full open/close
        commands issued afterwards re-verify their own end stop on
        their own (no stop command is sent for the end targets, the
        motor cuts at the stop). Going to the nearest end halves the
        cycle. The phase waits 1.3x the configured travel time, so a
        slightly under-measured duration still lets the motor reach
        its stop before the return move.
        """
        try:
            start_position = self.current_cover_position
            if start_position <= 50:
                await self.async_close_cover()
                # The estimator holds the configured travel time, or the
                # slowest member's for a group (anchored by the move).
                travel_ms = self._position_estimator.close_time_ms
            else:
                await self.async_open_cover()
                travel_ms = self._position_estimator.open_time_ms
            await asyncio.sleep(travel_ms / 1000 * 1.3 + 1)
            if self._removed:
                return
            if self._is_group:
                self._stop_members_tracking()
            # Back to where the cover was before the recalibration.
            if start_position != self.current_cover_position:
                await self.async_set_cover_position(position=start_position)
        except HomeAssistantError as err:
            # The task is fire-and-forget: log instead of letting the
            # exception surface as "Task exception was never retrieved".
            _LOGGER.warning("Recalibration of %s failed: %s", self.entity_id, err)
            self._recal_task = None
            return
        # CancelledError propagates without resetting: the unload path
        # owns the reference then.
        self._recal_task = None

    def _rx_tilt_step_percent(self, step: int) -> int:
        """Estimate tilt delta from the received wheel step.

        The configured percentage describes a frame at ``_step_size``.
        Scale it linearly for another wheel value; zero/invalid values
        retain the configured fallback. This remains an estimate until
        calibrated against the actual remote and motor.
        """
        configured = self._tilt_step_percent
        if configured <= 0:
            return 0
        if step <= 0 or self._step_size <= 0:
            return configured
        return max(1, round(configured * step / self._step_size))

    def _apply_rx_step(self, up: bool, step: int = 0) -> None:
        """Apply a step command received over the air to the tilt estimate."""
        if not self._tilt_supported:
            return
        delta = self._rx_tilt_step_percent(step)
        self._tilt = _clamp(self._tilt + (delta if up else -delta))
        self.async_write_ha_state()

    def _cancel_press(self) -> None:
        """Drop a pending remote press resolution."""
        if self._press_task is not None and not self._press_task.done():
            self._press_task.cancel()
        self._press_task = None
        self._press = None

    def _freeze_movement(self) -> None:
        """Freeze the position estimate where it is and stop tracking."""
        self._position_estimator.stop()
        self._stop_tracking()
        if self._is_group:
            self._stop_members_tracking()

    def _track_remote_press(
        self, command: SomfyCommand, rolling_code: int, repeat: int
    ) -> None:
        """Accumulate the repeats of an Up/Down press from a remote."""
        now = time.monotonic()
        if (
            self._press is not None
            and self._press["command"] == command
            and self._press["code"] == rolling_code
        ):
            self._press["count"] = repeat
            self._press["last_seen"] = now
            return
        # A new press replaces whatever was pending.
        self._cancel_press()
        self._cancel_tilt_tracking()
        self._press = {
            "command": command,
            "code": rolling_code,
            "count": repeat,
            "first_seen": now,
            "last_seen": now,
            # Position when the press started: a long MY press does not
            # move the motor, so this is the position it memorizes.
            "position": self.current_cover_position,
            # Set when a MY frame arrived while moving: the press is
            # consumed as a stop, the estimate is already frozen.
            "stopped_movement": False,
        }
        self._press_task = self._hass.async_create_task(
            self._async_resolve_press()
        )

    async def _async_resolve_press(self) -> None:
        """Resolve a remote press once it has ended."""
        press = self._press
        assert press is not None
        while time.monotonic() - press["last_seen"] < TILT_PRESS_END_S:
            await asyncio.sleep(_PRESS_POLL_S)
        if self._removed:
            return
        self._press = None
        self._press_task = None
        command = press["command"]
        # A long press is one held on air (enough repeats) or spanning
        # several seconds (the gateway forwards a long press as a few
        # frames spaced by its dedup window).
        duration = press["last_seen"] - press["first_seen"]
        threshold = (SETMY_REPEATS if command == SomfyCommand.MY
                     else TILT_PRESS_REPEATS)
        is_long = press["count"] >= threshold or duration >= LONG_PRESS_MIN_S
        if command == SomfyCommand.MY:
            if is_long:
                # Long MY = memorize: the motor records its current
                # position as the new favorite; HA mirrors and persists it.
                self._memorize_my_position_from_rx(press["position"])
            elif press["stopped_movement"]:
                # MY arrived while moving: the estimate was frozen on the
                # first frame, the press was consumed as a stop.
                pass
            elif (
                self._my_position is not None
                and not self._position_estimator.is_moving
            ):
                if self._simulate_my:
                    # The motor ignores MY (no memorized favorite):
                    # Home Assistant drives it to its own favorite.
                    self._goto_task = self._hass.async_create_task(
                        self.async_goto_my_position()
                    )
                else:
                    # Native: the motor heads to its memorized
                    # favorite, assumed to match my_position.
                    self._native_my_tracking()
            else:
                # MY while moving = stop: freeze the estimate.
                self._freeze_movement()
        elif is_long:
            # Long press: the tilt motor runs until its end stop.
            self._start_tilt_tracking(
                100 if command == SomfyCommand.UP else 0
            )
        elif command == SomfyCommand.UP:
            self._position_estimator.start("up", 100)
            self._start_tracking()
        else:
            self._position_estimator.start("down", 0)
            self._start_tracking()
        self.async_write_ha_state()
        self._notify_parent_groups()

    def _cancel_tilt_tracking(self) -> None:
        """Freeze the tilt estimate of a remote-driven movement."""
        if self._tilt_track_task is not None and not self._tilt_track_task.done():
            self._tilt_track_task.cancel()
        self._tilt_track_task = None
        self._tilt_track = None

    def _start_tilt_tracking(self, target: int) -> None:
        """Track a tilt movement started by a physical remote."""
        self._cancel_tilt_tracking()
        self._tilt_track = {
            "start": time.monotonic(),
            "from": self._tilt,
            "target": target,
        }
        self._tilt_track_task = self._hass.async_create_task(
            self._async_tilt_tracking_tick()
        )

    async def _async_tilt_tracking_tick(self) -> None:
        """Interpolate the tilt estimate while a remote tilt runs."""
        track = self._tilt_track
        assert track is not None
        delta = track["target"] - track["from"]
        duration = abs(delta) / 100.0 * self._tilt_time_ms / 1000.0
        while duration > 0:
            await asyncio.sleep(_TILT_TIMED_TICK_S)
            if self._removed or self._tilt_track is not track:
                return  # removed, superseded or cancelled
            elapsed = time.monotonic() - track["start"]
            if elapsed >= duration:
                break
            self._tilt = _clamp(
                round(track["from"] + delta * (elapsed / duration))
            )
            self.async_write_ha_state()
        self._tilt = _clamp(track["target"])
        self._tilt_track = None
        self._tilt_track_task = None
        self.async_write_ha_state()

    def async_update_sensor_state(self, payload: int, device: str | None) -> None:
        """Update wind/sun attributes from a linked sensor frame.

        The motor may act on its own after a wind/sun alarm (awning wind
        protection); the position estimate is intentionally not changed
        here because the reaction depends on the motor configuration.
        """
        self._last_rx_rolling_code = payload
        self._last_rx_device = device
        self._wind = bool(payload & SENSOR_WIND_BIT)
        self._sun = bool(payload & SENSOR_SUN_BIT)
        self.async_write_ha_state()

    def async_update_from_rx(
        self,
        command: SomfyCommand | None,
        rolling_code: int,
        device: str | None,
        step: int = 0,
        repeat: int = 1,
    ) -> None:
        """Update the state from a received RTS frame (physical remote).

        A physical press is repeated on air with the same rolling code
        and the RX handler forwards every frame with its repeat count.
        Raw frames and logical actions are distinguished here: only the
        first frame of a press (repeat == 1) starts a movement, freezes
        the estimate or applies a tilt step; the repeats only feed the
        long-press and timed-tilt detection (_track_remote_press).
        """
        if self._removed:
            return  # defensive: removal pops the dispatch registry first
        if self._invert and command is not None:
            # The motor runs upside down: swap the button semantics.
            command = _INVERT_COMMANDS.get(command, command)
        self._last_rx_rolling_code = rolling_code
        self._last_rx_device = device
        self._last_rx_step = step or None

        if self._is_one_button and command in (
            SomfyCommand.MY,
            SomfyCommand.TOGGLE,
            self._toggle_command,
        ):
            # On these receivers MY is the one-button cycle, not a
            # favorite/long-MY operation. Only the first frame acts;
            # repeats just refresh the diagnostic attributes.
            if repeat == 1:
                self._apply_one_button_cycle()
            else:
                self.async_write_ha_state()
            return

        if command == SomfyCommand.MY:
            # MY/STOP is one physical button (0x1): short press = stop or
            # favorite, long press = memorize the current position.
            # Resolved once the press ends (_async_resolve_press).
            self._track_remote_press(command, rolling_code, repeat)
            if self._position_estimator.is_moving:
                # MY while moving = stop: the motor halts on the first MY
                # frame, freeze the estimate now instead of waiting for
                # the press to end (the deferred resolution only detects
                # long presses and the favorite case).
                if self._press is not None:
                    self._press["stopped_movement"] = True
                self._freeze_movement()
            self.async_write_ha_state()
            self._notify_parent_groups()
            return
        if (
            self._tilt_supported
            and self._tilt_timed
            and command in (SomfyCommand.UP, SomfyCommand.DOWN)
        ):
            # A tilt motor reads a long press as tilt and a short press
            # as lift; resolve once the press ends.
            self._track_remote_press(command, rolling_code, repeat)
            self.async_write_ha_state()
            return
        if repeat > 1:
            # Repetition of a press whose first frame was already
            # handled: no new logical action. A repeat must not restart
            # the movement estimator (it would reset started_at, the
            # start position and the stop-timer budget), freeze the
            # estimate again or apply the tilt step once more. Only the
            # last_rx_* attributes above changed.
            self.async_write_ha_state()
            return
        if command == SomfyCommand.STOP:
            self._cancel_press()
            self._cancel_tilt_tracking()
        if command == SomfyCommand.UP:
            self._position_estimator.start("up", 100)
            self._start_tracking()
            if self._is_group:
                self._track_members_movement("up", 100)
        elif command == SomfyCommand.DOWN:
            self._position_estimator.start("down", 0)
            self._start_tracking()
            if self._is_group:
                self._track_members_movement("down", 0)
        elif command == SomfyCommand.STOP:
            # The motor stops, the estimate freezes where it is.
            self._freeze_movement()
        elif command == SomfyCommand.STEP_UP:
            self._apply_rx_step(up=True, step=step)
            if self._is_group:
                self._track_members_tilt_step(up=True, step=step)
        elif command == SomfyCommand.STEP_DOWN:
            self._apply_rx_step(up=False, step=step)
            if self._is_group:
                self._track_members_tilt_step(up=False, step=step)
        self.async_write_ha_state()
        self._notify_parent_groups()
