"""Model Catalog refresh lifecycle, capability transitions and saved-configuration safeguards."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    model_catalog as catalog,
    model_catalog as data,
    model_catalog_manager as runtime,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_CHAT_MODEL,
    CONF_REASONING_EFFORT,
    DEFAULT_AI_TASK_OPTIONS,
    DOMAIN,
)
from homeassistant.const import CONF_API_KEY
from tests.test_function_groups import _tool


@pytest.fixture(autouse=True)
def reset_catalog():
    """Do not let module-global catalogue state leak between tests."""
    data.activate_catalog(None)
    yield
    data.activate_catalog(None)


def _label_candidate():
    value = deepcopy(data.BUNDLED_CATALOG)
    value["catalog_version"] += 1
    value["models"][0]["display_name"] = "Astra (catalog update)"
    return value


async def test_catalogue_auto_route_preserves_existing_native_tool_capacity(
    hass, monkeypatch, check_manager
):
    candidate = deepcopy(dict(data.BUNDLED_CATALOG))
    candidate["catalog_version"] += 1
    model = next(item for item in candidate["models"] if item["id"] == "gpt-4o")
    model["function_calling"]["preferred_api"] = "chat_completions"
    candidate = data.validate_catalog(candidate)
    with pytest.raises(ValueError, match="cannot change a preferred API path"):
        data.validate_catalog_transition(None, candidate)
    options = {
        "chat_model": "gpt-4o",
        "api_mode": "auto",
        "functions": [_tool(f"tool_{index}") for index in range(128)],
    }
    subentry = SimpleNamespace(
        subentry_type="conversation", subentry_id="assistant", data=options
    )
    entry = SimpleNamespace(
        entry_id="provider",
        data={"api_provider": "openai"},
        subentries={"assistant": subentry},
    )
    hass.config_entries.async_entries.return_value = [entry]
    monkeypatch.setattr(
        runtime,
        "async_get_request_rules",
        AsyncMock(return_value=SimpleNamespace(snapshot=lambda: {"rules": []})),
    )
    assert await check_manager._candidate_preserves_saved_requests(data.BUNDLED_CATALOG)
    assert not await check_manager._candidate_preserves_saved_requests(candidate)
    options["functions"].pop()
    assert await check_manager._candidate_preserves_saved_requests(candidate)
    ha_tool = {
        "spec": {"name": "read_temperature"},
        "function": {
            "type": "ha_llm",
            "source_type": "api",
            "source_id": "example.Tool",
            "api_id": "example-api",
            "tool_name": "read_temperature",
        },
    }
    options["functions"].append(ha_tool)
    assert await check_manager._candidate_preserves_saved_requests(data.BUNDLED_CATALOG)
    assert not await check_manager._candidate_preserves_saved_requests(candidate)

    # A previous Chat route already had this cap. A previous unusable route
    # had no capacity to preserve. Neither should prevent recovery while a
    # configured HA tool has no discovery context.
    from custom_components.extended_openai_conversation_responses.request import (
        validate_runtime_readiness,
    )
    from homeassistant.exceptions import HomeAssistantError

    capped = data.catalog_model_metadata(candidate, "gpt-4o", provider="openai")
    unavailable = deepcopy(capped)
    unavailable["api"] = {"responses": False, "chat_completions": False}
    with pytest.raises(HomeAssistantError):
        validate_runtime_readiness(options, entry.data, model_capabilities=unavailable)
    for previous in (capped, unavailable):
        snapshot = validate_runtime_readiness(
            options,
            entry.data,
            model_capabilities=capped,
            previous_model_capabilities=previous,
        )
        assert snapshot.api_mode == "chat_completions"
        assert snapshot.tool_limit == 128
    ha_tool["enabled"] = False
    assert await check_manager._candidate_preserves_saved_requests(candidate)


class MemoryStore:
    """Copy persisted state and inject save failures without publishing partial writes."""

    def __init__(self, saved=None):
        self.saved = deepcopy(saved)
        self.fail = False
        self.save_calls = 0
        self.load_calls = 0

    async def async_load(self):
        self.load_calls += 1
        return deepcopy(self.saved)

    async def async_save(self, value):
        self.save_calls += 1
        if self.fail:
            raise OSError("disk full")
        self.saved = deepcopy(value)


@pytest.fixture
def check_manager(hass):
    result = runtime.ModelCatalogManager(hass)
    result.store = MemoryStore()
    return result


def _chunked_transport(monkeypatch, raw, *, status=200, etag='"v3"', error=None):
    async def chunks(_size):
        for offset in range(0, len(raw), 100):
            yield raw[offset : offset + 100]

    response = SimpleNamespace(
        status=status,
        headers={"ETag": etag},
        content=SimpleNamespace(iter_chunked=chunks),
    )
    context = AsyncMock()
    context.__aenter__.return_value = response
    if error:
        context.__aenter__.side_effect = error
    session = SimpleNamespace(get=Mock(return_value=context))
    monkeypatch.setattr(runtime, "async_get_clientsession", lambda _: session)
    return session.get


def _catalog() -> dict:
    value = deepcopy(data.BUNDLED_CATALOG)
    value["catalog_version"] += 1
    return value


def _model(value: dict) -> dict:
    return value["models"][0]


def _set_temperature(model: dict, support: str, allowed, send_policy: str) -> None:
    model["temperature"] = {
        "support": support,
        "allowed_reasoning_efforts": allowed,
        "send_policy": send_policy,
    }


def _stored_manager(hass) -> runtime.ModelCatalogManager:
    manager = runtime.ModelCatalogManager(hass)
    manager.store = MemoryStore()
    return manager


def _downloaded_candidate() -> dict:
    candidate = deepcopy(data.BUNDLED_CATALOG)
    candidate["catalog_version"] += 1
    candidate["models"][0]["display_name"] = "Downloaded catalogue"
    return candidate


def _subentry(*, model="gpt-5.6", effort=None):
    values = {CONF_CHAT_MODEL: model}
    if effort is not None:
        values[CONF_REASONING_EFFORT] = effort
    return SimpleNamespace(
        subentry_type="conversation",
        subentry_id="agent",
        title="Test assistant",
        data=values,
    )


def _entry(subentry) -> SimpleNamespace:
    return SimpleNamespace(entry_id="entry", subentries={"agent": subentry})


def _versioned_candidate(*, increment: int = 1) -> dict:
    value = deepcopy(catalog.BUNDLED_CATALOG)
    value["catalog_version"] += increment
    value["models"][0]["display_name"] = f"Updated {increment}"
    return value


@pytest.fixture
def manager(hass):
    result = runtime.ModelCatalogManager(hass)
    result.store = MemoryStore()
    return result


def candidate():
    """Return a valid downloaded catalogue with a download-only effort."""
    value = deepcopy(data.BUNDLED_CATALOG)
    value["catalog_version"] += 1
    model = next(item for item in value["models"] if item["id"] == "gpt-5.6")
    model["reasoning"]["efforts"].append("minimal")
    model["reasoning"]["by_api"]["responses"]["efforts"].append("minimal")
    return value


async def set_saved_conversation(monkeypatch, manager, *, model="gpt-5.6", effort=None):
    """Expose one persisted conversation subentry through HA's config-entry shape."""
    subentry_data = {CONF_CHAT_MODEL: model}
    if effort is not None:
        subentry_data[CONF_REASONING_EFFORT] = effort
    subentry = SimpleNamespace(
        subentry_type="conversation",
        subentry_id="conversation-1",
        data=subentry_data,
    )
    entry = SimpleNamespace(entry_id="entry-1", subentries={"conversation-1": subentry})
    monkeypatch.setattr(
        manager.hass.config_entries, "async_entries", lambda _domain: [entry]
    )

    async def no_rules(_hass, _entry_id, _subentry_id):
        return SimpleNamespace(snapshot=lambda: {"rules": []})

    monkeypatch.setattr(runtime, "async_get_request_rules", no_rules)


