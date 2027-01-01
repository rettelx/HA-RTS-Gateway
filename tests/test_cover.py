"""Tests for the cover platform."""

from __future__ import annotations

import asyncio
import contextlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fakes import FakeConfigEntry, make_device, prepare_entity
from homeassistant.components.cover import CoverDeviceClass, CoverEntityFeature
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.rts_gateway import cover as cover_module
from custom_components.rts_gateway import rf
from custom_components.rts_gateway.const import SomfyCommand
from custom_components.rts_gateway.cover import PositionEstimator, SomfyRTSCover
from custom_components.rts_gateway.rolling_code import RollingCodeStore

STEP_INTERVAL = 0.01


def build_cover(hass, **device_overrides):
    device = make_device(**device_overrides)
    from conftest import make_runtime_data

    entry = FakeConfigEntry(
        data={
            "devices": [device],
            "sensors": [],
            "transmitter_id": "radio_frequency.test_radio",
            "enable_rx": True,
        },
        runtime_data=make_runtime_data(),
    )
    hass.data.setdefault("rts_gateway", {})["rolling_codes"] = RollingCodeStore(hass)
    entity = SomfyRTSCover(hass, entry, device)
    prepare_entity(entity, "cover.test")
    return entity


# =============================================================================
# PositionEstimator
# =============================================================================
def test_estimator_idle():
    est = PositionEstimator(1000, 1000)
    assert est.position == 100
    assert not est.is_moving
    assert est.reached_target()


def test_estimator_restore_clamps():
    est = PositionEstimator(1000, 1000)
    est.restore(150)
    assert est.position == 100
    est.restore(-5)
    assert est.position == 0


def test_estimator_interpolation(monkeypatch):
    # Exact binary clock: (base + 0.5) - base == 0.5 on any platform.
    base = 4096.0
    monkeypatch.setattr(time, "monotonic", lambda: base)
    est = PositionEstimator(open_time_ms=1000, close_time_ms=500)

    est.restore(20)
    est.start("up", 90)
    monkeypatch.setattr(time, "monotonic", lambda: base + 0.5)
    assert est.position == 70  # 20 + 50% of the open time
    assert not est.reached_target()

    monkeypatch.setattr(time, "monotonic", lambda: base + 1.0)
    assert est.position == 100
    assert est.reached_target()

    est.stop()
    assert not est.is_moving
    assert est.position == 100


def test_estimator_close_interpolation(monkeypatch):
    base = 4096.0
    monkeypatch.setattr(time, "monotonic", lambda: base)
    est = PositionEstimator(open_time_ms=1000, close_time_ms=200)

    est.restore(80)
    est.start("down", 0)
    monkeypatch.setattr(time, "monotonic", lambda: base + 0.1)
    assert 29 <= est.position <= 31  # 80 - 100/200 * 100
    assert not est.reached_target()

    monkeypatch.setattr(time, "monotonic", lambda: base + 0.2)
    assert est.position == 0
    assert est.reached_target()


# =============================================================================
# Entity
# =============================================================================
def test_features_and_device_class(hass):
    entity = build_cover(hass, device_type="blind")
    assert entity.device_class == CoverDeviceClass.BLIND
    assert entity.icon == "mdi:blinds"
    assert entity.supported_features == (
        CoverEntityFeature.OPEN
        | CoverEntityFeature.CLOSE
        | CoverEntityFeature.STOP
        | CoverEntityFeature.SET_POSITION
    )
    assert entity.current_cover_tilt_position is None


def test_tilt_features_per_protocol(hass):
    # 80-bit blind: step frames.
    tilt = build_cover(hass, device_type="blind", protocol="rts_80bit", tilt=True, tilt_step_percent=10)
    assert CoverEntityFeature.SET_TILT_POSITION in tilt.supported_features
    assert tilt.current_cover_tilt_position == 0

    # 56-bit blind: timed tilt motor.
    timed = build_cover(hass, device_type="blind", protocol="rts_56bit", tilt=True)
    assert CoverEntityFeature.SET_TILT_POSITION in timed.supported_features
    assert timed.current_cover_tilt_position == 0

    # 56-bit blind without the tilt option: no tilt.
    no_tilt = build_cover(hass, device_type="blind", protocol="rts_56bit")
    assert CoverEntityFeature.SET_TILT_POSITION not in no_tilt.supported_features
    assert no_tilt.current_cover_tilt_position is None



def test_open_close_stop_send_commands(hass, fake_rf, no_timer):
    async def scenario():
        entity = build_cover(hass)
        await entity.async_added_to_hass()

        await entity.async_open_cover()
        assert fake_rf.sent[-1]["command"] == "UP"
        assert entity.is_opening is True

        await entity.async_stop_cover()
        assert fake_rf.sent[-1]["command"] == "STOP"
        assert entity.is_opening is None

        await entity.async_close_cover()
        assert fake_rf.sent[-1]["command"] == "DOWN"
        assert entity.is_closing is True

        # tracking was started (the close movement is still in progress)
        assert no_timer

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "device_type", ["garage1", "lgate1", "cgate1", "rgate1"]
)
def test_one_button_tx_cycles_and_idle_stop_is_silent(
    hass, fake_rf, no_timer, device_type
):
    async def scenario():
        entity = build_cover(hass, device_type=device_type)
        await entity.async_added_to_hass()
        entity.async_set_current_position(0)

        await entity.async_open_cover()
        assert fake_rf.sent[-1]["command"] == "MY"
        assert entity.is_opening is True

        await entity.async_stop_cover()
        assert fake_rf.sent[-1]["command"] == "MY"
        assert entity.is_opening is None
        count = len(fake_rf.sent)
        await entity.async_stop_cover()
        assert len(fake_rf.sent) == count  # no idle MY/favorite launch

        entity.async_set_current_position(100)
        await entity.async_close_cover()
        assert fake_rf.sent[-1]["command"] == "MY"
        assert entity.is_closing is True

    asyncio.run(scenario())


def test_one_button_toggle_command_is_configurable(hass, fake_rf, no_timer):
    async def scenario():
        entity = build_cover(
            hass, device_type="garage1", toggle_command="UP"
        )
        await entity.async_added_to_hass()
        entity.async_set_current_position(0)
        await entity.async_open_cover()
        assert fake_rf.sent[-1]["command"] == "UP"

    asyncio.run(scenario())


def test_one_button_rx_my_and_toggle_cycle_once_per_press(hass, no_timer):
    entity = build_cover(hass, device_type="garage1")
    entity.async_set_current_position(0)

    entity.async_update_from_rx(SomfyCommand.MY, 1, "remote", 0, 1)
    assert entity._position_estimator.direction == "up"
    entity.async_update_from_rx(SomfyCommand.MY, 1, "remote", 0, 2)
    assert entity._position_estimator.direction == "up"  # repeat is not a new cycle

    entity.async_update_from_rx(SomfyCommand.MY, 2, "remote", 0, 1)
    assert not entity._position_estimator.is_moving
    assert entity._press is None  # never enter favorite/long-MY tracking

    entity.async_set_current_position(100)
    entity.async_update_from_rx(SomfyCommand.TOGGLE, 3, "remote", 0, 1)
    assert entity._position_estimator.direction == "down"


def test_one_button_intermediate_cycle_reverses_last_direction(hass, no_timer):
    entity = build_cover(hass, device_type="garage1")
    entity.async_set_current_position(50)

    # No history: the reference defaults to opening.
    entity.async_update_from_rx(SomfyCommand.MY, 1, "remote")
    assert entity._position_estimator.direction == "up"
    assert entity._position_estimator.target == 100

    # Stop while keeping the last direction up; the next press reverses it.
    entity.async_update_from_rx(SomfyCommand.MY, 2, "remote")
    entity.async_set_current_position(50)
    entity.async_update_from_rx(SomfyCommand.MY, 3, "remote")
    assert entity._position_estimator.direction == "down"
    assert entity._position_estimator.target == 0

    # Stop while keeping the last direction down; the next press reverses it.
    entity.async_update_from_rx(SomfyCommand.MY, 4, "remote")
    entity.async_set_current_position(50)
    entity.async_update_from_rx(SomfyCommand.MY, 5, "remote")
    assert entity._position_estimator.direction == "up"
    assert entity._position_estimator.target == 100


def test_one_button_rejects_positioning_and_favorite_actions(hass, fake_rf):
    async def scenario():
        entity = build_cover(hass, device_type="garage1")
        await entity.async_added_to_hass()
        assert CoverEntityFeature.SET_POSITION not in entity.supported_features

        with pytest.raises(ServiceValidationError):
            await entity.async_set_cover_position(position=50)
        with pytest.raises(ServiceValidationError):
            await entity.async_goto_my_position()
        with pytest.raises(ServiceValidationError):
            await entity.async_memorize_my_position()
        with pytest.raises(ServiceValidationError):
            entity.async_recalibrate()
        with pytest.raises(ServiceValidationError):
            entity.async_set_my_position(40)
        with pytest.raises(ServiceValidationError):
            entity.async_set_my_position_persisted(40)
        assert entity._my_position is None
        assert fake_rf.sent == []

    asyncio.run(scenario())


def test_one_button_group_fails_closed(hass, fake_rf, no_timer):
    async def scenario():
        entity = build_cover(hass, device_type="garage1", is_group=True)
        await entity.async_added_to_hass()

        with pytest.raises(ServiceValidationError):
            await entity.async_open_cover()
        assert fake_rf.sent == []

        # Legacy group RX is ignored rather than guessing member directions.
        entity.async_update_from_rx(SomfyCommand.MY, 1, "remote")
        assert not entity._position_estimator.is_moving

    asyncio.run(scenario())


def test_set_cover_position(hass, fake_rf, no_timer):
    async def scenario():
        entity = build_cover(hass)
        await entity.async_added_to_hass()

        await entity.async_set_cover_position(position=50)
        assert fake_rf.sent[-1]["command"] == "DOWN"
        assert entity.is_closing is True

        # While moving, requesting the same target re-sends the command.
        await entity.async_set_cover_position(position=50)
        assert len(fake_rf.sent) == 2

        # No movement for the current position once stopped.
        await entity.async_stop_cover()
        count = len(fake_rf.sent)
        await entity.async_set_cover_position(position=entity.current_cover_position)
        assert len(fake_rf.sent) == count

    asyncio.run(scenario())


def test_set_cover_position_to_current_while_moving_stops_here(
    hass, fake_rf, no_timer
):
    """Pendant un mouvement, demander la position courante envoie un
    STOP et fige la cible ici, au lieu de poursuivre vers l'ancienne
    cible (regression: l'ancien code ne faisait rien du tout)."""

    async def scenario():
        # Long travel time: the live position stays put during the test.
        entity = build_cover(hass, open_time_ms=600000, close_time_ms=600000)
        await entity.async_added_to_hass()

        await entity.async_set_cover_position(position=50)
        assert entity.is_closing is True
        count = len(fake_rf.sent)

        await entity.async_set_cover_position(position=entity.current_cover_position)
        assert len(fake_rf.sent) == count + 1
        assert fake_rf.sent[-1]["command"] == "STOP"
        assert not entity._position_estimator.is_moving
        assert entity.is_closing is None

    asyncio.run(scenario())


def test_set_position_near_end_stop_schedules_precise_stop(
    hass, fake_rf, no_timer, no_call_later, monkeypatch
):
    """Regression: une cible a 1 % d'une butee ne doit pas attendre le
    prochain tick de securite pour envoyer le STOP (overshoot pouvant
    aller jusqu'a 0,25 s de course, pire si le STOP se perd dans des
    bursts qui se chevauchent)."""
    async def scenario():
        entity = build_cover(hass, open_time_ms=20000, close_time_ms=20000)
        await entity.async_added_to_hass()
        entity._position_estimator.restore(100)

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        await entity.async_set_cover_position(position=99)

        # 1 % de 20 s = 0,2 s : le STOP est programme a 0,2 s.
        assert [f["command"] for f in fake_rf.sent] == ["DOWN"]
        assert len(no_call_later) == 1
        assert no_call_later[0]["delay"] == pytest.approx(0.2)

        # Le timer se declenche : STOP radio, snap a 99, mouvement fini.
        await entity._async_stop_timer_fired(None)
        assert [f["command"] for f in fake_rf.sent] == ["DOWN", "STOP"]
        assert entity.current_cover_position == 99
        assert entity._position_estimator.is_moving is False
        # Le tick de securite ne re-envoie pas de STOP apres le timer.
        await entity._async_movement_tick(None)
        assert [f["command"] for f in fake_rf.sent] == ["DOWN", "STOP"]

    asyncio.run(scenario())


def test_display_and_safety_ticks_are_separate(hass, fake_rf, no_timer, no_call_later, monkeypatch):
    """Le tick d'affichage ne rafraichit que l'UI ; le tick de securite
    (0,25 s) porte la logique de STOP, sans write de routine."""
    async def scenario():
        entity = build_cover(hass, open_time_ms=20000, close_time_ms=20000)
        await entity.async_added_to_hass()
        entity._position_estimator.restore(100)

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        await entity.async_set_cover_position(position=50)

        # Deux timers : display + safety, tous deux a 0,25 s.
        intervals = sorted(t["interval"].total_seconds() for t in no_timer)
        assert intervals == [0.25, 0.25]
        names = sorted(getattr(t["action"], "__name__", "") for t in no_timer)
        assert names == ["_async_display_tick", "_async_movement_tick"]

        # Le safety tick en cours de mouvement n'ecrit pas l'etat.
        entity.async_write_ha_state.reset_mock()
        monkeypatch.setattr(time, "monotonic", lambda: base + 0.25)
        await entity._async_movement_tick(None)
        assert entity.async_write_ha_state.called is False
        assert entity._position_estimator.is_moving is True

        # Le display tick rafraichit l'etat pendant le mouvement.
        entity._async_display_tick(None)
        assert entity.async_write_ha_state.called is True

        # Le safety tick envoie le STOP quand la cible est atteinte,
        # puis arrete les deux timers.
        monkeypatch.setattr(time, "monotonic", lambda: base + 10.0)
        await entity._async_movement_tick(None)
        assert [f["command"] for f in fake_rf.sent] == ["DOWN", "STOP"]
        assert entity.current_cover_position == 50
        assert all(t["cancelled"] for t in no_timer)

    asyncio.run(scenario())


