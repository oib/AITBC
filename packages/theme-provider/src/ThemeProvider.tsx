"use client";

import React, { createContext, useContext, useEffect, useState } from "react";

import { readStoredPreference } from "./no-fouc";

export type ThemeMode = "system" | "light" | "dark" | "high-contrast";

export interface ThemePreference {
  mode: ThemeMode;
  reducedMotion: boolean;
  highContrast: boolean;
}

interface ThemeContextValue {
  preference: ThemePreference;
  setMode: (mode: ThemeMode) => void;
  setReducedMotion: (enabled: boolean) => void;
  setHighContrast: (enabled: boolean) => void;
}

const STORAGE_KEY = "aitbc-theme-preference";

const ThemeContext = createContext<ThemeContextValue | undefined>(undefined);

function resolveMode(mode: ThemeMode): Exclude<ThemeMode, "system"> {
  if (mode !== "system") return mode;
  if (typeof window === "undefined") return "dark";
  return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

function writePreference(pref: ThemePreference): void {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(pref));
  } catch {
    // ignore storage errors in private mode
  }
}

// Media queries are only meaningful in a browser. resolveMode above already guards on
// `typeof window`; readPreference's fallbacks do too, so the lazy useState initializer
// is safe during a server render (it just yields the defaults there).
function prefersMedia(query: string): boolean {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") return false;
  return window.matchMedia(query).matches;
}

export function readPreference(): ThemePreference {
  // #3278: the stored mode is validated against the allowed set by
  // readStoredPreference — a corrupt value used to flow straight into
  // data-aitbc-theme. Flags the store does not carry fall back to the OS
  // media queries, same as the nothing-stored case.
  const stored = readStoredPreference();
  if (stored) {
    return {
      mode: stored.mode,
      reducedMotion: stored.reducedMotion ?? prefersMedia("(prefers-reduced-motion: reduce)"),
      highContrast: stored.highContrast ?? prefersMedia("(prefers-contrast: more)"),
    };
  }
  return {
    mode: "system",
    reducedMotion: prefersMedia("(prefers-reduced-motion: reduce)"),
    highContrast: prefersMedia("(prefers-contrast: more)"),
  };
}

export function ThemeProvider({ children }: { children: React.ReactNode }) {
  // Lazy initializer: the stored preference is the *initial* state, so the
  // first effect pass applies it to the DOM instead of the hardcoded
  // defaults. Previously a mount effect read storage after first paint —
  // the apply effect ran once with the defaults, overwriting the no-FOUC
  // script's attributes for a frame (and writing the defaults back to
  // localStorage in between).
  const [preference, setPreference] = useState<ThemePreference>(readPreference);

  useEffect(() => {
    const resolved = resolveMode(preference.mode);
    document.documentElement.setAttribute("data-aitbc-theme", resolved);

    if (preference.highContrast || resolved === "high-contrast") {
      document.documentElement.setAttribute("data-aitbc-contrast", "high");
    } else {
      document.documentElement.removeAttribute("data-aitbc-contrast");
    }

    if (preference.reducedMotion) {
      document.documentElement.setAttribute("data-aitbc-reduced-motion", "true");
    } else {
      document.documentElement.removeAttribute("data-aitbc-reduced-motion");
    }

    writePreference(preference);
  }, [preference]);

  const value: ThemeContextValue = {
    preference,
    setMode: (mode) => setPreference((p: ThemePreference) => ({ ...p, mode })),
    setReducedMotion: (reducedMotion) => setPreference((p: ThemePreference) => ({ ...p, reducedMotion })),
    setHighContrast: (highContrast) =>
      setPreference((p: ThemePreference) => ({
        ...p,
        highContrast,
        mode: highContrast ? "high-contrast" : p.mode === "high-contrast" ? "system" : p.mode,
      })),
  };

  return <ThemeContext.Provider value={value}>{children}</ThemeContext.Provider>;
}

export function useAitbcTheme(): ThemeContextValue {
  const ctx = useContext(ThemeContext);
  if (!ctx) {
    throw new Error("useAitbcTheme must be used within a ThemeProvider");
  }
  return ctx;
}
