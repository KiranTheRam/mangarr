"""Existing-library endpoints: scan/adopt, preview+apply rename, per-series
file listing with manual mapping, and a filesystem folder browser."""

import asyncio
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from .. import settings_service
from ..adding import folder_taken, free_folder_name
from ..db import get_session
from ..library.matcher import (
    find_series_media_files, is_complete_single_volume, manual_pdf_mappings, match_files,
    pdf_file_identity, split_pdf_title_conflicts, title_only_volume,
)
from ..library.rename import apply_renames, plan_renames
from ..library.scanner import (
    chapters_under_folders,
    find_existing_folder,
    resolve_folders,
    resolve_volume_offsets,
    scan_series,
    series_dir,
    unavailable_extra_folders,
)
from ..jobs.tasks import series_lock
from ..metadata_issues import (
    detect_series_issues, manual_archive_lock, release_archive_owners, relocate_archive_issues,
    reserve_archive_owners,
)
from ..models import Chapter, LibraryIssue, RootFolder, Series, SeriesFolder, SeriesSourceLink
from ..schemas import (
    CleanupApplyIn,
    CleanupFileOut,
    CleanupGroupOut,
    CleanupPlanOut,
    CleanupResultOut,
    FileMapIn,
    FileMapRangeIn,
    FileMapRangeOut,
    FilesystemEntryOut,
    FilesystemListOut,
    FolderPreviewIn,
    FolderPreviewOut,
    RenameApplyIn,
    RenameItemOut,
    RenameOutcomeOut,
    ResyncOut,
    ScanResultOut,
    SeriesFileOut,
    SeriesFolderIn,
    SeriesFolderOut,
    SeriesFolderUpdateIn,
    SourceCandidateOut,
    SourceFailureOut,
    SourceLinkIn,
    SourceLinkOut,
    VolumeCandidateOut,
    VolumeDiffRowOut,
    VolumeMappingRowOut,
    VolumeResyncIn,
    VolumeResyncOut,
    VolumeResyncPreviewOut,
)
from ..sources import health, registry, suwayomi
from ..titles import metadata_titles

router = APIRouter(tags=["library"])


async def _load(session: AsyncSession, series_id: int) -> Series:
    result = await session.execute(
        select(Series)
        .options(
            selectinload(Series.chapters),
            selectinload(Series.source_links),
            selectinload(Series.root_folder),
            selectinload(Series.extra_folders),
        )
        .where(Series.id == series_id, Series.deletion_pending.is_(False))
    )
    series = result.scalar_one_or_none()
    if series is None:
        raise HTTPException(404, "Series not found")
    return series


def _root_of(series: Series) -> Path:
    if series.root_folder is None:
        raise HTTPException(400, "Series has no root folder configured")
    return Path(series.root_folder.path)


def _folders_of(series: Series) -> list[Path]:
    """Primary folder plus any extra folders configured for the series."""
    return resolve_folders(_root_of(series), series, [f.path for f in series.extra_folders])


def _volume_offsets_of(series: Series) -> dict[str, int]:
    return resolve_volume_offsets(_root_of(series), series)


def _media_of(series: Series, *, include_pdfs: bool = True):
    return find_series_media_files(
        _folders_of(series), _active_chapters(series), _volume_offsets_of(series),
        include_pdfs=include_pdfs,
    )


def _active_chapters(series: Series) -> list[Chapter]:
    """Chapters visible to library workflows; excluded rows are tombstones."""
    return [chapter for chapter in series.chapters if not chapter.excluded]


async def _require_root_available(session: AsyncSession, series: Series) -> None:
    """409 while the library root looks unmounted, before anything that would
    read the missing files as gone (see tasks.library_root_unavailable)."""
    from ..jobs.tasks import library_root_unavailable

    reason = await library_root_unavailable(session, series)
    if reason:
        raise HTTPException(409, reason)


def _canonical_path(path: str | Path) -> str:
    """Stable path key for comparing API input against discovered media files."""
    try:
        return str(Path(path).resolve(strict=False))
    except OSError:
        return str(Path(path).absolute())


def _media_paths_of(series: Series) -> dict[str, Path]:
    """Media files currently visible in the series folders, keyed canonically."""
    media: dict[str, Path] = {}
    for mf in _media_of(series):
        media[_canonical_path(mf.path)] = mf.path
    return media


def _require_series_media_path(series: Series, raw_path: str) -> Path:
    path = _media_paths_of(series).get(_canonical_path(raw_path))
    if path is None:
        raise HTTPException(400, "File is not a media file in this series' configured folders")
    if not path.exists():
        raise HTTPException(400, "File not found on disk")
    return path


