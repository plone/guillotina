import copy
import json
import os

import pytest

from . import settings


pytestmark = pytest.mark.asyncio

NOT_POSTGRES = os.environ.get("DATABASE", "DUMMY") in ("cockroachdb", "DUMMY")
PG_CATALOG_SETTINGS = copy.deepcopy(settings.DEFAULT_SETTINGS)
PG_CATALOG_SETTINGS["applications"].append("guillotina.contrib.catalog.pg")
PG_CATALOG_SETTINGS.setdefault("load_utilities", {})  # type: ignore
PG_CATALOG_SETTINGS["load_utilities"]["catalog"] = {  # type: ignore
    "provides": "guillotina.interfaces.ICatalogUtility",
    "factory": "guillotina.contrib.catalog.pg.utility.PGSearchUtility",
}


@pytest.mark.app_settings(PG_CATALOG_SETTINGS)
@pytest.mark.skipif(NOT_POSTGRES, reason="Only PG")
async def test_search_user(dbusers_requester):
    async with dbusers_requester as requester:
        _, status_code = await requester("POST", "/db/guillotina/users", data=json.dumps(settings.user_data))
        assert status_code == 201
        _, status_code = await requester(
            "POST", "/db/guillotina/users", data=json.dumps(settings.second_user_data)
        )
        assert status_code == 201

        resp, status_code = await requester(
            "GET", "/db/guillotina/@search?type_name=User&_metadata=user_name,user_email"
        )
        assert status_code == 200
        assert resp["items_total"] == 2
        by_id = {item["@name"]: item for item in resp["items"]}
        assert by_id["foobar"]["user_name"] == "Foobar"
        assert by_id["foobar"]["user_email"] == "foo@bar.com"

        # textkeyword index: exact match on the index_name key
        resp, status_code = await requester(
            "GET", "/db/guillotina/@search?type_name=User&user_name=Second user name"
        )
        assert status_code == 200
        assert [item["@name"] for item in resp["items"]] == ["foobar_2"]

        resp, status_code = await requester("GET", "/db/guillotina/@search?type_name=User&user_name=unknown")
        assert status_code == 200
        assert resp["items_total"] == 0

        resp, status_code = await requester(
            "GET", "/db/guillotina/@search?type_name=User&user_email=foo@bar.com"
        )
        assert status_code == 200
        assert [item["@name"] for item in resp["items"]] == ["foobar"]

        resp, status_code = await requester(
            "GET", "/db/guillotina/@search?type_name=User&user_email=no-email@bar.com"
        )
        assert status_code == 200
        assert resp["items_total"] == 0

        resp, status_code = await requester(
            "GET", "/db/guillotina/@search?type_name=User&_sort_asc=user_name"
        )
        assert status_code == 200
        assert [item["@name"] for item in resp["items"]] == ["foobar", "foobar_2"]

        resp, status_code = await requester(
            "GET", "/db/guillotina/@search?type_name=User&_sort_des=user_name"
        )
        assert status_code == 200
        assert [item["@name"] for item in resp["items"]] == ["foobar_2", "foobar"]


@pytest.mark.app_settings(PG_CATALOG_SETTINGS)
@pytest.mark.skipif(NOT_POSTGRES, reason="Only PG")
async def test_search_groups(dbusers_requester):
    async with dbusers_requester as requester:
        _, status_code = await requester("POST", "/db/guillotina/users", data=json.dumps(settings.user_data))
        assert status_code == 201
        _, status_code = await requester(
            "POST", "/db/guillotina/users", data=json.dumps(settings.second_user_data)
        )
        assert status_code == 201
        group = dict(settings.group_data, users=["foobar"], user_roles=["guillotina.Member"])
        _, status_code = await requester("POST", "/db/guillotina/groups", data=json.dumps(group))
        assert status_code == 201
        other_group = dict(
            settings.group_data,
            id="other_group",
            name="Other Group",
            users=["foobar_2"],
            user_roles=["guillotina.Owner"],
        )
        _, status_code = await requester("POST", "/db/guillotina/groups", data=json.dumps(other_group))
        assert status_code == 201

        resp, status_code = await requester(
            "GET", "/db/guillotina/@search?type_name=Group&_metadata=group_name,group_users,group_user_roles"
        )
        assert status_code == 200
        assert resp["items_total"] == 2
        by_id = {item["@name"]: item for item in resp["items"]}
        assert by_id["foobar_group"]["group_name"] == "Foobar Group"
        assert by_id["foobar_group"]["group_users"] == ["foobar"]
        assert by_id["foobar_group"]["group_user_roles"] == ["guillotina.Member"]

        resp, status_code = await requester(
            "GET", "/db/guillotina/@search?type_name=Group&group_name=Foobar Group"
        )
        assert status_code == 200
        assert [item["@name"] for item in resp["items"]] == ["foobar_group"]

        resp, status_code = await requester(
            "GET", "/db/guillotina/@search?type_name=Group&group_users=foobar"
        )
        assert status_code == 200
        assert [item["@name"] for item in resp["items"]] == ["foobar_group"]

        resp, status_code = await requester(
            "GET", "/db/guillotina/@search?type_name=Group&group_user_roles=guillotina.Member"
        )
        assert status_code == 200
        assert [item["@name"] for item in resp["items"]] == ["foobar_group"]

        for key in ("group_name", "group_users", "group_user_roles"):
            resp, status_code = await requester("GET", f"/db/guillotina/@search?type_name=Group&{key}=nobody")
            assert status_code == 200
            assert resp["items_total"] == 0
