"""Tests for model deprecation and retirement lifecycle handling."""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses import model_lifecycle
from custom_components.extended_openai_conversation_responses.provider_errors import (
    ProviderStreamError,
)


def test_catalogue_reconciles_legacy_and_enabled_rule_warnings(monkeypatch, caplog):
    from copy import deepcopy

    from custom_components.extended_openai_conversation_responses import model_catalog, request_rules

    hass = _hass()
    assistant = SimpleNamespace(subentry_id="agent", subentry_type="conversation", title="Kitchen", data={})
    entry = SimpleNamespace(entry_id="entry", subentries={"agent": assistant}, data={})
    registry = SimpleNamespace(async_get_issue=lambda *_: None)
    monkeypatch.setattr(model_lifecycle.ir, "async_get", lambda _: registry)
    rules = [
        {"id": "enabled-rule", "action_type": "model_routing", "action": {"model": "gpt-4.1"}},
        {"id": "disabled-rule", "enabled": False, "action_type": "model_routing", "action": {"model": "gpt-4.1-mini"}},
        {"id": "reset-rule", "action_type": "model_routing", "action": {"model": "gpt-4o", "reset": True}},
    ]
    hass.data[request_rules._MANAGERS] = {
        ("entry", "agent"): SimpleNamespace(routing_available=True, _committed_state={"rules": rules}),
    }
    model_catalog.activate_catalog(None)
    try:
        model_lifecycle.sync_entry_model_lifecycle(hass, entry)
        model_lifecycle.sync_entry_model_lifecycle(hass, entry)
        assert caplog.text.count("uses deprecated model gpt-5-mini") == 1
        assert caplog.text.count("Request Rule enabled-rule") == 1
        assert "disabled-rule" not in caplog.text
        assert "reset-rule" not in caplog.text

        # A temporary inability to inspect rules must neither retire nor repeat
        # an existing warning. Only a committed change should reset it.
        manager = hass.data[request_rules._MANAGERS][("entry", "agent")]
        manager.routing_available = False
        model_lifecycle.sync_entry_model_lifecycle(hass, entry)
        manager.routing_available = True
        model_lifecycle.sync_entry_model_lifecycle(hass, entry)
        assert caplog.text.count("Request Rule enabled-rule") == 1

        candidate = deepcopy(model_catalog.BUNDLED_CATALOG)
        row = next(item for item in candidate["models"] if item["id"] == "gpt-4.1")
        row["status"] = "current"
        row.pop("deprecated_at")
        row.pop("shutdown_at")
        model_catalog.activate_catalog(candidate)
        model_lifecycle.sync_entry_model_lifecycle(hass, entry)
        model_catalog.activate_catalog(None)
        model_lifecycle.sync_entry_model_lifecycle(hass, entry)
        assert caplog.text.count("Request Rule enabled-rule") == 2
        assert assistant.data == {}
    finally:
        model_catalog.activate_catalog(None)


def test_catalogue_lifecycle_isolates_providers_and_warns_on_fresh_default(hass, monkeypatch, caplog):
    from copy import deepcopy

    from custom_components.extended_openai_conversation_responses import model_catalog
    from custom_components.extended_openai_conversation_responses.helpers import DEFAULT_OPENAI_SETUP_MODEL

    candidate = deepcopy(model_catalog.BUNDLED_CATALOG)
    row = next(item for item in candidate["models"] if item["id"] == DEFAULT_OPENAI_SETUP_MODEL)
    row["status"] = "deprecated"
    broken, healthy = object(), object()
    sync = Mock(side_effect=[ValueError("broken entry"), None, None, None])
    hass.config_entries.async_entries.return_value = [broken, healthy]
    monkeypatch.setattr(model_lifecycle, "sync_entry_model_lifecycle", sync)
    model_catalog.activate_catalog(candidate)
    try:
        model_lifecycle.sync_all_model_lifecycles(hass)
        model_lifecycle.sync_all_model_lifecycles(hass)
        assert [call.args for call in sync.call_args_list] == [(hass, broken), (hass, healthy)] * 2
        assert caplog.text.count("New direct OpenAI assistants default to deprecated model") == 1
        assert "Unable to refresh model lifecycle for a provider entry" in caplog.text
    finally:
        model_catalog.activate_catalog(None)
    model_lifecycle.sync_fresh_model_default(hass)
    assert model_lifecycle._DATA_FRESH_DEFAULT not in hass.data


def _hass():
    return SimpleNamespace(data={})


