"""Tests for the link/unlink remote services."""

from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from conftest import make_runtime_data
from fakes import (
    FakeConfigEntry,
    make_device,
    make_sensor_config,
    persisted_entry_data,
    prepare_entity,
    restart_cover,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.rts_gateway import rf
from custom_components.rts_gateway.binary_sensor import (
    KIND_SUN,
    KIND_WIND,
    SomfyRTSSensor,
)
from custom_components.rts_gateway.const import (
    DOMAIN,
    PROG_MODE_REPEATS,
    SERVICE_ADD_TO_GROUP,
    SERVICE_ENTER_PROGRAMMING_MODE,
    SERVICE_GOTO_MY_POSITION,
    SERVICE_LINK_REMOTE,
    SERVICE_MEMORIZE_MY_POSITION,
    SERVICE_RECALIBRATE,
    SERVICE_REMOVE_FROM_GROUP,
    SERVICE_SEND_COMMAND,
    SERVICE_SEND_PROG,
    SERVICE_SEND_SENSOR_STATE,
    SERVICE_SEND_STEP_COMMAND,
    SERVICE_SET_MY_POSITION,
    SERVICE_SET_POSITION,
    SERVICE_SET_TILT_POSITION,
    SERVICE_UNLINK_REMOTE,
)
from custom_components.rts_gateway.cover import SomfyRTSCover
from custom_components.rts_gateway.rolling_code import RollingCodeStore
from custom_components.rts_gateway.services import (
    async_setup_services,
    async_unload_services,
)


def setup_env(hass, linked=()):
    device = {
        "name": "Volet",
        "address": "10000001",
        "device_type": "roller_shutter",
        "linked_remote_addresses": list(linked),
    }
    entry = FakeConfigEntry(data={"devices": [device], "sensors": []})
    hass.config_entries.entries.append(entry)
    entity = SimpleNamespace(
        _entry=entry,
        _address="10000001",
        entity_id="cover.volet",
        async_update_linked_remotes=MagicMock(),
    )
    entry.runtime_data = make_runtime_data(
        entities={entity.entity_id: entity}
    )
    return entry, entity


def build_sensor_env(hass):
    """Build a declared virtual sensor and its two registered entities."""
    config = make_sensor_config(address="12000000")
    entry = FakeConfigEntry(
        data={"devices": [], "sensors": [config]},
        runtime_data=make_runtime_data(),
    )
    hass.config_entries.entries.append(entry)
    hass.data.setdefault(DOMAIN, {})["rolling_codes"] = RollingCodeStore(hass)
    wind = SomfyRTSSensor(hass, entry, config, KIND_WIND)
    sun = SomfyRTSSensor(hass, entry, config, KIND_SUN)
    prepare_entity(wind, "binary_sensor.virtual_wind")
    prepare_entity(sun, "binary_sensor.virtual_sun")
    entry.runtime_data.sensors[(wind._address_int, KIND_WIND)] = wind
    entry.runtime_data.sensors[(sun._address_int, KIND_SUN)] = sun
    return entry, wind, sun


def call(hass, service, data):
    handler = hass.services.registered[(DOMAIN, service)][0]
    asyncio.run(handler(SimpleNamespace(data=data)))


def test_setup_and_unload_services(hass):
    asyncio.run(async_setup_services(hass))
    assert (DOMAIN, SERVICE_LINK_REMOTE) in hass.services.registered
    assert (DOMAIN, SERVICE_UNLINK_REMOTE) in hass.services.registered

    asyncio.run(async_unload_services(hass))
    assert not hass.services.registered


def test_link_remote_persists_and_updates_entity(hass):
    asyncio.run(async_setup_services(hass))
    entry, entity = setup_env(hass)

    call(hass, SERVICE_LINK_REMOTE, {"entity_id": "cover.volet", "remote_address": "00500002"})

    device = entry.data["devices"][0]
    assert device["linked_remote_addresses"] == ["00500002"]
    entity.async_update_linked_remotes.assert_called_once_with(["00500002"])
    assert hass.config_entries.updated  # entry data persisted


def test_link_remote_rejects_duplicate(hass):
    asyncio.run(async_setup_services(hass))
    entry, entity = setup_env(hass, linked=["00500002"])

    with pytest.raises(ServiceValidationError) as err:
        call(hass, SERVICE_LINK_REMOTE, {"entity_id": "cover.volet", "remote_address": "00500002"})
    assert err.value.translation_key == "address_already_linked"
    assert entry.data["devices"][0]["linked_remote_addresses"] == ["00500002"]
    entity.async_update_linked_remotes.assert_not_called()


def test_link_remote_rejects_invalid_address(hass):
    asyncio.run(async_setup_services(hass))
    setup_env(hass)

    with pytest.raises(ServiceValidationError) as err:
        call(hass, SERVICE_LINK_REMOTE, {"entity_id": "cover.volet", "remote_address": "123"})
    assert err.value.translation_key == "invalid_address"


def test_link_remote_rejects_unknown_entity(hass):
    asyncio.run(async_setup_services(hass))
    setup_env(hass)

    with pytest.raises(ServiceValidationError) as err:
        call(hass, SERVICE_LINK_REMOTE, {"entity_id": "cover.autre", "remote_address": "00500002"})
    assert err.value.translation_key == "entity_not_found"


def test_unlink_remote(hass):
    asyncio.run(async_setup_services(hass))
    entry, entity = setup_env(hass, linked=["00500002"])

    call(hass, SERVICE_UNLINK_REMOTE, {"entity_id": "cover.volet", "remote_address": "00500002"})
    assert entry.data["devices"][0]["linked_remote_addresses"] == []
    entity.async_update_linked_remotes.assert_called_once_with([])


def test_unlink_remote_rejects_unknown_address(hass):
    asyncio.run(async_setup_services(hass))
    setup_env(hass, linked=["00500002"])

    with pytest.raises(ServiceValidationError) as err:
        call(hass, SERVICE_UNLINK_REMOTE, {"entity_id": "cover.volet", "remote_address": "03000003"})
    assert err.value.translation_key == "address_not_linked"


def test_send_sensor_state_service(hass, fake_rf, fake_store):
    asyncio.run(async_setup_services(hass))
    _, wind, sun = build_sensor_env(hass)

    call_service(hass, SERVICE_SEND_SENSOR_STATE, {
        "entity_id": "binary_sensor.virtual_wind",
        "wind": True,
        "sun": False,
        "repeat": 2,
    })

    assert len(fake_rf.sent) == 1
    sent = fake_rf.sent[0]
    assert sent["address"] == 12000000
    assert sent["command"] == "SENSOR"
    assert sent["rolling_code"] == 0x01
    assert sent["repeats"] == 2
    assert fake_store._bank == {}
    assert wind.is_on is True
    assert sun.is_on is False
    assert wind.extra_state_attributes["last_tx_payload"] == 0x01
    assert sun.extra_state_attributes["last_tx_payload"] == 0x01


def test_send_sensor_state_rejects_unknown_entity(hass, fake_rf):
    asyncio.run(async_setup_services(hass))
    build_sensor_env(hass)
    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_SEND_SENSOR_STATE, {
            "entity_id": "binary_sensor.missing",
            "wind": True,
            "sun": False,
        })
    assert err.value.translation_key == "entity_not_found"
    assert fake_rf.sent == []


