// The app's route tree as plain data: each route's id, path and nesting. Nothing else.
//
// This module has NO imports and only erasable TypeScript, so the build reads it with Node alone
// (scripts/postbuild.mjs) without running any app code, and lists the app's pages in
// build-manifest.json for the server to check against SPA_PAGE_PATTERNS. routes.tsx adds each
// route's component or lazy page module by id.
//
// Every route with a path is a page (React Router matches a layout's own path too); an index route
// is a page at its parent's path; a route without a path is a layout only; "*" is "not found".

export interface RouteSpec {
  /** Unique. routes.tsx maps it to the route's component or lazy page module. */
  readonly id: string;
  /** Relative to the parent ("runs", ":runId"); absent for an index route or a pathless layout. */
  readonly path?: string;
  readonly index?: true;
  readonly children?: readonly RouteSpec[];
}

export const routeTree = [
  {
    id: "root",
    path: "/",
    children: [
      {
        // Every page sits in this layout, whose error page shows inside the shell (sidebar kept).
        id: "pages",
        children: [
          // "/" is the Runs page, as on the server (ACT-47).
          { id: "home", index: true },
          { id: "runs", path: "runs" },
          { id: "run", path: "runs/:runId" },
          // Repositories (ACT-48); ?edit=<id> opens a repository's form.
          { id: "repos", path: "repos" },
          { id: "repo-limits", path: "repos/:repoId/limits" },
          { id: "repo-schedules", path: "repos/:repoId/schedules" },
          { id: "impact", path: "impact" },
          { id: "tokens", path: "tokens" },
          { id: "github", path: "github" },
          { id: "activity", path: "activity" },
          { id: "backup", path: "backup" },
          { id: "not-found", path: "*" },
        ],
      },
    ],
  },
] as const satisfies readonly RouteSpec[];

type IdsOf<T> = T extends readonly (infer R)[]
  ? R extends { readonly id: infer I }
    ? I | (R extends { readonly children: infer C } ? IdsOf<C> : never)
    : never
  : never;

/** Every route id in the tree. routes.tsx must give each one its parts. */
export type RouteId = IdsOf<typeof routeTree>;
