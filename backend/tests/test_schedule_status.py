"""Activity → Jobs shows what each recurring task last did and when it runs next."""

import asyncio
from contextlib import asynccontextmanager

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr import import_lists
from mangarr.api import series as series_api, system
from mangarr.jobs import scheduler, tasks
from mangarr.jobs.report import TaskReport
from mangarr.models import Base, ImportList, Series, SeriesSourceLink


@pytest.fixture
async def sessions(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def scope():
        async with maker() as session:
            yield session

    for module in (scheduler, tasks, import_lists, series_api):
        monkeypatch.setattr(module, "session_scope", scope)
    yield maker
    await engine.dispose()


async def test_schedule_lists_every_task_and_follows_interval_changes(sessions, monkeypatch):
    monkeypatch.setattr(scheduler, "scheduler", AsyncIOScheduler())
    assert await system.schedule() == []  # not started
    await scheduler.start()
    try:
        rows = {row["id"]: row for row in await system.schedule()}
        assert {name: row["interval_seconds"] for name, row in rows.items()} == {
            "monitor": 3600, "direct_queue": 10, "qbt_sync": 8,
            "import_lists": 6 * 3600, "volume_recovery": 24 * 3600, "series_deletions": 60,
            "prowlarr_sync": 24 * 3600,
        }
        assert all(row["next_run_at"] and not row["outcome"] for row in rows.values())
        scheduler.reschedule_monitor(17)
        rows = {row["id"]: row for row in await system.schedule()}
        assert rows["monitor"]["interval_seconds"] == 17 * 60
    finally:
        scheduler.shutdown()
        await asyncio.sleep(0)


async def test_run_records_outcomes_without_exposing_error_text(monkeypatch):
    monkeypatch.setattr(scheduler, "_runs", {})
    seen = []

    async def reports():
        seen.append(scheduler._runs["monitor"].running)
        return TaskReport("2 checked, 1 failed", "warning")

    await scheduler._run("monitor", reports)
    run = scheduler._runs["monitor"]
    assert seen == [True] and not run.running
    assert (run.outcome, run.detail) == ("warning", "2 checked, 1 failed")
    assert run.started_at <= run.finished_at

    async def silent():
        return None

    await scheduler._run("monitor", silent)
    assert (scheduler._runs["monitor"].outcome, scheduler._runs["monitor"].detail) == ("done", "")

    async def broken():
        raise RuntimeError("https://host/?apikey=secret")

    with pytest.raises(RuntimeError):
        await scheduler._run("monitor", broken)
    run = scheduler._runs["monitor"]
    assert run.outcome == "failed" and run.finished_at and not run.running
    assert "secret" not in run.detail


async def test_monitor_reports_busy_and_failed_series(sessions, monkeypatch):
    async with sessions() as session:
        session.add_all([Series(title=name, monitored=True) for name in ("Broken", "Busy", "Scan", "OK")])
        await session.commit()

    async def no_op(*args, **kwargs):
        return 0

    async def link(session, series, *args, **kwargs):
        if series.title == "Broken":
            raise OSError("boom")

    async def scan(session, series, **kwargs):
        if series.title == "Scan":
            raise OSError("unreadable folder")

    for name in ("refresh_series_metadata", "update_chapters", "grab_missing_chapters",
                 "merge_complete_volumes", "_scan_metadata_issues"):
        monkeypatch.setattr(tasks, name, no_op)
    monkeypatch.setattr(tasks, "link_sources", link)
    monkeypatch.setattr(tasks, "scan_series_folder", scan)
    async with tasks.series_lock(2):
        report = await tasks.monitor_all()
    assert report == TaskReport("2 checked, 1 busy, 1 with warnings, 1 failed", "warning")


async def test_disabled_tasks_say_so(sessions):
    assert (await tasks.sync_qbittorrent()).outcome == "off"
    assert (await import_lists.sync_all_lists()).outcome == "off"


async def test_monitor_names_sources_that_failed(sessions, monkeypatch):
    """Source errors never stop a pass, but a pass that hit them isn't "done"."""
    async with sessions() as session:
        series = Series(title="Test", monitored=True)
        series.source_links = [SeriesSourceLink(source_name="down", external_id="x")]
        session.add(series)
        await session.commit()

    class Source:
        def __init__(self, name):
            self.name = name

        async def search_series(self, query):
            raise RuntimeError("blocked")

        get_chapters = get_chapter_metadata = search_series

    async def no_op(*args, **kwargs):
        return 0

    async def no_map(*args, **kwargs):
        return "", {}, {}

    for name in ("refresh_series_metadata", "scan_series_folder", "grab_missing_chapters",
                 "merge_complete_volumes", "_scan_metadata_issues"):
        monkeypatch.setattr(tasks, name, no_op)
    monkeypatch.setattr(tasks, "fetch_volume_map", no_map)
    monkeypatch.setattr(tasks.registry, "enabled_direct_sources",
                        lambda values: [Source("down"), Source("unlinked")])
    report = await tasks.monitor_all()
    assert report == TaskReport("1 checked. Errors from down, unlinked", "warning")


async def test_import_lists_report_failures(sessions, monkeypatch):
    async with sessions() as session:
        session.add_all([ImportList(name=name, kind="anilist", enabled=True) for name in ("Good", "Bad")])
        await session.commit()

    async def sync(session, lst):
        if lst.name == "Bad":
            raise import_lists.ImportListError("private list")
        return import_lists.SyncResult(added=2, failed=3)

    monkeypatch.setattr(import_lists, "sync_list", sync)
    assert await import_lists.sync_all_lists() == TaskReport(
        "1 of 2 lists synced, 2 series added, 3 could not be added", "warning")
