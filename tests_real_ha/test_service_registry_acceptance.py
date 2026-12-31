"""Acceptance tests for ExtendedOpenAI's registered Home Assistant services."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockUser

from custom_components.extended_openai_conversation_responses import (
    intercom_services,
    services,
    skills,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_MEMORY_MODE,
    CONF_ORGANIZATION,
    CONF_SKIP_AUTHENTICATION,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    MEMORY_MODE_MANUAL,
    SERVICE_MEMORY_CLEAR,
    SERVICE_MEMORY_DELETE,
    SERVICE_MEMORY_LIST,
    SERVICE_PROCESS,
    SERVICE_QUERY_IMAGE,
    SERVICE_RELOAD_SKILLS,
)
from custom_components.extended_openai_conversation_responses.memory import (
    async_get_memory,
)
from custom_components.extended_openai_conversation_responses.schema_errors import (
    SCHEMA_ERRORS,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_KEY
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er


def _entry(
    *, memory: bool = False, skip_authentication: bool = True
) -> MockConfigEntry:
    """Build one local-only entry suitable for service acceptance tests."""
    conversation_data = {CONF_MEMORY_MODE: MEMORY_MODE_MANUAL} if memory else {}
    return MockConfigEntry(
        domain=DOMAIN,
        title="Service Registry Acceptance",
        data={
            CONF_API_KEY: "sk-service-acceptance",
            CONF_SKIP_AUTHENTICATION: skip_authentication,
        },
        version=CONFIG_ENTRY_VERSION,
        subentries_data=[
            {
                "data": conversation_data,
                "subentry_type": "conversation",
                "title": "Service Registry Conversation",
                "unique_id": None,
            }
        ],
    )


async def _setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Load the integration through Home Assistant's config-entry manager."""
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize("changed", [False, True])
async def test_change_config_recovers_auth_failed_entry(hass, monkeypatch, changed):
    from openai import AuthenticationError

    from custom_components import extended_openai_conversation_responses as integration

    entry = _entry(skip_authentication=False)
    entry.add_to_hass(hass)
    rejected = AuthenticationError(
        "invalid", response=MagicMock(status_code=401, request=MagicMock()), body=None
    )
    authenticate = AsyncMock(side_effect=rejected)
    monkeypatch.setattr(integration, "get_authenticated_client", authenticate)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert not entry.update_listeners
    authenticate.side_effect = None
    authenticate.return_value = MagicMock()
    monkeypatch.setattr(
        services, "get_authenticated_client", AsyncMock(return_value=object())
    )
    key = "repaired-key" if changed else entry.data[CONF_API_KEY]
    await hass.services.async_call(
        DOMAIN,
        "change_config",
        {
            "config_entry": entry.entry_id,
            CONF_API_KEY: key,
        },
        blocking=True,
    )
    await hass.async_block_till_done()
    assert entry.data[CONF_API_KEY] == key
    assert entry.state is ConfigEntryState.LOADED
    assert authenticate.await_count == 2
    assert entry.update_listeners


@pytest.mark.parametrize("changed", [False, True])
async def test_change_config_loaded_entry_reloads_once(hass, monkeypatch, changed):
    from custom_components import extended_openai_conversation_responses as integration

    entry = _entry(skip_authentication=False)
    authenticate = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(integration, "get_authenticated_client", authenticate)
    monkeypatch.setattr(
        services, "get_authenticated_client", AsyncMock(return_value=object())
    )
    await _setup_entry(hass, entry)
    key = "rotated-key" if changed else entry.data[CONF_API_KEY]
    await hass.services.async_call(
        DOMAIN,
        "change_config",
        {
            "config_entry": entry.entry_id,
            CONF_API_KEY: key,
        },
        blocking=True,
    )
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert authenticate.await_count == 2