def test_group_stop_gives_up_after_max_retries(hass, fake_rf, no_timer, caplog, monkeypatch):
    """A group stop frame that keeps failing gives up after
    GROUP_STOP_MAX_RETRIES attempts: estimator frozen, timers cancelled."""
    async def scenario():
        import logging

        from custom_components.rts_gateway.cover import GROUP_STOP_MAX_RETRIES

        caplog.set_level(logging.WARNING)
        group, members = build_group_with_members(hass)
        for m in members:
            m._position_estimator.restore(100)
        group._position_estimator.restore(100)

        async def boom():
            raise HomeAssistantError("radio down")

        monkeypatch.setattr(group, "_async_stop_at_target", boom)

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        group._position_estimator.start("down", 50)
        group._start_tracking()

        # Members reach their target after 1 s (travel 1000 ms).
        monkeypatch.setattr(time, "monotonic", lambda: base + 1.0)
        for _ in range(GROUP_STOP_MAX_RETRIES):
            await group._async_movement_tick(None)

        assert group._position_estimator.is_moving is False
        assert group._position_estimator.position == 50  # snap a la cible
        assert all(t["cancelled"] for t in no_timer)
        assert f"after {GROUP_STOP_MAX_RETRIES} attempts" in caplog.text

    asyncio.run(scenario())


def test_stop_timer_fired_not_moving_is_noop(hass, fake_rf, no_timer, no_call_later):
    """Branche 650: timer fired while idle -> rien."""
    async def scenario():
        entity = build_cover(hass)
        await entity.async_added_to_hass()
        entity._position_estimator.restore(50)
        await entity._async_stop_timer_fired(None)
        assert fake_rf.sent == []
        assert entity._position_estimator.is_moving is False

    asyncio.run(scenario())


def test_stop_timer_fired_send_failure_keeps_tracking(
    hass, fake_rf, no_timer, no_call_later, caplog, monkeypatch
):
    """Branche 655-658: echec d'envoi du STOP -> le mouvement reste tracke,
    le safety tick retente. Aucun STOP emis."""
    async def scenario():
        import logging

        caplog.set_level(logging.WARNING)
        entity = build_cover(hass, open_time_ms=20000, close_time_ms=20000)
        await entity.async_added_to_hass()
        entity._position_estimator.restore(100)

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        await entity.async_set_cover_position(position=50)
        token = entity._position_estimator.started_at

        async def boom():
            raise HomeAssistantError("radio down")

        monkeypatch.setattr(entity, "_async_stop_at_target", boom)
        await entity._async_stop_timer_fired(None, started_at=token)
        assert entity._position_estimator.is_moving is True
        assert [f["command"] for f in fake_rf.sent] == ["DOWN"]
        assert "Failed to stop" in caplog.text

    asyncio.run(scenario())


def test_stop_timer_fired_superseded_movement_is_ignored(
    hass, fake_rf, no_timer, no_call_later, monkeypatch
):
    """Branche 660: un mouvement plus recent a remplace celui du timer
    (token capture au schedule time) -> pas de STOP, pas de snap."""
    async def scenario():
        entity = build_cover(hass, open_time_ms=20000, close_time_ms=20000)
        await entity.async_added_to_hass()
        entity._position_estimator.restore(100)

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        await entity.async_set_cover_position(position=50)
        token = entity._position_estimator.started_at

        # Nouveau mouvement avant le fire de l'ancien timer.
        entity._position_estimator.start("up", 100)
        await entity._async_stop_timer_fired(None, started_at=token)
        assert entity._position_estimator.is_moving is True
        assert entity._position_estimator.direction == "up"
        assert [f["command"] for f in fake_rf.sent] == ["DOWN"]

    asyncio.run(scenario())


def test_stop_timer_fired_on_group_waits_for_members_and_stops_them(
    hass, fake_rf, no_timer, no_call_later, monkeypatch
):
    """Branche groupe: le STOP groupe n'est envoye que quand tous les
    membres ont atteint leur cible, puis les membres sont geles."""
    async def scenario():
        group, members = build_group_with_members(hass)
        for m in members:
            m._position_estimator.restore(0)  # not moving -> reached
        group._position_estimator.restore(100)

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        group._position_estimator.start("down", 50)
        group._start_tracking()
        for m in members:
            m.async_track_group_movement("down", 50)
        token = group._position_estimator.started_at

        # Un membre n'a pas encore atteint sa cible -> pas de STOP.
        members[0]._position_estimator.restore(100)
        members[0]._position_estimator.start("down", 50)
        await group._async_stop_timer_fired(None, started_at=token)
        assert fake_rf.sent == []
        assert group._position_estimator.is_moving is True

        # Tous les membres atteints -> STOP sur l'adresse du groupe,
        # membres geles.
        monkeypatch.setattr(time, "monotonic", lambda: base + 2.0)
        await group._async_stop_timer_fired(None, started_at=token)
        assert [(f["address"], f["command"]) for f in fake_rf.sent] == [
            (1500000, "STOP")
        ]
        assert group._position_estimator.is_moving is False
        for m in members:
            assert m._position_estimator.is_moving is False
            assert m._shadow_tracking is False

    asyncio.run(scenario())


def test_movement_tick_send_failure_snaps_to_target(
    hass, fake_rf, no_timer, no_call_later, monkeypatch
):
    """Echec du STOP au tick de securite : on fige a la CIBLE (50), pas a
    l'overshoot (0 a +20 s) -- sinon le prochain goto partirait du mauvais
    point et inverserait le moteur."""
    async def scenario():
        entity = build_cover(hass, open_time_ms=20000, close_time_ms=20000)
        await entity.async_added_to_hass()
        entity._position_estimator.restore(100)

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        await entity.async_set_cover_position(position=50)

        async def boom():
            raise HomeAssistantError("radio down")

        from custom_components.rts_gateway.cover import GROUP_STOP_MAX_RETRIES

        monkeypatch.setattr(entity, "_async_stop_at_target", boom)
        monkeypatch.setattr(time, "monotonic", lambda: base + 20.0)
        for _ in range(GROUP_STOP_MAX_RETRIES):
            await entity._async_movement_tick(None)
        assert entity._position_estimator.is_moving is False
        assert entity._position_estimator.position == 50
        assert entity.current_cover_position == 50

    asyncio.run(scenario())


def test_stop_timer_superseded_before_send_does_not_air(
    hass, fake_rf, no_timer, no_call_later, monkeypatch
):
    """Mouvement intermediaire plus recent : le check de token PRE-send
    empeche le STOP de s'envoler (l'ancien code n'avait le check
    qu'apres l'envoi radio)."""
    async def scenario():
        entity = build_cover(hass, open_time_ms=20000, close_time_ms=20000)
        await entity.async_added_to_hass()
        entity._position_estimator.restore(100)

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        await entity.async_set_cover_position(position=50)
        token = entity._position_estimator.started_at

        # Nouveau mouvement intermediaire avant le fire de l'ancien timer
        # (horloge avancee : nouveau token de generation).
        monkeypatch.setattr(time, "monotonic", lambda: base + 1.0)
        entity._position_estimator.start("down", 30)
        await entity._async_stop_timer_fired(None, started_at=token)
        assert [f["command"] for f in fake_rf.sent] == ["DOWN"]  # pas de STOP
        assert entity._position_estimator.is_moving is True
        assert entity._position_estimator.direction == "down"

    asyncio.run(scenario())


def test_set_position_end_stop_schedules_no_stop_timer(hass, fake_rf, no_timer, no_call_later):
    """Une cible de butee (0/100) ne programme aucun STOP radio."""
    async def scenario():
        entity = build_cover(hass)
        await entity.async_added_to_hass()
        entity._position_estimator.restore(0)

        await entity.async_set_cover_position(position=100)
        assert [f["command"] for f in fake_rf.sent] == ["UP"]
        assert no_call_later == []

    asyncio.run(scenario())


def test_tick_sends_stop_at_intermediate_target(hass, fake_rf, no_timer):
    async def scenario():
        entity = build_cover(hass)
        await entity.async_added_to_hass()

        est = entity._position_estimator
        est._start_position = 0
        est._direction = "up"
        est._target = 50
        est._started_at = time.monotonic() - 0.6  # 60% of the 1000 ms open time

        entity._start_tracking()
        await entity._async_movement_tick(None)

        assert fake_rf.sent[-1]["command"] == "STOP"
        assert est.direction is None
        assert no_timer and all(t["cancelled"] for t in no_timer)

    asyncio.run(scenario())


def test_restore_of_last_state(hass):
    async def scenario():
        entity = build_cover(hass)
        last = SimpleNamespace(
            state="open",
            attributes={"current_position": 42, "current_tilt_position": 30},
        )
        entity.async_get_last_state = AsyncMock(return_value=last)
        await entity.async_added_to_hass()
        assert entity.current_cover_position == 42
        # 56-bit cover: tilt is not restored.
        assert entity.current_cover_tilt_position is None

        tilt_entity = build_cover(hass, protocol="rts_80bit", tilt=True, tilt_step_percent=10)
        tilt_entity.async_get_last_state = AsyncMock(return_value=last)
        await tilt_entity.async_added_to_hass()
        assert tilt_entity.current_cover_tilt_position == 30

    asyncio.run(scenario())


def test_registry_lifecycle(hass):
    async def scenario():
        entity = build_cover(hass)
        await entity.async_added_to_hass()
        registry = entity._entry.runtime_data.entities
        assert registry["cover.test"] is entity

        await entity.async_will_remove_from_hass()
        assert "cover.test" not in registry

    asyncio.run(scenario())


def test_entity_id_change_rekeys_registry_and_allows_commands(
    hass, fake_rf, no_timer
):
    """Le renommage in-place réindexe la cover sans figer ses commandes."""

    async def scenario():
        entity = build_cover(hass)
        await entity.async_added_to_hass()

        entity.entity_id = "cover.renamed"
        entity.async_entity_id_changed("cover.test")

        registry = entity._entry.runtime_data.entities
        assert "cover.test" not in registry
        assert registry["cover.renamed"] is entity

        entity.async_write_ha_state.reset_mock()
        await entity.async_open_cover()
        assert fake_rf.sent[-1]["command"] == "UP"
        assert entity.is_opening is True
        assert entity.extra_state_attributes["last_command"] == "UP"
        entity.async_write_ha_state.assert_called()

        entity.async_write_ha_state.reset_mock()
        await entity.async_close_cover()
        assert fake_rf.sent[-1]["command"] == "DOWN"
        assert entity.is_closing is True
        assert entity.extra_state_attributes["last_command"] == "DOWN"
        entity.async_write_ha_state.assert_called()

    asyncio.run(scenario())


def test_entity_id_change_preserves_active_movement(hass, fake_rf, no_timer):
    """Le renommage in-place conserve l'estimateur et les timers du mouvement."""
    async def scenario():
        entity = build_cover(hass)
        await entity.async_added_to_hass()
        await entity.async_open_cover()

        estimator = entity._position_estimator
        started_at = estimator.started_at
        cancel_timer = entity._cancel_timer
        safety_cancel = entity._safety_cancel_timer
        timers = list(no_timer)
        assert timers

        entity.entity_id = "cover.renamed"
        entity.async_entity_id_changed("cover.test")

        assert entity._removed is False
        assert entity._position_estimator is estimator
        assert estimator.is_moving is True
        assert estimator.started_at == started_at
        assert entity._cancel_timer is cancel_timer
        assert entity._safety_cancel_timer is safety_cancel
        assert no_timer == timers
        assert all(not timer["cancelled"] for timer in timers)

    asyncio.run(scenario())


def test_rx_short_press_moves_lift(hass, monkeypatch):
    """Un appui court (peu de repetitions) = montee/descente."""
    monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0.05)
    monkeypatch.setattr(cover_module, "_PRESS_POLL_S", 0.01)

    async def scenario():
        entity = build_cover(
            hass, device_type="blind", protocol="rts_56bit", tilt=True
        )
        await entity.async_added_to_hass()

        # Une trame unique puis silence : appui court.
        entity.async_update_from_rx(SomfyCommand.UP, 10, "remote", 0, 1)
        assert entity._press is not None  # decision en attente
        await asyncio.sleep(0.2)
        assert entity._press is None
        assert entity.is_opening is True
        assert entity.current_cover_tilt_position == 0  # pas de tilt

    asyncio.run(scenario())


