"""Suwayomi adapter. Chapter names and server answers follow v2.4.2373."""

import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest
import respx
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr import settings_service
from mangarr.api import search as search_api
from mangarr.api import settings as settings_api
from mangarr.api import suwayomi as suwayomi_api
from mangarr.jobs import tasks
from mangarr.models import Base, Chapter, Series, SeriesSourceLink
from mangarr.schemas import SuwayomiConnectionIn
from mangarr.sources import health, registry, suwayomi
from mangarr.sources.base import background_check
from mangarr.sources.suwayomi import Connection, SuwayomiClient, SuwayomiSource, parse_chapter_name
from mangarr.util import is_transient_error

URL = "http://suwayomi:4567"
NAME = "suwayomi:42"


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    async def acquire(self):
        return None

    monkeypatch.setattr("mangarr.util.RateLimiter.acquire", acquire)
    suwayomi._client.cache_clear()


def chapter(id, name, number, order=None, **extra):
    return {"id": id, "url": f"/c/{id}", "realUrl": f"https://site.example/c/{id}", "name": name,
            "chapterNumber": number, "scanlator": None, "sourceOrder": order or id, **extra}


class Server:
    """Answers GraphQL by operation, recording what was asked."""

    def __init__(self, chapters=(), *, fetched_at=None, auth="none"):
        self.chapters = list(chapters)
        self.fetched_at = fetched_at
        self.auth = auth
        self.token = 0
        self.asked = []
        self.errors = {}
        self.manga_known = True

    def __call__(self, request):
        body = json.loads(request.content)
        query, v = body["query"], body["variables"]
        if self.auth == "basic" and not request.headers.get("Authorization", "").startswith("Basic "):
            return httpx.Response(401, text="Unauthorized")
        if "login(" in query:
            self.asked.append("login")
            if v["password"] != "right":
                return self.error("login", "Incorrect username or password.")
            self.token += 1
            return httpx.Response(200, json={"data": {"login": {"accessToken": f"t{self.token}"}}})
        if self.auth == "ui_login" and "aboutServer" not in query and (
            request.headers.get("Authorization") != f"Bearer t{self.token}"
        ):
            return self.error("x", "Unauthorized")
        for operation, answer in {
            "xtensionStores {": lambda: {"extensionStores": {"nodes": []}, "extensions": {"nodes": []}},
            "aboutServer": lambda: {"aboutServer": {"name": "Suwayomi-Server", "version": "v2.4.2373"}},
            "sources {": lambda: {"sources": {"nodes": [
                {"id": "0", "name": "Local source", "displayName": "Local source", "lang": "localsourcelang"},
                {"id": "42", "name": "MangaPill", "displayName": "MangaPill (EN)", "lang": "en", "contentWarning": "MIXED"},
                {"id": "7", "name": "Weeb Central", "displayName": "Weeb Central (EN)", "lang": "en", "contentWarning": "NSFW"},
            ]}},
            "fetchSourceManga": lambda: {"fetchSourceManga": {"mangas": [
                {"title": "Berserk", "url": "/manga/1/berserk", "realUrl": None}]}},
            "fetchManga: true": lambda: {"fetchMangaAndChapters": {"manga": {
                "title": "Berserk", "realUrl": "https://site.example/berserk", "description": "Guts.",
                "author": "Miura Kentarou", "artist": None}}},
            "fetchMangaAndChapters": lambda: {"fetchMangaAndChapters": {"chapters": self.chapters}},
            "fetchChapterPages": lambda: {"fetchChapterPages": {
                "pages": [f"/api/v1/manga/8/chapter/{self.find(v['chapter'])['sourceOrder']}/page/{i}" for i in (0, 1)],
                "chapter": {"sourceOrder": self.find(v["chapter"])["sourceOrder"]}}},
            "mangas(": lambda: {"mangas": {"nodes": [
                {"id": 8, "chaptersLastFetchedAt": self.fetched_at}] if self.manga_known else []}},
            "chapters(": lambda: {"chapters": {"nodes": [
                c for c in self.chapters
                if v.get("url", c["url"]) == c["url"] and v.get("chapter", c["id"]) == c["id"]]}},
        }.items():
            if operation in query:
                self.asked.append(operation)
                if operation in self.errors:
                    return self.error(operation, self.errors[operation], answer())
                return httpx.Response(200, json={"data": answer()})
        raise AssertionError(query)

    def find(self, id):
        return next(c for c in self.chapters if c["id"] == id)

    @staticmethod
    def error(field, message, data=None):
        text = f"Exception while fetching data (/{field}) : {message}\r\n\r\njava.lang.Exception: https://secret"
        return httpx.Response(200, json={"errors": [{"message": text}], "data": data})


