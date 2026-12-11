// A new API token's value, shown once: on the API tokens page (its card), or in the app's dialog
// when the answer came after the user started leaving that page (components/NewToken.tsx hosts
// it at the app's root). The Tokens page imports this module, so it is already loaded whenever a
// token can be made: the dialog never waits on the network, whatever the router is doing.

import { useEffect, useState } from "react";
import type { CreatedToken } from "../../lib/admin";
import { Modal } from "../../omakase";
import "./newToken.css";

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

/** A late token, in a dialog over whatever is on screen. */
export function NewTokenDialog({ created, onDone }: { created: CreatedToken; onDone: () => void }) {
  return (
    <Modal
      open
      title={`Token ${created.token.name} created`}
      onClose={onDone}
      footer={
        <button type="button" className="om-btn om-btn-p" onClick={onDone}>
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
