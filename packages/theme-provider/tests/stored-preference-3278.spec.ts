/**
 * #3278 pins: stored-preference reading, no-FOUC a11y flags, and the
 * ThemeProvider initial-state fix.
 *
 * - `readStoredPreference` parses the JSON object ThemeProvider writes,
 *   validates `mode` against the allowed set, and carries the a11y flags.
 * - `injectNoFOUC` and the inline `NOFOUCScript` set `data-aitbc-contrast`
 *   and `data-aitbc-reduced-motion` — previously only the theme attribute
 *   was written, so contrast/motion flashed even when the theme did not.
 * - `readPreference` (ThemeProvider) seeds React state lazily, so the
 *   stored preference is applied on the first effect pass instead of the
 *   mount effect overwriting the no-FOUC attributes with defaults.
 */

import { NOFOUCScript, injectNoFOUC, readStoredPreference } from "../src/no-fouc";
import { readPreference } from "../src/ThemeProvider";

// No @types/node in this package — the source pin below reads the provider
// file through CJS require, which jest's runtime provides.
declare const require: (id: string) => any;
declare const __dirname: string;
const fs = require("fs");
const path = require("path");

const STORAGE_KEY = "aitbc-theme-preference";
const THEME_ATTR = "data-aitbc-theme";
const CONTRAST_ATTR = "data-aitbc-contrast";
const MOTION_ATTR = "data-aitbc-reduced-motion";

function setMatchMedia(answers: Record<string, boolean>): void {
  Object.defineProperty(window, "matchMedia", {
    writable: true,
    configurable: true,
    value: (query: string) => ({
      matches: answers[query] ?? false,
      media: query,
      onchange: null,
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    }),
  });
}

function clearDom(): void {
  for (const attr of [THEME_ATTR, CONTRAST_ATTR, MOTION_ATTR]) {
    document.documentElement.removeAttribute(attr);
  }
}

describe("readStoredPreference", () => {
  beforeEach(() => {
    localStorage.clear();
    delete (window as unknown as Record<string, unknown>).__AITBC_THEME__;
  });

  it("returns null when nothing is stored", () => {
    expect(readStoredPreference()).toBeNull();
  });

  it("parses the full preference object including a11y flags", () => {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ mode: "dark", reducedMotion: true, highContrast: true }),
    );
    expect(readStoredPreference()).toEqual({
      mode: "dark",
      reducedMotion: true,
      highContrast: true,
    });
  });

  it("rejects an invalid stored mode instead of passing it through", () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ mode: "neon", reducedMotion: true }));
    expect(readStoredPreference()).toBeNull();
  });

  it("reads a legacy bare mode string with no flags", () => {
    localStorage.setItem(STORAGE_KEY, "light");
    expect(readStoredPreference()).toEqual({ mode: "light" });
  });

  it("honours the server-injected mode with flags undefined", () => {
    (window as unknown as Record<string, unknown>).__AITBC_THEME__ = "high-contrast";
    expect(readStoredPreference()).toEqual({ mode: "high-contrast" });
  });
});

describe("readPreference (ThemeProvider initial state)", () => {
  beforeEach(() => {
    localStorage.clear();
    delete (window as unknown as Record<string, unknown>).__AITBC_THEME__;
    setMatchMedia({});
  });

  it("returns the stored preference", () => {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ mode: "dark", reducedMotion: true, highContrast: false }),
    );
    expect(readPreference()).toEqual({ mode: "dark", reducedMotion: true, highContrast: false });
  });

  it("falls back to media queries for flags the store does not carry", () => {
    setMatchMedia({ "(prefers-reduced-motion: reduce)": true });
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ mode: "light" }));
    expect(readPreference()).toEqual({ mode: "light", reducedMotion: true, highContrast: false });
  });

  it("an invalid stored mode degrades to system, not the bogus value", () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ mode: "neon" }));
    expect(readPreference().mode).toBe("system");
  });
});

describe("injectNoFOUC a11y flags", () => {
  beforeEach(() => {
    localStorage.clear();
    delete (window as unknown as Record<string, unknown>).__AITBC_THEME__;
    setMatchMedia({});
    clearDom();
  });

  it("sets contrast and reduced-motion from the stored object", () => {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ mode: "light", reducedMotion: true, highContrast: true }),
    );
    injectNoFOUC();
    expect(document.documentElement.getAttribute(THEME_ATTR)).toBe("light");
    expect(document.documentElement.getAttribute(CONTRAST_ATTR)).toBe("high");
    expect(document.documentElement.getAttribute(MOTION_ATTR)).toBe("true");
  });

  it("mode high-contrast implies the contrast attribute", () => {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ mode: "high-contrast", reducedMotion: false, highContrast: false }),
    );
    injectNoFOUC();
    expect(document.documentElement.getAttribute(THEME_ATTR)).toBe("high-contrast");
    expect(document.documentElement.getAttribute(CONTRAST_ATTR)).toBe("high");
    expect(document.documentElement.getAttribute(MOTION_ATTR)).toBeNull();
  });

  it("falls back to media queries when the store carries no flags", () => {
    setMatchMedia({ "(prefers-reduced-motion: reduce)": true });
    localStorage.setItem(STORAGE_KEY, "dark"); // legacy bare string: no flags
    injectNoFOUC();
    expect(document.documentElement.getAttribute(MOTION_ATTR)).toBe("true");
    expect(document.documentElement.getAttribute(CONTRAST_ATTR)).toBeNull();
  });
});

describe("NOFOUCScript (inline bootstrap)", () => {
  beforeEach(() => {
    localStorage.clear();
    delete (window as unknown as Record<string, unknown>).__AITBC_THEME__;
    setMatchMedia({});
    clearDom();
  });

  function runScript(): void {
    // The script is an IIFE string meant for a <script> tag — evaluate it
    // for real so the assertions cover what ships, not a paraphrase.
    // eslint-disable-next-line @typescript-eslint/no-implied-eval
    new Function(NOFOUCScript)();
  }

  it("applies theme + contrast + reduced-motion from the stored object", () => {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ mode: "dark", reducedMotion: true, highContrast: true }),
    );
    runScript();
    expect(document.documentElement.getAttribute(THEME_ATTR)).toBe("dark");
    expect(document.documentElement.getAttribute(CONTRAST_ATTR)).toBe("high");
    expect(document.documentElement.getAttribute(MOTION_ATTR)).toBe("true");
  });

  it("clears the a11y attributes when the stored pref disables them", () => {
    document.documentElement.setAttribute(CONTRAST_ATTR, "high");
    document.documentElement.setAttribute(MOTION_ATTR, "true");
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ mode: "light", reducedMotion: false, highContrast: false }),
    );
    runScript();
    expect(document.documentElement.getAttribute(CONTRAST_ATTR)).toBeNull();
    expect(document.documentElement.getAttribute(MOTION_ATTR)).toBeNull();
  });
});

describe("ThemeProvider mount behaviour (source pins)", () => {
  const src = fs.readFileSync(path.join(__dirname, "../src/ThemeProvider.tsx"), "utf8");

  it("seeds state lazily from readPreference, not a mount effect", () => {
    // The defect: useState(hardcoded defaults) + a mount effect calling
    // setPreference(readPreference()) — the apply effect ran once with the
    // defaults before the stored pref landed, overwriting the no-FOUC
    // attributes for a frame.
    expect(src).toContain("useState<ThemePreference>(readPreference)");
    expect(src).not.toContain("setPreference(readPreference())");
  });
});
