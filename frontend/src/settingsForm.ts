import type { Settings } from "./api/types";

/** What a form changes. Only this is kept and saved: a page that was opened
 * earlier must not put back settings that changed elsewhere since. */
export function changedSettings(form: Settings, saved: Settings): Settings {
  return Object.fromEntries(Object.entries(form).filter(([key, value]) => value !== saved[key]));
}
