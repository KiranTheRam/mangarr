"""Titles, editions and one-volume books that went wrong on real series."""

import zipfile
from types import SimpleNamespace

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr import adding
from mangarr.adding import AddOptions, create_series
from mangarr.api.library import folder_preview, resync_chapters
from mangarr.automation import number_one_shot
from mangarr.jobs import tasks
from mangarr.library.naming import DEFAULT_TEMPLATE, DEFAULT_TEMPLATE_NO_VOLUME
from mangarr.library.scanner import scan_series
from mangarr.metadata.base import SeriesMetadata
from mangarr.metadata.mangaupdates import API_URL, MangaUpdatesProvider, split_author_suffix
from mangarr.models import Base, Chapter, RootFolder, Series, SeriesStatus, SeriesSourceLink
from mangarr.schemas import FolderPreviewIn
from mangarr.sources import registry
from mangarr.sources.base import DirectSource, SourceChapter, SourceSeries
from mangarr.sources.queries import QueryPlan
from mangarr.sources.wikipedia import parse_chapter_metadata
from mangarr.titles import is_other_edition, names_only_series
from mangarr.torrent_selection import torrent_coverage

from .test_torrent_selection import torrent_with


@pytest.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


# ---- MangaUpdates titles and search

@pytest.mark.parametrize("title, expected", [
    ("Look Back (FUJIMOTO Tatsuki)", "Look Back"),
    ("Cat's Eye (SHINOHARA Tooru)", "Cat's Eye"),
    ("Tower of God (Book Version)", "Tower of God (Book Version)"),
    ("Something (TV Version)", "Something (TV Version)"),
    ("Look Back (Pre-serialization)", "Look Back (Pre-serialization)"),
    ("Solo Leveling (Novel)", "Solo Leveling (Novel)"),
    ("Hunter (HD)", "Hunter (HD)"),
    ("(FUJIMOTO Tatsuki)", "(FUJIMOTO Tatsuki)"),
])
def test_author_disambiguator_is_removed_from_titles(title, expected):
    assert split_author_suffix(title) == expected


def test_a_listed_author_proves_a_mixed_case_pen_name():
    assert split_author_suffix("Photograph (Zakotsu)") == "Photograph (Zakotsu)"
    assert split_author_suffix("Photograph (Zakotsu)", ["ZAKOTSU"]) == "Photograph"


@respx.mock
async def test_search_leaves_out_fan_comics_and_novels():
    route = respx.post(f"{API_URL}/series/search").respond(json={"results": [
        {"record": {"series_id": 1, "title": "Look Back (FUJIMOTO Tatsuki)", "year": "2021"}},
    ]})
    [result] = await MangaUpdatesProvider(client=httpx.AsyncClient()).search("Look Back")
    assert result.title == "Look Back"
    assert route.call_count == 1
    assert b'"filter_types":["Doujinshi","Novel"]' in route.calls[0].request.content.replace(b" ", b"")


@respx.mock
async def test_search_falls_back_to_every_type():
    route = respx.post(f"{API_URL}/series/search").mock(side_effect=[
        httpx.Response(200, json={"results": []}),
        httpx.Response(200, json={"results": [{"record": {"series_id": 2, "title": "Only a Novel"}}]}),
    ])
    results = await MangaUpdatesProvider(client=httpx.AsyncClient()).search("Only a Novel")
    assert [r.title for r in results] == ["Only a Novel"]
    assert b"filter_types" not in route.calls[1].request.content


@respx.mock
async def test_exact_title_is_ranked_first():
    respx.post(f"{API_URL}/series/search").respond(json={"results": [
        {"record": {"series_id": 1, "title": "Androids Don't Look Back"}},
        {"record": {"series_id": 2, "title": "Furimuite"}, "hit_title": "Turn Around"},
        {"record": {"series_id": 3, "title": "Look Back (FUJIMOTO Tatsuki)"}},
    ]})
    results = await MangaUpdatesProvider(client=httpx.AsyncClient()).search("look back")
    assert [r.provider_id for r in results] == ["3", "1", "2"]


# ---- series that share a title

