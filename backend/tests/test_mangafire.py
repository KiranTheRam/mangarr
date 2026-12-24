import base64
import hashlib
import hmac
import zlib

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from mangarr.api.search import search_releases
from mangarr.models import Base, Chapter, Series
from mangarr.sources import _mangafire_vrf, registry
from mangarr.sources._mangafire_vrf import MangaFireSigner, MangaFireTokenError, SignedRequest
from mangarr.sources.mangafire import (
    API_URL,
    BASE_URL,
    MangaFireSource,
    canonical_chapter_number,
)


class StubSigner:
    def __init__(self):
        self.signed = []
        self.invalidated = 0

    async def sign(self, client, url, params=None):
        self.signed.append((url.removeprefix(API_URL), dict(params or {})))
        query = httpx.QueryParams({**(params or {}), "vrf": f"vrf-{len(self.signed)}"})
        return SignedRequest(f"{url}?{query}")

    async def decode(self, request, response):
        return response.json()

    def invalidate(self):
        self.invalidated += 1


def test_canonical_number_only_repairs_positional_official_entries():
    assert canonical_chapter_number(97.01, "Class 98: Graduation") == 98
    assert canonical_chapter_number(0.01, "Class 2: Introduction") == 2
    assert canonical_chapter_number(0.02, "Class 3: The Perfect Time to Help Out") == 3
    assert canonical_chapter_number(0.1, "Class 11: Assembly Time") == 11
    assert canonical_chapter_number(0, "Class 1: Killing Time in Homeroom") == 1
    assert canonical_chapter_number(0, "Chapter 0: Prologue") == 0
    assert canonical_chapter_number(180.9, "Class 180.9") == 180.9
    assert canonical_chapter_number(97.83, "Final Class: Time to Kill") == 97.83
    assert canonical_chapter_number(105, "Chapter 104-105") == 105
    assert canonical_chapter_number(60.5, "Chapter 60: Bonus") == 60.5


@respx.mock
async def test_search_series_uses_json_api():
    respx.get(f"{API_URL}/titles").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "z2ol",
                        "slug": "assassination-classroom",
                        "title": "Assassination Classroom",
                        "url": "/title/z2ol-assassination-classroom",
                    }
                ]
            },
        )
    )
    source = MangaFireSource(signer=StubSigner())
    results = await source.search_series("Assassination Classroom")

    assert [(item.external_id, item.title) for item in results] == [
        ("z2ol", "Assassination Classroom")
    ]
    assert results[0].url.endswith("/title/z2ol-assassination-classroom")


@respx.mock
async def test_list_chapters_keeps_decimals_and_prefers_the_official_edition():
    route = respx.get(f"{API_URL}/titles/z2ol/chapters")
    route.side_effect = [
        httpx.Response(200, json={
            "data": [
                {"id": "a0", "number": 0, "name": "Volume 14: Full Volume", "language": "en"},
                {"id": "a1", "number": 15.5, "name": "Fan title", "language": "en", "type": "unofficial"},
                {"id": "a2", "number": 15.5, "name": "Spanish", "language": "es", "type": "official"},
                {"id": "a3", "number": 0.01, "name": "Omake", "language": "en"},
                {"id": "a4", "number": 0.01, "name": "Class 2: Real title", "language": "en"},
            ],
            "meta": {"page": 1, "has_more": True},
        }),
        httpx.Response(200, json={
            "data": [
                {"id": "b1", "number": 15.5, "name": "(1r0n)", "language": "en", "type": "official"},
                {"id": "b2", "number": 16.5, "name": None, "language": "en", "type": "unofficial"},
                {"id": "b3", "number": 16.5, "name": "Later copy", "language": "en", "type": "unofficial"},
            ],
            "meta": {"page": 2, "has_more": False},
        }),
    ]
    source = MangaFireSource(signer=StubSigner())
    chapters = await source.list_chapters("z2ol")

    assert [(chapter.number, chapter.external_id, chapter.title) for chapter in chapters] == [
        (0.01, "a3", "Omake"),
        (2.0, "a4", "Class 2: Real title"),
        (15.5, "b1", ""),
        (16.5, "b2", ""),
    ]
    assert [call.request.url.params["page"] for call in route.calls] == ["1", "2"]


@respx.mock
async def test_get_pages_reads_reader_payload():
    respx.get(f"{API_URL}/chapters/nd22yy").respond(json={"data": {"pages": {"items": [
        {"url": "https://cdn/1.jpg", "width": 1122, "height": 1600}, {"url": "https://cdn/2.jpg"},
    ]}}})
    source = MangaFireSource(signer=StubSigner())
    assert await source.get_pages("nd22yy") == ["https://cdn/1.jpg", "https://cdn/2.jpg"]


@respx.mock
async def test_api_calls_carry_a_vrf_token():
    route = respx.get(f"{API_URL}/titles").mock(
        return_value=httpx.Response(200, json={"data": []})
    )
    signer = StubSigner()
    source = MangaFireSource(signer=signer)
    await source.search_series("Berserk")

    assert signer.signed == [("/titles", {"keyword": "Berserk", "limit": 10})]
    assert route.calls.last.request.url.params["vrf"] == "vrf-1"
    assert route.calls.last.request.url.params["keyword"] == "Berserk"


