// API tokens: create operator and viewer tokens (the new token is shown once, in this page's
// state only), edit per-token queue limits, and hold to revoke.

import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { ActionError } from "../../components/ActionError";
import { AdminHeader, AdminPage, RoleLabel, TableScroll } from "../../components/AdminParts";
import { PageLoading } from "../../components/Loading";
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
} from "../../lib/admin";
import { useRefreshError } from "../../lib/data";
import { usePageTitle } from "../../lib/page";
import { useToast } from "../../lib/toasts";
import { Button, EmptyState, HoldButton, IconRoleImplementer, IconRoleReviewer } from "../../omakase";

export function Component() {
  usePageTitle("API tokens");
  const tokens = useTokens();
  const refreshError = useRefreshError(tokens);
  // The new token's value lives here only: gone when the page goes.
  const [created, setCreated] = useState<CreatedToken | null>(null);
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
  const [copied, setCopied] = useState<"" | "Copied" | "Couldn't copy: select the token and copy it">("");
  useEffect(() => {
    heading.current?.focus();
    setCopied("");
  }, [created]);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(created.value);
      setCopied("Copied");
    } catch {
      setCopied("Couldn't copy: select the token and copy it");
    }
  };
  return (
    <section className="om-card" aria-labelledby="new-token-title">
      <div className="om-card-h">
        <h2 className="om-card-t" id="new-token-title" tabIndex={-1} ref={heading}>
          <span className="om-st om-st-ok">Token created</span>
        </h2>
        <span className="act-adm-mono-sm act-adm-muted">{created.token.name}</span>
        <span className={created.token.role === "operator" ? "om-mark om-l-feat" : "om-mark om-m-adv om-mk-hollow"}>
          {created.token.role}
        </span>
      </div>
      <div className="om-card-b act-adm-token">
        <p className="act-adm-strong">
          Copy this token now. Act-CI stores only its SHA-256 hash and cannot show the value again.
        </p>
        <div className="om-code act-adm-code">
          <code className="om-code-t act-adm-token-value" id="new-token-value">
            {created.value}
          </code>
          <button type="button" className="om-code-b" onClick={() => void copy()} aria-describedby="new-token-title">
            {copied === "Copied" ? "Copied" : "Copy token"}
          </button>
        </div>
        <p className="om-hint" role="status">
          {copied}
        </p>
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
  // What's typed stays when creating fails.
  const [draft, setDraft] = useState<Draft>(EMPTY_DRAFT);
  const set = (part: Partial<Draft>) => setDraft((d) => ({ ...d, ...part }));
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    const body = {
      name: draft.name,
      role: draft.role,
      max_active_runs: wholeOrBlank(draft.maxActive),
      queue_priority: wholeOrBlank(draft.priority) ?? 0,
    } as NewToken;
    const result = await create.run(body);
    if (result) {
      setDraft(EMPTY_DRAFT);
      onCreated(result);
      toast.success(`Token ${result.token.name} created`);
    }
  };
  const maxRuns = limits?.max_active_runs_max ?? 1000;
  const [low, high] = [limits?.priority_min ?? -10, limits?.priority_max ?? 10];
  return (
    <section className="om-card" aria-labelledby="create-token-title">
      <div className="om-card-h">
        <h2 className="om-card-t" id="create-token-title">
          Create bearer token
        </h2>
      </div>
      <form onSubmit={(e) => void submit(e)}>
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
              aria-describedby="tok-name-hint"
              value={draft.name}
              onChange={(e) => set({ name: e.target.value })}
            />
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
                aria-describedby="tok-max-active-hint"
                value={draft.maxActive}
                onChange={(e) => set({ maxActive: e.target.value })}
              />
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
                aria-describedby="tok-priority-hint"
                value={draft.priority}
                onChange={(e) => set({ priority: e.target.value })}
              />
              <span className="om-hint" id="tok-priority-hint">
                From {low} to {high}, added to the repository's priority.
              </span>
            </div>
          </div>

          <ActionError error={create.error} />
          <div className="act-adm-actions">
            <Button type="submit" variant="primary" disabled={create.pending}>
              {create.pending ? "Creating…" : "Create token"}
            </Button>
          </div>
        </div>
      </form>
    </section>
  );
}

