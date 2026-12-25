"""Suwayomi-Server as a set of direct sources.

Suwayomi runs Tachiyomi/Mihon extensions. Each extension source the user picks
becomes its own Mangarr source named ``suwayomi:<source id>``, so priority,
blocking, failure cooldowns and upgrades work per site, as for built-in ones.

Three properties of the server shape this adapter:

* Its manga and chapter ids are local database ids. A rebuilt server hands
  the same number to another series, so links and downloads store the site's
  own URLs and are resolved to ids when used.
* ``chapterNumber`` is a guess from the chapter name ("Group 2 Chapter 384"
  becomes 2), so numbers are read from the name here and dropped if unclear.
* Pages are addressed by the chapter's position in the list, which a refresh
  can shift. Every page is checked against the chapter it was requested for.

Pages are read straight through the server. Its own download queue is not
used: that would leave a second copy of every chapter on the server's disk.
"""

import asyncio
import json
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from math import isclose, isfinite
from urllib.parse import urljoin, urlsplit

import httpx

from .. import USER_AGENT
from ..config import config
from ..util import RateLimiter
from .base import DirectSource, SourceChapter, SourceSeries, background_check, is_volume_release

PREFIX = "suwayomi:"
LOCAL_SOURCE_ID = "0"
AUTH_MODES = ("none", "basic", "ui_login")
MAX_SOURCES = 50
# The oldest release with the queries used here, and the oldest without known
# security problems (the connection test only warns about that one).
MIN_VERSION = (2, 4, 2366)
SAFE_VERSION = (2, 4, 2373)
# Every list refresh makes Suwayomi scrape the site. Scheduled passes reuse
# its stored list for this long; anything the user starts asks the site.
BACKGROUND_REFRESH_SECONDS = 6 * 3600
# FlareSolverr gets 60 seconds by default and Suwayomi waits up to 10 more
# for it. Giving up sooner would hide what went wrong.
GRAPHQL_TIMEOUT = 90.0
CONNECT_TIMEOUT = 5.0
MAX_RESPONSE_BYTES = 32 * 1024 * 1024

ABOUT = "query { aboutServer { name version } }"
SOURCES = "query { sources { nodes { id name displayName lang contentWarning } } }"
LOGIN = """mutation ($username: String!, $password: String!) {
  login(input: { username: $username, password: $password }) { accessToken }
}"""
SEARCH = """mutation ($source: LongString!, $query: String) {
  fetchSourceManga(input: { source: $source, type: SEARCH, query: $query, page: 1 }) {
    mangas { title url realUrl }
  }
}"""
POPULAR = """mutation ($source: LongString!) {
  fetchSourceManga(input: { source: $source, type: POPULAR, page: 1 }) {
    mangas { title url realUrl }
  }
}"""
FETCH_MANGA = """mutation ($manga: Int!) {
  fetchMangaAndChapters(input: { id: $manga, fetchManga: true, fetchChapters: false }) {
    manga { title realUrl description author artist }
  }
}"""
FIND_MANGA = """query ($source: LongString!, $url: String!) {
  mangas(condition: { sourceId: $source, url: $url }) { nodes { id chaptersLastFetchedAt } }
}"""
_CHAPTER_FIELDS = "id url realUrl name chapterNumber scanlator sourceOrder"
FETCH_CHAPTERS = f"""mutation ($manga: Int!) {{
  fetchMangaAndChapters(input: {{ id: $manga, fetchManga: false, fetchChapters: true }}) {{
    chapters {{ {_CHAPTER_FIELDS} }}
  }}
}}"""
STORED_CHAPTERS = f"""query ($manga: Int!) {{
  chapters(condition: {{ mangaId: $manga }}) {{ nodes {{ {_CHAPTER_FIELDS} }} }}
}}"""
FIND_CHAPTER = f"""query ($manga: Int!, $url: String!) {{
  chapters(condition: {{ mangaId: $manga, url: $url }}) {{ nodes {{ {_CHAPTER_FIELDS} }} }}
}}"""
CHAPTER_POSITION = """query ($chapter: Int!) {
  chapters(condition: { id: $chapter }) { nodes { url sourceOrder } }
}"""
FETCH_PAGES = """mutation ($chapter: Int!) {
  fetchChapterPages(input: { chapterId: $chapter }) { pages chapter { sourceOrder } }
}"""


