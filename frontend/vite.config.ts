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
      name: "compatible-management-bootstrap",
      enforce: "post",
      renderChunk: {
        order: "post",
        async handler(code, chunk) {
          if (!chunk.isEntry) return;
          // Lower the final entry including Vite's generated preload helper.
          return transformWithOxc(code, chunk.fileName, {target: "chrome67"});
        },
      },
    },
  ],
  build: {
    modulePreload: false,
    rolldownOptions: {
      input: {
        management: `${productionFrontend}/management-bootstrap.js`,
      },
      output: {
        // Prevent the final compressor from reintroducing optional chaining.
        minify: {compress: {target: "chrome67"}},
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
