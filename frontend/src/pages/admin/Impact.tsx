// Impact: the period (in the address as ?days=), queue and capacity, the estimated GitHub cost
// avoided, and the estimate's settings (rate and repositories).

import { type FormEvent, type ReactNode } from "react";
import { useNavigate, useSearchParams } from "react-router";
import { ActionButton } from "../../components/ActionButton";
import { ActionError } from "../../components/ActionError";
import { AdminCard, AdminHeader, AdminPage } from "../../components/AdminParts";
import { TableBox } from "../TableBox";
import { PageLoading } from "../../components/Loading";
import { PageError, RefreshNote } from "../../components/PageError";
import {
  formatDollars,
  formatRate,
  formatWait,
  impactDays,
  IMPACT_DEFAULT_DAYS,
  plural,
  useImpact,
  useSaveImpactSettings,
  type ImpactPage,
  useDraft,
  useDraftSet,
} from "../../lib/admin";
import { useRefreshError } from "../../lib/data";
import { usePageTitle } from "../../lib/page";
import { useToast } from "../../lib/toasts";
import { Panel, Select } from "../../omakase";

const PERIODS = [7, 30, 90, 365];

export function Component() {
  usePageTitle("Impact");
  const [search] = useSearchParams();
  const days = impactDays(search);
  const navigate = useNavigate();
  const impact = useImpact(days);
  const refreshError = useRefreshError(impact);
  const data = impact.data;
  // While another period loads, the last one stays on screen; the choice shows the new one.
  const shownDays = data && !impact.isPlaceholderData ? data.days : days;
  const choices = data?.window_choices ?? PERIODS;
  return (
    <AdminPage>
      <AdminHeader title="Impact" lede="Wait times, how busy the server was, and an estimate of the GitHub cost avoided.">
        <span className="act-adm-period">
          <label htmlFor="impact-days" className="om-label">
            Last
          </label>
          <Select
            id="impact-days"
            value={String(choices.includes(shownDays) ? shownDays : IMPACT_DEFAULT_DAYS)}
            onChange={(e) =>
              void navigate(e.target.value === String(IMPACT_DEFAULT_DAYS) ? "/impact" : `/impact?days=${e.target.value}`, {
                preventScrollReset: true,
              })
            }
          >
            {choices.map((d) => (
              <option key={d} value={d}>
                {d} days
              </option>
            ))}
          </Select>
        </span>
      </AdminHeader>
      {data ? (
        <>
          <RefreshNote error={refreshError} />
          <p className="om-sr" role="status">
            {impact.isPlaceholderData ? "Loading…" : `Showing the last ${data.days} days.`}
          </p>
          <div className="act-adm-loadable" aria-busy={impact.isPlaceholderData}>
            <Capacity data={data} />
            <Cost data={data} />
          </div>
          <Settings data={data} days={data.days} />
        </>
      ) : impact.isError ? (
        <PageError error={impact.error} onRetry={() => void impact.refetch()} retrying={impact.isFetching} />
      ) : (
        <PageLoading />
      )}
    </AdminPage>
  );
}

function Capacity({ data }: { data: ImpactPage }) {
  const { waits } = data;
  const rows: Array<[ReactNode, string]> = [
    ["Runs started", String(waits.runs)],
    ["Average wait before starting", formatWait(waits.average_seconds)],
    ["Median wait", formatWait(waits.median_seconds)],
    ["95th percentile wait", formatWait(waits.p95_seconds)],
    ["Longest wait", formatWait(waits.max_seconds)],
    ["Runs that waited more than a minute", String(waits.waited_over_minute)],
    [
      `Time at full capacity (all ${plural(data.slot_count, "slot")} busy)`,
      `${formatWait(data.full_capacity_seconds)} (${(data.full_capacity_share * 100).toFixed(1)}%)`,
    ],
    ["Time with runs waiting in the queue", formatWait(data.waiting_seconds)],
    [
      <>
        Runs replaced by a newer run (<span className="om-mono">cancel_outdated</span>)
      </>,
      String(data.replaced_runs),
    ],
    ["Runs that reused a recent passing result instead of running", String(data.reused_runs)],
  ];
  return (
    <section className="om-card" aria-labelledby="impact-capacity-title">
      <div className="om-card-h">
        <h2 className="om-card-t" id="impact-capacity-title">
          Queue and capacity
        </h2>
      </div>
      <TableBox label="Queue and capacity table">
        <tbody>
            {rows.map(([label, value], i) => (
              <tr key={i}>
                <th scope="row" className="act-adm-row-head">
                  {label}
                </th>
                <td className="om-mono">{value}</td>
              </tr>
            ))}
        </tbody>
      </TableBox>
    </section>
  );
}

