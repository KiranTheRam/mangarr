import httpx
import pytest
import respx
from fastapi import HTTPException

from mangarr.api import settings
from mangarr.schemas import ProwlarrImportIn
from mangarr.sources.torznab import validate_indexers

URL = "http://prowlarr:9696"


def indexer(id, name, *categories, **changes):
    """Field names follow Prowlarr's IndexerResource."""
    return {
        "id": id, "name": name, "enable": True, "protocol": "torrent",
        "capabilities": {"categories": [
            {"id": parent, "name": "x", "subCategories": [{"id": sub, "name": "y"} for sub in subs]}
            for parent, subs in categories]},
        "fields": [{"name": "cookie", "value": "tracker-secret"}], **changes,
    }


async def load(url=URL, **answer):
    with respx.mock:
        route = respx.get(f"{url.rstrip('/')}/api/v1/indexer").mock(**answer)
        found = await settings.prowlarr_indexers(ProwlarrImportIn(url=url, api_key=" key "))
        return found, route.calls.last.request


async def test_indexers_get_a_category_they_offer():
    found, request = await load(url=URL + "/base/", return_value=httpx.Response(200, json=[
        indexer(1, "Comics tracker", (7000, [7020, 7030])),
        indexer(2, "Nyaa.si", (5000, [5070]), (7000, [])),
        indexer(3, "TV only", (5000, [])),
        indexer(4, "Paused", (7000, [7030]), enable=False),
        indexer(5, "Usenet", (7000, [7030]), protocol="usenet"),
        indexer(6, "No capabilities", capabilities=None),
        indexer(7, "Comics only", (7030, [])),
    ]))
    assert request.headers["X-Api-Key"] == "key"
    assert [(i["name"], i["url"], i["categories"], i["enabled"]) for i in found] == [
        ("Comics tracker", f"{URL}/base/1/api", "7030,7000", True),
        ("Nyaa.si", f"{URL}/base/2/api", "7000", True),
        ("TV only", f"{URL}/base/3/api", "", True),
        ("Paused", f"{URL}/base/4/api", "7030,7000", False),
        ("No capabilities", f"{URL}/base/6/api", "", True),
        ("Comics only", f"{URL}/base/7/api", "7030", True),
    ]
    assert "tracker-secret" not in str(found)


async def test_an_imported_indexer_is_a_valid_torznab_indexer():
    import json

    found, _ = await load(return_value=httpx.Response(200, json=[indexer(2, "Nyaa.si", (7000, []))]))
    validate_indexers(json.dumps([{**found[0], "id": "a", "api_key": "key", "search_type": "search"}]))


@pytest.mark.parametrize("answer, message", [
    ({"return_value": httpx.Response(401)}, "rejected the API key"),
    ({"return_value": httpx.Response(302, headers={"Location": "http://elsewhere/"})}, "URL base"),
    ({"return_value": httpx.Response(500, text="key")}, "HTTP 500"),
    ({"return_value": httpx.Response(200, text="<html>login</html>")}, "did not answer like Prowlarr"),
    ({"return_value": httpx.Response(200, json={"error": "x"})}, "did not answer like Prowlarr"),
    ({"side_effect": httpx.ConnectError("key")}, "Could not reach"),
])
async def test_failures_are_explained_without_the_key(answer, message):
    with pytest.raises(HTTPException, match=message) as caught:
        await load(**answer)
    assert caught.value.status_code == 400 and " key " not in caught.value.detail


@pytest.mark.parametrize("url", ["", "prowlarr:9696", "ftp://x", "http://u:p@x", "http://x/?a=1", "http://x:port"])
async def test_bad_addresses_are_never_contacted(url):
    with respx.mock, pytest.raises(HTTPException):
        await settings.prowlarr_indexers(ProwlarrImportIn(url=url, api_key="key"))
