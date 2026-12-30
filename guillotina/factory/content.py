import asyncio
import logging
import time
import typing
from concurrent.futures import ThreadPoolExecutor

from zope.interface import alsoProvides, implementer

from guillotina._settings import app_settings
from guillotina.auth.users import RootUser
from guillotina.auth.validators import hash_password
from guillotina.component import get_adapter, get_global_components, get_utility, provide_utility
from guillotina.const import ROOT_ID
from guillotina.db.interfaces import IDatabaseManager, ITransaction, ITransactionManager, IWriter
from guillotina.db.transaction_manager import TransactionManager
from guillotina.exceptions import ConflictIdOnContainer
from guillotina.interfaces import IApplication, IDatabase
from guillotina.response import HTTPServiceUnavailable
from guillotina.transactions import get_transaction
from guillotina.utils import apply_coroutine, import_class, lazy_apply, list_or_dict_items, notice_on_error


logger = logging.getLogger("guillotina")


class StorageDatabases:
    """
    Mount the databases of the configured storages the first time they are requested.

    This runs during traversal, before authentication. The requested name is only
    compared with the names each storage reports, so it never becomes part of a
    connection string by itself, and unknown names or failures do not open a
    connection per request.
    """

    names_ttl = 5
    retry_after = 5

    def __init__(self, root: "ApplicationRoot"):
        self._root = root
        self._lock: typing.Optional[asyncio.Lock] = None
        self.forget()

    def forget(self) -> None:
        """Look up the names again on the next request"""
        self._configs: typing.Dict[str, typing.Dict] = {}
        self._expires = 0.0
        # Database name, or None when the names could not be read -> when to try again
        self._retry_at: typing.Dict[typing.Optional[str], float] = {}

    def _is_known_missing(self, name: str) -> bool:
        return time.monotonic() < self._expires and name not in self._configs

    def _check_available(self, name: str) -> None:
        now = time.monotonic()
        if any(now < self._retry_at.get(key, 0) for key in (None, name)):
            raise HTTPServiceUnavailable(content={"reason": "Database storage is not available"})

    def _failed(self, name: typing.Optional[str]) -> HTTPServiceUnavailable:
        logger.error("Error resolving a database from the configured storages", exc_info=True)
        self._retry_at[name] = time.monotonic() + self.retry_after
        return HTTPServiceUnavailable(content={"reason": "Database storage is not available"})

    def _get_manager(self, config: typing.Dict) -> IDatabaseManager:
        name = config.get("type", config["storage"])
        return get_adapter(self._root, IDatabaseManager, name=name, args=[config])

    async def _load_names(self) -> None:
        configs: typing.Dict[str, typing.Dict] = {}
        for _, config in list_or_dict_items(app_settings["storages"]):
            for name in await self._get_manager(config).get_names():
                configs.setdefault(name, config)
        self._configs = configs
        self._expires = time.monotonic() + self.names_ttl

    async def mount(self, name: str) -> typing.Optional[IDatabase]:
        if not app_settings["storages"] or self._is_known_missing(name):
            return None
        self._check_available(name)

        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            # Another request may have resolved it while this one was waiting
            if name in self._root:
                return self._root[name]
            if self._is_known_missing(name):
                return None
            self._check_available(name)

            try:
                # Also when the name is known: another worker may have deleted it
                await self._load_names()
            except Exception as exc:
                raise self._failed(None) from exc
            if name not in self._configs:
                return None
            try:
                return await self._get_manager(self._configs[name]).get_database(name)
            except Exception as exc:
                raise self._failed(name) from exc


