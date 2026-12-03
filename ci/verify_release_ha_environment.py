"""Verify that release acceptance uses the resolved HA, fixtures and Core SDK."""

from importlib.metadata import version
from pathlib import Path
import sys

import homeassistant

from .sdk_advisory import openai_pin


def main() -> None:
    ha_version, plugin_version = sys.argv[1:]
    core_constraints = (
        Path(next(iter(homeassistant.__path__))) / "package_constraints.txt"
    )
    expected = {
        "homeassistant": ha_version,
        "pytest-homeassistant-custom-component": plugin_version,
        "openai": openai_pin(core_constraints.read_text(encoding="utf-8")),
    }
    for package, required in expected.items():
        installed = version(package)
        if installed != required:
            raise SystemExit(
                f"{package} is {installed}; this Core environment requires {required}"
            )
        print(f"{package}={installed}")


if __name__ == "__main__":
    main()
