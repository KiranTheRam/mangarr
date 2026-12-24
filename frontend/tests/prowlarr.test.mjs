import assert from "node:assert/strict";
import { after, test } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createServer } from "vite";

const server = await createServer({ server: { middlewareMode: true, hmr: false }, appType: "custom" });
after(() => server.close());
const { ProwlarrSettings } = await server.ssrLoadModule("/src/components/ProwlarrSettings.tsx");

const indexer = { id: "a", name: "Tracker", state: "on", categories: "7030,7000", custom_categories: false };
const connected = {
  connected: true, url: "http://prowlarr:9696", synced_at: "2026-01-02T03:04:05Z", error: "", unusable: [], limit: 20,
  indexers: [indexer],
};
const render = (state, torrentsEnabled = true) => {
  const client = new QueryClient();
  client.setQueryData(["prowlarr"], state);
  return renderToStaticMarkup(createElement(
    QueryClientProvider, { client }, createElement(ProwlarrSettings, { torrentsEnabled })));
};

test("connecting takes an address and a key, and nothing else", () => {
  const html = render({ ...connected, connected: false, url: "", synced_at: null, indexers: [] });
  assert.equal((html.match(/<input/g) ?? []).length, 2);
  assert.match(html, /<label for="prowlarr-key">API key/);
  assert.match(html, /id="prowlarr-key" type="password"/);
  assert.match(html, />Connect</);
  assert.doesNotMatch(html, /Advanced|7030/);
});

test("a connected Prowlarr lists its indexers and why some are not searched", () => {
  const html = render({ ...connected, unusable: ["TV only"], indexers: [
    indexer, { ...indexer, id: "b", name: "Nyaa.si", state: "built_in" }, { ...indexer, id: "c", name: "Paused", state: "disabled" },
  ] });
  assert.match(html, /aria-label="Search Tracker" aria-pressed="true"/);
  assert.match(html, /aria-label="Search Nyaa\.si" aria-pressed="false"/);
  assert.match(html, /already searches Nyaa itself/);
  assert.match(html, /aria-label="Search Paused" aria-pressed="false" disabled=""/);
  assert.match(html, /no comics or books: TV only/);
  assert.match(html, /placeholder="Automatic: 7030,7000"/);
  assert.doesNotMatch(html, /<details[^>]* open/);
  assert.doesNotMatch(html, /at most 20/);
});

test("a failed sync, a full list and missing qBittorrent are explained", () => {
  const many = Array.from({ length: 21 }, (_, n) => ({ ...indexer, id: `${n}`, name: `I${n}`, state: n < 20 ? "on" : "off" }));
  const html = render({ ...connected, error: "Could not reach Prowlarr; check its URL", indexers: many }, false);
  assert.match(html, /role="alert">The latest sync failed, so nothing was changed: Could not reach Prowlarr/);
  assert.match(html, /at most 20 indexers/);
  assert.match(html, /turn on qBittorrent below/);
});
