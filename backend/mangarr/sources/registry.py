"""Central access to configured sources, honoring settings (enabled flags,
credentials, priority order)."""

from sqlalchemy.ext.asyncio import AsyncSession

from .. import settings_service
from . import suwayomi
from .base import DirectSource, TorrentIndexer
from .routing import SOURCE_PROXY_NAMES, SourceRoute, set_routes
from .asura import source as asura_source
from .toonily import source as toonily_source
from .atsumaru import source as atsumaru_source
from .fanfox import source as fanfox_source
from .mangadex import source as mangadex_source
from .mangafire import source as mangafire_source
from .mangaplus import source as mangaplus_source
from .nyaa import indexer as nyaa_indexer
from .tcbscans import source as tcbscans_source
from .webtoons import source as webtoons_source
from .weebcentral import source as weebcentral_source
from .viz import source as viz_source
from .wikipedia import source as wikipedia_source

DIRECT_SOURCES: dict[str, DirectSource] = {
    mangaplus_source.name: mangaplus_source,
    webtoons_source.name: webtoons_source,
    mangadex_source.name: mangadex_source,
    mangafire_source.name: mangafire_source,
    weebcentral_source.name: weebcentral_source,
    atsumaru_source.name: atsumaru_source,
    tcbscans_source.name: tcbscans_source,
    asura_source.name: asura_source,
    fanfox_source.name: fanfox_source,
    toonily_source.name: toonily_source,
    viz_source.name: viz_source,
    wikipedia_source.name: wikipedia_source,
}
TORRENT_INDEXERS: dict[str, TorrentIndexer] = {
    nyaa_indexer.name: nyaa_indexer,
}
ALL_SOURCE_NAMES = [*DIRECT_SOURCES, *TORRENT_INDEXERS]


async def apply_settings(session: AsyncSession) -> dict[str, str]:
    """Bind a routing snapshot to this task; returns the settings dict."""
    values = await settings_service.get_all(session)
    mangadex_source.configure(
        client_id=values["mangadex_client_id"],
        client_secret=values["mangadex_client_secret"],
        username=values["mangadex_username"],
        password=values["mangadex_password"],
        language=values["mangadex_language"],
    )
    routes = {}
    for name in DIRECT_SOURCES:
        if (
            name in SOURCE_PROXY_NAMES
            and values.get(f"source_{name}_proxy_mode", "inherit") not in {"inherit", "all"}
        ):
            raise ValueError(f"{name} has an invalid source proxy mode")
        all_requests = (
            name in SOURCE_PROXY_NAMES
            and values.get(f"source_{name}_proxy_mode") == "all"
        )
        source_url = values.get(f"source_{name}_proxy_url", "")
        content_enabled = all_requests or (
            name in settings_service.CONTENT_SOURCE_NAMES
            and values.get(f"source_{name}_proxy_enabled") == "true"
        )
        routes[name] = SourceRoute(
            all_requests=all_requests, proxy_url=source_url,
            content_enabled=content_enabled,
            content_url=(source_url if all_requests else values["download_proxy_url"])
            if content_enabled else "",
        )
    set_routes(routes)
    return values


def configured_direct_sources(values: dict[str, str]) -> dict[str, DirectSource]:
    """Every direct source that exists under these settings, enabled or not:
    the built-in ones, then the user's Suwayomi sources."""
    return {
        **DIRECT_SOURCES,
        **{src.name: src for src in suwayomi.configured_sources(values, enabled_only=False)},
    }


def is_direct_source(name: str | None) -> bool:
    """Whether files from this source were fetched by Mangarr itself. Also true
    for a Suwayomi source that has since been removed from the settings."""
    return bool(name) and (name in DIRECT_SOURCES or suwayomi.is_suwayomi(name))


def serves_chapters(name: str) -> bool:
    """False for metadata-only sources such as VIZ, which are never grabbed from."""
    return name in settings_service.CONTENT_SOURCE_NAMES or suwayomi.is_suwayomi(name)


def _enabled(values: dict[str, str]) -> dict[str, DirectSource]:
    return {
        **{name: src for name, src in DIRECT_SOURCES.items()
           if values.get(f"source_{name}_enabled") == "true"},
        **{src.name: src for src in suwayomi.configured_sources(values)},
    }


def is_source_enabled(values: dict[str, str], name: str) -> bool:
    return name in _enabled(values)


def enabled_direct_sources(values: dict[str, str]) -> list[DirectSource]:
    enabled = _enabled(values)
    order = dict.fromkeys(s.strip() for s in values["source_priority"].split(",") if s.strip())
    # then any enabled source missing from the priority string
    return [enabled[name] for name in [*order, *(n for n in enabled if n not in order)] if name in enabled]


def series_direct_sources(values: dict[str, str], series) -> list[DirectSource]:
    """Enabled direct sources in the order grabs try them for one series: its
    own priority override first, then the global order, minus the sources it
    blocks."""
    from ..automation import order_sources

    by_name = {src.name: src for src in enabled_direct_sources(values)}
    return [by_name[name] for name in order_sources(list(by_name), series)]


def enabled_torrent_indexers(values: dict[str, str]) -> list[TorrentIndexer]:
    from . import prowlarr
    from .torznab import configured_indexers

    return [
        idx
        for name, idx in TORRENT_INDEXERS.items()
        if values.get(f"source_{name}_enabled") == "true"
    ] + configured_indexers(values.get("torznab_indexers", "[]")) + prowlarr.configured_indexers(values)
