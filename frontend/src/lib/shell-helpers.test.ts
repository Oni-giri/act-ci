// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ACCESS_REFUSED, appBlock, blockApp, LOGIN_REQUIRED, noteSignedIn, noteSignedOut, requestTicket, resetAppBlock } from "./auth";
import { activeNav, activeRepo, NAV, repoRunsHref } from "./nav";
import { dialogOpen, isSearchChord, isSearchSlash, isTypingTarget } from "./shortcuts";
import { isDark, setTheme, themeChoice, THEME_KEY } from "./theme";
import { holdToast, MAX_TOASTS, resetToasts, toast, TOAST_MS, toastItems } from "./toasts";

describe("nav", () => {
  it("lists the server pages' items in their order", () => {
    expect(NAV.map((n) => n.label)).toEqual([
      "Runs",
      "Needs you",
      "Repositories",
      "Impact",
      "API tokens",
      "GitHub",
      "Activity log",
      "Backup",
    ]);
  });

  it("finds the active item and repo from the address, as base.html does", () => {
    expect(activeNav("/runs", "")).toBe("runs");
    expect(activeNav("/runs", "?status=attention")).toBe("attention");
    expect(activeNav("/runs", "?status=failed&repo=api")).toBe("runs");
    expect(activeNav("/runs/run_1", "")).toBe("runs");
    expect(activeNav("/repos/3/limits", "")).toBe("repos");
    expect(activeNav("/activity", "?limit=50")).toBe("activity");
    expect(activeNav("/", "")).toBeNull();
    expect(activeNav("/nowhere", "")).toBeNull();
    expect(activeRepo("/runs", "?repo=web%20app")).toBe("web app");
    expect(activeRepo("/runs/run_1", "?repo=api")).toBeNull();
    expect(repoRunsHref("a&b c")).toBe("/runs?repo=a%26b%20c");
  });
});

describe("shortcuts", () => {
  const press = (init: KeyboardEventInit, target: EventTarget) => {
    const event = new KeyboardEvent("keydown", { bubbles: true, cancelable: true, ...init });
    Object.defineProperty(event, "target", { value: target });
    return event;
  };

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("knows where keys are text", () => {
    const text = document.createElement("input");
    const box = Object.assign(document.createElement("input"), { type: "checkbox" });
    const area = document.createElement("textarea");
    const editable = document.createElement("div");
    editable.setAttribute("contenteditable", "true");
    const inner = document.createElement("span");
    editable.append(inner);
    document.body.append(text, box, area, editable);
    expect([text, box, area, inner, document.body].map(isTypingTarget)).toEqual([true, false, true, true, false]);
  });

  it("/ opens search only outside text and dialogs, without modifiers", () => {
    const input = document.createElement("input");
    document.body.append(input);
    expect(isSearchSlash(press({ key: "/" }, document.body))).toBe(true);
    expect(isSearchSlash(press({ key: "/" }, input))).toBe(false);
    expect(isSearchSlash(press({ key: "/", ctrlKey: true }, document.body))).toBe(false);
    const dialog = document.createElement("div");
    dialog.setAttribute("aria-modal", "true");
    document.body.append(dialog);
    expect(dialogOpen()).toBe(true);
    expect(isSearchSlash(press({ key: "/" }, document.body))).toBe(false);
  });

  it("Ctrl+K in a text field on a Mac stays the system's delete-to-end-of-line", () => {
    const input = document.createElement("input");
    document.body.append(input);
    expect(isSearchChord(press({ key: "k", ctrlKey: true }, input), true)).toBe(false);
    expect(isSearchChord(press({ key: "k", metaKey: true }, input), true)).toBe(true);
    expect(isSearchChord(press({ key: "k", ctrlKey: true }, document.body), true)).toBe(true);
    expect(isSearchChord(press({ key: "k", ctrlKey: true }, input), false)).toBe(true);
  });

  it("Cmd/Ctrl+K, not with Shift or Alt", () => {
    expect(isSearchChord(press({ key: "k", metaKey: true }, document.body))).toBe(true);
    expect(isSearchChord(press({ key: "K", ctrlKey: true }, document.body))).toBe(true);
    expect(isSearchChord(press({ key: "k", ctrlKey: true, shiftKey: true }, document.body))).toBe(false);
    expect(isSearchChord(press({ key: "k" }, document.body))).toBe(false);
  });
});

