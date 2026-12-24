"""Atsumaru (atsu.moe) source.

Atsumaru is a React app over plain JSON endpoints: a Typesense collection for
title search, ``/api/manga/info`` for the full chapter list, and
``/api/read/chapter`` for page images served from ``cdn.atsu.moe``.

A title usually carries several scanlation groups, each publishing its own
copy of a chapter. The site ranks those groups by community score
(``/api/manga/page``); every copy with pages is listed, best-ranked group
first, and the series' group preferences pick one. Search also indexes web
novels, whose chapters have no images, so only comics are returned.

Pages are WebP for older uploads and AVIF for recent ones; both are kept as
served (Kavita and Komga read them directly).
"""

import re
from math import isfinite
from urllib.parse import urljoin

import httpx

from .. import USER_AGENT
from ..util import RateLimiter, rl_request
from .base import DirectSource, SourceChapter, SourceSeries, SourceVolume, is_volume_release

SITE_URL = "https://atsu.moe"
CDN_URL = "https://cdn.atsu.moe"

_limiter = RateLimiter(rate=2, per_seconds=1)
_image_limiter = RateLimiter(rate=5, per_seconds=1)
# "Chapter 12" / "Episode 12" / "# 12" carry no title of their own
_GENERIC_TITLE = re.compile(r"^\s*(?:chapter|episode|ch\.?|ep\.?|#)?\s*\d+(?:\.\d+)?\s*$", re.I)
_SEASON_TITLE = re.compile(
    r"^\s*(?:chapter|episode|ch\.?|ep\.?)?\s*(\d+(?:\.\d+)?)\s+"
    r"(?:season|s)\s*(\d+)\s*$",
    re.IGNORECASE,
)
_VOLUME_TITLE = re.compile(r"^\s*v(?:ol(?:ume)?)?\.?\s*#?(\d+)\b", re.I)
_CHAPTER_TITLE = re.compile(r"\b(?:chapter|ch\.?|episode|ep\.?)\s*#?(\d+(?:\.\d+)?)\b", re.I)
_EXTRA = re.compile(r"\b(?:extras?|bonus|omake|afterword|special)\b", re.I)
_RANGE = re.compile(r"\s*(?:[-–—&,+]|to)\s*\d", re.I)


def _book_label(title: str) -> int | None:
    """Recognize a book prefix, including ambiguous subtitled uploads."""
    match = _VOLUME_TITLE.match(title)
    if not match:
        return None
    chapter = _CHAPTER_TITLE.search(title)
    if chapter and not _RANGE.match(title, chapter.end()):
        return None
    # Whole-number volumes only. Never truncate a fractional book into
    # the previous one, even when the provider index is an integer.
    if re.match(r"\.\d", title[match.end():]):
        return 0
    return int(match[1])


def _numbered_extra(title: str, number: float) -> bool:
    # "Volume 3 Extras" at chapter 13.1 is a real release. An afterword
    # using only the book's integer index has no distinct chapter identity.
    return not number.is_integer() and bool(_EXTRA.search(title))


