import { useEffect, useState, type FormEvent, type ReactNode } from "react";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import type {
  Settings, Suwayomi, SuwayomiChoice, SuwayomiExtension, SuwayomiExtensions, SuwayomiSite,
} from "../api/types";
import { SOURCE_LABELS } from "../sources";
import { Icon } from "./Icon";
import { ErrorNotice, Toggle } from "./common";

const START_COMMAND = "docker compose --profile suwayomi up -d";

/** Runs one request that answers with the new overview and shows that. Every
 * change here is saved by its request; none waits for Save Changes. */
function useChange<T = void>(request: (input: T) => Promise<Suwayomi>, onDone?: () => void) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: request,
    onSuccess: (overview) => {
      queryClient.setQueryData(["suwayomi"], overview);
      onDone?.();
    },
  });
}

/** How soon to look again: while a check runs or Suwayomi is being started. */
export function pollInterval(overview: Suwayomi | undefined): number | false {
  if (overview?.sites.some((site) => site.checking)) return 2000;
  return overview?.state === "not_started" ? 5000 : false;
}

export function languageName(code: string): string {
  if (code === "all") return "All languages";
  try {
    return new Intl.DisplayNames(["en"], { type: "language" }).of(code) ?? code;
  } catch {
    return code;
  }
}

/** Sites read through Suwayomi's extensions. Shows the next step first: start
 * Suwayomi, add a store, then search for sites and add them. */
export function SuwayomiSettings({ saved }: { saved: Settings }) {
  const queryClient = useQueryClient();
  const { data, error, refetch } = useQuery({
    queryKey: ["suwayomi"],
    queryFn: () => api.get<Suwayomi>("/suwayomi"),
    refetchInterval: ({ state }) => pollInterval(state.data),
  });
  // The Sources list and source names elsewhere come from other requests.
  const inUse = data && JSON.stringify([data.saved_address, data.sites.map((site) => [site.id, site.enabled])]);
  useEffect(() => {
    if (!inUse) return;
    for (const key of ["settings", "sources", "source-labels", "failing-sources"]) {
      void queryClient.invalidateQueries({ queryKey: [key] });
    }
  }, [inUse, queryClient]);

  return (
    <section className="settings-section" aria-labelledby="suwayomi-title">
      <h3 id="suwayomi-title">Suwayomi sites (optional)</h3>
      <p className="section-hint">
        Read from many more sites, through extensions that run in Suwayomi. Changes here are saved right away.
      </p>
      <ErrorNotice error={error} retry={() => void refetch()} />
      {data && <>
        <NextStep overview={data} />
        {data.warning && <p className="section-hint" role="alert">{data.warning}.</p>}
        {data.sites.length > 0 && <Sites overview={data} />}
        {data.state === "ready" && data.stores.length > 0 && <AddSites overview={data} />}
        <Advanced overview={data} saved={saved} />
      </>}
    </section>
  );
}

function NextStep({ overview }: { overview: Suwayomi }) {
  switch (overview.state) {
    case "not_started":
      return <div className="setup-step" role="status">
        <p>Suwayomi is not running. Start it from the folder with your <code>docker-compose.yml</code>:</p>
        <p><code>{START_COMMAND}</code></p>
        <p>This page continues by itself once it is up.</p>
      </div>;
    case "missing":
      return <div className="setup-step">
        <p>Suwayomi runs the extensions. It is part of Mangarr's current Compose file. Start it with:</p>
        <p><code>{START_COMMAND}</code></p>
        <p>If you already run Suwayomi, enter its address below instead.</p>
      </div>;
    case "ready":
      return overview.stores.length > 0 ? null : <div className="setup-step">
        <p>
          Extensions come from a store. Paste the address of one you trust; you only do this once.
        </p>
        <StoreForm />
      </div>;
    default:
      return <div className="error-banner" role="alert">
        {overview.message}. {overview.state !== "unusable" && "Check the address and login below."}
      </div>;
  }
}

