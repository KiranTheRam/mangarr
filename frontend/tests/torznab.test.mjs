import assert from "node:assert/strict";
import { after, test } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createServer } from "vite";

const server = await createServer({ server: { middlewareMode: true, hmr: false }, appType: "custom" });
after(() => server.close());
const { TorznabSettings, importedIndexers } = await server.ssrLoadModule("/src/pages/Settings.tsx");
const render = (form) => renderToStaticMarkup(createElement(
  QueryClientProvider, { client: new QueryClient() }, createElement(TorznabSettings, { form, setForm() {} })));

test("Torznab starts optional and scheduled torrent fallback is off", () => {
  const html = render({ torznab_indexers: "[]", torrent_query_templates: "{series}" });
  assert.match(html, /Add Torznab indexer/);
  assert.match(html, /aria-label="Search torrents for missing monitored chapters" aria-pressed="false"/);
  assert.match(html, /Default torrent query templates/);
  assert.match(html, /\{chapter:03d\}/);
  assert.match(html, /\{volume:02d\}/);
});

test("multiple feeds retain masked keys and their enabled flags", () => {
  const entry = { id: "one", name: "Prowlarr", url: "http://prowlarr/1/api", api_key: "••••••••", categories: "7030,7020", search_type: "search", enabled: true };
  const html = render({ torznab_indexers: JSON.stringify([entry, { ...entry, id: "two", name: "Jackett", enabled: false, search_type: "book" }]), torrent_monitor_enabled: "true" });
  assert.equal((html.match(/<fieldset/g) ?? []).length, 2);
  assert.match(html, /id="one-api_key" type="password"[^>]*value="••••••••"/);
  assert.match(html, /value="7030,7020"/);
  assert.match(html, /value="book" selected=""/);
  assert.match(html, /aria-label="Enable indexer" aria-pressed="false"/);
  assert.match(html, /aria-label="Search torrents for missing monitored chapters" aria-pressed="true"/);
});

test("indexers from Prowlarr keep their category and get unique names", () => {
  const found = [
    { name: "Nyaa.si", url: "http://prowlarr:9696/2/api", categories: "7000", enabled: true },
    { name: "Tracker", url: "http://prowlarr:9696/3/api", categories: "7030", enabled: true },
  ];
  const added = importedIndexers([{ name: "Tracker" }, { name: "Tracker (Prowlarr)" }], found, "key");
  assert.deepEqual(added.map(({ id, ...rest }) => rest), [
    { name: "Nyaa.si", url: found[0].url, api_key: "key", categories: "7000", search_type: "search", enabled: true },
    { name: "Tracker (Prowlarr 2)", url: found[1].url, api_key: "key", categories: "7030", search_type: "search", enabled: true },
  ]);
  assert.notEqual(added[0].id, added[1].id);
});
