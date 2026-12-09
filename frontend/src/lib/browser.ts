// The few browser APIs the app uses to leave the page or remember things per tab, in one place
// so tests can replace them (jsdom can't reload or navigate).

export const browser = {
  /** This tab's sessionStorage, or null when the browser refuses it (private modes, policies). */
  sessionStorage(): Storage | null {
    try {
      return window.sessionStorage;
    } catch {
      return null;
    }
  },

  reload(): void {
    window.location.reload();
  },

  assign(href: string): void {
    window.location.assign(href);
  },

  /**
   * Load an app URL as a whole new page. When the address bar already shows it (Back, Forward,
   * or a navigation that finished), reload, so no duplicate history entry is added.
   */
  fullLoad(href: string): void {
    const { pathname, search, hash } = window.location;
    if (pathname + search + hash === href) window.location.reload();
    else window.location.assign(href);
  },
};
