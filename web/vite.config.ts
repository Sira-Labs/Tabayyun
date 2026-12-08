import { createHash } from "node:crypto";
import { readFileSync, readdirSync } from "node:fs";
import { join, relative, resolve, sep } from "node:path";
import { build, defineConfig, type Plugin, type ResolvedConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

const API = {
  "/api": "http://localhost:8000",
  "/healthz": "http://localhost:8000",
};

/** Every file under `dir`, as sorted paths relative to it. */
function filesIn(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true, recursive: true })
    .filter((entry) => entry.isFile())
    .map((entry) => relative(dir, join(entry.parentPath, entry.name)).split(sep).join("/"))
    .sort();
}

// What the image adds to /srv or the worker must not hold: the worker itself, and
// /version.json (written by web/Dockerfile after the build; the release workflow reads it).
const NOT_PRECACHED = new Set(["sw.js", "version.json"]);

/** Builds `src/sw.ts` to `/sw.js` (a stable name: browsers look for updates under it) once the
 * app is written, with the list of built files and a build id injected (spec 045, ADR-0024).
 * The id is a hash over the names and contents of those files, so it changes exactly when
 * the shell does. */
function serviceWorker(): Plugin {
  let config: ResolvedConfig;
  return {
    name: "tabayyun-service-worker",
    apply: "build",
    configResolved(resolved) {
      config = resolved;
    },
    async closeBundle() {
      const outDir = resolve(config.root, config.build.outDir);
      const files = filesIn(outDir).filter((file) => !NOT_PRECACHED.has(file));
      const hash = createHash("sha256");
      for (const file of files) hash.update(file).update("\0").update(readFileSync(join(outDir, file))).update("\0");
      await build({
        configFile: false,
        root: config.root,
        publicDir: false,
        logLevel: "warn",
        define: {
          __PRECACHE__: JSON.stringify(files.map((file) => `/${file}`)),
          __BUILD_ID__: JSON.stringify(hash.digest("hex").slice(0, 16)),
        },
        build: {
          outDir,
          emptyOutDir: false,
          sourcemap: false,
          target: "es2022",
          lib: { entry: resolve(config.root, "src/sw.ts"), formats: ["iife"], name: "sw", fileName: () => "sw.js" },
        },
      });
    },
  };
}

// The SPA is served as static files; the API lives on the same origin under /api and
// /healthz. In dev, proxy those to the FastAPI process (ADR-0005); `vite preview` does the
// same, so that the production build (and its service worker) can be checked locally.
export default defineConfig({
  plugins: [react(), tailwindcss(), serviceWorker()],
  server: {
    port: 5173,
    proxy: API,
  },
  preview: {
    port: 4173,
    proxy: API,
  },
  build: {
    sourcemap: false,
    target: "es2022",
  },
});
