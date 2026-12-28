"""Behavioural coverage for Extended OpenAI service handlers."""

from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock

from openai import OpenAIError
import pytest

from custom_components.extended_openai_conversation_responses import services
from custom_components.extended_openai_conversation_responses.agent_config import (
    validate_function_tools,
)
from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_RESPONSES,
    CONF_API_MODE,
    CONF_API_PROVIDER,
    CONF_BASE_URL,
    DEFAULT_CONF_BASE_URL,
    DOMAIN,
    SERVICE_MEMORY_CLEAR,
    SERVICE_MEMORY_DELETE,
    SERVICE_MEMORY_LIST,
    SERVICE_PROCESS,
    SERVICE_QUERY_IMAGE,
    SERVICE_REBUILD_MEMORY_EMBEDDINGS,
    SERVICE_RELOAD_SKILLS,
)
from custom_components.extended_openai_conversation_responses.memory import MemoryRecord
from custom_components.extended_openai_conversation_responses.model_capabilities import (
    ModelCapabilityError,
)
from custom_components.extended_openai_conversation_responses.services import (
    SERVICE_ENABLE_FUNCTION_GROUPS,
    async_set_function_groups_enabled,
    async_set_function_tools_enabled,
    async_setup_services,
    encode_image,
    prepare_image_params,
    resolve_memory_agent,
    to_image_param,
)
from custom_components.extended_openai_conversation_responses.skills import SkillManager
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_KEY
from homeassistant.exceptions import HomeAssistantError


async def _handlers(hass) -> dict[str, object]:
    await async_setup_services(hass, {})
    return {
        registration.args[1]: registration.args[2]
        for registration in hass.services.async_register.call_args_list
        if registration.args[0] == DOMAIN
    }


def _call(data: dict, user_id: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(data=data, context=SimpleNamespace(user_id=user_id))


@pytest.mark.parametrize(
    ("entry", "registry_entry", "message"),
    [
        (None, None, "Config entry not found"),
        (
            SimpleNamespace(domain="other", subentries={}),
            None,
            "Config entry not found",
        ),
        (
            SimpleNamespace(domain=DOMAIN, subentries={}),
            SimpleNamespace(config_entry_id="other", config_subentry_id="agent"),
            "does not belong",
        ),
        (
            SimpleNamespace(domain=DOMAIN, subentries={}),
            SimpleNamespace(config_entry_id="entry", config_subentry_id=None),
            "not linked to a subentry",
        ),
        (SimpleNamespace(domain=DOMAIN, subentries={}), None, "agent not found"),
    ],
)
def test_resolve_memory_agent_rejects_invalid_references(
    hass, monkeypatch, entry, registry_entry, message
) -> None:
    hass.config_entries.async_get_entry.return_value = entry
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.services.er.async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _reference: registry_entry),
    )

    with pytest.raises(HomeAssistantError, match=message):
        resolve_memory_agent(hass, "entry", "agent")


