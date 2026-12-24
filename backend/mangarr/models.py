from __future__ import annotations

import enum
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, validates


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class SeriesStatus(str, enum.Enum):
    RELEASING = "releasing"
    FINISHED = "finished"
    HIATUS = "hiatus"
    CANCELLED = "cancelled"
    NOT_YET_RELEASED = "not_yet_released"
    UNKNOWN = "unknown"


class RootFolder(Base):
    __tablename__ = "root_folders"

    id: Mapped[int] = mapped_column(primary_key=True)
    path: Mapped[str] = mapped_column(String, unique=True)

    series: Mapped[list[Series]] = relationship(back_populates="root_folder")


class Series(Base):
    __tablename__ = "series"

    id: Mapped[int] = mapped_column(primary_key=True)
    anilist_id: Mapped[int | None] = mapped_column(Integer, unique=True, nullable=True)
    mangaupdates_id: Mapped[int | None] = mapped_column(BigInteger, unique=True, nullable=True)
    title: Mapped[str] = mapped_column(String)
    provider_title: Mapped[str] = mapped_column(String, default="")
    title_english: Mapped[str] = mapped_column(String, default="")
    title_romaji: Mapped[str] = mapped_column(String, default="")
    title_native: Mapped[str] = mapped_column(String, default="")
    title_locked: Mapped[bool] = mapped_column(Boolean, default=False)
    search_title: Mapped[str] = mapped_column(String, default="")
    search_templates: Mapped[str] = mapped_column(Text, default="")
    sort_title: Mapped[str] = mapped_column(String, default="")
    alt_titles: Mapped[str] = mapped_column(Text, default="")  # newline-separated
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[SeriesStatus] = mapped_column(
        Enum(SeriesStatus, values_callable=lambda e: [m.value for m in e]),
        default=SeriesStatus.UNKNOWN,
    )
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cover_url: Mapped[str] = mapped_column(String, default="")
    banner_url: Mapped[str] = mapped_column(String, default="")
    genres: Mapped[str] = mapped_column(String, default="")  # comma-separated
    # writers and artists, newline-separated; NULL = metadata not read since
    # this column was added
    authors: Mapped[str | None] = mapped_column(Text, nullable=True)
    mangaupdates_author_ids: Mapped[list[int] | None] = mapped_column(JSON, nullable=True)
    total_chapters: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_volumes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    monitored: Mapped[bool] = mapped_column(Boolean, default=True)
    deletion_pending: Mapped[bool] = mapped_column(Boolean, server_default=false())
    root_folder_id: Mapped[int | None] = mapped_column(ForeignKey("root_folders.id"), nullable=True)
    folder_name: Mapped[str] = mapped_column(String, default="")
    # the folder was chosen explicitly by the user — scans must not re-adopt
    # a title-matching existing folder over it
    folder_pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # when provider metadata (status, totals, …) was last pulled; the monitor
    # re-refreshes stale series so finished/hiatus states don't rot
    metadata_refreshed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # which chapters monitoring covers — see mangarr.automation.MONITOR_MODES.
    # monitor_from is the chapter-number threshold of the threshold modes;
    # None for "future"/"latest_volume" means not resolved yet (no chapters)
    monitor_mode: Mapped[str] = mapped_column(String, default="all")
    monitor_from: Mapped[float | None] = mapped_column(Float, nullable=True)
    # per-series grab order: comma-separated source names tried first (the
    # global order fills in the rest); blocked sources are never grabbed from
    source_priority: Mapped[str] = mapped_column(Text, default="")
    blocked_sources: Mapped[str] = mapped_column(Text, default="")
    # scanlation groups, newline-separated (names may contain commas)
    preferred_groups: Mapped[str] = mapped_column(Text, default="")
    blocked_groups: Mapped[str] = mapped_column(Text, default="")
    # replace mangarr-downloaded chapters when a higher-priority source has
    # them, until the file comes from upgrade_cutoff (empty = the top source)
    upgrades_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    upgrade_cutoff: Mapped[str] = mapped_column(String, default="")
    # pack each complete volume's chapter files into one volume archive
    prefer_complete_volumes: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    merge_volumes: Mapped[bool] = mapped_column(Boolean, default=False)
    # last scheduled monitor pass; finished, complete series are checked less
    last_monitored_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    root_folder: Mapped[RootFolder | None] = relationship(back_populates="series")
    chapters: Mapped[list[Chapter]] = relationship(
        back_populates="series", cascade="all, delete-orphan", order_by="Chapter.number"
    )
    source_links: Mapped[list[SeriesSourceLink]] = relationship(
        back_populates="series", cascade="all, delete-orphan"
    )
    extra_folders: Mapped[list[SeriesFolder]] = relationship(
        back_populates="series", cascade="all, delete-orphan"
    )
    issues: Mapped[list[LibraryIssue]] = relationship(
        back_populates="series", cascade="all, delete-orphan"
    )


