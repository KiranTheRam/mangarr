import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..automation import prefer_complete_volumes, volume_gaps
from ..db import get_session
from ..download.qbittorrent import QbtClient
from ..jobs.tasks import (
    REMOVED_BY_USER,
    DownloadCancelled,
    _load_series,
    enqueue_direct,
    enqueue_torrent,
    enqueue_volume,
    failed_grab_blocks,
    magnet_btih_hex,
    series_lock,
    submit_torrent,
    volume_path,
)
from ..models import (
    Chapter,
    Download,
    DownloadKind,
    DownloadStatus,
    HistoryEvent,
    Series,
)
from ..schemas import GrabIn, HistoryOut, QueueItemOut, QueueRemoveIn, QueueRemoveOut
from ..sources import registry
from ..sources.base import SourceVolume, list_releases

log = logging.getLogger(__name__)

router = APIRouter(tags=["queue"])

ACTIVE = [DownloadStatus.QUEUED, DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING]

# failed downloads stay visible in the queue this long — otherwise a failure
# silently disappears from Activity and looks like the grab never happened
FAILED_VISIBLE_FOR = timedelta(hours=48)


@router.get("/queue", response_model=list[QueueItemOut])
async def get_queue(session: AsyncSession = Depends(get_session)):
    now = datetime.now(timezone.utc)
    failed_cutoff = now - FAILED_VISIBLE_FOR
    result = await session.execute(
        select(Download, Series.title)
        .outerjoin(Series, Download.series_id == Series.id)
        .where(or_(
            Download.status.in_(ACTIVE),
            # user-removed items also carry FAILED, but hiding them is the
            # entire point of removal — only real failures stay visible
            and_(
                Download.status == DownloadStatus.FAILED,
                Download.error != REMOVED_BY_USER,
                Download.updated_at >= failed_cutoff,
            ),
            # ...and for as long as it keeps the monitor from retrying that
            # chapter on that source, however long that is
            failed_grab_blocks(now, include_series=True),
        ))
        .order_by(Download.id)
    )
    items = []
    for dl, series_title in result.all():
        out = QueueItemOut.model_validate(dl)
        out.series_title = series_title or ""
        items.append(out)
    return items


async def _remove_downloads(session: AsyncSession, ids: list[int]) -> int:
    """Mark downloads as removed and stop their torrents in qBittorrent.

    Direct downloads that are merely queued never start (the queue worker only
    picks up QUEUED items); active torrents are also deleted from qBittorrent
    along with their partial data so 'remove' really stops the transfer.

    Failed torrents are left alone in qBittorrent. A torrent only fails once it
    has finished (an import problem) or has already vanished from the client,
    and the import errors tell the user to import its files manually —
    deleting them on dismiss would destroy exactly what that message points at.

    The REMOVED_BY_USER error text is significant: the monitor's retry logic
    ignores it, so cancelling a queued grab doesn't blacklist that source for
    the chapter the way a real download failure does. Dismissing an
    already-failed row works the same way — the failure is cleared from the
    queue view and the chapter becomes eligible for retry again."""
    result = await session.execute(
        select(Download).where(
            Download.id.in_(ids),
            Download.status.in_([*ACTIVE, DownloadStatus.FAILED]),
        )
    )
    downloads = result.scalars().all()
    if not downloads:
        return 0
    hashes = [
        dl.torrent_hash for dl in downloads
        if dl.kind == DownloadKind.TORRENT and dl.torrent_hash
        and dl.status in ACTIVE
    ]
    # Do not hide work until the download client confirms cancellation.
    if hashes:
        values = await registry.apply_settings(session)
        if values["qbittorrent_enabled"] != "true":
            raise HTTPException(409, "Enable qBittorrent to stop these torrents before removing them")
        client = QbtClient(
            values["qbittorrent_url"], values["qbittorrent_username"],
            values["qbittorrent_password"],
        )
        try:
            await client.delete_torrents(hashes)
        except Exception as exc:
            raise HTTPException(502, "Could not stop torrents in qBittorrent; items remain visible. Retry removal.") from exc
        finally:
            await client.close()
    # The worker can complete while removal waits for the database or the
    # download client. A stale selection must not cancel completed work.
    removed = await session.execute(
        update(Download)
        .where(Download.id.in_([dl.id for dl in downloads]),
               Download.status.in_([*ACTIVE, DownloadStatus.FAILED]))
        .values(status=DownloadStatus.FAILED, error=REMOVED_BY_USER)
        .execution_options(synchronize_session="evaluate")
    )
    await session.commit()
    return removed.rowcount


@router.delete("/queue/{download_id}", status_code=204)
async def remove_from_queue(download_id: int, session: AsyncSession = Depends(get_session)):
    removed = await _remove_downloads(session, [download_id])
    if removed == 0:
        raise HTTPException(404, "Download not found")


