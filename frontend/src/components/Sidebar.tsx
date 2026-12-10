// The sidebar's links, counts, theme and sign-out: the same sections and order as the server's
// pages (templates/base.html). The phone menu shows the same content (MobileNav.tsx).

import type { ReactNode } from "react";
import { useLocation } from "react-router";
import { useShell, type Shell } from "../lib/data";
import { AppLink } from "../lib/links";
import { activeNav, activeRepo, NAV, repoRunsHref, type NavEntry, type NavKey } from "../lib/nav";
import {
  IconAccess,
  IconBoard,
  IconIssues,
  IconLock,
  IconMilestone,
  IconPipeline,
  IconRoleImplementer,
  IconShieldCheck,
  NavGroup,
  NavItem,
} from "../omakase";
import { SignOutButton } from "./SignOut";
import { ThemeChoice } from "./ThemeChoice";

// One icon per page, the same as base.html. GitHub gets Omakase's code brackets (its implementer
// glyph) drawn in the nav's ink, like the others (act-ic-ink in app.css).
export const NAV_ICONS: Record<NavKey, ReactNode> = {
  runs: <IconPipeline />,
  attention: <IconIssues />,
  repos: <IconBoard />,
  impact: <IconMilestone />,
  tokens: <IconAccess />,
  github: <IconRoleImplementer className="act-ic-ink" />,
  activity: <IconShieldCheck />,
  backup: <IconLock />,
};

/** A count, or a red one with words for screen readers (the server's pages do the same). */
function count(entry: NavEntry, shell: Shell | undefined): { count?: ReactNode; alert?: boolean } {
  if (!shell) return {};
  const c = shell.counts;
  switch (entry.key) {
    case "runs":
      return { count: c.runs };
    case "attention":
      // Red, and only for unresolved failures; otherwise no count.
      return c.needs_you_failed && c.needs_you > 0
        ? { count: <>{c.needs_you}<span className="om-sr"> runs needing you</span></>, alert: true }
        : {};
    case "repos":
      return { count: c.repos };
    case "tokens":
      return { count: c.active_tokens };
    case "activity":
      return c.blocked_requests > 0
        ? { count: <>{c.blocked_requests}<span className="om-sr"> blocked requests</span></>, alert: true }
        : {};
    default:
      return {};
  }
}

function Item({ entry, active, shell }: { entry: NavEntry; active: NavKey | null; shell: Shell | undefined }) {
  return (
    <NavItem href={entry.href} icon={NAV_ICONS[entry.key]} active={active === entry.key} {...count(entry, shell)}>
      {entry.label}
    </NavItem>
  );
}

/** Everything in the sidebar below the brand. */
export function SidebarNav() {
  const location = useLocation();
  const shell = useShell().data;
  const active = activeNav(location.pathname, location.search);
  const repo = activeRepo(location.pathname, location.search);
  return (
    <>
      <div className="act-sidebar-scroll">
        <NavGroup>
          {NAV.filter((n) => n.group === "main").map((entry) => (
            <Item key={entry.key} entry={entry} active={active} shell={shell} />
          ))}
        </NavGroup>
        {shell && shell.repos.length > 0 ? (
          <NavGroup label="Repositories">
            {shell.repos.map((r) => (
              <NavItem
                key={r.id}
                href={repoRunsHref(r.name)}
                active={repo === r.name}
                count={r.run_count}
              >
                <span className={`om-proj act-proj act-proj-${r.color}`}>{r.name}</span>
              </NavItem>
            ))}
          </NavGroup>
        ) : null}
      </div>
      <NavGroup label="Workspace" end>
        {NAV.filter((n) => n.group === "workspace").map((entry) => (
          <Item key={entry.key} entry={entry} active={active} shell={shell} />
        ))}
        <div className="act-sidebar-foot">
          <ThemeChoice />
          <SignOutButton />
        </div>
      </NavGroup>
    </>
  );
}

export function Brand() {
  return (
    <NavLinkBrand>
      <img src="/ui-assets/act-ci-mark.svg" width="30" height="30" alt="" />
      <span className="act-brand-text">
        <span className="om-brand-name">Act-CI</span>
        <span className="om-brand-sub">Local act runner</span>
      </span>
    </NavLinkBrand>
  );
}

function NavLinkBrand({ children }: { children: ReactNode }) {
  return (
    <AppLink href="/runs" className="om-brand act-brand">
      {children}
    </AppLink>
  );
}