def test_link_remote_allows_declared_sensor_but_not_device_collision(hass):
    asyncio.run(async_setup_services(hass))
    entry, entity = setup_env(hass)
    entry.data["sensors"] = [make_sensor_config(address="00500002")]

    call_service(hass, SERVICE_LINK_REMOTE, {
        "entity_id": "cover.volet", "remote_address": "00500002",
    })
    assert entry.data["devices"][0]["linked_remote_addresses"] == ["00500002"]
    entity.async_update_linked_remotes.assert_called_once_with(["00500002"])

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_LINK_REMOTE, {
            "entity_id": "cover.volet", "remote_address": "10000001",
        })
    assert err.value.translation_key == "address_in_use"


def test_services_work_for_switch_and_light_entities(hass):
    """Regression: the services must not be cover-only."""
    asyncio.run(async_setup_services(hass))
    entry, _ = setup_env(hass, linked=["00500002"])

    # A switch entity with the same shape as a real SomfyRTSSwitch.
    switch = SimpleNamespace(
        _entry=entry,
        _address="10000001",
        entity_id="switch.prise",
        async_update_linked_remotes=MagicMock(),
    )
    entry.runtime_data.entities["switch.prise"] = switch

    call(hass, SERVICE_LINK_REMOTE, {"entity_id": "switch.prise", "remote_address": "04000004"})
    switch.async_update_linked_remotes.assert_called_once_with(["00500002", "04000004"])
    assert entry.data["devices"][0]["linked_remote_addresses"] == ["00500002", "04000004"]


# =============================================================================
# Services cover : favorite, recalage, commandes brutes
# =============================================================================
def build_real_cover(hass, **overrides):
    """A real SomfyRTSCover wired like in production."""
    device = make_device(**overrides)
    entry = FakeConfigEntry(
        data={
            "devices": [device],
            "sensors": [],
            "transmitter_id": "radio_frequency.test_radio",
            "enable_rx": True,
        }
    )
    hass.config_entries.entries.append(entry)
    hass.data.setdefault(DOMAIN, {})["rolling_codes"] = RollingCodeStore(hass)
    entry.runtime_data = make_runtime_data()
    entity = SomfyRTSCover(hass, entry, device)
    prepare_entity(entity, "cover.test")
    entry.runtime_data.entities["cover.test"] = entity
    return entry, entity


def call_service(hass, service, data):
    handler = hass.services.registered[(DOMAIN, service)][0]
    asyncio.run(handler(SimpleNamespace(data=data)))


def test_set_my_position_persists(hass):
    asyncio.run(async_setup_services(hass))
    entry, entity = build_real_cover(hass)

    call_service(hass, SERVICE_SET_MY_POSITION, {
        "entity_id": "cover.test", "position": 35,
    })
    assert entity._my_position == 35
    assert entry.data["devices"][0]["my_position"] == 35


def test_set_my_position_native_is_pure_config(hass, fake_rf, no_timer):
    """En mode natif aussi, le service ne fait qu'enregistrer."""
    asyncio.run(async_setup_services(hass))
    _, entity = build_real_cover(hass, simulate_my=False)

    call_service(hass, SERVICE_SET_MY_POSITION, {
        "entity_id": "cover.test", "position": 35,
    })
    assert fake_rf.sent == []  # aucune trame
    assert entity._my_position == 35
    assert entity._entry.data["devices"][0]["my_position"] == 35


def test_set_my_position_native_accepts_any_value(hass, fake_rf, no_timer):
    """En mode natif, on peut saisir librement la valeur supposee."""
    asyncio.run(async_setup_services(hass))
    _, entity = build_real_cover(hass, simulate_my=False)
    entity.async_set_current_position(80)  # position courante sans rapport

    call_service(hass, SERVICE_SET_MY_POSITION, {
        "entity_id": "cover.test", "position": 35,
    })
    assert fake_rf.sent == []
    assert entity._my_position == 35  # enregistre, meme loin de 80


