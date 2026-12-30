import asyncio
import json
import os
from unittest.mock import AsyncMock

import pytest

from guillotina._settings import app_settings
from guillotina.component import get_adapter
from guillotina.db.factory import CockroachDatabaseManager
from guillotina.db.interfaces import IDatabaseManager
from guillotina.factory.content import ApplicationRoot
from guillotina.response import HTTPServiceUnavailable
from guillotina.utils import get_database


pytestmark = pytest.mark.asyncio


DATABASE = os.environ.get("DATABASE", "DUMMY")


async def test_get_storages(container_requester):
    async with container_requester as requester:
        response, status = await requester("GET", "/@storages")
        assert status == 200
        assert response[0]["id"] == "db"


async def test_get_storage(container_requester):
    async with container_requester as requester:
        response, status = await requester("GET", "/@storages/db")
        assert status == 200
        assert response["id"] == "db"
        assert "guillotina" in response["databases"]


async def test_create_database(container_requester):
    async with container_requester as requester:
        response, status = await requester("POST", "/@storages/db", data=json.dumps({"name": "foobar"}))
        assert status == 200
        response, status = await requester("GET", "/@storages/db")
        assert "foobar" in response["databases"]
        await requester("DELETE", "/@storages/db/foobar")


async def test_get_database(container_requester):
    async with container_requester as requester:
        await requester("POST", "/@storages/db", data=json.dumps({"name": "foobar"}))
        response, status = await requester("GET", "/@storages/db/foobar")
        assert status == 200
        assert response["id"] == "foobar"
        await requester("DELETE", "/@storages/db/foobar")


async def test_existing_database_is_mounted_on_traversal(container_requester):
    async with container_requester as requester:
        _, status = await requester("GET", "/foobar")
        assert status == 404
        _, status = await requester("POST", "/@storages/db", data=json.dumps({"name": "foobar"}))
        assert status == 200
        try:
            # Nothing mounted it on this worker yet, as after a restart
            assert "foobar" not in requester.root
            _, status = await requester("GET", "/foobar")
            assert status == 200
            assert "foobar" in requester.root
        finally:
            await requester("DELETE", "/@storages/db/foobar")


async def test_explicit_mount_requires_authentication(container_requester):
    async with container_requester as requester:
        await requester("POST", "/@storages/db", data=json.dumps({"name": "foobar"}))
        try:
            _, status = await requester("GET", "/@storages/db/foobar", authenticated=False)
            assert status in (401, 403)
            assert "foobar" not in requester.root
        finally:
            await requester("DELETE", "/@storages/db/foobar")


async def test_unknown_names_never_reach_the_database_manager(container_requester, monkeypatch):
    async with container_requester as requester:
        manager = _patch_manager(monkeypatch, names=["tenant"])
        for path in (
            "/x%3Fhost%3Devil%26sslmode%3Ddisable",
            "/tenant%3Fhost%3Devil",
            "/nope",
            "/nope/@login",
        ):
            _, status = await requester("GET", path, authenticated=False)
            assert status == 404
        # All the misses share one lookup and none of them opens a named connection
        assert manager.get_names.await_count == 1
        manager.exists.assert_not_awaited()
        manager.get_database.assert_not_awaited()


class _Clock:
    now = 1000.0

    def monotonic(self):
        return self.now


def _patch_manager(monkeypatch, **options):
    manager = AsyncMock()
    manager.get_names.return_value = options.get("names", [])
    monkeypatch.setattr("guillotina.factory.content.get_adapter", lambda *args, **kwargs: manager)
    return manager


