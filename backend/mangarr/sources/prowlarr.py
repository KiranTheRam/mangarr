"""One-time import of the indexers set up in Prowlarr as Torznab indexers."""
from urllib.parse import urlsplit

import httpx

from .. import USER_AGENT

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


async def list_indexers(url: str, api_key: str) -> list[dict]:
    """Prowlarr's torrent indexers, as name, Torznab URL, category and state."""
    base = url.strip().rstrip("/")
    try:
        parts = urlsplit(base)
        parts.port
    except ValueError as exc:
        raise ProwlarrError("Prowlarr URL is not valid") from exc
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.query or parts.fragment:
        raise ProwlarrError("Enter Prowlarr's HTTP(S) address without credentials or query parameters")
    try:
        # Redirects are refused: following one could hand the key to another host.
        async with httpx.AsyncClient(
            timeout=30, headers={"User-Agent": USER_AGENT, "X-Api-Key": api_key.strip()}, trust_env=False,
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
                "name": str(item["name"]), "url": f"{base}/{int(item['id'])}/api",
                "categories": _categories(item), "enabled": bool(item.get("enable", True)),
            }
            for item in response.json() if item.get("protocol") == "torrent"
        ]
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ProwlarrError("That address did not answer like Prowlarr; check the URL") from exc
