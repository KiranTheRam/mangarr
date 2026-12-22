"""Failures outside Mangarr are reported as such, not as a bare 500."""

import httpx
import pytest

from mangarr import main
from mangarr.api import search
from mangarr.api.deps import require_api_access
from mangarr.db import get_session
from mangarr.sources import health


@pytest.fixture
async def client():
    async def session():
        yield None

    main.api.dependency_overrides[get_session] = session
    main.api.dependency_overrides[require_api_access] = lambda: None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://127.0.0.1",
        headers={"X-Api-Key": "test"},
    ) as http:
        yield http
    main.api.dependency_overrides.clear()


async def test_metadata_outage_is_a_502_without_the_url(client, monkeypatch):
    async def fail(*args, **kwargs):
        request = httpx.Request("POST", "https://example.test/?apiKey=secret")
        raise httpx.HTTPStatusError("no", request=request, response=httpx.Response(503, request=request))

    monkeypatch.setattr(search, "metadata_results", fail)
    response = await client.get("/api/v1/search/metadata", params={"q": "Berserk"})
    assert response.status_code == 502
    assert "HTTP 503" in response.json()["detail"]
    assert "secret" not in response.text


@pytest.mark.parametrize("query", ["", "   ", "x" * 301])
async def test_unusable_searches_are_rejected(client, query):
    assert (await client.get("/api/v1/search/metadata", params={"q": query})).status_code == 422


async def test_failing_sources_are_listed_until_they_answer(client, monkeypatch):
    request = httpx.Request("GET", "https://example.test/?token=secret")
    gone, refused = (
        httpx.HTTPStatusError("no", request=request, response=httpx.Response(code, request=request))
        for code in (404, 403)
    )
    monkeypatch.setattr(health, "_failures", {})
    health.record_failure("mangadex", gone)  # one missing title, not an outage
    health.record_failure("mangafire", refused)
    [failure] = (await client.get("/api/v1/sources/failing")).json()
    assert failure["source_name"] == "mangafire"
    assert failure["reason"] == "refused the request (HTTP 403)"
    since = failure["since"]
    health.record_failure("mangafire", httpx.ReadTimeout("no"))
    [failure] = (await client.get("/api/v1/sources/failing")).json()
    assert (failure["since"], failure["reason"]) == (since, "timed out")
    health.record_success("mangafire")
    assert (await client.get("/api/v1/sources/failing")).json() == []
