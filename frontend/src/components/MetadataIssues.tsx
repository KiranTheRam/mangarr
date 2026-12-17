import { useEffect, useRef, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, ApiError } from "../api/client";
import type { LibraryIssue } from "../api/types";
import { runIssueBatch, type IssueBatchAction, type IssueBatchResult } from "../issueBatch";
import { chapterLabel, ErrorNotice, Modal } from "./common";
import { Icon } from "./Icon";

function valueLabel(value: string | null, field: string) {
  if (value == null || value === "") return field === "volume" ? "Remove Volume tag" : "Remove field";
  return value;
}

function IssueReview({ issue, onClose, onChanged }: {
  issue: LibraryIssue;
  onClose: () => void;
  onChanged: () => void;
}) {
  const resolve = useMutation({
    mutationFn: () => api.post(`/issues/${issue.id}/resolve`, { revision: issue.revision }),
    onSuccess: () => { onChanged(); onClose(); },
    onError: (error) => {
      if (error instanceof ApiError && [404, 409].includes(error.status)) onChanged();
    },
  });
  return (
    <Modal title="Review recommended metadata change" onClose={onClose}>
      <p className="issue-review-title">{issue.title}</p>
      <p className="issue-detail">{issue.detail}</p>
      <div className="issue-change-grid">
        <div>
          <span>Current {issue.field.replace("_", " ")}</span>
          <strong>{issue.current_value ?? "Not set"}</strong>
        </div>
        <Icon name="arrow-right" />
        <div className="proposed">
          <span>Recommended</span>
          <strong>{valueLabel(issue.suggested_value, issue.field)}</strong>
        </div>
      </div>
      <p className="form-hint">
        Mangarr will update only this ComicInfo.xml field, preserve every page and other
        metadata field, then ask Kavita to rescan when that integration is enabled.
      </p>
      <ErrorNotice error={resolve.error} />
      <div className="modal-actions">
        <button className="btn" onClick={onClose}>Cancel</button>
        <button className="btn primary" disabled={resolve.isPending} onClick={() => resolve.mutate()}>
          {resolve.isPending ? "Applying…" : "Accept recommended change"}
        </button>
      </div>
    </Modal>
  );
}

export function IssueCard({ issue, onChanged, compact = false, selected, onSelect, selectDisabled = false }: {
  issue: LibraryIssue;
  onChanged: () => void;
  compact?: boolean;
  /** With onSelect, the card shows a checkbox for bulk actions. */
  selected?: boolean;
  onSelect?: (selected: boolean) => void;
  selectDisabled?: boolean;
}) {
  const [reviewed, setReviewed] = useState<LibraryIssue | null>(null);
  const state = useMutation({
    mutationFn: () => api.post(`/issues/${issue.id}/${issue.ignored ? "restore" : "ignore"}`),
    onSuccess: onChanged,
  });
  const fileName = issue.file_path.split(/[\\/]/).pop() ?? issue.file_path;
  return (
    <div className={`issue-card${compact ? " compact" : ""}${onSelect ? " selectable" : ""}${selected ? " selected" : ""}`}>
      {onSelect && (
        <input
          type="checkbox"
          className="issue-select"
          aria-label={`Select ${issue.title} in ${issue.series_title}`}
          checked={!!selected}
          disabled={selectDisabled}
          onChange={(event) => onSelect(event.target.checked)}
        />
      )}
      <div className="issue-icon"><Icon name="warning" /></div>
      <div className="issue-body">
        <div className="issue-heading">
          <strong>{issue.title}</strong>
          <span className="pill orange">ComicInfo.xml</span>
        </div>
        <div className="issue-context">
          <Link to={`/series/${issue.series_id}`}>{issue.series_title}</Link>
          {issue.chapter_number != null && <span>{chapterLabel(issue.chapter_number)}</span>}
          <span title={issue.file_path}>{fileName}</span>
        </div>
        <p className="issue-detail">{issue.detail}</p>
        <div className="issue-proposal">
          <span>{issue.field.replace("_", " ")}</span>
          <code>{issue.current_value ?? "not set"}</code>
          <Icon name="arrow-right" size={16} />
          <code className="recommended">{valueLabel(issue.suggested_value, issue.field)}</code>
        </div>
      </div>
      <div className="issue-actions">
        {!issue.ignored && (
          <button className="btn primary sm" onClick={() => setReviewed(issue)}>
            Review fix
          </button>
        )}
        <button className="btn sm" disabled={state.isPending} onClick={() => state.mutate()}>
          {issue.ignored ? "Move to active" : "Ignore"}
        </button>
      </div>
      {state.error && <ErrorNotice error={state.error} />}
      {reviewed && (
        <IssueReview issue={reviewed} onClose={() => setReviewed(null)} onChanged={onChanged} />
      )}
    </div>
  );
}

