import json
import os
from datetime import datetime

import pytest

from guillotina import FACTORY_CACHE, configure, schema, task_vars
from guillotina.catalog import index
from guillotina.catalog.utils import (
    get_index_definition,
    get_index_fields,
    get_metadata_fields,
    iter_indexes,
    parse_query,
)
from guillotina.component import get_adapter, query_utility
from guillotina.content import Container, Resource, create_content
from guillotina.directives import index_field
from guillotina.event import notify
from guillotina.events import ObjectModifiedEvent
from guillotina.interfaces import ICatalogDataAdapter, ICatalogUtility, IResource, ISecurityInfo
from guillotina.tests import mocks
from guillotina.tests import utils as test_utils


pytestmark = pytest.mark.asyncio


NOT_POSTGRES = os.environ.get("DATABASE", "DUMMY") in ("cockroachdb", "DUMMY")
PG_CATALOG_SETTINGS = {
    "applications": ["guillotina.contrib.catalog.pg"],
    "load_utilities": {
        "catalog": {
            "provides": "guillotina.interfaces.ICatalogUtility",
            "factory": "guillotina.contrib.catalog.pg.utility.PGSearchUtility",
        }
    },
}


class ICustomItem(IResource):

    pass


@index_field.with_accessor(ICustomItem, "title", type="text", field="title")
def get_title(ob):
    return f"The title is: {ob.title}"


@configure.contenttype(type_name="CustomItem", schema=ICustomItem)
class CustomItem(Resource):
    """
    Basic item content type. Inherits from Resource
    """


class IRenamedIndexItem(IResource):
    index_field("renamed_field", index_name="custom_renamed_field", type="keyword")
    renamed_field = schema.TextLine(required=False)


@configure.contenttype(type_name="RenamedIndexItem", schema=IRenamedIndexItem)
class RenamedIndexItem(Resource):
    pass


async def test_indexed_fields(dummy_guillotina):
    fields = get_index_fields("Item")
    assert "uuid" in fields
    assert "path" in fields
    assert "title" in fields
    assert "creation_date" in fields
    metadata = get_metadata_fields("Example")
    assert len(metadata) == 1


async def test_iter_indexes_uses_index_name(dummy_guillotina):
    indexes = dict(iter_indexes(invalidate=True))
    assert "custom_renamed_field" in indexes
    assert "renamed_field" not in indexes
    assert indexes["custom_renamed_field"]["type"] == "keyword"
    assert get_index_definition("custom_renamed_field")["type"] == "keyword"
    assert get_index_definition("renamed_field") is None
    # the cache yields every index exactly once
    names = [name for name, _ in iter_indexes()]
    assert len(names) == len(set(names))


def _register_late_factory(index_type, extra_index=False):
    from guillotina.component import get_global_components
    from guillotina.content import ResourceFactory
    from guillotina.interfaces import IResourceFactory

    class ILateIndexItem(IResource):
        index_field("late_field", index_name="late_index_name", type=index_type)
        late_field = schema.TextLine(required=False)

    if extra_index:
        index_field.apply(ILateIndexItem, "extra_field", index_name="late_extra_index", type="keyword")

    class LateIndexItem(Resource):
        pass

    factory = ResourceFactory(LateIndexItem, type_name="LateIndexItem", schema=ILateIndexItem, behaviors=[])
    registry = get_global_components()
    registry.registerUtility(factory, IResourceFactory, "LateIndexItem")

    def unregister():
        registry.unregisterUtility(factory, IResourceFactory, "LateIndexItem")
        # same as dyncontent does when it replaces a content type
        FACTORY_CACHE.pop("LateIndexItem", None)

    return unregister


@pytest.mark.parametrize("lookup_name", ["definition", "postgres"])
async def test_unknown_index_does_not_rescan(dummy_guillotina, monkeypatch, lookup_name):
    from guillotina.catalog import utils
    from guillotina.contrib.catalog.pg.indexes import get_pg_index, get_pg_indexes

    get_pg_indexes()
    calls = []
    original = utils.get_index_fields

    def spy(type_name):
        calls.append(type_name)
        return original(type_name)

    monkeypatch.setattr(utils, "get_index_fields", spy)
    lookup = get_index_definition if lookup_name == "definition" else get_pg_index
    assert lookup("unknown_index_one") is None
    assert lookup("unknown_index_two") is None
    assert calls == []


async def test_definition_refresh_updates_pg_cache(dummy_guillotina):
    from guillotina.contrib.catalog.pg.indexes import BooleanIndex, KeywordIndex, get_pg_index, get_pg_indexes

    unregister = _register_late_factory("keyword")
    try:
        get_pg_indexes()
        assert isinstance(get_pg_index("late_index_name"), KeywordIndex)
        unregister()
        unregister = _register_late_factory("boolean", extra_index=True)
        assert get_index_definition("late_extra_index")["type"] == "keyword"
        assert isinstance(get_pg_index("late_index_name"), BooleanIndex)
    finally:
        unregister()
        list(iter_indexes())
        get_pg_indexes()