class SuwayomiError(RuntimeError):
    """Suwayomi or one of its extensions failed. ``public_reason`` is fit for
    the UI: extension messages can carry signed URLs, so they are not shown."""

    public_reason = "failed in Suwayomi"

    def __init__(self, message: str, public_reason: str = "") -> None:
        super().__init__(message)
        if public_reason:
            self.public_reason = public_reason


class SuwayomiAuthError(SuwayomiError):
    public_reason = "is unavailable: Suwayomi rejected the login"


class SuwayomiBlocked(SuwayomiError):
    """The site sits behind Cloudflare's browser check. Only a change in
    Suwayomi helps, so trying again soon is pointless."""

    public_reason = "is blocked by Cloudflare and needs FlareSolverr set up in Suwayomi"


class SuwayomiUnavailable(SuwayomiError, ConnectionError):
    """Worth trying again soon (see util.is_transient_error)."""


class SuwayomiFlareSolverrError(SuwayomiUnavailable):
    """The site is behind Cloudflare's browser check and FlareSolverr, which is
    set up in Suwayomi, did not get past it. The site itself never answered."""

    def __init__(self, problem: str) -> None:
        super().__init__(f"the site is blocked by Cloudflare: {problem}",
                         f"is blocked by Cloudflare: {problem}")


class SuwayomiDown(SuwayomiUnavailable):
    """The server itself does not answer, so no source behind it can."""

    public_reason = "is unavailable: Suwayomi could not be reached"


class SuwayomiNotStarted(SuwayomiDown):
    """Nothing answers at the default address: the optional container was not
    started. The user may have chosen that, so it is no failure to report."""

    not_a_failure = True


_HTTP_STATUS = re.compile(r"\bHTTP(?: error)?\s*:?\s*(\d{3})\b", re.I)
_TIMEOUT = re.compile(r"time[d ]*\s*out|timeout|unable to resolve host|failed to connect|connection reset", re.I)


# FlareSolverr reports its own failures, timeouts included, as HTTP 500, which
# reads like an answer from the site. In the stack trace, these names of
# Suwayomi's functions appear only if FlareSolverr was asked and failed.
_FLARESOLVERR_TRACE = re.compile(r"resolveWithFlareSolver|CloudflareBypassException")
# Page requests fail with the message alone. Suwayomi wraps only FlareSolverr's
# status this way; a site's own is not passed on.
_FLARESOLVERR_PAGE = re.compile(
    r"CloudflareBypassException|network\.HttpException: HTTP error|failed to connect to flaresolverr", re.I)
_NO_CONNECTION = re.compile(r"failed to connect|ConnectException|UnknownHostException|NoRouteToHostException", re.I)


def _flaresolverr_error(text: str) -> SuwayomiFlareSolverrError:
    # only the exceptions: any stack frame may be in a class like AsyncTimeout
    text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("at "))
    if _NO_CONNECTION.search(text):
        return SuwayomiFlareSolverrError("Suwayomi could not reach FlareSolverr")
    if "CloudflareBypassException" not in text and not _HTTP_STATUS.search(text) and _TIMEOUT.search(text):
        return SuwayomiFlareSolverrError("FlareSolverr took too long to answer")
    return SuwayomiFlareSolverrError("FlareSolverr failed or timed out trying to get past it")