function Cost({ data }: { data: ImpactPage }) {
  const { cost } = data;
  return (
    <AdminCard title="Estimated GitHub cost avoided">
      {cost.configured && cost.cost !== null && cost.rate_per_minute !== null ? (
        <>
          <p className="act-adm-cost">{formatDollars(cost.cost)}</p>
          <p>
            {plural(cost.minutes, "billable minute")} from {plural(cost.jobs, "job")} in {plural(cost.runs, "run")}, at $
            {formatRate(cost.rate_per_minute)} per minute.
          </p>
          {cost.repos.length ? (
            <TableBox label="Estimate by repository table">
              <thead>
                <tr>
                  <th scope="col" className="act-c-fill">
                    Repository
                  </th>
                  <th scope="col">Runs</th>
                  <th scope="col">Jobs</th>
                  <th scope="col">Minutes</th>
                  <th scope="col">Estimate</th>
                </tr>
              </thead>
              <tbody>
                {cost.repos.map((r) => (
                  <tr key={r.repo}>
                    <td className="act-c-fill">
                      <span className="act-clip" title={r.repo}>
                        {r.repo}
                      </span>
                    </td>
                    <td className="om-mono" data-label="Runs">
                      {r.runs}
                    </td>
                    <td className="om-mono" data-label="Jobs">
                      {r.jobs}
                    </td>
                    <td className="om-mono" data-label="Minutes">
                      {r.minutes}
                    </td>
                    <td className="om-mono" data-label="Estimate">
                      {r.cost === null ? "" : formatDollars(r.cost)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </TableBox>
          ) : null}
        </>
      ) : (
        <p>Set a rate and choose the repositories to count below to see an estimate.</p>
      )}
      <Panel>
        <div className="act-adm-stack">
          <span className="om-label">Assumptions</span>
          <ul className="act-adm-assumptions">
            <li>
              Only repositories you choose count. Act-CI can't tell which repositories are private, and GitHub doesn't
              charge for public ones.
            </li>
            <li>
              Only completed work counts: jobs of runs that passed or failed, where every step finished. Cancelled,
              timed-out and replaced runs don't count.
            </li>
            <li>
              Each job is rounded up to a full minute, as GitHub bills it. Act-CI's own clone and cleanup steps don't
              count.
            </li>
            <li>A run that reused a recent passing result ran no jobs, so it adds nothing. Its original run counts once.</li>
            <li>One rate is used for every job. GitHub charges more for larger runners and for Windows and macOS.</li>
            <li>Jobs may take a different time on GitHub's runners than on this server.</li>
            <li>GitHub's included minutes and your server's costs (hardware, power, upkeep) aren't subtracted.</li>
          </ul>
        </div>
      </Panel>
    </AdminCard>
  );
}

function Settings({ data, days }: { data: ImpactPage; days: number }) {
  const save = useSaveImpactSettings(days);
  const toast = useToast();
  // Each field shows the server's value until edited, and a save sends only what was edited, so
  // it never undoes a change made elsewhere. What's typed stays if saving fails.
  const rate = useDraft(data.cost.rate_per_minute === null ? "" : formatRate(data.cost.rate_per_minute));
  const chosen = useDraftSet(data.cost.repo_ids);
  const submit = (event: FormEvent) => {
    event.preventDefault();
    const sent = [rate.edit, chosen.edit] as const;
    const ids = new Set([...data.repos.map((r) => r.id), ...data.cost.repo_ids]);
    void save.run(
      {
        ...(rate.dirty ? { rate_per_minute: rate.value } : {}),
        ...(chosen.dirty ? { repo_ids: chosen.chosen([...ids].sort((a, b) => a - b)) } : {}),
      },
      {
        onSuccess: () => {
          rate.settle(sent[0]);
          chosen.settle(sent[1]);
          toast.success("Settings saved");
        },
      },
    );
  };
  return (
    <section className="om-card" aria-labelledby="impact-settings-title">
      <div className="om-card-h">
        <h2 className="om-card-t" id="impact-settings-title">
          Estimate settings
        </h2>
      </div>
      <form onSubmit={submit} noValidate>
        <div className="om-card-b act-adm-body">
          <div className="act-adm-stack act-adm-narrow">
            <label htmlFor="impact-rate" className="om-label">
              GitHub rate (US dollars per minute)
            </label>
            <input
              id="impact-rate"
              type="text"
              inputMode="decimal"
              name="rate_per_minute"
              className="om-fld om-mono"
              placeholder="0.008"
              autoComplete="off"
              aria-describedby="impact-rate-hint"
              value={rate.value}
              onChange={(e) => rate.set(e.target.value)}
            />
            <span className="om-hint" id="impact-rate-hint">
              Use the per-minute price of the GitHub-hosted runner you would otherwise use. Blank turns the estimate off.
            </span>
          </div>
          <fieldset className="act-adm-stack act-adm-fieldset" aria-describedby="impact-repos-hint">
            <legend className="om-label">Repositories to count</legend>
            {data.repos.length ? (
              <div className="act-adm-checks">
                {data.repos.map((r) => (
                  <label key={r.id} className="act-adm-check">
                    <input
                      type="checkbox"
                      name="repo_ids"
                      value={r.id}
                      checked={chosen.has(r.id)}
                      onChange={(e) => chosen.set(r.id, e.target.checked)}
                    />
                    <span>{r.name}</span>
                  </label>
                ))}
              </div>
            ) : (
              <span className="om-hint">No repositories configured yet.</span>
            )}
            <span className="om-hint" id="impact-repos-hint">
              Choose the private repositories that would otherwise run on GitHub-hosted runners.
            </span>
          </fieldset>
          <ActionError error={save.error} />
          {save.error ? <p className="om-hint">Nothing was changed.</p> : null}
          <div className="act-adm-actions">
            <ActionButton type="submit" variant="primary" off={save.pending}>
              {save.pending ? "Saving…" : "Save settings"}
            </ActionButton>
          </div>
        </div>
      </form>
    </section>
  );
}
