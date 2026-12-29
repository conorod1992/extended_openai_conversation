import type {Plugin} from "vite";

interface ModuleGraph {
  getModuleInfo(id: string): {importers: readonly string[]} | null;
}

// Combine only modules already needed at startup. Walking static importers
// keeps lazy editors separate even when they share one of these helpers.
export function managementCoreChunk(id: string, graph: ModuleGraph): string | null {
  const entry = "/frontend/management-panel.js";
  // Keep Vite's import helper on the safe side of the capability check.
  if (id.includes("vite/preload-helper") || id.endsWith("/frontend/management-bootstrap.js")) {
    return "management";
  }
  const seen = new Set<string>();
  const loadsAtStartup = (moduleId: string): boolean => {
    if (seen.has(moduleId)) return false;
    seen.add(moduleId);
    return moduleId.endsWith(entry) ||
      Boolean(graph.getModuleInfo(moduleId)?.importers.some(loadsAtStartup));
  };
  return loadsAtStartup(id) ? "management-core" : null;
}

interface Chunk {
  fileName: string;
  facadeModuleId?: string | null;
  isEntry: boolean;
  isDynamicEntry: boolean;
  imports: readonly string[];
}

// WebKit can keep a failed modulepreload in memory even across reloads
// (bugs.webkit.org/270357). Let the browser discover static dependencies
// together through ordinary ES imports. Never cross an import() boundary.
export function parallelImports(chunk: Chunk, chunks: Record<string, Chunk>): string[] {
  if (!chunk.isEntry && !chunk.isDynamicEntry) return [];
  const directory = chunk.fileName.slice(0, chunk.fileName.lastIndexOf("/") + 1);
  const visit = (seen: Set<string>, id: string) => {
    if (seen.has(id) || !chunks[id]) return;
    seen.add(id);
    for (const dep of chunks[id].imports) visit(seen, dep);
  };
  const eager = new Set<string>();
  if (!chunk.isEntry) {
    for (const part of Object.values(chunks)) {
      if (part.isEntry || part.facadeModuleId?.endsWith("/frontend/management-panel.js")) {
        visit(eager, part.fileName);
      }
    }
  }
  const imports = new Set<string>();
  visit(imports, chunk.fileName);
  return [...imports].filter(id => id !== chunk.fileName && !eager.has(id) &&
    !chunk.imports.includes(id) && id.startsWith(directory) &&
    /^[^/]+\.js$/.test(id.slice(directory.length)))
    .map(id => "./" + id.slice(directory.length));
}

export const parallelStaticImports: Plugin = {
  name: "parallel-static-imports",
  apply: "build",
  renderChunk(code, chunk, _options, {chunks}) {
    const paths = parallelImports(chunk, chunks);
    if (!paths.length) return;
    // Append after all original imports to preserve evaluation order. These
    // are redundant edges within the existing graph, using pending file hashes.
    const lines = paths.map(path => "import " + JSON.stringify(path) + ";");
    return code + "\n" + lines.join("\n");
  },
};
