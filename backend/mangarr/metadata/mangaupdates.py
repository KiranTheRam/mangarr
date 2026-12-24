"""MangaUpdates (api.mangaupdates.com) metadata provider — the primary one.

Its community tracks scanlation releases per chapter, so `latest_chapter`
and the volume count in the status string stay current for ongoing series
where AniList lags (AniList only fills chapter/volume totals once a series
finishes). Release records also carry occasional volume tags; those become
anchors for the chapter→volume map built in mangarr.volumes.
"""

import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx

from .. import USER_AGENT
from ..titles import source_title_key
from ..util import RateLimiter, rl_request
from .base import MetadataProvider, SeriesMetadata

API_URL = "https://api.mangaupdates.com/v1"

_limiter = RateLimiter(rate=1, per_seconds=1)

# status strings look like "15 Volumes (Hiatus)", "Complete", "Ongoing"
_VOLUMES_RE = re.compile(r"(\d+)\s+Volumes?", re.I)
_STATUS_WORDS = [
    ("cancel", "cancelled"),
    ("dropped", "cancelled"),
    ("hiatus", "hiatus"),
    ("complete", "finished"),
    ("ongoing", "releasing"),
]
# release chapter/volume tokens: "147", "12.5", "365-366"
_NUM_RANGE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(?:-\s*(\d+(?:\.\d+)?))?\s*$")
# markdown links in descriptions → keep just the text
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")

# MangaUpdates tells same-named series apart by appending the author, surname in
# capitals: "Look Back (FUJIMOTO Tatsuki)". No source or torrent uses that form.
_AUTHOR_SUFFIX_RE = re.compile(r"^(?P<title>.+\S)\s+\((?P<author>[^()]+)\)$")
_SURNAME_FIRST_RE = re.compile(r"^[^\W\d_a-z][^\W\d_a-z'’-]+(?: [^\W\d_][\w'’.-]*)+$")
_NOT_AUTHOR_RE = re.compile(
    r"\b(?:version|ver|edition|anthology|novel|artbook|series|season|part|remake|comic|manga)\b", re.I
)

# Fan comics and prose crowd the manga out of the results page, and no source
# serves them. They are still searched when nothing else matches.
_SECONDARY_TYPES = ["Doujinshi", "Novel"]
SEARCH_PAGE_SIZE = 50

RELEASE_PAGES = 10  # 40 releases/page (page size is fixed server-side)
RELEASE_CACHE_TTL = 6 * 3600.0


@dataclass
class ReleaseData:
    """What the release feed knows: which chapters exist (with dates) and
    which chapters are tagged with a volume."""

    chapters: dict[float, datetime | None] = field(default_factory=dict)
    volume_anchors: dict[float, int] = field(default_factory=dict)


def parse_status(status: str | None, completed: bool | None) -> str:
    if completed:
        return "finished"
    for word, value in _STATUS_WORDS:
        if word in (status or "").lower():
            return value
    return "unknown"


def parse_total_volumes(status: str | None) -> int | None:
    m = _VOLUMES_RE.search(status or "")
    return int(m.group(1)) if m else None


def parse_number_token(token: str | None) -> list[float]:
    """Chapter numbers a release token covers: '147' → [147.0],
    '365-366' → [365.0, 366.0]. Unparsable ('Oneshot', 'Extra') → []."""
    m = _NUM_RANGE_RE.match(token or "")
    if not m:
        return []
    lo = float(m.group(1))
    if m.group(2) is None:
        return [lo]
    hi = float(m.group(2))
    if hi < lo or hi - lo > 50:  # backwards or absurdly wide → distrust
        return []
    if lo != int(lo) or hi != int(hi):
        return [lo, hi]  # decimal endpoints: keep just those
    return [float(n) for n in range(int(lo), int(hi) + 1)]


def split_author_suffix(title: str, authors: list[str] | None = None) -> str:
    """The title without MangaUpdates' "(SURNAME Given)" disambiguator, or
    unchanged. A full record lists its authors, which also proves pen names
    written in mixed case; search records only have the capitalised surname."""
    match = _AUTHOR_SUFFIX_RE.match(title)
    if not match:
        return title
    author = match["author"].strip()
    known = {" ".join(name.casefold().split()) for name in authors or []}
    if " ".join(author.casefold().split()) in known or (
        _SURNAME_FIRST_RE.match(author) and not _NOT_AUTHOR_RE.search(author)
    ):
        return match["title"]
    return title


def _without_aside(title: str) -> str:
    """Like split_author_suffix, but also for "Orange (Ke Xin)", which a search
    record gives no proof for."""
    match = _AUTHOR_SUFFIX_RE.match(title)
    return match["title"] if match and not _NOT_AUTHOR_RE.search(match["author"]) else title


