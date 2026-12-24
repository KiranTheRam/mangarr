"""Runtime-editable settings stored in the Settings table."""

import asyncio
from weakref import WeakKeyDictionary

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Setting
from .sources.routing import SOURCE_PROXY_NAMES, validate_proxy_url

CONTENT_SOURCE_NAMES = (
    "mangaplus",
    "webtoons",
    "mangadex",
    "mangafire",
    "weebcentral",
    "atsumaru",
    "fanfox",
    "tcbscans",
    "asura",
    "toonily",
)

DEFAULTS: dict[str, str] = {
    # Media management
    "prefer_complete_volumes": "false",
    "volume_recycle_days": "30",
    "preferred_title_language": "provider",
    "naming_template": "{series} - Ch. {chapter:04.1f}",
    "naming_template_no_volume": "{series} - Ch. {chapter:04.1f}",
    # Optional lossy optimization of new direct-download pages only.
    "image_optimization_enabled": "false",
    "image_optimization_format": "webp",
    "image_optimization_quality": "85",
    "image_optimization_max_width": "0",
    # Source priority: comma-separated source names, first = preferred.
    # Official sources first, then fast scanlation sources (tcbscans) ahead
    # of archive sources so new chapters are grabbed as soon as they appear.
    "source_priority": "mangaplus,webtoons,tcbscans,mangadex,mangafire,weebcentral,atsumaru,asura,fanfox,toonily,viz,wikipedia,nyaa",
    # MangaDex credentials (personal API client)
    "mangadex_client_id": "",
    "mangadex_client_secret": "",
    "mangadex_username": "",
    "mangadex_password": "",
    "mangadex_language": "en",
    "torznab_indexers": "[]",
    # Prowlarr: its indexers are copied from it (see sources/prowlarr.py)
    "prowlarr_url": "",
    "prowlarr_api_key": "",
    "prowlarr_indexers": "[]",
    "prowlarr_sync": "{}",
    "torrent_query_templates": "{series}",
    "torrent_monitor_enabled": "false",
    # qBittorrent
    "qbittorrent_url": "http://localhost:8080",
    "qbittorrent_username": "admin",
    "qbittorrent_password": "",
    "qbittorrent_category": "mangarr",
    "qbittorrent_enabled": "false",
    # Automatic add-time torrent selection inspects .torrent metadata first,
    # then chooses one seeded release with the most missing-chapter coverage.
    "torrent_auto_max_size_gib": "30",
    "torrent_auto_min_seeders": "1",
    # Downloads root shared by mangarr and qBittorrent. The category is
    # appended unless the path already ends with it (backward compatibility
    # for installations that stored the final category directory here).
    # Empty = qBittorrent's default save path.
    "downloads_dir": "",
    # Torrent import: "hardlink" keeps seeding without using double the
    # space (needs downloads + library on one filesystem); "copy" is the
    # safe cross-filesystem fallback.
    "import_mode": "hardlink",
    # Sources on/off
    "source_mangadex_enabled": "true",
    "source_mangafire_enabled": "true",
    "source_weebcentral_enabled": "true",
    "source_atsumaru_enabled": "true",
    "source_fanfox_enabled": "false",
    # Official WEBTOON Originals; only currently-free episodes are listed
    "source_webtoons_enabled": "true",
    "source_tcbscans_enabled": "true",
    "source_asura_enabled": "true",
    # Opt-in: Toonily includes mature content.
    "source_toonily_enabled": "false",
    # MangaPlus needs a residential IP (bans datacenters); off until the user
    # confirms it reaches the API from their host
    "source_mangaplus_enabled": "false",
    "source_nyaa_enabled": "false",
    # Wikipedia serves no chapters — it only contributes chapter→volume maps
    "source_wikipedia_enabled": "true",
    # Official metadata-only source for VIZ-licensed properties.
    "source_viz_enabled": "true",
    # Optional HTTP(S) proxy used only for chapter page/image bytes. Source
    # discovery, metadata, authentication, and page manifests stay direct.
    "download_proxy_url": "",
    **{f"source_{name}_proxy_enabled": "false" for name in CONTENT_SOURCE_NAMES},
    # Explicit opt-in for broader routing. "inherit" preserves the existing
    # content-only controls; "all" uses this source's URL for every request,
    # including signing, discovery, metadata, manifests, and image bytes.
    **{f"source_{name}_proxy_mode": "inherit" for name in SOURCE_PROXY_NAMES},
    **{f"source_{name}_proxy_url": "" for name in SOURCE_PROXY_NAMES},
    # Suwayomi-Server: extension sources the user picked from it, as JSON
    # [{"id", "name", "enabled", "auto_link"}]. Each acts as its own source
    # named suwayomi:<id> (see sources/suwayomi.py).
    "suwayomi_url": "",
    "suwayomi_auth": "none",
    "suwayomi_username": "",
    "suwayomi_password": "",
    "suwayomi_sources": "[]",
    # Jobs
    "monitor_interval_minutes": "60",
    # Finished series whose monitored chapters are all on disk: "keep"
    # checking every pass, "slow" down to once per finished_series_check_days,
    # or "unmonitor" them
    "finished_series_mode": "slow",
    "finished_series_check_days": "7",
    # how often enabled import lists are synced
    "import_list_sync_hours": "6",
    # Library
    "library_scan_on_add": "true",  # adopt existing on-disk files on add/refresh
    # Outbound webhook fired when chapters are imported (e.g. NextPanel's
    # /api/v1/webhooks/mangarr endpoint). Secret is sent as X-Webhook-Secret.
    "webhook_enabled": "false",
    "webhook_url": "",
    "webhook_secret": "",
    # Kavita: ask the reader to scan after imports so new chapters appear
    # without waiting for its own scheduled scan.
    "kavita_enabled": "false",
    "kavita_url": "",
    "kavita_api_key": "",
    # "series" scans just the affected series when Kavita already knows it
    # (falling back to its library otherwise); "library" always scans whole.
    "kavita_scan_mode": "series",
    # JSON {"<root_folder_id>": <kavita library id>}; empty = match by path
    "kavita_library_map": "",
}