async def test_pg_lookup_after_replacement_on_definition_cache_hit(dummy_guillotina):
    from guillotina.contrib.catalog.pg.indexes import BooleanIndex, get_pg_index, get_pg_indexes

    unregister = _register_late_factory("keyword")
    try:
        # only the definition cache is warm for this index
        assert get_index_definition("late_index_name")["type"] == "keyword"
        unregister()
        unregister = _register_late_factory("boolean")
        assert get_index_definition("late_index_name")["type"] == "boolean"
        assert isinstance(get_pg_index("late_index_name"), BooleanIndex)
    finally:
        unregister()
        list(iter_indexes())
        get_pg_indexes()


async def test_registry_signature_keeps_replaced_factories_alive(dummy_guillotina):
    from guillotina.catalog import utils

    unregister = _register_late_factory("keyword")
    try:
        list(iter_indexes())
        old = utils._cached_signature[0]["LateIndexItem"]
        unregister()
        unregister = _register_late_factory("keyword")
        assert utils._cached_signature[0]["LateIndexItem"] is old
        assert utils._registry_signature() != utils._cached_signature
    finally:
        unregister()
        list(iter_indexes())


async def test_index_lookups_find_types_registered_after_cache(dummy_guillotina):
    from guillotina.contrib.catalog.pg.indexes import KeywordIndex, get_pg_index, get_pg_indexes

    list(iter_indexes())  # warm both caches
    get_pg_indexes()
    unregister = _register_late_factory("keyword")
    try:
        # direct lookups, without a full scan first
        assert get_index_definition("late_index_name")["type"] == "keyword"
        assert isinstance(get_pg_index("late_index_name"), KeywordIndex)
        names = [name for name, _ in iter_indexes()]
        assert "late_index_name" in names
        assert len(names) == len(set(names))
    finally:
        unregister()
        list(iter_indexes())
        get_pg_indexes()


async def test_full_scan_refreshes_replaced_types(dummy_guillotina):
    from guillotina.contrib.catalog.pg.indexes import BooleanIndex, get_pg_index, get_pg_indexes

    unregister = _register_late_factory("keyword")
    try:
        assert get_index_definition("late_index_name")["type"] == "keyword"
        get_pg_indexes()
    finally:
        unregister()
    unregister = _register_late_factory("boolean")
    try:
        assert dict(iter_indexes())["late_index_name"]["type"] == "boolean"
        assert get_index_definition("late_index_name")["type"] == "boolean"
        get_pg_indexes()
        assert isinstance(get_pg_index("late_index_name"), BooleanIndex)
    finally:
        unregister()
        list(iter_indexes())
        get_pg_indexes()
    assert get_index_definition("late_index_name") is None


async def test_get_index_data_uses_index_name(dummy_txn_root):
    container = await create_content("Container", id="guillotina", title="Guillotina")
    container.__name__ = "guillotina"
    ob = await create_content("RenamedIndexItem", id="foobar", renamed_field="value")
    fields = await ICatalogDataAdapter(ob)()
    assert fields["custom_renamed_field"] == "value"
    assert "renamed_field" not in fields


async def test_get_index_data(dummy_txn_root):

    async with dummy_txn_root:
        container = await create_content("Container", id="guillotina", title="Guillotina")
        container.__name__ = "guillotina"

        ob = await create_content("Item", id="foobar")

        data = ICatalogDataAdapter(ob)
        fields = await data()

        assert "type_name" in fields
        assert "uuid" in fields
        assert "path" in fields
        assert "title" in fields


async def test_get_index_data_with_accessors(dummy_txn_root):
    async with dummy_txn_root:
        container = await create_content("Container", id="guillotina", title="Guillotina")
        container.__name__ = "guillotina"

        ob = await create_content("Example", id="foobar", categories=[{"label": "foo", "number": 1}])

        data = ICatalogDataAdapter(ob)
        fields = await data()

        for field_name in (
            "categories_accessor",
            "foobar_accessor",
            "type_name",
            "categories",
            "uuid",
            "path",
            "title",
            "tid",
        ):
            assert field_name in fields

        # now only with indexes specified
        data = ICatalogDataAdapter(ob)
        fields = await data(indexes=["categories"])
        # but should also pull in `foobar_accessor` because it does not
        # have a field specified for it.
        for field_name in (
            "categories_accessor",
            "foobar_accessor",
            "type_name",
            "categories",
            "uuid",
            "tid",
        ):
            assert field_name in fields
        assert "title" not in fields