def _expanded_candidate() -> dict:
    candidate = deepcopy(data.BUNDLED_CATALOG)
    candidate["catalog_version"] += 1
    model = next(item for item in candidate["models"] if item["id"] == "gpt-5.6")
    model["reasoning"]["efforts"].append("minimal")
    model["reasoning"]["by_api"]["responses"]["efforts"].append("minimal")
    return candidate


def _transport(monkeypatch, raw: bytes, *, etag: str = '"catalog"') -> Mock:
    async def chunks(_size):
        yield raw

    response = SimpleNamespace(
        status=200,
        headers={"ETag": etag},
        content=SimpleNamespace(iter_chunked=chunks),
    )
    context = AsyncMock()
    context.__aenter__.return_value = response
    get = Mock(return_value=context)
    monkeypatch.setattr(
        runtime, "async_get_clientsession", lambda _: SimpleNamespace(get=get)
    )
    return get


async def test_check_stages_update_without_changing_active_catalog(
    check_manager, monkeypatch
):
    value = _label_candidate()
    get = _chunked_transport(monkeypatch, json.dumps(value).encode())

    result = await check_manager.async_check(force=True)

    assert result["source"] == "bundled"
    assert result["schema_version"] == data.CURRENT_SCHEMA_VERSION
    assert result["update_available"] is True
    assert result["available_catalog_version"] == value["catalog_version"]
    assert result["last_error"] is None
    assert get.call_args.kwargs == {"headers": {}, "allow_redirects": False}
    assert check_manager.catalog is None
    assert check_manager.available_catalog == value
    assert check_manager.store.saved["catalog"] is None
    assert check_manager.store.saved["available_catalog"] == value
    assert data.model_metadata("gpt-6-astra")["display_name"] == "gpt-6-astra"


async def test_apply_activates_staged_catalog_and_clears_pending_state(
    check_manager, monkeypatch
):
    value = _label_candidate()
    _chunked_transport(monkeypatch, json.dumps(value).encode())
    await check_manager.async_check(force=True)

    result = await check_manager.async_apply_update()

    assert result["source"] == "downloaded"
    assert result["catalog_version"] == value["catalog_version"]
    assert result["update_available"] is False
    assert result["available_catalog_version"] is None
    assert result["last_error"] is None
    assert check_manager.catalog == value
    assert check_manager.available_catalog is None
    assert check_manager.store.saved["catalog"] == value
    assert check_manager.store.saved["available_catalog"] is None
    assert check_manager.store.load_calls == 0
    assert (
        data.model_metadata("gpt-6-astra")["display_name"] == "Astra (catalog update)"
    )


