import { QueryClientProvider } from "@tanstack/react-query";
import { StrictMode } from "react";
import { flushSync } from "react-dom";
import { createRoot } from "react-dom/client";
import { createBrowserRouter } from "react-router";
import { RouterProvider } from "react-router/dom";
import { NewTokenElsewhere } from "./components/NewToken";
import { endFirstLoad } from "./lib/api";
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

const queryClient = createQueryClient();
const router = createBrowserRouter(routes, { basename: "/" });
reloadOnNewBuild(router);
const prefetch = createPrefetcher({ routes, queryClient });
const RouterLink = createRouterLink(routes, prefetch);

// The opened page's code and data, the session and the sidebar load together, then the first
// render shows them (lib/boot.ts).
const here = window.location.pathname + window.location.search;
// Once it's done, what it started early and didn't use is thrown away: reads src/early.ts started
// (Firefox and WebKit), and Chromium's preloaded reads (lib/api.ts endFirstLoad). So no later
// request, after an error or a navigation, gets an old answer.
void loadFirstPage({ routes, queryClient, prefetch, href: here, onSettled: () => endFirstLoad() }).then(render);

function render() {
  const root = createRoot(document.getElementById("root")!);
  // In one synchronous render, so its effects (the tab title, the keyboard shortcuts, focus) run
  // before the first paint: what appears already works. Otherwise React runs them after the
  // paint, about 50 ms later in WebKit, while the page already shows complete.
  flushSync(() => root.render(
    <StrictMode>
      <QueryClientProvider client={queryClient}>
        <LinkProvider component={RouterLink}>
          <AppRoutesProvider routes={routes}>
            <RouterProvider router={router} />
            {/* Beside the router, outside every route and lazy boundary (components/NewToken.tsx). */}
            <NewTokenElsewhere />
          </AppRoutesProvider>
        </LinkProvider>
      </QueryClientProvider>
    </StrictMode>,
  ));
}
