from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from .. import kavita, notifications, settings_service
from ..models import Series
from ..db import get_session
from ..download.qbittorrent import QbtError, test_connection
from ..schemas import (
    KavitaLibraryOut,
    KavitaTestIn,
    KavitaTestOut,
    ProwlarrImportIn,
    ProwlarrIndexerOut,
    QbtTestIn,
    SuwayomiSourceOut,
    SuwayomiTestIn,
    SuwayomiTestOut,
    WebhookTestIn,
)

router = APIRouter(prefix="/settings", tags=["settings"])

MASK = "••••••••"

# Exact matching includes scheme, port and base path: a reverse proxy can
# route two paths on one host to entirely different services.
SECRET_DESTINATIONS = {
    "webhook_secret": ("webhook_url",),
    "kavita_api_key": ("kavita_url",),
    "qbittorrent_password": ("qbittorrent_url", "qbittorrent_username"),
    "suwayomi_password": ("suwayomi_url", "suwayomi_username"),
}


def retained_secret(current: dict[str, str], key: str, destination: dict[str, str]) -> str:
    if any(destination[k] != current.get(k, "") for k in SECRET_DESTINATIONS[key]):
        raise HTTPException(422, f"Destination changed: re-enter {key} before testing or saving")
    return current.get(key, "")


@router.get("")
async def get_settings(session: AsyncSession = Depends(get_session)) -> dict[str, str]:
    values = await settings_service.get_all(session)
    from ..sources.torznab import mask_indexers

    values["torznab_indexers"] = mask_indexers(values["torznab_indexers"])
    for key in settings_service.SECRET_KEYS:
        if values.get(key):
            values[key] = MASK
    return values


@router.put("")
async def update_settings(
    body: dict[str, str], session: AsyncSession = Depends(get_session)
) -> dict[str, str]:
    # ignore masked secrets that the user did not change
    to_save = {k: v for k, v in body.items() if v != MASK}
    try:
        current = await settings_service.get_all(session)
        if "torznab_indexers" in to_save:
            from ..sources.torznab import restore_keys

            to_save["torznab_indexers"] = restore_keys(to_save["torznab_indexers"], current["torznab_indexers"])
        merged = {**current, **to_save}
        for key, fields in SECRET_DESTINATIONS.items():
            if current.get(key) and key not in to_save:
                retained_secret(current, key, {k: merged[k] for k in fields})
        settings_service.validate(merged)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    # This is a one-shot action. Never store it or return it in GET settings.
    reset = to_save.pop("reset_volume_overrides", "false")
    if reset not in {"true", "false"}:
        raise HTTPException(422, "reset_volume_overrides must be true or false")
    if reset == "true":
        if merged["prefer_complete_volumes"] == current["prefer_complete_volumes"]:
            raise HTTPException(409, "Only reset overrides when changing the global volume preference")
        await session.execute(update(Series).where(
            Series.prefer_complete_volumes.is_not(None),
        ).values(prefer_complete_volumes=None))
    # set_many commits both changes together.
    await settings_service.set_many(session, to_save)
    # apply a changed monitor interval immediately (no restart needed)
    if "monitor_interval_minutes" in to_save:
        from ..jobs.scheduler import reschedule_monitor

        reschedule_monitor(int(to_save["monitor_interval_minutes"]))
    if "import_list_sync_hours" in to_save:
        from ..jobs.scheduler import reschedule_import_lists

        reschedule_import_lists(int(to_save["import_list_sync_hours"]))
    return await get_settings(session)


@router.post("/webhook/test")
async def webhook_test(body: WebhookTestIn, session: AsyncSession = Depends(get_session)):
    secret = body.secret
    if secret == MASK:
        secret = retained_secret(await settings_service.get_all(session), "webhook_secret", {"webhook_url": body.url})
    ok = await notifications.send_webhook(
        body.url, secret, {"app": notifications.APP_NAME, "event": "test", "series_id": 0}
    )
    if not ok:
        raise HTTPException(400, "Webhook endpoint rejected the test event or is unreachable")
    return {"ok": True}


