// An action's error, shown next to its form. Every form uses it (see lib/data.ts).
//
// A login redirect gets a "Sign in again" link to this page instead of an automatic reload, so
// nothing the user typed is lost: they can open it in a new tab, sign in, and try again here.

import { browser } from "../lib/browser";
import { isLoginRedirect } from "../lib/data";

export function ActionError({ error }: { error: unknown }) {
  if (!error) return null;
  const message = error instanceof Error ? error.message : "Something went wrong. Try again.";
  return (
    <div className="om-alert" role="alert">
      <span>
        {message}
        {isLoginRedirect(error) ? (
          <>
            {" "}
            <a href={browser.here()}>Sign in again</a>
          </>
        ) : null}
      </span>
    </div>
  );
}