# ------------------------------------------------------------------ scan

@router.post("/series/{series_id}/scan", response_model=ScanResultOut)
async def scan(series_id: int, session: AsyncSession = Depends(get_session)):
    async with series_lock(series_id), manual_archive_lock:
        series = await _load(session, series_id)
        root = _root_of(series)
        await _require_root_available(session, series)
        folders = _folders_of(series)
        # adopt a matching folder if the primary one doesn't exist yet — unless
        # the user picked the folder deliberately
        if not folders[0].exists() and not series.extra_folders and not series.folder_pinned:
            found = find_existing_folder(root, series)
            if found:
                series.folder_name = found
                folders = _folders_of(series)
        result = scan_series(
            series, _active_chapters(series), folders, _volume_offsets_of(series),
            root=root,
        )
        if result.root_unavailable:
            raise HTTPException(409, result.root_unavailable)
        await detect_series_issues(session, series)
        await session.commit()
        return ScanResultOut(
            folder=", ".join(str(f) for f in folders),
            folder_exists=any(f.exists() for f in folders),
            matched_chapters=result.matched_chapters,
            added_chapters=result.added_chapters,
            volume_files=result.volume_files,
            cleared=result.cleared,
            unmatched=[m.path.name for m in result.unmatched],
        )


@router.post("/library/scan", status_code=202)
async def scan_all():
    from ..jobs.tasks import scan_all_series

    asyncio.get_running_loop().create_task(scan_all_series())
    return {"status": "scanning"}


# ----------------------------------------------------------------- rename

async def _plan(session: AsyncSession, series: Series):
    values = await settings_service.get_all(session)
    return plan_renames(
        series, _active_chapters(series),
        values["naming_template"], values["naming_template_no_volume"],
    )


@router.get("/series/{series_id}/rename", response_model=list[RenameItemOut])
async def rename_preview(series_id: int, session: AsyncSession = Depends(get_session)):
    series = await _load(session, series_id)
    return [
        RenameItemOut(
            chapter_ids=i.chapter_ids, current_path=i.current_path,
            current_name=i.current_name, new_path=i.new_path, new_name=i.new_name,
            conflict=i.conflict,
        )
        for i in await _plan(session, series)
    ]


@router.post("/series/{series_id}/rename", response_model=list[RenameOutcomeOut])
async def rename_apply(
    series_id: int, body: RenameApplyIn, session: AsyncSession = Depends(get_session)
):
    async with series_lock(series_id), manual_archive_lock:
        series = await _load(session, series_id)
        items = await _plan(session, series)
        if body.chapter_ids is not None:
            wanted = set(body.chapter_ids)
            items = [i for i in items if wanted & set(i.chapter_ids)]
        outcomes = apply_renames(items, {c.id: c for c in _active_chapters(series)})
        renamed = [(o.item.current_path, o.item.new_path) for o in outcomes if o.status == "renamed"]
        if await relocate_archive_issues(session, series_id, renamed):
            await detect_series_issues(session, series)
        await session.commit()
    return [
        RenameOutcomeOut(
            current_name=o.item.current_name, new_name=o.item.new_name,
            status=o.status, detail=o.detail,
        )
        for o in outcomes
    ]


# --------------------------------------------------------- files + mapping

@router.get("/series/{series_id}/files", response_model=list[SeriesFileOut])
async def series_files(series_id: int, session: AsyncSession = Depends(get_session)):
    series = await _load(session, series_id)
    chapters = _active_chapters(series)
    manual_pdfs = manual_pdf_mappings(chapters)
    media, pdf_conflicts = split_pdf_title_conflicts(
        _media_of(series), [series.title, *metadata_titles(series)], manual_pdfs=manual_pdfs,
    )
    result = match_files(title_only_volume(media, series), chapters, manual_pdfs=manual_pdfs,
                         single_volume=is_complete_single_volume(series))
    out: list[SeriesFileOut] = []
    for mf in result.matched:
        out.append(SeriesFileOut(
            path=str(mf.media.path), name=mf.media.path.name, is_dir=mf.media.is_dir,
            chapter_number=mf.media.chapter_number, volume_number=mf.media.volume_number,
            matched_chapter_id=mf.chapter.id if mf.chapter else None,
            covered_count=len(mf.covered_chapters),
        ))
    for m in (*result.unmatched, *pdf_conflicts):
        out.append(SeriesFileOut(
            path=str(m.path), name=m.path.name, is_dir=m.is_dir,
            chapter_number=m.chapter_number, volume_number=m.volume_number,
            matched_chapter_id=None,
        ))
    return out


