import { Icon } from "../components/Icon";
import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api } from "../api/client";
import type {
  Chapter,
  ComicInfo,
  LibraryIssue,
  QueueItem,
  Release,
  ScanResult,
  SeriesDetail as SeriesDetailType,
  VolumeMappingRow,
  VolumeResyncPreview,
  VolumeResyncResult,
} from "../api/types";
import {
  chapterLabel,
  ErrorNotice,
  formatBytes,
  Modal,
  Spinner,
  statusPill,
  Toolbar,
} from "../components/common";
import {
  CleanupModal,
  FilesModal,
  FoldersPanel,
  RenameModal,
  SourcesModal,
} from "../components/LibraryTools";
import SeriesActions from "../components/SeriesActions";
import { AutomationModal, monitorModeLabel } from "../components/SeriesAutomation";
import { RelatedTitles } from "../components/RelatedTitles";
import { SeriesIssues } from "../components/MetadataIssues";
import { sanitizeDescription } from "../sanitize";
import { sourceLabel } from "../sources";

type ChapterFilter = "all" | "missing" | "downloaded" | "monitored";

/** Excluded chapters are ignored everywhere else, so only "all" lists them. */
export function chapterMatchesFilter(chapter: Chapter, filter: ChapterFilter): boolean {
  if (filter === "all") return true;
  if (chapter.excluded) return false;
  if (filter === "missing") return !chapter.downloaded;
  return filter === "downloaded" ? chapter.downloaded : chapter.monitored;
}