@respx.mock
async def test_rejected_token_reloads_signer_and_retries_once():
    route = respx.get(f"{API_URL}/chapters/10")
    route.side_effect = [
        httpx.Response(403, json={"message": "Missing token."}),
        httpx.Response(200, json={"data": {"pages": {"items": [{"url": "https://cdn/1.jpg"}]}}}),
    ]
    signer = StubSigner()
    source = MangaFireSource(signer=signer)

    assert await source.get_pages("10") == ["https://cdn/1.jpg"]
    assert signer.invalidated == 1
    assert [call.request.url.params["vrf"] for call in route.calls] == ["vrf-1", "vrf-2"]


@respx.mock
async def test_other_403s_are_not_retried():
    route = respx.get(f"{API_URL}/chapters/10").mock(
        return_value=httpx.Response(403, text="<html>Cloudflare</html>")
    )
    signer = StubSigner()
    source = MangaFireSource(signer=signer)

    with pytest.raises(httpx.HTTPStatusError):
        await source.get_pages("10")
    assert route.call_count == 1 and signer.invalidated == 0


# A stand-in for the site's request script: ES modules with minified exports,
# signing with HMAC-SHA256 and packing answers with AES-GCM + deflate, keyed by a
# value in the page. Two hex digits per byte keep the fixture readable.
KEY = bytes(range(32))
IV = bytes(range(12))
# AES-256-GCM of raw-deflated JSON under KEY and IV, made with Node's crypto
SEALED = bytes.fromhex(
    "ec549c52e9ac96a907efc141fdb8ca3fa9fdb3fda1a90e56f14b2ccc181b9dc01363fde9badf25d70f78c31ff9"
    "742a9d34813a8d9e9b6071f61cb0868c03108a4436b943"
)

FAKE_MAIN = (
    'import{a as r}from"./rolldown-runtime.js";import{h as M,q as te,x as ee}from"./polyfill-x.js";'
    "var de=ee.create({baseURL:`/api/v2`});"
    "de.interceptors.request.use(e=>M(e,e=>de.getUri(e))),"
    "de.interceptors.response.use(e=>(ae(e),te(e)),e=>(N(e),Promise.reject(e)));"
)
FAKE_SCRIPT = """
import{e as hex}from"./rolldown-runtime.js";
const raw=hex(window.__config);
async function sign(config,uri){
  const url=new URL(uri(config),location.href),text=new TextEncoder();
  const key=await crypto.subtle.importKey('raw',raw,{name:'HMAC',hash:'SHA-256'},false,['sign']);
  const mac=await crypto.subtle.sign('HMAC',key,text.encode(url.pathname+url.search));
  const vrf=Array.from(new Uint8Array(mac)).map(b=>b.toString(16).padStart(2,'0')).join('');
  return{...config,url:url.href+(url.search?'&':'?')+'vrf='+vrf};
}
async function open(response){
  if(response.headers.get('x-enc')!=='1')return response;
  const key=await crypto.subtle.importKey('raw',raw,{name:'AES-GCM'},false,['decrypt']);
  const iv=new Uint8Array(response.data,0,12),body=new Uint8Array(response.data,12);
  const packed=await crypto.subtle.decrypt({name:'AES-GCM',iv},key,body);
  const stream=new Blob([packed]).stream().pipeThrough(new DecompressionStream('deflate-raw'));
  return{...response,data:JSON.parse(await new Response(stream).text())};
}
export{sign as h,open as q,raw as x};
"""


def _mock_frontend(script=FAKE_SCRIPT, main=FAKE_MAIN):
    respx.get(f"{BASE_URL}/").respond(200, text=(
        f'<html><script>window.__config = "{KEY.hex()}";</script>'
        '<script type="module" src="https://cdn.test/build/main-abc.js"></script></html>'
    ))
    respx.get("https://cdn.test/build/main-abc.js").respond(200, text=main)
    respx.get("https://cdn.test/build/rolldown-runtime.js").respond(200, text=(
        "var t=s=>Uint8Array.from(s.match(/../g),h=>parseInt(h,16)),n=1;export{n as a,t as e};"
    ))
    return respx.get("https://cdn.test/build/polyfill-x.js").respond(200, text=script)


