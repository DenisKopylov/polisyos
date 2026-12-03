import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { sentryVitePlugin } from "@sentry/vite-plugin";
import tailwindcss from "@tailwindcss/vite";
import path from "node:path";
import { visualizer } from "rollup-plugin-visualizer";
import { VitePWA } from "vite-plugin-pwa";

const runtimeApiTarget = process.env.RUNTIME_API_URL ?? "http://127.0.0.1:8000";
const analyzeBundle = process.env.ANALYZE_BUNDLE === "true";
const sentryAuthToken = process.env.SENTRY_AUTH_TOKEN?.trim();
const sentryOrg = process.env.SENTRY_ORG?.trim();
const sentryProject = process.env.SENTRY_PROJECT?.trim();
const sentryRelease = process.env.VITE_SENTRY_RELEASE?.trim();
const buildRoot = path.resolve(
  __dirname,
  "../../_build/apps/runtime-dashboard",
);
const distDir = path.resolve(buildRoot, "dist");
const shouldUploadSourcemaps = Boolean(
  sentryAuthToken && sentryOrg && sentryProject && sentryRelease,
);

export default defineConfig({
  cacheDir: path.resolve(__dirname, "../../_cache/apps/runtime-dashboard/vite"),
  plugins: [
    react(),
    tailwindcss(),
    VitePWA({
      devOptions: {
        enabled: false,
      },
      filename: "sw.js",
      manifest: {
        name: "PolicyOS",
        short_name: "PolicyOS",
        background_color: "#fbf8f2",
        theme_color: "#fbf8f2",
        icons: [
          {
            src: "/atlas/logo-mark.svg",
            sizes: "any",
            type: "image/svg+xml",
          },
        ],
      },
      injectManifest: {
        globPatterns: ["**/*.{css,js,html,woff2,png,svg}"],
        maximumFileSizeToCacheInBytes: 3 * 1024 * 1024,
      },
      registerType: "autoUpdate",
      srcDir: "src",
      strategies: "injectManifest",
    }),
    analyzeBundle
      ? visualizer({
          filename: path.resolve(distDir, "bundle-analysis.html"),
          gzipSize: true,
          open: false,
        })
      : null,
    shouldUploadSourcemaps
      ? sentryVitePlugin({
          authToken: sentryAuthToken,
          org: sentryOrg,
          project: sentryProject,
          release: {
            name: sentryRelease,
          },
          sourcemaps: {
            assets: `${distDir}/**`,
          },
        })
      : null,
  ].filter(Boolean),
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  build: {
    emptyOutDir: true,
    manifest: true,
    outDir: distDir,
    sourcemap: "hidden",
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes("node_modules/scheduler/")) {
            return "vendor-scheduler";
          }
          if (
            id.includes("node_modules/react-dom") ||
            id.includes("node_modules/react/")
          ) {
            return "vendor-react";
          }
          if (
            id.includes("node_modules/react-hook-form") ||
            id.includes("node_modules/@hookform/")
          ) {
            return "vendor-forms";
          }
          if (id.includes("node_modules/zod")) {
            return "vendor-schema";
          }
          if (id.includes("node_modules/recharts")) {
            return "vendor-recharts";
          }
          if (id.includes("node_modules/react-router")) {
            return "vendor-router";
          }
          if (id.includes("node_modules/@tanstack/react-query")) {
            return "vendor-query";
          }
          if (id.includes("node_modules")) {
            return "vendor";
          }
          return undefined;
        },
      },
    },
  },
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      "/api/v1": {
        target: runtimeApiTarget,
        changeOrigin: true,
      },
      "/health": {
        target: runtimeApiTarget,
        changeOrigin: true,
        bypass(request) {
          const accept = request.headers.accept;
          const pathname = new URL(
            request.url ?? "/",
            "http://runtime-dashboard.local",
          ).pathname;
          const requestsHtml =
            typeof accept === "string" &&
            accept
              .split(",")
              .some(
                (mediaType) =>
                  mediaType.trim().split(";")[0]?.toLowerCase() === "text/html",
              );

          if (
            request.method === "GET" &&
            pathname === "/health" &&
            requestsHtml
          ) {
            return "/index.html";
          }
        },
      },
      "/ready": {
        target: runtimeApiTarget,
        changeOrigin: true,
      },
    },
  },
});
