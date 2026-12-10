/// <reference types="vitest/config" />
import react from "@vitejs/plugin-react";
import { defineConfig, type ProxyOptions } from "vite";

// FastAPI, for example started with `scripts/dev_server.py`.
const backend = process.env.ACT_CI_DEV_BACKEND ?? "http://127.0.0.1:8755";

// Headers that make Act-CI treat a request as coming through a proxy. AdminAccess refuses such
// requests when no password is set, so the dev proxy never sends them.
const FORWARDING_HEADERS = [
  "forwarded",
  "via",
  "x-forwarded-for",
  "x-forwarded-host",
  "x-forwarded-proto",
  "x-forwarded-port",
  "x-forwarded-server",
  "x-real-ip",
];

// Keep the browser's Host header (changeOrigin: false) so the origin and CSRF checks see the
// same host as the browser's Origin, and add no forwarding headers. No check is turned off.
const toBackend: ProxyOptions = {
  target: backend,
  changeOrigin: false,
  xfwd: false,
  ws: false,
  configure(proxy) {
    proxy.on("proxyReq", (proxyReq) => {
      for (const name of FORWARDING_HEADERS) proxyReq.removeHeader(name);
    });
  },
};

// Page modules (src/pages/), each loaded on demand. Everything else loads first.
const PAGES = /[\\/]src[\\/]pages[\\/]/;
const REACT = /[\\/]node_modules[\\/](react|react-dom|scheduler)[\\/]/;

export default defineConfig(({ command }) => ({
  // Built files are served by FastAPI under /ui-assets/app/. The dev server serves from /.
  base: command === "build" ? "/ui-assets/app/" : "/",
  plugins: [react()],
  build: {
    outDir: "dist",
    assetsDir: "assets",
    emptyOutDir: true,
    sourcemap: false,
    target: "es2022",
    manifest: true,
    // Every supported browser has modulepreload; the polyfill would only add bytes.
    modulePreload: { polyfill: false },
    rolldownOptions: {
      output: {
        codeSplitting: {
          // The first load's code in three chunks of similar size (ACT-51): React; the other
          // libraries; the app's shell and the parts pages share. The browser compiles each on its
          // own thread while they download, so three parse in about a third of the time of one,
          // while a file per library would make more requests than the browser sends at once.
          // Each page module (src/pages/) gets its own chunk, plus the chunk its family shares.
          groups: [
            { name: "react", test: REACT, priority: 3 },
            { name: "libs", test: /[\\/]node_modules[\\/]/, priority: 2 },
            { name: "app", test: (id: string) => !PAGES.test(id), priority: 1 },
          ],
        },
      },
    },
  },
  server: {
    host: "localhost",
    port: 5173,
    strictPort: true,
    proxy: {
      "/admin/api": toBackend,
      "/api": toBackend,
      "/mcp": toBackend,
      "/healthz": toBackend,
      "/login": toBackend,
      "/logout": toBackend,
      // Omakase CSS, fonts and icons come from FastAPI. The app's own files come from Vite.
      "^/ui-assets/(?!app/)": toBackend,
      // Downloads stay real links and forms.
      "^/runs/[^/]+/artifacts/": toBackend,
      "^/backup/download$": toBackend,
    },
  },
  test: {
    environment: "node",
    include: ["src/**/*.test.{ts,tsx}", "scripts/**/*.test.mjs"],
  },
}));
