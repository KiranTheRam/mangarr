"""Indexers copied from Prowlarr and kept in step with it."""

import json
from contextlib import asynccontextmanager

import httpx
import pytest
import respx
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr import settings_service
from mangarr.api import prowlarr as api
from mangarr.api import settings as settings_api
from mangarr.models import Base
from mangarr.schemas import ProwlarrConnectionIn, ProwlarrIndexerIn
from mangarr.sources import prowlarr, registry

URL = "http://prowlarr:9696"
COMICS_AND_BOOKS = ((7000, [7020, 7030]),)


def indexer(id, name, *categories, **changes):
    """Field names follow Prowlarr's IndexerResource."""
    return {
        "id": id, "name": name, "enable": True, "protocol": "torrent", "definitionName": name.lower(),
        "capabilities": {"categories": [
            {"id": parent, "name": "x", "subCategories": [{"id": sub, "name": "y"} for sub in subs]}
            for parent, subs in categories or COMICS_AND_BOOKS]},
        "fields": [{"name": "cookie", "value": "tracker-secret"}], **changes,
    }


NYAA = indexer(9, "Nyaa.si", (7000, []), definitionName="nyaasi")


@pytest.fixture
async def db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def scope():
        async with maker() as session:
            yield session

    monkeypatch.setattr(prowlarr, "session_scope", scope)
    async with maker() as session:
        yield session
    await engine.dispose()


@pytest.fixture
def server():
    with respx.mock(assert_all_called=False) as router:
        yield router


def answer(server, *indexers, url=URL, **response):
    response = response or {"return_value": httpx.Response(200, json=list(indexers))}
    return server.get(f"{url}/api/v1/indexer").mock(**response)


async def connect(db, url=URL, api_key="key"):
    return await api.connect(ProwlarrConnectionIn(url=url, api_key=api_key), db)


def shown(out):
    return {i["name"]: i["state"] for i in out["indexers"]}


async def test_connecting_copies_the_usable_indexers(db, server):
    route = answer(server, indexer(1, "Both"), indexer(2, "Books", (5000, [5070]), (7000, [])),
                   indexer(3, "TV only", (5000, [])), indexer(4, "Paused", enable=False),
                   indexer(5, "Usenet", protocol="usenet"), indexer(6, "Unknown", capabilities=None),
                   indexer(7, "Comics", (7030, [])), url=URL + "/base")
    out = await connect(db, f" {URL}/base/ ", " key ")
    assert route.calls.last.request.headers["X-Api-Key"] == "key"
    assert [(i["name"], i["state"], i["categories"]) for i in out["indexers"]] == [
        ("Both", "on", "7030,7000"), ("Books", "on", "7000"),
        ("Paused", "disabled", "7030,7000"), ("Comics", "on", "7030")]
    assert out["connected"] and out["synced_at"] and out["unusable"] == ["TV only", "Unknown"]
    searched = registry.enabled_torrent_indexers(await settings_service.get_all(db))
    assert [(i.name, i.settings["url"], i.settings["api_key"]) for i in searched] == [
        ("Torznab / Both", f"{URL}/base/1/api", "key"), ("Torznab / Books", f"{URL}/base/2/api", "key"),
        ("Torznab / Comics", f"{URL}/base/7/api", "key")]


async def test_the_key_is_masked_and_bound_to_its_address(db, server):
    answer(server, indexer(1, "One"))
    answer(server, url="http://elsewhere")
    out = await connect(db, api_key="top-secret")
    everything = await settings_api.get_settings(db)
    assert everything["prowlarr_api_key"] == settings_api.MASK
    assert "top-secret" not in str(out) + str(everything) and "tracker-secret" not in str(everything)
    assert (await connect(db, api_key=settings_api.MASK))["connected"]
    with pytest.raises(HTTPException) as caught:
        await connect(db, "http://elsewhere", settings_api.MASK)
    assert caught.value.status_code == 422
    # a settings form can neither redirect the key nor undo a sync
    await settings_api.update_settings(
        {**everything, "prowlarr_url": "http://elsewhere", "prowlarr_indexers": "[]"}, db)
    values = await settings_service.get_all(db)
    assert (values["prowlarr_url"], values["prowlarr_api_key"]) == (URL, "top-secret")
    assert len(json.loads(values["prowlarr_indexers"])) == 1


