// Activity log: totals, then the audit log as a table or a feed. `limit`, `offset` and the view
// are in the address, so Back, refresh and shared links keep them.

import { useEffect, useRef } from "react";
import { useNavigate, useSearchParams } from "react-router";
import { AdminHeader, AdminPage, RoleLabel } from "../../components/AdminParts";
import { TableBox } from "../../components/TableBox";
import { PageLoading } from "../../components/Loading";
import { PageError, RefreshNote } from "../../components/PageError";
import {
  activityHref,
  activityParams,
  lastActivityOffset,
  useActivity,
  type ActivityEntry,
  type ActivityPage,
  type ActivityParams,
  type ActivityView,
} from "../../lib/admin";
import { useRefreshError } from "../../lib/data";
import { AppLink } from "../../lib/links";
import { usePageTitle } from "../../lib/page";
import { cx, EmptyState, RatioBar, Segmented, StatTile } from "../../omakase";

const OUTCOME_CLASS: Record<ActivityEntry["outcome"], string> = {
  allowed: "om-st om-st-ok",
  blocked: "om-st om-st-ret",
  other: "om-st om-st-review",
};

const VIEWS: Array<{ key: ActivityView; label: string }> = [
  { key: "table", label: "Audit table" },
  { key: "feed", label: "Event feed" },
];

export function Component() {
  usePageTitle("Activity log");
  const [search] = useSearchParams();
  const params = activityParams(search);
  const navigate = useNavigate();
  const activity = useActivity(params.limit, params.offset);
  const refreshError = useRefreshError(activity);
  const data = activity.data;
  return (
    <AdminPage wide>
      <AdminHeader
        title="Activity log"
        lede="Append-only audit trail of every REST API and MCP request, including reads and blocked attempts, and of backups."
      >
        <Segmented
          label="Activity view"
          options={VIEWS}
          value={params.view}
          onChange={(view) => void navigate(activityHref({ ...params, view }), { replace: true, preventScrollReset: true })}
        />
      </AdminHeader>
      {data ? (
        <>
          <RefreshNote error={refreshError} />
          <div className="act-adm-loadable" aria-busy={activity.isPlaceholderData}>
            <Totals data={data} />
            {data.entries.length === 0 && data.total > 0 ? (
              <PastTheEnd data={data} params={params} />
            ) : params.view === "table" ? (
              <AuditTable entries={data.entries} />
            ) : (
              <Feed entries={data.entries} />
            )}
          </div>
          <Pager data={data} params={params} loading={activity.isPlaceholderData} />
        </>
      ) : activity.isError ? (
        <PageError error={activity.error} onRetry={() => void activity.refetch()} retrying={activity.isFetching} />
      ) : (
        <PageLoading />
      )}
    </AdminPage>
  );
}

function Totals({ data }: { data: ActivityPage }) {
  const { counts } = data;
  const shown = data.entries.length;
  return (
    <div className="act-adm-stats">
      <StatTile label="Recorded events" value={data.total} detail="Protected by SQLite append-only triggers." />
      <StatTile
        label="Outcomes in view"
        value={
          <>
            {counts.allowed} <span className="act-adm-stat-unit">allowed</span>
          </>
        }
        detail={
          <RatioBar
            width={120}
            total={shown}
            segments={[
              { value: counts.allowed, kind: "pass" },
              { value: counts.blocked, kind: "fail" },
            ]}
            label={
              <span>
                {counts.blocked} blocked{counts.other ? `, ${counts.other} other` : ""}
              </span>
            }
          />
        }
      />
      <StatTile
        label="Surfaces in view"
        value={counts.api + counts.mcp}
        detail={`${counts.api} REST API · ${counts.mcp} MCP requests.`}
      />
    </div>
  );
}

/** The run (a link) or repository a call was about; `clip` cuts it with an ellipsis, whole in its title. */
function Target({ entry, clip = false }: { entry: ActivityEntry; clip?: boolean }) {
  if (entry.run_id) {
    return (
      <AppLink
        className={cx("om-link", clip && "act-clip")}
        href={`/runs/${encodeURIComponent(entry.run_id)}`}
        title={clip ? entry.run_id : undefined}
      >
        {entry.run_id}
      </AppLink>
    );
  }
  if (entry.repo_name) {
    return clip ? (
      <span className="act-clip" title={entry.repo_name}>
        {entry.repo_name}
      </span>
    ) : (
      <>{entry.repo_name}</>
    );
  }
  return <span className="act-adm-muted">—</span>;
}

const EMPTY = "No API or MCP calls have been recorded yet.";