describe("theme", () => {
  beforeEach(() => {
    document.documentElement.setAttribute("data-theme", "auto");
    localStorage.clear();
  });

  it("applies and saves a choice under om-theme", () => {
    setTheme("dark");
    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(localStorage.getItem(THEME_KEY)).toBe("dark");
    expect(themeChoice()).toBe("dark");
    expect(isDark()).toBe(true);
    setTheme("light");
    expect(isDark()).toBe(false);
  });

  it("still applies when the browser refuses to save it", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("QuotaExceeded");
    });
    setTheme("dark");
    expect(document.documentElement.dataset.theme).toBe("dark");
    vi.restoreAllMocks();
  });

  it("treats anything unknown as auto, which follows the system", () => {
    document.documentElement.setAttribute("data-theme", "purple");
    expect(themeChoice()).toBe("auto");
    vi.stubGlobal("matchMedia", (q: string) => ({ matches: q.includes("dark"), addEventListener() {} }));
    expect(isDark()).toBe(true);
    vi.unstubAllGlobals();
  });
});

describe("toasts", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    resetToasts();
  });
  afterEach(() => {
    resetToasts();
    vi.useRealTimers();
  });

  it("a success goes after 5 s, unless held; errors and pending stay", () => {
    const ok = toast.success("Saved");
    toast.error("Failed");
    toast.pending("Working");
    holdToast(ok.id, true);
    vi.advanceTimersByTime(TOAST_MS * 2);
    expect(toastItems().map((t) => t.message)).toEqual(["Saved", "Failed", "Working"]);
    holdToast(ok.id, false);
    vi.advanceTimersByTime(TOAST_MS);
    expect(toastItems().map((t) => t.message)).toEqual(["Failed", "Working"]);
  });

  it("a pending message becomes its outcome in place", () => {
    const t = toast.pending("Clearing old logs…");
    t.success("Cleared 12 MB", { action: { label: "Open", href: "/runs" } });
    expect(toastItems()).toEqual([{ id: t.id, kind: "success", message: "Cleared 12 MB", action: { label: "Open", href: "/runs" } }]);
    vi.advanceTimersByTime(TOAST_MS * 10); // it has an action: it stays until dismissed
    expect(toastItems().map((it) => it.id)).toEqual([t.id]);
    const u = toast.pending("Saving…");
    u.success("Saved");
    vi.advanceTimersByTime(TOAST_MS);
    expect(toastItems().map((it) => it.id)).toEqual([t.id]);
  });

  it("keeps at most three, dropping the oldest", () => {
    for (const n of [1, 2, 3, 4]) toast.error(`E${n}`);
    expect(toastItems().map((t) => t.message)).toEqual(["E2", "E3", "E4"]);
    expect(toastItems()).toHaveLength(MAX_TOASTS);
  });
});

describe("auth", () => {
  afterEach(() => resetAppBlock());

  it("access refused replaces sign in again, never the other way round", () => {
    blockApp({ code: LOGIN_REQUIRED, message: "Admin login required" });
    blockApp({ code: ACCESS_REFUSED, message: "Set a password first." });
    expect(appBlock()).toEqual({ code: ACCESS_REFUSED, message: "Set a password first." });
    blockApp({ code: LOGIN_REQUIRED, message: "Admin login required" });
    expect(appBlock()?.code).toBe(ACCESS_REFUSED);
  });

  it("a 401 sent before a success changes nothing; one sent after does", () => {
    const old = requestTicket();
    const newer = requestTicket();
    noteSignedIn(newer);
    noteSignedOut(old);
    expect(appBlock()).toBeNull();
    const later = requestTicket();
    noteSignedOut(later);
    blockApp({ code: LOGIN_REQUIRED, message: "x" }, later);
    expect(appBlock()?.code).toBe(LOGIN_REQUIRED);
  });
});
