"""Protect the published guide, preview paths and local operator files."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess

import pytest
import yaml

from scripts import build_documentation as versions


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "released"
    info = root / versions.MANIFEST
    info.parent.mkdir(parents=True)
    info.write_text(json.dumps({"version": "7.0.2"}))
    (root / "docs").mkdir()
    (root / "docs/index.md").write_text("Documentation for 7.0.0\n\nNotes for 7.0.0")
    (root / "docs/old.md").write_text("Old text")
    (root / "mkdocs.yml").write_text(
        "hooks: [never.py]\nnav:\n- Upcoming 7.0.0 release notes: release-notes.md\n"
    )
    return root


@pytest.mark.parametrize(
    "tag", ["7.0.1", "v7.0.2", "7.0.2-beta", "7.0.2\n", "../7.0.2"]
)
def test_tag_must_match_published_manifest(checkout, tmp_path, tag):
    with pytest.raises(ValueError, match="tag"):
        versions.build(tag, checkout, tmp_path / "output")
    assert not (tmp_path / "output").exists()


def test_refuse_nonempty_staging_and_links(checkout, tmp_path):
    existing = tmp_path / "output"
    existing.mkdir()
    marker = existing / "keep"
    marker.write_text("unchanged")
    with pytest.raises(FileExistsError):
        versions.build("7.0.2", checkout, existing)
    assert marker.read_text() == "unchanged"
    try:
        (checkout / "docs/link.md").symlink_to(marker)
    except OSError as err:
        pytest.skip(f"Cannot create test symlink: {err}")
    with pytest.raises(ValueError, match="links"):
        versions.build("7.0.2", checkout, tmp_path / "new")
    assert not (tmp_path / "new").exists()


def test_build_release_and_preview_without_using_tag_hooks(
    checkout, tmp_path, monkeypatch
):
    root = tmp_path / "current"
    (root / "docs/nested/topic").mkdir(parents=True)
    (root / "docs/development").mkdir()
    for page in ("index", "new", "nested/topic/index", "development/private"):
        (root / f"docs/{page}.md").write_text("Current content")
    (root / "mkdocs.yml").write_text(
        "site_url: https://example.invalid/repo/\ntheme: {}\nnav: [index.md]\n"
    )
    output = tmp_path / "public"
    monkeypatch.setattr(versions, "ROOT", root)
    calls = []

    def inspect_build(arguments, *, check):
        assert check and arguments[1:6] == ["-m", "mkdocs", "build", "--strict", "-f"]
        config = yaml.safe_load(Path(arguments[-1]).read_text(encoding="utf-8"))
        calls.append(config)
        assert not config.get("hooks")
        assert config["extra"]["release"] == "7.0.2"
        docs = Path(config["docs_dir"])
        site = Path(config["site_dir"])
        if not config["extra"]["preview"]:
            assert site == output
            assert config["nav"] == [{"7.0.0 release notes": "release-notes.md"}]
            assert config["edit_uri"] == ""
            assert (
                docs / "index.md"
            ).read_text() == "Documentation for 7.0.2\n\nNotes for 7.0.0"
            assert 'href="../preview/new/"' in (docs / "new.md").read_text()
            assert (
                'href="../../preview/nested/topic/"'
                in (docs / "nested/topic/index.md").read_text()
            )
            assert not (docs / "development/private.md").exists()
            assert "old" not in config["extra"]["other_pages"]
        else:
            assert site == output / "preview"
            assert config["site_url"] == "https://example.invalid/repo/preview/"
            assert config["extra"]["other_pages"] == ["index", "old"]
            assert (docs / "index.md").read_text() == "Current content"
            site.mkdir()
        (site / "index.html").write_text("OK")

    monkeypatch.setattr(subprocess, "run", inspect_build)
    versions.build("7.0.2", checkout, output)
    assert len(calls) == 2
    assert "Documentation for 7.0.0" in (checkout / "docs/index.md").read_text()
    assert "Upcoming" in (checkout / "mkdocs.yml").read_text()
    assert not (checkout / "docs/new.md").exists()


@pytest.mark.parametrize("collision", [False, True])
def test_bad_render_does_not_pass_for_a_complete_site(
    checkout, tmp_path, monkeypatch, collision
):
    def incomplete(source, destination, release, other, *, preview):
        if collision:
            (destination / "preview").mkdir()

    monkeypatch.setattr(versions, "render", incomplete)
    with pytest.raises(
        ValueError, match="preview path" if collision else "Missing documentation"
    ):
        versions.build("7.0.2", checkout, tmp_path / "site")


def test_stable_release_refresh_is_separate_from_validation():
    workflow = yaml.safe_load(
        (versions.ROOT / ".github/workflows/docs.yml").read_text()
    )
    events = workflow[True]
    assert "release" not in events
    assert events["workflow_dispatch"]["inputs"]["publish_guides"]["default"] is False
    build = workflow["jobs"]["build"]
    assert build["steps"][0]["with"]["ref"] == "${{ github.sha }}"
    identify = next(step for step in build["steps"] if step.get("id") == "published")
    assert identify["if"].startswith("github.ref == 'refs/heads/develop' &&")
    assert "inputs.publish_guides == true" in identify["if"]
    assert "releases/latest" in identify["run"]
    assert workflow["jobs"]["deploy"]["if"] == "needs.build.outputs.tag != ''"


def test_provider_switch_upgrade_sequence_is_linked_and_ordered():
    docs = versions.ROOT / "docs"
    heading = "Breaking change for provider-switching automations"
    for filename in ("release-notes.md", "migration.md"):
        notice = (docs / filename).read_text(encoding="utf-8")
        warning = notice.split(heading, 1)[1]
        assert "(services.md#update-provider-settings)" in warning.split("\n#", 1)[0]

    guide = (docs / "services.md").read_text(encoding="utf-8")
    section = guide.split("## Update provider settings\n", 1)[1].split("\n## ", 1)[0]
    # The old service schema rejects the new field even for trusted origins.
    steps = re.split(r"(?m)^\s*\d+\. ", section.lower())
    assert len(steps) >= 6
    assert "7.0.0 and 7.0.2 reject the `reuse_saved_key_for` field" in steps[0]
    assert "pause" in steps[1]
    assert "upgrade" in steps[2] and "restart" in steps[2]
    assert "custom http headers" in steps[3]
    assert "different api key" in steps[4] and "reuse_saved_key_for" in steps[4]
    assert "test" in steps[5] and "re-enable" in steps[5]