def test_rx_long_press_tilts(hass, monkeypatch):
    """Un appui long (>= 15 repetitions) = inclinaison."""
    monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0.05)
    monkeypatch.setattr(cover_module, "_PRESS_POLL_S", 0.01)
    monkeypatch.setattr(cover_module, "_TILT_TIMED_TICK_S", STEP_INTERVAL)

    async def scenario():
        entity = build_cover(
            hass, device_type="blind", protocol="rts_56bit", tilt=True, tilt_time_ms=100
        )
        await entity.async_added_to_hass()

        entity.async_update_from_rx(SomfyCommand.UP, 10, "remote", 0, 1)
        for repeat in range(2, 16):
            entity.async_update_from_rx(
                SomfyCommand.UP, 10, "remote", 0, repeat
            )
        await asyncio.sleep(0.2)
        assert entity.is_opening is None  # la montee n'a pas bouge
        assert entity._tilt_track is None  # tilt termine (cible atteinte)
        assert entity.current_cover_tilt_position == 100

        # MY depuis la telecommande ne fait rien de plus.
        entity.async_update_from_rx(SomfyCommand.MY, 11, "remote", 0, 1)
        assert entity.current_cover_tilt_position == 100

    asyncio.run(scenario())


def test_rx_long_press_down_then_my_freezes(hass, monkeypatch):
    """MY congele l'estimate d'inclinaison en cours de mouvement."""
    monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0.05)
    monkeypatch.setattr(cover_module, "_PRESS_POLL_S", 0.01)
    monkeypatch.setattr(cover_module, "_TILT_TIMED_TICK_S", STEP_INTERVAL)

    async def scenario():
        entity = build_cover(
            hass, device_type="blind", protocol="rts_56bit", tilt=True, tilt_time_ms=5000
        )
        await entity.async_added_to_hass()
        entity.async_set_current_tilt_position(100)  # lamelles ouvertes

        for repeat in range(1, 16):
            entity.async_update_from_rx(
                SomfyCommand.DOWN, 10, "remote", 0, repeat
            )
        await asyncio.sleep(0.2)  # resolution : tilt vers 0
        assert entity._tilt_track is not None
        await asyncio.sleep(STEP_INTERVAL * 4)
        partial = entity.current_cover_tilt_position
        assert 0 < partial < 100

        entity.async_update_from_rx(SomfyCommand.MY, 11, "remote", 0, 1)
        assert entity._tilt_track is None  # suivi congele
        await asyncio.sleep(STEP_INTERVAL * 6)
        assert entity.current_cover_tilt_position == partial

    asyncio.run(scenario())


def test_rx_press_repeats_forwarded_once(hass, monkeypatch):
    """Le compteur cumulative du rx_handler alimente la decision."""
    monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0.05)
    monkeypatch.setattr(cover_module, "_PRESS_POLL_S", 0.01)

    async def scenario():
        entity = build_cover(
            hass, device_type="blind", protocol="rts_56bit", tilt=True
        )
        await entity.async_added_to_hass()

        entity.async_update_from_rx(SomfyCommand.UP, 10, "remote", 0, 5)
        assert entity._press["count"] == 5
        entity.async_update_from_rx(SomfyCommand.UP, 10, "remote", 0, 15)
        assert entity._press["count"] == 15
        await asyncio.sleep(0.2)
        assert entity._tilt_track is not None

    asyncio.run(scenario())


def test_timed_tilt_moves_and_stops(hass, fake_rf, monkeypatch):
    """56 bits : Up puis MY apres la duree calculee."""
    monkeypatch.setattr(cover_module, "_TILT_TIMED_TICK_S", STEP_INTERVAL)

    async def scenario():
        entity = build_cover(
            hass, device_type="blind", protocol="rts_56bit", tilt=True, tilt_time_ms=100
        )
        await entity.async_added_to_hass()
        assert entity._tilt_time_ms == 100

        await entity.async_set_cover_tilt_position(tilt_position=100)
        await asyncio.sleep(0.3)
        commands = [f["command"] for f in fake_rf.sent]
        assert commands[0] == "UP"
        assert commands[-1] == "STOP"
        assert entity.current_cover_tilt_position == 100

    asyncio.run(scenario())


def test_timed_tilt_stop_mid_move(hass, fake_rf, monkeypatch):
    """Un arret en cours de mouvement envoie MY au moteur."""
    monkeypatch.setattr(cover_module, "_TILT_TIMED_TICK_S", STEP_INTERVAL)

    async def scenario():
        entity = build_cover(
            hass, device_type="blind", protocol="rts_56bit", tilt=True, tilt_time_ms=2000
        )
        await entity.async_added_to_hass()

        await entity.async_set_cover_tilt_position(tilt_position=100)
        await asyncio.sleep(STEP_INTERVAL * 4)
        partial = entity.current_cover_tilt_position
        assert 0 < partial < 100

        await entity.async_stop_cover_tilt()
        assert fake_rf.sent[-1]["command"] == "STOP"
        assert entity.current_cover_tilt_position == partial  # estimate conservee
        await asyncio.sleep(STEP_INTERVAL * 4)
        assert entity.current_cover_tilt_position == partial  # la tache est bien morte

    asyncio.run(scenario())


def test_will_remove_cancels_tilt(hass, fake_rf, monkeypatch):
    monkeypatch.setattr(cover_module, "TILT_STEP_INTERVAL_S", STEP_INTERVAL)

    async def scenario():
        entity = build_cover(hass, protocol="rts_80bit", tilt=True, tilt_step_percent=10)
        await entity.async_set_cover_tilt_position(tilt_position=100)
        await asyncio.sleep(STEP_INTERVAL * 2)
        task = entity._tilt_task
        await entity.async_will_remove_from_hass()
        await asyncio.sleep(0)
        assert task.cancelled()

    asyncio.run(scenario())


# =============================================================================
# RX updates
# =============================================================================
def test_rx_updates_position_tracking(hass, fake_rf, no_timer, monkeypatch):
    async def scenario():
        monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0.05)
        monkeypatch.setattr(cover_module, "_PRESS_POLL_S", 0.01)
        entity = build_cover(hass)

        entity.async_update_from_rx(SomfyCommand.UP, 10, "remote", 0)
        assert entity.is_opening is True

        entity.async_update_from_rx(SomfyCommand.DOWN, 11, "remote", 0)
        assert entity.is_closing is True

        entity.async_update_from_rx(SomfyCommand.MY, 12, "remote", 0)
        await entity._press_task  # MY est resolu apres la fin de l'appui
        assert entity.is_opening is None and entity.is_closing is None

        attributes = entity.extra_state_attributes
        assert attributes["last_rx_rolling_code"] == 12
        assert attributes["last_rx_device"] == "remote"

    asyncio.run(scenario())

def test_rx_step_updates_tilt(hass):
    entity = build_cover(hass, protocol="rts_80bit", tilt=True, tilt_step_percent=10)
    entity.async_update_from_rx(SomfyCommand.STEP_UP, 1, "remote", 5)
    assert entity.current_cover_tilt_position == 1  # 10% * 5 / 100, minimum 1
    entity.async_update_from_rx(SomfyCommand.STEP_DOWN, 2, "remote", 5)
    assert entity.current_cover_tilt_position == 0

    # Steps are ignored without tilt support.
    plain = build_cover(hass)
    plain.async_update_from_rx(SomfyCommand.STEP_UP, 1, "remote", 5)
    assert plain.current_cover_tilt_position is None


def test_rx_step_scales_and_zero_uses_configured_fallback(hass):
    entity = build_cover(
        hass,
        protocol="rts_80bit",
        tilt=True,
        tilt_step_percent=10,
        step_size=100,
    )
    entity.async_update_from_rx(SomfyCommand.STEP_UP, 1, "remote", 50)
    assert entity.current_cover_tilt_position == 5

    entity.async_update_from_rx(SomfyCommand.STEP_UP, 2, "remote", 0)
    assert entity.current_cover_tilt_position == 15

    invalid_config = build_cover(
        hass,
        protocol="rts_80bit",
        tilt=True,
        tilt_step_percent=10,
        step_size=0,
    )
    invalid_config.async_update_from_rx(SomfyCommand.STEP_UP, 1, "remote", 50)
    assert invalid_config.current_cover_tilt_position == 10


def test_rx_step_with_nonpositive_configuration_is_noop(hass):
    entity = build_cover(
        hass,
        protocol="rts_80bit",
        tilt=True,
        tilt_step_percent=0,
        step_size=100,
    )
    entity.async_update_from_rx(SomfyCommand.STEP_UP, 1, "remote", 50)
    assert entity.current_cover_tilt_position == 0


def test_rx_repeats_do_not_restart_the_estimator(hass, no_timer, monkeypatch):
    """Les repetitions d'un appui UP ne redemarrent pas le suivi.

    Regression: chaque repetition appelait PositionEstimator.start(),
    qui reinitialisait started_at et la position de depart (et
    annulait le timer d'arret precis via _start_tracking).
    """
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    entity = build_cover(hass)
    entity.async_update_from_rx(SomfyCommand.UP, 10, "remote", 0, 1)
    assert entity._position_estimator.is_moving
    started_at = entity._position_estimator.started_at

    # Les repetitions de la meme presse laissent l'estimateur intact.
    now[0] += 0.3
    entity.async_update_from_rx(SomfyCommand.UP, 10, "remote", 0, 2)
    now[0] += 0.3
    entity.async_update_from_rx(SomfyCommand.UP, 10, "remote", 0, 3)
    assert entity._position_estimator.started_at == started_at
    assert entity._position_estimator.is_moving

    # Un nouveau rolling code est une nouvelle action : nouveau depart.
    now[0] += 0.3
    entity.async_update_from_rx(SomfyCommand.UP, 11, "remote", 0, 1)
    assert entity._position_estimator.started_at == now[0]


def test_rx_step_repeats_apply_once(hass):
    """Les repetitions d'un pas de tilt ne l'appliquent qu'une fois."""
    entity = build_cover(hass, protocol="rts_80bit", tilt=True, tilt_step_percent=10)
    for repeat in (1, 2, 3):
        entity.async_update_from_rx(SomfyCommand.STEP_UP, 1, "remote", 5, repeat)
    assert entity.current_cover_tilt_position == 1

    # Nouveau rolling code : deuxieme pas.
    entity.async_update_from_rx(SomfyCommand.STEP_UP, 2, "remote", 5, 1)
    assert entity.current_cover_tilt_position == 2


def test_rx_sensor_updates_alarm_attributes(hass):
    entity = build_cover(hass)
    entity.async_update_sensor_state(0x03, "esphome")
    attributes = entity.extra_state_attributes
    assert attributes["wind_alarm"] is True
    assert attributes["sun_alarm"] is True
    assert attributes["last_rx_rolling_code"] == 0x03

    entity.async_update_sensor_state(0x02, "esphome")
    assert entity.extra_state_attributes["wind_alarm"] is False
    assert entity.extra_state_attributes["sun_alarm"] is True


# =============================================================================
# Tilt
# =============================================================================
def test_tilt_runs_to_target(hass, fake_rf, monkeypatch):
    monkeypatch.setattr(cover_module, "TILT_STEP_INTERVAL_S", STEP_INTERVAL)

    async def scenario():
        entity = build_cover(hass, protocol="rts_80bit", tilt=True, tilt_step_percent=10)
        await entity.async_set_cover_tilt_position(tilt_position=80)
        await entity._tilt_task

        assert entity.current_cover_tilt_position == 80
        assert [s["command"] for s in fake_rf.sent] == ["STEP_UP"] * 8

    asyncio.run(scenario())


def test_tilt_stop_keeps_partial_estimate(hass, fake_rf, monkeypatch):
    """Regression: stopping mid-movement must not snap to the target."""
    monkeypatch.setattr(cover_module, "TILT_STEP_INTERVAL_S", STEP_INTERVAL)

    async def scenario():
        entity = build_cover(hass, protocol="rts_80bit", tilt=True, tilt_step_percent=10)
        await entity.async_set_cover_tilt_position(tilt_position=100)
        await asyncio.sleep(STEP_INTERVAL * 4)
        task = entity._tilt_task
        await entity.async_stop_cover_tilt()

        with contextlib.suppress(asyncio.CancelledError):
            await task

        tilt = entity.current_cover_tilt_position
        assert 0 < tilt < 100
        assert tilt == 10 * len(fake_rf.sent)  # one step per sent frame

    asyncio.run(scenario())


def test_tilt_restart_from_partial(hass, fake_rf, monkeypatch):
    monkeypatch.setattr(cover_module, "TILT_STEP_INTERVAL_S", STEP_INTERVAL)

    async def scenario():
        entity = build_cover(hass, protocol="rts_80bit", tilt=True, tilt_step_percent=10)
        await entity.async_set_cover_tilt_position(tilt_position=100)
        await asyncio.sleep(STEP_INTERVAL * 3)
        task = entity._tilt_task
        await entity.async_stop_cover_tilt()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        partial = entity.current_cover_tilt_position

        # A new tilt command starts from the partial estimate.
        await entity.async_set_cover_tilt_position(tilt_position=40)
        await entity._tilt_task
        assert entity.current_cover_tilt_position == 40
        # First command after the restart moves up from the partial value.
        assert partial < 40

    asyncio.run(scenario())


def test_update_linked_remotes(hass):
    entity = build_cover(hass, linked_remote_addresses=["00000001"])
    entity.async_update_linked_remotes(["00000002", "00000003"])
    assert entity.linked_remote_addresses_int == [2, 3]
    assert entity._device_config["linked_remote_addresses"] == ["00000002", "00000003"]


# =============================================================================
# Inversion (moteur monte a l'envers)
# =============================================================================
def test_invert_swaps_tx_commands(hass, fake_rf, no_timer):
    async def scenario():
        entity = build_cover(hass, invert=True)
        await entity.async_added_to_hass()

        await entity.async_open_cover()
        assert fake_rf.sent[-1]["command"] == "DOWN"
        assert entity.is_opening is True  # logique HA inchangee

        await entity.async_stop_cover()
        assert fake_rf.sent[-1]["command"] == "STOP"

        await entity.async_close_cover()
        assert fake_rf.sent[-1]["command"] == "UP"
        assert entity.is_closing is True

        assert entity.extra_state_attributes["invert"] is True

    asyncio.run(scenario())


