// A page's data couldn't load: what happened, in plain words, and Try again. Pages show it in
// place of their content (the sidebar and heading stay). The login ending isn't shown here: the
// shell's banner (or full-page message) covers it.

import { isAppBlocking, isFinalAnswer, isLoginRedirect } from "../lib/data";
import { InlineAlert } from "../omakase";
import { ActionButton } from "./ActionButton";

export function describeError(error: unknown): { title: string; detail: string } {
  const e = error as { status?: unknown; message?: unknown } | null;
  const status = typeof e?.status === "number" ? e.status : null;
  const message = typeof e?.message === "string" ? e.message : "";
  if (status === 404) return { title: "Not found", detail: message || "It may have been removed." };
  if (status === 0 || error instanceof TypeError) {
    return { title: "Can't reach Act-CI", detail: "Check that Act-CI is running and this computer is online, then try again." };
  }
  if (status !== null && status >= 500) {
    return { title: "Act-CI had a problem", detail: "The server couldn't answer. Try again in a moment." };
  }
  return { title: "Couldn't load this", detail: message || "Something went wrong. Try again." };
}

export function PageError({ error, onRetry, retrying }: { error: unknown; onRetry?: () => void; retrying?: boolean }) {
  if (isAppBlocking(error) || isLoginRedirect(error)) return null;
  const { title, detail } = describeError(error);
  return (
    <InlineAlert
        title={title}
        actions={
          onRetry ? (
            <ActionButton size="sm" off={!!retrying} onClick={onRetry}>
              Try again
            </ActionButton>
          ) : undefined
        }
      >
      {detail}
    </InlineAlert>
  );
}

/**
 * "Couldn't refresh" under data that's still shown (lib/data.ts useRefreshError). Polling stops
 * only when Act-CI says it doesn't exist (isFinalAnswer); otherwise it tries again.
 */
export function RefreshNote({ error }: { error: Error | null }) {
  if (!error) return null;
  return (
    <p className="act-refresh-note" role="status">
      Couldn't refresh: {describeError(error).title.toLowerCase()}. Showing what was loaded before;{" "}
      {isFinalAnswer(error) ? "it stopped updating." : "it'll try again."}
    </p>
  );
}
