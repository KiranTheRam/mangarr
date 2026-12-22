import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import type { Release } from "../api/types";
import { sourceLabel } from "../sources";
import { ErrorNotice, formatBytes, Modal } from "./common";
import { FailingSources } from "./FailingSources";
import { Icon } from "./Icon";

export function InteractiveSearch({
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
    return q.toString();
  }, [seriesId, chapterIds]);
  // Indexers take far longer to answer than sources (they allow about one query
  // every two seconds), so ask separately and show whichever arrives first.
  const direct = useQuery({
    queryKey: ["releases", "direct", params],
    queryFn: () => api.get<Release[]>(`/search/releases?${params}&include_torrents=false`),
  });
  const torrents = useQuery({
    queryKey: ["releases", "torrents", params, manualQuery],
    queryFn: () => {
      const query = manualQuery ? `&q=${encodeURIComponent(manualQuery)}` : "";
      return api.get<Release[]>(`/search/releases?${params}&include_direct=false${query}`);
    },
    enabled: includeTorrents,
  });
  const data = useMemo(
    () => [...(direct.data ?? []), ...(torrents.data ?? [])],
    [direct.data, torrents.data],
  );
  const pending = [
    direct.isLoading && "sources",
    includeTorrents && torrents.isLoading && "torrent indexers",
  ].filter(Boolean);
  // only a single-chapter search can imply the target chapter; for anything
  // wider the API tags every direct result with its own chapter_id
  const soleChapterId = chapterIds?.length === 1 ? chapterIds[0] : undefined;

  const [activeSource, setActiveSource] = useState("");
  const [selectedDirect, setSelectedDirect] = useState<Set<string>>(() => new Set());
  const sourceNames = useMemo(
    () => [...new Set(data.map((release) => release.source_name))],
    [data],
  );
  const shownSource = sourceNames.includes(activeSource) ? activeSource : sourceNames[0];
  const visibleReleases = useMemo(
    () => data.filter((release) => release.source_name === shownSource),
    [data, shownSource],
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

  // the slower half of the results must not move the reader to another tab
  useEffect(() => {
    if (!activeSource && shownSource) setActiveSource(shownSource);
  }, [activeSource, shownSource]);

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
      <ErrorNotice error={direct.error} retry={() => void direct.refetch()} />
      <ErrorNotice error={torrents.error} retry={() => void torrents.refetch()} />
      {pending.length > 0 && (
        <p className="search-pending" role="status">
          <span className="mini-spinner" aria-hidden="true" />
          Searching {pending.join(" and ")}…
        </p>
      )}
      <FailingSources searched={pending.length === 0} />
      {data.length === 0 ? (
        pending.length === 0 && !direct.error && !torrents.error && (
          <p style={{ color: "var(--text-dim)" }}>
            No releases found. Check source links and that sources are enabled in Settings.
          </p>
        )
      ) : (
        <>
          {grab.isError && <div className="error-banner">{(grab.error as Error).message}</div>}
          {grabSelected.isError && (
            <div className="error-banner">{(grabSelected.error as Error).message}</div>
          )}
          <div className="source-tabs">
            {sourceNames.map((source) => {
              const sourceCount = data.filter((release) => release.source_name === source).length;
              return (
                <button
                  className={`source-tab${source === shownSource ? " active" : ""}`}
                  key={source}
                  onClick={() => setActiveSource(source)}
                >
                  {sourceLabel(source)}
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
