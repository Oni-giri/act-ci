// What a signed-out tab shows (lib/auth.ts): a banner above the page, and the link that opens the
// login page in a new tab so this one keeps everything. Coming back checks the login again.

import { useLocation } from "react-router";
import { browser } from "../lib/browser";
import { checkSignedIn, loginHref } from "../lib/session";

/**
 * Shown while signed out, in place of any "couldn't refresh" note (lib/data.ts useRefreshError).
 * Its text never changes, so screen readers announce it once; its link follows the page shown.
 */
export function SignedOutBanner() {
  const location = useLocation();
  return (
    <div className="om-alert" role="alert">
      <span>
        Your login has ended, so this page has stopped refreshing. Nothing you typed is lost.{" "}
        <SignInAgainLink here={location.pathname + location.search + location.hash} /> (in a new tab), then come back
        here.
      </span>
    </div>
  );
}

/** Opens the login page in a new tab, so this one keeps everything; checks again on return. */
export function SignInAgainLink({ here = browser.here() }: { here?: string }) {
  return (
    <a className="om-link act-link-inline" href={loginHref(here)} target="_blank" rel="noopener" onClick={() => void checkSignedIn()}>
      Sign in again
    </a>
  );
}