# Saved at once by their own endpoints (api/suwayomi.py and api/prowlarr.py),
# so PUT /settings leaves them alone. A settings form is submitted whole, and
# one opened earlier would undo what was connected, added or removed since.
MANAGED_KEYS = frozenset(key for key in DEFAULTS if key.startswith(("suwayomi_", "prowlarr_")))

SECRET_KEYS = {
    "mangadex_client_secret", "mangadex_password", "qbittorrent_password",
    "webhook_secret", "kavita_api_key", "download_proxy_url", "suwayomi_password",
    "prowlarr_api_key",
    *{f"source_{name}_proxy_url" for name in SOURCE_PROXY_NAMES},
}


def validate(values: dict[str, str]) -> None:
    """Reject values that would break things later if stored: a bad naming
    template fails every download at rename time, and a non-numeric monitor
    interval would abort scheduler startup. Raises ValueError."""
    from .library.naming import chapter_filename
    from .download.images import ImageOptimization

    from .sources.torznab import validate_indexers
    from .sources.queries import validate_templates

    if "torznab_indexers" in values:
        validate_indexers(values["torznab_indexers"])
    if "torrent_query_templates" in values:
        validate_templates(values["torrent_query_templates"], required=True)
    if values.get("torrent_monitor_enabled", "false") not in {"true", "false"}:
        raise ValueError("torrent_monitor_enabled must be true or false")
    if values.get("prefer_complete_volumes", "false") not in {"true", "false"}:
        raise ValueError("prefer_complete_volumes must be true or false")
    days = values.get("volume_recycle_days", "30")
    if not days.isdecimal() or not 0 <= int(days) <= 3650:
        raise ValueError("Volume recovery days must be a whole number from 0 to 3650")
    ImageOptimization.from_settings(values)

    for key in ("naming_template", "naming_template_no_volume"):
        if key not in values:
            continue
        template = values[key]
        try:
            # render with and without a volume — both paths must work
            chapter_filename(template, template, "Sample Series", 12.5, 3, "Title")
            chapter_filename(template, template, "Sample Series", 12.5, None, "Title")
        except (KeyError, ValueError, IndexError) as exc:
            raise ValueError(
                f"{key} is not a valid template (use {{series}}, {{volume}}, "
                f"{{chapter}}, {{title}}): {exc}"
            ) from exc
    if "monitor_interval_minutes" in values:
        raw = values["monitor_interval_minutes"]
        try:
            minutes = int(raw)
        except (TypeError, ValueError):
            raise ValueError("monitor_interval_minutes must be a whole number") from None
        if minutes < 1:
            raise ValueError("monitor_interval_minutes must be at least 1")
    for key, minimum in (
        ("torrent_auto_max_size_gib", 1),
        ("torrent_auto_min_seeders", 0),
        ("finished_series_check_days", 1),
        ("import_list_sync_hours", 1),
    ):
        if key not in values:
            continue
        try:
            number = int(values[key])
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a whole number") from None
        if number < minimum:
            raise ValueError(f"{key} must be at least {minimum}")

    if "finished_series_mode" in values:
        from .automation import FINISHED_SERIES_MODES

        if values["finished_series_mode"] not in FINISHED_SERIES_MODES:
            raise ValueError(
                "finished_series_mode must be one of " + ", ".join(FINISHED_SERIES_MODES)
            )

    if "preferred_title_language" in values:
        if values["preferred_title_language"] not in {"provider", "english", "romaji", "native"}:
            raise ValueError(
                "preferred_title_language must be one of provider, english, romaji, native"
            )

    for key in ("download_proxy_url", *(f"source_{name}_proxy_url" for name in SOURCE_PROXY_NAMES)):
        if values.get(key):
            validate_proxy_url(values[key], key)
    for name in SOURCE_PROXY_NAMES:
        mode_key = f"source_{name}_proxy_mode"
        mode = values.get(mode_key, "inherit")
        if mode not in {"inherit", "all"}:
            raise ValueError(f"{mode_key} must be inherit or all")
        if (
            mode == "all"
            and values.get(f"source_{name}_enabled", DEFAULTS[f"source_{name}_enabled"]) == "true"
            and not values.get(f"source_{name}_proxy_url")
        ):
            raise ValueError(f"source_{name}_proxy_url is required for all source requests")

    proxy_enabled = any(
        values.get(
            f"source_{name}_enabled",
            DEFAULTS[f"source_{name}_enabled"],
        ) == "true"
        and values.get(f"source_{name}_proxy_enabled") == "true"
        and values.get(f"source_{name}_proxy_mode", "inherit") != "all"
        for name in CONTENT_SOURCE_NAMES
    )
    if proxy_enabled and not values.get("download_proxy_url"):
        raise ValueError(
            "download_proxy_url is required when a source content proxy is enabled"
        )

    from .kavita import validate_settings as validate_kavita
    from .sources.suwayomi import validate_settings as validate_suwayomi

    validate_suwayomi(values)

    validate_kavita(values)


_locks: WeakKeyDictionary = WeakKeyDictionary()


def editing() -> asyncio.Lock:
    """Hold this while changing a setting based on its saved value, such as
    one entry of a JSON list, so that two changes at once are both kept."""
    return _locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())


async def get_all(session: AsyncSession) -> dict[str, str]:
    # rows this session read before may have been changed by another one
    rows = (await session.scalars(
        select(Setting).execution_options(populate_existing=True)
    )).all()
    values = dict(DEFAULTS)
    values.update({r.key: r.value for r in rows if r.key in DEFAULTS})
    return values


async def get(session: AsyncSession, key: str) -> str:
    row = await session.get(Setting, key)
    if row is not None:
        return row.value
    return DEFAULTS.get(key, "")


async def set_many(session: AsyncSession, values: dict[str, str]) -> None:
    for key, value in values.items():
        if key not in DEFAULTS:
            continue
        row = await session.get(Setting, key)
        if row is None:
            session.add(Setting(key=key, value=value))
        else:
            row.value = value
    await session.commit()
