import {defineConfig} from "vite";
import {managementCoreChunk, parallelStaticImports} from "./parallel-imports.ts";

const productionFrontend =
  "../custom_components/extended_openai_conversation_responses/frontend";

export default defineConfig({
  // HA serves this directory below its integration URL, not at the site root.
  base: "./",
  plugins: [parallelStaticImports],
  build: {
    modulePreload: false,
    rolldownOptions: {
      input: {
        management: `${productionFrontend}/management-panel.js`,
      },
      output: {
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
    target: "es2022",
    minify: "oxc",
    sourcemap: false,
  },
});