async def test_override_index_directive(dummy_txn_root):
    container = await create_content("Container", id="guillotina", title="Guillotina")
    container.__name__ = "guillotina"

    ob = await create_content("CustomItem", id="foobar", title="Test")
    data = ICatalogDataAdapter(ob)
    fields = await data()
    assert fields["title"] == "The title is: Test"  # Good, uses the custom accessor

    ob = await create_content("Item", id="foobar", title="Test")
    data = ICatalogDataAdapter(ob)
    fields = await data(indexes=["title"])
    assert fields["title"] == "Test"
    # E       AssertionError: assert 'The title is: Test' == 'Test'
    # E         - The title is: Test
    # E         + Test


async def test_registered_base_utility(dummy_guillotina):
    util = query_utility(ICatalogUtility)
    assert util is not None


async def test_get_security_data(dummy_guillotina):
    ob = test_utils.create_content()
    adapter = get_adapter(ob, ISecurityInfo)
    data = adapter()
    assert "id" in data
    assert "access_users" in data
    assert "access_roles" in data


async def test_get_data_uses_indexes_param(dummy_txn_root):
    async with dummy_txn_root:
        util = query_utility(ICatalogUtility)
        container = await create_content("Container", id="guillotina", title="Guillotina")
        container.__name__ = "guillotina"
        ob = await create_content("Item", id="foobar")
        data = await util.get_data(ob, indexes=["title"])
        assert len(data) == 8  # @uid, type_name, etc always returned
        data = await util.get_data(ob, indexes=["title", "id"])
        assert len(data) == 9

        data = await util.get_data(ob)
        assert len(data) > 10


async def test_modified_event_gathers_all_index_data(dummy_guillotina):
    container = await create_content("Container", id="guillotina", title="Guillotina")
    container.__name__ = "guillotina"
    task_vars.container.set(container)
    ob = await create_content("Item", id="foobar")
    ob.__uuid__ = "foobar"
    await notify(ObjectModifiedEvent(ob, payload={"title": "", "id": ""}))
    fut = index.get_indexer()

    assert len(fut.update["foobar"]) == 9

    await notify(ObjectModifiedEvent(ob, payload={"creation_date": ""}))
    assert "modification_date" in fut.update["foobar"]
    assert len(fut.update["foobar"]) == 10


@pytest.mark.app_settings(PG_CATALOG_SETTINGS)
@pytest.mark.skipif(NOT_POSTGRES, reason="Only PG")
async def test_search_count_endpoint(container_requester):
    async with container_requester as requester:
        await requester("POST", "/db/guillotina", data=json.dumps({"@type": "Item"}))
        response, status = await requester("GET", "/db/guillotina/@search")
        assert status == 200
        assert len(response["items"]) == 1
        _, status = await requester(
            "POST", "/db/guillotina", data=json.dumps({"@type": "Folder", "id": "folder"})
        )
        assert status == 201
        _, status = await requester(
            "POST", "/db/guillotina", data=json.dumps({"@type": "Folder", "id": "folder2"})
        )
        assert status == 201
        await requester("POST", "/db/guillotina/folder", data=json.dumps({"@type": "Item"}))
        await requester(
            "POST", "/db/guillotina/folder2", data=json.dumps({"@type": "Item", "id": "foo_item"})
        )
        response, status = await requester("GET", "/db/guillotina/@search?type_name=Item")
        assert response["items_total"] == 3
        response, status = await requester("GET", "/db/guillotina/@count?type_name=Item")
        assert response == 3
        response, status = await requester("GET", "/db/guillotina/folder/@search?type_name=Item")
        assert response["items_total"] == 1
        response, status = await requester("GET", "/db/guillotina/folder/@count?type_name=Item")
        assert status == 200
        assert response == 1
        response, status = await requester("GET", "/db/guillotina/folder2/foo_item/@count")
        assert status == 200
        assert response == 0


@pytest.mark.skipif(not NOT_POSTGRES, reason="Only not PG")
async def test_search_count_endpoint_no_pg(container_requester):
    async with container_requester as requester:
        response, status = await requester("GET", "/db/guillotina/@search")
        assert status == 200
        assert len(response["items"]) == 0
        response, status = await requester("GET", "/db/guillotina/@count")
        assert status == 200
        assert response == 0