class SeriesFolder(Base):
    """Additional library directories scanned for a series, beyond its primary
    folder (Series.folder_name). Lets one series span, e.g., a volumes folder
    and a separate loose-chapters folder."""

    __tablename__ = "series_folders"
    __table_args__ = (UniqueConstraint("series_id", "path"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    series_id: Mapped[int] = mapped_column(ForeignKey("series.id"))
    path: Mapped[str] = mapped_column(String)  # relative to root when under it, else absolute
    # Optional physical-volume translation for a shared folder. ``None`` is
    # an ordinary folder; 5 means physical volume 6 belongs to local volume 1.
    # Zero is meaningful: scope the folder without shifting its numbers.
    volume_offset: Mapped[int | None] = mapped_column(Integer, nullable=True)

    series: Mapped[Series] = relationship(back_populates="extra_folders")


class SeriesSourceLink(Base):
    """Maps a series to its identifier on a content source (e.g. mangadex UUID,
    weebcentral slug). New sources need no schema change."""

    __tablename__ = "series_source_links"
    __table_args__ = (UniqueConstraint("series_id", "source_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    series_id: Mapped[int] = mapped_column(ForeignKey("series.id"))
    source_name: Mapped[str] = mapped_column(String)
    external_id: Mapped[str] = mapped_column(String)
    external_title: Mapped[str] = mapped_column(String, default="")
    external_url: Mapped[str] = mapped_column(String, default="")

    series: Mapped[Series] = relationship(back_populates="source_links")


class Chapter(Base):
    __tablename__ = "chapters"
    __table_args__ = (UniqueConstraint("series_id", "number"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    series_id: Mapped[int] = mapped_column(ForeignKey("series.id"))
    number: Mapped[float] = mapped_column(Float)  # 10.5 etc.
    volume: Mapped[int | None] = mapped_column(Integer, nullable=True)
    title: Mapped[str] = mapped_column(String, default="")
    # Provenance is tracked per field because chapter existence, title, and
    # printed-volume placement often come from different providers.
    title_source: Mapped[str] = mapped_column(String, default="")
    volume_source: Mapped[str] = mapped_column(String, default="")
    title_locked: Mapped[bool] = mapped_column(Boolean, default=False)
    volume_locked: Mapped[bool] = mapped_column(Boolean, default=False)
    # Excluded chapters remain as tombstones so a future source refresh does
    # not recreate them. Every other workflow treats them as absent.
    excluded: Mapped[bool] = mapped_column(Boolean, default=False)
    monitored: Mapped[bool] = mapped_column(Boolean, default=True)
    downloaded: Mapped[bool] = mapped_column(Boolean, default=False)
    file_path: Mapped[str] = mapped_column(String, default="")
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Comma-separated direct sources that reported this chapter as available.
    # None means availability is unconfirmed, including catalog-only entries
    # that require a reader check at search or grab time.
    available_sources: Mapped[str | None] = mapped_column(
        String, nullable=True, default=None
    )
    # Provenance of the file at file_path: the direct source (or "nyaa") that
    # mangarr fetched it from, and the scanlation group when known. Empty for
    # files adopted from disk, which upgrades and volume merges never touch.
    file_source: Mapped[str] = mapped_column(String, default="")
    file_group: Mapped[str] = mapped_column(String, default="")
    # Filename-based PDF adoption can be rechecked. Manual single mappings
    # stay pinned; manually mapped ranges and renamed files can yield to an
    # exact chapter file without relying on their current filenames.
    pdf_mapping: Mapped[str] = mapped_column(String, default="")

    series: Mapped[Series] = relationship(back_populates="chapters")

    @validates("file_path")
    def _forget_provenance_of_replaced_file(self, _key: str, value: str) -> str:
        # provenance describes one file; pointing the chapter at another file
        # (a scan adoption, a manual map, a cleanup repoint) must not let the
        # new file inherit it. Writers that keep the same file (rename) or
        # that know the new file's origin set the fields again afterwards.
        # read the loaded value directly: attribute access on an expired
        # instance would lazy-load, which an async session cannot do here
        if value != self.__dict__.get("file_path"):
            self.file_source = ""
            self.file_group = ""
            self.pdf_mapping = ""
        return value


class DownloadKind(str, enum.Enum):
    DIRECT = "direct"
    TORRENT = "torrent"


class DownloadStatus(str, enum.Enum):
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    IMPORTING = "importing"
    DONE = "done"
    FAILED = "failed"


class Download(Base):
    __tablename__ = "downloads"

    id: Mapped[int] = mapped_column(primary_key=True)
    series_id: Mapped[int | None] = mapped_column(ForeignKey("series.id"), nullable=True)
    chapter_id: Mapped[int | None] = mapped_column(ForeignKey("chapters.id"), nullable=True)
    kind: Mapped[DownloadKind] = mapped_column(
        Enum(DownloadKind, values_callable=lambda e: [m.value for m in e])
    )
    status: Mapped[DownloadStatus] = mapped_column(
        Enum(DownloadStatus, values_callable=lambda e: [m.value for m in e]),
        default=DownloadStatus.QUEUED,
    )
    title: Mapped[str] = mapped_column(String, default="")  # human-readable release title
    source_name: Mapped[str] = mapped_column(String, default="")
    payload: Mapped[str] = mapped_column(Text, default="")  # source-specific: chapter external id / magnet / torrent URL
    # scanlation group of the grabbed release, when the source reports one
    release_group: Mapped[str] = mapped_column(String, default="")
    torrent_hash: Mapped[str] = mapped_column(String, default="")
    # One job per book. chapter_id anchors queue cancellation to a real gap,
    # never to the provider's volume index. The snapshot bounds what can be filled.
    direct_volume: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    # Filesystem publication starts after this journal is committed.
    direct_install: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    progress: Mapped[float] = mapped_column(Float, default=0.0)  # 0..1
    error: Mapped[str] = mapped_column(Text, default="")
    # a failure a later attempt can be expected to clear (network, timeout,
    # 429/5xx, stall): the monitor retries it after hours instead of days
    transient_error: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    series: Mapped[Series | None] = relationship()
    chapter: Mapped[Chapter | None] = relationship()


class RecycledChapter(Base):
    __tablename__ = "recycled_chapters"

    id: Mapped[int] = mapped_column(primary_key=True)
    path: Mapped[str] = mapped_column(String, unique=True)
    version: Mapped[list] = mapped_column(JSON)
    volume_path: Mapped[str] = mapped_column(String)
    volume_version: Mapped[list] = mapped_column(JSON)
    number: Mapped[float] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class HistoryEvent(Base):
    __tablename__ = "history"

    id: Mapped[int] = mapped_column(primary_key=True)
    series_id: Mapped[int | None] = mapped_column(ForeignKey("series.id"), nullable=True)
    chapter_id: Mapped[int | None] = mapped_column(ForeignKey("chapters.id"), nullable=True)
    event: Mapped[str] = mapped_column(String)  # grabbed / imported / failed / deleted
    detail: Mapped[str] = mapped_column(Text, default="")
    source_name: Mapped[str] = mapped_column(String, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    series: Mapped[Series | None] = relationship()
    chapter: Mapped[Chapter | None] = relationship()


class LibraryIssue(Base):
    """A currently reproducible library metadata problem.

    Detection upserts these rows by ``key`` and deletes them when the file no
    longer reproduces the problem. Ignoring an issue is therefore durable
    while the problem exists, without leaving resolved history in the UI.
    """

    __tablename__ = "library_issues"
    __table_args__ = (Index("ux_library_issues_public_id", "public_id", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(String, default=lambda: uuid4().hex)
    revision: Mapped[str] = mapped_column(String, default="")
    key: Mapped[str] = mapped_column(String, unique=True, index=True)
    series_id: Mapped[int] = mapped_column(ForeignKey("series.id"))
    chapter_id: Mapped[int | None] = mapped_column(
        ForeignKey("chapters.id"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String)
    file_path: Mapped[str] = mapped_column(Text)
    field: Mapped[str] = mapped_column(String)
    current_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    suggested_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str] = mapped_column(String)
    detail: Mapped[str] = mapped_column(Text)
    ignored: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    series: Mapped[Series] = relationship(back_populates="issues")
    chapter: Mapped[Chapter | None] = relationship()


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class ApiKey(Base):
    """A named API key for scripted/external access (e.g. NextPanel). The web
    UI uses the bootstrap key from initialize.json; these are user-managed keys
    created and revoked from Settings, any of which authenticates API calls."""

    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String)
    key: Mapped[str] = mapped_column(String, unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ImportList(Base):
    """An external reading list (AniList, MyAnimeList, MangaDex, MangaUpdates)
    whose new entries are added to the library on each sync."""

    __tablename__ = "import_lists"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String)  # see mangarr.import_lists.PROVIDERS
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # provider settings as JSON: username, password, client_id, statuses
    config: Mapped[str] = mapped_column(Text, default="{}")
    # how entries are added
    root_folder_id: Mapped[int | None] = mapped_column(ForeignKey("root_folders.id"), nullable=True)
    monitored: Mapped[bool] = mapped_column(Boolean, default=True)
    monitor_mode: Mapped[str] = mapped_column(String, default="all")
    search_now: Mapped[bool] = mapped_column(Boolean, default=False)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")

    entries: Mapped[list[ImportListEntry]] = relationship(
        back_populates="import_list", cascade="all, delete-orphan"
    )


class ImportListEntry(Base):
    """Every entry a list has produced, so each is acted on once: deleting a
    series a list added must not have the next sync add it back."""

    __tablename__ = "import_list_entries"
    __table_args__ = (UniqueConstraint("list_id", "key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    list_id: Mapped[int] = mapped_column(ForeignKey("import_lists.id"))
    key: Mapped[str] = mapped_column(String)  # "<provider>:<id>" on the list's own site
    title: Mapped[str] = mapped_column(String, default="")
    anilist_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mangaupdates_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # added | existing (was already in the library) | failed (retried next
    # sync) | skipped (the user dismissed it)
    status: Mapped[str] = mapped_column(String, default="added")
    detail: Mapped[str] = mapped_column(Text, default="")
    series_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    import_list: Mapped[ImportList] = relationship(back_populates="entries")