def test_structured_deprecation_dates_drive_shutdown_phase() -> None:
    before = model_lifecycle.lifecycle_snapshot("gpt-5.1", today=date(2027, 3, 31))
    after = model_lifecycle.lifecycle_snapshot("gpt-5.1", today=date(2027, 4, 1))

    assert before["status"] == "deprecated"
    assert before["deprecated_at"] == "2026-10-01"
    assert before["shutdown_at"] == "2027-04-01"
    assert before["shutdown_reached"] is False
    assert after["shutdown_reached"] is True


@pytest.mark.parametrize(
    ("model", "deadline"),
    [
        ("gpt-5-2025-08-07", date(2026, 12, 11)),
        ("gpt-5-mini-2025-08-07", date(2026, 12, 11)),
        ("gpt-5-nano-2025-08-07", date(2026, 12, 11)),
        ("gpt-5-pro-2025-10-06", date(2026, 12, 11)),
        ("o3-2025-04-16", date(2026, 12, 11)),
        ("o3-pro-2025-06-10", date(2026, 12, 11)),
        ("gpt-5.4-nano-2026-03-17", date(2027, 4, 1)),
        ("gpt-5.1-2025-11-13", date(2027, 4, 1)),
    ],
)
def test_exact_snapshot_warns_for_assistant_and_rule(model, deadline, monkeypatch, caplog):
    from custom_components.extended_openai_conversation_responses import request_rules
    from custom_components.extended_openai_conversation_responses.request import (
        build_provider_request_snapshot,
    )

    hass = _hass()
    options = {"chat_model": model, "api_mode": "auto"}
    assistant = SimpleNamespace(
        subentry_id="agent", subentry_type="conversation", title="Kitchen", data=options.copy()
    )
    entry = SimpleNamespace(
        entry_id="entry",
        subentries={"agent": assistant},
        data={"base_url": "https://api.openai.com/v1"},
    )
    monkeypatch.setattr(
        model_lifecycle.ir, "async_get", lambda _: SimpleNamespace(async_get_issue=lambda *_: None)
    )
    rule = {"id": "pinned", "action_type": "model_routing", "action": {"model": model}}
    hass.data[request_rules._MANAGERS] = {
        ("entry", "agent"): SimpleNamespace(
            routing_available=True, _committed_state={"rules": [rule]}
        ),
    }

    model_lifecycle.sync_entry_model_lifecycle(hass, entry)

    assert f"uses deprecated model {model}" in caplog.text
    assert f'Request Rule pinned for assistant "Kitchen" routes to deprecated model {model}' in caplog.text
    assert assistant.data == options
    assert rule["action"]["model"] == model
    assert not model_lifecycle.lifecycle_snapshot(model, today=deadline - timedelta(days=1))[
        "shutdown_reached"
    ]
    assert model_lifecycle.lifecycle_snapshot(model, today=deadline)["shutdown_reached"]
    snapshot = build_provider_request_snapshot(options, entry.data, tools_required=False)
    assert snapshot.api_mode == "responses"
    assert snapshot.api_kwargs["model"] == model


@pytest.mark.parametrize(
    ("configured", "native"),
    [
        ({}, False),
        ({"base_url": ""}, False),
        ({"base_url": "https://api.openai.com/v1"}, True),
    ],
)
def test_model_lifecycle_resolves_implicit_endpoint_without_a_client(
    monkeypatch, configured, native
) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "https://compatible.example/v1")
    subentry = SimpleNamespace(data={"chat_model": "gpt-5.1"})
    lifecycle = model_lifecycle.configured_lifecycle(
        subentry, today=date(2027, 4, 2), entry_data=configured,
    )
    assert lifecycle["shutdown_reached"] is native


def test_model_unavailable_error_classification_is_narrow() -> None:
    assert model_lifecycle.retirement_provider_error(
        ProviderStreamError("model missing", code="model_not_found", status_code=404)
    )
    assert not model_lifecycle.retirement_provider_error(
        ProviderStreamError(
            "quota exceeded", code="rate_limit_exceeded", status_code=429
        )
    )
    assert not model_lifecycle.retirement_provider_error(
        ProviderStreamError("not found", code="resource_not_found", status_code=404)
    )