async def test_same_title_gets_its_own_folder(db, monkeypatch):
    async def get_series(provider_id):
        return SeriesMetadata(
            provider="mangaupdates", provider_id=provider_id, title="Look Back",
            year={"1": 1991, "2": 2021, "3": 2021}[provider_id],
        )

    monkeypatch.setattr(adding.mangaupdates, "get_series", get_series)
    root = RootFolder(path="/media/manga")
    db.add(root)
    await db.commit()
    added = [
        await create_series(db, AddOptions(root_folder_id=root.id), mangaupdates_id=n) for n in (1, 2, 3)
    ]
    assert [s.folder_name for s in added] == ["Look Back", "Look Back (2021)", "Look Back (3)"]
    # pinned: a scan must not adopt the first series' folder for the others
    assert [s.folder_pinned for s in added] == [False, True, True]


async def test_the_add_dialog_previews_and_keeps_that_folder(db, monkeypatch, tmp_path):
    async def get_series(provider_id):
        return SeriesMetadata(provider="mangaupdates", provider_id=provider_id, title="Look Back", year=2021)

    monkeypatch.setattr(adding.mangaupdates, "get_series", get_series)
    (tmp_path / "Look Back").mkdir()
    root = RootFolder(path=str(tmp_path))
    db.add(root)
    await db.commit()
    ask = FolderPreviewIn(root_folder_id=root.id, title="Look Back", year=2021)
    assert (await folder_preview(ask, db)).matched  # nobody has claimed the folder yet
    first = await create_series(
        db, AddOptions(root_folder_id=root.id, folder_name="Look Back"), mangaupdates_id=1)
    assert (first.folder_name, first.folder_pinned) == ("Look Back", False)

    preview = await folder_preview(ask, db)
    assert (preview.folder_name, preview.matched) == ("Look Back (2021)", False)
    second = await create_series(
        db, AddOptions(root_folder_id=root.id, folder_name=preview.folder_name), mangaupdates_id=2)
    assert (second.folder_name, second.folder_pinned) == ("Look Back (2021)", True)
    # choosing the shared folder on purpose still works
    shared = await create_series(
        db, AddOptions(root_folder_id=root.id, folder_name="Look Back", folder_pinned=True), mangaupdates_id=3)
    assert shared.folder_name == "Look Back"


# ---- resync

async def test_resync_rebuilds_the_chapter_list(db, monkeypatch, tmp_path):
    folder = tmp_path / "Look Back"
    folder.mkdir()
    archive = folder / "Look Back - Ch. 0001.cbz"
    with zipfile.ZipFile(archive, "w") as book:
        book.writestr("001.jpg", b"page")
    series = Series(
        title="Look Back", folder_name="Look Back", status=SeriesStatus.FINISHED,
        root_folder=RootFolder(path=str(tmp_path)), extra_folders=[],
        source_links=[SeriesSourceLink(source_name="mangaplus", external_id="100167", external_title="Look Back")],
        chapters=[Chapter(number=0), Chapter(number=1, downloaded=True, file_path=str(archive))],
    )
    db.add(series)
    await db.commit()

    class Source(DirectSource):
        name = "mangaplus"

        async def search_series(self, title):
            return []

        async def get_pages(self, external_id):
            return []

        async def list_chapters(self, external_id):
            return [SourceChapter("mangaplus", "1", number=0.0)]

    async def settings(session):
        return {}

    monkeypatch.setattr(registry, "apply_settings", settings)
    monkeypatch.setattr(registry, "enabled_direct_sources", lambda values: [Source()])
    out = await resync_chapters(series.id, db)

    rows = (await db.scalars(select(Chapter).where(Chapter.series_id == series.id))).all()
    assert [(row.number, row.downloaded) for row in rows] == [(1.0, True)]
    assert out.chapters == 1


# ---- editions

