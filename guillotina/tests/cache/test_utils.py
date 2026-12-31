from importlib import import_module
from unittest.mock import AsyncMock, Mock

import pytest

from guillotina import app_settings
from guillotina.contrib._signed_payload import InvalidBrokerPayload, SignedPayload
from guillotina.contrib.cache import serialize
from guillotina.contrib.cache.utility import CacheUtility
from guillotina.contrib.pubsub.utility import PubSubUtility
from guillotina.factory.content import ApplicationRoot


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
async def test_cache_ignores_unsigned_values_before_deserializing(monkeypatch, caplog):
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
    assert len(_rejection_warnings(caplog)) == 1


@pytest.mark.asyncio
async def test_pubsub_ignores_unsigned_messages_before_deserializing(monkeypatch, caplog):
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
    assert len(_rejection_warnings(caplog)) == 1
    callback.assert_not_awaited()


def _rejection_warnings(caplog):
    return [r.getMessage() for r in caplog.records if "invalid signature" in r.getMessage()]


def test_rejected_payload_warnings_are_rate_limited(monkeypatch, caplog):
    monkeypatch.setitem(app_settings, "broker_signing_key", "81" * 32)
    clock = Mock()
    clock.monotonic.return_value = 1000.0
    monkeypatch.setattr("guillotina.contrib._signed_payload.time", clock)
    signer = SignedPayload(b"cache")

    assert signer.verify("a", signer.sign("a", b"value")) == b"value"
    assert _rejection_warnings(caplog) == []

    for _ in range(5):
        with pytest.raises(InvalidBrokerPayload):
            signer.verify("a\nb", b"secret content")
    (first,) = _rejection_warnings(caplog)
    assert "cache" in first
    assert repr("a\nb") in first and "\n" not in first
    assert "secret content" not in first

    clock.monotonic.return_value += 60
    with pytest.raises(InvalidBrokerPayload):
        signer.verify("c", b"secret content")
    assert len(_rejection_warnings(caplog)) == 2
    assert "4 more" in _rejection_warnings(caplog)[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [None, "", "not hex", "81" * 16])
@pytest.mark.parametrize(
    "application, cache",
    [
        ("cache", {"driver": "guillotina.contrib.redis", "updates_channel": None}),
        ("cache", {"driver": None, "updates_channel": "guillotina"}),
        ("pubsub", {"driver": None, "updates_channel": None}),
    ],
)
async def test_startup_fails_without_a_valid_signing_key(monkeypatch, key, application, cache):
    monkeypatch.setitem(app_settings, "broker_signing_key", key)
    monkeypatch.setitem(app_settings, "cache", cache)
    settings = import_module(f"guillotina.contrib.{application}").app_settings["load_utilities"]
    # The application startup adds every configured utility this way
    root = ApplicationRoot(None)
    with pytest.raises(ValueError, match="broker_signing_key"):
        root.add_async_utility(application, settings[f"guillotina_{application}"])


@pytest.mark.asyncio
async def test_memory_cache_needs_no_signing_key(monkeypatch):
    monkeypatch.delitem(app_settings, "broker_signing_key", raising=False)
    monkeypatch.setitem(
        app_settings, "cache", {"driver": None, "updates_channel": None, "memory_cache_size": 209715200}
    )
    cache = CacheUtility()
    await cache.initialize()
    assert cache.initialized