function IssuedTokens({ data }: { data: AdminTokens }) {
  const [rowError, setRowError] = useState<unknown>(null);
  return (
    <section className="om-card act-adm-flush" aria-labelledby="issued-title">
      <div className="om-card-h">
        <h2 className="om-card-t" id="issued-title">
          Issued tokens
        </h2>
        <span className="om-hint act-adm-header-end">{data.tokens.length} total</span>
      </div>
      {rowError ? (
        <div className="act-adm-padded">
          <ActionError error={rowError} />
        </div>
      ) : null}
      {data.tokens.length ? (
        <TableScroll label="Issued tokens table">
          <table className="om-table">
            <thead>
              <tr>
                <th scope="col">Token</th>
                <th scope="col">Role</th>
                <th scope="col">Prefix</th>
                <th scope="col">Status</th>
                <th scope="col">Queue limits</th>
                <th scope="col">Last used</th>
                <th scope="col">Created</th>
                <th scope="col" className="act-adm-right">
                  Action
                </th>
              </tr>
            </thead>
            <tbody>
              {data.tokens.map((token) => (
                <TokenRow key={token.id} token={token} limits={data.limits} onError={setRowError} />
              ))}
            </tbody>
          </table>
        </TableScroll>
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

function TokenRow({
  token,
  limits,
  onError,
}: {
  token: AdminToken;
  limits: AdminTokens["limits"];
  onError: (error: unknown) => void;
}) {
  const id = useId();
  const toast = useToast();
  const save = useSaveTokenQueue(token.id);
  const revoke = useRevokeToken(token.id);
  const active = !token.revoked_at;
  const saveLimits = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    onError(null);
    const body = {
      max_active_runs: wholeOrBlank(String(form.get("max_active_runs") ?? "")),
      queue_priority: wholeOrBlank(String(form.get("queue_priority") ?? "")) ?? 0,
    } as QueueLimits;
    const result = await save.run(body);
    if (result) toast.success(`Queue settings saved for ${token.name}`);
  };
  useEffect(() => {
    if (save.error) onError(save.error);
  }, [save.error, onError]);
  useEffect(() => {
    if (revoke.error) onError(revoke.error);
  }, [revoke.error, onError]);
  const doRevoke = async () => {
    onError(null);
    const result = await revoke.run(undefined);
    if (result) toast.success(`Token ${token.name} revoked`);
  };
  return (
    <tr>
      <td className="om-mono act-adm-strong">{token.name}</td>
      <td>
        <RoleLabel role={token.role} />
      </td>
      <td className="act-adm-mono-sm act-adm-muted">{token.token_prefix}…</td>
      <td>{active ? <span className="om-st om-st-ok">Active</span> : <span className="om-st om-st-open">Revoked</span>}</td>
      <td>
        {token.role === "operator" && active ? (
          <form
            className="act-adm-inline-form"
            onSubmit={(e) => void saveLimits(e)}
            // Show the saved values again once the server confirms new ones.
            key={`${token.max_active_runs ?? ""}:${token.queue_priority}`}
          >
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
              defaultValue={token.max_active_runs ?? ""}
              placeholder="No limit"
              title="Max active runs"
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
              defaultValue={token.queue_priority}
              title="Queue priority"
            />
            <Button type="submit" size="sm" disabled={save.pending} aria-label={`Save queue limits for ${token.name}`}>
              {save.pending ? "Saving…" : "Save"}
            </Button>
          </form>
        ) : (
          <span className="act-adm-muted">-</span>
        )}
      </td>
      <td className="act-adm-time">{token.last_used_at ?? "Never"}</td>
      <td className="act-adm-time">{token.created_at}</td>
      <td className="act-adm-right">
        {active ? (
          revoke.pending ? (
            <button type="button" className="om-btn om-btn-d om-btn-sm" disabled>
              Revoking…
            </button>
          ) : (
            <HoldButton onConfirm={() => void doRevoke()}>
              <span className="om-sr">{token.name}: </span>Hold to revoke
            </HoldButton>
          )
        ) : (
          <span className="act-adm-time">{token.revoked_at}</span>
        )}
      </td>
    </tr>
  );
}
