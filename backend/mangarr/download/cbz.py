"""CBZ packaging with ComicInfo.xml (Anansi/ComicRack schema, as read by
Komga and Kavita)."""

import json
import re
import zipfile
from collections.abc import Iterable, Sized
from pathlib import Path
from typing import Protocol
from xml.etree.ElementTree import Element, SubElement, tostring
from xml.dom import minidom

from ..library.matcher import PAGE_PROVENANCE_NAME, VOLUME_COVERAGE_PREFIX, PageSignature, page_bytes_signature

EXT_BY_SIGNATURE = {
    b"\xff\xd8\xff": ".jpg",
    b"\x89PNG": ".png",
    b"GIF8": ".gif",
}

# XML 1.0 allows tab, newline and carriage return but no other control
# characters (nor U+FFFE/U+FFFF or lone surrogates). Metadata providers do
# occasionally send one — a stray form feed in a summary — and a single one
# makes the whole ComicInfo unparseable.
XML_ILLEGAL_CHARS = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def guess_extension(data: bytes, fallback: str = ".jpg") -> str:
    for sig, ext in EXT_BY_SIGNATURE.items():
        if data.startswith(sig):
            return ext
    # RIFF alone is any RIFF container (wav/avi/…); webp is RIFF????WEBP
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    # ISO-BMFF: size + "ftyp" + brand; avif/avis are the AVIF brands
    if data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"):
        return ".avif"
    return fallback


def build_comicinfo(
    series: str,
    number: float | None = None,
    volume: int | None = None,
    title: str = "",
    summary: str = "",
    web: str = "",
    page_count: int | None = None,
    localized_series: str | None = None,
) -> str:
    root = Element("ComicInfo")
    root.set("xmlns:xsi", "http://www.w3.org/2001/XMLSchema-instance")
    root.set("xmlns:xsd", "http://www.w3.org/2001/XMLSchema")

    def add(tag: str, value) -> None:
        if value is None or value == "":
            return
        SubElement(root, tag).text = XML_ILLEGAL_CHARS.sub("", str(value))

    add("Series", series)
    # Kavita groups files that share a Series/LocalizedSeries name, so new files
    # under a new title stay grouped with older files (Kavita behaviour, not a
    # ComicInfo standard field).
    add("LocalizedSeries", localized_series)
    if number is not None:
        add("Number", int(number) if float(number).is_integer() else number)
    add("Volume", volume)
    add("Title", title)
    add("Summary", summary)
    add("Web", web)
    add("PageCount", page_count)
    add("Manga", "YesAndRightToLeft")
    rough = tostring(root, encoding="unicode")
    return minidom.parseString(rough).toprettyxml(indent="  ")


class PageCollection(Iterable[bytes], Sized, Protocol):
    """The archive writer may iterate twice to record optimization metadata."""


def write_cbz(
    dest: Path, pages: PageCollection, comicinfo_xml: str,
    *, original_signature: PageSignature | None = None, volume_chapters: list[float] | None = None,
) -> Path:
    """Writes ordered page images + ComicInfo.xml into a .cbz at dest."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".cbz.partial")
    width = max(3, len(str(len(pages))))
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as zf:
            zf.writestr("ComicInfo.xml", comicinfo_xml)
            if volume_chapters:
                coverage = VOLUME_COVERAGE_PREFIX + " ".join(map(str, volume_chapters)).encode("ascii")
                if len(coverage) > zipfile.ZIP_MAX_COMMENT:
                    raise ValueError("Volume coverage exceeds the CBZ comment limit")
                zf.comment = coverage
            if original_signature is not None:
                zf.writestr(PAGE_PROVENANCE_NAME, json.dumps({
                    "version": 1, "original": original_signature,
                    "archived": page_bytes_signature(pages),
                }, separators=(",", ":")))
            for i, data in enumerate(pages, start=1):
                zf.writestr(f"{i:0{width}d}{guess_extension(data)}", data)
        tmp.rename(dest)
    finally:
        # a failed write (e.g. a full disk) must not leave the partial archive
        # in the library; after a successful rename there is nothing to remove
        tmp.unlink(missing_ok=True)
    return dest
