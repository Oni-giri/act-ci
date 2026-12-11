// Loading placeholders. Pages show their heading straight away (so focus and the title are right)
// and PageLoading below it while data comes; the shell shows NavProgress while a page's code or
// data loads after a click.

import { useEffect, useState } from "react";
import { useNavigation } from "react-router";
import { Skeleton } from "../omakase";

/** Before the app's first page is ready (the router's HydrateFallback). */
export function Loading() {
  return (
    <div className="om-page-col" role="status" aria-live="polite">
      <span className="om-sr">Loading…</span>
    </div>
  );
}

/** Grey lines where a page's content will be, announced once as "Loading…". */
export function PageLoading({ lines = 4, label = "Loading…" }: { lines?: number; label?: string }) {
  return (
    <div className="act-loading" role="status" aria-live="polite">
      <span className="om-sr">{label}</span>
      {Array.from({ length: lines }, (_, i) => (
        <Skeleton key={i} width={`${[92, 76, 84, 60][i % 4]}%`} />
      ))}
    </div>
  );
}

/** A thin bar at the top while a navigation loads, shown only if it takes over 150 ms. */
export function NavProgress({ delayMs = 150 }: { delayMs?: number }) {
  const loading = useNavigation().state !== "idle";
  const [shown, setShown] = useState(false);
  useEffect(() => {
    if (!loading) {
      setShown(false);
      return;
    }
    const timer = setTimeout(() => setShown(true), delayMs);
    return () => clearTimeout(timer);
  }, [loading, delayMs]);
  return shown ? <div className="act-progress" aria-hidden="true" /> : null;
}