async def test_function_state_actions_report_unknown_names(hass, monkeypatch) -> None:
    subentry = SimpleNamespace(
        subentry_id="agent",
        subentry_type="conversation",
        data={
            "functions": [
                {
                    "spec": {
                        "name": "known",
                        "description": "Known",
                        "parameters": {"type": "object", "properties": {}},
                    },
                    "function": {"type": "native", "name": "get_energy"},
                }
            ],
            "function_groups": [
                {
                    "id": "known-group",
                    "name": "Known",
                    "description": "Known group",
                    "loading_mode": "on_demand",
                    "functions": ["known"],
                }
            ],
        },
    )
    entry = SimpleNamespace(domain=DOMAIN, subentries={"agent": subentry})
    hass.config_entries.async_get_entry.return_value = entry
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.services.er.async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _reference: None),
    )

    with pytest.raises(HomeAssistantError, match="Function Tool not found: missing"):
        await async_set_function_tools_enabled(
            hass, "entry", "agent", ["missing", "missing"], True
        )
    with pytest.raises(HomeAssistantError, match="Function Group not found: missing"):
        await async_set_function_groups_enabled(
            hass, "entry", "agent", ["missing", "missing"], True
        )
    hass.config_entries.async_update_subentry.assert_not_called()


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, "chat_completions"])
async def test_query_image_builds_provider_request_for_each_api_mode(
    hass, monkeypatch, api_mode
) -> None:
    response = SimpleNamespace(model_dump=lambda: {"id": "response-id"})
    responses_create = AsyncMock(return_value=response)
    chat_create = AsyncMock(return_value=response)
    entry = SimpleNamespace(
        domain=DOMAIN,
        state=ConfigEntryState.LOADED,
        runtime_data=SimpleNamespace(
            responses=SimpleNamespace(create=responses_create),
            chat=SimpleNamespace(completions=SimpleNamespace(create=chat_create)),
        ),
    )
    hass.config_entries.async_get_entry.return_value = entry
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.services.get_api_mode",
        lambda _requested, _model: api_mode,
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.request.normalize_output_token_limit",
        lambda _model, mode, value: (
            "max_output_tokens"
            if mode == API_MODE_RESPONSES
            else "max_completion_tokens",
            value,
        ),
    )
    ensure_success = MagicMock()
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.services.ensure_successful_responses_result",
        ensure_success,
    )
    handlers = await _handlers(hass)

    result = await handlers[SERVICE_QUERY_IMAGE](
        _call(
            {
                "config_entry": "entry",
                "model": "gpt-test",
                CONF_API_MODE: api_mode,
                "prompt": "What is shown?",
                "images": [{"url": "https://example.test/image.png"}],
                "max_tokens": 123,
            }
        )
    )

    assert result == {"id": "response-id"}
    if api_mode == API_MODE_RESPONSES:
        kwargs = responses_create.await_args.kwargs
        assert kwargs["input"][0]["content"] == [
            {"type": "input_text", "text": "What is shown?"},
            {
                "type": "input_image",
                "image_url": "https://example.test/image.png",
                "detail": "auto",
            },
        ]
        assert kwargs["max_output_tokens"] == 123
        assert kwargs["store"] is False
        ensure_success.assert_called_once_with(response)
        chat_create.assert_not_awaited()
    else:
        kwargs = chat_create.await_args.kwargs
        assert kwargs["messages"][0]["content"][1] == {
            "type": "image_url",
            "image_url": {"url": "https://example.test/image.png"},
        }
        assert kwargs["max_completion_tokens"] == 123
        responses_create.assert_not_awaited()


async def test_query_image_rejects_output_limit_before_provider_call(
    hass, monkeypatch
) -> None:
    responses_create = AsyncMock()
    entry = SimpleNamespace(
        domain=DOMAIN,
        state=ConfigEntryState.LOADED,
        runtime_data=SimpleNamespace(
            responses=SimpleNamespace(create=responses_create),
            chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock())),
        ),
    )
    hass.config_entries.async_get_entry.return_value = entry
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.services.get_api_mode",
        lambda _requested, _model: API_MODE_RESPONSES,
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.request.normalize_output_token_limit",
        MagicMock(side_effect=ModelCapabilityError("limit exceeds model maximum")),
    )
    handlers = await _handlers(hass)

    with pytest.raises(HomeAssistantError, match="limit exceeds model maximum"):
        await handlers[SERVICE_QUERY_IMAGE](
            _call(
                {
                    "config_entry": "entry",
                    "model": "gpt-test",
                    CONF_API_MODE: API_MODE_RESPONSES,
                    "prompt": "What is shown?",
                    "images": [{"url": "https://example.test/image.png"}],
                    "max_tokens": 1001,
                }
            )
        )

    responses_create.assert_not_awaited()


async def test_query_image_translates_provider_error_and_requests_reauthentication(
    hass, monkeypatch
) -> None:
    entry = SimpleNamespace(
        domain=DOMAIN,
        state=ConfigEntryState.LOADED,
        runtime_data=SimpleNamespace(
            responses=SimpleNamespace(
                create=AsyncMock(side_effect=OpenAIError("provider unavailable"))
            )
        ),
    )
    hass.config_entries.async_get_entry.return_value = entry
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.services.get_api_mode",
        lambda *_: API_MODE_RESPONSES,
    )
    reauthenticate = MagicMock()
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.services.request_reauthentication",
        reauthenticate,
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.services.provider_user_message",
        lambda _err: "Provider request failed",
    )
    handlers = await _handlers(hass)

    with pytest.raises(HomeAssistantError, match="Error generating image: Provider"):
        await handlers[SERVICE_QUERY_IMAGE](
            _call(
                {
                    "config_entry": "entry",
                    "model": "gpt-test",
                    CONF_API_MODE: API_MODE_RESPONSES,
                    "prompt": "inspect",
                    "images": [{"url": "https://example.test/image.png"}],
                    "max_tokens": 100,
                }
            )
        )
    reauthenticate.assert_called_once_with(hass, entry, ANY)