def source(auth="none", password="right"):
    client = SuwayomiClient(Connection(URL, auth, "ram", password))
    return SuwayomiSource(client, "42", "MangaPill (EN)", auto_link=False)


def run(server, work):
    with respx.mock:
        respx.post(f"{URL}/api/graphql").mock(side_effect=server)
        return asyncio.run(work())


# ------------------------------------------------------------ chapter names

@pytest.mark.parametrize("name, reported, number, volume, title", [
    ("Chapter 384: The Shifting Water Mirror", 384.0, 384, None, "The Shifting Water Mirror"),
    ("Chapter 0.1: The Black Swordsman", 0.1, 0.1, None, "The Black Swordsman"),
    # the server reads this one as chapter 2
    ("Group 2 Chapter 384", 2.0, 384, None, ""),
    ("Vol.3 Ch.21 - Duel", 21.0, 21, 3, "Duel"),
    ("Volume 3 Chapter 21.5", 21.5, 21.5, 3, ""),
    ("Ep. 12 - Homecoming", 12.0, 12, None, "Homecoming"),
    ("Chapter 5 - 100 Years Later", 5.0, 5, None, "100 Years Later"),
    ("12", 12.0, 12, None, ""),
    ("#12: Duel", 12.0, 12, None, "Duel"),
])
def test_numbers_are_read_from_the_name(name, reported, number, volume, title):
    parsed = parse_chapter_name(name, reported)
    assert (parsed.number, parsed.volume, parsed.title) == (number, volume, title)


@pytest.mark.parametrize("name, reported", [
    ("Volume 21", 21.0),            # a whole book is not chapter 21
    ("Side Story Chapter 3", 3.0),  # numbered separately from the main run
    ("Extra Ch. 2", 2.0),
    ("Chapter 1-5", 1.0),           # several chapters in one
    ("Ch. 1 - Ch. 3", 1.0),
    ("Oneshot", -1.0),
    ("Notice of hiatus 2024", 2024.0),
    ("12", 13.0),
    ("", None),
])
def test_unclear_names_are_skipped(name, reported):
    assert parse_chapter_name(name, reported) is None


def numbers(items):
    return [c.number for c in source()._chapters("/m", items)]


def test_restarted_seasons_do_not_overwrite_earlier_chapters():
    restarted = [chapter(1, "S1 Chapter 1", 1), chapter(2, "S1 Chapter 2", 2), chapter(3, "S2 Chapter 1", 1)]
    assert numbers(restarted) == [1, 2]
    assert source()._chapters("/m", restarted)[0].url.endswith("/c/1")
    continued = [chapter(1, "Season 1 Ep. 1", 1), chapter(2, "Season 1 Ep. 2", 2), chapter(3, "Season 2 Ep. 3", 3)]
    assert numbers(continued) == [1, 2, 3]


def test_the_main_copy_is_listed_before_a_second_groups_copy():
    listed = source()._chapters("/m", [
        chapter(1, "Chapter 384", 384.0), chapter(9, "Group 2 Chapter 384", 2.0)])
    assert [c.url[-1] for c in listed] == ["1", "9"]
    assert {c.number for c in listed} == {384}


# ------------------------------------------------------------------ listing

def test_series_and_chapters_are_identified_by_site_urls():
    server = Server([chapter(5, "Chapter 1", 1.0, scanlator="Group")])

    async def work():
        src = source()
        found = await src.search_series("Berserk")
        return found, await src.list_chapters(found[0].external_id)

    found, chapters = run(server, work)
    assert (found[0].source_name, found[0].external_id) == (NAME, "/manga/1/berserk")
    assert json.loads(chapters[0].external_id) == ["/manga/1/berserk", "/c/5"]
    assert chapters[0].group == "Group"