def test_set_my_position_simulated_sends_nothing(hass, fake_rf, no_timer):
    """MY simule (defaut) : simple enregistrement, pas de trame."""
    asyncio.run(async_setup_services(hass))
    build_real_cover(hass)

    call_service(hass, SERVICE_SET_MY_POSITION, {
        "entity_id": "cover.test", "position": 35,
    })
    assert fake_rf.sent == []


def test_set_my_position_rejects_one_button_without_persisting(hass, fake_rf):
    """A legacy favorite value must not be changed by a rejected service."""
    asyncio.run(async_setup_services(hass))
    entry, entity = build_real_cover(
        hass, device_type="garage1", my_position=30
    )

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_SET_MY_POSITION, {
            "entity_id": "cover.test", "position": 35,
        })

    assert err.value.translation_key == "not_supported"
    assert entity._my_position is None
    assert entry.data["devices"][0]["my_position"] == 30
    assert fake_rf.sent == []


def test_enter_programming_mode_long_press(hass, fake_rf, no_timer):
    """Appui long : le nombre regle de repetitions de PROG."""
    asyncio.run(async_setup_services(hass))
    build_real_cover(hass)

    call_service(hass, SERVICE_ENTER_PROGRAMMING_MODE, {
        "entity_id": "cover.test"
    })
    assert fake_rf.sent[-1]["command"] == "PROG"
    assert fake_rf.sent[-1]["repeats"] == PROG_MODE_REPEATS


def test_send_prog_short_press(hass, fake_rf, no_timer):
    """Appui court : 3 repetitions de PROG (bascule appairage)."""
    asyncio.run(async_setup_services(hass))
    build_real_cover(hass)

    call_service(hass, SERVICE_SEND_PROG, {"entity_id": "cover.test"})
    assert fake_rf.sent[-1]["command"] == "PROG"
    assert fake_rf.sent[-1]["repeats"] == 3


def test_memorize_my_position_service(hass, fake_rf, no_timer):
    """Memorisation : long MY + position courante persistee."""
    asyncio.run(async_setup_services(hass))
    entry, entity = build_real_cover(hass)
    entity.async_set_current_position(42)

    call_service(hass, SERVICE_MEMORIZE_MY_POSITION, {
        "entity_id": "cover.test"
    })
    assert fake_rf.sent[-1]["command"] == "MY"
    assert fake_rf.sent[-1]["repeats"] == 35
    assert entity._my_position == 42
    assert entry.data["devices"][0]["my_position"] == 42


def test_recalibrate_service_starts_cycle(hass, fake_rf, no_timer):
    """Le service recalibrate lance le cycle sur le volet."""
    asyncio.run(async_setup_services(hass))
    _, entity = build_real_cover(hass)

    call_service(hass, SERVICE_RECALIBRATE, {"entity_id": "cover.test"})
    assert entity._recal_task is not None
    entity._recal_task.cancel()


def test_goto_my_position_moves_cover(hass, fake_rf, no_timer):
    asyncio.run(async_setup_services(hass))
    _, entity = build_real_cover(hass, my_position=35)

    call_service(hass, SERVICE_GOTO_MY_POSITION, {"entity_id": "cover.test"})
    assert fake_rf.sent[-1]["command"] == "DOWN"
    assert entity.is_closing is True


def test_goto_my_position_requires_configured_position(hass):
    import pytest
    from homeassistant.exceptions import ServiceValidationError

    asyncio.run(async_setup_services(hass))
    build_real_cover(hass)  # pas de my_position

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_GOTO_MY_POSITION, {"entity_id": "cover.test"})
    assert err.value.translation_key == "my_position_not_set"


def test_set_position_realigns_without_sending(hass, fake_rf):
    asyncio.run(async_setup_services(hass))
    _, entity = build_real_cover(hass)

    call_service(hass, SERVICE_SET_POSITION, {
        "entity_id": "cover.test", "position": 42,
    })
    assert entity.current_cover_position == 42
    assert fake_rf.sent == []  # aucun mouvement


def test_set_tilt_position_realigns(hass, fake_rf):
    asyncio.run(async_setup_services(hass))
    _, entity = build_real_cover(hass, protocol="rts_80bit", tilt=True)

    call_service(hass, SERVICE_SET_TILT_POSITION, {
        "entity_id": "cover.test", "tilt_position": 60,
    })
    assert entity.current_cover_tilt_position == 60
    assert fake_rf.sent == []


def test_set_tilt_position_rejected_without_tilt(hass):
    import pytest
    from homeassistant.exceptions import ServiceValidationError

    asyncio.run(async_setup_services(hass))
    build_real_cover(hass)  # pas d'inclinaison

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_SET_TILT_POSITION, {
            "entity_id": "cover.test", "tilt_position": 60,
        })
    assert err.value.translation_key == "tilt_not_supported"


def test_send_command_raw(hass, fake_rf):
    asyncio.run(async_setup_services(hass))
    build_real_cover(hass, invert=True)  # inversion logique active

    call_service(hass, SERVICE_SEND_COMMAND, {
        "entity_id": "cover.test", "command": "PROG", "repeat": 1,
    })
    # Commande brute radio : PROG, insensible a l'inversion logique.
    assert fake_rf.sent[-1]["command"] == "PROG"
    assert fake_rf.sent[-1]["rolling_code"] == 1


def test_send_step_command_with_size(hass, fake_rf):
    asyncio.run(async_setup_services(hass))
    build_real_cover(hass, protocol="rts_80bit", tilt=True)

    call_service(hass, SERVICE_SEND_STEP_COMMAND, {
        "entity_id": "cover.test", "direction": "up",
        "step_size": 42, "repeat": 1,
    })
    assert fake_rf.sent[-1]["command"] == "STEP_UP"
    assert fake_rf.sent[-1]["step_size"] == 42