@router.post("/queue/remove", response_model=QueueRemoveOut)
async def remove_many_from_queue(
    body: QueueRemoveIn, session: AsyncSession = Depends(get_session)
):
    """Bulk removal for the queue's multi-select — one call stops and removes
    every selected download."""
    if not body.ids:
        raise HTTPException(422, "No download ids given")
    return QueueRemoveOut(removed=await _remove_downloads(session, body.ids))


async def _verify_direct_availability(source_name: str, external_id: str, number: float) -> None:
    source = registry.DIRECT_SOURCES.get(source_name)
    if getattr(source, "requires_chapter_verification", False):
        chapter = (external_id, number)
        if chapter not in await source.verify_chapters([chapter]):
            raise HTTPException(409, f"{source_name} could not verify that this chapter is available")


async def _queue_series(session: AsyncSession, series_id: int | None) -> Series | None:
    if series_id is None:
        return None
    series = await session.scalar(
        select(Series).where(Series.id == series_id, Series.deletion_pending.is_(False))
    )
    if series is None:
        raise HTTPException(404, "Series not found")
    return series


async def _check_book_conflict(session: AsyncSession, chapter: Chapter) -> None:
    books = await session.scalars(select(Download.direct_volume).where(
        Download.series_id == chapter.series_id, Download.status.in_(ACTIVE),
        Download.direct_volume.is_not(None),
    ))
    if any(chapter.number in book["chapters"] or str(chapter.id) in book.get("originals", {})
           for book in books if book):
        raise HTTPException(409, "An active volume already covers this chapter")


async def _check_volume_targets(
    session: AsyncSession, series: Series, number: int, targets: list[Chapter],
) -> None:
    if not series.root_folder or volume_path(series, number).exists():
        raise HTTPException(409, "Volume destination unavailable. Scan the series folder first.")
    ids = {c.id for c in targets}
    active = await session.scalars(select(Download).where(
        Download.series_id == series.id, Download.status.in_(ACTIVE),
    ))
    if any(d.chapter_id is None or d.chapter_id in ids or
           (d.direct_volume and d.direct_volume["number"] == number) for d in active):
        raise HTTPException(409, "A download already covers this volume")


@router.post("/queue/{download_id}/retry", response_model=QueueItemOut)
async def retry_failed_download(
    download_id: int, session: AsyncSession = Depends(get_session)
):
    """Retry a failed Activity item using its original source payload."""
    dl = await session.get(Download, download_id)
    if dl is None:
        raise HTTPException(404, "Download not found")
    if dl.status != DownloadStatus.FAILED:
        raise HTTPException(409, "Only failed downloads can be retried")
    series = await _queue_series(session, dl.series_id)
    chapter = None
    if dl.chapter_id is not None:
        chapter = await session.get(Chapter, dl.chapter_id)
        if chapter is None or chapter.excluded:
            raise HTTPException(409, "Excluded chapters cannot be retried")

    if dl.kind == DownloadKind.TORRENT:
        values = await registry.apply_settings(session)
        if values["qbittorrent_enabled"] != "true":
            raise HTTPException(400, "qBittorrent is not enabled in settings")
        try:
            existing = None
            if dl.torrent_hash:
                # Import failures leave completed data seeding. Track that
                # torrent again without re-fetching an expired signed URL.
                client = QbtClient(values["qbittorrent_url"], values["qbittorrent_username"], values["qbittorrent_password"])
                try:
                    existing = await client.get_torrent(dl.torrent_hash)
                finally:
                    await client.close()
            await _queue_series(session, dl.series_id)
            if existing is None:
                dl.torrent_hash = await submit_torrent(dl.payload, values)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(502, "Torrent submission failed; check the indexer and qBittorrent settings") from exc
        dl.status = DownloadStatus.DOWNLOADING
    else:
        source = registry.DIRECT_SOURCES.get(dl.source_name)
        if getattr(source, "requires_chapter_verification", False):
            await registry.apply_settings(session)
            if chapter is None:
                raise HTTPException(409, "This download has no chapter to verify")
            await _verify_direct_availability(dl.source_name, dl.payload, chapter.number)
        if series is not None and chapter is not None:
            async with series_lock(series.id):
                series = await _queue_series(session, dl.series_id)
                await session.refresh(dl)
                if dl.status != DownloadStatus.FAILED:
                    raise HTTPException(409, "Download has already been retried")
                if book := dl.direct_volume:
                    series = await _load_series(session, series.id, refresh=True)
                    if series is None:
                        raise HTTPException(404, "Series not found")
                    targets = [ch for ch in volume_gaps(series, book["number"])
                               if ch.number in book["chapters"]]
                    if len(targets) != len(book["chapters"]) or chapter not in targets:
                        raise HTTPException(409, "Volume coverage changed. Search again.")
                    if not dl.direct_install:
                        await _check_volume_targets(session, series, book["number"], targets)
                else:
                    await _check_book_conflict(session, chapter)
                dl.status = DownloadStatus.QUEUED
                return await _commit_retry(session, dl, series)
        await _queue_series(session, dl.series_id)
        dl.status = DownloadStatus.QUEUED
    return await _commit_retry(session, dl, series)


