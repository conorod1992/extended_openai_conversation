import {defineConfig, transformWithOxc} from "vite";
import {managementCoreChunk, parallelStaticImports} from "./parallel-imports.ts";

const productionFrontend =
  "../custom_components/extended_openai_conversation_responses/frontend";

export default defineConfig({
  // HA serves this directory below its integration URL, not at the site root.
  base: "./",
  plugins: [
    parallelStaticImports,
    {
      name: "compatible-management-loader",
      enforce: "post",
      renderChunk: {
        order: "post",
        async handler(code, chunk) {
          if (!chunk.isEntry) return;
          // Lower the final entry before its browser capability check.
          return transformWithOxc(code, chunk.fileName, {target: "chrome67"});
        },
      },
    },
  ],
  build: {
    modulePreload: false,
    // HA loads this ES module directly. Library mode avoids wrapping every
    // lazy import in an empty HTML preload task.
    lib: {entry: {management: `${productionFrontend}/management-loader.js`}, formats: ["es"]},
    rolldownOptions: {
      preserveEntrySignatures: false,
      output: {
        // Prevent the final compressor from reintroducing optional chaining.
        minify: {compress: {target: "chrome67"}},
        assetFileNames: "assets/[name]-[hash][extname]",
        entryFileNames: "assets/[name]-[hash].js",
        chunkFileNames: "assets/[name]-[hash].js",
        codeSplitting: {
          groups: [{name: managementCoreChunk, includeDependenciesRecursively: false}],
        },
      },
    },
    outDir: `${productionFrontend}/dist`,
    emptyOutDir: true,
    manifest: "manifest.json",
    target: ["chrome93", "firefox98", "safari15.4"],
    minify: "oxc",
    sourcemap: false,
  },
});