function plural(count: number, one: string, many: string) {
  return `${count} ${count === 1 ? one : many}`;
}

function issueSummary(issue: LibraryIssue) {
  const chapter = issue.chapter_number != null ? ` ${chapterLabel(issue.chapter_number)}` : "";
  return `${issue.series_title}${chapter}`;
}

function BulkAcceptReview({ issues, progress, onConfirm, onClose }: {
  issues: LibraryIssue[];
  progress: number | null;
  onConfirm: () => void;
  onClose: () => void;
}) {
  const running = progress != null;
  const files = new Set(issues.map((issue) => issue.file_path)).size;
  const series = new Set(issues.map((issue) => issue.series_id)).size;
  const shown = issues.slice(0, 8);
  return (
    <Modal title="Accept recommended metadata changes" onClose={() => { if (!running) onClose(); }}>
      <p className="issue-review-title">
        Apply {plural(issues.length, "recommended change", "recommended changes")}?
      </p>
      <p className="issue-detail">
        Mangarr will update the listed ComicInfo.xml fields in {plural(files, "file", "files")}
        {series > 1 ? ` across ${series} series` : ""}, preserve every page and other metadata
        field, then ask Kavita to rescan when that integration is enabled. Any issue that changed
        since you selected it is skipped so you can review it again.
      </p>
      <ul className="issue-batch-list">
        {shown.map((issue) => (
          <li key={issue.id}>
            <span>{issueSummary(issue)}</span>
            <span className="issue-batch-field">{issue.field.replace("_", " ")}</span>
            <code>{issue.current_value ?? "not set"}</code>
            <Icon name="arrow-right" size={14} />
            <code className="recommended">{valueLabel(issue.suggested_value, issue.field)}</code>
          </li>
        ))}
        {issues.length > shown.length && (
          <li className="issue-batch-more">and {issues.length - shown.length} more</li>
        )}
      </ul>
      <div className="modal-actions">
        {running && (
          <span role="status">Applying {Math.min(progress + 1, issues.length)} of {issues.length}…</span>
        )}
        <button className="btn" disabled={running} onClick={onClose}>Cancel</button>
        <button className="btn primary" disabled={running} onClick={onConfirm}>
          {running ? "Applying…" : `Accept ${plural(issues.length, "change", "changes")}`}
        </button>
      </div>
    </Modal>
  );
}

const batchVerb: Record<IssueBatchAction, string> = {
  resolve: "Applied",
  ignore: "Ignored",
  restore: "Moved to active",
};

function BatchSummary({ result, onDismiss }: { result: IssueBatchResult; onDismiss: () => void }) {
  const reasons = new Map<string, number>();
  for (const skip of result.skipped) reasons.set(skip.message, (reasons.get(skip.message) ?? 0) + 1);
  return (
    <div className={`issue-batch-summary${result.skipped.length ? " partial" : ""}`} role="status">
      <div>
        <strong>
          {batchVerb[result.action]} {plural(result.done, "issue", "issues")}.
        </strong>
        {result.skipped.length > 0 && (
          <>
            {" "}Skipped {result.skipped.length}:
            <ul>
              {[...reasons].map(([reason, count]) => (
                <li key={reason}>{reason}{count > 1 ? ` (${count})` : ""}</li>
              ))}
            </ul>
          </>
        )}
      </div>
      <button className="btn sm" onClick={onDismiss}>Dismiss</button>
    </div>
  );
}

async function currentIssue(issue: LibraryIssue) {
  const issues = await api.get<LibraryIssue[]>(
    `/issues?series_id=${issue.series_id}&ignored=${issue.ignored}`,
  );
  return issues.find((item) => item.id === issue.id);
}

/**
 * A list of issue cards with checkboxes, select all, and bulk accept, ignore,
 * or restore. Every issue in the list is expected to share the same ignored
 * state (the Issues page shows active and ignored issues on separate tabs).
 */
