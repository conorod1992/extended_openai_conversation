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
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    components = Path(next(iter(homeassistant.__path__))) / "components"
    requirements: set[str] = set()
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