def test_send_step_command_requires_80bit(hass, fake_rf):
    import pytest
    from homeassistant.exceptions import ServiceValidationError

    asyncio.run(async_setup_services(hass))
    build_real_cover(hass)  # 56 bits

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_SEND_STEP_COMMAND, {
            "entity_id": "cover.test", "direction": "up",
            "step_size": 42, "repeat": 1,
        })
    assert err.value.translation_key == "requires_80bit"
    assert fake_rf.sent == []


def test_new_services_unloaded(hass):
    asyncio.run(async_setup_services(hass))
    asyncio.run(async_unload_services(hass))
    for service in (
        SERVICE_SET_MY_POSITION,
        SERVICE_GOTO_MY_POSITION,
        SERVICE_SET_POSITION,
        SERVICE_RECALIBRATE,
        SERVICE_ENTER_PROGRAMMING_MODE,
        SERVICE_MEMORIZE_MY_POSITION,
        SERVICE_SEND_PROG,
    SERVICE_SET_TILT_POSITION,
        SERVICE_SEND_COMMAND,
        SERVICE_SEND_STEP_COMMAND,
        SERVICE_ADD_TO_GROUP,
        SERVICE_REMOVE_FROM_GROUP,
    ):
        assert (DOMAIN, service) not in hass.services.registered


def test_service_entity_not_found(hass, fake_rf):
    """Une entite inconnue leve une erreur de service."""
    import pytest
    from homeassistant.exceptions import ServiceValidationError

    asyncio.run(async_setup_services(hass))
    build_real_cover(hass)

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_RECALIBRATE, {"entity_id": "cover.ghost"})
    assert err.value.translation_key == "entity_not_found"


def test_memorize_requires_cover(hass, fake_rf):
    """memorize_my_position sur une entite non cover -> erreur."""
    from types import SimpleNamespace

    import pytest
    from homeassistant.exceptions import ServiceValidationError

    asyncio.run(async_setup_services(hass))
    entry, _ = build_real_cover(hass)
    not_a_cover = SimpleNamespace(
        entity_id="switch.prise",
        async_memorize_my_position=None,
    )
    entry.runtime_data.entities["switch.prise"] = not_a_cover

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_MEMORIZE_MY_POSITION, {
            "entity_id": "switch.prise"
        })
    assert err.value.translation_key == "not_supported"


def test_send_prog_transmission_failure(hass, fake_rf, monkeypatch):
    """Echec radio du PROG -> command_failed, pas d'exception brute."""
    import pytest
    from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

    asyncio.run(async_setup_services(hass))
    build_real_cover(hass)

    async def boom(*args, **kwargs):
        raise HomeAssistantError("transmitter gone")

    monkeypatch.setattr(rf, "async_send_command", boom)

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_SEND_PROG, {"entity_id": "cover.test"})
    assert err.value.translation_key == "command_failed"


def test_find_entity_skips_unloaded_entry(hass, fake_rf):
    """Une entree sans runtime_data est ignoree pendant la recherche."""
    import pytest
    from homeassistant.exceptions import ServiceValidationError

    asyncio.run(async_setup_services(hass))
    build_real_cover(hass)
    # Une seconde entree "dechargeee" sans runtime_data.
    ghost = FakeConfigEntry(data={"devices": [], "sensors": []})
    hass.config_entries.entries.append(ghost)

    # L'entite reste trouvable a travers l'entree chargee.
    call_service(hass, SERVICE_RECALIBRATE, {"entity_id": "cover.test"})
    # Et une entite inconnue leve bien l'erreur apres avoir skipe ghost.
    with pytest.raises(ServiceValidationError):
        call_service(hass, SERVICE_RECALIBRATE, {"entity_id": "cover.ghost"})


def test_find_device_missing_config_raises(hass, fake_rf):
    """Entite sans appareil correspondant dans entry.data : erreur."""
    from types import SimpleNamespace

    import pytest
    from homeassistant.exceptions import ServiceValidationError

    asyncio.run(async_setup_services(hass))
    build_real_cover(hass)
    orphan_entry = FakeConfigEntry(
        data={"devices": [], "sensors": []},
        runtime_data=make_runtime_data(),
    )
    hass.config_entries.entries.append(orphan_entry)
    orphan = SimpleNamespace(
        _entry=orphan_entry,
        _address="99999999",
        entity_id="cover.orphan",
        async_set_current_position=lambda position: None,
        async_set_my_position=lambda position: None,
    )
    orphan_entry.runtime_data.entities["cover.orphan"] = orphan

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_SET_MY_POSITION, {
            "entity_id": "cover.orphan", "position": 10,
        })
    assert err.value.translation_key == "entity_not_found"


def test_prog_press_creates_missing_store(hass, fake_rf):
    """PROG sans store de codes : creation a la volee."""
    asyncio.run(async_setup_services(hass))
    build_real_cover(hass)
    hass.data[DOMAIN].pop("rolling_codes", None)

    call_service(hass, SERVICE_SEND_PROG, {"entity_id": "cover.test"})
    assert "rolling_codes" in hass.data[DOMAIN]
    assert fake_rf.sent[-1]["command"] == "PROG"


@pytest.mark.parametrize("command", ["FLAG", "SUN_FLAG", "TOGGLE"])
def test_send_command_explicit_56bit_mappings(hass, fake_rf, command):
    asyncio.run(async_setup_services(hass))
    build_real_cover(hass)

    call_service(hass, SERVICE_SEND_COMMAND, {
        "entity_id": "cover.test", "command": command, "repeat": 3,
    })
    assert fake_rf.sent[-1]["command"] == command


def test_send_command_rejects_unvalidated_80bit_toggle(hass, fake_rf):
    asyncio.run(async_setup_services(hass))
    build_real_cover(hass, protocol="rts_80bit")

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_SEND_COMMAND, {
            "entity_id": "cover.test", "command": "TOGGLE", "repeat": 3,
        })
    assert err.value.translation_key == "command_failed"
    assert fake_rf.sent == []


