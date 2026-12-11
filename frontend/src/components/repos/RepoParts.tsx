// Parts shared by the Repositories, Limits and Schedules pages (ACT-48).

import type { ReactNode } from "react";
import { AppLink } from "../../lib/links";

/** The page's heading row: title and one line under it, and whatever goes on the right. */
export function PageHead({ title, sub, children }: { title: ReactNode; sub: ReactNode; children?: ReactNode }) {
  return (
    <header className="act-rp-head">
      <div>
        <h1 className="om-page-t">{title}</h1>
        <p className="om-hint act-rp-sub">{sub}</p>
      </div>
      {children}
    </header>
  );
}

export function BackToRepos() {
  return (
    <AppLink href="/repos" className="om-btn om-btn-g">
      Back to repositories
    </AppLink>
  );
}

/** The repository id in the address can't be one, or the server doesn't know it. */
export function RepoNotFound() {
  return (
    <div className="om-empty">
      This repository doesn't exist, or was removed.{" "}
      <AppLink href="/repos" className="om-link act-link-inline">
        Open the repositories
      </AppLink>
    </div>
  );
}
