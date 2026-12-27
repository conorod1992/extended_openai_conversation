import {readFileSync} from "node:fs";

// The fixture uses Vite's output when SHIPPED_BUNDLE is set. Match the exact
// entry so a similarly named helper chunk cannot satisfy a hold or assertion.
export const shipped = process.env.SHIPPED_BUNDLE === "1";
const root = "/custom_components/extended_openai_conversation_responses/frontend/";
let manifest;
export function frontendAsset(file, bundled = false) {
  if (!shipped && !bundled) return root + file;
  manifest ??= JSON.parse(readFileSync(new URL(".." + root + "dist/manifest.json", import.meta.url), "utf8"));
  const asset = manifest[".." + root + file]?.file;
  if (!asset) throw new Error("Missing packaged frontend entry for " + file);
  return root + "dist/" + asset;
}
