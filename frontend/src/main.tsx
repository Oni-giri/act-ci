import { QueryClientProvider } from "@tanstack/react-query";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { createBrowserRouter } from "react-router";
import { RouterProvider } from "react-router/dom";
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
const RouterLink = createRouterLink(routes, createPrefetcher({ routes, queryClient }));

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
