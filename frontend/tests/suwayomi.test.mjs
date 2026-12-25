import assert from "node:assert/strict";
import { after, test } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createServer } from "vite";

const server = await createServer({ server: { middlewareMode: true, hmr: false }, appType: "custom" });
after(() => server.close());
const { SourcePriority } = await server.ssrLoadModule("/src/pages/Settings.tsx");
const { ExtensionList, LanguagePicker, SuwayomiSettings, pollInterval, siteStatus } =
  await server.ssrLoadModule("/src/components/SuwayomiSettings.tsx");
const { changedSettings } = await server.ssrLoadModule("/src/settingsForm.ts");
const { ErrorNotice } = await server.ssrLoadModule("/src/components/common.tsx");
const { nameSources, setSuwayomiLabels, sourceLabel, suwayomiEntries } = await server.ssrLoadModule("/src/sources.ts");

const render = (component, props, data = {}) => {
  const client = new QueryClient();
  for (const [key, value] of Object.entries(data)) client.setQueryData([key], value);
  return renderToStaticMarkup(createElement(QueryClientProvider, { client }, createElement(component, props)));
};

const at = "2026-01-02T03:04:05Z";
const site = {
  id: "42", name: "MangaPill (EN)", enabled: true, auto_link: false, pkg: "ext.pill", adult: false, built_in: "",
  check: { result: "works", detail: "", at }, checking: false, missing: false, update: false, obsolete: false, languages: 1,
};
const store = { name: "A store", url: "https://store.example.org/index.json" };
const ready = {
  state: "ready", message: "", version: "v2.4.2373", warning: "", saved_address: false, default_address: true,
  language: "en", stores: [store], sites: [site],
};
const settings = (overview, saved = {}) => render(SuwayomiSettings, { saved }, { suwayomi: { ...ready, ...overview } });

const form = {
  source_priority: "mangadex", source_mangadex_enabled: "true",
  suwayomi_sources: JSON.stringify([{ id: "42", name: "MangaPill (EN)", enabled: true }]),
};

