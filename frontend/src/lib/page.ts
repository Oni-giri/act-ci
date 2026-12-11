import { useLayoutEffect } from "react";

/**
 * Sets the tab title for a page (rule 5). null leaves it to a component inside. Before the paint
 * that shows the page, so the tab never names the page before.
 */
export function usePageTitle(title: string | null): void {
  useLayoutEffect(() => {
    if (title !== null) document.title = title === "Act-CI" ? title : `${title} · Act-CI`;
  }, [title]);
}
