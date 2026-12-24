import httpx
import pytest
import respx

from mangarr import USER_AGENT
from mangarr.sources import health
from mangarr.sources.base import SourceVolume
from mangarr.automation import select_group_variants
from mangarr.sources.atsumaru import CDN_URL, SITE_URL, AtsumaruSource

SEARCH_URL = f"{SITE_URL}/collections/manga/documents/search"


@respx.mock
async def test_whole_volumes_are_not_advertised_as_chapters():
    respx.get(f"{SITE_URL}/api/manga/page").respond(
        200, json={"mangaPage": {"scanlators": []}},
    )
    respx.get(f"{SITE_URL}/api/manga/info").respond(200, json={"chapters": [
        # Nana's 21 books use volume numbers in the API's chapter field.
        *[{"id": f"v{n}", "number": n, "title": f"Volume {n}", "pageCount": 190}
          for n in range(1, 22)],
        {"id": "fraction", "number": 2, "title": "Volume 2.5", "pageCount": 101},
        {"id": "short", "number": 2, "title": "Vol. 2 - Afterword", "pageCount": 190},
        # A chapter labeled with its containing volume is still a chapter.
        {"id": "range", "number": 9, "title": "Vol. 9 Ch. 22-24", "pageCount": 133},
        {"id": "c81", "number": 22, "title": "Vol. 22 Ch. 81", "pageCount": 30},
        {"id": "c82", "number": 82, "title": "Volume 22: Chapter 82", "pageCount": 30},
        {"id": "c83", "number": 83, "title": "Chapter 83", "pageCount": 30},
    ]})
    source = AtsumaruSource()
    try:
        chapters = await source.list_chapters("uSlgj")
        releases = await source.list_releases("uSlgj")
    finally:
        await source._client.aclose()

    assert [c.number for c in chapters] == [81, 82, 83]
    assert [v.number for v in releases if isinstance(v, SourceVolume)] == list(range(1, 22))


@respx.mock
@pytest.mark.parametrize("title", ["Volume 1", "vol. 1", "Volume 1 - Nana Komatsu"])
async def test_old_queued_volume_cannot_be_written_as_a_chapter(title, tmp_path):
    from types import SimpleNamespace

    from mangarr.download.direct import download_chapter_to_cbz

    reader = respx.get(f"{SITE_URL}/api/read/chapter").respond(200, json={
        "readChapter": {"number": 1, "title": title, "pages": [
            {"number": 0, "image": "/static/pages/uSlgj/book/0.webp"},
        ]},
    })
    source = AtsumaruSource()
    try:
        with pytest.raises(ValueError, match="whole volume for chapter 1"):
            await download_chapter_to_cbz(
                source, "uSlgj|book", SimpleNamespace(title="Nana"),
                SimpleNamespace(number=1), tmp_path / "Nana - Ch. 0001.cbz",
            )
    finally:
        await source._client.aclose()

    assert reader.call_count == 1
    assert len(respx.calls) == 1  # metadata only; no page images fetched
    assert list(tmp_path.iterdir()) == []


@respx.mock
async def test_chapter_download_keeps_the_source_page_order():
    respx.get(f"{SITE_URL}/api/read/chapter").respond(200, json={
        "readChapter": {"number": 81, "title": "Chapter 81", "pages": [
            {"number": 1, "image": "/pages/second.webp"},
            {"number": 0, "image": "/pages/first.webp"},
        ]},
    })
    source = AtsumaruSource()
    try:
        assert await source.get_pages_for_chapter("uSlgj|c81", 81) == [
            f"{CDN_URL}/pages/first.webp", f"{CDN_URL}/pages/second.webp",
        ]
    finally:
        await source._client.aclose()


@respx.mock
async def test_search_returns_comics_with_alt_titles_and_skips_novels():
    route = respx.get(SEARCH_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "hits": [
                    {"document": {"id": "RxJM9", "title": "Omniscient Reader", "medium": "Comic",
                                  "authors": ["Sing", "Song"], "englishTitle": "Omniscient Reader's Viewpoint",
                                  "otherNames": ["전지적 독자 시점", "ORV", "Omniscient Reader"]}},
                    {"document": {"id": "xD_v", "title": "Omniscient Reader's Viewpoint", "medium": "Novel"}},
                    {"document": {"id": "gone", "title": "Hidden", "medium": "Comic", "hidden": True}},
                ]
            },
        )
    )
    source = AtsumaruSource()
    results = await source.search_series("omniscient reader")

    assert [(r.external_id, r.title) for r in results] == [("RxJM9", "Omniscient Reader")]
    assert results[0].authors == "Sing\nSong"
    assert results[0].alt_titles == ["Omniscient Reader's Viewpoint", "전지적 독자 시점", "ORV"]
    assert results[0].url == f"{SITE_URL}/manga/RxJM9"
    assert route.calls.last.request.url.params["q"] == "omniscient reader"
    await source._client.aclose()


