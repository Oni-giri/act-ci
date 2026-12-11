import { AppLink } from "../lib/links";
import { usePageTitle } from "../lib/page";

export function Component() {
  usePageTitle("Page not found");
  return (
    <section>
      <h1>Page not found</h1>
      <p>There's nothing at this address.</p>
      <p>
        <AppLink className="om-link" href="/">Go to the start page</AppLink>
      </p>
    </section>
  );
}
