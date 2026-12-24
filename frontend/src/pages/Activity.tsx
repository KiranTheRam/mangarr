import { Icon } from "../components/Icon";
import { useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import type { HistoryItem, QueueItem, ScheduledTask } from "../api/types";
import { EmptyState, ErrorNotice, Spinner, statusPill, Toolbar } from "../components/common";
import { nameSources, sourceLabel } from "../sources";

/** Removing an active torrent deletes its partial data, so that needs a warning.
 *  Failed torrents and direct downloads lose nothing. */
export function removalWarning(items: QueueItem[]): string | null {
  const torrents = items.filter((item) => item.kind === "torrent" && item.status !== "failed").length;
  if (torrents === 0) return null;
  const target = items.length === 1
    ? `“${items[0].title || items[0].series_title}”`
    : `${items.length} downloads`;
  const data = items.length === 1
    ? "its downloaded data"
    : `the downloaded data of ${torrents} active torrent${torrents === 1 ? "" : "s"}`;
  return `Remove ${target}? This also deletes ${data} from qBittorrent.`;
}

function confirmRemoval(items: QueueItem[]): boolean {
  const warning = removalWarning(items);
  return warning === null || window.confirm(warning);
}

function Queue() {
  const queryClient = useQueryClient();
  const [selected, setSelected] = useState<Set<number>>(() => new Set());
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["queue"],
    queryFn: () => api.get<QueueItem[]>("/queue"),
    refetchInterval: 2000,
  });

  const remove = useMutation({
    mutationFn: (id: number) => api.del(`/queue/${id}`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["queue"] }),
  });

  const retry = useMutation({
    mutationFn: (id: number) => api.post(`/queue/${id}/retry`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["queue"] }),
  });

  const removeSelected = useMutation({
    mutationFn: (ids: number[]) => api.post("/queue/remove", { ids }),
    onSuccess: () => {
      setSelected(new Set());
      queryClient.invalidateQueries({ queryKey: ["queue"] });
    },
  });

  if (isLoading) return <Spinner />;
  if (error && !data) return <ErrorNotice error={error} retry={() => void refetch()} />;
  if (!data || data.length === 0)
    return <><ErrorNotice error={error} retry={() => void refetch()} /><EmptyState icon="activity" title="Queue is empty" hint="Grabbed releases will appear here." /></>;

  // only ids still in the queue count (items can finish between refetches)
  const selectedVisible = data.filter((item) => selected.has(item.id));
  const allSelected = selectedVisible.length === data.length;

  const toggle = (id: number) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  return (
    <>
      <ErrorNotice error={error} retry={() => void refetch()} />
      <ErrorNotice error={remove.error || retry.error || removeSelected.error} />
      <div className="table-actions" style={{ display: "flex", alignItems: "center", gap: 12, marginBottom: 10 }}>
        <button
          className="btn"
          onClick={() => setSelected(allSelected ? new Set() : new Set(data.map((i) => i.id)))}
        >
          {allSelected ? "Clear selected" : "Select all"}
        </button>
        <span>{selectedVisible.length} selected</span>
        <button
          className="btn danger"
          disabled={selectedVisible.length === 0 || removeSelected.isPending}
          onClick={() => {
            if (confirmRemoval(selectedVisible)) removeSelected.mutate(selectedVisible.map((item) => item.id));
          }}
        >
          {removeSelected.isPending ? "Removing…" : "Remove selected"}
        </button>
      </div>
      <table className="data-table card-table queue-table">
        <thead>
          <tr>
            <th style={{ width: 34 }}>
              <input
                type="checkbox"
                checked={allSelected}
                onChange={() => setSelected(allSelected ? new Set() : new Set(data.map((i) => i.id)))}
              />
            </th>
            <th>Title</th>
            <th style={{ width: 110 }}>Source</th>
            <th style={{ width: 90 }}>Type</th>
            <th style={{ width: 110 }}>Status</th>
            <th style={{ width: 180 }}>Progress</th>
            <th style={{ width: 96 }}></th>
          </tr>
        </thead>
        <tbody>
          {data.map((item) => (
            <tr key={item.id}>
              <td className="cell-select">
                <input
                  type="checkbox"
                  checked={selected.has(item.id)}
                  onChange={() => toggle(item.id)}
                />
              </td>
              <td className="cell-qtitle">
                {item.series_id != null
                  ? <Link to={`/series/${item.series_id}`}>{item.title || item.series_title}</Link>
                  : item.title || item.series_title}
                {item.status === "failed" && item.error && (
                  <div style={{ color: "var(--danger)", fontSize: "0.85em", marginTop: 2 }}>
                    {nameSources(item.error)}
                  </div>
                )}
              </td>
              <td className="cell-source">{sourceLabel(item.source_name)}</td>
              <td className="cell-type">
                <span className={`pill ${item.kind === "torrent" ? "orange" : "blue"}`}>
                  {item.kind}
                </span>
              </td>
              <td className="cell-status">
                <span className={`pill ${statusPill[item.status] ?? "gray"}`}>{item.status}</span>
              </td>
              <td className="cell-progress">
                <div className="progress-bar">
                  <div style={{ width: `${Math.round(item.progress * 100)}%` }} />
                  <span>{Math.round(item.progress * 100)}%</span>
                </div>
              </td>
              <td className="cell-remove">
                <div className="queue-actions">
                  {item.status === "failed" && (
                    <button
                      className="btn icon-btn"
                      title="Retry download"
                      aria-label={`Retry ${item.title || item.series_title}`}
                      disabled={retry.isPending}
                      onClick={() => retry.mutate(item.id)}
                    >
                      <Icon name="refresh" />
                    </button>
                  )}
                  <button
                    className="btn icon-btn"
                    title="Remove"
                    aria-label={`Remove ${item.title || item.series_title}`}
                    disabled={remove.isPending}
                    onClick={() => { if (confirmRemoval([item])) remove.mutate(item.id); }}
                  >
                    <Icon name="close" />
                  </button>
                </div>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </>
  );
}

function History() {
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["history"],
    queryFn: () => api.get<HistoryItem[]>("/history"),
    refetchInterval: 5000,
  });

  if (isLoading) return <Spinner />;
  if (error && !data) return <ErrorNotice error={error} retry={() => void refetch()} />;
  if (!data || data.length === 0) return <><ErrorNotice error={error} retry={() => void refetch()} /><EmptyState icon="history" title="No history yet" /></>;

  return (
    <>
    <ErrorNotice error={error} retry={() => void refetch()} />
    <table className="data-table card-table history-table">
      <thead>
        <tr>
          <th style={{ width: 100 }}>Event</th>
          <th style={{ width: 220 }}>Series</th>
          <th>Detail</th>
          <th style={{ width: 110 }}>Source</th>
          <th style={{ width: 170 }}>Date</th>
        </tr>
      </thead>
      <tbody>
        {data.map((ev) => (
          <tr key={ev.id}>
            <td className="cell-event">
              <span className={`pill ${statusPill[ev.event] ?? "gray"}`}>{ev.event}</span>
            </td>
            <td className="cell-series">
              {ev.series_id != null && ev.series_title
                ? <Link to={`/series/${ev.series_id}`}>{ev.series_title}</Link>
                : ev.series_title}
            </td>
            <td className="cell-detail" style={{ color: "var(--text-dim)", wordBreak: "break-all" }}>{nameSources(ev.detail)}</td>
            <td className="cell-source">{sourceLabel(ev.source_name)}</td>
            <td className="cell-date" style={{ color: "var(--text-dim)" }}>
              {new Date(ev.created_at).toLocaleString()}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
    </>
  );
}

const taskNames: Record<string, [title: string, description: string]> = {
  monitor: ["Series monitor", "Refreshes metadata when due, scans folders and grabs missing monitored chapters."],
  direct_queue: ["Direct downloads", "Works through queued chapter downloads."],
  qbt_sync: ["Torrent sync", "Checks qBittorrent and imports finished torrents."],
  import_lists: ["Import lists", "Adds new series from your enabled lists."],
  volume_recovery: ["Recycled chapters", "Deletes replaced chapter files after their recovery period."],
  prowlarr_sync: ["Prowlarr sync", "Copies new, renamed and removed indexers from Prowlarr."],
  series_deletions: ["Series removal", "Finishes removals that had to wait for a busy series."],
};

export function intervalLabel(seconds: number): string {
  const [count, unit] =
    seconds % 86400 === 0 ? [seconds / 86400, "day"] :
    seconds % 3600 === 0 ? [seconds / 3600, "hour"] :
    seconds % 60 === 0 ? [seconds / 60, "minute"] : [seconds, "second"];
  return count === 1 ? `Every ${unit}` : `Every ${count} ${unit}s`;
}

function Jobs() {
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["schedule"],
    queryFn: () => api.get<ScheduledTask[]>("/system/schedule"),
    refetchInterval: 5000,
  });

  if (isLoading) return <Spinner />;
  if (error && !data) return <ErrorNotice error={error} retry={() => void refetch()} />;
  if (!data || data.length === 0)
    return <><ErrorNotice error={error} retry={() => void refetch()} /><EmptyState icon="warning" title="Background tasks are not running" hint="Restart Mangarr, then check the server log if this stays." /></>;

  return (
    <>
      <ErrorNotice error={error} retry={() => void refetch()} />
      <p className="schedule-intro">
        What Mangarr does on its own, with the latest check since it started. Downloads appear in Queue and History.
      </p>
      <table className="data-table card-table schedule-table">
        <thead>
          <tr>
            <th>Task</th>
            <th style={{ width: 150 }}>Schedule</th>
            <th style={{ width: 300 }}>Last check</th>
            <th style={{ width: 190 }}>Next check</th>
          </tr>
        </thead>
        <tbody>
          {data.map((task) => {
            const [title, description] = taskNames[task.id] ?? [task.id, ""];
            const status = task.running ? "running" : task.outcome;
            const time = task.running ? task.started_at : task.finished_at;
            return (
              <tr key={task.id}>
                <td className="cell-task">
                  <strong>{title}</strong>
                  <div className="schedule-note">{description}</div>
                </td>
                <td className="cell-interval">{intervalLabel(task.interval_seconds)}</td>
                <td className="cell-last">
                  {status && <span className={`pill ${statusPill[status] ?? "gray"}`}>{status}</span>}{" "}
                  {time ? new Date(time).toLocaleString() : "No checks yet"}
                  {task.detail && <div className="schedule-note">{nameSources(task.detail)}</div>}
                </td>
                <td className="cell-next">
                  <span className="schedule-label">Next: </span>
                  {task.next_run_at ? new Date(task.next_run_at).toLocaleString() : "—"}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </>
  );
}

const tabs = { queue: "Queue", history: "History", jobs: "Jobs" };
type Tab = keyof typeof tabs;

export default function Activity() {
  // the tab lives in the URL so a reload or a shared link keeps it
  const [params, setParams] = useSearchParams();
  const requested = params.get("tab") ?? "";
  const tab: Tab = Object.hasOwn(tabs, requested) ? (requested as Tab) : "queue";
  return (
    <>
      <Toolbar title="Activity">
        {(Object.keys(tabs) as Tab[]).map((name) => (
          <button
            key={name}
            className={`btn${tab === name ? " primary" : ""}`}
            aria-pressed={tab === name}
            onClick={() => setParams(name === "queue" ? {} : { tab: name })}
          >
            {tabs[name]}
          </button>
        ))}
      </Toolbar>
      <div className="content">{tab === "queue" ? <Queue /> : tab === "history" ? <History /> : <Jobs />}</div>
    </>
  );
}