def test_retirement_failure_creates_repair_and_deduplicates_log(monkeypatch) -> None:
    hass = _hass()
    create = Mock()
    monkeypatch.setattr(model_lifecycle.ir, "async_create_issue", create)
    monkeypatch.setattr(
        model_lifecycle,
        "lifecycle_snapshot",
        lambda _model: {
            "model": "gpt-5.1",
            "status": "deprecated",
            "deprecated_at": "2026-10-01",
            "shutdown_at": "2027-04-01",
            "lifecycle_note": "retired",
            "shutdown_reached": True,
        },
    )
    logger = Mock()
    error = ProviderStreamError(
        "The model gpt-5.1 does not exist PRIVATE-PROVIDER-CANARY",
        code="model_not_found",
        status_code=404,
    )

    first = model_lifecycle.record_retirement_failure(
        hass,
        entry_id="entry",
        subentry_id="agent",
        title="Kitchen Assistant",
        model="gpt-5.1",
        error=error,
        logger=logger,
    )
    second = model_lifecycle.record_retirement_failure(
        hass,
        entry_id="entry",
        subentry_id="agent",
        title="Kitchen Assistant",
        model="gpt-5.1",
        error=error,
        logger=logger,
    )

    assert "appears to have been retired" in first
    assert second == first
    assert create.call_count == 2
    logger.error.assert_called_once()
    assert "PRIVATE-PROVIDER-CANARY" not in str(logger.error.call_args)
    assert "appears to have been retired" in str(logger.error.call_args)
    assert "model_unavailable" in str(logger.debug.call_args)
    assert "PRIVATE-PROVIDER-CANARY" not in str(logger.debug.call_args)
    assert model_lifecycle.confirmed_retirement_failure(
        hass, "entry", "agent", "gpt-5.1"
    )


def test_retirement_failure_is_not_inferred_before_shutdown(monkeypatch) -> None:
    hass = _hass()
    create = Mock()
    monkeypatch.setattr(model_lifecycle.ir, "async_create_issue", create)
    monkeypatch.setattr(
        model_lifecycle,
        "lifecycle_snapshot",
        lambda _model: {
            "model": "gpt-5.1",
            "status": "deprecated",
            "shutdown_at": "2027-04-01",
            "shutdown_reached": False,
        },
    )
    error = ProviderStreamError("missing", code="model_not_found", status_code=404)

    assert (
        model_lifecycle.record_retirement_failure(
            hass,
            entry_id="entry",
            subentry_id="agent",
            title="Assistant",
            model="gpt-5.1",
            error=error,
        )
        is None
    )
    create.assert_not_called()


@pytest.mark.parametrize("model", ["gpt-5.1", None])
def test_clearing_failure_resolves_repair(monkeypatch, model) -> None:
    hass = _hass()
    hass.data[model_lifecycle._DATA_FAILURES] = {
        ("entry", "agent"): {"model": "gpt-5.1", "shutdown_at": "2027-04-01"}
    }
    delete = Mock()
    monkeypatch.setattr(model_lifecycle.ir, "async_delete_issue", delete)

    model_lifecycle.clear_retirement_failure(
        hass, entry_id="entry", subentry_id="agent", model=model
    )

    assert hass.data[model_lifecycle._DATA_FAILURES] == {}
    delete.assert_called_once()

    # Reconciliation can run again before the next request.
    model_lifecycle.clear_retirement_failure(
        hass, entry_id="entry", subentry_id="agent"
    )
    delete.assert_called_once()


def test_independent_endpoints_clear_persisted_openai_retirement_repairs(monkeypatch):
    hass = _hass()
    subentry = SimpleNamespace(subentry_id="agent", subentry_type="conversation", title="Kitchen",
                               data={"chat_model": "gpt-5.1"})
    entry = SimpleNamespace(entry_id="entry", subentries={"agent": subentry}, data={})
    issue_id = model_lifecycle._issue_id("entry", "agent")
    issue = SimpleNamespace(data={"model": "gpt-5.1"}, active=True)
    registry = Mock()
    registry.async_get_issue.return_value = issue
    monkeypatch.setattr(model_lifecycle.ir, "async_get", lambda _hass: registry)
    delete = Mock()
    create = Mock()
    monkeypatch.setattr(model_lifecycle.ir, "async_delete_issue", delete)
    monkeypatch.setattr(model_lifecycle.ir, "async_create_issue", create)
    snapshot = model_lifecycle.lifecycle_snapshot
    monkeypatch.setattr(model_lifecycle, "lifecycle_snapshot", lambda model, **_kwargs: snapshot(model, today=date(2027, 4, 2)))
    error = ProviderStreamError("missing", code="model_not_found", status_code=404)

    for independent in (
        {"api_provider": "openai", "base_url": "https://compatible.example/v1"},
        {"api_provider": "azure"},
        {"base_url": "https://kitchen.openai.azure.com"},
    ):
        entry.data = {"base_url": "https://api.openai.com/v1/"}
        model_lifecycle.sync_entry_model_lifecycle(hass, entry)
        assert model_lifecycle.confirmed_retirement_failure(hass, "entry", "agent", "gpt-5.1")
        delete.assert_not_called()
        entry.data = independent
        assert model_lifecycle.configured_lifecycle(subentry, entry_data=independent)["shutdown_reached"] is False
        assert model_lifecycle.record_retirement_failure(
            hass, entry_id="entry", subentry_id="agent", title="Kitchen",
            model="gpt-5.1", error=error, entry_data=independent,
        ) is None
        create.assert_not_called()
        hass.data.pop(model_lifecycle._DATA_FAILURES)
        model_lifecycle.sync_entry_model_lifecycle(hass, entry)
        delete.assert_called_once_with(hass, model_lifecycle.DOMAIN, issue_id)
        assert not model_lifecycle.confirmed_retirement_failure(hass, "entry", "agent", "gpt-5.1")
        delete.reset_mock()