function InteractiveSearch({
  seriesId,
  chapterIds,
  includeTorrents = true,
  title,
  onClose,
}: {
  seriesId: number;
  // scope the search to these chapters; empty/undefined searches the whole
  // series (which the API already narrows to the missing chapters)
  chapterIds?: number[];
  includeTorrents?: boolean;
  title: string;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const [queryInput, setQueryInput] = useState("");
  const [manualQuery, setManualQuery] = useState("");
  const params = useMemo(() => {
    const q = new URLSearchParams();
    if (chapterIds && chapterIds.length > 0) {
      for (const id of chapterIds) q.append("chapter_id", String(id));
    } else {
      q.set("series_id", String(seriesId));
    }
    if (!includeTorrents) q.set("include_torrents", "false");
    if (manualQuery) q.set("q", manualQuery);
    return q.toString();
  }, [seriesId, chapterIds, includeTorrents, manualQuery]);
  const { data, isLoading, isError, error } = useQuery({
    queryKey: ["releases", params],
    queryFn: () => api.get<Release[]>(`/search/releases?${params}`),
  });
  // only a single-chapter search can imply the target chapter; for anything
  // wider the API tags every direct result with its own chapter_id
  const soleChapterId = chapterIds?.length === 1 ? chapterIds[0] : undefined;

  const [activeSource, setActiveSource] = useState("");
  const [selectedDirect, setSelectedDirect] = useState<Set<string>>(() => new Set());
  const sourceNames = useMemo(
    () => [...new Set((data ?? []).map((release) => release.source_name))],
    [data],
  );
  const visibleReleases = useMemo(
    () => (data ?? []).filter((release) => release.source_name === activeSource),
    [data, activeSource],
  );
  const directReleases = visibleReleases.filter((release) => release.kind === "direct");
  const directSelectable = directReleases.filter(
    (release) => (release.chapter_id ?? soleChapterId) != null,
  );
  const releaseKey = (release: Release) =>
    `${release.source_name}:${release.external_id}:${release.chapter_id ?? soleChapterId ?? ""}`;
  const selectedVisibleDirect = directSelectable.filter((release) =>
    selectedDirect.has(releaseKey(release)),
  );
  const allVisibleDirectSelected =
    directSelectable.length > 0 && selectedVisibleDirect.length === directSelectable.length;

  useEffect(() => {
    if (!activeSource && sourceNames.length > 0) {
      setActiveSource(sourceNames[0]);
    } else if (activeSource && sourceNames.length > 0 && !sourceNames.includes(activeSource)) {
      setActiveSource(sourceNames[0]);
    }
  }, [activeSource, sourceNames]);

  const grabRelease = (release: Release) => {
    if (release.kind === "volume") {
      return api.post("/queue/grab", {
        series_id: seriesId,
        volume_number: release.volume_number,
        covered_chapter_ids: release.covered_chapter_ids,
        source_name: release.source_name,
        external_id: release.external_id,
      });
    }
    if (release.kind === "direct") {
      const directChapterId = release.chapter_id ?? soleChapterId;
      if (directChapterId == null) {
        throw new Error("Direct release is not linked to a local chapter");
      }
      return api.post("/queue/grab", {
        chapter_id: directChapterId,
        source_name: release.source_name,
        external_id: release.external_id,
        group: release.group,
      });
    }
    return api.post("/queue/grab", {
      series_id: seriesId,
      source_name: release.source_name,
      magnet: release.magnet,
      title: release.title,
    });
  };

  const grab = useMutation({
    mutationFn: grabRelease,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["queue"] });
      onClose();
    },
  });

  const grabSelected = useMutation({
    mutationFn: async (releases: Release[]) => {
      let queued = 0;
      for (const release of releases) {
        try {
          await grabRelease(release);
        } catch (error) {
          throw new Error(
            `Queued ${queued} of ${releases.length}. ${release.title}: ${(error as Error).message}`,
          );
        }
        queued++;
        // untick what is already queued, so a retry covers only the rest
        setSelectedDirect((current) => {
          const next = new Set(current);
          next.delete(releaseKey(release));
          return next;
        });
      }
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["queue"] }),
    onSuccess: () => onClose(),
  });

  const toggleDirect = (release: Release) => {
    const key = releaseKey(release);
    setSelectedDirect((current) => {
      const next = new Set(current);
      if (next.has(key)) {
        next.delete(key);
      } else {
        next.add(key);
      }
      return next;
    });
  };

  const toggleAllVisibleDirect = () => {
    setSelectedDirect((current) => {
      const next = new Set(current);
      for (const release of directSelectable) {
        const key = releaseKey(release);
        if (allVisibleDirectSelected) {
          next.delete(key);
        } else {
          next.add(key);
        }
      }
      return next;
    });
  };

  return (
    <Modal title={`Search — ${title}`} onClose={onClose}>
      {includeTorrents && <form className="form-row" onSubmit={(event) => { event.preventDefault(); setManualQuery(queryInput.trim()); }}>
        <label htmlFor="torrent-manual-query">Torrent search query</label>
        <input id="torrent-manual-query" value={queryInput} placeholder="Automatic queries" onChange={(event) => setQueryInput(event.target.value)} />
        <button className="btn" type="submit">Search</button>
      </form>}
      {includeTorrents && <p className="form-hint">Leave blank for automatic torrent queries. Direct source results use the series links.</p>}
      {isLoading ? (
        <Spinner />
      ) : isError ? (
        <div className="error-banner">{(error as Error).message}</div>
      ) : !data || data.length === 0 ? (
        <p style={{ color: "var(--text-dim)" }}>
          No releases found. Check source links and that sources are enabled in Settings.
        </p>
      ) : (
        <>
          {grab.isError && <div className="error-banner">{(grab.error as Error).message}</div>}
          {grabSelected.isError && (
            <div className="error-banner">{(grabSelected.error as Error).message}</div>
          )}
          <div className="source-tabs">
            {sourceNames.map((source) => {
              const sourceCount = (data ?? []).filter((release) => release.source_name === source).length;
              return (
                <button
                  className={`source-tab${source === activeSource ? " active" : ""}`}
                  key={source}
                  onClick={() => setActiveSource(source)}
                >
                  {source}
                  <span>{sourceCount}</span>
                </button>
              );
            })}
          </div>
          {directSelectable.length > 0 && (
            <div className="release-actions">
              <button className="btn sm" disabled={grabSelected.isPending} onClick={toggleAllVisibleDirect}>
                {allVisibleDirectSelected ? "Clear selected" : "Select all"}
              </button>
              <span>{selectedVisibleDirect.length} selected</span>
              <button
                className="btn primary sm"
                disabled={selectedVisibleDirect.length === 0 || grabSelected.isPending || grab.isPending}
                onClick={() => grabSelected.mutate(selectedVisibleDirect)}
              >
                {grabSelected.isPending ? "Grabbing…" : "Grab selected"}
              </button>
            </div>
          )}
          <table className="data-table card-table release-table">
            <thead>
              <tr>
                {directSelectable.length > 0 && <th style={{ width: 42 }}></th>}
                <th>Title</th>
                <th>Size</th>
                <th>Peers</th>
                <th></th>
              </tr>
            </thead>
            <tbody>
              {visibleReleases.map((r, i) => (
                <tr key={`${r.source_name}-${r.external_id || r.magnet || i}`}>
                  {directSelectable.length > 0 && (
                    <td className="cell-select">
                      {r.kind === "direct" && (r.chapter_id ?? soleChapterId) != null && (
                        <input
                          type="checkbox"
                          aria-label={`Select ${r.title}`}
                          disabled={grabSelected.isPending}
                          checked={selectedDirect.has(releaseKey(r))}
                          onChange={() => toggleDirect(r)}
                        />
                      )}
                    </td>
                  )}
                  <td className="cell-rtitle">
                    {r.url ? (
                      <a href={r.url} target="_blank" rel="noreferrer" style={{ color: "var(--info)" }}>
                        {r.title}
                      </a>
                    ) : (
                      r.title
                    )}
                    {r.title_matches_series === false && (
                      <div style={{ color: "var(--danger)" }}>No matching series title found</div>
                    )}
                  </td>
                  <td className="cell-size">{r.kind === "torrent" ? formatBytes(r.size_bytes) : "—"}</td>
                  <td className="cell-peers">{r.kind === "torrent" ? `${r.seeders}/${r.leechers}` : "—"}</td>
                  <td className="cell-grab">
                    <button
                      className="btn icon-btn"
                      title="Grab"
                      disabled={
                        grab.isPending ||
                        grabSelected.isPending ||
                        (r.kind === "volume" && r.covered_chapter_ids.length === 0) ||
                        (r.kind === "direct" && (r.chapter_id ?? soleChapterId) == null)
                      }
                      onClick={() => {
                        if (r.title_matches_series === false && !window.confirm(
                          `This release may belong to another series. Grab “${r.title}” anyway?`,
                        )) return;
                        grab.mutate(r);
                      }}
                    >
                      <Icon name="download" />
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </Modal>
  );
}

function chapterNumberLabel(n: number): string {
  return Number.isInteger(n) ? n.toString() : n.toFixed(1);
}

// contiguous chapter runs sharing a volume, in chapter order — the compact
// form of a full chapter→volume mapping ("Vol. 2 · Ch. 11–18")
function mappingRuns(mapping: VolumeMappingRow[]) {
  const runs: { volume: number | null; start: number; end: number; count: number }[] = [];
  for (const row of [...mapping].sort((a, b) => a.number - b.number)) {
    const last = runs[runs.length - 1];
    if (last && last.volume === row.volume) {
      last.end = row.number;
      last.count += 1;
    } else {
      runs.push({ volume: row.volume, start: row.number, end: row.number, count: 1 });
    }
  }
  return runs;
}

function VolumeResyncModal({
  preview,
  source,
  onPick,
  onApply,
  applying,
  error,
  onClose,
}: {
  preview: VolumeResyncPreview;
  source: string;
  onPick: (source: string) => void;
  onApply: () => void;
  applying: boolean;
  error: unknown;
  onClose: () => void;
}) {
  const selected =
    preview.candidates.find((c) => c.source === source) ?? preview.candidates[0];
  const sourceLabel = (value: string) => value === "auto" ? "Recommended merge" : value;
  const vol = (v: number | null) => (v == null ? "—" : `Vol. ${v}`);
  const bestHasChanges = preview.candidates[0]?.has_changes;
  // when nothing would change, the interesting view is the mapping itself
  const [view, setView] = useState<"changes" | "mapping">(
    bestHasChanges ? "changes" : "mapping",
  );
  return (
    <Modal title="Volume mappings" onClose={onClose}>
      <p style={{ color: "var(--text-dim)", marginBottom: 12 }}>
        {bestHasChanges
          ? "Refresh finished, and source volume data would change this series' " +
            "chapter–volume assignments or file coverage. Pick which source's " +
            "mapping to apply, or cancel to keep everything as it is."
          : "Refresh finished. Current volume assignments already match the best " +
            "source, but you can still apply a different source's mapping below, " +
            "or close to keep everything as it is."}
      </p>

      {preview.candidates.map((c, i) => (
        <label
          key={c.source}
          style={{ display: "flex", gap: 8, alignItems: "baseline", padding: "4px 0", cursor: "pointer" }}
        >
          <input
            type="radio"
            name="resync-source"
            checked={selected?.source === c.source}
            onChange={() => onPick(c.source)}
          />
          <span>
            <strong>{sourceLabel(c.source)}</strong>
            {i === 0 && (
              <span className="pill green" style={{ marginLeft: 8 }}>
                best match
              </span>
            )}
            <span style={{ color: "var(--text-dim)" }}>
              {" "}
              — {c.map_size} chapters mapped
              {c.has_changes
                ? ` · ${c.changed} change${c.changed === 1 ? "" : "s"}` +
                  (c.repointed > 0 ? ` · ${c.repointed} re-pointed` : "") +
                  (c.cleared > 0 ? ` · ${c.cleared} cleared` : "")
                : " · no changes"}
            </span>
          </span>
        </label>
      ))}

      {selected && (
        <>
          <div style={{ margin: "14px 0 8px", color: "var(--text-dim)", fontSize: 13 }}>
            Applying <strong>{sourceLabel(selected.source)}</strong> leaves {selected.assigned} chapter
            {selected.assigned === 1 ? "" : "s"} assigned to volumes, changes{" "}
            {selected.changed} assignment{selected.changed === 1 ? "" : "s"}
            {selected.repointed > 0 &&
              `, re-points ${selected.repointed} chapter${selected.repointed === 1 ? "" : "s"} to a different file`}
            {selected.cleared > 0 &&
              `, leaves ${selected.cleared} chapter${selected.cleared === 1 ? "" : "s"} no longer backed by a file`}
            .
          </div>
          <div style={{ display: "flex", gap: 8, margin: "10px 0 8px" }}>
            <button
              className={`btn sm${view === "changes" ? " primary" : ""}`}
              onClick={() => setView("changes")}
            >
              Changes ({selected.diff.length})
            </button>
            <button
              className={`btn sm${view === "mapping" ? " primary" : ""}`}
              onClick={() => setView("mapping")}
            >
              Full mapping ({selected.mapping.length} chapters)
            </button>
          </div>
          {view === "changes" ? (
            selected.diff.length > 0 ? (
              <div
                style={{
                  maxHeight: 280,
                  overflowY: "auto",
                  border: "1px solid var(--border)",
                  borderRadius: 6,
                }}
              >
                <table className="data-table">
                  <thead>
                    <tr>
                      <th style={{ textAlign: "left" }}>Chapter</th>
                      <th style={{ textAlign: "left" }}>Current</th>
                      <th style={{ textAlign: "left" }}>New</th>
                    </tr>
                  </thead>
                  <tbody>
                    {selected.diff.map((row) => (
                      <tr key={row.number}>
                        <td>{chapterLabel(row.number)}</td>
                        <td>{vol(row.old_volume)}</td>
                        <td>{vol(row.new_volume)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p style={{ color: "var(--text-dim)" }}>
                No changes — {sourceLabel(selected.source)} matches the current volume
                assignments.
              </p>
            )
          ) : (
            <div
              style={{
                maxHeight: 280,
                overflowY: "auto",
                border: "1px solid var(--border)",
                borderRadius: 6,
              }}
            >
              <table className="data-table">
                <thead>
                  <tr>
                    <th style={{ textAlign: "left", width: 120 }}>Volume</th>
                    <th style={{ textAlign: "left" }}>Chapters</th>
                    <th style={{ textAlign: "left", width: 120 }}></th>
                  </tr>
                </thead>
                <tbody>
                  {mappingRuns(selected.mapping).map((run, i) => (
                    <tr key={i}>
                      <td>
                        {run.volume == null ? (
                          <span style={{ color: "var(--text-faint)" }}>Unassigned</span>
                        ) : (
                          `Vol. ${run.volume}`
                        )}
                      </td>
                      <td>
                        {run.start === run.end
                          ? `Ch. ${chapterNumberLabel(run.start)}`
                          : `Ch. ${chapterNumberLabel(run.start)}–${chapterNumberLabel(run.end)}`}
                      </td>
                      <td style={{ color: "var(--text-dim)" }}>
                        {run.count} chapter{run.count === 1 ? "" : "s"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}

      <ErrorNotice error={error} />
      <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 16 }}>
        <button className="btn" onClick={onClose}>
          Keep current volumes
        </button>
        <button className="btn primary" disabled={applying || !selected} onClick={onApply}>
          {applying ? "Applying…" : `Apply ${selected ? sourceLabel(selected.source) : ""} volumes`}
        </button>
      </div>
    </Modal>
  );
}

/** Downloaded-pill tooltip: the file, and where Mangarr got it from. */
function downloadedTitle(ch: Chapter): string {
  const origin =
    ch.file_source === "volume-merge" ? "merged into a volume archive" :
    ch.file_source ? `from ${sourceLabel(ch.file_source)}${ch.file_group ? ` (${ch.file_group})` : ""}` :
    "found on disk";
  return `${ch.file_path}\n${origin}`;
}

function groupByVolume(chapters: Chapter[]): { volume: number | null; chapters: Chapter[] }[] {
  const byVolume = new Map<number | null, Chapter[]>();
  for (const ch of chapters) {
    const key = ch.volume;
    if (!byVolume.has(key)) byVolume.set(key, []);
    byVolume.get(key)!.push(ch);
  }
  // volume-less chapters first (usually the newest, not yet collected),
  // then volumes descending — like Sonarr's latest-season-on-top
  return [...byVolume.entries()]
    .sort(([a], [b]) => (a === null ? -1 : b === null ? 1 : b - a))
    .map(([volume, chs]) => ({ volume, chapters: chs.sort((a, b) => b.number - a.number) }));
}

function archiveFields(info: ComicInfo) {
  return {
    series: info.series ?? "",
    number: info.number ?? "",
    volume: info.volume ?? "",
    title: info.title ?? "",
    page_count: info.page_count ?? "",
  };
}

type ArchiveFields = ReturnType<typeof archiveFields>;
type ComicInfoUpdate = {
  revision: string;
  series?: string | null;
  number?: string | null;
  title?: string | null;
  volume?: number | null;
  page_count?: number | null;
};

export function comicInfoUpdate(original: ComicInfo, fields: ArchiveFields) {
  const payload: ComicInfoUpdate = { revision: original.revision };
  for (const field of ["series", "number", "title"] as const) {
    const value = fields[field].trim() || null;
    if (value !== original[field]) payload[field] = value;
  }
  for (const field of ["volume", "page_count"] as const) {
    if (fields[field] === (original[field] ?? "")) continue;
    const value = fields[field].trim() || null;
    if (value === original[field]) continue;
    if (value === null) {
      payload[field] = null;
      continue;
    }
    const number = Number(value);
    if (!/^\d+$/.test(value) || !Number.isSafeInteger(number) || number < 1) {
      const label = field === "volume" ? "Volume" : "Page count";
      return { payload: null, error: `${label} must be a positive whole number.` };
    }
    payload[field] = number;
  }
  return { payload: Object.keys(payload).length > 1 ? payload : null, error: null };
}

export function ChapterMetadataModal({
  seriesId,
  seriesTitle,
  chapter,
  onClose,
  onSaved,
}: {
  seriesId: number;
  seriesTitle: string;
  chapter: Chapter;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [title, setTitle] = useState(chapter.title);
  const [volume, setVolume] = useState(chapter.volume == null ? "" : String(chapter.volume));
  const [titleLocked, setTitleLocked] = useState(chapter.title_locked);
  const [volumeLocked, setVolumeLocked] = useState(chapter.volume_locked);
  const [excluded, setExcluded] = useState(chapter.excluded);
  const [draft, setDraft] = useState<{ original: ComicInfo; fields: ArchiveFields } | null>(null);
  const queryClient = useQueryClient();
  const archiveKey = ["comicinfo", seriesId, chapter.id];
  const chapterPath = `/series/${seriesId}/chapters/${chapter.id}`;
  const canInspectArchive = Boolean(
    chapter.downloaded && chapter.file_path && /\.(cbz|zip)$/i.test(chapter.file_path),
  );
  const comicInfo = useQuery({
    queryKey: archiveKey,
    queryFn: () => api.get<ComicInfo>(`${chapterPath}/comicinfo`),
    enabled: canInspectArchive,
    retry: false,
  });
  const fields = draft?.fields ?? (comicInfo.data ? archiveFields(comicInfo.data) : null);
  const archiveUpdate = draft ? comicInfoUpdate(draft.original, draft.fields) : null;
  const archivePayload = archiveUpdate?.payload ?? null;
  const saveChapter = useMutation({
    mutationFn: () => api.put(`${chapterPath}/metadata`, {
      title,
      volume: volume.trim() === "" ? null : Number(volume),
      title_locked: titleLocked,
      volume_locked: volumeLocked,
      excluded,
    }),
    onSuccess: () => {
      onSaved();
      void queryClient.invalidateQueries({ queryKey: archiveKey });
    },
  });
  const saveArchive = useMutation({
    mutationFn: (payload: ComicInfoUpdate) => api.put<ComicInfo>(`${chapterPath}/comicinfo`, payload),
    onSuccess: (info) => {
      queryClient.setQueryData(archiveKey, info);
      setDraft(null);
      onSaved();
    },
  });
  const saving = saveChapter.isPending || saveArchive.isPending;
  const close = () => { if (!saving) onClose(); };
  const changeFile = (field: keyof ArchiveFields) =>
    (event: React.ChangeEvent<HTMLInputElement>) => {
      const value = event.target.value;
      const info = comicInfo.data;
      if (!info) return;
      setDraft((previous) => {
        const original = previous?.original ?? info;
        const fields = { ...(previous?.fields ?? archiveFields(original)), [field]: value };
        return { original, fields };
      });
      saveArchive.reset();
    };
  return (
    <Modal title={`Edit ${chapterLabel(chapter.number, chapter.volume)}`} onClose={close}>
      <fieldset className="chapter-metadata-fields" disabled={saving} onChange={() => saveChapter.reset()}>
        <div className="metadata-section-title">Mangarr chapter metadata</div>
        <div className="form-row">
          <label>Title</label>
          <input
            value={title}
            onChange={(event) => {
              setTitle(event.target.value);
              setTitleLocked(true);
            }}
          />
        </div>
        <div className="form-row">
          <label>Volume</label>
          <input
            type="number"
            min="1"
            value={volume}
            onChange={(event) => {
              setVolume(event.target.value);
              setVolumeLocked(true);
            }}
          />
        </div>
        <div className={`chapter-exclusion${excluded ? " active" : ""}`}>
          <label className="chapter-edit-option chapter-exclusion-toggle">
            <input
              type="checkbox"
              checked={excluded}
              onChange={(event) => setExcluded(event.target.checked)}
            />
            <span>
              <strong>Exclude this chapter</strong>
              <small>
                Keep it visible so it can be restored, but skip it when calculating missing
                chapters and during refreshes, searches, scans, and downloads.
              </small>
            </span>
          </label>
        </div>
        <div className="chapter-lock-options" aria-label="Metadata refresh options">
          <label className="chapter-edit-option">
            <input
              type="checkbox"
              checked={titleLocked}
              onChange={(event) => setTitleLocked(event.target.checked)}
            />
            <span>Keep this title during future refreshes</span>
          </label>
          <label className="chapter-edit-option">
            <input
              type="checkbox"
              checked={volumeLocked}
              onChange={(event) => setVolumeLocked(event.target.checked)}
            />
            <span>Keep this volume during future refreshes/resyncs</span>
          </label>
        </div>
      </fieldset>
      <ErrorNotice error={saveChapter.error} />
      <div className="modal-actions chapter-edit-actions">
        {saveChapter.isSuccess && <span role="status">Mangarr metadata saved</span>}
        <button className="btn primary" disabled={saving || (volume !== "" && Number(volume) < 1)} onClick={() => saveChapter.mutate()}>
          {saveChapter.isPending ? "Saving…" : "Save Mangarr metadata"}
        </button>
      </div>
      {canInspectArchive && comicInfo.isLoading && (
        <p className="form-hint">Reading ComicInfo.xml from the chapter archive…</p>
      )}
      {comicInfo.data && fields && (
        <fieldset className="comicinfo-editor chapter-metadata-fields" disabled={saving || comicInfo.isError}>
          <div className="metadata-section-title">
            ComicInfo.xml inside the file
            <span className={`pill ${comicInfo.data.exists ? "blue" : "gray"}`}>
              {comicInfo.data.exists ? "Present" : "Not present"}
            </span>
          </div>
          <p className="form-hint">
            These embedded fields control how Kavita and other comic readers group and label
            the archive. Leave a field blank to remove it.
          </p>
          <div className="comicinfo-fields">
            <div className="form-row"><label>Series</label><input value={fields.series} placeholder={seriesTitle} onChange={changeFile("series")} /></div>
            <div className="form-row"><label>Number</label><input value={fields.number} placeholder={String(chapter.number)} onChange={changeFile("number")} /></div>
            <div className="form-row"><label>Volume</label><input inputMode="numeric" value={fields.volume} onChange={changeFile("volume")} /></div>
            <div className="form-row"><label>Title</label><input value={fields.title} onChange={changeFile("title")} /></div>
            <div className="form-row">
              <label>Page count</label>
              <input inputMode="numeric" value={fields.page_count} onChange={changeFile("page_count")} />
              <small>{comicInfo.data.actual_page_count} image pages in archive</small>
            </div>
          </div>
          <div className="filepath" title={comicInfo.data.file_path}>{comicInfo.data.file_path}</div>
          {archiveUpdate?.error && <p className="form-hint" role="alert">{archiveUpdate.error}</p>}
          <ErrorNotice error={saveArchive.error} />
          <div className="modal-actions chapter-edit-actions">
            {saveArchive.isSuccess && <span role="status">ComicInfo saved</span>}
            <button
              className="btn primary"
              disabled={!archivePayload}
              onClick={() => { if (archivePayload) saveArchive.mutate(archivePayload); }}
            >
              {saveArchive.isPending ? "Saving…" : "Save ComicInfo"}
            </button>
          </div>
        </fieldset>
      )}
      {comicInfo.error && (
        <p className="form-hint">ComicInfo editor unavailable. {comicInfo.error.message}</p>
      )}
      <div className="modal-actions">
        <button className="btn" disabled={saving} onClick={close}>Close</button>
      </div>
    </Modal>
  );
}

function TitleEditorModal({
  series,
  onClose,
  onSave,
}: {
  series: SeriesDetailType;
  onClose: () => void;
  onSave: (updates: { title?: string; title_locked?: boolean }) => Promise<void>;
}) {
  const [customTitle, setCustomTitle] = useState(series.title);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  const rawKnown = [
    { label: "Provider title", title: series.provider_title },
    { label: "English", title: series.title_english },
    { label: "Romaji", title: series.title_romaji },
    { label: "Native", title: series.title_native },
    ...(series.alt_titles || "")
      .split("\n")
      .map((t: string) => t.trim())
      .filter(Boolean)
      .map((t: string) => ({ label: "Alternate", title: t })),
  ].filter((item) => item.title && item.title.trim());

  const seen = new Set<string>();
  const knownTitles: { label: string; title: string }[] = [];
  for (const item of rawKnown) {
    const key = item.title.trim().toLowerCase();
    if (!seen.has(key)) {
      seen.add(key);
      knownTitles.push(item);
    }
  }

  async function handleSave() {
    const trimmed = customTitle.trim();
    if (!trimmed) {
      setError("Title cannot be empty");
      return;
    }
    setSaving(true);
    setError("");
    try {
      await onSave({ title: trimmed });
      onClose();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setSaving(false);
    }
  }

  async function handleUnlock() {
    setSaving(true);
    setError("");
    try {
      await onSave({ title_locked: false });
      onClose();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <Modal title="Edit Series Title" onClose={onClose}>
      {error && <div className="error-banner">{error}</div>}

      {series.title_locked && (
        <div
          style={{
            marginBottom: 16,
            padding: "8px 12px",
            background: "var(--bg-subtle)",
            borderRadius: 6,
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 12,
          }}
        >
          <span>
            <strong>Title locked</strong> — overrides metadata refresh and global preference.
          </span>
          <button
            type="button"
            className="btn sm"
            disabled={saving}
            onClick={handleUnlock}
          >
            Unlock (use preference)
          </button>
        </div>
      )}

      <div className="form-row">
        <label>Title</label>
        <input
          type="text"
          value={customTitle}
          onChange={(event) => setCustomTitle(event.target.value)}
          placeholder="Series title"
        />
      </div>

      {knownTitles.length > 0 && (
        <div style={{ marginTop: 14 }}>
          <label style={{ fontSize: 13, fontWeight: 600, color: "var(--text-dim)" }}>
            Known titles:
          </label>
          <div style={{ display: "flex", flexDirection: "column", gap: 6, marginTop: 8, maxHeight: 180, overflowY: "auto" }}>
            {knownTitles.map((item, idx) => (
              <button
                key={idx}
                type="button"
                className="btn sm"
                style={{
                  textAlign: "left",
                  justifyContent: "flex-start",
                  display: "flex",
                  gap: 8,
                  padding: "6px 10px",
                  borderColor: customTitle.trim() === item.title ? "var(--primary)" : undefined,
                }}
                onClick={() => setCustomTitle(item.title)}
              >
                <span className="tag" style={{ fontSize: 11, padding: "1px 6px" }}>
                  {item.label}
                </span>
                <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                  {item.title}
                </span>
              </button>
            ))}
          </div>
        </div>
      )}

      <div className="modal-actions" style={{ marginTop: 20 }}>
        <button type="button" className="btn" onClick={onClose} disabled={saving}>
          Cancel
        </button>
        <button
          type="button"
          className="btn primary"
          onClick={handleSave}
          disabled={saving || !customTitle.trim()}
        >
          {saving ? "Saving…" : "Save (lock title)"}
        </button>
      </div>
    </Modal>
  );
}

/** Keyed by series, so filters, selections and notices never carry over when a
 *  link or the command palette goes straight from one series to another. */
export default function SeriesDetail() {
  const { id } = useParams();
  return <SeriesPage key={id} id={id} />;
}

function SeriesPage({ id }: { id?: string }) {
  const seriesId = Number(id);
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [search, setSearch] = useState<{
    chapterIds?: number[];
    includeTorrents?: boolean;
    title: string;
  } | null>(null);
  const [selectedChapters, setSelectedChapters] = useState<Set<number>>(() => new Set());
  // anchor for shift-click range selection, in displayed chapter order
  const [lastPicked, setLastPicked] = useState<number | null>(null);
  const [editingChapter, setEditingChapter] = useState<Chapter | null>(null);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  // mobile: the synopsis is clamped to a few lines; tapping it toggles the full text
  const [descExpanded, setDescExpanded] = useState(false);
  const [revealed, setRevealed] = useState<Record<string, boolean>>({});
  const toggleReveal = (k: string) => setRevealed((r) => ({ ...r, [k]: !r[k] }));
  const [chapterFilter, setChapterFilter] = useState<ChapterFilter>("all");
  const [showFolders, setShowFolders] = useState(false);
  const [editingTitle, setEditingTitle] = useState(false);
  const [showRename, setShowRename] = useState(false);
  const [showFiles, setShowFiles] = useState(false);
  const [showSources, setShowSources] = useState(false);
  const [showCleanup, setShowCleanup] = useState(false);
  const [showAutomation, setShowAutomation] = useState(false);
  const [scanResult, setScanResult] = useState<ScanResult | null>(null);
  const [volumeResult, setVolumeResult] = useState<VolumeResyncResult | null>(null);
  const [resyncPreview, setResyncPreview] = useState<VolumeResyncPreview | null>(null);
  const [resyncSource, setResyncSource] = useState("");
  const [workNotice, setWorkNotice] = useState<string | null>(null);

  const showWorkNotice = (message: string, timeout = 9000) => {
    setWorkNotice(message);
    window.setTimeout(() => setWorkNotice((current) => (current === message ? null : current)), timeout);
  };

  const { data: series, isLoading, isError, error } = useQuery({
    queryKey: ["series", seriesId],
    queryFn: () => api.get<SeriesDetailType>(`/series/${seriesId}`),
    enabled: Number.isFinite(seriesId),
    // poll fast while a background refresh is populating the page (e.g.
    // right after adding the series), lazily otherwise
    refetchInterval: (query) => (query.state.data?.refreshing ? 2000 : 10000),
  });

  const { data: queue } = useQuery({
    queryKey: ["queue"],
    queryFn: () => api.get<QueueItem[]>("/queue"),
    refetchInterval: 2000,
  });

  const { data: seriesIssues = [] } = useQuery({
    queryKey: ["series-issues", seriesId],
    queryFn: () => api.get<LibraryIssue[]>(`/issues?ignored=false&series_id=${seriesId}`),
    enabled: Number.isFinite(seriesId),
    refetchInterval: 30000,
  });

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ["series", seriesId] });
    queryClient.invalidateQueries({ queryKey: ["series"] });
    queryClient.invalidateQueries({ queryKey: ["series-issues", seriesId] });
    queryClient.invalidateQueries({ queryKey: ["issues"] });
  };

  const toggleMonitor = useMutation({
    mutationFn: () => api.put(`/series/${seriesId}`, { monitored: !series?.monitored }),
    onSuccess: invalidate,
  });

  const refresh = useMutation({
    mutationFn: async () => {
      // refresh synchronously, then dry-run the volume resync to learn
      // whether applying it would change anything worth confirming
      await api.post(`/series/${seriesId}/refresh?wait=true`);
      return api.get<VolumeResyncPreview>(`/series/${seriesId}/volumes/resync-preview`);
    },
    // the preview can fail (409 while the library root is unavailable) after
    // the refresh itself went through, so reload the series either way
    onError: invalidate,
    onSuccess: (preview) => {
      invalidate();
      // always offer the source options when any exist, so a resync can be
      // triggered even when the current mapping already matches the best one
      if (preview.candidates.length > 0) {
        setResyncSource(preview.candidates[0].source);
        setResyncPreview(preview);
      } else {
        showWorkNotice("Refresh complete — no linked source provides volume data.");
      }
    },
  });

  const scan = useMutation({
    mutationFn: () => api.post<ScanResult>(`/series/${seriesId}/scan`),
    onMutate: () => setScanResult(null),
    onSuccess: (res) => {
      setScanResult(res);
      invalidate();
    },
  });


  const applyResync = useMutation({
    mutationFn: (source: string) =>
      api.post<VolumeResyncResult>(`/series/${seriesId}/volumes/resync`, { source }),
    onMutate: () => setVolumeResult(null),
    onSuccess: (res) => {
      setVolumeResult(res);
      setResyncPreview(null);
      invalidate();
    },
  });

  const deleteSeries = useMutation({
    mutationFn: () => api.del(`/series/${seriesId}`),
    onSuccess: () => {
      invalidate();
      navigate("/");
    },
  });

  const toggleChapter = useMutation({
    mutationFn: (args: { chapterIds: number[]; monitored: boolean }) =>
      api.put(`/series/${seriesId}/chapters/monitor`, {
        chapter_ids: args.chapterIds,
        monitored: args.monitored,
      }),
    onSuccess: invalidate,
  });

  if (!Number.isFinite(seriesId)) {
    return (
      <>
        <Toolbar title="Series" />
        <div className="content">
          <div className="error-banner">Invalid series id.</div>
        </div>
      </>
    );
  }

  if (isError) {
    return (
      <>
        <Toolbar title="Series" />
        <div className="content">
          <div className="error-banner">{(error as Error).message}</div>
        </div>
      </>
    );
  }

  if (isLoading || !series) {
    return (
      <>
        <Toolbar title="Series" />
        <Spinner />
      </>
    );
  }

  const hasVolumes = series.chapters.some((c) => c.volume !== null);
  const groups = hasVolumes
    ? groupByVolume(series.chapters)
    : [{ volume: null, chapters: [...series.chapters].sort((a, b) => b.number - a.number) }];

  const visibleGroups = groups
    .map((group) => ({ ...group, shown: group.chapters.filter((c) => chapterMatchesFilter(c, chapterFilter)) }))
    .filter((group) => group.shown.length > 0);

  // chapters in the order they are rendered — the basis for shift-click ranges
  const orderedChapters = visibleGroups.flatMap((g) => g.shown);
  const activeChapters = series.chapters.filter((c) => !c.excluded);
  const missingChapters = activeChapters.filter((c) => !c.downloaded);
  // bulk actions only ever touch chapters the filter leaves on screen
  const selectableMissing = orderedChapters.filter((c) => !c.excluded && !c.downloaded);
  const selectedList = orderedChapters.filter((c) => !c.excluded && selectedChapters.has(c.id));
  const selectedIds = selectedList.map((c) => c.id);

  const setSelection = (ids: number[]) => setSelectedChapters(new Set(ids));
  const clearSelection = () => {
    setSelectedChapters(new Set());
    setLastPicked(null);
  };

  /** Click toggles one chapter; shift-click extends from the last one picked,
   * which is how you grab "everything missing in this stretch" in one go. */
  const pickChapter = (chapter: Chapter, extend: boolean) => {
    setSelectedChapters((current) => {
      const next = new Set(current);
      const anchor = lastPicked == null ? -1 : orderedChapters.findIndex((c) => c.id === lastPicked);
      const index = orderedChapters.findIndex((c) => c.id === chapter.id);
      if (extend && anchor >= 0 && index >= 0) {
        const [from, to] = anchor < index ? [anchor, index] : [index, anchor];
        // a range follows the anchor's new state, so shift-click can deselect too
        const selecting = !current.has(chapter.id);
        for (const c of orderedChapters.slice(from, to + 1)) {
          if (c.excluded) continue;
          if (selecting) next.add(c.id);
          else next.delete(c.id);
        }
      } else if (chapter.excluded) {
        return next;
      } else if (next.has(chapter.id)) {
        next.delete(chapter.id);
      } else {
        next.add(chapter.id);
      }
      return next;
    });
    setLastPicked(chapter.id);
  };

  const searchSelected = () => {
    if (selectedIds.length === 0) return;
    setSearch({
      chapterIds: selectedIds,
      // the picked chapters are the whole point; series-wide torrent packs
      // would just bury them
      includeTorrents: false,
      title:
        selectedIds.length === 1
          ? `${series.title} ${chapterLabel(selectedList[0].number, selectedList[0].volume)}`
          : `${series.title} — ${selectedIds.length} chapters`,
    });
  };

  const groupKey = (volume: number | null) => (volume === null ? "none" : String(volume));
  const allCollapsed = groups.every(({ volume }) => collapsed[groupKey(volume)] ?? false);
  const anyCollapsed = groups.some(({ volume }) => collapsed[groupKey(volume)] ?? false);
  const setAllCollapsed = (value: boolean) =>
    setCollapsed(Object.fromEntries(groups.map(({ volume }) => [groupKey(volume), value])));

  // how many chapters share each file — a file used by >1 chapter is a
  // whole-volume archive (those chapters have no individual file of their own)
  const fileCounts: Record<string, number> = {};
  for (const c of activeChapters) {
    if (c.file_path) fileCounts[c.file_path] = (fileCounts[c.file_path] ?? 0) + 1;
  }
  const isVolumeArchive = (path: string) => (fileCounts[path] ?? 0) > 1;
  const activeDownloads = (queue ?? []).filter((item) => item.series_id === seriesId);
  const busyNotice =
    scan.isPending ? "Scanning disk and matching files…" :
    applyResync.isPending ? "Applying volume resync…" :
    refresh.isPending ? "Refreshing metadata, source links, and chapters…" :
    deleteSeries.isPending ? "Removing series…" :
    toggleMonitor.isPending ? "Updating monitoring…" :
    series?.refreshing
      ? "Setting up — fetching metadata, linking sources, and syncing chapters…" :
    workNotice;
  // one notice per action, so an older failure can't hide a newer one
  const actionErrors = [
    refresh.error,
    scan.error,
    toggleMonitor.error,
    toggleChapter.error,
    deleteSeries.error,
  ];
  const hasTopBanners =
    Boolean(busyNotice || scanResult || volumeResult || actionErrors.some(Boolean)) ||
    activeDownloads.length > 0;

  const chapterRows = (chapters: Chapter[]) => (
    <table className="data-table card-table chapter-table">
      <thead>
        <tr>
          <th className="chapter-select-all" style={{ width: 42 }}>
            <label className="chapter-select-all-label">
              <input
                type="checkbox"
                aria-label="Select every chapter shown here"
                checked={
                  chapters.some((c) => !c.excluded)
                  && chapters.filter((c) => !c.excluded).every((c) => selectedChapters.has(c.id))
                }
                onChange={(e) => {
                  const ids = chapters.filter((c) => !c.excluded).map((c) => c.id);
                  setSelectedChapters((current) => {
                    const next = new Set(current);
                    for (const id of ids) {
                      if (e.target.checked) next.add(id);
                      else next.delete(id);
                    }
                    return next;
                  });
                }}
              />
              <span>Select all chapters in this section</span>
            </label>
          </th>
          <th style={{ width: 36 }}></th>
          <th style={{ width: 130 }}>Chapter</th>
          <th>Title</th>
          <th style={{ width: 120 }}>Status</th>
          <th style={{ width: 125 }}></th>
        </tr>
      </thead>
      <tbody>
        {chapters.map((ch) => (
          <tr
            key={ch.id}
            className={`${selectedChapters.has(ch.id) ? "row-selected " : ""}${ch.excluded ? "row-excluded" : ""}` || undefined}
          >
            <td className="cell-select">
              <input
                type="checkbox"
                checked={!ch.excluded && selectedChapters.has(ch.id)}
                disabled={ch.excluded}
                title="Shift-click to select a range"
                onClick={(e) => pickChapter(ch, e.shiftKey)}
                onChange={() => {}}
              />
            </td>
            <td className="cell-monitor">
              <button
                className={`monitor-toggle${ch.monitored ? " on" : ""}`}
                title={ch.excluded ? "Excluded chapters cannot be monitored" : ch.monitored ? "Monitored" : "Unmonitored"}
                disabled={ch.excluded}
                onClick={() =>
                  toggleChapter.mutate({ chapterIds: [ch.id], monitored: !ch.monitored })
                }
              >
                {ch.monitored ? <Icon name="bookmark" /> : <Icon name="bookmark-off" />}
              </button>
            </td>
            <td className="cell-chapter">
              {ch.downloaded && ch.file_path && !isVolumeArchive(ch.file_path) ? (
                <button
                  className="link-text"
                  title="Show filename on disk"
                  onClick={() => toggleReveal(`c${ch.id}`)}
                >
                  {chapterLabel(ch.number, ch.volume)}
                </button>
              ) : (
                chapterLabel(ch.number, ch.volume)
              )}
              {revealed[`c${ch.id}`] && ch.file_path && (
                <div className="filepath">{ch.file_path}</div>
              )}
            </td>
            <td
              className="cell-title"
              style={{ color: ch.title ? "inherit" : "var(--text-faint)" }}
              title={ch.title_source ? `Title source: ${ch.title_source}${ch.title_locked ? " (locked)" : ""}` : undefined}
            >
              {ch.title || "—"}
            </td>
            <td className="cell-status">
              {ch.excluded ? (
                <span className="pill gray" title="Ignored by counts, refreshes, searches, scans, and downloads">
                  Excluded
                </span>
              ) : ch.downloaded ? (
                <span className="pill green" title={downloadedTitle(ch)}>
                  Downloaded
                </span>
              ) : ch.available_sources === null ? (
                <span className="pill gray" title="Direct-source availability has not been confirmed">
                  Missing
                </span>
              ) : ch.available_sources ? (
                <span className="pill gray" title={`Available from ${ch.available_sources.split(",").join(", ")}`}>
                  Available
                </span>
              ) : (
                <span className="pill orange" title="Catalogued, but no linked direct source currently serves this chapter">
                  No source
                </span>
              )}
            </td>
            <td className="cell-actions">
              <button
                className="btn icon-btn"
                title={`Edit title, volume, and exclusion${ch.volume_source ? ` (volume source: ${ch.volume_source})` : ""}`}
                onClick={() => setEditingChapter(ch)}
              >
                <Icon name="rename" />
              </button>
              <button
                className="btn icon-btn"
                title={ch.excluded ? "Excluded chapters are skipped by searches" : "Interactive search"}
                disabled={ch.excluded}
                onClick={() =>
                  setSearch({
                    chapterIds: [ch.id],
                    includeTorrents: false,
                    title: `${series.title} ${chapterLabel(ch.number, ch.volume)}`,
                  })
                }
              >
                <Icon name="search" />
              </button>
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );

  return (
    <>
      <Toolbar className="series-toolbar">
        <Link className="series-back" to="/" aria-label="Back to library">
          <Icon name="arrow-left" /> <span>Library</span>
        </Link>
        <button
          className="btn primary"
          title={
            missingChapters.length === 0
              ? "Every chapter is already downloaded"
              : `Search direct sources for the ${missingChapters.length} chapter(s) you don't have yet`
          }
          disabled={missingChapters.length === 0}
          onClick={() =>
            setSearch({
              chapterIds: missingChapters.map((c) => c.id),
              includeTorrents: false,
              title: `${series.title} — ${missingChapters.length} missing chapter${
                missingChapters.length === 1 ? "" : "s"
              }`,
            })
          }
        >
          <Icon name="search-missing" /> Search missing
        </button>
        <button
          className="btn search-releases"
          aria-label="Search releases"
          title="Search direct sources and torrent indexers for this series, including whole-volume packs"
          onClick={() => setSearch({ title: `${series.title} (all releases)` })}
        >
          <Icon name="search" /> <span><span>Search </span>releases</span>
        </button>
        <SeriesActions
          files={[
            { label: "Browse files", icon: "files", run: () => setShowFiles(true),
              hint: "Browse detected files and manually map unmatched files" },
            { label: scan.isPending ? "Scanning…" : "Scan disk", icon: "scan",
              disabled: scan.isPending, run: () => scan.mutate(),
              hint: "Scan this series' folders and match files on disk" },
            { label: "Rename files", icon: "rename", run: () => setShowRename(true),
              hint: "Preview and apply the configured file naming pattern" },
            { label: "Clean up", icon: "cleanup", run: () => setShowCleanup(true),
              hint: "Find duplicate or orphaned files that can be cleaned up" },
          ]}
          series={[
            { label: refresh.isPending ? "Refreshing…" : "Refresh metadata", icon: "refresh",
              disabled: refresh.isPending, run: () => refresh.mutate(),
              hint: "Refresh metadata, source links, chapters, and library state; volume changes ask for confirmation" },
            { label: "Automation", icon: "settings", run: () => setShowAutomation(true),
              hint: "Monitoring mode, source order, scanlation groups, upgrades, and volume merging" },
            { label: "Remove series", icon: "close", disabled: deleteSeries.isPending,
              hint: "Remove this series from Mangarr without deleting files",
              run: () => {
                if (confirm(`Remove "${series.title}" from library? Files on disk are kept.`))
                  deleteSeries.mutate();
              } },
          ]}
        />
      </Toolbar>
      <div className="content">
        {busyNotice && (
          <div className="activity-banner">
            <span className="mini-spinner" />
            <strong>Working.</strong>
            <span>{busyNotice}</span>
          </div>
        )}
        {actionErrors.map((err, i) => (
          <ErrorNotice key={i} error={err} />
        ))}
        {activeDownloads.length > 0 && (
          <div className="activity-banner">
            <span className="mini-spinner" />
            <strong>Pulling content.</strong>
            {activeDownloads.slice(0, 3).map((item) => (
              <span className="activity-chip" key={item.id} title={item.title || item.series_title}>
                {item.kind} · {item.status} · {Math.round(item.progress * 100)}%
              </span>
            ))}
            {activeDownloads.length > 3 && (
              <span className="activity-chip">+{activeDownloads.length - 3} more</span>
            )}
          </div>
        )}
        {volumeResult && (
          <div className="scan-banner" onClick={() => setVolumeResult(null)}>
            {volumeResult.has_data ? (
              <>
                <strong>Volumes resynced.</strong> {volumeResult.assigned} chapter
                {volumeResult.assigned === 1 ? "" : "s"} assigned to volumes
                {volumeResult.changed > 0 && `, ${volumeResult.changed} changed`}
                {volumeResult.repointed > 0 &&
                  `, ${volumeResult.repointed} re-pointed to a different file`}
                {volumeResult.cleared > 0 &&
                  `, ${volumeResult.cleared} no longer backed by a file (now missing)`}
              </>
            ) : (
              <>
                <strong>No volume data.</strong> None of this series' linked sources
                provide volume→chapter assignments; existing values were left as-is.
              </>
            )}
          </div>
        )}
        {scanResult && (
          <div className="scan-banner" onClick={() => setScanResult(null)}>
            <strong>Scan complete.</strong> {scanResult.matched_chapters} chapter
            {scanResult.matched_chapters === 1 ? "" : "s"} matched
            {scanResult.added_chapters > 0 &&
              `, ${scanResult.added_chapters} chapter row(s) inferred from disk`}
            {scanResult.volume_files > 0 && `, ${scanResult.volume_files} volume file(s)`}
            {scanResult.unmatched.length > 0 &&
              `, ${scanResult.unmatched.length} unmatched`}
            {scanResult.cleared > 0 && `, ${scanResult.cleared} cleared (missing)`}
            {!scanResult.folder_exists && " — folder not found on disk"}
            {scanResult.unmatched.length > 0 && (
              <button className="btn sm" onClick={() => setShowFiles(true)}>
                Review files
              </button>
            )}
          </div>
        )}
        <div
          className={`series-header${hasTopBanners ? "" : " flush-top"}`}
          style={series.banner_url ? { backgroundImage: `url(${series.banner_url})` } : {}}
        >
          {series.cover_url && <img className="cover" src={series.cover_url} alt="" />}
          <div className="series-info">
            <div className="series-title-block">
              <h2>
                {series.title}{" "}
                {series.year && <span style={{ color: "var(--text-dim)" }}>({series.year})</span>}
                {series.title_locked && (
                  <span
                    className="pill gray"
                    style={{ marginLeft: 8, fontSize: 12, verticalAlign: "middle" }}
                    title="Title is locked"
                  >
                    Locked
                  </span>
                )}
                <button
                  type="button"
                  className="btn sm"
                  style={{ marginLeft: 8, verticalAlign: "middle" }}
                  onClick={() => setEditingTitle(true)}
                  title="Edit title"
                >
                  Edit title
                </button>
              </h2>
              {series.english_title && series.english_title !== series.title && (
                <div className="alt-title-line series-alt-title">
                  English: {series.english_title}
                </div>
              )}
              <div className="series-meta">
                <span className={`pill ${statusPill[series.status] ?? "gray"}`}>{series.status}</span>
                <span>
                  {series.downloaded_count} / {series.chapter_count} chapters
                </span>
                {series.special_count > 0 && (
                  <span
                    title="Decimal chapters (60.5 …) are specials — searched for like any other chapter, but they don't count toward completion"
                  >
                    {series.special_downloaded_count} / {series.special_count} specials
                  </span>
                )}
                {series.total_volumes && <span>{series.total_volumes} volumes</span>}
                {series.cadence_label && (
                  <span title="Release rhythm from MangaUpdates release dates">
                    {series.cadence_label}
                    {series.next_expected_at &&
                      ` · next ~${new Date(series.next_expected_at).toLocaleDateString(undefined, {
                        month: "short",
                        day: "numeric",
                        timeZone: "UTC",
                      })}`}
                  </span>
                )}
                {series.monitored && series.monitor_mode !== "all" && (
                  <span className="pill blue" title="Which chapters monitoring covers">
                    {monitorModeLabel(series.monitor_mode, series.monitor_from)}
                  </span>
                )}
                {series.upgrades_enabled && <span className="pill blue">Upgrades</span>}
                {series.merge_volumes && <span className="pill blue">Merges volumes</span>}
              </div>
              <button
                className="btn series-monitor"
                aria-pressed={series.monitored}
                title={series.monitored ? "Stop automatically grabbing new chapters" : "Automatically grab new chapters"}
                onClick={() => toggleMonitor.mutate()}
                disabled={toggleMonitor.isPending}
              >
                <Icon name={series.monitored ? "bookmark" : "bookmark-off"} />
                {series.monitored ? "Monitored" : "Unmonitored"}
              </button>
            </div>
            {series.genres && (
              <div className="series-genres">
                {series.genres.split(",").filter(Boolean).map((genre) => (
                  <span className="tag" key={genre}>{genre}</span>
                ))}
              </div>
            )}
            <div
              className={`series-desc${descExpanded ? " expanded" : ""}`}
              onClick={() => setDescExpanded((v) => !v)}
              dangerouslySetInnerHTML={{ __html: sanitizeDescription(series.description) }}
            />
            <div className="series-links">
              {series.source_links.map((sl) => (
                <span className="tag" key={sl.id} title={sl.external_title}>
                  <Icon name="link" /> {sl.source_name}
                </span>
              ))}
              <button className="btn sm" onClick={() => setShowSources(true)}>
                {series.source_links.length ? "Edit sources" : "Add sources"}
              </button>
              <button className="btn sm" aria-expanded={showFolders} onClick={() => setShowFolders(!showFolders)}>
                <Icon name="folder" size={16} /> Folders
              </button>
            </div>
            {showFolders && <FoldersPanel seriesId={seriesId} onChanged={invalidate} />}
          </div>
        </div>

        <RelatedTitles seriesId={seriesId} />

        <SeriesIssues issues={seriesIssues} onChanged={invalidate} />

        {series.chapters.length > 0 && (
          <div className="chapter-filters">
            <h3>Chapters</h3>
            <span>{missingChapters.length} missing</span>
            <select
              aria-label="Filter chapters"
              value={chapterFilter}
              onChange={(event) => setChapterFilter(event.target.value as ChapterFilter)}
            >
              <option value="all">All chapters</option>
              <option value="missing">Missing</option>
              <option value="downloaded">Downloaded</option>
              <option value="monitored">Monitored</option>
            </select>
            {hasVolumes && !allCollapsed && (
              <button className="btn" onClick={() => setAllCollapsed(true)}>Collapse all</button>
            )}
            {hasVolumes && anyCollapsed && (
              <button className="btn" onClick={() => setAllCollapsed(false)}>Expand all</button>
            )}
          </div>
        )}
        {orderedChapters.length > 0 && (
          <div className="chapter-selection">
            <span className="selection-count">
              {selectedIds.length > 0 ? `${selectedIds.length} selected` : "Select chapters"}
            </span>
            <button
              className="btn sm"
              disabled={selectableMissing.length === 0}
              onClick={() => setSelection(selectableMissing.map((c) => c.id))}
            >
              Select missing ({selectableMissing.length})
            </button>
            {selectedIds.length > 0 && (
              <>
                <button className="btn sm" onClick={clearSelection}>
                  Clear
                </button>
                <button
                  className="btn sm"
                  title="Monitor the selected chapters"
                  disabled={toggleChapter.isPending}
                  onClick={() => toggleChapter.mutate({ chapterIds: selectedIds, monitored: true })}
                >
                  <Icon name="bookmark" /> Monitor
                </button>
                <button
                  className="btn sm"
                  title="Stop monitoring the selected chapters"
                  disabled={toggleChapter.isPending}
                  onClick={() => toggleChapter.mutate({ chapterIds: selectedIds, monitored: false })}
                >
                  <Icon name="bookmark-off" /> Unmonitor
                </button>
                <button className="btn primary sm" onClick={searchSelected}>
                  <Icon name="search-missing" /> Search {selectedIds.length} selected
                </button>
              </>
            )}
            <span className="selection-hint">Shift-click a checkbox to select a range</span>
          </div>
        )}
        {series.chapters.length === 0 ? (
          <p style={{ color: "var(--text-dim)" }}>
            No chapters found yet — sources may still be syncing. Use Refresh to retry.
          </p>
        ) : orderedChapters.length === 0 ? (
          <p style={{ color: "var(--text-dim)" }}>No chapters match this filter.</p>
        ) : !hasVolumes ? (
          chapterRows(orderedChapters)
        ) : (
          visibleGroups.map(({ volume, chapters, shown }) => {
            const key = groupKey(volume);
            const isCollapsed = collapsed[key] ?? false;
            const included = chapters.filter((c) => !c.excluded);
            const downloaded = included.filter((c) => c.downloaded).length;
            // like the bulk actions, the bookmark leaves filtered-out chapters alone
            const toggled = shown.filter((c) => !c.excluded);
            const allMonitored = toggled.length > 0 && toggled.every((c) => c.monitored);
            const toggleScope = chapterFilter === "all" ? "this volume" : `the ${toggled.length} chapter(s) shown`;
            // the single archive file backing this volume, if it is one
            const files = new Set(
              included.filter((c) => c.downloaded && c.file_path).map((c) => c.file_path),
            );
            const archiveFile =
              files.size === 1 && isVolumeArchive([...files][0]) ? [...files][0] : null;
            return (
              <div className="volume-group" key={key}>
                <div
                  className="volume-header"
                  onClick={() => setCollapsed({ ...collapsed, [key]: !isCollapsed })}
                >
                  <span className="chevron">{isCollapsed ? <Icon name="chevron-right" /> : <Icon name="chevron-down" />}</span>
                  <button
                    className={`monitor-toggle${allMonitored ? " on" : ""}`}
                    title={included.length === 0 ? "Every chapter in this volume is excluded" : `${allMonitored ? "Unmonitor" : "Monitor"} ${toggleScope}`}
                    disabled={included.length === 0}
                    onClick={(e) => {
                      e.stopPropagation();
                      toggleChapter.mutate({
                        chapterIds: toggled.map((c) => c.id),
                        monitored: !allMonitored,
                      });
                    }}
                  >
                    {allMonitored ? <Icon name="bookmark" /> : <Icon name="bookmark-off" />}
                  </button>
                  {archiveFile ? (
                    <h4
                      className="link-text"
                      title="Show volume filename on disk"
                      onClick={(e) => {
                        e.stopPropagation();
                        toggleReveal(`v${key}`);
                      }}
                    >
                      Volume {volume}
                    </h4>
                  ) : (
                    <h4>{volume === null ? "Chapters without volume" : `Volume ${volume}`}</h4>
                  )}
                  <span
                    className={`pill ${included.length > 0 && downloaded === included.length ? "green" : "gray"}`}
                  >
                    {downloaded} / {included.length}
                  </span>
                </div>
                {revealed[`v${key}`] && archiveFile && (
                  <div className="filepath volume-filepath">{archiveFile}</div>
                )}
                {!isCollapsed && chapterRows(shown)}
              </div>
            );
          })
        )}
      </div>

      {search && (
        <InteractiveSearch
          seriesId={seriesId}
          chapterIds={search.chapterIds}
          includeTorrents={search.includeTorrents}
          title={search.title}
          onClose={() => setSearch(null)}
        />
      )}
      {editingTitle && (
        <TitleEditorModal
          series={series}
          onClose={() => setEditingTitle(false)}
          onSave={async (updates) => {
            await api.put(`/series/${seriesId}`, updates);
            invalidate();
          }}
        />
      )}
      {editingChapter && (
        <ChapterMetadataModal
          seriesId={seriesId}
          seriesTitle={series.title}
          chapter={editingChapter}
          onClose={() => setEditingChapter(null)}
          onSaved={invalidate}
        />
      )}
      {resyncPreview && (
        <VolumeResyncModal
          preview={resyncPreview}
          source={resyncSource}
          onPick={setResyncSource}
          onApply={() => applyResync.mutate(resyncSource)}
          applying={applyResync.isPending}
          error={applyResync.error}
          onClose={() => {
            applyResync.reset();
            setResyncPreview(null);
          }}
        />
      )}
      {showRename && (
        <RenameModal seriesId={seriesId} onClose={() => setShowRename(false)} onDone={invalidate} />
      )}
      {showFiles && (
        <FilesModal
          seriesId={seriesId}
          chapters={activeChapters}
          onClose={() => setShowFiles(false)}
          onChanged={invalidate}
        />
      )}
      {showSources && (
        <SourcesModal
          seriesId={seriesId}
          links={series.source_links}
          onClose={() => setShowSources(false)}
          onChanged={invalidate}
        />
      )}
      {showAutomation && (
        <AutomationModal
          series={series}
          onClose={() => setShowAutomation(false)}
          onSaved={invalidate}
        />
      )}
      {showCleanup && (
        <CleanupModal
          seriesId={seriesId}
          onClose={() => setShowCleanup(false)}
          onDone={invalidate}
        />
      )}
    </>
  );
}
