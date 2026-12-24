"""The indexers set up in Prowlarr, kept in step with it as Torznab indexers.

They are kept apart from the ones added by hand, which a sync never touches.
Each entry of ``prowlarr_indexers`` holds: ``prowlarr_id`` and ``name``;
``categories``, picked from what the indexer offers, and ``custom``, the user's
own choice instead; ``enabled``, the user's switch, or None while they left it
alone; ``available``, whether it is enabled in Prowlarr; and ``nyaa``, whether
it is the site Mangarr can also search itself. The API key is not repeated in
them, and the address is made from the id, so neither can go stale.
"""

import json
import secrets
from urllib.parse import urlsplit

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from .. import USER_AGENT, settings_service
from ..db import session_scope
from ..jobs.report import TaskReport
from ..models import utcnow
from .base import TorrentIndexer
from .torznab import MAX_INDEXERS, TorznabIndexer

# Comics, then books. Indexers that offer both can file manga under either
# (Knaben does), so both are searched. Prowlarr answers a search in a category
# the indexer lacks with no results and no error, so it has to be one it offers.
CATEGORIES = ("7030", "7000")


class ProwlarrError(RuntimeError):
    """Safe to show: never includes the API key or Prowlarr's response."""


def _categories(indexer: dict) -> str:
    """Which of comics and books the indexer offers, or "" if neither."""
    offered = set()
    for category in (indexer.get("capabilities") or {}).get("categories") or []:
        offered.add(str(category.get("id")))
        offered.update(str(sub.get("id")) for sub in category.get("subCategories") or [])
    return ",".join(c for c in CATEGORIES if c in offered)


def base_url(url: str) -> str:
    base = url.strip().rstrip("/")
    try:
        parts = urlsplit(base)
        parts.port
    except ValueError as exc:
        raise ProwlarrError("Prowlarr URL is not valid") from exc
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.query or parts.fragment:
        raise ProwlarrError("Enter Prowlarr's HTTP(S) address without credentials or query parameters")
    return base


async def list_indexers(base: str, api_key: str) -> list[dict]:
    """Prowlarr's torrent indexers as entries without the user's choices."""
    try:
        # Redirects are refused: following one could hand the key to another host.
        async with httpx.AsyncClient(
            timeout=30, headers={"User-Agent": USER_AGENT, "X-Api-Key": api_key}, trust_env=False,
        ) as client:
            response = await client.get(f"{base}/api/v1/indexer")
    except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
        raise ProwlarrError("Could not reach Prowlarr; check its URL") from exc
    if response.status_code in (401, 403):
        raise ProwlarrError("Prowlarr rejected the API key")
    if response.is_redirect:
        raise ProwlarrError("Prowlarr redirected the request; enter its full address, including any URL base")
    if not response.is_success:
        raise ProwlarrError(f"Prowlarr returned HTTP {response.status_code}")
    try:
        return [
            {
                "prowlarr_id": int(item["id"]), "name": str(item["name"]).strip(),
                "categories": _categories(item), "available": bool(item.get("enable", True)),
                "nyaa": str(item.get("definitionName")).lower() == "nyaasi",
            }
            for item in response.json() if item.get("protocol") == "torrent"
        ]
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ProwlarrError("That address did not answer like Prowlarr; check the URL") from exc


# -------------------------------------------------------------------- sync

def _url(base: str, entry: dict) -> str:
    return f"{base}/{entry['prowlarr_id']}/api"


def _adopt(item: dict, added: dict) -> dict:
    """An indexer the user already added by its address, with their choices.
    7000 is what an earlier import picked, not a choice."""
    custom = added.get("categories", "")
    return {
        "id": added["id"], "enabled": added.get("enabled", True),
        "custom": "" if custom in ("7000", item["categories"]) else custom,
        "search_type": added.get("search_type", "search"),
    }


def without_adopted(by_hand: str, values: dict[str, str]) -> str:
    """The indexers added by hand from a settings form, which may have been
    opened before some of them moved to the ones from Prowlarr."""
    adopted = {e["id"] for e in json.loads(values["prowlarr_indexers"])}
    try:
        return json.dumps([e for e in json.loads(by_hand) if e.get("id") not in adopted])
    except (ValueError, TypeError, AttributeError):
        return by_hand  # rejected when it is validated


def merge(base: str, entries: list[dict], found: list[dict], by_hand: list[dict]) -> tuple[list[dict], list[dict]]:
    """The entries after a sync, and what is left of the ones added by hand.
    Follows additions, renames, disabling and removal in Prowlarr, and keeps
    what the user chose."""
    known = {e["prowlarr_id"]: e for e in entries}
    added = {e["url"].rstrip("/"): e for e in by_hand}
    merged, adopted = [], set()
    for item in found:
        choices = known.get(item["prowlarr_id"])
        if choices is None and (duplicate := added.get(_url(base, item))):
            choices = _adopt(item, duplicate)
            adopted.add(duplicate["id"])
        if not item["categories"] and not (choices and choices["custom"]):
            continue
        choices = choices or {"id": secrets.token_hex(16), "enabled": None, "custom": "", "search_type": "search"}
        merged.append({**item, **{key: choices[key] for key in ("id", "enabled", "custom", "search_type")}})
    left = [e for e in by_hand if e["id"] not in adopted]
    # names tell indexers apart in results and in the history
    names = {e["name"] for e in left}
    for entry in merged:
        name, n = entry["name"], 1
        while entry["name"] in names:
            entry["name"] = f"{name} (Prowlarr{f' {n}' if n > 1 else ''})"
            n += 1
        names.add(entry["name"])
    return merged, left