def test_retirement_reconciles_each_effective_model(monkeypatch):
    from custom_components.extended_openai_conversation_responses import request_rules

    hass = _hass()
    create, delete = Mock(), Mock()
    monkeypatch.setattr(model_lifecycle.ir, "async_create_issue", create)
    monkeypatch.setattr(model_lifecycle.ir, "async_delete_issue", delete)
    monkeypatch.setattr(
        model_lifecycle,
        "lifecycle_snapshot",
        lambda model, **_kwargs: {
            "model": model,
            "status": "deprecated",
            "shutdown_reached": True,
            "shutdown_at": "2027-04-01",
        },
    )
    monkeypatch.setattr(model_lifecycle, "log_deprecation_once", Mock())
    subentry = SimpleNamespace(
        subentry_id="agent",
        subentry_type="conversation",
        title="Kitchen",
        data={"chat_model": "retired-default"},
    )
    entry = SimpleNamespace(entry_id="entry", subentries={"agent": subentry}, data={})
    saved_rules = [
        {
            "enabled": True,
            "action_type": "model_routing",
            "action": {"model": "retired-override"},
        }
    ]
    hass.data[request_rules._MANAGERS] = {
        ("entry", "agent"): SimpleNamespace(
            routing_available=True,
            snapshot=lambda: {"rules": saved_rules},
        ),
    }
    error = ProviderStreamError("missing", code="model_not_found", status_code=404)
    for model in ("retired-default", "retired-override"):
        model_lifecycle.record_retirement_failure(
            hass,
            entry_id="entry",
            subentry_id="agent",
            title="Kitchen",
            model=model,
            configured_model="retired-default",
            error=error,
        )
    issue_data = create.call_args.kwargs["data"]
    assert isinstance(issue_data["failures"], str)
    records = model_lifecycle._failure_records(issue_data)
    assert set(records) == {"retired-default", "retired-override"}
    assert model_lifecycle._failure_records(
        {"failures": list(records.values())}
    ) == records
    assert model_lifecycle._failure_records({"failures": "{invalid"}) == {}
    assert model_lifecycle._failure_records({"failures": '{"model":"untrusted"}'}) == {}
    model_lifecycle.clear_retirement_failure(
        hass,
        entry_id="entry",
        subentry_id="agent",
        model="retired-default",
    )
    assert create.call_args.kwargs["data"]["model"] == "retired-override"
    subentry.data = {"chat_model": "replacement"}
    model_lifecycle.sync_entry_model_lifecycle(hass, entry)
    assert model_lifecycle.confirmed_retirement_failure(
        hass, "entry", "agent", "retired-override"
    )
    delete.assert_not_called()
    saved_rules[0]["enabled"] = False
    model_lifecycle.sync_entry_model_lifecycle(hass, entry)
    delete.assert_called_once()


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_transport_status_does_not_create_spurious_retirement_repairs(status):
    error = ProviderStreamError(
        "model not found", code="model_not_found", status_code=status
    )
    assert not model_lifecycle.retirement_provider_error(error)


def test_nested_provider_model_evidence_is_recognised_without_remote_prose():
    error = ProviderStreamError("private")
    error.body = {"error": {"code": "model_not_found"}}
    assert model_lifecycle.retirement_provider_error(error)