def test_details_tell_two_series_with_one_title_apart():
    server = Server()
    details = run(server, lambda: source().get_series_details("/manga/1/berserk"))
    assert (details.external_id, details.url, details.description, details.authors) == (
        "/manga/1/berserk", "https://site.example/berserk", "Guts.", "Miura Kentarou")
    assert "fetchMangaAndChapters" not in server.asked  # the chapter list is not scraped


@pytest.mark.parametrize("scanlator, group", [
    ("\u200b", ""), ("\ufeff Group \u200b", "Group"), ("A\u200dB", "A\u200dB"), (None, "")])
def test_invisible_characters_are_not_a_group_name(scanlator, group):
    assert source()._chapters("/m", [chapter(1, "Chapter 1\u200b", 1.0, scanlator=scanlator)])[0].group == group


@pytest.mark.parametrize("background, age_hours, scraped", [
    (True, 1, False), (True, 7, True), (False, 1, True), (True, None, True),
])
def test_only_scheduled_passes_reuse_a_recent_list(background, age_hours, scraped):
    fetched_at = None if age_hours is None else str(int(time.time() - age_hours * 3600))
    server = Server([chapter(1, "Chapter 1", 1.0)], fetched_at=fetched_at)

    async def work():
        background_check.set(background)
        return await source().list_chapters("/m")

    assert [c.number for c in run(server, work)] == [1]
    assert ("fetchMangaAndChapters" in server.asked) is scraped


def test_a_series_the_server_forgot_is_an_error_not_an_empty_list():
    server = Server()
    server.manga_known = False
    with pytest.raises(suwayomi.SuwayomiError, match="link MangaPill"):
        run(server, lambda: source().list_chapters("/m"))


@pytest.mark.parametrize("message, transient, reason", [
    ("HTTP error 404", False, "answered Suwayomi with HTTP 404"),
    ("HTTP error 503", True, "answered Suwayomi with HTTP 503"),
    ("timeout", True, "could not be reached by Suwayomi"),
    ("Index 0 out of bounds", False, "failed in its Suwayomi extension"),
    ("Cloudflare bypass currently disabled", False,
     "is blocked by Cloudflare and needs FlareSolverr set up in Suwayomi"),
    ("HTTP error 503 (Cloudflare challenge)", False,
     "is blocked by Cloudflare and needs FlareSolverr set up in Suwayomi"),
])
def test_extension_failures_are_classified_without_leaking_their_text(message, transient, reason):
    # a failed refresh still returns the stored chapters next to its error
    server = Server([chapter(1, "Chapter 1", 1.0)])
    server.errors["fetchMangaAndChapters"] = message
    with pytest.raises(suwayomi.SuwayomiError) as caught:
        run(server, lambda: source().list_chapters("/m"))
    assert is_transient_error(caught.value) is transient
    assert health.describe(caught.value) == reason
    assert "secret" not in str(caught.value)


WRAPPED = "eu.kanade.tachiyomi.network.HttpException: HTTP error 500"
BYPASS = "eu.kanade.tachiyomi.network.interceptor.CFClearance$CloudflareBypassException"
CF = "eu.kanade.tachiyomi.network.interceptor"
# every request passes the interceptor, also those that never need FlareSolverr
INTERCEPTED = f"\tat {CF}.CloudflareInterceptor.intercept(CloudflareInterceptor.kt:52)"
ASKED = f"\tat {CF}.CFClearance.resolveWithFlareSolver(CloudflareInterceptor.kt:361)"
FAILED = "FlareSolverr failed or timed out trying to get past it"