async def test_search_empty_query_returns_nothing():
    source = AtsumaruSource()
    assert await source.search_series("  ") == []
    await source._client.aclose()


@respx.mock
async def test_list_chapters_takes_best_ranked_group_with_pages():
    respx.get(f"{SITE_URL}/api/manga/page").mock(
        return_value=httpx.Response(
            200,
            json={"mangaPage": {"scanlators": [
                {"id": "low", "name": "Delta", "score": 0},
                {"id": "top", "name": "Alpha", "score": 20},
                {"id": "mid", "name": "Flame", "score": 10},
            ]}},
        )
    )
    respx.get(f"{SITE_URL}/api/manga/info").mock(
        return_value=httpx.Response(
            200,
            json={"chapters": [
                {"id": "a1", "number": 1, "title": "Chapter 1", "pageCount": 20, "scanId": "low"},
                {"id": "b1", "number": 1, "title": "Chapter 1", "pageCount": 21, "scanId": "top"},
                # the preferred group's copy has no pages → fall back to "mid"
                {"id": "b2", "number": 2, "title": "Chapter 2", "pageCount": 0, "scanId": "top"},
                {"id": "c2", "number": 2, "title": "Chapter 2 - The Fall", "pageCount": 18, "scanId": "mid"},
                {"id": "d2", "number": 2, "title": "Chapter 2", "pageCount": 18, "scanId": "unknown"},
                {"id": "e3", "number": 10.5, "title": "Episode 10.5", "pageCount": 5, "scanId": "unknown"},
                {"id": "f4", "number": 11, "title": "# 11", "pageCount": 5, "scanId": "unknown"},
            ]},
        )
    )
    source = AtsumaruSource()
    listing = await source.list_chapters("RxJM9")

    # every group's copy with pages is listed, best-ranked group first
    assert [(c.number, c.external_id, c.group) for c in listing] == [
        (1.0, "RxJM9|b1", "Alpha"),
        (1.0, "RxJM9|a1", "Delta"),
        (2.0, "RxJM9|c2", "Flame"),
        (2.0, "RxJM9|d2", ""),
        (10.5, "RxJM9|e3", ""),
        (11.0, "RxJM9|f4", ""),
    ]
    # with no group preferences the pick is the site's best-ranked copy
    chapters = select_group_variants(listing)
    assert [(c.number, c.external_id, c.title) for c in chapters] == [
        (1.0, "RxJM9|b1", ""),
        (2.0, "RxJM9|c2", "Chapter 2 - The Fall"),
        (10.5, "RxJM9|e3", ""),
        (11.0, "RxJM9|f4", ""),
    ]
    assert chapters[0].url == f"{SITE_URL}/read/RxJM9/b1"
    # a preferred group wins over the site's ranking
    preferred = select_group_variants(listing, preferred=["delta"])
    assert preferred[0].external_id == "RxJM9|a1"
    await source._client.aclose()


@respx.mock
async def test_get_pages_orders_pages_and_resolves_cdn_urls():
    route = respx.get(f"{SITE_URL}/api/read/chapter").mock(
        return_value=httpx.Response(
            200,
            json={"readChapter": {"pages": [
                {"number": 1, "image": "/static/pages/x/1.avif"},
                {"number": 0, "image": "/static/pages/x/0.webp"},
                {"number": 2, "image": "https://cdn.example/2.avif"},
                {"number": 3},
            ]}},
        )
    )
    source = AtsumaruSource()
    pages = await source.get_pages("RxJM9|b1")

    assert pages == [
        f"{CDN_URL}/static/pages/x/0.webp",
        f"{CDN_URL}/static/pages/x/1.avif",
        "https://cdn.example/2.avif",
    ]
    assert dict(route.calls.last.request.url.params) == {"mangaId": "RxJM9", "chapterId": "b1"}
    await source._client.aclose()


