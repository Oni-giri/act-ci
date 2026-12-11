// Search (Omakase's CommandPalette): "/" or Cmd/Ctrl+K opens it, Esc closes, Enter goes. It lists
// the pages, the repos (their runs) and the theme choices.

import { useLayoutEffect, useMemo } from "react";
import { useShell } from "../lib/data";
import { NAV, repoRunsHref, useGo } from "../lib/nav";
import { closeSearch, searchOpen, toggleSearch, openSearch, useSearchOpen } from "../lib/search";
import { dialogOpen, isSearchChord, isSearchSlash } from "../lib/shortcuts";
import { setTheme, THEME_LABELS, THEMES, useTheme } from "../lib/theme";
import { CommandPalette, type PaletteItem } from "../omakase";
import { NAV_ICONS } from "./Sidebar";

export function SearchPalette() {
  const open = useSearchOpen();
  const shell = useShell().data;
  const theme = useTheme();
  const go = useGo();

  // Listening from the paint that shows the shell on (a layout effect), so the keys work as soon as
  // it's on screen.
  useLayoutEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (isSearchChord(event)) {
        // From a text field too; but not over another dialog.
        if (!searchOpen() && dialogOpen()) return;
        event.preventDefault();
        toggleSearch();
      } else if (!searchOpen() && isSearchSlash(event)) {
        event.preventDefault();
        openSearch();
      }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, []);

  const groups = useMemo(() => {
    const pages: PaletteItem[] = NAV.map((n) => ({
      id: `page-${n.key}`,
      label: n.search,
      hint: n.href,
      glyph: NAV_ICONS[n.key],
      run: () => go(n.href),
    }));
    const themes: PaletteItem[] = THEMES.map((t) => ({
      id: `theme-${t}`,
      label: t === "auto" ? "Use the system's theme" : `Use the ${THEME_LABELS[t].toLowerCase()} theme`,
      hint: theme.choice === t ? "In use" : undefined,
      run: () => setTheme(t),
    }));
    const repos: PaletteItem[] = (shell?.repos ?? []).map((r) => ({
      id: `repo-${r.id}`,
      label: r.name,
      hint: "Filter runs",
      glyph: <span className={`act-dot act-proj-${r.color}`} aria-hidden="true" />,
      run: () => go(repoRunsHref(r.name)),
    }));
    return [
      { label: "Pages", items: pages },
      ...(repos.length ? [{ label: "Repositories", items: repos }] : []),
      { label: "Appearance", items: themes },
    ];
  }, [go, shell, theme.choice]);

  return (
    <CommandPalette
      open={open}
      onClose={closeSearch}
      groups={groups}
      placeholder="Go to a page or filter by repository…"
    />
  );
}