FAILURES = [
    ({"return_value": httpx.Response(401)}, "rejected the API key"),
    ({"return_value": httpx.Response(302, headers={"Location": "http://elsewhere/"})}, "URL base"),
    ({"return_value": httpx.Response(500, text="key")}, "HTTP 500"),
    ({"return_value": httpx.Response(200, text="<html>login</html>")}, "did not answer like Prowlarr"),
    ({"return_value": httpx.Response(200, json={"error": "x"})}, "did not answer like Prowlarr"),
    ({"return_value": httpx.Response(200, json=[{"protocol": "torrent"}])}, "did not answer like Prowlarr"),
    ({"side_effect": httpx.ConnectError("key")}, "Could not reach"),
]


@pytest.mark.parametrize("response, message", FAILURES)
async def test_a_failed_sync_changes_nothing_and_says_why(db, server, response, message):
    answer(server, indexer(1, "One"))
    before = await connect(db)
    answer(server, **response)
    out = await api.sync(db)
    assert message in out["error"]
    assert (out["indexers"], out["synced_at"]) == (before["indexers"], before["synced_at"])
    assert (await prowlarr.sync_daily()).outcome == "warning"
    # and a connection that fails replaces nothing
    with pytest.raises(HTTPException, match=message) as caught:
        await connect(db, api_key="top-secret")
    assert caught.value.status_code == 400 and "top-secret" not in caught.value.detail
    assert (await settings_service.get_all(db))["prowlarr_api_key"] == "key"
    answer(server, indexer(1, "One"))
    assert (await api.sync(db))["error"] == ""


@pytest.mark.parametrize("url", ["", "prowlarr:9696", "ftp://x", "http://u:p@x", "http://x/?a=1", "http://x:port"])
async def test_bad_addresses_are_never_contacted(db, server, url):
    with pytest.raises(HTTPException) as caught:
        await connect(db, url)
    assert caught.value.status_code == 400 and not server.calls


async def test_a_sync_follows_prowlarr_and_keeps_the_users_choices(db, server):
    answer(server, indexer(1, "Kept"), indexer(2, "Old name"), indexer(3, "Removed"), indexer(4, "Paused later"))
    out = await connect(db)
    ids = {i["name"]: i["id"] for i in out["indexers"]}
    await api.change_indexer(ids["Kept"], ProwlarrIndexerIn(enabled=False, categories="7030"), db)
    await api.change_indexer(ids["Old name"], ProwlarrIndexerIn(categories="7020"), db)
    answer(server, indexer(1, "Kept"), indexer(2, "New name"), indexer(4, "Paused later", enable=False),
           indexer(5, "Added"))
    out = await api.sync(db)
    assert shown(out) == {"Kept": "off", "New name": "on", "Paused later": "disabled", "Added": "on"}
    assert [(i["categories"], i["custom_categories"]) for i in out["indexers"][:2]] == [("7030", True), ("7020", True)]
    assert out["indexers"][1]["id"] == ids["Old name"]
    # custom categories are dropped again by clearing them
    out = await api.change_indexer(ids["Kept"], ProwlarrIndexerIn(categories=""), db)
    assert out["indexers"][0]["categories"] == "7030,7000" and not out["indexers"][0]["custom_categories"]


async def test_custom_categories_keep_an_indexer_that_offers_none(db, server):
    answer(server, indexer(1, "One"))
    (one,) = (await connect(db))["indexers"]
    await api.change_indexer(one["id"], ProwlarrIndexerIn(categories="8000"), db)
    answer(server, indexer(1, "One", (8000, [])))
    assert (await api.sync(db))["indexers"][0]["categories"] == "8000"


async def test_indexers_added_by_hand_are_left_alone_and_imported_ones_adopted(db, server):
    by_hand = {"id": "hand", "name": "One", "url": "http://jackett:9117/x/api", "api_key": "j", "categories": "7030",
               "search_type": "search", "enabled": True}
    imported = {**by_hand, "id": "imp", "name": "Mine", "url": f"{URL}/2/api", "api_key": "key"}
    await settings_service.set_many(db, {"torznab_indexers": json.dumps([
        by_hand, {**imported, "categories": "7000"},
        {**imported, "id": "off", "name": "Off", "url": f"{URL}/3/api", "enabled": False, "search_type": "book"}])})
    answer(server, indexer(1, "One"), indexer(2, "Two"), indexer(3, "Three"))
    form = await settings_api.get_settings(db)
    out = await connect(db)
    # a settings form opened before does not bring the adopted ones back
    await settings_api.update_settings(form, db)
    values = await settings_service.get_all(db)
    assert json.loads(values["torznab_indexers"]) == [by_hand]
    assert shown(out) == {"One (Prowlarr)": "on", "Two": "on", "Three": "off"}
    assert [(i["id"], i["categories"]) for i in out["indexers"][1:]] == [("imp", "7030,7000"), ("off", "7030")]
    names = [i.name for i in registry.enabled_torrent_indexers(values)]
    assert names == ["Torznab / One", "Torznab / One (Prowlarr)", "Torznab / Two"]
    out = await api.sync(db)  # syncing again settles on the same
    assert shown(out) == {"One (Prowlarr)": "on", "Two": "on", "Three": "off"}


