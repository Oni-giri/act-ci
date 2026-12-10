import { renderToString } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { AppLink, LinkProvider, type AppLinkProps } from "./links";

describe("LinkProvider", () => {
  it("renders a real link by default", () => {
    expect(renderToString(<AppLink href="/runs">Runs</AppLink>)).toBe('<a href="/runs">Runs</a>');
  });

  it("uses the link component it's given", () => {
    const Custom = ({ href, children }: AppLinkProps) => <a href={href} data-custom="">{children}</a>;
    const html = renderToString(
      <LinkProvider component={Custom}>
        <AppLink href="/repos">Repos</AppLink>
      </LinkProvider>,
    );
    expect(html).toBe('<a href="/repos" data-custom="">Repos</a>');
  });
});