async def test_restoring_bundled_data_is_persistent_across_restart(
    check_manager, monkeypatch
):
    value = _label_candidate()
    _chunked_transport(monkeypatch, json.dumps(value).encode())
    await check_manager.async_check(force=True)
    await check_manager.async_apply_update()

    result = await check_manager.async_reset()

    assert result["source"] == "bundled"
    assert result["update_available"] is True
    assert check_manager.catalog is None
    assert check_manager.available_catalog == value
    assert check_manager.store.saved["catalog"] is None
    assert check_manager.store.saved["available_catalog"] == value
    assert check_manager.store.load_calls == 0
    assert data.model_metadata("gpt-6-astra")["display_name"] == "gpt-6-astra"

    restarted = runtime.ModelCatalogManager(check_manager.hass)
    restarted.store = check_manager.store
    await restarted.async_load()

    assert restarted.status()["source"] == "bundled"
    assert restarted.status()["update_available"] is True
    assert restarted.catalog is None
    assert restarted.available_catalog == value
    assert data.model_metadata("gpt-6-astra")["display_name"] == "gpt-6-astra"


async def test_restart_does_not_resurrect_stale_pending_state(
    check_manager, monkeypatch
):
    value = _label_candidate()
    _chunked_transport(monkeypatch, json.dumps(value).encode())
    await check_manager.async_check(force=True)
    await check_manager.async_apply_update()

    assert check_manager.store.saved["available_catalog"] is None

    restarted = runtime.ModelCatalogManager(check_manager.hass)
    restarted.store = check_manager.store
    await restarted.async_load()

    assert restarted.catalog == value
    assert restarted.available_catalog is None
    assert restarted.status()["update_available"] is False
    assert (
        data.model_metadata("gpt-6-astra")["display_name"] == "Astra (catalog update)"
    )

    # Be defensive about storage left by an interrupted/older write: an update at
    # or below the active version must not be surfaced as pending after restart.
    restarted.store.saved["available_catalog"] = deepcopy(value)
    second_restart = runtime.ModelCatalogManager(check_manager.hass)
    second_restart.store = restarted.store
    await second_restart.async_load()

    assert second_restart.catalog == value
    assert second_restart.available_catalog is None
    assert second_restart.status()["update_available"] is False


async def test_daily_cadence_and_etag_apply_to_checks(check_manager, monkeypatch):
    now = 1_000_000.0
    monkeypatch.setattr(runtime.time, "time", lambda: now)
    get = _chunked_transport(monkeypatch, json.dumps(_label_candidate()).encode())
    await check_manager.async_check()
    now += runtime.UPDATE_INTERVAL - 1
    await check_manager.async_check()
    assert get.call_count == 1

    now += 1
    get = _chunked_transport(monkeypatch, b"", status=304)
    await check_manager.async_check()
    assert get.call_args.kwargs["headers"] == {"If-None-Match": '"v3"'}
    assert check_manager.status()["last_error"] is None
    assert check_manager.status()["update_available"] is True


async def test_reset_waits_for_inflight_check(check_manager, monkeypatch):
    _chunked_transport(monkeypatch, json.dumps(_label_candidate()).encode())
    started, release = asyncio.Event(), asyncio.Event()
    save = check_manager.store.async_save

    async def paused_save(value):
        started.set()
        await release.wait()
        await save(value)

    monkeypatch.setattr(check_manager.store, "async_save", paused_save)
    check = asyncio.create_task(check_manager.async_check(force=True))
    await started.wait()
    assert data.model_metadata("gpt-6-astra")["display_name"] == "gpt-6-astra"
    reset = asyncio.create_task(check_manager.async_reset())
    release.set()
    await asyncio.gather(check, reset)
    assert check_manager.catalog is None
    assert check_manager.available_catalog == _label_candidate()
    assert check_manager.store.saved["catalog"] is None
    assert check_manager.store.saved["available_catalog"] == _label_candidate()


def test_sampling_rank_orders_supported_states() -> None:
    assert data._sampling_rank({"support": "always"}) == (3, frozenset())
    assert data._sampling_rank(
        {"support": "conditional", "allowed_reasoning_efforts": ["low", "high"]}
    ) == (2, frozenset({"low", "high"}))
    assert data._sampling_rank({"support": "undocumented"}) == (1, frozenset())
    assert data._sampling_rank({"support": "never"}) == (0, frozenset())


def test_transition_rejects_removed_reasoning_effort() -> None:
    candidate = _catalog()
    _model(candidate)["reasoning"]["efforts"].remove("max")
    _model(candidate)["reasoning"]["by_api"]["responses"]["efforts"].remove("max")

    with pytest.raises(ValueError, match="cannot remove reasoning effort choices"):
        data.validate_catalog_transition(None, candidate)


