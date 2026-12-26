/*
 * Theme setting — dark / light / system. The `.dark` class on <html> is the
 * one switch the token layer reads (theme.css `.dark` block, index.css
 * custom-variant); this module is its one writer. "system" follows the OS
 * via prefers-color-scheme and re-applies live when the OS flips.
 */

export type ThemeSetting = "system" | "light" | "dark";

const STORAGE_KEY = "sp-theme";
const MEDIA_QUERY = "(prefers-color-scheme: dark)";

export function themeSetting(): ThemeSetting {
  const stored = localStorage.getItem(STORAGE_KEY);
  return stored === "light" || stored === "dark" ? stored : "system";
}

export function setThemeSetting(setting: ThemeSetting): void {
  if (setting === "system") localStorage.removeItem(STORAGE_KEY);
  else localStorage.setItem(STORAGE_KEY, setting);
  applyTheme();
}

export function applyTheme(): void {
  const setting = themeSetting();
  const dark =
    setting === "dark" ||
    (setting === "system" && window.matchMedia(MEDIA_QUERY).matches);
  document.documentElement.classList.toggle("dark", dark);
}

/** Boot wiring: apply once now, then track OS changes while on "system". */
export function watchSystemTheme(): void {
  applyTheme();
  window.matchMedia(MEDIA_QUERY).addEventListener("change", () => {
    if (themeSetting() === "system") applyTheme();
  });
}
