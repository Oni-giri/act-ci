// One hook for every page's actions (POST, PUT, DELETE): useAction.
//
// Not TanStack's useMutation, on purpose: a mutation keeps its variables and result in the
// mutation cache (for minutes after the page goes, and for as long as the page watches it,
// whatever gcTime says), and many actions carry secrets: a new API token's value, GitHub tokens,
// the webhook secret, a repository's credential or webhook secret, the Git connection's token.
// useAction keeps variables and result only in the calling component (a ref while the request
// runs, the caller's own variables after), so they go when the page goes and never reach the
// query or mutation cache or browser storage. The query cache gets only what `onDone` puts there:
// the server's answer, which never holds a secret except a new API token's value (Tokens keeps
// that in page state, and its onDone caches the token without it).

import { useQueryClient, type QueryClient, type QueryKey } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState } from "react";
import { shellQuery } from "./data";

/**
 * Per-call follow-ups (toasts, focus, navigation), called after the cache is updated and the
 * refresh started, and only while the component is still on the page (as TanStack's per-call
 * callbacks): an answer that comes after the user left never navigates them away or toasts.
 */
export interface RunHandlers<R> {
  onSuccess?: (result: R) => void;
  onError?: (error: Error) => void;
  /**
   * Called once the request is really sent (not when `run` does nothing because one is in
   * progress), and `onSettled` once it ends, whatever the outcome, even after the component has
   * gone: for what outlives the page, such as a pending toast that must not stay pending.
   */
  onStart?: () => void;
  onSettled?: (result: R | undefined, error: Error | null) => void;
}

export interface Action<V, R> {
  /**
   * Sends it, unless this action is already in progress (then resolves to undefined at once).
   * Resolves to the server's answer, or undefined if it failed (the failure is in `error`).
   */
  run: (variables: V, handlers?: RunHandlers<R>) => Promise<R | undefined>;
  pending: boolean;
  /**
   * What the action in progress was given (which row's button says "Removing…"), or undefined
   * when none is. Only the component holds it, and only while the request runs.
   */
  running: V | undefined;
  /** The last failure, for <ActionError>; cleared by the next run or `reset`. */
  error: Error | null;
  reset: () => void;
}

function asError(failure: unknown): Error {
  return failure instanceof Error ? failure : new Error(String(failure));
}

/**
 * An action whose variables and result stay in this component: nothing goes to a cache. Calls
 * `onDone` with the server's answer (to update cached data) before resolving, so nothing shows as
 * done before the server confirms it; a failure there never turns a done action into a failed
 * one. Afterwards, whatever the outcome (rule 4: a failed action may still have changed
 * something), refreshes the sidebar's counts and the `refresh` queries, without waiting.
 *
 * Only one run at a time: a second `run` while one is in progress does nothing, even before React
 * re-renders with `pending` (a double click, Enter twice).
 */
export function useAction<V, R>(
  send: (variables: V) => Promise<R>,
  onDone?: (result: R, variables: V, client: QueryClient) => void,
  refresh: readonly QueryKey[] = [],
): Action<V, R> {
  const client = useQueryClient();
  const [state, setState] = useState<{ running: { variables: V } | null; error: Error | null }>({ running: null, error: null });
  const busy = useRef(false);
  const mounted = useRef(true);
  const latest = useRef({ send, onDone, refresh });
  latest.current = { send, onDone, refresh };
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const run = useCallback(
    async (variables: V, handlers?: RunHandlers<R>): Promise<R | undefined> => {
      if (busy.current) return undefined;
      busy.current = true;
      setState({ running: { variables }, error: null });
      if (handlers?.onStart) follow(handlers.onStart);
      let result: R;
      try {
        result = await latest.current.send(variables);
      } catch (failure) {
        const error = asError(failure);
        busy.current = false;
        if (mounted.current) setState({ running: null, error });
        refreshAfter(client, latest.current.refresh);
        if (mounted.current) follow(() => handlers?.onError?.(error));
        if (handlers?.onSettled) follow(() => handlers.onSettled?.(undefined, error));
        return undefined;
      }
      busy.current = false;
      try {
        latest.current.onDone?.(result, variables, client);
      } catch {
        // Only the cached copy is behind: the refresh below fetches it again.
      }
      refreshAfter(client, latest.current.refresh);
      if (mounted.current) {
        setState({ running: null, error: null });
        follow(() => handlers?.onSuccess?.(result));
      }
      if (handlers?.onSettled) follow(() => handlers.onSettled?.(result, null));
      return result;
    },
    [client],
  );
  const reset = useCallback(() => setState((now) => (now.error ? { ...now, error: null } : now)), []);
  return { run, pending: state.running !== null, running: state.running?.variables, error: state.error, reset };
}

/** A follow-up that throws is a bug to report, never a reason to turn the action into a failure. */
function follow(handler: () => void): void {
  try {
    handler();
  } catch (failure) {
    console.error(failure);
  }
}

function refreshAfter(client: QueryClient, refresh: readonly QueryKey[]): void {
  for (const queryKey of [shellQuery.queryKey, ...refresh]) void client.invalidateQueries({ queryKey });
}
