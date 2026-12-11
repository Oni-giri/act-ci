// API tokens: create operator and viewer tokens (the new token is shown once, in this page's
// state only), edit per-token queue limits, and hold to revoke.

import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { flushSync } from "react-dom";
import { useNavigation } from "react-router";
import { ActionButton, focusIfLost } from "../../components/ActionButton";
import { ActionError } from "../../components/ActionError";
import { AdminHeader, AdminPage, RoleLabel } from "../../components/AdminParts";
import { TableBox } from "../TableBox";
import { HoldAction } from "../../components/HoldAction";
import { UtcTime } from "../../components/UtcTime";
import { PageLoading } from "../../components/Loading";
import { useForgetOnPageHide } from "../../components/NewToken";
import { PageError, RefreshNote } from "../../components/PageError";
import {
  useCreateToken,
  useRevokeToken,
  useSaveTokenQueue,
  useTokens,
  wholeOrBlank,
  type AdminToken,
  type AdminTokens,
  type CreatedToken,
  type NewToken,
  type QueueLimits,
  useDraft,
} from "../../lib/admin";
import { useRefreshError } from "../../lib/data";
import {
  FieldError,
  focusFirstInvalid,
  hasProblems,
  invalidProps,
  onlyProblems,
  unreadableNumber,
  wholeNumberProblem,
  type FieldProblems,
} from "../fieldErrors";
import { creatingToken, showNewTokenElsewhere } from "../../lib/newToken";
import { TokenIdentity, TokenValue } from "./NewTokenDialog";
import { usePageTitle } from "../../lib/page";
import { useToast } from "../../lib/toasts";
import { EmptyState, IconRoleImplementer, IconRoleReviewer } from "../../omakase";

export function Component() {
  usePageTitle("API tokens");
  const tokens = useTokens();
  const refreshError = useRefreshError(tokens);
  // The new token's value lives here only: gone when the page goes.
  const [created, setCreated] = useState<CreatedToken | null>(null);
  useForgetOnPageHide(created !== null, () => setCreated(null));
  return (
    <AdminPage>
      <AdminHeader
        title="API tokens"
        lede="Named bearer tokens shared by the REST API and the MCP server. Only SHA-256 hashes are stored."
      />
      {created ? <CreatedTokenCard created={created} /> : null}
      <CreateTokenForm limits={tokens.data?.limits} onCreated={setCreated} />
      {tokens.data ? (
        <>
          <RefreshNote error={refreshError} />
          <IssuedTokens data={tokens.data} />
        </>
      ) : tokens.isError ? (
        <PageError error={tokens.error} onRetry={() => void tokens.refetch()} retrying={tokens.isFetching} />
      ) : (
        <PageLoading />
      )}
    </AdminPage>
  );
}

function CreatedTokenCard({ created }: { created: CreatedToken }) {
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    heading.current?.focus();
  }, [created]);
  return (
    <section className="om-card" aria-labelledby="new-token-title">
      <div className="om-card-h">
        <h2 className="om-card-t" id="new-token-title" tabIndex={-1} ref={heading}>
          <span className="om-st om-st-ok">Token created</span>
        </h2>
        <TokenIdentity created={created} />
      </div>
      <div className="om-card-b act-token">
        <TokenValue created={created} describedBy="new-token-title" />
      </div>
    </section>
  );
}

interface Draft {
  name: string;
  role: "operator" | "viewer";
  maxActive: string;
  priority: string;
}

const EMPTY_DRAFT: Draft = { name: "", role: "operator", maxActive: "", priority: "0" };

