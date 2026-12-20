"""Recycle only proven duplicate chapter files during a direct book install."""

import logging
import os
import stat
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Chapter, RecycledChapter
from .archive_members import archive_files, archive_pages, archive_version
from .matcher import VOLUME_COVERAGE_PREFIX
from .publish import publish_new_file

log = logging.getLogger(__name__)
RECOVERY_DIR = ".mangarr-recycle"


def _contains_chapter(book, pages, path: Path, start: int) -> int | None:
    """Require every stored page in the same order. CRC and size only
    shortlist candidates. Compare bytes before retiring a translation."""
    with zipfile.ZipFile(path) as chapter:
        originals = [m for m, _ in archive_pages(archive_files(chapter.infolist()))]
        if not originals or len(originals) >= len(pages):
            return None
        for i in range(start, len(pages) - len(originals) + 1):
            pairs = list(zip(originals, pages[i:i + len(originals)]))
            if any((a.CRC, a.file_size) != (b.CRC, b.file_size) for a, b in pairs):
                continue
            if all(chapter.read(a) == book.read(b) for a, b in pairs):
                return i + len(originals)
    return None


def plan_recycling(
    staged: Path, dest: Path, chapters: list[Chapter], originals: dict, ownership,
    gaps: list[float],
) -> list[dict]:
    """Plan against immutable versions. A doubtful overlap stays on disk."""
    moves = []
    folder = dest.parent / RECOVERY_DIR
    if folder.is_symlink():
        return []
    with zipfile.ZipFile(staged, "a") as book:
        pages = [m for m, _ in archive_pages(archive_files(book.infolist()))]
        if book.testzip() is not None:
            raise ValueError("Volume failed ZIP integrity check")
        start = 0
        for ch in sorted(chapters, key=lambda c: c.number):
            path = Path(ch.file_path)
            if path.parent != dest.parent or path.suffix.lower() != ".cbz":
                continue
            try:
                info = path.lstat()
                version = archive_version(info)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or ownership.owners.get(version[:2]) != {ch.id}
                        or originals.get(str(ch.id)) != [ch.number, ch.file_path, list(version)]):
                    continue
                end = _contains_chapter(book, pages, path, start)
            except (OSError, ValueError, RuntimeError, zipfile.BadZipFile):
                continue
            if end is None:
                continue
            start = end
            backup = folder / uuid4().hex / (path.name + ".bak")
            moves.append({"original": str(path.absolute()), "backup": str(backup.absolute()),
                          "version": list(version), "number": ch.number})
        if moves:
            numbers = sorted([*gaps, *(m["number"] for m in moves)])
            comment = VOLUME_COVERAGE_PREFIX + " ".join(map(str, numbers)).encode("ascii")
            if len(comment) > zipfile.ZIP_MAX_COMMENT:
                raise ValueError("Volume coverage exceeds the CBZ comment limit")
            book.comment = comment
    return moves


def _move(source: Path, destination: Path, version: list) -> None:
    if list(archive_version(source.lstat())) != version:
        raise OSError(f"Archive changed before move: {source}")
    publish_new_file(source, destination)
    # On filesystems without exclusive rename, publication creates a hardlink.
    if os.path.lexists(source) and list(archive_version(source.lstat())) == version:
        source.unlink()


def recycle(moves: list[dict]) -> None:
    for move in moves:
        backup = Path(move["backup"])
        if backup.parent.parent.is_symlink():
            raise OSError("Unsafe recovery directory")
        backup.parent.mkdir(parents=True, exist_ok=False)
        _move(Path(move["original"]), backup, move["version"])


def restore(moves: list[dict]) -> None:
    for move in reversed(moves):
        backup = Path(move["backup"])
        original = Path(move["original"])
        if not os.path.lexists(backup):
            if not os.path.lexists(original):
                raise OSError(f"Neither original nor recovery copy is accessible: {original}")
            continue
        if backup.parent.is_symlink() or backup.parent.parent.is_symlink():
            raise OSError("Recovery directory changed")
        if (os.path.lexists(original) and list(archive_version(original.lstat())) == move["version"]
                and list(archive_version(backup.lstat())) == move["version"]):
            backup.unlink()
        else:
            _move(backup, original, move["version"])


async def expire_backups(session: AsyncSession, days: int) -> None:
    if days <= 0:
        return
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    rows = await session.scalars(select(RecycledChapter).where(RecycledChapter.created_at < cutoff))
    for row in rows:
        backup = Path(row.path)
        book = Path(row.volume_path)
        try:
            # Never sweep arbitrary files. A changed/missing book or a user
            # edit protects the backup from automatic expiry.
            if (backup.parent.parent != book.parent / RECOVERY_DIR or backup.suffix != ".bak"
                    or backup.parent.is_symlink() or backup.parent.parent.is_symlink()
                    or list(archive_version(book.lstat())) != row.volume_version
                    or list(archive_version(backup.lstat())) != row.version):
                continue
            owned = await session.scalar(select(Chapter.id).where(
                Chapter.file_path == row.volume_path, Chapter.downloaded.is_(True),
                Chapter.number == row.number,
            ))
            if owned is None:
                continue
            backup.unlink()
            await session.delete(row)
            backup.parent.rmdir()
        except OSError as exc:
            log.debug("Skipped recovery file %s: %s", backup, exc)
    await session.commit()