@router.post("/kavita/test", response_model=KavitaTestOut)
async def kavita_test(body: KavitaTestIn, session: AsyncSession = Depends(get_session)):
    """Verify the connection and return the libraries, so the settings page can
    offer real libraries to map root folders onto."""
    api_key = body.api_key
    if api_key == MASK or not api_key:
        api_key = retained_secret(await settings_service.get_all(session), "kavita_api_key", {"kavita_url": body.url})
    try:
        version, libraries = await kavita.test_connection(body.url, api_key)
    except kavita.KavitaError as exc:
        raise HTTPException(400, str(exc)) from exc
    return KavitaTestOut(
        ok=True, version=version,
        libraries=[
            KavitaLibraryOut(id=lib.id, name=lib.name, folders=lib.folders)
            for lib in libraries
        ],
    )


@router.post("/suwayomi/test", response_model=SuwayomiTestOut)
async def suwayomi_test(body: SuwayomiTestIn, session: AsyncSession = Depends(get_session)):
    """Verify the connection and return the sources installed in Suwayomi, so
    the settings page can offer them as Mangarr sources."""
    from ..sources import suwayomi

    password = body.password
    if password == MASK:
        password = retained_secret(await settings_service.get_all(session), "suwayomi_password", {
            "suwayomi_url": body.url, "suwayomi_username": body.username,
        })
    try:
        suwayomi.validate_url(body.url)
        if body.auth not in suwayomi.AUTH_MODES:
            raise ValueError("Unknown Suwayomi login type")
        client = suwayomi.SuwayomiClient(
            suwayomi.Connection(body.url, body.auth, body.username, password))
        version = await client.server_version()
        found = await client.list_sources()
    except (suwayomi.SuwayomiError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return SuwayomiTestOut(
        ok=True, version=version, warning=suwayomi.version_warning(version),
        sources=[
            SuwayomiSourceOut(
                id=str(s["id"]), name=str(s.get("displayName") or s.get("name") or s["id"]),
                lang=str(s.get("lang") or ""), nsfw=s.get("contentWarning") == "NSFW",
                built_in=suwayomi.built_in_twin(str(s.get("name") or "")),
            )
            for s in found
        ],
    )


@router.post("/prowlarr/indexers", response_model=list[ProwlarrIndexerOut])
async def prowlarr_indexers(body: ProwlarrImportIn):
    """List Prowlarr's torrent indexers for the settings page to add. The
    connection itself is not saved."""
    from ..sources.prowlarr import ProwlarrError, list_indexers

    try:
        return await list_indexers(body.url, body.api_key)
    except ProwlarrError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/qbittorrent/test")
async def qbt_test(body: QbtTestIn, session: AsyncSession = Depends(get_session)):
    password = body.password
    if password == MASK:
        password = retained_secret(await settings_service.get_all(session), "qbittorrent_password", {
            "qbittorrent_url": body.url, "qbittorrent_username": body.username,
        })
    try:
        version = await test_connection(body.url, body.username, password)
    except QbtError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "version": version}


@router.get("/image-optimization/sample")
async def image_optimization_sample():
    return await _image_preview({})


@router.post("/image-optimization/preview")
async def image_optimization_preview(body: dict[str, str]):
    allowed = {"image_optimization_enabled", "image_optimization_format",
               "image_optimization_quality", "image_optimization_max_width"}
    if set(body) - allowed:
        raise HTTPException(422, "Only image optimization settings are accepted")
    return await _image_preview(body)


async def _image_preview(values: dict[str, str]):
    from ..download.image_preview import PreviewBusyError, preview_image
    from ..download.images import ImageOptimization

    try:
        policy = ImageOptimization.from_settings(values)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        return await preview_image(policy)
    except PreviewBusyError as exc:
        raise HTTPException(429, "Another preview is being generated; try again shortly",
                            headers={"Retry-After": "1"}) from exc
