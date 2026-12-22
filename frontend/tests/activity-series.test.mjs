import assert from "node:assert/strict";
import { after, test } from "node:test";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { createServer } from "vite";

const server = await createServer({ server: { middlewareMode: true, hmr: false }, appType: "custom" });
after(() => server.close());
const { default: Activity, intervalLabel, removalWarning } = await server.ssrLoadModule("/src/pages/Activity.tsx");
const { chapterMatchesFilter } = await server.ssrLoadModule("/src/pages/SeriesDetail.tsx");
const { default: SeriesActions } = await server.ssrLoadModule("/src/components/SeriesActions.tsx");

test("the Activity tab comes from the URL and falls back to Queue", () => {
  const client = new QueryClient();
  client.setQueryData(["schedule"], [
    { id: "monitor", interval_seconds: 3600, next_run_at: null, running: false, started_at: "2026-12-21T10:00:00Z",
      finished_at: "2026-12-21T10:01:00Z", outcome: "warning", detail: "4 checked, 1 failed" },
  ]);
  const render = (url) => renderToStaticMarkup(createElement(QueryClientProvider, { client },
    createElement(MemoryRouter, { initialEntries: [url] }, createElement(Activity))));
  const jobs = render("/activity?tab=jobs");
  assert.match(jobs, /aria-pressed="true">Jobs/);
  assert.match(jobs, /Series monitor/);
  assert.match(jobs, /pill orange">warning/);
  assert.match(jobs, /4 checked, 1 failed/);
  for (const url of ["/activity", "/activity?tab=nope", "/activity?tab=toString"])
    assert.match(render(url), /aria-pressed="true">Queue/);
});

test("task intervals read as words", () => {
  assert.deepEqual([8, 60, 1020, 3600, 21600, 86400].map(intervalLabel),
    ["Every 8 seconds", "Every minute", "Every 17 minutes", "Every hour", "Every 6 hours", "Every day"]);
});

test("only active torrents need a removal warning", () => {
  const item = (kind, status) => ({ kind, status, title: "Vol. 5", series_title: "Test" });
  assert.equal(removalWarning([item("direct", "downloading"), item("torrent", "failed")]), null);
  assert.match(removalWarning([item("torrent", "downloading")]), /Remove “Vol\. 5”\?.*deletes its downloaded data/);
  assert.match(removalWarning([item("torrent", "queued"), item("direct", "queued")]), /Remove 2 downloads\?.*1 active torrent /);
});

test("chapter filters leave excluded chapters to the full list", () => {
  const chapter = { excluded: false, downloaded: false, monitored: true };
  const matches = (value) => ["all", "missing", "downloaded", "monitored"].filter((f) => chapterMatchesFilter(value, f));
  assert.deepEqual(matches(chapter), ["all", "missing", "monitored"]);
  assert.deepEqual(matches({ ...chapter, downloaded: true, monitored: false }), ["all", "downloaded"]);
  assert.deepEqual(matches({ ...chapter, excluded: true }), ["all"]);
});

test("series actions collapse into Files and More menus", () => {
  globalThis.window ??= {};
  const html = renderToStaticMarkup(createElement(SeriesActions, { files: [], series: [] }));
  assert.match(html, /Files/);
  assert.match(html, /More/);
  assert.equal(html.match(/aria-expanded="false"/g).length, 2);
});