test("a chosen source is ordered with the built-in ones and has no proxy switch", () => {
  const html = render(SourcePriority, { form, setForm() {}, switchSite() {} });
  assert.equal((html.match(/class="priority-row/g) ?? []).length, 2);
  assert.ok(html.indexOf("MangaDex") < html.indexOf("MangaPill (EN)"));
  assert.match(html, /aria-label="Disable MangaPill \(EN\)"/);
  assert.doesNotMatch(html, /Use proxy for MangaPill/);
});

test("switching a site in the source list saves it at once and leaves the form alone", () => {
  const switched = [];
  const tree = SourcePriority({
    form, setForm: () => assert.fail("the form does not hold sites"),
    switchSite: (id, enabled) => switched.push([id, enabled]),
  });
  const walk = (node) => {
    if (Array.isArray(node)) return node.forEach(walk);
    if (!node?.props) return;
    if (node.props.label === "Disable MangaPill (EN)") node.props.onChange(false);
    walk(node.props.children);
  };
  walk(tree);
  assert.deepEqual(switched, [["42", false]]);
});

test("a form saves only what was changed in it", () => {
  const saved = { a: "1", b: "2" };
  assert.deepEqual(changedSettings({ a: "1", b: "3" }, saved), { b: "3" });
  assert.deepEqual(changedSettings({ a: "1", b: "2" }, saved), {});  // typed back
  // b changed elsewhere meanwhile: the edit to a does not bring the old value back
  const edits = changedSettings({ ...saved, a: "9" }, saved);
  assert.deepEqual({ ...saved, b: "new", ...edits }, { a: "9", b: "new" });
});

test("each state leads with its next step", () => {
  const start = settings({ state: "not_started", stores: [], sites: [] });
  assert.match(start, /docker compose --profile suwayomi up -d/);
  assert.doesNotMatch(start, /role="alert"|Store address|<details[^>]* open/);  // nothing is wrong
  assert.match(settings({ state: "missing", default_address: false, stores: [], sites: [] }), /<details[^>]* open/);

  const empty = settings({ stores: [], sites: [] });
  assert.match(empty, /<label for="suwayomi-store">Store address/);
  assert.match(empty, /only add stores you trust/);
  assert.doesNotMatch(empty, /https?:\/\/(?!suwayomi:4567)/);  // no store is suggested
  assert.doesNotMatch(empty, /site-query/);

  const working = settings({});
  assert.match(working, /<label for="site-query">Search/);
  assert.match(working, /aria-label="Remove store A store"/);

  const down = settings({ state: "unreachable", message: "Could not reach Suwayomi", saved_address: true, stores: [] });
  assert.match(down, /role="alert">Could not reach Suwayomi/);
  assert.match(down, /<details[^>]* open/);
  assert.match(down, /MangaPill \(EN\)/);
});

test("logins stay hidden until needed and the password masked", () => {
  assert.doesNotMatch(settings({}), /suwayomi-password/);
  const login = settings({}, { suwayomi_url: "http://x", suwayomi_auth: "basic", suwayomi_password: "••••••••" });
  assert.match(login, /id="suwayomi-password" type="password"[^>]*value="••••••••"/);
});

test("a site says whether it works and what to do", () => {
  const status = (changes) => siteStatus({ ...site, ...changes });
  const check = (result, detail = "") => ({ check: { result, detail, at } });
  assert.equal(status({}).label, "Works");
  assert.match(status(check("cloudflare")).next, /FlareSolverr/);
  const solver = status(check("flaresolverr", "is blocked by Cloudflare: Suwayomi could not reach FlareSolverr"));
  assert.equal(solver.label, "FlareSolverr failed");
  assert.match(solver.next, /^The site is blocked by Cloudflare: Suwayomi could not reach FlareSolverr\. Look at/);
  assert.match(status(check("broken", "lists no chapters")).next, /^The site lists no chapters\. Check again later/);
  assert.match(status({ ...check("broken", "x"), update: true }).next, /Update its extension/);
  assert.match(status(check("unreachable")).next, /once Suwayomi is running/);
  assert.equal(status({ checking: true }).label, "Checking…");
  assert.equal(status({ check: null }).label, "Not checked");
  assert.match(status({ missing: true }).next, /Install it again/);
});

test("every control of a site is labelled with its name", () => {
  const html = settings({ sites: [{ ...site, update: true, languages: 3 }] });
  for (const label of ["Check again: ", "Update: ", "Languages: ", "Remove ", "Use "]) {
    assert.match(html, new RegExp(`aria-label="${label}MangaPill \\(EN\\)"`));
  }
  assert.match(html, /aria-label="Link series on MangaPill \(EN\) by title" aria-pressed="false"/);
  assert.match(html, /1 extension has an update/);
});

test("sites to add show twins and adult sites, and what is already added", () => {
  const item = { pkg: "a", name: "Weeb Central", lang: "en", adult: false, built_in: "weebcentral", added: false };
  const html = render(ExtensionList, { language: "en", found: {
    items: [item, { ...item, pkg: "b", name: "Many", lang: "all", adult: true, built_in: "", added: true }],
    total: 2, hidden_adult: 1, page: 1, pages: 1, languages: ["en"],
  } });
  assert.match(html, /already has WeebCentral built in/);
  assert.match(html, /not counting 1 adult site/);
  assert.match(html, /aria-label="Add Weeb Central"/);
  assert.match(html, /Several languages\. Adult\./);
  assert.doesNotMatch(html, /aria-label="Add Many"/);
});

test("only languages that are not added yet can be picked", () => {
  const choice = { id: "1", name: "Many (EN)", lang: "en", added: true };
  const html = render(LanguagePicker, { pkg: "x", choices: [choice, { ...choice, id: "2", lang: "fr", added: false }] });
  assert.match(html, /<option value="2">French/);
  assert.doesNotMatch(html, /English/);
  assert.match(render(LanguagePicker, { pkg: "x", choices: [choice] }), /Every language is added/);
});

test("the page looks again only while something is going on", () => {
  assert.equal(pollInterval(ready), false);
  assert.equal(pollInterval({ ...ready, sites: [{ ...site, checking: true }] }), 2000);
  assert.equal(pollInterval({ ...ready, state: "not_started" }), 5000);
  assert.equal(pollInterval(undefined), false);
});

test("labels survive a removed source and unreadable settings", () => {
  setSuwayomiLabels({ "suwayomi:42": "MangaPill (EN)" });
  assert.equal(sourceLabel("suwayomi:42"), "MangaPill (EN) · Suwayomi");
  assert.equal(sourceLabel("suwayomi:9"), "Suwayomi source 9");
  assert.deepEqual(suwayomiEntries("{broken"), []);
});

test("messages and history name sources instead of showing their ids", () => {
  setSuwayomiLabels({ "suwayomi:42": "MangaPill (EN)", "suwayomi:-7": "Other" });
  assert.equal(nameSources("upgrade from suwayomi:42: Berserk"), "upgrade from MangaPill (EN) · Suwayomi: Berserk");
  assert.equal(nameSources("Errors from suwayomi:-7, suwayomi:9"), "Errors from Other · Suwayomi, Suwayomi source 9");
  assert.equal(nameSources("GET http://suwayomi:4567/api"), "GET http://suwayomi:4567/api");
  assert.match(render(ErrorNotice, { error: new Error("suwayomi:42 search failed") }), /MangaPill \(EN\) · Suwayomi search failed/);
});
