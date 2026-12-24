"""Prowlarr connection and its indexers. Every change is saved at once."""

import json
import re

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from .. import settings_service
from ..db import get_session
from ..schemas import ProwlarrConnectionIn, ProwlarrIndexerIn, ProwlarrOut
from ..sources import prowlarr
from ..sources.torznab import CATEGORIES, MAX_INDEXERS
from .settings import MASK, retained_secret

router = APIRouter(prefix="/prowlarr", tags=["prowlarr"])


@router.get("", response_model=ProwlarrOut)
async def get_prowlarr(session: AsyncSession = Depends(get_session)):
    """The connection, without its key, and what became of each indexer."""
    values = await settings_service.get_all(session)
    latest = json.loads(values["prowlarr_sync"])
    return {
        "connected": bool(values["prowlarr_url"]), "url": values["prowlarr_url"],
        "synced_at": latest.get("at"), "error": latest.get("error", ""),
        "unusable": latest.get("unusable", []), "limit": MAX_INDEXERS,
        "indexers": [{
            "id": entry["id"], "name": entry["name"], "state": state,
            "categories": entry["custom"] or entry["categories"], "custom_categories": bool(entry["custom"]),
        } for entry, state in prowlarr.states(values)],
    }


@router.put("", response_model=ProwlarrOut)
async def connect(body: ProwlarrConnectionIn, session: AsyncSession = Depends(get_session)):
    """Connect, or change the address or key. Copies the indexers right away."""
    try:
        url, api_key = prowlarr.base_url(body.url), body.api_key
        if api_key == MASK:
            api_key = retained_secret(
                await settings_service.get_all(session), "prowlarr_api_key", {"prowlarr_url": url})
        await prowlarr.connect(session, url, api_key)
    except prowlarr.ProwlarrError as exc:
        raise HTTPException(400, str(exc)) from exc
    return await get_prowlarr(session)


@router.delete("", response_model=ProwlarrOut)
async def disconnect(session: AsyncSession = Depends(get_session)):
    """Forget the connection and the indexers copied from it."""
    await prowlarr.disconnect(session)
    return await get_prowlarr(session)


@router.post("/sync", response_model=ProwlarrOut)
async def sync(session: AsyncSession = Depends(get_session)):
    """Sync now. `error` says why if that failed; nothing changes then."""
    if not (await settings_service.get_all(session))["prowlarr_url"]:
        raise HTTPException(409, "Connect Prowlarr first")
    await prowlarr.sync(session)
    return await get_prowlarr(session)


@router.patch("/indexers/{indexer_id}", response_model=ProwlarrOut)
async def change_indexer(
    indexer_id: str, body: ProwlarrIndexerIn, session: AsyncSession = Depends(get_session),
):
    if body.categories and not re.fullmatch(CATEGORIES, body.categories):
        raise HTTPException(422, "Categories must be comma-separated numbers")
    async with settings_service.editing():
        values = await settings_service.get_all(session)
        entries = json.loads(values["prowlarr_indexers"])
        entry = next((e for e in entries if e["id"] == indexer_id), None)
        if entry is None:
            raise HTTPException(404, "Prowlarr no longer has that indexer")
        if body.categories is not None:
            entry["custom"] = "" if body.categories == entry["categories"] else body.categories
        if body.enabled is not None:
            if body.enabled and prowlarr.is_full(values, indexer_id):
                raise HTTPException(
                    409, f"Mangarr searches at most {MAX_INDEXERS} indexers. Switch another one off first")
            entry["enabled"] = body.enabled
        await settings_service.set_many(session, {"prowlarr_indexers": json.dumps(entries)})
    return await get_prowlarr(session)
