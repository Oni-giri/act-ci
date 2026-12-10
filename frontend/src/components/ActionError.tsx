// An action's error, shown next to its form. Every form uses it (see lib/data.ts).
//
// When the login has ended, nothing the user typed is lost: a login proxy's redirect gets a
// "Sign in again" link to this page (it shows the proxy's login), and Act-CI's own 401 a link to
// its login page in a new tab. They sign in there, come back, and try again here.

import { browser } from "../lib/browser";
import { isLoginRedirect, isLoginRequired } from "../lib/data";
import { SignInAgainLink } from "./SignInAgain";

export const LOGIN_ENDED_MESSAGE = "Your login has ended, so this wasn't saved.";

export function ActionError({ error }: { error: unknown }) {
  if (!error) return null;
  if (isLoginRequired(error)) {
    return (
      <div className="om-alert" role="alert">
        <span>
          {LOGIN_ENDED_MESSAGE} <SignInAgainLink /> (in a new tab), then try again.
        </span>
      </div>
    );
  }
  const message = error instanceof Error ? error.message : "Something went wrong. Try again.";
  return (
    <div className="om-alert" role="alert">
      <span>
        {message}
        {isLoginRedirect(error) ? (
          <>
            {" "}
            <a className="om-link act-link-inline" href={browser.here()}>
              Sign in again
            </a>
          </>
        ) : null}
      </span>
    </div>
  );
}