export function IssueList({ issues, onChanged, compact = false, ignored = false }: {
  issues: LibraryIssue[];
  onChanged: () => void;
  compact?: boolean;
  ignored?: boolean;
}) {
  const [selectedIds, setSelectedIds] = useState<Set<string>>(() => new Set());
  const [reviewing, setReviewing] = useState(false);
  // The batch is fixed when it starts: the page refetches every 30 seconds, and
  // issues fixed mid-batch must not change the counts it reports.
  const [running, setRunning] = useState<{
    action: IssueBatchAction;
    batch: LibraryIssue[];
    progress: number;
  } | null>(null);
  const [result, setResult] = useState<IssueBatchResult | null>(null);
  const selectAllRef = useRef<HTMLInputElement>(null);
  // Ids that no longer appear (fixed, rescanned away) simply drop out here.
  const selected = issues.filter((issue) => selectedIds.has(issue.id));
  const allSelected = issues.length > 0 && selected.length === issues.length;
  useEffect(() => {
    if (selectAllRef.current) selectAllRef.current.indeterminate = selected.length > 0 && !allSelected;
  }, [selected.length, allSelected]);

  const toggle = (id: string, on: boolean) => setSelectedIds((previous) => {
    const next = new Set(previous);
    if (on) next.add(id); else next.delete(id);
    return next;
  });
  const run = async (action: IssueBatchAction) => {
    const batch = selected;
    if (batch.length === 0 || running) return;
    setResult(null);
    setRunning({ action, batch, progress: 0 });
    try {
      const outcome = await runIssueBatch(batch, action, {
        post: (path, body) => api.post(path, body),
        lookup: currentIssue,
        onProgress: (progress) => setRunning({ action, batch, progress }),
      });
      setResult(outcome);
      setSelectedIds(new Set(outcome.skipped.map((skip) => skip.issue.id)));
    } finally {
      setRunning(null);
      setReviewing(false);
      onChanged();
    }
  };

  const count = selected.length;
  const busy = running != null;
  return (
    <>
      {(issues.length > 1 || busy) && (
        <div className={`issue-bulk-bar${compact ? " compact" : ""}`}>
          <label className="issue-select-all">
            <input
              ref={selectAllRef}
              type="checkbox"
              checked={allSelected}
              disabled={busy}
              onChange={(event) => setSelectedIds(
                event.target.checked ? new Set(issues.map((issue) => issue.id)) : new Set(),
              )}
            />
            <span>{count ? `${count} of ${issues.length} selected` : `Select all ${issues.length}`}</span>
          </label>
          {(count > 0 || busy) && (
            <div className="issue-bulk-actions">
              {running && running.action !== "resolve" && (
                <span role="status">
                  Working {Math.min(running.progress + 1, running.batch.length)} of {running.batch.length}…
                </span>
              )}
              {!ignored && (
                <button className="btn primary sm" disabled={busy} onClick={() => setReviewing(true)}>
                  Accept {plural(count, "change", "changes")}
                </button>
              )}
              <button className="btn sm" disabled={busy} onClick={() => void run(ignored ? "restore" : "ignore")}>
                {ignored ? `Move ${count} to active` : `Ignore ${count}`}
              </button>
              <button className="btn sm" disabled={busy} onClick={() => setSelectedIds(new Set())}>
                Clear
              </button>
            </div>
          )}
        </div>
      )}
      {result && <BatchSummary result={result} onDismiss={() => setResult(null)} />}
      {issues.map((issue) => (
        <IssueCard
          key={issue.id}
          issue={issue}
          onChanged={onChanged}
          compact={compact}
          selected={issues.length > 1 && selectedIds.has(issue.id)}
          onSelect={issues.length > 1 ? (on) => toggle(issue.id, on) : undefined}
          selectDisabled={busy}
        />
      ))}
      {reviewing && (
        <BulkAcceptReview
          issues={running?.batch ?? selected}
          progress={running?.action === "resolve" ? running.progress : null}
          onConfirm={() => void run("resolve")}
          onClose={() => setReviewing(false)}
        />
      )}
    </>
  );
}

export function SeriesIssues({ issues, onChanged }: {
  issues: LibraryIssue[];
  onChanged: () => void;
}) {
  if (issues.length === 0) return null;
  return (
    <section className="series-issues" aria-labelledby="series-issues-title">
      <div className="series-issues-header">
        <div>
          <h3 id="series-issues-title">Issues</h3>
          <p>{issues.length} metadata {issues.length === 1 ? "issue needs" : "issues need"} attention</p>
        </div>
        <Link className="btn sm" to="/issues">View all issues</Link>
      </div>
      <IssueList issues={issues} onChanged={onChanged} compact />
    </section>
  );
}