async def test_nyaa_is_left_to_the_built_in_source_unless_wanted(db, server):
    answer(server, NYAA)
    out = await connect(db)
    assert shown(out) == {"Nyaa.si": "on"}
    await settings_service.set_many(db, {"source_nyaa_enabled": "true"})
    out = await api.sync(db)
    assert shown(out) == {"Nyaa.si": "built_in"}
    out = await api.change_indexer(out["indexers"][0]["id"], ProwlarrIndexerIn(enabled=True), db)
    assert shown(out) == {"Nyaa.si": "on"}


async def test_at_most_twenty_indexers_are_searched(db, server):
    by_hand = {"id": "hand", "name": "Hand", "url": "http://jackett:9117/x/api", "api_key": "j"}
    await settings_service.set_many(db, {"torznab_indexers": json.dumps([by_hand])})
    answer(server, *(indexer(n, f"I{n}") for n in range(1, 23)))
    out = await connect(db)
    states = shown(out)
    assert list(states.values()) == ["on"] * 19 + ["off"] * 3
    assert len(registry.enabled_torrent_indexers(await settings_service.get_all(db))) == 20
    ids = {i["name"]: i["id"] for i in out["indexers"]}
    with pytest.raises(HTTPException, match="at most 20") as caught:
        await api.change_indexer(ids["I22"], ProwlarrIndexerIn(enabled=True), db)
    assert caught.value.status_code == 409
    await api.change_indexer(ids["I1"], ProwlarrIndexerIn(enabled=False), db)
    out = await api.change_indexer(ids["I22"], ProwlarrIndexerIn(enabled=True), db)
    assert [name for name, state in shown(out).items() if state != "on"] == ["I1", "I20", "I21"]
    # indexers added by hand later take their place without being asked
    values = await settings_service.get_all(db)
    values["torznab_indexers"] = json.dumps([by_hand, {**by_hand, "id": "2", "name": "Hand 2"}])
    assert [entry["name"] for entry, state in prowlarr.states(values) if state == "limit"] == ["I19"]


async def test_moving_prowlarr_keeps_choices_but_another_prowlarr_does_not_inherit_them(db, server):
    answer(server, indexer(1, "One"))
    (one,) = (await connect(db))["indexers"]
    await api.change_indexer(one["id"], ProwlarrIndexerIn(enabled=False), db)
    answer(server, indexer(1, "One"), url="http://10.0.0.5:9696")
    assert shown(await connect(db, "http://10.0.0.5:9696")) == {"One": "off"}
    answer(server, indexer(1, "Something else"), url="http://other:9696")
    assert shown(await connect(db, "http://other:9696")) == {"Something else": "on"}


async def test_disconnecting_forgets_everything(db, server):
    route = answer(server, indexer(1, "One"))
    await connect(db)
    out = await api.disconnect(db)
    assert (out["connected"], out["indexers"], out["synced_at"]) == (False, [], None)
    values = await settings_service.get_all(db)
    assert values["prowlarr_api_key"] == "" and registry.enabled_torrent_indexers(values) == []
    calls = len(route.calls)
    assert (await prowlarr.sync_daily()).outcome == "off"
    with pytest.raises(HTTPException):
        await api.sync(db)
    assert len(route.calls) == calls


async def test_changing_an_indexer_checks_what_it_is_given(db, server):
    answer(server, indexer(1, "One"))
    (one,) = (await connect(db))["indexers"]
    with pytest.raises(HTTPException) as caught:
        await api.change_indexer(one["id"], ProwlarrIndexerIn(categories="comics"), db)
    assert caught.value.status_code == 422
    with pytest.raises(HTTPException) as caught:
        await api.change_indexer("nope", ProwlarrIndexerIn(enabled=True), db)
    assert caught.value.status_code == 404
