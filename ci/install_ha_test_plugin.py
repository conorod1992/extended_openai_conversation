#!/usr/bin/env python3
"""Install exact released fixtures from published packages or pinned sources."""

from __future__ import annotations

import argparse
import ast
from email.parser import Parser
from importlib.metadata import distribution
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import urlopen
import venv
import zipfile

try:
    from .resolve_ha_test_plugin import (
        GENERATED_FIXTURES,
        GENERATED_HA_VERSION,
        GeneratedFixture,
    )
except ImportError:
    from resolve_ha_test_plugin import (
        GENERATED_FIXTURES,
        GENERATED_HA_VERSION,
        GeneratedFixture,
    )

DEFAULT_FIXTURE = GENERATED_FIXTURES[GENERATED_HA_VERSION]


def _archive_from_git(repository: str, sha: str, archive: Path) -> None:
    """Fetch and verify the same pinned tree if GitHub's archive CDN is limited."""
    with tempfile.TemporaryDirectory(dir=archive.parent) as temp_dir:
        git = ["git", "-C", temp_dir]
        subprocess.run([*git, "init", "--quiet"], check=True, timeout=30)
        subprocess.run(
            [
                *git,
                "fetch",
                "--quiet",
                "--depth=1",
                "--no-tags",
                f"https://github.com/{repository}.git",
                sha,
            ],
            check=True,
            timeout=180,
        )
        head = subprocess.run(
            [*git, "rev-parse", "FETCH_HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()
        if head != sha:
            raise RuntimeError("Git returned a different source commit")
        generated = Path(temp_dir, "source.tar.gz")
        subprocess.run(
            [
                *git,
                "archive",
                "--format=tar.gz",
                f"--prefix={repository.rsplit('/', 1)[-1]}-{sha}/",
                f"--output={generated.resolve()}",
                sha,
            ],
            check=True,
            timeout=120,
        )
        generated.replace(archive)


def extract_source(repository: str, sha: str, destination: Path) -> None:
    """Download immutable source and reject unsafe archive members."""
    archive = destination.parent / f"{sha}.tar.gz"
    for attempt in range(4):
        try:
            with urlopen(
                f"https://codeload.github.com/{repository}/tar.gz/{sha}", timeout=120
            ) as response:
                archive.write_bytes(response.read())
            break
        except URLError as error:
            if isinstance(error, HTTPError):
                error.close()
                if error.code not in {429, 500, 502, 503, 504}:
                    raise
            if attempt == 3:
                if isinstance(error, HTTPError) and error.code == 429:
                    _archive_from_git(repository, sha, archive)
                    break
                raise
            # Retry the same immutable source, never a moving branch or a
            # substitute runtime. Permanent failures still fail closed.
            sleep(5 * 2**attempt)
    with tarfile.open(archive) as source:
        source.extractall(destination.parent, filter="data")
    (destination.parent / f"{repository.rsplit('/', 1)[-1]}-{sha}").rename(destination)


def verify_wheel(wheel: Path, fixture: GeneratedFixture = DEFAULT_FIXTURE) -> None:
    """Fail closed if regenerated metadata or actual fixture version drift."""
    with zipfile.ZipFile(wheel) as package:
        metadata_path = next(
            name for name in package.namelist() if name.endswith(".dist-info/METADATA")
        )
        metadata = Parser().parsestr(package.read(metadata_path).decode())
        if metadata["Version"] != fixture.plugin_version:
            raise RuntimeError(
                "Generated fixture package version differs from its identity"
            )
        if f"homeassistant=={fixture.ha_version}" not in metadata.get_all(
            "Requires-Dist", []
        ):
            raise RuntimeError(
                "Generated fixture package does not pin exact Home Assistant"
            )
        const = package.read("pytest_homeassistant_custom_component/const.py").decode()
        constants = {
            node.target.id: ast.literal_eval(node.value)
            for node in ast.parse(const).body
            if isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id in {"MAJOR_VERSION", "MINOR_VERSION", "PATCH_VERSION"}
        }
        fixture_version = ".".join(
            str(constants.get(name, ""))
            for name in ("MAJOR_VERSION", "MINOR_VERSION", "PATCH_VERSION")
        )
        if fixture_version != fixture.ha_version:
            raise RuntimeError(
                "Generated fixtures do not come from the expected Core version"
            )
        provenance = json.loads(
            package.read(
                "pytest_homeassistant_custom_component/eoai_source_identity.json"
            )
        )
        if provenance != fixture.provenance:
            raise RuntimeError("Generated fixture source provenance differs")


def prepare_official_fixture_bridge(
    core: Path, destination: Path, fixture: GeneratedFixture
) -> None:
    """Keep released Core fixtures under the existing test-import namespace.

    Core 2026.11 ships its own fixture package. Relocate only that namespace and
    package metadata; fixture bodies stay upstream. Do not load both plugins.
    """
    shutil.copytree(core / "packages/pytest-homeassistant", destination)
    package = destination / "pytest_homeassistant_custom_component"
    (destination / "pytest_homeassistant").rename(package)
    for source in package.rglob("*.py"):
        source.write_text(
            re.sub(
                r"\bpytest_homeassistant\b",
                "pytest_homeassistant_custom_component",
                source.read_text(encoding="utf-8"),
            ),
            encoding="utf-8",
        )
    project = destination / "pyproject.toml"
    metadata = project.read_text(encoding="utf-8")
    for old, new in (
        (
            'name = "pytest-homeassistant"',
            'name = "pytest-homeassistant-custom-component"',
        ),
        ('version = "0.0.0"', f'version = "{fixture.plugin_version}"'),
        ('"homeassistant",', f'"homeassistant=={fixture.ha_version}",'),
        ("pytest_homeassistant", "pytest_homeassistant_custom_component"),
    ):
        if old not in metadata:
            raise RuntimeError("Released official fixture metadata has changed")
        metadata = metadata.replace(old, new)
    metadata += '\n[tool.setuptools.package-data]\n"*" = ["*.json"]\n'
    project.write_text(metadata, encoding="utf-8")
    # Copy the actual released Core version, never a version supplied by CI.
    source = (core / "homeassistant/const.py").read_text(encoding="utf-8")
    constants = [
        ast.get_source_segment(source, node)
        for node in ast.parse(source).body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id in {"MAJOR_VERSION", "MINOR_VERSION", "PATCH_VERSION"}
    ]
    if len(constants) != 3 or not all(constants):
        raise RuntimeError("Released Core version constants have changed")
    (package / "const.py").write_text(
        "from typing import Final\n" + "\n".join(constants) + "\n", encoding="utf-8"
    )
    (package / "eoai_source_identity.json").write_text(
        json.dumps(fixture.provenance), encoding="utf-8"
    )


def build_official_fixture_bridge(destination: Path, fixture: GeneratedFixture) -> Path:
    """Package the exact released official fixtures without installing them."""
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="eoai-official-ha-fixtures-") as temporary:
        root = Path(temporary)
        extract_source("home-assistant/core", fixture.core_sha, root / "core")
        package = root / "bridge"
        prepare_official_fixture_bridge(root / "core", package, fixture)
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                "--wheel-dir",
                str(destination.resolve()),
                str(package),
            ],
            check=True,
        )
    wheel = next(
        destination.glob(
            f"pytest_homeassistant_custom_component-{fixture.plugin_version}-*.whl"
        )
    )
    verify_wheel(wheel, fixture)
    print(
        "Packaged exact official fixtures: " + json.dumps(fixture.provenance),
        flush=True,
    )
    return wheel


