// The first load in Firefox and WebKit (ACT-51). Their fetch() never reuses a
// <link rel="preload" as="fetch">, so index.html gives them this script instead (src/act_ci/spa.py):
// it starts the page's first /admin/api reads while the app's code is still loading, and the
// app's first request for each URL takes its response (lib/earlyReads.ts) instead of sending its
// own. Chromium gets the preload links and never loads this file.
//
// A classic async script (WebKit runs an async module script only once the page is parsed): its
// own entry, built to one small file with no imports or exports (scripts/postbuild.mjs checks).
// The request is exactly the app's (lib/api.ts send); src/early.test.ts checks they agree.

import { startEarlyReads } from "./earlyStart";

startEarlyReads(document, window as unknown as Record<string, unknown>, fetch.bind(window));
