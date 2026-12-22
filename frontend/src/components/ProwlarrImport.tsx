import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { api } from "../api/client";
import type { ProwlarrIndexer } from "../api/types";

/** Lists the indexers set up in Prowlarr so they can be added as Torznab
 * indexers. The address and key are only kept by the indexers added. */
export function ProwlarrImport({ addedUrls, onAdd }: {
  addedUrls: string[];
  onAdd: (indexers: ProwlarrIndexer[], apiKey: string) => void;
}) {
  const [url, setUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  const load = useMutation({
    mutationFn: async (connection: { url: string; api_key: string }) => ({
      // the key these came with, even if the field is edited afterwards
      apiKey: connection.api_key,
      indexers: await api.post<ProwlarrIndexer[]>("/settings/prowlarr/indexers", connection),
    }),
  });
  const found = load.data?.indexers ?? [];
  const isNew = (indexer: ProwlarrIndexer) =>
    indexer.enabled && indexer.categories !== "" && !addedUrls.includes(indexer.url);
  const add = (indexers: ProwlarrIndexer[]) => onAdd(indexers, load.data!.apiKey);

  return (
    <div role="group" aria-labelledby="prowlarr-import" style={{ margin: "20px 0" }}>
      <h4 id="prowlarr-import" style={{ margin: "0 0 4px" }}>Import from Prowlarr</h4>
      <p className="section-hint">
        Load the torrent indexers already set up in Prowlarr and add the ones you want. Its API key is
        under Settings → General in Prowlarr.
      </p>
      <div className="form-row">
        <label htmlFor="prowlarr-url">Prowlarr URL</label>
        <input id="prowlarr-url" type="text" inputMode="url" autoCapitalize="none" autoCorrect="off"
          placeholder="http://prowlarr:9696" value={url} onChange={(event) => setUrl(event.target.value)} />
      </div>
      <div className="form-row">
        <label htmlFor="prowlarr-key">Prowlarr API key</label>
        <input id="prowlarr-key" type="password" autoComplete="new-password" value={apiKey}
          onChange={(event) => setApiKey(event.target.value)} />
      </div>
      <button type="button" className="btn" disabled={load.isPending || !url.trim() || !apiKey.trim()}
        onClick={() => load.mutate({ url: url.trim(), api_key: apiKey.trim() })}>
        {load.isPending ? "Loading…" : "Load indexers"}
      </button>{" "}
      {found.filter(isNew).length > 1 && (
        <button type="button" className="btn" onClick={() => add(found.filter(isNew))}>
          Add all {found.filter(isNew).length}
        </button>
      )}
      {load.error && <p role="alert">{load.error.message}</p>}
      {load.data && found.length === 0 && <p className="section-hint">Prowlarr has no torrent indexers.</p>}
      {found.length > 0 && (
        <ul style={{ listStyle: "none", margin: "12px 0 0", padding: 0 }}>
          {found.map((indexer) => (
            <li key={indexer.url} style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 10, padding: "6px 0" }}>
              <strong>{indexer.name}</strong>
              <span className="section-hint" style={{ flex: 1, margin: 0 }}>
                {addedUrls.includes(indexer.url) ? "Added"
                  : !indexer.enabled ? "Disabled in Prowlarr"
                  : indexer.categories === "" ? "Has no comics or books category"
                  : indexer.categories === "7030" ? "Comics" : "Books (it has no comics category)"}
              </span>
              {isNew(indexer) && (
                <button type="button" className="btn sm" aria-label={`Add ${indexer.name}`}
                  onClick={() => add([indexer])}>Add</button>
              )}
            </li>
          ))}
        </ul>
      )}
      {load.data && <p className="section-hint">Save Changes to keep the indexers you added.</p>}
    </div>
  );
}
