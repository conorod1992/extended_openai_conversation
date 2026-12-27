"""An app screenshot or another assistant's name cannot certify a save."""

from copy import deepcopy
import json

import pytest

from ci.companion_app_server import DOMAIN
from ci.companion_evidence import verify_saved_assistant


@pytest.fixture
def companion(tmp_path):
    (tmp_path / "companion-ready.json").write_text(
        json.dumps({"entry_id": "provider", "subentry_id": "intended"})
    )
    path = tmp_path / "companion-ha/.storage/core.config_entries"
    path.parent.mkdir(parents=True)
    assistant = {
        "subentry_id": "intended",
        "subentry_type": "conversation",
        "title": "After",
    }
    entry = {
        "entry_id": "provider",
        "domain": DOMAIN,
        "data": {"api_key": "do-not-log-this"},
        "subentries": [assistant],
    }
    return path, entry


def _write(path, entries):
    path.write_text(json.dumps({"data": {"entries": entries}}))


@pytest.mark.parametrize(
    "change",
    [
        "wrong_assistant",
        "wrong_type",
        "wrong_provider",
        "wrong_domain",
        "ambiguous_entry",
        "ambiguous_assistant",
        "stale",
        "malformed",
    ],
)
def test_requires_exact_saved_assistant_identity(tmp_path, companion, change):
    path, entry = companion
    assistant = entry["subentries"][0]
    entries = [entry]
    if change == "wrong_assistant":
        entry["subentries"].append({**assistant, "subentry_id": "other"})
        assistant["title"] = "Before"
    elif change == "wrong_type":
        assistant["subentry_type"] = "ai_task"
    elif change == "wrong_provider":
        entry["entry_id"] = "other"
    elif change == "wrong_domain":
        entry["domain"] = "other"
    elif change == "ambiguous_entry":
        entries.append(deepcopy(entry))
    elif change == "ambiguous_assistant":
        entry["subentries"].append(dict(assistant))
    elif change == "stale":
        assistant["title"] = "Before"
    else:
        entry["subentries"] = None
    _write(path, entries)
    with pytest.raises(SystemExit, match="on disk") as exc:
        verify_saved_assistant(tmp_path, "After", timeout=0)
    assert "do-not-log-this" not in str(exc.value)


@pytest.mark.parametrize("ready", ["", "{}", '{"entry_id":"a","subentry_id":null}'])
def test_unknown_identity_cannot_certify_any_entry(tmp_path, ready):
    (tmp_path / "companion-ready.json").write_text(ready)
    with pytest.raises(SystemExit, match="identify"):
        verify_saved_assistant(tmp_path, "After", timeout=0)


def test_allows_delayed_storage_and_reordered_subentries(
    tmp_path, companion, monkeypatch
):
    path, entry = companion
    sleeps = []

    def advance(_):
        sleeps.append(1)
        if len(sleeps) == 1:
            path.write_text("{")
        elif len(sleeps) == 2:
            before = deepcopy(entry)
            before["subentries"][0]["title"] = "Before"
            _write(path, [before])
        else:
            entry["subentries"].insert(0, {"subentry_id": "other"})
            _write(path, [{"entry_id": "different"}, entry])

    monkeypatch.setattr("ci.companion_evidence.time.sleep", advance)
    verify_saved_assistant(tmp_path, "After")
    assert len(sleeps) == 3
