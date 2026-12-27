import {expect, test} from "vitest";

import {parallelImports} from "../parallel-imports";

const chunk = (id: string, imports: string[] = []) => ({
  fileName: id, isEntry: false, isDynamicEntry: false, imports,
});

function bundle() {
  const panel = {...chunk("assets/panel.js", ["assets/shell.js"]),
    isEntry: true, dynamicImports: ["assets/route.js"]};
  const route = {...chunk("assets/route.js", ["assets/editor.js", "assets/controls.js"]),
    isDynamicEntry: true, dynamicImports: ["assets/dialog.js"]};
  const editor = chunk("assets/editor.js", ["assets/shell.js", "assets/fields.js"]);
  const controls = chunk("assets/controls.js", ["assets/fields.js", "assets/route.js"]);
  const chunks = Object.fromEntries([
    panel, route, editor, controls,
    chunk("assets/shell.js", ["assets/core.js"]), chunk("assets/core.js"),
    chunk("assets/fields.js", ["assets/style.css", "assets/nested/no.js", "external.js"]),
    chunk("assets/style.css"), chunk("assets/nested/no.js"), chunk("assets/dialog.js"),
  ].map(item => [item.fileName, item]));
  return {panel, route, editor, chunks};
}

test("the shell adds only its own transitive JavaScript imports", () => {
  const {panel, chunks} = bundle();
  expect(parallelImports(panel, chunks)).toEqual(["./core.js"]);
});

test("a lazy route flattens a diamond and a cycle without following dynamic imports", () => {
  const {route, editor, chunks} = bundle();
  const original = structuredClone(chunks);
  expect(parallelImports(route, chunks)).toEqual(["./fields.js"]);
  expect(parallelImports(editor, chunks)).toEqual([]);
  expect(chunks).toEqual(original);
});
