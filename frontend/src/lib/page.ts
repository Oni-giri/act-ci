import { useEffect } from "react";

/** Sets the tab title for a page (rule 5). */
export function usePageTitle(title: string): void {
  useEffect(() => {
    document.title = title === "Act-CI" ? title : `${title} · Act-CI`;
  }, [title]);
}
