from datetime import datetime, timezone

import httpx
import pytest
import respx

from mangarr.sources import asura
from mangarr.sources.asura import API_URL as ASURA_API, AsuraSource
from mangarr.sources.mangaplus import API_URL as MP_API, MangaPlusError, MangaPlusSource, _xor_decrypt
from mangarr.sources.tcbscans import BASE_URL as TCB_URL, TCBScansSource

# ------------------------------------------------------------------ MangaPlus

def _pb_varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7f:
        out.append((value & 0x7f) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _pb_int(number: int, value: int) -> bytes:
    return _pb_varint(number << 3) + _pb_varint(value)


def _pb_bytes(number: int, value: bytes) -> bytes:
    return _pb_varint((number << 3) | 2) + _pb_varint(len(value)) + value


def _pb_text(number: int, value: str) -> bytes:
    return _pb_bytes(number, value.encode())


def _pb_response(success_field: int, payload: bytes) -> bytes:
    return _pb_bytes(1, _pb_bytes(success_field, payload))

def test_xor_decrypt_roundtrip():
    key = "a1b2c3d4"
    plain = b"the quick brown fox jumps over 13 lazy dogs"
    encrypted = _xor_decrypt(plain, key)
    assert encrypted != plain
    assert _xor_decrypt(encrypted, key) == plain  # XOR is symmetric


def test_xor_decrypt_empty_key_is_identity():
    assert _xor_decrypt(b"abc", "") == b"abc"


@respx.mock
async def test_mangaplus_error_raises():
    src = MangaPlusSource(client=httpx.AsyncClient())
    popup = _pb_text(1, "Account Banned")
    error = _pb_bytes(2, popup)
    respx.get(f"{MP_API}/title_detailV3").respond(
        content=_pb_bytes(2, error)
    )
    with pytest.raises(MangaPlusError, match="Account Banned"):
        await src.list_chapters("100294")


@respx.mock
async def test_mangaplus_list_chapters():
    src = MangaPlusSource(client=httpx.AsyncClient())
    chapter_1 = _pb_int(2, 1001) + _pb_text(3, "#1") + _pb_text(4, "Start")
    chapter_2 = _pb_int(2, 1002) + _pb_text(3, "#2")
    chapter_50 = _pb_int(2, 1050) + _pb_text(3, "#50") + _pb_text(4, "Latest")
    group = (
        _pb_bytes(2, chapter_1)
        + _pb_bytes(2, chapter_2)
        + _pb_bytes(4, chapter_50)
    )
    detail = _pb_bytes(28, group)
    respx.get(f"{MP_API}/title_detailV3").respond(
        content=_pb_response(8, detail)
    )
    chapters = await src.list_chapters("100294")
    assert [c.number for c in chapters] == [1.0, 2.0, 50.0]
    assert chapters[0].external_id == "1001"
    assert chapters[2].title == "Latest"


@respx.mock
async def test_mangaplus_get_pages_smuggles_key():
    src = MangaPlusSource(client=httpx.AsyncClient())
    manga_page_1 = _pb_text(1, "https://cdn/x/1.jpg") + _pb_text(5, "ab12")
    manga_page_2 = _pb_text(1, "https://cdn/x/2.jpg")
    viewer = (
        _pb_bytes(1, _pb_bytes(1, manga_page_1))
        + _pb_bytes(1, _pb_bytes(2, b""))  # banner page
        + _pb_bytes(1, _pb_bytes(1, manga_page_2))
        + _pb_text(19, "viewer-token")
    )
    respx.get(f"{MP_API}/manga_viewer_v3").respond(
        content=_pb_response(10, viewer)
    )
    pages = await src.get_pages("1001")
    assert pages == [
        "https://cdn/x/1.jpg#mangarr_key=ab12&mangarr_vw_token=viewer-token",
        "https://cdn/x/2.jpg#mangarr_vw_token=viewer-token",
    ]


@respx.mock
async def test_mangaplus_download_page_sends_viewer_token_and_decrypts():
    source = MangaPlusSource(client=httpx.AsyncClient())
    encrypted = _xor_decrypt(b"image bytes", "ab12")
    route = respx.get("https://cdn/x/1.jpg").respond(content=encrypted)

    content = await source.download_page(
        httpx.AsyncClient(),
        "https://cdn/x/1.jpg#mangarr_key=ab12&mangarr_vw_token=viewer-token",
    )

    assert content == b"image bytes"
    assert route.calls[0].request.headers["Plus-Vw-Token"] == "viewer-token"


@respx.mock
async def test_mangaplus_search_decodes_protobuf_catalog():
    src = MangaPlusSource(client=httpx.AsyncClient())
    english = _pb_int(1, 100) + _pb_text(2, "One Piece") + _pb_text(3, "Oda") + _pb_int(7, 0)
    spanish = _pb_int(1, 200) + _pb_text(2, "Otro") + _pb_int(7, 1)
    catalog = _pb_bytes(1, _pb_bytes(2, english) + _pb_bytes(2, spanish))
    respx.get(f"{MP_API}/title_list/allV2").respond(
        content=_pb_response(25, catalog)
    )

    results = await src.search_series("one piece")

    assert results[0].authors == "Oda"
    assert [(item.external_id, item.title) for item in results] == [
        ("100", "One Piece")
    ]


# ---------------------------------------------------------------------- Asura

async def test_asura_image_headers_are_self_contained():
    async with httpx.AsyncClient() as client:
        headers = AsuraSource(client=client).image_headers()
    assert headers == {
        "User-Agent": asura.USER_AGENT,
        "Referer": f"{asura.SITE_URL}/",
    }

@respx.mock
async def test_asura_search():
    src = AsuraSource(client=httpx.AsyncClient())
    respx.get(f"{ASURA_API}/api/series").respond(
        json={
            "data": [
                {
                    "slug": "trash-of-the-counts-family",
                    "title": "Trash of the Count's Family",
                    "alt_titles": ["A", "B"], "author": "Writer", "artist": "Artist",
                    "public_url": "/comics/trash-of-the-counts-family-30e93729",
                }
            ]
        }
    )
    results = await src.search_series("trash")
    assert len(results) == 1
    assert results[0].external_id == "trash-of-the-counts-family-30e93729"
    assert results[0].authors == "Writer\nArtist"
    assert results[0].alt_titles == ["A", "B"]


@respx.mock
async def test_asura_search_null_data():
    # Asura returns {"data": null} for a no-match; must not crash
    src = AsuraSource(client=httpx.AsyncClient())
    respx.get(f"{ASURA_API}/api/series").respond(json={"data": None, "meta": {}})
    assert await src.search_series("no such title") == []


@respx.mock
async def test_asura_list_chapters_skips_locked_premium():
    src = AsuraSource(client=httpx.AsyncClient())
    respx.get(f"{ASURA_API}/api/series/slug-abc/chapters").respond(
        json={
            "data": [
                {"number": 180, "is_premium": True, "page_count": 0},  # locked → skip
                {"number": 179, "is_premium": False, "page_count": 30},
                {"number": 178, "is_premium": True, "page_count": 25},  # premium but unlocked
            ]
        }
    )
    chapters = await src.list_chapters("slug-abc")
    assert [c.number for c in chapters] == [178.0, 179.0]
    assert chapters[1].external_id == "slug-abc|179"


@respx.mock
async def test_asura_list_chapters_rechecks_the_unlock_time(monkeypatch):
    # Asura's chapter list reports the full page count even during early
    # access. The reported chapter also carried is_premium=false after unlock.
    class Clock(datetime):
        current = datetime.fromisoformat("2026-11-03T23:00:00Z")

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    monkeypatch.setattr(asura, "datetime", Clock, raising=False)
    respx.get(f"{ASURA_API}/api/series/slug-abc/chapters").respond(json={
        "data": [
            {"number": 186, "is_premium": False, "page_count": 23,
             "early_access_until": "2026-11-03T23:33:48.488671Z"},
            {"number": 185, "is_premium": True, "page_count": 28,
             "early_access_until": "2026-11-04T01:33:48.488671+02:00"},
            {"number": 184, "is_premium": False, "page_count": 30,
             "early_access_until": "2026-10-28T19:49:38.71257Z"},
            {"number": 183, "is_premium": False, "page_count": 26},
            {"number": 182, "is_premium": False, "page_count": 26,
             "early_access_until": "invalid"},
        ],
    })
    async with httpx.AsyncClient() as client:
        src = AsuraSource(client=client)
        assert [c.number for c in await src.list_chapters("slug-abc")] == [183, 184]

        # The same payload becomes eligible at the public unlock time.
        Clock.current = datetime(2026, 11, 3, 23, 33, 48, 488671, tzinfo=timezone.utc)
        chapters = await src.list_chapters("slug-abc")
        assert [c.number for c in chapters] == [183, 184, 185, 186]
        assert chapters[-1].external_id == "slug-abc|186"


@respx.mock
async def test_asura_reader_respects_explicit_lock():
    respx.get(f"{ASURA_API}/api/series/slug-abc/chapters/104").respond(json={
        "data": {
            "is_locked": True,
            "unlock_time": "2026-11-04T06:39:25.445036Z",
            "chapter": {"number": 104, "page_count": 0, "is_premium": True,
                        "pages": [{"url": "https://cdn/placeholder.webp"}]},
        },
    })
    async with httpx.AsyncClient() as client:
        assert await AsuraSource(client=client).get_pages("slug-abc|104") == []


@respx.mock
async def test_asura_get_pages():
    src = AsuraSource(client=httpx.AsyncClient())
    respx.get(f"{ASURA_API}/api/series/slug-abc/chapters/10").respond(
        json={
            "data": {
                "chapter": {
                    "pages": [
                        {"url": "https://cdn/10/001.webp"},
                        {"url": "https://cdn/10/002.webp"},
                    ]
                }
            }
        }
    )
    pages = await src.get_pages("slug-abc|10")
    assert pages == ["https://cdn/10/001.webp", "https://cdn/10/002.webp"]


# ------------------------------------------------------------------- TCBScans

TCB_PROJECTS = """
<html><body>
  <a href="/mangas/5/one-piece">One Piece</a>
  <a href="/mangas/4/jujutsu-kaisen">Jujutsu Kaisen</a>
  <a href="/mangas/5/one-piece">One Piece</a>
</body></html>
"""

TCB_MANGA = """
<html><body>
  <a href="/chapters/7991/one-piece-chapter-1187">Chapter 1187</a>
  <a href="/chapters/7989/one-piece-chapter-1186">Chapter 1186</a>
</body></html>
"""

TCB_CHAPTER = """
<html><body>
  <img src="/files/logo.png">
  <img class="fixed-ratio-content" src="https://cdn.tcb/op_1187_001.png">
  <img class="fixed-ratio-content" src="https://cdn.tcb/op_1187_002.png">
</body></html>
"""


async def test_tcb_search_empty_query_returns_nothing():
    # a CJK-only title normalizes to "" — must not return the whole catalog
    # (guard short-circuits before any network call)
    src = TCBScansSource(client=httpx.AsyncClient())
    assert await src.search_series("ノ ノ ノ") == []
    assert await src.search_series("   ") == []


async def test_mangaplus_search_empty_query_returns_nothing():
    src = MangaPlusSource(client=httpx.AsyncClient())
    assert await src.search_series("한글") == []
    assert await src.search_series("") == []


@respx.mock
async def test_tcb_search_matches_catalog():
    src = TCBScansSource(client=httpx.AsyncClient())
    respx.get(f"{TCB_URL}/projects").respond(text=TCB_PROJECTS)
    results = await src.search_series("one piece")
    assert results[0].title == "One Piece"
    assert results[0].external_id == "5/one-piece"


@respx.mock
async def test_tcb_list_chapters():
    src = TCBScansSource(client=httpx.AsyncClient())
    respx.get(f"{TCB_URL}/mangas/5/one-piece").respond(text=TCB_MANGA)
    chapters = await src.list_chapters("5/one-piece")
    assert [c.number for c in chapters] == [1186.0, 1187.0]
    assert chapters[1].external_id == "7991/one-piece-chapter-1187"


@respx.mock
async def test_tcb_get_pages_filters_logo():
    src = TCBScansSource(client=httpx.AsyncClient())
    respx.get(f"{TCB_URL}/chapters/7991/one-piece-chapter-1187").respond(text=TCB_CHAPTER)
    pages = await src.get_pages("7991/one-piece-chapter-1187")
    assert pages == ["https://cdn.tcb/op_1187_001.png", "https://cdn.tcb/op_1187_002.png"]
