"""Per-series automation: monitoring modes, source overrides, scanlation
group preferences, upgrades, volume merging, and finished-series handling —
against a real (in-memory) database where the monitor loop is involved."""

import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload

from mangarr import automation, db as db_module, metadata_issues
from mangarr.api.search import search_releases
from mangarr.api.series import update_series
from mangarr.jobs import tasks
from mangarr.library.rename import RenameItem, apply_renames
from mangarr.library.volume_merge import merge_chapter_archives
from mangarr.models import (
    Base,
    Chapter,
    Download,
    DownloadKind,
    DownloadStatus,
    HistoryEvent,
    LibraryIssue,
    RootFolder,
    Series,
    SeriesSourceLink,
    SeriesStatus,
)
from mangarr.schemas import SeriesUpdateIn
from mangarr.sources import asura, registry
from mangarr.sources.base import DirectSource, SourceChapter

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 16


class ListingSource(DirectSource):
    """Serves a fixed listing: {number: [group, …]} — one copy per group."""

    def __init__(self, name, listing):
        self.name = name
        self.listing = listing

    async def search_series(self, query):
        return []

    async def list_chapters(self, external_id):
        return [
            SourceChapter(
                source_name=self.name, external_id=f"{self.name}-{n:g}-{group}",
                number=float(n), group=group,
            )
            for n, groups in sorted(self.listing.items())
            for group in groups
        ]

    async def get_pages(self, chapter_external_id):
        return []


def _values(*names):
    values = {"source_priority": ",".join(names)}
    for name in names:
        values[f"source_{name}_enabled"] = "true"
    return values


@pytest.fixture
async def db_session(tmp_path):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        # the monitor only grabs for a series with a mounted root folder (one
        # holding files when the series has downloaded chapters)
        (tmp_path / "library" / "Other Series").mkdir(parents=True)
        session.info["library"] = RootFolder(path=str(tmp_path / "library"))
        yield session
    await engine.dispose()


