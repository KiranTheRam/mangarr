"""Request signing and response decoding for the MangaFire JSON API.

MangaFire rejects API calls without a ``vrf`` query parameter (HTTP 403,
"Missing token."), and answers signed calls with an encrypted body.  Its web
client does both in two hooks it registers on its HTTP library::

    http.interceptors.request.use(e => sign(e, ...))
    http.interceptors.response.use(e => decode(e), ...)

The hooks are obfuscated, and their keys are in the page itself; both change
whenever the site ships a new build.

Rather than porting the cipher (and breaking on every rebuild), Mangarr loads
the site's current module into an embedded V8 isolate and calls its hooks.
The isolate has no network, filesystem, or timer access — the script can only
compute — and every call runs under a time and memory cap.  The module is
rediscovered periodically and whenever the API rejects a token.
"""

import asyncio
import base64
import json
import logging
import re
import time
import zlib
from dataclasses import dataclass
from urllib.parse import urlencode, urljoin

import httpx
from py_mini_racer import MiniRacer

from ._mangafire_browser import BROWSER_SHIM

log = logging.getLogger(__name__)

# rebuilds rotate the signing keys; re-read the frontend at least this often
CACHE_SECONDS = 6 * 3600
MAX_MODULES = 25
CALL_TIMEOUT_SECONDS = 5
MAX_MEMORY_BYTES = 256 * 1024 * 1024
MAX_RESPONSE_BYTES = 32 * 1024 * 1024

_SCRIPT_SRC = re.compile(r"<script\b[^>]*\bsrc=[\"']([^\"']+\.js[^\"']*)[\"']", re.I)
_PAGE_VALUE = re.compile(r"""\bwindow\.(__\w+)\s*=\s*("(?:[^"\\]|\\.)*")\s*;""")
_REQUEST_HOOK = re.compile(r"\.interceptors\.request\.use\(\(?(\w+)\)?=>([\w$]+)\(\1\b")
# the site's own callbacks may run first: e=>(checkBuild(e),decode(e))
_RESPONSE_HOOK = re.compile(
    r"\.interceptors\.response\.use\(\(?(\w+)\)?=>\(?(?:[\w$]+\(\1\),)*([\w$]+)\(\1\)"
)
_RELATIVE_IMPORT = re.compile(
    r"""(?:\bfrom\s*|\bimport\s*\(?\s*)["'](\.{1,2}/[^"']+\.js)["']"""
)
# bundles put their imports first and their exports last
_LEADING_IMPORT = re.compile(
    r"""\s*import\s*(?:\{([^{}]*)\}\s*from\s*)?["'](\.{1,2}/[^"']+\.js)["']\s*;?"""
)
_TRAILING_EXPORT = re.compile(r"export\s*\{([^{}]*)\}\s*;?\s*$")
_ZLIB_WINDOW = {"gzip": 31, "deflate": 15, "deflate-raw": -15}


class MangaFireTokenError(RuntimeError):
    """The site's request script could not be found or run."""


@dataclass(frozen=True)
class SignedRequest:
    url: str
    # The answer can only be read by the script that signed the request.
    context: MiniRacer | None = None


async def _run(context: MiniRacer, code: str):
    return await asyncio.wait_for(
        context.eval_cancelable(code), timeout=CALL_TIMEOUT_SECONDS
    )


def _bindings(names: str) -> list[tuple[str, str]]:
    """``a as b,c`` → [(a, b), (c, c)]"""
    pairs = []
    for item in filter(None, (part.strip() for part in names.split(","))):
        source, _, target = item.partition(" as ")
        pairs.append((source.strip(), target.strip() or source.strip()))
    return pairs


def _split_imports(source: str) -> tuple[list[tuple[str, list[tuple[str, str]]]], str]:
    imports, at = [], 0
    while match := _LEADING_IMPORT.match(source, at):
        imports.append((match[2], _bindings(match[1] or "")))
        at = match.end()
    return imports, source[at:]


def _as_function(url: str, source: str) -> str:
    """An ES module as a script that files its exports under ``modules[url]``."""
    imports, body = _split_imports(source.strip())
    lines = [
        "const {%s}=modules[%s];" % (
            ",".join(f"{json.dumps(name)}:{local}" for name, local in names),
            json.dumps(urljoin(url, path)),
        )
        for path, names in imports if names
    ]
    export = _TRAILING_EXPORT.search(body)
    exported = _bindings(export[1]) if export else []
    if export:
        body = body[:export.start()]
    result = ",".join(f"{json.dumps(name)}:{local}" for local, name in exported)
    return "modules[%s]=(function(){%s%s\n;return {%s};})();true" % (
        json.dumps(url), "".join(lines), body, result,
    )