function StoreForm() {
  const [url, setUrl] = useState("");
  const add = useChange((address: string) => api.post("/suwayomi/stores", { url: address }), () => setUrl(""));
  const submit = (event: FormEvent) => {
    event.preventDefault();
    add.mutate(url);
  };
  return <form onSubmit={submit}>
    <div className="form-row">
      <label htmlFor="suwayomi-store">Store address</label>
      <input id="suwayomi-store" type="text" inputMode="url" autoCapitalize="none" autoCorrect="off"
        aria-describedby="suwayomi-store-hint" value={url} onChange={(event) => setUrl(event.target.value)} />
      <button className="btn primary" disabled={add.isPending || !url.trim()}>
        {add.isPending ? "Adding…" : "Add store"}
      </button>
    </div>
    <p id="suwayomi-store-hint" className="section-hint">
      Extensions are programs that run in Suwayomi, so only add stores you trust. Mangarr does not
      come with a store or recommend one.
    </p>
    <ErrorNotice error={add.error} />
  </form>;
}

// ------------------------------------------------------------- your sites

function Sites({ overview }: { overview: Suwayomi }) {
  const updates = new Set(overview.sites.filter((site) => site.update).map((site) => site.pkg)).size;
  const updateAll = useChange(() => api.post("/suwayomi/extensions/update", {}));
  return <>
    <h4>Your sites</h4>
    <p className="section-hint">
      Auto-link finds your series on a site when they refresh, by title and author. If it is not sure,
      it leaves a series for you to link under Edit sources on the series page. The order is set in the
      Sources list above.
    </p>
    {updates > 0 && overview.state === "ready" && <p className="setup-line">
      {updates === 1 ? "1 extension has an update." : `${updates} extensions have updates.`}{" "}
      <button className="btn sm" disabled={updateAll.isPending} onClick={() => updateAll.mutate()}>
        {updateAll.isPending ? "Updating…" : "Update all"}
      </button>
    </p>}
    <ErrorNotice error={updateAll.error} />
    <ul className="priority-list" aria-label="Your Suwayomi sites">
      {overview.sites.map((site) => (
        <SiteRow key={site.id} site={site} connected={overview.state === "ready"} />
      ))}
    </ul>
  </>;
}

export function siteStatus(site: SuwayomiSite): { label: string; color: string; next: string } {
  if (site.checking) return { label: "Checking…", color: "blue", next: "Opening one page of a chapter." };
  if (site.missing) {
    return { label: "Not installed", color: "red", next: "Its extension is gone from Suwayomi. Install it again to use this site." };
  }
  if (!site.check) return { label: "Not checked", color: "gray", next: "" };
  const checked = `Checked ${new Date(site.check.at).toLocaleString()}.`;
  switch (site.check.result) {
    case "works":
      return { label: "Works", color: "green", next: checked };
    case "cloudflare":
      return { label: "Blocked by Cloudflare", color: "orange", next: `Set up FlareSolverr in Suwayomi, then check again. ${checked}` };
    case "flaresolverr":
      return { label: "FlareSolverr failed", color: "orange", next: `The site ${site.check.detail}. Look at FlareSolverr's log, then check again. ${checked}` };
    case "unreachable":
      return { label: "Suwayomi did not answer", color: "orange", next: `Check again once Suwayomi is running. ${checked}` };
    default: {
      const advice = site.update ? "Update its extension, then check again." : "Check again later or use another site.";
      return { label: "Broken", color: "red", next: `The site ${site.check.detail}. ${advice} ${checked}` };
    }
  }
}

