import {createHash} from "node:crypto";
import {readdirSync, readFileSync, writeFileSync} from "node:fs";
import {gzipSync} from "node:zlib";

const assets = new URL("../custom_components/extended_openai_conversation_responses/frontend/dist/assets/", import.meta.url);
const names = readdirSync(assets).filter(name => /\.(?:js|css)$/.test(name)).sort();
for (const name of names) {
  const compressed = gzipSync(readFileSync(new URL(name, assets)), {level: 9});
  // Gzip's OS header must be identical on the CI and developer hosts.
  compressed[9] = 255;
  writeFileSync(new URL(`${name}.gz`, assets), compressed);
}

// Include lazy chunks that Vite does not list individually in its manifest.
// A partial replacement must fail before any URL is registered.
const digest = createHash("sha256");
digest.update(readFileSync(new URL("../manifest.json", assets)));
for (const name of names) {
  digest.update(name + "\0");
  for (const suffix of ["", ".gz"]) {
    digest.update(createHash("sha256").update(readFileSync(new URL(name + suffix, assets))).digest());
  }
}
writeFileSync(new URL("../bundle.sha256", assets), [digest.digest("hex"), ...names, ""].join("\n"));
