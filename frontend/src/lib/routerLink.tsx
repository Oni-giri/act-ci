// The app's link component: React Router's Link for app pages (no full reload, preloads on hover
// or focus), and a normal link for everything else, such as pages still served by the server.

import type { MouseEvent } from "react";
import { Link, type RouteObject } from "react-router";
import { browser } from "./browser";
import { buildChanged } from "./build";
import type { AppLinkProps, LinkComponent } from "./links";
import { matchAppPage, type Prefetch } from "./prefetch";

export function createRouterLink(routes: RouteObject[], prefetch: Prefetch): LinkComponent {
  return function RouterLink({ href, onClick, onMouseEnter, onFocus, onTouchStart, ...rest }: AppLinkProps) {
    if (!matchAppPage(routes, href)) {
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
