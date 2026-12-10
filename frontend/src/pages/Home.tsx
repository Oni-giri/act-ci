import { AppLink } from "../lib/links";
import { usePageTitle } from "../lib/page";

// Placeholder until the real pages arrive (ACT-46 onwards).
export function Component() {
  usePageTitle("Act-CI");
  return (
    <section>
      <h1>Act-CI</h1>
      <p>The new interface is being built. Everything still works in the current pages.</p>
      <p>
        <AppLink className="om-link" href="/runs">Open runs</AppLink>
      </p>
    </section>
  );
}