function SiteRow({ site, connected }: { site: SuwayomiSite; connected: boolean }) {
  const [choosing, setChoosing] = useState(false);
  const change = useChange((request: () => Promise<Suwayomi>) => request());
  const path = `/suwayomi/sites/${encodeURIComponent(site.id)}`;
  const toggle = (patch: Partial<SuwayomiSite>) => change.mutate(() => api.patch(path, patch));
  const status = siteStatus(site);
  const action = (label: string, request: () => Promise<Suwayomi>) => (
    <button className="btn sm" aria-label={`${label}: ${site.name}`} disabled={change.isPending || !connected}
      onClick={() => change.mutate(request)}>{label}</button>
  );
  return <li className={`priority-row site-row${site.enabled ? "" : " disabled"}`}>
    <span className="site-text">
      <span className="priority-name">{site.name}</span>{" "}
      <span className={`pill ${status.color}`} role="status">{status.label}</span>
      <span className="priority-hint">
        {status.next}
        {site.built_in && ` Mangarr has ${SOURCE_LABELS[site.built_in] ?? site.built_in} built in, so this is only a backup.`}
        {site.obsolete && " Its store no longer offers this extension."}
      </span>
    </span>
    <span className="site-actions">
      {site.missing
        ? action("Install again", async () => (await api.post<{ overview: Suwayomi }>(
            "/suwayomi/sites", { pkg: site.pkg, source_ids: [site.id] })).overview)
        : !site.checking && action(site.check ? "Check again" : "Check", () => api.post(`${path}/check`))}
      {site.update && action("Update", () => api.post("/suwayomi/extensions/update", { pkg: site.pkg }))}
      {site.languages > 1 && connected && (
        <button className="btn sm" aria-expanded={choosing} aria-label={`Languages: ${site.name}`}
          onClick={() => setChoosing(!choosing)}>Languages</button>
      )}
      <span className="priority-toggle">
        <span>Auto-link</span>
        <Toggle on={site.auto_link} disabled={change.isPending} label={`Link series on ${site.name} by title`}
          onChange={(auto_link) => toggle({ auto_link })} />
      </span>
      <span className="priority-toggle">
        <span>Enabled</span>
        <Toggle on={site.enabled} disabled={change.isPending} label={`Use ${site.name}`}
          onChange={(enabled) => toggle({ enabled })} />
      </span>
      <button className="btn icon-btn" title="Remove" aria-label={`Remove ${site.name}`} disabled={change.isPending}
        onClick={() => change.mutate(() => api.del(path))}>
        <Icon name="close" />
      </button>
    </span>
    {choosing && <MoreLanguages pkg={site.pkg} />}
    <ErrorNotice error={change.error} />
  </li>;
}

function MoreLanguages({ pkg }: { pkg: string }) {
  const { data, error } = useQuery({
    queryKey: ["suwayomi-languages", pkg],
    queryFn: () => api.get<SuwayomiChoice[]>(`/suwayomi/extensions/${encodeURIComponent(pkg)}/sources`),
    staleTime: 0,
  });
  return <>
    <ErrorNotice error={error} />
    {data && <LanguagePicker pkg={pkg} choices={data} />}
  </>;
}

/** Adds one more site of an extension that has one per language. */
export function LanguagePicker({ pkg, choices, onDone }: {
  pkg: string;
  choices: SuwayomiChoice[];
  onDone?: () => void;
}) {
  const queryClient = useQueryClient();
  const [chosen, setChosen] = useState("");
  const add = useChange(
    async (id: string) => (await api.post<{ overview: Suwayomi }>("/suwayomi/sites", { pkg, source_ids: [id] })).overview,
    () => {
      setChosen("");
      void queryClient.invalidateQueries({ queryKey: ["suwayomi-languages", pkg] });
      onDone?.();
    });
  const left = choices.filter((choice) => !choice.added);
  if (left.length === 0) return <p className="section-hint">Every language is added.</p>;
  return <div className="language-picker">
    <label htmlFor={`language-${pkg}`}>Language</label>
    <select id={`language-${pkg}`} value={chosen} onChange={(event) => setChosen(event.target.value)}>
      <option value="">Choose…</option>
      {left.map((choice) => <option key={choice.id} value={choice.id}>{languageName(choice.lang)}</option>)}
    </select>
    <button className="btn sm" disabled={!chosen || add.isPending} onClick={() => add.mutate(chosen)}>
      {add.isPending ? "Adding…" : "Add"}
    </button>
    <ErrorNotice error={add.error} />
  </div>;
}

// ------------------------------------------------------------- add a site

