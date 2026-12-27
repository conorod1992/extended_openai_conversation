"""Check the user guide against the shipped panel's labels and field owners."""

from __future__ import annotations

import json
from pathlib import Path
import re


# A deliberate subset of the setup controls. Both names and owners come from
# the generated search index. The frontend build checks it against its source.
SETUP_KEYS = (
    "__title",
    "max_tokens",
    "provider_timeout",
    "satellite_provider_timeout",
    "max_function_calls_per_conversation",
    "function_tool_error_recovery",
    "chat_model",
    "azure_model",
    "api_mode",
    "current_datetime_enabled",
    "exposed_entities_enabled",
    "continue_conversation",
    "speech_processing_enabled",
)
MARKER = "<!-- panel-settings -->"


def panel_labels(frontend: Path) -> dict[str, str]:
    source = (frontend / "frontend-navigation.js").read_text(encoding="utf-8")
    navigation = source.split("export const NAVIGATION = [", 1)[1].split("\n];", 1)[0]
    routes = {}
    parent = ""
    for line in navigation.splitlines():
        if "{id:" not in line:
            continue
        match = re.search(r'\{id: "([^"]+)", label: "([^"]+)"', line)
        if not match:
            raise ValueError(f"Unrecognised navigation item: {line}")
        key, label = match.groups()
        if "sections:" in line:
            parent = key
            routes[key] = label
        else:
            routes[f"{parent}/{key}"] = f"{routes[parent]} → {label}"
    if not routes or len(routes) != navigation.count("{id:"):
        raise ValueError("Incomplete panel navigation")
    return routes


def setup_table(frontend: Path, routes: dict[str, str]) -> str:
    source = (frontend / "management-config-owners.js").read_text(encoding="utf-8")
    owners = dict(re.findall(r'^  "([^"]+)": "([^"]+)"', source, re.M))
    source = (frontend / "management-setting-lookup.js").read_text(encoding="utf-8")
    labels = {
        key: label
        for line in source.splitlines()
        if line.startswith('  ["')
        for key, label, *_ in [json.loads(line.strip().rstrip(","))]
    }
    rows = ["| Search for | Open |", "| --- | --- |"]
    for key in SETUP_KEYS:
        rows.append(f"| {labels[key]} | **{routes[owners[key]]}** |")
    return "\n".join(rows)


def check_directions(text: str, routes: dict[str, str]) -> list[str]:
    """Check current panel breadcrumbs, leaving HA menus and historical notes alone."""
    issues = []
    sections = {path for path in routes.values() if " → " in path}
    groups = {path.split(" → ")[0] for path in sections}
    for path in re.findall(r"\*\*([^*]*?→[^*]*?)\*\*", text):
        parts = " ".join(path.split()).removeprefix("Extended OpenAI → ").split(" → ")
        if parts[0] in groups and " → ".join(parts[:2]) not in sections:
            issues.append(path)
    return issues


def check_panel_docs(root: Path) -> list[str]:
    frontend = (
        root / "custom_components/extended_openai_conversation_responses/frontend"
    )
    docs = root / "docs"
    routes = panel_labels(frontend)
    expected = setup_table(frontend, routes)
    settings = (docs / "configuration.md").read_text(encoding="utf-8").split(MARKER)
    failures = []
    if len(settings) != 3 or settings[1].strip() != expected:
        failures.append(
            f"Update the panel-settings table in configuration.md to\n{expected}"
        )
    for path in [root / "README.md", *docs.rglob("*.md")]:
        if (
            "development" in path.relative_to(root).parts
            or path == docs / "release-notes.md"
        ):
            continue
        text = re.sub(
            r"\x60{3}.*?\x60{3}", "", path.read_text(encoding="utf-8"), flags=re.S
        )
        for link in check_directions(text, routes):
            failures.append(
                f"{path.relative_to(root)} has an unknown panel route {link!r}"
            )
    return failures
