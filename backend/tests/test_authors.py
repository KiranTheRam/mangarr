"""Authors decide between series that share a title."""

import json
from types import SimpleNamespace

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr.authors import same_author
from mangarr.jobs import tasks
from mangarr.metadata.anilist import AniListProvider
from mangarr.metadata.base import SeriesMetadata
from mangarr.metadata.mangaupdates import API_URL, MangaUpdatesProvider
from mangarr.models import Base, Series
from mangarr.sources import registry
from mangarr.sources.base import SourceSeries


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    async def acquire(self):
        return None

    monkeypatch.setattr("mangarr.util.RateLimiter.acquire", acquire)
    monkeypatch.setattr(tasks, "_link_retry_at", {})
    monkeypatch.setattr(tasks, "_source_retry_at", {})


@pytest.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


# All of these are what real sites and MangaUpdates list.
@pytest.mark.parametrize("ours, theirs, same", [
    (["ODA Eiichiro"], "Eiichirou Oda", True),
    (["ODA Eiichiro"], "Oda, Eiichiro", True),
    (["ODA Eiichiro"], "Oda Eiichirou (尾田栄一郎)", True),
    (["OHBA Tsugumi", "OBATA Takeshi"], "Oba Tsugumi", True),
    (["HORIKOSHI Kouhei"], "Kohei Horikoshi", True),
    (["Chugong", "DUBU (Redice Studio)"], "Chu-Gong, Sung-Lak Jang", True),
    (["ADACHI Toka"], "Adachitoka", True),
    (["ONE", "MURATA Yuusuke"], "ONE\nMurata Yusuke", True),
    (["Dangdo (REDICE STUDIO)", "Daul"], "Daul", True),
    (["ABE George", "KAKIZAKI Masasumi"], "Jae-Hwan Kim", False),
    (["NOUDA Tatsuki"], "Takano Ichigo", False),
    (["ITOU Junji"], "Dameon Eisner", False),
    (["KISHIMOTO Masashi"], "KISHIMOTO Seishi", False),  # brothers
    (["MIURA Kentaro"], "This is ON-GOING series\nType: Right(→) to Left(←)", None),
    (["ARAKAWA Hiromu"], "222\n222", None),
    (["ARAKAWA Hiromu"], "", None),
    (["ARAKAWA Hiromu"], "Updating", None),
    (["ARAKAWA Hiromu"], "荒川弘", None),
    ([], "Takano Ichigo", None),
])
def test_same_author(ours, theirs, same):
    assert same_author(ours, theirs) is same


class Site:
    name = "suwayomi:42"
    checks_authors = True

    def __init__(self, *listed):
        self.listed = listed  # (id, title, authors)
        self.opened = []

    async def search_series(self, query):
        return [SourceSeries(self.name, id, title) for id, title, _ in self.listed]

    async def get_series_details(self, external_id):
        self.opened.append(external_id)
        id, title, authors = next(x for x in self.listed if x[0] == external_id)
        if isinstance(authors, Exception):
            raise authors
        return SourceSeries(self.name, id, title, authors=authors)


async def link(db, monkeypatch, site, *, best_known=True, authors="NOUDA Tatsuki", **fields):
    asked = []

    async def is_best_known(title, series_id):
        asked.append((title, series_id))
        if isinstance(best_known, Exception):
            raise best_known
        return best_known

    monkeypatch.setattr(tasks.mangaupdates, "is_best_known", is_best_known)
    monkeypatch.setattr(registry, "enabled_direct_sources", lambda values: [site])
    series = Series(title="Orange", mangaupdates_id=1, authors=authors, source_links=[], **fields)
    db.add(series)
    await db.commit()
    await tasks.link_sources(db, series, {})
    return [l.external_id for l in series.source_links], asked


async def test_the_listing_by_the_right_author_is_linked(db, monkeypatch):
    site = Site(("famous", "Orange", "Takano Ichigo"), ("ours", "Orange", "Tatsuki Nouda"))
    assert await link(db, monkeypatch, site) == (["ours"], [])


async def test_a_series_by_someone_else_is_not_linked_or_opened_twice(db, monkeypatch):
    site = Site(("famous", "Orange", "Takano Ichigo"))
    assert await link(db, monkeypatch, site, alt_titles="オレンジ\nOranges") == ([], [])
    assert site.opened == ["famous"]


async def test_only_a_few_listings_are_opened(db, monkeypatch):
    site = Site(*((str(i), "Orange", "Takano Ichigo") for i in range(9)))
    assert await link(db, monkeypatch, site) == ([], [])
    assert len(site.opened) == tasks.MAX_AUTHOR_CHECKS


@pytest.mark.parametrize("best_known, linked", [(True, ["x"]), (False, [])])
async def test_without_an_author_only_the_best_known_series_is_linked(db, monkeypatch, best_known, linked):
    assert await link(db, monkeypatch, Site(("x", "Orange", "")), best_known=best_known) == (linked, [("Orange", 1)])


