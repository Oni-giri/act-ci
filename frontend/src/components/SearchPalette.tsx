// Search (Omakase's CommandPalette): "/" or Cmd/Ctrl+K opens it, Esc closes, Enter goes. It lists
// the pages, the repos (their runs) and the theme choices. Each is found by its label, its hint
// and its other names: a page by its sidebar name and its path, a repo by "Filter runs".

import { useEffect, useLayoutEffect, useMemo, useState, type FormEvent } from "react";
import { useShell } from "../lib/data";
import { NAV, repoRunsHref, useGo } from "../lib/nav";
import {
  closeSearch,
  searchGroups,
  searchOpen,
  toggleSearch,
  openSearch,
  useSearchOpen,
  type SearchItem,
} from "../lib/search";
import { dialogOpen, isSearchChord, isSearchSlash } from "../lib/shortcuts";
import { setTheme, THEME_LABELS, THEMES, useTheme } from "../lib/theme";
import { CommandPalette } from "../omakase";
import { NAV_ICONS } from "./Sidebar";

export function SearchPalette() {
  const open = useSearchOpen();
  const shell = useShell().data;
  const theme = useTheme();
  const go = useGo();
  // What's typed in the palette's box (Omakase keeps its own copy; this one follows its input).
  const [query, setQuery] = useState("");
  // Closed (Esc, a choice made, or a click outside): the next opening starts with an empty box.
  // Omakase's palette keeps what was typed while it stays mounted, so a new one is made each time
  // (its `key`); this copy is cleared with it.
  const [opening, setOpening] = useState(0);
  useEffect(() => {
    if (open) return;
    setQuery("");
    setOpening((n) => n + 1);
  }, [open]);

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
    const pages: SearchItem[] = NAV.map((n) => ({
      id: `page-${n.key}`,
      label: `${n.label}: ${n.search.charAt(0).toLowerCase()}${n.search.slice(1)}`,
      hint: n.href,
      glyph: NAV_ICONS[n.key],
      run: () => go(n.href),
    }));
    const themes: SearchItem[] = THEMES.map((t) => ({
      id: `theme-${t}`,
      label: t === "auto" ? "Use the system's theme" : `Use the ${THEME_LABELS[t].toLowerCase()} theme`,
      hint: theme.choice === t ? "In use" : undefined,
      run: () => setTheme(t),
    }));
    const repos: SearchItem[] = (shell?.repos ?? []).map((r) => ({
      id: `repo-${r.id}`,
      label: r.name,
      hint: "Filter runs",
      also: [repoRunsHref(r.name)],
      glyph: <span className={`act-dot act-proj-${r.color}`} aria-hidden="true" />,
      run: () => go(repoRunsHref(r.name)),
    }));
    return [
      { label: "Pages", items: pages },
      ...(repos.length ? [{ label: "Repositories", items: repos }] : []),
      { label: "Appearance", items: themes },
    ];
  }, [go, shell, theme.choice]);
  const shown = useMemo(() => searchGroups(groups, query), [groups, query]);
  const onInput = (event: FormEvent<HTMLDivElement>) => {
    const target = event.target as HTMLElement;
    if (target instanceof HTMLInputElement && target.classList.contains("om-palette-in")) setQuery(target.value);
  };

  return (
    <div className="act-search" onInput={onInput}>
      <CommandPalette
        key={opening}
        open={open}
        onClose={closeSearch}
        groups={shown}
        placeholder="Go to a page or filter by repository…"
      />
    </div>
  );
}