async def test_change_config_disabled_entry_stays_disabled(hass, monkeypatch):
    from homeassistant.config_entries import ConfigEntryDisabler

    entry = _entry()
    await _setup_entry(hass, entry)
    await hass.config_entries.async_set_disabled_by(
        entry.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    monkeypatch.setattr(
        services, "get_authenticated_client", AsyncMock(return_value=object())
    )
    await hass.services.async_call(
        DOMAIN,
        "change_config",
        {
            "config_entry": entry.entry_id,
            CONF_API_KEY: "disabled-new-key",
        },
        blocking=True,
    )
    await hass.async_block_till_done()
    assert entry.disabled_by is ConfigEntryDisabler.USER
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert entry.data[CONF_API_KEY] == "disabled-new-key"


def _conversation_subentry(entry: MockConfigEntry):
    return next(
        subentry
        for subentry in entry.subentries.values()
        if subentry.subentry_type == "conversation"
    )


def _conversation_entity_id(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    row = next(
        row
        for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if row.domain == "conversation"
    )
    return row.entity_id


async def _response_service_call(
    hass: HomeAssistant,
    service: str,
    data: dict,
    *,
    user_id: str | None = None,
    context: Context | None = None,
):
    """Call a response service through HA's real service registry."""
    return await hass.services.async_call(
        DOMAIN,
        service,
        data,
        blocking=True,
        context=context if context is not None else Context(user_id=user_id),
        return_response=True,
    )


async def test_native_dispatch_preserves_genius_hub_scalar_entity_id(hass, monkeypatch):
    from importlib import import_module
    from importlib.util import find_spec, module_from_spec, spec_from_file_location
    import sys

    from custom_components.extended_openai_conversation_responses.functions.native import (
        NativeFunction,
    )

    # Older Core versions define the same service schema in the package itself.
    # Only its hardware client is replaced, and no Genius Hub is set up.
    core_package = find_spec("homeassistant.components.geniushub")
    package_name = "_eoai_test_genius_hub"
    package_spec = spec_from_file_location(package_name, core_package.origin)
    package = module_from_spec(package_spec)
    monkeypatch.setitem(sys.modules, package_name, package)
    services_module = f"{package_name}.services"
    if find_spec(services_module) is None:
        monkeypatch.setitem(
            sys.modules, "geniushubclient", SimpleNamespace(GeniusHub=object)
        )
        package_spec.loader.exec_module(package)
        schema = package.SET_ZONE_MODE_SCHEMA
    else:
        schema = import_module(services_module).SET_ZONE_MODE_SCHEMA

    calls = []

    async def record(call):
        calls.append(dict(call.data))

    hass.states.async_set("climate.landing", "heat")
    hass.services.async_register("geniushub", "set_zone_mode", record, schema=schema)
    data = {"entity_id": "climate.landing", "mode": "timer"}
    await hass.services.async_call("geniushub", "set_zone_mode", data, blocking=True)
    tool = NativeFunction()
    exposed = [{"entity_id": "climate.landing"}]
    action = {"domain": "geniushub", "service": "set_zone_mode", "service_data": data}
    assert await tool.execute_service_single(hass, {}, action, None, exposed) == {
        "success": True
    }
    assert await tool.execute_service(hass, {}, {"list": [action]}, None, exposed) == [
        {"success": True}
    ]
    assert calls == [data, data, data]


@pytest.mark.parametrize("api_mode", ["chat_completions", "responses"])
async def test_query_image_clears_only_matching_credentials_rejection(
    hass, monkeypatch, hass_admin_user, api_mode
):
    import httpx
    from openai import AuthenticationError

    from custom_components.extended_openai_conversation_responses.provider_errors import (
        provider_authentication_rejected, request_reauthentication,
    )

    entry = _entry()
    await _setup_entry(hass, entry)
    monkeypatch.setattr(MockConfigEntry, "async_start_reauth", lambda *_args: None)
    rejected = AuthenticationError(
        "Rejected", response=httpx.Response(401, request=httpx.Request("POST", "https://example.test/")),
        body={},
    )
    response = SimpleNamespace(status="completed", choices=[], model_dump=lambda: {"ok": True})
    backend = entry.runtime_data.responses if api_mode == "responses" else entry.runtime_data.chat.completions
    newer = SimpleNamespace(
        entry_id=entry.entry_id, data={**entry.data, CONF_API_KEY: "new-credential"},
        async_start_reauth=lambda *_: None,
    )

    async def outcomes(*_args, **_kwargs):
        if create.await_count == 1:
            raise rejected
        if create.await_count == 3:
            request_reauthentication(hass, newer, rejected)
        return response

    create = AsyncMock(side_effect=outcomes)
    monkeypatch.setattr(backend, "create", create)
    payload = {
        "config_entry": entry.entry_id, "model": "gpt-4.1", "api_mode": api_mode,
        "prompt": "Describe", "images": [{"url": "https://example.test/image.png"}],
    }

    async def query():
        return await _response_service_call(hass, SERVICE_QUERY_IMAGE, payload, user_id=hass_admin_user.id)

    with pytest.raises(HomeAssistantError):
        await query()
    assert provider_authentication_rejected(hass, entry)
    assert await query() == {"ok": True}
    assert not provider_authentication_rejected(hass, entry)
    assert await query() == {"ok": True}
    assert provider_authentication_rejected(hass, newer)


@pytest.mark.asyncio
async def test_memory_services_scope_reads_deletes_and_clears_to_caller(
    hass: HomeAssistant,
) -> None:
    """Memory service calls must derive ownership from the HA Context."""
    entry = _entry(memory=True)
    await _setup_entry(hass, entry)
    subentry = _conversation_subentry(entry)

    alice = MockUser(id="memory-alice", name="Memory Alice")
    bob = MockUser(id="memory-bob", name="Memory Bob")
    alice.add_to_hass(hass)
    bob.add_to_hass(hass)

    memory = await async_get_memory(hass, entry.entry_id, subentry.subentry_id)
    alice_created = await memory.async_add(
        alice.id, "Alice owns the blue notebook.", "context", "explicit"
    )
    bob_created = await memory.async_add(
        bob.id, "Bob owns the green notebook.", "context", "explicit"
    )
    alice_id = alice_created["memory"]["memory_id"]
    bob_id = bob_created["memory"]["memory_id"]

    base = {"config_entry": entry.entry_id, "agent_id": subentry.subentry_id}
    listed = await _response_service_call(
        hass, SERVICE_MEMORY_LIST, base, user_id=alice.id
    )
    assert [item["memory_id"] for item in listed["memories"]] == [alice_id]
    assert listed["memories"][0]["content"] == "Alice owns the blue notebook."

    cross_user_delete = await _response_service_call(
        hass,
        SERVICE_MEMORY_DELETE,
        {**base, "memory_ids": [bob_id]},
        user_id=alice.id,
    )
    assert cross_user_delete == {"deleted": 0}

    cleared = await _response_service_call(
        hass,
        SERVICE_MEMORY_CLEAR,
        {**base, "confirm": True},
        user_id=alice.id,
    )
    assert cleared == {"deleted": 1}

    alice_after = await _response_service_call(
        hass, SERVICE_MEMORY_LIST, base, user_id=alice.id
    )
    bob_after = await _response_service_call(
        hass, SERVICE_MEMORY_LIST, base, user_id=bob.id
    )
    assert alice_after == {"memories": []}
    assert [item["memory_id"] for item in bob_after["memories"]] == [bob_id]


@pytest.mark.asyncio
async def test_memory_service_schema_and_manager_failures_surface_through_registry(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HA validation and manager failures must not be bypassed by service routing."""
    entry = _entry(memory=True)
    await _setup_entry(hass, entry)
    subentry = _conversation_subentry(entry)
    user = MockUser(id="memory-user", name="Memory User")
    user.add_to_hass(hass)
    base = {"config_entry": entry.entry_id, "agent_id": subentry.subentry_id}

    memory = await async_get_memory(hass, entry.entry_id, subentry.subentry_id)
    ids = set()
    for location in ("garage", "kitchen", "study"):
        saved = await memory.async_add(
            user.id, f"The spare key is in the {location}.", "home", "explicit"
        )
        ids.add(saved["memory"]["memory_id"])
    for limit in (0, 1, 2):
        result = await _response_service_call(
            hass,
            SERVICE_MEMORY_LIST,
            {
                **base,
                "query": "Where is the spare key? Thanks, you're a star!",
                "limit": limit,
            },
            user_id=user.id,
        )
        assert len(result["memories"]) == max(1, limit)
        assert {item["memory_id"] for item in result["memories"]} <= ids
    for extra in ({}, {"confirm": False}):
        with pytest.raises(HomeAssistantError, match="Set confirm to true"):
            await _response_service_call(
                hass, SERVICE_MEMORY_CLEAR, {**base, **extra}, user_id=user.id
            )
        assert {item.memory_id for item in await memory.async_list(user.id)} == ids

    with pytest.raises(SCHEMA_ERRORS, match="limit"):
        await _response_service_call(
            hass,
            SERVICE_MEMORY_LIST,
            {**base, "limit": 101},
            user_id=user.id,
        )

    unavailable = AsyncMock(
        side_effect=HomeAssistantError("Memory manager is unavailable")
    )
    monkeypatch.setattr(services, "async_get_memory", unavailable)
    with pytest.raises(HomeAssistantError, match="Memory manager is unavailable"):
        await _response_service_call(
            hass,
            SERVICE_MEMORY_LIST,
            base,
            user_id=user.id,
        )
    unavailable.assert_awaited_once_with(hass, entry.entry_id, subentry.subentry_id)


@pytest.mark.asyncio
async def test_change_config_service_enforces_admin_and_updates_entry(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    hass_admin_user: MockUser,
    hass_read_only_user: MockUser,
) -> None:
    """Configuration mutation must pass through HA identity and provider validation."""
    entry = _entry()
    await _setup_entry(hass, entry)
    provider_validation = AsyncMock(return_value=object())
    monkeypatch.setattr(services, "get_authenticated_client", provider_validation)

    request = {
        "config_entry": entry.entry_id,
        CONF_ORGANIZATION: "acceptance-org",
    }
    with pytest.raises(HomeAssistantError, match="Administrator permission"):
        await hass.services.async_call(
            DOMAIN,
            "change_config",
            request,
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    provider_validation.assert_not_awaited()
    assert CONF_ORGANIZATION not in entry.data

    await hass.services.async_call(
        DOMAIN,
        "change_config",
        request,
        blocking=True,
        context=Context(user_id=hass_admin_user.id),
    )
    assert entry.data[CONF_ORGANIZATION] == "acceptance-org"
    provider_validation.assert_awaited_once()
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.asyncio
async def test_change_config_service_rejects_concurrent_stale_update(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    hass_admin_user: MockUser,
) -> None:
    """A service call must not overwrite config changed during validation."""
    entry = _entry()
    await _setup_entry(hass, entry)

    async def validate_with_concurrent_change(**_kwargs):
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_ORGANIZATION: "concurrent-winner"},
        )
        return object()

    monkeypatch.setattr(
        services, "get_authenticated_client", validate_with_concurrent_change
    )

    with pytest.raises(HomeAssistantError, match="changed while this configuration"):
        await hass.services.async_call(
            DOMAIN,
            "change_config",
            {
                "config_entry": entry.entry_id,
                CONF_ORGANIZATION: "stale-request",
            },
            blocking=True,
            context=Context(user_id=hass_admin_user.id),
        )

    assert entry.data[CONF_ORGANIZATION] == "concurrent-winner"
    await hass.async_block_till_done()


def _broadcast_queue(hass, monkeypatch, targets):
    """Keep real admission/permissions; replace only discovery and delivery."""
    from custom_components.extended_openai_conversation_responses import intercom

    manager = intercom.IntercomManager(hass)
    manager._enabled = True
    manager.resolve_targets = MagicMock(return_value=targets)
    monkeypatch.setattr(manager, "_schedule_drain", lambda _: None)
    monkeypatch.setattr(intercom, "async_call_later", lambda *_: lambda: None)
    return manager


@pytest.mark.asyncio
async def test_broadcast_service_routes_context_and_rejects_invalid_targets(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    hass_admin_user: MockUser,
) -> None:
    """Broadcast must resolve targets, authorize the caller, and queue only them."""
    entry = _entry()
    await _setup_entry(hass, entry)

    manager = _broadcast_queue(hass, monkeypatch, ["assist_satellite.kitchen"])
    monkeypatch.setattr(
        intercom_services,
        "async_get_intercom",
        AsyncMock(return_value=manager),
    )

    broadcast_context = Context(user_id=hass_admin_user.id)
    response = await _response_service_call(
        hass,
        intercom_services.SERVICE_BROADCAST,
        {
            "message": "Dinner is ready",
            "entity_id": ["assist_satellite.kitchen"],
            "ttl_seconds": 30,
        },
        user_id=hass_admin_user.id,
        context=broadcast_context,
    )
    assert response["targets"] == ["assist_satellite.kitchen"]
    assert [item["id"] for item in manager.history()] == [response["id"]]
    assert manager._active[response["id"]].context is broadcast_context
    assert manager.history()[0]["message"] == "Dinner is ready"
    assert len(manager._queues["assist_satellite.kitchen"]) == 1

    before = manager.history()
    manager.resolve_targets.return_value = []
    with pytest.raises(HomeAssistantError, match="No matching announcement-capable"):
        await _response_service_call(
            hass,
            intercom_services.SERVICE_BROADCAST,
            {
                "message": "Nobody should hear this",
                "entity_id": ["assist_satellite.missing"],
            },
            user_id=hass_admin_user.id,
        )
    assert manager.history() == before
    assert len(manager._queues["assist_satellite.kitchen"]) == 1


@pytest.mark.parametrize(
    ("template", "spoken"), [("{{ 42 }}", "42"), ("{{ 21 / 2 }}", "10.5"), ("{{ true }}", "True")]
)
async def test_ha_script_broadcasts_native_template_scalar(hass, monkeypatch, template, spoken):
    from homeassistant.helpers import config_validation as cv
    from homeassistant.helpers.script import Script

    from custom_components.extended_openai_conversation_responses import intercom

    await _setup_entry(hass, _entry())
    monkeypatch.setattr(intercom, "IDLE_STABILITY_SECONDS", 0)
    manager = await intercom.async_get_intercom(hass)
    await manager.async_set_enabled(True)
    target = "assist_satellite.kitchen"
    hass.states.async_set(target, "idle", {"supported_features": intercom.ANNOUNCE_FEATURE})
    announce = AsyncMock()
    hass.services.async_register("assist_satellite", "announce", announce)
    sequence = cv.SCRIPT_SCHEMA([{
        "action": f"{DOMAIN}.broadcast",
        "data": {"entity_id": target, "message": template},
    }])
    await Script(hass, sequence, "Template Broadcast", DOMAIN).async_run(context=Context())
    await hass.async_block_till_done()
    announce.assert_awaited_once()
    assert announce.await_args.args[0].data == {"entity_id": target, "message": spoken}


@pytest.mark.asyncio
async def test_broadcast_service_denies_caller_without_control_permission(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    hass_read_only_user: MockUser,
) -> None:
    """A real service Context must reach Broadcast's HA permission boundary."""
    entry = _entry()
    await _setup_entry(hass, entry)

    manager = _broadcast_queue(hass, monkeypatch, ["assist_satellite.kitchen"])
    monkeypatch.setattr(
        intercom_services,
        "async_get_intercom",
        AsyncMock(return_value=manager),
    )

    with pytest.raises(HomeAssistantError, match="does not have permission"):
        await _response_service_call(
            hass,
            intercom_services.SERVICE_BROADCAST,
            {
                "message": "Restricted",
                "entity_id": ["assist_satellite.kitchen"],
            },
            user_id=hass_read_only_user.id,
        )
    assert manager.history() == []
    assert manager._queues == {}
    assert manager._expiry_by_message == {}


@pytest.mark.asyncio
async def test_skill_services_validate_admin_input_and_reload_via_registry(
    hass: HomeAssistant,
    hass_admin_user: MockUser,
    hass_read_only_user: MockUser,
) -> None:
    """The registry reloads existing Skills and exposes no downloader."""
    entry = _entry()
    await _setup_entry(hass, entry)

    assert not hass.services.has_service(DOMAIN, "download_skill")
    manager = await skills.SkillManager.async_get_instance(hass)
    directory = manager.user_skills_dir / "existing-skill"
    directory.mkdir(parents=True)
    skill_file = directory / "SKILL.md"
    skill_file.write_text("---\ndescription: Installed example\n---\nInstructions\n")

    with pytest.raises(HomeAssistantError, match="Administrator permission"):
        await _response_service_call(
            hass,
            SERVICE_RELOAD_SKILLS,
            {},
            user_id=hass_read_only_user.id,
        )
    assert manager.get_skill("existing-skill") is None

    reloaded = await _response_service_call(
        hass,
        SERVICE_RELOAD_SKILLS,
        {},
        user_id=hass_admin_user.id,
    )
    assert reloaded == {"loaded_skills": 1}
    assert manager.get_skill("existing-skill").description == "Installed example"
    assert skill_file.read_text().endswith("Instructions\n")


@pytest.mark.asyncio
async def test_query_image_service_rejects_malformed_images_before_provider_call(
    hass: HomeAssistant,
    hass_admin_user: MockUser,
) -> None:
    """The real service registry must enforce query-image attachment validation."""
    entry = _entry()
    await _setup_entry(hass, entry)

    with pytest.raises(SCHEMA_ERRORS, match="images"):
        await _response_service_call(
            hass,
            SERVICE_QUERY_IMAGE,
            {
                "config_entry": entry.entry_id,
                "prompt": "Describe this",
                "images": [],
            },
            user_id=hass_admin_user.id,
        )


@pytest.mark.asyncio
async def test_process_service_fails_cleanly_for_unloaded_entry(
    hass: HomeAssistant,
) -> None:
    """Shared service registration must not keep an unloaded agent callable."""
    entry = _entry()
    await _setup_entry(hass, entry)
    agent_entity_id = _conversation_entity_id(hass, entry)

    assert hass.services.has_service(DOMAIN, SERVICE_PROCESS)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert hass.services.has_service(DOMAIN, SERVICE_PROCESS)

    with pytest.raises(HomeAssistantError, match="conversation agent not found"):
        await _response_service_call(
            hass,
            SERVICE_PROCESS,
            {
                "text": "This must not run",
                "agent_id": agent_entity_id,
            },
        )
