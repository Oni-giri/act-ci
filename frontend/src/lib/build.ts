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