@pytest.fixture
def dynamic_root(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr("guillotina.factory.content.time", clock)
    monkeypatch.setitem(app_settings, "storages", {"db": {"storage": "postgresql"}})
    manager = _patch_manager(monkeypatch, names=["tenant"])
    root = ApplicationRoot(None)

    async def get_database(name):
        await asyncio.sleep(0)
        root[name] = object()
        return root[name]

    manager.get_database.side_effect = get_database
    return root, manager, clock


async def test_concurrent_requests_mount_a_database_once(dynamic_root):
    root, manager, _ = dynamic_root
    found = await asyncio.gather(*[root.async_get("tenant") for _ in range(10)])
    assert found == [root["tenant"]] * 10
    manager.get_database.assert_awaited_once_with("tenant")
    assert manager.get_names.await_count == 1


async def test_database_created_by_another_worker_is_found_when_names_expire(dynamic_root):
    root, manager, clock = dynamic_root
    assert await root.async_get("new") is None
    manager.get_names.return_value = ["tenant", "new"]
    assert await root.async_get("new") is None
    clock.now += 60
    assert await root.async_get("new") is root["new"]


async def test_database_deleted_by_another_worker_is_not_mounted(dynamic_root):
    root, manager, _ = dynamic_root
    assert await root.async_get("other") is None
    manager.get_names.return_value = []
    assert await root.async_get("tenant") is None
    manager.get_database.assert_not_awaited()


@pytest.mark.parametrize("operation", ["get_names", "get_database"])
async def test_failed_lookups_are_not_retried_on_every_request(dynamic_root, operation):
    root, manager, clock = dynamic_root
    failing = getattr(manager, operation)
    working = failing.side_effect
    failing.side_effect = OSError("unreachable")
    for _ in range(5):
        with pytest.raises(HTTPServiceUnavailable):
            await root.async_get("tenant")
    assert failing.await_count == 1

    failing.side_effect = working
    clock.now += 60
    assert await root.async_get("tenant") is root["tenant"]


async def test_delete_database(container_requester):
    async with container_requester as requester:
        await requester("POST", "/@storages/db", data=json.dumps({"name": "foobar"}))
        response, status = await requester("DELETE", "/@storages/db/foobar")
        assert status == 200
        response, status = await requester("GET", "/@storages/db")
        assert "foobar" not in response["databases"]


@pytest.mark.skipif(DATABASE == "DUMMY", reason="Not for dummy db")
async def test_storage_impl(db, guillotina_main):
    storages = app_settings["storages"]
    storage_config = storages["db"]
    factory = get_adapter(
        guillotina_main.root,
        IDatabaseManager,
        name=storage_config["storage"],
        args=[storage_config],
    )
    original_size = len(await factory.get_names())
    await factory.create("foobar")
    assert len(await factory.get_names()) == (original_size + 1)
    await factory.delete("foobar")
    assert len(await factory.get_names()) == original_size


@pytest.mark.skipif(DATABASE == "DUMMY", reason="Not for dummy db")
async def test_storage_exists(db, guillotina_main):
    storages = app_settings["storages"]
    storage_config = storages["db"]
    factory = get_adapter(
        guillotina_main.root,
        IDatabaseManager,
        name=storage_config["storage"],
        args=[storage_config],
    )
    assert not await factory.exists("foobar")
    await factory.create("foobar")
    assert await factory.exists("foobar")
    await factory.delete("foobar")
    assert not await factory.exists("foobar")


async def test_get_dsn_from_url():
    factory = CockroachDatabaseManager(None, {"dsn": "postgresql://root@127.0.0.1:26257?sslmode=disable"})
    assert factory.get_dsn("foobar") == "postgresql://root@127.0.0.1:26257/foobar?sslmode=disable"


async def test_database_name_is_quoted_without_changing_connection_options():
    factory = CockroachDatabaseManager(None, {"dsn": "postgresql://root@localhost/base?sslmode=require"})
    assert factory.get_dsn("QA database") == "postgresql://root@localhost/QA%20database?sslmode=require"


async def test_database_name_cannot_inject_connection_options():
    factory = CockroachDatabaseManager(None, {"dsn": "postgresql://root@localhost:5432?sslmode=require"})
    assert (
        factory.get_dsn("x?host=evil&sslmode=disable")
        == "postgresql://root@localhost:5432/x%3Fhost%3Devil%26sslmode%3Ddisable?sslmode=require"
    )


async def test_get_internal_database(db, guillotina_main):
    db_obj = await get_database("db")
    assert db_obj.id == "db"


@pytest.mark.skipif(DATABASE == "DUMMY", reason="Not for dummy db")
async def test_get_internal_dyn_database(db, guillotina_main):
    storages = app_settings["storages"]
    storage_config = storages["db"]
    factory = get_adapter(
        guillotina_main.root,
        IDatabaseManager,
        name=storage_config["storage"],
        args=[storage_config],
    )
    await factory.create("foobar")
    db_obj = await get_database("foobar")
    assert db_obj.id == "foobar"