def test_send_command_step_requires_80bit(hass, fake_rf):
    """Commande STEP sur un appareil 56 bits : erreur requires_80bit."""
    import pytest
    from homeassistant.exceptions import ServiceValidationError

    asyncio.run(async_setup_services(hass))
    build_real_cover(hass)

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_SEND_COMMAND, {
            "entity_id": "cover.test", "command": "STEP_UP", "repeat": 3,
        })
    assert err.value.translation_key == "requires_80bit"


def test_send_command_value_error_wrapped(hass, fake_rf, monkeypatch):
    """ValueError pendant une commande brute -> command_failed traduit."""
    import pytest
    from homeassistant.exceptions import ServiceValidationError

    asyncio.run(async_setup_services(hass))
    _, entity = build_real_cover(hass)

    async def boom(*args, **kwargs):
        raise ValueError("bad frame")

    monkeypatch.setattr(entity, "async_send_raw_command", boom)

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_SEND_COMMAND, {
            "entity_id": "cover.test", "command": "UP", "repeat": 3,
        })
    assert err.value.translation_key == "command_failed"


def test_send_step_command_value_error_wrapped(hass, fake_rf, monkeypatch):
    """ValueError pendant un pas explicite -> command_failed traduit."""
    import pytest
    from homeassistant.exceptions import ServiceValidationError

    asyncio.run(async_setup_services(hass))
    _, entity = build_real_cover(hass, protocol="rts_80bit")

    async def boom(*args, **kwargs):
        raise ValueError("bad step")

    monkeypatch.setattr(entity, "async_send_raw_command", boom)

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_SEND_STEP_COMMAND, {
            "entity_id": "cover.test", "direction": "up",
            "repeat": 3, "step_size": 100,
        })
    assert err.value.translation_key == "command_failed"


# =============================================================================
# Groupes RTS : ajout / retrait de membres
# =============================================================================
def build_cover(hass, entity_id, **overrides):
    """A real SomfyRTSCover with a custom entity id."""
    device = make_device(**overrides)
    entry = FakeConfigEntry(
        data={
            "devices": [device],
            "sensors": [],
            "transmitter_id": "radio_frequency.test_radio",
            "enable_rx": True,
        }
    )
    hass.config_entries.entries.append(entry)
    hass.data.setdefault(DOMAIN, {})["rolling_codes"] = RollingCodeStore(hass)
    entry.runtime_data = make_runtime_data()
    entity = SomfyRTSCover(hass, entry, device)
    prepare_entity(entity, entity_id)
    entry.runtime_data.entities[entity_id] = entity
    return entry, entity


def build_group_env(hass, members_config=()):
    """A group entity plus one cover per (entity_id, overrides) pair."""
    _, group = build_cover(
        hass, "cover.groupe", address="1500000", is_group=True, name="Groupe"
    )
    members = []
    for entity_id, overrides in members_config:
        members.append(build_cover(hass, entity_id, **overrides)[1])
    return group, members


def build_same_entry_group_env(hass):
    """Un groupe et deux membres dans la meme config entry."""
    devices = [
        make_device(name="Groupe", address="1500000", is_group=True),
        make_device(name="Volet 1", address="10000001"),
        make_device(name="Volet 2", address="10000002"),
    ]
    entry = FakeConfigEntry(
        data={
            "devices": devices,
            "sensors": [],
            "transmitter_id": "radio_frequency.test_radio",
            "enable_rx": True,
        },
        runtime_data=make_runtime_data(),
    )
    hass.config_entries.entries.append(entry)
    hass.data.setdefault(DOMAIN, {})["rolling_codes"] = RollingCodeStore(hass)

    group = SomfyRTSCover(hass, entry, devices[0])
    prepare_entity(group, "cover.groupe")
    entry.runtime_data.entities["cover.groupe"] = group
    members = []
    for index, device in enumerate(devices[1:], start=1):
        entity_id = f"cover.v{index}"
        member = SomfyRTSCover(hass, entry, device)
        prepare_entity(member, entity_id)
        entry.runtime_data.entities[entity_id] = member
        members.append(member)
    return entry, group, members


def test_add_to_group_pairs_cover(hass, fake_rf, no_timer, monkeypatch):
    """Ajout : PROG long sur le volet puis PROG court du groupe."""
    from custom_components.rts_gateway import services

    monkeypatch.setattr(services, "PROG_MODE_JOG_S", 0)
    monkeypatch.setattr(services, "PROG_PAIR_SETTLE_S", 0)
    asyncio.run(async_setup_services(hass))
    group, (member,) = build_group_env(
        hass, [("cover.volet", {"address": "10000001"})]
    )

    call_service(hass, SERVICE_ADD_TO_GROUP, {
        "entity_id": ["cover.volet"], "group": "cover.groupe",
    })

    # Sequence radio : mode programmation sur le volet, puis PROG groupe.
    assert [(f["address"], f["command"], f["repeats"]) for f in fake_rf.sent] == [
        (10000001, "PROG", PROG_MODE_REPEATS),
        (1500000, "PROG", 3),
    ]
    # Suivi dans la config et sur l'entite.
    assert member._group_addresses == ["1500000"]
    assert member._entry.data["devices"][0]["group_addresses"] == ["1500000"]
    # L'entite groupe liste ses membres.
    assert group.extra_state_attributes["members"] == ["cover.volet"]


