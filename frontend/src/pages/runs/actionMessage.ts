import type { RunHandlers } from "../../lib/action";
import { isLoginRequired } from "../../lib/data";
import { toast } from "../../lib/toasts";

/** The message for a button's action that failed, for a toast (forms show <ActionError>). */
export function actionMessage(error: unknown, fallback: string): string {
  if (isLoginRequired(error)) return "Your login has ended, so this wasn't done. Sign in again, then try again.";
  return error instanceof Error && error.message ? error.message : fallback;
}

/**
 * A button's action told in a toast: "pending" while it runs, then the outcome. The toast is
 * settled even if the button has gone meanwhile (its row finished, or the user left the page), so
 * it never stays pending.
 */
export function toastHandlers<R>(pending: string, done: (result: R) => string, failed: string): RunHandlers<R> {
  let shown: ReturnType<typeof toast.pending> | undefined;
  return {
    onStart: () => {
      shown = toast.pending(pending);
    },
    onSettled: (result, error) => {
      if (result !== undefined) shown?.success(done(result));
      else shown?.error(actionMessage(error, failed));
    },
  };
}
