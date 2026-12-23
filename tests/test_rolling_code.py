"""Tests for the rolling code store."""

from __future__ import annotations

import asyncio

import pytest

from custom_components.rts_gateway.rolling_code import RollingCodeStore


def test_get_next_increments_and_persists(hass, fake_store):
    async def scenario():
        store = RollingCodeStore(hass)
        assert await store.async_get_next(42) == 1
        assert await store.async_get_next(42) == 2
        assert await store.async_get(42) == 3  # peek without consuming
        assert await store.async_get_next(42) == 3

        # A new store instance reads the persisted counter.
        store2 = RollingCodeStore(hass)
        assert await store2.async_get(42) == 4

        # Addresses are independent.
        assert await store.async_get_next(43) == 1

    asyncio.run(scenario())


def test_get_returns_default_for_unknown_address(hass, fake_store):
    async def scenario():
        store = RollingCodeStore(hass)
        assert await store.async_get(99) == 1

    asyncio.run(scenario())


def test_set_and_remove(hass, fake_store):
    async def scenario():
        store = RollingCodeStore(hass)
        await store.async_set(42, 1000)
        assert await store.async_get(42) == 1000
        assert await store.async_get_next(42) == 1000

        await store.async_remove(42)
        assert await store.async_get(42) == 1

    asyncio.run(scenario())


def test_corrupted_storage_is_reset(hass, fake_store):
    async def scenario():
        fake_store._bank["rts_gateway.rolling_codes"] = "not-a-dict"
        store = RollingCodeStore(hass)
        assert await store.async_get(42) == 1
        await store.async_set(42, 10)
        assert fake_store._bank["rts_gateway.rolling_codes"]["devices"]["42"] == {"counter": 10}

    asyncio.run(scenario())


def test_concurrent_get_next_returns_unique_codes(hass, fake_store, monkeypatch):
    """Regression: concurrent consumers never get the same rolling code
    (mutations are serialized by a lock)."""
    async def scenario():
        store = RollingCodeStore(hass)
        # Force a yield on every load so concurrent calls interleave.
        original_load = store._async_load

        async def slow_load():
            await asyncio.sleep(0)
            return await original_load()

        monkeypatch.setattr(store, "_async_load", slow_load)

        codes = await asyncio.gather(*[store.async_get_next(42) for _ in range(50)])
        assert sorted(codes) == list(range(1, 51))
        assert await store.async_get(42) == 51

    asyncio.run(scenario())


def test_counter_wraps_at_16_bits_and_persists(hass, fake_store):
    """Regression: 65535 must not poison every later transmission."""

    async def scenario():
        store = RollingCodeStore(hass)
        await store.async_set(42, 0xFFFF)

        assert await store.async_get_next(42) == 0xFFFF
        assert await store.async_get(42) == 0
        assert await store.async_get_next(42) == 0
        assert await store.async_get(42) == 1

        # The wrapped next value, not an unbounded integer, is persisted.
        store2 = RollingCodeStore(hass)
        assert await store2.async_get(42) == 1

    asyncio.run(scenario())


def test_poisoned_stored_counters_are_normalized(hass, fake_store):
    """Corrupt values must neither crash nor escape the 16-bit codec."""

    async def scenario():
        fake_store._bank["rts_gateway.rolling_codes"] = {
            "devices": {
                "42": {"counter": 0x10000 + 7},
                "43": {"counter": -9},
                "44": {"counter": "not-a-number"},
                "45": {"counter": 1.5},
                "46": "not-a-device",
            }
        }
        store = RollingCodeStore(hass)

        assert await store.async_get(42) == 7
        assert await store.async_get_next(42) == 7
        assert await store.async_get(42) == 8
        for address in (43, 44, 45, 46):
            assert await store.async_get(address) == 1
            assert await store.async_get_next(address) == 1
            assert await store.async_get(address) == 2

    asyncio.run(scenario())


def test_invalid_devices_top_level_is_repaired(hass, fake_store):
    async def scenario():
        fake_store._bank["rts_gateway.rolling_codes"] = {"devices": []}
        store = RollingCodeStore(hass)
        assert await store.async_get_next(42) == 1
        assert store.stored_address_count() == 1

    asyncio.run(scenario())


def test_set_rejects_values_outside_the_codec_domain(hass, fake_store):
    async def scenario():
        store = RollingCodeStore(hass)
        for value in (-1, 0x10000, 1.5, "1", True, None):
            with pytest.raises(ValueError):
                await store.async_set(42, value)
        assert await store.async_get(42) == 1

    asyncio.run(scenario())