def _pin_pdf_mapping(series: Series, chapter: Chapter, path: Path) -> None:
    chapter.pdf_mapping = "manual"
    identity = pdf_file_identity(path)
    for other in _active_chapters(series):
        if (identity is not None and other.pdf_mapping == "scan" and other.file_path
                and pdf_file_identity(Path(other.file_path)) == identity):
            other.downloaded = False
            other.file_path = ""


@router.post("/series/{series_id}/files/map", status_code=204)
async def map_file(
    series_id: int, body: FileMapIn, session: AsyncSession = Depends(get_session)
):
    async with series_lock(series_id), manual_archive_lock:
        series = await _load(session, series_id)
        chapter = next((c for c in _active_chapters(series) if c.id == body.chapter_id), None)
        if chapter is None:
            raise HTTPException(404, "Chapter not found")
        media_path = _require_series_media_path(series, body.file_path)
        chapter.downloaded = True
        chapter.file_path = str(media_path)
        if media_path.is_file() and media_path.suffix.lower() == ".pdf":
            _pin_pdf_mapping(series, chapter, media_path)
        await _reconcile_issues(session, series)
        await session.commit()


@router.get("/series/{series_id}/cleanup", response_model=CleanupPlanOut)
async def cleanup_plan(series_id: int, session: AsyncSession = Depends(get_session)):
    from ..library.cleanup import analyze

    series = await _load(session, series_id)
    values = await settings_service.get_all(session)
    plan = analyze(
        series, _active_chapters(series), _folders_of(series),
        values["naming_template"], values["naming_template_no_volume"],
        media=_media_of(series, include_pdfs=False),
    )

    def out(f):
        return CleanupFileOut(path=f.path, name=Path(f.path).name, size=f.size,
                              referenced=f.referenced, keep=f.keep)

    return CleanupPlanOut(
        groups=[CleanupGroupOut(label=g.label, files=[out(f) for f in g.files])
                for g in plan.groups],
        orphans=[out(f) for f in plan.orphans],
        overlaps=[out(f) for f in plan.overlaps],
    )


@router.post("/series/{series_id}/cleanup", response_model=CleanupResultOut)
async def cleanup_apply(
    series_id: int, body: CleanupApplyIn, session: AsyncSession = Depends(get_session)
):
    from ..library.cleanup import apply_cleanup

    async with series_lock(series_id), manual_archive_lock:
        series = await _load(session, series_id)
        result = apply_cleanup(
            series, _active_chapters(series), _folders_of(series), body.delete,
            media=_media_of(series, include_pdfs=False),
        )
        await _reconcile_issues(session, series)
        await session.commit()
        return CleanupResultOut(
            deleted=result.deleted, repointed=result.repointed,
            skipped=result.skipped, freed_bytes=result.freed_bytes,
        )


@router.post("/series/{series_id}/files/map-range", response_model=FileMapRangeOut)
async def map_file_range(
    series_id: int, body: FileMapRangeIn, session: AsyncSession = Depends(get_session)
):
    """Map a whole-volume archive to a chapter range — the escape hatch for
    series whose metadata source lacks volume→chapter data. Also stamps the
    parsed volume onto those chapters so future scans/renames keep working."""
    from ..util import parse_volume_number

    async with series_lock(series_id), manual_archive_lock:
        series = await _load(session, series_id)
        media_path = _require_series_media_path(series, body.file_path)
        lo, hi = sorted((body.from_number, body.to_number))
        volume = parse_volume_number(media_path.stem)
        is_pdf = media_path.is_file() and media_path.suffix.lower() == ".pdf"
        mapped = 0
        for ch in _active_chapters(series):
            if lo <= ch.number <= hi:
                ch.downloaded = True
                ch.file_path = str(media_path)
                if is_pdf:
                    if lo == hi:
                        _pin_pdf_mapping(series, ch, media_path)
                    else:
                        ch.pdf_mapping = "confirmed"
                if volume is not None:
                    ch.volume = volume
                    ch.volume_source = "manual"
                    ch.volume_locked = True
                mapped += 1
        if mapped == 0:
            raise HTTPException(400, "No tracked chapters in that range")
        await _reconcile_issues(session, series)
        await session.commit()
        return FileMapRangeOut(mapped=mapped, volume=volume)


# --------------------------------------------------------------- folders

def _relative_to_root(root: Path, raw: str) -> str:
    """Store a path relative to the root when it's under it, else as given."""
    raw = raw.strip()
    if raw.startswith("/"):
        try:
            return str(Path(raw).relative_to(root))
        except ValueError:
            return raw
    return raw.strip("/")