async def test_query_image_rejects_wrong_config_entry(hass) -> None:
    hass.config_entries.async_get_entry.return_value = SimpleNamespace(domain="other")
    handlers = await _handlers(hass)

    with pytest.raises(HomeAssistantError, match="Config entry not found"):
        await handlers[SERVICE_QUERY_IMAGE](
            _call(
                {
                    "config_entry": "entry",
                    "model": "gpt-test",
                    CONF_API_MODE: API_MODE_RESPONSES,
                    "prompt": "inspect",
                    "images": [{"url": "https://example.test/image.png"}],
                    "max_tokens": 100,
                }
            )
        )


async def test_change_config_validates_and_saves_provider_settings(
    hass, monkeypatch
) -> None:
    from homeassistant.config_entries import ConfigEntryState

    entry = SimpleNamespace(
        entry_id="entry",
        state=ConfigEntryState.LOADED,
        disabled_by=None,
        domain=DOMAIN,
        data={CONF_API_KEY: "old", CONF_BASE_URL: "https://custom.test/v1"},
    )
    hass.config_entries.async_get_entry.return_value = entry
    authenticate = AsyncMock(return_value=object())
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.services.get_authenticated_client",
        authenticate,
    )
    handlers = await _handlers(hass)

    await handlers["change_config"](
        _call(
            {
                "config_entry": "entry",
                CONF_API_KEY: "new",
                CONF_BASE_URL: DEFAULT_CONF_BASE_URL,
            }
        )
    )

    authenticate.assert_awaited_once()
    assert authenticate.await_args.kwargs["api_key"] == "new"
    assert authenticate.await_args.kwargs["base_url"] == DEFAULT_CONF_BASE_URL
    saved = hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert saved == {CONF_API_KEY: "new", CONF_BASE_URL: DEFAULT_CONF_BASE_URL, "connection_headers_only": True}
    assert authenticate.await_args.kwargs["connection_headers_only"] is True


async def test_change_config_ignores_empty_update_and_rejects_invalid_entry(
    hass,
) -> None:
    handlers = await _handlers(hass)
    hass.config_entries.async_get_entry.return_value = SimpleNamespace(
        domain=DOMAIN, data={CONF_API_KEY: "key"}
    )
    await handlers["change_config"](_call({"config_entry": "entry"}))
    hass.config_entries.async_update_entry.assert_not_called()

    hass.config_entries.async_get_entry.return_value = None
    with pytest.raises(HomeAssistantError, match="Config entry entry not found"):
        await handlers["change_config"](
            _call({"config_entry": "entry", CONF_API_KEY: "new"})
        )


async def test_change_config_rejects_azure_without_endpoint(hass) -> None:
    hass.config_entries.async_get_entry.return_value = SimpleNamespace(
        domain=DOMAIN, data={CONF_API_KEY: "key"}
    )
    handlers = await _handlers(hass)

    with pytest.raises(HomeAssistantError, match="requires a custom base URL"):
        await handlers["change_config"](
            _call({"config_entry": "entry", CONF_API_PROVIDER: "azure"})
        )
    hass.config_entries.async_update_entry.assert_not_called()


async def test_change_config_translates_authentication_error(hass, monkeypatch) -> None:
    hass.config_entries.async_get_entry.return_value = SimpleNamespace(
        domain=DOMAIN, data={CONF_API_KEY: "old"}
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.services.get_authenticated_client",
        AsyncMock(side_effect=OpenAIError("invalid key")),
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.services.provider_user_message",
        lambda _err: "Invalid credentials",
    )
    handlers = await _handlers(hass)

    with pytest.raises(HomeAssistantError, match="Invalid credentials"):
        await handlers["change_config"](
            _call({"config_entry": "entry", CONF_API_KEY: "new"})
        )
    hass.config_entries.async_update_entry.assert_not_called()


async def test_change_config_does_not_overwrite_concurrent_update(
    hass, monkeypatch
) -> None:
    entry = SimpleNamespace(domain=DOMAIN, data={CONF_API_KEY: "old"})
    hass.config_entries.async_get_entry.return_value = entry

    async def authenticate(**_kwargs):
        entry.data = {CONF_API_KEY: "changed elsewhere"}

    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.services.get_authenticated_client",
        authenticate,
    )
    handlers = await _handlers(hass)

    with pytest.raises(HomeAssistantError, match=r"changed while.*validated"):
        await handlers["change_config"](
            _call({"config_entry": "entry", CONF_API_KEY: "new"})
        )
    hass.config_entries.async_update_entry.assert_not_called()


