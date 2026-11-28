/**
 * No-FOUC (Flash of Unstyled Content) helper.
 *
 * Reads the stored theme preference and applies it synchronously before the
 * React hydration pass. When running in a browser with Redis-cached server
 * preferences, the preference may be injected as a global window variable
 * `__AITBC_THEME__`.
 */

export type ThemeMode = "system" | "light" | "dark" | "high-contrast";

const STORAGE_KEY = "aitbc-theme-preference";

const VALID_MODES: readonly string[] = ["system", "light", "dark", "high-contrast"];

function resolveThemeMode(stored: ThemeMode | null, systemPrefersDark: boolean): ThemeMode {
  if (stored && stored !== "system") {
    return stored;
  }
  return systemPrefersDark ? "dark" : "light";
}

/** Apply the resolved theme to the document element immediately. */
export function applyTheme(mode: ThemeMode): void {
  const resolved =
    mode === "system"
      ? window.matchMedia("(prefers-color-scheme: dark)").matches
        ? "dark"
        : "light"
      : mode;

  document.documentElement.setAttribute("data-aitbc-theme", resolved);
}

export interface StoredThemePreference {
  mode: ThemeMode;
  /** Present only when the stored value carries the flag; absent means "no stored opinion". */
  reducedMotion?: boolean;
  highContrast?: boolean;
}

function coerceMode(raw: string | null): ThemeMode | null {
  if (!raw) return null;
  // ThemeProvider persists the whole preference object as JSON under this key. Reading it
  // as a bare string returned the literal '{"mode":"dark",...}' and treated it as a theme
  // name, so applyTheme wrote that blob into data-aitbc-theme, no CSS selector matched,
  // and the no-FOUC bootstrap produced exactly the flash of wrong theme it exists to
  // prevent. Parse the object form first, and accept a bare mode for older stored values.
  try {
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === "object" && typeof parsed.mode === "string") {
      return VALID_MODES.includes(parsed.mode) ? (parsed.mode as ThemeMode) : null;
    }
  } catch {
    // not JSON — fall through to the legacy bare-string form
  }
  return VALID_MODES.includes(raw) ? (raw as ThemeMode) : null;
}

/**
 * Read the full stored preference — mode plus the a11y flags ThemeProvider
 * persists alongside it. Returns null when nothing usable is stored.
 * `__AITBC_THEME__` carries the mode only, so the flags come back undefined
 * and callers fall back to their media-query defaults.
 */
export function readStoredPreference(): StoredThemePreference | null {
  try {
    // Set by the server-rendered inline script, so it is not on the standard Window type.
    const server = (window as Window & { __AITBC_THEME__?: ThemeMode }).__AITBC_THEME__;
    if (server) {
      return VALID_MODES.includes(server) ? { mode: server } : null;
    }
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    try {
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === "object" && typeof parsed.mode === "string") {
        if (!VALID_MODES.includes(parsed.mode)) return null;
        return {
          mode: parsed.mode as ThemeMode,
          reducedMotion: typeof parsed.reducedMotion === "boolean" ? parsed.reducedMotion : undefined,
          highContrast: typeof parsed.highContrast === "boolean" ? parsed.highContrast : undefined,
        };
      }
    } catch {
      // not JSON — fall through to the legacy bare-string form
    }
    const mode = coerceMode(raw);
    return mode ? { mode } : null;
  } catch {
    return null;
  }
}

/** Read the persisted theme mode (mode-only view of {@link readStoredPreference}). */
export function readStoredTheme(): ThemeMode | null {
  return readStoredPreference()?.mode ?? null;
}

function prefersMedia(query: string): boolean {
  return typeof window.matchMedia === "function" && window.matchMedia(query).matches;
}

/** Apply the stored a11y flags to the document element, media-query backed. */
function applyPreferenceFlags(pref: StoredThemePreference | null, resolvedMode: string): void {
  const highContrast =
    pref?.highContrast ?? prefersMedia("(prefers-contrast: more)");
  const reducedMotion =
    pref?.reducedMotion ?? prefersMedia("(prefers-reduced-motion: reduce)");

  if (highContrast || resolvedMode === "high-contrast") {
    document.documentElement.setAttribute("data-aitbc-contrast", "high");
  } else {
    document.documentElement.removeAttribute("data-aitbc-contrast");
  }

  if (reducedMotion) {
    document.documentElement.setAttribute("data-aitbc-reduced-motion", "true");
  } else {
    document.documentElement.removeAttribute("data-aitbc-reduced-motion");
  }
}

/** Synchronous no-FOUC bootstrap. Call in a `<script>` in `<head>`. */
export function injectNoFOUC(): void {
  const pref = readStoredPreference();
  const systemDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
  const resolved = resolveThemeMode(pref?.mode ?? null, systemDark);
  applyTheme(resolved);
  applyPreferenceFlags(pref, resolved);
}

/** Inline-safe version for embedding in HTML. */
export const NOFOUCScript = `
(function(){
  try {
    var valid = ["system","light","dark","high-contrast"];
    var raw = window.__AITBC_THEME__ || localStorage.getItem("${STORAGE_KEY}");
    var stored = null;
    var hc = null;
    var rm = null;
    if (raw) {
      // ThemeProvider stores the preference object as JSON; older values may be a bare
      // mode string. Reading the JSON as a mode wrote the whole blob into the attribute,
      // matching no CSS rule and causing the exact flash this script prevents.
      try {
        var parsed = JSON.parse(raw);
        if (parsed && typeof parsed === "object" && typeof parsed.mode === "string") {
          if (valid.indexOf(parsed.mode) !== -1) {
            stored = parsed.mode;
            if (typeof parsed.highContrast === "boolean") hc = parsed.highContrast;
            if (typeof parsed.reducedMotion === "boolean") rm = parsed.reducedMotion;
          }
        }
      } catch (e) {
        if (valid.indexOf(raw) !== -1) stored = raw;
      }
      if (!stored && valid.indexOf(raw) !== -1) stored = raw;
    }
    var dark = window.matchMedia("(prefers-color-scheme: dark)").matches;
    var mode = stored || (dark ? "dark" : "light");
    if (mode === "system") mode = dark ? "dark" : "light";
    var de = document.documentElement;
    de.setAttribute("data-aitbc-theme", mode);
    // The a11y flags the provider applies on mount must land here too, or the
    // bootstrap fixes the theme while contrast/reduced-motion still flash.
    var contrast = (hc === null ? window.matchMedia("(prefers-contrast: more)").matches : hc) || mode === "high-contrast";
    if (contrast) { de.setAttribute("data-aitbc-contrast", "high"); } else { de.removeAttribute("data-aitbc-contrast"); }
    var motion = rm === null ? window.matchMedia("(prefers-reduced-motion: reduce)").matches : rm;
    if (motion) { de.setAttribute("data-aitbc-reduced-motion", "true"); } else { de.removeAttribute("data-aitbc-reduced-motion"); }
  } catch (e) {}
})();
`;