def test_transition_rejects_removed_api_path() -> None:
    candidate = _catalog()
    model = _model(candidate)
    model["api"]["responses"] = False
    reasoning = model["reasoning"]
    reasoning["by_api"]["responses"]["efforts"] = []
    reasoning["efforts"] = list(reasoning["by_api"]["chat_completions"]["efforts"])
    model["auto_api"] = "chat_completions"
    model["function_calling"].update(
        responses=False, chat_completions=True, preferred_api="chat_completions"
    )
    model["tools"]["function"]["responses"] = {"support": "never"}
    model["tools"]["web_search"]["responses"] = {"support": "never"}
    model["recommended_profile"]["api"] = "chat_completions"

    with pytest.raises(ValueError, match="cannot remove an API path"):
        data.validate_catalog_transition(None, candidate)


def test_transition_rejects_removed_function_calling_support() -> None:
    candidate = _catalog()
    model = _model(candidate)
    # A legacy flag can continue to advertise support while the rules narrow it.
    model["tools"]["function"]["responses"] = {"support": "never"}

    with pytest.raises(ValueError, match="cannot remove function-calling support"):
        data.validate_catalog_transition(None, candidate)


def test_transition_protects_api_specific_efforts_even_if_union_is_unchanged() -> None:
    candidate = _catalog()
    _model(candidate)["reasoning"]["by_api"]["chat_completions"]["efforts"].remove("xhigh")

    with pytest.raises(ValueError, match=r"reasoning effort choices.*chat_completions"):
        data.validate_catalog_transition(None, candidate)


@pytest.mark.parametrize(("tool", "message"), [("function", "function-calling"), ("web_search", "Web Search")])
def test_transition_preserves_tool_support_at_unset_effort(tool, message) -> None:
    candidate = _catalog()
    _model(candidate)["tools"][tool]["responses"] = {
        "support": "conditional", "requires": {"reasoning_effort": ["low", "medium", "high", "xhigh", "max"]},
    }

    with pytest.raises(ValueError, match=message + ".*effort=None"):
        data.validate_catalog_transition(None, candidate)


@pytest.mark.parametrize(("mutation", "message"), [
    (lambda model: model["output_tokens"].update(chat_completions="max_tokens", legacy_max_tokens="chat_completions_only"), "output-token parameter"),
    (lambda model: model["recommended_profile"].update(api="chat_completions"), "recommended API"),
    (lambda model: model.update(status="unknown"), "model recognition"),
])
def test_transition_preserves_exact_request_contract(mutation, message) -> None:
    candidate = _catalog()
    mutation(_model(candidate))
    with pytest.raises(ValueError, match=message):
        data.validate_catalog_transition(None, candidate)


def test_transition_accepts_equivalent_rules_and_additive_support() -> None:
    current, candidate = _catalog(), _catalog()
    old = _model(current)
    new = _model(candidate)
    old["tools"]["function"]["chat_completions"] = {
        "support": "conditional", "requires": {"reasoning_effort": ["low"]},
    }
    new["tools"]["function"]["chat_completions"] = {
        "support": "conditional", "requires": {"reasoning_effort": ["low", "medium"]},
        "excludes": {"reasoning_effort": ["medium"]},
    }
    new["function_calling"]["chat_completions"] = True  # Historical projection.
    assert data.validate_catalog_transition(current, candidate) is None
    new["tools"]["function"]["chat_completions"] = {"support": "always"}
    assert data.validate_catalog_transition(current, candidate) is None


def test_transition_rejects_recommended_effort_that_breaks_implicit_tool_requests():
    before = _catalog()
    _model(before)["tools"]["web_search"]["responses"] = {
        "support": "conditional",
        "requires": {"reasoning_effort": ["low"]},
    }
    after = deepcopy(before)
    _model(after)["recommended_profile"]["reasoning_effort"] = "high"
    with pytest.raises(ValueError, match="recommended reasoning effort"):
        data.validate_catalog_transition(before, after)


def test_transition_rejects_lower_max_output_limit() -> None:
    candidate = _catalog()
    _model(candidate)["limits"]["max_output_tokens"] -= 1

    with pytest.raises(ValueError, match="cannot lower max output"):
        data.validate_catalog_transition(None, candidate)


def test_transition_rejects_sampling_support_downgrade() -> None:
    current = _catalog()
    candidate = _catalog()
    _set_temperature(_model(current), "always", None, "omit_unless_configured")
    _set_temperature(
        _model(candidate), "conditional", ["low"], "omit_unless_configured"
    )

    with pytest.raises(ValueError, match="cannot narrow temperature"):
        data.validate_catalog_transition(current, candidate)


def test_transition_rejects_narrower_conditional_sampling_efforts() -> None:
    current = _catalog()
    candidate = _catalog()
    _set_temperature(
        _model(current), "conditional", ["low", "medium"], "omit_unless_configured"
    )
    _set_temperature(
        _model(candidate), "conditional", ["low"], "omit_unless_configured"
    )

    with pytest.raises(ValueError, match="cannot narrow temperature"):
        data.validate_catalog_transition(current, candidate)


async def test_irrelevant_subentries_do_not_load_request_rules(
    hass, monkeypatch
) -> None:
    manager = _stored_manager(hass)
    manager.catalog = _downloaded_candidate()
    hass.config_entries.async_entries.return_value = [
        SimpleNamespace(
            entry_id="entry",
            subentries={
                "task": SimpleNamespace(
                    subentry_type="ai_task", subentry_id="task", data={}
                )
            },
        )
    ]
    get_rules = AsyncMock()
    monkeypatch.setattr(runtime, "async_get_request_rules", get_rules)

    assert await manager._bundled_reset_would_invalidate_saved_reasoning() is False
    get_rules.assert_not_awaited()