function CreateTokenForm({
  limits,
  onCreated,
}: {
  limits: AdminTokens["limits"] | undefined;
  onCreated: (created: CreatedToken) => void;
}) {
  const create = useCreateToken();
  const toast = useToast();
  // False once a navigation away has started: this page is on its way out.
  const navigation = useNavigation();
  const staying = useRef(true);
  staying.current = navigation.state === "idle";
  // What's typed stays when creating fails.
  const [draft, setDraft] = useState<Draft>(EMPTY_DRAFT);
  const [problems, setProblems] = useState<FieldProblems<"name" | "maxActive" | "priority">>({});
  const set = (part: Partial<Draft>) => setDraft((d) => ({ ...d, ...part }));
  const maxRuns = limits?.max_active_runs_max ?? 1000;
  const [low, high] = [limits?.priority_min ?? -10, limits?.priority_max ?? 10];
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = event.currentTarget;
    const found = onlyProblems({
      name: draft.name.trim() ? null : "Enter a token name.",
      maxActive: wholeNumberProblem(draft.maxActive, {
        label: "Max active runs",
        min: 1,
        max: maxRuns,
        blank: "no-limit",
        bad: unreadableNumber(form, "max_active_runs"),
      }),
      priority: wholeNumberProblem(draft.priority, {
        label: "Queue priority",
        min: low,
        max: high,
        blank: "allowed",
        bad: unreadableNumber(form, "queue_priority"),
      }),
    });
    flushSync(() => setProblems(found));
    if (hasProblems(found)) {
      create.reset();
      focusFirstInvalid(form);
      return;
    }
    const body: NewToken = {
      name: draft.name,
      role: draft.role,
      max_active_runs: wholeOrBlank(draft.maxActive),
      queue_priority: wholeOrBlank(draft.priority) ?? 0,
    };
    // The server makes the token even if the user leaves before it answers, and its value can't be
    // shown again: shown here, or, once they've started leaving (the next page may still be
    // loading), in the app's dialog over whatever is on screen (components/NewToken.tsx). No toast
    // then: the dialog says it.
    let handled = false;
    let done = () => {};
    void create.run(body, {
      onStart: () => {
        done = creatingToken();
      },
      onSuccess: (result) => {
        handled = true;
        setDraft(EMPTY_DRAFT);
        if (!staying.current) {
          showNewTokenElsewhere(result);
          return;
        }
        onCreated(result);
        toast.success(`Token ${result.token.name} created`);
      },
      onSettled: (result) => {
        done();
        if (result && !handled) showNewTokenElsewhere(result);
      },
    });
  };
  return (
    <section className="om-card" aria-labelledby="create-token-title">
      <div className="om-card-h">
        <h2 className="om-card-t" id="create-token-title">
          Create bearer token
        </h2>
      </div>
      <form onSubmit={submit} noValidate>
        <div className="om-card-b act-adm-body">
          <div className="act-adm-stack act-adm-narrow">
            <label htmlFor="tok-name" className="om-label">
              Token name
            </label>
            <input
              id="tok-name"
              type="text"
              name="name"
              className="om-fld om-mono"
              required
              maxLength={128}
              placeholder="claude-code-laptop"
              autoComplete="off"
              {...invalidProps(problems.name, "tok-name-error", "tok-name-hint")}
              value={draft.name}
              onChange={(e) => set({ name: e.target.value })}
            />
            <FieldError id="tok-name-error" problem={problems.name} />
            <span className="om-hint" id="tok-name-hint">
              Lowercase agent or tool identifier recorded on every row in the activity log.
            </span>
          </div>

          <fieldset className="act-adm-stack act-adm-fieldset">
            <legend className="om-label">Access role</legend>
            <div className="act-adm-grid-2">
              <label className="act-adm-radio">
                <span className="act-adm-radio-top">
                  <input
                    type="radio"
                    name="role"
                    value="operator"
                    checked={draft.role === "operator"}
                    onChange={() => set({ role: "operator" })}
                  />
                  <span className="om-role">
                    <IconRoleImplementer size={14} />
                    <span className="act-adm-strong">Operator</span>
                  </span>
                </span>
                <span className="om-hint">
                  Trigger and cancel runs, attach overlays, and read logs for all runs including private runs.
                </span>
              </label>
              <label className="act-adm-radio">
                <span className="act-adm-radio-top">
                  <input
                    type="radio"
                    name="role"
                    value="viewer"
                    checked={draft.role === "viewer"}
                    onChange={() => set({ role: "viewer" })}
                  />
                  <span className="om-role">
                    <IconRoleReviewer size={14} />
                    <span className="act-adm-strong">Viewer</span>
                  </span>
                </span>
                <span className="om-hint">Read run status on all runs and read logs of standard non-private runs only.</span>
              </label>
            </div>
          </fieldset>

          <div className="act-adm-grid-tokens">
            <div className="act-adm-stack">
              <label htmlFor="tok-max-active" className="om-label">
                Max active runs
              </label>
              <input
                id="tok-max-active"
                type="number"
                name="max_active_runs"
                min={1}
                max={maxRuns}
                step={1}
                className="om-fld om-mono"
                placeholder="No limit"
                {...invalidProps(problems.maxActive, "tok-max-active-error", "tok-max-active-hint")}
                value={draft.maxActive}
                onChange={(e) => set({ maxActive: e.target.value })}
              />
              <FieldError id="tok-max-active-error" problem={problems.maxActive} />
              <span className="om-hint" id="tok-max-active-hint">
                Most runs started with this token that run at the same time. Blank means no limit.
              </span>
            </div>
            <div className="act-adm-stack">
              <label htmlFor="tok-priority" className="om-label">
                Queue priority
              </label>
              <input
                id="tok-priority"
                type="number"
                name="queue_priority"
                min={low}
                max={high}
                step={1}
                className="om-fld om-mono"
                {...invalidProps(problems.priority, "tok-priority-error", "tok-priority-hint")}
                value={draft.priority}
                onChange={(e) => set({ priority: e.target.value })}
              />
              <FieldError id="tok-priority-error" problem={problems.priority} />
              <span className="om-hint" id="tok-priority-hint">
                From {low} to {high}, added to the repository's priority.
              </span>
            </div>
          </div>

          <ActionError error={create.error} />
          <div className="act-adm-actions">
            <ActionButton type="submit" variant="primary" off={create.pending}>
              {create.pending ? "Creating…" : "Create token"}
            </ActionButton>
          </div>
        </div>
      </form>
    </section>
  );
}