def build_generated_plugin(
    destination: Path, fixture: GeneratedFixture = DEFAULT_FIXTURE
) -> Path:
    """Build exact released fixtures using their reviewed source layout."""
    if fixture.official_package:
        return build_official_fixture_bridge(destination, fixture)
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="eoai-ha-fixtures-") as temporary:
        root = Path(temporary)
        source = root / "generator"
        extract_source(
            "MatthewFlamm/pytest-homeassistant-custom-component",
            fixture.generator_sha,
            source,
        )
        extract_source("home-assistant/core", fixture.core_sha, source / "tmp_dir")
        environment = root / "build-env"
        venv.EnvBuilder(with_pip=True).create(environment)
        python = environment / (
            "Scripts/python.exe" if sys.platform == "win32" else "bin/python"
        )
        subprocess.run(
            [
                str(python),
                "-m",
                "pip",
                "install",
                "click==8.1.3",
                "GitPython==3.1.14",
                "setuptools",
                "wheel",
            ],
            check=True,
        )
        # Upstream selects the newest tag by cloning Core. Supply the immutable
        # release archive instead; all fixture transformations remain upstream.
        launcher = source / "generate_exact.py"
        launcher.write_text(
            "import runpy, sys\n"
            "sys.path[:0] = ['generate_phacc', 'src']\n"
            "import ha\n"
            f"ha.prepare_homeassistant = lambda: {fixture.ha_version!r}\n"
            "sys.argv = ['generate_phacc/generate_phacc.py', '--regen']\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n",
            encoding="utf-8",
        )
        subprocess.run([str(python), str(launcher)], cwd=source, check=True)
        (source / "version").write_text(fixture.plugin_version, encoding="utf-8")
        provenance = fixture.provenance
        (
            source
            / "src/pytest_homeassistant_custom_component/eoai_source_identity.json"
        ).write_text(json.dumps(provenance), encoding="utf-8")
        # Include source identity in the wheel, alongside upstream licenses.
        with (source / "setup.cfg").open("a", encoding="utf-8") as config:
            config.write(
                "\n[options.package_data]\npytest_homeassistant_custom_component = eoai_source_identity.json\n"
            )
        subprocess.run(
            [
                str(python),
                "setup.py",
                "bdist_wheel",
                "--dist-dir",
                str(destination.resolve()),
            ],
            cwd=source,
            check=True,
        )
    wheel = next(
        destination.glob(
            f"pytest_homeassistant_custom_component-{fixture.plugin_version}-*.whl"
        )
    )
    verify_wheel(wheel, fixture)
    print("Generated exact released fixtures: " + json.dumps(provenance), flush=True)
    return wheel