@pytest.mark.parametrize("message, trace, reason", [
    (WRAPPED, f"Caused by: {WRAPPED[:-16]}: HTTP error 500\n{ASKED}", FAILED),
    (BYPASS, f"Caused by: {BYPASS}", FAILED),
    ("java.io.IOException: unexpected end of stream",
     f"Caused by: java.io.EOFException\n\tat okio.AsyncTimeout$source$1.read(AsyncTimeout.kt:125)\n{ASKED}", FAILED),
    ("java.io.IOException: timeout", f"Caused by: java.net.SocketTimeoutException: timeout\n{ASKED}",
     "FlareSolverr took too long to answer"),
    ("java.io.IOException: Failed to connect to solver/10.0.0.9:8191",
     f"Caused by: java.net.ConnectException: Connection refused\n{ASKED}", "Suwayomi could not reach FlareSolverr"),
    ("java.io.IOException: solver: Name or service not known",
     f"Caused by: java.net.UnknownHostException: solver\n{ASKED}", "Suwayomi could not reach FlareSolverr"),
])
def test_a_flaresolverr_failure_is_not_blamed_on_the_site(message, trace, reason):
    server = Server([chapter(1, "Chapter 1", 1.0)])
    server.errors["fetchMangaAndChapters"] = f"{message}\r\n\r\njava.io.IOException: {message}\n{INTERCEPTED}\n{trace}"
    with pytest.raises(suwayomi.SuwayomiFlareSolverrError) as caught:
        run(server, lambda: source().list_chapters("/m"))
    assert is_transient_error(caught.value)
    assert health.describe(caught.value) == f"is blocked by Cloudflare: {reason}"
    assert reason in str(caught.value) and "solver/" not in str(caught.value)


@pytest.mark.parametrize("message, reason", [
    ("HTTP error 500", "answered Suwayomi with HTTP 500"),
    ("timeout", "could not be reached by Suwayomi"),
])
def test_a_sites_own_failure_is_not_blamed_on_flaresolverr(message, reason):
    server = Server([chapter(1, "Chapter 1", 1.0)])
    server.errors["fetchMangaAndChapters"] = f"{message}\r\n\r\njava.io.IOException: {message}\n{INTERCEPTED}"
    with pytest.raises(suwayomi.SuwayomiUnavailable) as caught:
        run(server, lambda: source().list_chapters("/m"))
    assert health.describe(caught.value) == reason


def test_suwayomi_gets_longer_than_flaresolverr_to_answer():
    # FlareSolverr's 60 seconds plus the 10 Suwayomi adds
    with respx.mock:
        route = respx.post(f"{URL}/api/graphql").mock(side_effect=Server())
        asyncio.run(source().search_series("x"))
    assert route.calls.last.request.extensions["timeout"]["read"] == 90


def test_an_unreachable_server_is_transient():
    with respx.mock:
        respx.post(f"{URL}/api/graphql").mock(side_effect=httpx.ConnectError("no"))
        with pytest.raises(suwayomi.SuwayomiUnavailable) as caught:
            asyncio.run(source().search_series("x"))
    assert is_transient_error(caught.value)


# -------------------------------------------------------------------- login

def test_ui_login_renews_an_expired_token_once():
    server = Server(auth="ui_login")

    async def work():
        src = source("ui_login")
        await src.search_series("a")
        server.token += 1  # the first token stops being accepted
        await src.search_series("b")

    run(server, work)
    assert server.asked.count("login") == 2


@pytest.mark.parametrize("auth", ["none", "ui_login"])
def test_a_rejected_login_is_reported(auth):
    server = Server(auth="ui_login")
    with pytest.raises(suwayomi.SuwayomiAuthError):
        run(server, lambda: source(auth, password="wrong").search_series("a"))


def test_basic_login():
    server = Server(auth="basic")
    assert run(server, lambda: source("basic").search_series("a"))
    with pytest.raises(suwayomi.SuwayomiAuthError):
        run(server, lambda: source("none").search_series("a"))


# -------------------------------------------------------------------- pages

EXTERNAL_ID = json.dumps(["/m", "/c/5"])


def download(server, *, before=lambda: None, response=None, number=1.0):
    async def work():
        src = source()
        pages = await src.get_pages_for_chapter(EXTERNAL_ID, number)
        before()
        async with httpx.AsyncClient() as client:
            return [await src.download_page(client, p) for p in pages]

    with respx.mock:
        respx.post(f"{URL}/api/graphql").mock(side_effect=server)
        respx.get(url__startswith=f"{URL}/api/v1/").mock(
            return_value=response or httpx.Response(200, content=b"image"))
        return asyncio.run(work())


def test_pages_are_read_without_the_servers_download_queue():
    server = Server([chapter(5, "Chapter 1", 1.0)])
    assert download(server) == [b"image", b"image"]


def test_a_list_refresh_during_a_download_never_mixes_chapters():
    server = Server([chapter(5, "Chapter 1", 1.0, order=3)])
    with pytest.raises(suwayomi.SuwayomiUnavailable, match="changed during"):
        download(server, before=lambda: server.chapters[0].update(sourceOrder=4))


