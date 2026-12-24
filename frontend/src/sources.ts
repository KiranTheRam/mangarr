/** Display names for source identifiers, shared by Settings and series pages. */
export const SOURCE_LABELS: Record<string, string> = {
  mangaplus: "MangaPlus",
  webtoons: "WEBTOON",
  tcbscans: "TCB Scans",
  mangadex: "MangaDex",
  mangafire: "MangaFire",
  weebcentral: "WeebCentral",
  atsumaru: "Atsumaru",
  fanfox: "FanFox",
  asura: "Asura Scans",
  toonily: "Toonily",
  viz: "VIZ (official metadata)",
  wikipedia: "Wikipedia (metadata)",
  nyaa: "Nyaa (torrents)",
};

export const SUWAYOMI_PREFIX = "suwayomi:";

/** Names of the user's Suwayomi sources, loaded once by the app shell. */
let suwayomiLabels: Record<string, string> = {};

export function setSuwayomiLabels(labels: Record<string, string>): void {
  suwayomiLabels = labels;
}

export function sourceLabel(name: string): string {
  if (name.startsWith(SUWAYOMI_PREFIX)) {
    // files keep their source after it is removed from the settings
    const label = suwayomiLabels[name];
    return label ? `${label} · Suwayomi` : `Suwayomi source ${name.slice(SUWAYOMI_PREFIX.length)}`;
  }
  return SOURCE_LABELS[name] ?? name;
}

/** Names the Suwayomi sources mentioned in a message or history entry, which
 * hold their ids. Leaves addresses such as http://suwayomi:4567 alone. */
export function nameSources(text: string): string {
  return text.replace(/(?<![\w/.@])suwayomi:-?\d+(?![\d/])/g, sourceLabel);
}

export interface SuwayomiEntry {
  id: string;
  name: string;
  enabled: boolean;
  /** Whether refreshes may link series on this site by title. */
  auto_link: boolean;
}

export function suwayomiEntries(raw: string | undefined): SuwayomiEntry[] {
  try {
    const parsed = JSON.parse(raw || "[]");
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}