function AuditTable({ entries }: { entries: ActivityEntry[] }) {
  return (
    <section className="om-card act-adm-flush" aria-label="Audit table">
      {entries.length ? (
        <TableBox label="Audit log entries">
          <thead>
            <tr>
              <th scope="col" className="act-c-opt">
                Event
              </th>
              <th scope="col" className="act-c-opt">
                Surface
              </th>
              <th scope="col">Token</th>
              <th scope="col">Action</th>
              <th scope="col" className="act-c-fill">
                Target
              </th>
              <th scope="col">Outcome</th>
              <th scope="col">Time (UTC)</th>
            </tr>
          </thead>
          <tbody>
            {entries.map((row) => (
              <tr key={row.id}>
                <td className="act-adm-time act-c-opt" data-label="Event">
                  #{row.id}
                </td>
                <td className="act-c-opt" data-label="Surface">
                  <span className={row.source === "mcp" ? "om-mark om-l-feat" : "om-mark om-m-all"}>{row.source}</span>
                </td>
                <td className="act-adm-mono-sm" data-label="Token">
                  <span className="act-stack">
                    <span className="act-clip act-adm-audit-token" title={row.token_name}>
                      {row.token_name}
                    </span>
                    {/* Its role under it. */}
                    {row.role ? (
                      <span className="act-line-2">
                        <RoleLabel role={row.role} />
                      </span>
                    ) : null}
                    {/* The Event and Surface columns', while they're gone. */}
                    <span className="act-line-2 act-alt">
                      #{row.id} · {row.source}
                    </span>
                  </span>
                </td>
                <td className="act-adm-mono-sm" data-label="Action">
                  {row.action}
                </td>
                <td className="act-adm-mono-sm act-c-fill" data-label="Target">
                  <Target entry={row} clip />
                </td>
                <td data-label="Outcome">
                  <span className={OUTCOME_CLASS[row.outcome]}>
                    <span className="act-adm-mono-sm">{row.result}</span>
                    <span className="om-sr"> ({row.outcome})</span>
                  </span>
                </td>
                <td className="act-adm-time" data-label="Time (UTC)">
                  {/* To the second; the exact time is in the title. */}
                  <time dateTime={row.created_at} title={row.created_at}>
                    {row.created_at.replace("T", " ").slice(0, 19)}
                  </time>
                </td>
              </tr>
            ))}
          </tbody>
        </TableBox>
      ) : (
        <div className="act-adm-padded">
          <EmptyState>{EMPTY}</EmptyState>
        </div>
      )}
    </section>
  );
}

function Feed({ entries }: { entries: ActivityEntry[] }) {
  return (
    <section className="om-card act-adm-flush" aria-label="Activity feed">
      {entries.length ? (
        <ul className="act-adm-feed">
          {entries.map((row) => (
            <li key={row.id} className="om-act">
              <span className={OUTCOME_CLASS[row.outcome]} aria-hidden="true" />
              <span className="act-adm-feed-text">
                <span className="om-mono">{row.token_name}</span> called <span className="om-mono">{row.action}</span> over{" "}
                <span className="om-mono">{row.source}</span> · <span className="om-mono act-adm-muted">{row.result}</span>
                <span className="om-sr"> ({row.outcome})</span>
              </span>
              <span className="act-adm-feed-ref">{row.run_id ? <Target entry={row} /> : (row.repo_name ?? `#${row.id}`)}</span>
              <span className="act-adm-feed-time">{row.created_at}</span>
              {row.outcome === "blocked" ? (
                <span className="om-unread" role="img" aria-label="Blocked call" />
              ) : (
                <span className="act-adm-dot-space" />
              )}
            </li>
          ))}
        </ul>
      ) : (
        <div className="act-adm-padded">
          <EmptyState>{EMPTY}</EmptyState>
        </div>
      )}
    </section>
  );
}

/** An address past the last entry (an old link): say so, and link to the pages that exist. */
function PastTheEnd({ data, params }: { data: ActivityPage; params: ActivityParams }) {
  return (
    <section className="om-card" aria-label="Audit table">
      <div className="om-card-b">
        <EmptyState
          action={
            <span className="act-adm-header-end">
              <AppLink
                className="om-btn om-btn-g om-btn-sm"
                href={activityHref({ ...params, offset: lastActivityOffset(data.total, data.limit) })}
              >
                Oldest entries
              </AppLink>
              <AppLink className="om-btn om-btn-g om-btn-sm" href={activityHref({ ...params, offset: 0 })}>
                Newest entries
              </AppLink>
            </span>
          }
        >
          Nothing this far back: the log has {data.total} entries.
        </EmptyState>
      </div>
    </section>
  );
}

/**
 * Newer and Older, from the page the server answered (data.offset and data.limit), never from the
 * address alone: while the next page loads, the last one is still shown. Focus stays in the pager
 * when the link that was used goes (first or last page), and the new range is announced.
 */
function Pager({ data, params, loading }: { data: ActivityPage; params: ActivityParams; loading: boolean }) {
  const { offset, limit } = data;
  const first = data.entries.length ? offset + 1 : 0;
  const last = offset + data.entries.length;
  const newer = offset > 0 ? activityHref({ ...params, limit, offset: Math.max(0, offset - limit) }) : null;
  const older = last < data.total && data.entries.length ? activityHref({ ...params, limit, offset: last }) : null;
  const status = useRef<HTMLSpanElement>(null);
  const used = useRef(false);
  useEffect(() => {
    if (!used.current || loading) return;
    used.current = false;
    const focused = document.activeElement;
    if (!focused || focused === document.body || !focused.isConnected) status.current?.focus();
  }, [newer, older, loading]);
  if (!newer && !older) return null;
  return (
    <nav className="act-adm-pager" aria-label="Activity pages" onClick={() => (used.current = true)}>
      <span className="om-hint" role="status" tabIndex={-1} ref={status}>
        {loading ? "Loading…" : data.entries.length ? `Showing ${first}–${last} of ${data.total}` : ""}
      </span>
      <span className="act-adm-header-end">
        {newer ? (
          <AppLink className="om-btn om-btn-g om-btn-sm" href={newer}>
            Newer
          </AppLink>
        ) : null}
        {older ? (
          <AppLink className="om-btn om-btn-g om-btn-sm" href={older}>
            Older
          </AppLink>
        ) : null}
      </span>
    </nav>
  );
}
