// Which build of the app this tab is running, and whether the server has a newer one.
//
// The server writes the build ID into index.html (<meta name="act-ci-build">) and sends it with
// every /admin/api response (X-Act-CI-Build). When they differ, the next navigation loads the
// whole page, so an open tab never mixes old code with a new server.

export const BUILD_HEADER = "X-Act-CI-Build";

let loaded: string | null | undefined;
let server: string | null = null;

export function loadedBuildId(): string | null {
  if (loaded === undefined) {
    loaded =
      typeof document === "undefined"
        ? null
        : (document.querySelector('meta[name="act-ci-build"]')?.getAttribute("content") ?? null);
  }
  return loaded;
}

export function noteServerBuild(id: string | null): void {
  if (id) server = id;
}

export function buildChanged(): boolean {
  const mine = loadedBuildId();
  return mine !== null && server !== null && server !== mine;
}

/** For tests only. */
export function resetBuildState(loadedId: string | null, serverId: string | null = null): void {
  loaded = loadedId;
  server = serverId;
}

const CHUNK_RELOAD_KEY = "act-ci:chunk-reload";

/** True for the errors browsers raise when a lazily loaded file is missing, as after an upgrade. */
export function isChunkLoadError(error: unknown): boolean {
  if (!(error instanceof Error)) return false;
  return /dynamically imported module|Importing a module script failed|error loading dynamically imported module|Unable to preload CSS/i.test(
    error.message,
  );
}

/**
 * Why a code file didn't load:
 * - "offline": the browser is offline, or Act-CI can't be reached. A reload would only show the
 *   browser's own error page, so the app stays and tries again when the connection is back.
 * - "new-build": Act-CI was upgraded (the server has another build), or it can't say (a login
 *   proxy's redirect): only loading the whole page gets the new files.
 * - "same-build": the server still has this build, so the file is there: loading it again works.
 */
export type ChunkFailureCause = "offline" | "new-build" | "same-build";

export interface ChunkCheckDeps {
  online: () => boolean;
  fetch: typeof fetch;
}

const chunkCheckDeps: ChunkCheckDeps = {
  online: () => typeof navigator === "undefined" || navigator.onLine !== false,
  fetch: (...args) => globalThis.fetch(...args),
};

/** Asks the server which build it has (HEAD of the start page, no body) when it must. */
export async function chunkFailureCause(deps: ChunkCheckDeps = chunkCheckDeps): Promise<ChunkFailureCause> {
  if (!deps.online()) return "offline";
  if (buildChanged()) return "new-build";
  let response: Response;
  try {
    response = await deps.fetch("/", { method: "HEAD", cache: "no-store", credentials: "same-origin", redirect: "manual" });
  } catch {
    return "offline";
  }
  const id = response.type === "opaqueredirect" ? null : response.headers.get(BUILD_HEADER);
  noteServerBuild(id);
  const mine = loadedBuildId();
  return id !== null && mine !== null && id === mine ? "same-build" : "new-build";
}

/** True when Act-CI answers at all (HEAD of the start page): the browser can reach it again. */
export async function serverAnswers(deps: ChunkCheckDeps = chunkCheckDeps): Promise<boolean> {
  if (!deps.online()) return false;
  try {
    await deps.fetch("/", { method: "HEAD", cache: "no-store", credentials: "same-origin", redirect: "manual" });
    return true;
  } catch {
    return false;
  }
}

/**
 * Reload the page once when a code file is missing, then give up so it never loops.
 * Returns true when a reload was started.
 */
export function reloadOnceForMissingChunk(
  storage: Pick<Storage, "getItem" | "setItem"> | null,
  reload: () => void,
): boolean {
  const marker = loadedBuildId() ?? "unknown";
  try {
    if (!storage || storage.getItem(CHUNK_RELOAD_KEY) === marker) return false;
    storage.setItem(CHUNK_RELOAD_KEY, marker);
  } catch {
    return false;
  }
  reload();
  return true;
}