class MangaFireSigner:
    """Signs requests and reads responses using the site's own script."""

    def __init__(self, base_url: str) -> None:
        self._base_url = base_url.rstrip("/") + "/"
        self._context: MiniRacer | None = None
        self._loaded_at = 0.0
        self._lock = asyncio.Lock()
        self._call_lock = asyncio.Lock()

    def invalidate(self) -> None:
        """Forget the loaded module (e.g. after the API rejected a token)."""
        self._context = None
        self._loaded_at = 0.0

    async def sign(
        self, client: httpx.AsyncClient, url: str, params: dict | None = None
    ) -> SignedRequest:
        """The URL to request in place of ``url`` with ``params``."""
        if params:
            url = f"{url}?{urlencode(params)}"
        path = "/" + url.removeprefix(self._base_url)
        request = json.dumps({"method": "get", "url": path, "baseURL": ""})
        context = await self._ensure_loaded(client)
        signed = await self._call(
            context,
            f"signRequest(Object.assign({request},{{headers:makeHeaders({{}})}}),"
            f"function(){{return {json.dumps(path)}}}).then(function(r){{return r.url}})",
        )
        if not isinstance(signed, str) or not signed or signed == path:
            self.invalidate()
            raise MangaFireTokenError("MangaFire's script returned the request unsigned")
        signed = urljoin(self._base_url, signed)
        if not signed.startswith(self._base_url):
            self.invalidate()
            raise MangaFireTokenError("MangaFire's script pointed the request at another site")
        return SignedRequest(signed, context)

    async def decode(self, request: SignedRequest, response: httpx.Response) -> dict:
        """The JSON document in an API response, decrypted if need be."""
        if "x-enc" not in response.headers or request.context is None:
            return response.json()
        headers = {name: value for name, value in response.headers.items()
                   if name.startswith("x-") or name == "content-type"}
        body = json.dumps(base64.b64encode(response.content).decode())
        return await self._call(
            request.context,
            f"decodeResponse({{status:{response.status_code},"
            f"headers:makeHeaders({json.dumps(headers)}),"
            f"config:{{url:{json.dumps(request.url)},responseType:'arraybuffer'}},"
            f"data:Uint8Array.from(atob({body}),function(c){{return c.charCodeAt(0)}}).buffer}})"
            ".then(function(r){return r.data})",
        )

    async def _call(self, context: MiniRacer, expression: str):
        """Await a promise in the isolate and return its value."""
        # A shared isolate must finish one call before starting the next.
        async with self._call_lock:
            try:
                await _run(
                    context,
                    "globalThis.outcome=null;inflating=null;"
                    f"Promise.resolve().then(function(){{return {expression}}}).then("
                    "function(v){outcome=JSON.stringify({value:v})},"
                    "function(e){outcome=JSON.stringify({error:String(e)})});true",
                )
                if pending := await _run(
                    context, "inflating&&JSON.stringify([inflating.format,inflating.data])"
                ):
                    text = _inflate(*json.loads(pending))
                    await _run(context, f"inflating.resolve({json.dumps(text)});true")
                outcome = json.loads(await _run(context, "outcome") or "{}")
            except Exception as exc:
                self.invalidate()
                raise MangaFireTokenError(f"MangaFire's script failed: {exc}") from exc
        if "value" not in outcome:
            self.invalidate()
            raise MangaFireTokenError(
                f"MangaFire's script failed: {outcome.get('error', 'no result')}"
            )
        return outcome["value"]

    async def _ensure_loaded(self, client: httpx.AsyncClient) -> MiniRacer:
        async with self._lock:
            fresh = time.monotonic() - self._loaded_at < CACHE_SECONDS
            if self._context is None or not fresh:
                self._context, module_url = await self._load(client)
                self._loaded_at = time.monotonic()
                log.info("loaded MangaFire request script %s", module_url)
            return self._context

    async def _load(self, client: httpx.AsyncClient) -> tuple[MiniRacer, str]:
        try:
            page_values, hooks, modules = await self._fetch_modules(client)
        except httpx.HTTPError as exc:
            detail = (
                f"HTTP {exc.response.status_code}"
                if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
            )
            message = (
                f"could not fetch MangaFire's frontend ({detail}); "
                "check source routing and site availability"
            )
            # Keep retry classification without retaining proxy credentials in
            # an exception message or the displayed cause chain.
            if isinstance(exc, httpx.HTTPStatusError):
                cause = httpx.HTTPStatusError(
                    message, request=exc.request, response=exc.response
                )
            else:
                cause = httpx.TransportError(message)
            raise MangaFireTokenError(message) from cause
        context = MiniRacer()
        context.set_hard_memory_limit(MAX_MEMORY_BYTES)
        setup = f"globalThis.location=document.location=new URL({json.dumps(self._base_url)});"
        setup += "".join(
            f"window[{json.dumps(name)}]={json.dumps(value)};"
            for name, value in page_values.items()
        )
        try:
            await _run(context, f"{BROWSER_SHIM}\n{setup}globalThis.modules={{}};true")
            for url, source in modules:
                await _run(context, _as_function(url, source))
            ready = await _run(context, "".join(
                f"globalThis.{name}=modules[{json.dumps(url)}][{json.dumps(export)}];"
                for name, (url, export) in hooks.items()
            ) + "typeof signRequest==='function'&&typeof decodeResponse==='function'")
        except Exception as exc:
            raise MangaFireTokenError(
                f"MangaFire's request script failed to load: {exc}"
            ) from exc
        if ready is not True:
            raise MangaFireTokenError("MangaFire's request script no longer exports its hooks")
        return context, hooks["signRequest"][0]

    async def _fetch_modules(self, client: httpx.AsyncClient) -> tuple[
        dict[str, str], dict[str, tuple[str, str]], list[tuple[str, str]]
    ]:
        """The page's values, which module exports each hook, and the modules
        to load for them, dependencies first."""
        response = await client.get(self._base_url, headers={"Accept": "text/html"})
        response.raise_for_status()
        page_values = {name: json.loads(value) for name, value in _PAGE_VALUE.findall(response.text)}
        scripts: dict[str, str] = {}

        async def fetch(url: str) -> str:
            if url not in scripts:
                if len(scripts) >= MAX_MODULES:
                    raise MangaFireTokenError("MangaFire's request script has too many parts")
                script = await client.get(url, headers={"Accept": "*/*"})
                script.raise_for_status()
                scripts[url] = script.text
            return scripts[url]

        # Walk the page's scripts until one registers the hooks.
        queue = [urljoin(self._base_url, src) for src in _SCRIPT_SRC.findall(response.text)]
        while queue and len(scripts) < MAX_MODULES:
            url = queue.pop(0)
            if url in scripts:
                continue
            source = await fetch(url)
            request, answer = _REQUEST_HOOK.search(source), _RESPONSE_HOOK.search(source)
            if request and answer:
                break
            queue.extend(urljoin(url, path) for path in _RELATIVE_IMPORT.findall(source))
        else:
            raise MangaFireTokenError(
                f"no MangaFire script signs requests (checked {len(scripts)} modules)"
            )
        exports = {
            local: (urljoin(url, path), name)
            for path, names in _split_imports(source)[0] for name, local in names
        }
        try:
            hooks = {"signRequest": exports[request[2]], "decodeResponse": exports[answer[2]]}
        except KeyError as exc:
            raise MangaFireTokenError(
                f"cannot tell where MangaFire's request hook {exc} comes from"
            ) from exc

        ordered: dict[str, str] = {}
        visiting: set[str] = set()

        async def collect(module: str) -> None:
            if module in visiting:
                return
            visiting.add(module)
            text = await fetch(module)
            for path, _ in _split_imports(text)[0]:
                await collect(urljoin(module, path))
            ordered[module] = text

        for module, _ in hooks.values():
            await collect(module)
        return page_values, hooks, list(ordered.items())


def _inflate(format_name: str, data: str) -> str:
    """Unpack a response body, bounded so a tiny one can't fill the memory."""
    unpacker = zlib.decompressobj(_ZLIB_WINDOW[format_name])
    text = unpacker.decompress(base64.b64decode(data), MAX_RESPONSE_BYTES)
    if not unpacker.eof:
        raise ValueError("response is incomplete or too large")
    return text.decode()
