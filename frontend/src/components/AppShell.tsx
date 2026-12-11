// The layout around every page: sidebar (or the phone's bottom bar and menu), the main column,
// search, messages, and the signed-out banner. Pages render in <Outlet />.

import { useEffect, useRef, type ReactNode } from "react";
import { Outlet, useLocation, useNavigation } from "react-router";
import { useAuthState } from "../lib/auth";
import { useSession } from "../lib/data";
import { useSessionRecovery } from "../lib/session";
import { BlockedPage } from "./BlockedPage";
import { NavProgress } from "./Loading";
import { MobileNav } from "./MobileNav";
import { NewTokenElsewhere } from "./NewTokenElsewhere";
import { SearchPalette } from "./SearchPalette";
import { Brand, SidebarNav } from "./Sidebar";
import { SignedOutBanner } from "./SignInAgain";
import { Toaster } from "./Toaster";

export function AppShell() {
  const auth = useAuthState();
  useSessionRecovery();
  // Loads the CSRF token and whether password login is on (for Sign out) once, early.
  useSession();
  // Refused, or signed out with nothing to show yet: one full-page message (lib/auth.ts).
  if (auth.block) return <BlockedPage block={auth.block} />;
  return (
    <>
      <a
        className="act-skip"
        href="#main"
        onClick={(event) => {
          // Focus only: changing the address's #hash would be a navigation for the router.
          event.preventDefault();
          document.getElementById("main")?.focus();
        }}
      >
        Skip to content
      </a>
      <NavProgress />
      <div className="om-shell">
        <nav className="om-sidebar act-sidebar" aria-label="Main">
          <Brand />
          <SidebarNav />
        </nav>
        <Main>
          {/* Signed out: the page stays as it was, with what was typed (lib/auth.ts). */}
          {auth.signedOut ? <SignedOutBanner /> : null}
          <Outlet />
        </Main>
      </div>
      <MobileNav />
      <SearchPalette />
      <NewTokenElsewhere />
      <Toaster />
    </>
  );
}

/** How long a page that's still loading may take to show its heading before focus gives up. */
const HEADING_WAIT_MS = 3_000;

function Main({ children }: { children: ReactNode }) {
  const location = useLocation();
  const navigation = useNavigation();
  const main = useRef<HTMLElement>(null);
  const first = useRef(true);

  // On page changes, move focus to the main heading so screen readers announce the new page
  // (rule 5). Not on the first load, not for a change of filters on the same page, and never on
  // background refreshes. A page whose heading isn't there yet gets focus on <main> until it is.
  useEffect(() => {
    if (first.current) {
      first.current = false;
      return;
    }
    const el = main.current;
    if (!el) return;
    // True once focus is really on the heading: a dialog closing in the same render (the phone
    // menu on Back) keeps <main> inert for a moment, and then hands focus back to its opener.
    const focusHeading = () => {
      const heading = el.querySelector<HTMLElement>("h1");
      if (!heading) return false;
      heading.tabIndex = -1;
      heading.focus({ preventScroll: true });
      return document.activeElement === heading;
    };
    let frames = 0;
    let frame = 0;
    const retry = () => {
      frame = 0;
      if (focusHeading() || ++frames >= 10) return;
      frame = requestAnimationFrame(retry);
    };
    if (focusHeading()) return;
    if (el.querySelector("h1")) {
      frame = requestAnimationFrame(retry);
      return () => cancelAnimationFrame(frame);
    }
    el.focus({ preventScroll: true });
    const observer = new MutationObserver(() => {
      // Only if the user hasn't moved on meanwhile.
      if (document.activeElement !== el) observer.disconnect();
      else if (focusHeading()) observer.disconnect();
    });
    observer.observe(el, { childList: true, subtree: true });
    const timer = setTimeout(() => observer.disconnect(), HEADING_WAIT_MS);
    return () => {
      observer.disconnect();
      clearTimeout(timer);
    };
  }, [location.pathname]);

  return (
    <main ref={main} id="main" tabIndex={-1} className="om-main act-main" aria-busy={navigation.state === "loading"}>
      <div className="om-page-col">{children}</div>
    </main>
  );
}
