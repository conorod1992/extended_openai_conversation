#!/usr/bin/env python3
"""Install Python requirements for HA integrations referenced by EOAI."""

from __future__ import annotations

import argparse
from importlib.metadata import requires
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

import homeassistant


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--manifest",
        type=Path,
        required=True,
        action="append",
        help="Path to an integration manifest.json (repeat for multiple payloads).",
    )
    parser.add_argument(
        "--integration",
        action="append",
        default=[],
        help="Additional HA integration needed at runtime but absent from the manifest graph.",
    )
    parser.add_argument(
        "--dev-test-requirements",
        type=Path,
        help="Resolve test dependencies for Core's native pytest runner.",
    )
    return parser.parse_args()


def dev_test_requirements(path: Path) -> set[str]:
    """Defer HA-owned pins to the installed development Core and its manifests."""
    requirements = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not (spec := line.partition("#")[0].strip()):
            continue
        name = canonicalize_name(Requirement(spec).name)
        if name in {"pytest-homeassistant-custom-component", "gazetteer-matcher"}:
            continue
        requirements.add("brotli" if name == "brotli" else spec)
    return requirements


def main() -> None:
    args = _parse_args()
    components = Path(next(iter(homeassistant.__path__))) / "components"
    requirements: set[str] = set()
    if args.dev_test_requirements:
        requirements.update(dev_test_requirements(args.dev_test_requirements))
    pending = list(args.integration)
    for path in args.manifest:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        requirements.update(manifest.get("requirements", []))
        pending.extend(manifest.get("dependencies", []))
        pending.extend(manifest.get("after_dependencies", []))
    visited: set[str] = set()

    while pending:
        domain = pending.pop()
        if domain in visited:
            continue
        visited.add(domain)

        manifest_path = components / domain / "manifest.json"
        if not manifest_path.exists():
            raise RuntimeError(
                f"Home Assistant dependency manifest not found: {domain}"
            )

        dependency_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        requirements.update(dependency_manifest.get("requirements", []))
        pending.extend(dependency_manifest.get("dependencies", []))
        pending.extend(dependency_manifest.get("after_dependencies", []))

    print("Resolved HA dependency integrations:", ", ".join(sorted(visited)))
    if not requirements:
        return

    # Runtime compatibility must respect the same Core constraints as native
    # custom-integration installation, including explicitly requested packages.
    constraints = []
    for value in requires("homeassistant") or []:
        requirement = Requirement(value)
        if requirement.marker is None or requirement.marker.evaluate():
            constraints.append(f"{requirement.name}{requirement.specifier}")
    for value in (
        (components.parent / "package_constraints.txt").read_text().splitlines()
    ):
        value = value.split("#", 1)[0].strip()
        if value:
            constraints.append(value)
    with TemporaryDirectory() as directory:
        constraint_path = Path(directory) / "ha-core.txt"
        constraint_path.write_text("\n".join(constraints) + "\n", encoding="utf-8")
        subprocess.check_call(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--constraint",
                str(constraint_path),
                *sorted(requirements),
            ]
        )


if __name__ == "__main__":
    main()
