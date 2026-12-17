import { ApiError } from "./api/client";
import type { LibraryIssue } from "./api/types";

export type IssueBatchAction = "resolve" | "ignore" | "restore";

export interface IssueBatchSkip {
  issue: LibraryIssue;
  message: string;
}

export interface IssueBatchResult {
  action: IssueBatchAction;
  done: number;
  skipped: IssueBatchSkip[];
}

export interface IssueBatchDeps {
  post: (path: string, body?: unknown) => Promise<unknown>;
  /** The issue as the server lists it now, or undefined when it is gone. */
  lookup: (issue: LibraryIssue) => Promise<LibraryIssue | undefined>;
  onProgress?: (finished: number, total: number) => void;
}

/** True when both versions of an issue propose the same edit to the same field. */
export function sameRecommendation(a: LibraryIssue, b: LibraryIssue) {
  return a.kind === b.kind
    && a.file_path === b.file_path
    && a.field === b.field
    && a.current_value === b.current_value
    && a.suggested_value === b.suggested_value
    && a.ignored === b.ignored;
}

function apply(issue: LibraryIssue, action: IssueBatchAction, post: IssueBatchDeps["post"]) {
  return action === "resolve"
    ? post(`/issues/${issue.id}/resolve`, { revision: issue.revision })
    : post(`/issues/${issue.id}/${action}`);
}

function message(error: unknown) {
  return error instanceof Error && error.message ? error.message : "The request failed";
}

/**
 * Apply one action to each issue in turn and report what happened.
 *
 * Issues are handled one request at a time with the existing per-issue
 * endpoints, so the server's locking and revision checks still apply and a long
 * batch never waits on a single request. Fixing one field rewrites the chapter
 * archive, which changes the revision of any other issue on the same file. When
 * a resolve is refused for that reason, the issue is fetched again and retried
 * once, but only if it still recommends exactly the change that was selected.
 */
export async function runIssueBatch(
  issues: LibraryIssue[],
  action: IssueBatchAction,
  { post, lookup, onProgress }: IssueBatchDeps,
): Promise<IssueBatchResult> {
  const result: IssueBatchResult = { action, done: 0, skipped: [] };
  for (const [index, issue] of issues.entries()) {
    onProgress?.(index, issues.length);
    try {
      await apply(issue, action, post);
      result.done += 1;
      continue;
    } catch (error) {
      let failure = error;
      if (action === "resolve" && error instanceof ApiError && error.status === 409) {
        const current = await lookup(issue).catch(() => undefined);
        if (current && current.revision !== issue.revision && sameRecommendation(issue, current)) {
          try {
            await apply(current, action, post);
            result.done += 1;
            continue;
          } catch (retryError) {
            failure = retryError;
          }
        }
      }
      result.skipped.push({
        issue,
        message: failure instanceof ApiError && failure.status === 404
          ? "The issue no longer exists"
          : message(failure),
      });
    }
  }
  onProgress?.(issues.length, issues.length);
  return result;
}
