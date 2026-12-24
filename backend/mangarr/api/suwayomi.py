"""Suwayomi connection, extension stores and sites. Every change is saved at
once and answered with the new overview; none of it goes through PUT /settings."""

from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from .. import settings_service
from ..db import get_session
from ..schemas import (
    SuwayomiAddIn,
    SuwayomiAddOut,
    SuwayomiConnectionIn,
    SuwayomiExtensionsOut,
    SuwayomiOut,
    SuwayomiSourceOut,
    SuwayomiStoreIn,
    SuwayomiSwitchIn,
    SuwayomiUpdateIn,
)
from ..sources import suwayomi, suwayomi_sites as sites
from .settings import MASK, retained_secret

router = APIRouter(prefix="/suwayomi", tags=["suwayomi"])


@contextmanager
def _explained() -> Iterator[None]:
    """Suwayomi's errors, whose text never quotes an extension or a store."""
    try:
        yield
    except (suwayomi.SuwayomiError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


async def _connected(session: AsyncSession) -> tuple[dict[str, str], suwayomi.SuwayomiClient]:
    values = await settings_service.get_all(session)
    client = suwayomi.client_for(values)
    if client is None:
        raise HTTPException(409, "Connect Suwayomi first")
    return values, client


@router.get("", response_model=SuwayomiOut)
async def get_overview(session: AsyncSession = Depends(get_session)):
    """The connection, extension stores and added sites, and what is missing."""
    return await sites.overview(await settings_service.get_all(session))


@router.put("/connection", response_model=SuwayomiOut)
async def set_connection(body: SuwayomiConnectionIn, session: AsyncSession = Depends(get_session)):
    """Connect to a Suwayomi of the user's own, saved only if it answers. An
    empty address goes back to the one from the environment."""
    url = body.url.strip()
    if not url:
        saved = {"suwayomi_url": "", "suwayomi_auth": "none", "suwayomi_username": "", "suwayomi_password": ""}
    else:
        password = body.password
        if password == MASK:
            password = retained_secret(await settings_service.get_all(session), "suwayomi_password", {
                "suwayomi_url": url, "suwayomi_username": body.username,
            })
        with _explained():
            suwayomi.validate_url(url)
            if body.auth not in suwayomi.AUTH_MODES:
                raise ValueError("Unknown Suwayomi login type")
            client = suwayomi.SuwayomiClient(suwayomi.Connection(url, body.auth, body.username, password))
            await client.server_version()
            await client.list_sources()  # unlike the version, this needs the login
        saved = {"suwayomi_url": url, "suwayomi_auth": body.auth,
                 "suwayomi_username": body.username, "suwayomi_password": password}
    async with settings_service.editing():
        await settings_service.set_many(session, saved)
    return await get_overview(session)


@router.post("/stores", response_model=SuwayomiOut)
async def add_store(body: SuwayomiStoreIn, session: AsyncSession = Depends(get_session)):
    _, client = await _connected(session)
    with _explained():
        await sites.add_store(client, body.url)
    return await get_overview(session)


# not DELETE with the address in the URL: that would end up in access logs
@router.post("/stores/remove", response_model=SuwayomiOut)
async def remove_store(body: SuwayomiStoreIn, session: AsyncSession = Depends(get_session)):
    _, client = await _connected(session)
    with _explained():
        await sites.remove_store(client, body.url)
    return await get_overview(session)


@router.get("/extensions", response_model=SuwayomiExtensionsOut)
async def find_extensions(
    query: str = "", language: str = "", page: int = 1, adult: bool = False,
    session: AsyncSession = Depends(get_session),
):
    """Search the extensions the stores offer."""
    values, client = await _connected(session)
    with _explained():
        return await sites.find_extensions(
            client, values, query=query, language=language, page=page, adult=adult)


@router.get("/extensions/{pkg}/sources", response_model=list[SuwayomiSourceOut])
async def extension_sources(pkg: str, session: AsyncSession = Depends(get_session)):
    """The sites of an installed extension, one per language."""
    values, client = await _connected(session)
    with _explained():
        return await sites.extension_sources(client, values, pkg)


@router.post("/extensions/update", response_model=SuwayomiOut)
async def update_extensions(body: SuwayomiUpdateIn, session: AsyncSession = Depends(get_session)):
    """Update one extension, or every one that Mangarr's sites use."""
    _, client = await _connected(session)
    pkgs = [body.pkg] if body.pkg else sorted({
        site["pkg"] for site in (await get_overview(session))["sites"] if site["update"]})
    with _explained():
        await sites.update_extensions(client, pkgs)
    return await get_overview(session)


@router.post("/sites", response_model=SuwayomiAddOut)
async def add_site(body: SuwayomiAddIn, session: AsyncSession = Depends(get_session)):
    """Install an extension if needed, add its site and start checking it.
    `choices` is filled, and nothing added, if the user has to pick a language."""
    values, client = await _connected(session)
    with _explained():
        choices = await sites.add_sites(
            session, client, body.pkg, body.language or values["mangadex_language"], body.source_ids)
    return {"choices": choices, "overview": await get_overview(session)}


@router.patch("/sites/{source_id}", response_model=SuwayomiOut)
async def switch_site(source_id: str, body: SuwayomiSwitchIn, session: AsyncSession = Depends(get_session)):
    if not await sites.switch_site(session, source_id, enabled=body.enabled, auto_link=body.auto_link):
        raise HTTPException(404, "That site is no longer added")
    return await get_overview(session)


@router.post("/sites/{source_id}/check", response_model=SuwayomiOut, status_code=202)
async def check_site(source_id: str, session: AsyncSession = Depends(get_session)):
    """Start reading a page from the site. The overview shows the result."""
    values, _ = await _connected(session)
    if suwayomi.PREFIX + source_id not in suwayomi.labels(values):
        raise HTTPException(404, "That site is no longer added")
    sites.start_check(source_id)
    return await get_overview(session)


@router.delete("/sites/{source_id}", response_model=SuwayomiOut)
async def remove_site(source_id: str, session: AsyncSession = Depends(get_session)):
    values = await settings_service.get_all(session)
    if not await sites.remove_site(session, suwayomi.client_for(values), source_id):
        raise HTTPException(404, "That site is no longer added")
    return await get_overview(session)