@pytest.mark.parametrize("candidate, titles, other", [
    ("Girls' Last Tour Official Anthology Comic", ["Girls' Last Tour"], True),
    ("Tower of God (Book Version)", ["Tower of God"], True),
    ("Shoujo Shuumatsu Ryokou (Fan Colored)", ["Shoujo Shuumatsu Ryokou"], True),
    ("Tower of God", ["Tower of God"], False),
    ("The Novel's Extra", ["The Novel's Extra"], False),
    ("Frieren Anthology", ["Frieren: The Anthology"], False),
])
def test_other_edition(candidate, titles, other):
    assert is_other_edition(candidate, titles) is other


async def test_link_prefers_the_original_over_an_edition_sharing_its_alias(db, monkeypatch):
    class MangaDexLike:
        name = "mangadex"

        async def search_series(self, query):
            # the real order: the reprint comes first and lists the title as an alias
            return [
                SourceSeries("mangadex", "book", "Tower of God (Book Version)", alt_titles=["Tower of God", "신의 탑"]),
                SourceSeries("mangadex", "web", "Sinui Tap", alt_titles=["신의 탑"]),
            ]

    monkeypatch.setattr(registry, "enabled_direct_sources", lambda values: [MangaDexLike()])
    series = Series(title="Tower of God", alt_titles="신의 탑", source_links=[])
    db.add(series)
    await db.commit()
    await tasks.link_sources(db, series, {})
    assert [link.external_id for link in series.source_links] == ["web"]


# ---- books released without a volume number

def book(**kwargs):
    fields = {"title": "Nijigahara Holograph", "alt_titles": "虹ヶ原ホログラフ", "folder_name": "",
              "total_volumes": 1, "status": SeriesStatus.FINISHED}
    return SimpleNamespace(**{**fields, **kwargs})


def chapters(*volumes):
    return [Chapter(id=i, number=float(i), volume=v, title="") for i, v in enumerate(volumes, 1)]


