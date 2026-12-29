import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";

const guideSource = await readFile(
  new URL("../custom_components/extended_openai_conversation_responses/frontend/guide-page-impl.js", import.meta.url),
  "utf8",
);

assert.match(guideSource, /const GUIDE_TOPIC_SEARCH = new Map/);
assert.match(guideSource, /GUIDE_TOPIC_SEARCH\.get\(topic\.id\)\?\.includes\(query\)/);
assert.match(guideSource, /applyGuideSearch\(panel, panel\._guideQuery\)/);
assert.doesNotMatch(
  guideSource.match(/export function bindGuide\(panel\) \{[\s\S]*$/)?.[0] || "",
  /panel\._render\(\)/,
  "Guide typing must not rerender the route",
);
assert.doesNotMatch(guideSource, /querySelectorAll\("\.guide-topic\[open\]"\)/);
assert.match(guideSource, /panel\._openGuideTopicElement/);
assert.doesNotMatch(guideSource, /return `<style>/);

const {GUIDE_TOPICS} = await import("../custom_components/extended_openai_conversation_responses/frontend/guide-content.js");
const {GUIDE_GROUPS, GUIDE_QUICK_TASKS, bindGuide, renderGuide} = await import("../custom_components/extended_openai_conversation_responses/frontend/guide-page-impl.js");
const {NAVIGATION, routeFromPath, routePath} = await import("../custom_components/extended_openai_conversation_responses/frontend/frontend-navigation.js");
const topicIds = GUIDE_TOPICS.map(topic => topic.id);
const topicIdSet = new Set(topicIds);
const groupedIds = GUIDE_GROUPS.flatMap(group => group.topicIds);
assert.equal(topicIdSet.size, topicIds.length, "Guide topic IDs must be unique");
assert.equal(new Set(GUIDE_GROUPS.map(group => group.id)).size, GUIDE_GROUPS.length);
assert.deepEqual(groupedIds.sort(), [...topicIds].sort(), "Assign every Guide topic to exactly one group");
const capabilities = GUIDE_GROUPS.find(group => group.id === "capabilities");
for (const id of ["home-assistant", "scheduled-actions"]) {
  assert.ok(capabilities.topicIds.includes(id), `Put ${id} in the Capabilities group`);
}
for (const {topic} of GUIDE_QUICK_TASKS) {
  assert.ok(topicIdSet.has(topic), `Quick-start topic is missing: ${topic}`);
}
for (const {id, action, body} of GUIDE_TOPICS) {
  assert.ok(body.some(block => block.type === "docs-link"), `Add a documentation link for ${id}`);
  assert.ok(action.label, `Name the configuration action for ${id}`);
  if (id === "ai-task") {
    assert.equal(action.href, "/config/integrations/integration/extended_openai_conversation_responses");
  } else {
    const page = NAVIGATION.find(item => item.id === action.page);
    assert.ok(page, `Unknown Guide configuration page for ${id}: ${action.page}`);
    assert.deepEqual(routeFromPath(routePath(action.page, action.section)), {
      page:action.page, section:action.section || null, legacy:false,
    }, `Unknown Guide configuration section for ${id}: ${action.section}`);
  }
}

const backupPrivacyTopics = GUIDE_TOPICS.filter(topic => /privacy|backup/.test(topic.id));
assert.equal(backupPrivacyTopics.length, 2);
for (const topic of backupPrivacyTopics) {
  const text = topic.body.map(block => block.text || "").join(" ");
  assert.match(text, /include provider (?:connection settings and API |API )credentials/i);
  assert.match(text, /not encrypted/);
  assert.match(text, /Connections with custom HTTP headers are omitted/);
  assert.doesNotMatch(text, /credentials.*(?:are excluded|are not included)/);
}


const configurationGuide = await readFile(new URL("../docs/configuration.md", import.meta.url), "utf8");
const backupSection = configurationGuide.split("## Backup & Restore")[1].split("## Speech cleanup")[0];
assert.match(backupSection, /preserve inline credentials and include the parent provider connection/);
assert.match(backupSection, /when configuration is selected/);
assert.match(backupSection, /not encrypted/);
assert.match(backupSection, /Also restore the provider connection/);
assert.doesNotMatch(backupSection, /Provider API keys, OAuth tokens, parent config-entry credentials.*are excluded/);
assert.doesNotMatch(backupSection, /Re-enter provider credentials separately|Reconnect or re-enter provider credentials separately/);


const escape = value => String(value ?? "").replaceAll("&", "&amp;").replaceAll('"', "&quot;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
const guideMarkup = renderGuide({_e:escape});
assert.match(guideMarkup, /href="https:\/\/conorod1992\.github\.io\/extended_openai_conversation\/features\/quiet-hours\/#legacy-ownership-recovery" target="_blank" rel="noopener noreferrer">Legacy ownership recovery<\/a>/);

// Exercise the public binder and its real input/click handlers without replacing
// the route DOM. The small nodes retain identity, visibility and accordion state.
const scrolls = [];
function node(properties = {}) {
  const listeners = new Map();
  return {
    hidden: false,
    open: false,
    ...properties,
    addEventListener(type, listener) {
      listeners.set(type, [...(listeners.get(type) || []), listener]);
    },
    dispatch(type) {
      for (const listener of listeners.get(type) || []) listener({target:this});
    },
    scrollIntoView() { scrolls.push(this.id); },
  };
}
const search = node({value:""});
const topics = new Map(GUIDE_TOPICS.map(topic => [topic.id, node({id:`guide-${topic.id}`})]));
const groups = new Map(GUIDE_GROUPS.map(({id}) => [id, node()]));
const quickTasks = [...guideMarkup.matchAll(/data-guide-topic="([^"]+)"/g)].map(([, topic]) => node({dataset:{guideTopic:topic}}));
const noResults = node();
const root = {
  querySelector(selector) {
    if (selector === "#guide-search") return search;
    if (selector === ".guide-no-results") return noResults;
    if (selector === ".guide-topic[open]") return [...topics.values()].find(topic => topic.open) || null;
    if (selector.startsWith("#guide-")) return topics.get(selector.slice(7)) || null;
    const group = selector.match(/^\[data-guide-group="([^"]+)"\]$/)?.[1];
    return groups.get(group) || null;
  },
  querySelectorAll(selector) {
    if (selector === ".guide-topic") return [...topics.values()];
    if (selector === "[data-guide-topic]") return quickTasks;
    return [];
  },
};
const panel = {
  shadowRoot:root,
  _guideQuery:"",
  _render() { assert.fail("Guide filtering and quick-task navigation must preserve the route DOM"); },
};
const originalCSS = globalThis.CSS;
globalThis.CSS = {escape:String};
try {
  bindGuide(panel);
  function filter(query) {
    search.value = query;
    search.dispatch("input");
    assert.equal(panel._guideQuery, query);
  }
  for (const topic of GUIDE_TOPICS) {
    filter(topic.title.toUpperCase());
    assert.equal(topics.get(topic.id).hidden, false, `The displayed title must find ${topic.id}`);
  }
  for (const [query, id] of [["shareable setup", "backup-restore"], ["captures", "request-debugging"], ["capture limit", "request-debugging"], ["extra attributes", "home-assistant"], ["keep listening", "voice-followups"], ["internet browse", "web-search"], ["ai_task", "ai-task"], ["pending function tools", "scheduled-actions"]]) {
    filter(query);
    assert.equal(topics.get(id).hidden, false, `Visible topic content must be searchable: ${query}`);
  }

  const previous = topics.get("persistent-memory");
  const destination = topics.get("broadcast");
  previous.open = true;
  previous.dispatch("toggle");
  filter("memory");
  assert.equal(destination.hidden, true);
  quickTasks.find(button => button.dataset.guideTopic === "broadcast").dispatch("click");
  assert.equal(panel._guideQuery, "");
  assert.equal(search.value, "");
  assert.equal(noResults.hidden, true);
  assert.ok([...topics.values(), ...groups.values()].every(item => !item.hidden));
  assert.equal(previous.open, false);
  assert.equal(destination.open, true);
  assert.equal(panel._guideTopic, "broadcast");
  assert.equal(panel._openGuideTopicElement, destination);
  assert.deepEqual(scrolls, ["guide-broadcast"]);

  filter("zzzz-no-guide-topic");
  assert.equal(noResults.hidden, false);
  quickTasks.find(button => button.dataset.guideTopic === "knowledge").dispatch("click");
  assert.equal(noResults.hidden, true);
  assert.equal(search.value, "");
  assert.equal(panel._guideQuery, "");
  assert.equal(destination.open, false);
  assert.equal(topics.get("knowledge").open, true);
  assert.deepEqual(scrolls, ["guide-broadcast", "guide-knowledge"]);
} finally {
  if (originalCSS === undefined) delete globalThis.CSS;
  else globalThis.CSS = originalCSS;
}