def test_a_renumbered_chapter_is_not_downloaded():
    with pytest.raises(ValueError, match="renumbered"):
        download(Server([chapter(5, "Chapter 2", 2.0)]))


def test_page_redirects_are_refused():
    elsewhere = httpx.Response(302, headers={"Location": "http://other.example/x"})
    with pytest.raises(httpx.HTTPStatusError):
        download(Server([chapter(5, "Chapter 1", 1.0)]), response=elsewhere)


@pytest.mark.parametrize("body, reason", [
    (WRAPPED, FAILED), (BYPASS, FAILED),
    ("java.io.IOException: Failed to connect to flaresolverr/172.18.0.4:8191",
     "Suwayomi could not reach FlareSolverr"),
])
def test_a_page_flaresolverr_could_not_open_says_so(body, reason):
    with pytest.raises(suwayomi.SuwayomiFlareSolverrError, match=reason):
        download(Server([chapter(5, "Chapter 1", 1.0)]), response=httpx.Response(500, text=body))


def test_other_page_failures_keep_their_status():
    with pytest.raises(httpx.HTTPStatusError):
        download(Server([chapter(5, "Chapter 1", 1.0)]), response=httpx.Response(500, text="Server Error"))


def test_a_base_path_is_kept_and_other_page_addresses_are_refused():
    src = SuwayomiSource(SuwayomiClient(Connection(URL + "/suwa/")), "42", "x", False)
    assert src.client.base == URL + "/suwa"
    assert src._page_path("/api/v1/x") == "api/v1/x"
    for bad in ("https://evil.example/x", "//evil.example/x", "/other", None):
        with pytest.raises(ValueError):
            src._page_path(bad)


# ----------------------------------------------------------------- settings

def values(**changes):
    entry = {"id": "42", "name": "MangaPill (EN)", "enabled": True, "auto_link": False}
    entry.update(changes)
    return {**settings_service.DEFAULTS, "suwayomi_url": URL, "suwayomi_sources": json.dumps([entry])}


def test_chosen_sources_join_the_global_order():
    v = values()
    assert [s.name for s in registry.enabled_direct_sources(v)][-1] == NAME
    v["source_priority"] = f"{NAME},mangadex"
    assert [s.name for s in registry.enabled_direct_sources(v)][:2] == [NAME, "mangadex"]
    assert registry.is_source_enabled(v, NAME)
    assert registry.serves_chapters(NAME) and registry.is_direct_source(NAME)
    assert not registry.serves_chapters("viz")


def test_disabled_or_unconfigured_sources_are_never_grabbed_from():
    assert not registry.is_source_enabled(values(enabled=False), NAME)
    assert NAME in registry.configured_direct_sources(values(enabled=False))
    assert not registry.is_source_enabled({**values(), "suwayomi_url": ""}, NAME)


@pytest.mark.parametrize("change", [
    {"suwayomi_url": "ftp://x"}, {"suwayomi_url": "http://u:p@host"},
    {"suwayomi_auth": "simple"}, {"suwayomi_sources": "{}"},
    {"suwayomi_sources": '[{"id":"0","name":"Local"}]'}, {"suwayomi_sources": '[{"id":"a,b","name":"x"}]'},
    {"suwayomi_sources": '[{"id":"1","name":"x"},{"id":"1","name":"y"}]'},
])
def test_bad_settings_are_rejected(change):
    settings_service.validate(values())
    with pytest.raises(ValueError):
        settings_service.validate({**values(), **change})


@pytest.mark.parametrize("auto_link", [False, True])
def test_series_are_linked_by_title_only_when_allowed(auto_link):
    series = SimpleNamespace(
        id=990 + auto_link, title="Berserk", provider_title="", title_english="", title_romaji="",
        title_native="", alt_titles="", search_title="", source_links=[], year=None,
        authors="MIURA Kentaro")
    v = {k: "false" if k.startswith("source_") and k.endswith("_enabled") else x
         for k, x in values(auto_link=auto_link).items()}

    class Session:
        async def commit(self):
            pass

    run(Server(), lambda: tasks.link_sources(Session(), series, v))
    assert [(l.source_name, l.external_id) for l in series.source_links] == (
        [(NAME, "/manga/1/berserk")] if auto_link else [])