async def _commit_retry(session: AsyncSession, dl: Download, series: Series | None) -> QueueItemOut:
    dl.progress = 0.0
    dl.error = ""
    dl.transient_error = False
    session.add(HistoryEvent(
        series_id=dl.series_id,
        chapter_id=dl.chapter_id,
        event="retried",
        source_name=dl.source_name,
        detail=dl.title,
    ))
    await session.commit()

    out = QueueItemOut.model_validate(dl)
    out.series_title = series.title if series else ""
    return out


async def _grab_volume(session: AsyncSession, body: GrabIn, values: dict[str, str]) -> Download:
    if (not body.series_id or not body.source_name or not body.external_id
            or not body.covered_chapter_ids or body.chapter_id is not None or body.magnet):
        raise HTTPException(422, "Select a complete volume result from release search")
    src = registry.configured_direct_sources(values).get(body.source_name)
    if src is None or not registry.is_source_enabled(values, src.name):
        raise HTTPException(409, "Volume source is unavailable")
    async with series_lock(body.series_id):
        series = await _load_series(session, body.series_id)
        if series is None:
            raise HTTPException(404, "Series not found")
        link = next((x for x in series.source_links if x.source_name == src.name), None)
        if not link or not series.root_folder:
            raise HTTPException(409, "A linked source and library folder are required")
        try:
            releases = await list_releases(src, link.external_id)
        except Exception as exc:
            raise HTTPException(502, "Could not verify the volume listing") from exc
        book = next((r for r in releases if isinstance(r, SourceVolume)
                     and r.external_id == body.external_id and r.number == body.volume_number), None)
        if book is None:
            raise HTTPException(409, "Volume no longer listed for this series")
        targets = volume_gaps(series, book.number)
        if {c.id for c in targets} != set(body.covered_chapter_ids):
            raise HTTPException(409, "Volume coverage changed. Search again.")
        await _check_volume_targets(session, series, book.number, targets)
        dl = enqueue_volume(session, series, book, targets, link.external_id,
                            prefer=prefer_complete_volumes(series, values))
        await session.commit()
        return dl


@router.post("/queue/grab", response_model=QueueItemOut, status_code=201)
async def grab(body: GrabIn, session: AsyncSession = Depends(get_session)):
    values = await registry.apply_settings(session)

    if body.volume_number is not None:
        dl = await _grab_volume(session, body, values)
        series = await _queue_series(session, body.series_id)
    elif body.chapter_id is not None and body.source_name and body.external_id:
        chapter = await session.get(Chapter, body.chapter_id)
        if chapter is None or chapter.excluded:
            raise HTTPException(404, "Chapter not found")
        await _queue_series(session, chapter.series_id)
        await _verify_direct_availability(body.source_name, body.external_id, chapter.number)
        async with series_lock(chapter.series_id):
            series = await _queue_series(session, chapter.series_id)
            await _check_book_conflict(session, chapter)
            dl = await enqueue_direct(
                session, series, chapter, body.source_name, body.external_id, group=body.group
            )
    elif body.magnet:
        if values["qbittorrent_enabled"] != "true":
            raise HTTPException(400, "qBittorrent is not enabled in settings")
        if not magnet_btih_hex(body.magnet) and not body.magnet.startswith(("http://", "https://")):
            raise HTTPException(422, "Provide a valid btih magnet or an HTTP(S) torrent URL")
        series = await _queue_series(session, body.series_id)
        try:
            dl = await enqueue_torrent(
                session, series, body.magnet, body.title or "manual torrent", values,
                source_name=body.source_name or "manual"
            )
        except DownloadCancelled as exc:
            raise HTTPException(404, "Series not found") from exc
        except Exception as exc:
            raise HTTPException(502, "Torrent submission failed; check the indexer and qBittorrent settings") from exc
    else:
        raise HTTPException(422, "Provide chapter_id+source_name+external_id or magnet")

    out = QueueItemOut.model_validate(dl)
    out.series_title = series.title if series else ""
    return out


@router.get("/history", response_model=list[HistoryOut])
async def get_history(
    limit: int = 100, session: AsyncSession = Depends(get_session), series_id: int | None = None,
):
    query = (
        select(HistoryEvent, Series.title)
        .outerjoin(Series, HistoryEvent.series_id == Series.id)
    )
    if series_id is not None:
        query = query.where(HistoryEvent.series_id == series_id)
    result = await session.execute(query.order_by(HistoryEvent.id.desc()).limit(limit))
    items = []
    for ev, series_title in result.all():
        out = HistoryOut.model_validate(ev)
        out.series_title = series_title or ""
        items.append(out)
    return items
