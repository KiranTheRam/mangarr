import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { api } from "../api/client";
import type { Settings as SettingsType, SuwayomiTestResult } from "../api/types";
import { SOURCE_LABELS, suwayomiEntries, type SuwayomiEntry } from "../sources";
import { Icon } from "./Icon";
import { ErrorNotice, Toggle } from "./common";

/** Suwayomi connection and the extension sources used from it. Each chosen
 * source then appears in the Sources list above, where it is ordered. */
export function SuwayomiSettings({ form, setForm }: {
  form: SettingsType;
  setForm: (form: SettingsType) => void;
}) {
  const auth = form.suwayomi_auth ?? "none";
  const entries = suwayomiEntries(form.suwayomi_sources);
  const update = (next: SuwayomiEntry[]) => setForm({ ...form, suwayomi_sources: JSON.stringify(next) });
  const set = (key: string) => (event: { target: { value: string } }) =>
    setForm({ ...form, [key]: event.target.value });

  const test = useMutation({
    mutationFn: () => api.post<SuwayomiTestResult>("/settings/suwayomi/test", {
      url: form.suwayomi_url ?? "",
      auth,
      username: form.suwayomi_username ?? "",
      password: form.suwayomi_password ?? "",
    }),
  });

  return (
    <div className="settings-section">
      <h3>Suwayomi (optional)</h3>
      <p className="section-hint">
        Use the extensions installed in a Suwayomi server as extra sources. Install extensions in
        Suwayomi, then load and add them here. Added sources join the end of the Sources list
        above. Mangarr reads chapters straight through Suwayomi and saves them itself.
      </p>
      <div className="form-row">
        <label htmlFor="suwayomi-url">URL</label>
        <input id="suwayomi-url" type="text" inputMode="url" autoCapitalize="none" autoCorrect="off"
          placeholder="http://suwayomi:4567" value={form.suwayomi_url ?? ""} onChange={set("suwayomi_url")} />
      </div>
      <div className="form-row">
        <label htmlFor="suwayomi-auth">Login</label>
        <select id="suwayomi-auth" value={auth} onChange={set("suwayomi_auth")}>
          <option value="none">None</option>
          <option value="basic">Basic authentication</option>
          <option value="ui_login">Suwayomi UI login</option>
        </select>
      </div>
      {auth !== "none" && <>
        <div className="form-row">
          <label htmlFor="suwayomi-username">Username</label>
          <input id="suwayomi-username" type="text" autoComplete="off"
            value={form.suwayomi_username ?? ""} onChange={set("suwayomi_username")} />
        </div>
        <div className="form-row">
          <label htmlFor="suwayomi-password">Password</label>
          <input id="suwayomi-password" type="password" autoComplete="new-password"
            value={form.suwayomi_password ?? ""} onChange={set("suwayomi_password")} />
        </div>
        <p className="section-hint">Re-enter the password after changing the URL or username.</p>
      </>}

      {entries.length > 0 && (
        <div className="priority-list" aria-label="Suwayomi sources in use">
          {entries.map((entry) => (
            <div className={`priority-row${entry.enabled ? "" : " disabled"}`} key={entry.id}>
              <span className="priority-name">{entry.name}</span>
              <span className="priority-hint">
                {entry.auto_link
                  ? "Series with a matching title are linked automatically."
                  : "Link series by hand under Edit sources on the series page."}
              </span>
              <span className="priority-toggle">
                <span>Auto-link</span>
                <Toggle on={entry.auto_link} label={`Link series on ${entry.name} automatically`}
                  onChange={(auto_link) => update(entries.map((item) =>
                    item.id === entry.id ? { ...item, auto_link } : item))} />
              </span>
              <button className="btn icon-btn" title="Remove" aria-label={`Remove ${entry.name}`}
                onClick={() => update(entries.filter((item) => item.id !== entry.id))}>
                <Icon name="close" />
              </button>
            </div>
          ))}
        </div>
      )}

      <div className="form-row" style={{ marginTop: 12 }}>
        <label></label>
        <button className="btn" onClick={() => test.mutate()} disabled={test.isPending || !form.suwayomi_url}>
          {test.isPending ? "Connecting…" : "Test and load sources"}
        </button>
        {test.data && (
          <span role="status" style={{ fontSize: 13, color: "var(--success)" }}>
            <Icon name="check" /> Connected to Suwayomi {test.data.version}
          </span>
        )}
      </div>
      <ErrorNotice error={test.error} />
      {test.data?.warning && <p className="section-hint" role="alert">{test.data.warning}.</p>}
      {test.data && (
        <SuwayomiSourcePicker
          available={test.data.sources}
          chosen={new Set(entries.map((entry) => entry.id))}
          onAdd={(source) => update([
            ...entries, { id: source.id, name: source.name.slice(0, 100), enabled: true, auto_link: false },
          ])}
        />
      )}
    </div>
  );
}

export function SuwayomiSourcePicker({ available, chosen, onAdd }: {
  available: SuwayomiTestResult["sources"];
  chosen: Set<string>;
  onAdd: (source: SuwayomiTestResult["sources"][number]) => void;
}) {
  const languages = [...new Set(available.map((source) => source.lang))].sort();
  const [language, setLanguage] = useState(languages.includes("en") ? "en" : "");
  const shown = available.filter((source) =>
    !chosen.has(source.id) && (!language || source.lang === language));

  if (available.length === 0) {
    return <p className="section-hint">No extensions are installed in Suwayomi yet.</p>;
  }
  return <>
    <div className="form-row">
      <label htmlFor="suwayomi-language">Installed sources</label>
      <select id="suwayomi-language" value={language} onChange={(event) => setLanguage(event.target.value)}>
        <option value="">All languages</option>
        {languages.map((lang) => <option key={lang} value={lang}>{lang}</option>)}
      </select>
    </div>
    {shown.length === 0 && <p className="section-hint">Every source in this language is already added.</p>}
    <div className="priority-list">
      {shown.map((source) => (
        <div className="priority-row" key={source.id}>
          <span className="priority-name">{source.name}</span>
          <span className="priority-hint">
            {source.nsfw && "Adult content. "}
            {source.built_in &&
              `Mangarr already has ${SOURCE_LABELS[source.built_in] ?? source.built_in} built in; add this only as a backup.`}
          </span>
          <button className="btn sm" aria-label={`Add ${source.name}`} onClick={() => onAdd(source)}>Add</button>
        </div>
      ))}
    </div>
  </>;
}
