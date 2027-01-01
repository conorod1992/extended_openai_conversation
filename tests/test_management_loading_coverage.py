"""Coverage for independent Management overview projections."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    management_loading_performance as loading,
    management_setup_health,
)


def _entry_and_subentry():
    entry = SimpleNamespace(
        entry_id="entry",
        title="Provider",
        data={},
        runtime_data=None,
    )
    subentry = SimpleNamespace(
        subentry_id="agent",
        title="Assistant",
        data={},
    )
    return entry, subentry


@pytest.mark.asyncio
async def test_overview_usage_detail_hides_latest_for_non_admin(
    hass, monkeypatch
) -> None:
    entry, subentry = _entry_and_subentry()
    manager = object()
    monkeypatch.setattr(loading, "async_get_usage", AsyncMock(return_value=manager))
    monkeypatch.setattr(
        loading,
        "usage_summary",
        lambda value: {
            "today": {"total_tokens": 42},
            "latest": {"request_id": "private"},
        },
    )

    result = await loading.async_overview_detail(
        hass,
        entry,
        subentry,
        is_admin=False,
        kind="usage",
    )

    assert result == {"kind": "usage", "usage": {"restricted": True, "latest": None}}
    loading.async_get_usage.assert_not_awaited()


@pytest.mark.asyncio
async def test_overview_usage_detail_keeps_latest_for_admin(hass, monkeypatch) -> None:
    entry, subentry = _entry_and_subentry()
    monkeypatch.setattr(loading, "async_get_usage", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        loading,
        "usage_summary",
        lambda _value: {
            "today": {},
            "latest": {"request_id": "visible"},
        },
    )

    result = await loading.async_overview_detail(
        hass,
        entry,
        subentry,
        is_admin=True,
        kind="usage",
    )

    assert result["agent"]["tokens_today"] is None
    assert result["usage"]["latest"] == {"request_id": "visible"}


@pytest.mark.asyncio
async def test_overview_memory_detail_projects_count_and_health(
    hass, monkeypatch
) -> None:
    entry, subentry = _entry_and_subentry()
    monkeypatch.setattr(
        loading,
        "async_get_memory",
        AsyncMock(return_value=SimpleNamespace(memory_count=7, needs_storage_repair=False)),
    )

    result = await loading.async_overview_detail(
        hass,
        entry,
        subentry,
        is_admin=True,
        kind="memory",
    )

    assert result["agent"]["memory_count"] == 7
    health = result["setup_health"]["memory"]
    assert health["available"] is True and health["loading"] is False
    assert health["repair_required"] is False


@pytest.mark.asyncio
async def test_overview_knowledge_detail_projects_feature_status(
    hass, monkeypatch
) -> None:
    entry, subentry = _entry_and_subentry()
    monkeypatch.setattr(
        loading,
        "async_get_knowledge",
        AsyncMock(return_value=SimpleNamespace(source_count=3, total_source_count=3, needs_storage_repair=False)),
    )
    feature = Mock(return_value={"knowledge": "ready"})
    monkeypatch.setattr(loading, "management_feature_status", feature)

    result = await loading.async_overview_detail(
        hass,
        entry,
        subentry,
        is_admin=True,
        kind="knowledge",
    )

    assert result["agent"]["knowledge_source_count"] == 3
    assert result["agent"]["feature_status"] == {"knowledge": "ready"}
    assert result["setup_health"]["knowledge"]["source_count"] == 3
    feature.assert_called_once_with({}, knowledge_source_count=3, knowledge_total_source_count=3)


@pytest.mark.asyncio
async def test_overview_guest_mode_detail_uses_loaded_status(hass, monkeypatch) -> None:
    entry, subentry = _entry_and_subentry()
    guest = SimpleNamespace(status=Mock(return_value={"active": True}))
    monkeypatch.setattr(
        loading,
        "async_get_guest_mode",
        AsyncMock(return_value=guest),
    )

    result = await loading.async_overview_detail(
        hass,
        entry,
        subentry,
        is_admin=True,
        kind="guest_mode",
    )

    assert result["agent"]["guest_mode"] == {
        "active": True,
        "has_home_assistant_exclusions": False,
        "has_home_assistant_restrictions": True,
    }
    guest.status.assert_called_once()


@pytest.mark.asyncio
async def test_overview_setup_health_detail_projects_repair_issue_and_exposure(
    hass, monkeypatch
) -> None:
    entry, subentry = _entry_and_subentry()
    monkeypatch.setattr(
        loading,
        "management_function_tool_health",
        lambda _options: {
            "enabled_count": 2,
            "validation_error": "broken Function Tool",
        },
    )
    monkeypatch.setattr(
        management_setup_health,
        "_exposed_entity_count",
        lambda _hass: 9,
    )

    result = await loading.async_overview_detail(
        hass,
        entry,
        subentry,
        is_admin=True,
        kind="setup_health",
    )

    assert result["agent"]["function_count"] == 2
    assert result["agent"]["configuration_issue"] == {
        "field": loading.CONF_FUNCTION_TOOLS,
        "message": "broken Function Tool",
        "repairable": True,
    }
    assert result["setup_health"]["exposed_entity_count"] == 9
    assert result["setup_health"]["exposed_entity_count_loading"] is False


@pytest.mark.asyncio
async def test_overview_setup_health_tolerates_exposure_projection_failure(
    hass, monkeypatch
) -> None:
    entry, subentry = _entry_and_subentry()
    monkeypatch.setattr(
        loading,
        "management_function_tool_health",
        lambda _options: {"enabled_count": 0},
    )

    def fail(_hass):
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(management_setup_health, "_exposed_entity_count", fail)

    result = await loading.async_overview_detail(
        hass,
        entry,
        subentry,
        is_admin=True,
        kind="setup_health",
    )

    assert result["setup_health"]["exposed_entity_count"] is None
    assert "configuration_issue" not in result["agent"]


@pytest.mark.asyncio
async def test_overview_primary_falls_back_when_health_projection_fails(
    hass, monkeypatch
) -> None:
    entry, subentry = _entry_and_subentry()
    monkeypatch.setattr(
        loading,
        "peek_function_tool_health",
        lambda _options: None,
    )
    monkeypatch.setattr(
        loading,
        "_agent_snapshot",
        lambda *_args, **_kwargs: {
            "knowledge_source_count": 0,
        },
    )
    monkeypatch.setattr(
        loading,
        "settings_snapshot",
        lambda _options: {"timeout": 30},
    )
    monkeypatch.setattr(
        management_setup_health,
        "build_setup_health_facts",
        Mock(side_effect=RuntimeError("health unavailable")),
    )

    result = await loading.async_overview_primary(
        hass,
        entry,
        subentry,
        is_admin=True,
    )

    health = result["setup_health"]
    assert health["unavailable"] is True
    assert health["function_tools"] == {"loading": True}
    assert health["provider_runtime"]["client_loaded"] is False
    assert health["can_manage"] is True


async def test_function_preview_exception_does_not_hide_overview(
    hass, monkeypatch, caplog
):
    entry, subentry = _entry_and_subentry()
    preview = Mock(side_effect=RuntimeError("broken preview"))
    monkeypatch.setattr(loading, "peek_function_tool_health", preview)
    result = await loading.async_overview_primary(hass, entry, subentry, is_admin=True)
    assert result["agent"]["title"] == subentry.title
    assert result["agent"]["function_count"] is None
    preview.assert_called_once()
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert sum("Overview Function Tool preview unavailable" in m for m in warnings) == 1
    assert "broken preview" not in caplog.text


def test_precomputed_overview_does_not_reopen_knowledge_or_guest_mode(
    hass, monkeypatch
):
    entry, subentry = _entry_and_subentry()
    knowledge = SimpleNamespace(
        initialized=True,
        needs_storage_repair=False,
        source_count=2,
        total_source_count=4,
    )
    monkeypatch.setattr(loading, "get_loaded_knowledge", Mock(return_value=knowledge))
    live = loading._agent_snapshot(hass, entry, subentry)
    monkeypatch.setattr(
        loading, "get_loaded_knowledge", Mock(side_effect=AssertionError)
    )
    monkeypatch.setattr(
        loading, "get_loaded_guest_mode", Mock(side_effect=AssertionError)
    )
    cached = loading._agent_snapshot(
        hass,
        entry,
        subentry,
        guest_status=live["guest_mode"],
        knowledge_source_count=2,
        knowledge_total_source_count=4,
    )
    assert cached == live
    loading.get_loaded_knowledge.assert_not_called()
    loading.get_loaded_guest_mode.assert_not_called()


@pytest.mark.asyncio
async def test_memory_detail_without_viewer_never_defaults_to_global_count(
    hass, monkeypatch
):
    entry, subentry = _entry_and_subentry()
    memory = SimpleNamespace(memory_count=7, needs_storage_repair=False)
    monkeypatch.setattr(loading, "async_get_memory", AsyncMock(return_value=memory))
    detail = await loading.async_overview_detail(
        hass, entry, subentry, is_admin=False, kind="memory"
    )
    assert detail["agent"] == {"personal_memory_count": None}
