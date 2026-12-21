"""Tests for the RX handler."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from conftest import make_runtime_data
from fakes import FakeConfigEntry
from homeassistant.components.radio_frequency import RadioFrequencyReceivedSignal

from custom_components.rts_gateway.const import (
    DOMAIN,
    TX_LOOPBACK_MARGIN_S,
    SomfyCommand,
)
from custom_components.rts_gateway.protocols import build_80bit_timings
from custom_components.rts_gateway.protocols import rts as rts_proto
from custom_components.rts_gateway.rx_handler import SomfyRTSRxHandler


def make_entity(address_int=1000, linked=()):
    return SimpleNamespace(
        _address_int=address_int,
        linked_remote_addresses_int=list(linked),
        async_update_from_rx=MagicMock(),
        async_update_sensor_state=MagicMock(),
    )


def make_sensor(address_int=3000):
    return SimpleNamespace(
        _address_int=address_int,
        async_update_from_rx=MagicMock(),
    )


def make_handler(hass, entities=(), sensors=()):
    entry = FakeConfigEntry(
        data={"devices": [], "sensors": []},
        runtime_data=make_runtime_data(
            entities={f"e{i}": e for i, e in enumerate(entities)},
            sensors={(s._address_int, f"k{i}"): s for i, s in enumerate(sensors)},
        ),
    )
    hass.config_entries.entries.append(entry)
    hass.data[DOMAIN] = {"rolling_codes": object()}
    return SomfyRTSRxHandler(hass)


def encode56(address, control, rolling_code):
    """Encode a raw 56-bit RTS frame with an arbitrary control nibble."""
    plain = bytearray(7)
    plain[0] = 0xA7
    plain[1] = (control & 0xF) << 4
    plain[2] = (rolling_code >> 8) & 0xFF
    plain[3] = rolling_code & 0xFF
    plain[4] = (address >> 16) & 0xFF
    plain[5] = (address >> 8) & 0xFF
    plain[6] = address & 0xFF
    frame = rts_proto._build_frame_from_bytes(plain)
    timings: list[int] = []

    def add(us):
        if timings and (us > 0) == (timings[-1] > 0):
            timings[-1] += us
        else:
            timings.append(us)

    add(rts_proto.WAKEUP_MARK_US)
    add(-rts_proto.WAKEUP_SPACE_US)
    for _ in range(2):
        add(rts_proto.HW_SYNC_US)
        add(-rts_proto.HW_SYNC_US)
    add(rts_proto.SW_SYNC_MARK_US)
    add(-rts_proto.SW_SYNC_SPACE_US)
    for b in range(56):
        if (frame[b // 8] >> (7 - b % 8)) & 1:
            add(-rts_proto.HALF_BIT_US)
            add(rts_proto.HALF_BIT_US)
        else:
            add(rts_proto.HALF_BIT_US)
            add(-rts_proto.HALF_BIT_US)
    add(-rts_proto.INTER_FRAME_GAP_US)
    return timings


def fire(handler, *, address, command, rolling_code, device="gw", step=0, bits=56):
    """Deliver one RTS frame to the handler as a raw RF signal."""
    if bits == 80:
        timings = build_80bit_timings(
            address, SomfyCommand.STEP_UP, rolling_code, step_size=step, frame_repeats=1
        )
    else:
        timings = encode56(address, command, rolling_code)
    handler._handle_signal(device, RadioFrequencyReceivedSignal(timings=timings))


def test_setup_and_cleanup_subscribes_receivers(hass, fake_rf):
    handler = SomfyRTSRxHandler(hass)
    handler.async_setup()

    assert "radio_frequency.test_radio_rx" in fake_rf.subscriptions
    handler.async_cleanup()

    assert not fake_rf.subscriptions.get("radio_frequency.test_radio_rx")


def test_receiver_appearing_later_gets_subscribed(hass, fake_rf):
    """Regression: a gateway connecting after HA must not be missed."""
    fake_rf.receivers = []  # no receiver at setup time
    handler = SomfyRTSRxHandler(hass)
    handler.async_setup()
    assert fake_rf.subscriptions == {}

    # The gateway connects later: its receiver entity is created.
    fake_rf.receivers = ["radio_frequency.late_rx"]
    handler._handle_registry_updated(SimpleNamespace(data={"action": "create"}))
    assert "radio_frequency.late_rx" in fake_rf.subscriptions

    # Re-scanning does not duplicate the subscription.
    handler._handle_registry_updated(SimpleNamespace(data={"action": "update"}))
    assert len(fake_rf.subscriptions["radio_frequency.late_rx"]) == 1

    # A vanished receiver is unsubscribed.
    fake_rf.receivers = []
    handler._handle_registry_updated(SimpleNamespace(data={"action": "remove"}))
    assert not fake_rf.subscriptions.get("radio_frequency.late_rx")


def test_receiver_recreated_by_reload_gets_resubscribed(hass, fake_rf, no_rx_trackers):
    """ESPHome entry reload: same entity_id, new entity object, no registry event."""
    handler = SomfyRTSRxHandler(hass)
    handler.async_setup()
    assert "radio_frequency.test_radio_rx" in fake_rf.subscriptions
    assert no_rx_trackers.state_tracks[-1][0] == ["radio_frequency.test_radio_rx"]

    # The old entity object is destroyed (its callback set with it)...
    fake_rf.subscriptions.clear()
    # ...and the recreated entity writes its state: the handler resubscribes.
    _, action = no_rx_trackers.state_tracks[-1]
    action(
        SimpleNamespace(
            data={
                "entity_id": "radio_frequency.test_radio_rx",
                "new_state": SimpleNamespace(state="2026-12-03T00:00:00.000+00:00"),
            }
        )
    )
    assert "radio_frequency.test_radio_rx" in fake_rf.subscriptions
    assert len(fake_rf.subscriptions["radio_frequency.test_radio_rx"]) == 1


def test_resync_interval_fires(hass, fake_rf, no_rx_trackers):
    """The periodic safety net re-syncs subscriptions."""
    fake_rf.receivers = []
    handler = SomfyRTSRxHandler(hass)
    handler.async_setup()
    assert fake_rf.subscriptions == {}

    fake_rf.receivers = ["radio_frequency.late_rx"]
    no_rx_trackers.intervals[-1](None)
    assert "radio_frequency.late_rx" in fake_rf.subscriptions


def test_dispatch_matches_own_address(hass):
    entity = make_entity(address_int=1000)
    handler = make_handler(hass, entities=[entity])
    fire(handler, address=1000, command=2, rolling_code=5)
    entity.async_update_from_rx.assert_called_once_with(
        SomfyCommand.UP, 5, "gw", 0, 1
    )


def test_dispatch_matches_linked_remote(hass):
    entity = make_entity(address_int=1000, linked=[2000])
    other = make_entity(address_int=3000)
    handler = make_handler(hass, entities=[entity, other])
    fire(handler, address=2000, command=4, rolling_code=6)
    entity.async_update_from_rx.assert_called_once_with(
        SomfyCommand.DOWN, 6, "gw", 0, 1
    )
    other.async_update_from_rx.assert_not_called()


def test_unlinked_address_is_not_forwarded(hass):
    entity = make_entity(address_int=1000)
    handler = make_handler(hass, entities=[entity])
    fire(handler, address=9999, command=2, rolling_code=5)
    entity.async_update_from_rx.assert_not_called()


def test_loopback_of_own_transmissions_is_ignored(hass):
    entity = make_entity(address_int=1000)
    handler = make_handler(hass, entities=[entity])
    recent_tx = hass.data[DOMAIN].setdefault("recent_tx", {})
    recent_tx[(1000, 5)] = time.monotonic() + TX_LOOPBACK_MARGIN_S

    fire(handler, address=1000, command=2, rolling_code=5)
    entity.async_update_from_rx.assert_not_called()

    # The same (address, code) received after the loopback window passes.
    recent_tx[(1000, 5)] = time.monotonic() - 1  # deadline passee
    fire(handler, address=1000, command=2, rolling_code=5)
    entity.async_update_from_rx.assert_called_once()


def test_duplicates_are_forwarded_with_their_count(hass):
    """Les repetitions servent a la detection d'appui long : l'evenement
    n'est emis qu'une fois mais les entites voient chaque trame."""
    entity = make_entity(address_int=1000)
    handler = make_handler(hass, entities=[entity])
    fire(handler, address=1000, command=2, rolling_code=5)
    fire(handler, address=1000, command=2, rolling_code=5)
    fire(handler, address=1000, command=2, rolling_code=5)
    assert entity.async_update_from_rx.call_count == 3
    assert entity.async_update_from_rx.call_args_list[-1] == ((
        SomfyCommand.UP, 5, "gw", 0, 3),)
    # A different rolling code (new press) restarts the count.
    fire(handler, address=1000, command=2, rolling_code=6)
    assert entity.async_update_from_rx.call_args_list[-1] == ((
        SomfyCommand.UP, 6, "gw", 0, 1),)


def test_repeated_frames_produce_one_logical_action(hass):
    """Bout en bout : trois trames RF identiques ne basculent qu'une fois.

    Le handler forward chaque repetition avec son compteur (pour la
    detection d'appui long), mais l'entite ne doit appliquer qu'une
    action par presse ; un nouveau rolling code en produit une seconde.
    """
    from test_switch import build_switch

    entity = build_switch(hass, toggle_command="UP")
    handler = make_handler(hass, entities=[entity])

    # Deux trames identiques sur l'air (meme rolling code) : un toggle.
    # Avant le correctif, un nombre pair de repetitions annulait le
    # toggle et l'etat revenait a sa valeur initiale.
    for _ in range(2):
        fire(handler, address=12345678, command=2, rolling_code=5)
    assert entity.is_on is True

    # D'autres repetitions de la meme presse : toujours un seul toggle.
    for _ in range(3):
        fire(handler, address=12345678, command=2, rolling_code=5)
    assert entity.is_on is True

    # Nouveau rolling code : nouvel appui, second toggle.
    fire(handler, address=12345678, command=2, rolling_code=6)
    assert entity.is_on is False

    # Un evenement rts_gateway_frame par presse, pas par trame.
    from custom_components.rts_gateway.const import EVENT_FRAME

    events = [e for e in hass.bus.events if e["type"] == EVENT_FRAME]
    assert len(events) == 2


def test_sensor_frames_update_covers_and_binary_sensors(hass):
    cover = make_entity(address_int=1000, linked=[3000])
    sensor = make_sensor(address_int=3000)
    handler = make_handler(hass, entities=[cover], sensors=[sensor])
    # Sensor command nibble is 0xE = 14; rolling_code field holds the payload.
    fire(handler, address=3000, command=14, rolling_code=0x03)
    cover.async_update_sensor_state.assert_called_once_with(0x03, "gw")
    sensor.async_update_from_rx.assert_called_once_with(0x03, "gw")
    cover.async_update_from_rx.assert_not_called()


def test_unmapped_command_is_forwarded_as_none(hass):
    entity = make_entity(address_int=1000)
    handler = make_handler(hass, entities=[entity])
    # 0xF is not mapped (RTW/RTV frames): the entity still learns about
    # the press, with command None.
    fire(handler, address=1000, command=15, rolling_code=5)
    entity.async_update_from_rx.assert_called_once_with(None, 5, "gw", 0, 1)


def test_step_is_forwarded(hass):
    entity = make_entity(address_int=1000)
    handler = make_handler(hass, entities=[entity])
    # 0x8B (139) is the 80-bit Step Up command byte.
    fire(handler, address=1000, command=139, rolling_code=5, step=77, bits=80)
    entity.async_update_from_rx.assert_called_once_with(
        SomfyCommand.STEP_UP, 5, "gw", 77, 1
    )


def test_invalid_timings_are_ignored(hass):
    entity = make_entity(address_int=1000)
    handler = make_handler(hass, entities=[entity])

    handler._handle_signal("gw", RadioFrequencyReceivedSignal(timings=[100, -100] * 60))
    handler._handle_signal("gw", RadioFrequencyReceivedSignal(timings=[]))
    entity.async_update_from_rx.assert_not_called()


# =============================================================================
# Evenements rts_gateway_frame
# =============================================================================
def test_frame_event_fired_for_remote(hass):
    from custom_components.rts_gateway.const import EVENT_FRAME

    entity = make_entity(address_int=1000)
    handler = make_handler(hass, entities=[entity])
    fire(handler, address=1000, command=2, rolling_code=5)

    events = [e for e in hass.bus.events if e["type"] == EVENT_FRAME]
    assert len(events) == 1
    data = events[0]["data"]
    assert data["address"] == 1000
    assert data["command"] == "UP"
    assert data["command_code"] == 2
    assert data["rolling_code"] == 5
    assert data["source"] == "remote"
    assert data["bits"] == 56


def test_frame_event_fired_once_per_press(hass):
    from custom_components.rts_gateway.const import EVENT_FRAME

    entity = make_entity(address_int=1000)
    handler = make_handler(hass, entities=[entity])
    fire(handler, address=1000, command=2, rolling_code=5)
    fire(handler, address=1000, command=2, rolling_code=5)  # repetition air

    events = [e for e in hass.bus.events if e["type"] == EVENT_FRAME]
    assert len(events) == 1


def test_long_press_spanning_ttl_fires_one_event_and_keeps_count(hass, monkeypatch):
    """Regression: a press whose frames span more than RX_DUPLICATE_TTL
    on air (long PROG/SETMY presses) must not be re-counted as a new
    press: one event, and the repeat count keeps growing."""
    from custom_components.rts_gateway.const import EVENT_FRAME, RX_DUPLICATE_TTL

    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    entity = make_entity(address_int=1000)
    handler = make_handler(hass, entities=[entity])
    for _ in range(6):
        fire(handler, address=1000, command=2, rolling_code=5)
        now[0] += RX_DUPLICATE_TTL / 2 + 0.1  # frames ~0.85 s apart, ~5 s total

    events = [e for e in hass.bus.events if e["type"] == EVENT_FRAME]
    assert len(events) == 1
    assert entity.async_update_from_rx.call_args_list[-1] == ((
        SomfyCommand.UP, 5, "gw", 0, 6),)


def test_frame_event_gateway_loopback(hass):
    from custom_components.rts_gateway.const import EVENT_FRAME

    entity = make_entity(address_int=1000)
    handler = make_handler(hass, entities=[entity])
    recent_tx = hass.data[DOMAIN].setdefault("recent_tx", {})
    recent_tx[(1000, 5)] = time.monotonic() + TX_LOOPBACK_MARGIN_S

    fire(handler, address=1000, command=2, rolling_code=5)
    events = [e for e in hass.bus.events if e["type"] == EVENT_FRAME]
    assert len(events) == 1
    assert events[0]["data"]["source"] == "gateway"
    # Pas de mise a jour d'entite pour le loopback.
    entity.async_update_from_rx.assert_not_called()


def test_frame_event_unknown_address(hass):
    from custom_components.rts_gateway.const import EVENT_FRAME

    handler = make_handler(hass, entities=[])
    fire(handler, address=999999, command=8, rolling_code=1)
    events = [e for e in hass.bus.events if e["type"] == EVENT_FRAME]
    assert len(events) == 1
    assert events[0]["data"]["command"] == "PROG"


def test_frame_event_carries_bits_and_step(hass):
    from custom_components.rts_gateway.const import EVENT_FRAME

    handler = make_handler(hass, entities=[])
    fire(handler, address=1000, command=139, rolling_code=7, step=42, bits=80)
    events = [e for e in hass.bus.events if e["type"] == EVENT_FRAME]
    assert events[0]["data"]["bits"] == 80
    assert events[0]["data"]["step"] == 42
    assert events[0]["data"]["command"] == "STEP_UP"
    assert events[0]["data"]["command_code"] == 139  # 0x8B, as the C++ decoder reported


# =============================================================================
# Registre des adresses recentes (detection UI)
# =============================================================================
def test_recent_addresses_tracks_remotes(hass):
    handler = make_handler(hass, entities=[])
    fire(handler, address=7611744, command=2, rolling_code=1)
    fire(handler, address=3502923, command=8, rolling_code=2)

    recent = handler.recent_addresses()
    addresses = [item["address"] for item in recent]
    assert sorted(addresses) == [3502923, 7611744]
    # Chaque entree porte la derniere commande et un age court.
    by_addr = {item["address"]: item for item in recent}
    assert by_addr[7611744]["command"] == "UP"
    assert by_addr[3502923]["command"] == "PROG"
    assert all(item["age"] < 5 for item in recent)


def test_recent_addresses_excludes_gateway_loopback(hass):
    handler = make_handler(hass, entities=[])
    recent_tx = hass.data[DOMAIN].setdefault("recent_tx", {})
    recent_tx[(1234567, 1)] = time.monotonic() + TX_LOOPBACK_MARGIN_S
    fire(handler, address=1234567, command=2, rolling_code=1)

    assert handler.recent_addresses() == []


def test_recent_addresses_prunes_old_entries(hass):
    handler = make_handler(hass, entities=[])
    fire(handler, address=7611744, command=2, rolling_code=1)
    # Faire vieillir l'entree au-dela de la fenetre de detection.
    now = time.monotonic()
    handler._seen[7611744]["time"] = now - 300.0
    assert handler.recent_addresses() == []
    assert 7611744 not in handler._seen  # epuree


def test_dispatch_skips_entry_without_runtime(hass):
    """Une entree dechargeee (runtime_data absent) est ignoree."""
    entity = make_entity(address_int=1000)
    handler = make_handler(hass, entities=[entity])
    # Une seconde entree sans runtime_data.
    ghost = FakeConfigEntry(data={"devices": [], "sensors": []})
    hass.config_entries.entries.append(ghost)

    fire(handler, address=1000, command=2, rolling_code=5)
    entity.async_update_from_rx.assert_called_once()


def test_duplicate_maps_are_pruned(hass):
    """Au-dela de 256 touches, les cartes de deduplication sont elaguees."""
    entity = make_entity(address_int=1000)
    handler = make_handler(hass, entities=[entity])

    # Injecte 260 touches perimes (hors TTL) directement.
    stale = time.monotonic() - 100
    for code in range(260):
        handler._last_frames[(1000 + code, 5)] = stale
    handler._press_counts[(1000, 5)] = 42

    # Une nouvelle trame declenche l'elagage.
    fire(handler, address=1000, command=2, rolling_code=7)
    assert len(handler._last_frames) <= 2
    assert (1000, 5) not in handler._press_counts
    entity.async_update_from_rx.assert_called()


def test_frame_event_gateway_loopback_fired_once_per_press(hass):
    """Regression: repeated loopback frames fire a single gateway event."""
    from custom_components.rts_gateway.const import EVENT_FRAME

    entity = make_entity(address_int=1000)
    handler = make_handler(hass, entities=[entity])
    recent_tx = hass.data[DOMAIN].setdefault("recent_tx", {})
    recent_tx[(1000, 5)] = time.monotonic() + TX_LOOPBACK_MARGIN_S

    fire(handler, address=1000, command=2, rolling_code=5)
    fire(handler, address=1000, command=2, rolling_code=5)
    fire(handler, address=1000, command=2, rolling_code=5)

    events = [e for e in hass.bus.events if e["type"] == EVENT_FRAME]
    assert len(events) == 1
    assert events[0]["data"]["source"] == "gateway"
    entity.async_update_from_rx.assert_not_called()




def test_my_button_decodes_as_my(hass):
    """Regression: the MY/STOP button (0x1) decodes as MY, not STOP, so a
    physical remote MY press can drive the native favorite tracking."""
    entity = make_entity(address_int=1000)
    handler = make_handler(hass, entities=[entity])
    fire(handler, address=1000, command=1, rolling_code=5)
    entity.async_update_from_rx.assert_called_once_with(
        SomfyCommand.MY, 5, "gw", 0, 1
    )
