import { useEffect, useRef, type ReactNode } from "react";
import { Outlet, useLocation, useNavigation } from "react-router";
import { AppLink } from "../lib/links";

/** The layout around every page. The full sidebar and search come with the admin API (ACT-46). */
export function AppShell() {
  return (
    <div className="om-shell">
      <Header />
      <Main>
        <Outlet />
      </Main>
    </div>
  );
}

function Header() {
  return (
    <header className="om-sidebar">
      <AppLink href="/" className="om-brand">
        <img src="/ui-assets/act-ci-mark.svg" width="30" height="30" alt="" />
        <span className="om-brand-name">Act-CI</span>
      </AppLink>
    </header>
  );
}

function Main({ children }: { children: ReactNode }) {
  const location = useLocation();
  const navigation = useNavigation();
  const main = useRef<HTMLElement>(null);
  const first = useRef(true);

  // On page changes, move focus to the main heading so screen readers announce the new page
  // (rule 5). Not on the first load, and never on background refreshes.
  useEffect(() => {
    if (first.current) {
      first.current = false;
      return;
    }
    const heading = main.current?.querySelector<HTMLElement>("h1");
    if (heading) {
      heading.tabIndex = -1;
      heading.focus({ preventScroll: true });
    }
  }, [location.pathname]);

  return (
    <main ref={main} className="om-main" aria-busy={navigation.state === "loading"}>
      <div className="om-page-col">{children}</div>
    </main>
  );
}
