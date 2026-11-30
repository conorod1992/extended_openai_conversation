"""Exercise stored and prospective capabilities at the catalog manager boundary."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    model_catalog as data,
    model_catalog_manager as runtime,
)
from tests.test_model_catalog_transitions import (
    MemoryStore,
    _downloaded_candidate,
    _entry,
    _subentry,
)


@pytest.fixture(autouse=True)
def bundled_generation():
    data.activate_catalog(None)
    yield
    data.activate_catalog(None)


def _add_model(catalogue, model_id):
    model = deepcopy(catalogue["defaults"])
    model.update(id=model_id, display_name=model_id, status="current", kind="alias")
    catalogue["models"].append(model)
    return model


@pytest.mark.parametrize("route", ["conversation", "ai_task_data", "rule"])
@pytest.mark.parametrize("provider", ["native", "azure", "compatible"])
@pytest.mark.parametrize("compatible", [True, False])
async def test_reset_preserves_the_saved_wire_route(
    hass, monkeypatch, route, provider, compatible
):
    candidate = _downloaded_candidate()
    model_id = "downloaded-model"
    model = _add_model(candidate, model_id)
    api = "auto" if provider == "native" else "chat_completions"
    if provider == "native" and compatible:
        model["auto_api"] = "responses"
    if (provider == "azure" and not compatible) or (
        provider == "compatible" and compatible
    ):
        model["output_tokens"].update(
            chat_completions="max_tokens", legacy_max_tokens="chat_completions_only"
        )

    deployment = "living-room-deployment" if provider == "azure" else model_id
    assistant = _subentry(model="gpt-4o" if route == "rule" else deployment)
    assistant.data.update(api_mode=api, max_function_calls_per_conversation=0)
    entry = _entry(assistant)
    if provider == "azure":
        entry.data = {"api_provider": "azure"}
        if route != "rule":
            assistant.data["azure_model"] = model_id
    elif provider == "compatible":
        entry.data = {"base_url": "https://compatible.example/v1"}
    rules = []
    if route == "rule":
        action = {"model": deployment, "scope": "request", "continue_to_ai": True}
        if provider == "azure":
            action["azure_model"] = model_id
        rules.append(
            {
                "id": "fixed",
                "enabled": True,
                "action_type": "model_routing",
                "action": action,
            }
        )
    else:
        assistant.subentry_type = route
    monkeypatch.setattr(
        runtime,
        "async_get_request_rules",
        AsyncMock(return_value=SimpleNamespace(snapshot=lambda: {"rules": rules})),
    )
    hass.config_entries.async_entries.return_value = [entry]
    manager = runtime.ModelCatalogManager(hass)
    manager.store = MemoryStore({"catalog": candidate})
    await manager.async_load()
    generation = data.catalog_generation()
    result = await manager.async_reset()

    if compatible:
        assert result["source"] == "bundled"
        assert result["last_error"] is None
        assert manager.store.saved["catalog"] is None
    else:
        assert result["source"] == "downloaded"
        assert "Assistant ID agent." in result["last_error"]
        if route == "rule":
            assert "Request Rule ID fixed." in result["last_error"]
        assert data.catalog_generation() == generation
        assert manager.store.saved == {"catalog": candidate}


@pytest.mark.parametrize("tampered", [False, True])
async def test_committed_active_catalogue_survives_a_changed_upgrade_comparator(
    hass, monkeypatch, tampered
):
    candidate = _downloaded_candidate()
    candidate["catalog_version"] += 1
    manager = runtime.ModelCatalogManager(hass)
    manager.store = MemoryStore()
    manager.available_catalog = data.validate_catalog(candidate)
    applied = await manager.async_apply_update()
    assert applied["source"] == "downloaded"
    saved = deepcopy(manager.store.saved)
    assert saved["active_catalog_fingerprint"] == data.catalog_activation_fingerprint(
        candidate
    )

    upgrade = deepcopy(data.BUNDLED_CATALOG)
    upgrade["catalog_version"] += 1
    upgrade["models"][0]["limits"]["max_output_tokens"] += 1
    bundled = data.validate_catalog(upgrade)
    monkeypatch.setattr(runtime, "BUNDLED_CATALOG", bundled)
    monkeypatch.setattr(data, "BUNDLED_CATALOG", bundled)
    monkeypatch.setattr(
        data,
        "_bundled_effective",
        {**bundled, "models": list(bundled.resolved.values())},
    )
    with pytest.raises(ValueError, match="lower max output"):
        data.validate_catalog_transition(None, candidate)
    if tampered:
        saved["catalog"]["models"][0]["display_name"] = "Unverified edit"

    restarted = runtime.ModelCatalogManager(hass)
    restarted.store = MemoryStore(saved)
    await restarted.async_load()

    assert restarted.catalog == (None if tampered else candidate)
    assert bool(restarted.last_error) is tampered
    assert restarted.store.save_calls == 0


@pytest.mark.parametrize("saved_as", ["catalog", "available_catalog", "malformed"])
async def test_legacy_active_catalogue_retains_a_demonstrably_dependent_saved_assistant(
    hass, saved_as
):
    candidate = _downloaded_candidate()
    # Earlier consumers compared the model-wide union and admitted this narrowing.
    candidate["models"][0]["reasoning"]["by_api"]["chat_completions"]["efforts"].remove(
        "max"
    )
    model = _add_model(candidate, "saved-target")
    model["limits"]["max_output_tokens"] = 40000
    with pytest.raises(ValueError, match="reasoning effort choices"):
        data.validate_catalog_transition(None, candidate)
    if saved_as == "malformed":
        model["display_name"] = "\ud800"
    assistant = _subentry(model="saved-target")
    assistant.data.update(max_tokens=25000, max_function_calls_per_conversation=0)
    broken = _subentry(model="gpt-4o")
    broken.data["max_function_calls_per_conversation"] = "invalid legacy budget"
    broken_entry = _entry(broken)
    broken_entry.entry_id = "unrelated-broken-entry"
    hass.config_entries.async_entries.return_value = [broken_entry, _entry(assistant)]
    manager = runtime.ModelCatalogManager(hass)
    manager.store = MemoryStore(
        {("catalog" if saved_as == "malformed" else saved_as): candidate}
    )

    await manager.async_load()

    assert manager.available_catalog is None
    assert manager.catalog == (candidate if saved_as == "catalog" else None)
    assert data.model_metadata("saved-target")["limits"]["max_output_tokens"] == (
        40000 if saved_as == "catalog" else 16384
    )
