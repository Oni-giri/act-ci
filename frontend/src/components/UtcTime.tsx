import type { ReactNode } from "react";
import { formatUtc } from "../lib/time";

/**
 * A server time, short ("2026-12-11 01:08 UTC"), in a <time> with the exact value; hovering shows
 * it in the browser's own time zone.
 */
export function UtcTime({
  iso,
  empty = "-",
  date = false,
}: {
  iso: string | null | undefined;
  empty?: ReactNode;
  /** The day only ("2026-12-11"); the exact time is in the title. */
  date?: boolean;
}) {
  const full = formatUtc(iso);
  const text = date && full ? full.slice(0, 10) : full;
  if (!text || !iso) return <>{empty}</>;
  const local = new Date(iso);
  const yours = Number.isNaN(local.getTime()) ? null : `${local.toLocaleString()} (your time)`;
  const title = date ? [full, yours].filter(Boolean).join(", ") : yours;
  return (
    <time dateTime={iso} title={title ?? undefined}>
      {text}
    </time>
  );
}
