// Parts shared by the admin pages (API tokens, Activity log, Backup, GitHub, Impact).

import type { ReactNode } from "react";
import "../pages/admin/admin.css";
import { cx, IconRoleImplementer, IconRoleReviewer } from "../omakase";

/** The page's heading (focused on arrival, rule 5), a one-line description and optional controls. */
export function AdminHeader({ title, lede, children }: { title: string; lede: ReactNode; children?: ReactNode }) {
  return (
    <header className="om-page-h">
      <div>
        <h1 className="om-page-t">{title}</h1>
        <p className="om-hint act-adm-lede">{lede}</p>
      </div>
      {children ? <div className="act-adm-header-end">{children}</div> : null}
    </header>
  );
}

/** The page's column: 960 px at most, as the server's settings pages. */
export function AdminPage({ wide, children }: { wide?: boolean; children: ReactNode }) {
  return <div className={cx("act-adm", wide && "act-adm-wide")}>{children}</div>;
}

/**
 * A table that scrolls sideways inside its own box, never the page (no sideways page scroll at
 * 390 px). It's focusable so keyboard users can scroll it too.
 */
export function TableScroll({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="act-adm-scroll" role="region" aria-label={label} tabIndex={0}>
      {children}
    </div>
  );
}

export function RoleLabel({ role }: { role: string }) {
  if (role === "operator") {
    return (
      <span className="om-role">
        <IconRoleImplementer size={14} />
        operator
      </span>
    );
  }
  if (role === "viewer") {
    return (
      <span className="om-role">
        <IconRoleReviewer size={14} />
        viewer
      </span>
    );
  }
  return <span className="act-adm-muted">—</span>;
}

/** A card with a heading, like Omakase's Card, but whose header can hold a status. */
export function AdminCard({
  title,
  label,
  headingId,
  meta,
  flush,
  children,
}: {
  title: ReactNode;
  /** The section's name for screen readers, when the title isn't plain text. */
  label?: string;
  /** Lets code focus the heading (tabIndex -1), for example after a row of the card went. */
  headingId?: string;
  meta?: ReactNode;
  flush?: boolean;
  children: ReactNode;
}) {
  return (
    <section className={cx("om-card", flush && "act-adm-flush")} aria-label={label}>
      <div className="om-card-h">
        <h2 className="om-card-t" id={headingId} tabIndex={headingId ? -1 : undefined}>
          {title}
        </h2>
        {meta}
      </div>
      {flush ? children : <div className="om-card-b act-adm-body">{children}</div>}
    </section>
  );
}