def with_session(work):
    async def go():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            result = await work(session)
        await engine.dispose()
        return result

    return go


def connect(session, **changes):
    return suwayomi_api.set_connection(SuwayomiConnectionIn(**{"url": URL, **changes}), session)


@pytest.mark.parametrize("auth, answers, message", [
    ("ui_login", "wrong", "rejected the username or password"), ("none", "right", "rejected the login"),
])
def test_a_connection_that_fails_is_not_saved(auth, answers, message):
    async def work(session):
        with pytest.raises(HTTPException, match=message) as caught:
            await connect(session, auth=auth, username="ram", password=answers)
        assert caught.value.status_code == 400
        assert (await settings_service.get_all(session))["suwayomi_url"] == ""

    run(Server(auth="ui_login"), with_session(work))


def test_the_saved_password_stays_masked_and_bound_to_its_server():
    async def work(session):
        login = {"auth": "basic", "username": "ram", "password": settings_api.MASK}
        assert (await connect(session, **{**login, "password": "right"})).get("state") == "ready"
        assert (await settings_api.get_settings(session))["suwayomi_password"] == settings_api.MASK
        assert (await connect(session, **login))["state"] == "ready"
        with pytest.raises(HTTPException) as caught:
            await connect(session, **login, url="http://elsewhere")
        assert caught.value.status_code == 422
        # nor can the settings form send it elsewhere
        assert (await settings_api.update_settings({"suwayomi_url": "http://elsewhere"}, session))["suwayomi_url"] == URL
        # going back to the default address forgets the login as well
        await connect(session, url="")
        assert (await settings_service.get_all(session))["suwayomi_password"] == ""

    run(Server(auth="basic"), with_session(work))


def test_a_release_search_lists_each_copy_once():
    server = Server([chapter(1, "Chapter 384", 384.0), chapter(9, "Group 2 Chapter 384", 2.0)])

    async def work(session):
        v = values()
        await settings_service.set_many(session, {
            **{k: "false" for k in v if k.startswith("source_") and k.endswith("_enabled")},
            "suwayomi_url": URL, "suwayomi_sources": v["suwayomi_sources"]})
        series = Series(title="Berserk", folder_name="Berserk")
        series.source_links = [SeriesSourceLink(source_name=NAME, external_id="/m")]
        series.chapters = [Chapter(number=384.0)]
        session.add(series)
        await session.commit()
        return await search_api.search_releases(
            series_id=series.id, chapter_id=[series.chapters[0].id], include_torrents=False,
            include_direct=True, q=None, session=session)

    found = run(server, with_session(work))
    assert [json.loads(r.external_id)[1] for r in found] == ["/c/1", "/c/9"]
    assert server.asked.count("fetchMangaAndChapters") == 1


def test_version_checks():
    assert suwayomi.version_warning("v2.4.2366") and not suwayomi.version_warning("v2.4.2373")
    assert suwayomi.parse_version("v2.3.2243") < suwayomi.MIN_VERSION


@pytest.mark.parametrize("headers, error, message", [
    ({"WWW-Authenticate": "Basic"}, suwayomi.SuwayomiAuthError, "rejected the login"),
    ({}, suwayomi.SuwayomiError, "check its URL"),
])
async def test_a_rejected_basic_login_is_not_mistaken_for_a_wrong_address(headers, error, message):
    # v2.4.2373 answers both with 404
    with respx.mock:
        respx.post(f"{URL}/api/graphql").mock(return_value=httpx.Response(404, text="Not Found", headers=headers))
        with pytest.raises(error, match=message):
            await SuwayomiClient(Connection(URL, "basic", "u", "wrong")).list_sources()


@pytest.mark.parametrize("message,reason", [
    ('Cannot invoke "android.content.res.Resources.getConfiguration()"', "Android resources"),
    ("Couldn't read the site's key, try again later", "site key"),
])
def test_extension_failure_reports_fixed_diagnostic_without_urls(message, reason):
    exc = suwayomi._extension_error(message + " https://private.invalid/signed")
    assert reason in health.describe(exc)
    assert "private" not in health.describe(exc)
    assert "private" not in str(exc)
