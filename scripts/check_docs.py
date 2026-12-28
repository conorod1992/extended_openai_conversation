"""Small structural checks for the MkDocs documentation tree."""

from __future__ import annotations

import ast
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

from markdown import Markdown
import yaml

if __package__:
    from .panel_navigation import check_panel_docs
else:
    from panel_navigation import check_panel_docs

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
COMPONENT = ROOT / "custom_components" / "extended_openai_conversation_responses"
LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
GUIDE_LINK_RE = re.compile(r'\btype:\s*"docs-link"\s*,\s*path:\s*"([^"]+)"')


def check_guide_links(failures: list[str]) -> None:
    source = (COMPONENT / "frontend" / "guide-content.js").read_text(encoding="utf-8")
    links = GUIDE_LINK_RE.findall(source)
    if not links or len(links) != source.count('"docs-link"'):
        failures.append("Guide documentation links must declare a literal path")
    check_pages_links(links, "Guide", failures)
    help_source = (COMPONENT / "frontend" / "agent-config-help-content.js").read_text(
        encoding="utf-8"
    )
    help_links = re.findall(r"href: `\$\{DOCS_ROOT\}/([^`]+)`", help_source)
    if not help_links or len(help_links) != help_source.count("href:"):
        failures.append("Settings help links must use the documentation site")
    check_pages_links(help_links, "Settings help", failures)


def check_pages_links(links: list[str], source: str, failures: list[str]) -> None:
    renderer = Markdown(extensions=["toc", "attr_list", "pymdownx.superfences"])
    for link in sorted(set(links)):
        target = urlsplit(link)
        path = unquote(target.path).rstrip("/")
        page = DOCS / f"{path}.md"
        if not page.is_file():
            page = DOCS / path / "index.md"
        if (
            target.scheme
            or target.netloc
            or not page.is_relative_to(DOCS)
            or ".." in page.parts
            or not page.is_file()
        ):
            failures.append(f"{source} documentation page missing: {link}")
            continue
        if target.fragment:
            html = renderer.reset().convert(page.read_text(encoding="utf-8"))
            if unquote(target.fragment) not in re.findall(r'\sid="([^"]+)"', html):
                failures.append(f"{source} documentation anchor missing: {link}")


def check_documented_defaults(failures: list[str]) -> None:
    # Read literal runtime defaults without importing Home Assistant or checking prose.
    rows = {}
    for line in (DOCS / "configuration.md").read_text(encoding="utf-8").splitlines():
        match = re.match(r"\|\s*\*\*(.*?)\*\*\s*\|\s*([^|]+?)\s*\|", line)
        if match:
            rows[match[1]] = match[2].split()[0].strip("`")

    checks = {
        "Chat model": ("helpers.py", "DEFAULT_OPENAI_SETUP_MODEL"),
        "Web search": ("const.py", "DEFAULT_WEB_SEARCH"),
        "Allow the assistant to use Knowledge": (
            "const.py",
            "DEFAULT_KNOWLEDGE_ENABLED",
        ),
        "Automatically include memories": (
            "const.py",
            "DEFAULT_MEMORY_AUTO_RETRIEVE_LIMIT",
        ),
        "Maximum response length (tokens)": ("const.py", "DEFAULT_MAX_TOKENS"),
    }
    defaults = {}
    for module in {module for module, _ in checks.values()}:
        # The documentation workflow parses these modules on Python 3.12
        # even when the local integration interpreter is newer.
        tree = ast.parse(
            (COMPONENT / module).read_text(encoding="utf-8"),
            filename=module,
            feature_version=(3, 12),
        )
        for node in tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        defaults[module, target.id] = node.value.value

    for label, key in checks.items():
        value = defaults.get(key)
        expected = (
            {True: "On", False: "Off"}[value] if isinstance(value, bool) else str(value)
        )
        if value is None or rows.get(label) != expected:
            failures.append(
                f"configuration default for {label!r} must match {key[1]} ({expected})"
            )


def main() -> int:
    config = yaml.safe_load((ROOT / "mkdocs.yml").read_text(encoding="utf-8"))
    failures: list[str] = []

    if (DOCS / "docs.json").exists():
        failures.append("docs/docs.json remains as a competing docs source")
    if list(DOCS.rglob("*.mdx")):
        failures.append("MDX files remain under docs/")

    def check_nav(value: object) -> None:
        if isinstance(value, dict):
            for label, target in value.items():
                if isinstance(target, str) and target.endswith((".md", ".yml")):
                    if not (DOCS / target).is_file():
                        failures.append(f"nav target missing: {label}: {target}")
                else:
                    check_nav(target)
        elif isinstance(value, list):
            for item in value:
                check_nav(item)

    check_nav(config.get("nav", []))
    check_guide_links(failures)
    site_url = config["site_url"]
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    check_pages_links(
        [
            link.removeprefix(site_url)
            for link in LINK_RE.findall(readme)
            if link.startswith(site_url)
        ],
        "README",
        failures,
    )
    check_documented_defaults(failures)
    failures.extend(check_panel_docs(ROOT))

    for page in DOCS.rglob("*.md"):
        source = page.read_text(encoding="utf-8")
        source = re.sub(r"```.*?```", "", source, flags=re.S)
        for match in LINK_RE.finditer(source):
            target = match.group(1).strip().split()[0].strip("<>")
            parsed = urlsplit(target)
            if parsed.scheme or parsed.netloc or not parsed.path:
                continue
            path = (page.parent / unquote(parsed.path)).resolve()
            if not path.is_file():
                failures.append(
                    f"broken local link: {page.relative_to(ROOT)} -> {target}"
                )

    if failures:
        print("\n".join(failures))
        return 1
    print("Documentation navigation, links and selected runtime defaults are valid.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
