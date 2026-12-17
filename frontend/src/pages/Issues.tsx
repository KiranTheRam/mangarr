import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import type { IssueScanResult, LibraryIssue } from "../api/types";
import { EmptyState, ErrorNotice, Spinner, Toolbar } from "../components/common";
import { IssueList } from "../components/MetadataIssues";
import { Icon } from "../components/Icon";

export default function Issues() {
  const queryClient = useQueryClient();
  const [tab, setTab] = useState<"active" | "ignored">("active");
  const [seriesFilter, setSeriesFilter] = useState("");
  const ignored = tab === "ignored";
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["issues", ignored],
    queryFn: () => api.get<LibraryIssue[]>(`/issues?ignored=${ignored}`),
    refetchInterval: 30000,
  });
  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ["issues"] });
    queryClient.invalidateQueries({ queryKey: ["series-issues"] });
  };
  // Series that currently have issues, so one series' problems can be reviewed together.
  const seriesOptions = [...new Map((data ?? []).map((issue) => [String(issue.series_id), issue.series_title]))]
    .sort(([, a], [, b]) => a.localeCompare(b));
  const activeFilter = seriesOptions.some(([id]) => id === seriesFilter) ? seriesFilter : "";
  const visible = (data ?? []).filter((issue) => !activeFilter || String(issue.series_id) === activeFilter);
  const scan = useMutation({
    mutationFn: () => api.post<IssueScanResult>("/issues/scan"),
    onSuccess: invalidate,
  });
  return (
    <>
      <Toolbar title="Issues">
        <button className={`btn${tab === "active" ? " primary" : ""}`} onClick={() => setTab("active")}>
          Active
        </button>
        <button className={`btn${tab === "ignored" ? " primary" : ""}`} onClick={() => setTab("ignored")}>
          Ignored
        </button>
        {seriesOptions.length > 1 && (
          <select
            aria-label="Series"
            value={activeFilter}
            onChange={(event) => setSeriesFilter(event.target.value)}
          >
            <option value="">All series ({seriesOptions.length})</option>
            {seriesOptions.map(([id, title]) => <option key={id} value={id}>{title}</option>)}
          </select>
        )}
        <button className="btn" disabled={scan.isPending} onClick={() => scan.mutate()}>
          <Icon name="scan" /> {scan.isPending ? "Scanning…" : "Scan metadata"}
        </button>
      </Toolbar>
      <div className="content issues-page">
        <ErrorNotice error={error || scan.error} retry={() => void refetch()} />
        {scan.data && (
          <div className="scan-banner">
            <strong>Metadata scan complete.</strong> {scan.data.active} active, {scan.data.ignored} ignored.
          </div>
        )}
        {isLoading ? <Spinner /> : visible.length === 0 ? (
          <EmptyState
            icon={ignored ? "history" : "check"}
            title={ignored ? "No ignored issues" : "No active issues"}
            hint={ignored ? "Ignored metadata warnings remain here until fixed." : "Scan metadata to check files now."}
          />
        ) : (
          <div className="issue-list">
            {/* Only visible issues count as selected, so the series filter never hides a selection. */}
            <IssueList key={tab} issues={visible} onChanged={invalidate} ignored={ignored} />
          </div>
        )}
      </div>
    </>
  );
}