@respx.mock
async def test_interactive_search_offers_the_reported_mangafire_decimal_chapters(monkeypatch):
    _mock_frontend()
    source = MangaFireSource()
    monkeypatch.setattr(registry, "enabled_direct_sources", lambda values: [source])
    title = "Suupaa no Ura de Yani Suu Hanashi"
    alternate = "Super no Ura de Yani Suu Futari"
    chapters = [(57, 9323705), (57.1, 9147226), (57.2, 9147227), (57.3, 9147228)]
    respx.get(f"{API_URL}/titles").respond(200, json={"data": [{"id": "52oqq", "title": alternate}]})
    listing = respx.get(f"{API_URL}/titles/52oqq/chapters").respond(200, json={
        "data": [{"id": item_id, "number": number, "language": "en", "name": "57th Smoke"}
                  for number, item_id in chapters],
        "meta": {"has_more": False},
    })
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            series = Series(title=title, alt_titles=alternate, chapters=[
                Chapter(number=number, downloaded=number == 57) for number, _ in chapters
            ])
            session.add(series)
            await session.commit()

            releases = await search_releases(
                chapter_id=[chapter.id for chapter in series.chapters if not chapter.downloaded],
                include_torrents=False, session=session,
            )

        assert [(release.chapter_number, release.external_id) for release in releases] == [
            (number, str(item_id)) for number, item_id in chapters[1:]
        ]
        assert listing.calls.last.request.url.params["vrf"]
    finally:
        await engine.dispose()


def _vrf(target: str) -> str:
    return hmac.new(KEY, target.encode(), hashlib.sha256).hexdigest()


@respx.mock
async def test_signer_runs_the_sites_own_script():
    script_route = _mock_frontend()
    signer = MangaFireSigner(BASE_URL)
    async with httpx.AsyncClient() as client:
        signed = await signer.sign(client, f"{API_URL}/titles", {"page": 2, "keyword": "ワン & It's"})
        bare = await signer.sign(client, f"{API_URL}/chapters/1")

    url = httpx.URL(signed.url)
    assert str(url).startswith(f"{API_URL}/titles?")
    assert (url.params["page"], url.params["keyword"]) == ("2", "ワン & It's")
    query = signed.url.split("?", 1)[1].rsplit("&vrf=", 1)[0]
    assert url.params["vrf"] == _vrf(f"/api/v2/titles?{query}")
    assert bare.url == f"{API_URL}/chapters/1?vrf={_vrf('/api/v2/chapters/1')}"
    # the loaded script is cached between calls
    assert script_route.call_count == 1


@respx.mock
async def test_encrypted_answers_are_decoded():
    _mock_frontend()
    respx.get(f"{API_URL}/titles").respond(200, content=IV + SEALED, headers={"x-enc": "1"})
    results = await MangaFireSource().search_series("Blame!")
    assert [(item.external_id, item.title) for item in results] == [("vq4l", "Blame! ブラム")]


@respx.mock
async def test_tampered_answers_are_refused_and_reload_the_script():
    script_route = _mock_frontend()
    broken = IV + bytes([SEALED[0] ^ 1]) + SEALED[1:]
    route = respx.get(f"{API_URL}/titles").respond(200, content=broken, headers={"x-enc": "1"})
    source = MangaFireSource()
    with pytest.raises(MangaFireTokenError, match="authentication failed"):
        await source.search_series("Blame!")
    route.respond(200, content=IV + SEALED, headers={"x-enc": "1"})
    assert len(await source.search_series("Blame!")) == 1
    assert script_route.call_count == 2


def test_oversized_answers_are_refused(monkeypatch):
    monkeypatch.setattr(_mangafire_vrf, "MAX_RESPONSE_BYTES", 100)
    packer = zlib.compressobj(wbits=-15)
    packed = base64.b64encode(packer.compress(b"a" * 1000) + packer.flush()).decode()
    with pytest.raises(ValueError, match="too large"):
        _mangafire_vrf._inflate("deflate-raw", packed)


@pytest.mark.parametrize("script, message", [
    ("var h=async c=>c;export{h,h as q};", "unsigned"),
    ("var h=async c=>({...c,url:'https://elsewhere.test/x'});export{h,h as q};", "another site"),
    ("var h=async()=>{throw new Error('changed')};export{h,h as q};", "changed"),
    ("var h=1;export{h,h as q};", "no longer exports"),
    ("while(true);export{x as h,x as q};", "failed to load"),
])
@respx.mock
async def test_signer_reports_a_script_it_cannot_use(monkeypatch, script, message):
    monkeypatch.setattr(_mangafire_vrf, "CALL_TIMEOUT_SECONDS", 0.5)
    _mock_frontend(script)
    async with httpx.AsyncClient() as client:
        with pytest.raises(MangaFireTokenError, match=message):
            await MangaFireSigner(BASE_URL).sign(client, f"{API_URL}/titles", {"keyword": "x"})


@respx.mock
async def test_signer_reports_a_missing_request_script():
    _mock_frontend(main="var a=1;")
    async with httpx.AsyncClient() as client:
        with pytest.raises(MangaFireTokenError, match="no MangaFire script signs requests"):
            await MangaFireSigner(BASE_URL).sign(client, f"{API_URL}/titles", {"keyword": "x"})


@respx.mock
async def test_series_details_credits():
    respx.get(f"{API_URL}/titles/z2ol").respond(json={"data": {
        "title": "One Piece", "authors": [{"name": "Oda Eiichirou"}],
        "artists": [{"name": "Oda Eiichirou"}, {"name": "Artist"}],
    }})
    source = MangaFireSource(signer=StubSigner())
    assert (await source.get_series_details("z2ol")).authors == "Oda Eiichirou\nArtist"