async def test_reload_skills_returns_loaded_count(hass, monkeypatch) -> None:
    manager = SimpleNamespace(
        async_load_skills=AsyncMock(), get_all_skills=MagicMock(return_value=[1, 2, 3])
    )
    monkeypatch.setattr(
        SkillManager, "async_get_instance", AsyncMock(return_value=manager)
    )
    handlers = await _handlers(hass)

    assert await handlers[SERVICE_RELOAD_SKILLS](_call({})) == {"loaded_skills": 3}
    manager.async_load_skills.assert_awaited_once_with()


def _record(memory_id: str) -> MemoryRecord:
    return MemoryRecord(
        memory_id=memory_id,
        user_id="alice",
        content="Prefers tea",
        category="preference",
        source="explicit",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )


async def _memory_handlers(hass, monkeypatch, memory):
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.services.resolve_memory_agent",
        lambda *_args: ("entry", "agent"),
    )
    get_memory = AsyncMock(return_value=memory)
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.services.async_get_memory",
        get_memory,
    )
    return await _handlers(hass), get_memory


async def test_memory_list_supports_browse_and_search(hass, monkeypatch) -> None:
    hass.auth.async_get_user.return_value = SimpleNamespace(is_active=True, system_generated=False)
    memory = SimpleNamespace(
        async_list=AsyncMock(return_value=[_record("listed")]),
        async_search=AsyncMock(return_value=[_record("found")]),
    )
    handlers, get_memory = await _memory_handlers(hass, monkeypatch, memory)

    listed = await handlers[SERVICE_MEMORY_LIST](
        _call(
            {
                "config_entry": "entry",
                "agent_id": "agent",
                "category": "preference",
                "limit": 10,
                "offset": 5,
            },
            "alice",
        )
    )
    found = await handlers[SERVICE_MEMORY_LIST](
        _call(
            {
                "config_entry": "entry",
                "agent_id": "agent",
                "query": "tea",
                "limit": 3,
                "offset": 0,
            },
            "alice",
        )
    )

    assert listed["memories"][0]["memory_id"] == "listed"
    assert found["memories"][0]["memory_id"] == "found"
    memory.async_list.assert_awaited_once_with("alice", "preference", 10, 5)
    memory.async_search.assert_awaited_once_with("alice", "tea", None, 3, offset=0)
    get_memory.assert_awaited_with(hass, "entry", "agent")


async def test_memory_delete_and_clear_are_user_scoped(hass, monkeypatch) -> None:
    hass.auth.async_get_user.return_value = SimpleNamespace(is_active=True, system_generated=False)
    memory = SimpleNamespace(
        async_delete=AsyncMock(return_value=2),
        async_clear=AsyncMock(return_value=4),
    )
    handlers, _ = await _memory_handlers(hass, monkeypatch, memory)

    deleted = await handlers[SERVICE_MEMORY_DELETE](
        _call(
            {
                "config_entry": "entry",
                "agent_id": "agent",
                "memory_ids": ["one", "two"],
            },
            "alice",
        )
    )
    cleared = await handlers[SERVICE_MEMORY_CLEAR](
        _call(
            {
                "config_entry": "entry",
                "agent_id": "agent",
                "confirm": True,
                "category": "preference",
            },
            "alice",
        )
    )

    assert deleted == {"deleted": 2}
    assert cleared == {"deleted": 4}
    memory.async_delete.assert_awaited_once_with("alice", ["one", "two"])
    memory.async_clear.assert_awaited_once_with("alice", "preference")


async def test_memory_clear_requires_explicit_confirmation(hass) -> None:
    handlers = await _handlers(hass)

    with pytest.raises(HomeAssistantError, match="Set confirm to true"):
        await handlers[SERVICE_MEMORY_CLEAR](
            _call(
                {
                    "config_entry": "entry",
                    "agent_id": "agent",
                    "confirm": False,
                }
            )
        )


async def test_rebuild_memory_embeddings_requires_admin_and_targets_one_agent(
    hass, monkeypatch
):
    memory = SimpleNamespace(async_rebuild_embedding_cache=AsyncMock())
    handlers, get_memory = await _memory_handlers(hass, monkeypatch, memory)
    rebuild = handlers[SERVICE_REBUILD_MEMORY_EMBEDDINGS]
    data = {"config_entry": "entry", "agent_id": "agent"}
    hass.auth.async_get_user.return_value = SimpleNamespace(is_admin=False, is_active=True)
    with pytest.raises(HomeAssistantError, match="Administrator permission"):
        await rebuild(_call(data, "alice"))
    get_memory.assert_not_awaited()
    hass.auth.async_get_user.return_value = SimpleNamespace(is_admin=True, is_active=True)
    await rebuild(_call(data, "alice"))
    get_memory.assert_awaited_once_with(hass, "entry", "agent")
    memory.async_rebuild_embedding_cache.assert_awaited_once_with()


