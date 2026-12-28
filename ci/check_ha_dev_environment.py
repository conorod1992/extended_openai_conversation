#!/usr/bin/env python3
"""Reject mixed Home Assistant fixture environments and broken dependencies."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
import subprocess
import sys

RELEASED = "pytest-homeassistant-custom-component"
NATIVE = ("pytest-homeassistant", "pytest-home-assistant")


def main(*, require_native: bool = False) -> int:
    """Check both the base image and the final environment that will run pytest."""
    installed = {}
    for package in (RELEASED, *NATIVE):
        try:
            installed[package] = version(package)
        except PackageNotFoundError:
            continue
    for package, installed_version in installed.items():
        print(f"{package}={installed_version}")
    if RELEASED in installed:
        print(
            "Use development Core's native test helpers in a clean environment. "
            f"{RELEASED} also pins a released Core.",
            file=sys.stderr,
        )
        return 1
    if len(installed) > 1 or (require_native and not installed):
        print("Expected exactly one native HA pytest package.", file=sys.stderr)
        return 1
    return subprocess.run([sys.executable, "-m", "pip", "check"], check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
