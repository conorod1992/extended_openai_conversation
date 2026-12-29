import assert from "node:assert/strict";
import {execFileSync} from "node:child_process";
import {createHash} from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import {gunzipSync} from "node:zlib";
import {fileURLToPath} from "node:url";

const COMPONENT = fileURLToPath(new URL(
  "../custom_components/extended_openai_conversation_responses/", import.meta.url,
));
const FRONTEND = path.join(COMPONENT, "frontend");
const DIST = path.join(FRONTEND, "dist");
const manifest = JSON.parse(fs.readFileSync(path.join(DIST, "manifest.json"), "utf8"));

function entryByName(name) {
  return Object.values(manifest).find((entry) => entry.isEntry === true && entry.name === name);
}

function manifestSource(suffix) {
  return Object.entries(manifest).find(([source]) => source.endsWith(suffix));
}

function assertOutputExists(file) {
  assert.equal(typeof file, "string");
  assert.match(file, /^assets\/[A-Za-z0-9._-]+$/);
  const local = path.join(DIST, file);
  assert.ok(fs.statSync(local).isFile(), `missing built asset ${file}`);
  const root = fs.realpathSync(path.join(DIST, "assets"));
  assert.equal(path.dirname(fs.realpathSync(local)), root, `asset escapes its directory ${file}`);
}

test("production manifest exposes one hashed management entry and lazy route chunks", () => {
  const management = entryByName("management");
  assert.ok(management, "production Management entry is required");
  assert.match(management.file, /^assets\/management-[A-Za-z0-9_-]+\.js$/);
  assertOutputExists(management.file);

  assert.equal(entryByName("debug"), undefined, "Request Debug must not become a duplicate public entry");

  const [, debugPanel] = manifestSource("/debug-panel.js") || [];
  assert.ok(debugPanel, "Request Debug chunk must be present in the production graph");
  assert.equal(debugPanel.isDynamicEntry, true);
  assert.match(debugPanel.file, /^assets\/debug-panel-[A-Za-z0-9_-]+\.js$/);
  assertOutputExists(debugPanel.file);

  for (const source of management.dynamicImports || []) {
    assert.ok(manifest[source], `missing lazy manifest entry for ${source}`);
    assertOutputExists(manifest[source].file);
  }
});

test("every manifest import and emitted file resolves", () => {
  for (const [source, entry] of Object.entries(manifest)) {
    assertOutputExists(entry.file);
    for (const file of [...(entry.css || []), ...(entry.assets || [])]) assertOutputExists(file);
    for (const dependency of [...(entry.imports || []), ...(entry.dynamicImports || [])]) {
      assert.ok(manifest[dependency], `${source} references missing manifest dependency ${dependency}`);
      assertOutputExists(manifest[dependency].file);
    }
  }
});


test("open 7.0.0 editors can still import their original re-export modules", () => {
  // Preserve the exact bytes of the published hashed URLs. They are only
  // for documents with the 7.0.0 route already loaded, never the new graph.
  const graph = new Set(Object.values(manifest).map(entry => entry.file));
  for (const [file, digest] of Object.entries({
    "agent-config-tools-base---DqoxPC.js": "cce6ef6fe7c958c3cf621580ec3db977135048b29cf8d1aaa9cdea8e6a6387de",
    "tool-yaml-editor-adapter-tDggORW8.js": "e18ecaf47aa3fcfa5d9676c8065690d0c2326897cf1d6d0519c796915a5a5d8d",
    "management-temporary-memory-BwrpW7Yh.js": "8f89c37ef5e10b1233caa0bc8c3af20e97f05260abd56e9ed2acc1f8efb4c108",
  })) {
    assert.ok(!graph.has(`assets/${file}`));
    const bytes = fs.readFileSync(path.join(DIST, "assets", file));
    assert.equal(createHash("sha256").update(bytes).digest("hex"), digest, file);
  }
});

test("every served JavaScript and stylesheet has a matching compressed asset", () => {
  const assets = path.join(DIST, "assets");
  const files = fs.readdirSync(assets);
  for (const file of files) {
    if (file.endsWith(".gz")) {
      assert.ok(files.includes(file.slice(0, -3)), `orphaned gzip asset ${file}`);
    } else if (/\.(?:js|css)$/.test(file)) {
      const source = fs.readFileSync(path.join(assets, file));
      assert.ok(source.byteLength > 0, `empty built asset ${file}`);
      assert.deepEqual(gunzipSync(fs.readFileSync(path.join(assets, `${file}.gz`))), source,
        `gzip content does not match ${file}`);
    }
  }
});

test("shipped bootstrap gives upgrade guidance before requesting panel code", () => {
  const entry = entryByName("management");
  assert.deepEqual(entry.imports || [], []);
  assert.equal(entry.dynamicImports.length, 1);
  const code = fs.readFileSync(path.join(DIST, entry.file), "utf8");
  // Include generated helpers in the check for syntax rejected by Chrome 67.
  assert.doesNotMatch(code, /\?\.|\?\?|\|\|=|&&=|catch\s*\{/);
  const url = "data:text/javascript;base64," + Buffer.from(code).toString("base64");
  // A data URL cannot resolve the relative panel import. With modern APIs
  // this also exercises a rejected import and its distinct recovery message.
  for (const legacy of [true, false]) {
    const output = execFileSync(process.execPath, ["--input-type=module", "-e", `
      globalThis.HTMLElement = class {
        attachShadow() {return {appendChild(node) { console.log(node.textContent); }};}
      };
      globalThis.Element = class {replaceChildren() {}};
      globalThis.document = {createElement: () => ({style:{}, setAttribute() {}})};
      globalThis.customElements = {
        get() {},
        define(name, Panel) {
          if (name === "extended-openai-management-panel") new Panel().connectedCallback();
        }
      };
      if (${legacy}) Object.hasOwn = undefined;
      await import("${url}");
    `], {encoding: "utf8"});
    assert.match(output, legacy ? /Update your browser or Android System WebView/ : /panel could not load/);
  }
});
