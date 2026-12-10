// @vitest-environment jsdom
// The shared action hook: nothing it's given or answered stays in any cache or browser storage,
// one run at a time, the cache updated before it resolves, and a refresh whatever the outcome.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAction, type Action } from "./action";
import { shellQuery } from "./data";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const SECRET = "ghp_SECRET_never_kept_0123456789";
const ANSWER_SECRET = "answer-secret-9876";
const LIST_KEY = ["admin-api", "/things"] as const;

interface Body {
  id: number;
  token: string;
}
interface Answer {
  id: number;
  name: string;
  value?: string;
}

let root: Root | null = null;
let container: HTMLElement | null = null;

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  root = null;
  container?.remove();
  container = null;
});

/** Everything kept outside the component: both caches (data, variables, errors) and storage. */
function kept(client: QueryClient): string {
  return JSON.stringify([
    client.getQueryCache().getAll().map((q) => [q.queryKey, q.state]),
    client.getMutationCache().getAll().map((m) => [m.state, m.options]),
    { ...localStorage },
    { ...sessionStorage },
  ]);
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function mount(
  send: (body: Body) => Promise<Answer>,
  onDone?: Parameters<typeof useAction<Body, Answer>>[1],
  refresh: readonly (readonly unknown[])[] = [LIST_KEY],
) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  client.setQueryData(LIST_KEY, { things: [] as Answer[] });
  client.setQueryData(shellQuery.queryKey, { repos: [] } as never);
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const box: { action: Action<Body, Answer> | null } = { action: null };
  function Probe() {
    box.action = useAction(send, onDone, refresh);
    const a = box.action;
    return (
      <p>
        {a.pending ? `pending:${a.running?.id}` : "idle"} {a.error ? `error:${a.error.message}` : ""}
      </p>
    );
  }
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <Probe />
      </QueryClientProvider>,
    ),
  );
  return { client, invalidate, action: () => box.action!, text: () => container!.textContent ?? "" };
}

const refreshed = (invalidate: ReturnType<typeof vi.spyOn>) =>
  invalidate.mock.calls.map((call: unknown[]) => JSON.stringify((call[0] as { queryKey: unknown }).queryKey));