def _extension_error(message: str, trace: str = "") -> SuwayomiError:
    if _FLARESOLVERR_TRACE.search(trace):
        return _flaresolverr_error(trace)
    if "cloudflare" in message.lower():
        return SuwayomiBlocked("the site is blocked by Cloudflare")
    # Expose only fixed diagnostics. The full extension message can contain
    # sensitive URLs and request data.
    if "android.content.res.Resources.getConfiguration()" in message:
        return SuwayomiError("Android resources unavailable",
                             "needs Android resources unavailable in Suwayomi. Check for server and extension updates")
    if "couldn't read the site's key" in message.lower():
        return SuwayomiError("extension could not read site key",
                             "could not read the site key in Suwayomi. Retry later or check for extension updates")
    status = _HTTP_STATUS.search(message)
    if status:
        code = int(status[1])
        kind = SuwayomiUnavailable if code in (408, 429) or code >= 500 else SuwayomiError
        return kind(f"the site answered with HTTP {code}", f"answered Suwayomi with HTTP {code}")
    if _TIMEOUT.search(message):
        return SuwayomiUnavailable("the site could not be reached",
                                   "could not be reached by Suwayomi")
    return SuwayomiError("the extension failed; see Suwayomi's log",
                         "failed in its Suwayomi extension")


