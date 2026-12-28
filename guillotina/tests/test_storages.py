import json
import os

import pytest

from guillotina._settings import app_settings
from guillotina.component import get_adapter
from guillotina.db.factory import CockroachDatabaseManager
from guillotina.db.interfaces import IDatabaseManager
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


async def test_database_requires_explicit_mount(container_requester):
    async with container_requester as requester:
        _, status = await requester("POST", "/@storages/db", data=json.dumps({"name": "foobar"}))
        assert status == 200
        try:
            _, status = await requester("GET", "/foobar")
            assert status == 404
            assert "foobar" not in requester.root

            _, status = await requester("GET", "/@storages/db/foobar", authenticated=False)
            assert status in (401, 403)
            assert "foobar" not in requester.root

            _, status = await requester("GET", "/@storages/db/foobar")
            assert status == 200
            _, status = await requester("GET", "/foobar")
            assert status == 200
        finally:
            await requester("DELETE", "/@storages/db/foobar")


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
