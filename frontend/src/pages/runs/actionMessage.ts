import { isLoginRequired } from "../../lib/data";

/** The message for a button's action that failed, for a toast (forms show <ActionError>). */
export function actionMessage(error: unknown, fallback: string): string {
  if (isLoginRequired(error)) return "Your login has ended, so this wasn't done. Sign in again, then try again.";
  return error instanceof Error && error.message ? error.message : fallback;
}
