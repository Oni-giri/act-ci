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

  /** This page's address within the site, for links back to it. */
  here(): string {
    return window.location.pathname + window.location.search + window.location.hash;
  },

  reload(): void {
    window.location.reload();
  },

  assign(href: string): void {
    window.location.assign(href);
  },

  /** Loads a URL in place of the current history entry. */
  replace(href: string): void {
    window.location.replace(href);
  },
};
