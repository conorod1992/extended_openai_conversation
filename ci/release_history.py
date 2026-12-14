"""Verify the latest published release before preparing upgrade acceptance."""

import argparse
from contextlib import suppress
import os
import sys
from urllib.error import HTTPError

from .release_certification import GitHubActions


def latest_published_release(actions: GitHubActions) -> str | None:
    """Return a release tag, or establish that no published release exists."""
    try:
        latest = actions.get("releases/latest")
    except HTTPError as error:
        if error.code != 404:
            raise
        error.close()
    else:
        tag = latest.get("tag_name") if isinstance(latest, dict) else None
        if not isinstance(tag, str) or not tag.strip():
            raise RuntimeError("Latest published release has no valid tag")
        return tag

    # A missing latest release can also be hidden access or an existing
    # release GitHub does not consider latest. Check the listing as well.
    for page in range(1, 11):
        releases: object = actions.get("releases", per_page=100, page=page)
        if not isinstance(releases, list) or any(
            not isinstance(release, dict) or type(release.get("draft")) is not bool
            for release in releases
        ):
            raise RuntimeError("Published-release listing is invalid")
        if any(not release["draft"] for release in releases):
            raise RuntimeError("Published releases exist without a latest release")
        if len(releases) < 100:
            return None
    raise RuntimeError("Could not verify the complete published-release listing")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    args = parser.parse_args()
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        parser.error("GH_TOKEN or GITHUB_TOKEN is required")
    try:
        tag = latest_published_release(GitHubActions(args.repository, token))
    except (OSError, RuntimeError, ValueError) as error:
        if isinstance(error, HTTPError):
            # The CLI consumes the final error. Preserve the original failure.
            with suppress(OSError):
                error.close()
        print(
            f"Could not verify the previous published release: {error}", file=sys.stderr
        )
        return 1
    print(tag or "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
