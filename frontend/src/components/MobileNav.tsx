// Phone navigation (narrow screens, where the sidebar is hidden): a bottom bar with the main
// pages, Search and Menu. Menu opens the whole sidebar (every page, the repos, theme and sign
// out) as a sheet, so nothing is ever cut off at 390 px.

import { useEffect, useRef, useState } from "react";
import { useLocation } from "react-router";
import { activeNav, NAV, type NavKey } from "../lib/nav";
import { openSearch } from "../lib/search";
import { AppLink } from "../lib/links";
import { cx, IconSearch } from "../omakase";
import { FocusGuard, stopClick, useDialog, useScrimClose } from "../omakase/components/useDialog";
import { NAV_ICONS, SidebarNav } from "./Sidebar";

const BAR: readonly NavKey[] = ["runs", "attention", "repos"];
/** The phone layout (app.css): the sidebar is hidden and this bar shows. */
export const PHONE_LAYOUT = "(max-width: 860px)";

export function MobileNav() {
  const location = useLocation();
  const active = activeNav(location.pathname, location.search);
  const [menu, setMenu] = useState(false);

  // Going somewhere closes the menu.
  const here = location.pathname + location.search;
  const shown = useRef(here);
  useEffect(() => {
    if (shown.current !== here) setMenu(false);
    shown.current = here;
  }, [here]);

  // The window grew past the phone layout: the sidebar is back and this bar is hidden, so the menu
  // closes rather than cover the page.
  useEffect(() => {
    if (!menu || typeof window.matchMedia !== "function") return;
    const phone = window.matchMedia(PHONE_LAYOUT);
    const check = () => {
      if (!phone.matches) setMenu(false);
    };
    check();
    phone.addEventListener("change", check);
    return () => phone.removeEventListener("change", check);
  }, [menu]);

  return (
    <>
      <nav className="act-mobile-nav" aria-label="Phone navigation">
        {BAR.map((key) => {
          const entry = NAV.find((n) => n.key === key)!;
          const on = active === key;
          return (
            <AppLink key={key} href={entry.href} className={cx("act-mnav", on && "act-mnav-on")} aria-current={on ? "page" : undefined}>
              {NAV_ICONS[key]}
              <span>{entry.short}</span>
            </AppLink>
          );
        })}
        <button type="button" className="act-mnav" onClick={openSearch} aria-keyshortcuts="/ Control+K Meta+K">
          <IconSearch />
          <span>Search</span>
        </button>
        <button type="button" className="act-mnav" onClick={() => setMenu(true)} aria-haspopup="dialog" aria-expanded={menu}>
          <MenuIcon />
          <span>Menu</span>
        </button>
      </nav>
      <MenuSheet open={menu} onClose={() => setMenu(false)} />
    </>
  );
}

function MenuSheet({ open, onClose }: { open: boolean; onClose: () => void }) {
  const ref = useRef<HTMLDivElement>(null);
  useDialog(open, onClose, ref);
  const scrim = useScrimClose(onClose);
  if (!open) return null;
  return (
    <div className="om-overlay act-sheet-overlay" {...scrim}>
      <FocusGuard dialog={ref} at="start" />
      <div ref={ref} className="act-sheet" role="dialog" aria-modal="true" aria-label="Menu" tabIndex={-1} onClick={stopClick}>
        <div className="act-sheet-head">
          <span className="om-brand-name">Act-CI</span>
          <button type="button" className="om-btn om-btn-g om-btn-sm" onClick={onClose}>
            Close
          </button>
        </div>
        <nav
          className="act-sheet-nav"
          aria-label="Main"
          onClick={(e) => {
            // A link was followed here (not to a new tab): the menu's done.
            const plain = e.button === 0 && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey;
            if (plain && e.target instanceof Element && e.target.closest("a[href]")) onClose();
          }}
        >
          <SidebarNav />
        </nav>
      </div>
      <FocusGuard dialog={ref} at="end" />
    </div>
  );
}

function MenuIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
      <path d="M2.5 4h11M2.5 8h11M2.5 12h11" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
    </svg>
  );
}
