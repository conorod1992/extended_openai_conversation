import {expect, test} from "vitest";

import {managementCoreChunk, parallelImports} from "../parallel-imports";

test("only static dependencies of the current panel belong to its shared chunk", () => {
  const panel = "/integration/frontend/management-panel.js";
  const importers = new Map([
    ["shell", [panel]], ["common", ["editor", "shell"]],
    ["cycle", ["cycle-child"]], ["cycle-child", ["cycle", "common"]],
    ["editor", []], ["editor-a", ["editor", "editor-b"]], ["editor-b", ["editor-a"]],
    ["different", ["/elsewhere/management-panel.js"]],
  ]);
  const graph = {
    getModuleInfo(id: string) {
      const parents = importers.get(id);
      return parents && {importers:parents, dynamicImporters:[panel]} || null;
    },
  };
  for (const id of [panel, "common", "shell", "cycle", "cycle-child"]) {
    expect(managementCoreChunk(id, graph)).toBe("management-core");
  }
  for (const id of ["/integration/frontend/management-bootstrap.js", "\0vite/preload-helper.js"]) {
    expect(managementCoreChunk(id, graph)).toBe("management");
  }
  for (const id of ["editor", "editor-a", "editor-b", "missing", "different"]) {
    expect(managementCoreChunk(id, graph)).toBeNull();
  }
  importers.set("shell", []);
  expect(managementCoreChunk("common", graph)).toBeNull();
});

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