def test_invert_set_position_sends_swapped_command(hass, fake_rf, no_timer):
    async def scenario():
        entity = build_cover(hass, invert=True)
        await entity.async_added_to_hass()

        await entity.async_set_cover_position(position=50)
        assert fake_rf.sent[-1]["command"] == "UP"  # descente logique = UP radio

    asyncio.run(scenario())


def test_invert_swaps_rx_commands(hass, fake_rf, no_timer):
    entity = build_cover(hass, invert=True)

    # Radio UP recu -> le moteur descend (logique HA inversee).
    entity.async_update_from_rx(SomfyCommand.UP, 10, "remote", 0)
    assert entity.is_closing is True

    entity.async_update_from_rx(SomfyCommand.STOP, 11, "remote", 0)
    assert entity.is_closing is None

    entity.async_update_from_rx(SomfyCommand.DOWN, 12, "remote", 0)
    assert entity.is_opening is True


def test_invert_swaps_tilt_steps(hass, fake_rf, monkeypatch):
    monkeypatch.setattr(cover_module, "TILT_STEP_INTERVAL_S", STEP_INTERVAL)

    async def scenario():
        entity = build_cover(hass, protocol="rts_80bit", tilt=True, invert=True,
                            tilt_step_percent=10)
        await entity.async_set_cover_tilt_position(tilt_position=40)
        await entity._tilt_task
        # Montee logique d'inclinaison = STEP_DOWN radio.
        assert {s["command"] for s in fake_rf.sent} == {"STEP_DOWN"}

        # Pas radio STEP_UP recu -> inclinaison logique descendante.
        entity.async_update_from_rx(SomfyCommand.STEP_UP, 3, "remote", 5)
        assert entity.current_cover_tilt_position == 40 - 1

    asyncio.run(scenario())


def test_no_invert_by_default(hass, fake_rf, no_timer):
    async def scenario():
        entity = build_cover(hass)
        await entity.async_added_to_hass()
        await entity.async_open_cover()
        assert fake_rf.sent[-1]["command"] == "UP"
        assert entity.extra_state_attributes["invert"] is False

    asyncio.run(scenario())


# =============================================================================
# Inversion de l'echelle de position (ouvert = 0 %, ferme = 100 %)
# =============================================================================
def test_invert_position_reporting(hass, fake_rf, no_timer):
    async def scenario():
        entity = build_cover(hass, invert_position=True)
        await entity.async_added_to_hass()
        assert entity.current_cover_position == 0  # ouvert par defaut = 0 %

        await entity.async_close_cover()
        assert entity.is_closing is True
        assert entity.extra_state_attributes["invert_position"] is True

    asyncio.run(scenario())


def test_invert_position_closed_reads_100(hass, fake_rf, no_timer):
    async def scenario():
        entity = build_cover(hass, invert_position=True)
        await entity.async_added_to_hass()
        est = entity._position_estimator
        est._start_position = 100
        est._direction = "down"
        est._target = 0
        est._started_at = time.monotonic() - 1.5  # au-dela du temps de fermeture
        entity._start_tracking()
        await entity._async_movement_tick(None)
        assert entity.current_cover_position == 100  # ferme = 100 %
        assert entity.is_closed is True  # la semantique HA reste physique

    asyncio.run(scenario())


def test_invert_position_set_position(hass, fake_rf, no_timer):
    async def scenario():
        entity = build_cover(hass, invert_position=True)
        await entity.async_added_to_hass()

        # L'utilisateur demande 30 % a l'affichage = 30 % "ferme" = 70 logique.
        await entity.async_set_cover_position(position=30)
        assert fake_rf.sent[-1]["command"] == "DOWN"  # de 100 (ouvert) vers 70
        assert entity.is_closing is True

    asyncio.run(scenario())


def test_invert_position_restore(hass):
    async def scenario():
        entity = build_cover(hass, invert_position=True)
        last = SimpleNamespace(
            state="open", attributes={"current_position": 25}
        )
        entity.async_get_last_state = AsyncMock(return_value=last)
        await entity.async_added_to_hass()
        # 25 % affiche (valeur stockee) = 75 % logique.
        assert entity.current_cover_position == 25
        assert entity._position_estimator.position == 75

    asyncio.run(scenario())


def test_position_not_inverted_by_default(hass, fake_rf, no_timer):
    async def scenario():
        entity = build_cover(hass)
        await entity.async_added_to_hass()
        assert entity.current_cover_position == 100  # ouvert par defaut
        assert entity.extra_state_attributes["invert_position"] is False

    asyncio.run(scenario())


# =============================================================================
# Position favorite My
# =============================================================================
def test_my_position_goto(hass, fake_rf, no_timer):
    async def scenario():
        entity = build_cover(hass, my_position=30)
        await entity.async_added_to_hass()
        assert entity.extra_state_attributes["my_position"] == 30

        await entity.async_goto_my_position()
        # Position favorite 30 (echelle affichee) -> descente logique.
        assert fake_rf.sent[-1]["command"] == "DOWN"
        assert entity.is_closing is True

    asyncio.run(scenario())


def test_my_position_none_by_default(hass):
    entity = build_cover(hass)
    assert entity._my_position is None
    assert entity.extra_state_attributes["my_position"] is None


def test_my_position_respects_invert_position(hass, fake_rf, no_timer):
    async def scenario():
        entity = build_cover(hass, my_position=30, invert_position=True)
        await entity.async_added_to_hass()

        await entity.async_goto_my_position()
        # 30 % affiche = 70 logique depuis 100 (ouvert) -> descente logique.
        assert fake_rf.sent[-1]["command"] == "DOWN"

    asyncio.run(scenario())


# =============================================================================
# Recalage manuel
# =============================================================================
def test_stop_method_pulse_sends_opposite(hass, fake_rf, no_timer):
    """Un moteur sans MY sarrete par une impulsion opposee."""
    async def scenario():
        entity = build_cover(hass, stop_method="pulse")
        await entity.async_added_to_hass()

        # Descente vers 30 : sarrete par une breve impulsion UP.
        await entity.async_set_cover_position(position=30)
        assert fake_rf.sent[-1]["command"] == "DOWN"
        entity._position_estimator._started_at -= 10  # simule le temps passe
        await entity._async_movement_tick(None)
        assert fake_rf.sent[-1]["command"] == "UP"

    asyncio.run(scenario())


def test_stop_method_my_sends_my(hass, fake_rf, no_timer):
    """Methode par defaut : arret par MY."""
    async def scenario():
        entity = build_cover(hass)
        await entity.async_added_to_hass()
        assert entity._stop_method == "my"

        await entity.async_set_cover_position(position=30)
        entity._position_estimator._started_at -= 10
        await entity._async_movement_tick(None)
        assert fake_rf.sent[-1]["command"] == "STOP"

    asyncio.run(scenario())


def test_rx_my_while_moving_is_a_stop(hass, no_timer, monkeypatch):
    """MY recu pendant un mouvement = STOP (bouton unique 0x1 en 56 bits) :
    l'estimation se gele, pas de suivi vers la favorite."""
    async def scenario():
        monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0.05)
        monkeypatch.setattr(cover_module, "_PRESS_POLL_S", 0.01)
        entity = build_cover(hass, my_position=30, simulate_my=False)
        entity.async_update_from_rx(SomfyCommand.UP, 9, "remote", 0, 1)
        assert entity.is_opening is True

        entity.async_update_from_rx(SomfyCommand.MY, 10, "remote", 0, 1)
        # Gel immediat : le moteur s'arrete sur la premiere trame MY, HA
        # ne doit pas attendre la fin de l'appui (TILT_PRESS_END_S).
        assert entity.is_opening is None  # gele des la 1re trame
        assert entity._position_estimator.is_moving is False
        await entity._press_task
        assert entity.is_opening is None  # gele
        assert entity._position_estimator.target is None  # pas de cible favorite
        assert entity._my_position == 30  # pas de memorisation

    asyncio.run(scenario())

def test_rx_native_my_tracks_to_favorite(hass, no_timer, monkeypatch):
    """MY court recu en natif : suivi vers my_position, pas de freeze."""
    async def scenario():
        monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0.05)
        monkeypatch.setattr(cover_module, "_PRESS_POLL_S", 0.01)
        entity = build_cover(hass, my_position=30, simulate_my=False)
        assert entity.current_cover_position == 100

        entity.async_update_from_rx(SomfyCommand.MY, 10, "remote", 0, 1)
        await entity._press_task
        assert entity.is_closing is True  # suivi vers 30

    asyncio.run(scenario())

def test_rx_long_my_memorizes_press_start_position(hass, no_timer, monkeypatch):
    """Regression: la memorisation enregistre la position au DEBUT de
    l'appui, pas l'estimation a la fin (qui a pu diverger entre-temps)."""
    async def scenario():
        monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0.05)
        monkeypatch.setattr(cover_module, "_PRESS_POLL_S", 0.01)
        entity = build_cover(hass, my_position=59, simulate_my=False)
        entity.async_set_current_position(10)

        base = 1000.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        entity.async_update_from_rx(SomfyCommand.MY, 10, "remote", 0, 1)
        # Pendant l'appui, l'estimation a derive (ex. resolution prematuree).
        entity._position_estimator.start("up", 59)
        monkeypatch.setattr(time, "monotonic", lambda: base + 1.6)
        entity.async_update_from_rx(SomfyCommand.MY, 10, "remote", 0, 2)
        monkeypatch.setattr(time, "monotonic", lambda: base + 1.7)
        await entity._press_task

        assert entity._my_position == 10  # position de debut d'appui
        assert entity._entry.data["devices"][0]["my_position"] == 10
        assert entity.current_cover_position == 10  # estimation re-anchree
        assert not entity._position_estimator.is_moving

    asyncio.run(scenario())

def test_rx_long_press_not_resolved_between_gateway_frames(hass, no_timer, monkeypatch):
    """Regression: la passerelle deduplique a ~0,25 s, un appui long arrive
    en trames espacees de la fenetre de dedup. La resolution ne doit PAS
    conclure 'appui court' entre deux trames (sinon HA part vers
    l'ancienne favorite) ; a la fin de l'appui, la position courante est
    memorisee."""
    async def scenario():
        monkeypatch.setattr(cover_module, "_PRESS_POLL_S", 0.01)
        entity = build_cover(hass, my_position=45, simulate_my=True)
        entity.async_set_current_position(27)

        base = 1000.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        entity.async_update_from_rx(SomfyCommand.MY, 10, "remote", 0, 1)
        task = entity._press_task
        assert task is not None

        # Trames suivantes de la passerelle (dedup ~0,25 s) : l'appui
        # continue, la resolution ne doit pas conclure entre deux trames.
        for i, t in enumerate((0.3, 0.6, 0.9, 1.2), start=2):
            monkeypatch.setattr(time, "monotonic", lambda t=t: base + t)
            entity.async_update_from_rx(SomfyCommand.MY, 10, "remote", 0, i)
        await asyncio.sleep(0)  # laisse la tache demarrer (horloge gelee)
        assert not task.done()  # pas resolu entre deux trames
        assert entity._my_position == 45  # pas de memorisation prematuree
        assert not entity._position_estimator.is_moving  # pas parti vers 45

        # Fin de l'appui : silence >= TILT_PRESS_END_S -> resolution.
        monkeypatch.setattr(time, "monotonic", lambda: base + 2.1)
        await task
        assert entity._my_position == 27  # position courante memorisee
        assert entity._entry.data["devices"][0]["my_position"] == 27
        assert entity.current_cover_position == 27  # le volet n'a pas "bouge"
        assert not entity._position_estimator.is_moving

    asyncio.run(scenario())

def test_rx_long_my_by_duration_memorizes(hass, no_timer, monkeypatch):
    """Appui long detecte par sa duree (trames espacees par la dedup de la
    passerelle, comme en 56 bits reel) : la position courante devient la
    favorite. Un appui court (rafale < 1 s) ne memorise pas."""
    async def scenario():
        monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0.05)
        monkeypatch.setattr(cover_module, "_PRESS_POLL_S", 0.01)
        entity = build_cover(hass, my_position=30, simulate_my=False)
        entity.async_set_current_position(80)

        base = 1000.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        entity.async_update_from_rx(SomfyCommand.MY, 10, "remote", 0, 1)
        # La passerelle deduplique : l'appui long arrive en trames espacees.
        for i, t in enumerate((0.3, 0.6, 0.9, 1.2), start=2):
            monkeypatch.setattr(time, "monotonic", lambda t=t: base + t)
            entity.async_update_from_rx(SomfyCommand.MY, 10, "remote", 0, i)
        monkeypatch.setattr(time, "monotonic", lambda: base + 1.5)
        await entity._press_task

        # Duree 1.2 s >= LONG_PRESS_MIN_S -> appui long -> memorisation.
        assert entity._my_position == 80
        assert entity._entry.data["devices"][0]["my_position"] == 80
        assert entity.current_cover_position == 80

        # Un appui court (rafale < 1 s) va vers la favorite, sans memoriser.
        entity.async_set_current_position(60)
        monkeypatch.setattr(time, "monotonic", lambda: base + 10)
        entity.async_update_from_rx(SomfyCommand.MY, 11, "remote", 0, 1)
        monkeypatch.setattr(time, "monotonic", lambda: base + 10.2)
        await entity._press_task
        assert entity._my_position == 80  # inchangee : pas de memorisation
        assert entity.is_opening is True  # suivi vers la favorite 80
    asyncio.run(scenario())