async def test_catalog_check_rejects_invalid_saved_rule_then_recovers(
    manager, monkeypatch
) -> None:
    """A catalogue must not be staged while a persisted routing choice cannot build a request."""
    candidate = _downloaded_candidate()
    _transport(monkeypatch, json.dumps(candidate).encode())
    manager.hass.config_entries.async_entries.return_value = [_entry(_subentry())]
    rules = [
        {"action_type": "other", "action": {}},
        {"action_type": "model_routing", "action": {"reset": True}},
        {"action_type": "model_routing", "action": {"model": "{model}"}},
        {
            "id": "route",
            "action_type": "model_routing",
            "action": {"model": "gpt-5.6", "reasoning_effort": "not-an-effort"},
        },
    ]
    get_rules = AsyncMock(
        return_value=SimpleNamespace(snapshot=lambda: {"rules": rules})
    )
    monkeypatch.setattr(runtime, "async_get_request_rules", get_rules)

    rejected = await manager.async_check(force=True)
    assert rejected["source"] == "bundled"
    assert rejected["update_available"] is False
    assert (
        rejected["last_error"]
        == "Model data check failed; the current catalogue was kept."
    )
    assert manager.store.saved["available_catalog"] is None
    get_rules.assert_awaited_once_with(manager.hass, "entry", "agent")
    assert rejected["check_outcome"] == "saved_requests"
    assert "Assistant ID agent. Request Rule ID route." in rejected["last_check_error"]
    restarted = runtime.ModelCatalogManager(manager.hass)
    restarted.store = manager.store
    await restarted.async_load()
    assert restarted.status()["last_check_error"] == rejected["last_check_error"]
    assert not restarted.status()["update_available"]

    rules[-1]["action"]["reasoning_effort"] = "medium"
    accepted = await manager.async_check(force=True)
    assert accepted["update_available"] is True
    assert accepted["available_catalog_version"] == candidate["catalog_version"]
    assert manager.store.saved["available_catalog"] == candidate
    assert manager.catalog is None
    assert get_rules.await_count == 2


async def test_candidate_rejects_invalid_saved_agent_before_loading_rules(
    manager, monkeypatch
) -> None:
    manager.hass.config_entries.async_entries.return_value = [
        _entry(_subentry(effort="not-an-effort"))
    ]
    get_rules = AsyncMock()
    monkeypatch.setattr(runtime, "async_get_request_rules", get_rules)

    assert (
        await manager._candidate_preserves_saved_requests(_downloaded_candidate())
        is False
    )
    get_rules.assert_not_awaited()


@pytest.mark.parametrize("effort", ["high", "minimal"])
async def test_effort_only_route_preserves_the_model_it_can_inherit(
    manager, monkeypatch, effort
):
    manager.catalog = _expanded_candidate()
    data.activate_catalog(manager.catalog)
    manager.hass.config_entries.async_entries.return_value = [
        _entry(_subentry(model="gpt-4.1-mini"))
    ]
    rules = [
        {"action_type": "model_routing", "action": {
            "model": "gpt-5.6", "reasoning_effort": "low", "scope": "conversation",
        }},
        {"action_type": "model_routing", "action": {
            "reasoning_effort": effort, "scope": "request", "continue_to_ai": True,
        }},
    ]
    monkeypatch.setattr(
        runtime, "async_get_request_rules",
        AsyncMock(return_value=SimpleNamespace(snapshot=lambda: {"rules": rules})),
    )
    updated = deepcopy(manager.catalog)
    updated["catalog_version"] += 1
    _transport(monkeypatch, json.dumps(updated).encode())
    assert (await manager.async_check(force=True))["update_available"] is True
    assert (await manager.async_apply_update())["last_error"] is None
    reset = await manager.async_reset()
    assert (reset["last_error"] is None) is (effort == "high")


@pytest.mark.parametrize(
    "action",
    [
        {"model": "gpt-5.6", "reasoning_effort": "not-a-bundled-effort"},
        {"reasoning_effort": "not-a-bundled-effort"},
    ],
    ids=["fixed-model", "all-models"],
)
async def test_request_rule_reasoning_can_block_reset(
    hass, monkeypatch, action
) -> None:
    manager = _stored_manager(hass)
    manager.catalog = _downloaded_candidate()
    hass.config_entries.async_entries.return_value = [_entry(_subentry())]
    rules = SimpleNamespace(
        snapshot=lambda: {"rules": [{"action_type": "model_routing", "action": action}]}
    )
    monkeypatch.setattr(
        runtime, "async_get_request_rules", AsyncMock(return_value=rules)
    )

    assert await manager._bundled_reset_would_invalidate_saved_reasoning() is True


