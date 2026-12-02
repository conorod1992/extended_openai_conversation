"""Resolve one immutable Home Assistant dev source for a validation cohort."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from time import sleep


def _github_dev_ref() -> str | None:
    """Use GitHub's authenticated ref lookup when running in Actions."""
    if not os.environ.get("GH_TOKEN"):
        return None
    try:
        result = subprocess.run(
            ["gh", "api", "repos/home-assistant/core/git/ref/heads/dev"],
            check=True,
            capture_output=True,
            text=True,
            timeout=20,
        )
        ref = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if not isinstance(ref, dict) or ref.get("ref") != "refs/heads/dev":
        return None
    commit = ref.get("object")
    if not isinstance(commit, dict) or commit.get("type") != "commit":
        return None
    sha = commit.get("sha")
    return sha if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) else None


def resolve_ha_dev_sha(requested: str = "") -> str:
    """Honor an explicit pin without consulting the moving branch."""
    sha = requested or _github_dev_ref()
    if sha is None:
        for attempt in range(3):
            try:
                result = subprocess.run(
                    [
                        "git",
                        "ls-remote",
                        "https://github.com/home-assistant/core.git",
                        "refs/heads/dev",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                break
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                if attempt == 2:
                    raise
                sleep(5 * (attempt + 1))
        fields = result.stdout.split()
        if len(fields) != 2 or fields[1] != "refs/heads/dev":
            raise ValueError(
                "Home Assistant dev resolution did not return one branch SHA"
            )
        sha = fields[0]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError(
            "Home Assistant dev SHA must be a full lowercase 40-character commit"
        )
    return sha


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sha", default="")
    args = parser.parse_args()
    print(resolve_ha_dev_sha(args.sha))
