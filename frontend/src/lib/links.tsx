// Links come from context (rule 6): the app passes React Router's Link, while tests or other hosts
// can pass anything that renders a real <a href>. Components use <AppLink>, or Omakase components
// (NavItem, Breadcrumb, StatusTabs), which get the same link component from OmakaseLinkProvider.

import { createContext, useContext, type AnchorHTMLAttributes, type ComponentType, type ReactNode } from "react";
import { OmakaseLinkProvider } from "../omakase";

export type AppLinkProps = Omit<AnchorHTMLAttributes<HTMLAnchorElement>, "href"> & {
  href: string;
};

export type LinkComponent = ComponentType<AppLinkProps>;

export function PlainLink(props: AppLinkProps) {
  return <a {...props} />;
}

const LinkContext = createContext<LinkComponent>(PlainLink);

export function LinkProvider({ component, children }: { component: LinkComponent; children: ReactNode }) {
  return (
    <LinkContext.Provider value={component}>
      <OmakaseLinkProvider component={component}>{children}</OmakaseLinkProvider>
    </LinkContext.Provider>
  );
}

export function useLinkComponent(): LinkComponent {
  return useContext(LinkContext);
}

export function AppLink(props: AppLinkProps) {
  const Link = useLinkComponent();
  return <Link {...props} />;
}