describe("useAction", () => {
  it("keeps the variables and the answer out of every cache, while running, after success and after failure", async () => {
    const answer = deferred<Answer>();
    const { client, action, text } = await mount(() => answer.promise, (result, _v, c) =>
      c.setQueryData(LIST_KEY, { things: [{ id: result.id, name: result.name }] }),
    );
    let running!: Promise<Answer | undefined>;
    await act(async () => {
      running = action().run({ id: 7, token: SECRET });
    });
    expect(text()).toContain("pending:7");
    expect(kept(client)).not.toContain(SECRET);
    await act(async () => answer.resolve({ id: 7, name: "seven", value: ANSWER_SECRET }));
    await expect(running).resolves.toEqual({ id: 7, name: "seven", value: ANSWER_SECRET });
    expect(text()).toContain("idle");
    expect(kept(client)).toContain("seven");
    expect(kept(client)).not.toContain(SECRET);
    expect(kept(client)).not.toContain(ANSWER_SECRET);
    expect(client.getMutationCache().getAll()).toHaveLength(0);
  });

  it("a failure is kept in the component only, with the typed value nowhere in a cache", async () => {
    const send = vi.fn(async () => {
      throw new Error("Credential refused");
    });
    const { client, action, text } = await mount(send);
    const onError = vi.fn();
    let result: Answer | undefined = { id: 0, name: "x" };
    await act(async () => {
      result = await action().run({ id: 1, token: SECRET }, { onError });
    });
    expect(result).toBeUndefined();
    expect(onError).toHaveBeenCalledWith(expect.objectContaining({ message: "Credential refused" }));
    expect(action().error?.message).toBe("Credential refused");
    expect(text()).toContain("error:Credential refused");
    expect(kept(client)).not.toContain(SECRET);
    await act(async () => action().reset());
    expect(action().error).toBeNull();
  });

  it("runs once at a time, even when pressed twice before React re-renders", async () => {
    const answer = deferred<Answer>();
    const send = vi.fn(() => answer.promise);
    const { action } = await mount(send);
    const run = action().run;
    let first!: Promise<Answer | undefined>;
    let second!: Promise<Answer | undefined>;
    await act(async () => {
      first = run({ id: 1, token: "a" });
      second = run({ id: 2, token: "b" });
    });
    await expect(second).resolves.toBeUndefined();
    await act(async () => answer.resolve({ id: 1, name: "one" }));
    await expect(first).resolves.toEqual({ id: 1, name: "one" });
    expect(send).toHaveBeenCalledTimes(1);
    // Free again afterwards.
    send.mockResolvedValueOnce({ id: 3, name: "three" });
    await act(async () => void (await action().run({ id: 3, token: "c" })));
    expect(send).toHaveBeenCalledTimes(2);
  });

  it("updates the cache before resolving, then calls onSuccess, and refreshes the sidebar and its queries", async () => {
    const order: string[] = [];
    const { client, invalidate, action } = await mount(
      async (body) => ({ id: body.id, name: "done" }),
      (result, _v, c) => {
        order.push("onDone");
        c.setQueryData(LIST_KEY, { things: [result] });
      },
    );
    await act(async () => {
      const result = await action().run({ id: 4, token: "t" }, { onSuccess: () => order.push("onSuccess") });
      order.push("resolved");
      expect(result).toEqual({ id: 4, name: "done" });
    });
    expect(order).toEqual(["onDone", "onSuccess", "resolved"]);
    expect(client.getQueryData(LIST_KEY)).toEqual({ things: [{ id: 4, name: "done" }] });
    expect(refreshed(invalidate)).toEqual([JSON.stringify(shellQuery.queryKey), JSON.stringify(LIST_KEY)]);
  });

  it("refreshes after a failure too (it may have changed something)", async () => {
    const { invalidate, action } = await mount(async () => {
      throw new Error("gone");
    });
    await act(async () => void (await action().run({ id: 1, token: "t" })));
    expect(refreshed(invalidate)).toEqual([JSON.stringify(shellQuery.queryKey), JSON.stringify(LIST_KEY)]);
  });

  it("a throwing onDone doesn't turn a done action into a failed one", async () => {
    const { action } = await mount(
      async () => ({ id: 1, name: "ok" }),
      () => {
        throw new Error("cache shape changed");
      },
    );
    const onSuccess = vi.fn();
    let result: Answer | undefined;
    await act(async () => {
      result = await action().run({ id: 1, token: "t" }, { onSuccess });
    });
    expect(result).toEqual({ id: 1, name: "ok" });
    expect(onSuccess).toHaveBeenCalled();
    expect(action().error).toBeNull();
  });

  it("an answer after the page has gone updates the cache, but calls no follow-up (no navigation, no toast)", async () => {
    const answers = [deferred<Answer>(), deferred<Answer>()];
    let call = 0;
    const { client, action } = await mount(() => answers[call++]!.promise, (result, _v, c) =>
      c.setQueryData(LIST_KEY, { things: [result] }),
    );
    const onSuccess = vi.fn();
    const onError = vi.fn();
    let done!: Promise<Answer | undefined>;
    let failed!: Promise<Answer | undefined>;
    await act(async () => {
      done = action().run({ id: 5, token: SECRET }, { onSuccess, onError });
    });
    await act(async () => answers[0]!.resolve({ id: 5, name: "first" }));
    await done;
    expect(onSuccess).toHaveBeenCalledTimes(1);
    await act(async () => {
      failed = action().run({ id: 6, token: SECRET }, { onSuccess, onError });
    });
    await act(async () => root!.unmount());
    root = null;
    await act(async () => answers[1]!.reject(new Error("late")));
    await expect(failed).resolves.toBeUndefined();
    expect(onError).not.toHaveBeenCalled();
    expect(onSuccess).toHaveBeenCalledTimes(1);
    expect(kept(client)).not.toContain(SECRET);
  });

  it("a late success after the page has gone still updates the cache, without calling onSuccess", async () => {
    const answer = deferred<Answer>();
    const { client, action } = await mount(() => answer.promise, (result, _v, c) => c.setQueryData(LIST_KEY, { things: [result] }));
    const onSuccess = vi.fn();
    let running!: Promise<Answer | undefined>;
    await act(async () => {
      running = action().run({ id: 5, token: SECRET }, { onSuccess });
    });
    await act(async () => root!.unmount());
    root = null;
    await act(async () => answer.resolve({ id: 5, name: "late" }));
    await expect(running).resolves.toEqual({ id: 5, name: "late" });
    expect(client.getQueryData(LIST_KEY)).toEqual({ things: [{ id: 5, name: "late" }] });
    expect(onSuccess).not.toHaveBeenCalled();
  });

  it("a follow-up that throws is reported, and neither rejects run nor marks the action failed", async () => {
    const errors = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const { action } = await mount(async () => ({ id: 1, name: "ok" }));
    let result: Answer | undefined;
    await act(async () => {
      result = await action().run({ id: 1, token: "t" }, { onSuccess: () => { throw new Error("toast broke"); } });
    });
    expect(result).toEqual({ id: 1, name: "ok" });
    expect(action().error).toBeNull();
    expect(errors).toHaveBeenCalledWith(expect.objectContaining({ message: "toast broke" }));
    errors.mockRestore();
  });

  it("onStart runs only when the request is sent, and onSettled once it ends, even after the page has gone", async () => {
    const answers = [deferred<Answer>(), deferred<Answer>()];
    let call = 0;
    const { action } = await mount(() => answers[call++]!.promise);
    const log: string[] = [];
    const handlers = (name: string) => ({
      onStart: () => log.push(`${name} start`),
      onSettled: (result: Answer | undefined, error: Error | null) => log.push(`${name} settled ${result?.name ?? "-"} ${error?.message ?? "-"}`),
    });
    let first!: Promise<Answer | undefined>;
    await act(async () => {
      first = action().run({ id: 1, token: "a" }, handlers("one"));
      void action().run({ id: 2, token: "b" }, handlers("skipped")); // one is in progress: nothing at all
    });
    await act(async () => answers[0]!.resolve({ id: 1, name: "done" }));
    await first;
    expect(log).toEqual(["one start", "one settled done -"]);
    let second!: Promise<Answer | undefined>;
    await act(async () => {
      second = action().run({ id: 3, token: "c" }, handlers("two"));
    });
    await act(async () => root!.unmount());
    root = null;
    await act(async () => answers[1]!.reject(new Error("late")));
    await second;
    expect(log).toEqual(["one start", "one settled done -", "two start", "two settled - late"]);
  });

  it("turns a thrown non-Error into an Error for <ActionError> and toasts", async () => {
    const { action } = await mount(() => Promise.reject("plain text"));
    await act(async () => void (await action().run({ id: 1, token: "t" })));
    expect(action().error).toBeInstanceOf(Error);
    expect(action().error?.message).toBe("plain text");
  });
});