def test_rx_native_long_my_memorizes_current_position(hass, no_timer, monkeypatch):
    """MY long recu (>= 35 repetitions) : la position courante devient la
    nouvelle favorite enregistree (et persistee), le volet ne bouge pas."""
    async def scenario():
        monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0.05)
        monkeypatch.setattr(cover_module, "_PRESS_POLL_S", 0.01)
        entity = build_cover(hass, my_position=30, simulate_my=False)
        entity.async_set_current_position(80)

        entity.async_update_from_rx(SomfyCommand.MY, 10, "remote", 0, 35)
        await entity._press_task

        assert entity._my_position == 80  # favorite = position courante
        assert entity._entry.data["devices"][0]["my_position"] == 80  # persiste
        assert entity.current_cover_position == 80  # pas de mouvement
        assert entity._position_estimator.is_moving is False

    asyncio.run(scenario())

def test_rx_simulated_my_drives_to_favorite(hass, fake_rf, no_timer, monkeypatch):
    """MY court recu en simule : HA conduit le volet vers my_position."""
    async def scenario():
        monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0.05)
        monkeypatch.setattr(cover_module, "_PRESS_POLL_S", 0.01)
        entity = build_cover(hass, my_position=30)
        await entity.async_added_to_hass()

        entity.async_update_from_rx(SomfyCommand.MY, 10, "remote", 0, 1)
        await entity._press_task
        await asyncio.sleep(0)  # laisse la tache demarree s executer
        assert fake_rf.sent[-1]["command"] == "DOWN"
        assert entity.is_closing is True  # conduit vers 30

    asyncio.run(scenario())

def test_rx_simulated_my_without_position_freezes(hass, no_timer, monkeypatch):
    """MY recu en simule sans my_position : rien a faire -> freeze."""
    async def scenario():
        monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0.05)
        monkeypatch.setattr(cover_module, "_PRESS_POLL_S", 0.01)
        entity = build_cover(hass)

        entity.async_update_from_rx(SomfyCommand.MY, 10, "remote", 0, 1)
        await entity._press_task
        assert entity.is_closing is None

    asyncio.run(scenario())

def test_rx_native_my_inverted_scales(hass, no_timer, monkeypatch):
    """Echelle inversee : le suivi natif part dans le bon sens."""
    async def scenario():
        monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0.05)
        monkeypatch.setattr(cover_module, "_PRESS_POLL_S", 0.01)
        entity = build_cover(
            hass, my_position=30, simulate_my=False, invert_position=True
        )
        # Volet ouvert = 0 affiche en echelle inversee (100 logique).

        entity.async_update_from_rx(SomfyCommand.MY, 10, "remote", 0, 1)
        await entity._press_task
        # my_position 30 affiche = 70 logique < 100 logique -> descente.
        assert entity.is_closing is True

    asyncio.run(scenario())

def test_native_my_sends_frame_and_tracks(hass, fake_rf, no_timer):
    """MY natif : trame MY au moteur, estimation vers my_position."""
    async def scenario():
        entity = build_cover(hass, my_position=30, simulate_my=False)
        await entity.async_added_to_hass()
        assert entity._simulate_my is False

        await entity.async_goto_my_position()
        assert fake_rf.sent[-1]["command"] == "MY"
        assert entity.is_closing is True  # suivi vers 30

    asyncio.run(scenario())


def test_native_my_sends_one_my_and_no_stop(
    hass, fake_rf, no_timer, no_call_later, monkeypatch
):
    """MY natif (TX) : exactement une trame MY, zero STOP.

    Regression: _native_my_tracking programmait un timer d'arret qui
    envoyait un STOP (bouton MY sur l'air) a l'arrivee estimee. Recu
    moteur deja arrete sur sa favorite, ce MY le relancait vers la
    favorite ; recu en mouvement, il l'arretait a la position estimee
    par HA au lieu de la favorite memorisee par le moteur. Desormais
    le moteur s'arrete seul : le tick de securite fige l'estimation
    sur la cible, sans aucune trame radio.
    """
    async def scenario():
        entity = build_cover(
            hass, my_position=30, simulate_my=False,
            open_time_ms=1000, close_time_ms=1000,
        )
        await entity.async_added_to_hass()

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        await entity.async_goto_my_position()
        assert [f["command"] for f in fake_rf.sent] == ["MY"]
        assert entity.is_closing is True  # 100 -> 30
        assert no_call_later == []  # aucun timer d'arret programme

        # Arrivee estimee (70 % de 1 s) depassee : le tick de securite
        # fige l'estimation sur la favorite, sans aucune trame radio.
        monkeypatch.setattr(time, "monotonic", lambda: base + 1.0)
        await entity._async_movement_tick(None)
        assert entity._position_estimator.is_moving is False
        assert entity.current_cover_position == 30
        assert [f["command"] for f in fake_rf.sent] == ["MY"]  # zero STOP

        # Un tick supplementaire ne renvoie rien non plus.
        await entity._async_movement_tick(None)
        assert [f["command"] for f in fake_rf.sent] == ["MY"]

    asyncio.run(scenario())


def test_memorize_my_position_long_press(hass, fake_rf, no_timer):
    """Mamorisation native : appui MY long (35 repetitions)."""
    async def scenario():
        entity = build_cover(hass, simulate_my=False)
        await entity.async_added_to_hass()

        await entity.async_memorize_my_position()
        assert fake_rf.sent[-1]["command"] == "MY"
        assert fake_rf.sent[-1]["repeats"] == 35

    asyncio.run(scenario())


def test_recalibrate_goes_to_nearest_end(hass, fake_rf, no_timer):
    """Recalage : butee la plus proche (haute depuis 100)."""
    async def scenario():
        entity = build_cover(hass, open_time_ms=100, close_time_ms=100)
        await entity.async_added_to_hass()

        entity.async_recalibrate()
        assert entity._recal_task is not None
        await entity._recal_task  # ~1.1 s avec une course de 100 ms
        commands = [f["command"] for f in fake_rf.sent]
        assert commands == ["UP"]  # depuis 100, la butee haute est la plus proche
        assert entity.current_cover_position == 100

    asyncio.run(scenario())


def test_recalibrate_returns_to_start_position(hass, fake_rf, no_timer):
    """Recalage : le volet revient a sa position de depart."""
    async def scenario():
        entity = build_cover(hass, open_time_ms=100, close_time_ms=100)
        await entity.async_added_to_hass()
        entity.async_set_current_position(50)

        entity.async_recalibrate()
        await entity._recal_task
        commands = [f["command"] for f in fake_rf.sent]
        assert commands == ["DOWN", "UP"]  # butee basse (50), retour vers 50
        assert entity.is_opening is True  # retour vers 50 en cours
        entity._position_estimator.stop()
        entity._stop_tracking()

    asyncio.run(scenario())


def test_recalibrate_ignores_duplicate(hass, fake_rf, no_timer):
    """Un recalage en cours ignore un second declenchement."""
    async def scenario():
        entity = build_cover(hass, open_time_ms=100, close_time_ms=100)
        await entity.async_added_to_hass()

        entity.async_recalibrate()
        first = entity._recal_task
        entity.async_recalibrate()
        assert entity._recal_task is first
        first.cancel()
        await asyncio.sleep(0)

    asyncio.run(scenario())


def test_set_current_position(hass, fake_rf, no_timer):
    async def scenario():
        entity = build_cover(hass)
        await entity.async_added_to_hass()

        entity.async_set_current_position(42)
        assert entity.current_cover_position == 42
        assert entity._position_estimator.direction is None

        # Avec inversion d'echelle : 30 affiche = 70 logique.
        inverted = build_cover(hass, invert_position=True)
        inverted.async_set_current_position(30)
        assert inverted.current_cover_position == 30
        assert inverted._position_estimator.position == 70

    asyncio.run(scenario())


def test_set_current_tilt_position(hass):
    entity = build_cover(hass, protocol="rts_80bit", tilt=True)
    entity.async_set_current_tilt_position(55)
    assert entity.current_cover_tilt_position == 55


# =============================================================================
# Commandes brutes
# =============================================================================
def test_send_raw_command_bypasses_invert(hass, fake_rf):
    async def scenario():
        entity = build_cover(hass, invert=True)
        # Commande brute radio : UP reste UP malgre l'inversion logique.
        await entity.async_send_raw_command(SomfyCommand.UP, frame_repeats=1)
        assert fake_rf.sent[-1]["command"] == "UP"

    asyncio.run(scenario())


def test_send_raw_command_with_step_size(hass, fake_rf):
    async def scenario():
        entity = build_cover(hass, protocol="rts_80bit", tilt=True)
        await entity.async_send_raw_command(
            SomfyCommand.STEP_UP, frame_repeats=1, step_size=77
        )
        assert fake_rf.sent[-1]["command"] == "STEP_UP"
        assert fake_rf.sent[-1]["step_size"] == 77

    asyncio.run(scenario())


def test_send_raw_step_requires_80bit(hass, monkeypatch):
    async def scenario():
        from custom_components.rts_gateway import rf

        async def fake_native(hass, transmitter_id, command):
            pass

        monkeypatch.setattr(rf, "rf_async_send_command", fake_native)
        entity = build_cover(hass)  # 56 bits : validation de la vraie chaine
        with pytest.raises(ValueError):
            await entity.async_send_raw_command(SomfyCommand.STEP_UP, frame_repeats=1)

    asyncio.run(scenario())


# =============================================================================
# Disponibilite (checklist entity-unavailable / log-when-unavailable)
# =============================================================================
# =============================================================================
# Branches de couverture complementaires
# =============================================================================
def test_setup_entry_filters_cover_types(hass):
    """Le setup ne cree que les types couverture."""
    from conftest import make_runtime_data
    from fakes import FakeConfigEntry

    from custom_components.rts_gateway import cover as cover_module

    hass.data.setdefault("rts_gateway", {})["rolling_codes"] = RollingCodeStore(hass)
    entry = FakeConfigEntry(
        data={
            "devices": [
                make_device(device_type="roller_shutter"),
                make_device(device_type="socket"),
            ],
            "sensors": [],
            "transmitter_id": "radio_frequency.test_radio",
        },
        runtime_data=make_runtime_data(),
    )
    added = []

    async def scenario():
        await cover_module.async_setup_entry(
            hass, entry, lambda ents: added.extend(ents)
        )

    asyncio.run(scenario())
    assert len(added) == 1
    assert isinstance(added[0], cover_module.SomfyRTSCover)


def test_cover_does_not_poll(hass):
    """Entite push (etat ecrit sur events/ticks) : HA ne doit pas la poller."""
    entity = build_cover(hass)
    assert entity.should_poll is False


def test_entity_name_is_none(hass):
    """Le nom vient de l'appareil (has_entity_name)."""
    from homeassistant.helpers.typing import UNDEFINED

    entity = build_cover(hass)
    assert entity._attr_has_entity_name is True
    assert entity.name is UNDEFINED  # no own name: the device name is used


def test_will_remove_cancels_recalibration(hass, fake_rf, no_timer):
    """will_remove annule un recalage en cours."""
    async def scenario():
        entity = build_cover(hass, open_time_ms=100, close_time_ms=100)
        await entity.async_added_to_hass()

        entity.async_recalibrate()
        task = entity._recal_task
        assert task is not None
        await entity.async_will_remove_from_hass()
        await asyncio.sleep(0)
        assert task.cancelled()


    asyncio.run(scenario())


def test_stop_cover_while_idle_sends_my(hass, fake_rf, no_timer):
    """Stop sans mouvement : simple trame STOP."""
    async def scenario():
        entity = build_cover(hass)
        await entity.async_added_to_hass()

        await entity.async_stop_cover()
        assert fake_rf.sent[-1]["command"] == "STOP"


    asyncio.run(scenario())


def test_stop_at_target_pulse_down_sends_down(hass, fake_rf, no_timer):
    """Pulse : un mouvement vers le haut sarrete par une impulsion DOWN."""
    async def scenario():
        entity = build_cover(hass, stop_method="pulse")
        await entity.async_added_to_hass()

        entity._position_estimator.start("up", 100)
        await entity._async_stop_at_target()
        assert fake_rf.sent[-1]["command"] == "DOWN"


    asyncio.run(scenario())


def test_movement_tick_stop_failure_logs(hass, fake_rf, no_timer, monkeypatch, caplog):
    """Echec de l'arret a la cible : warning, l'estimation sarrete quand meme."""
    async def boom(*args, **kwargs):
        raise HomeAssistantError("radio down")

    async def scenario():
        entity = build_cover(hass, my_position=30)
        monkeypatch.setattr(
            entity, "_async_stop_at_target", boom
        )
        await entity.async_added_to_hass()

        await entity.async_set_cover_position(position=30)
        entity._position_estimator._started_at -= 60
        from custom_components.rts_gateway.cover import GROUP_STOP_MAX_RETRIES

        for _ in range(GROUP_STOP_MAX_RETRIES):
            await entity._async_movement_tick(None)
        assert "Failed to stop" in caplog.text
        assert not entity._position_estimator.is_moving


    asyncio.run(scenario())


def test_movement_tick_stops_tracking_when_idle(hass, no_timer):
    """Tick sans mouvement : arrete le suivi."""
    async def scenario():
        entity = build_cover(hass)
        entity._position_estimator.stop()
        await entity._async_movement_tick(None)
        assert entity._cancel_timer is None

    asyncio.run(scenario())


