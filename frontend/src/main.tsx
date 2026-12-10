import { QueryClientProvider } from "@tanstack/react-query";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { createBrowserRouter } from "react-router";
import { RouterProvider } from "react-router/dom";
import { loadFirstPage } from "./lib/boot";
import { reloadOnNewBuild } from "./lib/buildWatch";
import { LinkProvider } from "./lib/links";
import { AppRoutesProvider } from "./lib/nav";
import { createPrefetcher } from "./lib/prefetch";
import { createQueryClient } from "./lib/queryClient";
// The shell's styles. Omakase's stylesheet is the server's copy, linked from index.html.
import "./app.css";
import { createRouterLink } from "./lib/routerLink";
import { routes } from "./routes";

performance.mark("act:eval");
const queryClient = createQueryClient();
const router = createBrowserRouter(routes, { basename: "/" });
reloadOnNewBuild(router);
const prefetch = createPrefetcher({ routes, queryClient });
const RouterLink = createRouterLink(routes, prefetch);

// The opened page's code and data, the session and the sidebar load together, then the first
// render shows them (lib/boot.ts).
const here = window.location.pathname + window.location.search;
void loadFirstPage({ routes, queryClient, prefetch, href: here }).then(render);

function render() {
  performance.mark("act:render");
  createRoot(document.getElementById("root")!).render(
    <StrictMode>
      <QueryClientProvider client={queryClient}>
        <LinkProvider component={RouterLink}>
          <AppRoutesProvider routes={routes}>
            <RouterProvider router={router} />
          </AppRoutesProvider>
        </LinkProvider>
      </QueryClientProvider>
    </StrictMode>,
  );
  queueMicrotask(() => performance.mark("act:rendered-sync"));
}
