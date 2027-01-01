"""Regression: bursts queued on the non-blocking ESPHome transmitter.

An automation that fires several cover commands back-to-back (e.g. close
three shutters, then set another one to 50 %) queues the bursts: the last
one goes on air several seconds after it was handed to the transmitter.
The loopback of that late burst then arrives after the loopback deadline and is
misread as a physical remote press, clobbering the movement target (50 ->
0) so no STOP frame is ever sent and the shutter runs to its end stop.

``rf.async_send_command`` must serialize transmissions per transmitter and
wait for the previous burst to clear the air, and stamp ``recent_tx`` at
air start, so the loopback filter and the position estimator stay aligned
with the actual air time.
"""

from __future__ import annotations

import asyncio
import time

from conftest import make_runtime_data
from fakes import FakeConfigEntry, make_device, prepare_entity

from custom_components.rts_gateway import rf
from custom_components.rts_gateway.const import (
    DEFAULT_STEP_SIZE,
    DOMAIN,
    SomfyCommand,
)
from custom_components.rts_gateway.cover import SomfyRTSCover
from custom_components.rts_gateway.protocols import COMMAND_TO_BUTTON
from custom_components.rts_gateway.rolling_code import RollingCodeStore
from custom_components.rts_gateway.rx_handler import SomfyRTSRxHandler

# Button 0x1 is the physical MY/STOP button: keep STOP (not MY) so the
# stop-frame filter below matches; this scenario only sends STOP.
_BUTTON_TO_COMMAND = {
    b: cmd
    for cmd, b in COMMAND_TO_BUTTON.items()
    if cmd is not SomfyCommand.MY
}
_REAL_PRESS_AIR_TIME_S = rf.press_air_time_s  # before fixtures patch it


def _real_air_s(
    hass,
    transmitter_id,
    command,
    protocol,
    frame_repeats,
    step_size=DEFAULT_STEP_SIZE,
    repeat_count=None,
):
    """The real press_air_time_s (conftest patches it to 0).

    ``repeat_count`` is ADDITIONAL repeats; the ESPHome transmitter sends
    the burst repeat_count + 1 times in total, which is what the
    production code computes."""
    return _REAL_PRESS_AIR_TIME_S(
        hass,
        transmitter_id,
        command,
        protocol,
        frame_repeats,
        step_size,
        repeat_count,
    )


def _build_members(hass, n=4):
    entry = FakeConfigEntry(
        data={
            "devices": [],
            "sensors": [],
            "transmitter_id": "radio_frequency.test_radio",
            "enable_rx": True,
        },
        runtime_data=make_runtime_data(),
    )
    hass.data.setdefault(DOMAIN, {})["rolling_codes"] = RollingCodeStore(hass)
    members = []
    for i in range(n):
        m = SomfyRTSCover(
            hass,
            entry,
            make_device(
                name=f"Volet {i}",
                address=f"1000000{i}",
                open_time_ms=2000,
                close_time_ms=2000,
            ),
        )
        prepare_entity(m, f"cover.volet_{i}")
        entry.runtime_data.entities[f"cover.volet_{i}"] = m
        m._position_estimator.restore(100)
        members.append(m)
    hass.config_entries.entries.append(entry)
    return members


def test_queued_bursts_do_not_clobber_set_position(
    hass, no_timer, no_call_later, monkeypatch
):
    """3x close_cover + set_position(50) back-to-back, with a queued ESPHome."""
    monkeypatch.setattr(rf, "press_air_time_s", _real_air_s)
    monkeypatch.setattr(rf, "TX_GAP_S", 0.0)

    async def scenario():
        members = _build_members(hass)
        salon = members[0]
        handler = SomfyRTSRxHandler(hass)
        handler.async_setup()

        # ESPHome side: non_blocking transmitter, bursts queue behind the
        # one on air. The gateway hears each burst and forwards one frame
        # per 250 ms (RX_DUPLICATE_WINDOW_MS).
        sent: list[tuple[float, int, SomfyCommand]] = []
        air_end: dict[str, float] = {}

        async def fake_esp(hass_, transmitter_id, command_obj):
            command = _BUTTON_TO_COMMAND[command_obj.button]
            air = _real_air_s(
                hass_,
                transmitter_id,
                command,
                members[0]._protocol,
                command_obj.frame_repeats,
                repeat_count=command_obj.repeat_count,
            )
            now = time.monotonic()
            start = max(now, air_end.get(transmitter_id, 0.0))
            air_end[transmitter_id] = start + air
            sent.append((start, command_obj.address, command))
            loop = asyncio.get_running_loop()
            for k in range(int(air / 0.25) + 1):
                delay = start + 0.1 + 0.25 * k - now
                if delay <= 0:
                    continue

                async def emit(delay=delay, address=command_obj.address,
                               command=command, code=command_obj.rolling_code):
                    await asyncio.sleep(delay)
                    handler._dispatch(address, command, code, "rts-gateway", 0)

                loop.create_task(emit())

        monkeypatch.setattr(rf, "rf_async_send_command", fake_esp)

        # L'automatisation "Fermer volets soir".
        for m in members[1:]:
            await m.async_close_cover()
        await salon.async_set_cover_position(position=50)

        # Let the scenario play out in real time (travel time: 2 s).
        for _ in range(32):
            await asyncio.sleep(0.25)
            for m in members:
                if m._position_estimator.is_moving:
                    await m._async_movement_tick(None)

        stop_frames = [
            (addr, cmd) for _, addr, cmd in sent if cmd == SomfyCommand.STOP
        ]
        assert salon.current_cover_position == 50, (
            f"salon ended at {salon.current_cover_position}, "
            f"target={salon._position_estimator.target}"
        )
        assert (10000000, SomfyCommand.STOP) in stop_frames, (
            f"no STOP frame sent to the salon: {sent}"
        )

    asyncio.run(scenario())
