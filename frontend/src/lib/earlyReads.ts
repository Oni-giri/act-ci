// The reads src/early.ts started before the app's code ran (Firefox and WebKit, ACT-51). The app's
// first request for each URL takes its response instead of sending its own. What's left is
// dropped once the first load is done (main.tsx) or after EARLY_READS_MAX_AGE_MS, whichever comes
// first, so a later request always goes to the server.
//
// The key is early.ts's EARLY_READS_KEY (src/early.test.ts checks they agree). It's repeated here
// rather than imported: early.ts must stay one file with no imports, apart from the app's code.

import { requestTicket } from "./auth";

const EARLY_READS_KEY = "__actCiEarlyReads";

/** The longest a started read waits to be taken. */
export const EARLY_READS_MAX_AGE_MS = 10_000;

export interface EarlyRead {
  response: Promise<Response>;
  /** Its ticket (auth.ts), taken when the app's code loaded: these reads were sent before any other. */
  ticket: number;
}

let pending = new Map<string, EarlyRead>();
let expiry: ReturnType<typeof setTimeout> | undefined;

/**
 * Takes over the reads early.ts started, in the order it started them, each with its ticket.
 * Runs when this module loads, before the app sends any request.
 */
export function claimEarlyReads(target: Record<string, unknown> = globalThis as Record<string, unknown>): void {
  const started = target[EARLY_READS_KEY];
  delete target[EARLY_READS_KEY];
  dropEarlyReads();
  if (!(started instanceof Map)) return;
  for (const [url, response] of started as Map<string, Promise<Response>>) {
    pending.set(url, { response, ticket: requestTicket() });
  }
  if (pending.size) expiry = setTimeout(dropEarlyReads, EARLY_READS_MAX_AGE_MS);
}

/** The started read for this URL (once: it's then forgotten), or undefined. */
export function takeEarlyRead(url: string): EarlyRead | undefined {
  const read = pending.get(url);
  if (read !== undefined) pending.delete(url);
  return read;
}

/** Forget the reads nobody took, so no later request gets an old answer. */
export function dropEarlyReads(): void {
  pending = new Map();
  clearTimeout(expiry);
  expiry = undefined;
}

/** The read's response, or the abort the app's own fetch would have given. */
export function untilAborted(read: Promise<Response>, signal: AbortSignal | undefined): Promise<Response> {
  if (!signal) return read;
  if (signal.aborted) return Promise.reject(signal.reason);
  return new Promise<Response>((resolve, reject) => {
    const abort = () => reject(signal.reason);
    signal.addEventListener("abort", abort, { once: true });
    read.then(
      (response) => {
        signal.removeEventListener("abort", abort);
        resolve(response);
      },
      (error: unknown) => {
        signal.removeEventListener("abort", abort);
        reject(error);
      },
    );
  });
}

// ---- Chromium: index.html's preloaded reads ----
//
// Chromium gets <link rel="preload" as="fetch"> for the same reads instead of early.ts
// (src/act_ci/spa.py), and hands a preload's answer to the first fetch() of its URL, however late
// it comes and whatever its cache mode. A read the first load never made (it stopped at an error,
// such as Run details refused before it asked for the report) would answer a later request, after
// the error was fixed, with that old answer. So the hinted reads the app hasn't made by the end
// of the first load are used up then (lib/api.ts endFirstLoad), and thrown away.

let hinted = new Set<string>();

/** The page's preloaded /admin/api reads (Chromium's index.html), by URL. */
export function claimPreloadHints(doc: Document | undefined = globalThis.document): void {
  hinted = new Set();
  for (const link of doc?.querySelectorAll<HTMLLinkElement>('link[rel="preload"][as="fetch"]') ?? []) {
    const href = link.getAttribute("href");
    if (href) hinted.add(href);
  }
}

/** The app is sending this read: a preload for it is used, if there is one. */
export function notePreloadUsed(url: string): void {
  if (hinted.size) hinted.delete(url);
}

/** The preloaded reads the app never made (once: they're then forgotten). */
export function unusedPreloads(): string[] {
  const left = [...hinted];
  hinted = new Set();
  return left;
}

claimEarlyReads();
claimPreloadHints();
