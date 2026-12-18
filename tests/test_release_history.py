"""The release workflow verifies its previous published upgrade source."""

from io import BytesIO
import json
import sys
from urllib.error import HTTPError, URLError

import pytest

from ci import release_certification, release_history

LATEST = "https://api.github.com/repos/owner/repo/releases/latest"
LIST = "https://api.github.com/repos/owner/repo/releases?per_page=100&page="


@pytest.fixture
def release_api(monkeypatch):
    requests, delays = [], []
    errors: list[HTTPError] = []

    def install(*replies):
        pending = iter(replies)

        def read(request, timeout):
            assert request.get_header("Authorization") == "Bearer fixture-token"
            requests.append(request.full_url)
            reply = next(pending)
            if isinstance(reply, int):
                error = HTTPError(request.full_url, reply, "fixture", {}, BytesIO())
                errors.append(error)
                raise error
            if isinstance(reply, Exception):
                raise reply
            return BytesIO(json.dumps(reply).encode())

        monkeypatch.setattr(release_certification, "urlopen", read)
        monkeypatch.setattr(release_certification.time, "sleep", delays.append)
        monkeypatch.setattr(
            sys, "argv", ["release_history", "--repository", "owner/repo"]
        )
        monkeypatch.setenv("GH_TOKEN", "fixture-token")
        return requests, delays

    yield install
    # The CLI consumes the final error. Earlier retries also own their responses.
    assert all(error.closed for error in errors)


def test_release_history_retries_transient_failure_and_keeps_upgrade_tag(
    release_api, capsys
):
    requests, delays = release_api(502, {"tag_name": "6.8.4"})
    assert release_history.main() == 0
    assert capsys.readouterr().out == "6.8.4\n"
    assert requests == [LATEST, LATEST]
    assert delays == [5]


@pytest.mark.parametrize("releases", [[], [{"draft": True}]], ids=["empty", "drafts"])
def test_release_history_confirms_first_release(release_api, capsys, releases):
    requests, delays = release_api(404, releases)
    assert release_history.main() == 0
    assert capsys.readouterr().out == "\n"
    assert requests == [LATEST, LIST + "1"]
    assert delays == []


@pytest.mark.parametrize(
    "replies",
    [
        (401,),
        (403,),
        (404, 404),
        (429,) * 5,
        (503,) * 5,
        (URLError("fixture network failure"),),
        ({"tag_name": None},),
        (404, {"message": "unexpected shape"}),
        (404, [{"draft": False, "prerelease": True}]),
    ],
    ids=[
        "unauthorized",
        "forbidden",
        "hidden-repository",
        "rate-limit",
        "server-outage",
        "transport",
        "invalid-latest",
        "invalid-listing",
        "published-prerelease",
    ],
)
def test_release_history_fails_closed_without_confirmed_release_state(
    release_api, capsys, replies
):
    requests, delays = release_api(*replies)
    assert release_history.main() == 1
    assert len(requests) == len(replies)
    assert delays == ([5, 10, 20, 30] if len(replies) == 5 else [])
    output = capsys.readouterr()
    assert output.out == ""
    assert "Could not verify the previous published release" in output.err


def test_release_history_checks_pages_beyond_the_first_drafts(release_api, capsys):
    requests, _ = release_api(404, [{"draft": True}] * 100, [{"draft": False}])
    assert release_history.main() == 1
    assert requests == [LATEST, LIST + "1", LIST + "2"]
    assert "Published releases exist" in capsys.readouterr().err