async def connect(session: AsyncSession, url: str, api_key: str) -> None:
    """Save the connection and copy the indexers. Nothing changes if that
    fails, so a working connection is never replaced by a broken one."""
    base, api_key = base_url(url), api_key.strip()
    found = await list_indexers(base, api_key)
    async with settings_service.editing():
        values = await settings_service.get_all(session)
        entries = json.loads(values["prowlarr_indexers"])
        if values["prowlarr_url"] != base:
            # Another address can be the same Prowlarr or a different one, in
            # which the ids stand for other indexers.
            names = {(i["prowlarr_id"], i["name"]) for i in found}
            entries = [e for e in entries if (e["prowlarr_id"], e["name"]) in names]
        await _save(session, {**values, "prowlarr_url": base, "prowlarr_api_key": api_key}, entries, found)


async def disconnect(session: AsyncSession) -> None:
    async with settings_service.editing():
        await settings_service.set_many(session, {
            key: settings_service.DEFAULTS[key]
            for key in ("prowlarr_url", "prowlarr_api_key", "prowlarr_indexers", "prowlarr_sync")})


async def sync(session: AsyncSession) -> str:
    """Bring the indexers up to date. Returns why that failed, or "". A
    failure is remembered for the settings page and changes nothing else."""
    values = await settings_service.get_all(session)
    connection = (values["prowlarr_url"], values["prowlarr_api_key"])
    error, found = "", []
    try:
        found = await list_indexers(*connection)
    except ProwlarrError as exc:
        error = str(exc)
    async with settings_service.editing():
        values = await settings_service.get_all(session)
        if (values["prowlarr_url"], values["prowlarr_api_key"]) != connection:
            return ""  # connected to another one, or not at all, in the meantime
        if error:
            await settings_service.set_many(session, {
                "prowlarr_sync": json.dumps({**json.loads(values["prowlarr_sync"]), "error": error})})
        else:
            await _save(session, values, json.loads(values["prowlarr_indexers"]), found)
    return error


async def _save(session: AsyncSession, values: dict[str, str], entries: list[dict], found: list[dict]) -> None:
    merged, by_hand = merge(values["prowlarr_url"], entries, found, json.loads(values["torznab_indexers"]))
    used = {e["prowlarr_id"] for e in merged}
    changed = {"prowlarr_indexers": json.dumps(merged), "torznab_indexers": json.dumps(by_hand)}
    for entry, state in states({**values, **changed}):
        if state == "limit" and entry["enabled"] is None:
            # Off for good, or switching one off to make room for another
            # would only let the next in line take its place.
            next(e for e in merged if e["id"] == entry["id"])["enabled"] = False
    await settings_service.set_many(session, {
        "prowlarr_url": values["prowlarr_url"], "prowlarr_api_key": values["prowlarr_api_key"],
        "prowlarr_indexers": json.dumps(merged), "torznab_indexers": changed["torznab_indexers"],
        "prowlarr_sync": json.dumps({
            "at": utcnow().isoformat(), "error": "",
            "unusable": [i["name"] for i in found if i["prowlarr_id"] not in used],
        }),
    })


async def sync_daily() -> TaskReport:
    async with session_scope() as session:
        if not (await settings_service.get_all(session))["prowlarr_url"]:
            return TaskReport("Prowlarr is not connected", "off")
        error = await sync(session)
    return TaskReport(error, "warning") if error else TaskReport()


# --------------------------------------------------------------------- use

def states(values: dict[str, str]) -> list[tuple[dict, str]]:
    """Every indexer with "on", or why it is not searched: "disabled" in
    Prowlarr, "off" by the user, "built_in" while Mangarr searches that site
    itself, or "limit" when enough others are on."""
    entries = json.loads(values.get("prowlarr_indexers", "[]"))
    room = MAX_INDEXERS - len(json.loads(values.get("torznab_indexers", "[]")))
    state = {}
    # those the user switched on come first when there is not room for all
    for entry in sorted(entries, key=lambda e: e["enabled"] is not True):
        if not entry["available"]:
            state[entry["id"]] = "disabled"
        elif entry["enabled"] is False:
            state[entry["id"]] = "off"
        elif entry["enabled"] is None and entry["nyaa"] and values.get("source_nyaa_enabled") == "true":
            state[entry["id"]] = "built_in"
        elif room <= 0:
            state[entry["id"]] = "limit"
        else:
            state[entry["id"]] = "on"
            room -= 1
    return [(entry, state[entry["id"]]) for entry in entries]


def is_full(values: dict[str, str], indexer_id: str) -> bool:
    """Whether switching this indexer on would push out another one."""
    on = [entry["id"] for entry, state in states(values) if state == "on"]
    by_hand = len(json.loads(values["torznab_indexers"]))
    return indexer_id not in on and by_hand + len(on) >= MAX_INDEXERS


def configured_indexers(values: dict[str, str]) -> list[TorrentIndexer]:
    return [
        TorznabIndexer({
            "name": entry["name"], "url": _url(values["prowlarr_url"], entry),
            "api_key": values["prowlarr_api_key"], "search_type": entry["search_type"],
            "categories": entry["custom"] or entry["categories"],
        })
        for entry, state in states(values) if state == "on"
    ]
