"""WeebCentral scraper.

The site is HTMX-driven: search and chapter lists are fetched as HTML
fragments from dedicated endpoints, which makes scraping fairly stable.
"""

import re

import httpx
from bs4 import BeautifulSoup

from ..util import RateLimiter, parse_chapter_number, rl_request
from .base import DirectSource, SourceChapter, SourceSeries
from .routing import source_client

BASE_URL = "https://weebcentral.com"
SERIES_URL_RE = re.compile(r"/series/([A-Z0-9]+)")
CHAPTER_URL_RE = re.compile(r"/chapters/([A-Z0-9]+)")
SEASON_CHAPTER_RE = re.compile(
    r"\b(?:season|s)\s*(\d+)\s*[-:–—]?\s*(?:chapter|ch)\.?\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)

_limiter = RateLimiter(rate=1, per_seconds=1)
_image_limiter = RateLimiter(rate=5, per_seconds=1)


class WeebCentralSource(DirectSource):
    name = "weebcentral"
    image_limiter = _image_limiter

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client
        self._headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": f"{BASE_URL}/",
        }

    def image_headers(self) -> dict:
        return {"Referer": f"{BASE_URL}/"}

    async def _get_html(self, url: str, params: dict | None = None) -> BeautifulSoup:
        async with source_client(self.name, self._headers, self._client) as client:
            resp = await rl_request(client, "GET", url, limiter=_limiter, params=params)
            resp.raise_for_status()
        return BeautifulSoup(resp.text, "lxml")

    async def search_series(self, query: str) -> list[SourceSeries]:
        soup = await self._get_html(
            f"{BASE_URL}/search/data",
            params={
                "text": query,
                "limit": 10,
                "offset": 0,
                "sort": "Best Match",
                "order": "Descending",
                "official": "Any",
                "display_mode": "Full Display",
            },
        )
        results = []
        seen: set[str] = set()
        for link in soup.find_all("a", href=SERIES_URL_RE):
            href = link.get("href", "")
            m = SERIES_URL_RE.search(href)
            if not m or m.group(1) in seen:
                continue
            # cover img alt ("<Title> cover") is cleaner than link text, which
            # can include badge ribbons like "Official"
            img = link.find("img")
            title = (img.get("alt", "") if img else "").removesuffix(" cover").strip()
            if not title:
                title = link.get_text(strip=True)
            if not title:
                continue
            seen.add(m.group(1))
            results.append(
                SourceSeries(
                    source_name=self.name,
                    external_id=m.group(1),
                    title=title,
                    url=href if href.startswith("http") else f"{BASE_URL}{href}",
                )
            )
        return results

    async def get_series_details(self, external_id: str) -> SourceSeries:
        if not re.fullmatch(r"[A-Z0-9]+", external_id):
            raise ValueError("Invalid WeebCentral series ID")
        url = f"{BASE_URL}/series/{external_id}"
        soup = await self._get_html(url)
        authors = [
            link.get_text(" ", strip=True) for label in soup.select("li > strong")
            if label.get_text(strip=True).lower().startswith(("author", "artist"))
            for link in label.parent.select("a")
        ]
        title = soup.select_one("h1")
        return SourceSeries(self.name, external_id, title.get_text(strip=True) if title else "",
                            url=url, authors="\n".join(authors))

    @staticmethod
    def _chapter_label(link) -> str:
        """The chapter title lives in a leaf <span> inside the link; the link
        also holds a "Last Read" span and a <time> whose date digits would
        otherwise confuse chapter-number parsing."""
        for span in link.find_all("span"):
            if not span.find("span") and any(c.isdigit() for c in span.get_text()):
                return span.get_text(" ", strip=True)
        return link.get_text(" ", strip=True)

    async def list_chapters(self, external_id: str) -> list[SourceChapter]:
        soup = await self._get_html(f"{BASE_URL}/series/{external_id}/full-chapter-list")
        rows: list[tuple[str, str, float, tuple[int, float] | None]] = []
        season_numbers: dict[int, set[float]] = {}
        for link in soup.find_all("a", href=CHAPTER_URL_RE):
            match = CHAPTER_URL_RE.search(link.get("href", ""))
            if not match:
                continue
            text = self._chapter_label(link)
            number = parse_chapter_number(text)
            if number is None:
                continue
            season_match = SEASON_CHAPTER_RE.search(text)
            season = None
            if season_match:
                season = (int(season_match.group(1)), float(season_match.group(2)))
                season_numbers.setdefault(season[0], set()).add(season[1])
            rows.append((match.group(1), text, number, season))

        offsets: dict[int, float] = {}
        if len(season_numbers) > 1:
            next_overall = 1.0
            for season, numbers in sorted(season_numbers.items()):
                first = min(numbers)
                offsets[season] = next_overall - first
                next_overall = max(numbers) + offsets[season] + 1

        chapters: dict[float, SourceChapter] = {}
        for chapter_id, text, number, season in rows:
            if season is not None and offsets:
                number = season[1] + offsets[season[0]]
            if number not in chapters:
                chapters[number] = SourceChapter(
                    source_name=self.name,
                    external_id=chapter_id,
                    number=number,
                    url=f"{BASE_URL}/chapters/{chapter_id}",
                )
        return sorted(chapters.values(), key=lambda c: c.number)

    async def get_pages(self, chapter_external_id: str) -> list[str]:
        soup = await self._get_html(
            f"{BASE_URL}/chapters/{chapter_external_id}/images",
            params={"is_prev": "False", "reading_style": "long_strip"},
        )
        urls = []
        for img in soup.find_all("img"):
            src = img.get("src") or img.get("data-src") or ""
            if src.startswith("http"):
                urls.append(src)
        return urls

    # download_page is inherited: rate-limited (image_limiter) with back-off,
    # sending the Referer from image_headers().


source = WeebCentralSource()
