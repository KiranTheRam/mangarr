import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from ..db import session_scope
from .. import settings_service
from ..import_lists import sync_all_lists
from ..models import utcnow
from ..sources import prowlarr
from .report import TaskReport
from .tasks import expire_recycled_chapters, monitor_all, process_direct_queue, recover_interrupted_downloads, sync_qbittorrent

log = logging.getLogger(__name__)

scheduler = AsyncIOScheduler()

DEFAULT_MONITOR_MINUTES = 60
DEFAULT_IMPORT_LIST_HOURS = 6

Task = Callable[[], Awaitable[TaskReport | None]]


@dataclass
class Run:
    running: bool = False
    started_at: datetime | None = None
    finished_at: datetime | None = None
    outcome: str = ""
    detail: str = ""


# The latest check of each recurring task, kept in memory only: saving every
# 8-second torrent sync would keep SQLite writing while the app is idle.
_runs: dict[str, Run] = {}


async def _run(name: str, task: Task) -> None:
    run = _runs[name] = Run(running=True, started_at=utcnow())
    try:
        report = await task() or TaskReport()
        run.outcome, run.detail = report.outcome, report.detail
    except asyncio.CancelledError:
        run.outcome = "interrupted"
        raise
    except Exception as exc:
        run.outcome = "failed"
        # exception messages can carry credentials or signed URLs
        run.detail = f"{type(exc).__name__}. Check the server log."
        raise
    finally:
        run.running = False
        run.finished_at = utcnow()


def _add(name: str, task: Task, *, first_after: timedelta | None = None, **interval: int) -> None:
    """Repeat a task, first after one interval or after `first_after`."""
    _runs[name] = Run()
    scheduler.add_job(
        _run, "interval", args=[name, task], name=name,
        id=name, max_instances=1, coalesce=True, **interval,
        **({"next_run_time": utcnow() + first_after} if first_after else {}),
    )


def schedule_status() -> list[dict]:
    """Every recurring task with its interval, last check and next check."""
    if not scheduler.running:
        return []
    return [
        {"id": name, **asdict(run),
         "interval_seconds": int(job.trigger.interval.total_seconds()),
         "next_run_at": job.next_run_time}
        for name, run in _runs.items()
        if (job := scheduler.get_job(name)) is not None
    ]


async def start() -> None:
    from ..api.series import resume_pending_deletions

    async with session_scope() as session:
        raw = await settings_service.get(session, "monitor_interval_minutes")
        raw_lists = await settings_service.get(session, "import_list_sync_hours")
    try:
        list_hours = max(1, int(raw_lists))
    except (TypeError, ValueError):
        log.warning("invalid import_list_sync_hours %r; using %d",
                    raw_lists, DEFAULT_IMPORT_LIST_HOURS)
        list_hours = DEFAULT_IMPORT_LIST_HOURS
    try:
        interval = max(1, int(raw))
    except (TypeError, ValueError):
        # a bad stored value must not prevent startup
        log.warning("invalid monitor_interval_minutes %r; using %d", raw, DEFAULT_MONITOR_MINUTES)
        interval = DEFAULT_MONITOR_MINUTES

    # downloads interrupted by the previous shutdown would otherwise be
    # stranded in a state the queue worker never picks up
    await recover_interrupted_downloads()
    await resume_pending_deletions()

    _runs.clear()
    _add("monitor", monitor_all, minutes=interval)
    _add("direct_queue", process_direct_queue, seconds=10)
    _add("qbt_sync", sync_qbittorrent, seconds=8)
    _add("import_lists", sync_all_lists, hours=list_hours)
    _add("volume_recovery", expire_recycled_chapters, hours=24)
    _add("series_deletions", resume_pending_deletions, minutes=1)
    # also soon after a start, or a server that is restarted daily never syncs
    _add("prowlarr_sync", prowlarr.sync_daily, hours=24, first_after=timedelta(minutes=2))
    scheduler.start()
    log.info("Scheduler started (monitor every %d min)", interval)


def reschedule_monitor(minutes: int) -> None:
    """Apply a new monitor interval without restarting the app."""
    if scheduler.running and scheduler.get_job("monitor"):
        scheduler.reschedule_job("monitor", trigger="interval", minutes=max(1, minutes))
        log.info("Monitor rescheduled to every %d min", minutes)


def reschedule_import_lists(hours: int) -> None:
    if scheduler.running and scheduler.get_job("import_lists"):
        scheduler.reschedule_job("import_lists", trigger="interval", hours=max(1, hours))
        log.info("Import lists rescheduled to every %d h", hours)


def shutdown() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)