def validate_url(url: str) -> None:
    try:
        parsed = urlsplit(url)
        valid = (
            url == url.strip() and parsed.scheme in {"http", "https"} and bool(parsed.hostname)
            and parsed.port != 0 and not parsed.username and not parsed.password
            and not parsed.query and not parsed.fragment
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Suwayomi URL must be an http(s) address without credentials or a query")


@dataclass(frozen=True)
class Connection:
    url: str
    auth: str = "none"
    username: str = ""
    password: str = field(default="", repr=False)
    # The address from the environment instead of one the user saved.
    default: bool = False


def parse_version(text: str) -> tuple[int, int, int] | None:
    match = re.match(r"v?(\d+)\.(\d+)\.(\d+)", text.strip(), re.I)
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def version_warning(version: str) -> str:
    parsed = parse_version(version)
    if parsed is not None and parsed < SAFE_VERSION:
        return (f"Suwayomi {version} has known security problems; "
                f"update it to v{'.'.join(map(str, SAFE_VERSION))} or newer")
    return ""


# Extension names of the sites Mangarr already reads itself.
_BUILT_IN = {
    "mangadex": "mangadex", "mangafire": "mangafire", "mangaplus": "mangaplus",
    "mangaplusbyshueisha": "mangaplus", "weebcentral": "weebcentral", "atsumaru": "atsumaru",
    "asurascans": "asura", "toonily": "toonily", "tcbscans": "tcbscans",
    "mangafox": "fanfox", "fanfox": "fanfox", "webtoons": "webtoons", "webtoonscom": "webtoons",
}


def built_in_twin(name: str) -> str:
    return _BUILT_IN.get(re.sub(r"[^a-z0-9]", "", name.lower()), "")


def _login_rejected(response: httpx.Response) -> bool:
    # basic authentication answers 404 with a challenge instead of 401
    return response.status_code == 401 or "www-authenticate" in response.headers


class SuwayomiClient:
    """GraphQL and page requests to one server. Redirects are refused, so
    credentials only ever go to the configured address."""

    def __init__(self, connection: Connection) -> None:
        self.connection = connection
        self.base = connection.url.rstrip("/")
        self._token = ""

    def _basic(self) -> httpx.BasicAuth | None:
        c = self.connection
        return httpx.BasicAuth(c.username, c.password) if c.auth == "basic" else None

    async def _headers(self, rejected: str = "") -> dict[str, str]:
        """Bearer header for ui_login; logs in again once a token is rejected.
        Access tokens live for minutes, so refresh tokens aren't worth keeping."""
        if self.connection.auth != "ui_login":
            return {}
        if not self._token or self._token == rejected:
            body = await self._post(LOGIN, {
                "username": self.connection.username, "password": self.connection.password,
            }, {})
            token = ((body.get("data") or {}).get("login") or {}).get("accessToken")
            if not token:
                raise SuwayomiAuthError("Suwayomi rejected the username or password")
            self._token = token
        return {"Authorization": f"Bearer {self._token}"}

    async def _post(self, query: str, variables: dict, headers: dict[str, str]) -> dict:
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(GRAPHQL_TIMEOUT, connect=CONNECT_TIMEOUT), trust_env=False, follow_redirects=False,
                headers={"User-Agent": USER_AGENT}, auth=self._basic(),
            ) as client:
                response = await client.post(
                    f"{self.base}/api/graphql", json={"query": query, "variables": variables},
                    headers=headers,
                )
        except (httpx.ReadTimeout, httpx.WriteTimeout):
            raise SuwayomiUnavailable("Suwayomi timed out", "timed out in Suwayomi") from None
        except httpx.HTTPError:
            kind = SuwayomiNotStarted if self.connection.default else SuwayomiDown
            raise kind("Cannot reach Suwayomi") from None
        if _login_rejected(response):
            return {"unauthorized": True}
        if response.status_code >= 500:
            raise SuwayomiUnavailable(f"Suwayomi answered with HTTP {response.status_code}")
        if response.status_code != 200:
            raise SuwayomiError(f"Suwayomi answered with HTTP {response.status_code}; check its URL")
        if len(response.content) > MAX_RESPONSE_BYTES:
            raise SuwayomiError("Suwayomi's response is too large")
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise SuwayomiError("That address did not return a Suwayomi API response")
        return body

    @staticmethod
    def _error_text(body: dict) -> str:
        """The first error: its message, then a stack trace."""
        errors = body.get("errors") or []
        first = errors[0] if errors and isinstance(errors[0], dict) else {}
        return str(first.get("message") or "").strip() or ("error" if errors else "")

    def _error(self, body: dict) -> str:
        text = self._error_text(body)
        return text.splitlines()[0].strip() if text else ""

    def _unauthorized(self, body: dict) -> bool:
        # ui_login reports a missing or expired token as an error in a 200
        return bool(body.get("unauthorized")) or self._error(body).endswith(": Unauthorized")

    async def query(self, document: str, /, **variables) -> dict:
        headers = await self._headers()
        body = await self._post(document, variables, headers)
        if self._unauthorized(body) and self.connection.auth == "ui_login":
            headers = await self._headers(rejected=headers["Authorization"].removeprefix("Bearer "))
            body = await self._post(document, variables, headers)
        if self._unauthorized(body):
            raise SuwayomiAuthError("Suwayomi rejected the login")
        # a failed refresh returns the stored chapters next to its error;
        # those are not an answer from the site
        if message := self._error(body):
            raise _extension_error(message, self._error_text(body))
        data = body.get("data")
        if not isinstance(data, dict):
            raise SuwayomiError("Suwayomi returned an unexpected response")
        return data

    async def get_image(self, client: httpx.AsyncClient, url: str) -> bytes:
        if not url.startswith(self.base + "/"):
            raise ValueError("Suwayomi page is not on the configured server")
        headers = await self._headers()
        auth = self._basic()
        response = await client.get(url, headers=headers, auth=auth, follow_redirects=False)
        if _login_rejected(response) and headers:
            headers = await self._headers(rejected=headers["Authorization"].removeprefix("Bearer "))
            response = await client.get(url, headers=headers, auth=auth, follow_redirects=False)
        if _login_rejected(response):
            raise SuwayomiAuthError("Suwayomi rejected the login")
        if response.status_code == 500 and _FLARESOLVERR_PAGE.search(message := response.text[:2000]):
            raise _flaresolverr_error(message)
        response.raise_for_status()
        return response.content

    async def server_version(self) -> str:
        """The server's version, once its version and the login both check out."""
        version = str(((await self.query(ABOUT)).get("aboutServer") or {}).get("version") or "")
        parsed = parse_version(version)
        if parsed is None or parsed < MIN_VERSION:
            raise SuwayomiError(
                f"Suwayomi {version or '(unknown version)'} is too old; "
                f"v{'.'.join(map(str, MIN_VERSION))} or newer is required"
            )
        return version

    async def list_sources(self) -> list[dict]:
        # needs a login, unlike the version query
        nodes = ((await self.query(SOURCES)).get("sources") or {}).get("nodes") or []
        return [n for n in nodes if str(n.get("id")) != LOCAL_SOURCE_ID]


