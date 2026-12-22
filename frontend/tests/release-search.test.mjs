import assert from "node:assert/strict";
import { after, test } from "node:test";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { createServer } from "vite";

const server = await createServer({ server: { middlewareMode: true, hmr: false }, appType: "custom" });
after(() => server.close());
const { InteractiveSearch } = await server.ssrLoadModule("/src/components/InteractiveSearch.tsx");
const { SourcePriority } = await server.ssrLoadModule("/src/pages/Settings.tsx");
const { chapterLabel } = await server.ssrLoadModule("/src/components/common.tsx");
const { descriptionHtml } = await server.ssrLoadModule("/src/sanitize.ts");
const { default: Activity } = await server.ssrLoadModule("/src/pages/Activity.tsx");

const release = (fields) => ({
  kind: "direct", volume_number: null, covered_chapter_ids: [], source_name: "weebcentral", title: "Blame! - Chapter 1",
  title_matches_series: null, chapter_id: 1, chapter_number: 1, external_id: "a", group: "", url: "", magnet: "",
  size_bytes: 0, seeders: 0, leechers: 0, ...fields,
});
const failure = { source_name: "mangafire", reason: "timed out", since: "2026-12-22T03:00:00Z", last_failed_at: "2026-12-22T03:05:00Z" };

function search(seed) {
  const client = new QueryClient();
  seed(client);
  return renderToStaticMarkup(createElement(QueryClientProvider, { client },
    createElement(InteractiveSearch, { seriesId: 9, title: "Blame!", onClose() {} })));
}

test("direct releases show while the torrent search is still running", () => {
  const html = search((client) => {
    client.setQueryData(["releases", "direct", "series_id=9"], [release({})]);
    client.setQueryData(["failing-sources"], [failure]);
  });
  assert.match(html, /Blame! - Chapter 1/);
  assert.match(html, /Searching torrent indexers…/);
  assert.doesNotMatch(html, /Results may be missing/);
});

test("a finished search names the sources it could not ask", () => {
  const html = search((client) => {
    client.setQueryData(["releases", "direct", "series_id=9"], []);
    client.setQueryData(["releases", "torrents", "series_id=9", ""], []);
    client.setQueryData(["failing-sources"], [failure]);
  });
  assert.match(html, /No releases found/);
  assert.match(html, /Results may be missing: MangaFire timed out\./);
  assert.doesNotMatch(html, /Searching/);
});

test("Settings flags a failing source only while it is enabled", () => {
  const render = (enabled) => renderToStaticMarkup(createElement(SourcePriority, {
    form: { source_mangafire_enabled: enabled, source_priority: "mangafire" }, setForm() {}, failures: [failure],
  }));
  assert.match(render("true"), /Not working since .*timed out/);
  assert.doesNotMatch(render("false"), /Not working/);
});

test("chapter labels keep every decimal of an extra", () => {
  assert.deepEqual([1, 10.5, 167.75, 0.1].map((n) => chapterLabel(n)), ["Ch. 1", "Ch. 10.5", "Ch. 167.75", "Ch. 0.1"]);
  assert.equal(chapterLabel(3, 2), "Vol. 2 Ch. 3");
});

test("history links to the series and names the source", () => {
  const client = new QueryClient();
  client.setQueryData(["history"], [{ id: 1, series_id: 9, event: "grabbed", detail: "Blame! - Chapter 1",
    source_name: "weebcentral", created_at: "2026-12-22T03:00:00Z", series_title: "Blame!" }]);
  const html = renderToStaticMarkup(createElement(QueryClientProvider, { client },
    createElement(MemoryRouter, { initialEntries: ["/activity?tab=history"] }, createElement(Activity))));
  assert.match(html, /href="\/series\/9"[^>]*>Blame!</);
  assert.match(html, /WeebCentral/);
});

test("MangaUpdates markdown becomes formatting, AniList HTML stays as it is", () => {
  assert.equal(descriptionHtml("From Kodansha:  \nA city.\n\n**Original Manga:** Comic Days\n\n##### Notes: Nominated.\n"),
    "From Kodansha:<br>A city.<br><br><b>Original Manga:</b> Comic Days<br><br>Notes: Nominated.");
  assert.equal(descriptionHtml("One.<br>\nTwo * three ** four"), "One.<br>\nTwo * three ** four");
});
