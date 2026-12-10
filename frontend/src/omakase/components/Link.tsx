import * as React from 'react';

/** What Omakase passes to a link component: a plain `href` and the usual anchor attributes (className, aria-current, children, onClick, ref…). */
export type LinkProps = Omit<React.ComponentPropsWithRef<'a'>, 'href'> & { href: string };
/** `'a'` (the default) or a component that renders a real `<a href>`, such as an adapter for your router's link. */
export type LinkComponent = React.ElementType<LinkProps>;

const LinkContext = React.createContext<LinkComponent>('a');

/**
 * Sets the link component that NavItem, Breadcrumb and StatusTabs render, so page changes go through the app's router
 * instead of reloading the page. Omakase never imports a router: pass an adapter, defined once outside any component.
 *
 *   function RouterLink({ href, ...rest }: LinkProps) { return <Link to={href} {...rest} />; }
 *   <OmakaseLinkProvider component={RouterLink}>…</OmakaseLinkProvider>
 */
export function OmakaseLinkProvider({ component, children }: { component: LinkComponent; children: React.ReactNode }) {
  return <LinkContext value={component}>{children}</LinkContext>;
}

/** The link component to render: `override` if given, else the one from OmakaseLinkProvider, else `'a'`. */
export function useLinkComponent(override?: LinkComponent): LinkComponent {
  const fromContext = React.useContext(LinkContext);
  return override ?? fromContext;
}