@respx.mock
async def test_season_local_and_zero_based_overall_copies_share_one_based_numbers():
    respx.get(f"{SITE_URL}/api/manga/page").mock(
        return_value=httpx.Response(200, json={"mangaPage": {"scanlators": []}})
    )
    rows = [
        {"id": "s1-0", "number": 0, "title": "Chapter 0 S1", "pageCount": 1},
        {"id": "s1-1", "number": 1, "title": "Chapter 1 S1", "pageCount": 1},
        {"id": "s2-0", "number": 0, "title": "Chapter 0 S2", "pageCount": 1},
        {"id": "s2-1", "number": 1, "title": "Chapter 1 S2", "pageCount": 1},
        *[
            {"id": f"all-{number}", "number": number, "title": "", "pageCount": 1}
            for number in range(4)
        ],
    ]
    respx.get(f"{SITE_URL}/api/manga/info").mock(
        return_value=httpx.Response(200, json={"chapters": rows})
    )
    source = AtsumaruSource()

    chapters = await source.list_chapters("TOWER")

    assert sorted(set(chapter.number for chapter in chapters)) == [1.0, 2.0, 3.0, 4.0]
    assert len(chapters) == 8
    assert all(chapter.title == "" for chapter in chapters)
    await source._client.aclose()


@respx.mock
async def test_whole_volumes_never_stand_in_for_chapters_even_on_retry():
    respx.get(f"{SITE_URL}/api/manga/page").respond(json={})
    respx.get(f"{SITE_URL}/api/manga/info").respond(json={"chapters": [
        {"id": "v", "number": 21, "title": "Volume 21", "pageCount": 188},
        {"id": "c", "number": 21, "title": "Vol. 6 Chapter 21", "pageCount": 20},
        {"id": "s", "number": 1, "title": "Vol. 01 (Digital)", "pageCount": 181},
        {"id": "extra", "number": 13.1, "title": "Volume 3 Extras", "pageCount": 7},
    ]})
    respx.get(f"{SITE_URL}/api/read/chapter").respond(json={"readChapter": {
        "title": "Volume 21", "pages": [{"number": 0, "image": "154.webp"}],
    }})
    async with httpx.AsyncClient() as client:
        source = AtsumaruSource(client)
        assert [c.external_id for c in await source.list_chapters("A")] == ["A|extra", "A|c"]
        with pytest.raises(ValueError, match="whole volume"):
            await source.get_pages_for_chapter("A|v", 21)


@respx.mock
async def test_reader_order_uses_numeric_indices_and_rejects_broken_sequences():
    route = respx.get(f"{SITE_URL}/api/read/chapter")
    async with httpx.AsyncClient() as client:
        source = AtsumaruSource(client)
        pages = [{"number": str(i), "image": f"{10-i}.webp"} for i in reversed(range(11))]
        route.respond(json={"readChapter": {"pages": pages}})
        assert await source.get_pages("A|x") == [f"{CDN_URL}/{i}.webp" for i in reversed(range(11))]
        for indices in ([0, 0], [1, 3], [None, 1], [2, 3]):
            route.respond(json={"readChapter": {"pages": [
                {"number": i, "image": "1.webp"} for i in indices
            ]}})
            with pytest.raises(ValueError, match="Atsumaru page"):
                await source.get_pages("A|x")


@respx.mock
async def test_api_and_images_use_httpx_default_without_changing_shared_client():
    search = respx.get(SEARCH_URL).respond(json={"hits": []})
    image = respx.get(f"{CDN_URL}/page.avif").respond(content=b"image")
    source = AtsumaruSource()
    async with source._client, httpx.AsyncClient(headers={"User-Agent": USER_AGENT}) as downloader:
        await source.search_series("One Piece")
        await source.download_page(downloader, f"{CDN_URL}/page.avif")
        assert downloader.headers["User-Agent"] == USER_AGENT
    for route in (search, image):
        headers = route.calls.last.request.headers
        assert headers["User-Agent"] == f"python-httpx/{httpx.__version__}"
        assert headers["Referer"] == f"{SITE_URL}/"


@respx.mock
async def test_forbidden_reports_http_status_without_assuming_the_cause():
    respx.get(SEARCH_URL).respond(403)
    source = AtsumaruSource()
    async with source._client:
        with pytest.raises(httpx.HTTPStatusError) as caught:
            await source.search_series("Berserk")
    assert health.describe(caught.value) == "refused the request (HTTP 403)"
