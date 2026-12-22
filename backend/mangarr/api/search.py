import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from .. import settings_service
from ..automation import number_one_shot, select_for_series, volume_gaps
from ..db import get_session
from ..metadata.anilist import provider as anilist
from ..metadata.mangaupdates import provider as mangaupdates
from ..models import Chapter, Series
from ..schemas import MetadataResult, ReleaseOut
from ..sources import health, registry
from ..sources.base import DirectSource, SourceVolume, is_volume_release, list_releases
from ..torrent_selection import release_matches_series
from ..titles import (
    compute_title_variants,
    is_other_edition,
    matched_alias,
    metadata_title_queries,
    pick_title,
    plausible_title_match,
    source_title_key,
)
from ..util import safe_error_reason

log = logging.getLogger(__name__)

router = APIRouter(prefix="/search", tags=["search"])

DIRECT_SEARCH_CONCURRENCY = 4
TORRENT_SEARCH_CONCURRENCY = 2
T = TypeVar("T")
R = TypeVar("R")


async def _gather_limited(
    items: Sequence[T],
    limit: int,
    worker: Callable[[T], Awaitable[R]],
) -> list[R]:
    sem = asyncio.Semaphore(limit)

    async def run(item: T) -> R:
        async with sem:
            return await worker(item)

    return list(await asyncio.gather(*(run(item) for item in items)))


async def metadata_results(
    session: AsyncSession, provider: str, query: str, limit: int = 20
) -> list[MetadataResult]:
    """Search a metadata provider, marking results already in the library."""
    meta_provider = anilist if provider == "anilist" else mangaupdates
    id_column = Series.anilist_id if provider == "anilist" else Series.mangaupdates_id
    results = await meta_provider.search(query, limit=limit)
    in_library = {
        row[0]
        for row in (await session.execute(select(id_column))).all()
        if row[0] is not None
    }
    values = await settings_service.get_all(session)
    pref = values.get("preferred_title_language", "provider")
    out = []
    for r in results:
        variants = compute_title_variants(
            getattr(r, "titles", None),
            r.title,
            r.alt_titles,
        )
        pref_title = pick_title(pref, variants, r.title)
        out.append(
            MetadataResult(
                provider=r.provider,
                provider_id=r.provider_id,
                title=r.title,
                preferred_title=pref_title,
                english_title=variants["english"],
                matched_title=matched_alias(r.alt_titles, query),
                alt_titles=r.alt_titles,
                description=r.description,
                status=r.status,
                year=r.year,
                cover_url=r.cover_url,
                genres=r.genres,
                total_chapters=r.total_chapters,
                total_volumes=r.total_volumes,
                in_library=int(r.provider_id) in in_library,
            )
        )
    return out


@router.get("/metadata", response_model=list[MetadataResult])
async def search_metadata(
    q: Annotated[str, Query(max_length=300)],
    provider: str = "mangaupdates", session: AsyncSession = Depends(get_session),
):
    if not q.strip():
        raise HTTPException(422, "Enter a title to search for")
    return await metadata_results(session, provider, q.strip())


def _candidate_matches_series(candidate_titles: list[str], wanted: set[str]) -> bool:
    if not wanted:
        return False
    cand_titles = {n for title in candidate_titles if (n := source_title_key(title))}
    return bool(wanted & cand_titles)


async def _find_direct_source_ids(
    src: DirectSource,
    queries: list[str],
) -> list[tuple[str, str, str]]:
    wanted = {n for title in queries if (n := source_title_key(title))}
    matches: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for query in queries:
        if not query.strip():
            continue
        try:
            candidates = await src.search_series(query)
            health.record_success(src.name)
        except Exception as exc:
            health.record_failure(src.name, exc)
            # logged so a blocked source is told apart from "no results"
            log.warning("source %s search failed for %r: %r", src.name, query, exc)
            return matches
        candidates = [c for c in candidates if not is_other_edition(c.title, queries)]
        for cand in candidates:
            if cand.external_id in seen:
                continue
            cand_titles = [cand.title, *cand.alt_titles]
            if _candidate_matches_series(cand_titles, wanted):
                matches.append((cand.external_id, cand.title, cand.url))
                seen.add(cand.external_id)
        if matches:
            continue
        if candidates:
            # same guarded fallback as auto-linking: the top result counts
            # only when its title plausibly IS the queried series
            top = candidates[0]
            if top.external_id not in seen and plausible_title_match(top.title, query):
                matches.append((top.external_id, top.title, top.url))
                seen.add(top.external_id)
    return matches