@pytest.mark.app_settings(PG_CATALOG_SETTINGS)
@pytest.mark.skipif(NOT_POSTGRES, reason="Only PG")
async def test_search_endpoint_order_by(container_requester):
    async with container_requester as requester:
        await requester(
            "POST",
            "/db/guillotina",
            data=json.dumps({"@type": "Example", "title": "title1", "int_field": 400, "float_field": 200.5}),
        )
        await requester(
            "POST",
            "/db/guillotina",
            data=json.dumps({"@type": "Example", "title": "title2", "int_field": 20, "float_field": 70.5}),
        )
        await requester(
            "POST",
            "/db/guillotina",
            data=json.dumps({"@type": "Example", "title": "title3", "int_field": 60, "float_field": 9.5}),
        )
        response, status = await requester("GET", "/db/guillotina/@search?_sort_asc=int_field")
        assert status == 200
        assert len(response["items"]) == 3
        assert response["items"][0]["title"] == "title2"
        assert response["items"][1]["title"] == "title3"
        assert response["items"][2]["title"] == "title1"

        response, status = await requester("GET", "/db/guillotina/@search?_sort_des=int_field")
        assert status == 200
        assert len(response["items"]) == 3
        assert response["items"][0]["title"] == "title1"
        assert response["items"][1]["title"] == "title3"
        assert response["items"][2]["title"] == "title2"

        response, status = await requester("GET", "/db/guillotina/@search?_sort_asc=float_field")
        assert status == 200
        assert len(response["items"]) == 3
        assert response["items"][0]["title"] == "title3"
        assert response["items"][1]["title"] == "title2"
        assert response["items"][2]["title"] == "title1"

        response, status = await requester("GET", "/db/guillotina/@search?_sort_des=float_field")
        assert status == 200
        assert len(response["items"]) == 3
        assert response["items"][0]["title"] == "title1"
        assert response["items"][1]["title"] == "title2"
        assert response["items"][2]["title"] == "title3"


@pytest.mark.app_settings(PG_CATALOG_SETTINGS)
@pytest.mark.skipif(NOT_POSTGRES, reason="Only PG")
async def test_search_endpoint_or_operator(container_requester):
    async with container_requester as requester:
        await requester("POST", "/db/guillotina", data=json.dumps({"@type": "Item", "title": "First item"}))
        await requester("POST", "/db/guillotina", data=json.dumps({"@type": "Item", "title": "Second item"}))
        await requester("POST", "/db/guillotina", data=json.dumps({"@type": "Item", "title": "Third item"}))

        for _ in range(20):
            await requester(
                "POST", "/db/guillotina", data=json.dumps({"@type": "Folder", "title": "Folder item"})
            )

        response, status = await requester("GET", "/db/guillotina/@search")
        assert status == 200
        assert len(response["items"]) == 20
        assert response["items_total"] == 23

        response, status = await requester(
            "GET", "/db/guillotina/@search?title__or=title%3DFolder%26title%3DSecond item"
        )
        assert status == 200
        assert len(response["items"]) == 20
        assert response["items_total"] == 21

        response, status = await requester(
            "GET", "/db/guillotina/@search?title__or=title%3DFirst item%26title%3DSecond item"
        )
        assert status == 200
        assert len(response["items"]) == 2
        assert response["items_total"] == 2


@pytest.mark.app_settings(PG_CATALOG_SETTINGS)
@pytest.mark.skipif(NOT_POSTGRES, reason="Only PG")
async def test_search_endpoint_null_operator(container_requester):
    async with container_requester as requester:
        await requester("POST", "/db/guillotina", data=json.dumps({"@type": "Item", "title": "First item"}))
        await requester("POST", "/db/guillotina", data=json.dumps({"@type": "Item", "title": None}))
        await requester("POST", "/db/guillotina", data=json.dumps({"@type": "Item", "title": "Third item"}))

        await requester(
            "POST",
            "/db/guillotina",
            data=json.dumps({"@type": "Example", "title": "title1", "int_field": None, "float_field": 200.5}),
        )
        await requester(
            "POST",
            "/db/guillotina",
            data=json.dumps({"@type": "Example", "title": None, "int_field": 20, "float_field": None}),
        )
        await requester(
            "POST",
            "/db/guillotina",
            data=json.dumps({"@type": "Example", "title": "title3", "int_field": 20, "float_field": 70.5}),
        )

        response, status = await requester("GET", "/db/guillotina/@search?title=null")
        assert status == 200
        assert len(response["items"]) == 2

        response, status = await requester("GET", "/db/guillotina/@search?title__not=null")
        assert status == 200
        assert len(response["items"]) == 4

        response, status = await requester("GET", "/db/guillotina/@search?type_name=Example&int_field=null")
        assert status == 200
        assert len(response["items"]) == 1

        response, status = await requester(
            "GET", "/db/guillotina/@search?type_name=Example&int_field__not=null"
        )
        assert status == 200
        assert len(response["items"]) == 2

        response, status = await requester("GET", "/db/guillotina/@search?type_name=Example&float_field=null")
        assert status == 200
        assert len(response["items"]) == 1

        response, status = await requester(
            "GET", "/db/guillotina/@search?type_name=Example&float_field__not=null"
        )
        assert status == 200
        assert len(response["items"]) == 2