# --------------------------------------------------------- chapter names

_NUM = r"(\d+(?:\.\d+)?)"
_MARKER = re.compile(rf"(?<![a-z])(?:chapter|chap|ch|episode|ep)[ ._#:\-]{{0,2}}{_NUM}(?![\d])", re.I)
_RANGE = re.compile(r"\s*(?:[-–—~+&]\s*(?:(?:chapter|chap|ch|episode|ep)[ ._]{0,2})?\d+(?:\.\d+)?\s*$|[-–—]\d)", re.I)
_VOLUME = re.compile(r"(?<![a-z])vol(?:ume)?[ ._]{0,2}(\d+)(?![\d.])", re.I)
_SEASON = re.compile(r"(?<![a-z])(?:season[ ._]{0,2}|s)(\d{1,2})(?![\d.])", re.I)
_TRAILING_SEASON = re.compile(r"\s*\(?\s*(?:season|s)[ ._]{0,2}(\d{1,2})\)?\s*$", re.I)
# runs with their own numbering: "Side Story Chapter 3" is not chapter 3
_SEPARATE_RUN = re.compile(
    r"side[ -]?stor|\bextras?\b|\bbonus\b|\bspecials?\b|\bomake\b|\bgaiden\b|\bspin[ -]?off|"
    r"\bafter[ -]?stor|\bprologue\b|\bepilogue\b|\bpreview\b|\bnotice\b|\bannouncement\b", re.I,
)
_BARE = re.compile(rf"\s*#?\s*{_NUM}\s*(?:[:.\-–—]\s*(?!\d).*)?$")


@dataclass(frozen=True)
class ParsedName:
    number: float
    volume: int | None = None
    season: int | None = None
    title: str = ""
    # something precedes the chapter label ("Group 2 Chapter 5"): a second copy
    prefixed: bool = False


def parse_chapter_name(name: str, reported: float | None = None) -> ParsedName | None:
    """What a chapter name says about its number, or None when it can't be
    placed with confidence. A skipped chapter shows up as missing; a wrong
    number files one chapter as another."""
    if is_volume_release(name):
        return None
    marker = _MARKER.search(name)
    if marker is None:
        bare = _BARE.match(name)
        if bare is None:
            return None
        number = float(bare[1])
        if reported is None or not isclose(number, reported, abs_tol=0.001):
            return None
        return ParsedName(number, title=name[bare.end(1):].strip(" :.-–—"))
    before, after = name[:marker.start()], name[marker.end():]
    if _RANGE.match(after) or re.match(r"[a-z]", after, re.I) or _SEPARATE_RUN.search(before):
        return None
    volume = _VOLUME.search(before)
    trailing_season = _TRAILING_SEASON.match(after)
    season = _SEASON.search(before) or trailing_season
    return ParsedName(
        float(marker[1]),
        volume=int(volume[1]) if volume else None,
        season=int(season[1]) if season else None,
        title="" if trailing_season else after.strip(" :.-–—"),
        prefixed=bool(_VOLUME.sub("", _SEASON.sub("", before)).strip(" :,.-–—[]()")),
    )


def _reported_number(item: dict) -> float | None:
    try:
        number = float(item.get("chapterNumber"))
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) and number >= 0 else None


def _encode_id(manga_url: str, chapter_url: str) -> str:
    return json.dumps([manga_url, chapter_url], ensure_ascii=False)


