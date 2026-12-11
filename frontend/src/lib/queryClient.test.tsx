// @vitest-environment jsdom
import { QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it } from "vitest";
import { ApiError } from "./api";
import { createQueryClient } from "./queryClient";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

/** Prefetches a query that fails with `error` (as the first load does), then mounts its page. */
async function prefetchThenMount(error: ApiError): Promise<{ calls: number; shown: string }> {
  const client = createQueryClient();
  let calls = 0;
  const options = {
    queryKey: ["admin-api", "/runs/run_unknown"],
    queryFn: async () => {
      calls += 1;
      throw error;
    },
  };
  await client.prefetchQuery(options);
  expect(calls).toBe(1);
  let shown = "";
  function Page() {
    const query = useQuery(options);
    shown = query.error ? query.error.message : query.isPending ? "pending" : "data";
    return null;
  }
  const host = document.createElement("div");
  const root = createRoot(host);
  await act(async () => {
    root.render(
      <QueryClientProvider client={client}>
        <Page />
      </QueryClientProvider>,
    );
  });
  await act(async () => {
    await new Promise((r) => setTimeout(r, 20));
  });
  root.unmount();
  client.clear();
  return { calls, shown };
}

describe("createQueryClient", () => {
  it("doesn't ask again on mount for what the first load was refused (404: one read, not two)", async () => {
    const result = await prefetchThenMount(new ApiError(404, "Not found", "not_found"));
    expect(result).toEqual({ calls: 1, shown: "Not found" });
  });

  it("still tries again on mount after a network failure, a server error or a proxy's 404", async () => {
    expect((await prefetchThenMount(new ApiError(0, "Can't reach Act-CI"))).calls).toBe(2);
    // Not Act-CI's own answer (no error code): a proxy's plain-text 404 while Act-CI restarts.
    expect((await prefetchThenMount(new ApiError(404, "Request failed (404)", null))).calls).toBe(2);
  });
});
