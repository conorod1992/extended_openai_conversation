"""Private v6/v3 data survives without source secrets or marker recovery."""

from copy import deepcopy
from datetime import date
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import zipfile

import pytest
import yaml

from custom_components.extended_openai_conversation_responses import (
    backup,
    backup_transfer,
    request_rules,
    transfer,
)
from custom_components.extended_openai_conversation_responses.private_backup import (
    PRIVATE_BACKUP_VERSION,
    PRIVATE_TRANSFER_VERSION,
    DecodedPrivateDocument,
    decode_document,
    decode_field,
    encode_document,
    encode_field,
)
from custom_components.extended_openai_conversation_responses.provider_credentials import (
    async_restore_private_provider_connection,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from tests.test_backup import _document


def valid_credential_config(config, secret, quarantined=False):
    from tests.test_secret_restore_context import _rest_tool

    result = deepcopy(config)
    tool = _rest_tool()
    tool["function"]["headers"]["Authorization"] = secret
    if quarantined:
        tool["function"]["future"] = {"opaque": secret}
    result["functions"] = yaml.safe_dump([tool], allow_unicode=False)
    result["function_groups"] = []
    result["future_field"] = {"__extended_openai_redacted_secret__": True}
    return result


@pytest.mark.parametrize("quarantined", [False, True])
async def test_unselected_configuration_is_exact_during_selective_restore(
    monkeypatch, hass, quarantined
):
    from tests.test_selective_restore_concurrency import RestoreHarness

    tx = RestoreHarness(monkeypatch)
    secret = "fabricated-current-password-before\x85after"
    tx.subentry.data = valid_credential_config(tx.subentry.data, secret, quarantined)
    tx.subentry.data["usage_request_retention_days"] = "15.0"
    before = deepcopy(tx.subentry.data)
    await tx.restore()  # Knowledge only; configuration is unselected.
    assert tx.subentry.data == before
    assert (
        yaml.safe_load(tx.subentry.data["functions"])[0]["function"]["headers"][
            "Authorization"
        ]
        == secret
    )


@pytest.mark.parametrize("phase", ["committed", "applying"])
@pytest.mark.parametrize("quarantined", [False, True])
async def test_private_journal_replay_preserves_valid_and_quarantined_source(
    monkeypatch, hass, phase, quarantined
):
    from custom_components.extended_openai_conversation_responses import (
        restore_recovery,
    )
    from tests.test_selective_restore_concurrency import RestoreHarness

    tx = RestoreHarness(monkeypatch)
    tx.subentry.data = valid_credential_config(
        tx.subentry.data, "fabricated-old\x85credential", quarantined
    )
    before = deepcopy(tx.subentry.data)
    document = private_document()
    incoming = valid_credential_config(
        document["agent"]["config"], "fabricated-new\x85credential", quarantined
    )
    document["agent"]["config"] = incoming
    artifact = backup.finalize_backup_snapshot(document)["document"]
    await transfer.async_restore_transfer(
        tx.hass,
        tx.entry,
        tx.subentry,
        artifact,
        sections=[transfer.SECTION_CONFIGURATION],
    )
    assert tx.subentry.data == incoming
    journal = json.loads(json.dumps(tx.journal.saved[-1]))
    journal["phase"] = phase
    tx.journal.data = journal
    await restore_recovery.async_recover_pending_restore(tx.hass, tx.entry, tx.subentry)
    assert tx.subentry.data == (incoming if phase == "committed" else before)


def private_document():
    document = _document()
    document["version"] = PRIVATE_BACKUP_VERSION
    document["provider_connection"] = {
        "api_key": "opaque-provider-42",
        "base_url": "https://example.invalid/?sig=opaque",
    }
    config = document["agent"]["config"]
    config["prompt"] = "Literal [redacted] is data"
    config["future_field"] = {"__extended_openai_redacted_secret__": True}
    tools = deepcopy(config["functions"])
    tools[0]["function"]["future"] = {
        "password": "opaque-custom-42\x85literal",
        "binary": b"sk-FABRICATED123456789012345",
        "date": date(2026, 10, 23),
    }
    config["functions"] = yaml.safe_dump(tools)
    return document


@pytest.mark.parametrize("archive", [False, True])
def test_private_artifacts_preserve_source_exactly(hass, tmp_path, archive):
    document = private_document()
    before = deepcopy(document)
    if archive:
        result = backup_transfer._build_archive_file(document, str(tmp_path))
        with zipfile.ZipFile(result["path"]) as zipped:
            artifact = json.loads(zipped.read(backup_transfer.PAYLOAD_NAME))
        Path(result["path"]).unlink()
    else:
        artifact = json.loads(backup.finalize_backup_snapshot(document)["json"])
    assert decode_document(artifact) == document
    prepared = transfer.inspect_transfer(artifact, "fresh-target")
    assert prepared.private is True
    assert prepared.config == document["agent"]["config"]
    assert prepared.raw_configuration is None
    assert prepared.redacted_sensitive_fields == ()
    assert prepared.provider_connection == document["provider_connection"]
    assert prepared.summary()["provider_connection_available"] is True
    assert "opaque-provider" not in json.dumps(prepared.summary())
    assert document == before
    assert (
        backup.inspect_backup(artifact, "fresh-target").config
        == document["agent"]["config"]
    )


def test_private_custom_transfer_uses_separate_version(hass):
    full = private_document()
    custom = {
        "format": transfer.TRANSFER_FORMAT,
        "version": PRIVATE_TRANSFER_VERSION,
        "mode": "custom",
        "agent": {
            key: value for key, value in full["agent"].items() if key != "config"
        },
        "created_at": full["created_at"],
        "integration_version": full["integration_version"],
        "sections": {"configuration": full["agent"]["config"]},
        "provider_connection": full["provider_connection"],
    }
    prepared = transfer.inspect_transfer(encode_document(custom), "fresh-target")
    assert prepared.config == full["agent"]["config"]
    assert prepared.raw_configuration is None


def test_custom_snapshot_builder_marks_private_memory_data_before_wire_encoding(hass):
    full = private_document()
    entry = SimpleNamespace(entry_id="entry", data=full["provider_connection"])
    subentry = SimpleNamespace(subentry_id="agent", title="Private")
    snapshot = transfer._new_transfer_document(entry, subentry)
    snapshot["sections"]["configuration"] = full["agent"]["config"]
    assert isinstance(snapshot, DecodedPrivateDocument)
    for value in (snapshot, json.loads(json.dumps(encode_document(snapshot)))):
        prepared = transfer.inspect_transfer(value, "fresh-target")
        assert prepared.private is True
        assert prepared.config == full["agent"]["config"]
        assert prepared.provider_connection == full["provider_connection"]


@pytest.mark.parametrize(
    "value",
    [
        "literal [redacted]",
        {"__extended_openai_redacted_secret__": True},
        {42: {b"opaque"}, "date": date(2026, 10, 23)},
    ],
)
def test_private_codec_reserved_and_typed_data(value):
    assert decode_field(encode_field(value)) == value


def test_legacy_full_backup_semantics_remain_redacted():
    document = _document()
    document["agent"]["config"]["password"] = "fabricated-old-password"
    artifact = backup.finalize_backup_snapshot(document)
    assert "fabricated-old-password" not in artifact["json"]
    assert artifact["document"]["version"] == backup.BACKUP_VERSION


def test_private_memory_snapshot_and_wire_document_have_distinct_provenance(hass):
    raw = DecodedPrivateDocument(private_document())
    assert backup.inspect_backup(raw, "fresh-target").config == raw["agent"]["config"]
    assert transfer.inspect_transfer(raw, "fresh-target").private is True
    encoded = encode_document(raw)
    assert type(encoded) is dict
    assert decode_document(encoded) == raw
    assert (
        backup.inspect_backup(encoded, "fresh-target").config == raw["agent"]["config"]
    )
    with pytest.raises(backup.BackupError, match="encoding is invalid"):
        backup.inspect_backup(json.loads(json.dumps(raw)), "fresh-target")


async def test_connection_restore_requires_scope_confirmation_and_unchanged_target(
    monkeypatch,
):
    from custom_components.extended_openai_conversation_responses import (
        restore_recovery,
    )

    hass = MagicMock()
    entry = SimpleNamespace(
        entry_id="entry",
        data={"api_key": "current"},
        state=ConfigEntryState.LOADED,
        disabled_by=None,
    )
    incoming = {"api_key": "fabricated-exact-provider-value"}
    persist = AsyncMock()
    monkeypatch.setattr(restore_recovery, "async_persist_config_entries", persist)
    with pytest.raises(HomeAssistantError, match="Confirm"):
        await async_restore_private_provider_connection(
            hass, entry, incoming, entry.data, confirmed=False
        )
    with pytest.raises(HomeAssistantError, match="changed"):
        await async_restore_private_provider_connection(
            hass, entry, incoming, {}, confirmed=True
        )
    hass.config_entries.async_update_entry.assert_not_called()
    await async_restore_private_provider_connection(
        hass, entry, incoming, entry.data, confirmed=True
    )
    hass.config_entries.async_update_entry.assert_called_once_with(entry, data=incoming)
    persist.assert_awaited_once()


async def test_private_restore_commits_exact_configuration_without_local_secret(
    monkeypatch, hass
):
    from custom_components.extended_openai_conversation_responses import (
        restore_recovery,
    )
    from tests.test_selective_restore_concurrency import RestoreHarness

    tx = RestoreHarness(monkeypatch)
    document = private_document()
    incoming = deepcopy(document["agent"]["config"])
    tx.subentry.data = {"functions": "[]", "function_groups": [], "max_tokens": None}
    artifact = backup.finalize_backup_snapshot(document)["document"]
    await transfer.async_restore_transfer(
        tx.hass,
        tx.entry,
        tx.subentry,
        artifact,
        sections=[transfer.SECTION_CONFIGURATION],
    )
    assert tx.subentry.data == incoming
    assert tx.journal.data is None
    assert [item["phase"] for item in tx.journal.saved] == ["applying", "committed"]
    # Recovery after the durable commit must retain the same source and
    # credentials, rather than reinterpret them through a legacy projection.
    committed = json.loads(json.dumps(tx.journal.saved[-1]))
    _, recovered, _ = await restore_recovery._async_load_journal(
        committed, tx.entry.entry_id, tx.subentry.subentry_id
    )
    assert recovered.config == incoming


@pytest.mark.parametrize(
    "azure, durable", [(False, True), (True, True), (False, False)]
)
async def test_private_provider_restore_precedes_reload_and_preserves_exact_data(
    monkeypatch, hass, azure, durable
):
    from custom_components.extended_openai_conversation_responses import (
        helpers,
        restore_recovery,
    )
    from tests.test_selective_restore_concurrency import RestoreHarness

    tx = RestoreHarness(monkeypatch)
    get_http_client = helpers.get_async_client
    monkeypatch.setattr(helpers, "get_async_client", lambda _: get_http_client(hass))
    tx.hass.async_add_executor_job = hass.async_add_executor_job
    tx.entry.data = {"api_key": "old-provider"}
    tx.entry.state = ConfigEntryState.NOT_LOADED
    tx.entry.disabled_by = None
    expected = deepcopy(tx.entry.data)
    document = private_document()
    if azure:
        document["provider_connection"] = {
            "api_key": "azure-key",
            "base_url": "https://demo.openai.azure.com",
            "api_version": "2025-04-01-preview",
            "skip_authentication": True,
        }
    events = []

    def update(entry, *, data):
        assert tx.journal.data["phase"] == "committed"
        assert tx.subentry.data == document["agent"]["config"]
        entry.data = deepcopy(data)
        events.append("provider")
        return True

    async def save(_payload):
        events.append("persist")

    tx.hass.config_entries._store = SimpleNamespace(
        async_save=save, version=1, minor_version=1, key="core.config_entries"
    )
    tx.hass.config_entries._data_to_save = lambda: {
        "entries": [
            {
                "entry_id": tx.entry.entry_id,
                "data": dict(tx.entry.data),
                "subentries": [{
                    "subentry_id": tx.subentry.subentry_id,
                    "data": dict(tx.subentry.data),
                    "title": tx.subentry.title,
                }],
            },
        ]
    }
    readback = AsyncMock(
        side_effect=tx.hass.config_entries._data_to_save if durable else None,
        return_value={"entries": [{"entry_id": tx.entry.entry_id, "data": expected}]},
    )
    monkeypatch.setattr(
        restore_recovery,
        "Store",
        type(
            "VerifiedStore",
            (),
            {
                "__class_getitem__": classmethod(lambda cls, _: cls),
                "__init__": lambda self, *args, **kwargs: None,
                "async_load": readback,
            },
        ),
    )

    async def reload(*_):
        if tx.gate.owns_exclusive():
            return  # The production hook defers until the outer lease exits.
        assert tx.entry.data == document["provider_connection"]
        events.append("reload")

    tx.hass.config_entries.async_update_entry = update
    tx.hass.config_entries.async_schedule_reload = MagicMock()
    monkeypatch.setattr(restore_recovery, "async_finish_restore_reload", reload)
    async def restore():
        return await transfer.async_restore_transfer(
            tx.hass,
            tx.entry,
            tx.subentry,
            backup.finalize_backup_snapshot(document)["document"],
            sections=[transfer.SECTION_CONFIGURATION],
            provider_connection=document["provider_connection"],
            expected_provider_data=expected,
        )
    if durable:
        assert (await restore())["provider_connection_restored"]
        assert events == ["provider", "persist", "reload"]
        assert tx.journal.data is None
    else:
        from custom_components.extended_openai_conversation_responses.provider_credentials import (
            require_provider_restore_complete,
        )

        with pytest.raises(backup.BackupError, match="completion is pending"):
            await restore()
        assert events == ["provider", "persist"]
        assert tx.journal.data["phase"] == "committed"
        with pytest.raises(HomeAssistantError, match="shared provider connection is unavailable"):
            require_provider_restore_complete(tx.hass, tx.entry.entry_id)
    readback.assert_awaited_once()
    assert tx.hass.config_entries.async_schedule_reload.call_count == int(durable)
    assert tx.subentry.data == document["agent"]["config"]


async def test_restore_rejects_sdk_incompatible_url_before_any_writes(
    monkeypatch, hass
):
    from custom_components.extended_openai_conversation_responses import helpers
    from homeassistant.helpers.httpx_client import get_async_client
    from tests.test_selective_restore_concurrency import RestoreHarness

    tx = RestoreHarness(monkeypatch)
    tx.entry.data = {"api_key": "destination"}
    tx.entry.state = ConfigEntryState.NOT_LOADED
    monkeypatch.setattr(helpers, "get_async_client", lambda _: get_async_client(hass))
    tx.hass.async_add_executor_job = hass.async_add_executor_job
    original = (deepcopy(tx.entry.data), deepcopy(tx.subentry.data))
    document = private_document()
    document["provider_connection"]["base_url"] = "https://[v1.fe]/v1"
    with pytest.raises(backup.BackupError, match="construct the client"):
        await transfer.async_restore_transfer(
            tx.hass,
            tx.entry,
            tx.subentry,
            backup.finalize_backup_snapshot(document)["document"],
            sections=[transfer.SECTION_CONFIGURATION],
            provider_connection=document["provider_connection"],
            expected_provider_data=original[0],
        )
    assert (tx.entry.data, tx.subentry.data) == original
    assert tx.journal.saved == tx.writes == []


async def test_restore_propagates_unrelated_client_construction_error(monkeypatch):
    from custom_components.extended_openai_conversation_responses import (
        restore_recovery,
    )
    from tests.test_selective_restore_concurrency import RestoreHarness

    tx = RestoreHarness(monkeypatch)
    tx.entry.data = {"api_key": "destination"}
    original = deepcopy(tx.entry.data), deepcopy(tx.subentry.data)
    failure = RuntimeError("unrelated SDK failure")
    monkeypatch.setattr(
        restore_recovery,
        "_async_construct_provider_client",
        AsyncMock(side_effect=failure),
    )
    document = private_document()
    with pytest.raises(RuntimeError) as raised:
        await transfer.async_restore_transfer(
            tx.hass,
            tx.entry,
            tx.subentry,
            backup.finalize_backup_snapshot(document)["document"],
            sections=[transfer.SECTION_CONFIGURATION],
            provider_connection=document["provider_connection"],
            expected_provider_data=original[0],
        )
    assert raised.value is failure
    assert (tx.entry.data, tx.subentry.data) == original
    assert tx.journal.saved == tx.writes == []


@pytest.mark.parametrize("previous", [30, False])
async def test_selective_configuration_restore_requires_confirmation_to_prune_usage(
    monkeypatch,
    previous,
):
    from tests.test_selective_restore_concurrency import RestoreHarness

    tx = RestoreHarness(monkeypatch)
    document = private_document()
    field = "usage_request_retention_days"
    tx.subentry.data[field] = previous
    tx.subentry.data["usage_run_retention_days"] = document["agent"]["config"].get(
        "usage_run_retention_days", 90
    )
    document["agent"]["config"][field] = 0
    artifact = transfer.inspect_transfer(
        backup.finalize_backup_snapshot(document)["document"],
        tx.subentry.subentry_id,
    )
    options = {"sections": [transfer.SECTION_CONFIGURATION]}
    _, preview = await transfer.async_materialize_restore(
        tx.hass, tx.entry, tx.subentry, artifact, **options
    )
    assert preview["selected_sections"] == [transfer.SECTION_CONFIGURATION]
    assert preview["shortened_usage_retention"] == {field: 0}

    with pytest.raises(backup.BackupError, match="Confirm applying shorter Usage"):
        await transfer.async_restore_transfer(
            tx.hass, tx.entry, tx.subentry, artifact, **options
        )
    assert tx.subentry.data[field] is previous
    assert tx.writes == []
    await transfer.async_restore_transfer(
        tx.hass, tx.entry, tx.subentry, artifact, confirm_retention=True, **options
    )
    assert tx.subentry.data[field] == 0
    assert tx.writes == [
        ("usage_totals", "usage_daily", "usage_requests", "usage_runs")
    ]

    from custom_components.extended_openai_conversation_responses import (
        restore_recovery,
    )

    assert tx.journal.saved[-1]["replaces_usage"] is False
    tx.journal.data = deepcopy(tx.journal.saved[-1])
    monkeypatch.setattr(
        restore_recovery, "_recovery_managers", AsyncMock(return_value=tx.managers)
    )
    await restore_recovery.async_recover_pending_restore(tx.hass, tx.entry, tx.subentry)
    assert restore_recovery.reset_restored_runtime.call_args.args[-1] is False


@pytest.mark.parametrize(
    "connection,error",
    [
        ({}, "api_key"),
        ({"api_key": {"invalid": True}}, "api_key"),
        ({"api_key": "", "skip_authentication": True}, "api_key"),
        (
            {"api_key": "incoming", "skip_authentication": "false"},
            "skip_authentication",
        ),
        ({"api_key": "incoming", "organization": []}, "organization"),
        ({"api_key": "incoming", "base_url": "secret-relative-endpoint"}, "base_url"),
        ({"api_key": "incoming", "api_provider": []}, "api_provider"),
        ({"api_key": "incoming", "api_provider": "azure"}, "custom base URL"),
        (
            {"api_key": "incoming", "base_url": "https://demo.openai.azure.com"},
            "api_version",
        ),
    ],
)
async def test_provider_restore_rejects_malformed_connection_without_writes(
    monkeypatch, connection, error
):
    from tests.test_selective_restore_concurrency import RestoreHarness

    tx = RestoreHarness(monkeypatch)
    tx.entry.data = {"api_key": "destination"}
    original = (deepcopy(tx.entry.data), deepcopy(tx.subentry.data), deepcopy(tx.state))
    document = private_document()
    document["provider_connection"] = connection
    artifact = backup.finalize_backup_snapshot(document)["document"]
    imported = transfer.inspect_transfer(artifact, tx.subentry.subentry_id)
    options = {
        "sections": [transfer.SECTION_CONFIGURATION],
        "provider_connection": imported.provider_connection,
    }
    with pytest.raises(backup.BackupError, match=error) as raised:
        await transfer.async_materialize_restore(
            tx.hass, tx.entry, tx.subentry, imported, **options
        )
    assert "secret-relative-endpoint" not in str(raised.value)
    with pytest.raises(backup.BackupError, match=error):
        await transfer.async_restore_transfer(
            tx.hass,
            tx.entry,
            tx.subentry,
            imported,
            expected_provider_data=original[0],
            **options,
        )
    assert (tx.entry.data, tx.subentry.data, tx.state) == original
    assert tx.journal.saved == tx.writes == []


@pytest.mark.parametrize("child_type", ["conversation", "ai_task_data"])
async def test_provider_restore_rejects_incompatible_sibling_without_writes(
    monkeypatch, child_type
):
    from tests.test_selective_restore_concurrency import RestoreHarness

    tx = RestoreHarness(monkeypatch)
    tx.entry.data = {"api_key": "destination"}
    sibling = SimpleNamespace(
        subentry_id="sibling",
        subentry_type=child_type,
        title="Search sibling",
        data={"chat_model": "gpt-5.6", "api_mode": "responses", "web_search": True},
    )
    tx.entry.subentries[sibling.subentry_id] = sibling
    monkeypatch.setattr(
        request_rules, "async_read_committed_request_rules", AsyncMock(return_value=[])
    )
    document = private_document()
    options = {
        "sections": [transfer.SECTION_CONFIGURATION],
        "provider_connection": document["provider_connection"],
    }
    artifact = backup.finalize_backup_snapshot(document)["document"]
    before = deepcopy((tx.entry.data, vars(tx.subentry), vars(sibling), tx.state))
    for operation in (
        transfer.async_materialize_restore(
            tx.hass, tx.entry, tx.subentry, artifact, **options
        ),
        transfer.async_restore_transfer(
            tx.hass,
            tx.entry,
            tx.subentry,
            artifact,
            expected_provider_data=tx.entry.data,
            **options,
        ),
    ):
        with pytest.raises(
            backup.BackupError, match="incompatible with agent Search sibling"
        ):
            await operation
    assert (tx.entry.data, vars(tx.subentry), vars(sibling), tx.state) == before
    assert tx.journal.saved == tx.writes == []


async def test_changed_provider_after_preview_cannot_commit(monkeypatch, hass):
    from tests.test_selective_restore_concurrency import RestoreHarness

    tx = RestoreHarness(monkeypatch)
    tx.entry.data = {"api_key": "newer-provider"}
    with pytest.raises(backup.BackupError, match="changed after preview"):
        await transfer.async_restore_transfer(
            tx.hass,
            tx.entry,
            tx.subentry,
            tx.imported,
            provider_connection={"api_key": "incoming"},
            expected_provider_data={"api_key": "older-provider"},
        )
    assert tx.journal.saved == tx.writes == []


@pytest.mark.parametrize("preview_choice", [False, True])
async def test_provider_restore_choice_is_bound_to_preview(
    monkeypatch, hass, tmp_path, preview_choice
):
    from tests.test_remaining_backup_contracts import _import

    session = _import(hass, tmp_path)
    session.preview_restore_provider = preview_choice
    session.preview_provider_data = {"api_key": "current"}
    prepared = transfer.inspect_transfer(
        backup.finalize_backup_snapshot(private_document())["document"], "agent"
    )
    monkeypatch.setattr(
        backup_transfer,
        "_async_load_prepared_restore",
        AsyncMock(return_value=prepared),
    )
    writes = []

    async def restore(*_, precondition, **kwargs):
        await precondition()
        writes.append(True)

    monkeypatch.setattr(transfer, "async_restore_transfer", restore)
    with pytest.raises(backup.BackupError, match="choice changed"):
        await backup_transfer._restore_import(
            hass,
            SimpleNamespace(entry_id="entry"),
            SimpleNamespace(subentry_id="agent"),
            {
                "session_id": session.session_id,
                "preview_token": "preview",
                "restore_provider_connection": not preview_choice,
            },
        )
    assert writes == []
