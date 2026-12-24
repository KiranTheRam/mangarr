"""Extension stores, extensions and sites in Suwayomi, managed from Mangarr.

Suwayomi has its own screens for this, but then adding one site takes steps in
two apps. Here one call installs an extension, adds its source to Mangarr and
checks that the site can really be read.

A site is an entry in the ``suwayomi_sources`` setting. Besides the switches it
holds: ``pkg``, the extension it comes from; ``installed``, set when Mangarr
installed that extension; ``check``, the latest check; and ``held``, set while a
new site is off because no check has passed yet.
"""

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from .. import settings_service
from ..config import config
from ..db import session_scope
from ..download.cbz import guess_extension
from ..models import utcnow
from . import health, suwayomi
from .suwayomi import (
    MAX_SOURCES, PREFIX, SuwayomiAuthError, SuwayomiBlocked, SuwayomiClient, SuwayomiDown,
    SuwayomiError, SuwayomiNotStarted, SuwayomiSource,
)

log = logging.getLogger(__name__)

# Whether a new site that passes its check may link series by title. Off: in a
# test of 78 series on 12 sites, some were linked to another series of the same
# name ("Rainbow", "Orange", even a fan work called "Uzumaki"), and nothing in a
# title tells those apart.
AUTO_LINK_NEW_SITES = False

PAGE_SIZE = 10
# How long the stores' lists are reused before Suwayomi asks for them again.
CATALOG_SECONDS = 3600
CATALOG_WAIT_SECONDS = 8
# A check gives up after this long, or after this many series and chapters.
CHECK_SECONDS = 55
CHECK_SERIES = 3
CHECK_CHAPTERS = 3

_SOURCES = "source { nodes { id name displayName lang contentWarning } }"
OVERVIEW = f"""query {{
  extensionStores {{ nodes {{ name indexUrl }} }}
  extensions(filter: {{ isInstalled: {{ equalTo: true }} }}) {{
    nodes {{ pkgName hasUpdate isObsolete {_SOURCES} }}
  }}
}}"""
CATALOG = """query {
  extensionStores { nodes { indexUrl } }
  extensions { nodes {
    pkgName name lang contentWarning isInstalled isObsolete storeIndexUrl source { nodes { id } }
  } }
}"""
EXTENSION = f"""query ($pkg: String!) {{
  extensions(filter: {{ pkgName: {{ equalTo: $pkg }} }}) {{ nodes {{ pkgName name isInstalled {_SOURCES} }} }}
}}"""
CHANGE_EXTENSION = f"""mutation ($pkg: String!, $patch: UpdateExtensionPatchInput!) {{
  updateExtension(input: {{ id: $pkg, patch: $patch }}) {{
    extension {{ pkgName name isInstalled {_SOURCES} }}
  }}
}}"""
FETCH_EXTENSIONS = "mutation { fetchExtensions(input: {}) { extensionStores { name } } }"
ADD_STORE = """mutation ($url: String!) {
  addExtensionStore(input: { indexUrl: $url }) { extensionStore { name } }
}"""
REMOVE_STORE = """mutation ($url: String!) {
  removeExtensionStore(input: { indexUrl: $url }) { extensionStore { name } }
}"""


def _nodes(data: dict, field: str) -> list[dict]:
    return (data.get(field) or {}).get("nodes") or []


def _named(source: dict) -> str:
    return str(source.get("displayName") or source.get("name") or source["id"])[:100]


# ---------------------------------------------------------------- overview