function AddSites({ overview }: { overview: Suwayomi }) {
  const queryClient = useQueryClient();
  const [typed, setTyped] = useState("");
  const [search, setSearch] = useState({ query: "", language: overview.language, adult: false, page: 1 });
  useEffect(() => {
    const timer = setTimeout(() => setSearch((now) => now.query === typed ? now : { ...now, query: typed, page: 1 }), 250);
    return () => clearTimeout(timer);
  }, [typed]);

  const { data, error, refetch } = useQuery({
    queryKey: ["suwayomi-extensions", search],
    queryFn: () => api.get<SuwayomiExtensions>(`/suwayomi/extensions?${new URLSearchParams({
      query: search.query, language: search.language, adult: String(search.adult), page: String(search.page),
    })}`),
    placeholderData: keepPreviousData,
  });
  // "Added" depends on the sites, and stores change what is offered
  const depends = JSON.stringify([overview.sites.map((site) => site.id), overview.stores.map((store) => store.url)]);
  useEffect(() => {
    void queryClient.invalidateQueries({ queryKey: ["suwayomi-extensions"] });
  }, [depends, queryClient]);

  // the chosen language stays in the list even if no extension has it; MangaDex
  // and extensions write some codes differently (pt-br, pt-BR)
  const languages = (data?.languages ?? []).filter((code) => code.toLowerCase() !== search.language.toLowerCase());
  if (search.language) languages.unshift(search.language);
  return <>
    <h4>Add a site</h4>
    <div className="site-search">
      <label htmlFor="site-query">Search</label>
      <input id="site-query" type="search" autoCapitalize="none" autoCorrect="off" placeholder="Site name"
        value={typed} onChange={(event) => setTyped(event.target.value)} />
      <label htmlFor="site-language">Language</label>
      <select id="site-language" value={search.language}
        onChange={(event) => setSearch({ ...search, language: event.target.value, page: 1 })}>
        <option value="">All languages</option>
        {languages.map((code) => <option key={code} value={code}>{languageName(code)}</option>)}
      </select>
      <span className="site-adult">
        <span id="site-adult">Adult sites</span>
        <Toggle on={search.adult} label="Show adult sites"
          onChange={(adult) => setSearch({ ...search, adult, page: 1 })} />
      </span>
    </div>
    <ErrorNotice error={error} retry={() => void refetch()} />
    {data && <ExtensionList found={data} language={search.language} />}
    {data && data.pages > 1 && <div className="setup-line">
      <button className="btn sm" disabled={data.page <= 1}
        onClick={() => setSearch({ ...search, page: data.page - 1 })}>Previous</button>{" "}
      <span>Page {data.page} of {data.pages}</span>{" "}
      <button className="btn sm" disabled={data.page >= data.pages}
        onClick={() => setSearch({ ...search, page: data.page + 1 })}>Next</button>
    </div>}
  </>;
}

export function ExtensionList({ found, language }: { found: SuwayomiExtensions; language: string }) {
  return <>
    <p className="section-hint" role="status">
      {found.total === 1 ? "1 site" : `${found.total} sites`}
      {found.hidden_adult > 0 && `, not counting ${found.hidden_adult} adult ${found.hidden_adult === 1 ? "site" : "sites"}`}
    </p>
    <ul className="priority-list" aria-label="Sites to add">
      {found.items.map((item) => <ExtensionRow key={item.pkg} item={item} language={language} />)}
    </ul>
  </>;
}

function ExtensionRow({ item, language }: { item: SuwayomiExtension; language: string }) {
  const [choices, setChoices] = useState<SuwayomiChoice[]>([]);
  const add = useChange(async () => {
    const answer = await api.post<{ choices: SuwayomiChoice[]; overview: Suwayomi }>(
      "/suwayomi/sites", { pkg: item.pkg, language });
    setChoices(answer.choices);
    return answer.overview;
  });
  const notes: ReactNode[] = [
    item.lang === "all" ? "Several languages." : `${languageName(item.lang)}.`,
    item.adult && " Adult.",
    item.built_in && ` Mangarr already has ${SOURCE_LABELS[item.built_in] ?? item.built_in} built in; add this only as a backup.`,
  ];
  return <li className="priority-row site-row">
    <span className="site-text">
      <span className="priority-name">{item.name}</span>{" "}
      <span className="priority-hint">{notes}</span>
    </span>
    {item.added ? <span className="pill gray">Added</span> : (
      <button className="btn sm" aria-label={`Add ${item.name}`} disabled={add.isPending || choices.length > 0}
        onClick={() => add.mutate()}>
        {add.isPending ? "Adding…" : "Add"}
      </button>
    )}
    {choices.length > 0 && <LanguagePicker pkg={item.pkg} choices={choices} onDone={() => setChoices([])} />}
    <ErrorNotice error={add.error} />
  </li>;
}

