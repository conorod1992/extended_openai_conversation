"""Regressions for safe add_automation writes to automations.yaml."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from custom_components.extended_openai_conversation_responses.functions import native
from custom_components.extended_openai_conversation_responses.functions.native import (
    NativeFunction,
    _append_automation_atomic,
    _restore_automation_file,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.yaml import load_yaml
from tests.lock_probe import LockProbe


async def _disable_automation_validation(monkeypatch) -> None:
    monkeypatch.setattr(
        native,
        "_async_validate_automation",
        AsyncMock(),
    )


def test_adding_first_automation_preserves_comments_in_empty_list(tmp_path):
    path = tmp_path / "automations.yaml"
    path.write_text(
        "# Keep instructions\n--- [\n  # Inside the list\n] # Original list\n...\n",
        encoding="utf-8",
    )
    record = {"id": "first", "alias": "First automation"}
    _append_automation_atomic(path, record)
    updated = path.read_text(encoding="utf-8")
    assert yaml.safe_load(updated) == [record]
    for text in ("# Keep instructions", "# Inside the list", "# Original list"):
        assert text in updated


@pytest.mark.parametrize(
    "document",
    ["[ ]", "--- [ ]", "[\n  \n  ]"],
    ids=["inline", "explicit-document", "multiline"],
)
def test_adding_first_automation_to_whitespace_only_flow_list(tmp_path, document):
    path = tmp_path / "automations.yaml"
    path.write_text(document, encoding="utf-8")
    record = {"id": "first", "alias": "First automation", "triggers": [], "actions": []}
    previous, _, updated = _append_automation_atomic(path, record)
    assert previous == document
    assert yaml.safe_load(updated) == [record]
    assert path.read_text(encoding="utf-8") == updated


def _symlink(path: Path, target: Path) -> None:
    try:
        path.symlink_to(target)
    except OSError as err:
        if os.name == "nt" and getattr(err, "winerror", None) == 1314:
            pytest.skip("Windows requires Developer Mode or symlink privileges")
        raise


@pytest.mark.parametrize("link_kind", ["absolute", "relative", "chain"])
@pytest.mark.parametrize("target_exists", [False, True])
@pytest.mark.parametrize("reload_fails", [False, True])
async def test_symlinked_automation_target_survives_write_and_rollback(
    hass, tmp_path, monkeypatch, link_kind, target_exists, reload_fails
):
    await _disable_automation_validation(monkeypatch)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    hass.config.config_dir = str(config_dir)
    target = tmp_path / "shared" / "rules.yaml"
    target.parent.mkdir()
    original = "# Shared automations\n- id: existing\n  alias: Existing\n"
    if target_exists:
        target.write_text(original, encoding="utf-8")
    path = config_dir / "automations.yaml"
    if link_kind == "chain":
        intermediate = config_dir / "shared-automations.yaml"
        _symlink(intermediate, target)
        _symlink(path, Path(intermediate.name))
    else:
        _symlink(
            path,
            target
            if link_kind == "absolute"
            else Path(os.path.relpath(target, config_dir)),
        )
    original_link = path.readlink()
    reloads = 0
    destinations = []
    replace = native.os.replace
    link = native.os.link

    def record_replace(source, destination):
        destinations.append(Path(destination))
        return replace(source, destination)

    def record_link(source, destination, **kwargs):
        destination = Path(destination)
        if destination.name.startswith(".eoai-recovery-"):
            assert Path(source) == target
            assert destination.parent == target.parent
        else:
            destinations.append(destination)
        return link(source, destination, **kwargs)

    monkeypatch.setattr(native.os, "replace", record_replace)
    monkeypatch.setattr(native.os, "link", record_link)

    async def reload(*args, **kwargs):
        nonlocal reloads
        reloads += 1
        if reload_fails and reloads == 1:
            raise HomeAssistantError("reload failed")
        saved = (
            yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else []
        )
        hass.data[native.automation.DOMAIN] = SimpleNamespace(
            entities=[SimpleNamespace(unique_id=item["id"]) for item in saved]
        )

    hass.services.async_call = AsyncMock(side_effect=reload)
    call = NativeFunction().add_automation(
        hass,
        {},
        {"automation_config": "alias: New\ntriggers: []\nactions: []\n"},
        None,
        [],
    )
    if reload_fails:
        with pytest.raises(HomeAssistantError, match="reload failed"):
            await call
    else:
        assert await call == "Success"
    assert path.is_symlink()
    assert path.readlink() == original_link
    if link_kind == "chain":
        assert intermediate.is_symlink()
    assert destinations and all(destination == target for destination in destinations)
    if reload_fails:
        assert target.exists() is target_exists
        if target_exists:
            assert target.read_text(encoding="utf-8") == original
        hass.bus.async_fire.assert_not_called()
    else:
        saved = yaml.safe_load(target.read_text(encoding="utf-8"))
        assert [item["alias"] for item in saved] == (
            ["Existing", "New"] if target_exists else ["New"]
        )
        assert path.read_bytes() == target.read_bytes()
        hass.bus.async_fire.assert_called_once()
    assert not list(target.parent.glob(".*.tmp-*"))
    assert not list(target.parent.glob(".eoai-recovery-*"))


async def test_symlink_rollback_keeps_the_original_canonical_destination(
    hass, tmp_path, monkeypatch
):
    await _disable_automation_validation(monkeypatch)
    path = Path(hass.config.config_dir) / "automations.yaml"
    first, second = tmp_path / "first.yaml", tmp_path / "second.yaml"
    original = "- id: first\n  alias: First\n"
    other = "- id: second\n  alias: Second\n"
    first.write_text(original, encoding="utf-8")
    second.write_text(other, encoding="utf-8")
    _symlink(path, first)
    reloads = 0

    async def reload(*args, **kwargs):
        nonlocal reloads
        reloads += 1
        if reloads == 1:
            path.unlink()
            _symlink(path, second)
            raise HomeAssistantError("initial reload failed")

    hass.services.async_call = AsyncMock(side_effect=reload)
    with pytest.raises(HomeAssistantError, match="initial reload failed"):
        await NativeFunction().add_automation(
            hass,
            {},
            {"automation_config": "alias: New\ntriggers: []\nactions: []\n"},
            None,
            [],
        )
    assert path.is_symlink() and path.resolve() == second
    assert first.read_text(encoding="utf-8") == original
    assert second.read_text(encoding="utf-8") == other
    assert reloads == 2
    hass.bus.async_fire.assert_not_called()


@pytest.mark.parametrize("component_present", [False, True])
@pytest.mark.parametrize("file_exists", [False, True])
async def test_unloaded_automation_rolls_back_without_success(
    hass, monkeypatch, component_present, file_exists
):
    await _disable_automation_validation(monkeypatch)
    path = Path(hass.config.config_dir, "automations.yaml")
    original = "- id: existing\n  alias: Existing\n"
    if file_exists:
        path.write_text(original)
    if component_present:
        hass.data[native.automation.DOMAIN] = SimpleNamespace(entities=[])
    hass.services.async_call = AsyncMock()
    with pytest.raises(HomeAssistantError, match="not loaded.*automations.yaml"):
        await NativeFunction().add_automation(
            hass,
            {},
            {"automation_config": "alias: New\ntriggers: []\nactions: []\n"},
            None,
            [],
        )
    assert path.exists() is file_exists
    if file_exists:
        assert path.read_text() == original
    assert hass.services.async_call.await_count == 2
    hass.bus.async_fire.assert_not_called()


async def test_concurrent_add_automation_calls_preserve_both_entries(
    hass, monkeypatch
) -> None:
    await _disable_automation_validation(monkeypatch)
    function = NativeFunction()

    probe = LockProbe(asyncio.Lock())
    hass.data[native._AUTOMATION_WRITE_LOCK_KEY] = probe
    reload_entered = asyncio.Event()
    release_reload = asyncio.Event()
    reloads = []
    original_append = native._append_automation_atomic
    writes = []

    def append(*args):
        writes.append(args)
        return original_append(*args)

    async def reload(*args, **kwargs):
        reloads.append(args)
        if len(reloads) == 1:
            reload_entered.set()
            await release_reload.wait()
        document = yaml.safe_load(
            Path(hass.config.config_dir, "automations.yaml").read_text()
        )
        hass.data[native.automation.DOMAIN] = SimpleNamespace(
            entities=[SimpleNamespace(unique_id=item["id"]) for item in document]
        )

    monkeypatch.setattr(native, "_append_automation_atomic", append)
    hass.services.async_call = AsyncMock(side_effect=reload)
    first = asyncio.create_task(
        function.add_automation(
            hass,
            {"name": "add_automation"},
            {"automation_config": "alias: First\ntriggers: []\nactions: []\n"},
            None,
            [],
        )
    )
    await asyncio.wait_for(reload_entered.wait(), timeout=5)
    assert await probe.next_attempt() is first
    second = asyncio.create_task(
        function.add_automation(
            hass,
            {"name": "add_automation"},
            {"automation_config": "alias: Second\ntriggers: []\nactions: []\n"},
            None,
            [],
        )
    )
    try:
        assert await probe.next_attempt() is second
        assert not second.done()
        assert len(writes) == len(reloads) == 1
    finally:
        release_reload.set()
        await asyncio.gather(first, second)
    assert len(writes) == len(reloads) == 2

    document = yaml.safe_load(
        Path(hass.config.config_dir, "automations.yaml").read_text()
    )
    assert [item["alias"] for item in document] == ["First", "Second"]
    assert len({item["id"] for item in document}) == 2


def test_append_aborts_when_external_writer_changes_file_before_replace(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "automations.yaml"
    original = "- id: existing\n  alias: Existing\n"
    external = "- id: external\n  alias: External edit\n"
    path.write_text(original, encoding="utf-8")
    real_fsync = native.os.fsync
    changed = False

    def fsync_and_external_edit(fd: int) -> None:
        nonlocal changed
        real_fsync(fd)
        if not changed:
            changed = True
            path.write_text(external, encoding="utf-8")

    monkeypatch.setattr(native.os, "fsync", fsync_and_external_edit)

    with pytest.raises(HomeAssistantError, match="changed.*please retry"):
        _append_automation_atomic(
            path,
            {"id": "ours", "alias": "Our automation", "triggers": [], "actions": []},
        )

    assert path.read_text(encoding="utf-8") == external


def test_rollback_refuses_to_overwrite_external_edit(tmp_path) -> None:
    path = tmp_path / "automations.yaml"
    previous = "- id: previous\n"
    written = "- id: previous\n- id: ours\n"
    external = "- id: external\n"
    path.write_text(external, encoding="utf-8")

    with pytest.raises(HomeAssistantError, match="changed.*please retry"):
        _restore_automation_file(path, previous, written)

    assert path.read_text(encoding="utf-8") == external


async def test_reload_failure_restores_original_file(hass, monkeypatch) -> None:
    await _disable_automation_validation(monkeypatch)
    path = Path(hass.config.config_dir, "automations.yaml")
    original = "- id: existing\n  alias: Existing\n"
    path.write_text(original, encoding="utf-8")
    hass.services.async_call = AsyncMock(
        side_effect=[RuntimeError("reload failed"), None]
    )

    with pytest.raises(RuntimeError, match="reload failed"):
        await NativeFunction().add_automation(
            hass,
            {"name": "add_automation"},
            {"automation_config": "alias: New\ntriggers: []\nactions: []\n"},
            None,
            [],
        )

    assert path.read_text(encoding="utf-8") == original
    assert hass.services.async_call.await_count == 2


async def test_reload_failure_preserves_external_edit_during_rollback(
    hass, monkeypatch
) -> None:
    await _disable_automation_validation(monkeypatch)
    path = Path(hass.config.config_dir, "automations.yaml")
    path.write_text("- id: existing\n  alias: Existing\n", encoding="utf-8")
    external = "- id: external\n  alias: External edit\n"
    calls = 0

    async def reload_with_external_edit(*args, **kwargs) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            path.write_text(external, encoding="utf-8")
            raise RuntimeError("reload failed")

    hass.services.async_call = AsyncMock(side_effect=reload_with_external_edit)

    with pytest.raises(HomeAssistantError, match="rollback.*eoai-recovery"):
        await NativeFunction().add_automation(
            hass,
            {"name": "add_automation"},
            {"automation_config": "alias: New\ntriggers: []\nactions: []\n"},
            None,
            [],
        )

    assert path.read_text(encoding="utf-8") == external
    assert hass.services.async_call.await_count == 1
    (recovery,) = path.parent.glob(".eoai-recovery-*")
    assert recovery.read_bytes() == b"- id: existing\n  alias: Existing\n"


@pytest.fixture(autouse=True)
def authenticated_automation_admin(hass):
    from types import SimpleNamespace

    from custom_components.extended_openai_conversation_responses.ha_permissions import (
        bind_active_ha_context,
    )
    from homeassistant.core import Context

    hass.auth.async_get_user = AsyncMock(
        return_value=SimpleNamespace(is_active=True, is_admin=True)
    )
    with bind_active_ha_context(Context(user_id="admin")):
        yield


async def test_automation_update_finishes_before_propagating_cancellation() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    completed = False

    async def operation() -> str:
        nonlocal completed
        started.set()
        await release.wait()
        completed = True
        return "automation_id"

    task = asyncio.create_task(native._async_settle_automation_update(operation()))
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)

    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert completed


@pytest.mark.parametrize(
    ("document", "closing"),
    [
        ("---\n- &id001 {id: first} # Entry\n# Keep instructions\n...\n# Footer\n", "...\n# Footer\n"),
        ("---\n  - &id001 {id: first} # Entry\n# Keep instructions\n", ""),
        ("--- [\n  &id001 {id: first}, # Entry\n  # Keep instructions\n] # Footer\n", "] # Footer\n"),
        ("--- [\n  &id001 {id: first} # Entry\n  # Keep instructions\n] # Footer\n", "] # Footer\n"),
    ],
    ids=["document-end", "indented-block", "flow-trailing-comma", "flow"],
)
def test_append_automation_preserves_nonempty_yaml_document(tmp_path, document, closing):
    path = tmp_path / "automations.yaml"
    path.write_text(document, encoding="utf-8")
    reused = ["step"]
    record = {"id": "second", "alias": "Line one\nLine two", "actions": reused, "triggers": reused}
    previous, _, updated = _append_automation_atomic(path, record)
    assert previous == document
    assert updated.startswith(document.removesuffix(closing) if closing else document)
    assert updated.endswith(closing)
    assert yaml.safe_load(updated) == [{"id": "first"}, record]


@pytest.mark.parametrize(
    "scalar",
    ["| # Keep this comment\n    away", ">+2 # Keep this comment\n    away\n    "],
    ids=["literal-clip", "folded-keep"],
)
def test_append_preserves_existing_eof_block_scalar(tmp_path, scalar):
    path = tmp_path / "automations.yaml"
    original = f"- id: first\n  alias: &label {scalar}"
    path.write_text(original, encoding="utf-8")
    existing = load_yaml(str(path))[0]
    next_entry = {"id": "second", "alias": "New automation"}

    previous, _, updated = _append_automation_atomic(path, next_entry)

    assert previous == original
    assert "# Keep this comment" in updated
    assert "alias: &label" in updated
    assert load_yaml(str(path)) == [existing, next_entry]


@pytest.mark.parametrize(
    ("document", "reason"),
    [
        ("alias: Not a list\n", "must contain a list"),
        ("- alias: [broken", "Existing automations YAML is invalid"),
        ("---\n...\n", "must contain a list"),
    ],
)
def test_non_appendable_document_preserves_original_bytes(tmp_path, document, reason):
    path = tmp_path / "automations.yaml"
    path.write_bytes(document.encode())
    with pytest.raises(HomeAssistantError, match=reason):
        _append_automation_atomic(path, {"alias": "New"})
    assert path.read_bytes() == document.encode()


@pytest.mark.parametrize("invalid", ["- alias: [", "# no new record\n"])
def test_failed_serialization_is_detected_before_replacing_automations(
    tmp_path, monkeypatch, invalid
):
    path = tmp_path / "automations.yaml"
    original = b"- alias: Original\n"
    path.write_bytes(original)
    monkeypatch.setattr(native, "dump_yaml", lambda *args, **kwargs: invalid)
    with pytest.raises(HomeAssistantError, match="Unable to append"):
        _append_automation_atomic(path, {"alias": "New"})
    assert path.read_bytes() == original


async def test_reload_and_rollback_failure_reports_unrestored_file(hass, monkeypatch):
    await _disable_automation_validation(monkeypatch)
    path = Path(hass.config.config_dir, "automations.yaml")
    path.write_bytes(b"- alias: Original\n")
    hass.services.async_call = AsyncMock(side_effect=RuntimeError("reload failed"))

    def fail_restore(*args):
        raise OSError("rollback failed")

    monkeypatch.setattr(native, "_restore_automation_file", fail_restore)
    with pytest.raises(OSError, match="rollback failed"):
        await NativeFunction().add_automation(
            hass,
            {"name": "add_automation"},
            {"automation_config": "alias: New\ntriggers: []\nactions: []\n"},
            None,
            [],
        )
    assert [item["alias"] for item in yaml.safe_load(path.read_bytes())] == [
        "Original",
        "New",
    ]
    hass.services.async_call.assert_awaited_once()


async def test_cancellation_waits_for_cancelled_reload_to_settle():
    entered = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def reload():
        entered.set()
        await release.wait()
        finished.set()
        raise asyncio.CancelledError

    owner = asyncio.create_task(native._async_settle_automation_update(reload()))
    await entered.wait()
    owner.cancel()
    await asyncio.sleep(0)
    assert not owner.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert finished.is_set()


@pytest.mark.parametrize(
    ("origin", "change", "failure"),
    [
        ("native", "none", None),
        ("native", "admin", "active Home Assistant administrator"),
        ("composite", "access", "Function Tool grant revoked"),
        ("native", "expiry", "outside its execution window"),
        ("composite", "expiry", None),
    ],
    ids=[
        "native-within-window",
        "admin-revoked",
        "workflow-access-revoked",
        "expired-at-write",
        "workflow-already-started",
    ],
)
async def test_scheduled_automation_rechecks_after_write_lock(
    hass, monkeypatch, origin, change, failure
):
    """The start deadline applies to a whole workflow, access to each write."""
    from datetime import timedelta

    from custom_components.extended_openai_conversation_responses import delayed_tools
    from homeassistant.core import Context
    from homeassistant.util import dt as dt_util

    await _disable_automation_validation(monkeypatch)
    path = Path(hass.config.config_dir, "automations.yaml")
    original = b"# existing file\n[]\n"
    path.write_bytes(original)
    probe = LockProbe(asyncio.Lock())
    hass.data[native._AUTOMATION_WRITE_LOCK_KEY] = probe
    now = dt_util.utcnow()
    expires = now + timedelta(minutes=1)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    allowed = True

    def require_access():
        if not allowed:
            raise HomeAssistantError("Function Tool grant revoked")

    async def reload(*args, **kwargs):
        [record] = yaml.safe_load(path.read_text())
        hass.data[native.automation.DOMAIN] = SimpleNamespace(
            entities=[SimpleNamespace(unique_id=record["id"])]
        )

    hass.services.async_call = AsyncMock(side_effect=reload)
    claimed = delayed_tools.DelayedExecutionContext(
        Context(user_id="owner"),
        None,
        origin,
        now,
        expires.isoformat(),
        require_current_access=require_access,
    )
    async with probe.lock:
        pending = asyncio.create_task(
            NativeFunction().execute(
                hass,
                {"name": "add_automation"},
                {"automation_config": "alias: New\ntriggers: []\nactions: []\n"},
                claimed,
                [],
            )
        )
        assert await probe.next_attempt() is pending
        hass.auth.async_get_user.assert_awaited_once_with("owner")
        if change == "admin":
            hass.auth.async_get_user.return_value = SimpleNamespace(
                is_active=True, is_admin=False
            )
        elif change == "access":
            allowed = False
        elif change == "expiry":
            now = expires

    if failure:
        with pytest.raises(HomeAssistantError, match=failure):
            await pending
        assert path.read_bytes() == original
        hass.services.async_call.assert_not_awaited()
        hass.bus.async_fire.assert_not_called()
    else:
        assert await pending == "Success"
        assert yaml.safe_load(path.read_text())[0]["alias"] == "New"
        hass.services.async_call.assert_awaited_once()
        hass.bus.async_fire.assert_called_once()
    assert hass.auth.async_get_user.await_count == 2
    hass.auth.async_get_user.assert_awaited_with("owner")


@pytest.mark.parametrize("operation", ["create", "append", "rollback", "remove"])
@pytest.mark.parametrize("edit", ["in_place", "replace"])
def test_editor_immediately_after_comparison_keeps_its_file(
    tmp_path, monkeypatch, operation, edit
):
    """Cover both directions of the original compare-to-publish race."""
    path = tmp_path / "automations.yaml"
    previous = "- id: first\n"
    current = previous + "- id: ours\n"
    external = b"# Edited elsewhere\r\n- id: editor\r\n"
    if operation != "create":
        path.write_text(
            previous if operation == "append" else current, encoding="utf-8"
        )
    compare = native._assert_automation_file_unchanged
    edits = []

    def edit_after_comparison(target, expected):
        compare(target, expected)
        edits.append(target)
        if edit == "replace":
            staging = tmp_path / "editor.tmp"
            staging.write_bytes(external)
            staging.replace(target)
        else:
            target.write_bytes(external)

    monkeypatch.setattr(
        native, "_assert_automation_file_unchanged", edit_after_comparison
    )
    with pytest.raises(HomeAssistantError, match="changed.*Review"):
        if operation in ("create", "append"):
            _append_automation_atomic(path, {"id": "ours"})
        else:
            _restore_automation_file(
                path, None if operation == "remove" else previous, current
            )
    assert edits == [path]
    assert path.read_bytes() == external
    assert [item for item in tmp_path.iterdir() if item.is_file()] == [path]


@pytest.mark.parametrize("remove", [False, True])
def test_atomic_editor_while_pinned_revision_is_checked(tmp_path, monkeypatch, remove):
    """Replacing or removing the path must invalidate a successful content read."""
    path = tmp_path / "automations.yaml"
    path.write_bytes(b"- id: first\n")
    read = native._read_optional_text

    def change_destination(target):
        result = read(target)
        if target != path:
            if remove:
                path.unlink()
            else:
                editor = tmp_path / "replacement"
                editor.write_bytes(b"- id: other\n")
                editor.replace(path)
        return result

    monkeypatch.setattr(native, "_read_optional_text", change_destination)
    with pytest.raises(HomeAssistantError, match="changed"):
        _append_automation_atomic(path, {"id": "ours"})
    if remove:
        assert not path.exists()
    else:
        assert path.read_bytes() == b"- id: other\n"
    assert not list(tmp_path.glob(".*"))


@pytest.mark.parametrize("operation", ["append", "rollback", "remove"])
def test_in_place_edit_at_publication_leaves_recoverable_bytes(
    tmp_path, monkeypatch, operation
):
    """An editor with the previous inode open must not lose its only copy."""
    path = tmp_path / "automations.yaml"
    previous = "- id: first\n"
    current = previous + "- id: ours\n"
    path.write_text(previous if operation == "append" else current, encoding="utf-8")
    external = b"- id: live-edit\r\n  alias: Original ending\r\n"
    replace, unlink = native.os.replace, native.os.unlink

    def replace_with_edit(source, target):
        assert target == path
        target.write_bytes(external)
        return replace(source, target)

    def remove_with_edit(target, *args, **kwargs):
        if target == path:
            target.write_bytes(external)
        return unlink(target, *args, **kwargs)

    monkeypatch.setattr(native.os, "replace", replace_with_edit)
    monkeypatch.setattr(native.os, "unlink", remove_with_edit)
    with pytest.raises(HomeAssistantError, match="eoai-recovery"):
        if operation == "append":
            _append_automation_atomic(path, {"id": "ours"})
        else:
            _restore_automation_file(
                path, None if operation == "remove" else previous, current
            )
    (copy,) = tmp_path.glob(".eoai-recovery-*")
    assert copy.read_bytes() == external
    assert not list(tmp_path.glob(".*.tmp-*"))
    if operation == "remove":
        assert not path.exists()
    else:
        assert path.read_text(encoding="utf-8") == (
            current if operation == "append" else previous
        )


@pytest.mark.parametrize("existing", [False, True])
def test_unavailable_hard_links_do_not_fall_back_to_overwrite(
    tmp_path, monkeypatch, existing
):
    path = tmp_path / "automations.yaml"
    if existing:
        path.write_bytes(b"- id: first\n")

    def denied(*args, **kwargs):
        raise PermissionError("private path")

    monkeypatch.setattr(native.os, "link", denied)
    with pytest.raises(HomeAssistantError, match="hard link support") as caught:
        _append_automation_atomic(path, {"id": "ours"})
    assert "private path" not in str(caught.value)
    assert not list(tmp_path.glob(".*"))
    if existing:
        assert path.read_bytes() == b"- id: first\n"
    else:
        assert not path.exists()


@pytest.mark.parametrize("change", ["target", "old_handle"])
async def test_edit_during_successful_reload_does_not_announce_success(
    hass, monkeypatch, change
):
    await _disable_automation_validation(monkeypatch)
    path = Path(hass.config.config_dir) / "automations.yaml"
    original = b"# stay private\r\n- id: first\r\n"
    path.write_bytes(original)
    path.chmod(0o600)
    external = b"- id: editor\n"

    async def successful_reload(*args, **kwargs):
        nonlocal written
        written = path.read_bytes()
        (backup,) = path.parent.glob(".eoai-recovery-*")
        assert backup.read_bytes() == original
        if os.name == "posix":
            assert path.stat().st_mode & 0o777 == backup.stat().st_mode & 0o777 == 0o600
        hass.data[native.automation.DOMAIN] = SimpleNamespace(
            entities=[
                SimpleNamespace(unique_id=item["id"])
                for item in yaml.safe_load(written)
            ]
        )
        (path if change == "target" else backup).write_bytes(external)

    written = b""
    hass.services.async_call = AsyncMock(side_effect=successful_reload)
    with pytest.raises(HomeAssistantError, match="eoai-recovery"):
        await NativeFunction().add_automation(
            hass,
            {},
            {"automation_config": "alias: New\ntriggers: []\nactions: []\n"},
            None,
            [],
        )
    (backup,) = path.parent.glob(".eoai-recovery-*")
    assert backup.read_bytes() == (original if change == "target" else external)
    assert path.read_bytes() == (external if change == "target" else written)
    hass.services.async_call.assert_awaited_once()
    hass.bus.async_fire.assert_not_called()


def test_guard_rejects_non_regular_file(tmp_path):
    with pytest.raises(HomeAssistantError, match="changed"):
        native._automation_revision(tmp_path)


def test_automation_staging_failure_leaves_the_original_alone(tmp_path, monkeypatch):
    path = tmp_path / "automations.yaml"
    original = b"# Saved elsewhere\r\n[]\r\n"
    path.write_bytes(original)

    def no_staging_space(**kwargs):
        assert kwargs["dir"] == tmp_path
        raise OSError("No space available for staging")

    monkeypatch.setattr(native, "NamedTemporaryFile", no_staging_space)
    with pytest.raises(OSError, match="No space"):
        _append_automation_atomic(path, {"id": "test", "alias": "Example"})
    assert path.read_bytes() == original
    assert {item.name for item in tmp_path.iterdir() if item.is_file()} == {path.name}


async def test_proposal_and_dedicated_automation_file(hass, tmp_path, monkeypatch):
    await _disable_automation_validation(monkeypatch)
    hass.config.config_dir = str(tmp_path)
    shared = tmp_path / "automations.yaml"
    shared.write_text("# external\n[]", encoding="utf-8")
    managed = tmp_path / "eoai_automations.yaml"
    raw = "alias: Review me\ntriggers: []\nactions: []\n"
    tool = NativeFunction()

    async def apply(mode):
        return await tool.add_automation(
            hass, {"automation_mode": mode}, {"automation_config": raw}, None, []
        )

    assert raw in await apply("propose")
    hass.services.async_call.assert_not_called()
    assert not managed.exists()
    with pytest.raises(HomeAssistantError, match="separate file"):
        await apply("managed")
    _symlink(managed, shared)
    with pytest.raises(HomeAssistantError, match="separate file"):
        await apply("managed")
    managed.unlink()
    managed.hardlink_to(shared)
    with pytest.raises(HomeAssistantError, match="separate file"):
        await apply("managed")
    managed.unlink()
    managed.write_text("[]", encoding="utf-8")
    hass.data[native.automation.DOMAIN] = SimpleNamespace(entities=[])
    with pytest.raises(HomeAssistantError, match="eoai_automations.yaml"):
        await apply("managed")
    assert managed.read_text() == "[]"

    async def reload(*args, **kwargs):
        saved = yaml.safe_load(managed.read_text())
        hass.data[native.automation.DOMAIN].entities = [
            SimpleNamespace(unique_id=item["id"]) for item in saved
        ]

    hass.services.async_call = AsyncMock(side_effect=reload)
    assert await apply("managed") == "Success"
    assert yaml.safe_load(managed.read_text())[0]["alias"] == "Review me"
    assert shared.read_text() == "# external\n[]"
    with pytest.raises(HomeAssistantError, match="valid automation file mode"):
        await apply("unknown")


@pytest.mark.parametrize("mode", ["shared", "managed"])
async def test_live_automation_rechecks_admin_after_write_lock(hass, monkeypatch, mode):
    from homeassistant.core import Context

    await _disable_automation_validation(monkeypatch)
    filename = "eoai_automations.yaml" if mode == "managed" else "automations.yaml"
    path = Path(hass.config.config_dir, filename)
    path.write_text("[]")
    probe = LockProbe(asyncio.Lock())
    hass.data[native._AUTOMATION_WRITE_LOCK_KEY] = probe
    async with probe.lock:
        pending = asyncio.create_task(
            NativeFunction().add_automation(
                hass,
                {"automation_mode": mode},
                {"automation_config": "alias: New\ntriggers: []\nactions: []\n"},
                SimpleNamespace(context=Context(user_id="owner")),
                [],
            )
        )
        assert await probe.next_attempt() is pending
        hass.auth.async_get_user.return_value = SimpleNamespace(
            is_active=True, is_admin=False
        )
    with pytest.raises(HomeAssistantError, match="active Home Assistant administrator"):
        await pending
    assert path.read_text() == "[]"
    hass.services.async_call.assert_not_awaited()
    hass.bus.async_fire.assert_not_called()


@pytest.mark.parametrize("change", ["remove", "replace"])
async def test_managed_automation_pins_file_across_final_admin_check(
    hass, monkeypatch, change
):
    from homeassistant.core import Context

    await _disable_automation_validation(monkeypatch)
    path = Path(hass.config.config_dir, "eoai_automations.yaml")
    path.write_text("[]")
    admin = SimpleNamespace(is_active=True, is_admin=True)

    async def lookup(user_id):
        if hass.auth.async_get_user.await_count == 2:
            path.unlink()
            if change == "replace":
                path.write_text("# another editor\n[]")
        return admin

    hass.auth.async_get_user = AsyncMock(side_effect=lookup)
    with pytest.raises(HomeAssistantError, match="eoai_automations.yaml changed"):
        await NativeFunction().add_automation(
            hass,
            {"automation_mode": "managed"},
            {"automation_config": "alias: New\ntriggers: []\nactions: []\n"},
            SimpleNamespace(context=Context(user_id="owner")),
            [],
        )
    if change == "remove":
        assert not path.exists()
    else:
        assert path.read_text() == "# another editor\n[]"
    hass.services.async_call.assert_not_awaited()
    hass.bus.async_fire.assert_not_called()