class MangaUpdatesProvider(MetadataProvider):
    name = "mangaupdates"

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT}, timeout=30
        )
        self._author_cache: dict[int, tuple[float, list[str]]] = {}
        self._release_cache: dict[int, tuple[float, ReleaseData]] = {}

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        resp = await rl_request(
            self._client, method, f"{API_URL}{path}", limiter=_limiter, **kwargs
        )
        resp.raise_for_status()
        return resp.json()

    def _to_metadata(self, record: dict) -> SeriesMetadata:
        image = (record.get("image") or {}).get("url") or {}
        year_raw = str(record.get("year") or "")
        year = int(year_raw[:4]) if year_raw[:4].isdigit() else None
        description = record.get("description") or ""
        description = _MD_LINK_RE.sub(r"\1", description)
        latest = record.get("latest_chapter")
        listed_title = record.get("title") or "Unknown"
        authors = [
            author["name"] for author in (record.get("authors") or [])
            if isinstance(author, dict) and author.get("name")
        ]
        title = split_author_suffix(listed_title, authors)
        return SeriesMetadata(
            provider=self.name,
            provider_id=str(record["series_id"]),
            title=title,
            alt_titles=[
                t for a in (record.get("associated") or [])
                if (t := a.get("title")) and t not in (title, listed_title)
            ],
            description=description,
            status=parse_status(record.get("status"), record.get("completed")),
            year=year,
            cover_url=image.get("original") or image.get("thumb") or "",
            genres=[g["genre"] for g in (record.get("genres") or []) if g.get("genre")],
            authors=list(dict.fromkeys(authors)),
            mangaupdates_author_ids=list(dict.fromkeys(
                a["author_id"] for a in record.get("authors") or []
                if isinstance(a, dict) and isinstance(a.get("author_id"), int)
            )),
            total_chapters=int(latest) if latest else None,
            total_volumes=parse_total_volumes(record.get("status")),
        )

    async def search(self, query: str, limit: int = 20) -> list[SeriesMetadata]:
        body = {"search": query, "perpage": SEARCH_PAGE_SIZE}
        data = await self._request(
            "POST", "/series/search", json={**body, "filter_types": _SECONDARY_TYPES}
        )
        if not data.get("results"):
            data = await self._request("POST", "/series/search", json=body)
        results = []
        for item in data.get("results") or []:
            meta = self._to_metadata(item["record"])
            # hit_title is the associated title the query matched — search
            # records don't carry the full associated list, so keep it
            hit = item.get("hit_title")
            if hit and hit != meta.title and hit not in meta.alt_titles:
                meta.alt_titles.append(hit)
            results.append(meta)
        # MangaUpdates ranks by relevance, which can put "Androids Don't Look
        # Back" above "Look Back". An exact title belongs on top.
        wanted = source_title_key(query)
        results.sort(key=lambda meta: wanted not in {
            source_title_key(title) for title in (meta.title, *meta.alt_titles)
        })
        return results[:limit]

    async def author_names(self, author_id: int) -> list[str]:
        """Load alternate spellings only after a mismatch, once per author per day."""
        cached = self._author_cache.get(author_id)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        try:
            record = await self._request("GET", f"/authors/{author_id}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            record = {}
        names = [entry["name"] for entry in [record, *(record.get("associated") or [])]
                 if isinstance(entry, dict) and isinstance(entry.get("name"), str)]
        if len(self._author_cache) >= 2048:
            self._author_cache.pop(next(iter(self._author_cache)))
        self._author_cache[author_id] = time.monotonic() + 86400, names
        return names

    async def is_best_known(self, title: str, series_id: int | None, *, require_unique: bool = False) -> bool:
        """Whether no other series called `title` has more votes than this one,
        so that a site naming no author most likely means this one."""
        wanted = source_title_key(title)
        votes: dict[int, int] = {}
        # Relevance lists equal titles by name, which can push a famous one off
        # the page. Ordered by rating, that one is near the top.
        for order in ({}, {"orderby": "rating"}):
            data = await self._request("POST", "/series/search", json={
                "search": title, "perpage": SEARCH_PAGE_SIZE, "filter_types": _SECONDARY_TYPES, **order,
            })
            for item in data.get("results") or []:
                record = item["record"]
                names = (_without_aside(record.get("title") or ""), _without_aside(item.get("hit_title") or ""))
                if wanted in {source_title_key(name) for name in names}:
                    votes[int(record["series_id"])] = int(record.get("rating_votes") or 0)
        ours = votes.pop(series_id, -1) if series_id is not None else -1
        if require_unique:
            return ours >= 0 and not votes
        return all(theirs < ours for theirs in votes.values())

    async def get_series(self, provider_id: str) -> SeriesMetadata | None:
        try:
            record = await self._request("GET", f"/series/{provider_id}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None
            raise
        return self._to_metadata(record)

    async def get_related(self, series_id: int) -> tuple[list[dict], list[dict]]:
        """Raw `related_series` and `recommendations` of a series record."""
        record = await self._request("GET", f"/series/{series_id}")
        return record.get("related_series") or [], record.get("recommendations") or []

    async def get_release_data(self, series_id: int) -> ReleaseData:
        """Recent releases for the series (newest first, page size is a fixed
        40 server-side). Cached: the monitor loop calls this every cycle."""
        cached = self._release_cache.get(series_id)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        data = ReleaseData()
        for page in range(1, RELEASE_PAGES + 1):
            payload = await self._request(
                "POST", "/releases/search",
                json={"search": str(series_id), "search_type": "series", "page": page},
            )
            results = payload.get("results") or []
            for item in results:
                record = item.get("record") or {}
                numbers = parse_number_token(record.get("chapter"))
                released_at = _parse_date(record.get("release_date"))
                volumes = parse_number_token(record.get("volume"))
                volume = int(volumes[0]) if len(volumes) == 1 and volumes[0] >= 1 else None
                for number in numbers:
                    if number <= 0:
                        continue
                    prev = data.chapters.get(number)
                    if prev is None or (released_at and released_at < prev):
                        data.chapters[number] = released_at  # earliest release wins
                    if volume is not None:
                        data.volume_anchors.setdefault(number, volume)
            if len(results) < 40 or page * 40 >= int(payload.get("total_hits") or 0):
                break
        self._release_cache[series_id] = (time.monotonic() + RELEASE_CACHE_TTL, data)
        return data


def _parse_date(raw: str | None) -> datetime | None:
    try:
        return datetime.strptime(raw or "", "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


provider = MangaUpdatesProvider()
