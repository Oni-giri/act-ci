// A run's time: its duration once it ended, counting up each second while it runs.

import type { ReactNode } from "react";
import { useNow } from "../../lib/clock";
import { runElapsed } from "../../lib/runFormat";
import type { Run } from "../../lib/runs";

export function RunDuration({ run, empty }: { run: Pick<Run, "status" | "started_at" | "duration_seconds">; empty: ReactNode }) {
  const live = run.duration_seconds == null && run.status === "running" && !!run.started_at;
  const elapsed = runElapsed(run, useNow(live));
  if (!elapsed) return <>{empty}</>;
  // Not a live region: a reader hears the time when they get to it, not every second.
  return elapsed.live ? <span title="Running: time so far">{elapsed.text}</span> : <>{elapsed.text}</>;
}
