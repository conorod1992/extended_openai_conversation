"""Build the tagged help at the site root and the development preview below it."""

from __future__ import annotations

import argparse
from html import escape
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

import yaml

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = Path(
    "custom_components/extended_openai_conversation_responses/manifest.json"
)


def page_paths(docs: Path) -> set[str]:
    return {
        str(path.relative_to(docs).with_suffix("")).replace("\\", "/")
        for path in docs.rglob("*.md")
    }


def render(
    source: Path, destination: Path, release: str, other: set[str], *, preview: bool
) -> None:
    # Use the current build settings and dependencies for both sites. Only
    # consume the tag's page content and navigation, never its build hooks.
    config = yaml.safe_load((ROOT / "mkdocs.yml").read_text(encoding="utf-8"))
    config["docs_dir"] = str(source / "docs")
    config["site_dir"] = str(destination)
    config["theme"]["custom_dir"] = str(ROOT / "scripts/docs-theme")
    config.setdefault("extra", {}).update(
        release=release, preview=preview, other_pages=sorted(other)
    )
    if preview:
        config["site_url"] = config["site_url"].rstrip("/") + "/preview/"
    else:
        config["nav"] = yaml.safe_load(
            (source / "mkdocs.yml").read_text(encoding="utf-8")
        )["nav"]
        config["edit_uri"] = ""
    with tempfile.TemporaryDirectory() as working:
        path = Path(working) / "mkdocs.yml"
        path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
        subprocess.run(
            [sys.executable, "-m", "mkdocs", "build", "--strict", "-f", str(path)],
            check=True,
        )


def build(tag: str, checkout: Path, site: Path) -> None:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError("Expected a numeric release tag")
    for relative in (MANIFEST, Path("docs"), Path("mkdocs.yml")):
        if any(
            (checkout / part).is_symlink() for part in (relative, *relative.parents)
        ):
            raise ValueError("A release documentation tree cannot contain links")
    if json.loads((checkout / MANIFEST).read_text(encoding="utf-8"))["version"] != tag:
        raise ValueError("Release tag and manifest disagree")
    if any(path.is_symlink() for path in (checkout / "docs").rglob("*")):
        raise ValueError("A release documentation tree cannot contain links")
    site = site.resolve()
    # mkdocs cleans its output directory. Only give it a fresh staging area.
    site.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory() as temp:
        stable = Path(temp)
        docs = stable / "docs"
        shutil.copytree(checkout / "docs", docs)
        shutil.copyfile(checkout / "mkdocs.yml", stable / "mkdocs.yml")
        # Early 7.0 patch releases retained the pre-release heading. Correct
        # only that label in the rendered copy, leaving historical notes alone.
        if tag.startswith("7.0."):
            nav = stable / "mkdocs.yml"
            nav.write_text(
                nav.read_text(encoding="utf-8").replace(
                    "Upcoming 7.0.0 release notes:", "7.0.0 release notes:"
                ),
                encoding="utf-8",
            )
            for name in ("index.md", "getting-started/installation.md"):
                path = docs / name
                if not path.is_file():
                    continue
                text = path.read_text(encoding="utf-8")
                for prefix in ("Documentation for ", "This guide covers "):
                    text = text.replace(prefix + "7.0.0", prefix + tag)
                path.write_text(text, encoding="utf-8")
        published = page_paths(docs)
        preview = page_paths(ROOT / "docs")
        # New pages linked by the development README or the in-panel Guide
        # need a landing page even before the next release.
        for path in preview - published:
            if path.startswith("development/"):
                continue
            url = Path(path)
            if url.name == "index":
                url = url.parent
            target = docs / (path + ".md")
            target.parent.mkdir(parents=True, exist_ok=True)
            href = "../" * len(url.parts) + "preview/" + url.as_posix() + "/"
            target.write_text(
                "---\nsearch:\n  exclude: true\n---\n\n# Development preview\n\n"
                f"This topic is not in the {tag} guide.\n\n"
                f'<a href="{escape(href)}">Read the development preview</a>\n',
                encoding="utf-8",
            )
        render(stable, site, tag, preview, preview=False)
        if (site / "preview").exists():
            raise ValueError("Release already uses the preview path")
        render(ROOT, site / "preview", tag, published, preview=True)
        for version in (site, site / "preview"):
            if not (version / "index.html").is_file():
                raise ValueError("Missing documentation home page")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--release-checkout", type=Path, required=True)
    parser.add_argument("--site-dir", type=Path, required=True)
    args = parser.parse_args()
    build(args.tag, args.release_checkout, args.site_dir)