async def test_dynamic_and_reset_rules_do_not_block_catalog_reset(
    hass, monkeypatch
) -> None:
    manager = _stored_manager(hass)
    manager.catalog = _downloaded_candidate()
    hass.config_entries.async_entries.return_value = [_entry(_subentry())]
    rules = SimpleNamespace(
        snapshot=lambda: {
            "rules": [
                {"action_type": "other", "action": {}},
                {"action_type": "model_routing", "action": {"reset": True}},
                {
                    "action_type": "model_routing",
                    "action": {"reasoning_effort": "{effort}"},
                },
                {
                    "action_type": "model_routing",
                    "action": {
                        "model": "{model}",
                        "reasoning_effort": "medium",
                    },
                },
            ]
        }
    )
    monkeypatch.setattr(
        runtime, "async_get_request_rules", AsyncMock(return_value=rules)
    )

    assert await manager._bundled_reset_would_invalidate_saved_reasoning() is False


async def test_no_downloaded_catalog_never_blocks_reset(hass) -> None:
    manager = _stored_manager(hass)

    assert await manager._bundled_reset_would_invalidate_saved_reasoning() is False


@pytest.mark.asyncio
async def test_valid_model_routing_rule_continues_scanning(hass, monkeypatch) -> None:
    manager = runtime.ModelCatalogManager(hass)
    manager.catalog = _versioned_candidate()
    subentry = SimpleNamespace(
        subentry_id="agent",
        subentry_type="conversation",
        data={CONF_CHAT_MODEL: "gpt-5.6", CONF_REASONING_EFFORT: "medium"},
    )
    entry = SimpleNamespace(entry_id="entry", subentries={"agent": subentry})
    hass.config_entries.async_entries.return_value = [entry]
    rules = SimpleNamespace(
        snapshot=lambda: {
            "rules": [
                {
                    "action_type": "model_routing",
                    "action": {"model": "gpt-5.6", "reasoning_effort": "medium"},
                },
                {"action_type": "other", "action": {}},
            ]
        }
    )
    get_rules = AsyncMock(return_value=rules)
    monkeypatch.setattr(runtime, "async_get_request_rules", get_rules)

    assert await manager._bundled_reset_would_invalidate_saved_reasoning() is False
    get_rules.assert_awaited_once_with(hass, "entry", "agent")


@pytest.mark.parametrize(
    ("model", "effort", "expected"),
    [
        ("gpt-5.6", None, False),
        ("gpt-5.6", "high", False),
        ("gpt-5.6", "minimal", True),
        ("gpt-5.6", 42, False),
        ("private-model", "xhigh", False),
    ],
    ids=[
        "no-reasoning",
        "bundled-compatible",
        "download-only-reasoning",
        "legacy-malformed-reasoning",
        "unknown-model-with-inactive-legacy-effort",
    ],
)
async def test_bundled_reset_safeguard_checks_saved_conversation_reasoning(
    manager, monkeypatch, model, effort, expected
):
    manager.catalog = candidate()
    await set_saved_conversation(monkeypatch, manager, model=model, effort=effort)

    assert await manager._bundled_reset_would_invalidate_saved_reasoning() is expected


async def test_concurrent_ordinary_refreshes_share_one_fetch(manager, monkeypatch):
    raw = json.dumps(candidate()).encode()
    started = asyncio.Event()
    release = asyncio.Event()

    async def chunks(_size):
        started.set()
        await release.wait()
        yield raw

    response = SimpleNamespace(
        status=200,
        headers={"ETag": '"v2"'},
        content=SimpleNamespace(iter_chunked=chunks),
    )
    context = AsyncMock()
    context.__aenter__.return_value = response
    get = Mock(return_value=context)
    monkeypatch.setattr(
        runtime, "async_get_clientsession", lambda _: SimpleNamespace(get=get)
    )

    first = asyncio.create_task(manager.async_update())
    await started.wait()
    second = asyncio.create_task(manager.async_update())
    await asyncio.sleep(0)
    assert not second.done()

    release.set()
    first_result, second_result = await asyncio.gather(first, second)

    assert get.call_count == 1
    assert first_result == second_result
    assert first_result["source"] == "bundled"
    assert first_result["update_available"] is True
    assert first_result["last_error"] is None
    assert manager.catalog is None
    assert manager.available_catalog == candidate()
    assert manager.store.saved["catalog"] is None
    assert manager.store.saved["available_catalog"] == candidate()


def test_hot_transition_cannot_remove_previously_valid_reasoning_choice() -> None:
    current = _expanded_candidate()
    candidate = deepcopy(current)
    candidate["catalog_version"] += 1
    model = next(item for item in candidate["models"] if item["id"] == "gpt-5.6")
    model["reasoning"]["efforts"].remove("minimal")
    model["reasoning"]["by_api"]["responses"]["efforts"].remove("minimal")

    with pytest.raises(ValueError, match="cannot remove reasoning effort choices"):
        data.validate_catalog_transition(current, candidate)


def test_hot_transition_cannot_remove_reasoning_capability() -> None:
    candidate = deepcopy(data.BUNDLED_CATALOG)
    candidate["catalog_version"] += 1
    model = next(item for item in candidate["models"] if item["id"] == "gpt-5.6")
    model["reasoning"]["supported"] = False
    model["reasoning"]["efforts"] = []
    model["reasoning"]["openai_default"] = None
    for api in ("responses", "chat_completions"):
        model["reasoning"]["by_api"][api]["efforts"] = []
    model["recommended_profile"]["reasoning_effort"] = None
    for parameter in ("temperature", "top_p"):
        model[parameter] = {
            "support": "undocumented",
            "allowed_reasoning_efforts": None,
            "send_policy": "omit",
        }
    model["function_calling"]["chat_completions"] = False
    model["tools"]["function"]["chat_completions"] = {"support": "never"}

    with pytest.raises(ValueError, match="cannot remove reasoning effort choices"):
        data.validate_catalog_transition(None, candidate)


