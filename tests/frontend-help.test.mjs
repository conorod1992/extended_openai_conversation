import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

import {
  helpButton,
} from "../custom_components/extended_openai_conversation_responses/frontend/agent-config-help.js";
import {
  HELP_METADATA,
} from "../custom_components/extended_openai_conversation_responses/frontend/agent-config-help-content.js";

const allowedFields = new Set([
  "title",
  "paragraphs",
  "items",
  "example",
  "keywords",
  "href",
]);
const editorSource = (
  await Promise.all([
    "../custom_components/extended_openai_conversation_responses/frontend/agent-config-editor.js",
    "../custom_components/extended_openai_conversation_responses/frontend/agent-config-editor-base.js",
    "../custom_components/extended_openai_conversation_responses/frontend/agent-config-tools-base.js",
  ].map((path) => readFile(new URL(path, import.meta.url), "utf8")))
).join("\n");

const panel = {_e: (value) => String(value)};
assert.ok(Object.keys(HELP_METADATA).length > 0, "help metadata must not be empty");
for (const [key, entry] of Object.entries(HELP_METADATA)) {
  assert.match(key, /^[a-z][a-z0-9_]*$/, `${key} is not a valid help key`);
  assert.equal(typeof entry.title, "string", `${key} needs a title`);
  assert.ok(entry.title.trim(), `${key} has an empty title`);
  assert.ok(
    entry.paragraphs?.length || entry.items?.length,
    `${key} needs explanatory content`,
  );
  assert.deepEqual(
    Object.keys(entry).filter((field) => !allowedFields.has(field)),
    [],
    `${key} has unsupported metadata fields`,
  );
  for (const paragraph of entry.paragraphs || []) {
    assert.equal(typeof paragraph, "string", `${key} has a malformed paragraph`);
    assert.ok(paragraph.trim(), `${key} has an empty paragraph`);
  }
  for (const item of entry.items || []) {
    assert.equal(typeof item.term, "string", `${key} has a malformed item term`);
    assert.equal(typeof item.text, "string", `${key} has malformed item text`);
    assert.ok(item.term.trim() && item.text.trim(), `${key} has an empty help item`);
  }
  if (entry.href) assert.match(entry.href, /^https:\/\//, `${key} has an invalid documentation link`);
  assert.match(helpButton(panel, key), new RegExp("More information about " + entry.title.replace(/[.*+?^$()|[\]\\]/g, "\\$&")));
  assert.ok(editorSource.includes(`"${key}"`), `${key} is not referenced by the UI`);
}

assert.throws(() => helpButton(panel, "missing_help_key"), /Unknown configuration help key/);

const helpCoreSource = await readFile(
  new URL("../custom_components/extended_openai_conversation_responses/frontend/agent-config-help.js", import.meta.url),
  "utf8",
);
assert.match(helpCoreSource, /import\("\.\/agent-config-help-content\.js"\)/);
assert.doesNotMatch(helpCoreSource, /paragraphs|keywords|HELP_METADATA|helpSearchTerms/);

const editorBaseSource = await readFile(
  new URL("../custom_components/extended_openai_conversation_responses/frontend/agent-config-editor-base.js", import.meta.url),
  "utf8",
);
assert.doesNotMatch(editorBaseSource, /helpSearchTerms/);

const root = "../custom_components/extended_openai_conversation_responses/frontend/";
const manifest = JSON.parse(await readFile(new URL(root + "dist/manifest.json", import.meta.url), "utf8"));
const helpContent = root + "agent-config-help-content.js";
assert.equal(manifest[helpContent].isDynamicEntry, true);
const bootstrap = root + "management-bootstrap.js";
const startup = new Set([bootstrap, ...manifest[bootstrap].dynamicImports]);
for (const key of startup) {
  for (const dep of manifest[key].imports || []) startup.add(dep);
}
assert.ok(!startup.has(helpContent), "Help text must load only on demand");