@pytest.mark.app_settings(PG_CATALOG_SETTINGS)
@pytest.mark.skipif(NOT_POSTGRES, reason="Only PG")
async def test_search_searchable_text(container_requester):
    async with container_requester as requester:
        await requester("POST", "/db/guillotina", data=json.dumps({"@type": "Item", "title": "First item"}))
        await requester("POST", "/db/guillotina", data=json.dumps({"@type": "Item", "title": "Second item"}))
        await requester("POST", "/db/guillotina", data=json.dumps({"@type": "Item", "title": "Third item"}))

        response, status = await requester("GET", "/db/guillotina/@search?SearchableText=item")
        assert status == 200
        assert len(response["items"]) == 3

        response, status = await requester("GET", "/db/guillotina/@search?SearchableText=Third")
        assert status == 200
        assert len(response["items"]) == 1


async def test_search_post_endpoint(container_requester):
    async with container_requester as requester:
        response, status = await requester("POST", "/db/guillotina/@search", data="{}")
        assert status == 200


async def test_reindex_endpoint(container_requester):
    async with container_requester as requester:
        response, status = await requester("POST", "/db/guillotina/@catalog-reindex", data="{}")
        assert status == 200


async def test_async_reindex_endpoint(container_requester):
    async with container_requester as requester:
        response, status = await requester("POST", "/db/guillotina/@async-catalog-reindex", data="{}")
        assert status == 200


async def test_create_catalog(container_requester):
    async with container_requester as requester:
        response, status = await requester("POST", "/db/guillotina/@catalog", data="{}")
        assert status == 200
        response, status = await requester("DELETE", "/db/guillotina/@catalog")
        assert status == 200


@pytest.mark.skipif(NOT_POSTGRES, reason="Only PG")
async def test_query_stored_json(container_requester):
    async with container_requester as requester:
        await requester(
            "POST", "/db/guillotina/", data=json.dumps({"@type": "Item", "title": "Item1", "id": "item1"})
        )
        await requester(
            "POST", "/db/guillotina/", data=json.dumps({"@type": "Item", "title": "Item2", "id": "item2"})
        )

        async with requester.db.storage.pool.acquire() as conn:
            result = await conn.fetch(
                """
    select json from {0}
    where json->>'type_name' = 'Item' AND json->>'container_id' = 'guillotina'
    order by json->>'id'
    """.format(
                    requester.db.storage._objects_table_name
                )
            )
            print(f"{result}")
            assert len(result) == 2
            assert json.loads(result[0]["json"])["id"] == "item1"
            assert json.loads(result[1]["json"])["id"] == "item2"

            result = await conn.fetch(
                """
    select json from {0}
    where json->>'id' = 'item1' AND json->>'container_id' = 'guillotina'
    """.format(
                    requester.db.storage._objects_table_name
                )
            )
            assert len(result) == 1


@pytest.mark.app_settings(PG_CATALOG_SETTINGS)
@pytest.mark.skipif(NOT_POSTGRES, reason="Only PG")
async def test_query_pg_catalog(container_requester):
    from guillotina.contrib.catalog.pg.utility import PGSearchUtility

    async with container_requester as requester:
        await requester(
            "POST", "/db/guillotina/", data=json.dumps({"@type": "Folder", "title": "Folder", "id": "folder"})
        )
        await requester(
            "POST",
            "/db/guillotina/",
            data=json.dumps({"@type": "Folder", "title": "Folder2", "id": "folder2"}),
        )
        await requester(
            "POST",
            "/db/guillotina/folder",
            data=json.dumps({"@type": "Item", "title": "Item1", "id": "item1"}),
        )
        await requester(
            "POST",
            "/db/guillotina/folder2",
            data=json.dumps({"@type": "Item", "title": "Item2", "id": "item2"}),
        )

        async with requester.db.get_transaction_manager() as tm, await tm.begin():
            test_utils.login()
            root = await tm.get_root()
            container = await root.async_get("guillotina")

            util = PGSearchUtility()
            await util.initialize()
            results = await util.search(container, {"id": "item1"})
            assert len(results["items"]) == 1

            results = await util.search(container, {"_size": "1"})
            assert len(results["items"]) == 1
            results = await util.search(container, {"_size": "1", "_from": "1"})
            assert len(results["items"]) == 1

            results = await util.query_aggregation(container, {"_metadata": "title"})
            assert len(results["items"]) == 4
            assert results["items"][0][0] == "Folder"

            results = await util.query_aggregation(container, {"_metadata": ["title", "creators"]})
            assert len(results["items"]) == 4
            assert results["items"][0][1][0] == "root"

            results = await util.query_aggregation(container, {"_metadata": ["creators"]})
            assert len(results["items"]) == 1
            assert results["items"][0][0][0] == "root"

            results = await util.query_aggregation(
                container, {"_metadata": ["title", "creators"], "title__eq": "Item2"}
            )
            assert len(results["items"]) == 1
            assert results["items"][0][1][0] == "root"
            folder = await container.async_get("folder")
            results = await util.search(folder, {"type_name": "Item"})
            assert results["items_total"] == 1
            results = await util.search(container, {"type_name": "Item"})
            assert results["items_total"] == 2
            results = await util.search(container, {"type_name": "Item", "path__starts": "/folder"})
            assert results["items_total"] == 2
            results = await util.search(container, {"type_name": "Item", "path__starts": "/folder/"})
            assert results["items_total"] == 1

        resp, status = await requester(
            "GET",
            "/db/guillotina/@aggregation?title__eq=Item2&_metadata=title,creators",
        )
        assert status == 200
        assert resp == {
            "title": {"items": {"Item2": 1}, "total": 1},
            "creators": {"items": {"root": 1}, "total": 1},
        }