@router.get("/releases", response_model=list[ReleaseOut])
async def search_releases(
    series_id: int | None = None,
    chapter_id: Annotated[list[int], Query()] = [],  # noqa: B006 — FastAPI copies it
    include_torrents: bool = True,
    include_direct: bool = True,
    q: Annotated[str | None, Query(max_length=2000)] = None,
    session: AsyncSession = Depends(get_session),
):
    """Interactive search across direct sources and torrent indexers.

    Repeat chapter_id to scope the search to a specific set of chapters
    (`?chapter_id=1&chapter_id=2`), so a batch of missing chapters can be
    searched in one pass instead of one modal at a time. With series_id only,
    direct results are the missing local chapters that sources can serve.

    Torrent releases cover the whole series and cannot be tied to a chapter, so
    a caller after specific chapters can drop them with include_torrents=false.
    Indexers are slow to answer; include_direct=false fetches them separately.
    """
    # chapters keyed by number when the search is scoped; None means series-wide
    selected: dict[float, Chapter] | None = None
    if chapter_id:
        found = (
            await session.execute(
                select(Chapter).where(
                    Chapter.id.in_(set(chapter_id)),
                    Chapter.excluded == False,  # noqa: E712
                )
            )
        ).scalars().all()
        if len(found) != len(set(chapter_id)):
            raise HTTPException(404, "Chapter not found")
        series_ids = {ch.series_id for ch in found}
        if len(series_ids) > 1:
            raise HTTPException(422, "All chapters must belong to the same series")
        selected = {ch.number: ch for ch in found}
        series_id = series_ids.pop()
    if series_id is None:
        raise HTTPException(422, "series_id or chapter_id required")

    result = await session.execute(
        select(Series)
        .options(selectinload(Series.source_links), selectinload(Series.chapters))
        .where(Series.id == series_id)
    )
    series = result.scalar_one_or_none()
    if series is None:
        raise HTTPException(404, "Series not found")

    values = await registry.apply_settings(session)
    releases: list[ReleaseOut] = []
    links = {sl.source_name: sl for sl in series.source_links}
    queries = metadata_title_queries(series)
    local_chapters = {ch.number: ch for ch in series.chapters if not ch.excluded}

    async def direct_releases_for_source(src: DirectSource) -> list[ReleaseOut]:
        out: list[ReleaseOut] = []
        direct_seen: set[tuple[str, str]] = set()
        link = links.get(src.name)
        source_ids = (
            [(link.external_id, link.external_title, link.external_url)]
            if link is not None
            else await _find_direct_source_ids(src, queries)
        )
        for external_id, _title, _url in source_ids:
            try:
                catalog = await list_releases(src, external_id)
                health.record_success(src.name)
            except Exception as exc:
                health.record_failure(src.name, exc)
                log.warning("chapter list failed on %s for %r: %r", src.name, external_id, exc)
                continue
            source_chapters = number_one_shot(
                [sc for sc in catalog if not isinstance(sc, SourceVolume)], series)
            # Books require an established series link. A fuzzy search hit
            # is not enough to claim multiple chapters in one operation.
            if link is not None:
                for book in catalog:
                    if not isinstance(book, SourceVolume):
                        continue
                    gaps = volume_gaps(series, book.number)
                    if not gaps or (selected is not None and not any(ch.number in selected for ch in gaps)):
                        # Show uncertain matches so a user can correct the
                        # mapping. Never offer guessed ownership to the queue.
                        if not any(c.volume == book.number and not c.downloaded
                                   for c in (selected or local_chapters).values()):
                            continue
                        gaps = []
                        coverage = "Confirm chapter mapping before grabbing"
                    else:
                        coverage = "Missing chapters " + ", ".join(f"{ch.number:g}" for ch in gaps)
                    out.append(ReleaseOut(
                        kind="volume", source_name=src.name, external_id=book.external_id,
                        title=f"{series.title} - Volume {book.number} ({book.page_count} pages)"
                              f" · {coverage}" + (f" [{book.group}]" if book.group else ""),
                        volume_number=book.number, covered_chapter_ids=[ch.id for ch in gaps],
                        group=book.group, url=book.url,
                    ))
            if selected is None:
                # the open-ended search shows the release a grab would take;
                # a scoped one lists every group's copy to choose from
                source_chapters = select_for_series(source_chapters, series)
            candidates = []
            for sc in source_chapters:
                if selected is not None and is_volume_release(sc.title):
                    continue
                if (src.name, sc.external_id) in direct_seen:
                    continue
                if selected is not None:
                    # scoped: exactly the requested chapters, downloaded or not
                    # (re-grabbing a chapter you already have is a valid ask)
                    local_chapter = selected.get(sc.number)
                    if local_chapter is None:
                        continue
                else:
                    local_chapter = local_chapters.get(sc.number)
                    if local_chapter is None or local_chapter.downloaded:
                        continue
                candidates.append((sc, local_chapter))
            verified = None
            if getattr(src, "requires_chapter_verification", False):
                verified = await src.verify_chapters(
                    [(sc.external_id, local.number) for sc, local in candidates],
                    max_checks=60 if selected is None else None,
                )
            added_for_source = 0
            for sc, local_chapter in candidates:
                if (
                    (src.name, sc.external_id) in direct_seen
                    or (verified is not None and (sc.external_id, local_chapter.number) not in verified)
                ):
                    continue
                direct_seen.add((src.name, sc.external_id))
                out.append(
                    ReleaseOut(
                        kind="direct",
                        source_name=src.name,
                        title=f"{series.title} - Chapter {sc.number:g}"
                              + (f" - {sc.title}" if sc.title else "")
                              + (f" [{sc.group}]" if sc.group else ""),
                        chapter_id=local_chapter.id,
                        chapter_number=sc.number,
                        external_id=sc.external_id,
                        group=sc.group,
                        url=sc.url,
                    )
                )
                added_for_source += 1
                # a scoped search is already bounded by the chapters asked for;
                # only the open-ended series-wide one needs a ceiling
                if selected is None and added_for_source >= 60:
                    break
        return out

    # the series' own source order first; sources it blocks from automatic
    # grabs still answer a manual search, last
    ordered = registry.series_direct_sources(values, series)
    ordered += [src for src in registry.enabled_direct_sources(values) if src not in ordered]
    if not include_direct:
        ordered = []
    direct_parts = await _gather_limited(
        ordered,
        DIRECT_SEARCH_CONCURRENCY,
        direct_releases_for_source,
    )
    for part in direct_parts:
        releases.extend(part)

    if include_torrents and values["qbittorrent_enabled"] == "true":
        async def torrent_releases_for_indexer(indexer) -> list[ReleaseOut]:
            out: list[ReleaseOut] = []
            torrent_seen: set[str] = set()
            from ..sources.queries import QueryPlan, search_queries

            torrent_queries = [q.strip()] if q and q.strip() else search_queries(
                series, list(selected.values()) if selected else list(local_chapters.values()), values,
            )
            plan = QueryPlan(indexer, torrent_queries)
            for query in plan:
                try:
                    torrents = await indexer.search(query)
                    plan.answered(query, len(torrents))
                    health.record_success(indexer.name)
                except Exception as exc:
                    health.record_failure(indexer.name, exc)
                    log.warning("indexer %s search failed: %s", indexer.name, safe_error_reason(exc))
                    continue
                for t in torrents[:25]:
                    key = t.magnet or t.url or t.title
                    if key in torrent_seen:
                        continue
                    torrent_seen.add(key)
                    out.append(
                        ReleaseOut(
                            kind="torrent",
                            source_name=t.source_name,
                            title=t.title,
                            title_matches_series=release_matches_series(t.title, series),
                            magnet=t.magnet,
                            url=t.url,
                            size_bytes=t.size_bytes,
                            seeders=t.seeders,
                            leechers=t.leechers,
                        )
                    )
            return out

        torrent_parts = await _gather_limited(
            registry.enabled_torrent_indexers(values),
            TORRENT_SEARCH_CONCURRENCY,
            torrent_releases_for_indexer,
        )
        for part in torrent_parts:
            releases.extend(part)
    return releases
