#!/usr/bin/env python3
"""Resolve the newest HA test plugin release built for one exact HA version."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
import errno
from http.client import IncompleteRead
import json
import os
import re
import socket
import ssl
import sys
from time import sleep
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

# Load the trust store once. This context is shared read-only by the bounded
# metadata workers; certificate and hostname verification remain enabled.
_TLS_CONTEXT = ssl.create_default_context()

# Release-day bridge: the upstream daily generator has not published fixtures
# for a Core release yet. Regenerate only the reviewed immutable source pairs;
# never relabel beta fixtures or silently select an older stable runtime.
GENERATED_HA_VERSION = "2026.10.2"
GENERATOR_SHA = "aacf4b5e11e16da8f6ccc67fe3729441a51c282e"
CORE_SHA = "8d7fd8b68677c2585be36ec86043308f403875b8"
GENERATED_PLUGIN_VERSION = "0.13.370+eoai.ha2026.10.2.gaacf4b5e.c8d7fd8b6"


@dataclass(frozen=True, slots=True)
class GeneratedFixture:
    """An explicitly reviewed released Core fixture source."""

    ha_version: str
    plugin_version: str
    core_sha: str
    generator_sha: str = GENERATOR_SHA
    official_package: bool = False

    @property
    def provenance(self) -> dict[str, str]:
        return {
            "generator_sha": self.generator_sha,
            "core_sha": self.core_sha,
            "homeassistant": self.ha_version,
        }


GENERATED_FIXTURES = {
    GENERATED_HA_VERSION: GeneratedFixture(
        GENERATED_HA_VERSION, GENERATED_PLUGIN_VERSION, CORE_SHA
    ),
    "2026.10.3": GeneratedFixture(
        "2026.10.3",
        "0.13.370+eoai.ha2026.10.3.gaacf4b5e.c1f214b84",
        "1f214b8461dd1fbbd66e10765c6905f49d3c1d86",
    ),
    # This release ships its official fixtures inside Core. The source and
    # fixture-producing package therefore have the same immutable identity.
    "2026.11.0": GeneratedFixture(
        "2026.11.0",
        "0.13.370+eoai.ha2026.11.0.official.c74cf5a49",
        "74cf5a49c63ed8d4d87717844bf14f79c28c9cea",
        generator_sha="74cf5a49c63ed8d4d87717844bf14f79c28c9cea",
        official_package=True,
    ),
    # Released 2026.11.1 also includes the official Core pytest fixtures.
    # The tag is an immutable commit, so the wheel's provenance and embedded
    # Home Assistant version are verified by install_ha_test_plugin.py.
    "2026.11.1": GeneratedFixture(
        "2026.11.1",
        "0.13.370+eoai.ha2026.11.1.official.cd8a0dc69",
        "d8a0dc698c8946b44e455d904000db563cfbf1ba",
        generator_sha="d8a0dc698c8946b44e455d904000db563cfbf1ba",
        official_package=True,
    ),
    "2026.11.2": GeneratedFixture(
        "2026.11.2",
        "0.13.370+eoai.ha2026.11.2.official.cff5d56b8",
        "ff5d56b825a0fb66b03d01bc297d49e206cdaba3",
        generator_sha="ff5d56b825a0fb66b03d01bc297d49e206cdaba3",
        official_package=True,
    ),
    "2026.11.3": GeneratedFixture(
        "2026.11.3",
        "0.13.370+eoai.ha2026.11.3.official.c92da9f15",
        "92da9f154079459b9e547126f9bd9fce726de16a",
        generator_sha="92da9f154079459b9e547126f9bd9fce726de16a",
        official_package=True,
    ),
    "2026.12.0": GeneratedFixture(
        "2026.12.0",
        "0.13.370+eoai.ha2026.12.0.official.c75741423",
        "7574142344f54a1d052918c7ecb7c5172f2a7dcb",
        generator_sha="7574142344f54a1d052918c7ecb7c5172f2a7dcb",
        official_package=True,
    ),
    "2026.12.1": GeneratedFixture(
        "2026.12.1",
        "0.13.370+eoai.ha2026.12.1.official.c75c9cebd",
        "75c9cebdc3bfc891520c653592443fd8d13ca88c",
        generator_sha="75c9cebdc3bfc891520c653592443fd8d13ca88c",
        official_package=True,
    ),
    "2026.12.2": GeneratedFixture(
        "2026.12.2",
        "0.13.370+eoai.ha2026.12.2.official.c9bb855bb",
        "9bb855bb1b7c3ac0427c71e3f6a77af9b6a27dcd",
        generator_sha="9bb855bb1b7c3ac0427c71e3f6a77af9b6a27dcd",
        official_package=True,
    ),
    "2026.12.3": GeneratedFixture(
        "2026.12.3",
        "0.13.370+eoai.ha2026.12.3.official.c88cf139e",
        "88cf139e2cae5a6b00e7c4ee747b0cf28178b572",
        generator_sha="88cf139e2cae5a6b00e7c4ee747b0cf28178b572",
        official_package=True,
    ),
    "2026.12.4": GeneratedFixture(
        "2026.12.4",
        "0.13.370+eoai.ha2026.12.4.official.ccd52891c",
        "cd52891c1d391d0dcb625381e3a9462a06baab25",
        generator_sha="cd52891c1d391d0dcb625381e3a9462a06baab25",
        official_package=True,
    ),
    "2026.10.4": GeneratedFixture(
        "2026.10.4",
        "0.13.370+eoai.ha2026.10.4.gaacf4b5e.c357cae5c",
        "357cae5c598dfcd7a0ea7dc5b1facccd4ec6037b",
    ),
}


def _numeric_version(value: str) -> tuple[int, ...] | None:
    if not re.fullmatch(r"\d+(?:\.\d+)+", value):
        return None
    return tuple(int(part) for part in value.split("."))


def retry_delay(error: Exception, attempt: int) -> float | None:
    """Return bounded backoff for a transient read, respecting Retry-After."""
    if isinstance(error, HTTPError):
        if error.code not in {408, 429, 500, 502, 503, 504}:
            return None
        value = (error.headers or {}).get("Retry-After")
        if value:
            try:
                delay = (
                    int(value)
                    if value.isascii() and value.isdigit()
                    else (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
                )
            except (TypeError, ValueError, OverflowError):
                return None
            return max(attempt, delay) if delay <= 60 else None
        return 5 * attempt if error.code == 429 else attempt
    cause = error.reason if isinstance(error, URLError) else error
    if isinstance(cause, (TimeoutError, ConnectionResetError, ssl.SSLEOFError, IncompleteRead)):
        return attempt
    if isinstance(cause, socket.gaierror):
        return attempt if cause.errno == socket.EAI_AGAIN else None
    if isinstance(cause, OSError) and cause.errno in {
        errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN, errno.ECONNREFUSED,
    }:
        return attempt
    return None


def retry_read(read):
    """Retry a read twice. Always propagate the final original exception."""
    for attempt in range(1, 4):
        try:
            return read()
        except (OSError, IncompleteRead) as error:
            delay = retry_delay(error, attempt)
            if attempt == 3 or delay is None:
                raise
            if isinstance(error, HTTPError):
                error.close()
            print(f"Transient read failure. Retrying in {delay:g}s ({attempt}/2).", file=sys.stderr)
            sleep(delay)


def report_read_failure(error: Exception) -> None:
    """Signal only a terminal transient error, never a speculative worker failure."""
    if os.environ.get("GITHUB_OUTPUT") and retry_delay(error, 1) is not None:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print("transient_read=true", file=output)


def _get_json(url: str) -> dict[str, Any]:
    request = Request(url, headers={"User-Agent": "EOAI-CI-environment-resolver/1"})

    def fetch():
        with urlopen(request, timeout=20, context=_TLS_CONTEXT) as response:
            return json.load(response)

    return retry_read(fetch)


def resolve_ha_test_plugin(
    ha_version: str,
    project: dict[str, Any],
    get_release: Any = _get_json,
) -> str:
    """Find the highest non-yanked release whose metadata pins the requested HA."""
    releases = project.get("releases", {})
    candidates = []
    for version, files in releases.items():
        numeric = _numeric_version(version)
        if (
            numeric is None
            or not files
            or all(file.get("yanked", False) for file in files)
        ):
            continue
        candidates.append((numeric, version))

    # Bound speculative reads to one small batch. Consume results in descending
    # version order, retaining newest-exact selection and fail-closed metadata
    # errors for every release that the serial search would have inspected.
    ranked = sorted(candidates, reverse=True)
    with ThreadPoolExecutor(max_workers=8) as pool:
        for offset in range(0, len(ranked), 8):
            batch = ranked[offset : offset + 8]
            pending = [
                pool.submit(
                    get_release,
                    f"https://pypi.org/pypi/pytest-homeassistant-custom-component/{version}/json",
                )
                for _, version in batch
            ]
            for (_, version), result in zip(batch, pending, strict=True):
                metadata = result.result()["info"]
                for requirement in metadata.get("requires_dist") or []:
                    match = re.match(
                        r"^\s*homeassistant\s*==\s*([^;\s]+)",
                        requirement,
                        re.IGNORECASE,
                    )
                    if match and match.group(1) == ha_version:
                        return version

    if fixture := GENERATED_FIXTURES.get(ha_version):
        return fixture.plugin_version

    raise RuntimeError(
        f"No published pytest-homeassistant-custom-component release pins "
        f"Home Assistant {ha_version}."
    )


def main() -> int:
    if len(sys.argv) != 2:
        print(f"usage: {sys.argv[0]} <homeassistant-version>|--stable-version", file=sys.stderr)
        return 2
    ha_version = sys.argv[1]
    if ha_version == "--stable-version":
        version = _get_json("https://pypi.org/pypi/homeassistant/json")["info"]["version"]
        if not _numeric_version(version):
            raise ValueError("Invalid stable Home Assistant version")
        print(version)
        return 0
    project = _get_json(
        "https://pypi.org/pypi/pytest-homeassistant-custom-component/json"
    )
    print(resolve_ha_test_plugin(ha_version, project))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, IncompleteRead) as error:
        report_read_failure(error)
        raise