async def _load(session, series_id):
    result = await session.execute(
        select(Series)
        .options(selectinload(Series.chapters), selectinload(Series.source_links),
                 selectinload(Series.root_folder), selectinload(Series.extra_folders))
        .where(Series.id == series_id)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()


async def _series(session, chapters=(), links=(), **fields):
    fields.setdefault("root_folder", session.info["library"])
    series = Series(title="Test Series", sort_title="test series", **fields)
    for name in links:
        series.source_links.append(SeriesSourceLink(source_name=name, external_id="x"))
    series.chapters.extend(chapters)
    session.add(series)
    await session.commit()
    return await _load(session, series.id)


async def _queued(session):
    rows = await session.execute(select(Download).order_by(Download.id))
    return [(d.chapter_id, d.source_name, d.release_group, d.title) for d in rows.scalars()]


@pytest.mark.parametrize("has_uncollected_chapter", [False, True])
async def test_nana_volume_listing_cannot_change_chapter_coverage(
    db_session, monkeypatch, has_uncollected_chapter,
):
    from mangarr.sources.atsumaru import AtsumaruSource

    source = AtsumaruSource()

    async def catalog(path, params=None):
        if path == "/api/manga/page":
            return {"mangaPage": {"scanlators": []}}
        assert path == "/api/manga/info"
        return {"chapters": [
            {"id": f"v{n}", "number": n, "title": f"Volume {n}", "pageCount": 190}
            for n in range(1, 22)
        ]}

    monkeypatch.setattr(source, "_get", catalog)
    fallback = ListingSource("other", {81: ["Team"]} if has_uncollected_chapter else {})
    monkeypatch.setattr(registry, "enabled_direct_sources", lambda _values: [source, fallback])
    monkeypatch.setitem(registry.DIRECT_SOURCES, "other", fallback)
    series = await _series(
        db_session, links=["atsumaru", "other"],
        chapters=[_chapter(n, volume=2 if n <= 80 else None, downloaded=n <= 80)
                  for n in range(1, 85)],
    )
    # A previous refresh incorrectly claimed Atsumaru served these chapters.
    for chapter in series.chapters[:21]:
        chapter.available_sources = "atsumaru"
    values = _values("atsumaru", "other")
    cache = {}
    try:
        assert await tasks.update_chapters(db_session, series, values, cache) == 0
        assert await tasks.grab_missing_chapters(
            db_session, series, values, chapter_cache=cache,
        ) == int(has_uncollected_chapter)
    finally:
        await source._client.aclose()

    assert len(series.chapters) == 84
    assert all(c.title != f"Volume {c.number:g}" for c in series.chapters)
    assert all(c.available_sources == ("other" if has_uncollected_chapter and c.number == 81 else "")
               for c in series.chapters)
    assert [c.number for c in series.chapters if not c.downloaded] == [81, 82, 83, 84]
    assert all(c.monitored for c in series.chapters if not c.downloaded)
    queued = await _queued(db_session)
    if has_uncollected_chapter:
        chapter81 = next(c for c in series.chapters if c.number == 81)
        assert len(queued) == 1
        assert queued[0][:3] == (chapter81.id, "other", "Team")
    else:
        assert queued == []


# ------------------------------------------------------------ monitoring

def _chapter(number, volume=None, downloaded=False, **fields):
    return Chapter(number=float(number), volume=volume, downloaded=downloaded,
                   monitored=True, excluded=False, **fields)


def test_monitor_modes_decide_which_chapters_are_wanted():
    chapters = [_chapter(1, 1, downloaded=True), _chapter(2, 1), _chapter(3, 2), _chapter(4)]

    def monitored(mode, monitor_from=None, monitored=True):
        series = Series(monitored=monitored, monitor_mode=mode, monitor_from=monitor_from)
        automation.apply_monitor_mode(series, chapters)
        return [c.number for c in chapters if c.monitored]

    assert monitored("all") == [1, 2, 3, 4]
    assert monitored("missing") == [2, 3, 4]
    assert monitored("future") == []  # nothing newer than chapter 4 yet
    assert monitored("from_chapter", 3) == [3, 4]
    # latest volume (2) starts at chapter 3; uncollected chapter 4 follows it
    assert monitored("latest_volume") == [3, 4]
    assert monitored("none") == []
    assert monitored("all", monitored=False) == []


def test_future_mode_monitors_only_chapters_after_the_threshold():
    series = Series(monitored=True, monitor_mode="future", monitor_from=10.0)
    assert not automation.chapter_is_wanted(series, 10.0)
    assert automation.chapter_is_wanted(series, 10.5)
    # unresolved threshold: conservative until the chapter list is known
    series.monitor_from = None
    assert not automation.chapter_is_wanted(series, 99.0)


def test_latest_volume_without_volume_data_starts_at_newest_chapter():
    series = Series(monitored=True, monitor_mode="latest_volume")
    chapters = [_chapter(1), _chapter(2), _chapter(3)]
    automation.apply_monitor_mode(series, chapters)
    assert series.monitor_from == 3.0
    assert [c.monitored for c in chapters] == [False, False, True]


async def test_future_mode_chosen_at_add_time_resolves_on_first_sync(
    db_session, monkeypatch
):
    source = ListingSource("alpha", {1: [""], 2: [""], 3: [""]})
    monkeypatch.setattr(registry, "DIRECT_SOURCES", {"alpha": source})
    series = await _series(db_session, links=["alpha"], monitored=True, monitor_mode="future")
    await tasks.update_chapters(db_session, series, _values("alpha"))
    assert series.monitor_from == 3.0
    assert not any(c.monitored for c in series.chapters)
    # a chapter released later is past the threshold
    source.listing[4] = [""]
    await tasks.update_chapters(db_session, series, _values("alpha"))
    assert {c.number: c.monitored for c in series.chapters} == {
        1.0: False, 2.0: False, 3.0: False, 4.0: True,
    }


async def test_update_series_applies_mode_and_requires_threshold(db_session):
    series = await _series(
        db_session, chapters=[_chapter(1), _chapter(2), _chapter(3)], monitored=True,
    )
    out = await update_series(
        series.id, SeriesUpdateIn(monitor_mode="from_chapter", monitor_from=2), db_session
    )
    assert out.monitor_mode == "from_chapter"
    assert [c.monitored for c in sorted(out.chapters, key=lambda c: c.number)] == [
        False, True, True,
    ]
    # unmonitoring clears every flag; re-monitoring re-applies the mode
    await update_series(series.id, SeriesUpdateIn(monitored=False), db_session)
    out = await update_series(series.id, SeriesUpdateIn(monitored=True), db_session)
    assert [c.monitored for c in sorted(out.chapters, key=lambda c: c.number)] == [
        False, True, True,
    ]


async def test_unchanged_monitor_from_does_not_reset_chapter_toggles(db_session):
    chapters = [_chapter(1), _chapter(2), _chapter(3)]
    chapters[0].monitored = False
    chapters[2].monitored = False
    series = await _series(
        db_session,
        chapters=chapters,
        monitored=True,
        monitor_mode="from_chapter",
        monitor_from=2,
    )
    out = await update_series(
        series.id,
        SeriesUpdateIn(monitor_from=2, blocked_groups=["Bad Scans"]),
        db_session,
    )
    assert [c.monitored for c in sorted(out.chapters, key=lambda c: c.number)] == [
        False, True, False,
    ]


async def test_monitored_toggle_preserves_resolved_future_threshold(db_session):
    chapters = [_chapter(1), _chapter(2), _chapter(3), _chapter(4)]
    chapters[0].monitored = False
    chapters[1].monitored = False
    series = await _series(
        db_session,
        chapters=chapters,
        monitored=True,
        monitor_mode="future",
        monitor_from=2,
    )
    await update_series(series.id, SeriesUpdateIn(monitored=False), db_session)
    out = await update_series(series.id, SeriesUpdateIn(monitored=True), db_session)
    assert out.monitor_from == 2
    assert [c.monitored for c in sorted(out.chapters, key=lambda c: c.number)] == [
        False, False, True, True,
    ]


async def test_from_chapter_mode_needs_a_threshold(db_session):
    series = await _series(db_session, chapters=[_chapter(1)])
    with pytest.raises(HTTPException) as err:
        await update_series(series.id, SeriesUpdateIn(monitor_mode="from_chapter"), db_session)
    assert err.value.status_code == 422


async def test_update_series_validates_source_names(db_session):
    series = await _series(db_session)
    with pytest.raises(HTTPException):
        await update_series(series.id, SeriesUpdateIn(source_priority=["nope"]), db_session)
    out = await update_series(
        series.id,
        SeriesUpdateIn(source_priority=["asura", "mangadex"], blocked_sources=["weebcentral"],
                       preferred_groups=["Group A", " Group  B ", "Group A"]),
        db_session,
    )
    assert out.source_priority == ["asura", "mangadex"]
    assert out.blocked_sources == ["weebcentral"]
    assert out.preferred_groups == ["Group A", "Group B"]
    assert "weebcentral" not in out.effective_source_order


# ---------------------------------------------------------- source order

def test_series_source_override_and_blocking():
    series = Series(source_priority="gamma,alpha", blocked_sources="beta")
    assert automation.order_sources(["alpha", "beta", "gamma", "delta"], series) == [
        "gamma", "alpha", "delta",
    ]
    assert automation.order_sources(["alpha", "beta"], Series()) == ["alpha", "beta"]


async def test_grab_follows_series_order_and_skips_blocked_source(db_session, monkeypatch):
    monkeypatch.setattr(registry, "DIRECT_SOURCES", {
        "alpha": ListingSource("alpha", {1: [""], 2: [""]}),
        "beta": ListingSource("beta", {1: [""], 2: [""], 3: [""]}),
        "gamma": ListingSource("gamma", {3: [""]}),
    })
    series = await _series(
        db_session, chapters=[_chapter(1), _chapter(2), _chapter(3)],
        links=["alpha", "beta", "gamma"], source_priority="beta", blocked_sources="gamma",
    )
    await tasks.grab_missing_chapters(db_session, series, _values("alpha", "beta", "gamma"))
    assert [source for _, source, _, _ in await _queued(db_session)] == ["beta", "beta", "beta"]


async def test_asura_unlock_on_refresh_and_alternate_source(db_session, monkeypatch):
    unlock_at = datetime.now(timezone.utc) - timedelta(minutes=5)

    class Clock(datetime):
        current = unlock_at - timedelta(minutes=1)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    def asura_response(request):
        assert request.url.path == "/api/series/x/chapters"
        return httpx.Response(200, json={"data": [
            {"number": 105, "page_count": 28, "is_premium": True,
             "early_access_until": unlock_at.isoformat()},
            {"number": 104, "page_count": 28, "is_premium": True,
             "early_access_until": unlock_at.isoformat()},
            {"number": 103, "page_count": 23, "is_premium": False,
             "early_access_until": unlock_at.isoformat()},
            {"number": 102, "page_count": 26, "is_premium": False},
        ]})

    monkeypatch.setattr(asura, "datetime", Clock, raising=False)
    values = _values("asura", "beta")

    async def apply_settings(session):
        return values

    monkeypatch.setattr(registry, "apply_settings", apply_settings)
    async with httpx.AsyncClient(transport=httpx.MockTransport(asura_response)) as client:
        monkeypatch.setattr(registry, "DIRECT_SOURCES", {
            "asura": asura.AsuraSource(client=client),
            "beta": ListingSource("beta", {104: [""]}),
        })
        previously_failed = _chapter(103, available_sources="asura")
        series = await _series(db_session, chapters=[previously_failed], links=["asura", "beta"])
        db_session.add(Download(
            series_id=series.id, chapter_id=previously_failed.id, kind=DownloadKind.DIRECT,
            status=DownloadStatus.FAILED, source_name="asura", payload="x|103",
            error="asura returned no pages for chapter 103.0", updated_at=Clock.current,
        ))
        await db_session.commit()

        chapter_cache = {}
        await tasks.update_chapters(db_session, series, values, chapter_cache)
        assert {ch.number: ch.available_sources for ch in series.chapters} == {
            102: "asura", 103: "", 104: "beta",
        }
        releases = await search_releases(
            series_id=series.id, include_torrents=False, session=db_session,
        )
        assert {(r.chapter_number, r.source_name) for r in releases} == {
            (102, "asura"), (104, "beta"),
        }
        assert await tasks.grab_missing_chapters(
            db_session, series, values, chapter_cache=chapter_cache,
        ) == 2

        Clock.current = unlock_at
        chapter_cache = {}
        await tasks.update_chapters(db_session, series, values, chapter_cache)
        assert {ch.number: ch.available_sources for ch in series.chapters} == {
            102: "asura", 103: "asura", 104: "asura,beta", 105: "asura",
        }
        assert await tasks.grab_missing_chapters(
            db_session, series, values, chapter_cache=chapter_cache,
        ) == 2
        queued = (await db_session.scalars(
            select(Download).where(Download.status == DownloadStatus.QUEUED)
        )).all()
        assert {(dl.source_name, dl.payload) for dl in queued} == {
            ("asura", "x|102"), ("asura", "x|103"), ("beta", "beta-104-"), ("asura", "x|105"),
        }

        # A failure at or after the unlock still gets the normal cooldown.
        retried = next(dl for dl in queued if dl.payload == "x|103")
        retried.status = DownloadStatus.FAILED
        retried.error = "asura returned no pages for chapter 103.0"
        retried.updated_at = unlock_at
        await db_session.commit()
        assert await tasks.grab_missing_chapters(db_session, series, values) == 0


# ---------------------------------------------------- scanlation groups

def test_group_selection_prefers_blocks_and_matches_joint_releases():
    listing = [
        SourceChapter("s", "1a", 1.0, group="Alpha"),
        SourceChapter("s", "1b", 1.0, group="Beta & Gamma"),
        SourceChapter("s", "2a", 2.0, group="Alpha"),
        SourceChapter("s", "3a", 3.0, group="Delta"),
    ]
    assert [c.external_id for c in automation.select_group_variants(listing)] == [
        "1a", "2a", "3a",
    ]
    picked = automation.select_group_variants(listing, preferred=["gamma"], blocked=["delta"])
    # joint release matches its member; the blocked group's only copy is dropped
    assert [c.external_id for c in picked] == ["1b", "2a"]


def test_group_matching_handles_joint_entries_without_overmatching_solo_releases():
    assert automation.group_is_blocked("Alpha & Beta", ["Alpha"])
    assert automation.group_is_blocked("Alpha & Beta", ["Alpha & Beta"])
    assert automation.group_is_blocked("Beta & Alpha", ["Alpha & Beta"])
    assert not automation.group_is_blocked("Alpha", ["Alpha & Beta"])


def test_group_matching_preserves_a_whole_name_containing_ampersand():
    assert automation.group_is_blocked("Hachi & Co Scans", ["Hachi & Co Scans"])


def test_group_preference_rank_uses_the_earliest_matching_joint_entry():
    listing = [
        SourceChapter("s", "alpha", 1.0, group="Alpha"),
        SourceChapter("s", "joint", 1.0, group="Beta & Gamma"),
    ]
    picked = automation.select_group_variants(
        listing, preferred=["Gamma & Beta", "Alpha", "Beta"]
    )
    assert [c.external_id for c in picked] == ["joint"]


async def test_grab_uses_preferred_group_and_records_it(db_session, monkeypatch):
    monkeypatch.setattr(registry, "DIRECT_SOURCES", {
        "alpha": ListingSource("alpha", {1: ["Fast Scans", "Good Scans"]}),
    })
    series = await _series(db_session, chapters=[_chapter(1)], links=["alpha"],
                           preferred_groups="good scans")
    await tasks.grab_missing_chapters(db_session, series, _values("alpha"))
    [(_, source, group, title)] = await _queued(db_session)
    assert (source, group) == ("alpha", "Good Scans")
    assert "[Good Scans]" in title


# --------------------------------------------------------------- upgrades

async def test_upgrade_replaces_lower_priority_download(db_session, monkeypatch):
    monkeypatch.setattr(registry, "DIRECT_SOURCES", {
        "alpha": ListingSource("alpha", {1: [""], 2: [""], 3: [""]}),
        "beta": ListingSource("beta", {1: [""], 2: [""], 3: [""]}),
    })
    chapters = [
        # mangarr's own download from the lower-priority source: upgraded
        _chapter(1, downloaded=True, file_path="/lib/c1.cbz", file_source="beta"),
        # already from the best source: left alone
        _chapter(2, downloaded=True, file_path="/lib/c2.cbz", file_source="alpha"),
        # adopted from disk (no provenance): never replaced
        _chapter(3, downloaded=True, file_path="/lib/c3.cbz"),
    ]
    series = await _series(db_session, chapters=chapters, links=["alpha", "beta"],
                           upgrades_enabled=True)
    await tasks.grab_missing_chapters(db_session, series, _values("alpha", "beta"))
    queued = await _queued(db_session)
    c1 = next(c for c in series.chapters if c.number == 1.0)
    assert [(chapter_id, source) for chapter_id, source, _, _ in queued] == [(c1.id, "alpha")]
    assert queued[0][3].endswith("(upgrade)")


async def test_upgrades_respect_cutoff_and_toggle(db_session, monkeypatch):
    monkeypatch.setattr(registry, "DIRECT_SOURCES", {
        name: ListingSource(name, {1: [""]}) for name in ("alpha", "beta", "gamma")
    })
    chapter = _chapter(1, downloaded=True, file_path="/lib/c1.cbz", file_source="beta")
    series = await _series(db_session, chapters=[chapter], links=["alpha", "beta", "gamma"],
                           upgrades_enabled=True, upgrade_cutoff="beta")
    values = _values("alpha", "beta", "gamma")
    await tasks.grab_missing_chapters(db_session, series, values)
    assert await _queued(db_session) == []  # beta already meets the cutoff

    series.upgrade_cutoff = ""
    series.upgrades_enabled = False
    await tasks.grab_missing_chapters(db_session, series, values)
    assert await _queued(db_session) == []  # upgrades off


async def test_blocked_group_file_is_upgraded_even_from_same_source(db_session, monkeypatch):
    monkeypatch.setattr(registry, "DIRECT_SOURCES", {
        "alpha": ListingSource("alpha", {1: ["Bad Scans", "Fine Scans"]}),
    })
    chapter = _chapter(1, downloaded=True, file_path="/lib/c1.cbz",
                       file_source="alpha", file_group="Bad Scans")
    series = await _series(db_session, chapters=[chapter], links=["alpha"],
                           upgrades_enabled=True, blocked_groups="bad scans")
    await tasks.grab_missing_chapters(db_session, series, _values("alpha"))
    [(_, source, group, _)] = await _queued(db_session)
    assert (source, group) == ("alpha", "Fine Scans")


async def test_upgraded_download_removes_replaced_file(db_session, tmp_path, monkeypatch):
    monkeypatch.setitem(tasks.registry.DIRECT_SOURCES, "alpha", ListingSource("alpha", {}))
    old = tmp_path / "Test Series" / "old name.cbz"
    old.parent.mkdir()
    old.write_bytes(b"old")
    chapter = _chapter(1, downloaded=True, file_path=str(old), file_source="beta")
    monkeypatch.setitem(tasks.registry.DIRECT_SOURCES, "beta", ListingSource("beta", {}))
    series = await _series(db_session, chapters=[chapter],
                           root_folder=RootFolder(path=str(tmp_path)), folder_name="Test Series")
    dl = Download(series_id=series.id, chapter_id=series.chapters[0].id,
                  kind=DownloadKind.DIRECT, status=DownloadStatus.QUEUED,
                  source_name="alpha", payload="p", release_group="Good Scans")
    db_session.add(dl)
    await db_session.commit()

    async def fake_download(source, payload, series, chapter, dest, **kwargs):
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(b"new")

    monkeypatch.setattr(tasks, "download_chapter_to_cbz", fake_download)
    monkeypatch.setattr(tasks.registry, "apply_settings", _settings_with("alpha", "beta"))
    await tasks._run_direct_download(db_session, dl)

    chapter = (await _load(db_session, series.id)).chapters[0]
    assert dl.status == DownloadStatus.DONE
    assert (chapter.file_source, chapter.file_group) == ("alpha", "Good Scans")
    assert Path(chapter.file_path).read_bytes() == b"new"
    assert not old.exists()
    events = (await db_session.execute(select(HistoryEvent.event))).scalars().all()
    assert "upgraded" in events


def _settings_with(*names):
    async def apply_settings(session):
        from mangarr import settings_service

        values = await settings_service.get_all(session)
        values.update(_values(*names))
        return values
    return apply_settings


def test_changing_file_path_forgets_provenance_but_rename_keeps_it(tmp_path):
    chapter = Chapter(number=1.0, downloaded=True, file_path="/a.cbz")
    chapter.file_source, chapter.file_group = "alpha", "Group"
    chapter.file_path = "/a.cbz"  # same file: kept
    assert chapter.file_source == "alpha"
    chapter.file_path = "/b.cbz"  # another file: forgotten
    assert (chapter.file_source, chapter.file_group) == ("", "")

    src = tmp_path / "a.cbz"
    src.write_bytes(b"x")
    chapter = Chapter(id=1, number=1.0, downloaded=True, file_path=str(src))
    chapter.file_source = "alpha"
    apply_renames(
        [RenameItem(current_path=str(src), new_path=str(tmp_path / "b.cbz"), chapter_ids=[1])],
        {1: chapter},
    )
    assert chapter.file_path == str(tmp_path / "b.cbz")
    assert chapter.file_source == "alpha"


async def test_backfill_recovers_provenance_from_import_history(db_session):
    series = await _series(db_session, chapters=[
        _chapter(1, downloaded=True, file_path="/lib/c1.cbz"),
        _chapter(2, downloaded=True, file_path="/lib/c2.cbz"),
    ])
    c1, c2 = sorted(series.chapters, key=lambda c: c.number)
    db_session.add_all([
        HistoryEvent(series_id=series.id, chapter_id=c1.id, event="imported",
                     source_name="mangadex", detail="/lib/c1.cbz"),
        # an import whose file has since been replaced by something else
        HistoryEvent(series_id=series.id, chapter_id=c2.id, event="imported",
                     source_name="mangadex", detail="/lib/elsewhere.cbz"),
    ])
    await db_session.commit()
    await db_session.execute(text(db_module._BACKFILL_FILE_SOURCE))
    await db_session.commit()
    rows = dict((await db_session.execute(
        select(Chapter.number, Chapter.file_source)
    )).all())
    assert rows == {1.0: "mangadex", 2.0: ""}


# ---------------------------------------------------------- volume merges

def _cbz(path: Path, pages: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("ComicInfo.xml", "<ComicInfo/>")
        for page in range(1, pages + 1):
            archive.writestr(f"{page:03d}.png", PNG)
    return path


def test_merge_writes_pages_in_chapter_order(tmp_path):
    c2 = _cbz(tmp_path / "c2.cbz", 1)
    c1 = _cbz(tmp_path / "c1.cbz", 2)
    dest = tmp_path / "Series - Vol. 01.cbz"
    assert merge_chapter_archives([(2.0, c2), (1.0, c1)], dest, "Series", 1) == 3
    with zipfile.ZipFile(dest) as archive:
        names = archive.namelist()
        assert names[:3] == ["0001-0001.png", "0001-0002.png", "0002-0001.png"]
        assert b"<Volume>1</Volume>" in archive.read("ComicInfo.xml")
    with pytest.raises(FileExistsError):
        merge_chapter_archives([(1.0, c1)], dest, "Series", 1)


def test_mergeable_volumes_need_closed_complete_mangarr_volumes():
    def ch(n, volume, source="alpha", downloaded=True, cid=None):
        return Chapter(id=cid or int(n * 10), number=float(n), volume=volume, excluded=False,
                       downloaded=downloaded, file_path=f"/lib/{n}.cbz" if downloaded else "",
                       file_source=source)

    series = Series(status=SeriesStatus.RELEASING)
    chapters = [
        ch(1, 1), ch(2, 1),                    # complete, closed → merge
        ch(3, 2), ch(4, 2, source=""),         # has a disk-adopted file → skip
        ch(5, 3), ch(6, 3, downloaded=False),  # incomplete → skip
        ch(7, 4),                              # latest volume, still open → skip
    ]
    assert list(automation.mergeable_volumes(series, chapters)) == [1]
    # a chapter still downloading holds its volume back
    assert automation.mergeable_volumes(series, chapters, busy_chapter_ids={10}) == {}
    series.status = SeriesStatus.FINISHED
    assert list(automation.mergeable_volumes(series, chapters)) == [1, 4]


async def test_merge_complete_volumes_packs_and_repoints(db_session, tmp_path):
    folder = tmp_path / "Test Series"
    files = [_cbz(folder / f"Test Series - Ch. {n:04d}.cbz", 1) for n in (1, 2, 3)]
    chapters = []
    for n, (volume, path) in enumerate(zip((1, 1, 2), files), start=1):
        c = _chapter(n, volume, downloaded=True, file_path=str(path))
        c.file_source = "alpha"
        chapters.append(c)
    series = await _series(db_session, chapters=chapters, merge_volumes=True,
                           root_folder=RootFolder(path=str(tmp_path)), folder_name="Test Series")

    merged = await tasks.merge_complete_volumes(db_session, series, {})
    assert merged == [1]
    series = await _load(db_session, series.id)
    by_number = {c.number: c for c in series.chapters}
    dest = folder / "Test Series - Vol. 01.cbz"
    assert dest.exists()
    assert by_number[1.0].file_path == by_number[2.0].file_path == str(dest)
    assert by_number[1.0].file_source == automation.MERGED_FILE_SOURCE
    assert not files[0].exists() and not files[1].exists()
    assert files[2].exists()  # volume 2 is the latest and still open
    # merged chapters share a file, so they are never upgrade candidates
    series.upgrades_enabled = True
    assert automation.upgrade_candidates(series, series.chapters, ["alpha"], ["alpha"]) == {}


@pytest.mark.parametrize("manual", [False, True])
async def test_final_volume_merge_after_scan_keeps_tracked_numeric_alias(
    db_session, tmp_path, manual,
):
    """Issue #79: 115 and 115.0 sort differently but share one DB identity."""
    from mangarr.api.series import merge_volumes_now

    folder = tmp_path / "Test Series"
    numbers = [110, 111, 111.1, 111.2, 112, 112.1, 112.2,
               113, 113.1, 113.2, 114, 114.1, 114.2,
               115, 115.1, 115.2, 115.3, 115.5, 115.6]
    chapters, originals = [], {}
    for number in numbers:
        path = folder / f"Test Series - Ch. {number:06g}.cbz"
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("001.png", PNG + f"chapter {number:g}".encode())
        originals[number] = path
        chapter = _chapter(number, 15, downloaded=True, file_path=str(path))
        chapter.file_source = "alpha"
        chapters.append(chapter)
    excluded = _chapter(115.4, 15)
    excluded.excluded = True
    chapters.append(excluded)
    alias = folder / "Test Series - Ch. 000115.0.cbz"
    _cbz(alias, 2)  # different content: never replace or delete this file
    alias_bytes = alias.read_bytes()
    series = await _series(
        db_session, chapters=chapters, merge_volumes=not manual,
        status=SeriesStatus.FINISHED, total_volumes=15,
        root_folder=RootFolder(path=str(tmp_path)), folder_name="Test Series",
    )

    await tasks.scan_series_folder(db_session, series)
    tracked = next(c for c in series.chapters if c.number == 115)
    scanned_identity = (tracked.file_path, tracked.file_source)
    if manual:
        result = await merge_volumes_now(series.id, db_session)
        assert result.merged == [15]
    else:
        assert await tasks.merge_complete_volumes(db_session, series, {}) == [15]
    assert scanned_identity == (str(originals[115]), "alpha")
    dest = folder / "Test Series - Vol. 15.cbz"
    with zipfile.ZipFile(dest) as archive:
        assert [archive.read(name) for name in archive.namelist() if name.endswith(".png")] == [
            PNG + f"chapter {number:g}".encode() for number in numbers
        ]
    assert all(not path.exists() for path in originals.values())
    assert alias.read_bytes() == alias_bytes
    tombstones = [c for c in series.chapters if c.number == 115.4]
    assert len(tombstones) == 1 and tombstones[0].excluded
    assert not tombstones[0].downloaded and not tombstones[0].file_path


@pytest.mark.parametrize("excluded,finished,expected", [
    (True, True, [15]), (False, True, []), (True, False, []),
])
async def test_final_fractional_volume_requires_closure_and_all_active_chapters(
    db_session, tmp_path, monkeypatch, excluded, finished, expected,
):
    path = _cbz(tmp_path / "Test Series" / "Test Series Ch. 115.6.cbz", 1)
    downloaded = _chapter(115.6, 15, downloaded=True, file_path=str(path))
    downloaded.file_source = "alpha"
    missing = _chapter(115.4, 15)
    missing.excluded = excluded
    series = await _series(
        db_session, chapters=[downloaded, missing], links=["alpha"],
        status=SeriesStatus.FINISHED if finished else SeriesStatus.RELEASING,
        root_folder=RootFolder(path=str(tmp_path)), folder_name="Test Series",
    )
    # Refresh continues to advertise the excluded number. The persisted
    # tombstone must survive both refresh and scan.
    monkeypatch.setattr(registry, "DIRECT_SOURCES", {
        "alpha": ListingSource("alpha", {115.4: [""], 115.6: [""]}),
    })
    await tasks.update_chapters(db_session, series, _values("alpha"))
    await tasks.scan_series_folder(db_session, series)
    assert await tasks.merge_complete_volumes(db_session, series, {}, force=True) == expected
    series = await _load(db_session, series.id)
    assert len(series.chapters) == 2
    tombstone = next(c for c in series.chapters if c.number == 115.4)
    assert tombstone.excluded == excluded
    assert not tombstone.downloaded and not tombstone.file_path
    assert path.exists() == (not expected)


@pytest.mark.parametrize("guard", ["existing", "corrupt", "shared", "archived", "busy", "adopted"])
async def test_merge_guards_preserve_originals(db_session, tmp_path, guard):
    folder = tmp_path / "Test Series"
    paths = [_cbz(folder / f"Test Series Ch. {number}.cbz", 1) for number in (1, 2)]
    chapters = []
    for number, path in enumerate(paths, start=1):
        chapter = _chapter(number, 1, downloaded=True, file_path=str(path))
        chapter.file_source = "alpha"
        chapters.append(chapter)
    dest = folder / "Test Series - Vol. 01.cbz"
    if guard == "existing":
        _cbz(dest, 3)
    elif guard == "corrupt":
        paths[1].write_bytes(b"not a zip archive")
    elif guard == "shared":
        chapters[1].file_path = chapters[0].file_path
        chapters[1].file_source = "alpha"
    elif guard == "archived":
        for chapter in chapters:
            chapter.file_source = automation.MERGED_FILE_SOURCE
    elif guard == "adopted":
        chapters[0].file_source = ""
    series = await _series(
        db_session, chapters=chapters, status=SeriesStatus.FINISHED,
        root_folder=RootFolder(path=str(tmp_path)), folder_name="Test Series",
    )
    if guard == "busy":
        db_session.add(Download(series_id=series.id, chapter_id=series.chapters[0].id,
                                kind=DownloadKind.DIRECT, status=DownloadStatus.QUEUED,
                                source_name="alpha"))
        await db_session.commit()
    before = {path: path.read_bytes() for path in folder.iterdir()}
    recorded = [(c.file_path, c.file_source) for c in series.chapters]

    assert await tasks.merge_complete_volumes(db_session, series, {}, force=True) == []
    assert {path: path.read_bytes() for path in folder.iterdir()} == before
    assert [(c.file_path, c.file_source) for c in series.chapters] == recorded
    assert not (await db_session.execute(select(HistoryEvent))).scalars().all()


# --------------------------------------------------------- finished series

def test_finished_and_complete():
    series = Series(status=SeriesStatus.FINISHED)
    done = _chapter(1, downloaded=True)
    missing_unmonitored = _chapter(2)
    missing_unmonitored.monitored = False
    assert automation.finished_and_complete(series, [done, missing_unmonitored])
    assert not automation.finished_and_complete(series, [done, _chapter(3)])
    assert not automation.finished_and_complete(Series(status=SeriesStatus.RELEASING), [done])
    assert not automation.finished_and_complete(series, [missing_unmonitored])


async def _run_monitor(db_session, monkeypatch, settings, *, scan_files=False):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def scope():
        yield db_session

    calls = []

    async def fake_update(session, series, values, cache=None):
        calls.append(series.id)
        return 0

    async def no_op(*args, **kwargs):
        return 0

    async def apply_settings(session):
        from mangarr import settings_service

        values = await settings_service.get_all(session)
        values.update(settings)
        return values

    monkeypatch.setattr(tasks, "session_scope", scope)
    monkeypatch.setattr(tasks, "update_chapters", fake_update)
    monkeypatch.setattr(tasks, "link_sources", no_op)
    if not scan_files:
        monkeypatch.setattr(tasks, "scan_series_folder", no_op)
    monkeypatch.setattr(tasks, "grab_missing_chapters", no_op)
    monkeypatch.setattr(tasks.registry, "apply_settings", apply_settings)
    await tasks.monitor_all()
    return calls


@pytest.mark.parametrize("shared_archive", [False, True])
async def test_monitor_indexes_archives_once_after_adopting_new_files(
    db_session, monkeypatch, shared_archive,
):
    root = db_session.info["library"]
    paths = []
    for title in ("Alpha", "Beta"):
        folder = Path(root.path) / title
        folder.mkdir()
        path = folder / f"{title} Ch. 1.cbz"
        if paths and shared_archive:
            path.hardlink_to(paths[0])
        else:
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("001.png", PNG)
                archive.writestr("ComicInfo.xml", "<ComicInfo><Number>2</Number></ComicInfo>")
        paths.append(path)
        db_session.add(Series(
            title=title, folder_name=title, root_folder=root, chapters=[_chapter(1)],
            metadata_refreshed_at=datetime.now(timezone.utc),
        ))
    await db_session.commit()

    original_chapter_paths = metadata_issues.chapter_paths
    ownership_snapshots = []

    async def record_chapter_paths(session):
        rows = await original_chapter_paths(session)
        ownership_snapshots.append({path for _, path in rows})
        return rows

    monkeypatch.setattr(metadata_issues, "chapter_paths", record_chapter_paths)
    await _run_monitor(db_session, monkeypatch, {}, scan_files=True)

    adopted_paths = {str(path) for path in paths}
    assert ownership_snapshots == [adopted_paths]
    issue_paths = set(await db_session.scalars(select(LibraryIssue.file_path)))
    assert issue_paths == (set() if shared_archive else adopted_paths)


async def test_slow_mode_skips_recently_checked_complete_series(db_session, monkeypatch):
    recent = datetime.now(timezone.utc) - timedelta(days=1)
    now = datetime.now(timezone.utc)
    done = await _series(db_session, chapters=[_chapter(1, downloaded=True)],
                         status=SeriesStatus.FINISHED, last_monitored_at=recent,
                         metadata_refreshed_at=now)
    ongoing = await _series(db_session, chapters=[_chapter(1, downloaded=True)],
                            status=SeriesStatus.RELEASING, last_monitored_at=recent,
                            metadata_refreshed_at=now)
    calls = await _run_monitor(db_session, monkeypatch, {"finished_series_mode": "slow"})
    assert calls == [ongoing.id]

    done.last_monitored_at = now - timedelta(days=8)
    await db_session.commit()
    calls = await _run_monitor(db_session, monkeypatch, {"finished_series_mode": "slow"})
    assert sorted(calls) == sorted([done.id, ongoing.id])


async def test_unmonitor_mode_unmonitors_finished_complete_series(db_session, monkeypatch):
    now = datetime.now(timezone.utc)
    series = await _series(db_session, chapters=[_chapter(1, downloaded=True)],
                           status=SeriesStatus.FINISHED, metadata_refreshed_at=now)
    await _run_monitor(db_session, monkeypatch, {"finished_series_mode": "unmonitor"})
    series = await _load(db_session, series.id)
    assert series.monitored is False
    assert series.last_monitored_at is not None
    events = (await db_session.execute(select(HistoryEvent.event))).scalars().all()
    assert events == ["unmonitored"]


async def test_paused_series_keeps_prologue_and_uncollected_chapters_separate(db_session, monkeypatch):
    from mangarr.sources.base import ChapterMetadata

    class Catalog(ListingSource):
        async def get_chapter_metadata(self, external_id):
            return [ChapterMetadata("viz", n, v) for n, v in [(0.1, 1), (0.2, 1), (1, 2), (80, 21)]]

    class Community(ListingSource):
        async def get_volume_map(self, external_id):
            return {81: 22, 82: 22}

        async def list_chapters(self, external_id):
            return [SourceChapter("mangadex", "81", 81, volume=22),
                    SourceChapter("mangadex", "v", 21, title="Volume 21")]

    sources = {"viz": Catalog("viz", {}), "mangadex": Community("mangadex", {})}
    monkeypatch.setattr(registry, "DIRECT_SOURCES", sources)
    series = await _series(db_session, [
        _chapter(1, 2, title="Volume 1", title_source="atsumaru"),
        _chapter(2, 2, title="Volume 2", title_source="atsumaru", title_locked=True),
        _chapter(81, 22, volume_source="mangadex"),
        _chapter(82, 22, volume_source="manual", volume_locked=True),
    ], links=list(sources), monitored=True, status=SeriesStatus.HIATUS, total_volumes=21,
        folder_name="Test Series")
    folder = Path(series.root_folder.path) / series.folder_name
    first = _cbz(folder / "Test Series - Vol. 01.cbz", 3)
    last = _cbz(folder / "Test Series - Vol. 21.cbz", 4)
    for _ in range(2):
        await tasks.update_chapters(db_session, series, _values(*sources))
        by_number = {c.number: c for c in series.chapters}
        assert set(by_number) == {0.1, 0.2, 1, 2, 80, 81, 82}
        assert by_number[0.1].volume == 1 and by_number[0.1].volume_source == "viz"
        assert by_number[0.2].available_sources == ""
        assert by_number[1].title == "" and by_number[2].title == "Volume 2"
        assert by_number[80].volume == 21
        assert by_number[81].volume is None and by_number[81].available_sources == "mangadex"
        assert by_number[82].volume == 22
        await tasks.scan_series_folder(db_session, series)
        assert by_number[0.1].file_path == by_number[0.2].file_path == str(first)
        assert by_number[80].file_path == str(last)
        assert not by_number[81].downloaded
    series.status = SeriesStatus.RELEASING
    await tasks.update_chapters(db_session, series, _values(*sources))
    assert by_number[81].volume == 22


@pytest.fixture
async def book_series(db_session, monkeypatch):
    from mangarr.sources.atsumaru import AtsumaruSource

    source = AtsumaruSource()
    settings = _values("atsumaru", "other") | {"qbittorrent_enabled": "false"}

    async def catalog(path, params=None):
        if path == "/api/manga/page":
            return {"mangaPage": {"scanlators": []}}
        if path == "/api/manga/info":
            return {"chapters": [{"id": "v", "number": 21, "title": "Volume 21", "pageCount": 3}]}
        assert path == "/api/read/chapter"
        return {"readChapter": {"id": "v", "number": 21, "title": "Volume 21", "pages": [
            {"number": n, "image": f"/{n}.png"} for n in (2, 0, 1)
        ]}}

    async def page(client, url):
        return PNG + url.encode()

    async def apply_settings(session):
        return settings

    monkeypatch.setattr(source, "_get", catalog)
    monkeypatch.setattr(source, "download_page", page)
    monkeypatch.setattr(registry, "apply_settings", apply_settings)
    monkeypatch.setattr(registry, "DIRECT_SOURCES", {
        "atsumaru": source, "other": ListingSource("other", {}),
    })
    folder = Path(db_session.info["library"].path) / "Test Series"
    existing = _cbz(folder / "Test Series - Ch. 0078.cbz", 1)
    series = await _series(db_session, [
        _chapter(21, 7, volume_source="viz"),
        _chapter(78, 21, volume_source="viz", downloaded=True, file_path=str(existing)),
        _chapter(79, 21, volume_source="viz"),
        _chapter(80, 21, volume_source="manual"),
        _chapter(80.5, 21, volume_source="disk-inferred"),
        _chapter(81, None),
    ], links=["atsumaru", "other"], monitored=True, folder_name="Test Series")
    try:
        yield series, settings, source
    finally:
        await source._client.aclose()


@pytest.mark.parametrize("manual", [False, True])
async def test_one_book_fills_only_mapped_gaps_and_survives_rescan(db_session, book_series, manual):
    from mangarr.api.queue import grab
    from mangarr.schemas import GrabIn
    from xml.etree import ElementTree

    series, settings, source = book_series
    cache = {}
    await tasks.update_chapters(db_session, series, settings, cache)
    chapters = {ch.number: ch for ch in series.chapters}
    assert {n for n, ch in chapters.items() if ch.available_sources} == {79, 80}
    original = Path(chapters[78].file_path).read_bytes()
    if manual:
        results = await search_releases(
            chapter_id=[chapters[79].id], include_torrents=False, session=db_session,
        )
        assert len(results) == 1 and results[0].kind == "volume"
        release = results[0]
        assert release.covered_chapter_ids == [chapters[79].id, chapters[80].id]
        body = GrabIn(series_id=series.id, volume_number=release.volume_number,
                      source_name=release.source_name, external_id=release.external_id,
                      covered_chapter_ids=release.covered_chapter_ids)
        with pytest.raises(HTTPException, match="coverage changed"):
            await grab(body.model_copy(update={"covered_chapter_ids": [chapters[21].id]}), db_session)
        await grab(body, db_session)
        with pytest.raises(HTTPException, match="already covers"):
            await grab(body, db_session)
    else:
        assert await tasks.grab_missing_chapters(db_session, series, settings, chapter_cache=cache) == 1
    assert await tasks.grab_missing_chapters(db_session, series, settings, chapter_cache=cache) == 0
    job = (await db_session.scalars(select(Download))).one()
    assert job.direct_volume["chapters"] == [79, 80]
    await tasks._run_direct_download(db_session, job)
    assert job.status == DownloadStatus.DONE, job.error
    assert chapters[79].file_path == chapters[80].file_path
    path = Path(chapters[79].file_path)
    assert path.name == "Test Series - Vol. 21.cbz"
    with zipfile.ZipFile(path) as z:
        info = ElementTree.fromstring(z.read("ComicInfo.xml"))
        assert info.find("Number") is None
        assert info.findtext("Volume") == "21" and info.findtext("PageCount") == "3"
        assert z.read("001.png").endswith(b"/0.png")
    await tasks.scan_series_folder(db_session, series)
    assert {n for n, ch in chapters.items() if ch.downloaded} == {78, 79, 80}
    assert Path(chapters[78].file_path).read_bytes() == original


async def test_book_is_last_resort_and_does_not_overwrite_existing_file(db_session, book_series):
    series, settings, source = book_series
    registry.DIRECT_SOURCES["other"].listing = {79: ["Team"]}
    assert await tasks.grab_missing_chapters(db_session, series, settings) == 2
    jobs = (await db_session.scalars(select(Download).order_by(Download.id))).all()
    assert jobs[0].source_name == "other"
    assert jobs[1].direct_volume["chapters"] == [80]
    path = tasks.volume_path(series, 21)
    path.write_bytes(b"user file")
    await tasks._run_direct_download(db_session, jobs[1])
    await db_session.refresh(jobs[1])
    assert jobs[1].status == DownloadStatus.FAILED
    assert path.read_bytes() == b"user file"


@pytest.mark.parametrize("change", ["page_count", "coverage", "volume"])
async def test_book_stale_or_incomplete_never_published(db_session, book_series, monkeypatch, change):
    series, settings, source = book_series
    assert await tasks.grab_missing_chapters(db_session, series, settings) == 1
    job = (await db_session.scalars(select(Download))).one()
    path = tasks.volume_path(series, 21)
    read = source._read_chapter

    async def changed(external_id):
        data = await read(external_id)
        if change == "page_count":
            data["pages"] = data["pages"][1:]
        elif change == "volume":
            data["title"] = "Volume 12"
        else:
            next(c for c in series.chapters if c.number == 80).volume = 22
            await db_session.commit()
        return data

    monkeypatch.setattr(source, "_read_chapter", changed)
    await tasks._run_direct_download(db_session, job)
    await db_session.refresh(job)
    assert job.status == DownloadStatus.FAILED
    assert not path.exists()


async def test_guess_only_book_needs_confirmation(db_session, book_series):
    series, settings, source = book_series
    for ch in series.chapters:
        ch.volume_source = "disk-inferred"
    await db_session.commit()
    assert await tasks.grab_missing_chapters(db_session, series, settings) == 0
    releases = await search_releases(series_id=series.id, include_torrents=False, session=db_session)
    assert len(releases) == 1
    assert releases[0].kind == "volume" and releases[0].covered_chapter_ids == []
    target = next(ch for ch in series.chapters if ch.number == 79)
    target.volume_locked = True
    await db_session.commit()
    assert await tasks.grab_missing_chapters(db_session, series, settings) == 1
    assert (await db_session.scalar(select(Download))).direct_volume["chapters"] == [79]


async def test_history_filters_by_series_before_limiting(db_session):
    from mangarr.api.queue import get_history

    series = await _series(db_session)
    db_session.add_all([HistoryEvent(series_id=series.id, event="imported"),
                        HistoryEvent(event="unrelated")])
    await db_session.commit()
    rows = await get_history(limit=1, series_id=series.id, session=db_session)
    assert [row.event for row in rows] == ["imported"]


async def test_volume_preference_inherit_reset_and_validate(db_session):
    from mangarr.api.settings import update_settings, get_settings
    from mangarr.api.series import get_series

    first = await _series(db_session, prefer_complete_volumes=True, merge_volumes=True)
    second = await _series(db_session, prefer_complete_volumes=False)
    third = await _series(db_session)
    assert (await get_settings(db_session))["prefer_complete_volumes"] == "false"
    values = await update_settings({"prefer_complete_volumes": "true"}, db_session)
    assert [automation.prefer_complete_volumes(s, values) for s in [first, second, third]] == [True, False, True]
    out = await update_series(second.id, SeriesUpdateIn(upgrades_enabled=True), db_session)
    assert out.prefer_complete_volumes is False and out.global_prefer_complete_volumes
    out = await update_series(second.id, SeriesUpdateIn(prefer_complete_volumes=None), db_session)
    assert out.prefer_complete_volumes is None
    await update_series(second.id, SeriesUpdateIn(prefer_complete_volumes=False), db_session)
    for invalid in ({"prefer_complete_volumes": "yes"}, {"volume_recycle_days": "-1"},
                    {"volume_recycle_days": "3651"}, {"reset_volume_overrides": "true"}):
        with pytest.raises(HTTPException):
            await update_settings(invalid, db_session)
    assert first.prefer_complete_volumes and second.prefer_complete_volumes is False
    saved = await update_settings({"prefer_complete_volumes": "false", "reset_volume_overrides": "true",
                                   "volume_recycle_days": "0"}, db_session)
    assert "reset_volume_overrides" not in saved
    for s in [first, second, third]:
        detail = await get_series(s.id, db_session)
        assert detail.prefer_complete_volumes is None and not detail.global_prefer_complete_volumes
    assert first.merge_volumes and second.upgrades_enabled


@pytest.mark.parametrize("override,global_on,first", [
    (None, True, True), (False, True, False), (True, False, True), (None, False, False),
])
async def test_volume_priority_and_fallback(db_session, book_series, override, global_on, first):
    series, settings, _ = book_series
    settings.update(prefer_complete_volumes=str(global_on).lower(), source_priority="other,atsumaru")
    series.prefer_complete_volumes = override
    registry.DIRECT_SOURCES["other"].listing = {79: ["Team"], 80: ["Team"], 81: ["Team"]}
    assert await tasks.grab_missing_chapters(db_session, series, settings) == (2 if first else 3)
    jobs = (await db_session.scalars(select(Download).order_by(Download.id))).all()
    assert bool(jobs[0].direct_volume) == first
    if first:
        assert jobs[0].direct_volume["chapters"] == [79, 80]
    assert jobs[-1].payload == "other-81-Team"
    assert await tasks.grab_missing_chapters(db_session, series, settings) == 0


async def _queue_overlap(session, book_series):
    series, settings, _ = book_series
    ch = next(c for c in series.chapters if c.number == 78)
    ch.file_source = "other"
    original = Path(ch.file_path)
    with zipfile.ZipFile(original, "w") as archive:
        archive.writestr("001.png", PNG + b"https://cdn.atsu.moe/0.png")
    settings["prefer_complete_volumes"] = "true"
    await session.commit()
    assert await tasks.grab_missing_chapters(session, series, settings) == 1
    job = await session.scalar(select(Download))
    assert job.direct_volume["originals"][str(ch.id)][0] == 78
    return job, original


async def test_duplicate_recycled_and_retained_then_expired(db_session, book_series):
    from mangarr.library import volume_recovery
    from mangarr.models import RecycledChapter
    from mangarr.library.matcher import archive_chapter_numbers

    series, settings, _ = book_series
    job, original = await _queue_overlap(db_session, book_series)
    data = original.read_bytes()
    await tasks._run_direct_download(db_session, job)
    assert job.status == DownloadStatus.DONE
    dest = tasks.volume_path(series, 21)
    assert archive_chapter_numbers(dest) == {78, 79, 80}
    assert not original.exists()
    row = await db_session.scalar(select(RecycledChapter))
    backup = Path(row.path)
    assert backup.read_bytes() == data
    await tasks.scan_series_folder(db_session, series)
    assert {ch.number for ch in series.chapters if ch.file_path == str(dest)} == {78, 79, 80}
    assert await tasks.grab_missing_chapters(db_session, series, settings) == 0
    row.created_at = datetime.now(timezone.utc) - timedelta(days=32)
    await db_session.commit()
    for days in (0, 33):
        await volume_recovery.expire_backups(db_session, days)
        assert backup.exists()
    await volume_recovery.expire_backups(db_session, 30)
    assert not backup.exists() and dest.exists()


@pytest.mark.parametrize("reason", ["changed", "different", "override", "shared", "new_book", "disabled"])
async def test_volume_does_not_remove_uncertain_chapters(db_session, book_series, reason):
    series, settings, source = book_series
    job, original = await _queue_overlap(db_session, book_series)
    if reason == "changed":
        _cbz(original, 2)
    elif reason == "different":
        async def other_page(client, url):
            return PNG + b"other" + url.encode()
        source.download_page = other_page
    elif reason == "override":
        series.prefer_complete_volumes = False
    elif reason == "disabled":
        settings["prefer_complete_volumes"] = "false"
    elif reason == "new_book":
        next(ch for ch in series.chapters if ch.number == 78).volume = 22
    else:
        await _series(db_session, [_chapter(1, 1, downloaded=True, file_path=str(original))])
    await db_session.commit()
    await tasks._run_direct_download(db_session, job)
    assert job.status == DownloadStatus.DONE and original.exists()
    assert next(ch for ch in series.chapters if ch.number == 78).file_path == str(original)
    if reason == "different":
        assert await db_session.scalar(select(HistoryEvent).where(HistoryEvent.event == "volume_review"))


async def test_volume_rolls_back_originals_if_install_fails(db_session, book_series, monkeypatch):
    from mangarr.library import volume_recovery

    job, original = await _queue_overlap(db_session, book_series)
    previous = original.read_bytes()
    dest = tasks.volume_path(book_series[0], 21)
    recycle = volume_recovery.recycle

    def fail_after_move(moves):
        recycle(moves)
        assert not original.exists()
        raise OSError("simulated storage failure")

    monkeypatch.setattr(volume_recovery, "recycle", fail_after_move)
    await tasks._run_direct_download(db_session, job)
    await db_session.refresh(job)
    assert job.status == DownloadStatus.FAILED and "simulated" in job.error
    assert original.read_bytes() == previous and not dest.exists()
    assert await tasks._recover_direct_install(db_session, job)
    assert original.read_bytes() == previous


async def test_manual_chapter_cannot_duplicate_an_active_book(db_session, book_series):
    from mangarr.api.queue import grab
    from mangarr.schemas import GrabIn
    await _queue_overlap(db_session, book_series)
    for ch in book_series[0].chapters:
        if ch.number in (78, 79, 80):
            with pytest.raises(HTTPException, match="active volume"):
                await grab(GrabIn(chapter_id=ch.id, source_name="other", external_id="test"), db_session)


@pytest.mark.parametrize("change", ["book", "backup", "missing"])
async def test_changed_or_missing_volume_protects_recovery_files(db_session, book_series, change):
    from mangarr.library.volume_recovery import expire_backups
    from mangarr.models import RecycledChapter

    job, original = await _queue_overlap(db_session, book_series)
    await tasks._run_direct_download(db_session, job)
    row = await db_session.scalar(select(RecycledChapter))
    row.created_at = datetime.now(timezone.utc) - timedelta(days=60)
    backup = Path(row.path)
    book = Path(row.volume_path)
    if change == "missing":
        book.unlink()
    else:
        (book if change == "book" else backup).write_bytes(b"new file")
    await db_session.commit()
    await expire_backups(db_session, 30)
    assert backup.exists()


async def test_volume_recovery_after_process_interruption(db_session, book_series):
    from mangarr.library.volume_recovery import recycle
    from mangarr.library.archive_members import archive_version

    job, original = await _queue_overlap(db_session, book_series)
    data = original.read_bytes()
    path = tasks.volume_path(book_series[0], 21)
    path.write_bytes(b"new file")
    backup = path.parent / ".mangarr-recycle" / "test" / "chapter.cbz.bak"
    moves = [{"original": str(original), "backup": str(backup),
              "version": list(archive_version(original.stat()))}]
    job.status = DownloadStatus.DOWNLOADING
    job.direct_install = {"destination": str(path), "version": list(archive_version(path.stat())),
                          "directory": list(archive_version(path.parent.stat())[:2]),
                          "backup": None, "previous_versions": [], "recycle": moves}
    await db_session.commit()
    recycle(moves)
    assert not original.exists()
    assert await tasks._recover_direct_install(db_session, job)
    assert original.read_bytes() == data and not backup.exists() and not path.exists()


async def test_retry_checks_entire_volume_coverage_in_both_directions(db_session, book_series):
    from mangarr.api.queue import retry_failed_download

    series, settings, _ = book_series
    await tasks.grab_missing_chapters(db_session, series, settings)
    book = await db_session.scalar(select(Download))
    ch = next(c for c in series.chapters if c.number == 80)
    single = Download(series_id=series.id, chapter_id=ch.id, kind=DownloadKind.DIRECT,
                      source_name="other", payload="eighty", status=DownloadStatus.FAILED)
    db_session.add(single)
    await db_session.commit()
    with pytest.raises(HTTPException, match="active volume"):
        await retry_failed_download(single.id, db_session)
    book.status = DownloadStatus.FAILED
    await db_session.commit()
    await retry_failed_download(single.id, db_session)
    with pytest.raises(HTTPException, match="already covers"):
        await retry_failed_download(book.id, db_session)
    single.status = DownloadStatus.FAILED
    await db_session.commit()
    await retry_failed_download(book.id, db_session)
    assert book.status == DownloadStatus.QUEUED