@router.get("/series/{series_id}/folders", response_model=list[SeriesFolderOut])
async def list_folders(series_id: int, session: AsyncSession = Depends(get_session)):
    series = await _load(session, series_id)
    root = _root_of(series)
    out = [SeriesFolderOut(
        id=None, path=series.folder_name, resolved=str(series_dir(root, series)),
        primary=True, exists=series_dir(root, series).exists(), volume_offset=None,
    )]
    for f in series.extra_folders:
        p = root / f.path
        out.append(SeriesFolderOut(
            id=f.id, path=f.path, resolved=str(p), primary=False, exists=p.exists(),
            volume_offset=f.volume_offset,
        ))
    return out


@router.post("/series/{series_id}/folders", response_model=SeriesFolderOut, status_code=201)
async def add_folder(
    series_id: int, body: SeriesFolderIn, session: AsyncSession = Depends(get_session)
):
    async with series_lock(series_id), manual_archive_lock:
        series = await _load(session, series_id)
        root = _root_of(series)
        path = _relative_to_root(root, body.path)
        if not path or path == series.folder_name or any(f.path == path for f in series.extra_folders):
            raise HTTPException(400, "Folder already configured for this series")
        folder = SeriesFolder(
            series_id=series.id, path=path, volume_offset=body.volume_offset
        )
        session.add(folder)
        await session.flush()
        await session.refresh(series, ["extra_folders"])
        await _reconcile_issues(session, series)
        await session.commit()
        await session.refresh(folder)
    resolved = root / path
    return SeriesFolderOut(
        id=folder.id, path=folder.path, resolved=str(resolved),
        primary=False, exists=resolved.exists(), volume_offset=folder.volume_offset,
    )


@router.put("/series/{series_id}/folders/{folder_id}", response_model=SeriesFolderOut)
async def update_folder(
    series_id: int,
    folder_id: int,
    body: SeriesFolderUpdateIn,
    session: AsyncSession = Depends(get_session),
):
    async with series_lock(series_id), manual_archive_lock:
        series = await _load(session, series_id)
        folder = next((item for item in series.extra_folders if item.id == folder_id), None)
        if folder is None:
            raise HTTPException(404, "Folder not found")
        folder.volume_offset = body.volume_offset
        await _reconcile_issues(session, series)
        await session.commit()
        root = _root_of(series)
    resolved = root / folder.path
    return SeriesFolderOut(
        id=folder.id, path=folder.path, resolved=str(resolved), primary=False,
        exists=resolved.exists(), volume_offset=folder.volume_offset,
    )


@router.delete("/series/{series_id}/folders/{folder_id}", status_code=204)
async def remove_folder(
    series_id: int, folder_id: int, session: AsyncSession = Depends(get_session)
):
    async with series_lock(series_id), manual_archive_lock:
        series = await _load(session, series_id)
        folder = next((item for item in series.extra_folders if item.id == folder_id), None)
        if folder is None:
            raise HTTPException(404, "Folder not found")
        series.extra_folders.remove(folder)  # delete-orphan removes the row
        await _reconcile_issues(session, series)
        await session.commit()


# ---------------------------------------------------------- source links

@router.get("/sources/failing", response_model=list[SourceFailureOut])
async def list_failing_sources():
    """Sources whose latest request failed, so missing results can be explained."""
    return health.failing()


@router.get("/sources", response_model=list[str])
async def list_sources(session: AsyncSession = Depends(get_session)):
    """Names of the direct sources that can be linked/searched."""
    return list(registry.configured_direct_sources(await settings_service.get_all(session)))


@router.get("/sources/labels", response_model=dict[str, str])
async def list_source_labels(session: AsyncSession = Depends(get_session)):
    """Display names of the Suwayomi sources; the UI knows the built-in ones."""
    return suwayomi.labels(await settings_service.get_all(session))


@router.get("/series/{series_id}/sources/search", response_model=list[SourceCandidateOut])
async def source_search(
    series_id: int, source_name: str, query: str,
    session: AsyncSession = Depends(get_session),
):
    await _load(session, series_id)  # 404 if series missing
    values = await registry.apply_settings(session)
    src = registry.configured_direct_sources(values).get(source_name)
    if src is None:
        raise HTTPException(404, f"Unknown source {source_name!r}")
    try:
        candidates = await src.search_series(query)
    except Exception as exc:
        raise HTTPException(502, f"{source_name} search failed: {exc}") from exc
    return [
        SourceCandidateOut(source_name=source_name, external_id=c.external_id,
                           title=c.title, url=c.url, alt_titles=c.alt_titles,
                           cover_url=c.cover_url, description=c.description)
        for c in candidates[:src.manual_search_limit]
    ]