async def overview(values: dict[str, str]) -> dict:
    """Everything the settings page shows about Suwayomi except search
    results, including what still has to be done before it can be used."""
    client = suwayomi.client_for(values)
    state, message, version, data = "missing", "", "", {}
    if client is not None:
        try:
            version = await client.server_version()
            await _keep_catalog_fresh(client)
            data = await client.query(OVERVIEW)
            state = "ready"
            _answered()
        except SuwayomiNotStarted:
            state = "not_started"
        except SuwayomiDown:
            state, message = "unreachable", "Suwayomi does not answer at the saved address"
        except SuwayomiAuthError as exc:
            state, message = "login", str(exc)
        except SuwayomiError as exc:
            state, message = "unusable", str(exc)
    extensions = {str(s["id"]): e for e in _nodes(data, "extensions") for s in _nodes(e, "source")}
    return {
        "state": state, "message": message, "version": version,
        "warning": suwayomi.version_warning(version),
        "saved_address": bool(values["suwayomi_url"]), "default_address": bool(config.suwayomi_url),
        "language": values["mangadex_language"],
        "stores": [{"name": str(s.get("name") or ""), "url": str(s["indexUrl"])}
                   for s in _nodes(data, "extensionStores")],
        "sites": [_site(entry, extensions.get(entry["id"]), state == "ready")
                  for entry in suwayomi.validate_sources(values["suwayomi_sources"])],
    }


def _site(entry: dict, extension: dict | None, known: bool) -> dict:
    source = next((s for s in _nodes(extension or {}, "source") if str(s["id"]) == entry["id"]), {})
    return {
        "id": entry["id"], "name": entry["name"],
        "enabled": entry.get("enabled", False), "auto_link": entry.get("auto_link", False),
        "pkg": extension["pkgName"] if extension else entry.get("pkg", ""),
        "adult": source.get("contentWarning") == "NSFW",
        "built_in": suwayomi.built_in_twin(str(source.get("name") or "")),
        "check": entry.get("check"), "checking": entry["id"] in _checks,
        "missing": known and extension is None,
        "update": bool(extension and extension.get("hasUpdate")),
        "obsolete": bool(extension and extension.get("isObsolete")),
        "languages": len(_nodes(extension or {}, "source")),
    }


def _answered() -> None:
    """Suwayomi is there: let its sources be asked again at once, instead of
    sitting out the cooldown each of them got while it was away."""
    from ..jobs.tasks import end_cooldowns

    end_cooldowns(PREFIX)
    health.forget(PREFIX, SuwayomiDown.public_reason)


# ------------------------------------------------------------------ stores

_catalog_read_at: dict[str, float] = {}


async def _refresh_catalog(client: SuwayomiClient) -> None:
    await client.query(FETCH_EXTENSIONS)
    _catalog_read_at[client.base] = time.monotonic()


async def _keep_catalog_fresh(client: SuwayomiClient) -> None:
    """Ask the stores for new extensions and updates now and then. One that is
    down must neither hide the lists Suwayomi already has nor hold up a page."""
    now = time.monotonic()
    if now - _catalog_read_at.get(client.base, float("-inf")) < CATALOG_SECONDS:
        return
    try:
        await asyncio.wait_for(_refresh_catalog(client), CATALOG_WAIT_SECONDS)
    except (SuwayomiError, TimeoutError):
        _catalog_read_at[client.base] = now - CATALOG_SECONDS + 60  # try again in a minute


async def add_store(client: SuwayomiClient, address: str) -> None:
    address = address.strip()
    parts = urlsplit(address)
    if parts.scheme not in {"http", "https"} or not parts.hostname or len(address) > 2000:
        raise SuwayomiError("Paste the store's full address, starting with https://")
    try:
        await client.query(ADD_STORE, url=address)
    except (SuwayomiDown, SuwayomiAuthError):
        raise
    except SuwayomiError as exc:
        raise SuwayomiError(
            "Suwayomi found no extension store at that address. "
            "Paste the address of the store's index file exactly as the store gives it"
        ) from exc
    await _refresh_catalog(client)


async def remove_store(client: SuwayomiClient, address: str) -> None:
    """Its sites keep working, but get no more updates."""
    await client.query(REMOVE_STORE, url=address)


# -------------------------------------------------------------- extensions

def _squeezed(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.casefold())