def _decode_id(external_id: str) -> tuple[str, str]:
    try:
        manga_url, chapter_url = json.loads(external_id)
    except (TypeError, ValueError):
        raise ValueError("Invalid Suwayomi chapter ID") from None
    if not isinstance(manga_url, str) or not isinstance(chapter_url, str):
        raise ValueError("Invalid Suwayomi chapter ID")
    return manga_url, chapter_url


class _PageURL(str):
    """A page address with the chapter it must still belong to."""

    chapter_id: int
    chapter_url: str
    position: int

    def __new__(cls, url: str, chapter_id: int, chapter_url: str, position: int):
        page = super().__new__(cls, url)
        page.chapter_id, page.chapter_url, page.position = chapter_id, chapter_url, position
        return page


# ---------------------------------------------------------------- source

class SuwayomiSource(DirectSource):
    checks_authors = True

    def __init__(self, client: SuwayomiClient, source_id: str, label: str, auto_link: bool) -> None:
        self.name = PREFIX + source_id
        self.source_id = source_id
        self.label = label
        self.auto_link = auto_link
        self.client = client
        self._limiter = _site_limiter(source_id)
        self.image_limiter = _image_limiter(source_id)

    async def search_series(self, query: str) -> list[SourceSeries]:
        return await self._listed(SEARCH, query=query)

    async def popular_series(self) -> list[SourceSeries]:
        return await self._listed(POPULAR)

    async def _listed(self, document: str, **variables) -> list[SourceSeries]:
        await self._limiter.acquire()
        data = await self.client.query(document, source=self.source_id, **variables)
        mangas = (data.get("fetchSourceManga") or {}).get("mangas") or []
        return [
            SourceSeries(self.name, str(m["url"]), _text(m["title"]), url=_web_url(m))
            for m in mangas if m.get("url") and _text(m.get("title"))
        ]

    async def get_series_details(self, external_id: str) -> SourceSeries:
        """The series' page, description and authors, which search results lack. Covers
        are left out: Suwayomi serves them only to clients that log in."""
        manga = await self._manga(external_id)
        await self._limiter.acquire()
        data = await self.client.query(FETCH_MANGA, manga=manga["id"])
        found = (data.get("fetchMangaAndChapters") or {}).get("manga") or {}
        return SourceSeries(
            self.name, external_id, _text(found.get("title")), url=_web_url(found),
            description=_text(found.get("description")),
            authors="\n".join(filter(None, (_text(found.get("author")), _text(found.get("artist"))))),
        )

    async def _manga(self, url: str) -> dict:
        nodes = ((await self.client.query(FIND_MANGA, source=self.source_id, url=url))
                 .get("mangas") or {}).get("nodes") or []
        if not nodes:
            raise SuwayomiError(
                f"Suwayomi no longer knows this series; link {self.label} again",
                "has a series Suwayomi no longer knows; link it again",
            )
        return nodes[0]

    async def list_chapters(self, external_id: str) -> list[SourceChapter]:
        manga = await self._manga(external_id)
        if background_check.get() and _is_recent(manga.get("chaptersLastFetchedAt")):
            data = await self.client.query(STORED_CHAPTERS, manga=manga["id"])
            items = (data.get("chapters") or {}).get("nodes") or []
        else:
            await self._limiter.acquire()
            data = await self.client.query(FETCH_CHAPTERS, manga=manga["id"])
            items = (data.get("fetchMangaAndChapters") or {}).get("chapters") or []
        return self._chapters(external_id, items)

    def _chapters(self, manga_url: str, items: Sequence[dict]) -> list[SourceChapter]:
        parsed = []
        for item in items:
            name = _text(item.get("name"))
            info = parse_chapter_name(name, _reported_number(item))
            if info is not None and item.get("url"):
                parsed.append((info, item))
        # Seasons that restart their numbering would overwrite each other.
        # Keep the first season; later ones only if they continue its count.
        seasons: dict[int, set[float]] = {}
        for info, _ in parsed:
            seasons.setdefault(info.season or 1, set()).add(info.number)
        restarted: set[int] = set()
        seen: set[float] = set()
        for season, numbers in sorted(seasons.items()):
            if seen & numbers or (seen and min(numbers) < max(seen)):
                restarted.add(season)
            else:
                seen |= numbers
        # Best copy first within a number: the site's main run, then newest.
        parsed.sort(key=lambda p: (p[0].number, p[0].prefixed, -int(p[1].get("sourceOrder") or 0)))
        return [
            SourceChapter(
                self.name, _encode_id(manga_url, str(item["url"])), info.number,
                volume=info.volume, title=info.title, url=_web_url(item),
                group=_text(item.get("scanlator")),
            )
            for info, item in parsed if (info.season or 1) not in restarted
        ]

    async def get_pages(self, chapter_external_id: str) -> list[str]:
        return await self._pages(chapter_external_id, None)

    async def get_pages_for_chapter(self, external_id: str, number: float) -> list[str]:
        return await self._pages(external_id, number)

    async def _pages(self, external_id: str, number: float | None) -> list[str]:
        manga_url, chapter_url = _decode_id(external_id)
        manga = await self._manga(manga_url)
        nodes = ((await self.client.query(FIND_CHAPTER, manga=manga["id"], url=chapter_url))
                 .get("chapters") or {}).get("nodes") or []
        if not nodes:
            raise SuwayomiError(f"{self.label} no longer lists this chapter")
        chapter = nodes[0]
        if number is not None:
            info = parse_chapter_name(_text(chapter.get("name")), _reported_number(chapter))
            # a one-shot is numbered by its series, not by the source
            if info is None or (info.number != number and (info.number, number) != (0.0, 1.0)):
                raise ValueError(f"{self.label} renumbered this chapter after it was selected")
        await self._limiter.acquire()
        result = (await self.client.query(FETCH_PAGES, chapter=chapter["id"])).get("fetchChapterPages") or {}
        position = (result.get("chapter") or {}).get("sourceOrder")
        return [
            _PageURL(urljoin(self.client.base + "/", self._page_path(p)), chapter["id"], chapter_url, position)
            for p in result.get("pages") or []
        ]

    def _page_path(self, page: str) -> str:
        # Relative to the server root. Keep a reverse proxy's base path.
        if not isinstance(page, str) or not page.startswith("/api/") or "\\" in page:
            raise ValueError("Suwayomi returned an unexpected page address")
        return page.lstrip("/")

    async def download_page(self, client: httpx.AsyncClient, url: str) -> bytes:
        if not isinstance(url, _PageURL):
            raise ValueError("Suwayomi page is missing its chapter")
        await self.image_limiter.acquire()
        content = await self.client.get_image(client, url)
        # After the fetch, so a list refresh during it is noticed as well.
        nodes = ((await self.client.query(CHAPTER_POSITION, chapter=url.chapter_id))
                 .get("chapters") or {}).get("nodes") or []
        if not nodes or nodes[0].get("url") != url.chapter_url or nodes[0].get("sourceOrder") != url.position:
            raise SuwayomiUnavailable("Suwayomi's chapter list changed during the download")
        return content


