import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import type { Prowlarr, ProwlarrIndexer } from "../api/types";
import { ErrorNotice, Toggle } from "./common";

/** Runs one request that answers with the new state and shows that. Every
 * change here is saved by its request; none waits for Save Changes. */
function useChange<T = void>(request: (input: T) => Promise<Prowlarr>, onDone?: () => void) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: request,
    onSuccess: (state) => {
      queryClient.setQueryData(["prowlarr"], state);
      // indexers added by hand before may have been taken over
      void queryClient.invalidateQueries({ queryKey: ["settings"] });
      onDone?.();
    },
  });
}

export function ProwlarrSettings({ torrentsEnabled }: { torrentsEnabled: boolean }) {
  const { data, error, refetch } = useQuery({
    queryKey: ["prowlarr"],
    queryFn: () => api.get<Prowlarr>("/prowlarr"),
  });
  return (
    <section className="settings-section" aria-labelledby="prowlarr-title">
      <h3 id="prowlarr-title">Prowlarr (optional)</h3>
      <p className="section-hint">
        Connect once to search Prowlarr's torrent indexers. Mangarr picks the ones with comics or
        books and follows your changes in Prowlarr. Changes here are saved right away.
      </p>
      <ErrorNotice error={error} retry={() => void refetch()} />
      {data && (data.connected ? <Connected state={data} torrentsEnabled={torrentsEnabled} /> : <ConnectionForm />)}
    </section>
  );
}

function ConnectionForm({ url: savedUrl = "" }: { url?: string }) {
  const [url, setUrl] = useState(savedUrl);
  const [apiKey, setApiKey] = useState("");
  const connect = useChange(
    (connection: { url: string; api_key: string }) => api.put("/prowlarr", connection), () => setApiKey(""));
  return <form onSubmit={(event) => { event.preventDefault(); connect.mutate({ url, api_key: apiKey }); }}>
    <div className="form-row">
      <label htmlFor="prowlarr-url">Prowlarr address</label>
      <input id="prowlarr-url" type="text" inputMode="url" autoCapitalize="none" autoCorrect="off"
        placeholder="http://prowlarr:9696" value={url} onChange={(event) => setUrl(event.target.value)} />
    </div>
    <div className="form-row">
      <label htmlFor="prowlarr-key">API key</label>
      <input id="prowlarr-key" type="password" autoComplete="new-password" aria-describedby="prowlarr-key-hint"
        value={apiKey} onChange={(event) => setApiKey(event.target.value)} />
    </div>
    <p id="prowlarr-key-hint" className="section-hint">In Prowlarr, under Settings → General.</p>
    <button className="btn primary" disabled={connect.isPending || !url.trim() || !apiKey.trim()}>
      {connect.isPending ? "Connecting…" : "Connect"}
    </button>
    <ErrorNotice error={connect.error} />
  </form>;
}

function Connected({ state, torrentsEnabled }: { state: Prowlarr; torrentsEnabled: boolean }) {
  const sync = useChange(() => api.post("/prowlarr/sync"));
  const disconnect = useChange(() => api.del("/prowlarr"));
  return <>
    {!torrentsEnabled && <p className="setup-step">
      Next, turn on qBittorrent below. Mangarr searches torrents only when it can download them.
    </p>}
    <p className="setup-line">
      <button className="btn sm" disabled={sync.isPending} onClick={() => sync.mutate()}>
        {sync.isPending ? "Syncing…" : "Sync now"}
      </button>{" "}
      <span role="status">
        {state.synced_at && `Synced ${new Date(state.synced_at).toLocaleString()}. `}Repeats daily.
      </span>
    </p>
    {state.error && <div className="error-banner" role="alert">
      The latest sync failed, so nothing was changed: {state.error}.
    </div>}
    <ErrorNotice error={sync.error} />
    <IndexerList state={state} />
    <details className="advanced">
      <summary>Advanced: categories and connection</summary>
      {state.indexers.length > 0 && <>
        <h4>Categories</h4>
        <p className="section-hint">
          Mangarr searches comics (7030) and books (7000), as indexers file manga under either. Use
          only 7030 for an indexer that returns too many novels. Empty goes back to the automatic choice.
        </p>
        {state.indexers.map((indexer) => <Categories key={`${indexer.id} ${indexer.categories}`} indexer={indexer} />)}
      </>}
      <h4>Connection</h4>
      <ConnectionForm url={state.url} />
      <p className="section-hint setup-line">
        Disconnecting removes the indexers above from Mangarr. Prowlarr itself is not changed.
      </p>
      <button className="btn" disabled={disconnect.isPending} onClick={() => disconnect.mutate()}>Disconnect</button>
      <ErrorNotice error={disconnect.error} />
    </details>
  </>;
}

const NOTES: Record<ProwlarrIndexer["state"], string> = {
  on: "",
  off: "Off.",
  disabled: "Disabled in Prowlarr.",
  built_in: "Off, as Mangarr already searches Nyaa itself.",
  limit: "Not searched, as enough others are on.",
};

export function IndexerList({ state }: { state: Prowlarr }) {
  const change = useChange(({ id, enabled }: { id: string; enabled: boolean }) =>
    api.patch(`/prowlarr/indexers/${id}`, { enabled }));
  const skipped = state.indexers.filter((indexer) => indexer.state === "off" || indexer.state === "limit").length;
  return <>
    {state.indexers.length === 0 && <p className="section-hint">
      Prowlarr has no torrent indexers with comics or books yet. Add some there, then sync.
    </p>}
    <ul className="priority-list" aria-label="Indexers from Prowlarr">
      {state.indexers.map((indexer) => {
        const on = indexer.state === "on";
        return <li className={`priority-row${on ? "" : " disabled"}`} key={indexer.id}>
          <span className="priority-name">{indexer.name}</span>
          <span className="priority-hint">{NOTES[indexer.state]}</span>
          <Toggle on={on} disabled={change.isPending || indexer.state === "disabled"}
            label={`Search ${indexer.name}`} onChange={(enabled) => change.mutate({ id: indexer.id, enabled })} />
        </li>;
      })}
    </ul>
    <ErrorNotice error={change.error} />
    {state.indexers.length - skipped >= state.limit - 1 && skipped > 0 && <p className="section-hint">
      Mangarr searches at most {state.limit} indexers, including those you add by hand. Switch one off to use another.
    </p>}
    {state.unusable.length > 0 && <p className="section-hint">
      Not used, as they have no comics or books: {state.unusable.join(", ")}.
    </p>}
  </>;
}

function Categories({ indexer }: { indexer: ProwlarrIndexer }) {
  const [value, setValue] = useState(indexer.custom_categories ? indexer.categories : "");
  const save = useChange((categories: string) => api.patch(`/prowlarr/indexers/${indexer.id}`, { categories }));
  const saved = indexer.custom_categories ? indexer.categories : "";
  return <form onSubmit={(event) => { event.preventDefault(); save.mutate(value); }}>
    <div className="form-row">
      <label htmlFor={`categories-${indexer.id}`}>{indexer.name}</label>
      <input id={`categories-${indexer.id}`} type="text" inputMode="numeric" value={value}
        placeholder={indexer.custom_categories ? "Automatic" : `Automatic: ${indexer.categories}`}
        onChange={(event) => setValue(event.target.value.replace(/\s/g, ""))} />
      <button className="btn sm" disabled={save.isPending || value === saved}>Save</button>
    </div>
    <ErrorNotice error={save.error} />
  </form>;
}