@router.get("/series/{series_id}/sources/details", response_model=SourceCandidateOut)
async def source_details(
    series_id: int, source_name: str, external_id: str,
    session: AsyncSession = Depends(get_session),
):
    await _load(session, series_id)
    values = await registry.apply_settings(session)
    src = registry.configured_direct_sources(values).get(source_name)
    if src is None:
        raise HTTPException(404, f"Unknown source {source_name!r}")
    try:
        details = await src.get_series_details(external_id)
    except Exception as exc:
        raise HTTPException(502, f"{source_name} details failed: {exc}") from exc
    if details is None:
        raise HTTPException(404, "Source series details unavailable")
    return SourceCandidateOut(
        source_name=source_name, external_id=details.external_id, title=details.title,
        url=details.url, alt_titles=details.alt_titles, cover_url=details.cover_url,
        description=details.description,
    )


@router.post("/series/{series_id}/sources", response_model=SourceLinkOut, status_code=201)
async def set_source_link(
    series_id: int, body: SourceLinkIn, session: AsyncSession = Depends(get_session)
):
    series = await _load(session, series_id)
    link = next((l for l in series.source_links if l.source_name == body.source_name), None)
    if link is None:
        link = SeriesSourceLink(source_name=body.source_name)
        series.source_links.append(link)
    link.external_id = body.external_id
    link.external_title = body.external_title
    link.external_url = body.external_url
    await session.commit()
    await session.refresh(link)
    return link


@router.delete("/series/{series_id}/sources/{link_id}", status_code=204)
async def delete_source_link(
    series_id: int, link_id: int, session: AsyncSession = Depends(get_session)
):
    link = await session.get(SeriesSourceLink, link_id)
    if link is None or link.series_id != series_id:
        raise HTTPException(404, "Source link not found")
    await session.delete(link)
    await session.commit()