// --------------------------------------------------------------- advanced

function Advanced({ overview, saved }: { overview: Suwayomi; saved: Settings }) {
  const remove = useChange((url: string) => api.post("/suwayomi/stores/remove", { url }));
  const ready = overview.state === "ready";
  return <details className="advanced" open={!ready && overview.state !== "not_started"}>
    <summary>Advanced: {ready && overview.stores.length > 0 && "extension stores and "}connection</summary>
    {ready && overview.stores.length > 0 && <>
      <h4>Extension stores</h4>
      <p className="section-hint">Sites from a store you remove keep working, but get no more updates.</p>
      <ul className="priority-list" aria-label="Extension stores">
        {overview.stores.map((store) => <li className="priority-row" key={store.url}>
          <span className="priority-name">{store.name}</span>
          <span className="priority-hint store-address">{store.url}</span>
          <button className="btn icon-btn" title="Remove" aria-label={`Remove store ${store.name}`}
            disabled={remove.isPending} onClick={() => remove.mutate(store.url)}><Icon name="close" /></button>
        </li>)}
      </ul>
      <ErrorNotice error={remove.error} />
      <StoreForm />
    </>}
    <Connection overview={overview} saved={saved} />
  </details>;
}

function Connection({ overview, saved }: { overview: Suwayomi; saved: Settings }) {
  const [form, setForm] = useState({
    url: saved.suwayomi_url ?? "", auth: saved.suwayomi_auth ?? "none",
    username: saved.suwayomi_username ?? "", password: saved.suwayomi_password ?? "",
  });
  const connect = useChange((connection: typeof form) => api.put("/suwayomi/connection", connection));
  const forget = () => {
    const empty = { url: "", auth: "none", username: "", password: "" };
    setForm(empty);
    connect.mutate(empty);
  };
  const set = (key: keyof typeof form) => (event: { target: { value: string } }) =>
    setForm({ ...form, [key]: event.target.value });
  return <form onSubmit={(event) => { event.preventDefault(); connect.mutate(form); }}>
    <h4>Connection</h4>
    <p className="section-hint">
      {overview.default_address
        ? "Only needed to use another Suwayomi than the one in Mangarr's Compose file."
        : "The address of your Suwayomi, version 2.4.2373 or newer."}
      {overview.version && ` Connected to Suwayomi ${overview.version}.`}
    </p>
    <div className="form-row">
      <label htmlFor="suwayomi-url">Address</label>
      <input id="suwayomi-url" type="text" inputMode="url" autoCapitalize="none" autoCorrect="off"
        placeholder="http://suwayomi:4567" value={form.url} onChange={set("url")} />
    </div>
    <div className="form-row">
      <label htmlFor="suwayomi-auth">Login</label>
      <select id="suwayomi-auth" value={form.auth} onChange={set("auth")}>
        <option value="none">None</option>
        <option value="basic">Basic authentication</option>
        <option value="ui_login">Suwayomi UI login</option>
      </select>
    </div>
    {form.auth !== "none" && <>
      <div className="form-row">
        <label htmlFor="suwayomi-username">Username</label>
        <input id="suwayomi-username" type="text" autoComplete="off" value={form.username} onChange={set("username")} />
      </div>
      <div className="form-row">
        <label htmlFor="suwayomi-password">Password</label>
        <input id="suwayomi-password" type="password" autoComplete="new-password" value={form.password} onChange={set("password")} />
      </div>
      <p className="section-hint">Enter the password again after changing the address or username.</p>
    </>}
    <button className="btn" disabled={connect.isPending || !form.url.trim()}>
      {connect.isPending ? "Connecting…" : "Connect"}
    </button>{" "}
    {overview.saved_address && <button type="button" className="btn" disabled={connect.isPending} onClick={forget}>
      {overview.default_address ? "Use the one from Compose" : "Disconnect"}
    </button>}
    <ErrorNotice error={connect.error} />
  </form>;
}
