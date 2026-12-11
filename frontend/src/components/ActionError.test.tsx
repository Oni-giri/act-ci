// @vitest-environment jsdom
import { QueryClientProvider, useMutation } from "@tanstack/react-query";
import { act, useState } from "react";
import { createRoot, type Root } from "react-dom/client";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, apiRequest } from "../lib/api";
import { browser } from "../lib/browser";
import { createQueryClient } from "../lib/queryClient";
import { ActionError } from "./ActionError";
import { RouteError } from "./RouteError";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let root: Root | null = null;
let container: HTMLElement | null = null;

async function render(ui: React.ReactNode): Promise<HTMLElement> {
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () => root!.render(ui));
  return container;
}

let reload: ReturnType<typeof vi.fn<() => void>>;

beforeEach(() => {
  window.sessionStorage.clear();
  reload = vi.fn<() => void>();
  vi.spyOn(browser, "reload").mockImplementation(reload);
  window.history.replaceState(null, "", "/repos?edit=3");
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  root = null;
  container = null;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("ActionError", () => {
  it("renders nothing without an error", async () => {
    const view = await render(<ActionError error={null} />);
    expect(view.innerHTML).toBe("");
  });

  it("shows other errors as text, never as HTML", async () => {
    const view = await render(<ActionError error={new ApiError(422, "<b>Name</b> is taken", "invalid_request")} />);
    const alert = view.querySelector("[role=alert]")!;
    expect(alert.textContent).toContain("<b>Name</b> is taken");
    expect(alert.querySelector("b")).toBeNull();
  });

  it("offers 'Sign in again' as a link to this page, opened only when clicked", async () => {
    const view = await render(<ActionError error={new ApiError(0, "Your login has expired, so this wasn't saved.", "login_redirect")} />);
    const alert = view.querySelector("[role=alert]")!;
    expect(alert.textContent).toContain("wasn't saved");
    const link = alert.querySelector("a")!;
    expect(link.textContent).toBe("Sign in again");
    expect(link.getAttribute("href")).toBe("/repos?edit=3");
    expect(link.getAttribute("target")).toBeNull(); // same tab; middle-click still opens a new one
    expect(reload).not.toHaveBeenCalled();
  });

  it("for Act-CI's own 401, links to its login page in a new tab, returning here", async () => {
    const view = await render(<ActionError error={new ApiError(401, "Admin login required", "login_required")} />);
    const alert = view.querySelector("[role=alert]")!;
    expect(alert.textContent).toContain("Your login has ended, so this wasn't saved.");
    const link = alert.querySelector("a")!;
    expect(link.textContent).toBe("Sign in again");
    expect(link.getAttribute("href")).toBe("/login?next=%2Frepos%3Fedit%3D3");
    expect(link.getAttribute("target")).toBe("_blank");
    expect(link.getAttribute("rel")).toBe("noopener");
  });
});

describe("a form whose action hits a login redirect", () => {
  it("keeps the page and what was typed, and shows the error inline", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => ({ type: "opaqueredirect", headers: new Headers(), ok: false, status: 0 }) as Response));
    function Form() {
      const [name, setName] = useState("");
      const save = useMutation({ mutationFn: (body: { name: string }) => apiRequest("/repos", { method: "POST", body }) });
      return (
        <form
          onSubmit={(e) => {
            e.preventDefault();
            save.mutate({ name });
          }}
        >
          <h1>Repositories</h1>
          <input aria-label="Name" value={name} onChange={(e) => setName(e.target.value)} />
          <button type="submit">Save</button>
          <ActionError error={save.error} />
        </form>
      );
    }
    const router = createMemoryRouter([{ id: "root", path: "/", Component: Form, ErrorBoundary: RouteError }]);
    const view = await render(
      <QueryClientProvider client={createQueryClient()}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    const input = view.querySelector("input")!;
    await act(async () => {
      const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
      setValue.call(input, "my-repo");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => view.querySelector("form")!.requestSubmit());
    await vi.waitFor(() => expect(view.querySelector("[role=alert] a")?.textContent).toBe("Sign in again"));
    expect(view.querySelector("h1")?.textContent).toBe("Repositories"); // not the full-page error
    expect(view.querySelector("input")!.value).toBe("my-repo");
    expect(reload).not.toHaveBeenCalled();
  });
});