def test_add_to_group_rejects_mixed_invert_position(
    hass, fake_rf, no_timer, monkeypatch
):
    """Un membre avec invert_position different du groupe est refuse
    avant tout envoi radio (l'ancre du groupe deviendrait incoherente)."""
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.rts_gateway import services

    monkeypatch.setattr(services, "PROG_MODE_JOG_S", 0)
    monkeypatch.setattr(services, "PROG_PAIR_SETTLE_S", 0)
    asyncio.run(async_setup_services(hass))
    build_group_env(
        hass, [("cover.volet", {"address": "10000001", "invert_position": True})]
    )

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_ADD_TO_GROUP, {
            "entity_id": ["cover.volet"], "group": "cover.groupe",
        })
    assert err.value.translation_key == "invert_mismatch"
    assert fake_rf.sent == []  # aucune trame radio avant la validation


def test_remove_from_group_unpairs_cover(hass, fake_rf, no_timer, monkeypatch):
    """Retrait : meme sequence PROG, appartenance retiree."""
    from custom_components.rts_gateway import services

    monkeypatch.setattr(services, "PROG_MODE_JOG_S", 0)
    monkeypatch.setattr(services, "PROG_PAIR_SETTLE_S", 0)
    asyncio.run(async_setup_services(hass))
    group, (member,) = build_group_env(
        hass,
        [("cover.volet", {"address": "10000001", "group_addresses": ["1500000"]})],
    )

    call_service(hass, SERVICE_REMOVE_FROM_GROUP, {
        "entity_id": ["cover.volet"], "group": "cover.groupe",
    })

    assert [(f["address"], f["command"], f["repeats"]) for f in fake_rf.sent] == [
        (10000001, "PROG", PROG_MODE_REPEATS),
        (1500000, "PROG", 3),
    ]
    assert member._group_addresses == []
    assert member._entry.data["devices"][0]["group_addresses"] == []
    assert group.extra_state_attributes["members"] == []


def test_add_to_group_accepts_single_entity_id(hass, fake_rf, no_timer, monkeypatch):
    """Le champ entity_id accepte aussi une chaine simple."""
    from custom_components.rts_gateway import services

    monkeypatch.setattr(services, "PROG_MODE_JOG_S", 0)
    monkeypatch.setattr(services, "PROG_PAIR_SETTLE_S", 0)
    asyncio.run(async_setup_services(hass))
    group, (member,) = build_group_env(
        hass, [("cover.volet", {"address": "10000001"})]
    )

    call_service(hass, SERVICE_ADD_TO_GROUP, {
        "entity_id": "cover.volet", "group": "cover.groupe",
    })
    assert member._group_addresses == ["1500000"]
    assert group.extra_state_attributes["members"] == ["cover.volet"]


def test_add_to_group_handles_several_members(hass, fake_rf, no_timer, monkeypatch):
    """Chaque moteur recoit sa sequence PROG, sans doublon d'entity ID."""
    from custom_components.rts_gateway import services

    monkeypatch.setattr(services, "PROG_MODE_JOG_S", 0)
    monkeypatch.setattr(services, "PROG_PAIR_SETTLE_S", 0)
    asyncio.run(async_setup_services(hass))
    group, members = build_group_env(
        hass,
        [
            ("cover.v1", {"address": "10000001"}),
            ("cover.v2", {"address": "10000002"}),
        ],
    )

    call_service(hass, SERVICE_ADD_TO_GROUP, {
        "entity_id": ["cover.v1", "cover.v1", "cover.v2"],
        "group": "cover.groupe",
    })

    addresses = [(f["address"], f["repeats"]) for f in fake_rf.sent]
    assert addresses == [
        (10000001, PROG_MODE_REPEATS), (1500000, 3),
        (10000002, PROG_MODE_REPEATS), (1500000, 3),
    ]
    assert group.extra_state_attributes["members"] == ["cover.v1", "cover.v2"]
    for member in members:
        assert member._group_addresses == ["1500000"]


def test_group_same_entry_persists_all_members(hass, fake_rf, no_timer, monkeypatch):
    """Deux membres de la meme entree survivent tous a la persistance."""
    from custom_components.rts_gateway import services

    monkeypatch.setattr(services, "PROG_MODE_JOG_S", 0)
    monkeypatch.setattr(services, "PROG_PAIR_SETTLE_S", 0)
    asyncio.run(async_setup_services(hass))
    entry, group, members = build_same_entry_group_env(hass)
    member_ids = ["cover.v1", "cover.v2"]

    original = copy.deepcopy(entry.data)
    call_service(hass, SERVICE_ADD_TO_GROUP, {
        "entity_id": member_ids, "group": "cover.groupe",
    })
    disk = persisted_entry_data(hass, entry, original)
    by_address = {str(d["address"]): d for d in disk["devices"]}
    assert by_address["10000001"]["group_addresses"] == ["1500000"]
    assert by_address["10000002"]["group_addresses"] == ["1500000"]
    assert [m._group_addresses for m in members] == [["1500000"], ["1500000"]]
    assert group.extra_state_attributes["members"] == member_ids
    snapshots = [
        [d.get("group_addresses", []) for d in kwargs["data"]["devices"]]
        for _, kwargs in hass.config_entries.updated
    ]
    assert snapshots == [
        [[], ["1500000"], []],
        [[], ["1500000"], ["1500000"]],
    ]

    original = copy.deepcopy(entry.data)
    call_service(hass, SERVICE_REMOVE_FROM_GROUP, {
        "entity_id": member_ids, "group": "cover.groupe",
    })
    disk = persisted_entry_data(hass, entry, original)
    by_address = {str(d["address"]): d for d in disk["devices"]}
    assert by_address["10000001"]["group_addresses"] == []
    assert by_address["10000002"]["group_addresses"] == []
    assert [m._group_addresses for m in members] == [[], []]
    assert group.extra_state_attributes["members"] == []
    assert len(hass.config_entries.updated) == 4