@router.post("/series/{series_id}/resync", response_model=ResyncOut)
async def resync_chapters(series_id: int, session: AsyncSession = Depends(get_session)):
    """Rebuild the chapter list from the current source links (use after fixing
    a wrong link). Clears existing chapters + this series' download records,
    re-syncs from the corrected links, then re-adopts files from disk.

    In-flight torrents survive: they're series-level (no chapter reference),
    qBittorrent keeps transferring them regardless, and their import matches
    files against whatever chapter list exists at completion time — deleting
    their records would just orphan the transfer.

    Refused (409) while a chapter download is in flight or a torrent is
    importing: the direct worker doesn't hold the series lock, so deleting its
    row and chapter mid-download would leave it committing against rows that
    no longer exist, and an import maps files onto the very chapter list
    being rebuilt."""
    from sqlalchemy import delete as sa_delete, func, or_

    from ..jobs.tasks import _recover_direct_install, acquire_series_lock, update_chapters
    from ..models import Download, DownloadStatus, HistoryEvent

    lock = await acquire_series_lock(series_id)
    try:
        active = [DownloadStatus.QUEUED, DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING]
        series = await _load(session, series_id)
        # the rebuild relies on a rescan to restore downloaded state
        await _require_root_available(session, series)
        if chapters_under_folders(
            series.chapters, unavailable_extra_folders(_folders_of(series)[1:]),
        ):
            raise HTTPException(409, "A configured extra folder with downloaded chapters is unavailable")
        busy = await session.scalar(
            select(func.count(Download.id)).where(
                Download.series_id == series_id,
                Download.status.in_(active),
                or_(Download.chapter_id.isnot(None),
                    Download.status == DownloadStatus.IMPORTING),
            )
        )
        if busy:
            raise HTTPException(
                409,
                f"{busy} download(s) for this series are still in progress; wait for "
                "them to finish or remove them from the queue, then re-sync",
            )
        pending_installs = (await session.scalars(select(Download).where(
            Download.series_id == series_id, Download.direct_install.is_not(None),
        ))).all()
        if pending_installs:
            async with manual_archive_lock:
                for download in pending_installs:
                    if not await _recover_direct_install(session, download):
                        await session.commit()  # keep earlier completed repairs
                        raise HTTPException(
                            409, "An interrupted archive install could not be recovered. "
                            "Check the archive and library folder before re-syncing.",
                        )
        preserved_metadata = {
            ch.number: (
                ch.title, ch.volume, ch.title_source, ch.volume_source,
                ch.title_locked, ch.volume_locked, ch.excluded, ch.monitored,
                ch.downloaded, ch.file_path, ch.released_at, ch.available_sources, ch.pdf_mapping,
            )
            for ch in series.chapters
            if ch.excluded or ch.title_locked or ch.volume_locked
        }
        preserved_pdfs = {
            ch.number: (ch.file_path, ch.pdf_mapping, ch.monitored)
            for ch in series.chapters if not ch.excluded and ch.downloaded
            and Path(ch.file_path).suffix.lower() == ".pdf" and ch.pdf_mapping != "scan"
        }
        values = await registry.apply_settings(session)
        # Deleting the chapter rows hides this series' mappings from every
        # ownership snapshot until the rescan restores them. Keep claiming the
        # archives meanwhile, without holding the global archive lock through
        # the network fetch, so another series cannot rewrite a shared one.
        await reserve_archive_owners(series_id, [ch.file_path for ch in series.chapters])
        await session.execute(sa_delete(Download).where(
            Download.series_id == series_id,
            or_(Download.chapter_id.isnot(None), Download.status.notin_(active)),
        ))
        await session.execute(sa_delete(HistoryEvent).where(HistoryEvent.series_id == series_id))
        # Keep dismissals by archive, but detach their chapter IDs before
        # SQLite can reuse those IDs for the rebuilt chapter list.
        await session.execute(
            update(LibraryIssue).where(LibraryIssue.series_id == series_id).values(chapter_id=None)
        )
        for ch in list(series.chapters):
            await session.delete(ch)
        await session.commit()

        # Sessions keep objects loaded across commits, and reloading does not
        # replace a loaded list. The deleted rows would pass for existing
        # chapters below, and the series would end up with none at all.
        session.expire(series, ["chapters"])
        series = await _load(session, series_id)
        await update_chapters(session, series, values)
        async with manual_archive_lock:
            # The archive lock now covers the rows until the rescan commits.
            release_archive_owners(series_id)
            # a locked chapter no source re-lists (e.g. a manually mapped extra)
            # must survive the rebuild — recreate it rather than dropping the
            # very metadata the lock promised to keep
            present = {ch.number for ch in series.chapters}
            for number, saved in preserved_metadata.items():
                if number not in present:
                    series.chapters.append(
                        Chapter(number=number, monitored=saved[7], excluded=saved[6])
                    )
                    present.add(number)
            for number, (_, _, monitored) in preserved_pdfs.items():
                if number not in present:
                    series.chapters.append(Chapter(number=number, monitored=monitored))
            for ch in series.chapters:
                if pdf := preserved_pdfs.get(ch.number):
                    ch.downloaded = True
                    ch.file_path, ch.pdf_mapping, ch.monitored = pdf
                saved = preserved_metadata.get(ch.number)
                if saved is None:
                    continue
                (
                    title, volume, title_source, volume_source,
                    title_locked, volume_locked, excluded, monitored,
                    downloaded, file_path, released_at, available_sources, pdf_mapping,
                ) = saved
                if excluded:
                    ch.title, ch.volume = title, volume
                    ch.title_source, ch.volume_source = title_source, volume_source
                    ch.title_locked, ch.volume_locked = title_locked, volume_locked
                    ch.excluded, ch.monitored = True, monitored
                    ch.downloaded, ch.file_path = downloaded, file_path
                    ch.released_at, ch.available_sources = released_at, available_sources
                    ch.pdf_mapping = pdf_mapping
                    continue
                if title_locked:
                    ch.title, ch.title_source, ch.title_locked = title, title_source, True
                if volume_locked:
                    ch.volume, ch.volume_source, ch.volume_locked = volume, volume_source, True
            await session.commit()
            scan = await _scan_now(session, series)
            return ResyncOut(chapters=len(_active_chapters(series)), matched_chapters=scan)
    finally:
        release_archive_owners(series_id)
        lock.release()


