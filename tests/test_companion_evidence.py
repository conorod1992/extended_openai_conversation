"""An app screenshot or another assistant's name cannot certify a save."""

from copy import deepcopy
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from ci.browser_http import require_local_listener, write_local_http_config
from ci.companion_app_server import DOMAIN, main, write_configuration
from ci.companion_evidence import verify_saved_assistant


@pytest.fixture
def companion(tmp_path):
    (tmp_path / "companion-ready.json").write_text(
        json.dumps(
            {
                "entry_id": "provider",
                "subentry_id": "intended",
                "sibling_id": "other",
                "sibling_digest": sha256(
                    b'{"max_tokens":1234,"read_only":true}'
                ).hexdigest(),
            }
        )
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
        "subentries": [
            assistant,
            {
                "subentry_id": "other",
                "subentry_type": "conversation",
                "title": "Visiting assistant",
                "data": {"read_only": True, "max_tokens": 1234},
            },
        ],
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
        "missing_sibling",
        "ambiguous_sibling",
        "also_renamed_sibling",
        "changed_sibling_settings",
        "sibling_changed_type",
        "sibling_recreated",
        "sibling_bad_data",
        "unexpected_copy",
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
    elif change == "missing_sibling":
        entry["subentries"].pop()
    elif change == "ambiguous_sibling":
        entry["subentries"].append(deepcopy(entry["subentries"][1]))
    elif change == "also_renamed_sibling":
        entry["subentries"][1]["title"] = "After"
    elif change == "changed_sibling_settings":
        entry["subentries"][1]["data"]["read_only"] = False
    elif change == "sibling_changed_type":
        entry["subentries"][1]["subentry_type"] = "ai_task"
    elif change == "sibling_recreated":
        entry["subentries"][1]["subentry_id"] = "replacement"
    elif change == "sibling_bad_data":
        entry["subentries"][1]["data"] = None
    elif change == "unexpected_copy":
        entry["subentries"].append({**assistant, "subentry_id": "duplicate"})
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


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("sibling_id", None),
        ("sibling_id", "intended"),
        ("sibling_id", []),
        ("sibling_id", " "),
        ("sibling_digest", ""),
        ("sibling_digest", "x" * 64),
        ("sibling_digest", 99),
    ],
)
def test_sibling_must_be_identified_before_certifying_the_edit(
    tmp_path, companion, name, value
):
    path, entry = companion
    _write(path, [entry])
    meta = tmp_path / "companion-ready.json"
    ready = json.loads(meta.read_text())
    ready[name] = value
    meta.write_text(json.dumps(ready))
    with pytest.raises(SystemExit, match="identify"):
        verify_saved_assistant(tmp_path, "After", timeout=0)


@pytest.mark.parametrize("classic", [True, False])
def test_disposable_companion_login_is_only_available_locally(tmp_path, classic):
    write_configuration(tmp_path, classic_dashboard=classic)
    write_local_http_config(tmp_path, 8123)
    cfg = yaml.safe_load((tmp_path / "configuration.yaml").read_text())
    assert "http" not in cfg
    data = json.loads((tmp_path / ".storage/http").read_text())["data"]
    assert data["stable"]["server_host"] == ["127.0.0.1"]
    assert data["stable"]["server_port"] == 8123
    assert data["pending"] is None
    with pytest.raises(FileExistsError):
        write_local_http_config(tmp_path, 8123)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("server_host", None),
        ("server_host", ["127.0.0.1", "::"]),
        ("server_port", 80),
        ("stable", {}),
        ("stable", {"server_host": ["127.0.0.1"], "server_port": 80}),
        ("pending", {}),
        ("revert_deadline", 1),
    ],
)
async def test_fixed_login_requires_a_permanent_local_listener(
    monkeypatch, field, value
):
    listener = SimpleNamespace(server_host=["127.0.0.1"], server_port=8123)
    hass = SimpleNamespace(http=listener)
    store = SimpleNamespace(
        stable=vars(listener).copy(), pending=None, revert_deadline=None
    )
    monkeypatch.setattr(
        "homeassistant.components.http.config.async_get_and_load_store",
        AsyncMock(return_value=store),
    )
    await require_local_listener(hass, 8123)
    setattr(listener if hasattr(listener, field) else store, field, value)
    with pytest.raises(RuntimeError, match="confirmed local"):
        await require_local_listener(hass, 8123)


@pytest.mark.parametrize("legacy", [False, True])
async def test_browser_restart_rechecks_the_listener_before_reusing_auth(
    tmp_path, monkeypatch, legacy
):
    from tests_real_ha.test_browser_process_restart_acceptance import (
        _AUTH_FILE,
        _ensure_browser_auth,
        _write_browser_configuration,
    )

    if legacy:
        monkeypatch.setattr("homeassistant.const.MAJOR_VERSION", 2026)
        monkeypatch.setattr("homeassistant.const.MINOR_VERSION", 7)
    port = 47301
    _write_browser_configuration(
        tmp_path, port, "Local test", time_zone="Europe/Dublin"
    )
    config = yaml.safe_load((tmp_path / "configuration.yaml").read_text())
    assert config["homeassistant"]["time_zone"] == "Europe/Dublin"
    listener = SimpleNamespace(server_host=["127.0.0.1"], server_port=port)
    path = tmp_path / ".storage/http"
    if legacy:
        assert not path.exists()
        assert config["http"] == {"server_host": "127.0.0.1", "server_port": port}
    else:
        assert "http" not in config
        data = json.loads(path.read_text())["data"]
        assert data["pending"] is None
        assert data["stable"]["server_host"] == ["127.0.0.1"]
        assert data["stable"]["server_port"] == port
        store = SimpleNamespace(
            stable=data["stable"], pending=None, revert_deadline=None
        )
        monkeypatch.setattr(
            "homeassistant.components.http.config.async_get_and_load_store",
            AsyncMock(return_value=store),
        )

    hass = SimpleNamespace(http=listener)
    (tmp_path / _AUTH_FILE).write_text("existing test credentials")
    await _ensure_browser_auth(hass, tmp_path, port)
    listener.server_port = 8123
    with pytest.raises(RuntimeError, match="confirmed local"):
        await _ensure_browser_auth(hass, tmp_path, port)
    assert (tmp_path / _AUTH_FILE).read_text() == "existing test credentials"


async def test_companion_fixture_will_not_reuse_a_profile(tmp_path):
    config = tmp_path / "configuration.yaml"
    config.write_text("http:")
    with pytest.raises(RuntimeError, match="empty directory"):
        await main(tmp_path, tmp_path / "component", tmp_path / "ready")
    assert list(tmp_path.iterdir()) == [config]
    assert config.read_text() == "http:"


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
            entry["subentries"].reverse()
            entry["subentries"].insert(
                0, {"subentry_id": "task", "subentry_type": "ai_task"}
            )
            _write(path, [{"entry_id": "different"}, entry])

    monkeypatch.setattr("ci.companion_evidence.time.sleep", advance)
    verify_saved_assistant(tmp_path, "After")
    assert len(sleeps) == 3
