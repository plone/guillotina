import logging
import typing

from guillotina import app_settings
from guillotina.catalog.types import BasicParsedQueryInfo
from guillotina.component import get_utilities_for, get_utility, query_multi_adapter, query_utility
from guillotina.content import IResourceFactory, get_all_possible_schemas_for_type
from guillotina.directives import index_field, merged_tagged_value_dict, merged_tagged_value_list, metadata
from guillotina.interfaces import ICatalogUtility, ISearchParser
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
    if invalidate:
        _cached_indexes.clear()
    for f, v in list(_cached_indexes.items()):
        yield f, v

    # Always scan the registry too, so content types registered after the cache
    # was filled are still discovered. Indexes are keyed by ``index_name`` when the
    # directive sets it, because that is the key the catalog data adapter stores
    # the value under.
    for type_name, schema in get_utilities_for(IResourceFactory):
        for field_name, catalog_info in get_index_fields(type_name).items():
            index_name = catalog_info.get("index_name", field_name)
            if index_name in _cached_indexes:
                continue
            _cached_indexes[index_name] = catalog_info
            yield index_name, catalog_info


def get_index_definition(name):
    if name not in _cached_indexes:
        # a full iteration also registers indexes of content types added later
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