# Some sites pad names with characters that take no space, or send only those.
_INVISIBLE_ENDS = re.compile(r"^[\s\u200b-\u200f\u2060\ufeff]+|[\s\u200b-\u200f\u2060\ufeff]+$")


def _text(value) -> str:
    return _INVISIBLE_ENDS.sub("", str(value or ""))


def _web_url(item: dict) -> str:
    url = str(item.get("realUrl") or "")
    return url if url.startswith(("http://", "https://")) else ""


def _is_recent(fetched_at) -> bool:
    try:
        seconds = float(fetched_at)
    except (TypeError, ValueError):
        return False
    return 0 <= time.time() - seconds < BACKGROUND_REFRESH_SECONDS


# Shared by source id: instances are rebuilt whenever settings change.
@lru_cache(maxsize=None)
def _site_limiter(source_id: str) -> RateLimiter:
    return RateLimiter(rate=1, per_seconds=1)


@lru_cache(maxsize=None)
def _image_limiter(source_id: str) -> RateLimiter:
    return RateLimiter(rate=5, per_seconds=1)


# -------------------------------------------------------------- settings

def validate_sources(value: str) -> list[dict]:
    try:
        entries = json.loads(value or "[]")
    except (TypeError, ValueError):
        raise ValueError("Suwayomi sources must be a JSON list") from None
    if not isinstance(entries, list) or len(entries) > MAX_SOURCES:
        raise ValueError(f"Choose at most {MAX_SOURCES} Suwayomi sources")
    ids = set()
    for item in entries:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not isinstance(item.get("name"), str):
            raise ValueError("Each Suwayomi source needs an id and a name")
        if not re.fullmatch(r"-?\d{1,20}", item["id"]) or item["id"] == LOCAL_SOURCE_ID or item["id"] in ids:
            raise ValueError("Suwayomi source ids must be unique numbers from the server")
        if not item["name"].strip() or len(item["name"]) > 100:
            raise ValueError("Suwayomi source names must be 1 to 100 characters")
        if not all(isinstance(item.get(key, False), bool) for key in ("enabled", "auto_link")):
            raise ValueError("Suwayomi source switches must be true or false")
        ids.add(item["id"])
    return entries


