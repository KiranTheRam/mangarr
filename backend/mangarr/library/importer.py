"""Import completed torrent payloads into the library.

Handles: single .cbz/.zip/.cbr files, directories of archives, and
directories of loose images (zipped into one CBZ). File→chapter matching is
shared with the library scanner via library.matcher."""

import logging
import os
import re
import shutil
import zipfile
from contextlib import contextmanager
from tempfile import NamedTemporaryFile
from pathlib import Path

from ..models import Chapter, Series
from ..util import NAME_MAX_BYTES, NEW_FILE_MODE, natural_key, sanitize_filename
from .archive_members import ArchiveVersion, archive_version
from .matcher import (
    ARCHIVE_EXTS,
    IMAGE_EXTS,
    MediaFile,
    archive_page_signature,
    find_media_files,
    is_complete_single_volume,
    match_files,
    title_only_volume,
)
from .naming import chapter_filename, series_folder, volume_filename
from .publish import publish_new_file
from .zip_limits import COPY_CHUNK_BYTES

log = logging.getLogger(__name__)

ArchiveRevision = ArchiveVersion

_SEASON_EPISODE = re.compile(
    r"(?:\bseason\s*|\bs\s*)(\d+)\b.*?\b(?:episode|ep)\.?\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)


def _dest_ext(media: MediaFile) -> str:
    """Target extension: pack loose images to .cbz, else preserve the archive
    format (normalizing container synonyms)."""
    if media.is_dir:
        return ".cbz"
    return {".zip": ".cbz", ".rar": ".cbr", ".7z": ".cb7"}.get(
        media.path.suffix.lower(), media.path.suffix.lower()
    )


@contextmanager
def _atomic_destination(dest: Path, keep_mode: bool = False):
    """Never expose a partial copy/archive under its library filename.

    The temp file's 0600 is replaced with NEW_FILE_MODE once it is written
    (not before: a umask without owner write would make it unwritable).
    keep_mode leaves the writer's mode, e.g. the source mode copy2 carries."""
    with NamedTemporaryFile(dir=dest.parent, prefix=".mangarr-", suffix=".partial", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        # mkstemp's 0600 is masked by the umask too; a umask without owner
        # write (0227) would leave the file unwritable before anything lands
        temporary.chmod(0o600)
        yield temporary
        if not keep_mode:
            temporary.chmod(NEW_FILE_MODE)
        publish_new_file(temporary, dest)
    finally:
        temporary.unlink(missing_ok=True)


def _validate_existing(dest: Path) -> None:
    if dest.stat().st_size == 0:
        raise ValueError(f"Existing library file is empty: {dest}")
    if dest.suffix.lower() in {".cbz", ".zip"}:
        try:
            with zipfile.ZipFile(dest) as archive:
                if not archive.namelist() or archive.testzip() is not None:
                    raise ValueError("empty or damaged archive")
        except (zipfile.BadZipFile, ValueError) as exc:
            raise ValueError(f"Existing library archive is damaged; repair or remove it before retrying: {dest}") from exc


def _same_contents(source, destination) -> bool:
    while data := source.read(COPY_CHUNK_BYTES):
        if destination.read(len(data)) != data:
            return False
    return not destination.read(1)


def _matches_payload(media: MediaFile, dest: Path, only: set[Path] | None) -> bool:
    if media.is_dir:
        with zipfile.ZipFile(dest) as archive:
            images = _loose_images(media.path, only)
            if archive.namelist() != [image.name for image in images]:
                return False
            for image in images:
                with image.open("rb") as source, archive.open(image.name) as installed:
                    if not _same_contents(source, installed):
                        return False
        return True
    if media.path.samefile(dest):
        return True
    with media.path.open("rb") as source, dest.open("rb") as installed:
        return _same_contents(source, installed)


def _archive_revision(path: Path) -> ArchiveRevision:
    return archive_version(path.stat())


def _require_archive_revision(path: Path, expected: ArchiveRevision | None) -> None:
    if expected is not None and _archive_revision(path) != expected:
        raise FileNotFoundError(f"torrent archive changed while importing: {path}")


def place_file(
    src: Path, dest: Path, mode: str, *, revision: ArchiveRevision | None = None,
) -> ArchiveVersion:
    """Put a payload file into the library. Hardlink mode keeps the torrent
    seeding without doubling disk use; it needs src and dest on one
    filesystem, so cross-device (and any other) failure falls back to copy."""
    if mode == "hardlink":
        try:
            with _atomic_destination(dest, keep_mode=True) as temporary:
                temporary.unlink()
                os.link(src, temporary)
                _require_archive_revision(src, revision)
                placed_version = _archive_revision(temporary)
            log.info("Hardlinked %s -> %s", src.name, dest)
            return placed_version
        except (FileNotFoundError, FileExistsError):
            raise
        except OSError as exc:
            log.warning("hardlink %s -> %s failed (%s); copying instead",
                        src.name, dest, exc)
    with _atomic_destination(dest, keep_mode=True) as temporary:
        shutil.copy2(src, temporary)
        _require_archive_revision(src, revision)
        if temporary.stat().st_size != src.stat().st_size:
            raise OSError("Incomplete library copy")
        placed_version = _archive_revision(temporary)
    log.info("Imported %s -> %s", src.name, dest)
    return placed_version


def _inside(path: Path, folder: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(folder.resolve(strict=False))
        return True
    except (OSError, ValueError):
        return False


def _preflight_numbering(media: list[MediaFile]) -> None:
    """Refuse filenames that expose a season-local episode as a chapter.

    ``Ch.081 - [Season 2] Ep.1`` is safe because the explicit global chapter
    wins. ``[Season 2] Ep.1`` parses as chapter 1 and would silently overwrite
    or alias Season 1, so the whole batch is stopped before any file is placed.
    """
    for item in media:
        match = _SEASON_EPISODE.search(item.path.stem)
        if not match or int(match.group(1)) <= 1 or item.chapter_number is None:
            continue
        episode = float(match.group(2))
        if item.chapter_number == episode:
            raise ValueError(
                f"possible per-season numbering reset in {item.path.name}: "
                f"season {match.group(1)} episode {match.group(2)} would map to "
                f"chapter {item.chapter_number:g}; use overall-series numbers"
            )


def _preflight_duplicates(result, chapters: list[Chapter]) -> None:
    """Reject ambiguous chapter mappings and exact cross-number duplicates."""
    by_number: dict[float, list[MediaFile]] = {}
    signature_numbers: dict[tuple[tuple[int, int], ...], tuple[float, Path]] = {}

    for matched in result.matched:
        if matched.chapter is None:
            continue
        number = matched.chapter.number
        by_number.setdefault(number, []).append(matched.media)
        signature = archive_page_signature(matched.media.path)
        if signature is None:
            continue
        previous = signature_numbers.get(signature)
        if previous is not None and previous[0] != number:
            raise ValueError(
                f"torrent contains identical page images for chapters "
                f"{previous[0]:g} ({previous[1].name}) and {number:g} "
                f"({matched.media.path.name})"
            )
        signature_numbers[signature] = (number, matched.media.path)

    collisions = {
        number: files for number, files in by_number.items() if len(files) > 1
    }
    if collisions:
        number, files = next(iter(collisions.items()))
        names = ", ".join(item.path.name for item in files[:3])
        raise ValueError(
            f"torrent maps multiple files to chapter {number:g} ({names}); "
            "possible per-season numbering reset"
        )

    for chapter in chapters:
        if not chapter.downloaded or not chapter.file_path:
            continue
        signature = archive_page_signature(Path(chapter.file_path))
        if signature is None:
            continue
        candidate = signature_numbers.get(signature)
        if candidate is not None and candidate[0] != chapter.number:
            raise ValueError(
                f"torrent chapter {candidate[0]:g} ({candidate[1].name}) has the "
                f"same page images as existing chapter {chapter.number:g}"
            )


def _preflight_destinations(planned: list[tuple[Path, Chapter]], chapters: list[Chapter]) -> None:
    """Refuse two chapters that would share one library file.

    An existing file is adopted as the chapter's own, so a name that is
    already another chapter's file, or that an earlier chapter of this
    torrent gets, would record both chapters on one archive and drop this
    chapter's pages. Checked before anything is placed."""
    holders: dict[str, list[float]] = {}
    for chapter in chapters:
        if chapter.file_path:
            holders.setdefault(chapter.file_path, []).append(chapter.number)
    claimed: dict[str, float] = {}
    for dest, chapter in planned:
        other = claimed.setdefault(str(dest), chapter.number)
        if other != chapter.number:
            raise ValueError(
                f"torrent chapters {other:g} and {chapter.number:g} would both be "
                f"saved as {dest.name}; use a naming template that keeps chapter "
                "numbers distinct"
            )
        owner = next((n for n in holders.get(str(dest), ()) if n != chapter.number), None)
        if owner is not None:
            raise ValueError(
                f"torrent chapter {chapter.number:g}: {dest.name} already holds "
                f"chapter {owner:g}; use a naming template that keeps chapter "
                "numbers distinct"
            )


def import_torrent_payload(
    content_path: Path,
    series: Series,
    chapters: list[Chapter],
    library_root: Path,
    template: str,
    template_no_volume: str,
    import_mode: str = "hardlink",
    files: list[Path] | None = None,
    *,
    destination_versions: dict[Path, ArchiveVersion] | None = None,
) -> list[tuple[Path, Chapter | None, int | None]]:
    """Copies/renames payload files into the library. Returns (dest, matched
    chapter, volume) triples. Shared archives have no single chapter; only
    a single named volume carries a volume number. Resolve their complete
    coverage through the shared matcher.

    `files` (the torrent's own files) limits the import to those instead of
    everything under content_path, which may be a folder shared with other
    torrents."""
    only = set(files) if files is not None else None
    if only is not None:
        if not only:
            raise ValueError("qBittorrent listed no files to import for this torrent")
        # content_path existing proves nothing when it is the shared folder; a
        # listed archive or page that is gone was moved mid-import, so let the
        # caller retry. Sidecars (.nfo, .txt …) a user deleted don't matter.
        for path in sorted(only):
            if path.suffix.lower() in ARCHIVE_EXTS | IMAGE_EXTS and not path.exists():
                raise FileNotFoundError(f"torrent file missing: {path}")
    folder = library_root / (series.folder_name or series_folder(series.title))
    folder.mkdir(parents=True, exist_ok=True)
    imported: list[tuple[Path, Chapter | None, int | None]] = []
    media = find_media_files(content_path, only, include_pdfs=False)
    # Capture archive identity before matching can read its ComicInfo. An
    # external payload can become an editable library file during an import.
    revisions = {item.path: _archive_revision(item.path) for item in media if not item.is_dir}
    _preflight_numbering(media)
    # A torrent of a one-volume book rarely numbers it. Two such archives (say,
    # a repack beside the original) can't both be the volume; leave those be.
    named = title_only_volume(media, series)
    if sum(new is not old for new, old in zip(named, media)) == 1:
        media = named
    result = match_files(media, chapters, single_volume=is_complete_single_volume(series))
    _preflight_duplicates(result, chapters)

    def destination(media: MediaFile, chapter: Chapter | None, volume: int | None) -> Path:
        # A qBittorrent category must normally live outside the library, but
        # older configurations sometimes downloaded straight into it. Do not
        # create a second hardlink/copy beside an already-valid source file.
        if not media.is_dir and _inside(media.path, folder):
            return media.path
        ext = _dest_ext(media)
        if media.coverage and (media.coverage.is_range or media.coverage.ambiguous):
            # Keep the full label: even one tracked chapter does not turn a
            # multi-chapter/volume archive into a single-chapter file.
            stem = media.path.name if media.is_dir else media.path.stem
            dest_name = sanitize_filename(stem, NAME_MAX_BYTES - len(ext)) + ext
        elif chapter is not None:
            dest_name = Path(
                chapter_filename(template, template_no_volume, series.title,
                                 chapter.number, chapter.volume, chapter.title)
            ).stem + ext
        elif volume is not None:
            dest_name = volume_filename(series_folder(series.title), volume, ext)
        else:
            dest_name = f"{series_folder(series.title)} - {media.path.stem}{ext}"
        return folder / dest_name

    _preflight_destinations(
        [(destination(mf.media, mf.chapter, None), mf.chapter)
         for mf in result.matched if mf.chapter is not None],
        chapters,
    )

    def place(media: MediaFile, chapter: Chapter | None, volume: int | None) -> None:
        dest = destination(media, chapter, volume)
        if dest == media.path or dest.exists():
            placed_version = _archive_revision(dest)
            _validate_existing(dest)
            recorded_here = (
                chapter is not None and chapter.downloaded
                and chapter.file_path == str(dest)
            )
            if dest != media.path and not recorded_here and not _matches_payload(media, dest, only):
                raise FileExistsError(f"Library file already exists and differs from the torrent: {dest}")
            _require_archive_revision(media.path, revisions.get(media.path))
            _require_archive_revision(dest, placed_version)
        elif media.is_dir:
            placed_version = _pack_images(media.path, dest, only)
        else:
            placed_version = place_file(media.path, dest, import_mode, revision=revisions[media.path])
        if destination_versions is not None:
            destination_versions[dest] = placed_version
        imported.append((dest, chapter, volume if chapter is None else None))

    for mf in result.matched:
        place(mf.media, mf.chapter, mf.volume)
    for media in result.unmatched:
        place(media, None, None)
    return imported


def _loose_images(img_dir: Path, only: set[Path] | None) -> list[Path]:
    return sorted(
        (
            p for p in img_dir.iterdir()
            if p.is_file() and p.suffix.lower() in IMAGE_EXTS and (only is None or p in only)
        ),
        key=lambda p: natural_key(p.name),  # 1, 2, 10 — not 1, 10, 2
    )


def _pack_images(img_dir: Path, dest: Path, only: set[Path] | None = None) -> ArchiveVersion:
    images = _loose_images(img_dir, only)
    with _atomic_destination(dest) as temporary:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_STORED) as zf:
            for img in images:
                zf.write(img, img.name)
        placed_version = _archive_revision(temporary)
    log.info("Packed %s (%d images) -> %s", img_dir, len(images), dest)
    return placed_version
