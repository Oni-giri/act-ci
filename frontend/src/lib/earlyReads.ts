// The reads src/early.ts started before the app's code ran (Firefox and WebKit, ACT-51). The app's
// first request for each URL takes its response instead of sending its own; once the first
// render is in, any left are dropped, so a later request always goes to the server.
//
// The key is early.ts's EARLY_READS_KEY (src/early.test.ts checks they agree). It's repeated here
// rather than imported: early.ts must stay one file with no imports, apart from the app's code.

const EARLY_READS_KEY = "__actCiEarlyReads";

type Reads = Map<string, Promise<Response>>;

function reads(target: Record<string, unknown>): Reads | undefined {
  const found = target[EARLY_READS_KEY];
  return found instanceof Map ? (found as Reads) : undefined;
}

/** The started read for this URL (once: it's then forgotten), or undefined. */
export function takeEarlyRead(url: string, target: Record<string, unknown> = globalThis as Record<string, unknown>): Promise<Response> | undefined {
  const all = reads(target);
  const read = all?.get(url);
  if (read !== undefined) all!.delete(url);
  return read;
}

/** Forget the reads nobody took, so no later request gets an old answer. */
export function dropEarlyReads(target: Record<string, unknown> = globalThis as Record<string, unknown>): void {
  reads(target)?.clear();
  delete target[EARLY_READS_KEY];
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