def make_cbz(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("p000.png", b"\x89PNG\r\n\x1a\n" + path.name.encode())
    return path


@pytest.mark.parametrize("name, expected", [
    ("Nijigahara Holograph (2014) (Digital) (XRA-Empire)", True),
    ("Nijigahara Holograph - Nijigahara Holograph (2014) (Digital)", True),
    ("Nijigahara Holograph Artbook (2014)", False),
    ("Something Else (2014)", False),
])
def test_names_only_series(name, expected):
    assert names_only_series(name, book()) is expected


def place(payload, series, tracked, library):
    return tasks._place_torrent_files(
        payload, series, tracked, library, DEFAULT_TEMPLATE, DEFAULT_TEMPLATE_NO_VOLUME,
    )


def test_unnumbered_book_covers_a_one_volume_series(tmp_path):
    payload = tmp_path / "Nijigahara Holograph (2014) [Completed]"
    make_cbz(payload / "Nijigahara Holograph (2014) (Digital) (XRA-Empire).cbz")
    # sources had not put chapter 3 in a volume
    placed, coverage, _ = place(payload, book(), chapters(1, 1, None), tmp_path / "library")
    [(dest, chapter, volume)] = placed
    assert (chapter, volume) == (None, 1)
    assert coverage == {str(dest): [1, 2, 3]}


@pytest.mark.parametrize("series", [book(total_volumes=3), book(total_volumes=None)])
def test_unnumbered_book_claims_nothing_in_longer_series(tmp_path, series):
    payload = make_cbz(tmp_path / "in" / "Nijigahara Holograph (2014).cbz")
    placed, coverage, _ = place(payload, series, chapters(1, 1), tmp_path / "library")
    assert coverage == {}
    assert placed[0][1:] == (None, None)


def test_chapter_without_volume_stays_missing_while_a_series_runs(tmp_path):
    payload = make_cbz(tmp_path / "in" / "Nijigahara Holograph (2014).cbz")
    _, coverage, _ = place(
        payload, book(status=SeriesStatus.RELEASING), chapters(1, None), tmp_path / "library"
    )
    assert list(coverage.values()) == [[1]]


def test_two_unnumbered_books_are_not_both_the_volume(tmp_path):
    payload = tmp_path / "in"
    make_cbz(payload / "Nijigahara Holograph (2014) (danke).cbz")
    make_cbz(payload / "Nijigahara Holograph (2014) (XRA-Empire).cbz")
    placed, coverage, _ = place(payload, book(), chapters(1, 1), tmp_path / "library")
    assert len(placed) == 2 and coverage == {}


def test_scan_repairs_books_imported_before_they_were_recognised(tmp_path):
    folder = tmp_path / "Nijigahara Holograph"
    make_cbz(folder / "Nijigahara Holograph - Nijigahara Holograph (2014) (Digital).cbz")
    series = Series(title="Nijigahara Holograph", alt_titles="", total_volumes=1,
                    status=SeriesStatus.FINISHED)
    series.chapters = [Chapter(number=1.0, volume=1), Chapter(number=2.0, volume=None)]
    for chapter in series.chapters:
        chapter.downloaded = chapter.excluded = False
        chapter.file_path = ""
    scan_series(series, series.chapters, [folder])
    assert all(chapter.downloaded for chapter in series.chapters)


def test_automatic_search_counts_an_unnumbered_book():
    metadata = torrent_with("Nijigahara Holograph (2014) (Digital).cbz")
    tracked = chapters(1, 1, None)
    assert torrent_coverage(metadata, "Nijigahara Holograph", tracked, book()) == {1, 2, 3}
    assert torrent_coverage(metadata, "Nijigahara Holograph", tracked, book(total_volumes=2)) == set()


# ---- Wikipedia lists that restart

def test_volumes_that_count_from_one_again_are_not_chapter_numbers():
    # 20th Century Boys: every volume restarts, the first carries an editor's
    # note after the template name, and a sequel reuses volume numbers below it
    listing = "\n".join(
        "{{Graphic novel list%s\n| VolumeNumber = %d\n| ChapterList = {{Numbered list|%s}}\n}}"
        % (note, volume, "|".join(f"V{volume}C{n}" for n in range(1, 12)))
        for volume, note in ((1, "\n<!-- PLEASE NOTE -->"), (2, ""), (3, ""), (1, ""), (2, ""))
    )
    rows = parse_chapter_metadata(listing)
    assert [(row.number, row.volume, row.title) for row in rows] == [
        (float(n), 1, f"V1C{n}") for n in range(1, 12)
    ]


# ---- one-shots

def listing(*numbers):
    return [SourceChapter("mangaplus", str(n), number=float(n)) for n in numbers]


def one_shot(status=SeriesStatus.FINISHED, **owned):
    rows = [Chapter(number=float(n[1:]), downloaded=got) for n, got in owned.items()]
    return SimpleNamespace(status=status, chapters=rows)


@pytest.mark.parametrize("series, numbers, expected", [
    (one_shot(), [0], [1]),
    (one_shot(c1=True), [0, 0], [1, 1]),
    (one_shot(c0=True), [0], [0]),  # already on disk under that number
    (one_shot(c1=False, c2=False), [0], [0]),  # a prologue
    (one_shot(status=SeriesStatus.RELEASING), [0], [0]),
    (one_shot(), [0, 1], [0, 1]),
])
def test_unnumbered_one_shot_is_chapter_one(series, numbers, expected):
    assert [ch.number for ch in number_one_shot(listing(*numbers), series)] == expected


# ---- queries

def asked(indexer, queries, results):
    plan = QueryPlan(indexer, queries)
    sent = []
    for query in plan:
        sent.append(query)
        plan.answered(query, results)
    return sent


def test_query_plan_skips_queries_that_cannot_find_more():
    nyaa = SimpleNamespace(full_page=75, latin_titles=True)
    queries = ["Look Back", "Look Back (Official)", "ルックバック", "Rukku Bakku"]
    assert asked(nyaa, queries, results=3) == ["Look Back", "Rukku Bakku"]
    # a full page may be cut short, so the narrower query can still add releases
    assert asked(nyaa, queries, results=75) == ["Look Back", "Look Back (Official)", "Rukku Bakku"]
    # nothing is assumed about other indexers
    assert asked(SimpleNamespace(), queries, results=0) == queries
    assert asked(nyaa, ["ルックバック"], results=0) == ["ルックバック"]
