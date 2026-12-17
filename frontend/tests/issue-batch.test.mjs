import assert from "node:assert/strict";
import { after, test } from "node:test";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { createServer } from "vite";

const server = await createServer({ server: { middlewareMode: true, hmr: false }, appType: "custom" });
after(() => server.close());
const { runIssueBatch } = await server.ssrLoadModule("/src/issueBatch.ts");
const { ApiError } = await server.ssrLoadModule("/src/api/client.ts");
const { IssueList } = await server.ssrLoadModule("/src/components/MetadataIssues.tsx");

function issue(id, overrides = {}) {
  return {
    id, revision: `${id}-r1`, series_id: 1, series_title: "Tracked", chapter_id: 1, chapter_number: 1,
    kind: "volume_mismatch", file_path: `/library/Tracked/${id}.cbz`, field: "volume",
    current_value: "1", suggested_value: "2", title: "Volume differs", detail: "", ignored: false,
    created_at: "", updated_at: "", ...overrides,
  };
}

test("bulk resolve posts each selected issue with its revision", async () => {
  const calls = [];
  const progress = [];
  const result = await runIssueBatch([issue("a"), issue("b")], "resolve", {
    post: async (path, body) => { calls.push([path, body]); },
    lookup: async () => assert.fail("no lookup without a conflict"),
    onProgress: (done, total) => progress.push(`${done}/${total}`),
  });
  assert.deepEqual(calls, [
    ["/issues/a/resolve", { revision: "a-r1" }],
    ["/issues/b/resolve", { revision: "b-r1" }],
  ]);
  assert.deepEqual(result, { action: "resolve", done: 2, skipped: [] });
  assert.deepEqual(progress, ["0/2", "1/2", "2/2"]);
});

test("a resolve refused because the archive changed is retried with the same recommendation", async () => {
  // Fixing another field in the same file changes this issue's revision only.
  const selected = issue("a", { file_path: "/library/Tracked/shared.cbz" });
  const calls = [];
  const result = await runIssueBatch([selected], "resolve", {
    post: async (path, body) => {
      calls.push(body.revision);
      if (body.revision === "a-r1") throw new ApiError(409, "The issue changed; review the current recommendation");
    },
    lookup: async () => ({ ...selected, revision: "a-r2" }),
  });
  assert.deepEqual(calls, ["a-r1", "a-r2"]);
  assert.equal(result.done, 1);
  assert.deepEqual(result.skipped, []);
});

test("a changed recommendation is skipped instead of applied", async () => {
  const selected = issue("a");
  const calls = [];
  const result = await runIssueBatch([selected, issue("b")], "resolve", {
    post: async (path, body) => {
      calls.push(path);
      if (path === "/issues/a/resolve") throw new ApiError(409, "The issue changed; review the current recommendation");
    },
    lookup: async () => ({ ...selected, revision: "a-r2", suggested_value: "3" }),
  });
  assert.deepEqual(calls, ["/issues/a/resolve", "/issues/b/resolve"]);
  assert.equal(result.done, 1);
  assert.equal(result.skipped.length, 1);
  assert.equal(result.skipped[0].issue.id, "a");
  assert.equal(result.skipped[0].message, "The issue changed; review the current recommendation");
});

test("ignore and restore never retry and report missing issues", async () => {
  const calls = [];
  const result = await runIssueBatch([issue("a"), issue("b")], "ignore", {
    post: async (path) => {
      calls.push(path);
      if (path === "/issues/b/ignore") throw new ApiError(404, "Issue not found");
    },
    lookup: async () => assert.fail("ignore does not look issues up"),
  });
  assert.deepEqual(calls, ["/issues/a/ignore", "/issues/b/ignore"]);
  assert.equal(result.done, 1);
  assert.deepEqual(result.skipped.map((skip) => skip.message), ["The issue no longer exists"]);
});

function renderList(props) {
  return renderToStaticMarkup(createElement(QueryClientProvider, { client: new QueryClient() },
    createElement(MemoryRouter, null, createElement(IssueList, { onChanged: () => {}, ...props })),
  ));
}

test("lists with several issues offer select all and a checkbox per issue", () => {
  const markup = renderList({ issues: [issue("a"), issue("b"), issue("c")] });
  assert.match(markup, /Select all 3/);
  assert.equal(markup.match(/class="issue-select"/g)?.length, 3);
  assert.match(markup, /aria-label="Select Volume differs in Tracked"/);
});

test("a single issue has no bulk controls", () => {
  const markup = renderList({ issues: [issue("a")] });
  assert.doesNotMatch(markup, /Select all/);
  assert.doesNotMatch(markup, /issue-select/);
});
