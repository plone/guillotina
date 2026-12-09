import logging
import typing

from guillotina import app_settings
from guillotina.catalog.types import BasicParsedQueryInfo
from guillotina.component import get_utilities_for, get_utility, query_multi_adapter, query_utility
from guillotina.content import IResourceFactory, get_all_possible_schemas_for_type
from guillotina.directives import index_field, merged_tagged_value_dict, merged_tagged_value_list, metadata
from guillotina.interfaces import IBehavior, ICatalogUtility, ISearchParser
from guillotina.transactions import transaction
from guillotina.utils import execute


logger = logging.getLogger("guillotina")


def get_index_fields(type_name):
    mapping = {}
    for schema in get_all_possible_schemas_for_type(type_name):
        # create mapping for content type
        mapping.update(merged_tagged_value_dict(schema, index_field.key))
    return mapping


def get_metadata_fields(type_name):
    fields = []
    for schema in get_all_possible_schemas_for_type(type_name):
        # create mapping for content type
        fields.extend(merged_tagged_value_list(schema, metadata.key))
    return fields


def reindex_in_future(context, security=False):
    """
    Function to reindex a tree of content in the catalog.
    """
    search = query_utility(ICatalogUtility)
    if search is not None:
        execute.in_pool(_reindex_all_content, search, context, security).after_request()


async def _reindex_all_content(search, context, security):
    async with transaction():
        await search.reindex_all_content(context, security)


_cached_indexes: typing.Dict[str, typing.Dict] = {}
_cached_signature = None
index_generation = 0


def _registry_signature():
    # Keeps the utilities alive and compares them by identity, so a replaced
    # factory is detected even if it reuses the address of the old one.
    return tuple(dict(get_utilities_for(interface)) for interface in (IResourceFactory, IBehavior))


def cached_index_definitions():
    return _cached_indexes.items()


def iter_indexes(invalidate=False) -> typing.Iterator[typing.Tuple[str, typing.Dict]]:
    """
    {
        "access_users": ["root"],
        "uuid":"a037df9fa3624b5fb09dbda1480f8210",
        "contributors":null,
        "created":"2017-03-16T08:46:00.633690-05:00",
        "portal_type":"Folder",
        "title":"Posts",
        "modified":"2017-03-16T08:46:00.633690-05:00",
        "depth":2,
        "subjects":null,
        "path":"/container/posts",
        "creators":null,
        "access_roles":["guillotina.SiteAdmin"],
        "parent_uuid":"8406d8b94d0e47bfa6cb0a82e531216b"
    }
    """
    # Every full iteration rescans the registry, so content types registered or
    # replaced after the cache was filled are reflected. Indexes are keyed by
    # ``index_name`` when the directive sets it, because that is the key the
    # catalog data adapter stores the value under. The first definition found for
    # a name wins, and the cache is replaced only once the scan is complete.
    # ``invalidate`` is kept for backwards compatibility.
    global _cached_signature, index_generation
    signature = _registry_signature()
    indexes: typing.Dict[str, typing.Dict] = {}
    for type_name, schema in get_utilities_for(IResourceFactory):
        for field_name, catalog_info in get_index_fields(type_name).items():
            indexes.setdefault(catalog_info.get("index_name", field_name), catalog_info)
    _cached_indexes.clear()
    _cached_indexes.update(indexes)
    _cached_signature = signature
    index_generation += 1
    for name, catalog_info in indexes.items():
        yield name, catalog_info


def get_index_definition(name):
    if _registry_signature() != _cached_signature:
        # Content types were added or replaced: the cached definitions may be
        # missing this index or hold a stale one.
        for _ in iter_indexes():
            pass
    return _cached_indexes.get(name)


def parse_query(context, query, util=None) -> typing.Optional[BasicParsedQueryInfo]:
    if util is None:
        util = get_utility(ICatalogUtility)
    parser = query_multi_adapter((util, context), ISearchParser, name=app_settings["search_parser"])
    if parser is None:
        logger.warning(f"No parser found for {util}")
        return None
    return parser(query)