@pytest.mark.app_settings(PG_CATALOG_SETTINGS)
@pytest.mark.skipif(NOT_POSTGRES, reason="Only PG")
async def test_fulltext_query_pg_catalog(container_requester):
    from guillotina.contrib.catalog.pg.utility import PGSearchUtility

    async with container_requester as requester:
        await requester(
            "POST",
            "/db/guillotina/",
            data=json.dumps({"@type": "Item", "id": "item1", "title": "Something interesting about foobar"}),
        )
        await requester(
            "POST",
            "/db/guillotina/",
            data=json.dumps({"@type": "Item", "title": "Something else", "id": "item2"}),
        )

        async with requester.db.get_transaction_manager() as tm, await tm.begin():
            test_utils.login()
            root = await tm.get_root()
            container = await root.async_get("guillotina")

            util = PGSearchUtility()
            await util.initialize()
            results = await util.search(container, {"title": "something"})
            assert len(results["items"]) == 2
            results = await util.search(container, {"title": "interesting"})
            assert len(results["items"]) == 1

            results = await util.search(container, {"title": "interest"})
            assert len(results["items"]) == 1
            results = await util.search(container, {"title": "someth"})
            assert len(results["items"]) == 2


@pytest.mark.app_settings(PG_CATALOG_SETTINGS)
@pytest.mark.skipif(NOT_POSTGRES, reason="Only PG")
async def test_fulltext_query_pg_catalog_lang(container_requester):
    from guillotina.contrib.catalog.pg.utility import PGSearchUtility

    async with container_requester as requester:
        await requester(
            "POST",
            "/db/guillotina/",
            data=json.dumps({"@type": "Item", "id": "item1", "title": "Something Grande Casa foobar"}),
        )
        await requester(
            "POST",
            "/db/guillotina/",
            data=json.dumps({"@type": "Item", "title": "Something Grande", "id": "item2"}),
        )

        async with requester.db.get_transaction_manager() as tm, await tm.begin():
            test_utils.login()
            root = await tm.get_root()
            container = await root.async_get("guillotina")

            util = PGSearchUtility()
            await util.initialize()
            results = await util.search(container, {"title": "Grande"})
            assert len(results["items"]) == 2
            results = await util.search(container, {"title": "Casa"})
            assert len(results["items"]) == 1


@pytest.mark.app_settings(PG_CATALOG_SETTINGS)
@pytest.mark.skipif(NOT_POSTGRES, reason="Only PG")
async def test_fulltext_query_pg_catalog_order(container_requester):
    from guillotina.contrib.catalog.pg.utility import PGSearchUtility

    async with container_requester as requester:
        await requester(
            "POST",
            "/db/guillotina/",
            data=json.dumps({"@type": "Item", "id": "item1", "title": "Something interesting"}),
        )
        await requester(
            "POST",
            "/db/guillotina/",
            data=json.dumps(
                {"@type": "Item", "title": "Something else something foobar something", "id": "item2"}
            ),
        )

        async with requester.db.get_transaction_manager() as tm, await tm.begin():
            test_utils.login()
            root = await tm.get_root()
            container = await root.async_get("guillotina")

            util = PGSearchUtility()
            await util.initialize()
            results = await util.search(container, {"title": "something", "_sort_asc": "title"})
            assert results["items"][0]["title"] == "Something interesting"
            assert len(results["items"]) == 2

            results = await util.search(container, {"_sort_asc": "title"})
            assert results["items"][0]["title"] == "Something else something foobar something"
            assert len(results["items"]) == 2


