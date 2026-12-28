"""Opt-in pytest report for EOAI's Home Assistant boundaries and deprecations."""

from __future__ import annotations

from collections import Counter
import json
import os
from pathlib import Path
import re
from warnings import WarningMessage

from ci.ha_surface import COMPONENT, installed_snapshot
import pytest

_REMOVAL = re.compile(
    r"(?:remov\w*|stop working|break)\b[^.\n]{0,80}?\b(20\d{2}\.(?:1[0-2]|0?[1-9]))\b",
    re.IGNORECASE,
)


def origin(filename: str) -> tuple[str, str]:
    """Use only the package and relative source, never the CI host's path."""
    path = "/" + filename.replace("\\", "/").lstrip("/")
    if (marker := f"/{COMPONENT.as_posix()}/") in path:
        return "eoai", path.rsplit(marker, 1)[1]
    if "/homeassistant/" in path:
        return "homeassistant", path.rsplit("/homeassistant/", 1)[1]
    for folder in ("tests", "tests_real_ha", "tests_stress", "ci"):
        if (marker := f"/{folder}/") in path:
            return folder, path.rsplit(marker, 1)[1]
    if "/site-packages/" in path:
        return "dependency", path.rsplit("/site-packages/", 1)[1]
    return "other", path.rsplit("/", 1)[-1]


class CompatibilityReport:
    def __init__(self) -> None:
        self.counts = Counter()

    def pytest_warning_recorded(self, warning_message: WarningMessage) -> None:
        category = warning_message.category
        if not (
            issubclass(
                category, (DeprecationWarning, PendingDeprecationWarning, FutureWarning)
            )
            or category.__name__.endswith("DeprecationWarning")
        ):
            return
        owner, file = origin(warning_message.filename)
        target = _REMOVAL.search(str(warning_message.message))
        self.counts[
            (
                owner,
                file,
                warning_message.lineno,
                category.__name__,
                target[1] if target else "",
            )
        ] += 1

    def rows(self) -> list[dict]:
        return [
            {
                "owner": owner,
                "file": file,
                "line": line,
                "category": category,
                "target": target,
                "count": count,
            }
            for (owner, file, line, category, target), count in sorted(
                self.counts.items()
            )
        ]

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(self, session) -> None:
        report = installed_snapshot()
        rows = report["deprecations"] = self.rows()
        report["core_sha"] = (
            os.environ.get("EXPECTED_HA_CORE_SHA")
            if ".dev" in report["homeassistant"]
            else None
        )
        report["candidate"] = os.environ.get("GITHUB_SHA")
        path = Path(os.environ.get("EOAI_HA_REPORT", "ha-compatibility.json"))
        path.write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        sdk = report["sdk"]
        owned = [row for row in rows if row["owner"] == "eoai"]
        summary = [
            f"HA {report['homeassistant']} / frontend {report['frontend']} / OpenAI SDK {sdk['installed']}",
            f"{len(report['imports'])} imports, {len(report['watch'])} Core boundaries. Compiled state translations: {report['translations']}",
            f"Deprecations by reported site: {len(owned)} EOAI, {len(rows) - len(owned)} elsewhere.",
        ]
        for row in owned:
            summary.append(
                f"{row['file']}:{row['line']} {row['category']} x{row['count']} (removal: {row['target'] or 'unspecified'})"
            )
        if sdk["at_upper_bound"]:
            summary.append(
                "SDK at the EOAI maximum. Test the next Core pin with clean installation and provider wire checks before raising it."
            )
        if missing := sdk.get("unconstrained"):
            summary.append(
                f"No applicable OpenAI SDK constraint in: {', '.join(missing)}. Review dependency resolution."
            )
        if sdk["conflicts"]:
            summary.append(f"SDK version conflicts with: {', '.join(sdk['conflicts'])}")
        reporter = session.config.pluginmanager.getplugin("terminalreporter")
        if reporter:
            reporter.write_line("")
            for line in summary:
                reporter.write_line(line)
        if (owned or sdk["conflicts"]) and session.exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_configure(config) -> None:
    # xdist forwards warning records to the controller. Write one combined file.
    if not hasattr(config, "workerinput"):
        config.pluginmanager.register(CompatibilityReport())
