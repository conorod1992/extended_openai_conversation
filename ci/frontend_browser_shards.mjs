import {execFileSync} from "node:child_process";
import fs from "node:fs";

const shardCount = 3;
const reachabilityFile = "control-reachability.spec.mjs";
const defaultTestMs = 600;
const weights = JSON.parse(
  fs.readFileSync(new URL("./frontend_browser_shard_timings.json", import.meta.url), "utf8"),
);
const [requested, output] = process.argv.slice(2);
const shard = Number(requested);
if (!Number.isInteger(shard) || shard < 1 || shard > shardCount || !output) {
  throw new Error("Usage: node ci/frontend_browser_shards.mjs SHARD TEST_LIST");
}

function collect(args = []) {
  const report = JSON.parse(execFileSync(process.execPath, [
    "node_modules/@playwright/test/cli.js", "test",
    "--config=playwright.config.mjs", "--list", "--reporter=json", ...args,
  ], {encoding: "utf8", maxBuffer: 32 * 1024 * 1024}));
  if (report.config.projects.length !== 1 || report.config.projects[0].name !== "chromium") {
    throw new Error("Frontend shards require exactly one Chromium project");
  }
  return report.suites;
}

function cases(suite, parents = []) {
  return [
    ...suite.specs.map(spec => ({
      id: spec.id,
      source: spec.file,
      title: [...parents, spec.title].join(" › "),
      skipped: spec.tests.every(test => test.expectedStatus === "skipped"),
    })),
    ...(suite.suites || []).flatMap(child => cases(child, [...parents, child.title])),
  ];
}

const inventory = collect();
const collected = inventory.flatMap(suite => cases(suite));
if (new Set(collected.map(test => test.id)).size !== collected.length) {
  throw new Error("Frontend Chromium collection contains duplicate test IDs");
}
const groups = inventory.flatMap(suite => {
  const tests = cases(suite);
  if (suite.file === reachabilityFile) {
    // Each reachability case starts with a fresh page and sets its own viewport.
    return tests.map(test => ({
      selector: `${suite.file} › ${test.title}`,
      tests: [test],
      importedSelectors: [],
      ms: weights.reachability[test.title] ?? defaultTestMs,
    }));
  }
  // Keep the remaining files whole, including any serial groups and fixtures.
  const active = tests.filter(test => !test.skipped).length;
  return [{
    selector: suite.file,
    tests,
    // Playwright matches the declaration location for cases registered by an
    // imported helper, but still needs the actual spec file to load that helper.
    importedSelectors: tests.filter(test => test.source !== suite.file)
      .map(test => `${test.source} › ${test.title}`),
    ms: weights.files[suite.file] ?? active * defaultTestMs,
  }];
});

const shards = Array.from({length: shardCount}, () => ({groups: [], ms: 0}));
groups.sort((a, b) => b.ms - a.ms || a.selector.localeCompare(b.selector, "en"));
for (const group of groups) {
  const target = shards.reduce((a, b) => a.ms <= b.ms ? a : b);
  target.groups.push(group);
  target.ms += group.ms;
}
const selected = shards[shard - 1].groups;
const expected = selected.flatMap(group => group.tests.map(test => test.id)).sort();
const selectors = selected.flatMap(group => [group.selector, ...group.importedSelectors]);
fs.writeFileSync(output, selectors.join("\n") + "\n");
const observed = collect(["--test-list", output]).flatMap(suite => cases(suite))
  .map(test => test.id).sort();
if (expected.length !== observed.length || expected.some((id, i) => id !== observed[i])) {
  const missing = expected.filter(id => !observed.includes(id));
  const unexpected = observed.filter(id => !expected.includes(id));
  const names = new Map(collected.map(test => [test.id, test.title]));
  throw new Error(
    `Playwright test list changed shard ${shard}'s collection. `
    + `Missing: ${missing.map(id => names.get(id)).join(", ")}. `
    + `Unexpected: ${unexpected.map(id => names.get(id)).join(", ")}.`
  );
}
console.log(`Chromium shard ${shard}/${shardCount}: ${observed.length} verified cases`);