class AtsumaruSource(DirectSource):
    name = "atsumaru"
    image_limiter = _image_limiter

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
                "Referer": f"{SITE_URL}/",
            },
            timeout=60,
            trust_env=False,
            follow_redirects=True,
        )

    def image_headers(self) -> dict:
        return {"Referer": f"{SITE_URL}/"}

    async def _get(self, path: str, params: dict | None = None) -> dict:
        response = await rl_request(
            self._client, "GET", f"{SITE_URL}{path}", limiter=_limiter, params=params
        )
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if response.status_code == 403:
                # The site turns away anything that says it is Mangarr. That is
                # its choice, so it is reported and not worked around.
                exc.public_reason = "refuses requests from Mangarr (HTTP 403)"
            raise
        return response.json()

    async def search_series(self, query: str) -> list[SourceSeries]:
        if not query.strip():
            return []
        data = await self._get(
            "/collections/manga/documents/search",
            params={
                "q": query,
                "query_by": "title,englishTitle,otherNames",
                "per_page": 20,
            },
        )
        results: list[SourceSeries] = []
        for hit in data.get("hits") or []:
            doc = hit.get("document") or {}
            manga_id = str(doc.get("id") or "").strip()
            title = str(doc.get("title") or "").strip()
            # novels share the index but have no page images
            if not manga_id or not title or doc.get("hidden") or doc.get("medium") != "Comic":
                continue
            alt_titles = [
                name
                for name in [doc.get("englishTitle"), *(doc.get("otherNames") or [])]
                if isinstance(name, str) and name.strip() and name.strip() != title
            ]
            results.append(
                SourceSeries(
                    source_name=self.name,
                    external_id=manga_id,
                    title=title,
                    alt_titles=list(dict.fromkeys(alt_titles)),
                    authors="\n".join(name for name in doc.get("authors") or [] if isinstance(name, str)),
                    description=doc.get("synopsis") or "",
                    url=f"{SITE_URL}/manga/{manga_id}",
                )
            )
        return results

    async def _groups(self, manga_id: str) -> dict[str, tuple[int, str]]:
        """scanlation group id → (rank, name); rank 0 is the community's
        preferred group."""
        page = (await self._get("/api/manga/page", params={"id": manga_id})).get("mangaPage") or {}
        groups = [g for g in page.get("scanlators") or [] if isinstance(g, dict) and g.get("id")]
        # stable sort keeps the site's own order between equally scored groups
        groups.sort(key=lambda g: -(g.get("score") or 0))
        return {
            g["id"]: (rank, str(g.get("name") or "").strip())
            for rank, g in enumerate(groups)
        }

    async def list_chapters(self, external_id: str) -> list[SourceChapter]:
        return [r for r in await self.list_releases(external_id) if isinstance(r, SourceChapter)]

    async def list_releases(self, external_id: str) -> list[SourceChapter | SourceVolume]:
        groups = await self._groups(external_id)
        info = await self._get("/api/manga/info", params={"mangaId": external_id})
        copies: list[tuple[float, int, int, dict]] = []
        volumes = []
        for index, item in enumerate(info.get("chapters") or []):
            if not isinstance(item, dict) or not item.get("id") or not item.get("pageCount"):
                continue
            try:
                number = float(item["number"])
                pages = int(item["pageCount"])
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if pages <= 0 or not isfinite(number):
                continue
            title = str(item.get("title") or "")
            volume = _book_label(title)
            if volume is not None and not _numbered_extra(title, number):
                # A bare book label is positive evidence. Ambiguous subtitles,
                # conflicting numbers and chapter ranges cannot prove coverage.
                if volume > 0 and volume == number and is_volume_release(title):
                    volumes.append(SourceVolume(
                        self.name, f"{external_id}|{item['id']}", volume, pages,
                        group=groups.get(item.get("scanId"), (0, ""))[1],
                        url=f"{SITE_URL}/read/{external_id}/{item['id']}",
                    ))
                continue
            if _VOLUME_TITLE.match(title) and (explicit := _CHAPTER_TITLE.search(title)):
                if _RANGE.match(title, explicit.end()):
                    continue
                number = float(explicit[1])
            group_rank = groups.get(item.get("scanId"), (len(groups), ""))[0]
            copies.append((number, group_rank, index, item))

        # Some mirrors expose both season-local copies ("Chapter 0 S2") and
        # an otherwise-identical zero-based overall run. Normalize both to
        # Mangarr's one-based overall chapter space before group selection.
        season_numbers: dict[int, set[float]] = {}
        for _, _, _, item in copies:
            match = _SEASON_TITLE.match(str(item.get("title") or ""))
            if match:
                season_numbers.setdefault(int(match.group(2)), set()).add(float(match.group(1)))
        offsets: dict[int, float] = {}
        if len(season_numbers) > 1:
            next_overall = 1.0
            for season, numbers in sorted(season_numbers.items()):
                first = min(numbers)
                offsets[season] = next_overall - first
                next_overall = max(numbers) + offsets[season] + 1
        unseasoned = {
            number for number, _, _, item in copies
            if _SEASON_TITLE.match(str(item.get("title") or "")) is None
        }
        season_count = sum(len(numbers) for numbers in season_numbers.values())
        shift_overall = bool(
            offsets and unseasoned and 0.0 in unseasoned
            and len(unseasoned) == season_count
            and max(unseasoned) == season_count - 1
        )
        normalized: list[tuple[float, int, int, dict]] = []
        for number, rank, index, item in copies:
            match = _SEASON_TITLE.match(str(item.get("title") or ""))
            if match and offsets:
                number = float(match.group(1)) + offsets[int(match.group(2))]
            elif shift_overall:
                number += 1
            normalized.append((number, rank, index, item))
        copies = normalized

        # every group's copy, best-ranked first within each chapter number
        copies.sort(key=lambda copy: copy[:3])
        chapters = []
        for number, _, _, item in copies:
            title = str(item.get("title") or "").strip()
            if _SEASON_TITLE.match(title):
                title = ""
            chapters.append(
                SourceChapter(
                    source_name=self.name,
                    # the reader endpoint needs both ids
                    external_id=f"{external_id}|{item['id']}",
                    number=number,
                    title="" if _GENERIC_TITLE.match(title) else title,
                    url=f"{SITE_URL}/read/{external_id}/{item['id']}",
                    group=groups.get(item.get("scanId"), (0, ""))[1],
                )
            )
        group_ranks = {name: rank for rank, name in groups.values()}
        volumes.sort(key=lambda v: (v.number, group_ranks.get(v.group, len(groups))))
        return [*chapters, *volumes]

    async def get_pages(self, chapter_external_id: str) -> list[str]:
        return self._page_urls(await self._read_chapter(chapter_external_id))

    async def get_pages_for_chapter(self, external_id: str, number: float) -> list[str]:
        # Listings cannot protect downloads queued before an adapter update,
        # or an upload whose label changed after it was queued. Check the
        # reader response before fetching any images or writing a chapter CBZ.
        chapter = await self._read_chapter(external_id)
        title = str(chapter.get("title") or "")
        if _book_label(title) is not None and not _numbered_extra(title, float(number)):
            raise ValueError(
                f"Atsumaru returned a whole volume for chapter {number:g}; "
                "a volume number is not a chapter number"
            )
        if _VOLUME_TITLE.match(title) and (explicit := _CHAPTER_TITLE.search(title)):
            if _RANGE.match(title, explicit.end()) or float(explicit[1]) != number:
                raise ValueError("Atsumaru chapter label changed after selection")
        return self._page_urls(chapter)

    async def get_pages_for_volume(self, external_id: str, volume: int) -> list[str]:
        chapter = await self._read_chapter(external_id)
        title = str(chapter.get("title") or "")
        if (not is_volume_release(title) or _book_label(title) != volume
                or chapter.get("number") not in (volume, str(volume))
                or str(chapter.get("id")) != external_id.partition("|")[2]):
            raise ValueError("Atsumaru volume identity changed after selection")
        return self._page_urls(chapter)

    async def _read_chapter(self, chapter_external_id: str) -> dict:
        manga_id, _, chapter_id = chapter_external_id.partition("|")
        data = await self._get(
            "/api/read/chapter", params={"mangaId": manga_id, "chapterId": chapter_id}
        )
        return data.get("readChapter") or {}

    @staticmethod
    def _page_urls(chapter: dict) -> list[str]:
        # CDN filenames are often randomized. Only the reader's numeric
        # sequence is authoritative. Don't silently compact a broken run.
        pages: dict[int, str] = {}
        for page in chapter.get("pages") or []:
            if not isinstance(page, dict) or not page.get("image"):
                continue
            raw = str(page.get("number"))
            if not raw.isdecimal() or int(raw) in pages:
                raise ValueError("Invalid or duplicate Atsumaru page number")
            pages[int(raw)] = urljoin(f"{CDN_URL}/", page["image"])
        if not pages:
            return []
        first = min(pages)
        if first not in (0, 1) or max(pages) - first + 1 != len(pages):
            raise ValueError("Incomplete Atsumaru page sequence")
        return [pages[i] for i in sorted(pages)]

    # download_page inherited: rate-limited image fetch with back-off + Referer


source = AtsumaruSource()