async def test_guest_mode_update_translates_invalid_interval(hass, monkeypatch) -> None:
    entry = SimpleNamespace(
        domain=DOMAIN,
        subentries={"agent": SimpleNamespace(subentry_type="conversation")},
    )
    hass.config_entries.async_get_entry.return_value = entry
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.services.er.async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _reference: None),
    )
    manager = SimpleNamespace(
        async_update_trusted=AsyncMock(side_effect=ValueError("end precedes start"))
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.services.async_get_guest_mode",
        AsyncMock(return_value=manager),
    )
    handlers = await _handlers(hass)

    with pytest.raises(HomeAssistantError, match="end precedes start"):
        await handlers["guest_mode_update"](
            _call(
                {
                    "config_entry": "entry",
                    "agent_id": "agent",
                    "active_from": "later",
                    "active_until": "earlier",
                    "indefinite": False,
                }
            )
        )


def test_image_parameters_preserve_remote_urls_and_encode_local_images(
    hass, tmp_path
) -> None:
    remote = {"url": "https://example.test/image.png", "caption": "remote"}
    assert to_image_param(hass, remote) == remote

    image_path = tmp_path / "tiny.png"
    image_path.write_bytes(b"png bytes")
    hass.config.is_allowed_path.return_value = True
    converted = to_image_param(hass, {"url": str(image_path)})
    assert converted["url"] == "data:image/png;base64,cG5nIGJ5dGVz"
    assert encode_image(str(image_path)) == "cG5nIGJ5dGVz"


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        ("denied", "no access to path"),
        ("missing", "does not exist"),
        ("directory", "is not a file"),
        ("text", "is not an image"),
    ],
)
def test_image_parameters_reject_invalid_local_sources(
    hass, tmp_path, setup, message
) -> None:
    path = tmp_path / ("asset.txt" if setup == "text" else "asset.png")
    hass.config.is_allowed_path.return_value = setup != "denied"
    if setup == "directory":
        path.mkdir()
    elif setup == "text":
        path.write_text("not an image")

    with pytest.raises(HomeAssistantError, match=message):
        to_image_param(hass, {"url": str(path)})


def test_prepare_image_params_enforces_attachment_limit(hass) -> None:
    from custom_components.extended_openai_conversation_responses.resource_limits import (
        MAX_ATTACHMENT_COUNT,
    )

    images = [{"url": "https://example.test/image.png"}] * (MAX_ATTACHMENT_COUNT + 1)
    with pytest.raises(HomeAssistantError, match="At most"):
        prepare_image_params(hass, images)


async def test_function_group_service_requires_an_existing_admin_user(hass) -> None:
    hass.auth.async_get_user.return_value = None
    handlers = await _handlers(hass)

    with pytest.raises(HomeAssistantError, match="Administrator permission"):
        await handlers[SERVICE_ENABLE_FUNCTION_GROUPS](
            _call(
                {
                    "config_entry": "entry",
                    "agent_id": "agent",
                    "function_groups": ["group"],
                },
                "deleted-user",
            )
        )


# Consolidated second-pass service-handler regressions.
@pytest.mark.parametrize(
    "helper",
    [
        services.async_set_function_tools_enabled,
        services.async_set_function_groups_enabled,
    ],
)
async def test_function_state_update_handles_entry_disappearing_after_resolution(
    hass, monkeypatch: pytest.MonkeyPatch, helper
) -> None:
    """A config entry removed after target resolution must fail cleanly."""
    monkeypatch.setattr(
        services,
        "resolve_memory_agent",
        lambda *_args: ("entry", "agent"),
    )
    hass.config_entries.async_get_entry.return_value = None

    with pytest.raises(HomeAssistantError, match="Config entry not found"):
        await helper(hass, "entry", "agent", ["target"], True)

    hass.config_entries.async_update_subentry.assert_not_called()


