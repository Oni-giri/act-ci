// What a signed-out tab shows (lib/auth.ts): a banner above the page, and the link that opens the
// login page in a new tab so this one keeps everything. Coming back checks the login again.

import { browser } from "../lib/browser";
import { checkSignedIn, loginHref } from "../lib/session";

/** Shown while signed out. Its text never changes, so screen readers announce it once. */
export function SignedOutBanner() {
  return (
    <div className="om-alert" role="alert">
      <span>
        Your login has ended, so this page has stopped refreshing. Nothing you typed is lost.{" "}
        <SignInAgainLink /> (in a new tab), then come back here.
      </span>
    </div>
  );
}

/** Opens the login page in a new tab, so this one keeps everything; checks again on return. */
export function SignInAgainLink() {
  return (
    <a href={loginHref(browser.here())} target="_blank" rel="noopener" onClick={() => void checkSignedIn()}>
      Sign in again
    </a>
  );
}