def _install_released_plugin(ha_version: str, plugin: str) -> None:
    """Install the matching fixtures and Core's tested Bluetooth dependency."""
    pip = [sys.executable, "-m", "pip", "install"]
    subprocess.run([*pip, plugin, f"homeassistant=={ha_version}"], check=True)
    # The transitive lower bound alone can select a newer habluetooth that
    # removed recover_adapter, patched by older HA pytest fixtures at setup.
    # Follow the installed release's own constraint, never a global cap on Dev.
    constraints = distribution("homeassistant").locate_file(
        "homeassistant/package_constraints.txt"
    )
    subprocess.run([*pip, "--constraint", str(constraints), "habluetooth"], check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ha_version")
    parser.add_argument("plugin_version")
    parser.add_argument("--build-only", type=Path)
    args = parser.parse_args()
    fixture = next(
        (
            item
            for item in GENERATED_FIXTURES.values()
            if item.plugin_version == args.plugin_version
        ),
        None,
    )
    if fixture is None:
        if args.build_only:
            parser.error("--build-only is only valid for the pinned generated bridge")
        _install_released_plugin(
            args.ha_version,
            f"pytest-homeassistant-custom-component=={args.plugin_version}",
        )
        return
    if args.ha_version != fixture.ha_version:
        parser.error(
            "Generated fixtures require their exact released Home Assistant version"
        )
    if args.build_only:
        build_generated_plugin(args.build_only, fixture)
        return
    with tempfile.TemporaryDirectory(prefix="eoai-ha-wheel-") as temporary:
        wheel = build_generated_plugin(Path(temporary), fixture)
        _install_released_plugin(args.ha_version, str(wheel))


if __name__ == "__main__":
    main()
