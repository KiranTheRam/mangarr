"""MangaFire JSON API source.

The public site is a JavaScript application, but its reader uses a compact
JSON API for title search, chapter lists, and page URLs.  Using that API is
both less brittle and substantially cheaper than scraping rendered HTML.
Every API call is signed, and its answer decrypted, by the site's own request
script (see ``_mangafire_vrf``).
"""

import re
from math import floor, isclose
from urllib.parse import urljoin

import httpx

from .. import USER_AGENT
from ..util import RateLimiter, rl_request
from ._mangafire_vrf import MangaFireSigner, SignedRequest
from .base import DirectSource, SourceChapter, SourceSeries
from .routing import route_for, source_client

BASE_URL = "https://mangafire.to"
API_URL = f"{BASE_URL}/api/v2"
CHAPTERS_PER_PAGE = 200  # the most the API allows

_limiter = RateLimiter(rate=2, per_seconds=1)
_image_limiter = RateLimiter(rate=5, per_seconds=1)
_UPLOAD_TAG = re.compile(r"^\([^()]{1,30}\)$")
_VOLUME_RELEASE = re.compile(r"^\s*vol(?:ume)?\.?\s*\d+\b", re.IGNORECASE)
_TITLE_NUMBER = re.compile(
    r"^\s*(?:class|chapter|ch\.?|#)\s*(\d+(?:\.\d+)?)\b", re.IGNORECASE
)


def canonical_chapter_number(api_number: float, title: str) -> float:
    """Repair MangaFire's narrow official-volume positional-number defect.

    Some official imports number a volume's entries by position, as hundredths
    after the last chapter before it: 0.01, 0.02 … for "Class 2", "Class 3" …,
    or 97.01 for "Class 98". The visible title then carries the real number,
    which is the position counted from either end of that gap. Do not generally
    trust title-leading numbers: combined chapters such as API chapter 105
    named "Chapter 104-105" must keep the API's canonical 105, and 60.5 named
    "Chapter 60: Bonus" is a real extra.
    """
    match = _TITLE_NUMBER.match(title)
    if not match:
        return api_number
    title_number = float(match.group(1))
    if api_number == 0 and title_number == 1:
        return title_number  # the first entry of a positional volume 1
    base = floor(api_number)
    position = round((api_number - base) * 100)
    if (
        position
        and isclose(api_number - base, position / 100, abs_tol=1e-6)
        and title_number in (base + position, base + position + 1)
    ):
        return title_number
    return api_number


def _token_rejected(response: httpx.Response) -> bool:
    if response.status_code != 403:
        return False
    try:
        message = str(response.json().get("message") or "")
    except (ValueError, AttributeError):
        return False
    return "token" in message.lower()