def test_new_exact_model_does_not_inherit_unknown_model_capabilities() -> None:
    """An unknown ID has no permissive family fallback to preserve in v2."""
    assert data.model_metadata("private-model")["status"] == "unknown"
    assert data.model_metadata("private-model")["reasoning"]["efforts"] == []

    candidate = deepcopy(data.BUNDLED_CATALOG)
    candidate["catalog_version"] += 1
    model = deepcopy(
        next(item for item in candidate["models"] if item["id"] == "gpt-4.1")
    )
    model.update(id="private-model", display_name="private-model")
    candidate["models"].append(model)

    data.validate_catalog_transition(None, candidate)


async def test_manager_rejects_narrowing_and_keeps_last_good_catalog(
    hass, monkeypatch
) -> None:
    manager = runtime.ModelCatalogManager(hass)
    manager.store = MemoryStore()
    current = _expanded_candidate()
    _transport(monkeypatch, json.dumps(current).encode(), etag='"v2"')
    checked = await manager.async_update(force=True)
    assert checked["last_error"] is None
    assert checked["update_available"] is True
    applied = await manager.async_apply_update()
    assert applied["last_error"] is None
    assert applied["source"] == "downloaded"

    candidate = deepcopy(current)
    candidate["catalog_version"] += 1
    model = next(item for item in candidate["models"] if item["id"] == "gpt-5.6")
    model["reasoning"]["efforts"].remove("minimal")
    model["reasoning"]["by_api"]["responses"]["efforts"].remove("minimal")
    _transport(monkeypatch, json.dumps(candidate).encode(), etag='"v3"')

    result = await manager.async_update(force=True)
    assert result["last_error"]
    assert manager.catalog == current
    assert manager.store.saved["catalog"] == current
    assert data.model_metadata("gpt-5.6")["reasoning"]["efforts"][-1] == "minimal"


async def test_restart_rejects_stored_override_that_narrows_bundled_choices(
    hass,
) -> None:
    candidate = deepcopy(data.BUNDLED_CATALOG)
    candidate["catalog_version"] += 1
    model = next(item for item in candidate["models"] if item["id"] == "gpt-5.6")
    model["reasoning"]["efforts"] = ["low"]
    model["reasoning"]["by_api"]["responses"]["efforts"] = ["low"]
    model["reasoning"]["by_api"]["chat_completions"]["efforts"] = ["low"]

    manager = runtime.ModelCatalogManager(hass)
    manager.store = MemoryStore()
    manager.store.saved = {
        "catalog": candidate,
        "etag": '"bad"',
        "last_checked": 0,
    }
    await manager.async_load()

    assert manager.catalog is None
    assert manager.status()["source"] == "bundled"
    assert manager.status()["last_error"]
    assert data.model_metadata("gpt-5.6")["reasoning"]["efforts"] == [
        "none",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    ]


async def test_reset_is_blocked_when_saved_agent_uses_download_only_choice(
    hass,
) -> None:
    current = _expanded_candidate()
    subentry = SimpleNamespace(
        data={
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_REASONING_EFFORT: "minimal",
        },
        subentry_id="conversation-subentry",
        subentry_type="conversation",
    )
    entry = SimpleNamespace(
        entry_id="catalog-entry",
        subentries={subentry.subentry_id: subentry},
    )
    hass.config_entries.async_entries.return_value = [entry]

    manager = runtime.ModelCatalogManager(hass)
    manager.store = MemoryStore()
    manager.catalog = current
    manager.etag = '"v2"'
    manager.store.saved = {
        "catalog": current,
        "etag": manager.etag,
        "last_checked": 0,
    }
    data.activate_catalog(current)

    result = await manager.async_reset()

    hass.config_entries.async_entries.assert_called_once_with(DOMAIN)
    assert result["source"] == "downloaded"
    assert "saved configuration" in result["last_error"]
    assert "blocked" in result["last_error"]
    assert manager.etag == '"v2"'
    assert manager.catalog == current
    assert manager.store.saved["catalog"] == current
    assert data.model_metadata("gpt-5.6")["reasoning"]["efforts"][-1] == "minimal"


@pytest.mark.parametrize("effort, blocked", [("minimal", True), ("low", False)])
async def test_saved_ai_task_catalogue_guards_do_not_load_request_rules(
    hass,
    monkeypatch,
    effort,
    blocked,
) -> None:
    """AI Task options are consumers without conversation Request Rules."""
    subentry = SimpleNamespace(
        data={
            **DEFAULT_AI_TASK_OPTIONS,
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_REASONING_EFFORT: effort,
        },
        subentry_id="ai-task-alpha",
        subentry_type="ai_task_data",
    )
    entry = SimpleNamespace(
        entry_id="provider-alpha",
        data={CONF_API_KEY: "sk-guard-test"},
        subentries={subentry.subentry_id: subentry},
    )
    hass.config_entries.async_entries.return_value = [entry]
    rules = AsyncMock(side_effect=AssertionError("AI Tasks have no Request Rules"))
    monkeypatch.setattr(runtime, "async_get_request_rules", rules)
    manager = runtime.ModelCatalogManager(hass)
    manager.catalog = _expanded_candidate()
    data.activate_catalog(manager.catalog)
    assert await manager._bundled_reset_would_invalidate_saved_reasoning() is blocked
    assert await manager._candidate_preserves_saved_requests(manager.catalog) is True
    assert await manager._candidate_preserves_saved_requests(data.BUNDLED_CATALOG) is (
        not blocked
    )
    rules.assert_not_awaited()