def validate_settings(values: dict[str, str]) -> None:
    # Sources without an address are fine: they are simply not used until
    # Suwayomi is connected again.
    validate_sources(values.get("suwayomi_sources", "[]"))
    if url := values.get("suwayomi_url", ""):
        validate_url(url)
    if values.get("suwayomi_auth", "none") not in AUTH_MODES:
        raise ValueError("Suwayomi login must be one of " + ", ".join(AUTH_MODES))


def is_suwayomi(name: str) -> bool:
    return name.startswith(PREFIX)


@lru_cache(maxsize=4)
def _client(connection: Connection) -> SuwayomiClient:
    # cached so a ui_login token outlives one settings snapshot
    return SuwayomiClient(connection)


def client_for(values: dict[str, str]) -> SuwayomiClient | None:
    """The saved connection, else the default address from the environment."""
    if values.get("suwayomi_url"):
        return _client(Connection(
            values["suwayomi_url"], values["suwayomi_auth"],
            values["suwayomi_username"], values["suwayomi_password"],
        ))
    if config.suwayomi_url:
        return _client(Connection(config.suwayomi_url, default=True))
    return None


def merge_priority(order: str, values: dict[str, str]) -> str:
    """A source order from the settings form, brought up to date: the form may
    have been opened before Suwayomi sources were added or removed. Drops the
    removed ones and keeps those it doesn't mention at their saved place."""
    known = labels(values)
    names = [name.strip() for name in order.split(",") if name.strip()]
    names = [name for name in names if name in known or not is_suwayomi(name)]
    place = 0
    for name in values.get("source_priority", "").split(","):
        if name in known and name not in names:
            names.insert(place, name)
        if name in names:
            place = names.index(name) + 1
    return ",".join(names)


def labels(values: dict[str, str]) -> dict[str, str]:
    return {PREFIX + e["id"]: e["name"] for e in validate_sources(values.get("suwayomi_sources", "[]"))}


@lru_cache(maxsize=256)
def _source(client: SuwayomiClient, source_id: str, label: str, auto_link: bool) -> SuwayomiSource:
    """One shared object per source, as for the built-in ones: callers compare
    sources from separate lookups."""
    return SuwayomiSource(client, source_id, label, auto_link)


def configured_sources(values: dict[str, str], *, enabled_only: bool = True) -> list[SuwayomiSource]:
    client = client_for(values)
    if client is None:
        return []
    return [
        _source(client, e["id"], e["name"], e.get("auto_link", False))
        for e in validate_sources(values.get("suwayomi_sources", "[]"))
        if e.get("enabled", False) or not enabled_only
    ]