async def find_extensions(
    client: SuwayomiClient, values: dict[str, str], *,
    query: str = "", language: str = "", page: int = 1, adult: bool = False,
) -> dict:
    """One page of what the stores offer. A store lists well over a thousand
    extensions, so they are searched here and not in the browser."""
    await _keep_catalog_fresh(client)
    data = await client.query(CATALOG)
    stores = {s["indexUrl"] for s in _nodes(data, "extensionStores")}
    entries = suwayomi.validate_sources(values["suwayomi_sources"])
    added_ids, added_pkgs = {e["id"] for e in entries}, {e.get("pkg") for e in entries}
    # Suwayomi goes on listing the extensions of a store that was removed
    offered = [e for e in _nodes(data, "extensions")
               if e.get("isInstalled") or (e.get("storeIndexUrl") in stores and not e.get("isObsolete"))]
    wanted = _squeezed(query)
    matching = [e for e in offered
                if wanted in _squeezed(str(e["name"]))
                and (not language or e["lang"] == "all" or _is_language(str(e["lang"]), language))]
    shown = [e for e in matching if adult or e.get("contentWarning") != "NSFW"]
    shown.sort(key=lambda e: (not _squeezed(str(e["name"])).startswith(wanted), str(e["name"]).casefold()))
    pages = max(1, -(-len(shown) // PAGE_SIZE))
    page = min(max(1, page), pages)
    return {
        "items": [{
            "pkg": e["pkgName"], "name": str(e["name"]), "lang": str(e["lang"]),
            "adult": e.get("contentWarning") == "NSFW",
            "built_in": suwayomi.built_in_twin(str(e["name"])),
            "added": e["pkgName"] in added_pkgs or any(str(s["id"]) in added_ids for s in _nodes(e, "source")),
        } for e in shown[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]],
        "total": len(shown), "hidden_adult": len(matching) - len(shown), "page": page, "pages": pages,
        "languages": sorted({str(e["lang"]) for e in offered} - {"all"}),
    }


async def _change(client: SuwayomiClient, pkg: str, action: str) -> dict:
    data = await client.query(CHANGE_EXTENSION, pkg=pkg, patch={action: True})
    return (data.get("updateExtension") or {}).get("extension") or {}


async def update_extensions(client: SuwayomiClient, pkgs: list[str]) -> None:
    async with _changing():
        for pkg in pkgs:
            await _change(client, pkg, "update")


async def extension_sources(client: SuwayomiClient, values: dict[str, str], pkg: str) -> list[dict]:
    """The sites of an installed extension: one per language, usually."""
    added = {e["id"] for e in suwayomi.validate_sources(values["suwayomi_sources"])}
    extension = await _extension(client, pkg)
    return [{**choice, "added": choice["id"] in added} for choice in _choices(extension)]


async def _extension(client: SuwayomiClient, pkg: str) -> dict:
    found = next((e for e in _nodes(await client.query(EXTENSION, pkg=pkg), "extensions")
                  if e["pkgName"] == pkg), None)
    if found is None:
        raise SuwayomiError("Your extension stores do not offer this extension any more")
    return found


def _choices(extension: dict) -> list[dict]:
    return [{"id": str(s["id"]), "name": _named(s), "lang": str(s.get("lang") or "")}
            for s in _nodes(extension, "source")]


def _is_language(code: str, wanted: str) -> bool:
    """Extensions say "pt-BR" or just "pt" for what MangaDex calls "pt-br"."""
    (language, _, region), (wanted, _, wanted_region) = (c.casefold().partition("-") for c in (code, wanted))
    return language == wanted and (region == wanted_region or not region or not wanted_region)


def _pick(offered: list[dict], language: str) -> list[dict]:
    """The sources to add when the user did not name any."""
    if len(offered) == 1:
        return offered
    for matches in (
        lambda lang: lang.casefold() == language.casefold(),
        lambda lang: lang == "all",
        lambda lang: _is_language(lang, language),
    ):
        if picked := [s for s in offered if matches(s["lang"])]:
            return picked
    return []


# ------------------------------------------------------------------- sites

_change_locks: WeakKeyDictionary = WeakKeyDictionary()


def _changing() -> asyncio.Lock:
    """Installing and removing take turns, so that removing a site never
    uninstalls the extension another one is being added from."""
    return _change_locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())


@asynccontextmanager
async def _saved_sites(session: AsyncSession) -> AsyncIterator[list[dict]]:
    """The saved sites, to change in place. They are saved unless that fails."""
    async with settings_service.editing():
        values = await settings_service.get_all(session)
        entries = suwayomi.validate_sources(values["suwayomi_sources"])
        yield entries
        values["suwayomi_sources"] = json.dumps(entries)
        await settings_service.set_many(session, {
            "suwayomi_sources": values["suwayomi_sources"],
            "source_priority": suwayomi.merge_priority(values["source_priority"], values),
        })


async def add_sites(
    session: AsyncSession, client: SuwayomiClient, pkg: str, language: str, source_ids: list[str],
) -> list[dict]:
    """Install an extension if needed, add its sources and start checking them.

    Adds the sources named, else those in `language`. If neither settles it,
    nothing changes and the sources to choose from are returned. Adding a site
    again reinstalls an extension that went missing."""
    async with _changing():
        extension = await _extension(client, pkg)
        install = not extension.get("isInstalled")
        done = False
        try:
            if install:
                try:
                    extension = await _change(client, pkg, "install")
                except (SuwayomiDown, SuwayomiAuthError):
                    raise
                except SuwayomiError as exc:
                    raise SuwayomiError("Suwayomi could not install this extension; its store may be down") from exc
                if not extension.get("isInstalled"):
                    raise SuwayomiError("Suwayomi could not install this extension")
            offered = _choices(extension)
            chosen = ([s for s in offered if s["id"] in source_ids] if source_ids
                      else _pick(offered, language))
            if not chosen:
                if not offered or source_ids:
                    raise SuwayomiError("This extension does not offer that site")
                return offered
            async with _saved_sites(session) as entries:
                _add_entries(entries, chosen, pkg, install)
            done = True
        finally:
            if install and not done:
                with suppress(SuwayomiError):
                    await _change(client, pkg, "uninstall")
    for source in chosen:
        start_check(source["id"])
    return []


def _add_entries(entries: list[dict], chosen: list[dict], pkg: str, installed: bool) -> None:
    known = {e["id"]: e for e in entries}
    installed = installed or any(e.get("installed") for e in entries if e.get("pkg") == pkg)
    for source in chosen:
        entry = known.get(source["id"])
        if entry is None:
            entry = {"id": source["id"], "name": source["name"], "enabled": False, "auto_link": False, "held": True}
            entries.append(entry)
        entry.update(pkg=pkg, installed=installed)
    if len(entries) > MAX_SOURCES:
        raise SuwayomiError(f"Mangarr uses at most {MAX_SOURCES} sites from Suwayomi; remove one first")


async def switch_site(
    session: AsyncSession, source_id: str, *, enabled: bool | None = None, auto_link: bool | None = None,
) -> bool:
    async with _saved_sites(session) as entries:
        entry = next((e for e in entries if e["id"] == source_id), None)
        if entry is None:
            return False
        if enabled is not None:
            entry["enabled"] = enabled
            entry.pop("held", None)  # from here on it is the user's choice
        if auto_link is not None:
            entry["auto_link"] = auto_link
    return True


async def remove_site(session: AsyncSession, client: SuwayomiClient | None, source_id: str) -> bool:
    """Take a site out of Mangarr. Its extension goes too if Mangarr installed
    it and no other site uses it."""
    async with _changing():
        async with _saved_sites(session) as entries:
            entry = next((e for e in entries if e["id"] == source_id), None)
            if entry is None:
                return False
            entries.remove(entry)
            pkg = entry.get("pkg")
            unused = entry.get("installed") and not any(e.get("pkg") == pkg for e in entries)
        if unused and client is not None:
            try:
                await _change(client, pkg, "uninstall")
            except SuwayomiError as exc:
                log.warning("removed a Suwayomi site, but its extension is still installed: %s", exc)
    return True


# ------------------------------------------------------------------ checks

_checks: dict[str, asyncio.Task] = {}


def start_check(source_id: str) -> None:
    """Check a site in the background. It can take a minute, which is too long
    to keep a request open; the overview tells when it is done."""
    if source_id in _checks:
        return
    task = asyncio.get_running_loop().create_task(_check_and_save(source_id))
    _checks[source_id] = task
    task.add_done_callback(lambda _: _checks.pop(source_id, None))


async def _check_and_save(source_id: str) -> None:
    from ..jobs.tasks import end_cooldowns

    try:
        async with session_scope() as session:
            values = await settings_service.get_all(session)
        source = next((s for s in suwayomi.configured_sources(values, enabled_only=False)
                       if s.source_id == source_id), None)
        if source is None:
            return
        result, detail = await check_site(source)
        async with session_scope() as session, _saved_sites(session) as entries:
            for entry in entries:
                if entry["id"] != source_id:
                    continue
                entry["check"] = {"result": result, "detail": detail, "at": utcnow().isoformat()}
                if result == "works" and entry.pop("held", False):
                    entry.update(enabled=True, auto_link=AUTO_LINK_NEW_SITES)
        if result == "works":
            end_cooldowns(source.name)
            health.record_success(source.name)
    except Exception:
        # nobody awaits this task
        log.exception("checking %s%s failed", PREFIX, source_id)


async def check_site(source: SuwayomiSource) -> tuple[str, str]:
    """Read one page the way a download would. Returns the result (works,
    cloudflare, broken or unreachable) and a reason fit for the UI."""
    try:
        async with asyncio.timeout(CHECK_SECONDS):
            await _read_a_page(source)
    except TimeoutError:
        return "broken", "took too long to answer"
    except SuwayomiBlocked:
        return "cloudflare", ""
    except (SuwayomiDown, SuwayomiAuthError) as exc:
        return "unreachable", exc.public_reason
    except Exception as exc:
        return "broken", health.describe(exc)
    return "works", ""


def _unreadable(what: str) -> SuwayomiError:
    return SuwayomiError(what, what)


async def _read_a_page(source: SuwayomiSource) -> None:
    """Find a popular series by its title and open a page of one chapter.
    A few series and chapters are tried, as some are locked or removed."""
    problem: Exception = _unreadable("lists no series")
    for popular in (await source.popular_series())[:CHECK_SERIES]:
        try:
            pages = await _find_pages(source, popular)
        except (SuwayomiDown, SuwayomiAuthError, SuwayomiBlocked):
            raise
        except SuwayomiError as exc:
            problem = exc
            continue
        # one page is enough, and all that is ever fetched
        async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
            page = await source.download_page(client, pages[0])
        if not guess_extension(page, ""):
            raise _unreadable("sent a page that is not an image")
        return
    raise problem


async def _find_pages(source: SuwayomiSource, popular) -> list[str]:
    found = await source.search_series(popular.title)
    if not any(s.external_id == popular.external_id or s.title == popular.title for s in found):
        raise _unreadable("does not find its own series by title")
    chapters = await source.list_chapters(popular.external_id)
    if not chapters:
        raise _unreadable("lists no chapters Mangarr can read")
    # Old chapters are the least likely to be locked; new ones to be removed.
    picks = dict.fromkeys((0, len(chapters) - 1, len(chapters) // 2))
    problem: SuwayomiError = _unreadable("has chapters without pages")
    for index in list(picks)[:CHECK_CHAPTERS]:
        try:
            if pages := await source.get_pages(chapters[index].external_id):
                return pages
        except (SuwayomiDown, SuwayomiAuthError, SuwayomiBlocked):
            raise
        except SuwayomiError as exc:
            problem = exc
    raise problem