def test_add_to_group_rejects_non_cover_before_transmission(hass, fake_rf, no_timer):
    """Un switch ne recoit aucun PROG destinue aux groupes de covers."""
    from test_switch import build_switch

    asyncio.run(async_setup_services(hass))
    build_group_env(hass)
    switch = build_switch(hass, address="10000002")
    hass.config_entries.entries.append(switch._entry)
    switch._entry.runtime_data.entities["switch.test"] = switch

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_ADD_TO_GROUP, {
            "entity_id": ["switch.test"], "group": "cover.groupe",
        })

    assert err.value.translation_key == "not_supported"
    assert fake_rf.sent == []
    assert switch._entry.data["devices"][0].get("group_addresses", []) == []


def test_add_to_group_rejects_transmitter_mismatch(hass, fake_rf, no_timer):
    """Le PROG du groupe doit partir par le transmetteur des membres."""
    asyncio.run(async_setup_services(hass))
    build_group_env(
        hass,
        [(
            "cover.volet",
            {
                "address": "10000001",
                "transmitter_id": "radio_frequency.other_radio",
            },
        )],
    )

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_ADD_TO_GROUP, {
            "entity_id": ["cover.volet"], "group": "cover.groupe",
        })

    assert err.value.translation_key == "group_transmitter_mismatch"
    assert fake_rf.sent == []


def test_group_pairing_failure_preserves_completed_members(
    hass, fake_rf, no_timer, monkeypatch
):
    """Un echec ulterieur conserve et signale les succes deja persistes."""
    from custom_components.rts_gateway import services

    monkeypatch.setattr(services, "PROG_MODE_JOG_S", 0)
    monkeypatch.setattr(services, "PROG_PAIR_SETTLE_S", 0)
    asyncio.run(async_setup_services(hass))
    entry, group, members = build_same_entry_group_env(hass)
    original = copy.deepcopy(entry.data)
    original_send = fake_rf.async_send_command

    async def fail_second(hass, transmitter_id, address, *args, **kwargs):
        if address == 10000002:
            raise HomeAssistantError("boom")
        await original_send(hass, transmitter_id, address, *args, **kwargs)

    monkeypatch.setattr(rf, "async_send_command", fail_second)
    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_ADD_TO_GROUP, {
            "entity_id": ["cover.v1", "cover.v2"],
            "group": "cover.groupe",
        })

    assert err.value.translation_key == "group_pairing_failed"
    assert err.value.translation_placeholders["completed"] == "1"
    assert err.value.translation_placeholders["entity_id"] == "cover.v2"
    assert [f["address"] for f in fake_rf.sent] == [10000001, 1500000]
    assert members[0]._group_addresses == ["1500000"]
    assert members[1]._group_addresses == []
    assert group.extra_state_attributes["members"] == ["cover.v1"]
    disk = persisted_entry_data(hass, entry, original)
    by_address = {str(d["address"]): d for d in disk["devices"]}
    assert by_address["10000001"]["group_addresses"] == ["1500000"]
    assert by_address["10000002"].get("group_addresses", []) == []


def test_group_membership_calls_are_serialized(hass, fake_rf, no_timer, monkeypatch):
    """Deux transactions concurrentes n'entrelacent pas leurs PROG."""
    from custom_components.rts_gateway import services

    monkeypatch.setattr(services, "PROG_MODE_JOG_S", 0)
    monkeypatch.setattr(services, "PROG_PAIR_SETTLE_S", 0)
    asyncio.run(async_setup_services(hass))
    build_cover(hass, "cover.group_a", address="1500000", is_group=True)
    build_cover(hass, "cover.group_b", address="1500001", is_group=True)
    _, member_a = build_cover(hass, "cover.v1", address="10000001")
    _, member_b = build_cover(hass, "cover.v2", address="10000002")
    original_send = services._async_send_prog_press
    active = 0
    max_active = 0

    async def tracked_send(hass, entity, frame_repeats):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            await asyncio.sleep(0)
            await original_send(hass, entity, frame_repeats)
        finally:
            active -= 1

    monkeypatch.setattr(services, "_async_send_prog_press", tracked_send)

    async def scenario():
        handler = hass.services.registered[(DOMAIN, SERVICE_ADD_TO_GROUP)][0]
        await asyncio.gather(
            handler(SimpleNamespace(data={
                "entity_id": ["cover.v1"], "group": "cover.group_a",
            })),
            handler(SimpleNamespace(data={
                "entity_id": ["cover.v2"], "group": "cover.group_b",
            })),
        )

    asyncio.run(scenario())
    assert max_active == 1
    assert member_a._group_addresses == ["1500000"]
    assert member_b._group_addresses == ["1500001"]


def test_add_to_group_rejects_not_a_group(hass, fake_rf, no_timer):
    """L'entite cible doit etre un groupe."""
    asyncio.run(async_setup_services(hass))
    # Deux volets simples, aucun groupe.
    _, (member,) = build_group_env(hass, [("cover.volet", {"address": "10000001"})])
    build_cover(hass, "cover.autre", address="10000002")

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_ADD_TO_GROUP, {
            "entity_id": ["cover.volet"], "group": "cover.autre",
        })
    assert err.value.translation_key == "not_a_group"
    assert fake_rf.sent == []
    assert member._group_addresses == []


def test_add_to_group_rejects_group_in_itself(hass, fake_rf, no_timer):
    """Un groupe ne peut pas s'ajouter a lui-meme."""
    asyncio.run(async_setup_services(hass))
    build_group_env(hass)

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_ADD_TO_GROUP, {
            "entity_id": ["cover.groupe"], "group": "cover.groupe",
        })
    assert err.value.translation_key == "group_in_itself"
    assert fake_rf.sent == []