def _run_resync(
    series: Series, chapters, volume_map: dict[float, int],
    sources: dict[float, str] | None = None,
):
    """Stamp `volume_map` onto `chapters` and re-point volume-archive file
    coverage: chapters are un-pointed from volume archives that don't match
    their (new) volume, then rescanned — exact chapter files win, matching
    archives cover the rest, and anything no longer backed by a file is
    cleared honestly. Mutates the given chapters in place (pass detached
    copies for a dry run); the caller commits.

    `sources` labels each map entry with the source that actually claimed
    it; entries added by disk refinement aren't in it and are stamped
    "disk-inferred" so real data can later correct them.

    Returns (assigned, changed, repointed, cleared, diff) where diff is
    [(chapter number, old volume, new volume), …] sorted by chapter."""
    from ..filename import parse_filename

    changed = 0
    diff: list[tuple[float, int | None, int | None]] = []
    for ch in sorted(chapters, key=lambda c: c.number):
        if ch.excluded or getattr(ch, "volume_locked", False):
            continue
        new_volume = volume_map.get(ch.number)
        if ch.volume != new_volume:
            diff.append((ch.number, ch.volume, new_volume))
            ch.volume = new_volume
            ch.volume_source = (
                (sources or {}).get(ch.number, "disk-inferred")
                if new_volume is not None else ""
            )
            changed += 1

    before: dict[int, str] = {}
    for ch in chapters:
        if ch.excluded:
            continue
        if not ch.downloaded or not ch.file_path:
            continue
        before[ch.id] = ch.file_path
        path = Path(ch.file_path)
        if path.suffix.lower() == ".pdf" and ch.pdf_mapping != "scan":
            continue
        coverage = parse_filename(path.stem)
        if coverage.volume and not coverage.chapter and not coverage.ambiguous \
                and not coverage.covers(ch.number, ch.volume):
            ch.downloaded = False
            ch.file_path = ""
    scan_series(
        series, [ch for ch in chapters if not ch.excluded], _folders_of(series),
        _volume_offsets_of(series), root=_root_of(series),
    )

    repointed = sum(
        1 for ch in chapters
        if not ch.excluded
        and ch.downloaded and ch.file_path
        and before.get(ch.id, ch.file_path) != ch.file_path
    )
    cleared = sum(
        1 for ch in chapters if not ch.excluded and ch.id in before and not ch.downloaded
    )
    assigned = sum(1 for ch in chapters if not ch.excluded and ch.volume is not None)
    return assigned, changed, repointed, cleared, diff


def _chapter_copies(chapters):
    """Detached Chapter twins carrying just what _run_resync touches, so a
    dry run can't dirty the session."""
    return [
        Chapter(id=ch.id, series_id=ch.series_id, number=ch.number,
                volume=ch.volume, volume_source=ch.volume_source,
                volume_locked=ch.volume_locked,
                excluded=ch.excluded,
                downloaded=ch.downloaded, file_path=ch.file_path, pdf_mapping=ch.pdf_mapping)
        for ch in chapters
    ]


@router.get("/series/{series_id}/volumes/resync-preview",
            response_model=VolumeResyncPreviewOut)
async def resync_volumes_preview(series_id: int, session: AsyncSession = Depends(get_session)):
    """Dry-run of the recommended authority-ranked merge and each raw source.

    Includes counts and chapter-level diffs. Nothing is written.
    """
    from ..jobs.tasks import collect_volume_maps, refine_volume_map_with_disk
    from ..volumes import rank_labeled_volume_maps, select_ranked_volume_maps

    series = await _load(session, series_id)
    await _require_root_available(session, series)
    values = await registry.apply_settings(session)
    labeled = await collect_volume_maps(series, values)
    ranked = rank_labeled_volume_maps(labeled)
    _, selected, selected_sources = select_ranked_volume_maps(ranked)
    candidates_in = [
        *([("auto", selected, selected_sources)] if selected else []),
        *((name, cleaned, dict.fromkeys(cleaned, name)) for name, cleaned in ranked),
    ]
    candidates = []
    for name, cleaned, entry_sources in candidates_in:
        if not cleaned:
            continue
        refined = refine_volume_map_with_disk(series, cleaned)
        copies = _chapter_copies(_active_chapters(series))
        assigned, changed, repointed, cleared, diff = _run_resync(
            series, copies, refined, entry_sources
        )
        candidates.append(VolumeCandidateOut(
            source=name, map_size=len(cleaned),
            assigned=assigned, changed=changed, repointed=repointed, cleared=cleared,
            has_changes=bool(changed or repointed or cleared),
            diff=[VolumeDiffRowOut(number=n, old_volume=old, new_volume=new)
                  for n, old, new in diff],
            # the dry-run copies now hold the post-apply state — that, not the
            # raw source map, is the full mapping the user would end up with
            mapping=[VolumeMappingRowOut(number=c.number, volume=c.volume)
                     for c in sorted(copies, key=lambda c: c.number)],
        ))
    return VolumeResyncPreviewOut(candidates=candidates)


