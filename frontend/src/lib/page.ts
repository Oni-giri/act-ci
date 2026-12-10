import { useEffect } from "react";

/** Sets the tab title for a page (rule 5). null leaves it to a component inside. */
export function usePageTitle(title: string | null): void {
  useEffect(() => {
    if (title !== null) document.title = title === "Act-CI" ? title : `${title} · Act-CI`;
  }, [title]);
}