@pytest.mark.parametrize("kind", ["conversation", "ai_task_data"])
async def test_new_recognition_preserves_compatible_provider_token_field(hass, monkeypatch, kind):
    candidate = _catalog()
    new_model = _model(candidate)
    new_model = deepcopy(new_model)
    new_model.update(id="compatible-deployment", display_name="New exact match")
    candidate["models"].append(new_model)
    assistant = _subentry(model=new_model["id"])
    assistant.subentry_type = kind
    assistant.data.update(api_mode="chat_completions", max_function_calls_per_conversation=0)
    entry = _entry(assistant)
    entry.data = {"base_url": "https://compatible.example/v1"}
    hass.config_entries.async_entries.return_value = [entry]
    monkeypatch.setattr(runtime, "async_get_request_rules", AsyncMock(return_value=SimpleNamespace(snapshot=lambda: {"rules": []})))
    manager = runtime.ModelCatalogManager(hass)

    assert not await manager._candidate_preserves_saved_requests(candidate)
    assert manager._affected_route == (assistant.subentry_id, None)

    new_model["output_tokens"].update(chat_completions="max_tokens", legacy_max_tokens="chat_completions_only")
    assert await manager._candidate_preserves_saved_requests(candidate)


@pytest.mark.parametrize("feature", ["structured_outputs", "tools"])
async def test_catalogue_change_cannot_remove_a_task_callers_existing_capabilities(
    hass, feature
):
    subentry = SimpleNamespace(
        data={**DEFAULT_AI_TASK_OPTIONS, CONF_CHAT_MODEL: "gpt-5.6"},
        subentry_id="ai-task-alpha",
        subentry_type="ai_task_data",
    )
    entry = SimpleNamespace(
        entry_id="provider-alpha",
        data={CONF_API_KEY: "test"},
        subentries={subentry.subentry_id: subentry},
    )
    hass.config_entries.async_entries.return_value = [entry]
    manager = runtime.ModelCatalogManager(hass)
    candidate = _catalog()
    model = next(row for row in candidate["models"] if row["id"] == "gpt-5.6")
    if feature == "structured_outputs":
        model[feature] = False
    else:
        model["function_calling"].update(responses=False, chat_completions=False)
        model["tools"]["function"] = {
            name: {"support": "never"} for name in ("responses", "chat_completions")
        }
    assert not await manager._candidate_preserves_saved_requests(candidate)


@pytest.mark.parametrize("route", ["conversation", "rule", "task"])
@pytest.mark.parametrize("operation", ["apply", "reset"])
async def test_catalogue_publication_preserves_pdf_forced_responses(
    manager, monkeypatch, operation, route
):
    use_rule = route == "rule"
    narrowed = _downloaded_candidate()
    model = next(item for item in narrowed["models"] if item["id"] == "gpt-5")
    model["reasoning"]["by_api"]["responses"]["efforts"].remove("high")
    model["tools"]["web_search"]["responses"]["requires"]["reasoning_effort"].remove(
        "high"
    )
    candidate = data.validate_catalog(narrowed)
    subentry = _subentry(model="gpt-4.1" if use_rule else "gpt-5")
    if route == "task":
        subentry.subentry_type = "ai_task_data"
    subentry.data.update(api_mode="auto", max_function_calls_per_conversation=0)
    if not use_rule:
        subentry.data["reasoning_effort"] = "high"
    rules = (
        [
            {
                "id": "pdf-route",
                "action_type": "model_routing",
                "action": {"model": "gpt-5", "reasoning_effort": "high"},
            }
        ]
        if use_rule
        else []
    )
    manager.hass.config_entries.async_entries.return_value = [_entry(subentry)]
    monkeypatch.setattr(
        runtime,
        "async_get_request_rules",
        AsyncMock(return_value=SimpleNamespace(snapshot=lambda: {"rules": rules})),
    )
    if operation == "apply":
        # Saved requests report the impacted assistant even when the global
        # semantic guard independently rejects the package before discovery.
        assert not await manager._candidate_preserves_saved_requests(candidate)
        assert manager._affected_route == ("agent", "pdf-route" if use_rule else None)
        manager.available_catalog = candidate
        result = await manager.async_apply_update()
        assert manager.available_catalog is candidate
        assert "could not be applied" in result["last_error"]
        return
    else:
        manager.catalog = _downloaded_candidate()
        manager.catalog["catalog_version"] += 1
        monkeypatch.setattr(runtime, "BUNDLED_CATALOG", candidate)
        result = await manager.async_reset()
        assert manager.catalog is not None
    error = result["last_error"]
    assert "Assistant ID agent." in error
    if use_rule:
        assert "Request Rule ID pdf-route." in error