@router.post("/series/{series_id}/volumes/resync", response_model=VolumeResyncOut)
async def resync_volumes(
    series_id: int,
    body: VolumeResyncIn | None = None,
    session: AsyncSession = Depends(get_session),
):
    """Rebuild every unlocked chapter's volume assignment from the recommended
    authority-ranked data (sanitized and safely merged — see mangarr.volumes),
    overwriting whatever is there — the fix for stale or wrongly-stamped
    assignments. Chapters the source can't place are distributed across the
    volume archives found on disk; with no matching files they stay
    unassigned. A specific source (as offered by the resync preview) can be
    requested instead of the auto-selected best map. No-op when no linked
    source has volume data (so manual mappings on metadata-gap series
    survive)."""
    from ..jobs.tasks import (
        acquire_series_lock,
        collect_volume_maps,
        refine_volume_map_with_disk,
    )
    from ..volumes import sanitize_volume_map, select_labeled_volume_map

    lock = await acquire_series_lock(series_id)
    try:
        series = await _load(session, series_id)
        # re-pointing clears volume files and relies on a rescan to re-adopt
        await _require_root_available(session, series)
        values = await registry.apply_settings(session)
        labeled = await collect_volume_maps(series, values)
        if body is not None and body.source and body.source != "auto":
            chosen = next((m for name, m in labeled if name == body.source), None)
            if chosen is None:
                raise HTTPException(404, f"No volume data from source {body.source!r}")
            volume_map = sanitize_volume_map(chosen)
            map_sources = dict.fromkeys(volume_map, body.source)
        else:
            _, volume_map, map_sources = select_labeled_volume_map(labeled)
        if not volume_map:
            return VolumeResyncOut(has_data=False, assigned=0, changed=0,
                                   repointed=0, cleared=0)

        async with manual_archive_lock:
            # volume archives on disk anchor the chapters the source can't place
            volume_map = refine_volume_map_with_disk(series, volume_map)
            assigned, changed, repointed, cleared, _ = _run_resync(
                series, _active_chapters(series), volume_map, map_sources
            )
            await _reconcile_issues(session, series)
            await session.commit()
        return VolumeResyncOut(
            has_data=True, assigned=assigned, changed=changed,
            repointed=repointed, cleared=cleared,
        )
    finally:
        lock.release()


async def _reconcile_issues(session: AsyncSession, series: Series) -> None:
    """Refresh warnings after a mapping or repair-input change, under both locks.

    Resolve always recomputes its recommendation, so this keeps the listing
    from offering stale repairs until the next scan.
    """
    await session.flush()
    await detect_series_issues(session, series)


async def _scan_now(session: AsyncSession, series: Series) -> int:
    result = scan_series(
        series, _active_chapters(series), _folders_of(series),
        _volume_offsets_of(series), root=_root_of(series),
    )
    if not result.root_unavailable:
        await detect_series_issues(session, series)
    await session.commit()
    return result.matched_chapters


@router.post("/library/folder-preview", response_model=FolderPreviewOut)
async def folder_preview(body: FolderPreviewIn, session: AsyncSession = Depends(get_session)):
    """Which folder a prospective series would live in: the existing folder
    under the root whose name matches the title/alt-titles (the same adoption
    the scanner performs), or the default new folder derived from the title.
    Lets the add dialog show — and let the user correct — the mapping before
    the series is created."""
    root = await session.get(RootFolder, body.root_folder_id)
    if root is None:
        raise HTTPException(404, "Root folder not found")
    probe = Series(title=body.title, alt_titles="\n".join(body.alt_titles))
    found = find_existing_folder(Path(root.path), probe)
    if found and await folder_taken(session, root.id, found):
        found = None  # another series lives there
    default = await free_folder_name(session, root.id, body.title, body.year)
    name = found or default
    resolved = Path(root.path) / name
    return FolderPreviewOut(
        folder_name=name, path=str(resolved),
        exists=resolved.exists(), matched=found is not None,
        default_folder_name=default,
    )


# ---------------------------------------------------------- filesystem browse

@router.get("/filesystem", response_model=FilesystemListOut)
async def browse(
    path: str = Query(default=""), session: AsyncSession = Depends(get_session)
):
    """Folder browser (Sonarr-style, whole container filesystem). The empty
    path lists the configured root folders as shortcuts plus the filesystem
    root, so any mount — e.g. a downloads share — can be reached."""
    roots = [
        Path(r.path)
        for r in (await session.execute(select(RootFolder))).scalars().all()
    ]
    if not path:
        entries = [FilesystemEntryOut(name=str(r), path=str(r)) for r in roots]
        if not any(str(r) == "/" for r in roots):
            entries.append(FilesystemEntryOut(name="/", path="/"))
        return FilesystemListOut(path="", parent=None, entries=entries)
    target = Path(path)
    if not target.is_absolute():
        raise HTTPException(400, "Path must be absolute")
    if not target.is_dir():
        raise HTTPException(404, "Not a directory")
    try:
        children = [c for c in target.iterdir() if c.is_dir()]
    except OSError as exc:
        raise HTTPException(400, f"Cannot list {target}: {exc}") from exc
    entries = sorted(
        (FilesystemEntryOut(name=c.name, path=str(c)) for c in children),
        key=lambda e: e.name.lower(),
    )
    at_top = target == target.parent
    return FilesystemListOut(
        path=str(target),
        parent=None if at_top else str(target.parent),
        entries=entries,
    )
