import assert from "node:assert/strict";
import { after, test } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createServer } from "vite";

const server = await createServer({ server: { middlewareMode: true, hmr: false }, appType: "custom" });
after(() => server.close());
const { SourcePriority } = await server.ssrLoadModule("/src/pages/Settings.tsx");
const { SuwayomiSettings, SuwayomiSourcePicker } =
  await server.ssrLoadModule("/src/components/SuwayomiSettings.tsx");
const { ErrorNotice } = await server.ssrLoadModule("/src/components/common.tsx");
const { nameSources, setSuwayomiLabels, sourceLabel, suwayomiEntries } = await server.ssrLoadModule("/src/sources.ts");
const render = (component, props) => renderToStaticMarkup(createElement(
  QueryClientProvider, { client: new QueryClient() }, createElement(component, props)));

const entry = { id: "42", name: "MangaPill (EN)", enabled: true, auto_link: false };
const form = {
  source_priority: "mangadex", source_mangadex_enabled: "true",
  suwayomi_url: "http://suwayomi:4567", suwayomi_sources: JSON.stringify([entry]),
};

test("a chosen source is ordered with the built-in ones and has no proxy switch", () => {
  const html = render(SourcePriority, { form, setForm() {} });
  assert.equal((html.match(/class="priority-row/g) ?? []).length, 2);
  assert.ok(html.indexOf("MangaDex") < html.indexOf("MangaPill (EN)"));
  assert.match(html, /aria-label="Disable MangaPill \(EN\)"/);
  assert.doesNotMatch(html, /Use proxy for MangaPill/);
});

test("disabling a source keeps its other settings", () => {
  let next;
  const tree = SourcePriority({ form, setForm: (value) => { next = value; } });
  const toggles = [];
  const walk = (node) => {
    if (Array.isArray(node)) return node.forEach(walk);
    if (!node?.props) return;
    if (node.props.label === "Disable MangaPill (EN)") toggles.push(node);
    walk(node.props.children);
  };
  walk(tree);
  toggles[0].props.onChange(false);
  assert.deepEqual(JSON.parse(next.suwayomi_sources), [{ ...entry, enabled: false }]);
  assert.equal(next.source_mangadex_enabled, "true");
});

test("automatic linking is off and logins stay hidden until needed", () => {
  const html = render(SuwayomiSettings, { form, setForm() {} });
  assert.match(html, /aria-label="Link series on MangaPill \(EN\) automatically" aria-pressed="false"/);
  assert.doesNotMatch(html, /suwayomi-password/);
  const login = render(SuwayomiSettings, {
    form: { ...form, suwayomi_auth: "basic", suwayomi_password: "••••••••" }, setForm() {} });
  assert.match(login, /id="suwayomi-password" type="password"[^>]*value="••••••••"/);
});

test("the picker shows English first, hides added sources and flags built-in twins", () => {
  const html = render(SuwayomiSourcePicker, {
    chosen: new Set(["42"]), onAdd() {},
    available: [
      { id: "42", name: "MangaPill (EN)", lang: "en", nsfw: false, built_in: "" },
      { id: "7", name: "Weeb Central (EN)", lang: "en", nsfw: false, built_in: "weebcentral" },
      { id: "8", name: "Autre (FR)", lang: "fr", nsfw: false, built_in: "" },
    ],
  });
  assert.doesNotMatch(html, /Add MangaPill|Autre/);
  assert.match(html, /already has WeebCentral built in/);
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
