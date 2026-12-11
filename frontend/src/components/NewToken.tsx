// A new API token's value, shown once: on the API tokens page (its card), or in a dialog when the
// answer came after the user started leaving that page (lib/newToken.ts).
//
// The dialog's host, NewTokenElsewhere, sits at the app's root, beside the router (main.tsx):
// outside every route and lazy boundary, so it shows whatever the router is doing, even while
// the next page's code is still loading. Late tokens queue: each shows until Done.

import { useEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import type { CreatedToken } from "../lib/admin";
import { doneWithNewToken, forgetNewTokens, useNewTokenElsewhere } from "../lib/newToken";
import { Modal } from "../omakase";

/**
 * Clears the token when the browser leaves the page by a full page load (a link to a server page,
 * a reload): otherwise Back could show it again from the back/forward cache. flushSync updates
 * the page before the browser keeps its snapshot; pageshow covers a browser that kept it anyway.
 */
export function useForgetOnPageHide(active: boolean, forget: () => void) {
  const latest = useRef(forget);
  latest.current = forget;
  useEffect(() => {
    if (!active) return;
    const onHide = () => flushSync(() => latest.current());
    const onShow = (event: PageTransitionEvent) => {
      if (event.persisted) latest.current();
    };
    window.addEventListener("pagehide", onHide);
    window.addEventListener("pageshow", onShow);
    return () => {
      window.removeEventListener("pagehide", onHide);
      window.removeEventListener("pageshow", onShow);
    };
  }, [active]);
}

export function TokenIdentity({ created }: { created: CreatedToken }) {
  return (
    <>
      <span className="act-token-name">{created.token.name}</span>
      <span className={created.token.role === "operator" ? "om-mark om-l-feat" : "om-mark om-m-adv om-mk-hollow"}>
        {created.token.role}
      </span>
    </>
  );
}

/** The new token's value, with Copy. */
export function TokenValue({ created, describedBy }: { created: CreatedToken; describedBy: string }) {
  const [copied, setCopied] = useState<"" | "Copied" | "failed">("");
  useEffect(() => {
    setCopied("");
  }, [created]);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(created.value);
      setCopied("Copied");
    } catch {
      setCopied("failed");
    }
  };
  return (
    <>
      <p className="act-token-lede">Copy this token now. Act-CI stores only its SHA-256 hash and cannot show the value again.</p>
      <div className="om-code act-token-code">
        <code className="om-code-t act-token-value" id="new-token-value">
          {created.value}
        </code>
        <button type="button" className="om-code-b" onClick={() => void copy()} aria-describedby={describedBy}>
          {copied === "Copied" ? "Copied" : "Copy token"}
        </button>
      </div>
      <p className="om-hint" role="status">
        {copied === "failed" ? "Couldn't copy: select the token and copy it." : copied === "Copied" ? "Token copied." : ""}
      </p>
    </>
  );
}

/** The oldest late token, in a dialog; Done shows the next. Leaving the page forgets them all. */
export function NewTokenElsewhere() {
  const created = useNewTokenElsewhere();
  useForgetOnPageHide(created !== null, forgetNewTokens);
  if (!created) return null;
  return (
    <Modal
      // A new dialog for each token, so focus starts afresh in it.
      key={created.token.id}
      open
      title={`Token ${created.token.name} created`}
      onClose={doneWithNewToken}
      footer={
        <button type="button" className="om-btn om-btn-p" onClick={doneWithNewToken}>
          Done
        </button>
      }
    >
      <div className="act-token act-token-dialog">
        <p className="act-token-who">
          <TokenIdentity created={created} />
        </p>
        <TokenValue created={created} describedBy="new-token-value" />
      </div>
    </Modal>
  );
}
