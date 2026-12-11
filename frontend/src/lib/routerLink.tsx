// The app's link component: React Router's Link for app pages (no full reload, preloads on hover
// or focus), and a normal link for everything else, such as pages still served by the server.

import type { MouseEvent } from "react";
import { Link, type RouteObject } from "react-router";
import { browser } from "./browser";
import { buildChanged } from "./build";
import type { AppLinkProps, LinkComponent } from "./links";
import { parseAppHref, type Prefetch } from "./prefetch";

export function createRouterLink(routes: RouteObject[], prefetch: Prefetch): LinkComponent {
  // Matching with React Router flattens and ranks every route on each call, and the shell renders
  // dozens of links on the first load (ACT-51): test the page paths, compiled once, instead.
  const isAppPage = appPageTest(routes);
  return function RouterLink({ href, onClick, onMouseEnter, onFocus, onTouchStart, ...rest }: AppLinkProps) {
    if (!isAppPage(href)) {
      return (
        <a href={href} onClick={onClick} onMouseEnter={onMouseEnter} onFocus={onFocus} onTouchStart={onTouchStart} {...rest} />
      );
    }
    const warm = () => void prefetch(href);
    return (
      <Link
        to={href}
        onClick={(event: MouseEvent<HTMLAnchorElement>) => {
          onClick?.(event);
          // After an upgrade, load the new app instead of mixing old code with the new server.
          // (reloadOnNewBuild catches every other navigation.)
          if (!event.defaultPrevented && buildChanged() && event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) {
            event.preventDefault();
            browser.assign(href);
          }
        }}
        onMouseEnter={(event) => {
          onMouseEnter?.(event);
          warm();
        }}
        onFocus={(event) => {
          onFocus?.(event);
          warm();
        }}
        onTouchStart={(event) => {
          onTouchStart?.(event);
          warm();
        }}
        {...rest}
      />
    );
  };
}

/**
 * Whether an app-relative link opens one of the app's pages, the same answer as
 * `matchAppPage(routes, href) !== null` (routerLink.test.tsx checks they agree), but with each
 * page path compiled once.
 */
export function appPageTest(routes: RouteObject[]): (href: string) => boolean {
  const patterns: RegExp[] = [];
  const walk = (list: RouteObject[], parent: string) => {
    for (const route of list) {
      if (route.path === "*") continue;
      const path = route.index || route.path === undefined ? parent : join(parent, route.path);
      if (route.path !== undefined || route.index) patterns.push(pathRegExp(path, route.caseSensitive === true));
      if (route.children) walk(route.children, path);
    }
  };
  walk(routes, "/");
  return (href) => {
    const parsed = parseAppHref(href);
    if (!parsed) return false;
    // As React Router decodes: each part on its own, keeping an encoded "/" inside its part.
    const pathname = parsed.pathname
      .split("/")
      .map((part) => {
        try {
          return decodeURIComponent(part).replace(/\//g, "%2F");
        } catch {
          return part;
        }
      })
      .join("/");
    return patterns.some((pattern) => pattern.test(pathname));
  };
}

function join(parent: string, path: string): string {
  return path.startsWith("/") ? path : `${parent.replace(/\/+$/, "")}/${path}`;
}

function pathRegExp(path: string, caseSensitive: boolean): RegExp {
  const parts = path.split("/").filter(Boolean).map((part) => {
    if (part.startsWith(":")) return part.endsWith("?") ? "(?:/[^/]+)?" : "/[^/]+";
    return "/" + part.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  });
  return new RegExp(`^${parts.join("") || "/"}/*$`, caseSensitive ? "" : "i");
}
