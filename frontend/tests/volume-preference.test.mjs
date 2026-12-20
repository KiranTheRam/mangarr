import assert from "node:assert/strict";
import { after, test } from "node:test";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

const server = await createServer({ server: { middlewareMode: true, hmr: false }, appType: "custom" });
after(() => server.close());
const { VolumeSettings } = await server.ssrLoadModule("/src/pages/Settings.tsx");
const { AutomationModal } = await server.ssrLoadModule("/src/components/SeriesAutomation.tsx");

test("global preference offers an optional reset only when the saved value changes", () => {
  const render = (value, saved, reset) => renderToStaticMarkup(createElement(VolumeSettings, {
    form: { prefer_complete_volumes: value, reset_volume_overrides: reset },
    saved: { prefer_complete_volumes: saved }, setForm() {},
  }));
  for (const saved of ["true", "false"]) {
    const changed = saved === "true" ? "false" : "true";
    assert.doesNotMatch(render(saved, saved), /Reset all series/);
    assert.match(render(changed, saved), /type="checkbox"\/> Reset all series/);
    assert.match(render(changed, saved, "true"), /type="checkbox" checked=""/);
  }
});

test("series can inherit or explicitly choose either preference", () => {
  const render = (value) => renderToStaticMarkup(createElement(QueryClientProvider,
    { client: new QueryClient() }, createElement(AutomationModal, {
      series: {
        title: "Example", source_priority: [], global_source_order: [], blocked_sources: [],
        blocked_groups: [], preferred_groups: [], monitor_mode: "all", merge_volumes: false,
        global_prefer_complete_volumes: true, prefer_complete_volumes: value,
      },
    }),
  ));
  assert.match(render(null), /value="" selected="">Use global setting \(on\)/);
  assert.match(render(false), /value="false" selected="">Off/);
  assert.match(render(true), /value="true" selected="">On/);
});