@pytest.mark.app_settings(PG_CATALOG_SETTINGS)
@pytest.mark.skipif(NOT_POSTGRES, reason="Only PG")
async def test_date_query_pg_catalog_sort(container_requester):
    from guillotina.contrib.catalog.pg.utility import PGSearchUtility

    async with container_requester as requester:
        await requester(
            "POST",
            "/db/guillotina/",
            data=json.dumps({"@type": "Item", "id": "item1", "title": "Something interesting"}),
        )
        await requester(
            "POST",
            "/db/guillotina/",
            data=json.dumps(
                {"@type": "Item", "title": "Something else something foobar something", "id": "item2"}
            ),
        )

        async with requester.db.get_transaction_manager() as tm, await tm.begin():
            test_utils.login()
            root = await tm.get_root()
            container = await root.async_get("guillotina")

            util = PGSearchUtility()
            await util.initialize()
            results = await util.search(
                container, {"creation_date__gt": "1/1/1900", "_sort_asc": "creation_date"}
            )
            assert len(results["items"]) == 2

            results = await util.search(
                container, {"creation_date__gt": "1/1/3000", "_sort_asc": "creation_date"}
            )
            assert len(results["items"]) == 0


@pytest.mark.app_settings({**PG_CATALOG_SETTINGS, "catalog_max_results": 136})
@pytest.mark.skipif(NOT_POSTGRES, reason="Only PG")
@pytest.mark.parametrize("direction", ["asc", "des"])
@pytest.mark.parametrize("sort_field", ["creation_date", "title", "missing_sort_field"])
async def test_search_pagination_with_tied_sort_values(container_requester, direction, sort_field):
    """Pages must not omit or repeat objects sharing the requested sort value."""
    count = 136
    page_size = 12
    async with container_requester as requester:
        expected_uids = set()
        for number in range(count):
            response, status = await requester(
                "POST",
                "/db/guillotina/",
                data=json.dumps(
                    {
                        "@type": "Item",
                        "id": f"performance-{number:03d}",
                        "title": "Simultaneous performance",
                        "creation_date": f"2026-10-16T{18 + number % 2}:00:00+00:00",
                    }
                ),
            )
            assert status == 201
            expected_uids.add(response["@uid"])

        query = f"/db/guillotina/@search?type_name=Item&_sort_{direction}={sort_field}"
        if sort_field == "title":
            # Exercise tied full-text scores as well as tied dates and NULLs.
            query += "&title=simultaneous"
        whole, status = await requester("GET", f"{query}&b_size={count}")
        assert status == 200
        assert whole["items_total"] == count
        assert {item["@uid"] for item in whole["items"]} == expected_uids
        assert len({item["creation_date"] for item in whole["items"]}) == 2

        items = []
        for offset in range(0, count, page_size):
            page, status = await requester("GET", f"{query}&b_size={page_size}&b_start={offset}")
            assert status == 200
            assert page["items_total"] == count
            assert len(page["items"]) == min(page_size, count - offset)
            items.extend(page["items"])

        uids = [item["@uid"] for item in items]
        missing = expected_uids - set(uids)
        assert (
            len(uids) == len(set(uids)) == count
        ), f"{len(uids)} rows, {len(set(uids))} distinct IDs, {len(missing)} missing"
        assert set(uids) == expected_uids
        assert uids == [item["@uid"] for item in whole["items"]]
        if sort_field == "creation_date":
            dates = [item["creation_date"] for item in items]
            assert dates == sorted(dates, reverse=direction == "des")


@pytest.mark.app_settings(PG_CATALOG_SETTINGS)
@pytest.mark.skipif(NOT_POSTGRES, reason="Only PG")
async def test_build_pg_query(dummy_guillotina):
    from guillotina.contrib.catalog.pg.utility import PGSearchUtility

    util = PGSearchUtility()
    with mocks.MockTransaction():
        content = test_utils.create_content(Container)
        query = parse_query(content, {"uuid": content.uuid}, util)
        assert content.uuid == query["wheres_arguments"][0]
        assert "json->'uuid'" in query["wheres"][0]


async def test_parse_bbb_plone(dummy_guillotina):
    from guillotina.catalog.parser import BaseParser

    content = test_utils.create_content(Container)
    parser = BaseParser(None, content)
    result = parser(
        {"portal_type": "Folder", "SearchableText": "foobar", "b_size": 45, "b_start": 50, "path.depth": 2}
    )
    assert "searchabletext__or" in result["params"]
    assert "title__in" in result["params"]["searchabletext__or"]
    assert "depth" in result["params"]
    assert "type_name" in result["params"]
    assert "portal_type" not in result["params"]
    assert result["_from"] == 50
    assert result["size"] == 45


