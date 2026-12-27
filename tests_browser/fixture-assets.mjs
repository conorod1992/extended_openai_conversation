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


// An emitted dependency can share a name with a separate lazy entry. Walk
// the parent’s actual static imports so the test interrupts the right file.
export function frontendDependency(file, dependency) {
  if (!shipped) return frontendAsset(dependency + ".js");
  frontendAsset(file);
  const parent = manifest[".." + root + file];
  const matches = (parent.imports || []).map(key => manifest[key]).filter(item => item.name === dependency);
  if (matches.length !== 1) throw new Error("Missing or ambiguous dependency " + dependency + " of " + file);
  return root + "dist/" + matches[0].file;
}