def test_timed_tilt_zero_delta_is_noop(hass, fake_rf, monkeypatch):
    """Tilt temporise sans ecart : aucune trame."""
    async def scenario():
        monkeypatch.setattr(cover_module, "_TILT_TIMED_TICK_S", STEP_INTERVAL)
        entity = build_cover(
            hass, device_type="blind", protocol="rts_56bit", tilt=True
        )
        entity.async_set_current_tilt_position(100)

        await entity._async_tilt_to_target_timed(100)
        assert fake_rf.sent == []


    asyncio.run(scenario())


def test_timed_tilt_stop_failure_logs(hass, fake_rf, monkeypatch, caplog):
    """Echec du MY final du tilt temporise : warning."""
    calls = []

    async def boom(command, frame_repeats=3):
        # Le mouvement passe, l'arret final echoue.
        calls.append(command)
        if command == SomfyCommand.STOP:
            raise HomeAssistantError("radio down")

    async def scenario():
        monkeypatch.setattr(cover_module, "_TILT_TIMED_TICK_S", STEP_INTERVAL)
        entity = build_cover(
            hass, device_type="blind", protocol="rts_56bit", tilt=True,
            tilt_time_ms=100,
        )
        await entity.async_added_to_hass()
        monkeypatch.setattr(entity, "_async_send_command", boom)

        await entity._async_tilt_to_target_timed(50)
        assert "Failed to stop tilt" in caplog.text


    asyncio.run(scenario())


def test_step_tilt_zero_delta_is_noop(hass, fake_rf, no_timer):
    """Tilt 80 bits sans ecart : aucune trame."""
    entity = build_cover(
        hass, device_type="blind", protocol="rts_80bit", tilt=True
    )
    entity.async_set_current_tilt_position(50)
    asyncio.run(entity._async_tilt_to_target_step(50))
    assert fake_rf.sent == []


def test_open_close_tilt_shortcuts(hass, fake_rf, monkeypatch):
    """open_tilt/close_tilt deleguent au mecanisme du protocole."""
    async def scenario():
        monkeypatch.setattr(cover_module, "TILT_STEP_INTERVAL_S", STEP_INTERVAL)
        entity = build_cover(
            hass, device_type="blind", protocol="rts_80bit", tilt=True,
            tilt_step_percent=10,
        )
        await entity.async_added_to_hass()
        entity.async_set_current_tilt_position(50)

        await entity.async_open_cover_tilt()
        await entity._tilt_task
        assert entity.current_cover_tilt_position == 100
        await asyncio.sleep(0.05)

        await entity.async_close_cover_tilt()
        await entity._tilt_task
        assert entity.current_cover_tilt_position == 0


    asyncio.run(scenario())


def test_native_my_tracking_edge_cases(hass, no_timer):
    """Suivi natif : sans my_position ou deja en place -> no-op."""
    entity = build_cover(hass, simulate_my=False)
    entity._native_my_tracking()  # my_position None
    assert not entity._position_estimator.is_moving

    entity2 = build_cover(hass, simulate_my=False, my_position=100)
    entity2._native_my_tracking()  # deja a la cible
    assert not entity2._position_estimator.is_moving


def test_rx_short_down_press_moves_down(hass, fake_rf, monkeypatch, no_timer):
    """Appui court DOWN resolu : descente."""
    async def scenario():
        monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0.05)
        monkeypatch.setattr(cover_module, "_PRESS_POLL_S", 0.01)
        entity = build_cover(
            hass, device_type="blind", protocol="rts_56bit", tilt=True,
            my_position=30,
        )
        await entity.async_added_to_hass()
        entity.async_set_current_position(90)

        entity.async_update_from_rx(SomfyCommand.DOWN, 10, "remote", 0, 1)
        await asyncio.sleep(0.2)
        assert entity.is_closing is True
        assert entity._press is None  # resolution terminee


    asyncio.run(scenario())


def test_rx_press_cancelled_by_stop(hass, fake_rf, monkeypatch, no_timer):
    """Un MY pendant une resolution d'appui annule la decision."""
    async def scenario():
        monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0.05)
        monkeypatch.setattr(cover_module, "_PRESS_POLL_S", 0.01)
        entity = build_cover(
            hass, device_type="blind", protocol="rts_56bit", tilt=True,
        )
        await entity.async_added_to_hass()

        entity.async_update_from_rx(SomfyCommand.UP, 10, "remote", 0, 1)
        task = entity._press_task
        assert task is not None
        entity.async_update_from_rx(SomfyCommand.MY, 11, "remote", 0, 1)
        await asyncio.sleep(0.2)
        assert entity.is_closing is None  # decision annulee, rien bouge


    asyncio.run(scenario())


def test_available_follows_transmitter(hass, caplog):
    """L entite suit la disponibilite de l emetteur RF."""
    import logging
    from types import SimpleNamespace

    caplog.set_level(logging.INFO)

    entity = build_cover(hass)
    hass.states.set(
        "radio_frequency.test_radio", SimpleNamespace(state="on")
    )
    assert entity.available is True
    entity._async_transmitter_changed(SimpleNamespace(data={}))
    assert "RF transmitter" not in caplog.text  # premier event: pas de log

    # Emetteur indisponible -> entite indisponible, log unique.
    hass.states.set(
        "radio_frequency.test_radio", SimpleNamespace(state="unavailable")
    )
    assert entity.available is False
    entity._async_transmitter_changed(SimpleNamespace(data={}))
    assert "RF transmitter is unavailable" in caplog.text
    assert caplog.text.count("RF transmitter is unavailable") == 1

    # Retour -> disponible, log unique.
    hass.states.set(
        "radio_frequency.test_radio", SimpleNamespace(state="on")
    )
    assert entity.available is True
    entity._async_transmitter_changed(SimpleNamespace(data={}))
    assert "RF transmitter is available again" in caplog.text

    # Evenement sans changement de disponibilite -> pas de reecriture.
    entity.async_write_ha_state.reset_mock()
    entity._async_transmitter_changed(SimpleNamespace(data={}))
    assert entity.async_write_ha_state.called is False


def test_unavailable_without_transmitter_state(hass):
    """Sans etat d emetteur du tout : indisponible."""
    entity = build_cover(hass)
    assert entity.available is False


def test_stop_cover_tilt_failure_logs(hass, fake_rf, no_timer, monkeypatch, caplog):
    """Echec du STOP pendant un tilt pilote par telecommande : warning."""
    async def boom(command, frame_repeats=3):
        if command == SomfyCommand.STOP:
            raise HomeAssistantError("radio down")

    async def scenario():
        monkeypatch.setattr(cover_module, "_TILT_TIMED_TICK_S", STEP_INTERVAL)
        monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0.05)
        monkeypatch.setattr(cover_module, "_PRESS_POLL_S", 0.01)
        entity = build_cover(
            hass, device_type="blind", protocol="rts_56bit", tilt=True,
            tilt_time_ms=5000,
        )
        await entity.async_added_to_hass()
        entity.async_set_current_tilt_position(100)
        monkeypatch.setattr(entity, "_async_send_command", boom)

        # Tilt declenche par telecommande (suivi RX) vers 0.
        for repeat in range(1, 16):
            entity.async_update_from_rx(
                SomfyCommand.DOWN, 10, "remote", 0, repeat
            )
        await asyncio.sleep(0.2)
        assert entity._tilt_track_task is not None

        await entity.async_stop_cover_tilt()
        assert "Failed to stop tilt" in caplog.text
        assert entity._tilt_track_task is None

    asyncio.run(scenario())


def test_tilt_tracking_superseded_quiet(hass, fake_rf, monkeypatch):
    """Un deuxieme suivi supplante le premier sans erreur."""
    async def scenario():
        monkeypatch.setattr(cover_module, "_TILT_TIMED_TICK_S", STEP_INTERVAL)
        entity = build_cover(
            hass, device_type="blind", protocol="rts_56bit", tilt=True,
            tilt_time_ms=5000,
        )
        await entity.async_added_to_hass()
        entity.async_set_current_tilt_position(0)

        entity._start_tilt_tracking(100)
        first = entity._tilt_track_task
        entity._start_tilt_tracking(100)  # remplace le precedent
        assert entity._tilt_track_task is not first
        first_task = first
        await asyncio.sleep(STEP_INTERVAL * 4)
        assert first_task.done()  # s'est termine proprement (return)

    asyncio.run(scenario())


# =============================================================================
# Groupes : les commandes du groupe deplacent aussi les membres
# =============================================================================
def build_group_with_members(hass, members_config=None, **group_overrides):
    """Un groupe et ses membres, enregistres dans une meme entree."""
    from conftest import make_runtime_data

    entry = FakeConfigEntry(
        data={
            "devices": [],
            "sensors": [],
            "transmitter_id": "radio_frequency.test_radio",
            "enable_rx": True,
        },
        runtime_data=make_runtime_data(),
    )
    hass.data.setdefault("rts_gateway", {})["rolling_codes"] = RollingCodeStore(hass)
    group = SomfyRTSCover(
        hass,
        entry,
        make_device(name="Groupe", address="1500000", is_group=True,
                    **group_overrides),
    )
    prepare_entity(group, "cover.groupe")
    entry.runtime_data.entities["cover.groupe"] = group
    members = []
    for index, overrides in enumerate(
        members_config
        or (
            {},
            {"open_time_ms": 500, "close_time_ms": 500},
        )
    ):
        member = SomfyRTSCover(
            hass,
            entry,
            make_device(
                name=f"Volet {index}",
                address=f"1000000{index}",
                group_addresses=["1500000"],
                **overrides,
            ),
        )
        prepare_entity(member, f"cover.volet_{index}")
        entry.runtime_data.entities[f"cover.volet_{index}"] = member
        members.append(member)
    hass.config_entries.entries.append(entry)
    return group, members


def build_group_graph(hass, configs):
    """Des groupes et membres relies dans une meme entree."""
    from conftest import make_runtime_data

    entry = FakeConfigEntry(
        data={
            "devices": [],
            "sensors": [],
            "transmitter_id": "radio_frequency.test_radio",
            "enable_rx": True,
        },
        runtime_data=make_runtime_data(),
    )
    hass.data.setdefault("rts_gateway", {})["rolling_codes"] = RollingCodeStore(hass)
    entities = {}
    for entity_id, overrides in configs:
        entity = SomfyRTSCover(hass, entry, make_device(**overrides))
        prepare_entity(entity, entity_id)
        entry.runtime_data.entities[entity_id] = entity
        entities[entity_id] = entity
    hass.config_entries.entries.append(entry)
    return entities


def test_nested_group_average_remains_acyclic(hass, caplog):
    """Une imbrication sans cycle conserve la moyenne des feuilles."""
    entities = build_group_graph(
        hass,
        [
            ("cover.root", {"address": "1500000", "is_group": True}),
            (
                "cover.nested",
                {
                    "address": "1500001",
                    "is_group": True,
                    "group_addresses": ["1500000"],
                },
            ),
            (
                "cover.leaf_open",
                {"address": "10000000", "group_addresses": ["1500001"]},
            ),
            (
                "cover.leaf_closed",
                {"address": "10000001", "group_addresses": ["1500001"]},
            ),
        ],
    )
    entities["cover.leaf_open"]._position_estimator.restore(100)
    entities["cover.leaf_closed"]._position_estimator.restore(0)

    assert entities["cover.nested"].current_cover_position == 50
    assert entities["cover.root"].current_cover_position == 50
    assert "Group cycle detected" not in caplog.text


def test_cyclic_group_properties_terminate(hass, caplog):
    """Un cycle deja present ne provoque plus de RecursionError."""
    entities = build_group_graph(
        hass,
        [
            (
                "cover.group_a",
                {
                    "address": "1500000",
                    "is_group": True,
                    "group_addresses": ["1500001"],
                },
            ),
            (
                "cover.group_b",
                {
                    "address": "1500001",
                    "is_group": True,
                    "group_addresses": ["1500000"],
                },
            ),
            ("cover.unrelated", {"address": "10000000"}),
        ],
    )
    first = entities["cover.group_a"]
    second = entities["cover.group_b"]
    first._position_estimator.restore(10)
    second._position_estimator.restore(20)

    for entity in (first, second):
        assert 0 <= entity.current_cover_position <= 100
        assert isinstance(entity.is_closed, bool)
        assert entity.is_closing is None
        assert entity.is_opening is None

    unrelated = entities["cover.unrelated"]
    assert not first._would_create_group_cycle(unrelated)

    visited = {id(first)}
    assert first._current_cover_position(visited) == 10
    assert first._is_closed(visited) is False
    assert first._is_closing(visited) is None
    assert first._is_opening(visited) is None

    assert "Group cycle detected" in caplog.text
    warning_count = caplog.text.count("Group cycle detected")
    assert 0 <= first.current_cover_position <= 100
    assert caplog.text.count("Group cycle detected") == warning_count


def test_group_tick_waits_for_members(hass, fake_rf, no_timer, monkeypatch):
    """Un tick avant la fin du membre le plus lent : le groupe attend."""
    async def scenario():
        group, members = build_group_with_members(hass)
        for member in members:
            member._position_estimator.restore(97)
        group._position_estimator.restore(0)

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        await group.async_close_cover()

        # Membre 0 (1 s) encore en course a +0,3 s : le groupe
        # n'arrete rien et garde son mouvement en cours.
        monkeypatch.setattr(time, "monotonic", lambda: base + 0.3)
        await group._async_movement_tick(None)
        assert group._position_estimator.is_moving is True
        for member in members:
            assert member._shadow_tracking is True

    asyncio.run(scenario())


