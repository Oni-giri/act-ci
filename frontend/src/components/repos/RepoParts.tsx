// Parts shared by the Repositories, Limits and Schedules pages (ACT-48).

import type { ReactNode } from "react";
import { AppLink } from "../../lib/links";
import { Button, HoldButton } from "../../omakase";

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

/**
 * Press and hold to confirm (mouse, touch, Space or Enter). While the action runs, a disabled
 * button says so: nothing shows as done before the server confirms.
 */
export function HoldAction({
  label,
  busyLabel,
  busy,
  disabled = false,
  onConfirm,
}: {
  label: string;
  busyLabel: string;
  /** This action is running. */
  busy: boolean;
  /** Another action of the same kind is running. */
  disabled?: boolean;
  onConfirm: () => void;
}) {
  if (busy || disabled) {
    return (
      <Button variant="danger" size="sm" disabled>
        {busy ? busyLabel : label}
      </Button>
    );
  }
  return <HoldButton onConfirm={onConfirm}>{label}</HoldButton>;
}

/**
 * A table that scrolls sideways inside its own box (never the page, at 390 px). It can take
 * focus, so keyboard users can scroll it too.
 */
export function ScrollTable({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="act-rp-scroll" role="region" aria-label={label} tabIndex={0}>
      <table className="om-table act-rp-table">{children}</table>
    </div>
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
