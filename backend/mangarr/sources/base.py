import re
from abc import ABC, abstractmethod
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime

import httpx

from ..util import RateLimiter, rl_request


# True in scheduled passes, where a source that is costly to ask may answer from
# a recent copy. Anything the user starts gets a live answer.
background_check: ContextVar[bool] = ContextVar("background_check", default=False)


def is_volume_release(title: str) -> bool:
    """A standalone volume label is not a chapter, even in a chapter feed."""
    return bool(re.fullmatch(
        r"\s*v(?:ol(?:ume)?)?\.?\s*#?\d+(?:\.\d+)?"
        r"(?:\s*[:–-]?\s*\(?(?:full volume|complete|digital)\)?)?\s*",
        title, re.IGNORECASE,
    ))


@dataclass
class SourceSeries:
    source_name: str
    external_id: str
    title: str
    url: str = ""
    alt_titles: list[str] = field(default_factory=list)
    cover_url: str = ""
    description: str = ""
    authors: str = ""  # as the source writes them


@dataclass
class SourceChapter:
    source_name: str
    external_id: str  # what get_pages needs to fetch this chapter
    number: float
    volume: int | None = None
    title: str = ""
    language: str = "en"
    url: str = ""
    # scanlation group(s) behind this copy, when the source says. Sources
    # that carry several groups' copies of a chapter list every copy, in
    # their own preference order; automation.select_group_variants picks one.
    group: str = ""
    # When this release's early-access window ended, if the source says.
    public_since: datetime | None = None


@dataclass(frozen=True)
class SourceVolume:
    """An entire book. Its number never participates in chapter matching."""
    source_name: str
    external_id: str
    number: int
    page_count: int
    group: str = ""
    url: str = ""


@dataclass
class ChapterMetadata:
    """Metadata a source knows about a chapter without necessarily serving it.

    ``number`` is optional because printed tables of contents frequently list
    an "Extra" or "Bonus" by title and position but give it no canonical
    number.  Those rows are reconciled with decimal-numbered local chapters
    later, when the rest of the series provides enough context.
    """

    source_name: str
    number: float | None
    volume: int | None = None
    title: str = ""
    kind: str = "chapter"  # chapter | extra
    url: str = ""


@dataclass
class TorrentRelease:
    source_name: str
    title: str
    magnet: str
    url: str = ""
    torrent_url: str = ""
    size_bytes: int = 0
    seeders: int = 0
    leechers: int = 0
    # Resolved btih identity, including HTTP endpoints that redirect to a
    # magnet and therefore have no downloadable metadata bytes to inspect.
    info_hash: str = ""

    @property
    def identity(self) -> tuple:
        """The same for one release in two answers. Prowlarr's download links
        are encrypted anew each time, so those can't tell."""
        if self.magnet.startswith("magnet:"):
            return (self.magnet,)
        return (self.url or self.magnet, self.title, self.size_bytes)


ChapterRef = tuple[str, float]  # source chapter ID and the expected chapter number


class DirectSource(ABC):
    """A site we can search, list chapters on, and pull page images from."""

    name: str
    # Whether a refresh may link series here by title without being asked.
    auto_link: bool = True
    # Search results or series details may credit creators. Uncredited
    # candidates still need to pass the shared title ambiguity check.
    checks_authors: bool = True
    manual_search_limit: int = 20
    # Fallbacks support standalone source instances. Registry settings are
    # task-local, even though the adapter objects themselves are singletons.
    _content_proxy_enabled: bool = False
    _content_proxy_url: str = ""

    @property
    def content_proxy_enabled(self) -> bool:
        from .routing import route_for

        route = route_for(self.name)
        return route.content_enabled if route else self._content_proxy_enabled

    @content_proxy_enabled.setter
    def content_proxy_enabled(self, value: bool) -> None:
        self._content_proxy_enabled = value

    @property
    def content_proxy_url(self) -> str:
        from .routing import route_for

        route = route_for(self.name)
        return route.content_url if route else self._content_proxy_url

    @content_proxy_url.setter
    def content_proxy_url(self, value: str) -> None:
        self._content_proxy_url = value

    # per-source proactive limiter for page-image fetches (separate from the
    # HTML/API limiter so images can be pulled a bit faster). Sources override.
    image_limiter: RateLimiter | None = None

    @abstractmethod
    async def search_series(self, query: str) -> list[SourceSeries]: ...

    async def get_series_details(self, external_id: str) -> SourceSeries | None:
        """Optional series metadata supplied by a download source."""
        return None

    @abstractmethod
    async def list_chapters(self, external_id: str) -> list[SourceChapter]:
        """Chapters the source serves. May hold several copies of one chapter
        number (one per scanlation group), best first."""

    async def get_pages_for_volume(self, external_id: str, volume: int) -> list[str]:
        raise ValueError(f"{self.name} cannot verify whole volumes")

    # Catalog-only chapter lists need an explicit reader check before they
    # can be advertised as downloadable.
    requires_chapter_verification: bool = False

    async def verify_chapters(
        self, chapters: list[ChapterRef], *, max_checks: int | None = 60,
    ) -> set[ChapterRef]:
        """Return the chapters that can be offered as direct releases."""
        return set(chapters)

    @abstractmethod
    async def get_pages(self, chapter_external_id: str) -> list[str]:
        """Returns ordered page image URLs."""

    async def get_pages_for_chapter(self, external_id: str, number: float) -> list[str]:
        """Fetch pages for a known chapter, with identity checks where supported."""
        return await self.get_pages(external_id)

    def image_headers(self) -> dict:
        """Extra headers image CDNs need (e.g. a Referer). Override per source."""
        return {}

    async def download_page(self, client: httpx.AsyncClient, url: str) -> bytes:
        """Fetch one page image — rate-limited, with reactive back-off on 429
        and retry on transient errors (shared by all sources)."""
        resp = await rl_request(
            client, "GET", url, limiter=self.image_limiter, headers=self.image_headers()
        )
        resp.raise_for_status()
        return resp.content

    async def get_volume_map(self, external_id: str) -> dict[float, int]:
        """chapter number → volume number, for sources that know volume
        assignments even for chapters they can't serve. Optional."""
        return {}

    async def get_chapter_metadata(self, external_id: str) -> list[ChapterMetadata]:
        """Optional title/volume metadata for chapters this source cannot
        necessarily serve.  Kept separate from ``list_chapters`` so an
        official catalogue or Wikipedia never appears as a download source.
        """
        return []


class TorrentIndexer(ABC):
    name: str
    # Set when every word of a query must match and an answer shorter than
    # this holds every match: a longer version of that query finds nothing new.
    full_page: int | None = None
    # Set when release names are always in Latin script.
    latin_titles: bool = False

    @abstractmethod
    async def search(self, query: str) -> list[TorrentRelease]: ...

    async def get_torrent_metadata(self, release: TorrentRelease) -> bytes:
        """Fetch a small .torrent file for coverage inspection, if offered."""
        return b""


async def list_releases(source: DirectSource, external_id: str) -> list[SourceChapter | SourceVolume]:
    """Fetch a mixed catalog once, retaining the chapter-only adapter contract."""
    listing = getattr(source, "list_releases", None) or source.list_chapters
    return await listing(external_id)
