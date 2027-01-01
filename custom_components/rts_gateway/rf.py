"""Helpers for the native radio_frequency integration."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any, cast

from homeassistant.components.radio_frequency import (
    ModulationType,
    RadioFrequencyReceivedSignal,
    async_get_receivers,
    async_get_transmitters,
    async_subscribe_receiver,
)
from homeassistant.components.radio_frequency import (
    async_send_command as rf_async_send_command,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from rf_protocols import RadioFrequencyCommand

from .const import (
    CONF_REPEAT_COUNT,
    CONF_TRANSMITTER_ID,
    DEFAULT_FRAME_REPEATS,
    DEFAULT_REPEAT_COUNT,
    DEFAULT_STEP_SIZE,
    DOMAIN,
    RTS_FREQUENCY_HZ,
    TX_LOOPBACK_MARGIN_S,
    SomfyCommand,
    SomfyProtocol,
)
from .protocols import (
    build_80bit_command,
    build_command,
    validate_address,
    validate_command,
    validate_frame_repeats,
    validate_rolling_code,
    validate_step_size,
)
from .rolling_code import RollingCodeStore

_LOGGER = logging.getLogger(__name__)

# Margin added after a burst's computed air time before the transmitter is
# considered free for the next command.
TX_GAP_S = 0.2


def validate_repeat_count(value: object) -> int:
    """Return a validated outer burst repeat count (0, 1 or 2)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("repeat_count must be an integer from 0 to 2")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError("repeat_count must be an integer from 0 to 2")
    normalized = int(value)
    if not 0 <= normalized <= 2:
        raise ValueError("repeat_count must be an integer from 0 to 2")
    return normalized