function IssuedTokens({ data }: { data: AdminTokens }) {
  return (
    <section className="om-card act-adm-flush" aria-labelledby="issued-title">
      <div className="om-card-h">
        <h2 className="om-card-t" id="issued-title" tabIndex={-1}>
          Issued tokens
        </h2>
        <span className="om-hint act-adm-header-end">{data.tokens.length} total</span>
      </div>
      {data.tokens.length ? (
        <TableBox label="Issued tokens table">
          <thead>
            <tr>
              <th scope="col" className="act-c-fill">
                Token
              </th>
              <th scope="col">Role</th>
              <th scope="col">Status</th>
              <th scope="col">Queue limits</th>
              <th scope="col" className="act-c-opt">
                Last used
              </th>
              <th scope="col" className="act-c-act">
                Action
              </th>
            </tr>
          </thead>
          <tbody>
            {data.tokens.map((token) => (
              <TokenRow key={token.id} token={token} limits={data.limits} />
            ))}
          </tbody>
        </TableBox>
      ) : (
        <div className="act-adm-padded">
          <EmptyState>
            No bearer tokens issued yet. Create an operator or viewer token above to connect agents and scripts.
          </EmptyState>
        </div>
      )}
    </section>
  );
}

function TokenRow({ token, limits }: { token: AdminToken; limits: AdminTokens["limits"] }) {
  const id = useId();
  const toast = useToast();
  const save = useSaveTokenQueue(token.id);
  const revoke = useRevokeToken(token.id);
  const status = useRef<HTMLSpanElement>(null);
  const active = !token.revoked_at;
  // Each field shows the server's value until edited (a refresh updates the others), and a save
  // sends only the edited ones. A failed save keeps what's typed.
  const maxRuns = useDraft(String(token.max_active_runs ?? ""));
  const priority = useDraft(String(token.queue_priority));
  const [problems, setProblems] = useState<FieldProblems<"maxRuns" | "priority">>({});
  const saveLimits = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = event.currentTarget;
    revoke.reset();
    const found = onlyProblems({
      maxRuns: wholeNumberProblem(maxRuns.value, {
        label: "Max active runs",
        min: 1,
        max: limits.max_active_runs_max,
        blank: "no-limit",
        bad: unreadableNumber(form, "max_active_runs"),
      }),
      priority: wholeNumberProblem(priority.value, {
        label: "Queue priority",
        min: limits.priority_min,
        max: limits.priority_max,
        blank: "allowed",
        bad: unreadableNumber(form, "queue_priority"),
      }),
    });
    flushSync(() => setProblems(found));
    if (hasProblems(found)) {
      save.reset();
      focusFirstInvalid(form);
      return;
    }
    const sent = [maxRuns.edit, priority.edit] as const;
    const body: QueueLimits = {
      ...(maxRuns.dirty ? { max_active_runs: wholeOrBlank(maxRuns.value) } : {}),
      ...(priority.dirty ? { queue_priority: wholeOrBlank(priority.value) ?? 0 } : {}),
    };
    void save.run(body, {
      onSuccess: () => {
        maxRuns.settle(sent[0]);
        priority.settle(sent[1]);
        toast.success(`Queue settings saved for ${token.name}`);
      },
    });
  };
  const doRevoke = () => {
    save.reset();
    setProblems({});
    void revoke.run(undefined, {
      onSuccess: () => {
        toast.success(`Token ${token.name} revoked`);
        // The button is gone: keep keyboard focus in the row, on its new status (or, if the row has
        // gone too, on the table's heading).
        requestAnimationFrame(() => {
          if (status.current?.isConnected) status.current.focus();
          else focusIfLost(document.getElementById("issued-title"));
        });
      },
    });
  };
  const error = save.error ?? revoke.error;
  const problemId = `${id}-problem`;
  return (
    <>
      <tr>
        <td className="act-c-fill">
          {/* The name, cut with an ellipsis when long (whole in its title), over its prefix. */}
          <span className="act-stack">
            <span className="om-mono act-adm-strong act-clip" title={token.name}>
              {token.name}
            </span>
            <span className="act-adm-mono-sm act-adm-muted act-line-2">{token.token_prefix}…</span>
            {/* The Last used column's, while it's gone. */}
            <span className="act-line-2 act-alt">
              Last used <UtcTime iso={token.last_used_at} empty="never" /> · created <UtcTime iso={token.created_at} date />
            </span>
          </span>
        </td>
        <td data-label="Role">
          <RoleLabel role={token.role} />
        </td>
        <td data-label="Status">
          <span ref={status} tabIndex={-1} className={active ? "om-st om-st-ok" : "om-st om-st-open"}>
            {active ? "Active" : "Revoked"}
          </span>
        </td>
        <td data-label="Queue limits">
          {token.role === "operator" && active ? (
            <form className="act-adm-inline-form" onSubmit={saveLimits} noValidate>
              <label className="om-sr" htmlFor={`${id}-max`}>
                Max active runs for {token.name}
              </label>
              <input
                id={`${id}-max`}
                type="number"
                name="max_active_runs"
                min={1}
                max={limits.max_active_runs_max}
                step={1}
                className="om-fld om-mono act-adm-num"
                value={maxRuns.value}
                onChange={(e) => maxRuns.set(e.target.value)}
                placeholder="No limit"
                title="Max active runs"
                {...invalidProps(problems.maxRuns, `${problemId}-max`)}
              />
              <label className="om-sr" htmlFor={`${id}-pri`}>
                Queue priority for {token.name}
              </label>
              <input
                id={`${id}-pri`}
                type="number"
                name="queue_priority"
                min={limits.priority_min}
                max={limits.priority_max}
                step={1}
                className="om-fld om-mono act-adm-num act-adm-num-sm"
                value={priority.value}
                onChange={(e) => priority.set(e.target.value)}
                title="Queue priority"
                {...invalidProps(problems.priority, `${problemId}-pri`)}
              />
              <ActionButton type="submit" size="sm" off={save.pending} aria-label={`Save queue limits for ${token.name}`}>
                {save.pending ? "Saving…" : "Save"}
              </ActionButton>
            </form>
          ) : (
            <span className="act-adm-muted">-</span>
          )}
        </td>
        <td className="act-adm-time act-c-opt" data-label="Last used">
          {/* Created under it. */}
          <span className="act-stack">
            <UtcTime iso={token.last_used_at} empty="Never" />
            <span className="act-line-2">
              Created <UtcTime iso={token.created_at} date />
            </span>
          </span>
        </td>
        <td className="act-c-act">
          {active ? (
            // One button throughout, never disabled, so focus stays on it while the server answers.
            <HoldAction
              label="Hold to revoke"
              busyLabel="Revoking…"
              busy={revoke.pending}
              ariaLabel={`${token.name}: Hold to revoke`}
              busyAriaLabel={`${token.name}: Revoking…`}
              onConfirm={() => void doRevoke()}
              confirm={{
                title: `Revoke token ${token.name}?`,
                body: "It stops working at once, and can't be turned back on.",
                action: "Revoke",
              }}
            />
          ) : (
            <span className="act-adm-time">
              <UtcTime iso={token.revoked_at} />
            </span>
          )}
        </td>
      </tr>
      {error || hasProblems(problems) ? (
        <tr>
          <td colSpan={6} className="act-adm-error-cell">
            <FieldError id={`${problemId}-max`} problem={problems.maxRuns} />
            <FieldError id={`${problemId}-pri`} problem={problems.priority} />
            <ActionError error={error} />
          </td>
        </tr>
      ) : null}
    </>
  );
}