async def test_process_auto_selection_skips_stale_and_unrelated_registry_entries(
    hass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Automatic agent discovery should ignore stale/non-integration registry rows."""
    agent = SimpleNamespace(
        entity_id="conversation.good",
        async_process_direct=AsyncMock(
            return_value=(
                SimpleNamespace(
                    response=SimpleNamespace(
                        speech={"plain": {"speech": "Hello from the valid agent"}}
                    ),
                    conversation_id="conversation-1",
                ),
                {"handled_locally": False},
            )
        ),
    )
    registry = SimpleNamespace(
        entities={
            "wrong-platform": SimpleNamespace(
                platform="other",
                domain="conversation",
                entity_id="conversation.other",
            ),
            "wrong-domain": SimpleNamespace(
                platform=DOMAIN,
                domain="sensor",
                entity_id="sensor.not_an_agent",
            ),
            "stale": SimpleNamespace(
                platform=DOMAIN,
                domain="conversation",
                entity_id="conversation.stale",
            ),
            "good": SimpleNamespace(
                platform=DOMAIN,
                domain="conversation",
                entity_id="conversation.good",
            ),
        }
    )
    monkeypatch.setattr(services.er, "async_get", lambda _hass: registry)
    monkeypatch.setattr(
        services.conversation,
        "async_get_agent",
        lambda _hass, entity_id: agent if entity_id == "conversation.good" else None,
    )
    handlers = await _handlers(hass)

    result = await handlers[SERVICE_PROCESS](_call({"text": "Hello"}))

    assert result == {
        "response": "Hello from the valid agent",
        "successful": True,
        "error_code": None,
        "error_message": None,
        "continue_conversation": False,
        "intent_response": {},
        "conversation_id": "conversation-1",
        "handled_locally": False,
    }
    agent.async_process_direct.assert_awaited_once()


async def test_function_enable_action_persists_only_runtime_function_defaults(
    hass, monkeypatch
):
    """Legacy agents can manage the same default Functions runtime exposes."""
    subentry = SimpleNamespace(
        subentry_id="agent", subentry_type="conversation", data={}
    )
    entry = SimpleNamespace(domain=DOMAIN, subentries={"agent": subentry}, data={})
    hass.config_entries.async_get_entry.return_value = entry
    monkeypatch.setattr(
        services.er,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _reference: None),
    )
    await async_set_function_tools_enabled(
        hass, "entry", "agent", ["execute_services"], False
    )
    persisted = hass.config_entries.async_update_subentry.call_args.kwargs["data"]
    # Materialize the runtime's default Functions without adopting unrelated defaults.
    assert set(persisted) == {"functions"}
    tools = validate_function_tools(persisted["functions"])
    assert (
        next(tool for tool in tools if tool["spec"]["name"] == "execute_services")[
            "enabled"
        ]
        is False
    )


@pytest.mark.parametrize("saved_provider", [None, "openai"])
async def test_change_config_canonicalizes_azure_endpoint_before_validation(
    hass, monkeypatch, saved_provider
):
    from homeassistant.config_entries import ConfigEntryState

    original = {CONF_API_KEY: "old", "organization": "kept"}
    if saved_provider is not None:
        original[CONF_API_PROVIDER] = saved_provider
    entry = SimpleNamespace(
        entry_id="entry",
        state=ConfigEntryState.LOADED,
        disabled_by=None,
        domain=DOMAIN,
        data=original,
    )
    hass.config_entries.async_get_entry.return_value = entry
    authenticate = AsyncMock(return_value=object())
    monkeypatch.setattr(services, "get_authenticated_client", authenticate)
    handlers = await _handlers(hass)
    await handlers["change_config"](
        _call(
            services.CHANGE_CONFIG_SCHEMA(
                {
                    "config_entry": "entry",
                    CONF_BASE_URL: "https://schema.openai.azure.com",
                    "api_version": "2024-10-21",
                    CONF_API_KEY: "replacement",
                }
            )
        )
    )
    assert authenticate.await_args.kwargs["api_provider"] == "azure"
    saved = hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert saved[CONF_API_PROVIDER] == "azure"
    assert "organization" not in saved
    assert authenticate.await_args.kwargs["organization"] is None
    assert authenticate.await_args.kwargs["connection_headers_only"] is True
    assert original.get(CONF_API_PROVIDER) == saved_provider


@pytest.mark.parametrize(
    "entry,expected",
    [
        (
            SimpleNamespace(domain=DOMAIN, state=ConfigEntryState.SETUP_ERROR),
            "not loaded",
        ),
        (
            SimpleNamespace(domain=DOMAIN, state=ConfigEntryState.LOADED),
            "client is unavailable",
        ),
        (
            SimpleNamespace(
                domain=DOMAIN,
                state=ConfigEntryState.LOADED,
                runtime_data=None,
            ),
            "client is unavailable",
        ),
    ],
)
async def test_query_image_rejects_unavailable_client_before_image_access(
    hass, monkeypatch, entry, expected
) -> None:
    hass.config_entries.async_get_entry.return_value = entry
    prepare = MagicMock(side_effect=AssertionError("must not read images"))
    capabilities = MagicMock(side_effect=AssertionError("must not build request"))
    monkeypatch.setattr(services, "prepare_image_params", prepare)
    monkeypatch.setattr(services, "request_model_capabilities", capabilities)
    handlers = await _handlers(hass)

    with pytest.raises(HomeAssistantError, match=expected):
        await handlers[SERVICE_QUERY_IMAGE](
            _call(
                {
                    "config_entry": "entry",
                    "model": "gpt-test",
                    CONF_API_MODE: API_MODE_RESPONSES,
                    "prompt": "inspect",
                    "images": [{"url": "https://example.test/image.png"}],
                    "max_tokens": 100,
                }
            )
        )

    prepare.assert_not_called()
    capabilities.assert_not_called()


@pytest.mark.parametrize("invalid_provider", ["OpenAI", "unknown", "", "AZURE"])
async def test_change_config_rejects_invalid_provider_without_mutation(
    hass, monkeypatch, invalid_provider
) -> None:
    """Schema and handler both reject unsupported provider IDs."""
    import voluptuous as vol

    with pytest.raises(vol.Invalid):
        services.CHANGE_CONFIG_SCHEMA(
            {"config_entry": "entry", CONF_API_PROVIDER: invalid_provider}
        )
    entry = SimpleNamespace(domain=DOMAIN, data={CONF_API_KEY: "key"}, subentries={})
    hass.config_entries.async_get_entry.return_value = entry
    authenticate = AsyncMock(return_value=object())
    monkeypatch.setattr(services, "get_authenticated_client", authenticate)
    handlers = await _handlers(hass)
    with pytest.raises(HomeAssistantError, match="Unsupported API provider"):
        await handlers["change_config"](
            _call({"config_entry": "entry", CONF_API_PROVIDER: invalid_provider})
        )
    authenticate.assert_not_awaited()
    hass.config_entries.async_update_entry.assert_not_called()


async def test_change_config_invalid_legacy_provider_requires_correction(
    hass, monkeypatch
) -> None:
    entry = SimpleNamespace(
        domain=DOMAIN,
        data={CONF_API_KEY: "key", CONF_API_PROVIDER: "bad-legacy-provider"},
        subentries={},
    )
    hass.config_entries.async_get_entry.return_value = entry
    authenticate = AsyncMock(return_value=object())
    monkeypatch.setattr(services, "get_authenticated_client", authenticate)
    handlers = await _handlers(hass)
    with pytest.raises(HomeAssistantError, match="Unsupported API provider"):
        await handlers["change_config"](
            _call({"config_entry": "entry", CONF_API_KEY: "replacement"})
        )
    authenticate.assert_not_awaited()
    hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.parametrize("entry_data", [{}, {"base_url": "https://compatible.example/v1"}])
@pytest.mark.parametrize("model", ["", "  ", "\t\n", " gpt-4.1-mini ", "gpt-4.1-mini"])
async def test_query_image_normalizes_explicit_model_before_routing(
    hass, entry_data, model
):
    """Blank input must fail before reading images or contacting either API."""
    response = SimpleNamespace(model_dump=lambda: {"id": "image"})
    chat = AsyncMock(return_value=response)
    responses = AsyncMock(return_value=response)
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=chat)),
        responses=SimpleNamespace(create=responses),
    )
    hass.config_entries.async_get_entry.return_value = SimpleNamespace(
        domain=DOMAIN, state=ConfigEntryState.LOADED, data=entry_data, runtime_data=client
    )
    data = services.QUERY_IMAGE_SCHEMA(
        {
            "config_entry": "entry",
            "model": model,
            "prompt": "Describe this",
            "images": [{"url": "https://example.test/camera.jpg"}],
        }
    )
    handlers = await _handlers(hass)
    if model.strip():
        assert await handlers[SERVICE_QUERY_IMAGE](_call(data)) == {"id": "image"}
        chat.assert_awaited_once()
        assert chat.await_args.kwargs["model"] == "gpt-4.1-mini"
    else:
        with pytest.raises(HomeAssistantError, match="Model cannot be blank"):
            await handlers[SERVICE_QUERY_IMAGE](_call(data))
        hass.async_add_executor_job.assert_not_called()
        chat.assert_not_awaited()
    responses.assert_not_awaited()


@pytest.mark.parametrize(
    ("entry_data", "requested", "expected"),
    [
        ({}, None, "gpt-6-luna"),
        ({"base_url": "https://api.openai.com/v1/"}, "gpt-4.1", "gpt-4.1"),
        ({"base_url": "https://compatible.example/v1"}, None, "gpt-4.1-mini"),
        ({"base_url": "https://compatible.example/v1"}, "vision-custom", "vision-custom"),
        ({"api_provider": "azure"}, None, "gpt-4.1-mini"),
        ({"api_provider": "azure"}, "vision-deployment", "vision-deployment"),
    ],
)
async def test_query_image_resolves_omitted_model_after_entry_selection(
    hass, monkeypatch, entry_data, requested, expected
):
    create = AsyncMock(return_value=SimpleNamespace(model_dump=lambda: {"id": "image"}))
    client = SimpleNamespace(
        responses=SimpleNamespace(create=create),
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
    )
    hass.config_entries.async_get_entry.return_value = SimpleNamespace(
        domain=DOMAIN, state=ConfigEntryState.LOADED, data=entry_data, runtime_data=client
    )
    monkeypatch.setattr(services, "ensure_successful_responses_result", MagicMock())
    data = services.QUERY_IMAGE_SCHEMA({
        "config_entry": "entry", "prompt": "Describe this",
        "images": [{"url": "https://example.test/camera.jpg"}],
        **({"model": requested} if requested else {}),
    })
    assert data.get("model") == requested
    handlers = await _handlers(hass)
    assert await handlers[SERVICE_QUERY_IMAGE](_call(data)) == {"id": "image"}
    create.assert_awaited_once()
    wire = create.await_args.kwargs
    assert wire["model"] == expected
    if expected == "gpt-6-luna":
        assert wire["max_output_tokens"] > 300
        assert wire["input"][0]["content"][1]["type"] == "input_image"


@pytest.mark.parametrize(
    ("user_id", "account"),
    [
        ("user:other", None),
        ("gone", None),
        ("inactive", SimpleNamespace(is_active=False, system_generated=False)),
        ("system", SimpleNamespace(is_active=True, system_generated=True)),
    ],
)
async def test_personal_memory_clear_rejects_an_ineligible_caller_before_storage(
    hass, monkeypatch, user_id, account
):
    hass.auth.async_get_user.return_value = account
    handlers, get_memory = await _memory_handlers(hass, monkeypatch, None)
    with pytest.raises(HomeAssistantError, match="active Home Assistant user"):
        await handlers[SERVICE_MEMORY_CLEAR](
            _call(
                {"config_entry": "entry", "agent_id": "agent", "confirm": True}, user_id
            )
        )
    get_memory.assert_not_awaited()
    if user_id.startswith("user:"):
        hass.auth.async_get_user.assert_not_awaited()


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, "chat_completions"])
async def test_query_image_does_not_dispatch_after_connection_changes_during_preparation(
    hass, api_mode
):
    client = SimpleNamespace(
        responses=SimpleNamespace(create=AsyncMock()),
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock())),
    )
    entry = SimpleNamespace(
        entry_id="entry",
        domain=DOMAIN,
        data={CONF_API_KEY: "synthetic-old"},
        state=ConfigEntryState.LOADED,
        runtime_data=client,
    )
    hass.config_entries.async_get_entry.return_value = entry
    handlers = await _handlers(hass)

    async def prepare_then_reconfigure(prepare, *args):
        assert prepare is prepare_image_params
        result = prepare(*args)
        entry.data = {CONF_API_KEY: "synthetic-new"}
        return result

    hass.async_add_executor_job = AsyncMock(side_effect=prepare_then_reconfigure)
    with pytest.raises(HomeAssistantError, match="connection changed while preparing"):
        await handlers[SERVICE_QUERY_IMAGE](
            _call(
                {
                    "config_entry": "entry",
                    "model": "gpt-4.1",
                    CONF_API_MODE: api_mode,
                    "prompt": "Describe this",
                    "images": [{"url": "https://example.test/sky.png"}],
                }
            )
        )
    client.responses.create.assert_not_awaited()
    client.chat.completions.create.assert_not_awaited()
