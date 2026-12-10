// What src/early.ts runs, apart so tests can import it: early.ts itself is a classic script with no
// exports. Only early.ts imports this file (vite.config.ts keeps both out of the app's chunks).

/** Where the started reads wait for the app: a Map from URL to the fetch's promise. */
export const EARLY_READS_KEY = "__actCiEarlyReads";
/** The script's attribute listing the reads: URLs under /admin/api, separated by spaces. */
export const EARLY_READS_ATTRIBUTE = "data-act-ci-reads";

/** The app's request for a read (lib/api.ts send, for a GET without a token or a body). */
export const EARLY_READ_INIT: RequestInit = {
  method: "GET",
  headers: { Accept: "application/json" },
  credentials: "same-origin",
  redirect: "manual",
  cache: "no-store",
};

/** Starts each listed read, and leaves the promises where the app looks for them. */
export function startEarlyReads(doc: Pick<Document, "querySelector">, target: Record<string, unknown>, fetchFn: typeof fetch): void {
  const urls = doc.querySelector(`script[${EARLY_READS_ATTRIBUTE}]`)?.getAttribute(EARLY_READS_ATTRIBUTE)?.split(" ") ?? [];
  const reads = new Map<string, Promise<Response>>();
  for (const url of urls) {
    if (!url.startsWith("/admin/api/") || reads.has(url)) continue;
    const read = fetchFn(url, EARLY_READ_INIT);
    // Never an unhandled rejection: the app sees the failure when it takes the read.
    read.catch(() => undefined);
    reads.set(url, read);
  }
  target[EARLY_READS_KEY] = reads;
}