async def test_parse_base():
    from guillotina.catalog.parser import BaseParser

    content = test_utils.create_content(Container)
    parser = BaseParser(None, content)
    result = parser({"_from": 5, "_sort_asc": "modification_date", "path__starts": "foo/bar"})
    assert result["_from"] == 5
    assert result["sort_on"] == "modification_date"
    assert result["sort_dir"] == "ASC"
    assert result["params"]["path__starts"] == "/foo/bar"

    result = parser({"_from": 5, "_sort_asc": "modification_date", "path__starts": "foo/bar/"})
    assert result["params"]["path__starts"] == "/foo/bar/"

    result = parser({"_sort_des": "modification_date"})
    assert result["sort_on"] == "modification_date"
    assert result["sort_dir"] == "DESC"

    result = parser({"_metadata": "modification_date"})
    result["metadata"] == ["modification_date"]
    result = parser({"_metadata": "_all"})
    result["metadata"] is None

    result = parser({"_metadata_not": "modification_date"})
    result["excluded_metadata"] == ["modification_date"]


async def test_basic_index_generator():
    from guillotina.contrib.catalog.pg.indexes import BasicJsonIndex

    index = BasicJsonIndex("foobar")
    assert "json->'" in index.where("foobar", "?")
    assert "json->>'" in index.where("foobar", "=")


async def test_pg_field_parser(dummy_guillotina):
    from guillotina.contrib.catalog.pg.parser import Parser

    content = test_utils.create_content(Container)
    parser = Parser(None, content)

    # test convert operators
    for q1, q2 in (("gte", ">="), ("gt", ">"), ("eq", "="), ("lte", "<="), ("not", "!="), ("lt", "<")):
        where, value, select, field = parser.process_queried_field(f"depth__{q1}", "2")
        assert f" {q2} " in where
        assert value == [2]

    # bad int
    assert parser.process_queried_field(f"depth__{q1}", "foobar") is None

    # convert bool
    where, value, select, field = parser.process_queried_field(f"boolean_field", "true")
    assert value == [True]
    where, value, select, field = parser.process_queried_field(f"boolean_field", "false")
    assert value == [False]

    # none for invalid
    assert parser.process_queried_field(f"foobar", None) is None

    # convert to list
    where, value, select, field = parser.process_queried_field(f"tags__in", "foo,bar")
    assert value == [["foo", "bar"]]
    assert " ?| " in where

    where, value, select, field = parser.process_queried_field(f"tags", "bar")
    assert " ? " in where

    where, value, select, field = parser.process_queried_field(f"tags", ["foo", "bar"])
    assert " ?| " in where

    # date parsing
    where, value, select, field = parser.process_queried_field(
        f"creation_date__gte", "2019-06-15T18:37:31.008359+00:00"
    )
    assert isinstance(value[0], datetime)

    # path
    where, value, select, field = parser.process_queried_field(f"path", "/foo/bar")
    assert "substring(json->>" in where

    # ft
    where, value, select, field = parser.process_queried_field(f"title", "foobar")
    assert "to_tsvector" in where


@pytest.mark.app_settings(PG_CATALOG_SETTINGS)
@pytest.mark.skipif(NOT_POSTGRES, reason="Only PG")
async def test_parse_metadata(dummy_guillotina):
    from guillotina.contrib.catalog.pg.utility import PGSearchUtility

    util = PGSearchUtility()
    with mocks.MockTransaction():
        content = test_utils.create_content(Container)
        query = parse_query(content, {"_metadata": "foobar"})
        result = util.load_meatdata(query, {"foobar": "foobar", "blah": "blah"})
        assert result == {"foobar": "foobar"}

        query = parse_query(content, {"_metadata_not": "foobar"})
        result = util.load_meatdata(query, {"foobar": "foobar", "blah": "blah"})
        assert result == {"blah": "blah"}


@pytest.mark.app_settings(PG_CATALOG_SETTINGS)
@pytest.mark.skipif(NOT_POSTGRES, reason="Only PG")
async def test_not_in(container_requester):

    async with container_requester as requester:
        await requester(
            "POST",
            "/db/guillotina/",
            data=json.dumps({"@type": "Item", "id": "item1", "title": "Something interesting"}),
        )
        await requester(
            "POST",
            "/db/guillotina/",
            data=json.dumps(
                {"@type": "Item", "title": "Something else something foobar something", "id": "item2"}
            ),
        )
        await requester(
            "POST",
            "/db/guillotina/",
            data=json.dumps(
                {"@type": "Item", "title": "Something else something foobar something", "id": "item3"}
            ),
        )

        async with requester.db.get_transaction_manager() as tm, await tm.begin():
            test_utils.login()
            root = await tm.get_root()
            container = await root.async_get("guillotina")
            util = query_utility(ICatalogUtility)
            results = await util.search(container, {"id__not": "item1"})
            assert len(results["items"]) == 2

            util = query_utility(ICatalogUtility)
            results = await util.search(container, {"type_name__not": "Item"})
            assert len(results["items"]) == 0
