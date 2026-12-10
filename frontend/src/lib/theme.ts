// Light, dark or automatic (the system's) theme, saved per browser under "om-theme", the same
// setting the server's pages use. index.html's inline script applies the saved choice before the
// first paint (no flash); this keeps <html data-theme> and the saved setting in step afterwards,
// across tabs too. omakase.css picks the colours from data-theme.

import { useSyncExternalStore } from "react";

export const THEME_KEY = "om-theme";
export const THEMES = ["light", "dark", "auto"] as const;
export type ThemeChoice = (typeof THEMES)[number];

export function isThemeChoice(value: unknown): value is ThemeChoice {
  return typeof value === "string" && (THEMES as readonly string[]).includes(value);
}

const listeners = new Set<() => void>();
let started = false;

function notify(): void {
  for (const listener of [...listeners]) listener();
}

function darkQuery(): MediaQueryList | null {
  return typeof window !== "undefined" && typeof window.matchMedia === "function"
    ? window.matchMedia("(prefers-color-scheme: dark)")
    : null;
}

/** The theme in use: <html data-theme>, which the inline script set from the saved choice. */
export function themeChoice(): ThemeChoice {
  const value = document.documentElement.getAttribute("data-theme");
  return isThemeChoice(value) ? value : "auto";
}

/** Whether the page is dark now (for "auto", the system's setting). */
export function isDark(): boolean {
  const choice = themeChoice();
  if (choice !== "auto") return choice === "dark";
  return darkQuery()?.matches ?? false;
}

/** Applies and saves a choice. Saving can fail (private modes): the choice still applies here. */
export function setTheme(choice: ThemeChoice): void {
  document.documentElement.setAttribute("data-theme", choice);
  try {
    localStorage.setItem(THEME_KEY, choice);
  } catch {
    // Not saved; this page still uses it.
  }
  notify();
}

/** Listens for the system's setting and other tabs' choices. Once per page. */
function start(): void {
  if (started || typeof window === "undefined") return;
  started = true;
  darkQuery()?.addEventListener?.("change", notify);
  window.addEventListener("storage", (event) => {
    if (event.key !== THEME_KEY) return;
    const value = event.newValue ?? "auto";
    if (isThemeChoice(value)) document.documentElement.setAttribute("data-theme", value);
    notify();
  });
}

function subscribe(listener: () => void): () => void {
  start();
  listeners.add(listener);
  return () => listeners.delete(listener);
}

const snapshot = () => `${themeChoice()}:${isDark() ? "dark" : "light"}`;

/** The current choice, and whether the page is dark, kept up to date. */
export function useTheme(): { choice: ThemeChoice; dark: boolean } {
  const value = useSyncExternalStore(subscribe, snapshot, () => "auto:light");
  const [choice, shade] = value.split(":");
  return { choice: isThemeChoice(choice) ? choice : "auto", dark: shade === "dark" };
}

export const THEME_LABELS: Record<ThemeChoice, string> = { light: "Light", dark: "Dark", auto: "Auto" };