class MangaFireSource(DirectSource):
    name = "mangafire"
    image_limiter = _image_limiter

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        signer: MangaFireSigner | None = None,
    ) -> None:
        self._signer = signer or MangaFireSigner(BASE_URL)
        self._signer_route = (False, "")
        self._client = client
        self._headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{BASE_URL}/",
        }

    async def _get(self, path: str, params: dict | None = None) -> dict:
        route = route_for(self.name)
        key = (True, route.proxy_url) if route and route.all_requests else (False, "")
        if key != self._signer_route:
            # Keep only the current cache. In-flight calls hold their own signer,
            # so changing route neither invalidates them nor reuses old keys.
            self._signer = MangaFireSigner(BASE_URL)
            self._signer_route = key
        signer = self._signer
        async with source_client(self.name, self._headers, self._client) as client:
            request, response = await self._signed_get(client, signer, path, params)
            if _token_rejected(response):
                signer.invalidate()
                request, response = await self._signed_get(client, signer, path, params)
            response.raise_for_status()
            return await signer.decode(request, response)

    async def _signed_get(
        self, client: httpx.AsyncClient, signer: MangaFireSigner,
        path: str, params: dict | None,
    ) -> tuple[SignedRequest, httpx.Response]:
        request = await signer.sign(client, f"{API_URL}{path}", params)
        return request, await rl_request(client, "GET", request.url, limiter=_limiter)

    def image_headers(self) -> dict:
        return {"Referer": f"{BASE_URL}/"}

    async def search_series(self, query: str) -> list[SourceSeries]:
        data = await self._get("/titles", params={"keyword": query, "limit": 10})
        results: list[SourceSeries] = []
        for item in (data.get("data") or [])[:10]:
            title_id = str(item.get("id") or "").strip()
            title = str(item.get("title") or "").strip()
            if not title_id or not title:
                continue
            raw_url = str(item.get("url") or f"/title/{title_id}-{item.get('slug', '')}")
            results.append(
                SourceSeries(
                    source_name=self.name,
                    external_id=title_id,
                    title=title,
                    url=urljoin(BASE_URL, raw_url),
                )
            )
        return results

    async def get_series_details(self, external_id: str) -> SourceSeries:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", external_id):
            raise ValueError("Invalid MangaFire series ID")
        item = (await self._get(f"/titles/{external_id}")).get("data") or {}
        authors = [
            name for key in ("authors", "artists") for credit in item.get(key) or []
            if isinstance(credit, dict) and (name := credit.get("name"))
        ]
        return SourceSeries(self.name, external_id, item.get("title") or "",
                            authors="\n".join(dict.fromkeys(authors)))

    async def list_chapters(self, external_id: str) -> list[SourceChapter]:
        items: list[dict] = []
        page = 1
        while True:
            data = await self._get(
                f"/titles/{external_id}/chapters",
                params={"language": "en", "page": page, "limit": CHAPTERS_PER_PAGE},
            )
            items.extend(data.get("data") or [])
            if not (data.get("meta") or {}).get("has_more"):
                break
            page += 1
        # A chapter can have several copies. Prefer the official edition, then
        # the API's own order.
        items.sort(key=lambda item: item.get("type") != "official")
        chapters: dict[float, SourceChapter] = {}
        for item in items:
            if item.get("language") != "en":
                continue
            try:
                number = float(item.get("number"))
            except (TypeError, ValueError):
                continue
            chapter_id = str(item.get("id") or "").strip()
            if not chapter_id:
                continue
            raw_title = str(item.get("name") or "").strip()
            # MangaFire occasionally mixes a complete official volume
            # into its chapter feed (Vinland Saga exposed "Volume 14" as
            # chapter 0, yielding a 401-page Ch. 0000 catch-all). Volume
            # packs belong to torrent/volume import, never direct chapter
            # monitoring.
            if _VOLUME_RELEASE.match(raw_title):
                continue
            # Some official-volume imports expose positional API numbers
            # such as 0.01/97.01 while their names say "Class 2"/"Class
            # 98".  The explicit display number is the canonical chapter;
            # accepting the positional value would create hundreds of
            # fake decimal specials.
            number = canonical_chapter_number(number, raw_title)
            if number in chapters:
                # Deduplicate only after every entry is in canonical
                # chapter-number space.
                continue
            title = "" if _UPLOAD_TAG.fullmatch(raw_title) else raw_title
            chapters[number] = SourceChapter(
                source_name=self.name,
                external_id=chapter_id,
                number=number,
                title=title,
                language="en",
                url=f"{BASE_URL}/title/{external_id}/chapter/{chapter_id}",
            )
        return sorted(chapters.values(), key=lambda chapter: chapter.number)

    async def get_pages(self, chapter_external_id: str) -> list[str]:
        data = await self._get(f"/chapters/{chapter_external_id}")
        chapter = data.get("data") or {}
        return [
            str(page["url"])
            for page in (chapter.get("pages") or {}).get("items") or []
            if isinstance(page, dict) and page.get("url")
        ]


source = MangaFireSource()
