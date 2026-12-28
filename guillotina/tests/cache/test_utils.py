from unittest.mock import AsyncMock, Mock

import pytest

from guillotina import app_settings
from guillotina.contrib._signed_payload import InvalidBrokerPayload, SignedPayload
from guillotina.contrib.cache import serialize
from guillotina.contrib.cache.utility import CacheUtility
from guillotina.contrib.pubsub.utility import PubSubUtility


@pytest.mark.asyncio
async def test_get_size_of_item():
    rcache = CacheUtility()
    import sys

    from guillotina.contrib.cache.utility import _default_size

    assert rcache.get_size(dict(a=1)) == _default_size
    assert rcache.get_size(1) == sys.getsizeof(1)
    assert rcache.get_size(dict(state=b"x" * 10)) == 10

    item = ["x" * 10, "x" * 10, "x" * 10]

    assert rcache.get_size(item) == sys.getsizeof("x" * 10) * 3


def test_broker_payload_authenticates_the_data_and_destination(monkeypatch):
    monkeypatch.setitem(app_settings, "broker_signing_key", "81" * 32)
    cache = SignedPayload(b"cache")
    signed = cache.sign("a", b"stored value")
    assert cache.verify("a", signed) == b"stored value"
    with pytest.raises(InvalidBrokerPayload):
        cache.verify("b", signed)
    with pytest.raises(InvalidBrokerPayload):
        SignedPayload(b"pubsub").verify("a", signed)
    with pytest.raises(InvalidBrokerPayload):
        cache.verify("a", signed[:-1] + b"!")


@pytest.mark.asyncio
async def test_cache_ignores_unsigned_values_before_deserializing(monkeypatch):
    monkeypatch.setitem(app_settings, "broker_signing_key", "81" * 32)
    decoder = Mock()
    monkeypatch.setattr(serialize, "loads", decoder)
    cache = CacheUtility()
    cache._memory_cache = {}
    cache._obj_driver = AsyncMock()
    cache._obj_driver.get.return_value = b"old cache data"
    cache._signer = SignedPayload(b"cache")
    cache.initialized = True
    assert await cache.get("a") is None
    cache._obj_driver.get.assert_awaited_once()
    decoder.assert_not_called()


@pytest.mark.asyncio
async def test_pubsub_ignores_unsigned_messages_before_deserializing(monkeypatch):
    monkeypatch.setitem(app_settings, "broker_signing_key", "81" * 32)
    decoder = Mock()
    monkeypatch.setattr("guillotina.contrib.pubsub.utility.pickle.loads", decoder)
    utility = PubSubUtility()
    utility._signer = SignedPayload(b"pubsub")
    callback = AsyncMock()
    utility._subscribers["test"] = {"subscriber": callback}

    async def channel():
        yield b"old message"
        del utility._subscribers["test"]

    await utility.real_subscribe(channel(), "test")
    decoder.assert_not_called()
    callback.assert_not_awaited()


@pytest.mark.asyncio
async def test_remote_broker_uses_no_driver_without_signing_key(monkeypatch):
    monkeypatch.delitem(app_settings, "broker_signing_key", raising=False)
    monkeypatch.setitem(
        app_settings, "cache", {"driver": "guillotina.contrib.redis", "updates_channel": None}
    )
    cache = CacheUtility()
    with pytest.raises(ValueError, match="broker_signing_key"):
        await cache.initialize()
    assert cache._obj_driver is None

    pubsub = PubSubUtility({"driver": "guillotina.contrib.redis"})
    with pytest.raises(ValueError, match="broker_signing_key"):
        await pubsub.initialize()
    assert pubsub._driver is None
