"""Read the exact OpenAI SDK pin from a Home Assistant constraints file."""

from pathlib import Path
import re
import sys

from packaging.requirements import Requirement
from packaging.version import Version


def openai_pin(constraints: str) -> str:
    """Require an unambiguous active pin for the runner's Python environment."""
    pins = []
    for line in constraints.splitlines():
        line = line.partition("#")[0].strip()
        if not re.match(r"(?i)^openai(?:\s|[<>=!~;@\[]|$)", line):
            continue
        requirement = Requirement(line)
        if requirement.marker is not None and not requirement.marker.evaluate():
            continue
        pins.extend(
            str(Version(pin.version))
            for pin in requirement.specifier
            if pin.operator == "==" and "*" not in pin.version
        )
    if len(pins) != 1:
        raise ValueError(
            "Expected one active exact OpenAI SDK pin in HA Core constraints"
        )
    return pins[0]


if __name__ == "__main__":
    print(openai_pin(Path(sys.argv[1]).read_text(encoding="utf-8")))