def test_group_native_my_freezes_without_stop_frame(
    hass, fake_rf, no_timer, no_call_later, monkeypatch
):
    """MY natif du groupe (RX) : les moteurs s'arretent seuls sur leur favori.

    Regression: une fois les membres arrives, le groupe envoyait un STOP
    radio. Or STOP est le bouton MY sur l'air : recu moteur deja arrete,
    il relance le moteur vers sa favorite. Desormais aucun STOP n'est
    emis : le groupe et les membres figent leurs estimations sur leurs
    cibles, et aucun timer d'arret n'est programme.
    """
    async def scenario():
        group, members = build_group_with_members(
            hass, simulate_my=False, my_position=40
        )
        for member in members:
            member._my_position = 40
            member._position_estimator.restore(90)
            member._position_estimator.set_travel_times(1000, 1000)
        group._position_estimator.restore(0)

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0)
        # Trame MY d'une telecommande : suivi natif, sans radio.
        group.async_update_from_rx(SomfyCommand.MY, 500, "remote", 0, 1)
        await group._press_task  # resolution de l'appui (temps gele)
        for member in members:
            assert member._shadow_tracking is True
        assert no_call_later == []  # aucun timer d'arret programme

        # Chaque membre atteint son favori (90 -> 40 en 0,5 s) et se
        # fige tout seul sur sa cible, sans radio.
        monkeypatch.setattr(time, "monotonic", lambda: base + 0.5)
        for member in members:
            await member._async_movement_tick(None)
            assert member.current_cover_position == 40
            assert member._position_estimator.is_moving is False
        assert fake_rf.sent == []

        # Le groupe constate que tous les membres sont arrives : il
        # fige son estimation sur sa cible, toujours sans STOP radio.
        await group._async_movement_tick(None)
        assert group._position_estimator.is_moving is False
        assert group.current_cover_position == 40
        assert fake_rf.sent == []  # zero STOP, zero trame radio

    asyncio.run(scenario())


def test_group_native_my_member_without_favorite(hass, fake_rf, no_timer, monkeypatch):
    """MY natif du groupe : un membre sans favori ne bouge pas."""
    async def scenario():
        group, members = build_group_with_members(
            hass, simulate_my=False, my_position=30
        )
        members[0]._my_position = 30
        members[0]._position_estimator.restore(90)
        members[1]._position_estimator.restore(90)
        group._position_estimator.restore(0)

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0)
        group.async_update_from_rx(SomfyCommand.MY, 500, "remote", 0, 1)
        await group._press_task  # resolution de l'appui (temps gele)
        assert members[0]._shadow_tracking is True
        assert members[1]._shadow_tracking is False
        assert members[1].current_cover_position == 90

    asyncio.run(scenario())


def test_group_tilt_propagates_to_members(hass, fake_rf, no_timer, monkeypatch):
    """Inclinaison du groupe : les membres suivent, s'arretent et se
    realignent avec le groupe."""
    monkeypatch.setattr(cover_module, "_TILT_TIMED_TICK_S", 0.01)

    async def scenario():
        group, members = build_group_with_members(
            hass,
            tilt=True,
            members_config=({"tilt": True}, {"tilt": True}),
        )

        # Le groupe incline : chaque membre suit a son propre rythme.
        await group.async_set_cover_tilt_position(tilt_position=40)
        for member in members:
            assert member._tilt_track is not None

        # Stop : tout est annule, membres compris.
        await group.async_stop_cover_tilt()
        for member in members:
            assert member._tilt_track is None
            assert member._tilt_task is None

        # Realignement : les membres sont poses sur la meme valeur.
        group.async_set_current_tilt_position(25)
        for member in members:
            assert member.current_cover_tilt_position == 25

    asyncio.run(scenario())
def test_group_commands_move_members(hass, fake_rf, no_timer):
    """Ouvrir fermer le groupe : les membres suivent, sans radio propre."""
    async def scenario():
        group, members = build_group_with_members(hass)

        await group.async_open_cover()
        assert group.is_opening
        for member in members:
            assert member.is_opening
        # Une seule trame : l'adresse du groupe.
        assert [f["address"] for f in fake_rf.sent] == [1500000]

        await group.async_stop_cover()
        for member in members:
            assert member.is_opening is None
            assert member._shadow_tracking is False

        await group.async_close_cover()
        for member in members:
            assert member.is_closing
        assert [f["address"] for f in fake_rf.sent] == [
            1500000, 1500000, 1500000,
        ]

    asyncio.run(scenario())


def test_group_set_position_end_stop_uses_group_address(hass, fake_rf, no_timer):
    """set 0/100 sur le groupe : une seule trame sur l'adresse du
    groupe (comme open/close), les membres suivent en miroir. Pas de
    commande individuelle par membre pour une butee."""
    async def scenario():
        group, members = build_group_with_members(hass)
        for m in members:
            m._position_estimator.restore(0)

        await group.async_set_cover_position(position=100)
        assert [(f["address"], f["command"]) for f in fake_rf.sent] == [
            (1500000, "UP")
        ]
        for m in members:
            assert m._shadow_tracking is True
            assert m.is_opening

        fake_rf.sent.clear()
        await group.async_set_cover_position(position=0)
        assert [(f["address"], f["command"]) for f in fake_rf.sent] == [
            (1500000, "DOWN")
        ]

    asyncio.run(scenario())


def test_group_position_commands_each_member(hass, fake_rf, no_timer, monkeypatch):
    """Une cible intermediaire : chaque membre est commande separement.

    Une seule trame sur l'adresse du groupe ne peut pas poser tous les
    moteurs a la meme position intermediaire (ils entendraient le meme
    arret) : le groupe commande chaque membre individuellement, comme
    le CoverGroup natif de HA et ESPSomfyRTS."""
    async def scenario():
        group, members = build_group_with_members(hass)
        # Vitesses egales pour un arret deterministe au tick de securite.
        members[1]._position_estimator.set_travel_times(1000, 1000)

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        await group.async_set_cover_position(position=50)

        # Aucune trame sur l'adresse du groupe : chaque membre a emis
        # sa propre commande de descente sur sa propre adresse.
        assert [f["address"] for f in fake_rf.sent] == [10000000, 10000001]
        # Presses de direction alllegees : une seule repetition,
        # comme une telecommande physique.
        assert [f["repeats"] for f in fake_rf.sent] == [1, 1]
        for member in members:
            assert member.is_closing
            assert member._shadow_tracking is False

        # Chaque membre s'arrete a 50 par son propre chronometrage,
        # avec son propre STOP radio.
        monkeypatch.setattr(time, "monotonic", lambda: base + 0.5)
        for member in members:
            await member._async_movement_tick(None)
            assert member.current_cover_position == 50
            assert member.is_closing is None
        assert [f["command"] for f in fake_rf.sent[-2:]] == ["STOP", "STOP"]
        # Le groupe affiche la moyenne des membres.
        assert group.current_cover_position == 50

    asyncio.run(scenario())


def test_group_position_skips_members_already_at_target(
    hass, fake_rf, no_timer, monkeypatch
):
    """Membre deja a la cible intermediaire : aucune trame pour lui,
    aucun sleep inter-bursts inutile."""
    async def scenario():
        group, members = build_group_with_members(hass)
        members[0]._position_estimator.restore(50)  # deja a 50
        members[1]._position_estimator.restore(100)

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        await group.async_set_cover_position(position=50)
        # Seul le membre 1 (a 100) recoit une commande.
        assert [f["address"] for f in fake_rf.sent] == [10000001]
        assert members[0]._position_estimator.is_moving is False
        assert members[1].is_closing

    asyncio.run(scenario())


def test_group_position_stop_timers_account_for_queued_bursts(
    hass, fake_rf, no_timer, no_call_later, monkeypatch
):
    """Cible intermediaire d'un groupe : le STOP d'un membre s'aligne sur
    les bursts des membres suivants (queue partagee sur l'emetteur) --
    queue_delay_s = somme des slots des membres commandes apres lui."""
    async def scenario():
        travel = {"open_time_ms": 20000, "close_time_ms": 20000}
        group, members = build_group_with_members(
            hass, members_config=[travel, travel, travel]
        )
        # conftest met le gap a 0 : le retablir pour des slots non nuls.
        # Pas de gel de time.monotonic ici : le sleep inter-bursts reel
        # bloquerait la boucle d'events (horloge figee).
        monkeypatch.setattr(cover_module, "GROUP_MEMBER_FRAME_GAP_S", 0.2)
        for m in members:
            m._position_estimator.restore(100)

        # TX_GAP_S non nul pour que les stop slots soient visibles.
        monkeypatch.setattr(rf, "TX_GAP_S", 0.1)
        await group.async_set_cover_position(position=99)

        # 3 membres commandes (ci-dessus), aucun STOP groupe.
        assert [f["address"] for f in fake_rf.sent] == [10000000, 10000001, 10000002]
        # remaining = 0,2 s ; slot direction = 0 + 0,2 s de gap ;
        # stop slot = 0 + TX_GAP_S (0,1 ici). Delais : max(remaining,
        # min_air + queue) avec queue = suffix des slots de direction
        # des membres suivants + prefix des stop slots des precedents :
        # m0: 0.1 + (0.2+0.2) + 0     -> 0.5 ; m1: 0.1 + 0.2 + 0.1 -> 0.4 ;
        # m2: 0.1 + 0 + (0.1+0.1)     -> 0.3.
        delays = [t["delay"] for t in no_call_later]
        assert delays == [pytest.approx(0.5), pytest.approx(0.4), pytest.approx(0.3)]

    asyncio.run(scenario())


def test_movement_tick_superseded_during_send_is_not_snapped(
    hass, fake_rf, no_timer, no_call_later, monkeypatch
):
    """Un nouveau mouvement demarre pendant l'attente du lock TX dans le
    tick de securite : le tick perime ne doit NI rien snaper NI tuer les
    timers du nouveau mouvement (garde de token)."""
    async def scenario():
        entity = build_cover(hass, open_time_ms=20000, close_time_ms=20000)
        await entity.async_added_to_hass()
        entity._position_estimator.restore(100)

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        await entity.async_set_cover_position(position=50)

        async def fake_stop():
            # Nouveau mouvement pendant l'envoi du STOP.
            monkeypatch.setattr(time, "monotonic", lambda: base + 1.0)
            entity._position_estimator.start("up", 100)

        monkeypatch.setattr(entity, "_async_stop_at_target", fake_stop)
        monkeypatch.setattr(time, "monotonic", lambda: base + 20.0)
        await entity._async_movement_tick(None)
        assert entity._position_estimator.is_moving is True
        assert entity._position_estimator.direction == "up"
        assert entity._position_estimator.position != 50  # pas snappe a 50

    asyncio.run(scenario())


def test_stop_timer_fired_after_removal_does_nothing(
    hass, fake_rf, no_timer, no_call_later, monkeypatch
):
    """Timer en vol au moment du retrait de l'entite : aucun STOP radio,
    aucune ecriture d'etat (garde _removed)."""
    async def scenario():
        entity = build_cover(hass, open_time_ms=20000, close_time_ms=20000)
        await entity.async_added_to_hass()
        entity._position_estimator.restore(100)

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        await entity.async_set_cover_position(position=50)

        entity._removed = True
        entity.async_write_ha_state.reset_mock()
        await entity._async_stop_timer_fired(None)
        assert [f["command"] for f in fake_rf.sent] == ["DOWN"]  # pas de STOP
        assert entity.async_write_ha_state.called is False

    asyncio.run(scenario())


def test_movement_tick_after_removal_does_nothing(
    hass, fake_rf, no_timer, no_call_later, monkeypatch
):
    """Tick de securite dispatché puis entite retirée : aucun STOP radio,
    aucune ecriture (garde _removed en entree de tick)."""
    async def scenario():
        entity = build_cover(hass, open_time_ms=20000, close_time_ms=20000)
        await entity.async_added_to_hass()
        entity._position_estimator.restore(100)

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        await entity.async_set_cover_position(position=50)

        entity._removed = True
        entity.async_write_ha_state.reset_mock()
        monkeypatch.setattr(time, "monotonic", lambda: base + 20.0)
        await entity._async_movement_tick(None)
        assert [f["command"] for f in fake_rf.sent] == ["DOWN"]  # pas de STOP
        assert entity.async_write_ha_state.called is False

    asyncio.run(scenario())


def test_open_cover_during_unload_does_not_restart_tracking(
    hass, fake_rf, no_timer, monkeypatch
):
    """Unload pendant l'attente du lock TX dans async_open_cover : le
    handler ne doit ni relancer l'estimateur ni reecrire l'etat."""
    async def scenario():
        entity = build_cover(hass)
        await entity.async_added_to_hass()

        async def fake_transmit(command, frame_repeats, step_size=None):
            entity._removed = True  # le retrait a lieu pendant l'envoi

        monkeypatch.setattr(entity, "_async_transmit", fake_transmit)
        entity.async_write_ha_state.reset_mock()
        await entity.async_open_cover()
        assert entity._position_estimator.is_moving is False
        assert entity.async_write_ha_state.called is False
        assert no_timer == []

    asyncio.run(scenario())


def test_direct_command_clears_shadow_tracking(hass, fake_rf, no_timer):
    """Une commande directe sur un membre en shadow tracking arrete le
    mode miroir (sinon le tick de securite figerait sans radio)."""
    async def scenario():
        _, members = build_group_with_members(hass)
        member = members[0]
        member.async_track_group_movement("down", 50)
        assert member._shadow_tracking is True
        await member.async_open_cover()
        assert member._shadow_tracking is False

    asyncio.run(scenario())