@implementer(IApplication)
class ApplicationRoot:  # type: ignore
    root_user = None
    app = None  # set after app configuration is done

    def __init__(self, config_file, loop=None):
        self._items = {}
        self._config_file = config_file
        self._async_utilities = {}
        self._loop = loop
        self._executor = None
        self.storage_databases = StorageDatabases(self)

    @property
    def executor(self):
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=app_settings.get("thread_pool_workers", 32))
        return self._executor

    def add_async_utility(
        self, key: str, config: typing.Dict, loop: typing.Optional[asyncio.AbstractEventLoop] = None
    ) -> typing.Optional[typing.Tuple[typing.Any, typing.Optional[asyncio.Future]]]:
        if key in self._async_utilities:
            logger.warn(f"Utility already registered {key}")
            return None

        interface = import_class(config["provides"])
        factory = import_class(config["factory"])
        try:
            utility_object = lazy_apply(factory, config.get("settings", {}), loop=loop or self._loop)
        except Exception:
            logger.error("Error initializing utility {}".format(repr(factory)), exc_info=True)
            raise
        alsoProvides(utility_object, interface)
        kw = {}
        if "name" in config:
            kw["name"] = config["name"]
        provide_utility(utility_object, interface, **kw)
        if hasattr(utility_object, "initialize"):
            func = lazy_apply(utility_object.initialize, app=self.app)

            task = asyncio.ensure_future(notice_on_error(key, func), loop=loop or self._loop)
            self.add_async_task(key, task, config)
            return utility_object, task
        else:
            logger.info(f"No initialize method found on {utility_object} object")
            return None

    def add_async_task(self, ident: str, task: asyncio.Future, config: typing.Dict) -> None:
        if ident in self._async_utilities:
            raise KeyError("Already exist an async utility with this id")
        self._async_utilities[ident] = {"task": task, "config": config}

    def cancel_async_utility(self, ident: str):
        if ident in self._async_utilities:
            if self._async_utilities[ident]["task"] is not None:
                if not self._async_utilities[ident]["task"].done():
                    self._async_utilities[ident]["task"].cancel()
        else:
            raise KeyError("Ident does not exist as utility")

    async def del_async_utility(self, key: str):
        self.cancel_async_utility(key)
        config = self._async_utilities[key]["config"]
        interface = import_class(config["provides"])
        if "name" in config:
            utility = get_utility(interface, name=config["name"])
        else:
            utility = get_utility(interface)
        if hasattr(utility, "finalize"):
            await lazy_apply(utility.finalize, app=self.app)
        gsm = get_global_components()
        gsm.unregisterUtility(utility, provided=interface)
        del self._async_utilities[key]

    def set_root_user(self, user):
        password = user["password"]
        if password:
            password = hash_password(password)
        self.root_user = RootUser(password)

    def __contains__(self, key):
        return True if key in self._items else False

    def __len__(self):
        return len(self._items)

    def __getitem__(self, key):
        return self._items[key]

    async def get(self, key):
        try:
            return self[key]
        except KeyError:
            pass

    def __delitem__(self, key):
        del self._items[key]

    def __iter__(self):
        return iter(self._items.items())

    def __setitem__(self, key, value):
        self._items[key] = value

    async def async_get(self, key, default=None, suppress_events=True):
        if key in self._items:
            return self._items[key]
        database = await self.storage_databases.mount(key)
        return default if database is None else database


@implementer(IDatabase)
class Database:
    def __init__(self, key, storage, klass=TransactionManager):
        """
        Create an object database.

        Database object is persistent through the application
        """
        self._storage = storage
        self.id = self.__db_id__ = key
        self._tm = None
        self.transaction_klass = klass

    @property
    def storage(self):
        return self._storage

    async def initialize(self):
        """
        create root object if necessary
        """
        tm = self.get_transaction_manager()
        txn = await tm.begin()

        try:
            await txn.initialize_tid()
            try:
                root = await tm._storage.load(txn, ROOT_ID)
            except KeyError:
                root = None

            if root is None:
                from guillotina.db.db import Root

                root = Root(self.__db_id__)
                try:
                    await tm._storage.store(ROOT_ID, None, IWriter(root), root, txn)
                    await tm.commit(txn=txn)
                except ConflictIdOnContainer:
                    # The root was created by another worker during startup.
                    await tm.abort(txn=txn)
                return

            root = app_settings["object_reader"](root)
            root.__txn__ = txn
            if root.__db_id__ is None:
                root.__db_id__ = self.__db_id__
                await tm._storage.store(ROOT_ID, root.__serial__, IWriter(root), root, txn)
        except BaseException:
            await tm.abort(txn=txn)
            raise
        await tm.commit(txn=txn)

    async def open(self):
        """Return a database Connection for use by application code."""
        return await self._storage.open()

    async def close(self, conn):
        await self._storage.close(conn)

    async def finalize(self):
        await self._storage.finalize()

    def get_transaction_manager(self) -> ITransactionManager:
        """
        New transaction manager for every request
        """
        if self._tm is None:
            self._tm = self.transaction_klass(self._storage, self)
        return self._tm

    def transaction(self):
        return self.get_transaction_manager().transaction()

    @property
    def __txn__(self) -> typing.Optional[ITransaction]:
        return get_transaction()

    async def get_root(self):
        try:
            return await self.__txn__.get(ROOT_ID)
        except KeyError:
            pass

    async def async_get(self, key, default=None, suppress_events=False):
        root = await self.get_root()
        if root is not None:
            return await root.async_get(key)
        return default

    async def async_keys(self):
        root = await self.get_root()
        if root is not None:
            return await root.__txn__.keys(root.__uuid__)
        return []

    async def async_set(self, key, value):
        root = await self.get_root()
        await root.async_set(key, value)

    async def async_del(self, key):
        root = await self.get_root()
        await apply_coroutine(root.__txn__.delete, await root.async_get(key))

    async def async_items(self):
        root = await self.get_root()
        if root is not None:
            async for key, value in root.__txn__.items(root):
                yield key, value

    async def async_contains(self, key):
        # is there any request active ? -> conn there
        root = await self.get_root()
        if root is not None:
            return await apply_coroutine(root.__txn__.contains, root.__uuid__, key)
        return False

    async def async_len(self):
        root = await self.get_root()
        if root is not None:
            return await apply_coroutine(root.__txn__.len, root.__uuid__)
        return 0