@callback
def get_repeat_count(hass: HomeAssistant, transmitter_id: str) -> int:
    """Return the configured outer burst repeat count for a transmitter."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.data.get(CONF_TRANSMITTER_ID) != transmitter_id:
            continue
        value = entry.options.get(
            CONF_REPEAT_COUNT,
            entry.data.get(CONF_REPEAT_COUNT, DEFAULT_REPEAT_COUNT),
        )
        return validate_repeat_count(value)
    return DEFAULT_REPEAT_COUNT


@callback
def get_transmitters(hass: HomeAssistant) -> list[str]:
    """Return entity IDs of transmitters compatible with RTS.

    ``async_get_transmitters`` is a callback returning entity ID strings and
    raises ``HomeAssistantError`` when the component is missing or no
    transmitter exists.
    """
    try:
        return async_get_transmitters(hass, RTS_FREQUENCY_HZ, ModulationType.OOK)
    except HomeAssistantError as err:
        _LOGGER.debug("No compatible RF transmitter: %s", err)
        return []


@callback
def get_receivers(hass: HomeAssistant) -> list[str]:
    """Return entity IDs of receivers compatible with RTS.

    ``async_get_receivers`` is a callback returning entity ID strings and
    raises ``HomeAssistantError`` when the component is missing or no
    receiver exists.

    """
    try:
        return async_get_receivers(hass, RTS_FREQUENCY_HZ, ModulationType.OOK)
    except HomeAssistantError as err:
        _LOGGER.debug("No compatible RF receiver: %s", err)
        return []


@callback
def subscribe_receiver(
    hass: HomeAssistant,
    receiver_id: str,
    signal_callback: Callable[[RadioFrequencyReceivedSignal], bool],
) -> CALLBACK_TYPE:
    """Subscribe to raw RF signals with a cross-version callback contract.

    HA 2026.12 ignores the callback result but annotates it as None;
    HA 2027.1 requires a bool. Cast only at this API boundary so the same
    typed callback works with both versions.
    """
    return async_subscribe_receiver(
        hass,
        receiver_id,
        cast(
            Callable[[RadioFrequencyReceivedSignal], Any],
            signal_callback,
        ),
    )


def _validate_inputs(
    address: object,
    command: object,
    rolling_code: object | None,
    protocol: object,
    frame_repeats: object,
    step_size: object,
) -> None:
    """Validate all TX inputs before consuming a rolling counter."""
    validate_address(address)
    validate_command(command, protocol)
    validate_frame_repeats(frame_repeats)
    validate_step_size(step_size)
    if rolling_code is not None:
        validate_rolling_code(rolling_code)


def _build_command(
    address: int,
    command: SomfyCommand,
    rolling_code: int,
    protocol: SomfyProtocol,
    frame_repeats: int,
    step_size: int,
    repeat_count: int | None = None,
) -> RadioFrequencyCommand:
    """Build the radio command object of a press."""
    if repeat_count is not None:
        repeat_count = validate_repeat_count(repeat_count)
    _validate_inputs(
        address, command, rolling_code, protocol, frame_repeats, step_size
    )
    if command in (SomfyCommand.STEP_UP, SomfyCommand.STEP_DOWN):
        if protocol != SomfyProtocol.RTS_80BIT:
            raise ValueError(
                f"Command {command.value} requires the 80-bit protocol"
            )
        return build_80bit_command(
            address,
            command,
            rolling_code,
            step_size=step_size,
            frame_repeats=frame_repeats,
        )
    if protocol == SomfyProtocol.RTS_80BIT:
        return build_80bit_command(
            address,
            command,
            rolling_code,
            frame_repeats=frame_repeats,
        )
    command_obj = build_command(address, command, rolling_code, frame_repeats)
    if repeat_count is not None:
        command_obj.repeat_count = repeat_count
    return command_obj


def _air_time_s(command_obj: RadioFrequencyCommand) -> float:
    """Total on-air duration of a command object, in seconds.

    ``repeat_count`` in rf_protocols is the number of ADDITIONAL times
    the raw timings are sent; the ESPHome transmitter sends the burst
    ``repeat_count + 1`` times (homeassistant/components/esphome/
    radio_frequency.py), so the multiplier is ``repeat_count + 1``."""
    air_time_us = int(sum(abs(timing) for timing in command_obj.get_raw_timings()))
    return float(air_time_us * (int(command_obj.repeat_count) + 1) / 1e6)


@callback
def press_air_time_s(
    hass: HomeAssistant,
    transmitter_id: str,
    command: SomfyCommand,
    protocol: SomfyProtocol,
    frame_repeats: int,
    step_size: int = DEFAULT_STEP_SIZE,
    repeat_count: int | None = None,
) -> float:
    """Return the on-air duration of a press, in seconds.

    The gateway transmits non-blocking: a press issued while another
    one is still on air queues behind it. The wizard uses this to
    wait a long PROG press out before showing the step whose
    validation sends the next press. The repeat count must match the
    one used for transmission so timers and loopback windows stay aligned.
    """
    effective_repeat_count = (
        get_repeat_count(hass, transmitter_id)
        if repeat_count is None
        else validate_repeat_count(repeat_count)
    )
    return _air_time_s(
        _build_command(
            0,
            command,
            0,
            protocol,
            frame_repeats,
            step_size,
            effective_repeat_count,
        )
    )


async def _async_next_rolling_code(hass: HomeAssistant, address: int) -> int:
    """Draw the next rolling code for an address from the shared store."""

    store = hass.data.get(DOMAIN, {}).get("rolling_codes")
    if store is None:
        store = RollingCodeStore(hass)
        hass.data.setdefault(DOMAIN, {})["rolling_codes"] = store
    return int(await store.async_get_next(address))


async def async_send_command(
    hass: HomeAssistant,
    transmitter_id: str,
    address: int,
    command: SomfyCommand,
    rolling_code: int | None = None,
    protocol: SomfyProtocol = SomfyProtocol.RTS_56BIT,
    frame_repeats: int = DEFAULT_FRAME_REPEATS,
    step_size: int = DEFAULT_STEP_SIZE,
    repeat_count: int | None = None,
) -> int:
    """Send a RTS command through a radio_frequency transmitter.

    The ESPHome transmitter is non-blocking: a command issued while a
    burst is still on air queues behind it and only starts much later.
    That delay used to break two things at once: the loopback filter
    (``recent_tx`` was stamped by the callers when this returned, so a
    late-aired burst's echo arrived after the loopback window and was misread
    as a remote press, clobbering the movement target) and the position
    estimator (started at queue time, not at air time, so the stop frame
    went out too early). Serialize transmissions per transmitter and wait
    for the previous burst to clear the air before queueing the next one,
    so this function returns when the burst actually starts on air.

    The loopback filter is stamped here, inside the lock and right after
    the burst is queued on air, so every caller gets the same guarantee:
    the gateway's echo of this frame is never mistaken for a remote press.

    When ``rolling_code`` is None, the next code is drawn from the shared
    rolling code store INSIDE the lock, after the wait for the previous
    burst: the air order then always matches the rolling-code order (a
    lower code aired after a higher one would be dropped by the motor's
    anti-replay window). Returns the rolling code used.
    """
    effective_repeat_count = (
        get_repeat_count(hass, transmitter_id)
        if repeat_count is None
        else validate_repeat_count(repeat_count)
    )
    _validate_inputs(
        address, command, rolling_code, protocol, frame_repeats, step_size
    )
    tx_state = hass.data.setdefault(DOMAIN, {}).setdefault("tx_air", {})
    lock_key = f"lock:{transmitter_id}"
    lock = tx_state.get(lock_key)
    if lock is None:
        lock = asyncio.Lock()
        tx_state[lock_key] = lock
    async with lock:
        # Per-address lock as well: the same address can be configured on
        # two transmitters (two gateways); without it the two gateways
        # could air their bursts out of rolling-code order and the motor
        # would drop the lower code (anti-replay window). Lock order is
        # always transmitter -> address, so no deadlock.
        addr_lock = tx_state.get(f"addr:{address}")
        if addr_lock is None:
            addr_lock = asyncio.Lock()
            tx_state[f"addr:{address}"] = addr_lock
        async with addr_lock:
            wait = tx_state.get(f"free_at:{transmitter_id}", 0.0) - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            if rolling_code is None:
                rolling_code = await _async_next_rolling_code(hass, address)
            command_obj = _build_command(
                address,
                command,
                rolling_code,
                protocol,
                frame_repeats,
                step_size,
                effective_repeat_count,
            )
            air_s = _air_time_s(command_obj)
            await rf_async_send_command(hass, transmitter_id, command_obj)
            now = time.monotonic()
            tx_state[f"free_at:{transmitter_id}"] = now + air_s + TX_GAP_S
            recent_tx = hass.data.setdefault(DOMAIN, {}).setdefault("recent_tx", {})
            recent_tx[(address, rolling_code)] = now + air_s + TX_LOOPBACK_MARGIN_S
            if len(recent_tx) > 256:
                for key, until in list(recent_tx.items()):
                    if now >= until:
                        del recent_tx[key]
    return rolling_code