def test_group_close_does_not_freeze_members(hass, fake_rf, no_timer, monkeypatch):
    """Regression : une fermeture du groupe ne fige plus les membres.

    L'estimateur interne du groupe peut etre perime (rest'e a 0 depuis
    une ancienne fermeture) : le tick du groupe atteignait sa cible des
    le premier tick et gelait tous les membres tot dans leur propre
    course, alors que les moteurs faisaient la descente complete
    (incident 2026-10-25 : volets affiches a 93-94 % toute la nuit).
    """
    async def scenario():
        group, members = build_group_with_members(hass)
        # Membres ouverts (~97 %) apres restauration, groupe perime a 0.
        for member in members:
            member._position_estimator.restore(97)
        group._position_estimator.restore(0)

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        await group.async_close_cover()
        # Le groupe repart de la moyenne des membres, pas de son
        # estimation interne perimee.
        assert group._position_estimator.position == 97
        for member in members:
            assert member.is_closing
            assert member._shadow_tracking is True

        # Le groupe termine sa descente : les membres ne sont PAS
        # gels, ils continuent leur propre course (pas de STOP radio
        # pour une butee).
        monkeypatch.setattr(time, "monotonic", lambda: base + 1.5)
        await group._async_movement_tick(None)
        assert group._position_estimator.is_moving is False
        for member in members:
            assert member._shadow_tracking is True
        assert [f["command"] for f in fake_rf.sent] == ["DOWN"]

        # Les membres terminent chacun a leur rythme jusqu'a la butee.
        monkeypatch.setattr(time, "monotonic", lambda: base + 2.0)
        for member in members:
            await member._async_movement_tick(None)
            assert member.current_cover_position == 0
            assert member.is_closed
        assert group.current_cover_position == 0

    asyncio.run(scenario())


def test_group_travel_times_derive_from_members(hass, fake_rf, no_timer):
    """Un groupe n'a pas de temps de course propres : ils viennent des membres."""
    async def scenario():
        group, members = build_group_with_members(
            hass, open_time_ms=1000, close_time_ms=1000
        )
        # Les membres sont plus lents que la config du groupe.
        members[0]._position_estimator.set_travel_times(4000, 4000)
        members[1]._position_estimator.set_travel_times(2000, 3000)
        await group.async_close_cover()
        # Le groupe se cale sur le membre le plus lent : sa course
        # d'estimation et son STOP radio sur cible intermediaire
        # attendent le temps reel des moteurs.
        assert group._position_estimator.open_time_ms == 4000
        assert group._position_estimator.close_time_ms == 4000

    asyncio.run(scenario())


def test_group_native_my_tracks_own_positions(hass, fake_rf, no_timer):
    """MY natif du groupe : chaque membre vise SA position favorite."""
    async def scenario():
        group, members = build_group_with_members(
            hass, simulate_my=False, my_position=30,
        )
        members[0]._my_position = 40
        members[1]._my_position = 70

        await group.async_goto_my_position()
        assert group.is_closing
        assert members[0]._position_estimator.target == 40
        assert members[1]._position_estimator.target == 70
        for member in members:
            assert member.is_closing

    asyncio.run(scenario())


def test_group_native_my_sends_one_my_and_no_stop(
    hass, fake_rf, no_timer, no_call_later, monkeypatch
):
    """MY natif du groupe (TX) : une trame MY, zero STOP.

    Regression: le tick de groupe envoyait un STOP radio (bouton MY)
    une fois tous les membres arrives a leur favorite. Recu moteur
    arrete, ce MY relancait chaque moteur vers sa favorite. Desormais
    le groupe et les membres figent leurs estimations sur leurs
    cibles respectives, sans aucune trame radio supplementaire.
    """
    async def scenario():
        group, members = build_group_with_members(
            hass, simulate_my=False, my_position=30,
        )
        members[0]._my_position = 40
        members[1]._my_position = 70

        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        await group.async_goto_my_position()
        # Une seule trame MY, sur l'adresse du groupe.
        assert [f["command"] for f in fake_rf.sent] == ["MY"]
        assert fake_rf.sent[0]["address"] == 1500000
        assert no_call_later == []  # aucun timer d'arret programme

        # Tout le monde est arrive (le plus lent : le groupe 100 -> 30
        # en 0,7 s) : le tick de groupe fige tout le monde sur les
        # cibles respectives, sans STOP radio.
        monkeypatch.setattr(time, "monotonic", lambda: base + 1.0)
        await group._async_movement_tick(None)
        assert group._position_estimator.is_moving is False
        # Le groupe affiche la moyenne de ses membres (40 et 70) ;
        # son estimateur interne est fige sur sa propre cible (30).
        assert group.current_cover_position == 55
        assert group._position_estimator.position == 30
        assert members[0].current_cover_position == 40
        assert members[1].current_cover_position == 70
        for member in members:
            assert member._position_estimator.is_moving is False
        assert [f["command"] for f in fake_rf.sent] == ["MY"]  # zero STOP

    asyncio.run(scenario())


def test_group_recalibrate_restores_members(hass, fake_rf, no_timer):
    """Le recalage du groupe va a la butee la plus proche et ancre les membres.

    Les sommeils ne sont pas neutralises : l'ancrage est naturel
    (extrapolation jusqu'a la butee), il faut laisser le temps s'ecouler.
    """

    async def scenario():
        group, members = build_group_with_members(hass)

        group.async_recalibrate()
        await group._recal_task  # ~2.3 s (course du groupe de 1000 ms)

        assert group.current_cover_position == 100
        for member in members:
            assert member.current_cover_position == 100
            assert member._shadow_tracking is False

    asyncio.run(scenario())


def test_group_tilt_steps_mirror_members(hass, fake_rf, no_timer, monkeypatch):
    """L'inclinaison du groupe se reflete sur les membres (80 bits)."""
    async def scenario():
        monkeypatch.setattr(cover_module, "TILT_STEP_INTERVAL_S", STEP_INTERVAL)
        group, members = build_group_with_members(
            hass, device_type="blind", protocol="rts_80bit",
            tilt=True, tilt_step_percent=10,
        )
        for member in members:
            member._tilt_supported = True
            member._tilt_timed = False
            member._tilt_step_percent = 25

        await group.async_set_cover_tilt_position(tilt_position=30)
        await asyncio.sleep(0.2)

        assert group.current_cover_tilt_position == 30
        for member in members:
            assert member.current_cover_tilt_position == 30
        # Les trames partent uniquement de l'adresse du groupe.
        assert {f["address"] for f in fake_rf.sent} == {1500000}

    asyncio.run(scenario())


def test_group_realign_propagates(hass, fake_rf, no_timer):
    """Recaler la position du groupe recale aussi les membres."""
    group, members = build_group_with_members(hass)

    group.async_set_current_position(42)
    for member in members:
        assert member.current_cover_position == 42
        assert member._shadow_tracking is False


def test_group_rx_propagates(hass, fake_rf, no_timer):
    """Une trame recue sur l'adresse du groupe deplace les membres."""
    group, members = build_group_with_members(hass)

    group.async_update_from_rx(SomfyCommand.UP, 5, None)
    for member in members:
        assert member.is_opening
        assert member._shadow_tracking is True

    group.async_update_from_rx(SomfyCommand.STOP, 6, None)
    for member in members:
        assert member.is_opening is None


def test_device_model_localized(hass, fake_rf):
    """Le modele du device suit la langue de HA."""
    from types import SimpleNamespace

    entity = build_cover(hass)
    assert entity._attr_device_info["model"] == "Roller shutter"

    hass.config = SimpleNamespace(language="fr")
    entity_fr = build_cover(hass)
    assert entity_fr._attr_device_info["model"] == "Volet roulant"

def test_group_position_averages_members(hass, fake_rf, no_timer, monkeypatch):
    """Un membre bouge seul : la position du groupe suit la moyenne."""
    async def scenario():
        base = 4096.0
        monkeypatch.setattr(time, "monotonic", lambda: base)
        group, members = build_group_with_members(hass)

        # Tous les volets sont fermes, le groupe aussi.
        group.async_set_current_position(0)
        assert group.current_cover_position == 0
        assert group.is_closed

        # Un seul volet s'ouvre totalement : le groupe passe a 50 %.
        group.async_write_ha_state.reset_mock()
        await members[0].async_set_cover_position(position=100)
        monkeypatch.setattr(time, "monotonic", lambda: base + 2.0)
        await members[0]._async_movement_tick(None)
        assert members[0].current_cover_position == 100
        assert group.current_cover_position == 50
        assert group.is_closed is False
        # L'etat du groupe a bien ete rafraichi.
        assert group.async_write_ha_state.called

        # Fermer le groupe ne doit pas etre avale par l'egalite des
        # cibles (l'estimateur du groupe est deja a 0).
        frames = len(fake_rf.sent)
        await group.async_set_cover_position(position=0)
        assert len(fake_rf.sent) == frames + 1
        monkeypatch.setattr(time, "monotonic", lambda: base + 4.0)
        await group._async_movement_tick(None)
        assert group.current_cover_position == 0
        assert group.is_closed

    asyncio.run(scenario())


def test_group_rx_down_and_steps_propagate(hass, fake_rf, no_timer):
    """Trames DOWN / STEP recues sur le groupe se refletent sur les membres."""
    group, members = build_group_with_members(
        hass, device_type="blind", protocol="rts_80bit", tilt=True,
    )
    for member in members:
        member._tilt_supported = True
        member._tilt_timed = False

    group.async_update_from_rx(SomfyCommand.DOWN, 5, None)
    for member in members:
        assert member.is_closing
        assert member._shadow_tracking is True

    group.async_update_from_rx(SomfyCommand.STEP_UP, 6, None, 5)
    assert group.current_cover_tilt_position == 1
    for member in members:
        assert member.current_cover_tilt_position == 1

    group.async_update_from_rx(SomfyCommand.STEP_DOWN, 7, None, 5)
    assert group.current_cover_tilt_position == 0
    for member in members:
        assert member.current_cover_tilt_position == 0

def test_group_rx_step_uses_each_members_configuration(hass, fake_rf, no_timer):
    member_config = {
        "device_type": "blind",
        "protocol": "rts_80bit",
        "tilt": True,
        "tilt_step_percent": 10,
        "step_size": 100,
    }
    group, members = build_group_with_members(
        hass,
        members_config=[dict(member_config), dict(member_config)],
        device_type="blind",
        protocol="rts_80bit",
        tilt=True,
        tilt_step_percent=10,
        step_size=100,
    )

    group.async_update_from_rx(SomfyCommand.STEP_UP, 6, None, 50)
    assert group.current_cover_tilt_position == 5
    for member in members:
        assert member.current_cover_tilt_position == 5


def test_goto_my_position_without_position_raises(hass, fake_rf, no_timer):
    """Regression: no My position configured -> clean validation error,
    no radio frame, no bare TypeError."""
    async def scenario():
        entity = build_cover(hass)  # no my_position configured
        await entity.async_added_to_hass()
        with pytest.raises(ServiceValidationError) as err:
            await entity.async_goto_my_position()
        assert err.value.translation_key == "my_position_not_set"
        assert fake_rf.sent == []

    asyncio.run(scenario())

def test_goto_my_position_is_idempotent(hass, fake_rf, no_timer):
    """Regression: apres un arret sur la cible My, l'estimation est calee
    sur la cible. Un nouvel appui ne doit pas inverser la direction."""
    async def scenario():
        entity = build_cover(
            hass, my_position=40, open_time_ms=20000, close_time_ms=20000
        )
        await entity.async_added_to_hass()

        for _ in range(3):
            await entity.async_goto_my_position()
            est = entity._position_estimator
            # Ticks jusqu'a l'arret du mouvement.
            for _ in range(60):
                if not est.is_moving:
                    break
                est._started_at -= 1.0
                await entity._async_movement_tick(None)
            assert entity.current_cover_position == 40

        # Un seul mouvement radio : les appuis suivants sont des no-ops.
        assert [f["command"] for f in fake_rf.sent] == ["DOWN", "STOP"]

    asyncio.run(scenario())


def test_physical_my_press_tracks_native_favorite(hass, fake_rf, no_timer, monkeypatch):
    """Regression: appui MY sur une telecommande physique (bouton 0x1) :
    un volet en mode natif (simulate_my desactive) démarre le suivi vers
    sa position favorite au lieu de geler l'estimation."""
    async def scenario():
        from homeassistant.components.radio_frequency import (
            RadioFrequencyReceivedSignal,
        )

        from custom_components.rts_gateway.protocols import build_command
        from custom_components.rts_gateway.rx_handler import SomfyRTSRxHandler

        monkeypatch.setattr(cover_module, "TILT_PRESS_END_S", 0.05)
        monkeypatch.setattr(cover_module, "_PRESS_POLL_S", 0.01)
        entity = build_cover(
            hass, my_position=30, simulate_my=False,
            linked_remote_addresses=["00500002"],
        )
        entity._entry.runtime_data.entities["cover.test"] = entity
        hass.config_entries.entries.append(entity._entry)
        handler = SomfyRTSRxHandler(hass)
        handler.async_setup()

        assert entity.current_cover_position == 100
        timings = build_command(500002, SomfyCommand.MY, 7, frame_repeats=1).get_raw_timings()  # "00500002" is decimal
        handler._handle_signal("gw", RadioFrequencyReceivedSignal(timings=timings))
        await entity._press_task  # resolution de l'appui
        # La trame est un MY : suivi vers la favorite 30, pas un gel.
        assert entity.is_closing is True
        assert entity._position_estimator.target == 30

    asyncio.run(scenario())