def test_add_to_group_rejects_indirect_cycle(hass, fake_rf, no_timer):
    """Un cycle indirect est refuse avant le moindre PROG radio."""
    asyncio.run(async_setup_services(hass))
    build_cover(hass, "cover.group_a", address="1500000", is_group=True)
    build_cover(
        hass,
        "cover.group_b",
        address="1500001",
        is_group=True,
        group_addresses=["1500000"],
    )
    build_cover(
        hass,
        "cover.group_c",
        address="1500002",
        is_group=True,
        group_addresses=["1500001"],
    )

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_ADD_TO_GROUP, {
            "entity_id": ["cover.group_a"], "group": "cover.group_c",
        })

    assert err.value.translation_key == "group_cycle"
    assert fake_rf.sent == []


def test_add_to_group_rejects_already_member(hass, fake_rf, no_timer):
    """Ajouter un volet deja membre : erreur, aucune trame."""
    asyncio.run(async_setup_services(hass))
    _, (member,) = build_group_env(
        hass,
        [("cover.volet", {"address": "10000001", "group_addresses": ["1500000"]})],
    )

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_ADD_TO_GROUP, {
            "entity_id": ["cover.volet"], "group": "cover.groupe",
        })
    assert err.value.translation_key == "already_in_group"
    assert fake_rf.sent == []
    assert member._group_addresses == ["1500000"]


def test_remove_from_group_rejects_not_member(hass, fake_rf, no_timer):
    """Retirer un volet non membre : erreur, aucune trame."""
    asyncio.run(async_setup_services(hass))
    _, (member,) = build_group_env(
        hass, [("cover.volet", {"address": "10000001"})]
    )

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_REMOVE_FROM_GROUP, {
            "entity_id": ["cover.volet"], "group": "cover.groupe",
        })
    assert err.value.translation_key == "not_in_group"
    assert fake_rf.sent == []
    assert member._group_addresses == []


def test_group_rejects_one_button_member_before_rf(hass, fake_rf, no_timer):
    asyncio.run(async_setup_services(hass))
    build_group_env(
        hass, [("cover.volet", {"device_type": "garage1"})]
    )

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_ADD_TO_GROUP, {
            "entity_id": ["cover.volet"], "group": "cover.groupe",
        })
    assert err.value.translation_key == "not_supported"
    assert fake_rf.sent == []


def test_group_membership_validated_before_any_transmission(
    hass, fake_rf, no_timer, monkeypatch
):
    """Toute la validation precede les emissions radio : aucun volet n'est
    appaire si un autre membre de la liste est invalide."""
    from custom_components.rts_gateway import services

    monkeypatch.setattr(services, "PROG_MODE_JOG_S", 0)
    monkeypatch.setattr(services, "PROG_PAIR_SETTLE_S", 0)
    asyncio.run(async_setup_services(hass))
    build_group_env(
        hass,
        [
            ("cover.v1", {"address": "10000001"}),
            ("cover.v2", {"address": "10000002", "group_addresses": ["1500000"]}),
        ],
    )

    with pytest.raises(ServiceValidationError) as err:
        call_service(hass, SERVICE_ADD_TO_GROUP, {
            "entity_id": ["cover.v1", "cover.v2"], "group": "cover.groupe",
        })
    assert err.value.translation_key == "already_in_group"
    assert fake_rf.sent == []


def test_non_group_cover_has_no_members(hass, fake_rf, no_timer):
    """L'attribut members est vide sur un volet simple."""
    _, (member,) = build_group_env(
        hass, [("cover.volet", {"address": "10000001"})]
    )
    # build_group_env's first entry is the group; check the plain cover.
    plain = member
    assert plain.extra_state_attributes["members"] == []
    assert plain.extra_state_attributes["group_addresses"] == []


def test_set_my_position_survives_ha_restart(hass):
    """Le service set_my_position sauvegarde le config entry (async_update_entry
    -> ecriture disque) : la valeur est retrouvee apres un redemarrage de HA."""
    asyncio.run(async_setup_services(hass))
    entry, _ = build_real_cover(hass)

    original = copy.deepcopy(entry.data)  # etat disque avant ecriture
    call_service(hass, SERVICE_SET_MY_POSITION, {
        "entity_id": "cover.test", "position": 35,
    })

    assert hass.config_entries.updated  # sauvegarde disque declenchee
    disk = persisted_entry_data(hass, entry, original)
    assert disk["devices"][0]["my_position"] == 35
    assert restart_cover(hass, disk)._my_position == 35


def test_memorize_my_position_service_survives_ha_restart(hass, fake_rf, no_timer):
    """Le service memorize_my_position persiste la position courante comme
    favorite : retrouvee apres redemarrage."""
    asyncio.run(async_setup_services(hass))
    entry, entity = build_real_cover(hass)
    entity.async_set_current_position(42)

    original = copy.deepcopy(entry.data)
    call_service(hass, SERVICE_MEMORIZE_MY_POSITION, {
        "entity_id": "cover.test"
    })

    disk = persisted_entry_data(hass, entry, original)
    assert disk["devices"][0]["my_position"] == 42
    assert restart_cover(hass, disk)._my_position == 42


def test_link_remote_survives_ha_restart(hass):
    """Autre valeur mutable : les telecommandes liees sont persistees dans le
    config entry, comme la position MY."""
    asyncio.run(async_setup_services(hass))
    entry, _ = build_real_cover(hass)

    original = copy.deepcopy(entry.data)
    call_service(hass, SERVICE_LINK_REMOTE, {
        "entity_id": "cover.test", "remote_address": "00500002",
    })

    disk = persisted_entry_data(hass, entry, original)
    assert disk["devices"][0]["linked_remote_addresses"] == ["00500002"]
    assert restart_cover(hass, disk)._linked_remote_addresses == ["00500002"]