async def test_a_series_without_known_authors_goes_by_popularity(db, monkeypatch):
    found, asked = await link(db, monkeypatch, Site(("x", "Orange", "Takano Ichigo")), authors="", best_known=False)
    assert (found, len(asked)) == ([], 1)


async def test_linking_waits_until_the_authors_were_read(db, monkeypatch):
    site = Site(("x", "Orange", "Takano Ichigo"))
    assert await link(db, monkeypatch, site, authors=None) == ([], [])
    assert site.opened == []


async def test_mangaupdates_being_down_is_not_held_against_the_site(db, monkeypatch):
    found, _ = await link(db, monkeypatch, Site(("x", "Orange", "")), best_known=httpx.ConnectError("down"))
    assert found == []
    assert not tasks._source_cooling_down("suwayomi:42")
    (retry,) = tasks._link_retry_at.values()
    assert retry < tasks.time.monotonic() + tasks.LINK_RETRY_AFTER_SECONDS / 2  # sooner than after "no match"


async def test_a_page_that_does_not_load_leaves_the_series_unlinked(db, monkeypatch):
    assert await link(db, monkeypatch, Site(("x", "Orange", httpx.ConnectError("down")))) == ([], [])


async def test_sources_without_authors_link_by_title_as_before(db, monkeypatch):
    site = Site(("x", "Orange", "Takano Ichigo"))
    site.checks_authors = False
    assert await link(db, monkeypatch, site, authors=None) == (["x"], [])
    assert site.opened == []


# ---- where the authors come from

def record(id, title, votes, hit=None):
    return {"record": {"series_id": id, "title": title, "rating_votes": votes}, "hit_title": hit or title}


@pytest.mark.parametrize("series_id, title, best", [
    (1, "Orange", False),  # the famous one is only on the list ordered by rating
    (2, "Orange", True),
    (3, "Orange", False),
    (None, "Orange", False),
    (4, "Orange Marmalade", True),
    (9, "Nobody Else Has This", True),
])
async def test_best_known_series_of_a_title(series_id, title, best):
    by_name = [record(1, "Orange", 45), record(3, "Orange (Ke Xin)", 0), record(4, "Orange Marmalade", 1486)]
    by_rating = [record(4, "Orange Marmalade", 1486), record(2, "Orange (TAKANO Ichigo)", 1345)]

    def answer(request):
        rated = json.loads(request.content).get("orderby") == "rating"
        return httpx.Response(200, json={"results": by_rating if rated else by_name})

    with respx.mock:
        respx.post(f"{API_URL}/series/search").mock(side_effect=answer)
        assert await MangaUpdatesProvider().is_best_known(title, series_id) is best


def test_authors_are_read_from_both_providers():
    mu = MangaUpdatesProvider()._to_metadata({"series_id": 1, "title": "Berserk", "authors": [
        {"name": "MIURA Kentaro", "type": "Author"}, {"name": "MIURA Kentaro", "type": "Artist"}, {"name": "Studio Gaga"}]})
    assert mu.authors == ["MIURA Kentaro", "Studio Gaga"]
    staff = [("Story & Art", "Tatsuki Fujimoto"), ("Assistant", "Yukinobu Tatsu"), ("Original Creator", "ONE"),
             ("Translator (English)", "Amanda Haley")]
    al = AniListProvider()._to_metadata({"id": 1, "title": {"romaji": "X"}, "staff": {"edges": [
        {"role": role, "node": {"name": {"full": name}}} for role, name in staff]}})
    assert al.authors == ["Tatsuki Fujimoto", "ONE"]
    assert AniListProvider()._to_metadata({"id": 1, "title": {"romaji": "X"}}).authors == []


@pytest.mark.parametrize("mu_authors, before, after", [
    (["ODA Eiichiro"], None, "Eiichirou Oda\nODA Eiichiro"),
    (None, None, "Eiichirou Oda"),
])
async def test_a_refresh_stores_the_authors(db, monkeypatch, mu_authors, before, after):
    def provider(meta):
        async def get_series(_):
            return meta
        return SimpleNamespace(get_series=get_series)

    def meta(name, authors):
        return SeriesMetadata(name, "1", "One Piece", authors=authors)

    monkeypatch.setattr(tasks, "anilist", provider(meta("anilist", ["Eiichirou Oda"])))
    monkeypatch.setattr(tasks, "mangaupdates", provider(mu_authors and meta("mangaupdates", mu_authors)))
    series = Series(title="One Piece", anilist_id=1, mangaupdates_id=1, authors=before)
    db.add(series)
    await db.commit()
    await tasks.refresh_series_metadata(db, series)
    assert series.authors == after
